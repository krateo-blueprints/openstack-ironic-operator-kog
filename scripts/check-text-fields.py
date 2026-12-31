#!/usr/bin/env python3
"""Text fields are checked: every text value the two charts read is declared, and has a form.

THE RULES (baremetal-host 0.8.4, kubernetes-cluster 0.17.16)
  declared   every `.Values.<path>` a template reads is a property of values.schema.json, so
             nothing a chart reads escapes the schema. INTERNAL lists the keys the charts set
             for themselves and never read from a user.
  constrained every string-typed property carries a `pattern` or an `enum`.
  one line   no such pattern accepts a line break or another control character. MULTI_LINE
             lists the fields that hold a multi-line text by design, with where it goes.
  names      every name field (NAME_FIELDS) accepts a DNS-1123 name and refuses anything else.
  any depth  each chart runs its `<chart>.textIsYaml` helper on the whole of .Values, from a
             template that renders unconditionally (CALL_SITE), so keys and text inside the
             free-form objects (driver_info, ports, extra, ...) are checked too.

The patterns are read as JSON Schema reads them: `$` is the end of the text (Python's `$` also
matches before a final newline, so it is probed as `\\Z`).

SELF-TEST FIRST: mutants that break each rule must each FAIL, by message.

THREE OUTCOMES, DISTINCT EXIT CODES, VOID EVALUATED FIRST
  0  PASS
  1  FAIL  -- a finding
  3  VOID  -- could not measure (a schema missing, no string fields or no template reads found).
             NOT a pass.
"""
import argparse
import copy
import glob
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHARTS = ("baremetal-host", "kubernetes-cluster")
INTERNAL = {"kubernetes-cluster": {"__cdHashSentinel"}}  # set by _helpers.tpl for its own recursion guard
MULTI_LINE = {
    # field -> why it may span lines
    ("kubernetes-cluster", "managementCluster.caBundle"): "a PEM bundle; the chart only tests that it is set",
}
NAME_FIELDS = re.compile(r"(^|\.)(nodeName|clusterName|nodeNamespace|lifecycleNamespace|serviceAccountNamespace|targetNode)$"
                         r"|(^|\.)(configurationRef|bmcSecret)\.(name|namespace)$")
# Characters a pattern may not contain itself: the generated CRD is written as YAML, and YAML cannot
# carry these (core-provider then never gets the CompositionDefinition Ready).
YAML_UNSAFE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]")
CALL_SITE = {"baremetal-host": "node.yaml", "kubernetes-cluster": "validate.yaml"}
NAME_OK = ["blade01", "lab-ha", "a"]
NAME_BAD = ["Blade01", "a_b", "-a", "a b", "a.b/c"]
# Line breaks (NEL, U+2028 and U+2029 included) and other control characters. U+FFFE/U+FFFF are
# refused by <chart>.textIsYaml instead: a pattern may not contain them (see YAML_UNSAFE).
LINE_BREAKS = ["a\nb", "a\rb", "a\n", "\na", "a\x00b", "a\tb", "a\x0bb", "a\x85b", "a\u2028b", "a\u2029b"]
GO_SPACE = "\\t\\n\\f\\r "  # Go's \\s; Python's also takes \\x0b, \\x1c-\\x1f, NEL and the Unicode separators


def go_form(pattern):
    """The pattern as Go's regexp (the API server's and helm's) reads it: `$` is the end of the
    text, and `\\s` is [\\t\\n\\f\\r ] only."""
    out, i, in_class = [], 0, False
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            pair = pattern[i:i + 2]
            out.append(GO_SPACE if (pair == "\\s" and in_class) else ("[" + GO_SPACE + "]" if pair == "\\s" else pair))
            i += 2
            continue
        if c == "[" and not in_class:
            in_class = True
        elif c == "]" and in_class:
            in_class = False
        out.append(c)
        i += 1
    p = "".join(out)
    return p[:-1] + r"\Z" if p.endswith("$") and not p.endswith("\\$") else p


def probe(pattern, text):
    return re.search(go_form(pattern), text) is not None


def is_string(o):
    t = o.get("type")
    return t == "string" or (isinstance(t, list) and "string" in t)


def walk(o, path=""):
    if not isinstance(o, dict):
        return
    yield path, o
    for k, v in (o.get("properties") or {}).items():
        yield from walk(v, f"{path}.{k}" if path else k)
    if isinstance(o.get("items"), dict):
        yield from walk(o["items"], path + "[]")


def declared(schema, parts):
    o = schema
    for k in parts:
        while isinstance(o, dict) and "properties" not in o and isinstance(o.get("items"), dict):
            o = o["items"]
        props = (o or {}).get("properties") or {}
        if k not in props:
            return False
        o = props[k]
    return True


READ = re.compile(r"\.Values((?:\.[A-Za-z_][A-Za-z0-9_]*)+)|\(\s*\.Values\.([A-Za-z_][A-Za-z0-9_]*)\s*\)((?:\.[A-Za-z_][A-Za-z0-9_]*)+)")


def reads(templates):
    out = set()
    for name, text in templates.items():
        for m in READ.finditer(text):
            path = m.group(1) or ("." + m.group(2) + m.group(3))
            out.add((path.strip("."), name))
    return out


def check(chart, schema, templates):
    """Return (findings, measured) for one chart."""
    findings, strings = [], 0
    for path, o in walk(schema):
        if not path or not is_string(o):
            continue
        strings += 1
        bare = path.replace("[]", "")
        if "enum" in o:
            continue
        pat = o.get("pattern")
        if not pat:
            findings.append(f"{chart}: {path} is a text field with no pattern or enum")
            continue
        if YAML_UNSAFE.search(pat):
            findings.append(f"{chart}: {path} pattern contains a character YAML cannot carry "
                            f"({YAML_UNSAFE.search(pat).group()!r}); write it as a regex escape or leave it to textIsYaml")
            continue
        try:
            re.compile(pat)
        except re.error as e:
            findings.append(f"{chart}: {path} pattern does not compile: {e}")
            continue
        if (chart, bare) not in MULTI_LINE:
            for t in LINE_BREAKS:
                if probe(pat, t):
                    findings.append(f"{chart}: {path} pattern accepts a line break or control character ({t!r})")
                    break
        if NAME_FIELDS.search(bare):
            bad = [t for t in NAME_BAD if probe(pat, t)]
            good = [t for t in NAME_OK if not probe(pat, t)]
            if bad or good:
                findings.append(f"{chart}: {path} is a name field and its pattern is not a DNS-1123 name "
                                f"(accepts {bad}, refuses {good})")
    site = templates.get(CALL_SITE[chart], "")
    call = f'include "{chart}.textIsYaml" .Values'
    first = next((line for line in site.splitlines() if "{{" in line and not line.lstrip().startswith(("{{/*", "{{- /*"))
                  and "*/" not in line), "")
    if f'define "{chart}.textIsYaml"' not in templates.get("_helpers.tpl", ""):
        findings.append(f"{chart}: _helpers.tpl does not define {chart}.textIsYaml")
    if call not in site:
        findings.append(f"{chart}: templates/{CALL_SITE[chart]} does not run {chart}.textIsYaml on .Values")
    elif call not in first:
        findings.append(f"{chart}: templates/{CALL_SITE[chart]} runs {chart}.textIsYaml, but not as its first action, "
                        "so a condition before it can skip it")
    rs = reads(templates)
    for path, name in sorted(rs):
        if path.split(".")[0] in INTERNAL.get(chart, set()):
            continue
        if not declared(schema, path.split(".")):
            findings.append(f"{chart}: templates/{name} reads .Values.{path}, which values.schema.json does not declare")
    return findings, (strings, len(rs))


def load(chart):
    d = os.path.join(ROOT, "charts", chart)
    schema = json.load(open(os.path.join(d, "values.schema.json")))
    templates = {os.path.basename(f): open(f).read() for f in glob.glob(os.path.join(d, "templates", "*"))}
    return schema, templates


def run_all(data):
    findings, void = [], []
    for chart, (schema, templates) in data.items():
        f, (strings, nreads) = check(chart, schema, templates)
        if strings == 0 or nreads == 0:
            void.append(f"{chart}: {strings} text fields and {nreads} template reads found")
        findings += f
    return findings, void


def self_test(data):
    def mutant(label, fn, expect):
        d = copy.deepcopy(data)
        fn(d)
        f, v = run_all(d)
        ok = not v and any(expect in x for x in f)
        print(f"  {'caught' if ok else 'MISSED'}: {label}")
        return ok

    def drop_pattern(d):
        del d["baremetal-host"][0]["properties"]["nodeName"]["pattern"]

    def multi_line(d):
        d["kubernetes-cluster"][0]["properties"]["ironicAuth"]["properties"]["password"]["pattern"] = "^.*$"

    def loose_name(d):
        d["kubernetes-cluster"][0]["properties"]["clusterName"]["pattern"] = r"^[^\x00-\x1f\x7f]*$"

    def go_space_gap(d):
        # the form kubeVip.image had through 0.17.15: Go's \s does not take NEL or U+2028
        d["kubernetes-cluster"][0]["properties"]["kubeVip"]["properties"]["image"]["pattern"] = "^([^\\s\"'`$\\\\]+)?$"

    def no_call(d):
        t = d["kubernetes-cluster"][1]["validate.yaml"]
        d["kubernetes-cluster"][1]["validate.yaml"] = t.replace('include "kubernetes-cluster.textIsYaml" .Values', 'include "kubernetes-cluster.configurationRef" .')

    def gated_call(d):
        t = d["baremetal-host"][1]["node.yaml"]
        line = '{{- $_ := include "baremetal-host.textIsYaml" .Values -}}\n'
        d["baremetal-host"][1]["node.yaml"] = t.replace(line, "").replace("{{- if .Values.nodeName }}\n", "{{- if .Values.nodeName }}\n" + line, 1)

    def unsafe_char(d):
        p = d["kubernetes-cluster"][0]["properties"]["nodeAccess"]["properties"]["password"]
        p["pattern"] = p["pattern"].replace("]*$", "\ufffe]*$")

    def undeclared(d):
        d["baremetal-host"][1]["node.yaml"] += "\n{{ .Values.notDeclaredAnywhere }}\n"

    def nel_only(d):
        # refuses every control character but NEL; Python's \s would refuse NEL too, Go's does not
        d["kubernetes-cluster"][0]["properties"]["kubeVip"]["properties"]["image"]["pattern"] = \
            "^[^\\s\\x00-\\x1f\\x7f-\\x84\\x86-\\x9f\u2028\u2029]*$"

    def space_after_class(d):
        # a \s AFTER a class is outside it: Go reads it as [\t\n\f\r ]
        d["kubernetes-cluster"][0]["properties"]["ironicAuth"]["properties"]["username"]["pattern"] = "^[a-z]\\s?[a-z]*$"

    def items_unpatterned(d):
        del d["kubernetes-cluster"][0]["properties"]["nodeAccess"]["properties"]["sshAuthorizedKeys"]["items"]["pattern"]

    def no_define(d):
        h = d["kubernetes-cluster"][1]["_helpers.tpl"]
        d["kubernetes-cluster"][1]["_helpers.tpl"] = h.replace('define "kubernetes-cluster.textIsYaml"', 'define "kubernetes-cluster.textIsYamlGone"')

    def undeclared_paren(d):
        d["kubernetes-cluster"][1]["_helpers.tpl"] += "\n{{ (.Values.join).cpEndpointPolls }}\n"

    results = [
        mutant("a text field without a pattern", drop_pattern, "nodeName is a text field with no pattern"),
        mutant("a pattern that accepts a line break", multi_line, "ironicAuth.password pattern accepts a line break"),
        mutant("a name field with a one-line pattern only", loose_name, "clusterName is a name field"),
        mutant("a [^\\s...] pattern without the control characters", go_space_gap, "kubeVip.image pattern accepts"),
        mutant("the whole-values check not run", no_call, "does not run kubernetes-cluster.textIsYaml"),
        mutant("the whole-values check behind a condition", gated_call, "but not as its first action"),
        mutant("a pattern holding U+FFFE itself", unsafe_char, "nodeAccess.password pattern contains a character YAML cannot carry"),
        mutant("a template reading an undeclared value", undeclared, "reads .Values.notDeclaredAnywhere"),
        mutant("an undeclared value read through (.Values.x).y", undeclared_paren, "reads .Values.join.cpEndpointPolls"),
        mutant("a pattern Go reads as accepting NEL", nel_only, "kubeVip.image pattern accepts"),
        mutant("a \\s after a character class", space_after_class, "ironicAuth.username pattern accepts"),
        mutant("an array of text without a pattern", items_unpatterned, "sshAuthorizedKeys[] is a text field with no pattern"),
        mutant("the whole-values check not defined", no_define, "does not define kubernetes-cluster.textIsYaml"),
    ]

    # a boolean subschema (JSON Schema allows `true`) must be skipped, not crash the walk
    d = copy.deepcopy(data)
    d["baremetal-host"][0]["properties"]["anything"] = True
    f, v = run_all(d)
    results.append(not f and not v)
    print(f"  {'clean' if results[-1] else 'MISSED'}: a boolean subschema is skipped")

    # the verdict: PASS 0, FAIL 1, VOID 3, and VOID outranks FAIL
    code_clean, _ = verdict(data)
    d = copy.deepcopy(data)
    del d["baremetal-host"][0]["properties"]["nodeName"]["pattern"]
    code_fail, lines_fail = verdict(d)
    d = copy.deepcopy(data)
    d["kubernetes-cluster"] = ({"type": "object", "properties": {}}, d["kubernetes-cluster"][1])
    d["baremetal-host"][0]["properties"]["nodeName"].pop("pattern")
    code_void, lines_void = verdict(d)
    ok = (code_clean, code_fail, code_void) == (0, 1, 3) and any("FAIL:" in x for x in lines_fail) \
        and any("VOID: kubernetes-cluster: 0 text fields" in x for x in lines_void)
    results.append(ok)
    print(f"  {'caught' if ok else 'MISSED'}: verdicts PASS 0 / FAIL 1 / VOID 3, VOID before FAIL (got {code_clean}, {code_fail}, {code_void})")
    return all(results)


def verdict(data):
    """(exit code, lines): VOID (3) outranks FAIL (1), which outranks PASS (0)."""
    findings, void = run_all(data)
    if void:
        return 3, [f"check-text-fields: VOID: {v}" for v in void]
    if findings:
        return 1, [f"check-text-fields: FAIL: {f}" for f in findings]
    return 0, ["check-text-fields: PASS: every text field the charts read is declared, has a form, and stays on one line"]


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--self-test", "--selftest", dest="self_test", action="store_true",
                    help="run the mutants first; exit 0 only if every one is caught")
    args = ap.parse_args()
    try:
        DATA = {c: load(c) for c in CHARTS}
    except (OSError, ValueError) as e:
        print(f"check-text-fields: VOID: {e}")
        sys.exit(3)
    if args.self_test:
        print("check-text-fields self-test:")
        ok = self_test(DATA)
        print(f"check-text-fields self-test: {'PASS' if ok else 'FAIL'}")
        sys.exit(0 if ok else 1)
    code, lines = verdict(DATA)
    print("\n".join(lines))
    sys.exit(code)
