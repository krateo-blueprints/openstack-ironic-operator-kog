#!/usr/bin/env python3
"""Print the drain identity the bootstrap control plane would create, from the chart itself.

In a lab the drain credential is minted on the bootstrap CP by publish-drain-kubeconfig.sh:
a ServiceAccount, a ClusterRole scoped to what `kubectl drain` needs, a binding and a
long-lived token Secret, all inside one `<<EOT ... EOT` heredoc. The drain
gate used kind's ADMIN kubeconfig instead, so no missing verb in that ClusterRole could ever
fail it; the first real drain (lab run 2026-12-23) failed on exactly that.

WHAT IS TESTED IS WHAT SHIPS: this renders the real `kubernetes-cluster.cpUserData` helper
with `helm template` and the gate's own values file (a probe template includes it into a
ConfigMap; no chart file is edited), takes the script's heredoc and its SA_NAME / SA_NS
assignments, and prints the manifest with those two substituted.

Usage: drain-identity.py CHART_DIR VALUES_FILE NAMESPACE > drain-identity.yaml
NAMESPACE is the one the gate installs the chart into: the render must match that install
(kubernetes-cluster 0.17.15+ refuses a configurationRef.namespace that is not the release's).
Exit 0 with the manifest on stdout, or 2 (VOID, same code as run.sh) on stderr.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

SCRIPT = "/etc/kubernetes/publish-drain-kubeconfig.sh"
PROBE_NAME = "drain-identity-probe"
PROBE = """---
apiVersion: v1
kind: ConfigMap
metadata:
  name: %s
data:
  userdata: |
    {{- include "kubernetes-cluster.cpUserData" . | nindent 4 }}
""" % PROBE_NAME
WANT_KINDS = {"ServiceAccount", "ClusterRole", "ClusterRoleBinding", "Secret"}


def void(msg):
    print("VOID: drain-identity: %s" % msg, file=sys.stderr)
    sys.exit(2)


def one(pattern, text, what):
    m = re.findall(pattern, text, re.M)
    if len(m) != 1:
        void("%s matched %d times in %s, want 1" % (what, len(m), SCRIPT))
    return m[0]


def main():
    if len(sys.argv) != 4:
        void("usage: drain-identity.py CHART_DIR VALUES_FILE NAMESPACE")
    chart, values, namespace = sys.argv[1], sys.argv[2], sys.argv[3]
    try:
        import yaml
    except ImportError:
        void("PyYAML is missing")
    if shutil.which("helm") is None:
        void("helm is not on PATH")
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "chart")
        shutil.copytree(chart, dst)
        with open(os.path.join(dst, "templates", "zz-drain-identity-probe.yaml"), "w") as f:
            f.write(PROBE)
        r = subprocess.run(["helm", "template", "probe", dst, "-f", values, "--namespace", namespace],
                           capture_output=True, text=True)
    if r.returncode != 0:
        void("helm template failed: %s" % r.stderr.strip()[:300])
    content = None
    for d in yaml.safe_load_all(r.stdout):
        if isinstance(d, dict) and (d.get("metadata") or {}).get("name") == PROBE_NAME:
            cc = yaml.safe_load(d["data"]["userdata"]) or {}
            hits = [w["content"] for w in cc.get("write_files") or [] if w.get("path") == SCRIPT]
            if len(hits) != 1:
                void("%d write_files entries for %s, want 1" % (len(hits), SCRIPT))
            content = hits[0]
    if content is None:
        void("the probe ConfigMap is not in the render")

    sa_ns = one(r'^SA_NS=(\S+)$', content, "SA_NS=")
    sa_name = one(r'^SA_NAME=(\S+)$', content, "SA_NAME=").strip('"\'')
    # <= 0.17.9 piped the heredoc into `kubectl apply -f -`; 0.17.10 writes it to a file and
    # applies that in a retry loop. Both forms, because the CI controls render older charts.
    m = re.findall(r'^(?:kubectl apply -f - |cat > \S+ )<<EOT\n(.*?)^EOT$', content, re.M | re.S)
    if len(m) != 1:
        void("the identity manifest heredoc matched %d times, want 1" % len(m))
    body = m[0]
    for var, val in (("${SA_NAME}", sa_name), ("${SA_NS}", sa_ns)):
        if var not in body:
            void("%s does not occur in the heredoc" % var)
        body = body.replace(var, val)
    left = re.findall(r'\$\{?[A-Za-z_]', body)
    if left:
        void("unsubstituted shell variables remain in the heredoc: %s" % sorted(set(left)))

    kinds = {d.get("kind") for d in yaml.safe_load_all(body) if isinstance(d, dict)}
    if kinds != WANT_KINDS:
        void("the heredoc declares %s, want %s" % (sorted(kinds), sorted(WANT_KINDS)))
    sys.stdout.write(body)


if __name__ == "__main__":
    main()
