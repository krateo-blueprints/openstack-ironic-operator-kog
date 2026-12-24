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

"EVERY document in oas/" INCLUDES A FIXTURE, AND THAT IS SAFE ONLY BECAUSE OF THE MISNAMED
ARM. oas/ holds EIGHT files, not seven: arm-identifier-match.yaml is a fixture for the
oasgen-provider#439 identifier-match arms, is NOT in the configmap mapping (no kind loads
it), is referenced only by the Makefile -- and it declares /v1/nodes and /v1/nodes/{uuid},
the same paths as the real ironic-node.yaml. So the fixture DOES participate in findby
resolution, and the `resolvable` COUNT ALONE WOULD ACCEPT ITS EVIDENCE.

MEASURED 2026-12-05, by planting the defect rather than reasoning about it. Removing
/v1/nodes from the REAL ironic-node.yaml and leaving the fixture intact:

    COUNTS: resolvable=7 unresolvable=0        <- the count stays clean: it only asks
                                                  "resolves SOMEWHERE", and somewhere
                                                  includes the fixture
    FAIL misnamed oasPath: BaremetalNode: GET /v1/nodes resolves in
         ['arm-identifier-match.yaml', 'ironic-power.yaml', 'ironic-provision.yaml']
         but definition names ironic-node.yaml            -> rc=1

Control, stripping /v1/nodes from the fixture too: the document list drops to two and the
FAIL remains, which is what proves the fixture was genuinely in the evidence base rather
than incidental. (The other two are REAL documents: ironic-power.yaml and
ironic-provision.yaml legitimately declare /v1/nodes for NodePower's and NodeProvision's
own findby.)

SO: DO NOT "SIMPLIFY" THIS BY TRUSTING THE resolvable COUNT AND DROPPING THE MISNAMED ARM.
The count is loose by design and the misnamed arm is the only thing standing between a
fixture and a false pass. I formed the opposite hypothesis from this docstring alone --
that a fixture could silently vouch for a path the real document had lost -- and the
planted defect refuted it, because the misnamed arm was already there and I had not read
past the paragraph above.

MATCHING. Both are computed and compared: LITERAL (string equality) and SHAPE
(every `{param}` collapsed to `{}`, so /v1/nodes/{uuid} == /v1/nodes/{node_id}). The
verdict uses SHAPE (the server routes by shape); a literal/shape disagreement is printed
as its own finding line, but is not by itself a FAIL.

THREE KIND OUTCOMES, never two: resolvable / unresolvable / no-findby-declared. The last
is neither pass nor finding. `get` presence is a separate, independent column.

CONTROLS RUN FIRST, both directions: a fabricated path must resolve to 0 documents, and
a confirmed-real path (/v1/allocations GET) to exactly 1. Either failing is VOID.

ALL-VERB RESOLUTION (added; the findby logic above is unchanged). EVERY declared verb of
every kind -- get, findby, create, update, delete, whatever action -- has its (method, path)
resolved by SHAPE against the OAS document its oasPath names. The configmap -> file mapping
is read from scripts/create-ironic-oas-configmap.sh (`apply_oas_cm <name> <key> "$REPO_ROOT/
<rel>"`), the same approach as check-spec-field-has-an-update-path.py. Motive: a verb that is
declared but whose method+path is absent from the OAS is as silent as a missing verb (issue
#171's shape). Outcomes: resolves / NOT-RESOLVING (FAIL, exit 1) / VOID (verb missing method
or path, unmapped oasPath, missing/unparseable document, zero kinds or zero verbs; exit 2).
Controls (both directions, run first): POST /v1/ports resolves in exactly ironic-port.yaml;
GET /v1/zzzNotARealPathAnywhere resolves in no document.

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
            # Not an `assert`: `python -O` deletes it, and a non-mapping `paths` would then
            # reach `.items()` below, OUTSIDE this try, as a Traceback with exit 1 -- the code
            # this screen reserves for findings -- instead of VOID.
            if not isinstance(paths, dict):
                raise TypeError("paths is not a mapping (got %s)" % type(paths).__name__)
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


APPLY_RE = re.compile(r'^\s*apply_oas_cm\s+(\S+)\s+(\S+)\s+"\$REPO_ROOT/([^"]+)"', re.M)
OASPATH_RE = re.compile(r"^configmap://[^/]+/([^/]+)/([^/]+)$")
CMSCRIPT_REL = "scripts/create-ironic-oas-configmap.sh"
VCTRL_REAL = ("POST", "/v1/ports", "ironic-port.yaml")
VCTRL_FAKE = ("GET", "/v1/zzzNotARealPathAnywhere")


def load_cmmap(root):
    """-> ({(configmap, key): basename of oas file}, void reasons)"""
    try:
        text = open(os.path.join(root, CMSCRIPT_REL), encoding="utf-8").read()
    except OSError as e:
        return {}, ["cannot read %s: %s" % (CMSCRIPT_REL, e)]
    m = {(a, b): os.path.basename(c) for a, b, c in APPLY_RE.findall(text)}
    return m, ([] if m else ["%s maps no configmap to a file" % CMSCRIPT_REL])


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
                "kind": kind, "file": f, "oaspath": spec.get("oasPath"), "verbs": verbs,
                "named": (m.group(1) + ".yaml") if m else None,
                "findby": [v for v in verbs if v.get("action") == "findby"],
                "get": [v for v in verbs if v.get("action") == "get"],
            })
    return kinds, void


def resolve_all_verbs(kinds, docs, cmmap, out):
    """-> (verbs, resolved, failing[list of str], void[list of str]). Prints one row per verb."""
    total = ok = 0
    fail, void = [], []
    out("")
    out("%-14s %-8s %-7s %-40s %s" % ("KIND", "ACTION", "METHOD", "PATH", "STATUS"))
    for k in kinds:
        m = OASPATH_RE.match(k.get("oaspath") or "")
        doc = cmmap.get((m.group(1), m.group(2))) if m else None
        if doc is None:
            void.append("%s: oasPath %r maps to no OAS file via %s" % (k["kind"], k.get("oaspath"), CMSCRIPT_REL))
            continue
        if doc not in docs:
            void.append("%s: mapped OAS document %s was not loaded" % (k["kind"], doc))
            continue
        if not k["verbs"]:
            void.append("%s: no verbsDescription entries" % k["kind"])
            continue
        for v in k["verbs"]:
            act, meth, path = v.get("action"), v.get("method"), v.get("path")
            if not meth or not path:
                void.append("%s: verb %r missing method or path (method=%r path=%r)"
                            % (k["kind"], act, meth, path))
                continue
            total += 1
            _, shp = resolve({doc: docs[doc]}, meth, path)
            status = "resolves" if shp else "NOT-RESOLVING"
            if shp:
                ok += 1
            else:
                fail.append("%s: %s %s %s not in %s" % (k["kind"], act, meth, path, doc))
            out("%-14s %-8s %-7s %-40s %s" % (k["kind"], act, meth, path, status))
    if not kinds:
        void.append("zero kinds: no verb was examined")
    # The second arm here was unreachable and is gone. Every `continue` path
    # above appends to void, and a kind that reaches the verb loop has a
    # non-empty k["verbs"] where each iteration either appends to void or
    # increments total -- so an empty void implies total >= 1. The empty case
    # is already covered by the `not kinds` arm above.
    return total, ok, fail, void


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

    cmmap, vcm = load_cmmap(os.path.dirname(os.path.abspath(oas_dir)))
    void += vcm
    vfl, vfs = resolve(docs, VCTRL_FAKE[0], VCTRL_FAKE[1])
    vrl, vrs = resolve(docs, VCTRL_REAL[0], VCTRL_REAL[1])
    out("CONTROL verb negative: %s %s -> shape=%d docs (want 0)" % (VCTRL_FAKE + (len(vfs),)))
    out("CONTROL verb positive: %s %s -> shape=%d docs %s (want exactly [%s])"
        % (VCTRL_REAL[0], VCTRL_REAL[1], len(vrs), vrs, VCTRL_REAL[2]))
    if vfs:
        void.append("verb negative control resolved: resolver matches a fabricated path")
    if vrs != [VCTRL_REAL[2]]:
        void.append("verb positive control did not resolve to exactly %s" % VCTRL_REAL[2])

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
    vtotal, vok, vfail, vvoid = resolve_all_verbs(kinds, docs, cmmap, out)
    void += vvoid
    out("VERBS: verbs=%d resolves=%d not-resolving=%d void=%d"
        % (vtotal, vok, len(vfail), len(vvoid)))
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
    for f in vfail:
        out("FAIL unresolvable verb: " + f)
    if unresolv or misnamed or vfail:
        return 1
    out("PASS -- %d of %d kinds' findby resolve in >=1 OAS document; %d declare none; "
        "all %d declared verbs resolve in their mapped document." % (n_res, len(kinds), len(nofb), vtotal))
    return 0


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

    def verdict(name, want_rc, want_line, rc, txt, prefix=False):
        """Exit code AND one exact output line. An exit code alone proves the screen
        rejected the input, never that it rejected it for THIS reason, so a wrong
        reason is reported as its own failure."""
        lines = txt.split("\n")
        hit = (any(l.startswith(want_line) for l in lines) if prefix else want_line in lines)
        if rc == want_rc and hit and not any(l.startswith("PASS --") for l in lines):
            case(name, True)
        elif rc == want_rc:
            case(name, False, "right exit (rc=%s), wrong reason: line %r not in output; tail=%r"
                 % (rc, want_line, lines[-4:]))
        else:
            case(name, False, "wrong exit: rc=%s want %s" % (rc, want_rc))

    def edit_rd(m, fname, fn):
        """Load a copied manifest, apply fn to its RestDefinition doc, write it back."""
        p = os.path.join(m, fname)
        docs = list(yaml.safe_load_all(open(p, encoding="utf-8")))
        n = 0
        for d in docs:
            if isinstance(d, dict) and d.get("kind") == "RestDefinition":
                fn(d)
                n += 1
        yaml.safe_dump_all(docs, open(p, "w", encoding="utf-8"))
        return n

    def add_oas(o, fname, path, verb):
        open(os.path.join(o, fname), "w", encoding="utf-8").write(
            yaml.safe_dump({"paths": {path: {verb: {}}}}))

    man_real, oas_real = os.path.join(REPO, "manifests"), os.path.join(REPO, "oas")
    tmp = tempfile.mkdtemp(prefix="findby-st-")
    try:
        def fresh(tag):
            m, o = os.path.join(tmp, tag, "m"), os.path.join(tmp, tag, "o")
            shutil.copytree(man_real, m)
            shutil.copytree(oas_real, o)
            os.makedirs(os.path.join(tmp, tag, "scripts"))
            shutil.copy(os.path.join(REPO, CMSCRIPT_REL), os.path.join(tmp, tag, CMSCRIPT_REL))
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
        verdict("message names the planted path and kind", 1,
                "FAIL unresolvable findby: Port: GET " + planted, rc, txt)

        # 2b planted NON-findby verb: Port's update path made impossible
        m, o = fresh("plantupd")
        p = os.path.join(m, "restdefinition-port.yaml")
        s = open(p, encoding="utf-8").read()
        s2, n = re.subn(r"(action: update\n\s+method: PATCH\n\s+path: )/v1/ports/\{uuid\}\n",
                        r"\g<1>/v1/zzzNoSuchPath/{uuid}\n", s)
        case("non-findby plant applied exactly once", n == 1, "n=%d" % n)
        open(p, "w", encoding="utf-8").write(s2)
        rc, txt = go(m, o)
        case("unresolvable UPDATE verb -> exit 1", rc == 1, "rc=%s" % rc)
        verdict("message names kind, action and planted path", 1,
                "FAIL unresolvable verb: Port: update PATCH /v1/zzzNoSuchPath/{uuid} not in ironic-port.yaml",
                rc, txt)
        case("findby arm unaffected by the update plant", "FAIL unresolvable findby" not in txt)

        # 2c clean input: every verb resolves, exact counts
        rc, txt = go(man_real, oas_real)
        case("clean input PASSes with all verbs resolving",
             rc == 0 and "not-resolving=0 void=0" in txt and "PASS --" in txt, "rc=%s" % rc)

        # 2d verb missing path -> VOID, distinct from FAIL
        m, o = fresh("nopath")
        p = os.path.join(m, "restdefinition-port.yaml")
        s = open(p, encoding="utf-8").read()
        s2, n = re.subn(r"(action: update\n\s+method: PATCH\n)\s+path: /v1/ports/\{uuid\}\n", r"\1", s)
        open(p, "w", encoding="utf-8").write(s2)
        rc, txt = go(m, o)
        case("update-missing-path plant applied once", n == 1, "n=%d" % n)
        verdict("update verb missing path -> VOID exit 2, not FAIL", 2,
                "VOID: Port: verb 'update' missing method or path (method='PATCH' path=None)", rc, txt)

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
        case("findby-missing-method plant applied once", n == 1, "n=%d" % n)
        verdict("findby missing method -> VOID exit 2", 2,
                "VOID: Port: findby missing method or path (method=None path='/v1/ports')", rc, txt)
        case("VOID text says not a pass",
             "VOID -- could not determine; this is NOT a pass" in txt.split("\n") and "PASS --" not in txt)

        # 5 unparseable OAS -> VOID
        m, o = fresh("badoas")
        open(os.path.join(o, "ironic-port.yaml"), "w").write("paths: [unclosed\n")
        rc, txt = go(m, o)
        verdict("unparseable OAS -> VOID exit 2 naming the file", 2,
                "VOID: unparseable OAS ironic-port.yaml: ", rc, txt, prefix=True)

        # 5b the same control must hold under `python -O`, which deletes asserts. A `paths`
        # that is a LIST must be the same VOID, with its reason, with and without -O.
        m, o = fresh("listpaths")
        open(os.path.join(o, "ironic-port.yaml"), "w").write("paths: [a, b]\n")
        want = "VOID: unparseable OAS ironic-port.yaml: paths is not a mapping (got list)"
        rc, txt = go(m, o)
        verdict("non-mapping paths -> VOID exit 2 with its reason", 2, want, rc, txt)
        # The child below only calls run(), never self_test(): no recursion.
        import subprocess
        launcher = ("import sys\n"
                    "path, man, oas = sys.argv[1:4]\n"
                    "ns = {'__name__': 'under_test', '__file__': path}\n"
                    "exec(compile(open(path, encoding='utf-8').read(), path, 'exec'), ns)\n"
                    "sys.exit(ns['run'](man, oas, print))\n")
        seen = []
        for flags in ([], ["-O"]):
            r = subprocess.run([sys.executable] + flags + ["-I", "-c", launcher, os.path.abspath(__file__), m, o],
                               capture_output=True, text=True)
            seen.append((r.returncode, want in r.stdout.split("\n"), "Traceback" in r.stderr))
        case("non-mapping paths: same VOID under -O as without", seen[0] == seen[1] == (2, True, False),
             "plain/-O=%r" % (seen,))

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
        verdict("positive control failing -> VOID exit 2", 2,
                "VOID: positive control did not resolve to exactly one document", rc, txt)

        # 8 misnamed oasPath
        m, o = fresh("misnamed")
        p = os.path.join(m, "restdefinition-port.yaml")
        s = open(p, encoding="utf-8").read()
        s2, n = re.subn(r"ironic-port-oas/ironic_port\.yaml", "ironic-portgroup-oas/ironic_portgroup.yaml", s)
        open(p, "w", encoding="utf-8").write(s2)
        rc, txt = go(m, o)
        case("misnamed plant applied", n >= 1, "n=%d" % n)
        verdict("definition naming the wrong document -> FAIL misnamed", 1,
                "FAIL misnamed oasPath: Port: GET /v1/ports resolves in ['ironic-port.yaml'] "
                "but definition names ironic-portgroup.yaml", rc, txt)

        # ---- rules that had NO arm (found by mutating each `if` to `if False and (...)`)
        # 9 no OAS documents at all
        m, o = fresh("noas")
        # unsorted on purpose (#247): removes every file; order-free
        for f in os.listdir(o):
            os.remove(os.path.join(o, f))
        rc, txt = go(m, o)
        verdict("empty oas/ -> VOID names the directory", 2, "VOID: no OAS documents in " + o, rc, txt)

        # 10 no restdefinition-*.yaml at all (and the 'zero kinds' line is its OWN void)
        m, o = fresh("nomanifest")
        # unsorted on purpose (#247): removes matching files; order-free
        for f in os.listdir(m):
            if f.startswith("restdefinition-"):
                os.remove(os.path.join(m, f))
        rc, txt = go(m, o)
        verdict("no restdefinition files -> VOID names the directory", 2,
                "VOID: no restdefinition-*.yaml in " + m, rc, txt)
        verdict("no kinds -> its own 'zero kinds' VOID, not 'zero verbs'", 2,
                "VOID: zero kinds: no verb was examined", rc, txt)
        case("zero-kinds run does not also claim 'zero verbs resolved'",
             "VOID: zero verbs resolved" not in txt.split("\n"))

        # 11 non-RestDefinition documents in a restdefinition-*.yaml are ignored. Two arms:
        # a dict of another kind (the `kind != RestDefinition` clause: it would otherwise
        # surface as a 'no spec.resource.kind' VOID) and a bare scalar (the isinstance
        # clause: it would otherwise raise, which no assertion can name).
        m, o = fresh("foreigndoc")
        p = os.path.join(m, "restdefinition-port.yaml")
        open(p, "a", encoding="utf-8").write("---\nkind: ConfigMap\nmetadata:\n  name: x\n")
        rc, txt = go(m, o)
        case("a ConfigMap document beside a RestDefinition is ignored -> PASS, no VOID",
             rc == 0 and "VOID" not in txt, "rc=%s tail=%r" % (rc, txt.split("\n")[-3:]))
        m, o = fresh("scalardoc")
        p = os.path.join(m, "restdefinition-port.yaml")
        open(p, "a", encoding="utf-8").write("---\njust a scalar\n")
        try:
            rc, txt = go(m, o)
            case("a scalar document beside a RestDefinition is ignored -> PASS, no VOID",
                 rc == 0 and "VOID" not in txt, "rc=%s tail=%r" % (rc, txt.split("\n")[-3:]))
        except AttributeError as e:
            case("a scalar document beside a RestDefinition is ignored -> PASS, no VOID", False,
                 "raised instead of skipping: %s" % e)

        # 12 RestDefinition with no spec.resource.kind
        m, o = fresh("nokind")
        open(os.path.join(m, "restdefinition-port.yaml"), "a", encoding="utf-8").write(
            "---\nkind: RestDefinition\nspec:\n  oasPath: x\n")
        rc, txt = go(m, o)
        verdict("RestDefinition without resource.kind -> VOID names the file", 2,
                "VOID: restdefinition-port.yaml: RestDefinition with no spec.resource.kind", rc, txt)

        # 13 oasPath that no configmap mapping carries: its own VOID, not 'not loaded'
        m, o = fresh("unmapped")
        edit_rd(m, "restdefinition-port.yaml",
                lambda d: d["spec"].__setitem__("oasPath", "configmap://openstack/nope-oas/x.yaml"))
        rc, txt = go(m, o)
        verdict("oasPath with no configmap mapping -> VOID 'maps to no OAS file'", 2,
                "VOID: Port: oasPath 'configmap://openstack/nope-oas/x.yaml' maps to no OAS file via "
                + CMSCRIPT_REL, rc, txt)

        # 14 kind with an empty verbsDescription
        m, o = fresh("noverbs")
        edit_rd(m, "restdefinition-port.yaml",
                lambda d: d["spec"]["resource"].__setitem__("verbsDescription", []))
        rc, txt = go(m, o)
        verdict("kind with no verbsDescription -> VOID", 2, "VOID: Port: no verbsDescription entries", rc, txt)

        # 15 two findby declarations on one kind
        m, o = fresh("twofb")

        def dup(d):
            v = d["spec"]["resource"]["verbsDescription"]
            v.append(dict(next(x for x in v if x.get("action") == "findby")))
        edit_rd(m, "restdefinition-port.yaml", dup)
        rc, txt = go(m, o)
        verdict("two findby declarations -> VOID", 2, "VOID: Port: 2 findby declarations", rc, txt)

        # 16 control arms: each control firing is a VOID with its own text
        m, o = fresh("negctl")
        add_oas(o, "zz-neg.yaml", FAKE_PATH, "get")
        rc, txt = go(m, o)
        verdict("negative control resolving (literal) -> VOID", 2,
                "VOID: negative control resolved: resolver matches a fabricated path", rc, txt)
        m, o = fresh("negctl-shape")
        add_oas(o, "zz-neg.yaml", "/v1/zzz-does-not-exist/{other_name}", "get")
        rc, txt = go(m, o)
        verdict("negative control resolving by SHAPE only -> VOID", 2,
                "VOID: negative control resolved: resolver matches a fabricated path", rc, txt)
        m, o = fresh("vnegctl")
        add_oas(o, "zz-vneg.yaml", VCTRL_FAKE[1], "get")
        rc, txt = go(m, o)
        verdict("verb negative control resolving -> VOID", 2,
                "VOID: verb negative control resolved: resolver matches a fabricated path", rc, txt)
        m, o = fresh("vposctl")
        add_oas(o, "zz-vpos.yaml", VCTRL_REAL[1], "post")
        rc, txt = go(m, o)
        verdict("verb positive control resolving in TWO documents -> VOID", 2,
                "VOID: verb positive control did not resolve to exactly ironic-port.yaml", rc, txt)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    _flag_arms(case, r"^self-test assertions: \d+$")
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
