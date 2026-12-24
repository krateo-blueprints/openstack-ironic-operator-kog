#!/usr/bin/env python3
"""Check that every manifest a reader is meant to APPLY would actually apply.

Why this exists. Shipped example manifests are the artifacts least likely to be
exercised and most likely to be copied verbatim, and the two failure modes they
carry are both invisible to `helm template`, `helm lint` and `kubeconform` --
they are rejected by the API server and nowhere earlier. Audited 2026-11-04
after a sibling KOG provider reported four defects out of four in hand-written
artifact sets that had never been applied; this repo had two of the same kinds:

  * `manifests/nodeconfiguration-example.yaml` declared kind
    `NodeConfiguration`. No RestDefinition declares a `Node` kind, so that kind
    has never existed -- the real one is `BaremetalNodeConfiguration`.
  * Four example manifests declared composition apiVersions from long-pruned
    chart versions (`v0-1-0` against a chart at 0.13.x).

Both would be caught instantly by applying them and never by reading them,
which is exactly the class a check earns its keep on.

Scope is deliberately narrow: files a reader is told to apply. Historical test
fixtures under manifests/ (blade02-e2e and friends) are records of past runs,
pinned to the version they ran against on purpose, and are skipped.

--self-test proves this script can still FAIL, by running the real check
against manifests built to be broken. It ships here, inside the thing it
calibrates, for the reason a peer's own repo puts best: a check that lives in
a previous commit message is a check nobody runs. The first calibration of
this script was a shell one-liner that injected a bad version and then reverted
it -- which proved the checker worked that afternoon and nothing afterwards.
`make check-examples` runs the self-test first; if it fails, the real result is
void rather than passing.

Exit 1 on any finding, 2 if the self-test fails. Run: make check-examples
"""
import argparse
import glob
import os
import re
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    # A missing dependency measured NOTHING. Exit 3 rather than letting the traceback
    # exit 1, which in this screen family means "findings exist" -- an unavailable
    # instrument must never be indistinguishable from a result.
    print("check-example-manifests: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# composition Kind -> the chart that generates it
KIND_TO_CHART = {
    "BaremetalHost": "baremetal-host",
    # BaremetalLifecycle and BaremetalDiscovery were retired 2026-11-25 with their
    # charts; a manifest naming either kind now has no chart and is a finding.
    "KubernetesCluster": "kubernetes-cluster",
}


def chart_versions():
    """chart dir name -> the composition apiVersion a fresh install would serve"""
    out = {}
    # unsorted on purpose (#247): builds a dict keyed by the unique chart directory name; read by lookup only
    for c in glob.glob(os.path.join(REPO, "charts/*/Chart.yaml")):
        name = os.path.basename(os.path.dirname(c))
        with open(c) as fh:
            v = yaml.safe_load(fh)["version"]
        out[name] = "composition.krateo.io/v" + v.replace(".", "-")
    return out


def resource_kinds():
    """kind -> the apiVersion its CRD serves, from each RestDefinition and its OAS.

    The resource version comes from the OAS `info.version` (1.0.0 -> v1-0-0);
    Configuration kinds are always v1alpha1. Those being DIFFERENT is the trap
    the old quickstart fell into -- it used the Configuration version on a
    resource.
    """
    out = {}
    # unsorted on purpose (#247): builds a dict keyed by kind; read by lookup only
    for f in glob.glob(os.path.join(REPO, "manifests/restdefinition-*.yaml")):
        with open(f) as fh:
            d = yaml.safe_load(fh) or {}
        spec = d.get("spec") or {}
        kind = (spec.get("resource") or {}).get("kind")
        if not kind:
            continue
        stem = os.path.basename(f)[len("restdefinition-"):-len(".yaml")]
        oas = os.path.join(REPO, f"oas/ironic-{stem}.yaml")
        ver = "v1-0-0"
        if os.path.exists(oas):
            with open(oas) as fh:
                iv = ((yaml.safe_load(fh) or {}).get("info") or {}).get("version")
            if iv:
                ver = "v" + str(iv).replace(".", "-")
        out[kind] = f"baremetal.ogen.krateo.io/{ver}"
    return out


def _resolve(doc, schema):
    """Follow a local $ref once; OAS here never nests them deeper."""
    ref = (schema or {}).get("$ref")
    if not ref or not ref.startswith("#/"):
        return schema or {}
    node = doc
    for part in ref[2:].split("/"):
        node = (node or {}).get(part) or {}
    return node


def unmapped_path_params(verb):
    """{param}s in this verb's path that no requestFieldMapping covers.

    THE THIRD SOURCE OF A REQUIRED SPEC FIELD, and the one with a measured
    casualty. oasgen keeps an unmapped path parameter as a SPEC property and
    marks it REQUIRED (TestPathItemParameters_BecomeSpecFields). Measured live
    on Port at oasgen 0.59.0, recorded in restdefinition-port.yaml: with
    `get`'s {uuid} unmapped the CRD carried spec.required=...,uuid and EVERY
    NEW Port was rejected with "spec.uuid: Required value", while the 16
    existing ones kept working -- so the symptom was "adding a blade fails",
    not "everything breaks", which is why it survived.

    No other screen in this repo covers it: check-oasgen-path-forms.py screens
    the FORM of a JSONPath, not whether a path parameter is mapped at all.

    Today every verb here maps its params, so this contributes nothing -- which
    is the correct result, and the self-test proves the rule still fires by
    feeding it a verb that does not.
    """
    path = verb.get("path") or ""
    params = set(re.findall(r"\{([^}/]+)\}", path))

    # COLLECT `inPath` AT ANY DEPTH, under any key. A first version of this read
    # only `requestFieldMapping` and promptly reported BaremetalNode's {uuid} as
    # unmapped -- failing this repo's own quickstart. It is mapped, via
    # `fieldMapping`, and restdefinition-node.yaml records why: oasgen "treats
    # each requestFieldMapping entry as an equivalent request-direction
    # FieldMappingItem at load time" (types.go:591-593), so a verb may spell it
    # either way and a resolver forces the newer spelling.
    #
    # check-oasgen-path-forms.py has the same defect written on its forehead: its
    # key surface was "oasgen's first list" and omitting one field made the walker
    # miss an entire subtree. Keying on the MARKER (`inPath`) instead of on the
    # container name is what survives a third spelling being added.
    mapped = set()

    def walk(node):
        if isinstance(node, dict):
            if "inPath" in node:
                mapped.add(node.get("inPath"))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(verb)
    return params - mapped


def required_spec_fields():
    """kind -> the spec fields a CR MUST carry, or the API server rejects it.

    Two sources, and the screen was blind to both until 2026-11-17:
      * the OAS create-request body's own `required:` list (resolved through
        $ref), which oasgen carries onto the generated CRD;
      * `configurationRef`, which oasgen adds to EVERY generated kind -- and
        which docs/quickstart.md already warned is "required; a CR without it
        is rejected at admission".
      * any path parameter that NO verb maps -- see unmapped_path_params(),
        which is the clause that rejected every new Port in November.

    WHY THIS IS A SEPARATE RULE FROM THE APIVERSION ONE. The apiVersion check
    asks "does this kind exist, at this version". That is IDENTITY. A manifest
    can pass it completely and still be refused the moment it is applied,
    because identity is not admissibility -- which is precisely the class this
    file's own docstring says is "rejected by the API server and nowhere
    earlier".
    """
    out = {}
    # unsorted on purpose (#247): builds a dict keyed by kind; read by lookup only
    for f in glob.glob(os.path.join(REPO, "manifests/restdefinition-*.yaml")):
        with open(f) as fh:
            d = yaml.safe_load(fh) or {}
        kind = ((d.get("spec") or {}).get("resource") or {}).get("kind")
        if not kind:
            continue
        stem = os.path.basename(f)[len("restdefinition-"):-len(".yaml")]
        oas = os.path.join(REPO, f"oas/ironic-{stem}.yaml")
        req = {"configurationRef"}
        if os.path.exists(oas):
            with open(oas) as fh:
                doc = yaml.safe_load(fh) or {}
            for _path, ops in (doc.get("paths") or {}).items():
                op = (ops or {}).get("post")
                if not isinstance(op, dict):
                    continue
                for _ct, media in ((op.get("requestBody") or {}).get("content") or {}).items():
                    sch = _resolve(doc, (media or {}).get("schema") or {})
                    for r in sch.get("required") or []:
                        req.add(r)
        for verb in ((d.get("spec") or {}).get("resource") or {}).get("verbsDescription") or []:
            if isinstance(verb, dict):
                req |= unmapped_path_params(verb)
        out[kind] = req
    return out


def config_kinds():
    """every <Kind>Configuration the RestDefinitions make real"""
    kinds = set()
    # unsorted on purpose (#247): builds a set
    for f in glob.glob(os.path.join(REPO, "manifests/restdefinition-*.yaml")):
        with open(f) as fh:
            d = yaml.safe_load(fh) or {}
        k = ((d.get("spec") or {}).get("resource") or {}).get("kind")
        if k:
            kinds.add(k)
    return {k + "Configuration" for k in kinds}


def check(files, charts, valid_config_kinds, root, resource_kinds_map=None,
          required_map=None):
    """the whole rule, over an arbitrary file list. Returns (problems, resources_seen)."""
    resource_kinds_map = resource_kinds_map or {}
    required_map = required_map or {}
    problems, seen = [], 0
    for f in files:
        base = os.path.basename(f)
        if base.startswith("md__"):
            md, fence = base[len("md__"):-len(".yaml")].split("__fence")
            rel = f"{md.replace('~', '/')} (```yaml fence {fence})"
        else:
            rel = os.path.relpath(f, root)
        with open(f) as fh:
            try:
                docs = list(yaml.safe_load_all(fh))
            except yaml.YAMLError as e:
                problems.append(f"{rel}: not parseable as YAML -- {e}")
                continue
        for d in docs:
            if not isinstance(d, dict):
                continue
            kind, av = d.get("kind", ""), d.get("apiVersion", "")
            if not kind:
                continue
            seen += 1
            if kind.endswith("Configuration") and kind not in valid_config_kinds:
                problems.append(
                    f"{rel}: kind {kind!r} does not exist. "
                    f"Valid: {', '.join(sorted(valid_config_kinds))}"
                )
            if kind in resource_kinds_map:
                want = resource_kinds_map[kind]
                if av != want:
                    problems.append(
                        f"{rel}: {kind} declares {av}, but that kind is served at {want}"
                    )
            elif av.startswith("baremetal.ogen.krateo.io/") and not kind.endswith("Configuration"):
                problems.append(
                    f"{rel}: kind {kind!r} is not generated by any RestDefinition. "
                    f"Generated kinds: {', '.join(sorted(resource_kinds_map))}"
                )

            # IDENTITY IS NOT ADMISSIBILITY. Everything above proves the kind
            # exists at that version; none of it proves the API server would
            # accept the object.
            if kind in required_map:
                spec_block = d.get("spec")
                if not isinstance(spec_block, dict):
                    problems.append(
                        f"{rel}: {kind} has no spec block, but requires "
                        f"{', '.join(sorted(required_map[kind]))}"
                    )
                else:
                    missing = sorted(required_map[kind] - set(spec_block))
                    if missing:
                        problems.append(
                            f"{rel}: {kind} is missing required spec field(s): "
                            f"{', '.join(missing)} -- rejected at admission, not at reconcile"
                        )

            # A RestDefinition declaring MORE THAN ONE identifier without an
            # explicit AND policy gets OR by default, and OR returns on the
            # FIRST identifier that matches -- so a non-unique identifier can
            # bind the CR to an arbitrary other object. Measured 2026-11-04 on
            # an isolated fixture: a CR naming `child-b` adopted `enclosure-a`,
            # reported Synced=True, and DELETING the CR destroyed enclosure-a
            # while child-b was never touched. See tests/identifier-arms/.
            #
            # Every production RestDefinition here declares exactly ONE
            # identifier, so this repo is not exposed today. This rule exists so
            # that adding a second one cannot introduce the hazard silently.
            if kind == "RestDefinition":
                res = (d.get("spec") or {}).get("resource") or {}
                ids = res.get("identifiers") or []
                if len(ids) > 1:
                    for v in res.get("verbsDescription") or []:
                        if v.get("action") != "findby":
                            continue
                        pol = str(v.get("identifiersMatchPolicy", "")).strip().upper()
                        if pol != "AND":
                            problems.append(
                                f"{rel}: {res.get('kind')} declares {len(ids)} identifiers "
                                f"{ids} with findby policy "
                                f"{v.get('identifiersMatchPolicy', '(omitted -> OR)')!r}. "
                                f"OR matches on the FIRST identifier that matches, so a "
                                f"non-unique one can bind -- and delete -- an unrelated "
                                f"object. Set identifiersMatchPolicy: AND, or reduce to one "
                                f"identifier."
                            )

            if kind in KIND_TO_CHART and av.startswith("composition.krateo.io/"):
                want = charts.get(KIND_TO_CHART[kind])
                if want and av != want:
                    problems.append(
                        f"{rel}: {kind} declares {av}, but "
                        f"charts/{KIND_TO_CHART[kind]} is at {want}"
                    )
    return problems, seen


FENCE = re.compile(r"```ya?ml\n(.*?)```", re.S)


def doc_snippets(tmpdir, root=None):
    """Write each ```yaml fence in the prose to a file so the same rules screen it.

    Embedded YAML is the one place readers copy from that nothing checked. The
    quickstart shipped `kind: Node` at an unserved apiVersion for months because
    it lives in a fence and no screen reads fences.

    charts/*/README.md is in scope as well as docs/. A blueprint's chart README
    is what the Marketplace ships next to the chart, so its examples are the
    FIRST thing a new user copies -- and they pin an apiVersion derived from the
    chart version, which is exactly the string that goes stale on a bump.
    """
    root = root or REPO
    out, unparseable = [], []
    markdown = (sorted(glob.glob(os.path.join(root, "docs/*.md")))
                + sorted(glob.glob(os.path.join(root, "charts/*/README.md"))))
    for md in markdown:
        with open(md) as fh:
            body = fh.read()
        for i, block in enumerate(FENCE.findall(body)):
            try:
                docs = list(yaml.safe_load_all(block))
            except yaml.YAMLError:
                # Prose or Helm-templated YAML, which is not ours to judge -- but
                # COUNT it. A fence that cannot be parsed is also a fence nobody
                # can paste, and silence here hid exactly that: the first version
                # of charts/kubernetes-cluster/README.md's example used `…`
                # elisions, so it parsed nowhere, was skipped without a word, and
                # its apiVersion went unchecked while the run still said OK.
                unparseable.append((os.path.relpath(md, root), i + 1))
                continue
            if not any(isinstance(d, dict) and d.get("kind") for d in docs):
                continue
            rel_md = os.path.relpath(md, root).replace("/", "~")
            name = f"md__{rel_md}__fence{i + 1}.yaml"
            path = os.path.join(tmpdir, name)
            with open(path, "w") as fh:
                fh.write(block)
            out.append(path)
    return out, unparseable


def _manifests_with_krateo_crs(root=None):
    """Every manifests/*.yaml declaring at least one CR in a krateo.io API group.

    `root` exists so the self-test can drive this against fixtures. A selector that
    can only be exercised against the real tree is a selector nothing tests -- and
    this function replaced one whose bug was invisible for months precisely because
    no arm ever ran it.

    WIDENED 2026-11-14, AND THE PREVIOUS PREDICATE WAS THE SAME MISTAKE IN A NEW
    COSTUME. It selected on the substring "composition.krateo.io/", which excluded
    every GENERATED-CRD CR -- `baremetal.ogen.krateo.io` BaremetalNode, the
    *Configuration kinds -- although a reader is told to apply those too.
    Demonstrated rather than inferred: planting an impossible
    `baremetal.ogen.krateo.io/v9-9-9` in manifests/baremetalnode-quickstart.yaml left
    this screen at EXIT 0, with "v9-9-9" appearing nowhere in its output, and
    targets() did not contain the file at all. That manifest's own header says it is
    "screened by `make check-examples` so it cannot drift from the generated CRDs".
    It was not. A comment describing a guarantee that does not hold is worse than no
    comment, because it stops the next reader looking.

    And these are the CRs where the drift actually happens: a generated CRD's served
    version moves whenever oasgen regenerates it, which is this repo's most frequent
    wedge. The class the filter excluded was the class most likely to rot.

    SELECTED BY PARSED apiVersion, not by substring. The old test would also match a
    group named in a comment or in prose, and this file is full of both.

    Parse failures are INCLUDED rather than skipped. A file this screen cannot read is
    not a file it has cleared, and silently dropping it is how a filter turns an
    unreadable manifest into a pass -- the same mistake in yet another costume. The
    caller already reports unparsable documents.
    """
    out = []
    # unsorted on purpose (#247): every caller sorts the result or makes a set of it
    for f in glob.glob(os.path.join(root or REPO, "manifests/*.yaml")):
        try:
            text = open(f).read()
        except OSError:
            out.append(f)
            continue
        try:
            docs = list(yaml.safe_load_all(text))
        except Exception:
            out.append(f)          # unreadable is not cleared
            continue
        for d in docs:
            if not isinstance(d, dict):
                continue
            av = d.get("apiVersion")
            if isinstance(av, str) and ".krateo.io/" in av:
                out.append(f)
                break
    return out


def split_gitignored(files, root=None):
    """-> (kept, skipped): `skipped` are the files git ignores AND does not track.

    SCOPE, 2026-12-05 (#128). manifests/kubernetescluster-lab-ha.yaml and the other
    local kubernetescluster-*.yaml records are gitignored on purpose: they are
    RECORDS of the parked and live clusters (one holds a plaintext BMC password and its
    header says editing it would make it disagree with the running cluster), not
    examples to apply. CI never sees them, so a screen that read them failed on every
    local run and passed in CI, which teaches readers to ignore a red check. The fix is
    to this SCOPE, not to the files -- bumping them would falsify the record.

    The narrowing is stated, never silent: the caller prints the count and the paths.
    `git check-ignore` reports nothing for a TRACKED file even when a pattern matches
    it, so a force-added file is still screened. No git, or not a repo: nothing is
    skipped (the stricter reading).
    """
    root = root or REPO
    files = list(files)
    if not files:
        return [], []
    try:
        r = subprocess.run(["git", "-C", root, "check-ignore", "--stdin", "-z"],
                           input="\0".join(files) + "\0", capture_output=True, text=True)
    except OSError:
        return files, []
    if r.returncode not in (0, 1):
        return files, []
    ignored = {x for x in r.stdout.split("\0") if x}
    return [f for f in files if f not in ignored], [f for f in files if f in ignored]


def targets(skipped=None):
    """manifests a reader is meant to apply, plus every production RestDefinition.

    Gitignored, untracked files are dropped (see split_gitignored); pass a list as
    `skipped` to receive them so the caller can report the narrowing."""
    out = sorted(glob.glob(os.path.join(REPO, "examples/**/*.yaml"), recursive=True))

    # SELECTED BY CONTENT, NOT BY FILENAME. This used to read
    #     if "example" in os.path.basename(f) or "quickstart" in os.path.basename(f)
    # which decided what a reader applies from a substring of the file's NAME. The
    # assumption -- that anything meant to be applied says "example" in its name --
    # was false, and FOURTEEN manifests had drifted outside it, every one of them a
    # CR a reader is told to apply:
    #
    #   manifests/baremetalhost-blade03.yaml            v0-1-1   chart serves v0-6-5
    #   manifests/baremetalhost-blade02-e2e.yaml        v0-1-3   chart serves v0-6-5
    #   manifests/kubernetescluster-lab-ha.yaml         v0-13-20 chart serves v0-15-5
    #   ... 11 more
    #
    # Demonstrated rather than inferred, 2026-11-13: planting an impossible
    # `composition.krateo.io/v9-9-9` in baremetalhost-blade03.yaml left this screen
    # at exit 0. That is the EXACT defect class this file was written for -- see the
    # module docstring's "four example manifests declared composition apiVersions
    # from long-pruned chart versions" -- accumulating in the files its own filter
    # excluded.
    #
    # So: take every manifests/*.yaml that CARRIES a composition CR. A file's
    # content is what makes it a thing a reader applies; its name is a convention
    # nobody is obliged to follow.
    out += sorted(_manifests_with_krateo_crs())
    # The RestDefinitions themselves, for the multi-identifier rule. They are
    # not "manifests a reader applies" but they are where the identifier hazard
    # would be introduced, and a rule over a file list that excludes its own
    # subject screens nothing -- which is what happened when this rule was
    # first added.
    #
    # tests/ is deliberately NOT included: tests/identifier-arms/ contains an
    # intentionally-exposed ArmOr fixture whose whole purpose is to exhibit the
    # hazard, and screening it would make the check fail by design. That
    # exclusion is asserted in self_test() rather than assumed, so moving or
    # deleting the fixture cannot quietly empty it.
    out += sorted(glob.glob(os.path.join(REPO, "manifests/restdefinition-*.yaml")))
    # DEDUPE. The widened selector also matches the RestDefinitions themselves
    # (`ogen.krateo.io/v1alpha1`), which the line above adds explicitly. Screening a
    # file twice changes no finding but doubles its resource count, and a count this
    # screen prints is a number a reader trusts.
    seen, uniq = set(), []
    for f in out:
        if f in seen:
            continue
        seen.add(f)
        uniq.append(f)
    kept, dropped = split_gitignored(uniq)
    if skipped is not None:
        skipped.extend(dropped)
    return kept


def self_test():
    """Prove the check can still fail, by running it against built-to-be-broken input.

    The defect goes into the SUBJECT -- real files fed to the real check() -- not
    into a reconstruction of the logic. A peer had three screens defeated by their
    own documentation, each one correct and matching the wrong thing; the lesson is
    that proving a checker can return non-zero is not the same as proving it
    returns non-zero FOR THIS.
    """
    charts = {"kubernetes-cluster": "composition.krateo.io/v9-9-9"}
    valid = {"BaremetalNodeConfiguration"}
    rmap = {"BaremetalNode": "baremetal.ogen.krateo.io/v1-0-0"}
    cases, failures = 0, []

    with tempfile.TemporaryDirectory() as td:
        def write(name, body):
            p = os.path.join(td, name)
            with open(p, "w") as fh:
                fh.write(body)
            return p

        bad_version = write("bad-version.yaml",
            "apiVersion: composition.krateo.io/v0-1-0\nkind: KubernetesCluster\n"
            "metadata:\n  name: x\n")
        bad_kind = write("bad-kind.yaml",
            "apiVersion: baremetal.ogen.krateo.io/v1alpha1\nkind: NodeConfiguration\n"
            "metadata:\n  name: x\n")
        good = write("good.yaml",
            "apiVersion: composition.krateo.io/v9-9-9\nkind: KubernetesCluster\n"
            "metadata:\n  name: x\n")
        broken_yaml = write("broken.yaml", "apiVersion: [unclosed\n")

        # SELECTION IS BY CONTENT, NOT BY FILENAME. _manifests_with_krateo_crs
        # replaced a filter that read `"example" in basename or "quickstart" in
        # basename`, under which FOURTEEN applyable manifests went unscreened for
        # months -- every one of them a CR a reader is told to apply, several
        # declaring apiVersions their chart had long stopped serving. Nothing about
        # a filename says whether its contents are meant to be applied.
        #
        # These two arms vary ONLY the name. A file whose name carries none of the
        # old magic substrings must still be selected when it holds a composition
        # CR, and a file holding none must still be ignored however it is named.
        mdir = os.path.join(td, "manifests")
        os.makedirs(mdir, exist_ok=True)
        with open(os.path.join(mdir, "blade42-concurrent.yaml"), "w") as fh:
            fh.write("apiVersion: composition.krateo.io/v0-1-0\nkind: KubernetesCluster\n"
                     "metadata:\n  name: x\n")
        with open(os.path.join(mdir, "example-nothing.yaml"), "w") as fh:
            fh.write("apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n")
        picked = {os.path.basename(f) for f in _manifests_with_krateo_crs(td)}
        cases += 1
        if "blade42-concurrent.yaml" not in picked:
            failures.append(
                "selection by CONTENT regressed: a manifest holding a composition CR was "
                "NOT selected because its name carries no magic substring. That is the exact "
                "filter that left 14 applyable manifests unscreened")
        cases += 1
        if "example-nothing.yaml" in picked:
            failures.append(
                "selection is OVER-EAGER: a file with no composition CR was selected merely "
                "for having 'example' in its name. The rule is content, not filename, in BOTH "
                "directions")

        # THE GENERATED-CRD CLASS, which the predicate excluded until 2026-11-14.
        # `composition.krateo.io/` missed every `*.ogen.krateo.io` CR, so
        # manifests/baremetalnode-quickstart.yaml -- whose own header claims it is
        # screened -- was not in targets() at all, and an impossible v9-9-9 planted in
        # it left this screen at exit 0. These arms are that defect, kept.
        with open(os.path.join(mdir, "generated-kind.yaml"), "w") as fh:
            fh.write("apiVersion: baremetal.ogen.krateo.io/v1-0-0\nkind: BaremetalNode\n"
                     "metadata:\n  name: x\n")
        with open(os.path.join(mdir, "plain-secret.yaml"), "w") as fh:
            fh.write("apiVersion: v1\nkind: Secret\nmetadata:\n  name: x\n")
        # A krateo group named only in PROSE must not select the file. The old
        # substring test would have taken this; the parsed test cannot.
        with open(os.path.join(mdir, "prose-only.yaml"), "w") as fh:
            fh.write("# see composition.krateo.io/v0-1-0 for the chart's own CR\n"
                     "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n")
        # A multi-document file whose krateo CR is NOT the first document. My own new
        # example is exactly this shape: a Secret, then the BaremetalNode.
        with open(os.path.join(mdir, "secret-then-cr.yaml"), "w") as fh:
            fh.write("apiVersion: v1\nkind: Secret\nmetadata:\n  name: s\n---\n"
                     "apiVersion: baremetal.ogen.krateo.io/v1-0-0\nkind: BaremetalNode\n"
                     "metadata:\n  name: x\n")
        picked = {os.path.basename(f) for f in _manifests_with_krateo_crs(td)}
        for name, want in (("generated-kind.yaml", True), ("plain-secret.yaml", False),
                           ("prose-only.yaml", False), ("secret-then-cr.yaml", True)):
            cases += 1
            if (name in picked) != want:
                failures.append(
                    "selector regressed on %s: expected selected=%s, got %s. The generated-CRD "
                    "class is the one most likely to rot, because a generated CRD's served "
                    "version moves whenever oasgen regenerates it" % (name, want, name in picked))

        # AND THE DISCRIMINATOR FOR THIS SELECTOR: it must be able to say NO. Every arm
        # above that expects False would also pass against a selector that returned
        # nothing at all, which is the shape that left 14 manifests unscreened.
        cases += 1
        if not picked:
            failures.append(
                "the selector returned NOTHING for a fixture tree containing krateo CRs, so "
                "every negative arm above is vacuous")

        # ADMISSIBILITY ARMS (2026-11-17). IDENTITY IS NOT ADMISSIBILITY: every arm
        # above proves a kind exists at a version, and not one of them proves the
        # API server would accept the object. docs/quickstart.md already warned
        # that `configurationRef` is "required; a CR without it is rejected at
        # admission", and nothing screened for it -- the exact class this file's
        # docstring calls "rejected by the API server and nowhere earlier".
        req_map = {"BaremetalNode": {"configurationRef", "driver"}}
        missing_cfg = write("missing-cfg.yaml",
            "apiVersion: baremetal.ogen.krateo.io/v1-0-0\nkind: BaremetalNode\n"
            "metadata:\n  name: x\nspec:\n  driver: fake-hardware\n")
        admissible = write("admissible.yaml",
            "apiVersion: baremetal.ogen.krateo.io/v1-0-0\nkind: BaremetalNode\n"
            "metadata:\n  name: x\nspec:\n  driver: fake-hardware\n"
            "  configurationRef:\n    name: ironic-endpoint\n    namespace: openstack\n")
        no_spec = write("no-spec.yaml",
            "apiVersion: baremetal.ogen.krateo.io/v1-0-0\nkind: BaremetalNode\n"
            "metadata:\n  name: x\n")

        probs_missing, _ = check([missing_cfg], charts, valid, td, rmap, req_map)
        cases += 1
        if not any("configurationRef" in p for p in probs_missing):
            failures.append(
                "a BaremetalNode with no configurationRef was NOT flagged, so the "
                "admissibility rule is vacuous -- that CR is rejected at admission")
        probs_ok, _ = check([admissible], charts, valid, td, rmap, req_map)
        cases += 1
        if probs_ok:
            failures.append(
                "an admissible BaremetalNode was flagged: %s. Over-eagerness here would "
                "reject valid manifests" % probs_ok)
        probs_nospec, _ = check([no_spec], charts, valid, td, rmap, req_map)
        cases += 1
        if not probs_nospec:
            failures.append(
                "a CR with NO spec block at all was not flagged, though it cannot carry "
                "any required field")
        # and the rule must stay silent when nothing declares requirements
        probs_norules, _ = check([missing_cfg], charts, valid, td, rmap, {})
        cases += 1
        if any("configurationRef" in p for p in probs_norules):
            failures.append(
                "the admissibility rule fired with an EMPTY required_map, so it is not "
                "driven by the derived requirements at all")

        # THE UNMAPPED-PATH-PARAM CLAUSE, which rejected every new Port in November.
        # The first version of unmapped_path_params read only `requestFieldMapping`
        # and reported BaremetalNode's {uuid} as unmapped -- it is mapped, via
        # `fieldMapping`, which oasgen treats as equivalent at load time. Keying on
        # the `inPath` MARKER rather than a container name is what survives a third
        # spelling, so these arms vary the container.
        for label, verb, want in (
            ("unmapped", {"path": "/v1/x/{uuid}"}, {"uuid"}),
            ("requestFieldMapping",
             {"path": "/v1/x/{uuid}", "requestFieldMapping": [{"inPath": "uuid"}]}, set()),
            ("fieldMapping",
             {"path": "/v1/x/{uuid}", "fieldMapping": [{"inPath": "uuid"}]}, set()),
            ("nested under an unknown key",
             {"path": "/v1/x/{uuid}", "futureField": {"d": [{"inPath": "uuid"}]}}, set()),
            ("two params, one mapped",
             {"path": "/v1/n/{node_id}/p/{uuid}", "fieldMapping": [{"inPath": "uuid"}]},
             {"node_id"}),
            ("no path at all", {}, set()),
        ):
            cases += 1
            got = unmapped_path_params(verb)
            if got != want:
                failures.append(
                    "unmapped_path_params(%s): expected %s, got %s" % (label, want, got))

        # OVER-EAGERNESS ARMS. Four of the original five cases tested rules I
        # was thinking about while writing them; only "a correct manifest
        # passes" guarded the other direction. Two peers independently made
        # the same point today: the risk is not in the rule you just added, it
        # is in what the addition sits in front of. A screen that starts
        # rejecting valid manifests is as bad as one that stops rejecting
        # invalid ones, and nobody writes that arm because the over-eagerness
        # would have been obvious the day the rule was written -- not two
        # months later when someone tightens it.
        other_kind = write("other-kind.yaml",
            # Outside our API group on purpose. The original fixture used
            # BaremetalNode at v1alpha1, which became ambiguous the moment the
            # resource-version rule existed: the arm then failed for a correct
            # reason and said nothing about Configuration over-eagerness.
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: x\n")
        unmanaged = write("unmanaged.yaml",
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: x\n")
        no_kind = write("no-kind.yaml", "apiVersion: v1\nmetadata:\n  name: x\n")
        bad_res_version = write("bad-res-version.yaml",
            "apiVersion: baremetal.ogen.krateo.io/v1alpha1\nkind: BaremetalNode\n"
            "metadata:\n  name: x\n")
        ghost_kind = write("ghost-kind.yaml",
            "apiVersion: baremetal.ogen.krateo.io/v1-0-0\nkind: Node\n"
            "metadata:\n  name: x\n")
        good_res = write("good-res.yaml",
            "apiVersion: baremetal.ogen.krateo.io/v1-0-0\nkind: BaremetalNode\n"
            "metadata:\n  name: x\n")
        other_group = write("other-group.yaml",
            "apiVersion: composition.krateo.io/v0-0-1\nkind: SomethingElse\n"
            "metadata:\n  name: x\n")

        # MULTI-IDENTIFIER ARMS (oasgen-provider#444). OR returns on the FIRST
        # identifier that matches, so a non-unique one can bind the CR to an
        # arbitrary other object -- and deleting the CR then DELETES that
        # object. Measured 2026-11-04: a CR naming `child-b` destroyed
        # `enclosure-a`. These arms are what make the rule's pass over this
        # repo's seven single-identifier RestDefinitions mean something.
        def restdef(name, ids, policy_line):
            return write(name,
                "apiVersion: ogen.krateo.io/v1alpha1\nkind: RestDefinition\n"
                "metadata:\n  name: x\n  namespace: openstack\n"
                "spec:\n  oasPath: configmap://x/y/z.yaml\n"
                "  resourceGroup: g.ogen.krateo.io\n  resource:\n    kind: K\n"
                "    identifiers:\n" + "".join(f"      - {i}\n" for i in ids) +
                "    verbsDescription:\n      - action: findby\n"
                "        method: GET\n        path: /v1/things\n" + policy_line)

        multi_or_omitted = restdef("rd-multi-omitted.yaml", ["a", "b"], "")
        multi_or_explicit = restdef("rd-multi-or.yaml", ["a", "b"],
                                    "        identifiersMatchPolicy: OR\n")
        multi_and = restdef("rd-multi-and.yaml", ["a", "b"],
                            "        identifiersMatchPolicy: AND\n")
        single_or = restdef("rd-single-or.yaml", ["a"],
                            "        identifiersMatchPolicy: OR\n")
        single_omitted = restdef("rd-single-omitted.yaml", ["a"], "")

        for label, files, want_hit in (
            # the rules fire on what they should
            ("a stale apiVersion is caught", [bad_version], True),
            ("a nonexistent kind is caught", [bad_kind], True),
            ("unparseable YAML is caught", [broken_yaml], True),
            ("a correct manifest passes", [good], False),
            # ...and do NOT fire on what they should leave alone
            ("a non-Configuration kind is left alone", [other_kind], False),
            ("an unmanaged kind (ConfigMap) is left alone", [unmanaged], False),
            ("a document with no kind is skipped", [no_kind], False),
            ("a composition Kind we do not own is left alone", [other_group], False),
            # the quickstart's two defect classes
            ("a resource on the Configuration version is caught", [bad_res_version], True),
            ("a kind no RestDefinition generates is caught", [ghost_kind], True),
            ("a correct generated resource passes", [good_res], False),
            # multi-identifier policy: fires on the hazard...
            ("2 identifiers with the policy OMITTED is caught", [multi_or_omitted], True),
            ("2 identifiers with an explicit OR is caught", [multi_or_explicit], True),
            # ...and leaves the safe shapes alone. Without these three the rule
            # could be tightened to "any OR policy" and nothing would notice,
            # which would flag all seven of this repo's RestDefinitions.
            ("2 identifiers with AND passes", [multi_and], False),
            ("ONE identifier with OR passes", [single_or], False),
            ("ONE identifier with the policy omitted passes", [single_omitted], False),
        ):
            cases += 1
            problems, seen = check(files, charts, valid, td, rmap)
            if bool(problems) != want_hit:
                failures.append(
                    f"{label}: expected {'a finding' if want_hit else 'no finding'}, "
                    f"got {problems or 'none'}"
                )

        # The check must also notice it examined nothing -- otherwise a glob that
        # stops matching prints OK forever.
        cases += 1
        _, seen = check([good], charts, valid, td, rmap)
        if seen != 1:
            failures.append(f"resource counting is wrong: saw {seen}, expected 1")

        # THE EXCLUSION IS ITSELF TESTED. targets() deliberately omits tests/,
        # because tests/identifier-arms/ holds an intentionally-exposed ArmOr
        # fixture. If that fixture is moved or deleted, the exclusion silently
        # protects nothing and this rule loses the only known-positive it has
        # in the tree. Borrowed from a peer whose test made them justify an
        # exclusion instead of assuming it.
        cases += 1
        fixture = os.path.join(REPO, "tests/identifier-arms/restdefinitions.yaml")
        if not os.path.exists(fixture):
            failures.append(
                "tests/identifier-arms/restdefinitions.yaml is gone -- targets() excludes "
                "tests/ for its sake, so the exclusion now covers nothing")
        else:
            probs, _ = check([fixture], charts, valid, td, rmap)
            if not probs:
                failures.append(
                    "the deliberately-exposed ArmOr fixture no longer trips the "
                    "multi-identifier rule -- either the fixture or the rule changed")

    # Arm: the gitignored skip is BOUNDED. An ignored+untracked file with a deliberately
    # wrong apiVersion is skipped AND counted; a TRACKED file with the same defect --
    # including one that matches an ignore pattern but was force-added -- still FAILS.
    # Without the second half the exclusion could widen unnoticed.
    with tempfile.TemporaryDirectory() as td:
        def sh(*a):
            return subprocess.run(["git", "-C", td] + list(a), capture_output=True, text=True)
        bad = ("apiVersion: composition.krateo.io/v0-1-0\nkind: KubernetesCluster\n"
               "metadata:\n  name: x\n")
        names = ["ignored-record.yaml", "tracked-example.yaml", "ignored-but-forced.yaml"]
        for n in names:
            with open(os.path.join(td, n), "w") as fh:
                fh.write(bad)
        with open(os.path.join(td, ".gitignore"), "w") as fh:
            fh.write("ignored-*.yaml\n")
        ok_git = sh("init", "-q").returncode == 0
        ok_git = ok_git and sh("add", "tracked-example.yaml").returncode == 0
        ok_git = ok_git and sh("add", "-f", "ignored-but-forced.yaml").returncode == 0
        cases += 1
        if not ok_git:
            failures.append("could not build the git fixture for the gitignored-skip arm (git missing?)")
        else:
            paths = [os.path.join(td, n) for n in names]
            kept, dropped = split_gitignored(paths, td)
            kb = sorted(os.path.basename(f) for f in kept)
            db = sorted(os.path.basename(f) for f in dropped)
            cases += 1
            if db != ["ignored-record.yaml"]:
                failures.append("gitignored skip is not bounded: skipped %s, wanted exactly "
                                "['ignored-record.yaml']" % db)
            cases += 1
            if kb != ["ignored-but-forced.yaml", "tracked-example.yaml"]:
                failures.append("a tracked file was dropped by the gitignored skip: kept %s" % kb)
            cases += 1
            probs, _ = check(kept, charts, valid, td, rmap)
            flagged = {p.split(":")[0].split("/")[-1] for p in probs}
            if not {"tracked-example.yaml", "ignored-but-forced.yaml"} <= flagged:
                failures.append("a TRACKED file with a wrong apiVersion no longer fails: %s" % probs)

    # Arm: the fence collector must report a fence it could not parse, and must
    # still screen the ones it can. The silent skip is what hid a broken example:
    # charts/kubernetes-cluster/README.md shipped `…` elisions, parsed nowhere,
    # was skipped without a word, and the run said OK with its apiVersion
    # unchecked. A count is the difference between "nothing wrong" and "nothing
    # looked at".
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "charts/probe"))
        with open(os.path.join(td, "charts/probe/README.md"), "w") as fh:
            fh.write(
                "# probe\n\n"
                "```yaml\napiVersion: composition.krateo.io/v0-1-0\nkind: BaremetalHost\n"
                "metadata:\n  name: a\n```\n\n"
                "```yaml\nspec:\n  key: value\n```\n\n"          # parses, no kind
                "```yaml\nnodes:\n  - nodeName: a\n   bad: indent\n```\n")  # does not parse
        with tempfile.TemporaryDirectory() as out:
            snips, unparsed = doc_snippets(out, root=td)
        cases += 1
        if len(snips) != 1:
            failures.append(f"the fence collector screened {len(snips)} fence(s), expected 1")
        cases += 1
        if len(unparsed) != 1:
            failures.append(
                f"the fence collector reported {len(unparsed)} unparseable fence(s), "
                f"expected 1 -- a fence nobody can paste must not pass in silence")
        cases += 1
        if unparsed and unparsed[0][0] != "charts/probe/README.md":
            failures.append(f"the unparseable fence was reported as {unparsed[0][0]!r}, "
                            f"expected the path relative to the root")

    # Arm: the child-apiVersion fallback check must fire on a stale fallback, and
    # must also fire when the define it reads has been reshaped away -- a check
    # that silently verifies nothing is the failure mode this suite exists for.
    with tempfile.TemporaryDirectory() as td:
        hp = os.path.join(td, "charts/kubernetes-cluster/templates")
        os.makedirs(hp)
        stale = ('{{- define "kubernetes-cluster.lifecycleApiVersion" -}}\n'
                 '{{- default "composition.krateo.io/v0-5-6" .Values.lifecycleApiVersion -}}\n'
                 '{{- end -}}\n')
        with open(os.path.join(hp, "_helpers.tpl"), "w") as fh:
            fh.write(stale)
        cases += 1
        if not check_lifecycle_fallback({"baremetal-host": "composition.krateo.io/v0-6-2"}, td):
            failures.append("a fallback of v0-5-6 against a child shipping v0-6-2 "
                            "did not trip check_lifecycle_fallback")
        cases += 1
        if check_lifecycle_fallback({"baremetal-host": "composition.krateo.io/v0-5-6"}, td):
            failures.append("a fallback MATCHING the child version tripped "
                            "check_lifecycle_fallback -- it fires on agreement")
        with open(os.path.join(hp, "_helpers.tpl"), "w") as fh:
            fh.write('{{- define "something.else" -}}x{{- end -}}\n')
        cases += 1
        if not check_lifecycle_fallback({"baremetal-host": "composition.krateo.io/v0-6-2"}, td):
            failures.append("the define being gone did not trip "
                            "check_lifecycle_fallback -- it would verify nothing silently")

    # Arm: the parent README's version pins (baremetal-host table row, both helm
    # pull lines, the "is served as" paragraph) must equal the named chart's
    # Chart.yaml and agree with each other. A wrong number fires; anything deleted
    # or reworded past its regex is VOID, which must also fire -- never a pass.
    with tempfile.TemporaryDirectory() as td:
        for c, v in (("baremetal-host", "0.8.1"), ("kubernetes-cluster", "0.17.4")):
            os.makedirs(os.path.join(td, "charts", c))
            with open(os.path.join(td, "charts", c, "Chart.yaml"), "w") as fh:
                fh.write(f"name: {c}\nversion: {v}\n")
        rp = os.path.join(td, "charts/kubernetes-cluster/README.md")
        parts_ok = {
            "row": "| `baremetal-host` blueprint | `0.8.1` | the version this chart renders |\n",
            "pull-bh": "helm pull oci://ghcr.io/krateo-blueprints/charts/baremetal-host --version 0.8.1\n",
            "pull-kc": "helm pull oci://ghcr.io/krateo-blueprints/charts/kubernetes-cluster --version 0.17.4\n",
            "served": ("The chart version *is* the served apiVersion: `0.17.4` is served as\n"
                       "`composition.krateo.io/v0-17-4`, and old versions are removed later.\n"),
        }

        bhp = os.path.join(td, "charts/baremetal-host/README.md")
        bh_ok = ("The chart version *is* the served apiVersion: `0.8.1` is served as\n"
                 "`composition.krateo.io/v0-8-1`. Old versions are removed later.\n")

        def readme(bh=bh_ok, **over):
            parts = dict(parts_ok, **over)
            with open(rp, "w") as fh:
                fh.write("".join(parts[k] + "\n" for k in ("row", "pull-bh", "pull-kc", "served")))
            if bh is None:
                if os.path.exists(bhp):
                    os.remove(bhp)
            else:
                with open(bhp, "w") as fh:
                    fh.write(bh)

        def readme_arm(label, must_fire, expect=None, **over):
            nonlocal cases
            readme(**over)
            cases += 1
            got = check_readme_child_version(td)
            if must_fire and not got:
                failures.append(f"README {label} did not trip check_readme_child_version")
            elif expect and not any(expect in m for m in got):
                failures.append(f"README {label} tripped check_readme_child_version "
                                f"but not with {expect!r}: {got[0][:120]}")
            if not must_fire and got:
                failures.append(f"README {label} tripped check_readme_child_version: {got[0][:120]}")

        readme_arm("naming the charts' real versions (control)", False)
        readme_arm("table row of 0.6.3 against a child at 0.8.1", True,
                   row=parts_ok["row"].replace("0.8.1", "0.6.3"))
        readme_arm("baremetal-host helm pull of 0.6.3 against a child at 0.8.1", True,
                   **{"pull-bh": parts_ok["pull-bh"].replace("0.8.1", "0.6.3")})
        readme_arm("kubernetes-cluster helm pull of 0.15.3 against a chart at 0.17.4", True,
                   **{"pull-kc": parts_ok["pull-kc"].replace("0.17.4", "0.15.3")})
        readme_arm("served paragraph naming 0.15.3 against a chart at 0.17.4", True,
                   served=parts_ok["served"].replace("0.17.4", "0.15.3").replace("v0-17-4", "v0-15-3"))
        readme_arm("served paragraph whose apiVersion is not its version dashed", True,
                   served=parts_ok["served"].replace("v0-17-4", "v0-17-3"))
        readme_arm("table row deleted (a missing row must be VOID, not a pass)", True, row="")
        readme_arm("table row reworded past the regex (would verify nothing silently)", True,
                   row="| baremetal-host chart | 0.8.1 |\n")
        readme_arm("table row reworded to 'child blueprint' (near-miss must be VOID)", True,
                   row="| `baremetal-host` child blueprint | `0.8.1` |\n")
        readme_arm("baremetal-host helm pull line deleted (VOID)", True, **{"pull-bh": ""})
        readme_arm("kubernetes-cluster helm pull line deleted (VOID)", True, **{"pull-kc": ""})
        readme_arm("kubernetes-cluster helm pull reworded past the regex (VOID)", True,
                   **{"pull-kc": "helm pull oci://x/kubernetes-cluster --version 0.17.4\n"})
        readme_arm("served paragraph deleted (VOID)", True, served="")
        readme_arm("served paragraph reworded past the regex (VOID)", True,
                   served="The chart version is served as `composition.krateo.io/v0-17-4`.\n")
        readme_arm("served paragraph with the emphasis on `is` dropped (VOID, not matched)",
                   True, expect="gone or reshaped",
                   served=parts_ok["served"].replace("*is*", "is"))
        readme_arm("served paragraph with an empty apiVersion (VOID, not a dash finding)",
                   True, expect="gone or reshaped",
                   served=parts_ok["served"].replace("0-17-4", ""))
        # baremetal-host's own README paragraph, checked against its own Chart.yaml.
        readme_arm("baremetal-host README paragraph agreeing with its chart (control)", False,
                   bh=bh_ok)
        readme_arm("baremetal-host README paragraph naming 0.6.3 against a chart at 0.8.1",
                   True, expect="charts/baremetal-host/Chart.yaml ships 0.8.1",
                   bh=bh_ok.replace("0.8.1", "0.6.3").replace("v0-8-1", "v0-6-3"))
        readme_arm("baremetal-host README apiVersion not its version dashed", True,
                   expect="dots turned to dashes", bh=bh_ok.replace("v0-8-1", "v0-8-2"))
        readme_arm("baremetal-host README paragraph deleted (VOID)", True,
                   expect="gone or reshaped", bh="")
        readme_arm("baremetal-host README paragraph reshaped past the regex (VOID)", True,
                   expect="gone or reshaped", bh=bh_ok.replace("*is*", "is"))
        scoped = ("On core-provider 2.13.85 and later a short grace\n"
                  "period applies first; at the pinned version there is none.\n")
        readme_arm("scoped grace claim naming its version (control)", False,
                   served=parts_ok["served"] + scoped, bh=bh_ok + scoped)
        uncond = "Old versions are removed after a grace period.\n"
        stale = ("After a grace period applies first; at the pinned version (2.13.65)\n"
                 "there is none.\n")
        for lbl, txt in (("scoping clause cut, only the pinned 2.13.65 left", stale),
                         ("naming only 2.13.84, just below the floor",
                          scoped.replace("2.13.85", "2.13.84")),
                         ("naming 2.13.9 (below 2.13.85 numerically, above as a string)",
                          scoped.replace("2.13.85", "2.13.9"))):
            readme_arm(f"kubernetes-cluster README, grace {lbl}", True,
                       expect="without naming a core-provider version",
                       served=parts_ok["served"] + txt)
            readme_arm(f"baremetal-host README, grace {lbl}", True,
                       expect="without naming a core-provider version", bh=bh_ok + txt)
        readme_arm("grace naming a version above the floor (2.14.0) passes", False,
                   served=parts_ok["served"] + scoped.replace("2.13.85", "2.14.0"))
        readme_arm("kubernetes-cluster README with an unconditional grace claim", True,
                   expect="without naming a core-provider version",
                   served=parts_ok["served"] + uncond)
        readme_arm("baremetal-host README with an unconditional grace claim", True,
                   expect="without naming a core-provider version", bh=bh_ok + uncond)
        readme_arm("baremetal-host README file absent (VOID, not a pass)", True,
                   expect="cannot be read", bh=None)
        # The self-contradiction itself: pin and paragraph disagree. It must be
        # reported as a contradiction, not only as a mismatch -- assert the message.
        readme(**{"pull-kc": parts_ok["pull-kc"].replace("0.17.4", "0.15.3")})
        cases += 1
        if not any("one document, two versions" in m for m in check_readme_child_version(td)):
            failures.append("a pin of 0.15.3 beside a paragraph naming 0.17.4 was not "
                            "reported as the Install-vs-served contradiction")
        # ...and no message may claim what Krateo does with a registered version:
        # that is not observed here. Scan the messages the arms produce.
        readme(**{"pull-kc": parts_ok["pull-kc"].replace("0.17.4", "0.15.3")})
        msgs = " ".join(check_readme_child_version(td))
        consequence = r"stops?\b|being served|registers"
        cases += 1
        if not re.search(consequence, "following it registers 0.15.3 and stops 0.17.4 being served"):
            failures.append("the consequence-claim detector no longer matches a known "
                            "consequence sentence -- its silence would mean nothing")
        cases += 1
        if not msgs or re.search(consequence, msgs):
            failures.append("a check_readme_child_version message claims what the "
                            "apiserver or core-provider does with a registered "
                            "version, which this check cannot observe")

    # Arm: the configdrive-hash interlock guard must fire when the key is added
    # (the obvious "fix" that arms a fleet reimage), stay quiet when it is absent,
    # and fire when EXTRA_KEYS has been reshaped so it can no longer check.
    with tempfile.TemporaryDirectory() as td:
        sp = os.path.join(td, "scripts")
        os.makedirs(sp)
        bp = os.path.join(sp, "ironic-node-extra-bridge.py")
        safe = 'EXTRA_KEYS = ("kubeadm_join", "cert_key", "drain_kubeconfig")\n'
        armed = ('EXTRA_KEYS = ("kubeadm_join", "cert_key",\n'
                 '              "deployed_configdrive_hash")\n')
        with open(bp, "w") as fh:
            fh.write(safe)
        cases += 1
        if check_configdrive_hash_interlock(td):
            failures.append("the interlock guard fired on a bridge that correctly "
                            "EXCLUDES deployed_configdrive_hash")
        with open(bp, "w") as fh:
            fh.write(armed)
        cases += 1
        if not check_configdrive_hash_interlock(td):
            failures.append("deployed_configdrive_hash present in EXTRA_KEYS did "
                            "NOT trip the interlock guard -- a fleet reimage would "
                            "be armed with nothing objecting")
        with open(bp, "w") as fh:
            fh.write("EXTRA_KEY_SET = {'kubeadm_join'}\n")
        cases += 1
        if not check_configdrive_hash_interlock(td):
            failures.append("EXTRA_KEYS being reshaped away did not trip the "
                            "interlock guard -- it would verify nothing silently")

    # Arm: the isolation check must catch each of the three real shapes found, and
    # must NOT fire on a bare `helm package`, which never contacts a cluster.
    with tempfile.TemporaryDirectory() as td:
        cases_mk = [
            ("\tkubectl apply -f x.yaml\n", True, "bare kubectl apply"),
            ("\thelm upgrade --install foo ./chart\n", True, "bare helm upgrade"),
            ("\t./scripts/create-ironic-oas-configmap.sh ns\n", True,
             "OAS script without KUBECTL="),
            ("\thelm package charts/foo -d dist/\n", False, "bare helm package"),
            ("\t$(KUBECTL) apply -f x.yaml\n", False, "$(KUBECTL) apply"),
            ("\t# kubectl apply -f x.yaml\n", False, "a commented-out kubectl"),
        ]
        for recipe, should_fire, label in cases_mk:
            with open(os.path.join(td, "Makefile"), "w") as fh:
                fh.write("target:\n" + recipe)
            cases += 1
            fired = bool(check_kubeconfig_isolation(td))
            if fired != should_fire:
                failures.append(f"isolation check {'missed' if should_fire else 'falsely fired on'} {label}")

    print(f"  self-test: {cases} cases")
    for f in failures:
        print(f"    FAIL {f}")
    if failures:
        print("  SELF-TEST FAILED -- the real result below would be meaningless")
        return False
    print("  self-test: OK (the check demonstrably still fails on bad input)")
    return True


def lifecycle_fallback(root=None):
    """The literal apiVersion `kubernetes-cluster.lifecycleApiVersion` falls back to.

    Returns (fallback_string, source_path) or (None, path) if the define is gone.
    """
    root = root or REPO
    path = os.path.join(root, "charts/kubernetes-cluster/templates/_helpers.tpl")
    with open(path) as fh:
        body = fh.read()
    m = re.search(
        r'define\s+"kubernetes-cluster\.lifecycleApiVersion".*?'
        r'default\s+"([^"]+)"\s+\.Values\.lifecycleApiVersion',
        body, re.S)
    return (m.group(1) if m else None), path


def check_lifecycle_fallback(charts, root=None):
    """The parent's child-apiVersion fallback must name the child it ships against.

    `lifecycleApiVersion` is OPTIONAL in the generated KubernetesCluster CRD and
    has no schema default, so the chart's fallback is REACHABLE: a cluster CR that
    omits the field renders BaremetalHosts at whatever this string says. It was
    stale at v0-5-6 while the served child version was v0-6-2, which would have
    wedged any fresh cluster CR -- invisibly, because the one live CR sets the
    field explicitly and never took the fallback path.

    Nothing else catches this. `helm lint` sees a valid string; `helm template`
    renders no BaremetalHost at all offline (they gate on a live lookup), so even
    a full render is silent on it.
    """
    want = charts.get("baremetal-host")
    got, path = lifecycle_fallback(root)
    rel = os.path.relpath(path, root or REPO)
    if got is None:
        return [f"{rel}: the lifecycleApiVersion define is gone or reshaped -- "
                f"this check now verifies nothing and must be updated, not deleted"]
    if want is None:
        return [f"charts/baremetal-host/Chart.yaml: no version found, so {rel}'s "
                f"fallback {got} cannot be checked against anything"]
    if got != want:
        return [f"{rel}: lifecycleApiVersion falls back to {got}, but "
                f"charts/baremetal-host ships {want}. A KubernetesCluster CR that "
                f"omits the field would render BaremetalHosts at an apiVersion the "
                f"apiserver does not serve. Bump the fallback with the child chart."]
    return []


def check_readme_child_version(root=None):
    """The parent README's version pins must equal the Chart.yaml of the chart each names.

    `charts/kubernetes-cluster/README.md` states the `baremetal-host` blueprint
    version "this chart renders by default" in its Requirements table, and its
    Install block tells the reader to `helm pull` both blueprints. All prose, so
    nothing tied them to the charts: baremetal-host read 0.6.3 against 0.8.1, and
    the kubernetes-cluster pin read 0.15.3 against 0.17.4, four lines above a
    paragraph that named 0.17.4 correctly -- which is why nobody saw.

    The messages state only what this check reads: a number in the README against
    a number in Chart.yaml. What Krateo does with a registered version is NOT
    observed here (see #226 for what the core-provider source does); do not add a
    claim about it to a message.

    Every comparison is against the named chart's Chart.yaml -- the single source --
    and never against the _helpers.tpl fallback or against other prose, so two wrong
    numbers cannot agree. The Install pin and the "is served as" paragraph are also
    checked against EACH OTHER, because that contradiction is the shape that bit.
    A row, line or paragraph that cannot be found is a finding, never a pass.
    """
    root = root or REPO
    rel = "charts/kubernetes-cluster/README.md"
    want = {}
    for chart in ("baremetal-host", "kubernetes-cluster"):
        try:
            with open(os.path.join(root, "charts", chart, "Chart.yaml")) as fh:
                want[chart] = str(yaml.safe_load(fh)["version"])
        except (OSError, KeyError, TypeError):
            return [f"charts/{chart}/Chart.yaml: no version found, so the {rel} "
                    f"{chart} version cannot be checked against anything"]
    try:
        with open(os.path.join(root, rel)) as fh:
            body = fh.read()
    except OSError:
        return [f"{rel}: cannot be read -- this check now verifies nothing and must "
                f"be updated, not deleted"]
    out = []
    found = {}
    for key, chart, what, pat in (
            ("row", "baremetal-host",
             "the Requirements table `baremetal-host` blueprint row",
             r'^\|\s*`baremetal-host`\s+blueprint\s*\|\s*`([^`]+)`\s*\|'),
            ("pull-bh", "baremetal-host",
             "the `helm pull ... charts/baremetal-host --version` line",
             r'helm pull \S*charts/baremetal-host\s+--version\s+(\S+)'),
            ("pull-kc", "kubernetes-cluster",
             "the `helm pull ... charts/kubernetes-cluster --version` line",
             r'helm pull \S*charts/kubernetes-cluster\s+--version\s+(\S+)'),
            ("served", "kubernetes-cluster",
             "the \"chart version is the served apiVersion\" paragraph",
             r'chart version \*is\* the served apiVersion:\s+`([^`]+)`\s+is served as'
             r'\s+`composition\.krateo\.io/v([0-9-]+)`')):
        m = re.search(pat, body, re.M)
        if not m:
            out.append(f"{rel}: {what} is gone or reshaped -- this check now verifies "
                       f"nothing about it and must be updated, not deleted")
            continue
        found[key] = m.group(1)
        if m.group(1) != want[chart]:
            out.append(f"{rel}: {what} names {chart} {m.group(1)}, but "
                       f"charts/{chart}/Chart.yaml ships {want[chart]}: the README "
                       f"and the chart disagree about which version this documents. "
                       f"Update it with the chart.")
        if key == "served" and m.group(2) != m.group(1).replace(".", "-"):
            out.append(f"{rel}: {what} says {m.group(1)} is served as v{m.group(2)}, "
                       f"which is not that version with dots turned to dashes.")
    out += _grace_findings(rel, body)
    if "pull-kc" in found and "served" in found and found["pull-kc"] != found["served"]:
        # Condition only. The serving mechanism (does registering one version stop
        # the previous being served?) is not observed here (#226) -- keep every
        # clause below something this check read.
        out.append(f"{rel}: the Install block pins kubernetes-cluster "
                   f"{found['pull-kc']} while the paragraph below it names "
                   f"{found['served']} as the served apiVersion: one document, two "
                   f"versions, so a reader following it in order cannot be doing what "
                   f"the paragraph describes. Make them name one version.")
    out += _readme_served_paragraph(root, "baremetal-host", want["baremetal-host"])
    return out


GRACE_FROM = (2, 13, 85)   # first core-provider release with the removal grace window


def _grace_findings(rel, body):
    """A "grace" claim in the served-apiVersion paragraph must name the version it holds from.

    The grace window exists only from core-provider 2.13.85; both READMEs pin an
    older core-provider in their Requirements table, so an unconditional "after a
    grace period" contradicts the same file. Each sentence of the paragraph that
    says "grace" must name a core-provider version >= GRACE_FROM, compared as integer
    tuples (as strings 2.13.9 would sort above 2.13.85). Naming only an older
    version, such as the pinned 2.13.65 where there is NO grace, is the same
    contradiction and is a finding too. Needs the paragraph to exist;
    its absence is reported by the caller, not here.
    """
    m = re.search(r'chart version \*is\* the served apiVersion:.*?(?:\n\s*\n|\Z)', body, re.S)
    if not m:
        return []
    para = " ".join(m.group(0).split())
    return [f"{rel}: the served-apiVersion paragraph mentions a grace period without "
            f"naming a core-provider version >= {'.'.join(map(str, GRACE_FROM))}, the "
            f"version it applies from ({sent.strip()[:80]!r}...): "
            f"the Requirements table pins an older core-provider, so an unconditional "
            f"grace claim contradicts the same file."
            for sent in re.split(r'(?<=\.)\s+', para)
            if re.search(r'grace', sent, re.I) and not any(
                tuple(int(n) for n in v) >= GRACE_FROM
                for v in re.findall(r'(\d+)\.(\d+)\.(\d+)', sent))]


def _readme_served_paragraph(root, chart, want):
    """`charts/<chart>/README.md`'s own "served apiVersion" paragraph vs its Chart.yaml.

    check_readme_child_version first covered only kubernetes-cluster's README, which
    is how baremetal-host's copy of the paragraph went unchecked. Same rules: value
    equals Chart.yaml, apiVersion is that value with dots turned to dashes, and a
    missing or reshaped paragraph is a finding, never a pass.
    """
    rel = f"charts/{chart}/README.md"
    try:
        with open(os.path.join(root, rel)) as fh:
            body = fh.read()
    except OSError:
        return [f"{rel}: cannot be read -- this check now verifies nothing and must "
                f"be updated, not deleted"]
    what = "the \"chart version is the served apiVersion\" paragraph"
    m = re.search(r'chart version \*is\* the served apiVersion:\s+`([^`]+)`\s+is served as'
                  r'\s+`composition\.krateo\.io/v([0-9-]+)`', body, re.M)
    if not m:
        return [f"{rel}: {what} is gone or reshaped -- this check now verifies "
                f"nothing about it and must be updated, not deleted"]
    out = _grace_findings(rel, body)
    if m.group(1) != want:
        out.append(f"{rel}: {what} names {chart} {m.group(1)}, but "
                   f"charts/{chart}/Chart.yaml ships {want}: the README "
                   f"and the chart disagree about which version this documents. "
                   f"Update it with the chart.")
    if m.group(2) != m.group(1).replace(".", "-"):
        out.append(f"{rel}: {what} says {m.group(1)} is served as v{m.group(2)}, "
                   f"which is not that version with dots turned to dashes.")
    return out


def check_configdrive_hash_interlock(root=None):
    """`deployed_configdrive_hash` must stay OUT of the bridge's EXTRA_KEYS.

    baremetal-host auto-fires transition-undeploy -- Ironic wipes the blade --
    when the observed configdrive hash is non-empty and differs from the rendered
    one. The rendered one is the PARENT CHART VERSION, not a hash of the
    configdrive. So the moment this key is mirrored into the CR, every chart bump
    looks like drift and reimages all six blades.

    The blade does publish the hash to Ironic. The bridge declining to carry it is
    the whole interlock, and a comment was once its only protection: adding one
    tuple entry -- the obvious way to "fix" drift detection not working -- arms a
    fleet reimage with nothing objecting.

    v0.13.26 made the rendered value a real content hash, which removes the
    ORIGINAL reason for the exclusion: a chart bump no longer looks like drift.
    It does NOT make arming safe, and this is the part worth reading before
    deleting this guard. What each blade has already published to Ironic is a
    chart-version STRING from whenever it was last deployed. Measured 2026-11-05:

        blade01  None       (bootstrap CP never published)
        blade02  "0.13.19"      blade04  "0.13.18"
        blade03  "0.13.19"      blade05  "0.13.18"
                                blade06  "0.13.18"

    None of those can equal a content hash. So mirroring the key today sets
    observed to a stale version string and fires auto-undeploy on the five blades
    whose value is non-empty -- including two of three control planes, which takes
    etcd quorum with it. blade01 is spared only because v0.4.3 suppresses on
    empty-observed.

    The precondition for arming is therefore not "the hash is a content hash" but
    "every blade has republished under a chart that stamps one", which happens on
    each blade's next deploy. Verify by reading Ironic's node.extra and seeing
    content hashes rather than version strings -- then add the key and delete this
    guard in the same commit.
    """
    root = root or REPO
    path = os.path.join(root, "scripts/ironic-node-extra-bridge.py")
    rel = os.path.relpath(path, root)
    with open(path) as fh:
        body = fh.read()
    m = re.search(r"^EXTRA_KEYS\s*=\s*\((.*?)\)", body, re.S | re.M)
    if not m:
        return [f"{rel}: EXTRA_KEYS not found or reshaped -- this guard now "
                f"verifies nothing and must be updated, not deleted"]
    keys = set(re.findall(r'"([^"]+)"', m.group(1)))
    if not keys:
        return [f"{rel}: EXTRA_KEYS parsed as empty -- the guard cannot confirm "
                f"the exclusion, so treat it as unverified"]
    if "deployed_configdrive_hash" in keys:
        return [f"{rel}: deployed_configdrive_hash is in EXTRA_KEYS. Mirroring it "
                f"arms baremetal-host's auto-undeploy on every chart bump, because "
                f"the rendered hash is the parent CHART VERSION, not a content "
                f"hash. As of v0.13.26 the RENDERED value is a content hash, but "
                f"what the blades have PUBLISHED is still a stale chart-version "
                f"string, so mirroring now fires auto-undeploy on every blade whose "
                f"published value is non-empty -- measured 2026-11-05 as five of "
                f"six, including two of three control planes. Arm only once every "
                f"blade has republished under v0.13.26+; see this function's "
                f"docstring for how to check."]
    return []


# Helm subcommands that never contact a cluster, so a bare `helm` is fine.
_HELM_LOCAL = ("package", "template", "lint", "repo", "show", "dependency", "create")


def check_kubeconfig_isolation(root=None):
    """No Makefile recipe may reach a cluster through bare `kubectl` or `helm`.

    Every cluster call must go through $(KUBECTL) / $(HELMK), which carry
    --kubeconfig local/kubeconfig.<cluster> and an explicit --context. A bare
    command silently targets whatever ~/.kube/config points at -- so the failure
    is not an error, it is a correct-looking apply against the wrong cluster, and
    nothing reports it.

    Found 2026-11-05 in four recipes, two of them `helm upgrade --install`
    (baremetal-lifecycle and ironic itself), plus apply-oas invoking a script that
    defaults KUBECTL to bare `kubectl` when the Makefile does not pass it. That
    last one is the reason this checks for the script invocation too and not just
    for the two binaries: a recipe can leak isolation without naming kubectl.
    """
    root = root or REPO
    path = os.path.join(root, "Makefile")
    rel = os.path.relpath(path, root)
    problems = []
    with open(path) as fh:
        for n, line in enumerate(fh, 1):
            if not line.startswith("\t"):
                continue
            body = line[1:].lstrip("-@").strip()
            if body.startswith("#") or not body:
                continue
            first = body.split()[0] if body.split() else ""
            if first == "kubectl":
                problems.append(f"{rel}:{n}: bare `kubectl` -- use $(KUBECTL), which "
                                f"pins --kubeconfig and --context: {body[:60]}")
            elif first == "helm":
                sub = body.split()[1] if len(body.split()) > 1 else ""
                if sub not in _HELM_LOCAL:
                    problems.append(f"{rel}:{n}: bare `helm {sub}` reaches a cluster "
                                    f"-- use $(HELMK): {body[:60]}")
            elif "create-ironic-oas-configmap.sh" in body and "KUBECTL=" not in body:
                problems.append(f"{rel}:{n}: the OAS script defaults KUBECTL to bare "
                                f"`kubectl`; pass KUBECTL=\"$(KUBECTL)\": {body[:60]}")
    return problems


def main():
    ap = argparse.ArgumentParser()
    # both spellings accepted; dest stays `self_test` (first long option wins).
    ap.add_argument("--self-test", "--selftest", action="store_true",
                    help="prove the check can still fail, then exit")
    args = ap.parse_args()

    if args.self_test:
        return 0 if self_test() else 2

    rmap = resource_kinds()
    with tempfile.TemporaryDirectory() as td:
        snippets, unparseable = doc_snippets(td)
        skipped_ignored = []
        files = targets(skipped_ignored) + snippets
        charts = chart_versions()
        problems, seen = check(files, charts, config_kinds(), REPO, rmap,
                               required_spec_fields())
    if skipped_ignored:
        print(f"  {len(skipped_ignored)} file(s) skipped: gitignored and untracked "
              f"(records of running clusters, not examples; CI cannot see them): "
              + ", ".join(os.path.relpath(f, REPO) for f in sorted(skipped_ignored)))
    problems += check_lifecycle_fallback(charts)
    problems += check_readme_child_version()
    problems += check_configdrive_hash_interlock()
    problems += check_kubeconfig_isolation()
    print(f"  checked {seen} resources across {len(files)} files "
          f"({len(snippets)} of them ```yaml fences in docs/ and charts/*/README.md"
          f"{f'; {len(unparseable)} further fence(s) do not parse and were NOT checked' if unparseable else ''}) "
          f"+ the parent's child-apiVersion fallback "
          f"+ the configdrive-hash interlock "
          f"+ Makefile kubeconfig isolation")
    if problems:
        print(f"  {len(problems)} problem(s):")
        for p in problems:
            print(f"    - {p}")
        return 1
    if seen == 0:
        print("  NOTHING CHECKED -- the glob matched no resources; treat as a failure")
        return 1
    print("  OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
