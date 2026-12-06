#!/usr/bin/env python3
"""Screen: the publisher/receiver contract's key table must agree with the publishers.

WHY. docs/IMPLEMENTATION.md section 9.25 moves the blade publishers off their Ironic
credential onto a receiver we own, and its contract subsection declares, per `node.extra`
key, who writes it and who reads it. A contract that can drift from the code it governs is
a decoration. This binds the two in BOTH directions:

  * UNDECLARED WRITE / UNDECLARED READ: the template writes or reads a key the contract does
    not declare. That is a publisher that would bypass the new path.
  * DEAD ENTRY: the contract declares a key that no publisher writes and no reader reads.
  * WRITER MISMATCH / READER MISMATCH: the key exists on both sides but the doc names a
    different script (or none) than the template has. Declared-but-wrong is not agreement.
  * BAD ROW / DUPLICATE KEY: the table itself is malformed.

WHAT IS READ, and where. The publishers are cloud-init `write_files` entries inside
charts/kubernetes-cluster/templates/_helpers.tpl, not files on disk. A block starts at a
`- path: <file>` line and the script name is that path's basename. A WRITE is a JSON-patch
op whose path is `/extra/<key>` (plain or backslash-escaped quotes). A READ is a call of
`resolve-node-extra.sh <key>`. Comment lines (first non-blank character `#`) are ignored on
both sides: the template's comments name keys and scripts that do not run.

THE DOC SIDE. One table, under the heading containing "the publisher/receiver contract",
whose header row begins `| Key |`. Columns: Key, Writer, Blade reader, Secret, Writes.
Keys and scripts are in backticks; `-` means none. Tables elsewhere in the document are
ignored, and so is anything inside a code fence. The section runs from that heading to the
next heading of level 3 or shallower, so `####` sub-headings inside it do not end it.

EXIT CODES: 0 agree, 1 disagree, 2 VOID (a source unparseable or EMPTY, and the VOID is
decided BEFORE any comparison), 64 usage. VOID never shares a code with a finding. Every
run prints how many keys each side yielded, so a run that parsed nothing cannot read as a
pass. `--self-test` runs the case table against synthetic inputs; the Makefile runs it first.
"""
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPL = os.path.join(REPO, "charts", "kubernetes-cluster", "templates", "_helpers.tpl")
DOC = os.path.join(REPO, "docs", "IMPLEMENTATION.md")
SECTION_MARK = "the publisher/receiver contract"
READER = "resolve-node-extra.sh"

PATH_RE = re.compile(r"^\s*-\s+path:\s*(\S+)")
WRITE_RE = re.compile(r'path\\?"\s*:\s*\\?"/extra/([A-Za-z0-9_]+)')
READ_RE = re.compile(r"resolve-node-extra\.sh\s+([A-Za-z0-9_]+)")


class Void(Exception):
    """The screen could not form an opinion. NOT a pass."""


def parse_tpl(text):
    """-> (writes {key: set(script)}, reads {key: set(script)}). Comments ignored."""
    writes, reads, script = {}, {}, "(before any path)"
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = PATH_RE.match(line)
        if m:
            script = os.path.basename(m.group(1))
            continue
        for k in WRITE_RE.findall(line):
            writes.setdefault(k, set()).add(script)
        for k in READ_RE.findall(line):
            reads.setdefault(k, set()).add(READER)
    return writes, reads


def cell(raw):
    """A backticked name, None for `-`, or '?'+text for anything else."""
    raw = raw.strip()
    m = re.fullmatch(r"`([^`]+)`", raw)
    if m:
        return m.group(1)
    return None if raw == "-" else "?" + raw


def parse_doc(text):
    """-> (rows [(key, writer, reader)], problems [str]). Raises Void."""
    lines = text.splitlines()
    heads = [i for i, l in enumerate(lines) if l.startswith("#") and SECTION_MARK in l]
    if len(heads) != 1:
        raise Void("the contract heading containing %r was found %d times, need exactly 1"
                   % (SECTION_MARK, len(heads)))
    fence, in_table, rows, problems = False, False, [], []
    for l in lines[heads[0] + 1:]:
        if l.lstrip().startswith("```"):
            fence = not fence
            continue
        if fence:
            continue
        if re.match(r"#{1,3} ", l):
            break
        s = l.strip()
        if not in_table:
            if s.startswith("|") and s.strip("| ").lower().startswith("key"):
                in_table = True
            continue
        if not s.startswith("|"):
            break
        if set(s) <= set("|-: "):
            continue
        cols = s.strip("|").split("|")
        if len(cols) < 5:
            problems.append("BAD ROW: %d columns, need 5: %s" % (len(cols), s[:60]))
            continue
        key = cell(cols[0])
        if key is None or key.startswith("?"):
            problems.append("BAD ROW: key cell is not a backticked key: %s" % s[:60])
            continue
        if cols[3].strip() not in ("yes", "no"):
            problems.append("BAD ROW: key=%s secret column must be yes or no, got %r"
                            % (key, cols[3].strip()))
            continue
        rows.append((key, cell(cols[1]), cell(cols[2])))
    if not rows and not problems:
        raise Void("the contract section has no key table rows")
    return rows, problems


def compare(writes, reads, rows, problems):
    out = list(problems)
    declared, seen = {}, set()
    for key, writer, reader in rows:
        if key in seen:
            out.append("DUPLICATE KEY: %s is declared more than once" % key)
        seen.add(key)
        declared[key] = (writer, reader)
    for key in sorted(set(writes) | set(reads)):
        if key in declared:
            continue
        if key in writes:
            out.append("UNDECLARED WRITE: key=%s written by %s is not in the contract"
                       % (key, ",".join(sorted(writes[key]))))
        if key in reads:
            out.append("UNDECLARED READ: key=%s read by %s is not in the contract"
                       % (key, ",".join(sorted(reads[key]))))
    for key, (writer, reader) in declared.items():
        if key not in writes and key not in reads:
            out.append("DEAD ENTRY: key=%s is declared but no publisher writes it and no "
                       "reader reads it" % key)
            continue
        want_w = ",".join(sorted(writes.get(key, ()))) or None
        if writer != want_w:
            out.append("WRITER MISMATCH: key=%s contract says %s, template says %s"
                       % (key, writer, want_w))
        want_r = ",".join(sorted(reads.get(key, ()))) or None
        if reader != want_r:
            out.append("READER MISMATCH: key=%s contract says %s, template says %s"
                       % (key, reader, want_r))
    return out


def run(tpl_text, doc_text):
    """-> (exit code, lines). VOID is decided before any comparison."""
    try:
        writes, reads = parse_tpl(tpl_text)
        if not writes:
            raise Void("no /extra/<key> write found in the template")
        if not reads:
            raise Void("no %s <key> read found in the template" % READER)
        rows, problems = parse_doc(doc_text)
    except Void as e:
        return 2, ["VOID: %s -- no reading was taken, this is not a pass" % e]
    head = ("keys found: template writes=%d reads=%d, contract declares=%d"
            % (len(writes), len(reads), len(rows)))
    found = compare(writes, reads, rows, problems)
    if found:
        return 1, [head] + ["FAIL: " + f for f in found]
    return 0, [head, "PASS: the contract and the publishers agree in both directions"]


def self_test():
    tpl = (
        "- path: /etc/kubernetes/publish-a.sh\n"
        "  content: |\n"
        "    P='[{\"op\":\"add\",\"path\":\"/extra/alpha\",\"value\":\"x\"}'\n"
        "    P+=',{\"op\":\"add\",\"path\":\"/extra/beta\",\"value\":\"y\"}'\n"
        "- path: /etc/kubernetes/publish-b.sh\n"
        "  content: |\n"
        "    -d \"[{\\\"op\\\":\\\"add\\\",\\\"path\\\":\\\"/extra/gamma\\\"}]\"\n"
        "    # -d '{\"path\":\"/extra/commented_write\"}'\n"
        "    # bash resolve-node-extra.sh commented_read\n"
        "    V=$(bash /etc/kubernetes/resolve-node-extra.sh beta)\n"
        "    W=$(bash /etc/kubernetes/resolve-node-extra.sh delta)\n")
    hdr = "| Key | Writer | Blade reader | Secret | Writes |\n|---|---|---|---|---|\n"
    R_ALPHA = "| `alpha` | `publish-a.sh` | - | yes | once |\n"
    R_BETA = "| `beta` | `publish-a.sh` | `resolve-node-extra.sh` | no | once |\n"
    R_GAMMA = "| `gamma` | `publish-b.sh` | - | no | once |\n"
    R_DELTA = "| `delta` | - | `resolve-node-extra.sh` | no | n/a |\n"
    good = R_ALPHA + R_BETA + R_GAMMA + R_DELTA

    def doc(rows):
        return "intro\n\n#### Addendum -- the publisher/receiver contract\n\n" + hdr + rows + "\nafter\n"

    n = [0]

    # `must` is the WHOLE output of the run, line for line, in order. It used to be
    # substrings of the joined text, which pinned a message's first words ("DEAD ENTRY:
    # key=omega is declared but no publisher writes it") and nothing after them, and could
    # not see a second finding riding along, a missing summary line, or a finding on the
    # wrong key. Exact list equality fails all three. A case therefore states the
    # complete set of findings its fixture is supposed to raise.
    def expect(name, code, must, must_not, t, d):
        got, lines = run(t, d)
        text = "\n".join(lines)
        n[0] += 1
        errs = [] if got == code else ["wrong exit: %d != %d" % (got, code)]
        if got == code:
            # the exit code is right; only now ask whether it is right FOR THIS REASON
            n[0] += 1
            missing = [m for m in must if m not in lines]
            extra = [l for l in lines if l not in must]
            if missing:
                errs.append("right exit, wrong reason: missing line %r" % missing[0])
            if extra:
                errs.append("right exit, wrong reason: unexpected line %r" % extra[0])
            if not missing and not extra and lines != must:
                errs.append("right exit, wrong reason: lines are the wanted set in the wrong order")
        for s_ in must_not:
            n[0] += 1
            if s_ in text:
                errs.append("unexpected %r" % s_)
        if errs:
            print("SELF-TEST FAIL %s: %s\n%s" % (name, "; ".join(errs), text))
            return 1
        return 0

    def head(w, r, d):
        return "keys found: template writes=%d reads=%d, contract declares=%d" % (w, r, d)

    PASS = "PASS: the contract and the publishers agree in both directions"
    UW_GAMMA = "FAIL: UNDECLARED WRITE: key=gamma written by publish-b.sh is not in the contract"
    DEAD_OMEGA = ("FAIL: DEAD ENTRY: key=omega is declared but no publisher writes it and no "
                  "reader reads it")
    NO_TABLE = ("VOID: the contract section has no key table rows -- no reading was taken, "
                "this is not a pass")

    bad = 0
    bad += expect("agree", 0, [head(3, 2, 4), PASS], ["FAIL", "VOID"], tpl, doc(good))
    bad += expect("undeclared write", 1,
                  [head(3, 2, 3), UW_GAMMA],
                  ["DEAD ENTRY", "UNDECLARED READ", "MISMATCH", "VOID"], tpl,
                  doc(good.replace(R_GAMMA, "")))
    bad += expect("undeclared read", 1,
                  [head(3, 2, 3),
                   "FAIL: UNDECLARED READ: key=delta read by resolve-node-extra.sh is not in "
                   "the contract"],
                  ["UNDECLARED WRITE", "DEAD ENTRY", "MISMATCH"], tpl,
                  doc(good.replace(R_DELTA, "")))
    bad += expect("dead entry", 1,
                  [head(3, 2, 5), DEAD_OMEGA],
                  ["UNDECLARED", "MISMATCH"], tpl,
                  doc(good + "| `omega` | `publish-a.sh` | - | no | once |\n"))
    bad += expect("writer mismatch", 1,
                  [head(3, 2, 4),
                   "FAIL: WRITER MISMATCH: key=gamma contract says publish-a.sh, "
                   "template says publish-b.sh"],
                  ["DEAD ENTRY", "READER MISMATCH", "UNDECLARED"], tpl,
                  doc(good.replace(R_GAMMA, R_GAMMA.replace("publish-b", "publish-a"))))
    bad += expect("reader declared but not in code", 1,
                  [head(3, 2, 4),
                   "FAIL: READER MISMATCH: key=alpha contract says resolve-node-extra.sh, "
                   "template says None"],
                  ["WRITER MISMATCH", "DEAD ENTRY"], tpl,
                  doc(good.replace(R_ALPHA, R_ALPHA.replace("- | yes", "`resolve-node-extra.sh` | yes"))))
    bad += expect("reader in code but not declared", 1,
                  [head(3, 2, 4),
                   "FAIL: READER MISMATCH: key=beta contract says None, "
                   "template says resolve-node-extra.sh"],
                  ["WRITER MISMATCH", "DEAD ENTRY", "UNDECLARED"], tpl,
                  doc(good.replace(R_BETA, R_BETA.replace("`resolve-node-extra.sh`", "-"))))
    # TWO findings from one fixture: both must appear, and nothing else (no MISMATCH).
    bad += expect("both directions at once", 1,
                  [head(3, 2, 4), UW_GAMMA, DEAD_OMEGA],
                  ["MISMATCH"], tpl,
                  doc(good.replace(R_GAMMA, "| `omega` | `publish-b.sh` | - | no | once |\n")))
    bad += expect("duplicate key", 1,
                  [head(3, 2, 5), "FAIL: DUPLICATE KEY: alpha is declared more than once"],
                  ["DEAD ENTRY", "BAD ROW"], tpl, doc(good + R_ALPHA))
    # the malformed row is dropped, so alpha then also reads as an undeclared write
    bad += expect("bad secret cell", 1,
                  [head(3, 2, 3),
                   "FAIL: BAD ROW: key=alpha secret column must be yes or no, got 'maybe'",
                   "FAIL: UNDECLARED WRITE: key=alpha written by publish-a.sh is not in the contract"],
                  ["DUPLICATE", "VOID"], tpl, doc(good.replace("- | yes", "- | maybe")))
    # the two other ways a row is malformed. Each drops the row, so alpha is then also an
    # undeclared write -- stated, not hidden: exact equality would fail without it.
    short = "| `alpha` | `publish-a.sh` | - |"
    bad += expect("row with too few columns", 1,
                  [head(3, 2, 3), "FAIL: BAD ROW: 3 columns, need 5: " + short,
                   "FAIL: UNDECLARED WRITE: key=alpha written by publish-a.sh is not in the contract"],
                  ["DUPLICATE", "VOID"], tpl, doc(good.replace(R_ALPHA, short + "\n")))
    unticked = "| alpha | `publish-a.sh` | - | yes | once |"
    bad += expect("key cell that is not backticked", 1,
                  [head(3, 2, 3), "FAIL: BAD ROW: key cell is not a backticked key: " + unticked,
                   "FAIL: UNDECLARED WRITE: key=alpha written by publish-a.sh is not in the contract"],
                  ["DUPLICATE", "VOID"], tpl, doc(good.replace(R_ALPHA, unticked + "\n")))
    bad += expect("comments are neither writes nor reads", 0, [head(3, 2, 4), PASS],
                  ["commented_write", "commented_read"], tpl, doc(good))
    decoy = ("| Key | Writer | Blade reader | Secret | Writes |\n|-|-|-|-|-|\n"
             "| `zzz` | - | - | no | x |\n\n")
    bad += expect("decoy table outside the section is ignored", 0, [head(3, 2, 4), PASS],
                  ["zzz"], tpl, decoy + doc(good))
    bad += expect("table under a #### sub-heading inside the section is found", 0,
                  [head(3, 2, 4), PASS], ["VOID"], tpl,
                  "#### the publisher/receiver contract\n\nprose\n\n#### The key table\n\n"
                  + hdr + good)
    bad += expect("void: table only after a ### heading ended the section", 2,
                  [NO_TABLE], ["FAIL", "PASS"], tpl,
                  "#### the publisher/receiver contract\n\n### Next\n\n" + hdr + good)
    bad += expect("void: empty template", 2,
                  ["VOID: no /extra/<key> write found in the template -- no reading was "
                   "taken, this is not a pass"],
                  ["FAIL", "PASS"], "", doc(good))
    bad += expect("void: writes but no reader", 2,
                  ["VOID: no resolve-node-extra.sh <key> read found in the template -- no "
                   "reading was taken, this is not a pass"],
                  ["FAIL", "PASS"], tpl.replace("resolve-node-extra.sh", "x.sh"), doc(good))
    bad += expect("void: no heading", 2,
                  ["VOID: the contract heading containing 'the publisher/receiver contract' "
                   "was found 0 times, need exactly 1 -- no reading was taken, this is not a pass"],
                  ["FAIL", "PASS"], tpl, "#### Something else\n" + hdr + good)
    bad += expect("void: two headings", 2,
                  ["VOID: the contract heading containing 'the publisher/receiver contract' "
                   "was found 2 times, need exactly 1 -- no reading was taken, this is not a pass"],
                  ["FAIL", "PASS"], tpl, doc(good) + doc(good))
    bad += expect("void: heading but no table", 2,
                  [NO_TABLE], ["FAIL", "PASS"], tpl,
                  "#### the publisher/receiver contract\n\nprose only\n")
    bad += expect("void: table only inside a code fence", 2,
                  [NO_TABLE], ["FAIL", "PASS"], tpl,
                  "#### the publisher/receiver contract\n```\n" + hdr + good + "```\n")
    if bad:
        print("self-test: %d case(s) FAILED (%d assertions made)" % (bad, n[0]))
        return 1
    print("self-test: all cases passed (%d assertions)" % n[0])
    return 0


_WANT_SELFTEST = False


def main(argv):
    # MODE FLAGS: both spellings accepted, anything else REFUSED (see check-screen-flags.py).
    global _WANT_SELFTEST
    _ALLOWED = {"--self-test", "--selftest"}
    unknown = [a for a in argv if a not in _ALLOWED]
    if unknown:
        print("usage: %s [--self-test|--selftest]" % sys.argv[0], file=sys.stderr)
        print("refusing unrecognised argument(s): %s" % " ".join(unknown), file=sys.stderr)
        print("a mistyped mode flag would otherwise run the OTHER mode and exit 0.",
              file=sys.stderr)
        return 64
    _WANT_SELFTEST = bool(_ALLOWED & set(argv))
    if _WANT_SELFTEST:
        return self_test()
    try:
        with open(TPL, encoding="utf-8") as f:
            tpl = f.read()
        with open(DOC, encoding="utf-8") as f:
            doc = f.read()
    except OSError as e:
        print("VOID: cannot read %s -- no reading was taken, this is not a pass" % e)
        return 2
    code, lines = run(tpl, doc)
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
