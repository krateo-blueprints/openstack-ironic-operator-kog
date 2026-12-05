#!/usr/bin/env python3
"""The worker's node-ip derivation must respect the subnet mask the blade actually has.

THE DEFECT (issue #128, part 2). Through kubernetes-cluster 0.16.1 the worker join took
the VIP's first three octets as a STRING PREFIX and matched interface addresses that
started with it -- a hard /24 assumption. On a /22 or /16 a worker in the same subnet
with a different third octet matched nothing and fell back to kubelet autodetect, the
exact failure the block exists to prevent. The inverse also held: an address sharing the
first three octets but sitting in a different /26 WAS selected.

WHY THIS SCREEN DOES NOT COPY THE ALGORITHM. The shell runs on a blade, from cloud-init,
and cannot source a repo file; a hand-copied duplicate in a test would drift from the
template and keep passing. So this renders the REAL `kubernetes-cluster.workerUserData`
helper with `helm template`, pulls /etc/kubernetes/join.sh out of the rendered cloud-config,
cuts the node-ip block out of it, and EXECUTES that against a case table with a stubbed
`ip`. What is tested is what ships.

HOW THE REAL HELPER IS RENDERED. The worker BaremetalHosts are lookup-gated, so
`helm template` (offline) emits none of them. The screen therefore copies the chart to a
temp dir and adds ONE probe template that includes the unchanged helper into a ConfigMap.
No chart file is modified; the helper text is the one in templates/_helpers.tpl.

ONE TEXTUAL SUBSTITUTION in the executed block: the kubelet defaults path
/etc/default/kubelet is redirected into a temp file (count asserted == 1), because the
block writes it and a test must not touch the host. Nothing else is altered.

SELF-TEST FIRST (a check that cannot fail reports success): it runs the case table
against the shipped block, then against the same block with the OLD /24 string-prefix
derivation spliced back in, and requires that mutant to FAIL exactly the cases that
motivated the fix while still passing the /24 ones.

V0.17.3 -- THE OTHER THREE SITES (issue #128, the part the worker fix did not reach). The
bootstrap CP's cp-init.sh (HA ADVERTISE_IP/VIP_IFACE, and the VIP probe), the replica
join.sh (VIP_IFACE and the etcd-learner ADVERTISE_IP) all took the VIP's first three
octets as a string, and the probe scanned `seq 250 -1 200` of that /24. They now call
`subnet_ifaddr` / `vip_candidates` from the shared `ipv4SubnetHelpers` template, rendered
into each script. This screen renders cp-init.sh in BOTH shapes (endpoint declared -> HA
path; two nodes and no endpoint -> probe path) and the replica join.sh, cuts the helper
functions out of each RENDERED script, executes them against a case table, and asserts
each site still CALLS them and no longer carries the awk-prefix idiom. The /24 cases are
the control: they must answer exactly as the old code did (`.250` down to `.200`).

V0.17.4 -- THE TYPED ENDPOINT (issue #128, part 1). An operator-typed controlPlane.endpoint used
to get neither the in-subnet check nor the duplicate-address check (the derivation path
performs both, but only when NO endpoint is declared). cp-init.sh now defines and calls
`validate_typed_endpoint`. This screen renders cp-init.sh WITH a typed endpoint, cuts that
function out of the render, and executes it with a stubbed `ip` and a stubbed `arping`
(recording its argv) against a case table: free (pass), occupied (FAIL), outside every subnet
(FAIL, arping never reached), arping unable to run (FAIL, not read as "free"), and a HOSTNAME
(must FAIL with the hostname reason, arping never reached). It also asserts the call precedes the kube-vip
manifest write, and that the no-endpoint render still has the derivation and no validator.
Mutants that must fail, by name, are in selftest(): in-subnet inverted, occupied falling back
to probing, and the hostname discriminator removed.

EXIT CODES: 0 pass, 1 finding, 2 VOID (cannot measure: helm or bash missing, the block
not found in the render), 3 PyYAML missing. VOID is never a pass.
"""
import ipaddress
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("check-worker-node-ip: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHART = os.path.join(REPO, "charts", "kubernetes-cluster")
PROBE_NAME = "worker-node-ip-probe"
HELPERS = ("workerUserData", "cpUserData", "cpReplicaUserData")
PROBE = """{{- range $h := list "workerUserData" "cpUserData" "cpReplicaUserData" }}
---
apiVersion: v1
kind: ConfigMap
metadata:
  name: %s-{{ $h | lower }}
data:
  userdata: |
    {{- include (printf "kubernetes-cluster.%%s" $h) $ | nindent 4 }}
{{- end }}
""" % PROBE_NAME
KUBELET_PATH = "/etc/default/kubelet"

# The shipped derivation up to through 0.16.1, spliced in as the negative control.
OLD_DERIVATION = (
    'NODE_IP_PREFIX=$(echo "$VIP" | awk -F: \'{print $1}\' | awk -F. \'{print $1"."$2"."$3"."}\')\n'
    'NODE_IP=$(ip -o -4 addr show | awk -v p="$NODE_IP_PREFIX" '
    '\'$4 ~ "^"p {sub("/.*","",$4); print $4; exit}\')'
)


class Void(Exception):
    """The screen could not form an opinion. NOT a pass."""


def ipline(idx, ifname, cidr):
    """One line of `ip -o -4 addr show`; field 4 is addr/prefixlen."""
    return "%d: %-6s inet %s brd 0.0.0.0 scope global %s\\       valid_lft forever preferred_lft forever" % (
        idx, ifname, cidr, ifname)


LO = ipline(1, "lo", "127.0.0.1/8")

# (name, VIP, [interface cidrs in `ip` order], expected address or None)
# Expectations are written by hand from the network arithmetic, not computed by the
# algorithm under test.
CASES = [
    ("/24 lab (today): data NIC beside an OOB NIC",
     "10.20.30.100", ["192.168.1.5/24", "10.20.30.7/24"], "10.20.30.7"),
    ("/22: third octet differs (29 vs 30), same subnet -> MUST select",
     "10.20.30.100", ["192.168.1.5/24", "10.20.29.7/22"], "10.20.29.7"),
    ("/22: top of the block (10.20.31.250 shares 10.20.28.0/22)",
     "10.20.30.100", ["10.20.31.250/22"], "10.20.31.250"),
    ("/22: just outside (10.20.32.7 is the NEXT /22) -> must NOT select",
     "10.20.30.100", ["10.20.32.7/22"], None),
    ("/16: third octet differs widely -> MUST select",
     "10.20.30.100", ["192.168.1.5/24", "10.20.200.9/16"], "10.20.200.9"),
    ("/16: different second octet -> must NOT select",
     "10.20.30.100", ["10.21.30.9/16"], None),
    ("different /24 entirely -> must NOT select",
     "10.20.30.100", ["10.20.40.7/24"], None),
    ("same first three octets, different /26 (old code selected it) -> must NOT select",
     "10.20.30.100", ["10.20.30.200/26"], None),
    ("same /26 as the VIP (.64-.127) -> MUST select",
     "10.20.30.100", ["10.20.30.70/26"], "10.20.30.70"),
    ("/32 on another address is not the VIP's subnet",
     "10.20.30.100", ["10.20.30.101/32"], None),
    ("order: decoy first, correct second",
     "10.20.30.100", ["172.16.5.5/12", "10.20.31.9/22", "192.168.0.2/24"], "10.20.31.9"),
    ("order: correct first, decoy second",
     "10.20.30.100", ["10.20.31.9/22", "172.16.5.5/12", "192.168.0.2/24"], "10.20.31.9"),
    ("order: correct last of four",
     "10.20.30.100", ["192.168.0.2/24", "172.16.5.5/12", "10.99.0.1/16", "10.20.28.1/22"], "10.20.28.1"),
    ("two NICs in the VIP's subnet -> the first wins (unchanged behaviour)",
     "10.20.30.100", ["10.20.30.7/24", "10.20.30.8/24"], "10.20.30.7"),
    ("VIP given with a port",
     "10.20.30.100:6443", ["10.20.29.7/22"], "10.20.29.7"),
    ("no match: warning, node-ip left to kubelet",
     "10.20.30.100", ["192.168.1.5/24", "172.16.5.5/16"], None),
    ("no interfaces at all: warning, node-ip left to kubelet",
     "10.20.30.100", [], None),
    ("unparseable prefix length is skipped, not matched",
     "10.20.30.100", ["10.20.30.7/xx", "10.20.29.7/22"], "10.20.29.7"),
    ("unparseable VIP: no selection, warning",
     "not-an-ip", ["10.20.30.7/24"], None),
    ("leading-zero octets are decimal, not octal",
     "010.020.030.100", ["10.20.30.7/24"], "10.20.30.7"),
]


def render_script(helper, path, sets=(), chart_dir=CHART):
    """The rendered script at `path` of the REAL `helper` userData builder, as text."""
    if shutil.which("helm") is None:
        raise Void("helm is not on PATH; the chart cannot be rendered")
    if shutil.which("bash") is None:
        raise Void("bash is not on PATH; the block cannot be executed")
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "chart")
        shutil.copytree(chart_dir, dst)
        with open(os.path.join(dst, "templates", "zz-worker-node-ip-probe.yaml"), "w") as f:
            f.write(PROBE)
        cmd = ["helm", "template", "probe", dst]
        for kv in sets:
            cmd += ["--set", kv]
        r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise Void("helm template failed: %s" % r.stderr.strip()[:300])
    want = "%s-%s" % (PROBE_NAME, helper.lower())
    for d in yaml.safe_load_all(r.stdout):
        if isinstance(d, dict) and d.get("kind") == "ConfigMap" \
                and (d.get("metadata") or {}).get("name") == want:
            cc = yaml.safe_load(d["data"]["userdata"])
            for wf in cc.get("write_files") or []:
                if wf.get("path") == path:
                    return wf["content"]
            raise Void("rendered %s cloud-config has no %s" % (helper, path))
    raise Void("the probe ConfigMap %s is not in the render" % want)


def render(chart_dir=CHART):
    """The rendered join.sh of the REAL workerUserData helper, as text."""
    return render_script("workerUserData", "/etc/kubernetes/join.sh", chart_dir=chart_dir)


def extract_block(joinsh):
    """The node-ip block: from `ip4_to_int() {` to the `fi` closing the NODE_IP branch."""
    start = re.search(r"^ip4_to_int\(\) \{$", joinsh, re.M)
    if not start:
        raise Void("`ip4_to_int() {` not found in the rendered join.sh")
    use = re.search(r"^NODE_IP=\$\(derive_node_ip ", joinsh[start.start():], re.M)
    if not use:
        raise Void("the `NODE_IP=$(derive_node_ip ...)` call is not in the rendered join.sh")
    tail = joinsh[start.start() + use.start():]
    end = re.search(r"^fi$", tail, re.M)
    if not end:
        raise Void("the `fi` closing the node-ip branch is not in the rendered join.sh")
    block = joinsh[start.start(): start.start() + use.start() + end.end()]
    if block.count(KUBELET_PATH) != 1:
        raise Void("expected exactly one %s in the block, found %d"
                   % (KUBELET_PATH, block.count(KUBELET_PATH)))
    return block


def run_case(block, vip, cidrs):
    """-> (selected address or None, warning printed?). Executes the block under bash."""
    lines = [LO] + [ipline(i + 2, "eth%d" % i, c) for i, c in enumerate(cidrs)]
    with tempfile.TemporaryDirectory() as td:
        kubelet = os.path.join(td, "kubelet")
        script = os.path.join(td, "run.sh")
        fixture = os.path.join(td, "ip.out")
        with open(fixture, "w") as f:
            f.write("\n".join(lines) + "\n")
        body = block.replace(KUBELET_PATH, kubelet)
        with open(script, "w") as f:
            # The stub refuses any invocation other than the one the block should make,
            # so a changed command line is a finding rather than a silently-served fixture.
            f.write('ip() { [ "$*" = "-o -4 addr show" ] || { echo "unexpected ip args: $*" >&2; exit 99; }\n'
                    '  cat "%s"; }\nVIP=%s\n%s\n' % (fixture, shell_quote(vip), body))
        r = subprocess.run(["bash", script], capture_output=True, text=True)
        if r.returncode != 0:
            raise AssertionError("block exited %d: %s" % (r.returncode, r.stderr.strip()[:200]))
        chosen = None
        if os.path.exists(kubelet):
            m = re.fullmatch(r"KUBELET_EXTRA_ARGS=--node-ip=(\S+)\n", open(kubelet).read())
            if not m:
                raise AssertionError("unexpected kubelet defaults content")
            chosen = m.group(1)
        warned = "WARNING: no address in the same subnet" in r.stderr
        return chosen, warned


def shell_quote(s):
    return "'" + s.replace("'", "'\"'\"'") + "'"


def evaluate(block):
    """Run the case table -> list of (name, ok, detail)."""
    out = []
    for name, vip, cidrs, want in CASES:
        try:
            got, warned = run_case(block, vip, cidrs)
        except AssertionError as e:
            out.append((name, False, str(e)))
            continue
        ok = got == want and warned == (want is None)
        out.append((name, ok, "want %s got %s warned=%s" % (want, got, warned)))
    return out


def oracle_sweep(block, n=120):
    """Random single-interface cases judged by Python's ipaddress module."""
    rnd = random.Random(128)
    res = []
    for i in range(n):
        plen = rnd.randint(9, 30)
        # 10/8 only: a random 127.x VIP legitimately matches the stub's loopback line.
        vip = ipaddress.IPv4Address(0x0A000000 | rnd.getrandbits(24))
        net = ipaddress.IPv4Network("%s/%d" % (vip, plen), strict=False)
        if rnd.random() < 0.5:
            addr = ipaddress.IPv4Address(int(net.network_address) + rnd.randrange(net.num_addresses))
        else:
            addr = ipaddress.IPv4Address(int(vip) ^ (1 << rnd.randint(0, 31)))
        want = str(addr) if addr in net else None
        try:
            got, warned = run_case(block, str(vip), ["%s/%d" % (addr, plen)])
            ok = got == want and warned == (want is None)
            detail = "vip=%s iface=%s/%d want=%s got=%s" % (vip, addr, plen, want, got)
        except AssertionError as e:
            ok, detail = False, str(e)
        res.append(("oracle #%d" % i, ok, detail))
    return res


def mutate_to_old(block):
    """The shipped block with the 0.16.1 /24 string-prefix derivation spliced back in."""
    call = 'NODE_IP=$(derive_node_ip "$VIP" || true)'
    if block.count(call) != 1:
        raise Void("cannot build the negative control: call line count != 1")
    return block.replace(call, OLD_DERIVATION)


# ---- v0.17.3: the shared helpers (cp-init.sh, replica join.sh) ---------------------------

HA_SETS = ("controlPlane.endpoint=10.20.30.100:6443",
           "controlPlane.nodes[0].nodeName=a", "controlPlane.nodes[1].nodeName=b")
PROBE_SETS = ("controlPlane.nodes[0].nodeName=a", "controlPlane.nodes[1].nodeName=b")
# The awk-prefix idiom the old code used at every site; it must be gone from every script.
OLD_IDIOM = re.compile(r'print \$1"\."\$2"\."\$3')


def extract_helpers(script):
    """From `ip4_to_int() {` through the closing brace of `vip_candidates`."""
    a = re.search(r"^ip4_to_int\(\) \{$", script, re.M)
    b = re.search(r"^vip_candidates\(\) \{$", script, re.M)
    if not a or not b or b.start() < a.start():
        raise Void("the shared subnet helpers are not in the rendered script")
    end = re.search(r"^\}$", script[b.start():], re.M)
    if not end:
        raise Void("vip_candidates() is not closed in the rendered script")
    return script[a.start(): b.start() + end.end()]


def run_fn(helpers, call, cidrs):
    """-> (stdout lines, exit status) of `call` run after the helpers, with `ip` stubbed."""
    # an entry may be (ifname, cidr) to put several addresses on ONE interface
    lines = [LO] + [ipline(i + 2, *(c if isinstance(c, tuple) else ("eth%d" % i, c)))
                    for i, c in enumerate(cidrs)]
    with tempfile.TemporaryDirectory() as td:
        fixture = os.path.join(td, "ip.out")
        script = os.path.join(td, "run.sh")
        with open(fixture, "w") as f:
            f.write("\n".join(lines) + "\n")
        with open(script, "w") as f:
            # Same discipline as the worker harness: and the SAME shell options the real
            # scripts run under (cp-init.sh is set -euo pipefail).
            f.write('set -euo pipefail\n'
                    'ip() { [ "$*" = "-o -4 addr show" ] || { echo "unexpected ip args: $*" >&2; exit 99; }\n'
                    '  cat "%s"; }\n%s\n%s\n' % (fixture, helpers, call))
        r = subprocess.run(["bash", script], capture_output=True, text=True)
    if r.returncode == 99:
        raise AssertionError("unexpected ip invocation: %s" % r.stderr.strip()[:200])
    return r.stdout.split("\n")[:-1], r.returncode


# (name, VIP, [interface cidrs], expected "IFACE ADDR PLEN" or None)
IFADDR_CASES = [
    ("/24 control: data NIC beside an OOB NIC",
     "10.20.30.100", ["192.168.1.5/24", "10.20.30.7/24"], "eth1 10.20.30.7 24"),
    ("/22: third octet differs, same subnet -> MUST select (iface name too)",
     "10.20.30.100", ["192.168.1.5/24", "10.20.29.7/22"], "eth1 10.20.29.7 22"),
    ("/16: third octet differs widely -> MUST select",
     "10.20.30.100", ["192.168.1.5/24", "10.20.200.9/16"], "eth1 10.20.200.9 16"),
    ("/22: the NEXT /22 -> must NOT select",
     "10.20.30.100", ["10.20.32.7/22"], None),
    ("same first three octets, different /26 (old code selected it) -> must NOT select",
     "10.20.30.100", ["10.20.30.200/26"], None),
    ("VIP given with a port",
     "10.20.30.100:6443", ["10.20.29.7/22"], "eth0 10.20.29.7 22"),
    ("unparseable VIP -> no selection",
     "not-an-ip", ["10.20.30.7/24"], None),
    ("no interfaces -> no selection",
     "10.20.30.100", [], None),
    # DECISION (not an accident of kernel output order): when two addresses on one interface
    # both contain the VIP, the FIRST in `ip -o -4 addr show` order wins -- the same rule the
    # worker's derive_node_ip and the pre-0.17 code used. Most-specific-mask was the other
    # defensible choice; it would change the worker's known-good site, so it is not taken here.
    ("one iface, two masks both containing the VIP, /22 listed first -> the /22 address wins",
     "10.20.30.250", [("dummy0", "10.20.29.7/22"), ("dummy0", "10.20.30.9/24")], "dummy0 10.20.29.7 22"),
    ("one iface, two masks both containing the VIP, /24 listed first -> the /24 address wins",
     "10.20.30.250", [("dummy0", "10.20.30.9/24"), ("dummy0", "10.20.29.7/22")], "dummy0 10.20.30.9 24"),
]

# (name, ADDR, PLEN, expected first, expected last, expected count)
CAND_CASES = [
    ("/24 control: .250 down to .200, exactly what `seq 250 -1 200` produced",
     "10.20.30.7", "24", "10.20.30.250", "10.20.30.200", 51),
    ("/22: top of the /22, NOT the top of the host's own /24",
     "10.20.29.7", "22", "10.20.31.250", "10.20.31.200", 51),
    ("/16: top of the /16",
     "10.20.200.9", "16", "10.20.255.250", "10.20.255.200", 51),
    ("/26 (.0-.63): window clamped by the subnet, not by the octet",
     "10.20.30.7", "26", "10.20.30.58", "10.20.30.8", 51),
    ("/29: tiny subnet, window clamps to net+1",
     "10.20.30.1", "29", "10.20.30.2", "10.20.30.1", 2),
    ("/30: only .1/.2 are hosts, bcast-5 is below the network",
     "10.20.30.1", "30", "10.20.30.2", "10.20.30.1", 2),
]
CAND_REFUSED = [("/32 has no room", "10.20.30.7", "32"), ("/0 is nonsense", "10.20.30.7", "0"),
                ("non-numeric plen", "10.20.30.7", "xx"), ("empty plen (no interface matched)", "10.20.30.7", ""),
                ("unparseable address", "nope", "24")]


def evaluate_helpers(helpers):
    out = []
    for name, vip, cidrs, want in IFADDR_CASES:
        try:
            got, rc = run_fn(helpers, 'subnet_ifaddr %s' % shell_quote(vip), cidrs)
        except AssertionError as e:
            out.append((name, False, str(e)))
            continue
        ok = (got == [want] and rc == 0) if want else (got == [] and rc == 1)
        out.append(("subnet_ifaddr " + name, ok, "want %s got %s rc=%d" % (want, got, rc)))
    for name, addr, plen, first, last, count in CAND_CASES:
        try:
            got, rc = run_fn(helpers, "vip_candidates %s %s" % (addr, plen), [])
        except AssertionError as e:
            out.append((name, False, str(e)))
            continue
        ok = rc == 0 and len(got) == count and got[0] == first and got[-1] == last
        out.append(("vip_candidates " + name, ok,
                    "want %s..%s x%d got %s..%s x%d rc=%d" % (
                        first, last, count, got[:1], got[-1:], len(got), rc)))
    for name, addr, plen in CAND_REFUSED:
        try:
            got, rc = run_fn(helpers, "vip_candidates %s '%s'" % (shell_quote(addr), plen), [])
        except AssertionError as e:
            out.append((name, False, str(e)))
            continue
        out.append(("vip_candidates refuses: " + name, rc == 1 and got == [], "got %s rc=%d" % (got, rc)))
    # Every candidate must lie inside the subnet it was derived for (oracle, not the algorithm).
    for addr, plen in [("10.20.29.7", 22), ("10.20.200.9", 16), ("172.16.5.9", 20), ("10.20.30.7", 24)]:
        got, rc = run_fn(helpers, "vip_candidates %s %d" % (addr, plen), [])
        net = ipaddress.IPv4Network("%s/%d" % (addr, plen), strict=False)
        ok = rc == 0 and got and all(ipaddress.IPv4Address(g) in net
                                     and ipaddress.IPv4Address(g) not in (net.network_address, net.broadcast_address)
                                     for g in got)
        out.append(("vip_candidates oracle: all inside %s, none network/broadcast" % net, bool(ok), "%d addrs" % len(got)))
    return out


def site_wiring(sites):
    """Each rendered script must CALL the helpers and must not carry the old idiom."""
    out = []
    for label, script, must in sites:
        out.append((label + ": old awk-prefix idiom is gone", not OLD_IDIOM.search(script), ""))
        out.append((label + ": no `seq 250 -1 200` /24 window", "seq 250 -1 200" not in script, ""))
        for needle in must:
            out.append((label + ": calls `%s`" % needle, needle in script, ""))
    return out


def fn_text(script, name):
    m = re.search(r"^%s\(\) \{$.*?^\}$" % re.escape(name), script, re.M | re.S)
    if not m:
        raise Void("%s() not found in a rendered script" % name)
    return " ".join(m.group(0).split())  # whitespace-normalised: indentation differs by template nesting


def copies_agree(worker_join, shared_scripts):
    """The worker keeps its own ip4_to_int (v0.17.0, deliberately not unified in 0.17.3).
    It must stay logically identical (whitespace-normalised) to the shared copy, or drift is silent."""
    ref = fn_text(worker_join, "ip4_to_int")
    return [("ip4_to_int in %s is identical (whitespace-normalised) to the worker's" % label, fn_text(sc, "ip4_to_int") == ref, "")
            for label, sc in shared_scripts]


def render_sites():
    ha = render_script("cpUserData", "/etc/kubernetes/cp-init.sh", HA_SETS)
    probe = render_script("cpUserData", "/etc/kubernetes/cp-init.sh", PROBE_SETS)
    # the VIP_IFACE site is `with controlPlaneVip`-gated: it renders only with an endpoint declared
    rep = render_script("cpReplicaUserData", "/etc/kubernetes/join.sh", HA_SETS)
    if "HA: VIP=" not in ha:
        raise Void("the HA-shaped render has no HA path in cp-init.sh")
    if "DERIVED_VIP" not in probe:
        raise Void("the probe-shaped render has no VIP probe in cp-init.sh")
    return [
        ("cp-init.sh HA path", ha, ['subnet_ifaddr "$VIP"']),
        ("cp-init.sh VIP probe", probe, ['subnet_ifaddr "$ADVERTISE_IP"', 'vip_candidates "$ADVERTISE_IP"']),
        ("replica join.sh", rep, ['read -r VIP_IFACE _ < <(subnet_ifaddr "$VIP")',
                                  'read -r _ ADVERTISE_IP _ < <(subnet_ifaddr "$VIP")']),
    ]


# ---- v0.17.4: the typed controlPlane.endpoint validator -------------------------------------

VAL_FN = "validate_typed_endpoint"


def extract_validator(script):
    m = re.search(r"^%s\(\) \{$.*?^\}$" % VAL_FN, script, re.M | re.S)
    if not m:
        raise Void("%s() is not in the rendered cp-init.sh" % VAL_FN)
    return m.group(0)


def run_validate(helpers, fn, endpoint, cidrs, arping_rc):
    """-> (stdout, exit status, arping argv lines). `ip` and `arping` are stubs; the function
    is called BARE under `set -euo pipefail`, as cp-init.sh calls it."""
    lines = [LO] + [ipline(i + 2, *(c if isinstance(c, tuple) else ("eth%d" % i, c)))
                    for i, c in enumerate(cidrs)]
    with tempfile.TemporaryDirectory() as td:
        fixture = os.path.join(td, "ip.out")
        calls = os.path.join(td, "arping.calls")
        script = os.path.join(td, "run.sh")
        open(fixture, "w").write("\n".join(lines) + "\n")
        open(calls, "w").close()
        with open(script, "w") as f:
            f.write('set -euo pipefail\n'
                    'ip() { [ "$*" = "-o -4 addr show" ] || { echo "unexpected ip args: $*" >&2; exit 99; }\n'
                    '  cat "%s"; }\n'
                    'arping() { echo "$*" >> "%s"; return %d; }\n%s\n%s\n%s %s\n'
                    % (fixture, calls, arping_rc, helpers, fn, VAL_FN, shell_quote(endpoint)))
        r = subprocess.run(["bash", script], capture_output=True, text=True)
        argv = [l for l in open(calls).read().split("\n") if l]
    if r.returncode == 99:
        raise AssertionError("unexpected ip invocation: %s" % r.stderr.strip()[:200])
    return r.stdout, r.returncode, argv


# (name, endpoint, [cidrs], arping rc, expected exit, [substrings stdout must contain],
#  [substrings stdout must NOT contain], expected arping argv lines)
VAL_CASES = [
    ("typed IP, in-subnet, free -> passes, arping -D on the matching iface",
     "10.20.30.100", ["192.168.1.5/24", "10.20.30.7/24"], 0, 0,
     ["10.20.30.100 passed the in-subnet check: eth1", "passed the duplicate-address check on eth1"],
     ["FAILED", "SKIPPED"], ["-D -q -c 2 -w 3 -I eth1 10.20.30.100"]),
    ("typed IP in a /22 sibling (third octet differs), free -> passes (mask-aware)",
     "10.20.30.100", ["10.20.29.7/22"], 0, 0,
     ["passed the in-subnet check: eth0"], ["FAILED"], ["-D -q -c 2 -w 3 -I eth0 10.20.30.100"]),
    ("typed IP, in-subnet, OCCUPIED -> FAILS, names the address and the interfaces",
     "10.20.30.100", ["192.168.1.5/24", "10.20.30.7/24"], 1, 1,
     ["10.20.30.100 FAILED the duplicate-address check", "already answers for it", "eth0=192.168.1.5/24", "eth1=10.20.30.7/24"],
     ["SKIPPED", "passed the duplicate-address check"], ["-D -q -c 2 -w 3 -I eth1 10.20.30.100"]),
    ("typed IP on no interface's subnet -> FAILS the in-subnet check, arping NEVER reached",
     "10.20.99.100", ["192.168.1.5/24", "10.20.30.7/24"], 0, 1,
     ["10.20.99.100 FAILED the in-subnet check", "inside no subnet", "eth0=192.168.1.5/24", "eth1=10.20.30.7/24"],
     ["SKIPPED", "passed"], []),
    ("typed IP just past a /22 (the NEXT /22) -> FAILS the in-subnet check",
     "10.20.32.100", ["10.20.29.7/22"], 0, 1,
     ["FAILED the in-subnet check"], ["passed"], []),
    ("arping cannot run (exit 2) -> FAILS as 'could not run', NOT read as free",
     "10.20.30.100", ["10.20.30.7/24"], 2, 1,
     ["COULD NOT RUN", "arping exit 2"], ["passed the duplicate-address check", "already answers"],
     ["-D -q -c 2 -w 3 -I eth0 10.20.30.100"]),
    ("arping missing (exit 127) -> FAILS as 'could not run'",
     "10.20.30.100", ["10.20.30.7/24"], 127, 1,
     ["COULD NOT RUN", "arping exit 127"], ["passed the duplicate-address check"],
     ["-D -q -c 2 -w 3 -I eth0 10.20.30.100"]),
    ("typed HOSTNAME -> FAILS with the real reason (not supported); arping NEVER reached",
     "cp.example.com", ["10.20.30.7/24"], 0, 1,
     ["'cp.example.com' is not an IPv4 address", "DNS/hostname endpoints are not supported", "eth0=10.20.30.7/24"],
     ["in-subnet check", "passed", "SKIPPED"], []),
    ("typed HOSTNAME with no interfaces still fails for the hostname reason",
     "kube-api.lab.internal", [], 1, 1, ["is not an IPv4 address"], ["in-subnet check"], []),
    ("octet > 255 is not an IP -> fails as a non-IPv4 endpoint",
     "10.20.30.300", ["10.20.30.7/24"], 1, 1, ["is not an IPv4 address"], ["in-subnet check"], []),
    ("typed IP:port is port-stripped like subnet_ifaddr does",
     "10.20.30.100:6443", ["10.20.30.7/24"], 0, 0,
     ["10.20.30.100 passed the in-subnet check"], ["SKIPPED", "FAILED"], ["-D -q -c 2 -w 3 -I eth0 10.20.30.100"]),
]


def evaluate_validator(helpers, fn):
    out = []
    for name, ep, cidrs, arc, want_rc, must, mustnot, want_argv in VAL_CASES:
        try:
            so, rc, argv = run_validate(helpers, fn, ep, cidrs, arc)
        except AssertionError as e:
            out.append((name, False, str(e)))
            continue
        bad = []
        if rc != want_rc:
            bad.append("exit %d want %d" % (rc, want_rc))
        bad += ["missing %r" % m for m in must if m not in so]
        bad += ["unexpected %r" % m for m in mustnot if m in so]
        if argv != want_argv:
            bad.append("arping calls %s want %s" % (argv, want_argv))
        out.append((name, not bad, "; ".join(bad) if bad else "exit %d, arping calls %d" % (rc, len(argv))))
    return out


def validator_wiring(typed, derived):
    """typed: cp-init.sh rendered with an endpoint; derived: no endpoint, two nodes."""
    out = []
    call = re.search(r'^%s "\$VIP"$' % VAL_FN, typed, re.M)
    out.append(("typed render calls `%s \"$VIP\"` bare (no `|| true`)" % VAL_FN, bool(call), ""))
    kv = typed.find('write-kube-vip-manifest.sh "$VIP"')
    out.append(("the validator call precedes the kube-vip manifest write",
                bool(call) and kv != -1 and call.start() < kv, ""))
    sub = typed.find('read -r VIP_IFACE ADVERTISE_IP _ < <(subnet_ifaddr "$VIP")')
    out.append(("the validator call precedes the ADVERTISE_IP derivation",
                bool(call) and sub != -1 and call.start() < sub, ""))
    out.append(("no-endpoint render: the derivation probe is still there (arping -D loop over vip_candidates)",
                "DERIVED_VIP" in derived and 'vip_candidates "$ADVERTISE_IP"' in derived
                and 'arping -D -q -c 2 -w 3 -I "$VIP_IFACE_DERIVE" "$cand"' in derived, ""))
    out.append(("no-endpoint render: carries NO validator (a derived VIP is never re-probed)",
                VAL_FN not in derived, ""))
    return out


def run():
    block = extract_block(render())
    results = evaluate(block) + oracle_sweep(block)
    sites = render_sites()
    extra = site_wiring(sites) + copies_agree(render(), [(l, sc) for l, sc, _ in sites])
    helper_runs = []
    for label, script, _ in sites:
        for name, ok, detail in evaluate_helpers(extract_helpers(script)):
            helper_runs.append(("[%s] %s" % (label, name), ok, detail))
    typed = sites[0][1]
    derived = sites[1][1]
    helpers0 = extract_helpers(typed)
    vrun = [("[typed endpoint] " + n, ok, d) for n, ok, d in evaluate_validator(helpers0, extract_validator(typed))]
    vrun += [("[typed endpoint] " + n, ok, d) for n, ok, d in validator_wiring(typed, derived)]
    helper_runs += vrun
    bad = [r for r in results if not r[1]]
    bad_extra = [r for r in extra + helper_runs if not r[1]]
    print("check-worker-node-ip: %d case(s) against the RENDERED worker join.sh" % len(results))
    for name, ok, detail in results[:len(CASES)]:
        print("  %-4s %s  [%s]" % ("ok" if ok else "FAIL", name, detail))
    print("  oracle sweep: %d random case(s), %d failing"
          % (len(results) - len(CASES), sum(1 for r in bad if r[0].startswith("oracle"))))
    for name, _, detail in bad:
        if name.startswith("oracle"):
            print("  FAIL %s  [%s]" % (name, detail))
    print("check-worker-node-ip: %d site-wiring + helper case(s) against the RENDERED cp-init.sh (HA, probe) and replica join.sh" % len(extra + helper_runs))
    for name, ok, detail in extra + helper_runs:
        print("  %-4s %s%s" % ("ok" if ok else "FAIL", name, ("  [%s]" % detail) if detail else ""))
    if bad or bad_extra:
        print("FINDING: %d case(s) failed" % (len(bad) + len(bad_extra)))
        return 1
    print("OK")
    return 0


def selftest():
    block = extract_block(render())
    passed = total = 0

    def assertion(label, cond):
        nonlocal passed, total
        total += 1
        passed += bool(cond)
        print("  %s %s" % ("ok  " if cond else "FAIL", label))

    # 1. the shipped block passes its own table
    shipped = evaluate(block)
    assertion("shipped block passes all %d table cases" % len(shipped), all(r[1] for r in shipped))
    sweep = oracle_sweep(block, 60)
    assertion("shipped block agrees with the ipaddress oracle on %d random cases" % len(sweep),
              all(r[1] for r in sweep))

    # 2. NEGATIVE CONTROL: the 0.16.1 derivation must FAIL the cases that motivated the fix
    old = {r[0]: r[1] for r in evaluate(mutate_to_old(block))}
    must_fail = [c[0] for c in CASES if c[0].startswith(("/22: third octet", "/22: top of the block",
                                                         "/16: third octet", "same first three octets, different /26",
                                                         "VIP given with a port"))]
    # "VIP given with a port" on a /22 address is a /22 case; the old code fails it too
    assertion("negative control: old /24 code FAILS the %d widened-mask cases" % len(must_fail),
              len(must_fail) >= 4 and all(not old[n] for n in must_fail))
    assertion("negative control: old /24 code still passes the /24 lab case (the table is not just failing everything)",
              old["/24 lab (today): data NIC beside an OOB NIC"])
    assertion("negative control: old /24 code fails the oracle sweep",
              not all(r[1] for r in oracle_sweep(mutate_to_old(block), 60)))

    # 3. the harness can see a wrong selection, not only a missing one
    wrong = block.replace('echo "$addr"\n', 'echo "9.9.9.9"\n', 1) if 'echo "$addr"\n' in block else None
    assertion("a block that selects the wrong address is caught",
              wrong is not None and not all(r[1] for r in evaluate(wrong)))

    # 4. VOID paths: an absent block must not read as a pass
    for label, text in [("no ip4_to_int", "echo hi\n"),
                        ("no call", "ip4_to_int() {\n  :\n}\n"),
                        ("no closing fi", "ip4_to_int() {\n:\n}\nNODE_IP=$(derive_node_ip x)\n")]:
        try:
            extract_block(text)
            assertion("VOID when the render has %s" % label, False)
        except Void:
            assertion("VOID when the render has %s" % label, True)

    # 5. v0.17.3 helpers: pass shipped, FAIL the /24 mutants, and VOID when absent
    sites = render_sites()
    helpers = extract_helpers(sites[0][1])
    assertion("shipped helpers pass all %d helper cases" % len(evaluate_helpers(helpers)),
              all(r[1] for r in evaluate_helpers(helpers)))
    assertion("all three sites wired to the helpers", all(r[1] for r in site_wiring(sites)))
    # the three scripts carry identical (whitespace-normalised) helper text (one template, no drift)
    assertion("the helper text is identical in all three rendered scripts",
              len({extract_helpers(x[1]) for x in sites}) == 1)
    # negative control A: subnet_ifaddr masks with a hardcoded /24 -> must fail the wide cases
    m_if = helpers.replace("mask=$(( (0xFFFFFFFF << (32 - plen)) & 0xFFFFFFFF ))",
                           "mask=$(( 0xFFFFFF00 ))")
    assertion("mutant: subnet_ifaddr masked at a fixed /24 is caught (fixture changed the text)",
              m_if != helpers and not all(r[1] for r in evaluate_helpers(m_if)))
    assertion("mutant /24 still passes the /24 control (the table is not just failing everything)",
              [r for r in evaluate_helpers(m_if) if r[0].startswith("subnet_ifaddr /24 control")][0][1])
    # negative control B: the candidate window pinned to .250-.200 of the host's /24
    m_c = helpers.replace("hi=$(( bcast - 5 ))", "hi=$(( (aint & 0xFFFFFF00) + 250 ))")
    assertion("mutant: vip_candidates pinned to the host's /24 is caught",
              m_c != helpers and not all(r[1] for r in evaluate_helpers(m_c)))
    # negative control C: the old idiom spliced into a site is caught by the wiring check
    rewired = [(sites[0][0], sites[0][1] + "\nX=$(echo $V | awk -F. '{print $1\".\"$2\".\"$3\".\"}')\n", sites[0][2])]
    assertion("wiring check catches the old awk-prefix idiom coming back",
              not all(r[1] for r in site_wiring(rewired)))
    wj = render()
    assertion("all four ip4_to_int copies (worker + three shared) are identical (whitespace-normalised)",
              all(r[1] for r in copies_agree(wj, [(l, sc) for l, sc, _ in sites])))
    drifted = wj.replace("(( 10#$o <= 255 ))", "(( 10#$o <= 256 ))", 1)
    assertion("mutant: a drifted worker ip4_to_int is caught (fixture changed the text)",
              drifted != wj and not all(r[1] for r in copies_agree(drifted, [(l, sc) for l, sc, _ in sites])))
    for label, text in [("no helpers", "echo hi\n"), ("no vip_candidates", "ip4_to_int() {\n:\n}\n")]:
        try:
            extract_helpers(text)
            assertion("VOID when the script has %s" % label, False)
        except Void:
            assertion("VOID when the script has %s" % label, True)

    # 6. v0.17.4 typed-endpoint validator: shipped passes; each mutant FAILS by name; controls survive
    typed, derived = sites[0][1], sites[1][1]
    fn = extract_validator(typed)
    base = evaluate_validator(helpers, fn)
    assertion("shipped validator passes all %d table cases" % len(base), all(r[1] for r in base))
    assertion("validator wiring holds (call order, no-endpoint regression arm)",
              all(r[1] for r in validator_wiring(typed, derived)))
    # The no-endpoint wiring check can SEE a regression: splice a validator into the derived render.
    assertion("wiring check catches a validator leaking into the no-endpoint render",
              not all(r[1] for r in validator_wiring(typed, derived + "\n" + VAL_FN + ' x\n')))
    assertion("wiring check catches the call moving after the kube-vip write",
              not all(r[1] for r in validator_wiring(
                  typed.replace(VAL_FN + ' "$VIP"\n', "", 1) + "\n" + VAL_FN + ' "$VIP"\n', derived)))

    def mutant(label, old, new, must_fail, must_pass_prefix, helpers_=helpers):
        m = fn.replace(old, new, 1)
        changed = m != fn
        assertion("mutant (%s): fixture changed the text" % label, changed)
        res = evaluate_validator(helpers_, m)
        failed = [r for r in res if not r[1]]
        print("    mutant (%s) failures:" % label)
        for n, _, d in failed:
            print("      FAIL %s  [%s]" % (n, d))
        names = {r[0] for r in failed}
        assertion("mutant (%s): fails exactly the discriminating cases %s" % (label, sorted(x[:28] for x in must_fail)),
                  changed and all(any(n.startswith(x) for n in names) for x in must_fail))
        assertion("mutant (%s): control cases still PASS (%s) -- not a table that fails everything"
                  % (label, ", ".join(must_pass_prefix)),
                  all(any(r[1] and r[0].startswith(x) for r in res) for x in must_pass_prefix)
                  and len(failed) < len(res))

    mutant("a: in-subnet check inverted",
           'if [ -z "$iface" ]; then', 'if [ -n "$iface" ]; then',
           ["typed IP, in-subnet, free", "typed IP on no interface", "typed IP just past"],
           ["typed HOSTNAME -> FAILS", "octet > 255"])
    fn_b = re.sub(r'return 1 ;;(\s+)\*\)',
                  lambda mo: 'echo "using $(vip_candidates "$addr" "$plen" | head -1) instead"; return 0 ;;' + mo.group(1) + '*)',
                  fn, count=1)
    mutant("b: occupied falls back to probing instead of failing",
           fn, fn_b,
           ["typed IP, in-subnet, OCCUPIED"],
           ["typed IP, in-subnet, free", "typed IP on no interface", "typed HOSTNAME -> FAILS"])
    mutant("c: hostname discriminator removed",
           'if ! ip4_to_int "$host" >/dev/null; then', 'if false; then',
           ["typed HOSTNAME -> FAILS", "typed HOSTNAME with", "octet > 255"],
           ["typed IP, in-subnet, free", "typed IP, in-subnet, OCCUPIED", "typed IP on no interface"])
    # c2: with the in-subnet gate ALSO gone, a hostname reaches arping itself -- assert that exact reach.
    m_c2 = fn.replace('if ! ip4_to_int "$host" >/dev/null; then', 'if false; then', 1) \
             .replace('if [ -z "$iface" ]; then', 'if false; then', 1)
    so, rc, argv = run_validate(helpers, m_c2, "cp.example.com", ["10.20.30.7/24"], 0)
    assertion("mutant (c2: discriminator AND in-subnet gate removed): a hostname REACHES arping (argv %s)" % argv,
              m_c2 != fn and any("cp.example.com" in a for a in argv))
    so, rc, argv = run_validate(helpers, fn, "cp.example.com", ["10.20.30.7/24"], 0)
    assertion("shipped: the same hostname never reaches arping and fails for the hostname reason",
              argv == [] and rc == 1 and "is not an IPv4 address" in so)
    try:
        extract_validator("echo hi\n")
        assertion("VOID when the render has no validator", False)
    except Void:
        assertion("VOID when the render has no validator", True)

    print("selftest: %d cases, %d failure(s)" % (total, total - passed))
    print("SELF-TEST: %d/%d assertions passed" % (passed, total))
    return 0 if passed == total else 1


_WANT_SELFTEST = False

if __name__ == "__main__":
    # MODE FLAGS: both spellings accepted, anything else REFUSED (see check-screen-flags.py).
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.stderr.write("a mistyped mode flag would otherwise run the OTHER mode and exit 0.\n")
        sys.exit(64)
    _WANT_SELFTEST = bool({"--self-test", "--selftest"} & set(sys.argv[1:]))
    try:
        if _WANT_SELFTEST:
            sys.exit(selftest())
        sys.exit(run())
    except Void as v:
        print("VOID: %s" % v)
        print("NOT a pass.")
        sys.exit(2)
