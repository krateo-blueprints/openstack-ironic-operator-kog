#!/usr/bin/env python3
"""Every `fail` / `required` message in a chart is fixed text.

Allowed in the message: string literals, and the chart's own name and version (.Chart.Name,
.Chart.Version) and the release's own name and namespace (.Release.Name, .Release.Namespace).

The check is static: every `fail` / `required` call in the chart's templates is parsed and
its message argument must be a string literal, or `(printf "<literal>" ARGS...)` whose ARGS
are only those four fields (with or without `$`). Anything it cannot parse is a finding,
not a pass.

Usage: check-fail-messages-fixed.py [--self-test] CHART_DIR...
  0  PASS
  1  FAIL  -- a finding
  3  VOID  -- a chart directory without templates/. NOT a pass.
"""
import argparse
import io
import os
import re
import sys
import tempfile

PASS, FAIL, VOID = 0, 1, 3
LIT = r'"(?:[^"\\]|\\.)*"'
ALLOWED = r'\$?\.(?:Chart\.(?:Name|Version)|Release\.(?:Name|Namespace))'
FIXED = re.compile(r'^(?:%s|\(\s*printf\s+%s(?:\s+%s)*\s*\))$' % (LIT, LIT, ALLOWED))
ACTION = re.compile(r'\{\{-?(.*?)-?\}\}', re.S)
CALL = re.compile(r'(?<![\w.$])(fail|required)\b')


class Void(Exception):
    pass


def first_arg(text):
    """The first argument of a template call: a literal, a (...) group, or a bare token."""
    text = text.lstrip()
    if text.startswith('"'):
        m = re.match(LIT, text)
        return m.group(0) if m else text
    if text.startswith("("):
        depth, i, in_str = 0, 0, False
        while i < len(text):
            c = text[i]
            if in_str:
                if c == "\\":
                    i += 1
                elif c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    return text[:i + 1]
            i += 1
        return text
    return text.split()[0] if text.split() else ""


def scan_text(text, where):
    out = []
    for am in ACTION.finditer(text):
        body = am.group(1)
        if body.lstrip().startswith("/*"):
            continue
        lits = [(m.start(), m.end()) for m in re.finditer(LIT, body)]
        for cm in CALL.finditer(body):
            if any(a <= cm.start() < b for a, b in lits):   # the word inside a string literal
                continue
            arg = " ".join(first_arg(body[cm.end():]).split())
            if not FIXED.match(arg):
                line = text.count("\n", 0, am.start()) + 1
                out.append("%s:%d `%s` message is not fixed text: %s" % (where, line, cm.group(1), arg[:160]))
    return out


def scan_chart(chart):
    tdir = os.path.join(chart, "templates")
    if not os.path.isdir(tdir):
        raise Void("%s has no templates/ directory" % chart)
    out = []
    for root, _, files in os.walk(tdir):
        for f in sorted(files):
            if f.endswith((".tpl", ".yaml", ".yml", ".txt")):
                p = os.path.join(root, f)
                out += scan_text(open(p, encoding="utf-8").read(), os.path.relpath(p, os.path.dirname(chart)))
    return out


def verdict(findings, out=sys.stdout):
    for x in findings:
        print("FAIL: " + x, file=out)
    if findings:
        return FAIL
    print("PASS: every fail/required message is fixed text (chart/release name, version, namespace only)", file=out)
    return PASS


def selftest():
    cases = [
        ('{{- fail "nodeAccess.x must be a boolean" }}', PASS),
        ('{{ fail (printf "%s %s: bad" .Chart.Name .Release.Namespace) }}', PASS),
        ('{{ fail (printf "%s: bad" $.Release.Name) }}', PASS),
        ('{{ required "x is required" .Values.x }}', PASS),
        ('{{ fail "the field is required; see fail docs" }}', PASS),
        ('{{- /* fail (printf "%v" .Values.x) in a comment */}}', PASS),
        ('{{- fail (printf "bad: %s %q." (kindOf $v.x) (printf "%v" $v.x)) }}', FAIL),
        ('{{ fail (printf "node %s: %s" (.Values.n | default "-") (get $p "Error")) }}', FAIL),
        ('{{ fail $msg }}', FAIL),
        ('{{ required (printf "%s is required" .Values.name) .Values.x }}', FAIL),
        ('{{ fail (print "bad " .Values.x) }}', FAIL),
        ('{{ fail (printf "%s" (lookup "v1" "Secret" "ns" "n").data) }}', FAIL),
    ]
    bad = 0
    for text, want in cases:
        got = FAIL if scan_text(text, "case") else PASS
        ok = got == want
        bad += not ok
        print("  %-88s %s" % (text[:88], "ok" if ok else "FAILED (got %d want %d)" % (got, want)))

    # Expressions, not `if`s: the nightly sweep mutates every `if`, and a harness `if` is a
    # survivor no arm can kill (a mutant that hides failures passes on a clean run).
    def check(label, ok, detail=""):
        nonlocal bad
        bad += not ok
        print("  %-88s %s" % (label, "ok" if ok else "FAILED " + detail))

    # first_arg()'s (...) reader, rule by rule: each input is built so that dropping one rule
    # makes it close the group somewhere else, or never.
    for label, text, want in (
            ("a ) inside a string does not close the group",
             '(printf "x)y" .Chart.Name) rest', '(printf "x)y" .Chart.Name)'),
            ("an escaped quote does not end the string",
             '(printf "a\\")b" .Chart.Name) rest', '(printf "a\\")b" .Chart.Name)'),
            ("a nested group closes only at its own depth",
             '(printf "%s" (x .Chart.Name)) rest', '(printf "%s" (x .Chart.Name))'),
            ("an unclosed group is returned whole", '(printf "x"', '(printf "x"')):
        got = first_arg(text)
        check("first_arg: " + label, got == want, "got %r want %r" % (got, want))

    def drive(charts):
        buf = io.StringIO()
        rc = main(charts, out=buf)
        return rc, buf.getvalue()

    bad_tpl = '{{ fail $msg }}\n'
    with tempfile.TemporaryDirectory() as td:
        rc, out = drive([])
        check("no chart directory given is VOID, not a pass",
              rc == VOID and "no chart directory given -- NOT a pass" in out)
        rc, out = drive([td])
        check("a chart without templates/ is VOID, by that reason",
              rc == VOID and "has no templates/ directory -- NOT a pass" in out)
        os.makedirs(os.path.join(td, "c", "templates"))
        chart = os.path.join(td, "c")
        open(os.path.join(chart, "templates", "ok.yaml"), "w").write('{{ fail "fixed" }}\n')
        open(os.path.join(chart, "templates", "notes.md"), "w").write(bad_tpl)
        rc, out = drive([chart])
        check("a clean chart passes, and a non-template file is not read",
              rc == PASS and out.startswith("PASS: every fail/required message is fixed text"))
        open(os.path.join(chart, "templates", "_h.tpl"), "w").write(bad_tpl)
        rc, out = drive([chart])
        check("control: the same text in a .tpl IS read, and fails naming the file",
              rc == FAIL and "FAIL: c/templates/_h.tpl:1 `fail` message is not fixed text: $msg" in out)

    ok = len({PASS, FAIL, VOID}) == 3
    check("exit codes PASS/FAIL/VOID are pairwise distinct", ok)
    print("self-test: %d failure(s)" % bad)
    return FAIL if bad else PASS


def main(charts, out=sys.stdout):
    if not charts:
        print("VOID (exit %d): no chart directory given -- NOT a pass" % VOID, file=out)
        return VOID
    try:
        f = [x for c in charts for x in scan_chart(c)]
    except Void as e:
        print("VOID (exit %d): %s -- NOT a pass" % (VOID, e), file=out)
        return VOID
    return verdict(f, out=out)


if __name__ == "__main__":
    # The mode dispatch lives here, under the guard the nightly sweep skips.
    _ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    _ap.add_argument("--self-test", "--selftest", dest="selftest", action="store_true")
    _ap.add_argument("charts", nargs="*")
    _a = _ap.parse_args()
    if _a.selftest:
        sys.exit(selftest())
    sys.exit(main(_a.charts))
