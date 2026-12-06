#!/usr/bin/env python3
"""Every NodeProvision render site must be gated on a LIVE provision-state read.

WHY THIS SCREEN EXISTS. NodeProvision's create is dispatched by Observe reporting the
resource ABSENT, and for this kind findby can never match (`node_id` is absent from
/v1/nodes items and no responseTransform is declared, deliberately -- see
manifests/restdefinition-provision.yaml).

CORRECTED 2026-11-16, AND THE CLAIM THIS REPLACES WAS MINE, HERE AND IN TWO OTHER
PLACES. This said rdc "re-dispatches PUT /v1/nodes/{node_id}/states/provision on EVERY
resync for as long as the CR exists". MEASURED TWICE -- arm7 at 0.61.0 and 0.73.0 -- that
is FALSE for a create that lands: the 202 sets Pending, the Pending guard then returns
exists-and-up-to-date, and the dispatch count stays at 1 across 6.4 resync periods.

The gate is still justified, on two narrower mechanisms the overstatement was hiding:
  * the absence counters are keyed on `gen=<generation>;<kind>`, so a SPEC EDIT resets
    them and re-enables dispatch -- the bound matters per generation, not once per CR;
  * a create that ERRORS leaves Pending unset, so there is no latch, and THAT case does
    re-dispatch every resync.

An overstated justification is worse than a narrow one: it invites a reader to check it,
find it false, and remove the screen it was defending. Which is also why this correction
had to be made in three places -- the Makefile comment, this docstring, and the FINDING
TEXT below, the last being the one an operator actually reads.

The only thing that bounds that is the chart: each transition template is gated on
`baremetal-host.provisionState`, which is a `lookup` of the live BaremetalNode's
status.provision_state. When the node leaves the gating state the gate closes, the CR
stops being rendered, and cdc removes it. An empty lookup returns "" and every
`eq ... "<state>"` comparison is then false, so the gates FAIL CLOSED -- the safe
direction.

That bound is invisible from either side on its own: nothing in the RestDefinition says
"a chart limits my blast radius", and nothing in the chart says "without this gate this
CR is never removed". If a gate is ever changed to a values flag, or a new transition
template is added without one, the bound disappears silently -- and the symptom is not a
steady stream of writes but something quieter: a CR that outlives its transition, so the
next spec edit or failed create dispatches into a node that has long since moved on.

WHAT IT DOES NOT CHECK, stated so the pass is not read as more than it is: that the
window is short, or that Ironic rejects the repeat. Both are runtime facts and belong to
the arm7 measurement, not to a static screen.

usage:  check-transition-gates.py [--self-test]
"""
import os
import re
import sys
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "charts" / "baremetal-host" / "templates"

# A gate counts if it reads the LIVE node state. These are the accepted forms.
STATE_READS = (
    'include "baremetal-host.provisionState"',
    'include "baremetal-host.inspectionFinishedAt"',
)
KIND_RE = re.compile(r"^kind:\s*NodeProvision\s*$", re.M)


def findings_for(text, name):
    """Return a list of findings for one template's text."""
    out = []
    if not KIND_RE.search(text):
        return out
    if not any(s in text for s in STATE_READS):
        out.append(
            "%s renders NodeProvision but never reads the live provision state "
            "(none of %s). Without that gate the CR is never removed, so every "
            "generation bump and every failed create re-dispatches the transition."
            % (name, ", ".join(repr(s) for s in STATE_READS))
        )
        return out
    # The read must actually gate something: it has to appear inside an `if`.
    gated = any(
        any(s in line for s in STATE_READS)
        for line in text.splitlines()
        if "{{- if" in line or "{{ if" in line or "$state" in line or "$okTo" in line
    )
    if not gated:
        out.append(
            "%s reads the live provision state but not inside a conditional, so it "
            "does not gate the render." % name
        )
    return out


def run(templates=TEMPLATES, out=print):
    """Returns the exit code; every line goes through out() so the self-test can read it."""
    if not templates.is_dir():
        out("GUARD: %s is not a directory" % templates)
        return 2
    files = sorted(templates.glob("*.yaml"))
    if not files:
        out("GUARD: no templates found -- the screen would pass vacuously")
        return 2
    renderers, findings = [], []
    for f in files:
        text = f.read_text()
        if KIND_RE.search(text):
            renderers.append(f.name)
            findings.extend(findings_for(text, f.name))
    # A screen that finds nothing to inspect is not a pass.
    if not renderers:
        out("GUARD: no template renders NodeProvision -- either the kind is gone or this")
        out("       screen stopped matching. Not a pass.")
        return 2
    out("  inspected %d NodeProvision render site(s): %s" % (len(renderers), ", ".join(renderers)))
    if findings:
        for x in findings:
            out("  FINDING: %s" % x)
        out("FAIL -- a NodeProvision render is not bounded by a live provision-state gate.")
        return 1
    out("PASS -- every NodeProvision render site is gated on a live provision-state read.")
    return 0


GATED = '{{- if eq (include "baremetal-host.provisionState" .) "enroll" }}\nkind: NodeProvision\n{{- end }}'
UNGATED_MSG = (
    "fixture renders NodeProvision but never reads the live provision state "
    "(none of 'include \"baremetal-host.provisionState\"', "
    "'include \"baremetal-host.inspectionFinishedAt\"'). "
    "Without that gate the CR is never removed, so every "
    "generation bump and every failed create re-dispatches the transition."
)
NOTCOND_MSG = (
    "fixture reads the live provision state but not inside a conditional, so it "
    "does not gate the render."
)


def _flag_arms(arm, summary_re):
    """The mode-flag rules had NO arm: `check-screen-flags.py` reads this file's SOURCE, and
    measured 2026-12-06 it stays green when `if _unknown:` is mutated to
    `if False and (_unknown):` -- the text of the guard is still there. So the behaviour is
    run here, in a child process. CSCREEN_ST_NESTED stops the child that runs the
    self-test from spawning children of its own."""
    import re
    import subprocess
    if os.environ.get("CSCREEN_ST_NESTED"):
        return
    me = os.path.abspath(__file__)
    env = dict(os.environ, CSCREEN_ST_NESTED="1")

    def run_child(args):
        r = subprocess.run([sys.executable, "-I", me] + args, capture_output=True, text=True, env=env)
        return r.returncode, r.stdout.split("\n"), r.stderr.split("\n")

    for bad in ("--bogus", "--selftset"):
        rc, out, err = run_child([bad])
        want = "refusing unrecognised argument(s): " + bad
        if rc == 64 and want in err:
            arm("flag: %s is refused, rc 64" % bad, True)
        elif rc == 64:
            arm("flag: %s is refused, rc 64" % bad, False,
                "right exit, wrong reason: no line %r in stderr %r" % (want, err))
        else:
            arm("flag: %s is refused, rc 64" % bad, False,
                "wrong exit: rc=%s (a typo must not run the other mode)" % rc)
    for spelling in ("--self-test", "--selftest"):
        rc, out, err = run_child([spelling])
        ran = [l for l in out if re.match(summary_re, l)]
        if rc == 0 and len(ran) == 1:
            arm("flag: %s runs the self-test" % spelling, True)
        elif rc == 0:
            arm("flag: %s runs the self-test" % spelling, False,
                "right exit, wrong reason: no self-test summary line in %r" % ([l for l in out if l][-2:],))
        else:
            arm("flag: %s runs the self-test" % spelling, False, "wrong exit: rc=%s" % rc)


def self_test():
    import tempfile
    fails = 0
    n = 0

    def check(name, cond, detail=""):
        nonlocal fails, n
        n += 1
        print("  %-66s %s" % (name, "ok" if cond else "FAIL " + detail))
        if not cond:
            fails += 1

    # findings_for: EXACT finding lists, so an arm cannot pass for the wrong reason.
    cases = [
        ("a gated transition (the real shape)", GATED, []),
        ("ungated: renders the kind with no state read",
         'kind: NodeProvision\nmetadata:\n  name: x\n', [UNGATED_MSG]),
        ("state read present but not in a conditional",
         '# {{ include "baremetal-host.provisionState" . }}\nkind: NodeProvision\n', [NOTCOND_MSG]),
        ("gated on a values flag instead of the live state",
         '{{- if .Values.deploy }}\nkind: NodeProvision\n{{- end }}', [UNGATED_MSG]),
        ("not a NodeProvision template at all -- must be ignored",
         '{{- if .Values.x }}\nkind: NodePower\n{{- end }}', []),
        ("indented kind: must NOT be treated as a render site",
         '  kind: NodeProvision\n', []),
        ("inspectionFinishedAt alone is an accepted state read",
         '{{- if .Values.x }}{{ include "baremetal-host.inspectionFinishedAt" . }}{{- end }}\nkind: NodeProvision\n', []),
        ("read on a `$state :=` line counts (the inspect/undeploy shape)",
         '{{- $state := include "baremetal-host.provisionState" . }}\nkind: NodeProvision\n', []),
        ("read on a `$okTo` line counts",
         '{{- $okTo := include "baremetal-host.provisionState" . }}\nkind: NodeProvision\n', []),
        ("read on a bare `{{ if` (no dash) line counts",
         '{{ if eq (include "baremetal-host.provisionState" .) "x" }}\nkind: NodeProvision\n{{ end }}', []),
    ]
    for name, text, want in cases:
        got = findings_for(text, "fixture")
        if got == want:
            check(name, True)
        elif bool(got) == bool(want):
            check(name, False, "right exit, wrong reason: got %r want %r" % (got, want))
        else:
            check(name, False, "want %d finding(s) got %d: %r" % (len(want), len(got), got))

    # run(): drive every branch against a temp templates dir.
    def go(files, make_dir=True):
        with tempfile.TemporaryDirectory(prefix="tg-st-") as td:
            d = pathlib.Path(td) / "templates"
            if make_dir:
                d.mkdir()
                for fname, body in files.items():
                    (d / fname).write_text(body)
            buf = []
            rc = run(d, buf.append)
            return rc, buf

    rc, buf = go({}, make_dir=False)
    check("run: templates dir missing -> GUARD rc=2",
          rc == 2 and len(buf) == 1 and buf[0].startswith("GUARD: ") and buf[0].endswith("is not a directory"),
          "rc=%s %r" % (rc, buf))
    rc, buf = go({})
    check("run: empty templates dir -> GUARD rc=2, names vacuous pass",
          rc == 2 and buf == ["GUARD: no templates found -- the screen would pass vacuously"],
          "rc=%s %r" % (rc, buf))
    rc, buf = go({"x.yaml": "kind: NodePower\n"})
    check("run: files but no NodeProvision renderer -> GUARD rc=2, not a pass",
          rc == 2 and buf[0].startswith("GUARD: no template renders NodeProvision")
          and not any(l.startswith("PASS") for l in buf), "rc=%s %r" % (rc, buf))
    rc, buf = go({"a.yaml": GATED, "b.yaml": "kind: NodePower\n"})
    check("run: one gated renderer + one unrelated file -> PASS rc=0, 1 site inspected",
          rc == 0 and buf == [
              "  inspected 1 NodeProvision render site(s): a.yaml",
              "PASS -- every NodeProvision render site is gated on a live provision-state read."],
          "rc=%s %r" % (rc, buf))
    rc, buf = go({"a.yaml": GATED, "bad.yaml": "kind: NodeProvision\n"})
    check("run: an ungated renderer among gated ones -> rc=1, FINDING names bad.yaml",
          rc == 1 and buf[0] == "  inspected 2 NodeProvision render site(s): a.yaml, bad.yaml"
          and buf[1] == "  FINDING: " + UNGATED_MSG.replace("fixture", "bad.yaml")
          and buf[-1] == "FAIL -- a NodeProvision render is not bounded by a live provision-state gate."
          and not any(l.startswith("PASS") for l in buf), "rc=%s %r" % (rc, buf))

    _flag_arms(check, r"^selftest: \d+ cases, 0 failure\(s\)$")
    print("selftest: %d cases, %d failure(s)" % (n, fails))
    if fails:
        return 1
    print("  -> the screen demonstrably fails on an ungated render and on a values-flag gate,")
    print("     and ignores templates that do not render the kind.")
    return 0


_WANT_SELFTEST = False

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
    sys.exit(self_test() if _WANT_SELFTEST else run())
