#!/usr/bin/env python3
"""Read `status.schemaWarnings` off every live RestDefinition and fail if any is set.

WHY THIS EXISTS, AND WHY IT TOOK SO LONG TO EXIST
-------------------------------------------------
`docs/IMPLEMENTATION.md` said twice that oasgen reports generation warnings "as a
Kubernetes Warning Event and NOWHERE ELSE", and that "no condition carries them" --
so the diagnosis expired after the apiserver's 1h event TTL and the only way to see
one was to be looking within the hour after a render.

**Both statements were wrong.** oasgen writes the same warnings to
`status.schemaWarnings`, a real shipped status field, on EVERY render and
unconditionally -- so it persists indefinitely and it CLEARS when the cause is
fixed. Confirmed on the live cluster at 0.54.1: the field is in the CRD schema
alongside `conditions`, `digest` and `generatorBuild`, and it was holding NINE
warnings across three RestDefinitions that nothing in this repo had ever read --
including one saying a `get` verb addressed a path absent from its own OAS.

That is the whole lesson. The first telling was "it is silent"; the correction was
"it is an event, and nowhere else"; the truth is "it is a durable status field".
Each version was more specific than the last and two of the three were wrong.

THREE WAYS AN EMPTY RESULT CAN BE A LIE, each of which VOIDS rather than reporting
zero. The third is the nova session's, and it is the one I had missed:

    no RestDefinitions found        -> wrong cluster or wrong GVR
    no status.schemaWarnings field  -> an oasgen that does not populate it
    no status.generatorBuild        -> never rendered, so empty means UNKNOWN

`--selftest` proves all three can fire, and that a clean corpus still passes. A
control that cannot fail is worth less than no check, because it reports success.

Needs a live cluster, like regenerate-crds-check. Not a CI gate.
"""
import json
import os
import shlex
import subprocess
import sys


class Void(Exception):
    """An empty result that is not evidence."""


# Warnings this repo CANNOT clear, because the cause is an upstream defect rather
# than a misconfiguration here. Each entry must name the issue and why.
#
# Why this list exists at all, from the nova session's gate design: a gate that
# merely FAILS forever on a known upstream cause trains people to ignore it, in the
# same way a gate that is red on main does. Theirs announces its own blind spot on
# every run -- "SKIPPED, and this is not a pass: oasgen 0.52.0 predates
# status.schemaWarnings, which first appears in 0.54.0" -- so the blind spot
# survives whoever knew about it. This is the same idea applied to a FAIL.
#
# The signature must be narrow enough that a DIFFERENT warning mentioning the same
# field still fails; `--selftest` has a case proving exactly that.
BLOCKED_UPSTREAM = [
    {
        "signature": "is omitted from the generated spec because verb",
        "issue": "oasgen path-param suppression (measured, not filed)",
        "why": ("MEASURED THREE WAYS and benign for every kind in this repo. A "
                "requestFieldMapping suppresses the path parameter's own spec property; "
                "only an independent request-BODY declaration rescues it. For "
                "Allocation, DeployTemplate and PortGroup the suppressed property is "
                "`uuid`, which is supplied from `spec.name` by the mapping and surfaced "
                "through additionalStatusFields -- so no author ever sets it and nothing "
                "is lost. The warning's own suggested remedies are both WRONG here: "
                "there is nothing to remove from the CR, and removing the fieldMapping "
                "would break get/delete. A warning on a correct configuration.\n"
                "Three independent channels agree it is this mechanism: live CRD dumps "
                "(2026-11-04), static OAS reading (scripts/check-restdefinition-shape.py "
                "check E), and this generator warning itself (2026-11-12)."),
    },
    {
        "signature": "is absent from the items the findby response carries",
        "issue": "oasgen #575 (power) / BY DESIGN (provision)",
        "why": ("STALE UNTIL 2026-11-13, in the dangerous direction. This entry read "
                "\"Both ironic-node-power and ironic-node-provision carry the transform, "
                "so this warning is a FALSE POSITIVE on both\" -- which stopped being "
                "true when #65 REMOVED provision's findby responseTransform. It was "
                "classifying a literally-true warning as benign on a basis that no "
                "longer held.\n"
                "The two kinds need OPPOSITE reasons:\n"
                "  POWER -- false positive. It carries `if (.name and .power_state) then "
                ".node_id = .name else . end`, and the generator does not evaluate "
                "responseTransform (restclient.go:711, normalizeItems applies it before "
                "matching).\n"
                "  PROVISION -- LITERALLY TRUE, AND INTENDED. No findby transform, "
                "deliberately: with no `get` and no `update`, its create is dispatched "
                "only when Observe reports the resource ABSENT, so a findby that never "
                "matches is what fires the provision PUT. Making findby match disabled "
                "every transition for 24 hours (#65). The warning's own advice IS the "
                "outage.\n"
                "Accepted for both kinds for opposite reasons, which is why one "
                "signature cannot carry one justification."),
    },
    {
        "signature": "status field 'node_id' not found in response",
        "issue": "oasgen #575 (power) / BY DESIGN (provision)",
        "why": ("POWER: false positive -- /v1/nodes returns `name` and `uuid`, and its "
                "findby responseTransform manufactures `node_id` from `.name`; the "
                "generator does not evaluate the transform.\n"
                "PROVISION: true and intended, same reason as the entry above -- no "
                "transform, so `node_id` really is absent from the findby response. "
                "Nothing reads NodeProvision status; the charts read provision_state off "
                "the BaremetalNode CR."),
    },
    {
        "signature": "status field 'target_provision_state' not found in response",
        "issue": "BY DESIGN -- the declaration is kept ON PURPOSE so this warning survives",
        "why": ("THIS WARNING EXISTS BECAUSE THE DECLARATION WAS KEPT, and that was a "
                "decision, not an oversight.\n"
                "`target_provision_state` is in NodeProvision's additionalStatusFields and "
                "can never populate: the kind's only reader is findby, which never matches "
                "by design, and since 2026-11-13 the OAS no longer falsely claims "
                "/v1/nodes carries it (MEASURED on two clusters: the collection returns 7 "
                "keys, the single-node GET 69). Correcting that document is what made the "
                "generator able to say so -- before, the false schema suppressed it.\n"
                "REMOVING the entry would make the manifest fully honest AND SILENCE THIS "
                "WARNING, and a silent document is indistinguishable from a tool that is "
                "not looking. Keeping it preserves a claim for the generator to contradict "
                "-- the only standing, machine-checked record that this kind's status "
                "cannot populate. The manifest comment says the same thing, but nothing "
                "checks a comment.\n"
                "SO THIS ENTRY IS TWO-WAY. If the warning ever DISAPPEARS, something "
                "changed worth knowing: either somebody removed the declaration (fine, but "
                "deliberately) or Ironic began returning the field in the collection, which "
                "would mean the provision kind could finally be made observable. Framing "
                "owed to openstack-nova-operator-kog, who named the tension between an "
                "honest document and a surviving diagnostic."),
    },
    {
        "signature": "set in configurationFields not found in schema",
        "issue": "immutable configurationFields (see docs/IMPLEMENTATION.md §9.13b)",
        "why": ("the dead X-Ironic-Endpoint entry is removed in the manifests, but "
                "`configurationFields` is IMMUTABLE UNCONDITIONALLY (rule `self == oldSelf`, "
                "oasgen types.go:994) -- NOT \"once the CRD has been generated\", which is "
                "what the refusal MESSAGE on that same line claims and is a condition the "
                "rule does not express; measured by aruba-provider-kog on a cluster with no "
                "generated CRD. oasgen #573 will make a DEAD entry removable. "
                "the apply is refused. It clears only on a fresh install."),
    },
]


def registry_problem(entries):
    """-> a description of the first unusable registry entry, or None. An empty
    signature is a substring of every warning, so it would classify ALL of them as
    accepted."""
    for e in entries:
        if not e["signature"].strip():
            return ("a BLOCKED_UPSTREAM entry has an empty signature, which "
                    "would classify every warning as accepted")
    return None


def classify(warning):
    """Return the BLOCKED_UPSTREAM entry this warning matches, or None."""
    for e in BLOCKED_UPSTREAM:
        if e["signature"] in warning:
            return e
    return None


def evaluate(items, status_props):
    """Pure core, so --selftest can drive it. Returns (lines, total_warnings).
    Raises Void when an empty result would not be evidence."""
    if not items:
        raise Void("zero RestDefinitions found. Either the cluster is wrong or the "
                   "GVR is -- a 'no warnings' result from an empty list is not a "
                   "measurement.")
    if "schemaWarnings" not in status_props:
        raise Void("this oasgen's RestDefinition CRD has no status.schemaWarnings "
                   "field, so an empty result says nothing. Upgrade oasgen or drop "
                   "this check.")
    unrendered = [i["metadata"]["name"] for i in items
                  if not (i.get("status") or {}).get("generatorBuild")]
    if unrendered:
        raise Void("these RestDefinitions carry no status.generatorBuild, so their "
                   "empty warning list means UNKNOWN rather than clean:\n    "
                   + "\n    ".join(unrendered)
                   + "\nForce a render (touch the OAS or the spec) before trusting "
                     "a zero.")

    lines, actionable, blocked = [], 0, 0
    for it in sorted(items, key=lambda i: i["metadata"]["name"]):
        name = it["metadata"]["name"]
        warns = (it.get("status") or {}).get("schemaWarnings") or []
        gen = (it.get("status") or {}).get("generatorBuild", "?")
        if warns:
            lines.append(f"  {name}  ({len(warns)} warning(s), generatorBuild={gen})")
            for w in warns:
                e = classify(w)
                if e:
                    blocked += 1
                    lines.append(f"      - BLOCKED-UPSTREAM [{e['issue']}] {w}")
                else:
                    actionable += 1
                    lines.append(f"      - ACTIONABLE {w}")
        else:
            lines.append(f"  {name}  clean (generatorBuild={gen})")
    return lines, actionable, blocked


def kubectl(cmd, args):
    out = subprocess.run(shlex.split(cmd) + args, capture_output=True, text=True)
    if out.returncode != 0:
        raise SystemExit(f"kubectl failed: {out.stderr.strip()[:400]}")
    return out.stdout


def _rd(name, gen="0.54.1-abc", warns=None):
    st = {}
    if gen is not None:
        st["generatorBuild"] = gen
    if warns is not None:
        st["schemaWarnings"] = warns
    return {"metadata": {"name": name}, "status": st}


def _stub_kubectl(tmp, items, crd_props, fail=None):
    """Write a fake kubectl (a python script) and return the `cmd` string main() takes.
    The real main() path -- argument handling, kubectl(), the printing and every exit
    code -- is then driven end to end without a cluster."""
    data = os.path.join(tmp, "stub-data.json")
    with open(data, "w") as fh:
        json.dump({"items": items, "crd_props": crd_props, "fail": fail}, fh)
    stub = os.path.join(tmp, "stub-kubectl.py")
    with open(stub, "w") as fh:
        fh.write(
            "import json, sys\n"
            "d = json.load(open(sys.argv[1]))\n"
            "if d['fail']:\n"
            "    sys.stderr.write(d['fail'])\n"
            "    sys.exit(2)\n"
            "if 'crd' in sys.argv:\n"
            "    print(json.dumps({'spec': {'versions': [{'schema': {'openAPIV3Schema': "
            "{'properties': {'status': {'properties': d['crd_props']}}}}}]}}))\n"
            "else:\n"
            "    print(json.dumps({'items': d['items']}))\n")
    return "%s %s %s" % (shlex.quote(sys.executable), shlex.quote(stub), shlex.quote(data))


def selftest():
    import tempfile
    ok = {"schemaWarnings": {}, "generatorBuild": {}}
    BLOCKED = "identifier \"node_id\" is absent from the items the findby response carries"
    # Mentions node_id and findby but is NOT the blocked signature -- must stay ACTIONABLE.
    # Without this case the signature could be widened until it swallows real warnings,
    # and every other arm would still pass.
    NEAR_MISS = "identifier \"node_id\" is absent from the get response, so get cannot resolve"
    # A VOID arm names the START of the exact message it must raise, so it proves WHICH
    # of the three controls fired and not merely that one did.
    V_EMPTY = "zero RestDefinitions found."
    V_FIELD = "this oasgen's RestDefinition CRD has no status.schemaWarnings field"
    V_BUILD = "these RestDefinitions carry no status.generatorBuild"
    cases = [
        ("no RestDefinitions must VOID", [], ok, ("VOID", V_EMPTY)),
        ("no schemaWarnings field must VOID", [_rd("a")], {"conditions": {}}, ("VOID", V_FIELD)),
        ("no generatorBuild must VOID", [_rd("a", gen=None)], ok, ("VOID", V_BUILD)),
        ("clean corpus must PASS 0 actionable / 0 blocked", [_rd("a"), _rd("b")], ok, (0, 0)),
        ("unknown warnings are ACTIONABLE", [_rd("a", warns=["x", "y"])], ok, (2, 0)),
        ("the #575 signature is BLOCKED-UPSTREAM", [_rd("a", warns=[BLOCKED])], ok, (0, 1)),
        ("a NEAR MISS must stay ACTIONABLE", [_rd("a", warns=[NEAR_MISS])], ok, (1, 0)),
        ("a blocked warning must not mask an actionable one",
         [_rd("a", warns=[BLOCKED, "something real"])], ok, (1, 1)),
        # EVERY REGISTRY ENTRY MUST BE REACHABLE. An entry whose signature has a typo
        # never matches, so its warning silently reads as ACTIONABLE forever -- or, worse,
        # a future entry meant to accept something quietly accepts nothing. The
        # target_provision_state entry is the one that exists to be a STANDING two-way
        # diagnostic, so it is the one that most needs to be shown to fire.
        ("the kept-on-purpose target_provision_state warning is classified",
         [_rd("a", warns=["generation error at additionalStatusFields."
                          "target_provision_state: status field "
                          "'target_provision_state' not found in response, "
                          "defaulting to string"])], ok, (0, 1)),
    ]

    failures = 0
    n_arms = 0

    def arm(label, cond, detail=""):
        nonlocal failures, n_arms
        n_arms += 1
        failures += (not cond)
        print(f"  [{'ok' if cond else 'FAILED'}] {label}" + ("" if cond else f"  -> {detail}"))

    # The registry guard, driven on both sides: the real registry is usable, and an
    # empty-signature entry is refused with its own message.
    arm("the real registry has no empty signature", registry_problem(BLOCKED_UPSTREAM) is None,
        str(registry_problem(BLOCKED_UPSTREAM)))
    arm("an empty/blank signature is refused, with its own message",
        registry_problem([{"signature": "x"}, {"signature": "  "}])
        == "a BLOCKED_UPSTREAM entry has an empty signature, which would classify every "
           "warning as accepted")

    for label, items, props, expect in cases:
        try:
            _, a, b = evaluate(items, props)
            got = (a, b)
        except Void as v:
            got = ("VOID", str(v))
        if isinstance(expect, tuple) and expect[0] == "VOID":
            if got[0] != "VOID":
                arm(label, False, f"wrong exit: want VOID, got counts {got}")
            elif not got[1].startswith(expect[1]):
                arm(label, False, f"right exit, wrong reason: VOID said {got[1][:90]!r}")
            else:
                arm(label, True)
        else:
            arm(label, got == expect, f"want {expect}, got {got}")

    # Every registry entry is reached by a warning carrying ITS signature, and is the entry
    # that classify() returns -- an entry shadowed by an earlier, broader one is dead.
    for e in BLOCKED_UPSTREAM:
        w = "generation error: " + e["signature"] + " (synthetic)"
        arm("registry entry classifies as itself: " + e["signature"][:44],
            classify(w) is e, "classified as %r" % (classify(w) or {}).get("signature"))

    # The unrendered void names exactly the unrendered RestDefinitions, sorted as given.
    try:
        evaluate([_rd("r1"), _rd("n1", gen=None), _rd("n2", gen=None)], ok)
        arm("unrendered VOID names the offenders", False, "no Void raised")
    except Void as v:
        msg = str(v)
        arm("unrendered VOID lists exactly the unrendered names",
            "\n    n1\n    n2\n" in msg and "r1" not in msg.replace("generatorBuild", ""), msg)

    # evaluate()'s lines, EXACTLY, and in name order regardless of input order.
    lines, act, blk = evaluate(
        [_rd("c", warns=["real problem"]), _rd("a"), _rd("b", warns=[BLOCKED])], ok)
    issue = classify(BLOCKED)["issue"]
    want = [
        "  a  clean (generatorBuild=0.54.1-abc)",
        "  b  (1 warning(s), generatorBuild=0.54.1-abc)",
        f"      - BLOCKED-UPSTREAM [{issue}] {BLOCKED}",
        "  c  (1 warning(s), generatorBuild=0.54.1-abc)",
        "      - ACTIONABLE real problem",
    ]
    arm("evaluate() report lines are exact and name-sorted", lines == want and (act, blk) == (1, 1),
        f"got {lines!r}")

    # main() end to end through a stub kubectl.  CSW_NESTED stops the child that is run
    # with --self-test from spawning children of its own.
    if not os.environ.get("CSW_NESTED"):
        me = os.path.abspath(__file__)

        def drive(args, env_extra=None):
            env = dict(os.environ, CSW_NESTED="1", **(env_extra or {}))
            r = subprocess.run([sys.executable, "-I", me] + args, capture_output=True,
                               text=True, env=env)
            return r.returncode, r.stdout.split("\n"), r.stderr.split("\n")

        def verdict(label, want_rc, rc, where, want_line, prefix=False):
            hit = (any(l.startswith(want_line) for l in where) if prefix else want_line in where)
            if rc == want_rc and hit:
                arm(label, True)
            elif rc == want_rc:
                arm(label, False, f"right exit (rc={rc}), wrong reason: no line {want_line!r} in "
                                  f"{[l for l in where if l][-3:]!r}")
            else:
                arm(label, False, f"wrong exit: rc={rc} want {want_rc}")

        with tempfile.TemporaryDirectory(prefix="csw-st-") as tmp:
            props = {"schemaWarnings": {}, "generatorBuild": {}}
            rc, out, err = drive([_stub_kubectl(tmp, [_rd("a"), _rd("b")], props)])
            verdict("main: clean corpus -> rc 0 and says so", 0, rc, out,
                    "  0 schema warnings, with every control passing.")
            verdict("main: controls line counts the RestDefinitions", 0, rc, out,
                    "  controls passed: 2 RestDefinition(s), schemaWarnings in the schema, "
                    "every one rendered")
            verdict("main: BLIND SPOT is printed even on a clean pass", 0, rc, out,
                    "  BLIND SPOT -- this gate cannot reach zero while these are open:")
            verdict("main: counts line", 0, rc, out, "  actionable=0  blocked-upstream=0")

            rc, out, err = drive([_stub_kubectl(tmp, [_rd("a", warns=[BLOCKED])], props)])
            verdict("main: blocked-only -> rc 0, but NOT a clean sheet", 0, rc, out,
                    "  PASS with 1 blocked-upstream warning(s). NOT a clean sheet:")
            arm("main: blocked-only does not also claim zero warnings",
                "  0 schema warnings, with every control passing." not in out)

            rc, out, err = drive([_stub_kubectl(tmp, [_rd("a", warns=["real problem"])], props)])
            verdict("main: an actionable warning -> rc 1 naming the count", 1, rc, err,
                    "FAIL: 1 ACTIONABLE schema warning(s).")

            rc, out, err = drive([_stub_kubectl(tmp, [], props)])
            verdict("main: a Void becomes CONTROL FAILED, rc 1", 1, rc, err,
                    "CONTROL FAILED: " + V_EMPTY, prefix=True)

            rc, out, err = drive([_stub_kubectl(tmp, [_rd("a")], props, fail="boom")])
            verdict("main: kubectl failing -> rc 1 with its stderr", 1, rc, err,
                    "kubectl failed: boom")

            rc, out, err = drive(["--bogus"])
            verdict("main: an unknown --flag is refused, rc 64", 64, rc, err,
                    "refusing unrecognised option: --bogus")
            for spelling in ("--selftest", "--self-test"):
                rc, out, err = drive([spelling])
                import re
                ran = [l for l in out if re.match(r"^  selftest: (\d+)/\1 -- ", l)]
                arm("main: %s runs the self-test (equal, reported arm count)" % spelling,
                    rc == 0 and len(ran) == 1, f"rc={rc} out_tail={[l for l in out if l][-2:]!r}")

    if failures:
        raise SystemExit(f"SELFTEST FAILED: {failures} of {n_arms}")
    print(f"  selftest: {n_arms}/{n_arms} -- three VOID paths fire with their own messages, a "
          "clean corpus passes, every registry entry classifies as itself, a near miss stays "
          "actionable, a blocked warning cannot mask a real one, and main() exits correctly")


def main():
    # MODE FLAGS: both spellings. This screen also takes a POSITIONAL kubectl
    # invocation, so unknown arguments cannot be refused wholesale -- but an
    # unrecognised `--`-prefixed first argument IS refused, because that is the typo
    # case. Without this, `--self-test` was taken as the kubectl command and failed
    # obscurely while looking like a cluster problem.
    _first = sys.argv[1] if len(sys.argv) > 1 else ""
    if _first in ("--selftest", "--self-test"):
        return selftest()
    if _first.startswith("--"):
        sys.stderr.write("usage: %s [--selftest|--self-test] [<kubectl invocation>]\n" % sys.argv[0])
        sys.stderr.write("refusing unrecognised option: %s\n" % _first)
        sys.stderr.write("(a positional kubectl command is accepted; an unknown --flag is not)\n")
        return 64

    # The caller passes the full kubectl invocation, so --kubeconfig/--context
    # isolation is preserved and ~/.kube/config is never consulted.
    cmd = sys.argv[1] if len(sys.argv) > 1 else "kubectl"

    items = json.loads(kubectl(cmd, ["get", "restdefinitions.v1alpha1.ogen.krateo.io",
                                     "-A", "-o", "json"])).get("items", [])
    crd = json.loads(kubectl(cmd, ["get", "crd", "restdefinitions.ogen.krateo.io",
                                   "-o", "json"]))
    props = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"][
        "properties"]["status"]["properties"]

    try:
        lines, actionable, blocked = evaluate(items, props)
    except Void as v:
        raise SystemExit(f"CONTROL FAILED: {v}")

    print(f"  controls passed: {len(items)} RestDefinition(s), schemaWarnings in the "
          f"schema, every one rendered\n")
    print("\n".join(lines))

    # THE BLIND SPOT, announced on EVERY run including a passing one, so it survives
    # whoever knew about it rather than living in a PR description nobody re-reads.
    print("\n  BLIND SPOT -- this gate cannot reach zero while these are open:")
    for e in BLOCKED_UPSTREAM:
        print(f"      [{e['issue']}] {e['why']}")
    print(f"\n  actionable={actionable}  blocked-upstream={blocked}")

    if actionable:
        raise SystemExit(
            f"FAIL: {actionable} ACTIONABLE schema warning(s).\n"
            "These persist on the object and clear when fixed, so a non-zero count is\n"
            "current state, not history. Each names a field or path that will not\n"
            "resolve at runtime. The blocked-upstream ones above are NOT counted here\n"
            "and are NOT a pass -- they are a defect someone else has to fix."
        )
    if blocked:
        print(f"  PASS with {blocked} blocked-upstream warning(s). NOT a clean sheet:\n"
              "  nothing here can clear them, and they will reappear on any fresh render.")
    else:
        print("  0 schema warnings, with every control passing.")


if __name__ == "__main__":
    # sys.exit(main()), not bare main(): the success path returns None (exit 0) and
    # selftest() raises SystemExit("SELFTEST FAILED: ...") on a broken control, which
    # exits 1 -- VERIFIED by planting a wrong sentinel in a copy and watching the exit
    # code move to 1, rather than assumed from reading. But a bare call DISCARDS any
    # return value, which silently swallowed the usage exit 64 added above it.
    sys.exit(main())
