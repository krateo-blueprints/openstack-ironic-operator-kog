#!/usr/bin/env python3
"""tests/properties-inspection/*.yaml pins what `status.properties` really looks like.

`properties` is listed WHOLESALE in additionalStatusFields of
manifests/restdefinition-node.yaml, so the CR mirrors whatever Ironic holds. Nothing
pinned the shape, so a consumer could assume one real output does not have. The fixture
is measured, and this screen holds it to the three facts it exists for:

  1. `properties` is a FLAT map of string -> string.
  2. `inspection_finished_at` is RFC3339 with a numeric offset (`+00:00`), NOT `Z`.
  3. An inspected node at rest reads Ready=True/Available (the KOG CR, not the parent).

It also requires the fixture to carry its measurement date and provenance and to DECLARE
that it cannot exercise multi-key properties (emulated BMC), and requires that
`properties` is still surfaced wholesale -- if the manifest stops listing it, the fixture
describes a field the CR no longer carries.

THREE OUTCOMES. Exit 0 pass, 1 finding, 2 VOID (cannot measure: fixture or manifest
missing or unparseable). Missing PyYAML exits 3, never 1: an unavailable instrument must
not read as a finding.
"""
import copy
import glob
import os
import re
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("check-properties-fixture: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

MANIFEST = "manifests/restdefinition-node.yaml"
FIXTURES = "tests/properties-inspection/*.yaml"
OFFSET_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?[+-]\d{2}:\d{2}$")
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def findings_for(doc):
    """Findings for one parsed fixture; [] means it holds. ValueError if unreadable."""
    if not isinstance(doc, dict) or not isinstance(doc.get("status"), dict):
        raise ValueError("no `status` mapping")
    f = []
    st = doc["status"]
    props = st.get("properties")
    # fact 1
    if not isinstance(props, dict) or not props:
        f.append("properties is not a non-empty mapping")
    else:
        for k, v in props.items():
            if not isinstance(k, str) or not isinstance(v, str):
                f.append("properties is not flat string->string at %r: %r" % (k, v))
    # fact 2 (a trailing Z cannot match the numeric-offset pattern)
    ts = st.get("inspection_finished_at")
    if not isinstance(ts, str) or not OFFSET_TS.match(ts):
        f.append("inspection_finished_at %r is not RFC3339 with a numeric offset" % (ts,))
    # fact 3
    ready = [c for c in st.get("conditions") or []
             if isinstance(c, dict) and c.get("type") == "Ready"]
    if len(ready) != 1 or ready[0].get("status") != "True" or ready[0].get("reason") != "Available":
        f.append("Ready condition is not exactly one True/Available")
    # provenance + scope limit
    m = doc.get("measurement") or {}
    if not DATE.match(str(m.get("date", ""))) or not DATE.match(str(m.get("inspected_on", ""))):
        f.append("measurement.date / inspected_on missing or not YYYY-MM-DD")
    for k in ("lab", "bmc", "node"):
        if not m.get(k):
            f.append("measurement.%s missing" % k)
    sl = doc.get("scope_limit") or {}
    if sl.get("exercises_multi_key_properties") is not False:
        f.append("scope_limit.exercises_multi_key_properties must be false")
    if not re.search(r"cannot exercise multi-key", str(sl.get("statement", ""))):
        f.append("scope_limit.statement does not say it cannot exercise multi-key properties")
    if isinstance(props, dict) and len(props) > 1:
        f.append("multi-key properties in an emulator-sourced fixture: provenance mismatch")
    return f


def surfaced_wholesale(manifest_text):
    d = yaml.safe_load(manifest_text)
    return "properties" in d["spec"]["resource"]["additionalStatusFields"]


def run(root):
    paths = sorted(glob.glob(os.path.join(root, FIXTURES)))
    if not paths:
        print("VOID: no fixture matches %s" % FIXTURES)
        return 2
    try:
        with open(os.path.join(root, MANIFEST), encoding="utf-8") as fh:
            wholesale = surfaced_wholesale(fh.read())
    except (OSError, KeyError, TypeError, yaml.YAMLError) as e:
        print("VOID: cannot read additionalStatusFields from %s (%s)" % (MANIFEST, e))
        return 2
    bad = []
    for p in paths:
        try:
            with open(p, encoding="utf-8") as fh:
                doc = yaml.safe_load(fh)
            bad += ["%s: %s" % (os.path.basename(p), x) for x in findings_for(doc)]
        except (OSError, ValueError, yaml.YAMLError) as e:
            print("VOID: %s unreadable (%s)" % (p, e))
            return 2
    if not wholesale:
        bad.append("%s no longer lists `properties` in additionalStatusFields" % MANIFEST)
    for b in bad:
        print("FINDING: " + b)
    print("check-properties-fixture: %d fixture(s), %d finding(s)" % (len(paths), len(bad)))
    return 1 if bad else 0


def selftest_exit(fails):
    """A failed self-test exits 1, like the other screens' self-tests, never 2: 2 is the
    VOID code ("nothing to observe"), and a broken screen is a different fact (#231)."""
    return 1 if fails else 0


def self_test(root):
    import contextlib
    import io

    paths = sorted(glob.glob(os.path.join(root, FIXTURES)))
    if not paths:
        # No fixture means no negative control to mutate. That is a VOID of the INSTRUMENT,
        # reported as one (exit 2), not an IndexError traceback (exit 1 = "findings").
        print("VOID: no fixture matches %s, so the self-test has nothing to mutate" % FIXTURES)
        sys.exit(2)
    with open(paths[0], encoding="utf-8") as fh:
        good = yaml.safe_load(fh)
    with open(os.path.join(root, MANIFEST), encoding="utf-8") as fh:
        good_manifest = fh.read()
    n = 0
    fails = 0

    def check(label, ok):
        nonlocal n, fails
        n += 1
        fails += 0 if ok else 1
        print("  %s %s" % ("ok  " if ok else "FAIL", label))

    def case(label, fn, want):
        """want is None (must be clean) or the EXACT finding this mutation must produce.

        Membership of the whole finding, not `bool(findings)`: a mutation that trips some
        OTHER rule would otherwise pass as 'right exit, wrong reason'.
        """
        d = copy.deepcopy(good)
        fn(d)
        got = findings_for(d)
        if want is None:
            check("%s -> clean" % label, got == [])
        elif want in got:
            check("%s -> %r" % (label, want), True)
        else:
            check("%s -> WRONG REASON: wanted %r, got %r" % (label, want, got), False)

    def tree(fixture_text=None, manifest_text=None, fixture=True, manifest=True):
        t = tempfile.mkdtemp()
        if fixture:
            os.makedirs(os.path.join(t, os.path.dirname(FIXTURES)))
            with open(os.path.join(t, FIXTURES.replace("*", "probe")), "w", encoding="utf-8") as fh:
                fh.write(fixture_text if fixture_text is not None else yaml.safe_dump(good))
        if manifest:
            os.makedirs(os.path.join(t, os.path.dirname(MANIFEST)))
            with open(os.path.join(t, MANIFEST), "w", encoding="utf-8") as fh:
                fh.write(manifest_text if manifest_text is not None else good_manifest)
        return t

    def run_case(label, want_rc, want_line, **kw):
        """Drive run() end to end on a planted tree: exit code AND the reason text in a line."""
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run(tree(**kw))
        lines = buf.getvalue().splitlines()
        ok = rc == want_rc and any(want_line in l for l in lines)
        check("%s -> rc=%d (want %d) line %r" % (label, rc, want_rc, want_line), ok)
        if not ok:
            print("       output was: %r" % lines)

    case("measured fixture (negative control)", lambda d: None, None)
    case("nested properties value", lambda d: d["status"]["properties"].update(cpus={"n": 4}),
         "properties is not flat string->string at 'cpus': {'n': 4}")
    case("non-string properties value", lambda d: d["status"]["properties"].update(cpus=4),
         "properties is not flat string->string at 'cpus': 4")
    case("empty properties", lambda d: d["status"].update(properties={}),
         "properties is not a non-empty mapping")
    case("Z-suffixed timestamp",
         lambda d: d["status"].update(inspection_finished_at="2026-11-10T16:15:34Z"),
         "inspection_finished_at '2026-11-10T16:15:34Z' is not RFC3339 with a numeric offset")
    case("Ready=False/Creating (the parent's reading)",
         lambda d: d["status"].update(
             conditions=[{"type": "Ready", "status": "False", "reason": "Creating"}]),
         "Ready condition is not exactly one True/Available")
    case("Ready=True but wrong reason",
         lambda d: d["status"].update(
             conditions=[{"type": "Ready", "status": "True", "reason": "Creating"}]),
         "Ready condition is not exactly one True/Available")
    case("two Ready conditions",
         lambda d: d["status"].update(conditions=[
             {"type": "Ready", "status": "True", "reason": "Available"},
             {"type": "Ready", "status": "True", "reason": "Available"}]),
         "Ready condition is not exactly one True/Available")
    case("scope limit claims multi-key coverage",
         lambda d: d["scope_limit"].update(exercises_multi_key_properties=True),
         "scope_limit.exercises_multi_key_properties must be false")
    case("scope statement removed", lambda d: d["scope_limit"].update(statement=""),
         "scope_limit.statement does not say it cannot exercise multi-key properties")
    case("measurement date removed", lambda d: d["measurement"].pop("date"),
         "measurement.date / inspected_on missing or not YYYY-MM-DD")
    case("measurement lab removed", lambda d: d["measurement"].pop("lab"),
         "measurement.lab missing")
    case("second key smuggled into an emulator fixture",
         lambda d: d["status"]["properties"].update(memory_mb="4096"),
         "multi-key properties in an emulator-sourced fixture: provenance mismatch")
    check("manifest arm: properties absent -> not wholesale",
          not surfaced_wholesale("spec:\n  resource:\n    additionalStatusFields: [uuid]\n")
          and surfaced_wholesale(
              "spec:\n  resource:\n    additionalStatusFields: [uuid, properties]\n"))

    # run() end to end. The POSITIVE control first: a planted tree built from the measured
    # fixture and the real manifest must PASS, or every arm below is measuring a broken tree.
    run_case("run(): measured fixture + real manifest (positive control)", 0,
             "check-properties-fixture: 1 fixture(s), 0 finding(s)")
    run_case("run(): manifest stops listing properties -> FINDING", 1,
             "FINDING: %s no longer lists `properties` in additionalStatusFields" % MANIFEST,
             manifest_text="spec:\n  resource:\n    additionalStatusFields: [uuid]\n")
    bad = copy.deepcopy(good)
    bad["status"]["inspection_finished_at"] = "2026-11-10T16:15:34Z"
    run_case("run(): a bad fixture surfaces as a FINDING line, not a pass", 1,
             "FINDING: probe.yaml: inspection_finished_at '2026-11-10T16:15:34Z' is not "
             "RFC3339 with a numeric offset", fixture_text=yaml.safe_dump(bad))
    # VOID arms, each for ITS OWN reason, and none of them exit 1.
    run_case("VOID: no fixture", 2, "VOID: no fixture matches %s" % FIXTURES, fixture=False)
    run_case("VOID: manifest missing", 2, "VOID: cannot read additionalStatusFields from %s" % MANIFEST,
             manifest=False)
    run_case("VOID: manifest has no additionalStatusFields", 2,
             "VOID: cannot read additionalStatusFields from %s" % MANIFEST,
             manifest_text="spec:\n  resource: {}\n")
    run_case("VOID: fixture is not YAML", 2, "unreadable (while parsing",
             fixture_text="status: [unclosed\n")
    run_case("VOID: fixture has no status mapping", 2, "unreadable (no `status` mapping)",
             fixture_text="measurement: {}\n")
    # The exit codes themselves (#231): a failed self-test and a VOID must not collapse.
    check("a failed self-test exits 1, not the VOID code 2", selftest_exit(1) == 1)
    check("a passing self-test exits 0", selftest_exit(0) == 0)
    if fails:
        print("SELF-TEST FAILED")
    else:
        print("SELF-TEST: %d/%d assertions passed" % (n, n))
    sys.exit(selftest_exit(fails))


_WANT_SELFTEST = False

if __name__ == "__main__":
    # Both spellings accepted, anything else REFUSED (see check-screen-flags.py).
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.exit(64)
    _WANT_SELFTEST = bool(_ALLOWED & set(sys.argv[1:]))
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    if _WANT_SELFTEST:
        self_test(root)
    sys.exit(run(root))
