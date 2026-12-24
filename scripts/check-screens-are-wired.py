#!/usr/bin/env python3
"""Every scripts/check-*.py must be reachable from the Makefile's `check:` target.

A screen that exists on disk but is never run reports success by never reporting anything,
and every meta-screen derives its list FROM the Makefile, so an unwired screen is invisible
to all of them. This is the guard on that invariant.

REACHABLE means two things at once, and they are two populations:
  (1) the file is named in the RECIPE BODY of some target (a tab-indented line that is not
      a shell comment), AND
  (2) that target's name appears on the `check:` line.
"Referenced somewhere in the Makefile" is a weaker claim (comments, help text, .PHONY),
so it is counted separately and printed beside the real number. Units: one unit is ONE
FILE scripts/check-*.py; "named" counts files, never lines or occurrences.

Two distinct failure remedies, so two distinct messages:
  NO-TARGET        no recipe names the file       -> write a check-<name>: target
  TARGET-NOT-LISTED a target's recipe names it, but the target is not on `check:`
                                                    -> add the target to the `check:` line

NO ALLOWLIST. If one seems needed, the premise (every screen is wired) was measured wrong;
say so rather than adding it.

INHERENT LIMIT, stated rather than worked around: this screen is itself a check-*.py. IF
SOMEONE UNWIRES IT, IT STOPS RUNNING AND CANNOT REPORT ITS OWN ABSENCE. Nothing inside the
repo can fix that; it is only caught by a reviewer reading the `check:` diff.

EXIT CODES: 0 pass, 1 finding, 2 VOID (Makefile absent/unreadable, no `check:` line, an
empty list, or no screens found -- never a pass), 64 usage.
"""
import os
import re
import shutil
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET_RE = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)\s*:(?!=)(.*)$")


def parse_makefile(text):
    """-> (check_list or None, {target: [recipe lines]}). Continuations are joined first."""
    lines, buf = [], ""
    for raw in text.split("\n"):
        if raw.endswith("\\"):
            buf += raw[:-1] + " \x00"   # \x00 keeps the join visible, never matches a name
            continue
        lines.append(buf + raw)
        buf = ""
    if buf:
        lines.append(buf)
    check, targets, cur = None, {}, None
    for ln in lines:
        if ln.startswith("\t"):
            if cur is not None and not ln.strip().startswith("#"):
                targets[cur].append(ln)
            continue
        m = TARGET_RE.match(ln)
        if m and not ln.startswith("."):
            cur = m.group(1)
            targets.setdefault(cur, [])
            if cur == "check":
                check = m.group(2).split("#", 1)[0].split()
        elif ln.strip() and not ln.lstrip().startswith("#"):
            cur = None if not m else cur
    return check, targets


def run(root, out):
    mk = os.path.join(root, "Makefile")
    sdir = os.path.join(root, "scripts")
    try:
        text = open(mk, encoding="utf-8").read()
    except OSError as e:
        out("VOID: cannot read Makefile (%s) -- this is NOT a pass" % e)
        return 2
    try:
        screens = sorted(f for f in os.listdir(sdir)
                         if re.fullmatch(r"check-.+\.py", f))
    except OSError as e:
        out("VOID: cannot list %s (%s) -- this is NOT a pass" % (sdir, e))
        return 2
    check, targets = parse_makefile(text)
    if check is None:
        out("VOID: no `check:` line in the Makefile, so the standing list cannot be derived -- NOT a pass")
        return 2
    if not check:
        out("VOID: the `check:` line is empty; an empty list would make every screen look unwired "
            "or none -- NOT a pass")
        return 2
    if not screens:
        out("VOID: no scripts/check-*.py found in %s; an empty population passes vacuously -- NOT a pass" % sdir)
        return 2

    listed = set(check)
    referenced = 0
    reachable = 0
    bad = []
    for f in screens:
        # `.` is excluded on BOTH sides: a name with a dotted suffix (check-b.py.bak, .orig,
        # .rej) is a different file and must not wire check-b.py. TARGET_RE above keeps `.`
        # on purpose: it matches Makefile target NAMES, where a dot is legal (foo.o:).
        pat = re.compile(r"(?<![A-Za-z0-9_.-])(?:scripts/)?" + re.escape(f) + r"(?![A-Za-z0-9_.-])")
        if pat.search(text):
            referenced += 1
        owners = sorted(t for t, body in targets.items() if any(pat.search(l) for l in body))
        wired = [t for t in owners if t in listed]
        if wired:
            reachable += 1
        elif owners:
            bad.append("TARGET-NOT-LISTED: scripts/%s is run by target(s) %s, none of which is on the "
                       "`check:` line; add one to it" % (f, ", ".join(owners)))
        else:
            bad.append("NO-TARGET: scripts/%s is named in no target's recipe body; write a "
                       "check-<name>: target and add it to the `check:` line" % f)
    out("screens on disk (files): %d" % len(screens))
    out("referenced anywhere in the Makefile (files): %d" % referenced)
    out("reachable = named in a recipe of a target on `check:` (files): %d" % reachable)
    out("limit: if this screen is unwired it stops running and cannot report its own absence.")
    if bad:
        for b in bad:
            out("FAIL " + b)
        return 1
    out("PASS -- %d of %d screens are reachable from `check:`." % (reachable, len(screens)))
    return 0


def self_test():
    checks = []

    def case(name, cond, detail=""):
        checks.append(cond)
        print("%s %s %s" % ("ok  " if cond else "FAIL", name, "" if cond else detail))

    def go(root):
        buf = []
        rc = run(root, buf.append)
        return rc, "\n".join(buf)

    def mktree(base, mk, files):
        os.makedirs(os.path.join(base, "scripts"))
        if mk is not None:
            open(os.path.join(base, "Makefile"), "w").write(mk)
        for f in files:
            open(os.path.join(base, "scripts", f), "w").write("#\n")
        return base

    tmp = tempfile.mkdtemp(prefix="wired-st-")
    try:
        base_mk = "check: check-a   # std\ncheck-a:\n\tpython3 -I scripts/check-a.py\n"
        rc, t = go(mktree(os.path.join(tmp, "ok"), base_mk, ["check-a.py"]))
        case("synthetic wired tree passes", rc == 0 and "PASS -- 1 of 1" in t, t)

        rc, t = go(mktree(os.path.join(tmp, "nt"), base_mk, ["check-a.py", "check-b.py"]))
        case("file absent from every recipe -> FAIL NO-TARGET naming it",
             rc == 1 and "NO-TARGET: scripts/check-b.py" in t and "TARGET-NOT-LISTED" not in t, t)

        mk = base_mk + "check-b:\n\tpython3 -I scripts/check-b.py\n"
        rc, t = go(mktree(os.path.join(tmp, "nl"), mk, ["check-a.py", "check-b.py"]))
        case("target exists but not on check: -> FAIL TARGET-NOT-LISTED, distinct text",
             rc == 1 and "TARGET-NOT-LISTED: scripts/check-b.py" in t and "NO-TARGET" not in t, t)

        mk = base_mk + "# scripts/check-b.py mentioned only here\n.PHONY: scripts/check-b.py\n"
        rc, t = go(mktree(os.path.join(tmp, "ref"), mk, ["check-a.py", "check-b.py"]))
        case("mere reference (comment/.PHONY) is NOT reachable; referenced count shows it",
             rc == 1 and "NO-TARGET: scripts/check-b.py" in t
             and "referenced anywhere in the Makefile (files): 2" in t
             and "reachable = named in a recipe of a target on `check:` (files): 1" in t, t)

        mk = "check: check-a\ncheck-a:\n\t# scripts/check-a.py only in a shell comment\n"
        rc, t = go(mktree(os.path.join(tmp, "cm"), mk, ["check-a.py"]))
        case("a recipe COMMENT does not count as running it", rc == 1 and "NO-TARGET" in t, t)

        mk = "check: check-a\ncheck-a:\n\tpython3 -I scripts/check-a.py && \\\n\t\tpython3 -I scripts/check-b.py\n"
        rc, t = go(mktree(os.path.join(tmp, "cont"), mk, ["check-a.py", "check-b.py"]))
        case("a continuation line inside a recipe counts", rc == 0 and "PASS -- 2 of 2" in t, t)

        rc, t = go(mktree(os.path.join(tmp, "nomk"), None, ["check-a.py"]))
        case("absent Makefile -> VOID exit 2, text distinct from FAIL",
             rc == 2 and "VOID: cannot read Makefile" in t and "FAIL" not in t, t)

        rc, t = go(mktree(os.path.join(tmp, "nochk"), "all:\n\ttrue\n", ["check-a.py"]))
        case("no check: line -> VOID, not a vacuous pass",
             rc == 2 and "no `check:` line" in t and "PASS --" not in t, t)

        rc, t = go(mktree(os.path.join(tmp, "empty"), "check:   # nothing\n", ["check-a.py"]))
        case("empty check: list -> VOID, not a pass",
             rc == 2 and "`check:` line is empty" in t and "PASS --" not in t, t)

        rc, t = go(mktree(os.path.join(tmp, "noscr"), base_mk, []))
        case("no screens on disk -> VOID, not a vacuous pass",
             rc == 2 and "no scripts/check-*.py" in t and "PASS --" not in t, t)

        # real repo
        # unsorted on purpose (#247): only counted
        n_disk = len([f for f in os.listdir(os.path.join(REPO, "scripts"))
                      if re.fullmatch(r"check-.+\.py", f)])
        rc, t = go(REPO)
        case("real repo passes with every screen reachable",
             rc == 0 and ("PASS -- %d of %d" % (n_disk, n_disk)) in t and n_disk > 0, t)

        # planted impossible filename in a COPY of the real tree
        cp = os.path.join(tmp, "copy")
        os.makedirs(os.path.join(cp, "scripts"))
        shutil.copy(os.path.join(REPO, "Makefile"), cp)
        # unsorted on purpose (#247): copies files into a fixture tree; order-free
        for f in os.listdir(os.path.join(REPO, "scripts")):
            if re.fullmatch(r"check-.+\.py", f):
                shutil.copy(os.path.join(REPO, "scripts", f), os.path.join(cp, "scripts", f))
        planted = "check-zzz-planted-impossible.py"
        open(os.path.join(cp, "scripts", planted), "w").write("#\n")
        rc, t = go(cp)
        case("planted impossible file in a copy of the real tree is named in the FAIL",
             rc == 1 and ("NO-TARGET: scripts/%s" % planted) in t, t)
        case("...and the real files in that copy are still counted (right dir scanned)",
             ("screens on disk (files): %d" % (n_disk + 1)) in t, t)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("self-test assertions: %d" % len(checks))
    return 0 if all(checks) else 1


def main(argv):
    if {"--self-test", "--selftest"} & set(argv):
        return self_test()
    return run(REPO, print)


_WANT_SELFTEST = False

if __name__ == "__main__":
    # MODE FLAGS: both spellings accepted, anything else REFUSED (exit 64), never falling
    # through to the real run. Inlined: the Makefile runs these under `python3 -I`.
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.stderr.write("a mistyped mode flag would otherwise run the OTHER mode and exit 0.\n")
        sys.exit(64)
    _WANT_SELFTEST = bool({"--self-test", "--selftest"} & set(sys.argv[1:]))
    sys.exit(main(sys.argv[1:]))
