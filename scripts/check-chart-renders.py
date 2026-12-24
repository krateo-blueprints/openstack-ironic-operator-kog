#!/usr/bin/env python3
"""What a chart RENDERS must be a kind that exists, at a version that is served.

WHY THIS EXISTS. check-example-manifests.py screens manifests, examples and README
fences -- everything a reader COPIES. Nothing screened what a chart PRODUCES. So
`baremetal-discovery` shipped, published and documented, rendering

    apiVersion: baremetal.ogen.krateo.io/v1alpha1
    kind: Node

for its entire life (the helper has carried `v1alpha1` since commit a009c6f). No
RestDefinition in this repo declares a kind called `Node`; the node kind is
`BaremetalNode` at `v1-0-0`. `kubectl apply` of that output fails with "no matches
for kind Node". Worse, the chart's own `lookup` used the same non-existent kind, so
every transition guard failed silently and the chart rendered ONE resource and
nothing else -- it appeared to install and did nothing.

The sibling screen's own docstring records the same defect being fixed in the
quickstart: "the quickstart shipped `kind: Node` at an unserved apiVersion for
months". It was fixed where readers copy it from, and left in the chart that
generates it, because no screen rendered a chart.

VOID IS NOT A PASS. Several charts here are lookup-driven: their interesting output
is gated on a live cluster read, so `helm template` offline shows a subset or
nothing. A chart whose output carries nothing in our API group is reported as VOID
FOR THAT CHART -- this screen cleared nothing there -- rather than counted as clean.
kubernetes-cluster is in that state even when rendered from its own lab CR's spec.

TWO ARMS, TWO QUESTIONS. The arm above renders with CHART_VALUES, whose job is to
reach interesting output. That is not the consumer's question. A second arm renders
with CHART_GUARD_VALUES -- the minimum that makes a chart emit anything -- and asks
whether the chart renders FROM ITS OWN values.yaml DEFAULTS. The difference is not
academic: CHART_VALUES sets `instance_info.image_source`, which turns a null default
into a map, so `baremetal-lifecycle` rendered cleanly here for months while

    helm template baremetal-lifecycle ./charts/baremetal-lifecycle --set nodeName=x

exited 1 at node.yaml:6, `deepCopy .Values.instance_info | default dict` -- deepCopy
runs BEFORE default, so `default dict` can never rescue a null. The sibling live chart
spells it correctly: `deepCopy (.Values.extra | default dict)`. Measured 2026-11-22:
1 of 3 deepCopy uses in this repo has the broken form, and it is the deprecated one.
"""
import contextlib
import glob
import io
import os
import shutil
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    # A missing dependency measured NOTHING. Exit 3 rather than letting the traceback
    # exit 1, which in this screen family means "findings exist" -- an unavailable
    # instrument must never be indistinguishable from a result.
    print("check-chart-renders: PyYAML missing -- VOID, not a pass", file=sys.stderr)
    sys.exit(3)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GROUP = "baremetal.ogen.krateo.io"

# Per-chart values. A chart that cannot be rendered is VOID, never a pass, so these
# exist to get as far as `helm template` honestly can -- not to force output.
CHART_VALUES = {
    "baremetal-host": ["nodeName=b1", "driver=redfish"],
    "kubernetes-cluster": ["clusterName=lab", "managementCluster.caBundle=Zm9v",
                           "controlPlane.nodes[0].nodeName=cp1"],
}

# The MINIMUM --set values that make each chart emit any document at all. Guards
# only -- never an image source, a checksum or a CA bundle. Measured per chart on
# 2026-11-22 by counting `kind:` lines: the three probe/cluster charts emit from
# their own defaults alone, so their guard is empty; the node charts are wrapped in
# `if .Values.nodeName` and emit nothing without it. That said THREE node charts
# until 2026-11-25, when baremetal-discovery and baremetal-lifecycle were retired
# (both `deprecated: true`, both rendering a `kind: Node` no RestDefinition
# declares); baremetal-host is the only one left. The count is restated rather than
# left at three because a stale number in a comment that says "measured" is read as
# a measurement.
#
# A guard value MUST also appear in that chart's CHART_VALUES, so the two tables
# cannot describe different worlds; asserted in selftest(). A chart whose guard
# render emits zero documents is VOID for this arm, never a pass -- that is what
# keeps this table honest if someone trims it too far.
CHART_GUARD_VALUES = {
    "baremetal-host": ["nodeName=b1"],
    "hook-rbac-probe": [],
    "kubernetes-cluster": [],
    "release-adopt-probe": [],
}


class Void(Exception):
    """The screen could not form an opinion. NOT a pass."""


def served_kinds(repo=REPO):
    """kind -> served apiVersion, from the RestDefinitions that generate the CRDs.

    The RestDefinition is the source of truth: it is what oasgen turns into a CRD,
    so it states both the kind and the group. The version comes from the generated
    CRD's naming convention, which this repo pins everywhere as v1-0-0.
    """
    out = {}
    for f in sorted(glob.glob(os.path.join(repo, "manifests/restdefinition-*.yaml"))):
        try:
            d = yaml.safe_load(open(f))
        except Exception as e:
            raise Void("could not parse %s (%s), so the set of real kinds is unknown"
                       % (os.path.basename(f), e))
        res = (d.get("spec") or {}).get("resource") or {}
        kind, group = res.get("kind"), (d.get("spec") or {}).get("resourceGroup")
        if kind and group:
            out[kind] = "%s/v1-0-0" % group
    if not out:
        raise Void("no RestDefinition yielded a kind, so every chart would be "
                   "measured against an empty set and pass by construction")
    return out


def helm_error(stderr):
    """The line a reader can act on.

    helm prints `Error: <what went wrong>` and THEN a `Use --debug flag ...` hint, so
    the last line of stderr is the hint. This screen reported that hint as the reason
    a chart did not render until 2026-11-22 -- a message that names no file, no line
    and no cause. Prefer the `Error:` line; fall back to the last line only when
    there is none.
    """
    lines = [l.strip() for l in (stderr or "").strip().split("\n") if l.strip()]
    for l in lines:
        if l.startswith("Error:"):
            return l[:240]
    return (lines[-1] if lines else "helm failed")[:240]


def render(chart_dir, values=None):
    """Render a chart. values=None means CHART_VALUES; pass a list to override."""
    name = os.path.basename(chart_dir.rstrip("/"))
    cmd = ["helm", "template", "probe", chart_dir]
    for v in (CHART_VALUES.get(name, []) if values is None else values):
        cmd += ["--set", v]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return None, helm_error(r.stderr)
    return r.stdout, None


def count_resources(text):
    """How many documents the render actually emitted, by `kind:` line."""
    return len([l for l in (text or "").split("\n") if l.strip().startswith("kind:")])


def defaults_verdict(name, err, ndocs, guard):
    """Verdict for the defaults arm. -> (kind, message), kind in finding|void|None.

    Pure, so selftest() can exercise all three outcomes without helm. THREE outcomes,
    deliberately: a render that emits nothing is not a pass, it is an arm that looked
    at nothing.
    """
    shown = " ".join("--set %s" % v for v in guard) or "(no values)"
    if err:
        return ("finding",
                "cannot be rendered from its own values.yaml defaults: `helm template "
                "%s` exits non-zero -- %s. A consumer running `helm install` without "
                "setting the optional values gets exactly this." % (shown, err))
    if ndocs == 0:
        return ("void",
                "guard render `%s` emitted NO documents, so this arm screened nothing "
                "-- the guard set is insufficient, not the chart clean" % shown)
    return (None, "")


def audit(chart, text, kinds):
    """Return (findings, ours) for one chart's rendered output."""
    findings, ours = [], []
    try:
        docs = list(yaml.safe_load_all(text))
    except Exception as e:
        findings.append((chart, "rendered output does not parse as YAML: %s" % e))
        return findings, ours
    for d in docs:
        if not isinstance(d, dict):
            continue
        av, kind = d.get("apiVersion") or "", d.get("kind")
        if not kind or GROUP not in av:
            continue
        ours.append(kind)
        if kind not in kinds:
            findings.append((chart,
                             "renders kind %r, which NO RestDefinition declares. The kinds "
                             "that exist are %s. `kubectl apply` fails with \"no matches for "
                             "kind %s\"" % (kind, ", ".join(sorted(kinds)), kind)))
        elif av != kinds[kind]:
            findings.append((chart,
                             "renders %s at %r, but that kind is served at %r"
                             % (kind, av, kinds[kind])))
    return findings, ours


CHART_ROOTS = ("charts/*/", "tests/charts/*/")


def chart_dirs():
    """Every chart directory this screen renders, from both roots.

    Two roots on purpose. `charts/` holds the product. `tests/charts/` holds the
    throwaway measurement rigs, which moved out of the chart root so the org
    release workflow's own prune list excludes them (it prunes `test`/`tests`)
    instead of a workflow having to read `krateo.io/publish`. They are still
    rendered here: hook-rbac-probe's whole value IS its packaged object shape, so
    a probe that quietly stopped being rendered would be a lost measurement, not
    a saved one.
    """
    out = []
    # sorted at the return (#247): chart order reaches the output; the self-test arm 'chart_dirs() is sorted whatever order the filesystem lists' observes it
    for root in CHART_ROOTS:
        out.extend(glob.glob(os.path.join(REPO, root)))
    return sorted(out)


def run(kinds=None, charts=None, render_fn=None):
    """The three parameters exist only so the self-test can drive the real reporting path
    with fake renders; the screen itself calls run() bare."""
    kinds = served_kinds() if kinds is None else kinds
    charts = chart_dirs() if charts is None else charts
    render_fn = render_fn or render
    if not charts:
        raise Void("no charts found, so this screen rendered nothing")

    findings, voids, checked = [], [], []
    print("kinds that exist, from the RestDefinitions:")
    for k, v in sorted(kinds.items()):
        print("  %-16s %s" % (k, v))
    print()

    for c in charts:
        name = os.path.basename(c.rstrip("/"))
        deprecated = False
        try:
            ch = yaml.safe_load(open(os.path.join(c, "Chart.yaml")))
            deprecated = bool((ch or {}).get("deprecated"))
        except Exception:
            pass
        guard = CHART_GUARD_VALUES.get(name, [])
        gtext, gerr = render_fn(c, values=guard)
        verdict, gmsg = defaults_verdict(name, gerr, count_resources(gtext), guard)
        if verdict == "finding":
            findings.append((name, gmsg, deprecated))
        elif verdict == "void":
            voids.append((name, gmsg))

        text, err = render_fn(c)
        if err:
            voids.append((name, "does not render: %s" % err))
            continue
        f, ours = audit(name, text, kinds)
        if not ours:
            voids.append((name, "rendered no %s resource offline -- lookup-gated output is "
                                "invisible to `helm template`, so NOTHING here was screened"
                          % GROUP))
            continue
        checked.append((name, ours, deprecated))
        for chart, msg in f:
            findings.append((chart, msg, deprecated))

    for name, ours, dep in checked:
        print("  %-22s %-12s renders: %s"
              % (name, "(deprecated)" if dep else "", ", ".join(sorted(set(ours)))))

    rc = 0
    live = [x for x in findings if not x[2]]
    known = [x for x in findings if x[2]]
    if live:
        print("\nACTIONABLE (%d):" % len(live))
        for chart, msg, _ in live:
            print("  %-22s %s" % (chart, msg))
        rc = 1
    if known:
        print("\nreported, on DEPRECATED charts (documented, not fixed) (%d):" % len(known))
        for chart, msg, _ in known:
            print("  %-22s %s" % (chart, msg))
    if voids:
        print("\nVOID -- this screen formed no opinion on these. NOT a pass (%d):" % len(voids))
        for name, why in voids:
            print("  %-22s %s" % (name, why))

    if rc == 0:
        print("\nPASS -- every kind rendered by a live chart exists and is served, and\n       every live chart renders from its own values.yaml defaults.")
        if voids:
            print("       %d chart(s) were NOT screened, listed above." % len(voids))
    else:
        print("\nFAIL -- a live chart renders something that cannot be applied, or cannot\n       be rendered from its own defaults at all.")
    return rc


def stray_guards(guards, values):
    """(chart, value) for every guard value that is missing from that chart's values."""
    return [(c, v) for c, vs in guards.items() for v in vs
            if c in values and v not in values[c]]


def _selftest_arms():
    cases, failures = [], []

    # An expression, not an `if`: the nightly sweep mutates every `if`, and a harness `if`
    # is a survivor no arm can kill (a mutant that hides failures passes on a clean run).
    def case(n, ok):
        cases.append((n, ok))
        failures.extend([] if ok else [n])

    kinds = {"BaremetalNode": "baremetal.ogen.krateo.io/v1-0-0"}

    # #247: the filesystem's listing order differs between macOS and Linux, so an arm that
    # merely creates files cannot see the sort. Make glob return REVERSE order, which is
    # guaranteed to differ from sorted order whenever there are two charts or more.
    _glob = glob.glob
    glob.glob = lambda p, *a, **k: sorted(_glob(p, *a, **k), reverse=True)
    try:
        listed = chart_dirs()
    finally:
        glob.glob = _glob
    case("chart_dirs() is sorted whatever order the filesystem lists",
         len(listed) >= 2 and listed == sorted(listed))

    # #233: named arms for two guards whose removal used to show only as a crash.
    def audit_named(label, text):
        try:
            return audit("c", text, kinds)
        except Exception as e:  # noqa: BLE001
            msg = "%s (audit raised %s: %s)" % (label, type(e).__name__, e)
            print("  FAIL " + msg)   # printed now: a later arm may crash before the summary
            case(msg, False)
            return [], None   # the arm below then fails too: no finding, no kinds
    f0, _ = audit_named("an undeclared kind is a named finding",
                        "apiVersion: baremetal.ogen.krateo.io/v1-0-0\nkind: Undeclared\nmetadata:\n  name: a\n")
    case("an undeclared kind is a named finding",
         any("renders kind 'Undeclared', which NO RestDefinition declares" in m for _c, m in f0))
    f0, o0 = audit_named("a non-mapping document is skipped",
                         "just a string\n---\napiVersion: baremetal.ogen.krateo.io/v1-0-0\n"
                         "kind: BaremetalNode\nmetadata:\n  name: a\n")
    case("a non-mapping document is skipped", f0 == [] and o0 == ["BaremetalNode"])

    good = "apiVersion: baremetal.ogen.krateo.io/v1-0-0\nkind: BaremetalNode\nmetadata:\n  name: a\n"
    f, ours = audit("c", good, kinds)
    case("a real kind at the served version -> clean", not f and ours == ["BaremetalNode"])

    # THE DISCOVERY DEFECT, verbatim
    bad_kind = "apiVersion: baremetal.ogen.krateo.io/v1alpha1\nkind: Node\nmetadata:\n  name: a\n"
    f, ours = audit("c", bad_kind, kinds)
    case("kind that no RestDefinition declares -> FINDING",
         len(f) == 1 and ours == ["Node"]
         # the WHOLE message, not its first clause: "NO RestDefinition declares" stopped before
         # the list of real kinds and the failing `kubectl apply` text that tell a reader what to do.
         and f[0][1] == "renders kind 'Node', which NO RestDefinition declares. The kinds "
                        "that exist are BaremetalNode. `kubectl apply` fails with "
                        "\"no matches for kind Node\"")

    bad_ver = "apiVersion: baremetal.ogen.krateo.io/v1alpha1\nkind: BaremetalNode\nmetadata:\n  name: a\n"
    f, _ = audit("c", bad_ver, kinds)
    case("real kind at an unserved version -> FINDING",
         len(f) == 1
         and f[0][1] == "renders BaremetalNode at 'baremetal.ogen.krateo.io/v1alpha1', "
                        "but that kind is served at 'baremetal.ogen.krateo.io/v1-0-0'")

    # OVER-EAGERNESS: resources outside our group are none of this screen's business
    other = "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: a\n"
    f, ours = audit("c", other, kinds)
    case("a resource outside our API group is IGNORED", not f and ours == [])

    # a chart rendering nothing of ours yields no findings AND no `ours` -- which the
    # caller must turn into a VOID rather than a pass. Asserted here so the two halves
    # cannot drift apart.
    f, ours = audit("c", "apiVersion: v1\nkind: Secret\nmetadata:\n  name: a\n", kinds)
    case("nothing of ours rendered -> no findings AND empty `ours` (caller VOIDs)",
         not f and ours == [])

    f, _ = audit("c", "this: [is: not: yaml", kinds)
    case("unparsable render -> FINDING, not a silent skip",
         len(f) == 1 and f[0][0] == "c"
         and f[0][1].startswith("rendered output does not parse as YAML: "))

    # DISCRIMINATOR: audit must be capable of returning a finding at all. Four arms
    # above expect "clean"; without this one they would all pass against an audit()
    # that never reports anything.
    f, _ = audit("c", bad_kind, kinds)
    case("DISCRIMINATOR: audit CAN return a finding", len(f) == 1)

    # ---- the defaults arm -------------------------------------------------
    # helm's real stderr for the defect this arm exists to catch, verbatim.
    real = ("WARNING: This chart is deprecated\n"
            "Error: template: baremetal-lifecycle/templates/node.yaml:6:21: executing "
            "\"baremetal-lifecycle/templates/node.yaml\" at <deepCopy .Values.instance_info>: "
            "error calling deepCopy: reflect: call of reflect.Value.Type on zero Value\n"
            "\n"
            "Use --debug flag to render out invalid YAML\n")
    case("helm_error picks the Error: line, NOT the trailing --debug hint",
         helm_error(real).startswith("Error: template:") and "--debug" not in helm_error(real))
    case("helm_error falls back to the last line when there is no Error:",
         helm_error("just a warning\nand another") == "and another")
    case("helm_error on empty stderr does not crash", helm_error("") == "helm failed")

    k, m = defaults_verdict("c", helm_error(real), 0, ["nodeName=b1"])
    case("a chart that errors from its defaults -> FINDING, whole message, with the "
         "exact command a consumer would run",
         k == "finding" and m == (
             "cannot be rendered from its own values.yaml defaults: `helm template "
             "--set nodeName=b1` exits non-zero -- %s. A consumer running `helm install` "
             "without setting the optional values gets exactly this." % helm_error(real)))

    k, m = defaults_verdict("c", None, 0, [])
    case("renders but emits NOTHING -> VOID, not a pass, whole message",
         k == "void" and m == "guard render `(no values)` emitted NO documents, so this "
                              "arm screened nothing -- the guard set is insufficient, not "
                              "the chart clean")

    k, m = defaults_verdict("c", None, 3, ["nodeName=b1"])
    case("renders with documents -> no verdict", k is None)

    case("DISCRIMINATOR: defaults_verdict CAN return each of its three outcomes",
         defaults_verdict("c", "e", 1, [])[0] == "finding"
         and defaults_verdict("c", None, 0, [])[0] == "void"
         and defaults_verdict("c", None, 1, [])[0] is None)

    case("count_resources counts indented kinds too",
         count_resources("kind: A\n  kind: B\nnotkind: C\n") == 2)

    # TABLE INVARIANT: a guard value that is not in CHART_VALUES would mean the two
    # arms render different worlds, and the defaults arm could then report a defect
    # the other arm never sees -- or miss one it does.
    stray = stray_guards(CHART_GUARD_VALUES, CHART_VALUES)
    case("every guard value also appears in CHART_VALUES", not stray)

    # Every chart on disk must have a guard entry, or the arm silently skips it with
    # an empty guard and calls whatever renders a pass.
    on_disk = {os.path.basename(x.rstrip("/")) for x in chart_dirs()}
    missing = sorted(on_disk - set(CHART_GUARD_VALUES))
    case("every chart on disk has a guard entry (missing: %s)" % (missing or "none"),
         not missing and len(on_disk) > 0)

    # AND THE REVERSE. An entry naming a chart that is not on disk is a DEAD entry:
    # it can never fire, so it silently accepts whatever replaces it -- the same rule
    # the credential and findby screens apply to their exemption tables. This arm is
    # precisely what catches a chart that MOVED and left its table row behind, which
    # is how the two probes arrived in tests/charts/.
    dead = sorted(set(CHART_GUARD_VALUES) - on_disk)
    case("no guard entry for a chart that is not on disk (dead: %s)" % (dead or "none"),
         not dead)

    case("a guard value absent from CHART_VALUES IS reported as stray",
         stray_guards({"c": ["nodeName=b1"]}, {"c": ["x=1"]}) == [("c", "nodeName=b1")]
         and stray_guards({"c": ["x=1"]}, {"c": ["x=1"]}) == []
         and stray_guards({"other": ["q=1"]}, {"c": ["x=1"]}) == [])

    # a non-mapping YAML document (a bare list) must be skipped, not crash the audit
    f, ours = audit("c", "- a\n- b\n---\n" + good, kinds)
    case("a non-mapping document is skipped and the next one still audited",
         f == [] and ours == ["BaremetalNode"])

    # render(): helm's own failure must come back as (None, reason), not as output
    text, err = render(os.path.join(REPO, "no-such-chart-dir"), values=[])
    case("render of a chart helm cannot load -> (None, 'Error: ...')",
         text is None and err is not None and err.startswith("Error:"))

    def void_is(name, fn, want, prefix=False):
        try:
            fn()
            case("%s -> VOID (no Void raised)" % name, False)
        except Void as e:
            ok = str(e).startswith(want) if prefix else str(e) == want
            case(("%s -> VOID, exact reason" % name) if ok else
                 "%s (right exit, WRONG reason: %s)" % (name, e), ok)

    tmp = tempfile.mkdtemp(prefix="cr-selftest-")
    try:
        def w(rel, body):
            p = os.path.join(tmp, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as fh:
                fh.write(body)

        # served_kinds(): kind AND group required; nothing usable -> VOID
        w("ok/manifests/restdefinition-a.yaml",
          "spec:\n  resourceGroup: g.example\n  resource:\n    kind: K\n")
        w("ok/manifests/restdefinition-nogroup.yaml", "spec:\n  resource:\n    kind: NoGroup\n")
        w("ok/manifests/restdefinition-nokind.yaml", "spec:\n  resourceGroup: g.example\n")
        case("served_kinds: a RestDefinition lacking its group or its kind is not a kind",
             served_kinds(os.path.join(tmp, "ok")) == {"K": "g.example/v1-0-0"})
        w("none/manifests/restdefinition-a.yaml", "spec:\n  resource:\n    kind: NoGroup\n")
        void_is("served_kinds: nothing usable",
                lambda: served_kinds(os.path.join(tmp, "none")),
                "no RestDefinition yielded a kind, so every chart would be "
                "measured against an empty set and pass by construction")
        w("bad/manifests/restdefinition-x.yaml", "a: [unclosed\n")
        void_is("served_kinds: unparsable", lambda: served_kinds(os.path.join(tmp, "bad")),
                "could not parse restdefinition-x.yaml (", prefix=True)

        # run(): the reporting path, with fake renders
        w("live/x", "")
        w("dep/Chart.yaml", "name: dep\ndeprecated: true\n")
        w("dep/x", "")
        BADK = "apiVersion: %s/v1alpha1\nkind: Node\nmetadata:\n  name: a\n" % GROUP
        GOODK = "apiVersion: %s/v1-0-0\nkind: BaremetalNode\nmetadata:\n  name: a\n" % GROUP
        KINDS = {"BaremetalNode": "%s/v1-0-0" % GROUP}
        dirs = {n: os.path.join(tmp, n) for n in ("live", "dep")}

        def drive(charts, fake):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = run(KINDS, charts, fake)
            return rc, buf.getvalue().split("\n")

        def expect(name, got, want_rc, must, absent=(), emit=None):
            emit = emit or case
            rc, lines = got
            if rc != want_rc:
                emit("%s (wrong exit %d, want %d)" % (name, rc, want_rc), False)
                return
            miss = [m for m in must if m not in lines]
            if miss:
                emit("%s (right exit, WRONG reason: missing line %r)" % (name, miss[0]), False)
                return
            extra = [m for m in absent if m in lines]
            if extra:
                emit("%s (right exit, WRONG reason: unexpected line %r)" % (name, extra[0]),
                     False)
                return
            emit(name, True)

        KMSG = ("renders kind 'Node', which NO RestDefinition declares. The kinds that "
                "exist are BaremetalNode. `kubectl apply` fails with "
                "\"no matches for kind Node\"")
        ok_fake = lambda c, values=None: (GOODK, None)
        expect("run: a live chart rendering an undeclared kind -> FAIL",
               drive([dirs["live"]], lambda c, values=None: (BADK, None)), 1,
               ["ACTIONABLE (1):", "  %-22s %s" % ("live", KMSG),
                "FAIL -- a live chart renders something that cannot be applied, or cannot"],
               absent=["reported, on DEPRECATED charts (documented, not fixed) (1):"])
        expect("run: the SAME finding on a DEPRECATED chart is reported, not failed",
               drive([dirs["dep"]], lambda c, values=None: (BADK, None)), 0,
               ["reported, on DEPRECATED charts (documented, not fixed) (1):",
                "  %-22s %s" % ("dep", KMSG),
                "  %-22s %-12s renders: Node" % ("dep", "(deprecated)")],
               absent=["ACTIONABLE (1):"])
        expect("run: a clean chart -> PASS and nothing reported",
               drive([dirs["live"]], ok_fake), 0,
               ["  %-22s %-12s renders: BaremetalNode" % ("live", ""),
                "PASS -- every kind rendered by a live chart exists and is served, and"],
               absent=["ACTIONABLE (1):"])

        expect("run: the default render erroring -> VOID, never a pass",
               drive([dirs["live"]],
                     lambda c, values=None: (GOODK, None) if values is not None
                     else (None, "boom")), 0,
               ["VOID -- this screen formed no opinion on these. NOT a pass (1):",
                "  %-22s does not render: boom" % "live",
                "       1 chart(s) were NOT screened, listed above."])
        expect("run: a render that emits nothing of ours -> VOID, never a pass",
               drive([dirs["live"]],
                     lambda c, values=None: ("apiVersion: v1\nkind: Secret\n", None)), 0,
               ["VOID -- this screen formed no opinion on these. NOT a pass (1):",
                "  %-22s rendered no %s resource offline -- lookup-gated output is "
                "invisible to `helm template`, so NOTHING here was screened"
                % ("live", GROUP)])
        expect("run: guard render errors -> FINDING (the defaults arm), exit 1",
               drive([dirs["live"]],
                     lambda c, values=None: (None, "helm exploded") if values is not None
                     else (GOODK, None)), 1,
               ["ACTIONABLE (1):",
                "  %-22s cannot be rendered from its own values.yaml defaults: `helm "
                "template (no values)` exits non-zero -- helm exploded. A consumer "
                "running `helm install` without setting the optional values gets exactly "
                "this." % "live"])
        expect("run: guard render emits nothing -> VOID for that arm, exit 0",
               drive([dirs["live"]],
                     lambda c, values=None: ("", None) if values is not None
                     else (GOODK, None)), 0,
               ["VOID -- this screen formed no opinion on these. NOT a pass (1):",
                "  %-22s guard render `(no values)` emitted NO documents, so this arm "
                "screened nothing -- the guard set is insufficient, not the chart clean"
                % "live"],
               absent=["ACTIONABLE (1):"])
        void_is("run: no charts", lambda: run(KINDS, [], ok_fake),
                "no charts found, so this screen rendered nothing")

        # the expect() helper itself must report each failure distinctly
        sink = []
        put = lambda n, ok: sink.append((n, ok))
        expect("p", (1, ["x"]), 0, [], emit=put)
        expect("p", (1, ["x"]), 1, ["y"], emit=put)
        expect("p", (1, ["x"]), 1, [], absent=["x"], emit=put)
        case("expect() reports wrong-exit, missing-line and unexpected-line distinctly",
             sink == [("p (wrong exit 1, want 0)", False),
                      ("p (right exit, WRONG reason: missing line 'y')", False),
                      ("p (right exit, WRONG reason: unexpected line 'x')", False)])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    for n, ok in cases:
        print("  %-62s %s" % (n, "ok" if ok else "FAIL"))
    print("selftest: %d cases, %d failure(s)" % (len(cases), len(failures)))
    for x in failures:
        print("  failed: %s" % x)
    return 1 if failures else 0


_WANT_SELFTEST = False

def selftest():
    """Run the arms; an exception an arm did not expect becomes a named FAIL line, not a
    traceback (#233). The named arms at the top of _selftest_arms() say which rule broke."""
    try:
        return _selftest_arms()
    except Exception as e:  # noqa: BLE001 -- the point is to name ANY unexpected crash
        print("SELF-TEST FAILED: an arm raised %s: %s -- see the FAIL lines above" % (type(e).__name__, e))
        return 1


if __name__ == "__main__":
    # MODE FLAGS: both spellings accepted, anything else REFUSED.
    # This repo spells it `--selftest` on some screens and `--self-test` on others, and a
    # bare `in sys.argv` test SILENTLY RUNS THE OTHER MODE on a typo, exiting 0. That
    # produced two false conclusions in one session: a screen was reported as "not running
    # its controls" when the flag was merely misspelt, and a second was read as failing
    # when argparse had refused the argument. The argparse-based screens caught it; these
    # could not.
    #
    # Inlined rather than shared because the Makefile runs these under `python3 -I`, which
    # removes the script's directory from sys.path -- verified, not assumed -- so a sibling
    # import fails. Six duplicated lines are the price of that isolation.
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.stderr.write("a mistyped mode flag would otherwise run the OTHER mode and exit 0.\n")
        sys.exit(64)
    _WANT_SELFTEST = bool({"--self-test", "--selftest"} & set(sys.argv[1:]))
    if _WANT_SELFTEST:
        sys.exit(selftest())
    try:
        sys.exit(run())
    except Void as v:
        print("VOID: %s" % v)
        print("NOT a pass.")
        sys.exit(2)
