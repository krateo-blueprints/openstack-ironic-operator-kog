#!/usr/bin/env python3
"""A BMC password must never be able to reach CR status (#261).

TWO INDEPENDENT LAYERS keep `driver_info.redfish_password` out of status today, and
both are measured safe. Nothing enforced either, so a future edit could drop one -- or
both -- and every other screen would stay green while a credential our own blade
manifests carry in spec became readable, in etcd, by anyone with `get` on the CR.

  LAYER 1  no RestDefinition's `additionalStatusFields` allowlist admits it
           (assertions 1 and 3)
  LAYER 2  `node`'s observe verbs strip it with a `responseTransform`
           (assertion 2)

ASSERTIONS
  1. No `additionalStatusFields` entry, in ANY tracked RestDefinition, matches
     password|secret|key|token|credential (case-insensitive).
  2. For the RestDefinition whose resource kind is BaremetalNode, a responseTransform
     that deletes `redfish_password` is present on EVERY verb that can return
     driver_info. "Every verb" is ENUMERATED, in two independent ways, and the union is
     required:
       a. by ACTION: every `get` and `findby` verb in the manifest -- the observe verbs,
          which are what populate status. This enumerates what the manifest DECLARES.
       b. by OAS: every verb whose (path, method) the node OAS says returns a schema
          containing `driver_info`, found by resolving the success response `$ref`.
          This enumerates what the API RETURNS, so a verb added later is caught even if
          nobody thinks of it as an observe verb.
     A verb found by (b) and not by (a) that carries no transform must be listed in
     ACCEPTED_UNTRANSFORMED with a reason. An accepted entry that matches no such verb
     is itself a FAILURE: a dead exemption silently accepts the next real one.
  3. `driver_info` (or anything beneath it) is in no allowlist.

THREE OUTCOMES, DISTINCT EXIT CODES, VOID EVALUATED FIRST
  0  PASS
  1  FAIL  -- a finding; the message names the offending field
  3  VOID  -- the instrument could not measure. NOT A PASS.
  (2 is argparse's refusal of a bad argument.)
Every fact the verdict depends on is gathered by `measure()`, then `void_reasons()` is
consulted BEFORE any finding is looked at. A broken instrument therefore cannot print a
verdict. Inside `void_reasons()` the detector is run on a synthetic fixture first and
must fire and name the planted field; if it does not, the run is VOID rather than a
pass that looked at nothing.

SCOPE IS GIT'S TRACKED SET, not a filesystem walk. `.claude/worktrees` holds stale full
copies of this repo, and a walk reads them; `git ls-files` cannot.

The synthetic positive control is PERMANENT coverage: no healthy config can exercise a
detector whose positive case is a defect, so it must never be removed as unexercised.
"""
import argparse
import copy
import os
import re
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("check-bmc-secret-in-status: PyYAML missing -- VOID, NOT a pass", file=sys.stderr)
    sys.exit(3)

PASS, FAIL, VOID = 0, 1, 3
SECRETISH = re.compile(r"password|secret|key|token|credential", re.I)
STRIPS = re.compile(r"del\(\s*\.driver_info\.redfish_password\s*\)|"
                    r"\.driver_info\s*\|=\s*del\(\s*\.redfish_password\s*\)")
OBSERVE = ("get", "findby")
NODE_KIND = "BaremetalNode"

# verbs the OAS says return driver_info that are deliberately NOT transformed:
# (action) -> reason. Must match a real verb or the screen fails.
ACCEPTED_UNTRANSFORMED = {
    "create": "Rests on layer 1 (assertion 3): no allowlist admits driver_info. Ironic masks "
              "driver_info.redfish_password as '******' -- MEASURED at "
              "manifests/restdefinition-node.yaml:95 (783-PATCH non-convergence run) and :258 "
              "(three arms plus a clean baseline control) -- but both measured OBSERVE "
              "responses only. No create response has been measured; masking is likely an "
              "API-wide property rather than per-verb, but that is inference. If layer 1 "
              "were dropped, this verb would be exposed.",
    "update": "Same as create: the PATCH response is the Node schema. No update response "
              "has been measured; see the create entry for what was and was not.",
}

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


# ---------------------------------------------------------------- measuring
def tracked_restdefinition_files(repo):
    """Tracked files that declare a RestDefinition. Never walks the filesystem."""
    r = subprocess.run(["git", "-C", repo, "ls-files", "-z"], capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("git ls-files failed in %s: %s" % (repo, r.stderr.decode()[:200]))
    out = []
    for rel in r.stdout.decode().split("\0"):
        if not rel.endswith((".yaml", ".yml")):
            continue
        try:
            text = open(os.path.join(repo, rel), encoding="utf-8").read()
        except OSError:
            continue
        if re.search(r"^kind: RestDefinition\s*$", text, re.M):
            out.append(rel)
    return out


def load_rds(paths, repo):
    """-> (list of (path, doc), parse_errors)."""
    rds, errs = [], []
    for p in paths:
        full = p if os.path.isabs(p) else os.path.join(repo, p)
        try:
            for d in yaml.safe_load_all(open(full, encoding="utf-8")):
                if isinstance(d, dict) and d.get("kind") == "RestDefinition":
                    rds.append((p, d))
        except (yaml.YAMLError, OSError) as e:
            errs.append("%s: %s" % (p, str(e).splitlines()[0]))
    return rds, errs


def verbs_of(rd):
    return (rd.get("spec", {}).get("resource", {}) or {}).get("verbsDescription") or []


def resolve(schema, doc):
    seen = 0
    while isinstance(schema, dict) and "$ref" in schema and seen < 20:
        node = doc
        for part in schema["$ref"].lstrip("#/").split("/"):
            node = node.get(part, {}) if isinstance(node, dict) else {}
        schema, seen = node, seen + 1
    return schema if isinstance(schema, dict) else {}


def oas_verbs_returning_driver_info(oas):
    """{(method_lower, path)} whose 2xx application/json schema has driver_info."""
    found = set()
    for path, ops in (oas.get("paths") or {}).items():
        for method, op in (ops or {}).items():
            if not isinstance(op, dict):
                continue
            for code, resp in (op.get("responses") or {}).items():
                if not str(code).startswith("2") or not isinstance(resp, dict):
                    continue
                sch = resolve((resp.get("content", {}).get("application/json") or {})
                              .get("schema"), oas)
                if "driver_info" in (sch.get("properties") or {}):
                    found.add((method.lower(), path))
    return found


def oas_path_for(rd, repo):
    m = re.match(r"configmap://[^/]+/([^/]+)-oas/", rd["spec"].get("oasPath", ""))
    if not m:
        return None
    p = os.path.join(repo, "oas", m.group(1) + ".yaml")
    return p if os.path.exists(p) else None


def measure(repo, files=None):
    """Gather every fact. Does NOT judge."""
    m = {"errors": [], "rds": [], "node": None, "oas": None, "oas_err": None}
    paths = files if files is not None else tracked_restdefinition_files(repo)
    m["paths"] = paths
    m["rds"], m["errors"] = load_rds(paths, repo)
    nodes = [(p, d) for p, d in m["rds"]
             if (d.get("spec", {}).get("resource", {}) or {}).get("kind") == NODE_KIND]
    m["node"] = nodes[0] if len(nodes) == 1 else None
    m["node_count"] = len(nodes)
    if m["node"]:
        op = oas_path_for(m["node"][1], repo)
        if op:
            try:
                m["oas"] = yaml.safe_load(open(op, encoding="utf-8"))
            except (yaml.YAMLError, OSError) as e:
                m["oas_err"] = str(e).splitlines()[0]
    return m


# ----------------------------------------------------------------- judging
def findings(m):
    """-> list of finding strings. Assumes the measurement is valid (see void_reasons)."""
    out = []
    for path, rd in m["rds"]:
        name = rd.get("metadata", {}).get("name", "?")
        for entry in ((rd["spec"].get("resource") or {}).get("additionalStatusFields") or []):
            if SECRETISH.search(str(entry)):
                out.append("%s (%s): additionalStatusFields entry '%s' matches a secret-ish "
                           "pattern" % (path, name, entry))
            top = str(entry).replace("[", ".").split(".")[0]
            if top == "driver_info":
                out.append("%s (%s): additionalStatusFields admits '%s' -- driver_info carries "
                           "redfish_password" % (path, name, entry))
    if m["node"] and m["oas"] is not None:
        path, rd = m["node"]
        verbs = verbs_of(rd)
        by_oas = oas_verbs_returning_driver_info(m["oas"])
        required, accepted_hit = [], set()
        for v in verbs:
            key = ((v.get("method") or "").lower(), v.get("path"))
            if v.get("action") in OBSERVE:
                required.append(v)
            elif key in by_oas:
                if v.get("action") in ACCEPTED_UNTRANSFORMED:
                    accepted_hit.add(v["action"])
                else:
                    required.append(v)
        for v in required:
            tr = (v.get("responseTransform") or {}).get("inline", "")
            if not STRIPS.search(tr):
                out.append("%s: node verb '%s' (%s %s) has no responseTransform deleting "
                           "redfish_password" % (path, v.get("action"), v.get("method"),
                                                 v.get("path")))
        for a in ACCEPTED_UNTRANSFORMED:
            if a not in accepted_hit:
                out.append("ACCEPTED_UNTRANSFORMED entry '%s' matches no node verb that the "
                           "OAS says returns driver_info -- dead exemption" % a)
    return out


def synthetic_manifest(allowlist):
    return {"kind": "RestDefinition", "metadata": {"name": "synthetic"},
            "spec": {"oasPath": "configmap://x/y-oas/z.yaml",
                     "resource": {"kind": "Synthetic", "additionalStatusFields": allowlist,
                                  "verbsDescription": []}}}


def void_reasons(m):
    """Evaluated BEFORE any verdict. Non-empty means the run measured nothing usable."""
    v = []
    if m["errors"]:
        v += ["YAML/IO error: " + e for e in m["errors"]]
    if not m["rds"]:
        v.append("zero RestDefinitions parsed")
    if m["node_count"] != 1:
        v.append("expected exactly one %s RestDefinition, found %d" % (NODE_KIND, m["node_count"]))
    elif m["oas_err"]:
        v.append("node OAS unparseable: " + m["oas_err"])
    elif m["oas"] is None:
        v.append("node OAS file not found under oas/")
    elif not oas_verbs_returning_driver_info(m["oas"]):
        v.append("node OAS shows no verb returning driver_info -- enumeration (b) is empty")
    elif m["node"] and not any(x.get("action") in OBSERVE for x in verbs_of(m["node"][1])):
        v.append("node declares no get/findby verb -- enumeration (a) is empty")
    # Detector self-check: it must fire on a planted field and NAME it, or its silence
    # on the real manifests means nothing.
    probe = findings({"rds": [("synthetic", synthetic_manifest(["uuid", "redfish_password"]))],
                      "node": None, "oas": None})
    if not any("redfish_password" in f for f in probe):
        v.append("detector did not fire on a planted redfish_password -- it cannot see")
    return v


def run(repo, files=None, out=sys.stdout):
    try:
        m = measure(repo, files)
    except RuntimeError as e:
        print("VOID (exit %d): %s -- this is NOT a pass." % (VOID, e), file=out)
        return VOID
    vr = void_reasons(m)
    if vr:                                   # VOID FIRST
        print("VOID (exit %d): the check could not measure -- this is NOT a pass." % VOID, file=out)
        for r in vr:
            print("  - " + r, file=out)
        return VOID
    fs = findings(m)
    if fs:
        print("FAIL (exit %d): %d finding(s)" % (FAIL, len(fs)), file=out)
        for f in fs:
            print("  - " + f, file=out)
        return FAIL
    n = sum(len((rd["spec"].get("resource") or {}).get("additionalStatusFields") or [])
            for _, rd in m["rds"])
    print("PASS (exit 0): %d RestDefinitions, %d allowlist entries, no secret-ish entry, "
          "no driver_info, node observe verbs strip redfish_password" % (len(m["rds"]), n),
          file=out)
    return PASS


# --------------------------------------------------------------- self-test
def selftest():
    fails, n = [], 0

    # Counted expressions, not `if`s: the nightly sweep mutates every `if`, and a harness
    # `if` is a survivor no arm can kill (a mutant that hides failures passes on a clean run).
    def expect(label, cond):
        nonlocal n
        n += 1
        print("  %s %s" % ("ok  " if cond else "FAIL", label))
        fails.extend([] if cond else [label])

    me = os.path.abspath(__file__)

    def cli(args, cwd=None):
        r = subprocess.run([sys.executable, "-I", me] + args, capture_output=True,
                           text=True, cwd=cwd)
        return r.returncode, r.stdout + r.stderr

    with tempfile.TemporaryDirectory() as t:
        def write(name, doc):
            p = os.path.join(t, name)
            with open(p, "w") as f:
                yaml.safe_dump(doc, f)
            return p

        real_node = [d for _, d in load_rds(["manifests/restdefinition-node.yaml"], ROOT)[0]][0]

        # --files mode keeps node requirement, so give each arm the real node plus a variant.
        def arm(extra=None, node=None):
            files = [write("node.yaml", node or real_node)]
            if extra:
                files.append(write("extra.yaml", extra))
            return ["--repo", ROOT, "--files"] + files

        # POSITIVE: planted redfish_password FAILS and NAMES it.
        rc, out = cli(arm(synthetic_manifest(["uuid", "redfish_password"])))
        expect("positive: planted redfish_password -> exit 1", rc == FAIL)
        expect("positive: message NAMES redfish_password", "'redfish_password'" in out)
        rc, out = cli(arm(synthetic_manifest(["uuid", "driver_info"])))
        expect("assertion 3: driver_info admitted -> exit 1 naming it",
               rc == FAIL and "admits 'driver_info'" in out)
        rc, out = cli(arm(synthetic_manifest(["bmc_token"])))
        expect("assertion 1: pattern 'token' -> exit 1 naming bmc_token",
               rc == FAIL and "'bmc_token'" in out)

        # assertion 2, each verb stripped of its transform INDIVIDUALLY.
        for action in ("get", "findby"):
            n2 = copy.deepcopy(real_node)
            for v in n2["spec"]["resource"]["verbsDescription"]:
                if v["action"] == action:
                    v.pop("responseTransform", None)
            rc, out = cli(arm(node=n2))
            expect("assertion 2: transform dropped on %s ONLY -> exit 1 naming the verb" % action,
                   rc == FAIL and "node verb '%s'" % action in out)
        n2 = copy.deepcopy(real_node)
        for v in n2["spec"]["resource"]["verbsDescription"]:
            if v["action"] == "get":
                v["responseTransform"] = {"inline": "."}
        rc, out = cli(arm(node=n2))
        expect("assertion 2: a transform that does NOT strip it -> exit 1", rc == FAIL)

        n2 = copy.deepcopy(real_node)
        n2["spec"]["resource"]["verbsDescription"] = [
            v for v in n2["spec"]["resource"]["verbsDescription"] if v["action"] != "update"]
        rc, out = cli(arm(node=n2))
        expect("accepted entry matching no verb -> exit 1 'dead exemption'",
               rc == FAIL and "dead exemption" in out)
        n2 = copy.deepcopy(real_node)
        for v in n2["spec"]["resource"]["verbsDescription"]:
            if v["action"] == "update":
                v["action"] = "somenewverb"   # returns driver_info per the OAS, not accepted by name
        rc, out = cli(arm(node=n2))
        expect("new verb returning driver_info with no transform -> exit 1 naming it",
               rc == FAIL and "node verb 'somenewverb'" in out)

        # NEGATIVE: the real tracked manifests PASS.
        rc, out = cli(["--repo", ROOT])
        expect("negative: real manifests -> exit 0 (%s)" % out.strip().splitlines()[0][:40],
               rc == PASS)

        # VOID arms, each distinct from FAIL.
        rc, out = cli(["--repo", ROOT, "--files"])
        expect("void: zero RestDefinitions -> exit 3 'NOT a pass'",
               rc == VOID and "NOT a pass" in out and "zero RestDefinitions" in out)
        bad = os.path.join(t, "bad.yaml")
        open(bad, "w").write("kind: RestDefinition\nspec: [unclosed\n")
        rc, out = cli(["--repo", ROOT, "--files", bad])
        expect("void: YAML parse error -> exit 3 'NOT a pass'",
               rc == VOID and "NOT a pass" in out and "YAML/IO error" in out)
        rc, out = cli(["--repo", ROOT, "--files", write("only.yaml",
                                                         synthetic_manifest(["uuid"]))])
        expect("void: no BaremetalNode RD -> exit 3 (a clean allowlist must not pass alone)",
               rc == VOID and "expected exactly one %s RestDefinition, found 0" % NODE_KIND in out)
        rc, out = cli(["--repo", t])
        expect("void: --repo that is not a git checkout -> exit 3 naming git ls-files",
               rc == VOID and "git ls-files failed in" in out and "NOT a pass" in out)

        # Each node-side VOID, driven through run() on a minimal repo, by its reason.
        import io
        oas_name = re.match(r"configmap://[^/]+/([^/]+)-oas/", real_node["spec"]["oasPath"]).group(1)
        real_oas = open(os.path.join(ROOT, "oas", oas_name + ".yaml"), encoding="utf-8").read()

        def node_run(node, oas_text):
            r = tempfile.mkdtemp(dir=t)
            os.makedirs(os.path.join(r, "oas"))
            np = os.path.join(r, "node.yaml")
            with open(np, "w") as f:
                yaml.safe_dump(node, f)
            _ = None if oas_text is None else open(os.path.join(r, "oas", oas_name + ".yaml"), "w").write(oas_text)
            buf = io.StringIO()
            return run(r, [np], out=buf), buf.getvalue()

        rc, out = node_run(real_node, real_oas)
        expect("node_run control: the real node with its real OAS -> PASS", rc == PASS)
        rc, out = node_run(real_node, None)
        expect("void: node OAS missing -> exit 3 'not found under oas/'",
               rc == VOID and "node OAS file not found under oas/" in out)
        rc, out = node_run(real_node, "paths: [unclosed\n")
        expect("void: node OAS unparseable -> exit 3 naming it",
               rc == VOID and "node OAS unparseable: " in out)
        rc, out = node_run(real_node, "paths: {}\n")
        expect("void: OAS with no verb returning driver_info -> exit 3 'enumeration (b) is empty'",
               rc == VOID and "enumeration (b) is empty" in out)
        n3 = copy.deepcopy(real_node)
        n3["spec"]["resource"]["verbsDescription"] = [
            v for v in n3["spec"]["resource"]["verbsDescription"] if v["action"] not in OBSERVE]
        rc, out = node_run(n3, real_oas)
        expect("void: node without get/findby -> exit 3 'enumeration (a) is empty'",
               rc == VOID and "enumeration (a) is empty" in out)

        # The detector's own self-check: blind it, and void_reasons must say so.
        good = measure(ROOT)
        _findings = globals()["findings"]
        globals()["findings"] = lambda m: []
        try:
            blind = void_reasons(good)
        finally:
            globals()["findings"] = _findings
        expect("void: a detector that cannot see the planted field -> reason named",
               any("detector did not fire on a planted redfish_password" in r for r in blind))
        expect("detector self-check control: the real detector raises no reason",
               not any("detector did not fire" in r for r in void_reasons(good)))

        # oas_verbs_returning_driver_info counts 2xx JSON responses only, and skips a
        # response that is not an object.
        js = {"content": {"application/json": {"schema": {"properties": {"driver_info": {}}}}}}
        expect("enumeration (b): a 2xx response with driver_info counts",
               oas_verbs_returning_driver_info({"paths": {"/x": {"get": {"responses": {"200": js}}}}})
               == {("get", "/x")})
        expect("enumeration (b): a 4xx response with driver_info does NOT count",
               oas_verbs_returning_driver_info({"paths": {"/x": {"get": {"responses": {"404": js}}}}}) == set())
        expect("enumeration (b): a non-object response is skipped, not a crash",
               oas_verbs_returning_driver_info({"paths": {"/x": {"get": {"responses": {"200": "ref"}}}}}) == set())
        expect("oas_path_for: an oasPath not in configmap:// form -> None",
               oas_path_for({"spec": {"oasPath": "https://example.invalid/x.yaml"}}, ROOT) is None)
        expect("exit codes PASS/FAIL/VOID are pairwise distinct", len({PASS, FAIL, VOID}) == 3)

        # SCOPE: a bad manifest under .claude/worktrees, UNTRACKED, must not be read.
        repo = os.path.join(t, "repo")
        os.makedirs(repo)
        subprocess.run(["git", "-C", repo, "init", "-q"], check=True)
        for sub in ("manifests", "oas"):
            os.makedirs(os.path.join(repo, sub))
        subprocess.run(["cp", os.path.join(ROOT, "manifests/restdefinition-node.yaml"),
                        os.path.join(repo, "manifests/")], check=True)
        subprocess.run(["cp", os.path.join(ROOT, "oas/ironic-node.yaml"),
                        os.path.join(repo, "oas/")], check=True)
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
        wt = os.path.join(repo, ".claude/worktrees/stale/manifests")
        os.makedirs(wt)
        yaml.safe_dump(synthetic_manifest(["redfish_password"]),
                       open(os.path.join(wt, "restdefinition-bad.yaml"), "w"))
        rc, out = cli(["--repo", repo])
        expect("scope: untracked bad manifest under .claude/worktrees is NOT scanned -> exit 0",
               rc == PASS)
        subprocess.run(["git", "-C", repo, "add", "-f", ".claude"], check=True)
        rc, out = cli(["--repo", repo])
        expect("scope control: the SAME file once TRACKED is read -> exit 1 (scan is live)",
               rc == FAIL and "redfish_password" in out)

    print("selftest: %d cases, %d failure(s)" % (n, len(fails)))
    return 1 if fails else 0


def parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--self-test", "--selftest", dest="selftest", action="store_true")
    ap.add_argument("--repo", default=ROOT)
    ap.add_argument("--files", nargs="*", default=None,
                    help="parse exactly these files instead of git's tracked set")
    return ap


def main(a):
    return run(os.path.abspath(a.repo), a.files)


if __name__ == "__main__":
    # The mode dispatch lives here, under the guard the nightly sweep skips.
    _a = parser().parse_args()
    if _a.selftest:
        sys.exit(selftest())
    sys.exit(main(_a))
