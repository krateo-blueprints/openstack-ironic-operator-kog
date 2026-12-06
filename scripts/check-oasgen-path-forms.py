#!/usr/bin/env python3
"""oasgen #544 pre-upgrade screen: 0.57.0 drops the dotted-index path form.

PARSES the RestDefinitions (never greps) and reports every JSONPath-into-the-CR
that uses `foo.0.bar` or `foo[0]`.

Two defects were found in earlier versions of THIS script, both by the positive
control, and both are the reason it is structured the way it is:

  1. Exclusions were substring-matched: `script` matches `verbsDescription`
     ("De-script-ion"), which silently excluded the entire subtree holding every
     `requestFieldMapping` in the corpus. The screen printed a clean it had not
     measured. Exclusions are now ANCHORED.

  2. The key surface was oasgen's first list -- fieldMapping / identifiers /
     additionalStatusFields / requestFieldMapping. That list omits
     `dependentLookups`, which is its own field on spec.resource (types.go:940),
     so a walker told to visit those four never reaches it, nor the
     fieldMapping[].resolver.* leaves.

A control hit is planted inside EVERY container, not at the top level, because a
control proves the instrument fires where it is planted and nowhere else.
"""
import os
import re
import sys

try:
    import yaml
except ImportError:
    # A missing dependency measured NOTHING. Exit 3 rather than letting the traceback
    # exit 1, which in this screen family means "findings exist" -- an unavailable
    # instrument must never be indistinguishable from a result.
    print("check-oasgen-path-forms: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

# Bare string lists: the path IS the list element, there is no leaf key.
LIST_KEYS = {"identifiers", "additionalStatusFields"}

# Leaf keys whose VALUE is a JSONPath into the custom resource. Collected wherever
# they appear, so the walk never depends on knowing every container above them --
# which is exactly how `dependentLookups` was missed.
LEAF_KEYS = {
    "inCustomResource",            # fieldMapping[], requestFieldMapping[] (deprecated, live)
    "nameFromCustomResource",      # fieldMapping[].resolver.secretRef
    "keyFromCustomResource",       # fieldMapping[].resolver.secretRef
    "customResourceFieldPresent",  # fieldMapping[].resolver.when
}

# ANCHORED, not substring. jq bodies are false positives: `[0]` inside jq is legal.
SKIP = re.compile(r"^(.*transform|jq|script|.*body)$", re.I)

# SCOPE, corrected by oasgen-provider 2026-11-11. Only two forms are decidably
# refused by #544:
#
#   foo.0.bar     the dotted index
#   foo['0']      the quoted bracket index
#
# The full set, from #544's author:
#
#   REFUSED     a.0       against an ARRAY
#   REFUSED     a['0']    against an ARRAY
#   REFUSED     a[0]      against a MAP
#   UNCHANGED   a[0]      against an ARRAY        <- the normal, correct form
#   UNCHANGED   a['0']    against a MAP
#   UNCHANGED   plain map traversal, [?key=value] predicates
#
# A RestDefinition does not carry the schema, so array-vs-map is not decidable from
# path text. A bare `foo[0]` is therefore NOT a finding -- it needs a schema check,
# which is a different job. My first version flagged every bare bracket and would
# have raised false alarms on five corpora, including `spec.credentials[0]`, which
# is in #544's own agree list.
DOTTED = re.compile(r"(^|\.)\d+(\.|$)")              # foo.0.bar  foo.0  0.bar
QUOTED = re.compile(r"\[\s*['\"]\d+['\"]\s*\]")      # foo['0']  foo["0"]


def is_version(s):
    """A version is numeric in EVERY dot-separated segment; a path has non-numeric
    ones. Without this, DOTTED flags `2.72` and `1.95` -- microversions, which both
    this corpus and nova's carry."""
    parts = s.split(".")
    return len(parts) > 1 and all(p.isdigit() for p in parts)


def offending(s):
    if not isinstance(s, str) or is_version(s):
        return False
    return bool(DOTTED.search(s) or QUOTED.search(s))


def walk(node, path, hits):
    """Collect (full_path, value). Keyed on full_path, so the same leaf reached
    by two routes is one hit, not two."""
    if isinstance(node, dict):
        for k, v in node.items():
            if isinstance(k, str) and SKIP.search(k):
                continue
            here = f"{path}.{k}" if path else k
            if k in LEAF_KEYS and offending(v):
                hits[here] = v
            if k in LIST_KEYS and isinstance(v, list):
                for i, item in enumerate(v):
                    if offending(item):
                        hits[f"{here}[{i}]"] = item
            walk(v, here, hits)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            walk(v, f"{path}[{i}]", hits)


def scan(docs):
    hits = {}
    for d in docs:
        if d:
            walk(d, "", hits)
    return hits


# Every planted value is labelled. MUST-FIRE sits inside every container that can
# hold a CR path -- never at the top level, because a control proves the instrument
# fires where it is planted and nowhere else. MUST-NOT-FIRE covers the two false
# alarms the scope correction removed (bare brackets, versions) plus jq bodies.
CONTROL = """
apiVersion: ogen.krateo.io/v1alpha1
kind: RestDefinition
metadata:
  name: control
spec:
  resource:
    identifiers:
      - spec.nested.0.address          # MUST FIRE   dotted
      - spec.nested['1'].address       # MUST FIRE   quoted bracket
      - status.items[0].uuid           # must NOT    bare bracket, undecidable
      - spec.plain.name                # must NOT    no index
      - spec.credentials[0].valueSecretRef.name
      #   ^ must NOT. This exact path is in #544's own AGREE list and appears across
      #     five corpora. Flagging it is what turns a screen into a source of false
      #     work, so it is pinned here as a regression row rather than left implied.
    additionalStatusFields:
      - status.a.2.b                   # MUST FIRE
      - "1.109"                        # must NOT    a microversion, not a path
      - "2.72"                         # must NOT    a microversion
      - "2.1"                          # must NOT    a microversion (nova's)
      #   ^ QUOTED deliberately. Unquoted, YAML types these as floats and they never
      #     reach is_version() at all -- the negative case would pass because the
      #     value was not a string, not because the guard works. A control that
      #     passes for the wrong reason is not a control.
    dependentLookups:
      - name: domain
        parameters:
          - inCustomResource: spec.domains.0.name       # MUST FIRE
      - name: project
        parameters:
          - inCustomResource: status.projects[0].id     # must NOT  bare bracket
    fieldMapping:
      - inCustomResource: spec.plain.0.name             # MUST FIRE
        resolver:
          secretRef:
            nameFromCustomResource: spec.secrets.0.name # MUST FIRE
            keyFromCustomResource: spec.secrets[0].key  # must NOT  bare bracket
          when:
            customResourceFieldPresent: spec.flags.0.enabled   # MUST FIRE
    verbsDescription:
      - action: get
        path: /v2.1/flavors            # must NOT (and not a walked key anyway)
        requestFieldMapping:
          - inPath: uuid
            inCustomResource: status.ports.0.uuid       # MUST FIRE
        responseTransform: '.items[0].uuid'             # must NOT  jq body
        requestBody: '{"n": .items[0].n}'               # must NOT  jq body
"""

# 8 MUST-FIRE plants, enumerated rather than read off the output:
#   identifiers: spec.nested.0.address, spec.nested['1'].address
#   additionalStatusFields: status.a.2.b
#   dependentLookups[0].parameters[0].inCustomResource
#   fieldMapping[0].inCustomResource
#   resolver.secretRef.nameFromCustomResource
#   resolver.when.customResourceFieldPresent
#   verbsDescription[0].requestFieldMapping[0].inCustomResource
EXPECTED = 8

MUST_STAY_SILENT = ["status.items[0].uuid", "status.projects[0].id",
                    "spec.secrets[0].key", "items[0].n", "1.109", "2.72", "2.1",
                    "/v2.1/flavors", "spec.plain.name",
                    "spec.credentials[0].valueSecretRef.name"]

# EXIT CODES. 1 = findings, 2 = VOID (nothing was measured, or the instrument is
# broken -- NOT a pass), 3 = PyYAML missing (above), 64 = mistyped mode flag.
# The VOID text and the FAIL text never share a phrase: a reader must be able to tell
# "found something" from "looked at nothing" without the exit code.
_MODE_FLAGS = ("--self-test", "--selftest")


def check_control(control, expected, silent):
    """Run the positive control. Returns (hits, problems); problems == [] means the
    instrument fired exactly where planted and stayed silent where it must.
    Not an `assert`: under `python -O` an assert is deleted and the control with it,
    and an AssertionError traceback exits 1, which here means 'findings exist'."""
    hits = scan(yaml.safe_load_all(control))
    problems = []
    if len(hits) != expected:
        problems.append(f"control gave {len(hits)}, not {expected}")
    for forbidden in silent:
        if any(forbidden == v for v in hits.values()):
            problems.append(f"FALSE ALARM: pattern fired on {forbidden!r}, "
                            "which #544 does not refuse")
    # Both directions must be exercised (oasgen's idea): silent rows alone pass against
    # a checker that never fires; firing rows alone pass against one that fires on all.
    if not hits:
        problems.append("no must-fire row fired: the checker may never fire at all")
    if not silent:
        problems.append("no must-stay-silent rows: over-breadth untested")
    return hits, problems


def main(files, control=CONTROL, expected=EXPECTED, silent=MUST_STAY_SILENT):
    print(f"=== POSITIVE CONTROL (must be exactly {expected}; the two jq bodies must NOT appear) ===")
    hits, problems = check_control(control, expected, silent)
    for where in sorted(hits):
        print(f"  HIT  {where} = {hits[where]}")
    print(f"  total = {len(hits)}  (expected {expected})")
    if problems:
        for p in problems:
            print(f"  SCREEN IS BROKEN: {p}", file=sys.stderr)
        print("SCREEN IS BROKEN: the control failed, so nothing below could be trusted. "
              "This is VOID (exit 2), not a finding and not a pass.", file=sys.stderr)
        return 2
    print("  control PASSES -- the walk reaches every container and skips jq\n")

    print("=== REAL CORPUS ===")
    total = 0
    void = []
    scanned = 0
    for p in files:
        try:
            with open(p) as fh:
                docs = list(yaml.safe_load_all(fh))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
            void.append(f"{p}: unreadable ({type(e).__name__}) -- not scanned")
            continue
        rds = [d for d in docs if isinstance(d, dict) and d.get("kind") == "RestDefinition"]
        if not rds:
            void.append(f"{p}: holds no RestDefinition document -- not scanned")
            continue
        hits = scan(docs)
        scanned += len(rds)
        names = [d.get("metadata", {}).get("name") for d in rds]
        print(f"  {p}\n      docs={len(docs)} names={names} hits={len(hits)}")
        for where in sorted(hits):
            print(f"      HIT  {where} = {hits[where]}")
        total += len(hits)
    print(f"\n  corpus total hits = {total}")

    # VOID BEFORE PASS. Computed before the verdict is chosen: a run that observed
    # nothing must never print the clean line.
    if not files:
        void.append("no RestDefinition file was given")
    if void:
        for v in void:
            print(f"  VOID: {v}", file=sys.stderr)
        print("VOID: nothing (or not everything) was scanned, so no 'clean' can be "
              "claimed. This is not a pass (exit 2).", file=sys.stderr)
        return 2
    if total:
        # A check that reports findings and exits 0 is worse than no check, because
        # `make check` then goes green with real findings in the output.
        print(f"FAIL: {total} dotted-index path form(s); oasgen 0.57.0 (#544) "
              f"will refuse them. Rewrite each as a non-indexed JSONPath.", file=sys.stderr)
        return 1
    print(f"  (0 with the control at {expected}/{expected} over {scanned} RestDefinition(s) "
          "= genuinely clean for #544)")
    return 0


class _Tally:
    def __init__(self):
        self.cases = 0
        self.fails = 0

    def arm(self, name, cond, detail=""):
        self.cases += 1
        # `cond or ...`, not `if not cond:` -- the probe arm in self_test() is what
        # proves this records a failure, and it cannot be shown to fail by mutating an
        # `if` here because the mutated reporter would also be the one judging the probe.
        cond or self._record(name, detail)

    def _record(self, name, detail):
        self.fails += 1
        print(f"  FAIL  {name}" + (f": {detail}" if detail else ""))


def self_test():
    import contextlib
    import io
    import subprocess
    import tempfile
    tally = _Tally()
    arm = tally.arm

    # The arm reporter is itself a rule: a reporter that never records a failure turns
    # every arm into a pass. A deliberately FALSE condition must be counted and named.
    probe = _Tally()
    _buf = io.StringIO()
    with contextlib.redirect_stdout(_buf):
        probe.arm("probe-arm", False, "probe-detail")
        probe.arm("probe-ok", True)
    # Judged WITHOUT the reporter under test: a broken reporter would swallow its own
    # verdict. Counted and printed by hand instead.
    _probe_ok = (probe.fails == 1 and probe.cases == 2
                 and _buf.getvalue() == "  FAIL  probe-arm: probe-detail\n")
    tally.cases += 1
    tally.fails += not _probe_ok
    _probe_ok or print("  FAIL  the reporter counts a false arm as a failure and names it: "
                       f"fails={probe.fails} cases={probe.cases} out={_buf.getvalue()!r}")

    def paths(doc):
        return sorted(scan([doc]))

    def rd(res):
        return {"kind": "RestDefinition", "metadata": {"name": "t"}, "spec": {"resource": res}}

    # ---- scan(): one arm per rule, each asserting WHICH path fired
    arm("identifiers: dotted index fires",
        paths(rd({"identifiers": ["a.0.b"]})) == ["spec.resource.identifiers[0]"],
        repr(paths(rd({"identifiers": ["a.0.b"]}))))
    arm("additionalStatusFields: dotted index fires",
        paths(rd({"additionalStatusFields": ["a.1"]})) == ["spec.resource.additionalStatusFields[0]"])
    for leaf in sorted(LEAF_KEYS):
        arm(f"leaf key {leaf} fires",
            paths(rd({"x": {leaf: "a.0.b"}})) == [f"spec.resource.x.{leaf}"],
            repr(paths(rd({"x": {leaf: "a.0.b"}}))))
    arm("quoted bracket index a['0'] fires",
        paths(rd({"identifiers": ["a['0'].b"]})) == ["spec.resource.identifiers[0]"])
    arm('quoted bracket index a["0"] fires',
        paths(rd({"identifiers": ['a["0"].b']})) == ["spec.resource.identifiers[0]"])
    arm("leading index 0.b fires", paths(rd({"identifiers": ["0.b"]})) != [])
    arm("bare bracket a[0].b stays silent (undecidable without the schema)",
        paths(rd({"identifiers": ["a[0].b"]})) == [])
    arm("plain path stays silent", paths(rd({"identifiers": ["a.b.c"]})) == [])
    arm("microversion 2.72 stays silent", paths(rd({"identifiers": ["2.72"]})) == [])
    arm("a dotted PATH ending in a number still fires (is_version needs EVERY segment numeric)",
        paths(rd({"identifiers": ["v2.72.x.0"]})) != [])
    arm("non-string leaf value is ignored, no crash",
        paths(rd({"x": {"inCustomResource": 5}})) == [])
    arm("identifiers given as a string, not a list, is not walked as a list",
        paths(rd({"identifiers": "a.0.b"})) == [])
    arm("non-string dict key is walked, not crashed on",
        paths({1: {"inCustomResource": "a.0.b"}}) == ["1.inCustomResource"],
        repr(paths({1: {"inCustomResource": "a.0.b"}})))
    arm("a None document (empty YAML doc) is skipped",
        sorted(scan([None, rd({"identifiers": ["a.0.b"]})])) == ["spec.resource.identifiers[0]"])
    for k in ("responseTransform", "jq", "script", "requestBody", "TRANSFORM"):
        arm(f"key {k} is skipped (jq / script body)",
            paths(rd({k: {"inCustomResource": "a.0.b"}})) == [],
            repr(paths(rd({k: {"inCustomResource": "a.0.b"}}))))
    arm("skip is ANCHORED: `verbsDescription` (contains 'script') is still walked",
        paths(rd({"verbsDescription": [{"inCustomResource": "a.0.b"}]})) != [])
    arm("skip is ANCHORED: `scriptive` is still walked",
        paths(rd({"scriptive": {"inCustomResource": "a.0.b"}})) != [])

    # ---- check_control(): every problem it can report, with its own text
    _h, pr = check_control(CONTROL, EXPECTED, MUST_STAY_SILENT)
    arm("real control passes with no problems", pr == [], repr(pr))
    _h, pr = check_control(CONTROL, EXPECTED + 1, MUST_STAY_SILENT)
    arm("a wrong expected count is reported with both numbers",
        pr == [f"control gave {EXPECTED}, not {EXPECTED + 1}"], repr(pr))
    _h, pr = check_control(CONTROL, EXPECTED, MUST_STAY_SILENT + ["spec.nested.0.address"])
    arm("a firing row listed as must-stay-silent is reported as a FALSE ALARM",
        any(p.startswith("FALSE ALARM: pattern fired on 'spec.nested.0.address'") for p in pr), repr(pr))
    _h, pr = check_control("kind: X\nspec: {a: 1}\n", 0, ["a"])
    arm("a control that fires nothing is reported", any("no must-fire row fired" in p for p in pr), repr(pr))
    _h, pr = check_control(CONTROL, EXPECTED, [])
    arm("an empty must-stay-silent list is reported", any("no must-stay-silent rows" in p for p in pr), repr(pr))

    # ---- main(): every verdict, asserting exit code AND text, and that VOID != FAIL
    def run_main(*args, **kw):
        o, e = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
            rc = main(list(args), **kw)
        return rc, o.getvalue(), e.getvalue()

    with tempfile.TemporaryDirectory() as td:
        def mk(name, text):
            p = os.path.join(td, name)
            with open(p, "w") as fh:
                fh.write(text)
            return p
        clean = mk("clean.yaml", yaml.safe_dump(rd({"identifiers": ["a.b"]})))
        dirty = mk("dirty.yaml", yaml.safe_dump(rd({"identifiers": ["a.0.b", "c.1.d"]})))
        dirty2 = mk("dirty2.yaml", yaml.safe_dump(rd({"identifiers": ["a.0.b"]})))
        empty = mk("empty.yaml", "")
        foreign = mk("foreign.yaml", "kind: ConfigMap\nmetadata: {name: x}\n")
        badyaml = mk("bad.yaml", "a: [unclosed\n")

        rc, o, e = run_main(clean)
        arm("clean RestDefinition -> exit 0 with the clean line",
            rc == 0 and "genuinely clean for #544" in o and "over 1 RestDefinition(s)" in o, f"rc={rc} {o[-200:]!r}")
        rc, o, e = run_main(dirty)
        arm("dirty RestDefinition -> exit 1, FAIL names the count, both HIT lines printed",
            rc == 1 and "FAIL: 2 dotted-index path form(s)" in e
            and "HIT  spec.resource.identifiers[0] = a.0.b" in o
            and "HIT  spec.resource.identifiers[1] = c.1.d" in o and "VOID" not in e, f"rc={rc} {e!r}")
        rc, o, e = run_main(dirty, dirty2)
        arm("findings are summed across files", rc == 1 and "FAIL: 3 dotted-index" in e, f"rc={rc} {e!r}")
        rc, o, e = run_main()
        arm("no files -> VOID exit 2, not a clean pass",
            rc == 2 and "VOID: no RestDefinition file was given" in e and "genuinely clean" not in o
            and "FAIL:" not in e, f"rc={rc} {o[-120:]!r} {e!r}")
        rc, o, e = run_main(empty)
        arm("a file with no documents -> VOID exit 2",
            rc == 2 and "empty.yaml: holds no RestDefinition document -- not scanned" in e
            and "genuinely clean" not in o, f"rc={rc} {e!r}")
        rc, o, e = run_main(foreign)
        arm("a file holding only a non-RestDefinition -> VOID exit 2",
            rc == 2 and "foreign.yaml: holds no RestDefinition document" in e and "genuinely clean" not in o)
        rc, o, e = run_main(os.path.join(td, "missing.yaml"))
        arm("a missing file -> VOID exit 2, no traceback",
            rc == 2 and "missing.yaml: unreadable (FileNotFoundError) -- not scanned" in e
            and "Traceback" not in e, f"rc={rc} {e!r}")
        rc, o, e = run_main(badyaml)
        arm("unparseable YAML -> VOID exit 2, no traceback",
            rc == 2 and "bad.yaml: unreadable (" in e and "Traceback" not in e, f"rc={rc} {e!r}")
        rc, o, e = run_main(clean, empty)
        arm("one clean file plus one unscanned file is VOID, not clean (VOID before PASS)",
            rc == 2 and "genuinely clean" not in o and "VOID: nothing (or not everything)" in e, f"rc={rc}")
        rc, o, e = run_main(dirty, empty)
        arm("findings plus an unscanned file -> VOID wins (exit 2) and the HITs are still printed",
            rc == 2 and "HIT  spec.resource.identifiers[0] = a.0.b" in o and "FAIL:" not in e, f"rc={rc} {e!r}")
        rc, o, e = run_main(clean, expected=EXPECTED + 1)
        arm("a broken control -> exit 2 'SCREEN IS BROKEN' with the reason, corpus not scanned",
            rc == 2 and f"SCREEN IS BROKEN: control gave {EXPECTED}, not {EXPECTED + 1}" in e
            and "=== REAL CORPUS ===" not in o and "genuinely clean" not in o, f"rc={rc} {e!r}")
        rc, o, e = run_main(dirty, expected=EXPECTED + 1)
        arm("a broken control beats a finding: exit 2, not 1", rc == 2 and "FAIL:" not in e, f"rc={rc}")

    # ---- mode flags, in a child process: the dispatch lives under __main__, where an
    # in-process call cannot reach it. CSCREEN_ST_NESTED stops the child that runs the
    # self-test from spawning children of its own.
    flag_arms_ran = False
    if not os.environ.get("CSCREEN_ST_NESTED"):
        flag_arms_ran = True
        me = os.path.abspath(__file__)
        env = dict(os.environ, CSCREEN_ST_NESTED="1")

        def child(args):
            r = subprocess.run([sys.executable, "-I", me] + args, capture_output=True, text=True, env=env)
            return r.returncode, r.stdout, r.stderr
        for bad in ("--bogus", "--selftset"):
            rc, o, e = child([bad])
            want = "refusing unrecognised option: " + bad
            arm(f"flag: {bad} is refused, rc 64 with its own message",
                rc == 64 and want in e and "POSITIVE CONTROL" not in o and "Traceback" not in e,
                f"rc={rc} stderr={e!r}")
        for sp in _MODE_FLAGS:
            rc, o, e = child([sp])
            arm(f"flag: {sp} runs the self-test",
                rc == 0 and re.search(r"^  self-test: \d+ cases, 0 failure\(s\)$", o, re.M) is not None
                and "Traceback" not in e, f"rc={rc} out={o[-200:]!r} err={e!r}")
        rc, o, e = child(["-x"])
        arm("flag: a single-dash typo is read as a FILE, so it is VOID (rc 2), never a pass",
            rc == 2 and "-x: unreadable (FileNotFoundError)" in e and "genuinely clean" not in o,
            f"rc={rc} {e!r}")
        rc, o, e = child(["--self-test", "x.yaml"])
        arm("flag: --self-test plus a file is refused, rc 64 (a file would be silently ignored)",
            rc == 64 and "takes no file arguments" in e, f"rc={rc} {e!r}")

    # The flag arms are skipped only in the nested child. If this run is NOT nested and
    # they did not run, the guard above is wrong and every flag rule is untested.
    arm("flag arms ran (they are skipped only inside the nested child)",
        flag_arms_ran or bool(os.environ.get("CSCREEN_ST_NESTED")))
    print(f"  self-test: {tally.cases} cases, {tally.fails} failure(s)")
    return 1 if tally.fails else 0


def cli(argv):
    """MODE FLAGS: both spellings accepted. This screen also takes POSITIONAL file
    arguments, so unknown arguments cannot be refused wholesale -- but any
    `--`-prefixed argument that is not a mode flag IS refused (the typo case). Without
    this, `--self-test` was opened as a FILENAME: FileNotFoundError, exit 1, which in
    this screen means 'findings exist'."""
    flags = [a for a in argv if a.startswith("--")]
    files = [a for a in argv if not a.startswith("--")]
    unknown = [a for a in flags if a not in _MODE_FLAGS]
    if unknown:
        sys.stderr.write("usage: %s [--selftest|--self-test] | <restdefinition.yaml>...\n" % sys.argv[0])
        sys.stderr.write("refusing unrecognised option: %s\n" % " ".join(unknown))
        sys.stderr.write("a mistyped mode flag would otherwise be opened as a file.\n")
        return 64
    if flags:
        if files:
            sys.stderr.write("--self-test takes no file arguments (refusing: %s)\n" % " ".join(files))
            return 64
        return self_test()
    return main(files)


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
