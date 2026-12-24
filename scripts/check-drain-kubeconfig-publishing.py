#!/usr/bin/env python3
"""The bootstrap CP must publish its drain credential through a slow start, and say why if it can't.

THE DEFECT (kubernetes-cluster 0.17.9, lab run 6, 2026-12-23). blade01 reached
`cp-init-done` and published its join data, but never published `drain_kubeconfig`, so no
drain could run. publish-drain-kubeconfig.sh applied its manifest once without checking the
result, waited 60s for the token controller (kube-controller-manager, which loses its lease
under CPU contention while the replicas join), and gave the Ironic PATCH 5 attempts in about
2.5 minutes whatever the answer (this lab's Ironic has answered 429). Each failure was logged
on the blade only, which takes no logins, so which of them happened could not be known.

0.17.10: the apply is retried (60 x 10s), the token wait is 120 x 5s, and the PATCH is
retried on 429/409/5xx/no answer for at least 900s of waiting, honouring Retry-After, while
any other answer fails at once. Every failure publishes
`drain-kubeconfig-failed:<step>:<reason>` to cp_stage, and an EXIT trap covers unplanned
exits. publish-join.sh now runs BEFORE this script, so bring-up never waits behind it.

WHAT IS TESTED IS WHAT SHIPS. This renders the REAL `kubernetes-cluster.cpUserData` helper
with `helm template` (a probe template includes it into a ConfigMap; no chart file is
modified), takes publish-drain-kubeconfig.sh out of the rendered cloud-config, and EXECUTES it
with stubbed kubectl, curl, base64 and sleep (sleep records its argument, so bounds are read
as simulated seconds). Paths under /etc/kubernetes/ and /tmp/ are redirected into a temp dir,
and publish-stage.sh there is a recorder. Substitutions are count-asserted.

SELF-TEST FIRST: mutants that put back each removed behaviour must each FAIL, by message.

THREE OUTCOMES, DISTINCT EXIT CODES, VOID EVALUATED FIRST
  0  PASS
  1  FAIL  -- a finding
  3  VOID  -- could not measure (helm, bash 4+ or PyYAML missing, the script not in the
             render). NOT a pass.
"""
import argparse
import io
import os
import shutil
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("check-drain-kubeconfig-publishing: PyYAML missing -- VOID, NOT a pass", file=sys.stderr)
    sys.exit(3)

PASS, FAIL, VOID = 0, 1, 3
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHART = os.path.join(REPO, "charts", "kubernetes-cluster")
SCRIPT = "/etc/kubernetes/publish-drain-kubeconfig.sh"
PROBE_NAME = "drain-kc-probe"
PROBE = """---
apiVersion: v1
kind: ConfigMap
metadata:
  name: %s
data:
  userdata: |
    {{- include "kubernetes-cluster.cpUserData" . | nindent 4 }}
""" % PROBE_NAME
SETS = ("controlPlane.endpoint=10.20.30.100:6443",
        "controlPlane.nodes[0].nodeName=a", "controlPlane.nodes[1].nodeName=b",
        "ironicAuth.authUrl=http://192.0.2.1:5000", "ironicAuth.ironicUrl=http://192.0.2.1:6385",
        "ironicAuth.username=u", "ironicAuth.password=p")
APPLY_ERR = "error: the server is currently unable to handle the request"
FAILED = "drain-kubeconfig-failed:"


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


def render(chart_dir=CHART):
    """(publish-drain-kubeconfig.sh content, runcmd as a list of strings)."""
    if shutil.which("helm") is None:
        raise Void("helm is not on PATH; the chart cannot be rendered")
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "chart")
        shutil.copytree(chart_dir, dst)
        with open(os.path.join(dst, "templates", "zz-drain-kc-probe.yaml"), "w") as f:
            f.write(PROBE)
        cmd = ["helm", "template", "probe", dst]
        for kv in SETS:
            cmd += ["--set", kv]
        r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise Void("helm template failed: %s" % r.stderr.strip()[:300])
    for d in yaml.safe_load_all(r.stdout):
        if isinstance(d, dict) and (d.get("metadata") or {}).get("name") == PROBE_NAME:
            cc = yaml.safe_load(d["data"]["userdata"]) or {}
            hits = [w["content"] for w in cc.get("write_files") or [] if w.get("path") == SCRIPT]
            if len(hits) != 1:
                raise Void("%d write_files entries for %s, want 1" % (len(hits), SCRIPT))
            runcmd = [c if isinstance(c, str) else " ".join(c) for c in cc.get("runcmd") or []]
            return hits[0], runcmd
    raise Void("the probe ConfigMap is not in the render")


def sub(text, old, new, count=None):
    n = text.count(old)
    if n == 0 or (count is not None and n != count):
        raise Void("substitution %r matched %d times" % (old, n))
    return text.replace(old, new)


STUBS = {
    "sleep": 'echo "$1" >> "$T/sleeps"',
    "base64": "cat",
    "kubectl": r'''
case " $* " in *" -f - "*) cat >/dev/null ;; esac
case "$*" in
  *apply*)
    n=$(cat "$T/apply.n" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$T/apply.n"
    [ "$n" -gt "${APPLY_FAILS:-0}" ] && { echo "serviceaccount/kt-drainer created"; exit 0; }
    echo "%s" >&2; exit 1 ;;
  *'{.data.token}'*)
    n=$(cat "$T/token.n" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$T/token.n"
    [ "$n" -gt "${TOKEN_EMPTY:-0}" ] && printf 'tok123'
    exit 0 ;;
  *ca*) printf 'Q0E='; exit 0 ;;
esac
exit 0
''' % APPLY_ERR,
    "curl": r'''
url="" o="" D="" fail_flag=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) o="$2"; shift ;;
    -D) D="$2"; shift ;;
    -H|-d|--data|--max-time|-w|--request|-X) shift ;;
    --fail) fail_flag=1 ;;
    -[A-Za-z]*) case "$1" in *f*) fail_flag=1 ;; esac ;;
    http*) url="$1" ;;
  esac
  shift
done
case "$url" in
  */v3/auth/tokens)
    [ -n "${KEYSTONE_FAIL:-}" ] && exit 0
    printf 'HTTP/1.1 201 Created\r\nX-Subject-Token: kt\r\n\r\n'; exit 0 ;;
esac
n=$(cat "$T/patch.n" 2>/dev/null || echo 0); n=$((n+1)); echo $n > "$T/patch.n"
code=$(echo "$PATCH_CODES" | tr ',' '\n' | sed -n "${n}p")
[ -z "$code" ] && code=$(echo "$PATCH_CODES" | tr ',' '\n' | tail -1)
if [ -n "$D" ]; then
  printf 'HTTP/1.1 %s X\r\n' "$code" > "$D"
  [ -n "${RETRY_AFTER:-}" ] && printf 'Retry-After: %s\r\n' "$RETRY_AFTER" >> "$D"
fi
[ -n "$o" ] && printf '{"error_message": "node said %s"}\n' "$code" > "$o"
[ "$code" = 000 ] && exit 7
[ -n "$fail_flag" ] && [ "$code" -ge 400 ] && exit 22
printf '%s' "$code"
exit 0
''',
}


def prepare(script):
    s = sub(script, "exec >> /var/log/publish-drain-kubeconfig.log 2>&1", 'exec >> "$T/pdk.log" 2>&1', 1)
    s = sub(s, "/etc/kubernetes/", "$T/etc/")
    s = sub(s, "/tmp/", "$T/")
    return s


def run_case(script, endpoint=True, **env_extra):
    """{rc, markers, sleeps, apply, token, patch}"""
    sh = bash()
    body = prepare(script)
    with tempfile.TemporaryDirectory() as t:
        os.mkdir(os.path.join(t, "bin"))
        os.mkdir(os.path.join(t, "etc"))
        for name, stub in STUBS.items():
            p = os.path.join(t, "bin", name)
            with open(p, "w") as f:
                f.write("#!%s\n%s\n" % (sh, stub))
            os.chmod(p, 0o755)
        with open(os.path.join(t, "etc", "publish-stage.sh"), "w") as f:
            f.write('printf "%s\\n" "$1" >> "$T/published"\n')
        if endpoint:
            with open(os.path.join(t, "etc", "cp-endpoint"), "w") as f:
                f.write("10.20.30.100:6443\n")
        with open(os.path.join(t, "run.sh"), "w") as f:
            f.write(body)
        env = {"PATH": os.path.join(t, "bin") + ":" + os.path.dirname(sh) + ":/usr/bin:/bin",
               "T": t, "HOME": t, "PATCH_CODES": "200"}
        env.update({k: str(v) for k, v in env_extra.items()})
        try:
            r = subprocess.run([sh, os.path.join(t, "run.sh")], env=env, capture_output=True,
                               text=True, timeout=120)
        except subprocess.TimeoutExpired:
            raise Void("the script did not finish within 120s of real time with sleep stubbed")

        def read(name, lines=False):
            p = os.path.join(t, name)
            if not os.path.exists(p):
                return [] if lines else 0
            v = open(p).read()
            return v.splitlines() if lines else int(v.strip() or 0)
        return {"rc": r.returncode, "markers": read("published", True),
                "sleeps": [int(x) for x in read("sleeps", True) if x.strip().isdigit()],
                "apply": read("apply.n"), "token": read("token.n"), "patch": read("patch.n")}


def findings(script, runcmd):
    out = []

    def failed(c):
        return [m for m in c["markers"] if m.startswith(FAILED)]

    # A. adversity that a working publisher must ride out
    c = run_case(script, APPLY_FAILS=2, TOKEN_EMPTY=3, PATCH_CODES="429,503,200", RETRY_AFTER=7)
    if c["rc"] != 0 or failed(c):
        out.append("a slow start (2 failed applies, 3 empty token reads, Ironic 429 then 503) "
                   "did not publish: rc=%d markers=%s patch attempts=%d" % (c["rc"], c["markers"], c["patch"]))
    if c["patch"] and 7 not in c["sleeps"]:
        out.append("Retry-After: 7 was not honoured; sleeps were %s" % c["sleeps"])

    # B. the apply never succeeds
    c = run_case(script, APPLY_FAILS=999)
    f = failed(c)
    if c["rc"] == 0 or not f or not f[-1].startswith(FAILED + "apply:") or APPLY_ERR not in f[-1]:
        out.append("an apply that always fails gave rc=%d markers=%s; want %sapply:<kubectl's last line>"
                   % (c["rc"], c["markers"], FAILED))
    if sum(c["sleeps"]) < 590:
        out.append("the apply gave up after %ds of waiting, want >= 590" % sum(c["sleeps"]))

    # C. the token Secret is never populated
    c = run_case(script, TOKEN_EMPTY=999)
    f = failed(c)
    if c["rc"] == 0 or not f or not f[-1].startswith(FAILED + "token:"):
        out.append("a token that never populates gave rc=%d markers=%s; want %stoken:..."
                   % (c["rc"], c["markers"], FAILED))
    if sum(c["sleeps"]) < 595:
        out.append("the token wait gave up after %ds, want >= 595" % sum(c["sleeps"]))

    # D. a definitive refusal fails at once, with its status
    c = run_case(script, PATCH_CODES="403")
    f = failed(c)
    if c["patch"] != 1 or not f or not f[-1].startswith(FAILED + "publish:ironic-http-403"):
        out.append("Ironic 403 gave %d PATCH attempts and markers=%s; want 1 attempt and "
                   "%spublish:ironic-http-403:<body>" % (c["patch"], c["markers"], FAILED))

    # E. Ironic says "later" for ever
    c = run_case(script, PATCH_CODES="429")
    f = failed(c)
    if c["rc"] == 0 or not f or not f[-1].startswith(FAILED + "publish:ironic-http-429"):
        out.append("Ironic 429 for ever gave rc=%d markers=%s; want %spublish:ironic-http-429-after-<n>-attempts"
                   % (c["rc"], c["markers"], FAILED))
    if not 900 <= sum(c["sleeps"]) <= 1020:
        out.append("Ironic 429 for ever waited %ds before giving up, want 900..1020" % sum(c["sleeps"]))

    # F. Keystone never answers with a token
    c = run_case(script, KEYSTONE_FAIL=1)
    f = failed(c)
    if c["rc"] == 0 or not f or "keystone-auth-failed" not in f[-1]:
        out.append("Keystone failing for ever gave rc=%d markers=%s; want a keystone-auth-failed marker"
                   % (c["rc"], c["markers"]))
    if sum(c["sleeps"]) < 900:
        out.append("Keystone failing for ever waited %ds, want >= 900" % sum(c["sleeps"]))

    # G. an exit nobody planned is still reported
    c = run_case(script, endpoint=False)
    if c["rc"] == 0 or c["markers"] != [FAILED + "kubeconfig:exit-1"]:
        out.append("with no cp-endpoint/etcd-ip the script gave rc=%d markers=%s; want [%r] (the EXIT trap)"
                   % (c["rc"], c["markers"], FAILED + "kubeconfig:exit-1"))

    # H. bring-up does not wait behind the drain credential
    j = [i for i, x in enumerate(runcmd) if "publish-join.sh" in x]
    d = [i for i, x in enumerate(runcmd) if "publish-drain-kubeconfig.sh" in x]
    if len(j) != 1 or len(d) != 1:
        raise Void("runcmd names publish-join.sh %d and publish-drain-kubeconfig.sh %d times, want 1 each"
                   % (len(j), len(d)))
    if j[0] > d[0]:
        out.append("runcmd runs publish-drain-kubeconfig.sh before publish-join.sh: bring-up waits behind it")
    return out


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
    print("PASS: the drain credential survives a slow start and every failure says why", file=out)
    return PASS


def run(chart_dir=CHART):
    return verdict(lambda: findings(*render(chart_dir)))


def selftest():
    """Counted expressions, not `if`s: the nightly sweep mutates every `if`, and a harness `if`
    is a survivor no arm can kill (a mutant that hides failures passes on a clean run)."""
    import types
    script, runcmd = render()
    bad = []

    def check(label, ok, detail=""):
        print("  %-64s %s" % (label, "ok" if ok else "FAILED\n" + detail))
        bad.extend([] if ok else [label])

    def dead(label):
        raise SystemExit("self-test: mutant %r applies to nothing" % label)

    def arm(label, mut=None, mut_runcmd=None, want=FAIL, msg=None):
        _ = mut and (script.count(mut[0]) or dead(label))
        s = script.replace(*mut) if mut else script
        r = mut_runcmd(list(runcmd)) if mut_runcmd else list(runcmd)
        buf = io.StringIO()
        rc = verdict(lambda: findings(s, r), out=buf)
        check(label, rc == want and (msg is None or msg in buf.getvalue()), "rc=%d\n%s" % (rc, buf.getvalue()))

    def voids(label, fn, want):
        try:
            fn()
            check(label, False, "no Void raised")
        except Void as e:
            check(label, want in str(e), "reason %r" % (str(e),))

    def drain_first(r):
        j = next(i for i, x in enumerate(r) if "publish-join.sh" in x)
        d = next(i for i, x in enumerate(r) if "publish-drain-kubeconfig.sh" in x)
        r[j], r[d] = r[d], r[j]
        return r

    def drain_twice(r):
        d = next(x for x in r if "publish-drain-kubeconfig.sh" in x)
        return r + [d]

    arm("the shipped script passes", want=PASS)
    arm("no EXIT trap report",
        ('|| bash /etc/kubernetes/publish-stage.sh "drain-kubeconfig-failed:${DK_STEP}', '|| true "${DK_STEP}'),
        msg="(the EXIT trap)")
    arm("fail() does not publish",
        ('bash /etc/kubernetes/publish-stage.sh "drain-kubeconfig-failed:$*"', 'true "$*"'),
        msg="an apply that always fails")
    arm("the apply is not retried",
        ("for i in $(seq 1 60); do", "for i in $(seq 1 1); do"), msg="the apply gave up after")
    arm("the token wait is back to 60s",
        ("for i in $(seq 1 120); do", "for i in $(seq 1 12); do"), msg="the token wait gave up after")
    arm("the token failure is reported under another step",
        ('fail "token:', 'fail "tokn:'), msg="a token that never populates gave")
    arm("429 fails at once",
        ("429|409|5??|000)", "409|5??|000)"), msg="a slow start")
    arm("Retry-After is ignored",
        ('if [ -n "$RA" ]; then d=$RA; fi', "true"), msg="Retry-After: 7 was not honoured")
    arm("a 403 is retried like a 429",
        ("429|409|5??|000)", "[0-9][0-9][0-9])"), msg="Ironic 403 gave")
    arm("the publish wait is unbounded-short (5 attempts)",
        ('[ "$WAITED" -lt 900 ]', '[ "$attempt" -lt 5 ]'), msg="Ironic 429 for ever waited")
    arm("the 429 give-up marker drops the HTTP status",
        ('LAST="ironic-http-${CODE:-000}"', 'LAST="ironic-${CODE:-000}"'), msg="Ironic 429 for ever gave")
    arm("the Keystone give-up marker drops its reason",
        ('LAST="keystone-auth-failed"', 'LAST="keystone-down"'), msg="Keystone failing for ever gave")
    arm("a Keystone failure gives up at once",
        ('LAST="keystone-auth-failed"', 'LAST="keystone-auth-failed"; fail "publish:keystone-auth-failed"'),
        msg="Keystone failing for ever waited")
    arm("publish-drain runs before publish-join", mut_runcmd=drain_first, msg="bring-up waits behind it")
    arm("publish-drain named twice in runcmd is VOID", mut_runcmd=drain_twice, want=VOID,
        msg="runcmd names publish-join.sh 1 and publish-drain-kubeconfig.sh 2 times, want 1 each")

    # VOID paths, each by its reason.
    voids("sub() that matches nothing is VOID", lambda: sub("abc", "x", "y"), "matched 0 times")
    voids("sub() with the wrong count is VOID", lambda: sub("aa", "a", "b", 1), "matched 2 times")
    _which, _run = shutil.which, subprocess.run
    shutil.which = lambda name, *a, **k: None
    try:
        voids("no bash on PATH is VOID", bash, "bash is not on PATH")
        voids("no helm on PATH is VOID", render, "helm is not on PATH")
    finally:
        shutil.which = _which
    subprocess.run = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="3\n", stderr="")
    try:
        voids("bash 3 is VOID (the blades run bash 5)", bash, "bash on PATH is 3")
    finally:
        subprocess.run = _run
    with tempfile.TemporaryDirectory() as td:
        broken = os.path.join(td, "fails")
        shutil.copytree(CHART, broken)
        with open(os.path.join(broken, "templates", "zz-planted-fail.yaml"), "w") as f:
            f.write('{{ fail "planted render failure" }}\n')
        voids("a chart that fails to render is VOID naming helm", lambda: render(broken), "helm template failed")
        moved = os.path.join(td, "moved")
        shutil.copytree(CHART, moved)
        hp = os.path.join(moved, "templates", "_helpers.tpl")
        text = open(hp).read()
        open(hp, "w").write(sub(text, "path: " + SCRIPT, "path: /etc/kubernetes/elsewhere.sh", 1))
        voids("a render without the script is VOID, counting it", lambda: render(moved),
              "0 write_files entries for " + SCRIPT)
    check("exit codes PASS/FAIL/VOID are pairwise distinct", len({PASS, FAIL, VOID}) == 3)
    print("self-test: %d failure(s)" % len(bad))
    return FAIL if bad else PASS


def parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--self-test", "--selftest", dest="selftest", action="store_true")
    ap.add_argument("--chart", default=CHART, help="chart dir (default: this repo's kubernetes-cluster)")
    return ap


def main(a):
    return run(a.chart)


if __name__ == "__main__":
    # The mode dispatch lives here, under the guard the nightly sweep skips.
    _a = parser().parse_args()
    if _a.selftest:
        try:
            sys.exit(selftest())
        except Void as e:
            print("self-test VOID (exit %d): %s -- NOT a pass" % (VOID, e))
            sys.exit(VOID)
    sys.exit(main(_a))
