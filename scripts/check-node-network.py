#!/usr/bin/env python3
"""A blade's network settings come from values, not from one lab's network (#282).

THE GAP (kubernetes-cluster up to 0.17.13).
  * The rendered network_data always added 8.8.8.8 as a resolver, so a network that blocks
    public DNS or needs internal names could not change it.
  * The single control plane advertised the source address of its default route and failed
    outright on a network with no default route.
  * The link ids were `enp1s0`, `enp2s0`, ..., which read as interface names. They are not:
    cloud-init names a physical link after the NIC owning its MAC (convert_net_json in
    cloudinit/sources/helpers/openstack.py, read at 25.1), so they are labels, now `port<i>`.

0.17.14: `network.dnsServers` (empty = DHCP's resolvers only) and
`controlPlane.advertiseSubnet` (the CIDR whose address the single control plane advertises;
unset = default route, then the blade's only global IPv4 address, else refuse).

WHAT IS TESTED IS WHAT SHIPS.
  network_data  the REAL networkData helper, rendered with `helm template` through a probe
                (no BaremetalHost renders offline: `lookup` is empty), must carry one
                `port<i>` link per declared port, with its MAC, and exactly the resolvers
                `network.dnsServers` names. The three templates that call it are checked
                to pass the chart root, which the helper reads the value from.
  advertise     the REAL cpUserData is rendered (a probe template includes it into a
                ConfigMap; no chart file is modified), the address block is cut out of the
                rendered cp-init.sh and EXECUTED with a stubbed `ip` against a case table.

SELF-TEST FIRST: mutants of the chart that put back each old behaviour must each FAIL, by
message.

THREE OUTCOMES, DISTINCT EXIT CODES, VOID EVALUATED FIRST
  0  PASS
  1  FAIL  -- a finding
  3  VOID  -- could not measure (helm, bash or PyYAML missing, the block or a probe
             ConfigMap not in the render). NOT a pass.
"""
import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("check-node-network: PyYAML missing -- VOID, NOT a pass", file=sys.stderr)
    sys.exit(3)

PASS, FAIL, VOID = 0, 1, 3
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHART = os.path.join(REPO, "charts", "kubernetes-cluster")
PROBE_NAME = "node-network-probe"
ND_NAME = "node-network-nd"
# No BaremetalHost renders offline (`lookup` is empty under `helm template`; see the
# kubeadmReady comment in lifecycle-cp.yaml), so the networkData helper is rendered
# through a probe with the bootstrap node, exactly as lifecycle-cp.yaml calls it, and
# the three call sites are checked as text (CALL_SITES).
PROBE = """---
apiVersion: v1
kind: ConfigMap
metadata:
  name: %s
data:
  userdata: |
    {{- include "kubernetes-cluster.cpUserData" . | nindent 4 }}
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: %s
data:
  nd: |
    {{- $cps := fromYamlArray (include "kubernetes-cluster.cpNodes" .) }}
    {{- include "kubernetes-cluster.networkData" (dict "node" (index $cps 0) "root" $) | nindent 4 }}
""" % (PROBE_NAME, ND_NAME)
CALL_SITES = {"lifecycle-cp.yaml": "$bootstrap", "lifecycle-cp-replicas.yaml": "$cp", "lifecycle-workers.yaml": "$w"}
MACS = ("52:54:00:00:00:01", "52:54:00:00:00:02")
BASE = ("controlPlane.nodes[0].nodeName=a",
        "controlPlane.nodes[0].ports[0].address=%s" % MACS[0],
        "controlPlane.nodes[0].ports[1].address=%s" % MACS[1],
        "ironicAuth.authUrl=http://192.0.2.1:5000", "ironicAuth.ironicUrl=http://192.0.2.1:6385",
        "ironicAuth.username=u", "ironicAuth.password=p")
# Values given with --set-json are prefixed "json:" (--set cannot express an empty list).
DNS_CASES = (("the default", (), []),
             ("8.8.8.8 kept by hand", ('json:network.dnsServers=["8.8.8.8"]',), ["8.8.8.8"]),
             ("an empty list", ("json:network.dnsServers=[]",), []),
             ("two resolvers", ('json:network.dnsServers=["10.0.0.53","10.0.1.53"]',), ["10.0.0.53", "10.0.1.53"]))
LO = "1: lo    inet 127.0.0.1/8 scope host lo"


def addr(i, iface, cidr):
    return "%d: %s    inet %s brd 0.0.0.0 scope global dynamic %s" % (i, iface, cidr, iface)


ROUTE = "8.8.8.8 via 10.1.0.1 dev eth0 src 10.1.0.5 uid 0"
# (label, advertiseSubnet or None, `ip route get` output, `ip -o -4 addr show` lines,
#  want address or None for a refusal, text the run must print)
ADV_CASES = (
    ("default route", None, ROUTE, [LO, addr(2, "eth0", "10.1.0.5/24")], "10.1.0.5", "single-CP: ADVERTISE_IP=10.1.0.5"),
    ("no default route, one global address", None, "", [LO, addr(2, "eth0", "10.2.0.7/24")], "10.2.0.7",
     "using this blade's only global IPv4 address"),
    ("no default route, two global addresses", None, "",
     [LO, addr(2, "eth0", "10.2.0.7/24"), addr(3, "eth1", "10.3.0.7/24")], None,
     "no default route and 2 global IPv4 addresses; set controlPlane.advertiseSubnet"),
    ("advertiseSubnet beats the default route", "10.9.0.0/16", ROUTE,
     [LO, addr(2, "eth0", "10.1.0.5/24"), addr(3, "eth1", "10.9.3.4/24")], "10.9.3.4",
     "inside controlPlane.advertiseSubnet 10.9.0.0/16"),
    ("advertiseSubnet uses its own mask, not the interface's", "10.9.3.0/28", ROUTE,
     [LO, addr(2, "eth1", "10.9.3.40/24"), addr(3, "eth2", "10.9.3.4/24")], "10.9.3.4",
     "inside controlPlane.advertiseSubnet 10.9.3.0/28"),
    ("advertiseSubnet with no address inside it", "10.9.0.0/16", ROUTE,
     [LO, addr(2, "eth0", "10.1.0.5/24")], None, "no address of this blade is inside it"),
)
IP_STUB = r'''
case "$*" in
  *route*) [ -n "$IP_ROUTE" ] && printf '%s\n' "$IP_ROUTE"; exit 0 ;;
  *"scope global"*) printf '%s\n' "$IP_ADDRS" | grep -v ' scope host '; exit 0 ;;
  *addr*) printf '%s\n' "$IP_ADDRS"; exit 0 ;;
esac
exit 1
'''


class Void(Exception):
    """The screen could not form an opinion. NOT a pass."""


def void(reason):
    raise Void(reason)


def stop(reason):
    raise SystemExit(reason)


def helm_template(sets, chart_dir):
    _ = shutil.which("helm") or void("helm is not on PATH; the chart cannot be rendered")
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "chart")
        shutil.copytree(chart_dir, dst)
        with open(os.path.join(dst, "templates", "zz-node-network-probe.yaml"), "w") as f:
            f.write(PROBE)
        cmd = ["helm", "template", "probe", dst] + [
            a for kv in sets for a in (("--set-json", kv[5:]) if kv.startswith("json:") else ("--set", kv))]
        r = subprocess.run(cmd, capture_output=True, text=True)
    _ = r.returncode == 0 or void("helm template failed: %s" % r.stderr.strip()[:300])
    return [d for d in yaml.safe_load_all(r.stdout) if isinstance(d, dict)]


def network_data(sets=(), chart_dir=CHART):
    """The networkData helper's output for the bootstrap control plane, as a dict."""
    hits = [d for d in helm_template(BASE + tuple(sets), chart_dir)
            if (d.get("metadata") or {}).get("name") == ND_NAME]
    _ = len(hits) == 1 or void("%d networkData probe ConfigMaps in the render, want 1" % len(hits))
    return yaml.safe_load(hits[0]["data"]["nd"]) or {}


def call_sites(chart_dir=CHART):
    """Templates that do not call the networkData helper exactly once with the chart root."""
    out = []
    for name, var in CALL_SITES.items():
        p = os.path.join(chart_dir, "templates", name)
        text = open(p).read() if os.path.exists(p) else void("%s is missing" % p)
        want = 'include "kubernetes-cluster.networkData" (dict "node" %s "root" $)' % var
        n_all = text.count('include "kubernetes-cluster.networkData"')
        out.extend([] if n_all == 1 and text.count(want) == 1 else
                   ["%s calls the networkData helper %d time(s), want exactly one `%s`" % (name, n_all, want)])
    return out


def advertise_block(sets=(), chart_dir=CHART):
    """The rendered single-CP address block of cp-init.sh: the subnet helpers through the test."""
    docs = helm_template(BASE + tuple(sets), chart_dir)
    cm = [d for d in docs if (d.get("metadata") or {}).get("name") == PROBE_NAME]
    _ = cm or void("the probe ConfigMap is not in the render")
    cc = yaml.safe_load(cm[0]["data"]["userdata"]) or {}
    scripts = [w.get("content") or "" for w in cc.get("write_files") or [] if "single-CP: ADVERTISE_IP=" in (w.get("content") or "")]
    _ = len(scripts) == 1 or void("%d scripts carry the single-CP address block, want 1" % len(scripts))
    lines = scripts[0].splitlines()
    start = [i for i, ln in enumerate(lines) if ln.startswith("ip4_to_int() {")]
    end = [i for i, ln in enumerate(lines) if ln.strip() == 'test -n "$ADVERTISE_IP"']
    _ = len(start) == 1 and end and end[-1] > start[0] or void(
        "the address block is not delimited (ip4_to_int at %s, test at %s)" % (start, end))
    return "\n".join(lines[start[0]:end[-1] + 1]) + "\n"


def run_block(block, route, addrs):
    """(rc, output) of the block under bash with a stubbed `ip`."""
    b = shutil.which("bash")
    _ = b or void("bash is not on PATH; the block cannot be executed")
    with tempfile.TemporaryDirectory() as t:
        os.mkdir(os.path.join(t, "bin"))
        with open(os.path.join(t, "bin", "ip"), "w") as f:
            f.write("#!%s\n%s" % (b, IP_STUB))
        os.chmod(os.path.join(t, "bin", "ip"), 0o755)
        env = {"PATH": os.path.join(t, "bin") + ":/usr/bin:/bin", "IP_ROUTE": route, "IP_ADDRS": "\n".join(addrs)}
        r = subprocess.run([b, "-c", "set -euo pipefail\n" + block + 'echo "RESULT=$ADVERTISE_IP"\n'],
                           env=env, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout + r.stderr


def findings(chart_dir=CHART):
    out = call_sites(chart_dir)
    for label, sets, want in DNS_CASES:
        nd = network_data(sets, chart_dir)
        links = [(lk.get("id"), lk.get("ethernet_mac_address")) for lk in nd.get("links") or []]
        nets = [(n.get("id"), n.get("link"), n.get("type")) for n in nd.get("networks") or []]
        dns = [s.get("address") for s in nd.get("services") or [] if s.get("type") == "dns"]
        out.extend(["with %s, link ids/MACs are %s, want %s" % (label, links, [("port0", MACS[0]), ("port1", MACS[1])])]
                   if links != [("port0", MACS[0]), ("port1", MACS[1])] else [])
        out.extend(["with %s, networks are %s, want one ipv4_dhcp per link" % (label, nets)]
                   if nets != [("port0", "port0", "ipv4_dhcp"), ("port1", "port1", "ipv4_dhcp")] else [])
        out.extend(["with %s for network.dnsServers, the blade gets resolvers %s, want %s" % (label, dns, want)]
                   if dns != want else [])
        out.extend(["with %s for network.dnsServers, network_data carries an empty `services` key" % label]
                   if "services" in nd and not nd["services"] else [])
    blocks = {}
    for label, subnet, route, addrs, want, says in ADV_CASES:
        key = subnet or ""
        blocks[key] = blocks.get(key) or advertise_block(
            ("controlPlane.advertiseSubnet=%s" % subnet,) if subnet else (), chart_dir)
        rc, said = run_block(blocks[key], route, addrs)
        got = ([ln[len("RESULT="):] for ln in said.splitlines() if ln.startswith("RESULT=")] or [None])[-1]
        ok = (rc == 0 and got == want) if want else rc != 0
        out.extend([] if ok and says in said else
                   ["%s: rc=%d address=%r, want %s and %r in the output: %s"
                    % (label, rc, got, want or "a refusal", says, said.strip()[-300:])])
    return out


def verdict(fn, out=sys.stdout):
    try:
        f = fn()
    except Void as e:                                   # VOID FIRST
        print("VOID (exit %d): %s -- this is NOT a pass." % (VOID, e), file=out)
        return VOID
    _ = [print("FAIL: " + x, file=out) for x in f]
    _ = f or print("PASS: resolvers, link labels and the advertised address all come from values", file=out)
    return FAIL if f else PASS


def selftest():
    """Counted expressions, not `if`s: the nightly sweep mutates every `if`, and a harness `if`
    is a survivor no arm can kill (a mutant that hides failures passes on a clean run)."""
    import types
    bad = []
    tpl = os.path.join("templates", "_helpers.tpl")

    def check(label, ok, detail=""):
        print("  %-66s %s" % (label, "ok" if ok else "FAILED\n" + detail))
        bad.extend([] if ok else [label])

    def arm(label, muts=(), want=FAIL, msg=None):
        with tempfile.TemporaryDirectory() as td:
            dst = os.path.join(td, "chart")
            shutil.copytree(CHART, dst)
            for rel, old, new in muts:
                p = os.path.join(dst, rel)
                text = open(p).read()
                _ = text.count(old) >= 1 or stop("self-test: mutant %r applies to nothing (%r)" % (label, old))
                with open(p, "w") as f:
                    f.write(text.replace(old, new))
            buf = io.StringIO()
            rc = verdict(lambda: findings(dst), out=buf)
        check(label, rc == want and (msg is None or msg in buf.getvalue()), "rc=%d\n%s" % (rc, buf.getvalue()))

    def voids(label, fn, want):
        try:
            fn()
            check(label, False, "no Void raised")
        except Void as e:
            check(label, want in str(e), "reason %r" % (str(e),))

    arm("the shipped chart passes", want=PASS)
    arm("the link ids look like interface names again",
        [(tpl, 'printf "port%d" $i', 'printf "enp%ds0" (add $i 1)')], msg="link ids/MACs are")
    arm("a call site drops the chart root",
        [(os.path.join("templates", "lifecycle-workers.yaml"), '(dict "node" $w "root" $)', '(dict "node" $w)')],
        msg="lifecycle-workers.yaml calls the networkData helper 1 time(s)")
    arm("8.8.8.8 is hard-coded again",
        [(tpl, "{{- with $dns }}", '{{- with list "8.8.8.8" }}')], msg="with an empty list for network.dnsServers")
    arm("the default puts 8.8.8.8 back",
        [(tpl, "ternary $net.dnsServers (list)", 'ternary $net.dnsServers (list "8.8.8.8")'),
         ("values.yaml", "dnsServers: []", 'dnsServers: ["8.8.8.8"]')],
        msg="with the default for network.dnsServers")
    arm("an empty list renders an empty services key",
        [(tpl, "{{- with $dns }}\nservices:", "services:\n{{- with $dns }}")], msg="carries an empty `services` key")
    arm("no route-free fallback",
        [(tpl, 'if [ "${#GLOBAL4[@]}" -eq 1 ]; then', "if false; then")],
        msg="no default route, one global address")
    arm("several addresses are not refused",
        [(tpl, 'if [ "${#GLOBAL4[@]}" -eq 1 ]; then', 'if [ "${#GLOBAL4[@]}" -ge 1 ]; then')],
        msg="no default route, two global addresses")
    arm("advertiseSubnet is ignored",
        [(tpl, "{{- if $advSubnet }}", "{{- if false }}")], msg="advertiseSubnet beats the default route")
    arm("advertiseSubnet uses the interface's mask",
        [(tpl, "if (( (aint & mask) == (nint & mask) )); then",
          "if (( (aint & ((0xFFFFFFFF << (32 - plen)) & 0xFFFFFFFF)) == (nint & ((0xFFFFFFFF << (32 - plen)) & 0xFFFFFFFF)) )); then")],
        msg="uses its own mask")
    arm("advertiseSubnet falls back to the default route",
        [(tpl, '''      test -n "$ADVERTISE_IP" || {
        echo "controlPlane.advertiseSubnet''', '''      test -n "$ADVERTISE_IP" || ADVERTISE_IP=$(ip route get 8.8.8.8 | awk '{print $7}') || {
        echo "controlPlane.advertiseSubnet''')],
        msg="advertiseSubnet with no address inside it")

    _which, _run = shutil.which, subprocess.run
    shutil.which = lambda name, *a, **k: None
    try:
        voids("no helm on PATH is VOID", network_data, "helm is not on PATH")
        voids("no bash on PATH is VOID", lambda: run_block("", "", []), "bash is not on PATH")
    finally:
        shutil.which = _which
    subprocess.run = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr="")
    try:
        voids("a render with no networkData probe is VOID", network_data, "0 networkData probe ConfigMaps")
        voids("a render with no probe ConfigMap is VOID", advertise_block, "the probe ConfigMap is not in the render")
    finally:
        subprocess.run = _run
    with tempfile.TemporaryDirectory() as td:
        broken = os.path.join(td, "fails")
        shutil.copytree(CHART, broken)
        with open(os.path.join(broken, "templates", "zz-planted-fail.yaml"), "w") as f:
            f.write('{{ fail "planted render failure" }}\n')
        voids("a chart that fails to render is VOID naming helm", lambda: network_data((), broken),
              "helm template failed")
        moved = os.path.join(td, "moved")
        shutil.copytree(CHART, moved)
        hp = os.path.join(moved, "templates", "_helpers.tpl")
        text = open(hp).read()
        with open(hp, "w") as f:
            f.write(text.replace('echo "single-CP: ADVERTISE_IP=$ADVERTISE_IP"', 'echo "one-CP: ADVERTISE_IP=$ADVERTISE_IP"'))
        voids("a cp-init.sh without the address block is VOID", lambda: advertise_block((), moved),
              "0 scripts carry the single-CP address block")
    print("check-node-network self-test: %d arm(s) failed" % len(bad))
    return FAIL if bad else PASS


def main(a):
    return selftest() if a.self_test else verdict(lambda: findings(a.chart))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--self-test", "--selftest", dest="self_test", action="store_true",
                    help="prove the screen can fail, then exit")
    ap.add_argument("--chart", default=CHART, help=argparse.SUPPRESS)
    sys.exit(main(ap.parse_args()))
