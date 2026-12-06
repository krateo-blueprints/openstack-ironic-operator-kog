#!/usr/bin/env python3
"""A `findby` that can never fire, carrying configuration that only findby reads.

THE DEFECT CLASS: a declaration the generator accepts and silently never uses.
Observe consults `findby` only when IsResourceKnown is false. IsResourceKnown builds
the GET and asks whether it is addressable -- and it has NO observation counter, so it
is a pure function of the CURRENT spec. There is no "first reconcile" during which
findby gets a turn. If the get's path parameters all resolve at reconcile 1, findby is
structurally unreachable, and its `queries` and `responseTransform` are dead config
that looks load-bearing.

MEASURED, not reasoned: tests/oasgen-generator/ironic_power_get_routing_test.go and
ironic_mapping_source_routing_test.go, at oasgen 0.61.0 AND 0.80.0, identical at both.

    ARM 1      {node_id} <- spec.node_id BY NAME      known=TRUE   (step 3)
    ARM M      {uuid}    <- spec.name via mapping     known=TRUE   (step 5)
    ARM S-PRE  {uuid}    <- status.uuid, no status    known=false
    ARM S-POST {uuid}    <- status.uuid, status SET   known=TRUE
    DISCRIM    a source resolving nowhere             known=false

WHY THIS SCREEN EXISTS AT ALL. NodePower gained a `get` on 2026-11-08. That silently
retired its findby -- including a `responseTransform`, an `include_children=true` query
added after measuring 3 nodes vs 17 on the collection, and an `identifiersMatchPolicy`.
Nothing noticed for FOUR MONTHS, and the manifest's own comments asserted the opposite
until they were corrected on 2026-11-18 and 2026-11-21. A screen is what makes the next
one loud on the PR that causes it.

BY-NAME IS ONE OF TWO ROUTES, and getting that wrong is why this is a screen and not a
one-line grep. A param resolves at reconcile 1 if a spec field shares its NAME (step 3
auto-populate) OR a requestFieldMapping points it at a `spec.*` path (step 5). A mapping
to `status.*` does NOT resolve before a create has published status, which is the single
reason Port's findby is reachable and the other five are not.

THREE OUTCOMES, because two are never enough. A param this screen cannot classify --
no mapping and not an identifier, so its presence in the spec depends on the OAS
*Create* schema -- is VOID (exit 2), not a pass. Guessing in the permissive direction is
how a screen reports clean having measured nothing.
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
    print("check-findby-reachability: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

# Config keys ONLY findby reads. `headers` is excluded deliberately: every verb carries
# the API-version header, so its presence says nothing about findby.
REPO_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
FINDBY_ONLY_SUBSTANTIVE = ("queries", "responseTransform")
FINDBY_ONLY_MINOR = ("identifiersMatchPolicy",)

# --- Accepted findings. Every entry needs the kind, the exact dead keys, and a REASON.
#     An entry that matches nothing is a FAILURE: a dead exemption silently accepts
#     whatever replaces it. This repo has already been bitten by exactly that.
ACCEPTED = [
    {
        "kind": "BaremetalNode",
        "dead": ("queries", "responseTransform"),
        "reason": (
            "Documented in-file 2026-11-21 as DEFENSIVE, not load-bearing. The get "
            "resolves {uuid} from spec.name at step 5, so findby cannot fire today. "
            "Both are kept on purpose: the responseTransform masks a write-only "
            "driver_info password (oasgen #309) and the include_children query exists "
            "because the collection omits child nodes (3 vs 17 measured). Removing "
            "either would be a behaviour change on a path that goes live again the "
            "moment this kind loses its get verb or its spec.name mapping."
        ),
    },
    {
        "kind": "NodePower",
        "dead": ("queries", "responseTransform"),
        "reason": (
            "Documented in-file 2026-11-18 (#121), five comments corrected. Same shape "
            "as BaremetalNode but via step 3: {node_id} auto-populates from "
            "spec.node_id BY NAME. Reachable only below oasgen 0.52.0, where #421 "
            "suppressed the spec property -- which is what evidence/"
            "blade06-rdc-log-2026-11-05.jsonl records. Kept as the pre-0.52.0 path."
        ),
    },
]


def path_params(p):
    return re.findall(r"\{([^}]+)\}", p or "")


def classify_param(param, mapping, identifiers):
    """-> ('spec'|'status'|'unknown', explanation)"""
    src = mapping.get(param)
    if src:
        if src.startswith("spec."):
            return "spec", "mapping -> %s (step 5, resolves at reconcile 1)" % src
        if src.startswith("status."):
            return "status", "mapping -> %s (absent until a create publishes it)" % src
        return "unknown", "mapping -> %s, which is neither spec.* nor status.*" % src
    if param in identifiers:
        return "spec", "identifier %r, so a mandatory spec field of the same name (step 3)" % param
    return "unknown", (
        "no mapping and not an identifier, so whether spec carries %r depends on the "
        "OAS *Create* schema, which this screen does not read" % param
    )


def audit(root="."):
    rows, voids = [], []
    files = sorted(glob.glob(os.path.join(root, "manifests/restdefinition-*.yaml")))
    for f in files:
        try:
            d = yaml.safe_load(open(f, encoding="utf-8"))
        except Exception as e:                      # a malformed document is not a pass
            voids.append((f, "does not parse: %s" % e))
            continue
        r = ((d or {}).get("spec") or {}).get("resource") or {}
        kind = r.get("kind", "?")
        identifiers = r.get("identifiers") or []
        verbs = r.get("verbsDescription") or []
        findbys = [v for v in verbs if v.get("action") == "findby"]
        gets = [v for v in verbs if v.get("action") == "get"]
        if not findbys:
            continue
        fb = findbys[0]
        dead_sub = tuple(k for k in FINDBY_ONLY_SUBSTANTIVE if fb.get(k) is not None)
        dead_min = tuple(k for k in FINDBY_ONLY_MINOR if fb.get(k) is not None)

        if not gets:
            rows.append((f, kind, True, "no get verb at all, so findby is the only observe path",
                         dead_sub, dead_min))
            continue
        g = gets[0]
        # BOTH FIELDS. `requestFieldMapping` is marked `// Deprecated: use FieldMapping
        # instead` in oasgen's API types (apis/restdefinitions/v1alpha1/types.go:636)
        # and mirrored "for backward compatibility" in rdc's getter. This repo is MIXED:
        # 14 verbs on the deprecated field, 2 on the current one, the latter documented
        # in restdefinition-node.yaml:213.
        #
        # Reading only the deprecated one -- which this screen did when first shipped --
        # made a migrated manifest VOID rather than classified. Safe direction, but it
        # would block `make check` the moment a get verb is migrated, and it measured
        # the wrong field. Found by the oasgen session MUTATION-TESTING the arms this
        # screen is built on: removing `applyFieldMapping` (the unified path) left them
        # green, because the fixtures set the deprecated field.
        #
        # Step 5 applies BOTH, so for "is this param resolvable at reconcile 1" the
        # union is what matters, not a preference.
        mapping, conflicts = {}, []
        # deprecated FIRST, current SECOND, mirroring builder.go:192-193 so the same
        # last-write-wins order applies here as on the wire.
        for key in ("requestFieldMapping", "fieldMapping"):
            for e in (g.get(key) or []):
                ip, src = e.get("inPath"), e.get("inCustomResource")
                if ip is None:
                    continue
                # PRECEDENCE, MEASURED at oasgen origin/main 2026-11-21 rather than
                # inferred -- and my inference was backwards before I read it:
                #
                #   builder.go:192  applyRequestFieldMapping(...)  // deprecated, FIRST
                #   builder.go:193  applyFieldMapping(...)         // current,    SECOND
                #   builder.go:261  Parameters[mapping.InPath] = strVal   (no guard)
                #   builder.go:425  Parameters[inPathSegments[0]] = str   (no guard)
                #
                # Both assign directly, so LAST WRITE WINS and the CURRENT field
                # overrides the deprecated one. ("Avoid overwriting existing values" at
                # :657 guards step 3's auto-populate only, which is why step 5 beats it.)
                #
                # So `fieldMapping` is iterated SECOND here and overwrites. An earlier
                # version of this screen returned VOID on a conflict, which was honest
                # while the precedence was unmeasured and is not any more: VOID should
                # mean "cannot tell", and this can be told. The conflict is still
                # surfaced, because declaring both fields with different sources for one
                # param is almost certainly unintended.
                if ip in mapping and mapping[ip] != src:
                    conflicts.append((ip, mapping[ip], src))
                mapping[ip] = src
        params = path_params(g.get("path"))
        if not params:
            voids.append((f, "the get's path %r declares no {param}; cannot classify"
                          % g.get("path")))
            continue
        why, blocked, unknown = [], False, False
        for p in params:
            cls, expl = classify_param(p, mapping, identifiers)
            why.append("{%s}: %s" % (p, expl))
            if cls == "status":
                blocked = True
            elif cls == "unknown":
                unknown = True
        if unknown:
            voids.append((f, "cannot classify every get param: " + "; ".join(why)))
            continue
        for ip, dep, cur in conflicts:
            why.append("NOTE {%s}: declared on BOTH fields (requestFieldMapping=%s, "
                       "fieldMapping=%s); the current field wins per builder.go:192-193, "
                       "and declaring both is almost certainly unintended" % (ip, dep, cur))
        rows.append((f, kind, blocked, "; ".join(why), dead_sub, dead_min))
    return files, rows, voids


def report(root=".", accepted=None, out=print):
    accepted = ACCEPTED if accepted is None else accepted
    files, rows, voids = audit(root)

    if not files:
        out("VOID: no manifests/restdefinition-*.yaml found under %r." % root)
        out("VOID: a clean run over zero documents is not a pass.")
        return 2
    if voids:
        out("VOID -- %d document(s) could not be classified. Not a pass, not a failure:" % len(voids))
        for f, why in voids:
            out("  %s\n    %s" % (os.path.relpath(f, root), why))
        return 2

    accepted_hits = {id(a): 0 for a in accepted}
    findings = []
    out("  %d document(s) with a findby:" % len(rows))
    for f, kind, reachable, why, dead_sub, dead_min in rows:
        rel = os.path.relpath(f, root)
        state = "REACHABLE" if reachable else "unreachable"
        keys = ",".join(dead_sub + dead_min)
        if not keys:
            extra = "no findby-only config"
        elif reachable:
            # NOT dead: a reachable findby reads this config, so say so rather than
            # printing "dead" beside every row and training the reader to skim it.
            extra = "findby-only config (LIVE): " + keys
        else:
            extra = "dead: " + keys
        out("    %-22s %-11s %s" % (kind, state, extra))
        if reachable or not dead_sub:
            continue
        acc = next((a for a in accepted
                    if a["kind"] == kind and tuple(sorted(a["dead"])) == tuple(sorted(dead_sub))), None)
        if acc:
            accepted_hits[id(acc)] += 1
            continue
        findings.append((rel, kind, dead_sub, why))

    dead_entries = [a for a in accepted if accepted_hits[id(a)] == 0]
    if dead_entries:
        out("")
        out("SCREEN BROKEN -- %d accepted entr(ies) matched NOTHING:" % len(dead_entries))
        for a in dead_entries:
            out("  %s / %s" % (a["kind"], ",".join(a["dead"])))
        out("  An exemption that matches nothing silently accepts whatever replaces it.")
        out("  Either the kind was renamed, the config moved, or the finding is fixed")
        out("  and the entry should be deleted. Refusing to report a pass.")
        return 2

    if findings:
        out("")
        out("FAIL -- %d findby verb(s) can never fire, carrying config only findby reads:" % len(findings))
        for rel, kind, dead, why in findings:
            out("  %s (%s)" % (rel, kind))
            out("    dead config: %s" % ", ".join(dead))
            out("    why unreachable: %s" % why)
        out("")
        out("  Either remove the dead config, or remove/retarget the get so findby can")
        out("  fire, or add an ACCEPTED entry here stating why it is kept deliberately.")
        return 1

    out("")
    out("PASS -- every findby either can fire, or carries no findby-only config, or is")
    out("        an accepted deliberate keep. %d accepted entr(ies), all matched."
          % len(accepted))
    return 0


# ---------------------------------------------------------------- calibration
# A screen that cannot fail is worth less than no screen, because it reports success.
# These fixtures are built here rather than listed, so they cannot rot.
SELFTEST = {
    # findby + a get whose param maps to spec.* -> UNREACHABLE, dead queries -> must FAIL
    "unreachable_with_dead_config": ({
        "spec": {"resource": {"kind": "Widget", "identifiers": ["name"], "verbsDescription": [
            {"action": "findby", "method": "GET", "path": "/v1/widgets",
             "queries": [{"name": "deep", "value": "true"}]},
            {"action": "get", "method": "GET", "path": "/v1/widgets/{uuid}",
             "requestFieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.name"}]},
        ]}}}, 1),
    # the SAME shape but the mapping reads status -> REACHABLE -> must PASS.
    # This is the discriminating pair: only the mapping SOURCE differs.
    "reachable_via_status": ({
        "spec": {"resource": {"kind": "Widget", "identifiers": ["name"], "verbsDescription": [
            {"action": "findby", "method": "GET", "path": "/v1/widgets",
             "queries": [{"name": "deep", "value": "true"}]},
            {"action": "get", "method": "GET", "path": "/v1/widgets/{uuid}",
             "requestFieldMapping": [{"inPath": "uuid", "inCustomResource": "status.uuid"}]},
        ]}}}, 0),
    # unreachable but carrying NO findby-only config -> nothing is dying -> PASS
    "unreachable_but_nothing_dies": ({
        "spec": {"resource": {"kind": "Widget", "identifiers": ["name"], "verbsDescription": [
            {"action": "findby", "method": "GET", "path": "/v1/widgets"},
            {"action": "get", "method": "GET", "path": "/v1/widgets/{uuid}",
             "requestFieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.name"}]},
        ]}}}, 0),
    # no get at all -> findby IS the observe path -> PASS even with queries
    "no_get_verb": ({
        "spec": {"resource": {"kind": "Widget", "identifiers": ["node_id"], "verbsDescription": [
            {"action": "findby", "method": "GET", "path": "/v1/widgets",
             "queries": [{"name": "deep", "value": "true"}]},
            {"action": "create", "method": "PUT", "path": "/v1/widgets/{node_id}/x"},
        ]}}}, 0),
    # THE MIGRATED SHAPE: same as unreachable_with_dead_config but on the CURRENT
    # field. Must give the IDENTICAL verdict, or the screen measures the field rather
    # than the mechanism. This arm is the regression test for the bug that shipped.
    "unreachable_via_current_fieldMapping": ({
        "spec": {"resource": {"kind": "Widget", "identifiers": ["name"], "verbsDescription": [
            {"action": "findby", "method": "GET", "path": "/v1/widgets",
             "queries": [{"name": "deep", "value": "true"}]},
            {"action": "get", "method": "GET", "path": "/v1/widgets/{uuid}",
             "fieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.name"}]},
        ]}}}, 1),
    # status.* on the CURRENT field must also behave like its deprecated twin
    "reachable_via_current_status": ({
        "spec": {"resource": {"kind": "Widget", "identifiers": ["name"], "verbsDescription": [
            {"action": "findby", "method": "GET", "path": "/v1/widgets",
             "queries": [{"name": "deep", "value": "true"}]},
            {"action": "get", "method": "GET", "path": "/v1/widgets/{uuid}",
             "fieldMapping": [{"inPath": "uuid", "inCustomResource": "status.uuid"}]},
        ]}}}, 0),
    # BOTH fields, SAME source -> agree, so classify normally
    "both_fields_agreeing": ({
        "spec": {"resource": {"kind": "Widget", "identifiers": ["name"], "verbsDescription": [
            {"action": "findby", "method": "GET", "path": "/v1/widgets",
             "queries": [{"name": "deep", "value": "true"}]},
            {"action": "get", "method": "GET", "path": "/v1/widgets/{uuid}",
             "fieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.name"}],
             "requestFieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.name"}]},
        ]}}}, 1),
    # BOTH fields, CONFLICTING sources -> the CURRENT field wins (measured precedence),
    # and the conflict is surfaced as a NOTE rather than guessed at or turned into a VOID
    "both_fields_conflicting": ({
        "spec": {"resource": {"kind": "Widget", "identifiers": ["name"], "verbsDescription": [
            {"action": "findby", "method": "GET", "path": "/v1/widgets",
             "queries": [{"name": "deep", "value": "true"}]},
            {"action": "get", "method": "GET", "path": "/v1/widgets/{uuid}",
             "fieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.name"}],
             "requestFieldMapping": [{"inPath": "uuid", "inCustomResource": "status.uuid"}]},
        ]}}}, 1),   # resolves to fieldMapping (spec.name) per the measured precedence
    # a param neither mapped nor an identifier -> UNCLASSIFIABLE -> VOID, not a pass
    "unclassifiable_param": ({
        "spec": {"resource": {"kind": "Widget", "identifiers": ["name"], "verbsDescription": [
            {"action": "findby", "method": "GET", "path": "/v1/widgets",
             "queries": [{"name": "deep", "value": "true"}]},
            {"action": "get", "method": "GET", "path": "/v1/widgets/{mystery}"},
        ]}}}, 2),
}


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


def _widget(verbs, identifiers=("name",)):
    return {"spec": {"resource": {"kind": "Widget", "identifiers": list(identifiers),
                                  "verbsDescription": verbs}}}


FB_Q = {"action": "findby", "method": "GET", "path": "/v1/widgets",
        "queries": [{"name": "deep", "value": "true"}]}


def _get(path, **kw):
    return dict({"action": "get", "method": "GET", "path": path}, **kw)


def extra_arms(base):
    """Rules that had no arm at all (found by mutating each `if` to `if False and (...)`),
    and exact-text arms for the verdicts report() prints. The old arms drove audit()
    directly and compared an exit-shaped integer, so report() -- every VOID, FAIL, PASS and
    exemption rule -- was never run by the self-test."""
    fails = 0
    n = [0]

    def arm(name, cond, detail=""):
        nonlocal fails
        n[0] += 1
        if not cond:
            fails += 1
        print("  %s %-34s %s" % ("ok   " if cond else "FAIL ", name, "" if cond else detail))

    def mk(tag, doc, raw=None):
        root = os.path.join(base, "x-" + tag)
        os.makedirs(os.path.join(root, "manifests"), exist_ok=True)
        with open(os.path.join(root, "manifests", "restdefinition-w.yaml"), "w",
                  encoding="utf-8") as fh:
            if raw is not None:
                fh.write(raw)
            else:
                yaml.safe_dump(doc, fh)
        return root

    def rep_(root, accepted):
        buf = []
        rc = report(root, accepted, buf.append)
        return rc, "\n".join(buf).split("\n")

    def verdict(name, want_rc, rc, lines, want, whole=True):
        """want: list of lines that must ALL be present (exact). A right exit with the
        wrong text is reported apart from a wrong exit."""
        missing = [w for w in want if w not in lines]
        if rc == want_rc and not missing:
            arm(name, True)
        elif rc == want_rc:
            arm(name, False, "right exit (rc=%s), wrong reason: missing %r in %r" % (rc, missing, lines))
        else:
            arm(name, False, "wrong exit: rc=%s want %s" % (rc, want_rc))

    # --- audit(): exact row contents for rules with no arm
    f = lambda root: os.path.join(root, "manifests", "restdefinition-w.yaml")  # noqa: E731

    r = mk("ident", _widget([FB_Q, _get("/v1/widgets/{name}")]))
    _, rows, voids = audit(r)
    arm("identifier route (step 3)",
        voids == [] and rows == [(f(r), "Widget", False,
        "{name}: identifier 'name', so a mandatory spec field of the same name (step 3)",
        ("queries",), ())], "%r %r" % (rows, voids))

    r = mk("nofb", _widget([_get("/v1/widgets/{name}")]))
    arm("no findby -> no row, no void", audit(r)[1:] == ([], []), "%r" % (audit(r)[1:],))

    r = mk("noip", _widget([FB_Q, _get("/v1/widgets/{uuid}", requestFieldMapping=[
        {"inCustomResource": "spec.aaa"}, {"inCustomResource": "spec.bbb"},
        {"inPath": "uuid", "inCustomResource": "status.uuid"}])]))
    _, rows, voids = audit(r)
    arm("mapping with no inPath is skipped",
        voids == [] and len(rows) == 1 and rows[0][3] ==
        "{uuid}: mapping -> status.uuid (absent until a create publishes it)" and rows[0][2] is True,
        "%r %r" % (rows, voids))

    r = mk("conflict", _widget([FB_Q, _get("/v1/widgets/{uuid}",
        fieldMapping=[{"inPath": "uuid", "inCustomResource": "spec.name"}],
        requestFieldMapping=[{"inPath": "uuid", "inCustomResource": "status.uuid"}])]))
    _, rows, voids = audit(r)
    arm("conflicting fields -> NOTE, current field wins",
        voids == [] and rows[0][2] is False and rows[0][3] ==
        "{uuid}: mapping -> spec.name (step 5, resolves at reconcile 1); NOTE {uuid}: declared on "
        "BOTH fields (requestFieldMapping=status.uuid, fieldMapping=spec.name); the current field "
        "wins per builder.go:192-193, and declaring both is almost certainly unintended",
        "%r" % (rows,))
    r = mk("agree", _widget([FB_Q, _get("/v1/widgets/{uuid}",
        fieldMapping=[{"inPath": "uuid", "inCustomResource": "spec.name"}],
        requestFieldMapping=[{"inPath": "uuid", "inCustomResource": "spec.name"}])]))
    _, rows, voids = audit(r)
    arm("agreeing fields -> no NOTE", voids == [] and "NOTE" not in rows[0][3], "%r" % (rows,))

    r = mk("noparam", _widget([FB_Q, _get("/v1/widgets")]))
    _, rows, voids = audit(r)
    arm("get path with no {param} -> VOID",
        rows == [] and [v[1] for v in voids] ==
        ["the get's path '/v1/widgets' declares no {param}; cannot classify"], "%r" % (voids,))

    r = mk("oddsrc", _widget([FB_Q, _get("/v1/widgets/{uuid}", requestFieldMapping=[
        {"inPath": "uuid", "inCustomResource": "metadata.name"}])]))
    _, rows, voids = audit(r)
    arm("mapping from neither spec nor status -> VOID",
        rows == [] and [v[1] for v in voids] ==
        ["cannot classify every get param: {uuid}: mapping -> metadata.name, which is neither "
         "spec.* nor status.*"], "%r" % (voids,))

    r = mk("unparse", None, raw="a: [unclosed\n")
    _, rows, voids = audit(r)
    arm("unparseable manifest -> VOID",
        rows == [] and len(voids) == 1 and voids[0][1].startswith("does not parse: "), "%r" % (voids,))

    # --- report(): every verdict, exact lines
    unreach = _widget([FB_Q, _get("/v1/widgets/{uuid}", requestFieldMapping=[
        {"inPath": "uuid", "inCustomResource": "spec.name"}])])
    why = "{uuid}: mapping -> spec.name (step 5, resolves at reconcile 1)"
    r = mk("rep-fail", unreach)
    rc, ln = rep_(r, [])
    verdict("report: dead findby config -> FAIL, rc 1", 1, rc, ln, [
        "    Widget                 unreachable dead: queries",
        "FAIL -- 1 findby verb(s) can never fire, carrying config only findby reads:",
        "  manifests/restdefinition-w.yaml (Widget)",
        "    dead config: queries",
        "    why unreachable: " + why])
    arm("report: FAIL never also says PASS", not any(l.startswith("PASS") for l in ln))

    ok_acc = [{"kind": "Widget", "dead": ("queries",), "reason": "r"}]
    rc, ln = rep_(r, ok_acc)
    verdict("report: an ACCEPTED entry waives it -> PASS, rc 0", 0, rc, ln, [
        "PASS -- every findby either can fire, or carries no findby-only config, or is",
        "        an accepted deliberate keep. 1 accepted entr(ies), all matched."])
    arm("report: waived finding prints no FAIL", not any(l.startswith("FAIL") for l in ln))

    rc, ln = rep_(r, [{"kind": "Widget", "dead": ("responseTransform",), "reason": "r"}])
    verdict("report: exemption for DIFFERENT dead keys matches nothing -> SCREEN BROKEN rc 2", 2, rc, ln,
            ["SCREEN BROKEN -- 1 accepted entr(ies) matched NOTHING:", "  Widget / responseTransform"])
    # ALONE, so first-match order cannot hide a kind clause that stopped being compared.
    rc, ln = rep_(r, [{"kind": "Other", "dead": ("queries",), "reason": "r"}])
    verdict("report: exemption for another KIND matches nothing -> rc 2", 2, rc, ln,
            ["SCREEN BROKEN -- 1 accepted entr(ies) matched NOTHING:", "  Other / queries"])
    arm("report: a wrong-kind exemption does not waive the finding", not any(
        l.startswith("PASS") for l in ln))
    rc, ln = rep_(r, ok_acc + [{"kind": "Other", "dead": ("queries",), "reason": "r"}])
    verdict("report: one matched + one unmatched entry -> rc 2, names only the unmatched", 2, rc, ln,
            ["SCREEN BROKEN -- 1 accepted entr(ies) matched NOTHING:", "  Other / queries"])
    arm("report: the matched entry is not listed as dead", "  Widget / queries" not in ln)

    r = mk("rep-live", _widget([FB_Q, _get("/v1/widgets/{uuid}", requestFieldMapping=[
        {"inPath": "uuid", "inCustomResource": "status.uuid"}])]))
    rc, ln = rep_(r, [])
    verdict("report: reachable findby -> rc 0, row says LIVE", 0, rc, ln, [
        "    Widget                 REACHABLE   findby-only config (LIVE): queries",
        "PASS -- every findby either can fire, or carries no findby-only config, or is"])

    r = mk("rep-nocfg", _widget([{"action": "findby", "method": "GET", "path": "/v1/widgets"},
                                 _get("/v1/widgets/{uuid}", requestFieldMapping=[
                                     {"inPath": "uuid", "inCustomResource": "spec.name"}])]))
    rc, ln = rep_(r, [])
    verdict("report: nothing dies -> row says no findby-only config", 0, rc, ln,
            ["    Widget                 unreachable no findby-only config"])

    r = mk("rep-minor", _widget([{"action": "findby", "method": "GET", "path": "/v1/widgets",
                                  "identifiersMatchPolicy": "all"},
                                 _get("/v1/widgets/{uuid}", requestFieldMapping=[
                                     {"inPath": "uuid", "inCustomResource": "spec.name"}])]))
    rc, ln = rep_(r, [])
    verdict("report: only the MINOR key is dead -> shown, not a finding", 0, rc, ln,
            ["    Widget                 unreachable dead: identifiersMatchPolicy"])

    root = os.path.join(base, "x-empty")
    os.makedirs(os.path.join(root, "manifests"), exist_ok=True)
    rc, ln = rep_(root, [])
    verdict("report: no manifests -> VOID, rc 2", 2, rc, ln, [
        "VOID: no manifests/restdefinition-*.yaml found under %r." % root,
        "VOID: a clean run over zero documents is not a pass."])

    r = mk("rep-void", _widget([FB_Q, _get("/v1/widgets/{mystery}")]))
    rc, ln = rep_(r, [])
    verdict("report: an unclassifiable document -> VOID, rc 2", 2, rc, ln, [
        "VOID -- 1 document(s) could not be classified. Not a pass, not a failure:",
        "    cannot classify every get param: {mystery}: no mapping and not an identifier, so "
        "whether spec carries 'mystery' depends on the OAS *Create* schema, which this screen "
        "does not read"])
    arm("report: a VOID run never prints PASS", not any(l.startswith("PASS") for l in ln))

    _flag_arms(arm, r"^SELF-TEST: (\d+)/\1 assertions passed$")
    print("  (%d extra arms)" % n[0])
    return fails, n[0]


_SPEC5 = "{uuid}: mapping -> spec.name (step 5, resolves at reconcile 1)"
_STAT = "{uuid}: mapping -> status.uuid (absent until a create publishes it)"
WHY_PREFIX = {
    "unreachable_with_dead_config": _SPEC5,
    "reachable_via_status": _STAT,
    "unreachable_but_nothing_dies": _SPEC5,
    "no_get_verb": "no get verb at all, so findby is the only observe path",
    "unreachable_via_current_fieldMapping": _SPEC5,
    "reachable_via_current_status": _STAT,
    "both_fields_agreeing": _SPEC5,
    "both_fields_conflicting": _SPEC5 + "; NOTE {uuid}: declared on BOTH fields",
    "unclassifiable_param": "cannot classify every get param: {mystery}: no mapping and not an identifier",
}


def self_test():
    import tempfile
    fails = 0
    base = tempfile.mkdtemp()
    print("SELF-TEST (fixtures under %s)" % base)
    for name, (doc, want) in sorted(SELFTEST.items()):
        root = os.path.join(base, name)
        os.makedirs(os.path.join(root, "manifests"), exist_ok=True)
        with open(os.path.join(root, "manifests", "restdefinition-w.yaml"), "w",
                  encoding="utf-8") as fh:
            yaml.safe_dump(doc, fh)
        # the fixture kinds are "Widget", which no ACCEPTED entry names, so a finding
        # here is a real finding; but ACCEPTED would then match nothing and return 2.
        # Run the audit directly so the dead-exemption guard does not mask the arm.
        files, rows, voids = audit(root)
        if voids:
            got = 2
        elif not files:
            got = 2
        else:
            got = 0
            for f, kind, reachable, why, dead_sub, dead_min in rows:
                if not reachable and dead_sub:
                    got = 1
        # THE REASON, not just the exit: an arm that compared only `got` passed when the
        # fixture reached its verdict by an unrelated route. Pinned to the START of the
        # row's explanation (or the VOID text), exactly.
        reason = (voids[0][1] if voids else (rows[0][3] if rows else ""))
        reason_ok = reason.startswith(WHY_PREFIX[name])
        mark = "ok   " if (got == want and reason_ok) else "FAIL "
        if got != want or not reason_ok:
            fails = 1
        note = ""
        if got == want and not reason_ok:
            note = "  -- right exit, wrong reason: %r does not start with %r" % (reason, WHY_PREFIX[name])
        print("  %s %-34s expected %d, got %d%s" % (mark, name, want, got, note))

    ef, en = extra_arms(base)
    fails += ef

    # the real tree must classify cleanly -- no VOIDs
    files, rows, voids = audit(REPO_ROOT)
    ok = files and not voids
    print("  %s %-34s %d doc(s), %d void(s)"
          % ("ok   " if ok else "FAIL ", "the real tree classifies", len(rows), len(voids)))
    if not ok:
        fails = 1

    # and the ACCEPTED list must not be vacuous
    nonempty = len(ACCEPTED) > 0
    print("  %s %-34s %d entr(ies)"
          % ("ok   " if nonempty else "FAIL ", "ACCEPTED is not empty", len(ACCEPTED)))
    if not nonempty:
        fails = 1

    if fails:
        print("SELF-TEST FAILED")
        return 2
    total = len(SELFTEST) + en + 2
    print("SELF-TEST: %d/%d assertions passed" % (total, total))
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
    if _WANT_SELFTEST:
        sys.exit(self_test())
    sys.exit(report(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")))
