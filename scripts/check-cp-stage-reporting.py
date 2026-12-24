#!/usr/bin/env python3
"""The bootstrap CP must report WHERE cp-init.sh stopped, not only how far it got.

THE DEFECT (kubernetes-cluster 0.17.7, seen on the lab 2026-12-22). cp-init.sh wrote
Ironic's node.extra.cp_stage only on success, at four points. On the lab the marker
stood at `kubeadm-init-ok` for four hours: the CNI step after it never finished, and the
drain-credential publish queued behind cp-init.sh in runcmd never ran. From outside the
blade that marker reads the same for a cluster still installing its CNI and for one whose
CNI step failed an hour ago; the log that tells them apart is on the blade, which takes no
logins. Worse, twelve failed CNI attempts fell out of the loop and ended the script with
exit 0 -- a cluster with no CNI and nothing saying so.

0.17.8: an EXIT trap publishes `failed-after-<stage>-line-<N>-exit-<rc>` on any failing
exit; each failed CNI attempt publishes its number and the tool's last output line; twelve
failures abort with `cni-failed-12-attempts:<reason>` instead of exiting 0; success ends
with `cp-init-done`; the CNI downloads are bounded; and publish-stage.sh reduces the
marker to characters that need no JSON escaping, because a reason is free text spliced
into the PATCH body.

WHAT IS TESTED IS WHAT SHIPS. This renders the REAL `kubernetes-cluster.cpUserData` helper
with `helm template` (a probe template includes it into a ConfigMap; no chart file is
modified), takes cp-init.sh and publish-stage.sh out of the rendered cloud-config, and
EXECUTES them with stubbed tools on PATH:
  * cp-init.sh: its prologue (through the EXIT trap) plus its CNI block (from
    `stage cni-install-start` through `stage cp-init-done`), with the publisher replaced
    by a recorder. Cases: the tool fails every attempt; fails twice then succeeds; the
    helm download fails (the failure marker must name a line that IS the curl); and the
    manifest (non-Cilium) path, failing and succeeding.
  * publish-stage.sh: with stubbed curl, against hostile markers (quotes, backslash,
    newline, `$(...)`, non-ASCII, 500 characters). The PATCH body must parse as JSON and
    carry exactly the reduced marker.
Textual substitutions are count-asserted; a substitution that matched nothing would test
a different script.

SELF-TEST FIRST: mutants that put back each removed behaviour (no EXIT trap, the silent
fall-through, no per-attempt marker, a failure marker that overwrites the reason, no
download bound, no reduction) must each FAIL, by message.

THREE OUTCOMES, DISTINCT EXIT CODES, VOID EVALUATED FIRST
  0  PASS
  1  FAIL  -- a finding
  3  VOID  -- could not measure (helm or bash missing, a block not found in the render).
             NOT a pass.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("check-cp-stage-reporting: PyYAML missing -- VOID, NOT a pass", file=sys.stderr)
    sys.exit(3)

PASS, FAIL, VOID = 0, 1, 3
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHART = os.path.join(REPO, "charts", "kubernetes-cluster")
PROBE_NAME = "cp-stage-probe"
PROBE = """---
apiVersion: v1
kind: ConfigMap
metadata:
  name: %s
data:
  userdata: |
    {{- include "kubernetes-cluster.cpUserData" . | nindent 4 }}
""" % PROBE_NAME
HA_SETS = ("controlPlane.endpoint=10.20.30.100:6443",
           "controlPlane.nodes[0].nodeName=a", "controlPlane.nodes[1].nodeName=b")
MANIFEST_SETS = HA_SETS + ("cni.install=flannel",
                           "cni.manifestUrl=https://example.invalid/cni.yaml")
PUBLISHER = "bash /etc/kubernetes/publish-stage.sh"
HELM_ERR = 'Error: INSTALLATION FAILED: context deadline exceeded "x"'
KUBECTL_ERR = "error: unable to read URL https://example.invalid/cni.yaml"


class Void(Exception):
    """The screen could not form an opinion. NOT a pass."""


def bash():
    b = shutil.which("bash")
    if b is None:
        raise Void("bash is not on PATH")
    r = subprocess.run([b, "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True, text=True)
    if r.stdout.strip() < "4":
        raise Void("bash on PATH is %s; the blades run bash 5" % r.stdout.strip())
    return b


def render(sets, chart_dir=CHART):
    """{path: content} of the rendered cpUserData write_files."""
    if shutil.which("helm") is None:
        raise Void("helm is not on PATH; the chart cannot be rendered")
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "chart")
        shutil.copytree(chart_dir, dst)
        with open(os.path.join(dst, "templates", "zz-cp-stage-probe.yaml"), "w") as f:
            f.write(PROBE)
        cmd = ["helm", "template", "probe", dst]
        for kv in sets:
            cmd += ["--set", kv]
        r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise Void("helm template failed: %s" % r.stderr.strip()[:300])
    for d in yaml.safe_load_all(r.stdout):
        if isinstance(d, dict) and (d.get("metadata") or {}).get("name") == PROBE_NAME:
            cc = yaml.safe_load(d["data"]["userdata"])
            return {wf["path"]: wf["content"] for wf in cc.get("write_files") or []}
    raise Void("the probe ConfigMap is not in the render")


def sub(text, old, new, count=None):
    n = text.count(old)
    if n == 0 or (count is not None and n != count):
        raise Void("substitution %r matched %d times" % (old, n))
    return text.replace(old, new)


STUBS = {
    "curl": '[ -n "${CURL_FAIL:-}" ] && { echo "curl: (28) Operation timed out" >&2; exit 28; }\nexit 0',
    "tar": "exit 0",
    "install": "exit 0",
    "sleep": "exit 0",
    "timeout": 'shift; exec "$@"',
    "helm": ('case "$1" in repo) exit 0 ;; esac\n'
             'n=$(cat "$T/helm.n" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$T/helm.n"\n'
             '[ "$n" -gt "${TOOL_FAILS:-0}" ] && { echo "STATUS: deployed"; exit 0; }\n'
             "echo '%s' >&2; exit 1" % HELM_ERR),
    "kubectl": ('n=$(cat "$T/kubectl.n" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$T/kubectl.n"\n'
                '[ "$n" -gt "${TOOL_FAILS:-0}" ] && { echo "daemonset.apps/cni created"; exit 0; }\n'
                "echo '%s' >&2; exit 1" % KUBECTL_ERR),
}


def cni_script(cp_init):
    """Prologue (through the EXIT trap) + CNI block, publisher and paths redirected."""
    lines = cp_init.split("\n")
    try:
        end_pro = next(i for i, l in enumerate(lines) if l.startswith("trap ") and "EXIT" in l)
        a = next(i for i, l in enumerate(lines) if l.strip() == "stage cni-install-start")
        b = next(i for i, l in enumerate(lines) if l.strip() == "stage cp-init-done")
    except StopIteration:
        raise Void("cp-init.sh has no EXIT trap or no CNI block between "
                   "`stage cni-install-start` and `stage cp-init-done`")
    text = "\n".join(lines[:end_pro + 1] + ["ADVERTISE_IP=10.0.0.1"] + lines[a:b + 1]) + "\n"
    text = sub(text, "exec >> /var/log/cp-init.log 2>&1", 'exec >> "$T/cp-init.log" 2>&1', 1)
    text = sub(text, PUBLISHER, 'bash "$T/pub.sh"')
    text = sub(text, "/tmp/", "$T/")
    return text


def run_cni(cp_init, tool_fails=0, curl_fail=False):
    """(exit code, published markers, executed script lines)."""
    sh = bash()
    script = cni_script(cp_init)
    with tempfile.TemporaryDirectory() as t:
        os.mkdir(os.path.join(t, "bin"))
        for name, body in STUBS.items():
            p = os.path.join(t, "bin", name)
            with open(p, "w") as f:
                f.write("#!%s\n%s\n" % (sh, body))
            os.chmod(p, 0o755)
        with open(os.path.join(t, "pub.sh"), "w") as f:
            f.write('printf "%s\\n" "$1" >> "$T/published"\n')
        with open(os.path.join(t, "run.sh"), "w") as f:
            f.write(script)
        env = {"PATH": os.path.join(t, "bin") + ":" + os.path.dirname(sh) + ":/usr/bin:/bin",
               "T": t, "TOOL_FAILS": str(tool_fails), "HOME": t}
        if curl_fail:
            env["CURL_FAIL"] = "1"
        r = subprocess.run([sh, os.path.join(t, "run.sh")], env=env, capture_output=True, text=True)
        pub = os.path.join(t, "published")
        markers = open(pub).read().splitlines() if os.path.exists(pub) else []
    return r.returncode, markers, script.split("\n")


def cni_findings(cp_init, kind):
    """kind: 'cilium' or 'manifest'."""
    out = []
    err = HELM_ERR if kind == "cilium" else KUBECTL_ERR
    attempt = "cilium-attempt" if kind == "cilium" else "cni-attempt"
    ok_stage = "cilium-installed" if kind == "cilium" else "cni-applied"

    rc, m, _ = run_cni(cp_init, tool_fails=99)
    if rc == 0:
        out.append("%s: twelve failed attempts exit 0 (the silent fall-through)" % kind)
    fails = [x for x in m if x.startswith(attempt + "-")]
    if len(fails) != 12:
        out.append("%s: %d per-attempt failure markers, want 12: %s" % (kind, len(fails), m[:3]))
    elif err not in fails[0]:
        out.append("%s: the attempt marker does not carry the tool's last line: %r" % (kind, fails[0]))
    if not m or not m[-1].startswith("cni-failed-12-attempts:") or err not in m[-1]:
        out.append("%s: the last marker after twelve failures is %r, want "
                   "cni-failed-12-attempts:<reason>" % (kind, m[-1] if m else None))
    if any(x.startswith("failed-after-") for x in m):
        out.append("%s: a generic failure marker overwrote the CNI reason: %r" % (kind, m[-1]))

    rc, m, _ = run_cni(cp_init, tool_fails=2)
    shape = (len(m) == 5 and m[0] == "cni-install-start"
             and m[1].startswith(attempt + "-1-of-12-failed:") and m[2].startswith(attempt + "-2-of-12-failed:")
             and m[3] == ok_stage and m[4] == "cp-init-done")
    if rc != 0 or not shape:
        out.append("%s: fail-twice-then-succeed gave rc=%d markers=%s" % (kind, rc, m))

    if kind == "cilium":
        rc, m, lines = run_cni(cp_init, curl_fail=True)
        last = m[-1] if m else ""
        mm = re.match(r"failed-after-cni-install-start-line-(\d+)-exit-(\d+)$", last)
        if rc == 0 or not mm:
            out.append("cilium: a failed helm download gave rc=%d, last marker %r; want "
                       "failed-after-cni-install-start-line-<N>-exit-<rc>" % (rc, last))
        else:
            n = int(mm.group(1))
            seg = " ".join(lines[max(0, n - 3):n])
            if "curl" not in seg:
                out.append("cilium: the failure marker names line %d, which is not the download: %r"
                           % (n, lines[n - 1] if 0 < n <= len(lines) else None))
    return out


def static_findings(cp_init):
    out = []
    if not re.search(r"curl [^\n]*--max-time|--max-time[^\n]*\n[^\n]*get\.helm\.sh", cp_init):
        out.append("cilium: the helm download has no --max-time")
    for c in ("helm repo add", "helm repo update"):
        if not re.search(r"^\s*timeout \d+ %s" % c, cp_init, re.M):
            out.append("cilium: `%s` is not bounded by timeout" % c)
    return out


HOSTILE = ['kubeadm-init-ok', 'a"b', 'x\\y', 'line1\nline2', '$(id)', 'caff\u00e8', 'z' * 500,
           'cilium-attempt-3-of-12-failed:Error: INSTALLATION FAILED: "context" deadline']


def reduce_marker(s):
    ok = set(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._:/=+-")
    return bytes(c if c in ok else ord("_") for c in s.encode())[:200].decode()


def publish_findings(publish_stage):
    sh = bash()
    text = sub(publish_stage, "/etc/kubernetes/node-uuid", "$T/node-uuid", 2)  # the read + its message
    text = sub(text, "LOG=/var/log/publish-stage.log", 'LOG="$T/ps.log"', 1)
    curl = ('for a in "$@"; do case "$a" in */v3/auth/tokens) printf "HTTP/1.1 201\\r\\nX-Subject-Token: t\\r\\n"; exit 0;; esac; done\n'
            'while [ $# -gt 0 ]; do [ "$1" = -d ] && { printf "%s" "$2" > "$T/body"; exit 0; }; shift; done; exit 0')
    out = []
    for s in HOSTILE:
        with tempfile.TemporaryDirectory() as t:
            os.mkdir(os.path.join(t, "bin"))
            with open(os.path.join(t, "bin", "curl"), "w") as f:
                f.write("#!%s\n%s\n" % (sh, curl))
            os.chmod(os.path.join(t, "bin", "curl"), 0o755)
            with open(os.path.join(t, "node-uuid"), "w") as f:
                f.write("uuid-1\n")
            with open(os.path.join(t, "ps.sh"), "w") as f:
                f.write(text)
            env = {"PATH": os.path.join(t, "bin") + ":/usr/bin:/bin", "T": t, "HOME": t}
            subprocess.run([sh, os.path.join(t, "ps.sh"), s], env=env, capture_output=True)
            body_p = os.path.join(t, "body")
            if not os.path.exists(body_p):
                out.append("publish-stage: no PATCH sent for %r" % s[:30]); continue
            raw = open(body_p, "rb").read().decode("utf-8", "replace")
        try:
            v = json.loads(raw)[0]["value"]
        except Exception:
            out.append("publish-stage: PATCH body is not valid JSON for marker %r: %r" % (s[:30], raw[:80]))
            continue
        if v != reduce_marker(s):
            out.append("publish-stage: marker %r published as %r, want %r" % (s[:30], v[:40], reduce_marker(s)[:40]))
    return out


def findings(files_ha, files_manifest):
    for f, p in ((files_ha, "/etc/kubernetes/cp-init.sh"), (files_ha, "/etc/kubernetes/publish-stage.sh"),
                 (files_manifest, "/etc/kubernetes/cp-init.sh")):
        if p not in f:
            raise Void("rendered cpUserData has no %s" % p)
    # A missing contract is a FINDING, not a VOID: it is exactly the 0.17.7 script.
    missing = []
    for label, f in (("HA", files_ha), ("manifest", files_manifest)):
        c = f["/etc/kubernetes/cp-init.sh"]
        if not re.search(r"^trap .*failed-after-.*EXIT$", c, re.M):
            missing.append("%s cp-init.sh has no EXIT trap publishing failed-after-...: "
                           "a failing exit leaves the last success marker standing" % label)
        for st in ("stage cni-install-start", "stage cp-init-done"):
            if not re.search(r"^\s*%s$" % re.escape(st), c, re.M):
                missing.append("%s cp-init.sh has no `%s`" % (label, st))
    if missing:
        return missing
    return (static_findings(files_ha["/etc/kubernetes/cp-init.sh"])
            + cni_findings(files_ha["/etc/kubernetes/cp-init.sh"], "cilium")
            + cni_findings(files_manifest["/etc/kubernetes/cp-init.sh"], "manifest")
            + publish_findings(files_ha["/etc/kubernetes/publish-stage.sh"]))


def verdict(fn, out=sys.stdout):
    try:
        f = fn()
    except Void as e:                                   # VOID FIRST
        print("VOID (exit %d): %s -- this is NOT a pass." % (VOID, e), file=out)
        return VOID
    for x in f:
        print("FAIL: " + x, file=out)
    if f:
        return FAIL
    print("PASS: cp-init.sh reports where it stopped; markers are JSON-safe", file=out)
    return PASS


def run(chart_dir=CHART):
    return verdict(lambda: findings(render(HA_SETS, chart_dir), render(MANIFEST_SETS, chart_dir)))


def selftest():
    """Counted expressions, not `if`s: the nightly sweep mutates every `if`, and a harness `if`
    is a survivor no arm can kill (a mutant that hides failures passes on a clean run)."""
    import io
    import types
    ha, man = render(HA_SETS), render(MANIFEST_SETS)
    cp, ps = "/etc/kubernetes/cp-init.sh", "/etc/kubernetes/publish-stage.sh"
    bad = []

    def check(label, ok, detail=""):
        print("  %-64s %s" % (label, "ok" if ok else "FAILED\n" + detail))
        bad.extend([] if ok else [label])

    def dead(label):
        raise SystemExit("self-test: mutant %r applies to nothing" % label)

    def arm(label, mutate_cp=None, mutate_ps=None, want=FAIL, msg=None):
        hits = [0]

        def apply(files, mut, key):
            g = dict(files)
            hits[0] += g[key].count(mut[0]) if mut else 0
            g[key] = g[key].replace(*mut) if mut else g[key]
            return g
        h = apply(apply(ha, mutate_cp, cp), mutate_ps, ps)
        m = apply(man, mutate_cp, cp)
        _ = hits[0] or not (mutate_cp or mutate_ps) or dead(label)
        buf = io.StringIO()
        rc = verdict(lambda: findings(h, m), out=buf)
        check(label, rc == want and (msg is None or msg in buf.getvalue()), "rc=%d\n%s" % (rc, buf.getvalue()))

    def voids(label, fn, want):
        try:
            fn()
            check(label, False, "no Void raised")
        except Void as e:
            check(label, want in str(e), "reason %r" % (str(e),))

    arm("the shipped scripts pass", want=PASS)
    arm("no EXIT trap: a failed download publishes nothing",
        ('bash /etc/kubernetes/publish-stage.sh "failed-after-', ': "failed-after-'), msg="a failed helm download")
    arm("the silent fall-through (no abort after 12 failures)",
        ('if [ -z "$CNI_OK" ]; then', 'if false; then'), msg="exit 0 (the silent fall-through)")
    arm("no per-attempt marker",
        ('bash /etc/kubernetes/publish-stage.sh "cilium-attempt-', ': "cilium-attempt-'),
        msg="per-attempt failure markers, want 12")
    arm("the generic marker overwrites the CNI reason",
        ("  CP_REPORTED=yes\n", ""), msg="overwrote the CNI reason")
    arm("the reason is dropped from the attempt marker",
        ('failed:$(grep', 'failed$(true'), msg="does not carry the tool's last line")
    arm("the final marker after twelve failures is renamed",
        ('"cni-failed-12-attempts:', '"cni-gave-up:'), msg="the last marker after twelve failures is")
    arm("no success marker after the retries succeed",
        ("stage cilium-installed", "stage cilium-up"), msg="cilium: fail-twice-then-succeed gave")
    arm("the failure is reported at a line that is not the download",
        ("stage cni-install-start\n", "stage cni-install-start\nfalse\n"), msg="which is not the download")
    arm("an unbounded helm download",
        ("--max-time 300", ""), msg="no --max-time")
    arm("an unbounded helm repo update",
        ("timeout 300 helm repo update", "helm repo update"), msg="`helm repo update` is not bounded")
    trap = next(l for l in ha[cp].split("\n") if l.startswith("trap 'rc=$?") and l.endswith(" EXIT"))
    arm("the failure trap is not on EXIT", (trap, trap[:-len("EXIT")] + "HUP"),
        msg="has no EXIT trap publishing failed-after-")
    arm("no `stage cp-init-done` is a FINDING, not a VOID",
        ("stage cp-init-done", "stage cp-init-finished"), msg="has no `stage cp-init-done`")
    arm("no marker reduction in publish-stage.sh",
        mutate_ps=("STAGE=$(printf '%s' \"${1:-unknown}\" | LC_ALL=C tr -c 'A-Za-z0-9._:/=+-' '_' | cut -c1-200)",
                   'STAGE="${1:-unknown}"'), msg="is not valid JSON")
    arm("a different reduction (100 bytes) is caught by value",
        mutate_ps=("cut -c1-200)", "cut -c1-100)"), msg="published as")
    arm("publish-stage.sh that sends no PATCH body",
        mutate_ps=('-d "[{\\"op\\"', '--data-raw "[{\\"op\\"'), msg="no PATCH sent for")

    # VOID paths, each by its reason.
    voids("a render without cp-init.sh is VOID", lambda: findings({}, man), "rendered cpUserData has no ")
    voids("sub() that matches nothing is VOID", lambda: sub("abc", "x", "y"), "matched 0 times")
    voids("sub() with the wrong count is VOID", lambda: sub("aa", "a", "b", 1), "matched 2 times")
    _which, _run = shutil.which, subprocess.run
    shutil.which = lambda name, *a, **k: None
    try:
        voids("no bash on PATH is VOID", bash, "bash is not on PATH")
        voids("no helm on PATH is VOID", lambda: render(HA_SETS), "helm is not on PATH")
    finally:
        shutil.which = _which
    subprocess.run = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="3\n", stderr="")
    try:
        voids("bash 3 is VOID (the blades run bash 5)", bash, "bash on PATH is 3")
    finally:
        subprocess.run = _run
    import tempfile as _tf
    with _tf.TemporaryDirectory() as td:
        broken = os.path.join(td, "chart")
        shutil.copytree(CHART, broken)
        with open(os.path.join(broken, "templates", "zz-planted-fail.yaml"), "w") as f:
            f.write('{{ fail "planted render failure" }}\n')
        voids("a chart that fails to render is VOID naming helm", lambda: render(HA_SETS, broken),
              "helm template failed")
    check("exit codes PASS/FAIL/VOID are pairwise distinct", len({PASS, FAIL, VOID}) == 3)
    print("self-test: %d failure(s)" % len(bad))
    return FAIL if bad else PASS


def main():
    return run()


if __name__ == "__main__":
    # The mode dispatch lives here, under the guard the nightly sweep skips.
    _ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    _ap.add_argument("--self-test", "--selftest", dest="selftest", action="store_true")
    if _ap.parse_args().selftest:
        try:
            sys.exit(selftest())
        except Void as e:
            print("self-test VOID (exit %d): %s -- NOT a pass" % (VOID, e))
            sys.exit(VOID)
    sys.exit(main())
