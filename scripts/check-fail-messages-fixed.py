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
import os
import re
import sys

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
    ok = len({PASS, FAIL, VOID}) == 3
    bad += not ok
    print("  %-88s %s" % ("exit codes PASS/FAIL/VOID are pairwise distinct", "ok" if ok else "FAILED"))
    print("self-test: %d failure(s)" % bad)
    return FAIL if bad else PASS


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--self-test", "--selftest", dest="selftest", action="store_true")
    ap.add_argument("charts", nargs="*")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.charts:
        print("VOID (exit %d): no chart directory given -- NOT a pass" % VOID)
        return VOID
    try:
        f = [x for c in a.charts for x in scan_chart(c)]
    except Void as e:
        print("VOID (exit %d): %s -- NOT a pass" % (VOID, e))
        return VOID
    return verdict(f)


if __name__ == "__main__":
    sys.exit(main())
