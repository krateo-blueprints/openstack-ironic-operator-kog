#!/usr/bin/env python3
"""kubernetes-cluster's configurationRef.namespace is either the one used, or refused.

THE GAP (kubernetes-cluster up to 0.17.14). `configurationRef` was passed to every
BaremetalHost child with toYaml. baremetal-host ignores its `namespace`: the generated
resources always point at the Ironic endpoint configuration in their OWN namespace
(nodeNamespace, which kubernetes-cluster sets to lifecycleNamespace). So a value naming
another namespace was silently ignored, and the default `openstack` was right only for a
composition that happened to live there.

0.17.15: the helper `kubernetes-cluster.configurationRef` refuses a namespace that differs
from lifecycleNamespace (or the release namespace when that is empty), renders the
namespace actually used, and is called by every lifecycle template and by validate.yaml,
so the refusal happens even when no BaremetalHost renders. The default is empty.

WHAT IS TESTED IS WHAT SHIPS.
  accepted   the REAL chart is rendered with `helm template --namespace` and the helper's
             output is read through a probe ConfigMap: the name, and the namespace used.
  refused    rendered WITHOUT the probe, so only validate.yaml can refuse; the render must
             fail with the chart's own message, not merely fail.
  call sites every `configurationRef:` a lifecycle template writes comes from the helper, and
             no template passes .Values.configurationRef through on its own.

SELF-TEST FIRST: mutants that put back each old behaviour must each FAIL, by message.

THREE OUTCOMES, DISTINCT EXIT CODES, VOID EVALUATED FIRST
  0  PASS
  1  FAIL  -- a finding
  3  VOID  -- could not measure (helm or PyYAML missing, an accepted render failing for
             another reason, the probe not in the render). NOT a pass.
"""
import argparse
import glob
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("check-configuration-ref: PyYAML missing -- VOID, NOT a pass", file=sys.stderr)
    sys.exit(3)

PASS, FAIL, VOID = 0, 1, 3
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHART = os.path.join(REPO, "charts", "kubernetes-cluster")
PROBE_NAME = "configuration-ref-probe"
PROBE = """---
apiVersion: v1
kind: ConfigMap
metadata:
  name: %s
data:
  ref: |
    {{- include "kubernetes-cluster.configurationRef" . | nindent 4 }}
""" % PROBE_NAME
REFUSAL = "configurationRef.namespace differs from the namespace the blades' resources are created in"
BASE = ("controlPlane.nodes[0].nodeName=a",
        "ironicAuth.authUrl=http://192.0.2.1:5000", "ironicAuth.ironicUrl=http://192.0.2.1:6385",
        "ironicAuth.username=u", "ironicAuth.password=p")
# (label, release namespace, extra --set values, the reference the children must get)
ACCEPTED = (
    ("the default, in openstack", "openstack", (), {"name": "ironic-endpoint", "namespace": "openstack"}),
    ("the default, in another namespace", "tenant-a", (), {"name": "ironic-endpoint", "namespace": "tenant-a"}),
    ("the release namespace named", "openstack", ("configurationRef.namespace=openstack",),
     {"name": "ironic-endpoint", "namespace": "openstack"}),
    ("lifecycleNamespace named", "tenant-a", ("lifecycleNamespace=blades", "configurationRef.namespace=blades"),
     {"name": "ironic-endpoint", "namespace": "blades"}),
    ("lifecycleNamespace, namespace empty", "tenant-a", ("lifecycleNamespace=blades", "configurationRef.name=other"),
     {"name": "other", "namespace": "blades"}),
)
# (label, release namespace, extra --set values)
REFUSED = (
    ("another namespace", "tenant-a", ("configurationRef.namespace=openstack",)),
    ("the release namespace while lifecycleNamespace differs", "tenant-a",
     ("lifecycleNamespace=blades", "configurationRef.namespace=tenant-a")),
)
LIFECYCLE = "lifecycle-*.yaml"
HELPER_CALL = 'include "kubernetes-cluster.configurationRef"'


class Void(Exception):
    """The screen could not form an opinion. NOT a pass."""


def void(reason):
    raise Void(reason)


def stop(reason):
    raise SystemExit(reason)


def render(ns, sets, chart_dir, probe):
    """-> (rc, stdout, stderr) of `helm template` on a copy of the chart."""
    _ = shutil.which("helm") or void("helm is not on PATH; the chart cannot be rendered")
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "chart")
        shutil.copytree(chart_dir, dst)
        with open(os.path.join(dst, "templates", "zz-configuration-ref-probe.yaml"), "w") as f:
            f.write(PROBE if probe else "")
        cmd = ["helm", "template", "probe", dst, "--namespace", ns] + [
            a for kv in BASE + tuple(sets) for a in ("--set", kv)]
        r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


def accepted_ref(ns, sets, chart_dir=CHART):
    """The reference the children get, read from the probe. VOID unless the render succeeds
    or fails with the chart's own refusal (that one is a finding, reported by the caller)."""
    rc, out, err = render(ns, sets, chart_dir, probe=True)
    _ = rc == 0 or REFUSAL in err or void("helm template failed: %s" % err.strip()[:300])
    docs = [d for d in yaml.safe_load_all(out) if isinstance(d, dict)] if rc == 0 else []
    hits = [d for d in docs if (d.get("metadata") or {}).get("name") == PROBE_NAME]
    _ = rc != 0 or len(hits) == 1 or void("%d probe ConfigMaps in the render, want 1" % len(hits))
    return (yaml.safe_load(hits[0]["data"]["ref"]) or {}) if rc == 0 else None


def call_sites(chart_dir=CHART):
    out = []
    files = sorted(glob.glob(os.path.join(chart_dir, "templates", LIFECYCLE)))
    _ = files or void("no %s templates under %s" % (LIFECYCLE, chart_dir))
    for p in files:
        text = open(p).read()
        name = os.path.basename(p)
        keys = len(re.findall(r"(?m)^  configurationRef:\s*$", text))
        calls = text.count(HELPER_CALL)
        out.extend([] if keys == calls else
                   ["%s writes configurationRef %d time(s) but calls the helper %d time(s)" % (name, keys, calls)])
    every = sorted(glob.glob(os.path.join(chart_dir, "templates", "*")))
    passthrough = [os.path.basename(p) for p in every if ".Values.configurationRef" in open(p).read()
                   and not p.endswith("_helpers.tpl")]
    out.extend(["%s reads .Values.configurationRef itself instead of through the helper" % n for n in passthrough])
    return out


def findings(chart_dir=CHART):
    out = call_sites(chart_dir)
    for label, ns, sets, want in ACCEPTED:
        got = accepted_ref(ns, sets, chart_dir)
        out.extend([] if got == want else
                   ["%s (release namespace %s): the children get %s, want %s" % (label, ns, got or "a refusal", want)])
    for label, ns, sets in REFUSED:
        rc, _out, err = render(ns, sets, chart_dir, probe=False)
        out.extend([] if rc != 0 and REFUSAL in err else
                   ["%s (release namespace %s): rendered with rc=%d instead of the chart's refusal%s"
                    % (label, ns, rc, (": " + err.strip()[:200]) if err.strip() else "")])
    return out


def verdict(fn, out=sys.stdout):
    try:
        f = fn()
    except Void as e:                                   # VOID FIRST
        print("VOID (exit %d): %s -- this is NOT a pass." % (VOID, e), file=out)
        return VOID
    _ = [print("FAIL: " + x, file=out) for x in f]
    _ = f or print("PASS: configurationRef.namespace is the namespace used, or refused", file=out)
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
    arm("a differing namespace is accepted again",
        [(tpl, "{{- if and $ref.namespace (ne (toString $ref.namespace) $ns) -}}", "{{- if false -}}")],
        msg="another namespace (release namespace tenant-a): rendered with rc=0")
    arm("the check runs only where a BaremetalHost renders",
        [(os.path.join("templates", "validate.yaml"), '{{- $_ := include "kubernetes-cluster.configurationRef" . -}}', "")],
        msg="instead of the chart's refusal")
    arm("the default is openstack again",
        [("values.yaml", 'name: ironic-endpoint\n  namespace: ""', "name: ironic-endpoint\n  namespace: openstack")],
        msg="the default, in another namespace (release namespace tenant-a): the children get a refusal")
    arm("the check compares the release namespace, not lifecycleNamespace",
        [(tpl, '{{- $ns := include "kubernetes-cluster.lifecycleNamespace" . -}}\n{{- if and $ref.namespace',
          "{{- $ns := .Release.Namespace -}}\n{{- if and $ref.namespace")],
        msg="lifecycleNamespace named")
    arm("the children get the user's value, not the namespace used",
        [(tpl, "namespace: {{ $ns | quote }}\n{{- end -}}", "namespace: {{ $ref.namespace | quote }}\n{{- end -}}")],
        msg="the default, in openstack")
    arm("a call site passes the value through again",
        [(os.path.join("templates", "lifecycle-workers.yaml"), '{{- include "kubernetes-cluster.configurationRef" $ | nindent 4 }}',
          "{{- toYaml $.Values.configurationRef | nindent 4 }}")],
        msg="lifecycle-workers.yaml writes configurationRef 3 time(s) but calls the helper 0 time(s)")

    _which, _run = shutil.which, subprocess.run
    shutil.which = lambda name, *a, **k: None
    try:
        voids("no helm on PATH is VOID", lambda: accepted_ref("openstack", ()), "helm is not on PATH")
    finally:
        shutil.which = _which
    subprocess.run = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr="")
    try:
        voids("a render with no probe ConfigMap is VOID", lambda: accepted_ref("openstack", ()),
              "0 probe ConfigMaps in the render")
    finally:
        subprocess.run = _run
    with tempfile.TemporaryDirectory() as td:
        broken = os.path.join(td, "fails")
        shutil.copytree(CHART, broken)
        with open(os.path.join(broken, "templates", "zz-planted-fail.yaml"), "w") as f:
            f.write('{{ fail "planted render failure" }}\n')
        voids("an accepted render failing for another reason is VOID", lambda: accepted_ref("openstack", (), broken),
              "helm template failed")
        empty = os.path.join(td, "empty")
        os.makedirs(os.path.join(empty, "templates"))
        voids("a chart with no lifecycle templates is VOID", lambda: call_sites(empty), "no lifecycle-*.yaml templates")
    print("check-configuration-ref self-test: %d arm(s) failed" % len(bad))
    return FAIL if bad else PASS


def main(a):
    return selftest() if a.self_test else verdict(lambda: findings(a.chart))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--self-test", "--selftest", dest="self_test", action="store_true",
                    help="prove the screen can fail, then exit")
    ap.add_argument("--chart", default=CHART, help=argparse.SUPPRESS)
    sys.exit(main(ap.parse_args()))
