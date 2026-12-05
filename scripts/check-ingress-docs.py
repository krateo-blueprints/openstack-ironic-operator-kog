#!/usr/bin/env python3
"""docs/USER-GUIDE.md "Cluster ingress" must state what the chart actually enforces (#216).

The guide once told operators to put an external LB or a DNS name in
controlPlane.endpoint, while the chart's cloud-init requires an IPv4 address inside one
of the blade's own subnets (subnet_ifaddr mask-match, then kube-vip claims it). This
screen keeps the two aligned:

  1. the guide keeps TWO tables for two addresses (#216): "Reaching the management
     cluster" lists the four options (external-lb, metallb, kube-vip, nodeport-dns) and
     carries NO HA-endpoint status; "The workload control-plane endpoint" lists the
     value kinds, each with an explicit status (Supported / NOT supported / Only if);
  2. the guide states the IPv4-inside-a-blade-subnet constraint, and that empty is valid;
  3. the chart code the claim rests on is still there (so changing the code forces a
     re-read of the doc rather than silently contradicting it).

VOID (exit 2) means the screen formed no opinion (file or section missing). FAIL is
exit 1. PASS is exit 0.
"""
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUIDE = os.path.join(REPO, "docs", "USER-GUIDE.md")
HELPERS = os.path.join(REPO, "charts", "kubernetes-cluster", "templates", "_helpers.tpl")
OPTIONS = ["external-lb", "metallb", "kube-vip", "nodeport-dns"]
MGMT_HEADING = "### Reaching the management cluster"
EP_HEADING = "### The workload control-plane endpoint"
# first cell of each row of the endpoint table -> what it must mention
EP_ROWS = ["(empty)", "IPv4 inside a blade subnet", "MetalLB-advertised address",
           "Load-balancer address outside", "Hostname / DNS name"]
CONSTRAINT = "IPv4 address inside one of the blades' own subnets"
CODE_ANCHORS = ['subnet_ifaddr "$VIP"', 'test -n "$ADVERTISE_IP"', "ip4_to_int"]
STATUS = re.compile(r"\*\*(NOT supported|Supported|Only if)\b")


class Void(Exception):
    pass


def section(text, heading):
    i = text.find(heading)
    if i < 0:
        raise Void("section %r not found" % heading)
    j = text.find("\n### ", i + 1)
    return text[i:j if j > 0 else len(text)]


def check_guide(text):
    """-> list of failure messages (empty = pass)."""
    fails = []
    mgmt = section(text, MGMT_HEADING)
    ep = section(text, EP_HEADING)
    if CONSTRAINT not in " ".join(ep.split()):  # prose wraps; compare unwrapped
        fails.append("guide does not state the constraint: %r missing from the endpoint section" % CONSTRAINT)
    for opt in OPTIONS:
        rows = [l for l in mgmt.splitlines() if l.startswith("| `%s`" % opt)]
        if not rows:
            fails.append("option %s has no row in the management-cluster table" % opt)
        elif (m := STATUS.search(rows[0])):
            # The condition here is "this row carries an endpoint status". That licenses naming the
            # status and saying where it belongs. It does NOT license a claim about intent or history
            # -- the retired wording asserted the tables had been merged "again", which this check
            # cannot observe at all. A warning that names a CONSEQUENCE gets believed; one that
            # reports its CONDITION gets checked.
            fails.append("option %s row in the management-cluster table carries an HA-endpoint status %r: "
                         "an endpoint status belongs only in the endpoint table, because this row governs "
                         "reaching the MANAGEMENT cluster, which has no HA endpoint of its own"
                         % (opt, m.group(0)))
    for key in EP_ROWS:
        rows = [l for l in ep.splitlines() if l.startswith("| " + key)]
        if not rows:
            fails.append("endpoint value %r has no row in the endpoint table" % key)
        elif not STATUS.search(rows[0]):
            fails.append("endpoint value %r has a row but no HA-endpoint status (Supported / NOT supported / Only if)" % key)
    return fails


def check_code(text):
    return ["chart code anchor %r gone from _helpers.tpl: re-read the guide's claim" % a
            for a in CODE_ANCHORS if a not in text]


def read(p):
    if not os.path.isfile(p):
        raise Void("missing %s" % p)
    return open(p, encoding="utf-8").read()


def selftest():
    good = read(GUIDE)
    ok = True

    def expect(name, fails, want):
        nonlocal ok
        hit = [f for f in fails if want in f] if want else fails
        good_case = (not fails) if want is None else bool(hit)
        print("%s %s: %s" % ("ok  " if good_case else "FAIL", name, fails[:1] or "no failures"))
        ok &= good_case

    expect("control: real guide passes", check_guide(good), None)
    mgmt = section(good, MGMT_HEADING)
    ep = section(good, EP_HEADING)
    for opt in OPTIONS:
        row = [l for l in mgmt.splitlines() if l.startswith("| `%s`" % opt)][0]
        fails = check_guide(good.replace(row + "\n", ""))
        expect("mutant: %s row deleted from management table" % opt, fails, "option %s has no row in the management-cluster table" % opt)
        expect("  control: other options still pass under it", [f for f in fails if opt not in f], None)
        fails = check_guide(good.replace(row, row + " **Supported.**"))
        # assert the WHOLE message, evidence included: the old arm stopped at "carries", so the
        # clause that actually gets read was the one clause no arm pinned.
        expect("mutant: %s row given an endpoint status" % opt, fails,
               "option %s row in the management-cluster table carries an HA-endpoint status '**Supported': "
               "an endpoint status belongs only in the endpoint table" % opt)
        expect("  control: other options still pass under it", [f for f in fails if opt not in f], None)
    for key in EP_ROWS:
        row = [l for l in ep.splitlines() if l.startswith("| " + key)][0]
        fails = check_guide(good.replace(row, STATUS.sub("", row)))
        expect("mutant: endpoint value %r status deleted" % key, fails,
               "endpoint value %r has a row but no HA-endpoint status "
               "(Supported / NOT supported / Only if)" % key)
        expect("  control: other rows still pass under it", [f for f in fails if key not in f], None)
    expect("mutant: constraint sentence removed", check_guide(" ".join(good.split()).replace(CONSTRAINT, "an address")), "does not state the constraint")
    for h in (MGMT_HEADING, EP_HEADING):
        try:
            section(good.replace(h, "### renamed"), h)
            print("FAIL mutant: renamed heading %r did not VOID" % h); ok = False
        except Void as e:
            print("ok   mutant: renamed heading is VOID (%s)" % e)
    expect("code control: real helpers pass", check_code(read(HELPERS)), None)
    expect("code mutant: anchor removed", check_code(read(HELPERS).replace("ip4_to_int", "x")), "ip4_to_int")
    return ok


def main():
    _ALLOWED = {"--self-test", "--selftest"}
    _WANT_SELFTEST = bool(_ALLOWED & set(sys.argv[1:]))
    unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if unknown:
        sys.stderr.write("usage: %s [--self-test|--selftest]\n" % sys.argv[0])
        return 64
    try:
        if _WANT_SELFTEST:
            return 0 if selftest() else 1
        fails = check_guide(read(GUIDE)) + check_code(read(HELPERS))
    except Void as e:
        print("VOID: %s" % e)
        return 2
    for f in fails:
        print("FAIL: " + f)
    if not fails:
        print("ok: ingress docs: %d options in the management table, %d endpoint values with a status" % (len(OPTIONS), len(EP_ROWS)))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
