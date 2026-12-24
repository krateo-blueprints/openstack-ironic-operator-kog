#!/usr/bin/env python3
"""spec.undeploy=true with an empty provisionState lookup must leave a marker, not silence (#253).

`transition-undeploy.yaml` renders a NodeProvision only when the live provision_state is one of
a fixed list. An EMPTY lookup used to render nothing at all: the node stayed powered and
provisioned and nothing said why. It now renders an `<release>-undeploy-blocked` ConfigMap.

WHY THIS NEEDS NO CLUSTER. A Helm `lookup` returns empty with no cluster, so plain
`helm template` always produces the exact condition the marker fires on.

THE MARKER IS NOT A PREDICATE. It is a ConfigMap and drives no transition; see the v0.6.1
comment in the template for what a predicate there cost.

Arms: (1) undeploy=true -> marker, by exact text; (2) undeploy=false -> NO marker, and the
render is non-empty so absence is not an empty render; (3) detached -> no marker, non-empty;
(4) no NodeProvision/undeploy rendered in arm 1 (marker must not become a transition).
EXIT: 0 pass, 1 finding, 2 VOID (helm missing / render failed / empty render), never a pass;
64 for an unknown argument. `--self-test` drives every rule with planted renders (#276: with
no self-test, the nightly sweep could not show this screen detects anything).
"""
import os
import shutil
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHART = os.path.join(REPO, "charts", "baremetal-host")
NAME = "r-undeploy-blocked"
LABEL = 'baremetal.ogen.krateo.io/undeploy-blocked: "true"'
TEXT = ("Undeploy NOT fired for node blade-01: spec.undeploy was set",
        "provisionState lookup of the",
        "BaremetalNode returned EMPTY",
        "This marker disappears on its own when the lookup resolves.")


class Void(Exception):
    pass


def render(*sets, run=subprocess.run):
    cmd = ["helm", "template", "r", CHART, "--set", "nodeName=blade-01"]
    for s in sets:
        cmd += ["--set", s]
    p = run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise Void("helm template failed: " + p.stderr.strip())
    if "kind: BaremetalNode" not in p.stdout:
        raise Void("render is empty or lacks the Node; absence would mean nothing")
    return p.stdout


def audit(on, off, det):
    """Pure core: the three renders -> finding lines."""
    fails = []
    for frag in (NAME, LABEL) + TEXT:
        if on.count(frag) != 1:
            fails.append("undeploy=true: expected exactly 1 of %r, got %d" % (frag, on.count(frag)))
    if "baremetal.ogen.krateo.io/transition: undeploy" in on:
        fails.append("undeploy=true: a NodeProvision undeploy rendered; marker must drive no transition")
    for frag in (NAME, LABEL, "Undeploy NOT fired"):
        if frag in off:
            fails.append("undeploy=false: %r present; ordinary silence became noise" % frag)
    for frag in (NAME, LABEL, "Undeploy NOT fired"):
        if frag in det:
            fails.append("detached: %r present; the detached guard must win" % frag)
    for out in (on, off, det):
        if "Traceback" in out:
            fails.append("Traceback in a render")
    return fails


def main(render_fn=render):
    if render_fn is render and shutil.which("helm") is None:
        print("VOID: helm not found", file=sys.stderr)
        return 2
    try:
        on = render_fn("undeploy=true")
        off = render_fn("undeploy=false")
        det = render_fn("undeploy=true", "detached=true")
    except Void as e:
        print("VOID: %s" % e, file=sys.stderr)
        return 2
    fails = audit(on, off, det)
    for f in fails:
        print("FAIL: " + f)
    if fails:
        return 1
    print("check-undeploy-blocked-marker: OK (marker on / absent off / absent detached)")
    return 0


def self_test():
    import contextlib
    import io
    import types
    n = bad = 0

    def check(label, ok, detail=""):
        nonlocal n, bad
        n += 1
        bad += 0 if ok else 1
        print("  %s %s%s" % ("ok  " if ok else "FAIL", label, "" if ok else "  " + detail))

    NODE = "kind: BaremetalNode\n"
    ON = NODE + "name: %s\n%s\n" % (NAME, LABEL) + "\n".join(TEXT) + "\n"
    OFF = DET = NODE

    def finds(label, on, off, det, want):
        got = audit(on, off, det)
        check(label, want in got if want else got == [], "got %r" % (got,))

    finds("the good renders -> no finding (negative control)", ON, OFF, DET, None)
    for frag in (NAME, LABEL) + TEXT:
        finds("undeploy=true missing %r -> finding" % frag[:30], ON.replace(frag, "x"), OFF, DET,
              "undeploy=true: expected exactly 1 of %r, got 0" % frag)
    finds("undeploy=true with the marker twice -> finding", ON + "name: %s\n" % NAME, OFF, DET,
          "undeploy=true: expected exactly 1 of %r, got 2" % NAME)
    finds("the marker driving a transition -> finding",
          ON + "baremetal.ogen.krateo.io/transition: undeploy\n", OFF, DET,
          "undeploy=true: a NodeProvision undeploy rendered; marker must drive no transition")
    for frag in (NAME, LABEL, "Undeploy NOT fired"):
        finds("undeploy=false showing %r -> finding" % frag[:30], ON, OFF + frag + "\n", DET,
              "undeploy=false: %r present; ordinary silence became noise" % frag)
        finds("detached showing %r -> finding" % frag[:30], ON, OFF, DET + frag + "\n",
              "detached: %r present; the detached guard must win" % frag)
    for i, where in enumerate(("on", "off", "det")):
        r = [ON, OFF, DET]
        r[i] += "Traceback (most recent call last)\n"
        finds("a Traceback in the %s render -> finding" % where, *r, want="Traceback in a render")

    def fake(rc, out, err=""):
        return lambda cmd, **kw: types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    for label, runner, want in (
            ("helm failing -> VOID", fake(1, "", "boom"), "helm template failed: boom"),
            ("a render without the Node -> VOID", fake(0, "kind: ConfigMap\n"),
             "render is empty or lacks the Node; absence would mean nothing")):
        try:
            render("undeploy=true", run=runner)
            check(label, False, "no Void raised")
        except Void as e:
            check(label, str(e) == want, "reason %r" % (str(e),))
    check("a good render is returned as is",
          render("undeploy=true", run=fake(0, ON)) == ON)

    def drive_fn(fn):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = main(fn)
        return rc, buf.getvalue().splitlines()

    seq = iter([ON, OFF, DET])
    rc, out = drive_fn(lambda *s: next(seq))
    check("main(): good renders -> rc 0 and the OK line",
          rc == 0 and "check-undeploy-blocked-marker: OK (marker on / absent off / absent detached)" in out, repr(out))
    seq = iter([ON, OFF + NAME + "\n", DET])
    rc, out = drive_fn(lambda *s: next(seq))
    check("main(): a finding -> rc 1 and a FAIL line",
          rc == 1 and ("FAIL: undeploy=false: %r present; ordinary silence became noise" % NAME) in out, repr(out))

    _which = shutil.which
    shutil.which = lambda *_a, **_k: None
    try:
        rc, out = drive_fn(render)
    finally:
        shutil.which = _which
    check("main(): helm missing -> rc 2, VOID, nothing rendered", rc == 2 and out == ["VOID: helm not found"], repr(out))

    def raises(*s):
        raise Void("planted")
    rc, out = drive_fn(raises)
    check("main(): a Void -> rc 2, never a pass", rc == 2 and "VOID: planted" in out, repr(out))
    # Expressions, not `if` statements: the nightly sweep mutates `if`s, and a summary `if`
    # is a survivor no arm can kill (a mutant that hides failures passes on a clean run).
    print("SELF-TEST FAILED" if bad else "SELF-TEST: %d/%d assertions passed" % (n, n))
    return 1 if bad else 0


if __name__ == "__main__":
    # Both spellings accepted, anything else REFUSED (see check-screen-flags.py).
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.exit(64)
    _WANT_SELFTEST = bool(_ALLOWED & set(sys.argv[1:]))
    if _WANT_SELFTEST:
        sys.exit(self_test())
    sys.exit(main())
