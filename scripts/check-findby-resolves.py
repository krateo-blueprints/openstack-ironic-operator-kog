#!/usr/bin/env python3
"""Does every RestDefinition kind's `findby` method+path exist in some OAS document?

QUESTION (rest-dynamic-controller #1080, path A, guard "API call not found for FindBy"):
is that guard reachable here, i.e. is there a kind whose findby declaration names a
method+path that no OAS document in oas/ carries? One such kind would be the positive
control the discussion lacks. A measured zero is a result, not an absence of one.

METHOD. Each findby (method, path) is resolved against EVERY document in oas/, not just
the one the definition names (oasPath configmap `ironic-X-oas` -> oas/ironic-X.yaml). So
"which document it resolves in" is a RESULT. A definition whose named document does not
carry the path+verb while another does is reported (MISNAMED) and is a FAIL.

MATCHING. Both are computed and compared: LITERAL (string equality) and SHAPE
(every `{param}` collapsed to `{}`, so /v1/nodes/{uuid} == /v1/nodes/{node_id}). The
verdict uses SHAPE (the server routes by shape); a literal/shape disagreement is printed
as its own finding line, but is not by itself a FAIL.

THREE KIND OUTCOMES, never two: resolvable / unresolvable / no-findby-declared. The last
is neither pass nor finding. `get` presence is a separate, independent column.

CONTROLS RUN FIRST, both directions: a fabricated path must resolve to 0 documents, and
a confirmed-real path (/v1/allocations GET) to exactly 1. Either failing is VOID.

EXIT CODES: 0 pass, 1 finding (unresolvable / misnamed findby), 2 VOID (cannot
determine: unparseable OAS, findby missing method/path, control failed, empty inputs),
64 usage. VOID is evaluated and printed BEFORE any pass and never shares FAIL's code.
"""
import os
import re
import shutil
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("VOID: PyYAML missing -- not a pass", file=sys.stderr)
    sys.exit(2)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE_PATH = "/v1/zzz-does-not-exist/{id}"
REAL_PATH = "/v1/allocations"      # present only in oas/ironic-allocation.yaml
REAL_VERB = "get"
VERBS = {"get", "put", "post", "delete", "patch", "head", "options"}


def shape(p):
    return re.sub(r"\{[^}/]*\}", "{}", p)


def load_oas(oas_dir):
    """-> ({doc: {path: set(verbs)}}, [void reasons])"""
    docs, void = {}, []
    names = sorted(f for f in os.listdir(oas_dir) if f.endswith((".yaml", ".yml")))
    for n in names:
        try:
            d = yaml.safe_load(open(os.path.join(oas_dir, n), encoding="utf-8"))
            paths = d["paths"]
            assert isinstance(paths, dict)
        except Exception as e:  # noqa: BLE001 - any failure is VOID, never a pass
            void.append("unparseable OAS %s: %s" % (n, e))
            continue
        docs[n] = {p: {v.lower() for v in (ops or {}) if v.lower() in VERBS}
                   for p, ops in paths.items()}
    if not names:
        void.append("no OAS documents in %s" % oas_dir)
    return docs, void


def resolve(docs, method, path):
    """-> (literal_docs, shape_docs), each a sorted list of doc names."""
    m, s = method.lower(), shape(path)
    lit = sorted(d for d, ps in docs.items() if m in ps.get(path, ()))
    shp = sorted(d for d, ps in docs.items()
                 if any(shape(p) == s and m in vs for p, vs in ps.items()))
    return lit, shp


def load_kinds(man_dir):
    """-> (list of kind dicts, void reasons). Unit: one RestDefinition document."""
    kinds, void = [], []
    files = sorted(f for f in os.listdir(man_dir)
                   if f.startswith("restdefinition-") and f.endswith(".yaml"))
    if not files:
        void.append("no restdefinition-*.yaml in %s" % man_dir)
    for f in files:
        try:
            docs = list(yaml.safe_load_all(open(os.path.join(man_dir, f), encoding="utf-8")))
        except Exception as e:  # noqa: BLE001
            void.append("unparseable manifest %s: %s" % (f, e))
            continue
        for d in docs:
            if not isinstance(d, dict) or d.get("kind") != "RestDefinition":
                continue
            spec = d.get("spec") or {}
            res = spec.get("resource") or {}
            kind = res.get("kind")
            if not kind:
                void.append("%s: RestDefinition with no spec.resource.kind" % f)
                continue
            verbs = res.get("verbsDescription") or []
            m = re.match(r"configmap://[^/]+/(ironic-[a-z-]+)-oas/", spec.get("oasPath") or "")
            kinds.append({
                "kind": kind, "file": f,
                "named": (m.group(1) + ".yaml") if m else None,
                "findby": [v for v in verbs if v.get("action") == "findby"],
                "get": [v for v in verbs if v.get("action") == "get"],
            })
    return kinds, void


def run(man_dir, oas_dir, out):
    """Returns exit code; every line goes through out(). Order: controls, VOID, verdict."""
    docs, void = load_oas(oas_dir)
    kinds, v2 = load_kinds(man_dir)
    void += v2

    # --- controls FIRST, on the SAME resolver the kinds use
    fl, fs = resolve(docs, "GET", FAKE_PATH)
    rl, rs = resolve(docs, REAL_VERB, REAL_PATH)
    out("CONTROL negative: GET %s -> literal=%d shape=%d (want 0,0)" % (FAKE_PATH, len(fl), len(fs)))
    out("CONTROL positive: %s %s -> literal=%d shape=%d %s (want 1,1)"
        % (REAL_VERB.upper(), REAL_PATH, len(rl), len(rs), rs))
    if (len(fl), len(fs)) != (0, 0):
        void.append("negative control resolved: resolver matches a fabricated path")
    if (len(rl), len(rs)) != (1, 1):
        void.append("positive control did not resolve to exactly one document")

    rows, unresolv, misnamed, nofb, litdiff = [], [], [], [], []
    for k in kinds:
        g = "yes" if k["get"] else "NO"
        if not k["findby"]:
            nofb.append(k["kind"])
            rows.append((k["kind"], "-", "-", "-", "-", g, "NO-FINDBY-DECLARED"))
            continue
        if len(k["findby"]) > 1:
            void.append("%s: %d findby declarations" % (k["kind"], len(k["findby"])))
            continue
        fb = k["findby"][0]
        meth, path = fb.get("method"), fb.get("path")
        if not meth or not path:
            void.append("%s: findby missing method or path (method=%r path=%r)"
                        % (k["kind"], meth, path))
            continue
        lit, shp = resolve(docs, meth, path)
        status = "RESOLVABLE"
        if not shp:
            status = "UNRESOLVABLE"
            unresolv.append("%s: %s %s" % (k["kind"], meth, path))
        elif k["named"] and k["named"] not in shp:
            status = "MISNAMED"
            misnamed.append("%s: %s %s resolves in %s but definition names %s"
                            % (k["kind"], meth, path, shp, k["named"]))
        if sorted(lit) != sorted(shp):
            litdiff.append("%s: %s %s literal=%s shape=%s" % (k["kind"], meth, path, lit, shp))
        rows.append((k["kind"], meth, path, "%d/%d" % (len(lit), len(shp)),
                     ",".join(shp) or "-", g, status))

    out("")
    out("%-14s %-6s %-22s %-8s %-40s %-4s %s"
        % ("KIND", "VERB", "FINDBY PATH", "LIT/SHP", "RESOLVES IN (shape)", "GET", "STATUS"))
    for r in rows:
        out("%-14s %-6s %-22s %-8s %-40s %-4s %s" % r)
    out("")
    n_res = sum(1 for r in rows if r[6] in ("RESOLVABLE", "MISNAMED"))
    out("COUNTS: resolvable=%d unresolvable=%d no-findby-declared=%d (kinds=%d)"
        % (n_res, len(unresolv), len(nofb), len(kinds)))
    if nofb:
        out("NO-FINDBY: " + ", ".join(nofb))
    out("literal-vs-shape: %s" % ("DIFFERS for %d kind(s)" % len(litdiff) if litdiff
                                  else "identical for every kind"))
    for l in litdiff:
        out("  FINDING literal!=shape: " + l)

    # --- VOID before any pass
    if void:
        for v in void:
            out("VOID: " + v)
        out("VOID -- could not determine; this is NOT a pass")
        return 2
    for u in unresolv:
        out("FAIL unresolvable findby: " + u)
    for m in misnamed:
        out("FAIL misnamed oasPath: " + m)
    if unresolv or misnamed:
        return 1
    out("PASS -- %d of %d kinds' findby resolve in >=1 OAS document; %d declare none."
        % (n_res, len(kinds), len(nofb)))
    return 0


def self_test():
    import io
    import contextlib
    checks = []

    def case(name, cond, detail=""):
        checks.append(cond)
        print("%s %s %s" % ("ok  " if cond else "FAIL", name, detail if not cond else ""))

    def go(man, oas):
        buf = []
        rc = run(man, oas, buf.append)
        return rc, "\n".join(buf)

    man_real, oas_real = os.path.join(REPO, "manifests"), os.path.join(REPO, "oas")
    tmp = tempfile.mkdtemp(prefix="findby-st-")
    try:
        def fresh(tag):
            m, o = os.path.join(tmp, tag, "m"), os.path.join(tmp, tag, "o")
            shutil.copytree(man_real, m)
            shutil.copytree(oas_real, o)
            return m, o

        # 1 real inputs
        rc, txt = go(man_real, oas_real)
        case("real inputs run, controls printed first", txt.startswith("CONTROL negative"), txt[:80])
        case("real inputs: not usage/VOID-shaped by accident", rc in (0, 1), "rc=%s" % rc)
        case("real inputs: counts line present", "COUNTS: resolvable=" in txt)

        # 2 synthetic unresolvable kind (planted impossible value, via copy of real input)
        m, o = fresh("plant")
        p = os.path.join(m, "restdefinition-port.yaml")
        s = open(p, encoding="utf-8").read()
        planted = "/v1/zzz-planted-impossible"
        s2, n = re.subn(r"(action: findby\n\s+method: GET\n\s+path: )/v1/ports\n", r"\g<1>" + planted + "\n", s)
        case("plant applied exactly once", n == 1, "n=%d" % n)
        open(p, "w", encoding="utf-8").write(s2)
        rc, txt = go(m, o)
        case("unresolvable findby -> exit 1", rc == 1, "rc=%s" % rc)
        case("message names the planted path and kind",
             ("FAIL unresolvable findby: Port: GET " + planted) in txt, txt[-300:])

        # 3 kind with no findby -> third outcome, not a finding
        m, o = fresh("nofb")
        p = os.path.join(m, "restdefinition-port.yaml")
        s = open(p, encoding="utf-8").read()
        s2, n = re.subn(r"- action: findby\n", "- action: findby-removed-by-selftest\n", s)
        case("findby action renamed once", n == 1, "n=%d" % n)
        open(p, "w", encoding="utf-8").write(s2)
        rc, txt = go(m, o)
        case("no-findby kind is neither pass-by-silence nor finding",
             rc == 0 and "NO-FINDBY: Port" in txt and "no-findby-declared=1" in txt,
             "rc=%s" % rc)

        # 4 missing method -> VOID, exit 2, distinct from FAIL
        m, o = fresh("nomethod")
        p = os.path.join(m, "restdefinition-port.yaml")
        s = open(p, encoding="utf-8").read()
        s2, n = re.subn(r"(action: findby\n)\s+method: GET\n", r"\1", s)
        open(p, "w", encoding="utf-8").write(s2)
        rc, txt = go(m, o)
        case("findby missing method -> VOID exit 2", n == 1 and rc == 2 and "findby missing method or path" in txt,
             "n=%d rc=%s" % (n, rc))
        case("VOID text says not a pass", "NOT a pass" in txt and "PASS --" not in txt)

        # 5 unparseable OAS -> VOID
        m, o = fresh("badoas")
        open(os.path.join(o, "ironic-port.yaml"), "w").write("paths: [unclosed\n")
        rc, txt = go(m, o)
        case("unparseable OAS -> VOID exit 2 naming the file",
             rc == 2 and "unparseable OAS ironic-port.yaml" in txt, "rc=%s" % rc)

        # 6 literal vs shape difference surfaces
        m, o = fresh("shape")
        p = os.path.join(m, "restdefinition-allocation.yaml")
        s = open(p, encoding="utf-8").read()
        # single-resource path with a differently-named param, as a findby
        s2, n = re.subn(r"(action: findby\n\s+method: GET\n\s+path: )/v1/allocations\n",
                        r"\g<1>/v1/allocations/{zzz_other_name}\n", s)
        open(p, "w", encoding="utf-8").write(s2)
        rc, txt = go(m, o)
        case("shape match resolves where literal does not, and is REPORTED",
             n == 1 and "FINDING literal!=shape: Allocation" in txt and rc == 0, "n=%d rc=%s" % (n, rc))

        # 7 positive control broken -> VOID (resolver cannot see the real path)
        m, o = fresh("noctl")
        os.remove(os.path.join(o, "ironic-allocation.yaml"))
        rc, txt = go(m, o)
        case("positive control failing -> VOID exit 2",
             rc == 2 and "positive control did not resolve" in txt, "rc=%s" % rc)

        # 8 misnamed oasPath
        m, o = fresh("misnamed")
        p = os.path.join(m, "restdefinition-port.yaml")
        s = open(p, encoding="utf-8").read()
        s2, n = re.subn(r"ironic-port-oas", "ironic-portgroup-oas", s)
        open(p, "w", encoding="utf-8").write(s2)
        rc, txt = go(m, o)
        case("definition naming the wrong document -> FAIL misnamed",
             n >= 1 and rc == 1 and "FAIL misnamed oasPath: Port" in txt, "n=%d rc=%s" % (n, rc))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("self-test assertions: %d" % len(checks))
    return 0 if all(checks) else 1


def main(argv):
    if {"--self-test", "--selftest"} & set(argv):
        return self_test()
    return run(os.path.join(REPO, "manifests"), os.path.join(REPO, "oas"), print)


_WANT_SELFTEST = False

if __name__ == "__main__":
    # MODE FLAGS: both spellings accepted, anything else REFUSED (exit 64). A bare
    # `in sys.argv` test would silently run the real mode on a typo and exit 0.
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.stderr.write("a mistyped mode flag would otherwise run the OTHER mode and exit 0.\n")
        sys.exit(64)
    _WANT_SELFTEST = bool({"--self-test", "--selftest"} & set(sys.argv[1:]))
    sys.exit(main(sys.argv[1:]))
