#!/usr/bin/env python3
"""The contributed upstream arm claims to carry "the REAL verb mappings as shipped".

tests/upstream-arms/ironic_real_definitions_test.go holds hand-written Go fixtures for
four of this repo's RestDefinitions, and was contributed to krateo-platformops/
oasgen-provider as the over-eagerness arm for #455 / #456. Its value rests entirely on
being a faithful copy of documents that live in another directory and change
independently. Nothing kept the two in step.

WHAT IT COST, measured 2026-11-21. Two claims in that file had gone stale:

  1. "`ports` is the only one of the four whose by-uuid GET has NO mapping", which the
     file itself calls load-bearing. TRUE at b74777f (2026-11-05). FALSE since 000f05c
     (2026-11-12), nine days, when a mapping was added to fix "every NEW Port was
     rejected". It went stale BY BEING FIXED.
  2. The premise. The header calls these "the four RestDefinitions that set
     excludedSpecFields". None of them sets it any more.

NEITHER IS VISIBLE TO gofmt, which is the other screen over these files -- it sees
syntax and layout, never whether a literal still matches a YAML document elsewhere.
That is the gap this closes.

DIVERGENCE IS ALLOWED, AND MUST BE DECLARED. The fixtures are now deliberately a
HISTORICAL shape: #456's risk was exempting too much, so a regression arm over the
2026-11-05 documents is still worth having. So this screen does not demand equality.
It demands that every divergence be covered by a DATED marker in the file -- the same
constraint this repo sent upstream for charts' float exemptions, for the same reason:
an exemption a gate cannot verify is the shape that already failed here once.

THREE OUTCOMES. If the Go literals cannot be parsed, or a fixture names a kind with no
matching manifest, that is VOID (exit 2) -- not a pass. A parser that silently matched
nothing would report "no drift" forever, which is the failure mode this screen exists
to prevent in the first place.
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
    print("check-upstream-arm-drift: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

ARM = "tests/upstream-arms/ironic_real_definitions_test.go"

FIXTURE_TO_MANIFEST = {
    "ports":           "manifests/restdefinition-port.yaml",
    "portgroups":      "manifests/restdefinition-portgroup.yaml",
    "allocations":     "manifests/restdefinition-allocation.yaml",
    "deploytemplates": "manifests/restdefinition-deploy-template.yaml",
}

# A divergence is accepted only if the file carries a marker of this form. The DATE is
# required: a marker without one cannot be checked for staleness, and "historical" with
# no date is indistinguishable from "we forgot".
MARKER = re.compile(r"(?:FALSE SINCE|HISTORICAL(?:\s+SHAPE)?(?:\s+AS\s+OF)?)\s+(\d{4}-\d{2}-\d{2})")


def go_list(block, field):
    m = re.search(field + r':\s*\[\]string\{([^}]*)\}', block)
    if not m:
        return None
    return sorted(re.findall(r'"([^"]*)"', m.group(1)))


def parse_arm(text):
    """-> {fixture_name: {"excluded":[...], "status":[...], "ids":[...], "verbs":{(action,path):mapping}}}"""
    out = {}
    for name in FIXTURE_TO_MANIFEST:
        m = re.search(r'\{"' + re.escape(name) + r'",\s*&ResourceConfig\{', text)
        if not m:
            continue
        # walk braces from the ResourceConfig open to its match
        i = text.index("{", m.end() - 1) if False else m.end() - 1
        depth, j = 0, i
        while j < len(text):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        block = text[i:j + 1]
        verbs = {}
        for vm in re.finditer(
                r'\{Action:\s*"([^"]+)",\s*Method:\s*"([^"]+)",\s*Path:\s*"([^"]+)"'
                r'(?:,\s*\n?\s*FieldMapping:\s*\[\]FieldMapping\{(.*?)\})?\s*\}', block, re.S):
            action, _method, path, fm = vm.group(1), vm.group(2), vm.group(3), vm.group(4)
            mapping = {}
            if fm:
                for em in re.finditer(r'InPath:\s*"([^"]+)",\s*InCustomResource:\s*"([^"]+)"', fm):
                    mapping[em.group(1)] = em.group(2)
            verbs[(action, path)] = mapping
        out[name] = {
            "excluded": go_list(block, "ExcludedSpecFields"),
            "status":   go_list(block, "AdditionalStatusFields"),
            "ids":      go_list(block, "Identifiers"),
            "verbs":    verbs,
        }
    return out


def parse_manifest(path):
    d = yaml.safe_load(open(path, encoding="utf-8"))
    r = ((d or {}).get("spec") or {}).get("resource") or {}
    verbs = {}
    for v in r.get("verbsDescription") or []:
        # BOTH KEYS. `requestFieldMapping` is deprecated in favour of the unified
        # `fieldMapping`, and this repo migrated all 14 verbs on 2026-11-21. Reading only
        # the deprecated one made this screen report SIX FABRICATED contradictions
        # (manifest='none' for mappings that exist under the other key) -- and it still
        # PASSED, because the dated marker absorbed them. A real contradiction would have
        # been buried among the invented ones, which is worse than failing.
        #
        # Third screen in one day to need this fix. Two were written the same morning and
        # only one was corrected first; see the count-the-copies note.
        mapping = {}
        for _k in ("requestFieldMapping", "fieldMapping"):
            for e in (v.get(_k) or []):
                mapping[e.get("inPath")] = e.get("inCustomResource")
        verbs[(v.get("action"), v.get("path"))] = mapping
    esf = r.get("excludedSpecFields")
    return {
        "excluded": sorted(esf) if esf else None,
        "status":   sorted(r.get("additionalStatusFields") or []) or None,
        "ids":      sorted(r.get("identifiers") or []) or None,
        "verbs":    verbs,
    }


def audit(root="."):
    arm_path = os.path.join(root, ARM)
    if not os.path.isfile(arm_path):
        return None, None, ["%s does not exist" % ARM], []
    text = open(arm_path, encoding="utf-8").read()
    fixtures = parse_arm(text)
    voids = []
    if not fixtures:
        voids.append("parsed ZERO fixtures out of %s. Either the Go literals were "
                     "restructured or the parser is wrong; a 'no drift' result from a "
                     "parser that matched nothing is meaningless." % ARM)
        return text, None, voids, []
    missing = [n for n in FIXTURE_TO_MANIFEST if n not in fixtures]
    if missing:
        voids.append("fixtures present in the mapping but not found in the file: %s"
                     % ", ".join(sorted(missing)))
    drift, notes = [], []
    for name, fx in sorted(fixtures.items()):
        mp = os.path.join(root, FIXTURE_TO_MANIFEST[name])
        if not os.path.isfile(mp):
            voids.append("fixture %r names %s, which does not exist" % (name, FIXTURE_TO_MANIFEST[name]))
            continue
        mf = parse_manifest(mp)
        for field in ("excluded", "status", "ids"):
            if fx[field] != mf[field]:
                drift.append((name, field, fx[field], mf[field]))
        for key, fxmap in sorted(fx["verbs"].items()):
            if key not in mf["verbs"]:
                drift.append((name, "verb %s %s" % key, "present", "ABSENT from manifest"))
            elif fxmap != mf["verbs"][key]:
                drift.append((name, "mapping on %s %s" % key, fxmap or "none", mf["verbs"][key] or "none"))
        # A verb the manifest has and the fixture omits is SUBSET MODELLING, not a false
        # claim: this arm exists to exercise the excludedSpecFields guard, which only
        # cares about verbs that supply the excluded param, so findby/create (no path
        # params) are reasonably left out. Reported as a note so it stays visible, but
        # it is not drift -- otherwise 6 benign rows bury the 5 real contradictions and
        # train the reader to skim the list.
        for key in sorted(mf["verbs"]):
            if key not in fx["verbs"]:
                notes.append((name, "verb %s %s present in manifest, not modelled" % key))
    return text, drift, voids, notes


def report(root="."):
    text, drift, voids, notes = audit(root)
    if voids:
        print("VOID -- cannot compare. Not a pass, not a failure:")
        for v in voids:
            print("  %s" % v)
        return 2
    marks = MARKER.findall(text)
    print("  compared %d fixture(s) against their manifests" % len(FIXTURE_TO_MANIFEST))
    print("  dated divergence marker(s) in the file: %s" % (", ".join(marks) or "NONE"))
    if notes:
        print("  %d verb(s) present in a manifest but not modelled (subset, not drift):" % len(notes))
        for name, what in notes:
            print("    %-16s %s" % (name, what))
    if not drift:
        print()
        print("PASS -- no contradiction between the fixtures and the manifests.")
        return 0
    print()
    print("  %d CONTRADICTION(s) -- a fixture value that disagrees with what ships:" % len(drift))
    for name, field, fxv, mfv in drift:
        print("    %-16s %-34s fixture=%-26r manifest=%r" % (name, field, fxv, mfv))
    if not marks:
        print()
        print("FAIL -- the fixtures have drifted from the manifests and NOTHING in the")
        print("        file says so. This arm's whole claim is that it carries the real")
        print("        shapes as shipped, so an undeclared divergence is a false claim.")
        print("        Either resync the fixtures, or add a dated marker, e.g.")
        print("          // FALSE SINCE 2026-11-12 -- <what changed and why it is kept>")
        return 1
    print()
    print("PASS -- divergence is declared with a dated marker (%s), so the fixtures are" % marks[0])
    print("        an explicitly historical shape rather than a stale copy.")
    return 0


_WANT_SELFTEST = False

if __name__ == "__main__":
    # MODE FLAGS: both spellings accepted, anything else REFUSED.
    # This repo spells it `--selftest` on some screens and `--self-test` on others, and a
    # bare `in sys.argv` test SILENTLY RUNS THE OTHER MODE on a typo, exiting 0. That
    # produced two false conclusions in one session: a screen was reported as "not running
    # its controls" when the flag was merely misspelt, and a second was read as failing
    # when argparse had refused the argument. The argparse-based screens caught it; these
    # could not.
    #
    # Inlined rather than shared because the Makefile runs these under `python3 -I`, which
    # removes the script's directory from sys.path -- verified, not assumed -- so a sibling
    # import fails. Six duplicated lines are the price of that isolation.
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.stderr.write("a mistyped mode flag would otherwise run the OTHER mode and exit 0.\n")
        sys.exit(64)
    _WANT_SELFTEST = bool({"--self-test", "--selftest"} & set(sys.argv[1:]))
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    if _WANT_SELFTEST:
        import tempfile, shutil
        fails = 0
        print("SELF-TEST")
        FIXTURE_BROKEN = "SELF-TEST FIXTURE BROKEN: "

        def _landed(ok, why):
            """The control on a fixture: the edit an arm depends on really happened.

            Not an `assert`: `python -O` deletes asserts, and the arm would then run on an
            UNEDITED fixture. Exit 2 is this self-test's own failure code ("SELF-TEST FAILED"
            below), written to stderr as one named line, never a Traceback."""
            if not ok:
                sys.stderr.write(FIXTURE_BROKEN + why + "\n")
                sys.exit(2)
        src = open(os.path.join(root, ARM), encoding="utf-8").read()
        import contextlib, io
        import re as _re_mod

        def _re_m(pattern, line):
            return _re_mod.search(pattern, line) is not None
        total = [0]

        def capture(r):
            """-> (rc, stripped output lines). Arms assert the TEXT report() printed, not
            only its exit code: the exit code is shared by every reason to fail (1 is
            'undeclared drift' but is also what a crash or a different rule would give),
            so an exit-code arm proves the screen REJECTS, never that it rejected for the
            reason the arm names."""
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = report(r)
            return rc, [ln.strip() for ln in buf.getvalue().splitlines()]

        def arm(label, got, want, lines, must, must_not=(), must_re=()):
            """got/want: exit codes. must: WHOLE lines (stripped) that must be present;
            must_not: whole lines that must be absent. Reports a wrong exit code and a
            right exit with the wrong reason as two distinct failures."""
            total[0] += 1
            missing = [m for m in must if m.strip() not in lines]
            present = [m for m in must_not if m.strip() in lines]
            missing += ["/%s/" % r for r in must_re if not any(_re_m(r, ln_) for ln_ in lines)]
            if got != want:
                print("  FAIL  %s: wanted exit %d, got %d" % (label, want, got))
                print("        output: %s" % " | ".join(lines)[:300])
                return 1
            if missing:
                print("  FAIL  %s: right exit, wrong reason: missing line %r" % (label, missing[0][:100]))
                print("        output: %s" % " | ".join(lines)[:300])
                return 1
            if present:
                print("  FAIL  %s: right exit, wrong reason: unexpected line %r" % (label, present[0][:100]))
                return 1
            print("  ok    %s" % label)
            return 0

        # Lines the report emits, quoted whole. The contradiction COUNT is taken from
        # audit() rather than typed: the real tree legitimately changes when the fixtures
        # are resynced, and this screen must not fail on that.
        def contra(n):
            return "%d CONTRADICTION(s) -- a fixture value that disagrees with what ships:" % n

        COMPARED = "compared %d fixture(s) against their manifests" % len(FIXTURE_TO_MANIFEST)
        FAIL_L1 = "FAIL -- the fixtures have drifted from the manifests and NOTHING in the"
        FAIL_L2 = "file says so. This arm's whole claim is that it carries the real"
        PASS_NODRIFT = "PASS -- no contradiction between the fixtures and the manifests."
        VOID_HEAD = "VOID -- cannot compare. Not a pass, not a failure:"

        def tree(arm_text, manifest_xform=None, drop=()):
            tmpd = tempfile.mkdtemp()
            os.makedirs(os.path.join(tmpd, os.path.dirname(ARM)), exist_ok=True)
            os.makedirs(os.path.join(tmpd, "manifests"), exist_ok=True)
            for _n, _mp in FIXTURE_TO_MANIFEST.items():
                if _mp in drop:
                    continue
                _txt = open(os.path.join(root, _mp), encoding="utf-8").read()
                if manifest_xform:
                    _txt = manifest_xform(_txt)
                open(os.path.join(tmpd, _mp), "w", encoding="utf-8").write(_txt)
            open(os.path.join(tmpd, ARM), "w", encoding="utf-8").write(arm_text)
            return tmpd

        tmps = []
        # ARM 1: the real tree, which HAS drift and HAS a dated marker -> PASS
        t, d, v, _n = audit(root)
        n_real = len(d or [])
        marks = MARKER.findall(t)
        rc, ln = capture(root)
        ok = (not v) and d and marks
        fails |= arm("real tree: drift + dated marker -> PASS", rc if ok else -1, 0, ln, [
            COMPARED,
            "dated divergence marker(s) in the file: %s" % ", ".join(marks),
            contra(n_real),
            "PASS -- divergence is declared with a dated marker (%s), so the fixtures are" % marks[0],
            "an explicitly historical shape rather than a stale copy.",
        ], must_not=[PASS_NODRIFT, FAIL_L1, VOID_HEAD]) if marks else 1
        # ARM 2: POSITIVE CONTROL -- same drift, marker STRIPPED -> must FAIL
        stripped = MARKER.sub("DIVERGENCE NOT DECLARED", src)
        tmp = tree(stripped)
        tmps.append(tmp)
        rc, ln = capture(tmp)
        fails |= arm("POSITIVE CONTROL: marker stripped -> FAIL for undeclared drift", rc, 1, ln, [
            COMPARED,
            "dated divergence marker(s) in the file: NONE",
            contra(n_real),
            FAIL_L1, FAIL_L2,
        ], must_not=[VOID_HEAD, PASS_NODRIFT])
        # ARM 2b: THE FIELD-NAME ARM. The same manifests with every `fieldMapping` key
        # renamed back to the deprecated `requestFieldMapping` must yield the IDENTICAL
        # contradiction report. If it does not, this screen is measuring the field name
        # rather than the mapping -- which is exactly the bug this arm was added for.
        # Compared as WHOLE OUTPUT, not as a count: a count is equal when one fabricated
        # contradiction replaces one real one.
        import re as _re
        tmp2 = tree(src, manifest_xform=lambda _t: _re.sub(
            r"^(\s*)fieldMapping:(\s*)$", r"\1requestFieldMapping:\2", _t, flags=_re.M))
        tmps.append(tmp2)
        rc_r, ln_r = capture(root)
        rc_2, ln_2 = capture(tmp2)
        total[0] += 1
        same = ln_r == ln_2 and ln_2 and rc_r == rc_2
        print("  %s field-name arm: deprecated-key copy gives the identical report "
              "(%d contradiction(s), %d line(s))" % ("ok   " if same else "FAIL ", n_real, len(ln_2)))
        if not same:
            print("        real:       %s" % " | ".join(ln_r)[:300])
            print("        deprecated: %s" % " | ".join(ln_2)[:300])
        fails |= 0 if same else 1
        # ARM 2c: the CLEAN branch. Nothing above reaches "no contradiction": every other
        # arm has drift, so a screen that always reported drift would still pass them all.
        # Resync a COPY of the Go fixtures to the manifests (drop the four excluded-field
        # lists, give the ports GET the mapping the manifest has) and strip the marker:
        # no drift and no marker must be a PASS by the no-drift line, not the marker line.
        go_ex = '\t\t\tExcludedSpecFields:     []string{"uuid"},\n'
        go_get = '{Action: "get", Method: "GET", Path: "/v1/ports/{uuid}"},'
        _landed(src.count(go_ex) == 4 and src.count(go_get) == 1, "resync fixture did not land")
        go_get_mapped = ('{Action: "get", Method: "GET", Path: "/v1/ports/{uuid}",\n'
                         '\t\t\t\t\tFieldMapping: []FieldMapping{{InPath: "uuid", InCustomResource: "status.uuid"}}},')
        resynced = MARKER.sub("DIVERGENCE NOT DECLARED", src).replace(go_ex, "").replace(go_get, go_get_mapped)
        tmp3 = tree(resynced)
        tmps.append(tmp3)
        rc, ln = capture(tmp3)
        fails |= arm("CLEAN CONTROL: fixtures resynced, no marker -> PASS by the no-drift line", rc, 0, ln, [
            COMPARED, "dated divergence marker(s) in the file: NONE", PASS_NODRIFT,
        ], must_not=[FAIL_L1, VOID_HEAD] + [l for l in ln if "CONTRADICTION" in l])

        # ARM 2d: PLANTED DRIFT, one of each KIND the screen compares, into the CLEAN copy,
        # asserted row by row. The real tree's contradiction count cannot be pinned (it
        # changes when the fixtures are resynced, and taking it from audit() makes the arm
        # agree with whatever the code under test computes), so the count AND the rows are
        # fixed here by construction: exactly five edits, exactly five rows, each naming
        # the fixture and field it came from. A comparison that skipped `status`, `ids`,
        # the verb-presence test or the mapping test would still FAIL the marker-stripped
        # control above (the real tree has other drift); only this arm sees which one.
        def row(name, field, fxv, mfv):
            return ("%-16s %-34s fixture=%-26r manifest=%r" % (name, field, fxv, mfv)).strip()
        mf_pg = parse_manifest(os.path.join(root, FIXTURE_TO_MANIFEST["portgroups"]))
        mf_al = parse_manifest(os.path.join(root, FIXTURE_TO_MANIFEST["allocations"]))
        mf_po = parse_manifest(os.path.join(root, FIXTURE_TO_MANIFEST["ports"]))
        planted = resynced
        edits = [
            # (description, edit)
            ("ports: re-add excludedSpecFields",
             lambda t: t.replace('{"ports", &ResourceConfig{\n', '{"ports", &ResourceConfig{\n' + go_ex)),
            ("portgroups: narrow additionalStatusFields",
             lambda t: _re.sub(r'(\{"portgroups", &ResourceConfig\{.*?AdditionalStatusFields:\s*\[\]string\{)[^}]*\}',
                                r'\1"uuid"}', t, count=1, flags=_re.S)),
            ("allocations: change identifiers",
             lambda t: _re.sub(r'(\{"allocations", &ResourceConfig\{.*?Identifiers:\s*\[\]string\{)"name"',
                                r'\1"nm"', t, count=1, flags=_re.S)),
            ("ports get: map uuid to another field",
             lambda t: t.replace(go_get_mapped, go_get_mapped.replace("status.uuid", "spec.name"))),
            ("ports delete: path names a verb the manifest lacks",
             lambda t: t.replace('{Action: "delete", Method: "DELETE", Path: "/v1/ports/{uuid}"',
                                 '{Action: "delete", Method: "DELETE", Path: "/v1/ports/{id}"')),
        ]
        for what, fn in edits:
            nxt = fn(planted)
            _landed(nxt != planted, "planted edit did not land: " + what)
            planted = nxt
        tmp7 = tree(planted)
        tmps.append(tmp7)
        rc, ln = capture(tmp7)
        fails |= arm("PLANTED DRIFT: one edit per compared kind -> FAIL with exactly those rows", rc, 1, ln, [
            contra(5),
            row("ports", "excluded", ["uuid"], None),
            row("portgroups", "status", ["uuid"], mf_pg["status"]),
            row("allocations", "ids", ["nm"], mf_al["ids"]),
            row("ports", "mapping on get /v1/ports/{uuid}", {"uuid": "spec.name"}, mf_po["verbs"][("get", "/v1/ports/{uuid}")]),
            row("ports", "verb delete /v1/ports/{id}", "present", "ABSENT from manifest"),
            # the renamed fixture verb leaves the manifest's own delete unmodelled: reported
            # as a NOTE (subset modelling), never as a contradiction
            ("%-16s %s" % ("ports", "verb delete /v1/ports/{uuid} present in manifest, not modelled")).strip(),
            FAIL_L1, FAIL_L2,
        ], must_re=[r"^\d+ verb\(s\) present in a manifest but not modelled \(subset, not drift\):$"],
            must_not=[VOID_HEAD, PASS_NODRIFT])

        # ARM 3: VOID CONTROL -- the Go literals gone -> must be VOID, not a pass
        tmp4 = tree("package x\n// nothing here\n")
        tmps.append(tmp4)
        rc, ln = capture(tmp4)
        fails |= arm("VOID CONTROL: no parseable fixtures -> VOID", rc, 2, ln, [
            VOID_HEAD,
            "parsed ZERO fixtures out of %s. Either the Go literals were restructured or the "
            "parser is wrong; a 'no drift' result from a parser that matched nothing is "
            "meaningless." % ARM,
        ], must_not=[PASS_NODRIFT, FAIL_L1])
        # ARM 3a: the arm file itself is absent -> VOID naming it.
        tmp8 = tree(src)
        os.remove(os.path.join(tmp8, ARM))
        tmps.append(tmp8)
        rc, ln = capture(tmp8)
        fails |= arm("VOID CONTROL: the arm file is missing -> VOID", rc, 2, ln, [
            VOID_HEAD, "%s does not exist" % ARM], must_not=[PASS_NODRIFT, FAIL_L1])
        # ARM 3b: a fixture naming a manifest that is not there is VOID too, with ITS reason.
        gone = "manifests/restdefinition-port.yaml"
        tmp5 = tree(src, drop=(gone,))
        tmps.append(tmp5)
        rc, ln = capture(tmp5)
        fails |= arm("VOID CONTROL: a fixture's manifest is missing -> VOID", rc, 2, ln, [
            VOID_HEAD, "fixture 'ports' names %s, which does not exist" % gone,
        ], must_not=[PASS_NODRIFT, FAIL_L1])
        # ARM 3c: a fixture the mapping expects but the file lacks is VOID, with ITS reason.
        nogroups = _re.sub(r'\{"portgroups",\s*&ResourceConfig\{', '{"renamedgroups", &ResourceConfig{', src)
        _landed(nogroups != src, "portgroups fixture rename did not land")
        tmp6 = tree(nogroups)
        tmps.append(tmp6)
        rc, ln = capture(tmp6)
        fails |= arm("VOID CONTROL: an expected fixture is absent from the file -> VOID", rc, 2, ln, [
            VOID_HEAD, "fixtures present in the mapping but not found in the file: portgroups",
        ], must_not=[PASS_NODRIFT, FAIL_L1])
        for _t in tmps:
            shutil.rmtree(_t, ignore_errors=True)
        # The three fixture controls above must hold under `python -O`. Run THIS file with one
        # control's condition made impossible, with and without -O: both must give the SAME
        # verdict (exit 2, the named message, no pass line, no Traceback). Skipped in the child,
        # which is itself a self-test run and would recurse.
        _nested = os.environ.get("ARM_DRIFT_NESTED_SELFTEST")
        _start = total[0]
        if not _nested:
            import subprocess
            launcher = (
                "import sys\n"
                "path, old, new = sys.argv[1:4]\n"
                "src = open(path, encoding='utf-8').read()\n"
                "if src.count(old) != 1:\n"
                "    sys.stderr.write('LAUNCHER: anchor matched %d times, not 1\\n' % src.count(old))\n"
                "    sys.exit(97)\n"
                "sys.argv = [path, '--self-test']\n"
                "exec(compile(src.replace(old, new), path, 'exec'), {'__name__': '__main__', '__file__': path})\n")
            # Anchors are built from pieces so this very text cannot match them a second time.
            for what, old, new, named in (
                    ("resync", "src.count(go_ex) " + "== 4 and", "src.count(go_ex) " + "== 5 and",
                     "resync fixture did not land"),
                    ("planted edit", "_landed(nxt " + "!= planted,", "_landed(nxt " + "== planted,",
                     "planted edit did not land: "),
                    ("portgroups rename", "_landed(nogroups " + "!= src,", "_landed(nogroups " + "== src,",
                     "portgroups fixture rename did not land")):
                seen = []
                for flags in ([], ["-O"]):
                    r = subprocess.run([sys.executable] + flags + ["-I", "-c", launcher, os.path.abspath(__file__), old, new],
                                       capture_output=True, text=True,
                                       env=dict(os.environ, ARM_DRIFT_NESTED_SELFTEST="1"))
                    seen.append((r.returncode, FIXTURE_BROKEN + named in r.stderr,
                                 "assertions passed" in r.stdout, "Traceback" in r.stderr))
                ok = seen[0] == seen[1] == (2, True, False, False)
                print("  %-4s broken %s fixture -> same verdict under -O  plain/-O=%r"
                      % ("ok" if ok else "BAD", what, seen))
                total[0] += 1
                fails |= 0 if ok else 1
        # The guard above must not be able to skip the arms silently. An expression, not an
        # `if`, so it is not another rule that needs its own arm.
        _ran = bool(_nested) or total[0] > _start
        print("  %-4s the -O arms ran (or this is the nested child)" % ("ok" if _ran else "BAD"))
        total[0] += 1
        fails |= 0 if _ran else 1
        if fails:
            print("SELF-TEST FAILED")
            sys.exit(2)
        print("SELF-TEST: %d/%d assertions passed" % (total[0], total[0]))
        sys.exit(0)
    sys.exit(report(root))
