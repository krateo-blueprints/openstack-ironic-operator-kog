#!/usr/bin/env python3
"""Screen create-body schemas for the plumbing v1.26.x defaulting predicate.

PREDICATE (from oasgen, who is holding a plumbing v1.14.2 -> v1.26.x bump):
an OPTIONAL object property -- not named in its parent's `required` -- that has
a REACHABLE DEFAULTED DESCENDANT, and itself declares NO required properties.

At v1.26.1 such a parent gains `default: {}` in the generated CRD; at v1.14.2 it
gets nothing. The apiserver applies defaults on READ from etcd, so after a
re-render an existing CR would show that object with no user edit -- and rdc
sends top-level spec values whole, so the next reconcile could put a stanza on
the wire that nobody authored. It would land at the next re-render rather than at
the upgrade, so cause and symptom are separated by the #453 regeneration gap.

A zero here is only worth having with a control, so --self-test builds three
schemas that MUST trip it and two that must NOT, and the real scan refuses to
report unless the control passes. Four instances today of a setup that could not
produce the state it tested; this screen will not be the fifth.
"""
import glob
import json
import os
import re
import signal
import sys
import tempfile
import shutil
import io
import contextlib

try:
    import yaml
except ImportError:
    # A missing dependency measured NOTHING. Exit 3 rather than letting the traceback
    # exit 1, which in this screen family means "findings exist" -- an unavailable
    # instrument must never be indistinguishable from a result.
    print("check-defaulted-optional-objects: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


COMPOSE = ("allOf", "anyOf", "oneOf")


def members(node, root):
    """node itself plus every composition member, each $ref-resolved.

    The composition keywords are why the FIRST version of this screen was wrong,
    and the fault was not that I forgot them -- it is that both of my controls
    used inline `properties`, because both came from my own model of the shape.
    A control drawn from your own model tests the implementation against the
    model, not against the world. The field shape, reported by the aruba fleet,
    is `allOf: [{$ref: .../PropertiesDto}]` with `nullable: true` -- and a screen
    walking only `properties`/`items` reports 0 on it.
    """
    out = [node]
    for k in COMPOSE:
        for m in (node.get(k) or []):
            md = deref(m, root)
            if isinstance(md, dict):
                out.append(md)
                out.extend(members(md, root)[1:])
    return out


def merged_props(node, root):
    """properties and required unioned across node + its composition members."""
    props, req = {}, set()
    for m in members(node, root):
        props.update(m.get("properties") or {})
        req |= set(m.get("required") or [])
    return props, req


def deref(node, root, seen=None):
    seen = seen or set()
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        if ref in seen:
            return {}
        seen.add(ref)
        if not ref.startswith("#/"):
            return {}
        cur = root
        for part in ref[2:].split("/"):
            cur = (cur or {}).get(part) if isinstance(cur, dict) else None
            if cur is None:
                return {}
        node = cur
    return node if isinstance(node, dict) else {}


def has_defaulted_descendant(node, root, depth=0, seen=None):
    """True if any descendant (through properties/items/$ref) carries a default."""
    if depth > 24:
        return False
    seen = seen or set()
    # deref() returns a dict on every path, so no isinstance guard is needed here.
    # One used to sit here; it was unreachable, and a silent `return False` on a
    # non-dict would have reported "no defaults found" without having looked.
    node = deref(node, root)
    props, _ = merged_props(node, root)
    for name, sub in props.items():
        sub_d = deref(sub, root)
        if "default" in sub_d:
            return True
        key = id(sub_d)
        if key in seen:
            continue
        seen.add(key)
        if has_defaulted_descendant(sub_d, root, depth + 1, seen):
            return True
    items = node.get("items")
    if items is not None:
        it = deref(items, root)
        if "default" in it:
            return True
        if has_defaulted_descendant(it, root, depth + 1, seen):
            return True
    return False


def walk(node, root, path, parent_required, out, depth=0):
    if depth > 24:
        return
    # See the note in has_defaulted_descendant: deref() always returns a dict.
    node = deref(node, root)
    props, req = merged_props(node, root)
    for name, sub in props.items():
        sub_d = deref(sub, root)
        t = sub_d.get("type")
        sub_props, _ = merged_props(sub_d, root)
        is_obj = t == "object" or (t is None and bool(sub_props))
        here = f"{path}.{name}"
        if is_obj:
            optional = name not in req
            # MERGED required, not the node's own: a composition member can
            # supply `required`, and reading only sub_d["required"] misses it.
            # Caught by the field-shape control below, which is what controls
            # drawn from outside your own model are for.
            _, own_req_set = merged_props(sub_d, root)
            own_req = sorted(own_req_set)
            if optional and not own_req and has_defaulted_descendant(sub_d, root):
                out.append(here)
        walk(sub_d, root, here, req, out, depth + 1)


def create_bodies(doc):
    """(label, schema) for every create-ish request body in an OAS document."""
    found = []
    for p, item in (doc.get("paths") or {}).items():
        for verb, op in (item or {}).items():
            if verb not in ("post", "put", "patch"):
                continue
            content = ((op or {}).get("requestBody") or {}).get("content") or {}
            for ct, c in content.items():
                sc = c.get("schema")
                if sc:
                    found.append((f"{verb.upper()} {p} [{ct}]", sc))
    return found


def scan_doc(path):
    with open(path) as fh:
        doc = yaml.safe_load(fh)
    hits = []
    for label, sc in create_bodies(doc):
        out = []
        walk(sc, doc, "body", set(), out)
        for h in out:
            hits.append((label, h))
    return hits, len(create_bodies(doc))


SELF_TEST = [
    # (name, schema, must_trip)
    ("optional object, no own required, defaulted child", {
        "type": "object", "properties": {
            "outer": {"type": "object", "properties": {
                "inner": {"type": "string", "default": "x"}}}}}, True),
    ("optional object, defaulted GRANDchild", {
        "type": "object", "properties": {
            "outer": {"type": "object", "properties": {
                "mid": {"type": "object", "properties": {
                    "leaf": {"type": "integer", "default": 1}}}}}}}, True),
    ("optional object, defaulted child under items", {
        "type": "object", "properties": {
            "outer": {"type": "object", "properties": {
                "list": {"type": "array", "items": {"type": "object", "properties": {
                    "leaf": {"type": "string", "default": "y"}}}}}}}}, True),
    ("REQUIRED object with defaulted child -> must NOT trip", {
        "type": "object", "required": ["outer"], "properties": {
            "outer": {"type": "object", "properties": {
                "inner": {"type": "string", "default": "x"}}}}}, False),
    ("optional object WITH its own required -> must NOT trip", {
        "type": "object", "properties": {
            "outer": {"type": "object", "required": ["inner"], "properties": {
                "inner": {"type": "string", "default": "x"}}}}}, False),
    # Drawn from the field, not from my model: the aruba fleet's actual shape.
    # A screen walking only properties/items reports 0 on this.
    ("FIELD SHAPE: allOf+$ref, nullable, defaulted `default` property", {
        "type": "object",
        "properties": {
            "properties": {"allOf": [{"$ref": "#/components/schemas/PropertiesDto"}],
                           "nullable": True}},
        "components": {"schemas": {"PropertiesDto": {
            "type": "object",
            "properties": {"default": {"type": "boolean", "default": False}}}}},
    }, True),
    ("FIELD SHAPE but parent REQUIRED -> must NOT trip", {
        "type": "object", "required": ["properties"],
        "properties": {
            "properties": {"allOf": [{"$ref": "#/components/schemas/PropertiesDto"}]}},
        "components": {"schemas": {"PropertiesDto": {
            "type": "object",
            "properties": {"default": {"type": "boolean", "default": False}}}}},
    }, False),
    ("composition member supplies `required` -> must NOT trip", {
        "type": "object",
        "properties": {
            "outer": {"allOf": [{"$ref": "#/components/schemas/R"}]}},
        "components": {"schemas": {"R": {
            "type": "object", "required": ["inner"],
            "properties": {"inner": {"type": "string", "default": "x"}}}}},
    }, False),
    ("optional object, NO defaulted descendant -> must NOT trip", {
        "type": "object", "properties": {
            "outer": {"type": "object", "properties": {
                "inner": {"type": "string"}}}}}, False),
]


def _bounded(fn, seconds=5):
    """fn() or an exception. A guard that stops a loop is only shown to work if the loop
    without it ENDS the arm instead of hanging the suite."""
    def _alarm(*_):
        raise TimeoutError("did not terminate in %ds" % seconds)
    old = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(seconds)
    try:
        return fn()
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def _drive_main(**kw):
    """main(**kw) -> (rc, stdout lines)."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = main(**kw)
    return rc, buf.getvalue().split("\n")


def extra_arms():
    """Rules the table above does not reach. -> (total, [failure text])."""
    fails, n = [], 0

    def check(name, ok, detail=""):
        nonlocal n
        n += 1
        if not ok:
            fails.append(f"{name}{detail}")

    # deref: a $ref cycle must END (without the `seen` guard it loops forever)
    try:
        got = _bounded(lambda: deref({"$ref": "#/a"}, {"a": {"$ref": "#/a"}}))
        check("deref: a self-referential $ref resolves to {}", got == {}, f" got {got!r}")
    except Exception as e:
        check("deref: a self-referential $ref resolves to {}", False, f" raised {e!r}")
    # deref: only LOCAL refs. `xxa` is NOT a ref form, but with the guard removed its
    # [2:] slice would resolve to root['a'] -- so a surviving guard-less deref returns it.
    check("deref: a non-local $ref resolves to {}, never into root",
          deref({"$ref": "xxa"}, {"a": {"type": "object"}}) == {})
    check("deref: a dangling local $ref resolves to {}",
          deref({"$ref": "#/nope/x"}, {}) == {})

    # walk: a recursive schema must terminate (its depth cap is the ONLY guard here)
    cyc = {"type": "object",
           "properties": {"child": {"$ref": "#/definitions/N"}},
           "definitions": {"N": {"type": "object",
                                 "properties": {"child": {"$ref": "#/definitions/N"}}}}}
    out = []
    try:
        _bounded(lambda: walk(cyc, cyc, "body", set(), out))
        check("walk: a recursive schema terminates without a hit", out == [], f" got {out!r}")
    except BaseException as e:
        check("walk: a recursive schema terminates without a hit", False, f" raised {e!r}")

    # a default declared directly on array `items`
    out = []
    sc = {"type": "object", "properties": {"outer": {"type": "object", "properties": {
        "list": {"type": "array", "items": {"type": "string", "default": "y"}}}}}}
    walk(sc, sc, "body", set(), out)
    check("optional object whose array ITEMS carry a default -> trips",
          out == ["body.outer"], f" got {out!r}")

    # create_bodies: only post/put/patch, only content that has a schema
    schema = {"type": "object"}
    doc = {"paths": {"/x": {
        "get": {"requestBody": {"content": {"application/json": {"schema": schema}}}},
        "post": {"requestBody": {"content": {"application/json": {"schema": schema},
                                             "text/plain": {}}}}}}}
    check("create_bodies: GET is ignored and a content type with no schema is skipped",
          create_bodies(doc) == [("POST /x [application/json]", schema)],
          f" got {create_bodies(doc)!r}")

    # main(): the three outcomes, through the real printing path
    tmp = tempfile.mkdtemp(prefix="dop-selftest-")
    orig_mode = _WANT_SELFTEST       # main() reads it: the probes below set it themselves
    try:
        globals()["_WANT_SELFTEST"] = False

        def oas(name, body_schema):
            d = os.path.join(tmp, name)
            os.makedirs(d)
            with open(os.path.join(d, "x.yaml"), "w") as fh:
                yaml.safe_dump({"paths": {"/p": {"post": {"requestBody": {"content": {
                    "application/json": {"schema": body_schema}}}}}}}, fh)
            return d

        hit = oas("hit", SELF_TEST[0][1])
        clean = oas("clean", SELF_TEST[8][1])

        def expect(name, got, want_rc, must, absent=()):
            rc, lines = got
            if rc != want_rc:
                check(name, False, f" (wrong exit {rc}, want {want_rc})")
                return
            miss = [m for m in must if m not in lines]
            if miss:
                check(name, False, f" (right exit, WRONG reason: missing line {miss[0]!r})")
                return
            extra = [m for m in absent if m in lines]
            if extra:
                check(name, False, f" (right exit, WRONG reason: unexpected line {extra[0]!r})")
                return
            check(name, True)

        expect("main: a failing control refuses to report",
               _drive_main(oas_dir=clean, cases=[("must trip", {"type": "object"}, True)]),
               2, ["  CONTROL FAILED -- the scan below would be meaningless. Refusing."],
               absent=["  TOTAL matching the v1.26.x defaulting predicate: 0"])
        expect("main: a body matching the predicate -> exit 1, hit reported",
               _drive_main(oas_dir=hit, cases=SELF_TEST), 1,
               ["  *** x.yaml: 1 hit(s) across 1 request body/ies",
                "        POST /p [application/json]  ->  body.outer",
                "  TOTAL matching the v1.26.x defaulting predicate: 1"])
        expect("main: a clean oas dir -> exit 0, 'Zero' only with the control passing",
               _drive_main(oas_dir=clean, cases=SELF_TEST), 0,
               [f"  {'x.yaml':32} 0 hits (1 request body/ies scanned)",
                "  TOTAL matching the v1.26.x defaulting predicate: 0",
                "  Zero, with the control passing -- so the bump would add no `default: {}`"])
        globals()["_WANT_SELFTEST"] = True
        try:
            expect("main: --self-test mode does NOT scan oas/",
                   _drive_main(oas_dir=hit, cases=SELF_TEST), 0, [],
                   absent=["  TOTAL matching the v1.26.x defaulting predicate: 1"])
            rc, lines = _drive_main(oas_dir=hit,
                                    cases=[("must trip", {"type": "object"}, True)])
            check("main: --self-test mode fails when the control fails", rc == 2,
                  f" got rc={rc}")
        finally:
            globals()["_WANT_SELFTEST"] = False
        # the harness itself: a wrong want must be REPORTED, in the two distinct ways
        before = len(fails)
        expect("probe", (1, ["x"]), 0, [])
        expect("probe", (1, ["x"]), 1, ["y"])
        expect("probe", (1, ["x"]), 1, [], absent=["x"])
        got = fails[before:]
        del fails[before:]
        check("expect() reports wrong-exit, missing-line and unexpected-line distinctly",
              got == ["probe (wrong exit 1, want 0)",
                      "probe (right exit, WRONG reason: missing line 'y')",
                      "probe (right exit, WRONG reason: unexpected line 'x')"],
              f" got {got!r}")
    finally:
        globals()["_WANT_SELFTEST"] = orig_mode
        shutil.rmtree(tmp, ignore_errors=True)
    return n, fails


def self_test(cases=None):
    own = cases is None
    cases = SELF_TEST if own else cases
    fails = []
    for name, sc, must in cases:
        out = []
        walk(sc, sc, "body", set(), out)
        tripped = bool(out)
        if tripped != must:
            fails.append(f"{name}: tripped={tripped} expected={must}")
    total = len(cases)
    if own:
        # extra_arms() drives main() with EXPLICIT cases, so that nested self_test() is not
        # `own` and does not come back here.
        n, extra = extra_arms()
        total += n
        fails += extra
    for f in fails:
        print(f"    FAIL {f}")
    print(f"  self-test: {total} cases, {len(fails)} failure(s)")
    return not fails


def main(oas_dir=None, cases=None):
    if _WANT_SELFTEST:
        return 0 if self_test(cases) else 2
    if not self_test(cases):
        print("  CONTROL FAILED -- the scan below would be meaningless. Refusing.")
        return 2
    print()
    total_hits = 0
    for f in sorted(glob.glob(os.path.join(oas_dir or os.path.join(REPO, "oas"), "*.yaml"))):
        hits, nbodies = scan_doc(f)
        tag = os.path.basename(f)
        if hits:
            total_hits += len(hits)
            print(f"  *** {tag}: {len(hits)} hit(s) across {nbodies} request body/ies")
            for label, h in hits:
                print(f"        {label}  ->  {h}")
        else:
            print(f"  {tag:32} 0 hits ({nbodies} request body/ies scanned)")
    print(f"\n  TOTAL matching the v1.26.x defaulting predicate: {total_hits}")
    if total_hits == 0:
        print("  Zero, with the control passing -- so the bump would add no `default: {}`")
        print("  to any object in these create bodies.")
    return 1 if total_hits else 0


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
    sys.exit(main())
