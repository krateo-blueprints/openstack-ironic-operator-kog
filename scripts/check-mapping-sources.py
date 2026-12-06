#!/usr/bin/env python3
"""Every request-direction fieldMapping must have a source that EXISTS.

A mapping declares `inPath: X <- inCustomResource: spec.Y`. Declaring it has a
side effect: oasgen removes X's spec property (mappingSuppliedParams). So if
Y == X, the mapping's own declaration deletes the field it reads from, and the
parameter resolves to nothing at request time -- oasgen-provider #419.

This screen reads the DOCUMENTS, so it answers before a single API call. It is
the document-level form of the check oasgen is building as a generation warning
(#445), and it is the one thing that would have caught #419 here in October
instead of after a 406 went unnoticed for five days.

Calibration: `--self-test`, like the repo's three other screens. This was the
only one without one -- it used a KNOWN_BROKEN set as a substitute, declaring
that "a run reporting zero problems means the screen broke". That substitute was
falsified on 2026-11-07 and is gone; see below.

THE CALIBRATION IT USED TO HAVE, AND WHY IT WENT. It listed two mappings as
KNOWN_BROKEN -- power and provision, `node_id <- spec.node_id` -- on the grounds
that oasgen #419 suppressed the spec property, #421 was merged but unreleased,
the deployed generator was 0.50.0, and an upgrade does not regenerate an
existing CRD (#453). Every rung was true when written and three are now false:
#421 shipped in 0.52.0, this cluster runs 0.54.1, and the served CRDs did
regenerate. Measured 2026-11-07 with the one-command check below:

    nodepowers       v1-0-0  node_id present=True  required=True
    nodeprovisions   v1-0-0  node_id present=True  required=True

This docstring said "when that prints True for both, and only then, empty
KNOWN_BROKEN". It prints True for both, so KNOWN_BROKEN is empty and a clean run
is good news rather than an instrument failure. /code-review caught that leaving
it populated would make `make check` exit 2 with "SCREEN BROKEN" on a healthy
repo.

The lesson kept: a clean run must still be distinguishable from a broken screen,
and a hand-maintained list of expected failures is a poor way to do it -- it
rots silently, and it rots into a FALSE ALARM rather than a miss. A self-test is
the honest form, because it proves the instrument fires on input it builds
itself.

Regenerating is a separate action: the referenced OAS ConfigMap IS hashed
(`status.oasHash`), so editing it is the supported nudge. See docs/
IMPLEMENTATION.md §9.
"""
import glob
import os
import re
import sys

try:
    import yaml
except ImportError:
    # A missing dependency measured NOTHING. Exit 3 rather than letting the traceback
    # exit 1, which in this screen family means "findings exist" -- an unavailable
    # instrument must never be indistinguishable from a result.
    print("check-mapping-sources: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

# EMPTY as of 2026-11-07, intentionally -- see the docstring. Both mappings it
# used to list are fine on the stored side now: oasgen 0.54.1 contains #421 and
# the served CRDs carry node_id, present and required. Anything reported is
# therefore NEW, and `--self-test` is what makes a clean run meaningful.
KNOWN_BROKEN = set()


def oas_for(oaspath, root="."):
    m = re.match(r"configmap://[^/]+/([^/]+)/", oaspath)
    cm = m.group(1) if m else ""
    base = cm[:-4] if cm.endswith("-oas") else cm
    p = os.path.join(root, f"oas/{base}.yaml")
    return p if os.path.exists(p) else None


def audit(root="."):
    found, unresolved = [], []
    for f in sorted(glob.glob(os.path.join(root, "manifests/restdefinition-*.yaml"))):
        for d in [x for x in yaml.safe_load_all(open(f)) if x and x.get("kind") == "RestDefinition"]:
            r = d["spec"]["resource"]
            if not oas_for(d["spec"]["oasPath"], root):
                unresolved.append(os.path.basename(f))
                continue
            excluded = set(r.get("excludedSpecFields") or [])
            status = set(r.get("additionalStatusFields") or []) | set(r.get("identifiers") or [])
            verbs = r.get("verbsDescription") or []
            # A mapping on ANY verb removes the name from the spec for ALL verbs
            # (oasgen #457), so suppression is computed across the whole
            # resource. Still true for the non-path-parameter case; #421 only
            # restores path parameters.
            mapped_any = {m.get("inPath") for vv in verbs
                          for k in ("fieldMapping", "requestFieldMapping")
                          for m in (vv.get(k) or []) if m.get("inCustomResource")}
            for v in verbs:
                for k in ("fieldMapping", "requestFieldMapping"):
                    for m in (v.get(k) or []):
                        # A RESOLVER SUPPLIES ITS OWN VALUE, so skip the entry entirely.
                        #
                        # Its inCustomResource is not a read path -- it is the pointer
                        # stripResolverSources removes from the request -- and it may
                        # legitimately be ABSENT, which is now the shipped shape on
                        # restdefinition-node.yaml: naming it there made the vendor echo
                        # back an empty object and produced non-converging drift.
                        #
                        # THIS SCREEN FALSE-POSITIVED ON EXACTLY THAT FIX, reporting
                        # "None <- (unrecognised source) (on 2 verbs)". Its sibling,
                        # check-restdefinition-shape.py's check C, had already been taught
                        # to skip resolvers for oasgen's own #455 reason; this one reads the
                        # same field and was missed. When you change how a thing is written,
                        # grep for EVERY screen that reads it -- one was not enough, twice
                        # in one day.
                        if m.get("resolver"):
                            continue
                        src, name = m.get("inCustomResource") or "", m.get("inPath")
                        # IS THIS A PATH PARAMETER? Decidable from the document:
                        # it is one iff `{name}` appears in this verb's own path.
                        # That matters because #421 restores a suppressed PATH
                        # parameter's spec property and nothing else -- so the
                        # suppression rule still applies to a mapping whose
                        # inPath names a request-BODY field.
                        #
                        # The previous commit dropped the rule for EVERY mapping
                        # on the strength of measuring exactly two, both path
                        # params, and /code-review caught the over-generalisation:
                        # with KNOWN_BROKEN emptied in the same change, a
                        # reintroduced body-field suppression would have read as
                        # a clean run.
                        in_path = ("{" + str(name) + "}") in (v.get("path") or "")
                        if src.startswith("spec."):
                            fld = src[5:]
                            # THE MAPPING-SUPPRESSION RULE IS GONE, and that is a
                            # measurement, not an assumption. It held under oasgen
                            # #419: declaring `inPath X <- spec.X` removed X's spec
                            # property, so the mapping deleted its own source. #421
                            # restores a path parameter's property -- as `required`
                            # -- and shipped in 0.52.0. Every mapping this screen
                            # examines is an `inPath` mapping, i.e. a path
                            # parameter, so #421 covers all of them and the rule has
                            # no remaining case.
                            #
                            # Measured 2026-11-07 on the served CRDs, which is the
                            # only rung that decides it:
                            #   nodepowers      node_id present=True required=True
                            #   nodeprovisions  node_id present=True required=True
                            #
                            # `excludedSpecFields` suppression is NOT affected and
                            # is still checked: that removes the property outright
                            # and no generator fix restores it.
                            if fld in excluded:
                                ok, why = False, "excluded"
                            elif not in_path and fld in mapped_any:
                                # Suppressed by its own declaration and NOT
                                # restored by #421, because it is not a path
                                # parameter of this verb.
                                ok, why = False, "mapping-suppressed (not a path parameter)"
                            else:
                                ok, why = True, ""
                        elif src.startswith("status."):
                            fld = src[7:]
                            ok = fld in status
                            why = "not in additionalStatusFields or identifiers"
                        else:
                            ok, why = False, "unrecognised source"
                        if not ok:
                            found.append((os.path.basename(f), name, src, why))
    return found, unresolved


# the file the fixtures write; findings are pinned against it exactly
SELFTEST_FILE = "restdefinition-selftest.yaml"

SELF_TEST_CASES = [
    # (name, restdefinition spec dict, must_be_reported)
    # NOTE both of these carry an explicit `path`. They did not, and the
    # sharpened rule rightly reported them: without `{node_id}` in the path a
    # mapping is not a path parameter, so #421 does not restore it. The fixtures
    # were underspecified, not the rule -- the real verbs are
    # `/v1/nodes/{node_id}/states/power`.
    ("path mapping from its own name is FINE under #421 (the old false alarm)",
     {"identifiers": ["node_id"],
      "verbsDescription": [{"action": "create", "method": "PUT",
                            "path": "/v1/nodes/{node_id}/states/power",
                            "requestFieldMapping":
                            [{"inPath": "node_id", "inCustomResource": "spec.node_id"}]}]},
     []),
    ("the same PATH mapping on two verbs is still fine, and fires nothing",
     {"identifiers": ["node_id"],
      "verbsDescription": [
          {"action": "create", "method": "PUT",
           "path": "/v1/nodes/{node_id}/states/power", "requestFieldMapping":
           [{"inPath": "node_id", "inCustomResource": "spec.node_id"}]},
          {"action": "update", "method": "PUT",
           "path": "/v1/nodes/{node_id}/states/power", "requestFieldMapping":
           [{"inPath": "node_id", "inCustomResource": "spec.node_id"}]}]},
     []),
    ("a BODY-field mapping suppressed by its own declaration -- MUST fire "
     "(#421 restores path params only, and `target` is not in this path)",
     {"verbsDescription": [{"action": "create", "method": "PUT",
                            "path": "/v1/nodes/{node_id}/states/power",
                            "requestFieldMapping": [
                                {"inPath": "node_id", "inCustomResource": "spec.node_id"},
                                {"inPath": "target", "inCustomResource": "spec.target"}]}]},
     [(SELFTEST_FILE, "target", "spec.target", "mapping-suppressed (not a path parameter)")]),
    ("the SAME excluded mapping on two verbs fires once, not twice -- covers the "
     "dedup display added for the power kind",
     {"excludedSpecFields": ["uuid"],
      "verbsDescription": [
          {"action": "get", "method": "GET", "path": "/v1/nodes/{uuid}",
           "requestFieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.uuid"}]},
          {"action": "delete", "method": "DELETE", "path": "/v1/nodes/{uuid}",
           "requestFieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.uuid"}]}]},
     [(SELFTEST_FILE, "uuid", "spec.uuid", "excluded")] * 2),
    ("excludedSpecFields really does remove the source -- MUST fire",
     {"excludedSpecFields": ["uuid"],
      "verbsDescription": [{"action": "get", "requestFieldMapping":
                            [{"inPath": "uuid", "inCustomResource": "spec.uuid"}]}]},
     [(SELFTEST_FILE, "uuid", "spec.uuid", "excluded")]),
    ("status source present in additionalStatusFields is FINE",
     {"additionalStatusFields": ["uuid"],
      "verbsDescription": [{"action": "get", "requestFieldMapping":
                            [{"inPath": "uuid", "inCustomResource": "status.uuid"}]}]},
     []),
    ("status source absent from additionalStatusFields -- MUST fire",
     {"additionalStatusFields": ["power_state"],
      "verbsDescription": [{"action": "get", "requestFieldMapping":
                            [{"inPath": "uuid", "inCustomResource": "status.uuid"}]}]},
     [(SELFTEST_FILE, "uuid", "status.uuid", "not in additionalStatusFields or identifiers")]),
    ("status source satisfied by identifiers is FINE",
     {"identifiers": ["name"],
      "verbsDescription": [{"action": "get", "requestFieldMapping":
                            [{"inPath": "ident", "inCustomResource": "status.name"}]}]},
     []),
    ("an unrecognised source -- MUST fire",
     {"verbsDescription": [{"action": "get", "requestFieldMapping":
                            [{"inPath": "x", "inCustomResource": "metadata.name"}]}]},
     [(SELFTEST_FILE, "x", "metadata.name", "unrecognised source")]),
    # ---- the CURRENT field (`fieldMapping`), not only the deprecated one. Every case above
    # sets requestFieldMapping, so a screen that read only that field passed them all.
    ("the CURRENT field: a BODY-field mapping suppressed by its own declaration fires",
     {"verbsDescription": [{"action": "create", "method": "PUT",
                            "path": "/v1/nodes/{node_id}/states/power",
                            "fieldMapping": [
                                {"inPath": "target", "inCustomResource": "spec.target"}]}]},
     [(SELFTEST_FILE, "target", "spec.target", "mapping-suppressed (not a path parameter)")]),
    ("suppression is computed ACROSS both fields: a body mapping on one field, "
     "its twin on the other",
     {"verbsDescription": [
         {"action": "create", "method": "PUT", "path": "/v1/x/{id}",
          "requestFieldMapping": [{"inPath": "target", "inCustomResource": "spec.target"}]},
         {"action": "update", "method": "PUT", "path": "/v1/x/{id}",
          "fieldMapping": [{"inPath": "mode", "inCustomResource": "spec.target"}]}]},
     [(SELFTEST_FILE, "target", "spec.target", "mapping-suppressed (not a path parameter)"),
      (SELFTEST_FILE, "mode", "spec.target", "mapping-suppressed (not a path parameter)")]),
    # ---- a RESOLVER supplies its own value: skipped even though it carries no source.
    ("a resolver mapping with no inCustomResource is skipped, not 'unrecognised source'",
     {"verbsDescription": [{"action": "get", "method": "GET", "path": "/v1/nodes/{uuid}",
                            "fieldMapping": [{"inPath": "uuid", "resolver": {"name": "r"}}]}]},
     []),
    # ---- mapped_any only counts mappings that have a source. B (no source) must NOT make
    # `b` count as mapping-suppressed for A, which reads spec.b. B itself is unrecognised.
    ("a sourceless mapping does not suppress the field another mapping reads",
     {"verbsDescription": [{"action": "get", "method": "GET", "path": "/v1/x/{id}",
                            "requestFieldMapping": [
                                {"inPath": "a", "inCustomResource": "spec.b"},
                                {"inPath": "b"}]}]},
     [(SELFTEST_FILE, "b", "", "unrecognised source")]),
    # ---- an `inPath` that is a path param is in_path; one that merely CONTAINS the name is not
    ("a mapping whose inPath names a param of ANOTHER verb's path is not a path param here",
     {"verbsDescription": [
         {"action": "get", "method": "GET", "path": "/v1/x/{uuid}",
          "requestFieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.uuid"}]},
         {"action": "create", "method": "POST", "path": "/v1/x",
          "requestFieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.uuid"}]}]},
     [(SELFTEST_FILE, "uuid", "spec.uuid", "mapping-suppressed (not a path parameter)")]),
]


def self_test():
    """Prove the screen fires on input it builds itself.

    The three other screens in this repo have one of these; this was the only
    one without, and it used a hand-maintained KNOWN_BROKEN list instead. That
    list rotted into a false alarm -- see the module docstring.
    """
    import shutil
    import tempfile
    fails = 0
    for name, resource, must_fire in SELF_TEST_CASES:
        root = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(root, "manifests"))
            os.makedirs(os.path.join(root, "oas"))
            # oas_for() maps configmap://ns/<base>-oas/ -> oas/<base>.yaml
            open(os.path.join(root, "oas", "selftest.yaml"), "w").write("openapi: 3.0.0\n")
            doc = {"apiVersion": "ogen.krateo.io/v1alpha1", "kind": "RestDefinition",
                   "spec": {"oasPath": "configmap://ns/selftest-oas/x.yaml",
                            "resource": dict({"kind": "SelfTest"}, **resource)}}
            with open(os.path.join(root, "manifests", "restdefinition-selftest.yaml"), "w") as fh:
                yaml.safe_dump(doc, fh)
            found, unresolved = audit(root)
            # EXACT findings (file, inPath, source, why), in order. A bool would pass for
            # the wrong reason: an unrelated rule could start firing and the arm stay green.
            if found != must_fire:
                if bool(found) == bool(must_fire):
                    print(f"  FAIL  {name}: right exit, wrong reason -- expected {must_fire}, "
                          f"got {found}")
                else:
                    print(f"  FAIL  {name}: wrong exit -- expected {must_fire}, got {found}")
                fails += 1
            # the dedupe case additionally asserts the COUNT
            if "fires once, not twice" in name:
                raw = len(found)
                uniq = len({(f, n, s) for f, n, s, _ in found})
                if not (raw == 2 and uniq == 1):
                    print(f"  FAIL  {name}: expected 2 raw findings deduping to 1, "
                          f"got raw={raw} uniq={uniq} {found}")
                    fails += 1
        finally:
            shutil.rmtree(root, ignore_errors=True)
    # VOID ARM. An unresolved OAS must make the verdict VOID rather than PASS.
    # Added 2026-11-17 with the behaviour it tests: until then `unresolved` was
    # warn-only, so deleting the warning was invisible to this self-test -- a
    # mutation proved exactly that, and correctly, since no verdict depended on
    # it. Testing the VOID path is what makes the warning load-bearing.
    import tempfile as _tf
    cases_total = len(SELF_TEST_CASES) + 1
    extra = [0]
    with _tf.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "manifests"), exist_ok=True)
        with open(os.path.join(td, "manifests", "restdefinition-ghost.yaml"), "w") as fh:
            fh.write(
                "apiVersion: ogen.krateo.io/v1alpha1\nkind: RestDefinition\n"
                "metadata:\n  name: ghost\n  namespace: openstack\n"
                "spec:\n  oasPath: configmap://openstack/nope/does-not-exist.yaml\n"
                "  resourceGroup: g.ogen.krateo.io\n  resource:\n    kind: Ghost\n"
                "    identifiers:\n      - name\n"
                "    verbsDescription:\n      - action: findby\n"
                "        method: GET\n        path: /v1/ghosts\n")
        _found, _unresolved = audit(td)
        _rc = main(td)
        # Assert the VERDICT, not merely that a list got populated. An arm that
        # checks detection would survive deleting the `return 2` -- which is the
        # same trap as asserting "some problem" instead of WHICH problem.
        if not _unresolved:
            fails += 1
            print("  FAIL  an unreferenceable OAS did not register as unresolved, so the "
                  "VOID path can never be reached")
        elif _rc != 2:
            fails += 1
            print(f"  FAIL  an unresolved OAS returned {_rc}, not 2 (VOID). A run that "
                  f"skipped a document must not read as a pass")
        else:
            print("  ok    an unresolved OAS -> VOID (exit 2), not a pass")

    fails += extra_arms()
    print(f"  self-test: {cases_total + EXTRA_ARMS[0]} cases, {fails} failure(s)")
    return 1 if fails else 0


def _flag_arms(arm, summary_re):
    """The mode-flag rules had NO arm: `check-screen-flags.py` reads this file's SOURCE, and
    measured 2026-12-06 it stays green when `if _unknown:` is mutated to
    `if False and (_unknown):` -- the text of the guard is still there. So the behaviour is
    run here, in a child process. CSCREEN_ST_NESTED stops the child that runs the
    self-test from spawning children of its own."""
    import re
    import subprocess
    if os.environ.get("CSCREEN_ST_NESTED"):
        return
    me = os.path.abspath(__file__)
    env = dict(os.environ, CSCREEN_ST_NESTED="1")

    def run_child(args):
        r = subprocess.run([sys.executable, "-I", me] + args, capture_output=True, text=True, env=env)
        return r.returncode, r.stdout.split("\n"), r.stderr.split("\n")

    for bad in ("--bogus", "--selftset"):
        rc, out, err = run_child([bad])
        want = "refusing unrecognised argument(s): " + bad
        if rc == 64 and want in err:
            arm("flag: %s is refused, rc 64" % bad, True)
        elif rc == 64:
            arm("flag: %s is refused, rc 64" % bad, False,
                "right exit, wrong reason: no line %r in stderr %r" % (want, err))
        else:
            arm("flag: %s is refused, rc 64" % bad, False,
                "wrong exit: rc=%s (a typo must not run the other mode)" % rc)
    for spelling in ("--self-test", "--selftest"):
        rc, out, err = run_child([spelling])
        ran = [l for l in out if re.match(summary_re, l)]
        if rc == 0 and len(ran) == 1:
            arm("flag: %s runs the self-test" % spelling, True)
        elif rc == 0:
            arm("flag: %s runs the self-test" % spelling, False,
                "right exit, wrong reason: no self-test summary line in %r" % ([l for l in out if l][-2:],))
        else:
            arm("flag: %s runs the self-test" % spelling, False, "wrong exit: rc=%s" % rc)


EXTRA_ARMS = [0]


def extra_arms():
    """Rules that had no arm: oas_for's three outcomes, foreign documents, and every
    verdict main() can reach (NEW -> 1, KNOWN_BROKEN tag/OK/SCREEN BROKEN, dedupe display).
    Each asserts an exact line AND the exit code."""
    import contextlib
    import io
    import shutil
    import tempfile
    fails = 0

    def arm(name, cond, detail=""):
        nonlocal fails
        EXTRA_ARMS[0] += 1
        if not cond:
            fails += 1
            print(f"  FAIL  {name}: {detail}")

    def tree(manifest_text, oas=("selftest.yaml",)):
        root = tempfile.mkdtemp()
        os.makedirs(os.path.join(root, "manifests"))
        os.makedirs(os.path.join(root, "oas"))
        for o in oas:
            open(os.path.join(root, "oas", o), "w").write("openapi: 3.0.0\n")
        open(os.path.join(root, "manifests", SELFTEST_FILE), "w").write(manifest_text)
        return root

    def rd(oaspath="configmap://ns/selftest-oas/x.yaml", verbs=None, extra_res=""):
        verbs = verbs if verbs is not None else (
            "      - action: get\n        method: GET\n        path: /v1/x/{uuid}\n"
            "        requestFieldMapping:\n"
            "          - inPath: uuid\n            inCustomResource: spec.uuid\n")
        return ("apiVersion: ogen.krateo.io/v1alpha1\nkind: RestDefinition\nspec:\n"
                f"  oasPath: {oaspath}\n  resource:\n    kind: SelfTest\n{extra_res}"
                f"    verbsDescription:\n{verbs}")

    def run_main(root):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(root)
        return rc, buf.getvalue().split("\n")

    roots = []
    try:
        # oas_for: a configmap name WITHOUT the -oas suffix still resolves (base == name)
        r = tree(rd(oaspath="configmap://ns/selftest/x.yaml")); roots.append(r)
        found, unres = audit(r)
        arm("oasPath without the -oas suffix resolves to oas/<name>.yaml",
            unres == [] and found == [], f"unresolved={unres} found={found}")
        # oas_for: not a configmap URL at all -> unresolved, VOID, not a skipped pass
        r = tree(rd(oaspath="https://example.invalid/x.yaml")); roots.append(r)
        found, unres = audit(r)
        arm("a non-configmap oasPath is unresolved", unres == [SELFTEST_FILE], f"{unres}")
        rc, out = run_main(r)
        arm("main: unresolved OAS prints the per-document VOID line and exits 2",
            rc == 2 and f"  VOID {SELFTEST_FILE}: OAS document not resolved -- not audited, "
            "not cleared" in out and "  VOID: 1 OAS document(s) could not be resolved, so this" in out,
            f"rc={rc} {out}")
        # oas_for: names a configmap whose file does not exist
        r = tree(rd(oaspath="configmap://ns/other-oas/x.yaml")); roots.append(r)
        found, unres = audit(r)
        arm("a configmap whose oas/<name>.yaml is missing is unresolved",
            unres == [SELFTEST_FILE], f"{unres}")

        # foreign documents in a restdefinition-*.yaml are not audited and do not crash
        r = tree("---\n---\nkind: ConfigMap\nmetadata:\n  name: x\n---\n"
                 + rd(verbs="      - action: get\n        method: GET\n        path: /v1/x\n"))
        roots.append(r)
        found, unres = audit(r)
        arm("empty and non-RestDefinition documents are skipped",
            found == [] and unres == [], f"found={found} unresolved={unres}")

        # a verb with no mappings at all: nothing to find
        r = tree(rd(verbs="      - action: get\n        method: GET\n        path: /v1/x\n"))
        roots.append(r)
        arm("a verb with no mappings yields no finding", audit(r) == ([], []), f"{audit(r)}")

        # main(): the three verdicts, with exact lines
        bad = rd(verbs="      - action: get\n        method: GET\n        path: /v1/x\n"
                       "        requestFieldMapping:\n"
                       "          - inPath: x\n            inCustomResource: metadata.name\n")
        r = tree(bad); roots.append(r)
        rc, out = run_main(r)
        arm("main: a new broken mapping -> rc 1, tagged NEW, exact line",
            rc == 1 and "  *** NEW ***    restdefinition-selftest.yaml: x <- metadata.name  "
            "(unrecognised source)" in out
            and "  1 NEW broken mapping(s) -- a mapping whose source does not exist" in out
            and not any(l.startswith("  OK:") for l in out), f"rc={rc} {out}")
        twice = rd(verbs="      - action: get\n        method: GET\n        path: /v1/x\n"
                         "        requestFieldMapping:\n          - inPath: x\n"
                         "            inCustomResource: metadata.name\n"
                         "      - action: delete\n        method: DELETE\n        path: /v1/x\n"
                         "        requestFieldMapping:\n          - inPath: x\n"
                         "            inCustomResource: metadata.name\n")
        r = tree(twice); roots.append(r)
        rc, out = run_main(r)
        arm("main: the same broken mapping on two verbs prints ONCE, with '(on 2 verbs)'",
            rc == 1 and sum(1 for l in out if "x <- metadata.name" in l) == 1
            and "  *** NEW ***    restdefinition-selftest.yaml: x <- metadata.name  "
                "(unrecognised source)  (on 2 verbs)" in out, f"rc={rc} {out}")
        # clean tree with an empty KNOWN_BROKEN
        ok_ = rd(); r = tree(ok_); roots.append(r)
        # the default rd() is a path mapping from spec.uuid with {uuid} in the path: fine
        rc, out = run_main(r)
        arm("main: clean tree -> rc 0 and the exact OK line",
            rc == 0 and "  OK: no mapping reads from a field that does not exist "
            "(0 reported, 0 unexpected)." in out, f"rc={rc} {out}")
        # KNOWN_BROKEN populated: the `known` tag, the OK-exactly line, and SCREEN BROKEN.
        saved = set(KNOWN_BROKEN)
        try:
            r = tree(bad); roots.append(r)
            KNOWN_BROKEN.clear()
            KNOWN_BROKEN.add((SELFTEST_FILE, "x", "metadata.name"))
            rc, out = run_main(r)
            arm("main: a KNOWN_BROKEN mapping is tagged 'known', rc 0, exact OK line",
                rc == 0 and "  known          restdefinition-selftest.yaml: x <- metadata.name  "
                "(unrecognised source)" in out
                and "  OK: exactly the 1 known mappings, nothing new." in out
                and "  *** NEW ***" not in "\n".join(out), f"rc={rc} {out}")
            r = tree(rd()); roots.append(r)
            rc, out = run_main(r)
            arm("main: a KNOWN_BROKEN entry that stops being reported -> SCREEN BROKEN, rc 2",
                rc == 2 and "\n  SCREEN BROKEN: expected to find "
                "[('restdefinition-selftest.yaml', 'x', 'metadata.name')] and did not." in
                "\n".join(out) and not any(l.startswith("  OK:") for l in out), f"rc={rc} {out}")
        finally:
            KNOWN_BROKEN.clear()
            KNOWN_BROKEN.update(saved)
    finally:
        for r in roots:
            shutil.rmtree(r, ignore_errors=True)
    _flag_arms(arm, r"^  self-test: \d+ cases, 0 failure\(s\)$")
    return fails


def main(root="."):
    # NOTE: no --self-test dispatch here. The VOID arm calls main() directly and
    # the flag is still in sys.argv, so dispatching here recursed until the stack
    # ran out. The entry point below decides which to run.
    found, unresolved = audit(root)
    # Deduped for display. It used to print one line per VERB while the summary
    # counted a deduped SET, so power -- which carries the same mapping on create
    # and update -- printed twice under a summary saying "exactly the 2 known".
    seen = {}
    for f, name, src, why in found:
        seen.setdefault((f, name, src), [why, 0])[1] += 1
    for (f, name, src), (why, n) in sorted(seen.items()):
        tag = "known" if (f, name, src) in KNOWN_BROKEN else "*** NEW ***"
        on = f"  (on {n} verbs)" if n > 1 else ""
        print(f"  {tag:14} {f}: {name} <- {src}  ({why}){on}")

    # VOID BEFORE PASS. An OAS this screen could not resolve is a document it did
    # not audit, and a verdict over a corpus you did not fully read is not a pass.
    # This printed "not audited, not cleared" as a WARNING that did not touch the
    # exit code until 2026-11-17 -- so the screen could return 0 having skipped a
    # document, which is the exact shape docs call out elsewhere in this repo.
    # Exit 2 (VOID), not 1, because nothing is known to be WRONG: the screen is
    # reporting that it could not look.
    if unresolved:
        for f in unresolved:
            print(f"  VOID {f}: OAS document not resolved -- not audited, not cleared")
        print(f"\n  VOID: {len(unresolved)} OAS document(s) could not be resolved, so this")
        print("  run did not audit the whole corpus. That is not a pass. Fix the")
        print("  reference (or the ConfigMap path) and re-run.")
        return 2

    got = {(f, n, s) for f, n, s, _ in found}
    new = got - KNOWN_BROKEN
    missing = KNOWN_BROKEN - got

    if missing:
        print(f"\n  SCREEN BROKEN: expected to find {sorted(missing)} and did not.")
        print("  KNOWN_BROKEN is non-empty, so something listed there stopped being")
        print("  reported. Either it was genuinely fixed -- remove it, having")
        print("  MEASURED the served CRD rather than inferring from a version -- or")
        print("  the audit stopped working. Run --self-test to tell which.")
        return 2
    if new:
        print(f"\n  {len(new)} NEW broken mapping(s) -- a mapping whose source does not exist")
        print("  resolves to nothing at request time and the call goes out malformed.")
        return 1
    if KNOWN_BROKEN:
        print(f"\n  OK: exactly the {len(KNOWN_BROKEN)} known mappings, nothing new.")
    else:
        print(f"\n  OK: no mapping reads from a field that does not exist "
              f"({len(seen)} reported, 0 unexpected).")
        print("  KNOWN_BROKEN is empty on purpose: --self-test is what makes this")
        print("  clean run meaningful. See the docstring.")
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
    sys.exit(self_test() if _WANT_SELFTEST else main())
