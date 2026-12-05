#!/usr/bin/env python3
"""docs/USER-GUIDE.md "Cluster ingress" must state what the chart actually enforces (#216).

The guide once told operators to put an external LB or a DNS name in
controlPlane.endpoint, while the chart's cloud-init requires an IPv4 address inside one
of the blade's own subnets (subnet_ifaddr mask-match, then kube-vip claims it). This
screen keeps the two aligned:

  1. each of the four option names has a row in the "HA controlPlane.endpoint" table
     carrying an explicit status (Supported / NOT supported / Only if);
  2. the guide states the IPv4-inside-a-blade-subnet constraint;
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
HEADING = "### HA `controlPlane.endpoint`"
CONSTRAINT = "IPv4 address inside one of the blades' own subnets"
CODE_ANCHORS = ['subnet_ifaddr "$VIP"', 'test -n "$ADVERTISE_IP"', "ip4_to_int"]
STATUS = re.compile(r"\*\*(NOT supported|Supported|Only if)\b")


class Void(Exception):
    pass


def section(text):
    i = text.find(HEADING)
    if i < 0:
        raise Void("section %r not found" % HEADING)
    j = text.find("\n### ", i + 1)
    return text[i:j if j > 0 else len(text)]


def check_guide(text):
    """-> list of failure messages (empty = pass)."""
    fails = []
    sec = section(text)
    if CONSTRAINT not in " ".join(sec.split()):  # prose wraps; compare unwrapped
        fails.append("guide does not state the constraint: %r missing from the HA endpoint section" % CONSTRAINT)
    for opt in OPTIONS:
        rows = [l for l in sec.splitlines() if l.startswith("| `%s`" % opt)]
        if not rows:
            fails.append("option %s has no row in the HA endpoint support table" % opt)
        elif not STATUS.search(rows[0]):
            fails.append("option %s has a row but no HA-endpoint status (Supported / NOT supported / Only if)" % opt)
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
    for opt in OPTIONS:
        sec = section(good)
        rows = [l for l in sec.splitlines() if l.startswith("| `%s`" % opt) and STATUS.search(l)]
        mut = good.replace(rows[0], STATUS.sub("", rows[0]))
        fails = check_guide(mut)
        expect("mutant: %s annotation deleted" % opt, fails, "option %s has a row but no HA-endpoint status" % opt)
        others = [f for f in fails if opt not in f]
        expect("  control: other options still pass under it", others, None)
    expect("mutant: constraint sentence removed", check_guide(" ".join(good.split()).replace(CONSTRAINT, "an address")), "does not state the constraint")
    try:
        section(good.replace(HEADING, "### renamed"))
        print("FAIL mutant: renamed heading did not VOID"); ok = False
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
        print("ok: ingress docs state the HA endpoint constraint for %d options" % len(OPTIONS))
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
