#!/usr/bin/env python3
"""Every package, tool and image source the blades fetch from must be overridable (#282).

THE GAP (kubernetes-cluster up to 0.17.13). The three userData builders hard-coded where a
blade fetches from: the Kubernetes and containerd apt repositories, Helm and the Cilium chart
repository, the hydrophone release assets and the kube-vip image. A network that cannot reach
them, air-gapped included, had no way to point the blades at a mirror, and kubeadm's own
images (registry.k8s.io) had no mirror path at all.

0.17.14: `sources.*` and `kubeVip.image` replace every literal, with the upstream addresses as
defaults, and `sources.registryMirrors` writes one containerd hosts.toml per registry, so
every image the blades pull can come from a mirror while image names stay upstream.

WHAT IS TESTED IS WHAT SHIPS. This renders the REAL `cpUserData`, `cpReplicaUserData` and
`workerUserData` helpers with `helm template` (a probe template includes them into
ConfigMaps; no chart file is modified) and reads every URL in what the blades run:

  default    with no `sources` set, each builder fetches from EXACTLY today's upstream
             URLs, so an upgrade changes nothing for a cluster that sets nothing.
  overridden with every source pointed at a mirror, no URL is left whose host is not the
             mirror or an address the operator typed (the Ironic endpoint, the cluster
             endpoint) or a runtime shell expansion. This is a census, not a list of known
             hosts: a NEW hard-coded download anywhere in the three builders fails it.
  mirrors    the rendered hosts.toml files parse as TOML and carry the right server, hosts
             in order and override_path; the config_path guard is executed against a
             config that names /etc/containerd/certs.d (must pass) and one that does not
             (must stop the install); duplicate or incomplete entries fail the render.
  schema     a source URL carrying a quote is refused by the chart's values schema.

SELF-TEST FIRST: mutants of the chart that put back each hard-coded source, or break each
mirror property, must each FAIL, by message.

THREE OUTCOMES, DISTINCT EXIT CODES, VOID EVALUATED FIRST
  0  PASS
  1  FAIL  -- a finding
  3  VOID  -- could not measure (helm, bash or PyYAML missing, a probe ConfigMap or the
             install script not in the render). NOT a pass.
"""
import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import tomllib
    import yaml
except ImportError as e:
    print("check-sources-overridable: %s -- VOID, NOT a pass" % e, file=sys.stderr)
    sys.exit(3)

PASS, FAIL, VOID = 0, 1, 3
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHART = os.path.join(REPO, "charts", "kubernetes-cluster")
HELPERS = ("cpUserData", "cpReplicaUserData", "workerUserData")
PROBE_NAME = "sources-probe"
PROBE = """{{- range $h := list "cpUserData" "cpReplicaUserData" "workerUserData" }}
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

# An HA cluster with the conformance runner, so every builder and every fetch is rendered.
TYPED = ("10.20.30.100", "192.0.2.1")      # hosts the operator typed below, not sources
BASE = ("controlPlane.endpoint=10.20.30.100:6443",
        "controlPlane.nodes[0].nodeName=a", "controlPlane.nodes[1].nodeName=b",
        "ironicAuth.authUrl=http://192.0.2.1:5000", "ironicAuth.ironicUrl=http://192.0.2.1:6385",
        "ironicAuth.username=u", "ironicAuth.password=p", "conformance.install=true")
MIRROR = "mirror.invalid"
SOURCES = ("kubernetesApt", "containerdApt", "helm", "ciliumCharts", "hydrophone")
OVERRIDES = tuple("sources.%s=https://%s/%s" % (k, MIRROR, k) for k in SOURCES) + (
    "sources.containerdAptSuite=bookworm",
    "kubeVip.image=%s/kube-vip:v0.0.0" % MIRROR,
    "cni.manifestUrl=https://%s/flannel.yml" % MIRROR)
KUBE_VIP_DEFAULT = "ghcr.io/kube-vip/kube-vip:v0.8.7"

# Today's upstream URLs, per builder, as the default render must still fetch them.
APT = {"https://pkgs.k8s.io/core:/stable:/v1.36/deb/", "https://download.docker.com/linux/debian"}
DEFAULT_URLS = {
    "cpUserData": APT | {"https://get.helm.sh/helm-${HELM_VER}-linux-amd64.tar.gz",
                         "https://helm.cilium.io/",
                         "https://github.com/kubernetes-sigs/hydrophone/releases/download/${VER}"},
    "cpReplicaUserData": APT,
    "workerUserData": APT,
}
MIRRORS = [
    {"registry": "registry.k8s.io", "url": "https://m1.invalid"},
    {"registry": "docker.io", "url": "https://m2.invalid/v2/proxy", "overridePath": True},
    {"registry": "registry.k8s.io", "url": "https://m3.invalid"},
]
WANT_HOSTS_TOML = {
    "registry.k8s.io": {"server": "https://registry.k8s.io",
                        "host": {"https://m1.invalid": {"capabilities": ["pull", "resolve"]},
                                 "https://m3.invalid": {"capabilities": ["pull", "resolve"]}}},
    "docker.io": {"server": "https://registry-1.docker.io",
                  "host": {"https://m2.invalid/v2/proxy": {"capabilities": ["pull", "resolve"],
                                                           "override_path": True}}},
}
URL_RE = re.compile(r"https?://[^\s\"'<>)]+")
HOSTS_TOML_RE = re.compile(r"cat > /etc/containerd/certs\.d/(\S+)/hosts\.toml <<'EOF'\n(.*?)\nEOF\n", re.S)
GUARD_RE = re.compile(r"^# #282: registry mirrors from sources\.registryMirrors\.\n.*?^}\n", re.S | re.M)
# What `containerd config default` emits around config_path, as measured on containerd.io 2.4.3:
# two EMPTY config_path keys (CRI images registry, transfer plugin) and an unrelated plugin_config_path.
CONTAINERD_DEFAULT = """[plugins.'io.containerd.cri.v1.images'.registry]
      config_path = ''
  [plugins.'io.containerd.nri.v1.nri']
    plugin_config_path = '/etc/nri/conf.d'
  [plugins.'io.containerd.transfer.v1.local']
    config_path = ''
"""
CONTAINERD_SET = CONTAINERD_DEFAULT.replace("config_path = ''", "config_path = '/etc/containerd/certs.d'")
CONFIG = "/etc/containerd/config.toml"


class Void(Exception):
    """The screen could not form an opinion. NOT a pass."""


def void(reason):
    raise Void(reason)


def stop(reason):
    raise SystemExit(reason)


def helm_template(sets=(), set_json=(), chart_dir=CHART):
    """(returncode, stdout, stderr) of `helm template` on a chart copy carrying the probe."""
    _ = shutil.which("helm") or void("helm is not on PATH; the chart cannot be rendered")
    with tempfile.TemporaryDirectory() as td:
        dst = os.path.join(td, "chart")
        shutil.copytree(chart_dir, dst)
        with open(os.path.join(dst, "templates", "zz-sources-probe.yaml"), "w") as f:
            f.write(PROBE)
        cmd = ["helm", "template", "probe", dst]
        cmd += [a for kv in sets for a in ("--set", kv)]
        cmd += [a for kv in set_json for a in ("--set-json", kv)]
        r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode, r.stdout, r.stderr


def render(sets=(), set_json=(), chart_dir=CHART):
    """{helper: [every write_files content and runcmd entry, as text]}."""
    rc, out, err = helm_template(sets, set_json, chart_dir)
    _ = rc == 0 or void("helm template failed: %s" % err.strip()[:300])
    docs = {(d.get("metadata") or {}).get("name"): d for d in yaml.safe_load_all(out) if isinstance(d, dict)}
    got = {}
    for h in HELPERS:
        d = docs.get("%s-%s" % (PROBE_NAME, h.lower()))
        _ = d or void("the probe ConfigMap for %s is not in the render" % h)
        cc = yaml.safe_load(d["data"]["userdata"]) or {}
        got[h] = [w.get("content") or "" for w in cc.get("write_files") or []] + \
                 [c if isinstance(c, str) else " ".join(c) for c in cc.get("runcmd") or []]
    return got


def live_lines(texts):
    """Lines a blade acts on: not comments, not a systemd Documentation= pointer."""
    return [ln for t in texts for ln in t.splitlines()
            if not ln.lstrip().startswith("#") and not ln.lstrip().startswith("Documentation=")]


def host(url):
    return re.split(r"[/:]", url.split("://", 1)[1], 1)[0]


def urls(texts):
    """Literal fetch URLs: not a runtime shell expansion, not an address the operator typed."""
    return {u for ln in live_lines(texts) for u in URL_RE.findall(ln)
            if host(u) and not host(u).startswith("$") and host(u) not in TYPED}


def foreign_hosts(texts):
    """Hosts of literal fetch URLs other than the mirror."""
    return sorted({host(u) for u in urls(texts)} - {MIRROR})


def images(texts):
    return sorted({m.group(1) for ln in live_lines(texts) for m in [re.match(r"\s*image:\s*(\S+)", ln)] if m})


def install_script(texts, helper):
    hits = [t for t in texts if "containerd config default" in t]
    _ = len(hits) == 1 or void("%s has %d scripts writing the containerd config, want 1" % (helper, len(hits)))
    return hits[0]


def run_guard(guard, config_text):
    """(rc, output, config afterwards) of the rendered config_path block, run on a file of our own."""
    b = shutil.which("bash")
    _ = b or void("bash is not on PATH; the guard cannot be executed")
    n = guard.count(CONFIG)
    _ = n >= 1 or void("the guard names %s %d times" % (CONFIG, n))
    with tempfile.TemporaryDirectory() as td:
        cfg = os.path.join(td, "config.toml")
        with open(cfg, "w") as f:
            f.write(config_text)
        r = subprocess.run([b, "-c", guard.replace(CONFIG, cfg) + "\necho GUARD-PASSED\n"],
                           capture_output=True, text=True)
        after = open(cfg).read()
    return r.returncode, r.stdout + r.stderr, after


def findings(chart_dir=CHART):
    out = []

    # default: exactly today's upstream URLs, and today's kube-vip image
    d = render(BASE, chart_dir=chart_dir)
    out.extend("default render of %s fetches %s, want exactly %s" % (h, sorted(urls(d[h])), sorted(DEFAULT_URLS[h]))
               for h in HELPERS if urls(d[h]) != DEFAULT_URLS[h])
    out.extend("default render of %s runs kube-vip %s, want [%s]" % (h, images(d[h]), KUBE_VIP_DEFAULT)
               for h in ("cpUserData", "cpReplicaUserData") if images(d[h]) != [KUBE_VIP_DEFAULT])
    out.extend("default render of %s writes registry mirror config with none set" % h
               for h in HELPERS if "certs.d" in "".join(d[h]))

    # overridden, with both CNI paths: no foreign host anywhere, and every override is used
    used = set()
    for cni in ("cilium", "flannel"):
        o = render(BASE + OVERRIDES + ("cni.install=%s" % cni,), chart_dir=chart_dir)
        used |= urls(sum(o.values(), []))
        out.extend("with every source overridden (cni %s), %s still fetches from %s"
                   % (cni, h, foreign_hosts(o[h])) for h in HELPERS if foreign_hosts(o[h]))
        out.extend("with every source overridden (cni %s), %s runs kube-vip %s"
                   % (cni, h, images(o[h])) for h in ("cpUserData", "cpReplicaUserData")
                   if images(o[h]) != ["%s/kube-vip:v0.0.0" % MIRROR])
        out.extend("with every source overridden, %s does not read the containerd repository for "
                   "suite bookworm" % h for h in HELPERS
                   if not any(" bookworm stable" in ln for ln in live_lines(o[h])))
    out.extend("sources.%s is set but nothing the blades run uses it" % k
               for k in SOURCES if not any(u.startswith("https://%s/%s" % (MIRROR, k)) for u in used))

    # mirrors: hosts.toml content, per builder
    m = render(BASE, ("sources.registryMirrors=" + json.dumps(MIRRORS),), chart_dir=chart_dir)
    for h in HELPERS:
        script = install_script(m[h], h)
        files = {reg: body for reg, body in HOSTS_TOML_RE.findall(script)}
        parsed = {}
        for reg, body in files.items():
            try:
                parsed[reg] = tomllib.loads(body)
            except tomllib.TOMLDecodeError as e:
                out.append("%s writes a hosts.toml for %s that is not TOML: %s" % (h, reg, e))
        out.extend(["%s writes hosts.toml %s, want %s" % (h, parsed, WANT_HOSTS_TOML)]
                   if parsed != WANT_HOSTS_TOML or [list(p["host"]) for p in parsed.values()]
                   != [list(w["host"]) for w in WANT_HOSTS_TOML.values()] else [])
        guards = GUARD_RE.findall(script)
        out.extend([] if len(guards) == 1 else
                   ["%s carries %d config_path guards, want 1" % (h, len(guards))])
        for g in guards[:1]:
            rc, said, after = run_guard(g, CONTAINERD_DEFAULT)
            out.extend([] if rc == 0 and "GUARD-PASSED" in said else
                       ["%s: the config_path block stops an install on containerd's default config "
                        "(rc=%d): %s" % (h, rc, said.strip()[:200])])
            out.extend([] if after == CONTAINERD_SET else
                       ["%s: the config_path block leaves containerd's config as %r, want %r" % (h, after, CONTAINERD_SET)])
            rc, said, after = run_guard(g, "[plugins.'io.containerd.cri.v1.images'.registry]\n")
            out.extend([] if rc != 0 and "mirrors would be ignored" in said else
                       ["%s: the config_path block lets an install through whose config has no "
                        "config_path at all (rc=%d)" % (h, rc)])

    # entries the render must refuse, each for its own reason
    bad = (("a mirror listed twice for one registry",
            [MIRRORS[0], dict(MIRRORS[0])], "lists the same url twice for one registry"),
           ("a mirror with no url", [{"registry": "registry.k8s.io"}], "missing property 'url'"))
    for label, entries, why in bad:
        rc, _out, err = helm_template(BASE, ("sources.registryMirrors=" + json.dumps(entries),), chart_dir)
        out.extend([] if rc != 0 and why in err else
                   ["%s was not refused for its reason (rc=%d, want %r): %s" % (label, rc, why, err.strip()[:200])])
    rc, _out, err = helm_template(BASE + ('sources.helm=https://a"b',), (), chart_dir)
    out.extend([] if rc != 0 and "sources" in err and "pattern" in err.lower() else
               ["a source URL with a quote was not refused by the values schema (rc=%d): %s" % (rc, err.strip()[:200])])
    return out


def verdict(fn, out=sys.stdout):
    try:
        f = fn()
    except Void as e:                                   # VOID FIRST
        print("VOID (exit %d): %s -- this is NOT a pass." % (VOID, e), file=out)
        return VOID
    _ = [print("FAIL: " + x, file=out) for x in f]
    _ = f or print("PASS: every source the blades fetch from is overridable, and the defaults are upstream's",
                   file=out)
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
            for rel, old, new, count in muts:
                p = os.path.join(dst, rel)
                text = open(p).read()
                _ = text.count(old) >= 1 or stop("self-test: mutant %r applies to nothing (%r)" % (label, old))
                with open(p, "w") as f:
                    f.write(text.replace(old, new, count))
            buf = io.StringIO()
            rc = verdict(lambda: findings(dst), out=buf)
        check(label, rc == want and (msg is None or msg in buf.getvalue()), "rc=%d\n%s" % (rc, buf.getvalue()))

    def voids(label, fn, want):
        try:
            fn()
            check(label, False, "no Void raised")
        except Void as e:
            check(label, want in str(e), "reason %r" % (str(e),))

    src = lambda k: '{{ trimSuffix "/" (include "kubernetes-cluster.source" (list . "%s")) }}' % k
    arm("the shipped chart passes", want=PASS)
    arm("helm is fetched from a hard-coded address again",
        [(tpl, src("helm"), "https://get.helm.sh", 1)], msg="still fetches from ['get.helm.sh']")
    arm("one apt line ignores sources.kubernetesApt",
        [(tpl, src("kubernetesApt"), "https://pkgs.k8s.io/core:/stable:", 1)],
        msg="cpUserData still fetches from ['pkgs.k8s.io']")
    arm("a new hard-coded download appears",
        [(tpl, "      apt-get update\n", "      apt-get update\n      curl -fsSL https://example.org/x -o /tmp/x\n", 1)],
        msg="still fetches from ['example.org']")
    arm("the cilium chart repository is hard-coded again",
        [(tpl, '(list . "ciliumCharts")', '(list . "helm")', 1)], msg="sources.ciliumCharts is set but nothing")
    arm("the containerd suite is fixed again",
        [(tpl, '{{ include "kubernetes-cluster.source" (list . "containerdAptSuite") }}', "trixie", 3)],
        msg="suite bookworm")
    arm("a default moves",
        [(tpl, '"helm" "https://get.helm.sh"', '"helm" "https://get.helm.sh/mirror"', 1)],
        msg="default render of cpUserData fetches")
    arm("kube-vip's image is hard-coded again",
        [(tpl, '{{ include "kubernetes-cluster.kubeVipImage" . }}', KUBE_VIP_DEFAULT, 1)],
        msg="runs kube-vip ['ghcr.io/kube-vip/kube-vip:v0.8.7']")
    arm("kube-vip's default image moves",
        [(tpl, 'default "ghcr.io/kube-vip/kube-vip:v0.8.7"', 'default "ghcr.io/kube-vip/kube-vip:v0.8.8"', 1)],
        msg="default render of cpUserData runs kube-vip")
    arm("mirror config is written with no mirror set",
        [(tpl, "{{- if (default (dict) .Values.sources).registryMirrors }}", "{{- if true }}", 1)],
        msg="writes registry mirror config with none set")
    arm("the worker gets no mirrors",
        [(tpl, '{{- include "kubernetes-cluster.containerdMirrors" . | nindent 6 }}', "", 3)],
        msg="workerUserData writes hosts.toml {}")
    arm("override_path is dropped",
        [(tpl, "  override_path = true\n", "", 1)], msg="writes hosts.toml")
    arm("docker.io loses its registry-1 server",
        [(tpl, '{{ if eq $reg "docker.io" }}https://registry-1.docker.io{{ else }}', "{{ if false }}{{ else }}", 1)],
        msg="writes hosts.toml")
    arm("mirrors are written in reverse order",
        [(tpl, "{{- $_ := set $byRegistry $reg (append (get $byRegistry $reg) $m) -}}",
          "{{- $_ := set $byRegistry $reg (prepend (get $byRegistry $reg) $m) -}}", 1)],
        msg="writes hosts.toml")
    arm("config_path is no longer set",
        [(tpl, "sed -i -E \"s|^([[:space:]]*)config_path = .*|\\1config_path = '/etc/containerd/certs.d'|\" /etc/containerd/config.toml\n", "", 1)],
        msg="stops an install on containerd's default config")
    arm("config_path is set somewhere else",
        [(tpl, "|\\1config_path = '/etc/containerd/certs.d'|", "|\\1config_path = '/etc/containerd/certs.d:/etc/docker/certs.d'|", 1)],
        msg="stops an install on containerd's default config")
    arm("the sed also rewrites plugin_config_path",
        [(tpl, "s|^([[:space:]]*)config_path = .*|", "s|config_path = .*|", 1)],
        msg="leaves containerd's config as")
    arm("the guard no longer recognises the value it wrote",
        [(tpl, "grep -vq \"= '/etc/containerd/certs\\.d'$\"", "grep -vq \"= '/etc/containerd/certz\\.d'$\"", 1)],
        msg="stops an install on containerd's default config")
    arm("the guard is gone",
        [(tpl, "  exit 1\n}\n{{- range $reg := $order }}", "  true\n}\n{{- range $reg := $order }}", 1)],
        msg="lets an install through whose config has no config_path")
    arm("a duplicate mirror is accepted",
        [(tpl, "{{- if eq $prev.url $url -}}", "{{- if false -}}", 1)], msg="a mirror listed twice")
    arm("the values schema accepts a quote",
        # The URL form as values.schema.json writes it (JSON-escaped): sources.*, cni.manifestUrl and the
        # two ironicAuth URLs share it.
        [("values.schema.json",
          json.dumps("^(https?://[^\\s\"'`$\\\\\\x00-\\x1f\\x7f-\\x9f\u2028\u2029\ufffe\uffff]+)?$")[1:-1],
          "^(.*)$", 8)],
        msg="was not refused by the values schema")

    _which, _run = shutil.which, subprocess.run
    shutil.which = lambda name, *a, **k: None
    try:
        voids("no helm on PATH is VOID", render, "helm is not on PATH")
        voids("no bash on PATH is VOID", lambda: run_guard("x", ""), "bash is not on PATH")
    finally:
        shutil.which = _which
    voids("a block that names no config is VOID", lambda: run_guard("true", ""), "the guard names")
    voids("two containerd scripts in one builder is VOID",
          lambda: install_script(["containerd config default", "containerd config default"], "x"),
          "has 2 scripts writing the containerd config")
    subprocess.run = lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="", stderr="")
    try:
        voids("a render with no probe ConfigMap is VOID", render, "the probe ConfigMap for cpUserData")
    finally:
        subprocess.run = _run
    with tempfile.TemporaryDirectory() as td:
        broken = os.path.join(td, "fails")
        shutil.copytree(CHART, broken)
        with open(os.path.join(broken, "templates", "zz-planted-fail.yaml"), "w") as f:
            f.write('{{ fail "planted render failure" }}\n')
        voids("a chart that fails to render is VOID naming helm", lambda: render(chart_dir=broken),
              "helm template failed")
    print("check-sources-overridable self-test: %d arm(s) failed" % len(bad))
    return FAIL if bad else PASS


def main(a):
    return selftest() if a.self_test else verdict(lambda: findings(a.chart))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--self-test", "--selftest", dest="self_test", action="store_true",
                    help="prove the screen can fail, then exit")
    ap.add_argument("--chart", default=CHART, help=argparse.SUPPRESS)
    sys.exit(main(ap.parse_args()))
