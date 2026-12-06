#!/usr/bin/env python3
"""spec.undeploy=true with an empty provisionState lookup must leave a marker, not silence (#253).

`transition-undeploy.yaml` renders a NodeProvision only when the live provision_state is one of
a fixed list. An EMPTY lookup used to render nothing at all: the node stayed powered and
provisioned and nothing said why. It now renders an `<release>-undeploy-blocked` ConfigMap.

WHY THIS NEEDS NO CLUSTER. A Helm `lookup` returns empty with no cluster, so plain
`helm template` always produces the exact condition the marker fires on.

THE MARKER IS NOT A PREDICATE. It is a ConfigMap and drives no transition; see the v0.6.1
comment in the template for what a predicate there cost.

Arms: (1) undeploy=true -> marker, by exact text; (2) undeploy=false -> NO marker, and the
render is non-empty so absence is not an empty render; (3) detached -> no marker, non-empty;
(4) no NodeProvision/undeploy rendered in arm 1 (marker must not become a transition).
EXIT: 0 pass, 1 finding, 2 VOID (helm missing / render failed / empty render), never a pass.
"""
import os
import shutil
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHART = os.path.join(REPO, "charts", "baremetal-host")
NAME = "r-undeploy-blocked"
LABEL = 'baremetal.ogen.krateo.io/undeploy-blocked: "true"'
TEXT = ("Undeploy NOT fired for node blade-01: spec.undeploy was set",
        "provisionState lookup of the",
        "BaremetalNode returned EMPTY",
        "This marker disappears on its own when the lookup resolves.")


def render(*sets):
    cmd = ["helm", "template", "r", CHART, "--set", "nodeName=blade-01"]
    for s in sets:
        cmd += ["--set", s]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        print("VOID: helm template failed: " + p.stderr.strip(), file=sys.stderr)
        sys.exit(2)
    if "kind: BaremetalNode" not in p.stdout:
        print("VOID: render is empty or lacks the Node; absence would mean nothing", file=sys.stderr)
        sys.exit(2)
    return p.stdout


def main():
    if shutil.which("helm") is None:
        print("VOID: helm not found", file=sys.stderr)
        return 2
    fails = []
    on = render("undeploy=true")
    for frag in (NAME, LABEL) + TEXT:
        if on.count(frag) != 1:
            fails.append("undeploy=true: expected exactly 1 of %r, got %d" % (frag, on.count(frag)))
    if "baremetal.ogen.krateo.io/transition: undeploy" in on:
        fails.append("undeploy=true: a NodeProvision undeploy rendered; marker must drive no transition")
    off = render("undeploy=false")
    for frag in (NAME, LABEL, "Undeploy NOT fired"):
        if frag in off:
            fails.append("undeploy=false: %r present; ordinary silence became noise" % frag)
    det = render("undeploy=true", "detached=true")
    for frag in (NAME, LABEL, "Undeploy NOT fired"):
        if frag in det:
            fails.append("detached: %r present; the detached guard must win" % frag)
    for out in (on, off, det):
        if "Traceback" in out:
            fails.append("Traceback in a render")
    for f in fails:
        print("FAIL: " + f)
    if fails:
        return 1
    print("check-undeploy-blocked-marker: OK (marker on / absent off / absent detached)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
