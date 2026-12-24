#!/usr/bin/env python3
"""Does every kind's declared `identifiers` resolve against its findby RESPONSE ITEM?

WHY THIS SCREEN EXISTS. oasgen's isItemMatch resolves each declared identifier as a path
INSIDE a findby response item. An identifier the item does not carry can never match. Nothing
else in this repo looks at the response item: check-mapping-sources.py checks request-direction
sources, check-findby-reachability.py checks whether findby can fire at all, and
check-findby-resolves.py checks that the method+path exists. This one reads the item schema.

THE TRAP THIS DOCSTRING EXISTS TO NAME (it caught three sessions, and issue #211 was closed
invalid because of it). The exempted shape is findby + create + NO get + NO update. For it a
findby that can never match is the OPERATING MECHANISM: the kind's create (PUT
/v1/nodes/{node_id}/states/provision, its only effect) is dispatched exactly one way, Observe
reporting the resource ABSENT. Make findby match and Observe reports "exists and up to date":
every provision transition becomes a silent no-op and nodes stay at `enroll`. The "fix" of
lifting `.name` to `.node_id` was shipped and reverted TWICE (40bf2ed on 2026-11-07, 52ebe5d on
2026-11-11). Check F in check-restdefinition-shape.py enforces it.

THE WARNING THAT ARGUED FOR THE FIX IS ARCHIVED TEXT. manifests/restdefinition-provision.yaml
quotes a generator schemaWarning ("identifier node_id is absent from the items the findby
response carries ... will report not-found and the reconciler acts on not-found by CREATING" --
ARCHIVED, NO LONGER FIRES, see the next sentence). It was accurate when recorded. It was FIXED in oasgen 7fe27e4 (2026-11-13, first tagged
0.70.0, an isActionOnly guard) and DOES NOT FIRE at our pinned 1.8.3; the current generator's
replacement warning RECOMMENDS this shape, telling the author to declare identifiers the
findBy response does not carry. Both reverts predate the fix. A recorded verbatim warning
carries NO VERSION, so it keeps arguing, with a real diagnostic's authority, after the thing
that said it was corrected. That is what caught a third attempt, and it is why this screen
exists. THIS SCREEN MUST NOT PUSH ANYONE TOWARD THAT FIX, so it exempts the shape.

THE EXEMPTION IS KEYED ON SHAPE, NEVER ON A NAME: a kind declaring findby + create and NO get
and NO update is exempt (findby never matching is its operating mechanism). Give such a kind a
`get` or an `update` and the exemption STOPS APPLYING by itself and the screen starts
checking it -- at that point existence no longer depends on findby, the lift would be safe,
and its absence becomes a real finding. An allowlist keyed on `kind == "NodeProvision"` could
not do that. The self-test proves it by planting a `get` on the exempt kind.

TRANSFORM-AWARE. If the findby declares `responseTransform.inline`, it is applied with `jq` to a
synthetic item built from the item schema's own property names (every leaf a truthy string)
before the identifier is looked up. NodePower's `if (.name and .power_state) then .node_id =
.name` therefore supplies node_id; without the transform it would be a finding.

Exit 3 (not 1) when PyYAML is missing: an unavailable instrument is not a finding.

THREE OUTCOMES, never two: pass (exit 0) / FAIL (exit 1: identifier absent, no transform
supplies it, kind not exempt) / VOID (exit 2: unmapped oasPath, missing document, no 200 json
schema, envelope with != 1 array key, jq missing or erroring, zero kinds, a failed control).
Controls run FIRST and a failed control is VOID, not FAIL: `uuid` must resolve in the port item
and `zzzNotAFieldAnywhere` must resolve nowhere.

The configmap map is keyed by the TUPLE (cm_name, key) from scripts/create-ironic-oas-configmap.sh
and looked up by both halves of `oasPath` = configmap://<ns>/<cm_name>/<key>.
"""
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    # A missing dependency measured NOTHING. Exit 3, not the traceback's 1, which in this
    # screen family means "findings exist".
    print("check-findby-identifier-in-item: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CMSCRIPT_REL = "scripts/create-ironic-oas-configmap.sh"
APPLY_RE = re.compile(r'^\s*apply_oas_cm\s+(\S+)\s+(\S+)\s+"\$REPO_ROOT/([^"]+)"', re.M)
OASPATH_RE = re.compile(r"^configmap://[^/]+/([^/]+)/([^/]+)$")
CTRL_POS, CTRL_NEG = "uuid", "zzzNotAFieldAnywhere"
CTRL_CM = ("ironic-port-oas", "ironic_port.yaml")
RC_PASS, RC_FAIL, RC_VOID = 0, 1, 2


class Void(Exception):
    pass


FIXTURE_BROKEN = "SELF-TEST FIXTURE BROKEN: "


def _fixture_landed(ok, why):
    """The control on a self-test fixture: the mutation an arm depends on really happened.

    Not an `assert`: `python -O` deletes asserts, and a deleted control lets an arm run on
    an UNMUTATED tree and report whatever that gives. A raise survives -O. SystemExit, not an
    exception class: the self-test then ends with a one-line named message and exit 1, never
    a Traceback.
    """
    if not ok:
        raise SystemExit(FIXTURE_BROKEN + why + " -- the arm below it would be testing nothing")


def deref(doc, node, seen=()):
    while isinstance(node, dict) and "$ref" in node:
        ref = node["$ref"]
        if not ref.startswith("#/") or ref in seen:
            raise Void("unresolvable or cyclic $ref %r" % ref)
        seen += (ref,)
        cur = doc
        for part in ref[2:].split("/"):
            if not isinstance(cur, dict) or part not in cur:
                raise Void("dangling $ref %r" % ref)
            cur = cur[part]
        node = cur
    return node


def props_of(doc, schema, depth=0):
    """Union of property schemas across $ref/allOf/oneOf/anyOf."""
    if depth > 12:
        raise Void("schema nesting too deep")
    schema = deref(doc, schema)
    out = {}
    if not isinstance(schema, dict):
        return out
    for k, v in (schema.get("properties") or {}).items():
        out[k] = v
    for key in ("allOf", "oneOf", "anyOf"):
        for sub in schema.get(key) or []:
            for k, v in props_of(doc, sub, depth + 1).items():
                out.setdefault(k, v)
    return out


def synth(doc, schema, depth=0):
    """Synthetic item: every property present, leaves truthy strings."""
    ps = props_of(doc, schema)
    if not ps or depth > 6:
        return "x"
    return {k: synth(doc, v, depth + 1) for k, v in ps.items()}


def item_schema(doc, findby_path):
    try:
        resp = doc["paths"][findby_path]["get"]["responses"]
        resp = deref(doc, resp.get("200") or resp.get(200))
        schema = resp["content"]["application/json"]["schema"]
    except (KeyError, TypeError):
        raise Void("no 200 application/json schema for GET %s" % findby_path)
    ps = props_of(doc, schema)
    arrays = [k for k, v in ps.items()
              if (deref(doc, v) or {}).get("type") == "array"]
    if len(arrays) != 1:
        raise Void("GET %s envelope has %d array keys (%s), need exactly 1"
                   % (findby_path, len(arrays), arrays))
    arr = deref(doc, ps[arrays[0]])
    if "items" not in arr:
        raise Void("GET %s collection %r has no items schema" % (findby_path, arrays[0]))
    return arrays[0], arr["items"]


def apply_jq(expr, item):
    try:
        p = subprocess.run(["jq", "-c", expr], input=json.dumps(item), capture_output=True,
                           text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise Void("cannot run jq: %s" % e)
    if p.returncode != 0:
        raise Void("jq rejected %r: %s" % (expr, p.stderr.strip()))
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise Void("jq output for %r is not one JSON value: %r" % (expr, p.stdout))


def has_path(item, dotted):
    cur = item
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def load_cmmap(root):
    try:
        text = open(os.path.join(root, CMSCRIPT_REL), encoding="utf-8").read()
    except OSError as e:
        raise Void("cannot read %s: %s" % (CMSCRIPT_REL, e))
    m = {(a, b): c for a, b, c in APPLY_RE.findall(text)}
    if not m:
        raise Void("%s maps no configmap to a file" % CMSCRIPT_REL)
    return m


def load_doc(root, cmmap, oaspath, who):
    m = OASPATH_RE.match(oaspath or "")
    if not m:
        raise Void("%s: oasPath %r is not configmap://<ns>/<name>/<key>" % (who, oaspath))
    rel = cmmap.get((m.group(1), m.group(2)))
    if rel is None:
        raise Void("%s: oasPath %r maps to no OAS file via %s" % (who, oaspath, CMSCRIPT_REL))
    try:
        return yaml.safe_load(open(os.path.join(root, rel), encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise Void("%s: cannot load OAS %s: %s" % (who, rel, e))


def load_kinds(root):
    mdir = os.path.join(root, "manifests")
    kinds = []
    for f in sorted(os.listdir(mdir)):
        if not (f.startswith("restdefinition-") and f.endswith(".yaml")):
            continue
        try:
            docs = list(yaml.safe_load_all(open(os.path.join(mdir, f), encoding="utf-8")))
        except (OSError, yaml.YAMLError) as e:
            raise Void("unparseable manifest %s: %s" % (f, e))
        for d in docs:
            if isinstance(d, dict) and d.get("kind") == "RestDefinition":
                spec = d.get("spec") or {}
                res = spec.get("resource") or {}
                if not res.get("kind"):
                    raise Void("%s: RestDefinition with no spec.resource.kind" % f)
                kinds.append((res["kind"], spec.get("oasPath"), res))
    if not kinds:
        raise Void("zero RestDefinition kinds under %s" % mdir)
    return kinds


def exempt_shape(verbs):
    """findby + create, NO get, NO update: findby never matching is the mechanism."""
    acts = {v.get("action") for v in verbs}
    return {"findby", "create"} <= acts and not ({"get", "update"} & acts)


def run(root, out=print):
    try:
        cmmap = load_cmmap(root)
        # Controls FIRST, on the port item.
        pdoc = load_doc(root, cmmap, "configmap://ns/%s/%s" % CTRL_CM, "control")
        _, pitem = item_schema(pdoc, "/v1/ports")
        syn = synth(pdoc, pitem)
        if not has_path(syn, CTRL_POS):
            raise Void("positive control: %r does not resolve in the port item" % CTRL_POS)
        if has_path(syn, CTRL_NEG):
            raise Void("negative control: %r resolves in the port item" % CTRL_NEG)
        out("controls ok: %r resolves, %r resolves nowhere" % (CTRL_POS, CTRL_NEG))

        rows, fails = [], []
        for kind, oaspath, res in load_kinds(root):
            ids = res.get("identifiers") or []
            verbs = res.get("verbsDescription") or []
            findbys = [v for v in verbs if v.get("action") == "findby"]
            if not findbys:
                rows.append((kind, "-", "-", "no findby declared"))
                continue
            if len(findbys) != 1:
                raise Void("%s: %d findby verbs" % (kind, len(findbys)))
            fb = findbys[0]
            doc = load_doc(root, cmmap, oaspath, kind)
            coll, schema = item_schema(doc, fb.get("path"))
            item = synth(doc, schema)
            expr = (fb.get("responseTransform") or {}).get("inline")
            if expr:
                item = apply_jq(expr, item)
            if not isinstance(item, dict):
                raise Void("%s: item after transform is not an object" % kind)
            for ident in ids:
                if has_path(item, ident):
                    rows.append((kind, ident, coll, "resolves" + (" (via responseTransform)" if expr else "")))
                elif exempt_shape(verbs):
                    rows.append((kind, ident, coll, "ABSENT, EXEMPT (findby+create, no get, no update)"))
                else:
                    rows.append((kind, ident, coll, "ABSENT"))
                    fails.append(
                        "%s: identifier %r is absent from the %s item findby returns (item keys: %s) and no "
                        "responseTransform supplies it; this kind has a get and/or an update, so its existence "
                        "does not depend on findby failing and the lift would be safe"
                        % (kind, ident, coll, ",".join(sorted(item))))
        if not rows:
            raise Void("zero kinds checked")
    except Void as e:
        out("VOID: %s" % e)
        out("VOID is not a pass and not a finding: the screen could not look.")
        return RC_VOID
    for r in rows:
        out("%-14s id=%-10s coll=%-16s %s" % r)
    for f in fails:
        out("FAIL " + f)
    out("%s: %d kind-identifier rows, %d failing" % ("FAIL" if fails else "PASS", len(rows), len(fails)))
    return RC_FAIL if fails else RC_PASS


# ------------------------------------------------------------------ self-test

def _tree():
    t = tempfile.mkdtemp(prefix="findby-id-")
    for d in ("manifests", "oas", "scripts"):
        os.makedirs(os.path.join(t, d))
    for d in ("manifests", "oas"):
        # unsorted on purpose (#247): copies files into a fixture tree; order-free
        for f in os.listdir(os.path.join(REPO, d)):
            if f.startswith(("restdefinition-", "ironic-")) and f.endswith(".yaml"):
                shutil.copy(os.path.join(REPO, d, f), os.path.join(t, d, f))
    shutil.copy(os.path.join(REPO, CMSCRIPT_REL), os.path.join(t, CMSCRIPT_REL))
    return t


def _mutate(tree, fname, fn):
    p = os.path.join(tree, "manifests", fname)
    docs = list(yaml.safe_load_all(open(p, encoding="utf-8")))
    for d in docs:
        if isinstance(d, dict) and d.get("kind") == "RestDefinition":
            fn(d["spec"]["resource"]["verbsDescription"])
    yaml.safe_dump_all(docs, open(p, "w", encoding="utf-8"))


def _mutate_oas(tree, fname, fn):
    p = os.path.join(tree, "oas", fname)
    doc = yaml.safe_load(open(p, encoding="utf-8"))
    fn(doc)
    yaml.safe_dump(doc, open(p, "w", encoding="utf-8"))


def _walk_properties(node, fn):
    """Apply fn to every `properties` mapping that carries the positive-control field."""
    if isinstance(node, dict):
        props = node.get("properties")
        if isinstance(props, dict) and CTRL_POS in props:
            fn(props)
        for v in list(node.values()):
            _walk_properties(v, fn)
    elif isinstance(node, list):
        for v in node:
            _walk_properties(v, fn)


def self_test():
    results = []

    def arm(name, rc_want, must_contain, mutate=None, fname=None):
        t = _tree()
        try:
            if mutate:
                _mutate(t, fname, mutate)
            buf = []
            rc = run(t, buf.append)
        finally:
            shutil.rmtree(t, ignore_errors=True)
        text = "\n".join(buf)
        ok = rc == rc_want and all(s in text for s in must_contain)
        print("%s %-52s rc=%d (want %d)" % ("ok  " if ok else "BAD ", name, rc, rc_want))
        if not ok:
            print(text)
        results.append(ok)

    def add_get(vs):
        vs.append({"action": "get", "method": "GET", "path": "/v1/nodes/{node_id}"})

    def strip_tf(vs):
        for v in vs:
            if v.get("action") == "findby":
                v.pop("responseTransform", None)

    arm("clean tree, exemption active, PASS", RC_PASS, ["PASS", "EXEMPT"])
    arm("MUTANT exempt kind gains a get -> FAIL", RC_FAIL,
        ["FAIL NodeProvision:", "'node_id'"], add_get, "restdefinition-provision.yaml")
    def add_update(vs):
        vs.append({"action": "update", "method": "PATCH", "path": "/v1/nodes/{node_id}"})

    # The exemption is "NO get AND NO update". The get arm alone leaves `update` unguarded.
    arm("MUTANT exempt kind gains an update -> FAIL", RC_FAIL,
        ["FAIL NodeProvision:", "'node_id'"], add_update, "restdefinition-provision.yaml")
    arm("MUTANT NodePower loses its transform -> FAIL", RC_FAIL,
        ["FAIL NodePower:", "'node_id'"], strip_tf, "restdefinition-power.yaml")
    arm("MUTANT NodeProvision has no create -> not exempt", RC_FAIL,
        ["FAIL NodeProvision: identifier 'node_id' is absent from the nodes item"],
        lambda vs: vs.__setitem__(slice(None), [v for v in vs if v.get("action") != "create"]),
        "restdefinition-provision.yaml")

    # VOID arms: must differ from FAIL in exit code AND message.
    t = _tree()
    try:
        os.remove(os.path.join(t, "oas", "ironic-port.yaml"))
        buf = []
        rc = run(t, buf.append)
        ok = (rc == RC_VOID and any(l.startswith("VOID: control: cannot load OAS") for l in buf)
              and not any(l.startswith(("FAIL", "PASS")) for l in buf))
        print("%s %-52s rc=%d (want %d)" % ("ok  " if ok else "BAD ", "missing OAS document -> VOID", rc, RC_VOID))
        if not ok:
            print("\n".join(buf))
        results.append(ok)
    finally:
        shutil.rmtree(t, ignore_errors=True)
    t = _tree()
    try:
        # unsorted on purpose (#247): removes every file; order-free
        for f in os.listdir(os.path.join(t, "manifests")):
            os.remove(os.path.join(t, "manifests", f))
        buf = []
        rc = run(t, buf.append)
        ok = rc == RC_VOID and any("zero RestDefinition" in l for l in buf)
        print("%s %-52s rc=%d (want %d)" % ("ok  " if ok else "BAD ", "zero kinds -> VOID", rc, RC_VOID))
        results.append(ok)
    finally:
        shutil.rmtree(t, ignore_errors=True)

    def void_arm(name, want_line, setup, env_path=None):
        """A VOID arm: rc 2, the VOID line carries ITS reason, and no PASS/FAIL line printed."""
        t = _tree()
        saved = os.environ.get("PATH", "")
        try:
            setup(t)
            if env_path is not None:
                os.environ["PATH"] = env_path(t)
            buf = []
            rc = run(t, buf.append)
        finally:
            os.environ["PATH"] = saved
            shutil.rmtree(t, ignore_errors=True)
        ok = (rc == RC_VOID and any(l.startswith("VOID: " + want_line) for l in buf)
              and not any(l.startswith(("FAIL", "PASS")) for l in buf))
        print("%s %-52s rc=%d (want %d)" % ("ok  " if ok else "BAD ", name, rc, RC_VOID))
        if not ok:
            print("\n".join(buf))
        results.append(ok)

    # The controls claim "a failed control is VOID, not FAIL". Prove each can actually fail:
    # a control that cannot trip is a control that certifies a dead instrument.
    def lose_pos(t):
        _mutate_oas(t, "ironic-port.yaml", lambda d: _walk_properties(
            d, lambda props: props.__setitem__(CTRL_POS + "_renamed", props.pop(CTRL_POS))))

    def gain_neg(t):
        _mutate_oas(t, "ironic-port.yaml", lambda d: _walk_properties(
            d, lambda props: props.__setitem__(CTRL_NEG, {"type": "string"})))

    void_arm("positive control field vanishes -> VOID", "positive control: 'uuid' does not resolve", lose_pos)
    void_arm("negative control field appears -> VOID", "negative control: 'zzzNotAFieldAnywhere' resolves", gain_neg)

    def unmapped_oaspath(t):
        p = os.path.join(t, "manifests", "restdefinition-power.yaml")
        txt = open(p, encoding="utf-8").read()
        _fixture_landed(txt.count("oasPath: configmap://") == 1, "mutation must land exactly once")
        open(p, "w", encoding="utf-8").write(txt.replace("oasPath: configmap://", "oasPath: nope://"))

    def two_envelope_arrays(t):
        def fn(d):
            arr = {"type": "array", "items": {"type": "object"}}
            d["paths"]["/v1/ports"]["get"]["responses"]["200"] = {"content": {"application/json": {
                "schema": {"type": "object", "properties": {"a": arr, "b": arr}}}}}
        _mutate_oas(t, "ironic-port.yaml", fn)

    void_arm("findby envelope with two array keys -> VOID", "GET /v1/ports envelope has 2 array keys",
             two_envelope_arrays)

    def duplicate_findby(t):
        p = os.path.join(t, "manifests", "restdefinition-power.yaml")
        docs = list(yaml.safe_load_all(open(p, encoding="utf-8")))
        for d in docs:
            if isinstance(d, dict) and d.get("kind") == "RestDefinition":
                vs = d["spec"]["resource"]["verbsDescription"]
                fbs = [v for v in vs if v.get("action") == "findby"]
                _fixture_landed(len(fbs) == 1, "mutation must start from exactly one findby")
                vs.append(copy.deepcopy(fbs[0]))
        yaml.safe_dump_all(docs, open(p, "w", encoding="utf-8"))

    void_arm("a kind declaring two findby verbs -> VOID", "NodePower: 2 findby verbs", duplicate_findby)

    void_arm("oasPath not configmap://ns/name/key -> VOID", "NodePower: oasPath 'nope://", unmapped_oaspath)

    # jq missing: only reached by a kind with responseTransform, so it is VOID, not a
    # finding for the identifier the transform would have supplied.
    def empty_path(t):
        d = os.path.join(t, "nowhere")
        os.makedirs(d)
        return d

    void_arm("jq unavailable -> VOID, not a finding", "cannot run jq", lambda t: None, empty_path)

    # The fixture controls above must hold under `python -O`, which deletes asserts. Run THIS
    # file with one control's condition made impossible, with and without -O: both must give the
    # SAME verdict (exit 1, the named message, no PASS, no Traceback). Skipped in the child, which
    # is itself a self-test run and would recurse.
    _nested = os.environ.get("FINDBY_ID_NESTED_SELFTEST")
    _start = len(results)
    if not _nested:
        me = os.path.abspath(__file__)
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
        breaks = [
            ("oasPath fixture", 'configmap://") ' + "== 1, " + '"mutation must land',
             'configmap://") ' + "== 2, " + '"mutation must land', "mutation must land exactly once"),
            ("findby fixture", "len(fbs) " + "== 1, " + '"mutation must start',
             "len(fbs) " + "== 2, " + '"mutation must start', "mutation must start from exactly one findby"),
        ]
        env = dict(os.environ, FINDBY_ID_NESTED_SELFTEST="1")
        for what, old, new, msg in breaks:
            seen = []
            for flags in ([], ["-O"]):
                r = subprocess.run([sys.executable] + flags + ["-I", "-c", launcher, me, old, new],
                                   capture_output=True, text=True, env=env, timeout=300)
                out = r.stdout + r.stderr
                seen.append((r.returncode, FIXTURE_BROKEN + msg in out, "self-test: PASS" in out, "Traceback" in out))
            ok = seen[0] == seen[1] == (1, True, False, False)
            print("%s %-52s plain/-O=%s" % ("ok  " if ok else "BAD ", "broken %s -> same verdict under -O" % what, seen))
            results.append(ok)
    # The guard above must not be able to skip the arms silently: a run that was not itself the
    # nested child and added no result is a FAIL. An expression, not an `if`, so it is not
    # another rule that needs its own arm.
    _ran = bool(_nested) or len(results) > _start
    print("%s %-52s" % ("ok  " if _ran else "BAD ", "the -O arms ran (or this is the nested child)"))
    results.append(_ran)
    print("self-test: %s" % ("PASS" if all(results) else "FAIL"))
    return 0 if all(results) else 1


_WANT_SELFTEST = False

if __name__ == "__main__":
    # Both spellings accepted, anything else REFUSED (exit 64): a mistyped mode flag must not
    # silently run the other mode.
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.exit(64)
    _WANT_SELFTEST = bool(_ALLOWED & set(sys.argv[1:]))
    sys.exit(self_test() if _WANT_SELFTEST else run(REPO))
