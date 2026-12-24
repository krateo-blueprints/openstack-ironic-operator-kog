#!/usr/bin/env python3
"""External arms for the two meta-screens: scripts/check-screen-flags.py and
scripts/check-screens-are-wired.py (issue #236).

THE PROBLEM. A screen's own `--self-test` is the oracle for its own rules, so a
meta-screen that audits the OTHER screens is its own oracle: its self-test cannot observe
its own harness failing to fail. Measured 2026-12-06: disabling the runtime unknown-flag
guard in check-transition-gates.py (`if _unknown:` -> `if False and _unknown:`) made that
screen ACCEPT `--bogus-flag-xyz` while check-screen-flags still exited 0 -- it classifies
SOURCE TEXT and never runs a screen.

THE METHOD. Here each meta-screen is a SUBJECT, never the oracle. Every arm builds a
fixture tree in a temp dir, runs the subject as a child process through its CLI, and
asserts the EXACT message and exit code. Behaviour is preferred over text: the two
helper functions of check-screen-flags are driven too, in a child process, against
synthetic screens whose behaviour is chosen per arm.

FOUR THINGS RUN IN ONE INVOCATION, in this order, and the verdict is VOID unless the
instrument is shown able to both pass and fail:
  1. CONTROLS. Every arm must FAIL against a dead subject (exits 0, prints nothing) and
     against a crashing subject. An arm that survives either has no positive assertion
     and cannot detect anything. The crashing subject must be reported as a crash, not
     as a quiet mismatch (#233: an arm that crashes is not an arm that detects).
  2. BASELINE. Every arm must PASS against the real subjects.
  3. MUTATIONS. For each rule, the rule is mutated out of a COPY of the subject (the
     mutation is asserted to land exactly once, anchored on the code line) and the named
     arm must FAIL with a non-crash finding. A survivor is a rule no arm covers.
  4. RESIDUE. Mutants that cannot be killed are listed with the reason; each is run
     against every light arm and must STILL survive, so a residue entry that becomes
     coverable is a finding rather than a stale excuse.

EXIT CODES: 0 clean, 1 finding, 2 VOID (not a pass), 64 usage.
"""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FLAGS = "check-screen-flags.py"
WIRED = "check-screens-are-wired.py"
PY = sys.executable
TMPS = []


# --------------------------------------------------------------------------- plumbing
def tmp():
    d = tempfile.mkdtemp(prefix="meta-arms-")
    TMPS.append(d)
    return d


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    if mode:
        os.chmod(path, mode)


def run(argv, cwd):
    r = subprocess.run([PY, "-I"] + argv, cwd=cwd,
                       capture_output=True, text=True, timeout=600)
    return r.returncode, r.stdout, r.stderr


def seeded_env():
    """PYTHONHASHSEED=0 with every other PYTHON* variable removed. `-I` implies `-E`, which
    IGNORES PYTHONHASHSEED, so an arm that needs a fixed set order runs its subject under
    `-s` (keeps no_user_site) with this environment instead."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    env["PYTHONHASHSEED"] = "0"
    return env


class Check:
    """Findings of ONE arm. A finding beginning CRASH: is a Traceback in the subject's
    output; it is kept apart so a crash can never be the only reason a mutant counts as
    killed."""

    def __init__(self):
        self.fails = []

    def seen(self, label, rc, out, err):
        if "Traceback" in out or "Traceback" in err:
            self.fails.append("CRASH: %s: subject printed a Traceback" % label)

    def eq(self, label, got, want):
        if got != want:
            self.fails.append("%s: got %r, want %r" % (label, got, want))

    def has(self, label, text, needle):
        if needle not in text:
            self.fails.append("%s: missing %r in output %r" % (label, needle, text[-400:]))

    def lacks(self, label, text, needle):
        if needle in text:
            self.fails.append("%s: unexpected %r in output" % (label, needle))

    def line(self, label, text, want):
        if want not in text.split("\n"):
            self.fails.append("%s: no output line exactly %r; output was %r" % (label, want, text[-500:]))

    def real_fails(self):
        return [f for f in self.fails if not f.startswith(("CRASH:", "VOID-ARM:"))]

    def voids(self):
        return [f for f in self.fails if f.startswith("VOID-ARM:")]


class Subject:
    def __init__(self, name, text):
        self.name, self.text = name, text
        self._mirror = None

    def install(self, root, as_name=None):
        write(os.path.join(root, "scripts", as_name or self.name), self.text)
        return os.path.join(root, "scripts", as_name or self.name)

    def mirror(self):
        """Every tracked file of the real repo, this subject swapped in. For the arms that
        run the subject's own mode flag: its live arms execute OTHER screens, which need
        charts/, manifests/ and the rest."""
        if self._mirror is None:
            d = tmp()
            for rel in subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True,
                                      check=True).stdout.decode().split("\0"):
                if rel and os.path.isfile(os.path.join(REPO, rel)):
                    os.makedirs(os.path.dirname(os.path.join(d, rel)) or d, exist_ok=True)
                    shutil.copy(os.path.join(REPO, rel), os.path.join(d, rel))
            self.install(d)
            self._mirror = d
        return self._mirror


def real(name):
    with open(os.path.join(REPO, "scripts", name), encoding="utf-8") as fh:
        return Subject(name, fh.read())


ARMS = {FLAGS: [], WIRED: []}   # subject name -> [(arm name, fn, heavy)]


def arm(subject, name, heavy=False):
    def deco(fn):
        ARMS[subject].append((name, fn, heavy))
        return fn
    return deco


# ===================================================================== check-screen-flags
FILLER = 12


def okline(name, kind):
    return "    ok    " + name.ljust(44) + " " + kind


def itemline(name, why):
    return "    " + name.ljust(44) + " " + why


def flags_tree(subj, screens, fillers=FILLER, makefile=None):
    """screens: {relpath: source}. One check-<stem> target per file, all on `check:`."""
    root = tmp()
    paths = dict(screens)
    for i in range(fillers):
        paths["scripts/fill%02d.py" % i] = "print('x')\n"
    names, body = [], ""
    for rel, src in sorted(paths.items()):
        write(os.path.join(root, rel), src)
        t = "check-" + re.sub(r"[^A-Za-z0-9]", "-", rel)
        names.append(t)
        body += "%s:\n\t@python3 -I %s\n" % (t, rel)
    write(os.path.join(root, "Makefile"),
          makefile if makefile is not None else "check: %s\n\n%s" % (" ".join(names), body))
    subj.install(root)
    return root


def flags_run(c, label, subj, root, args=()):
    rc, out, err = run([os.path.join(root, "scripts", FLAGS)] + list(args), root)
    c.seen(label, rc, out, err)
    return rc, out, err


GUARD = 'import sys\n_WANT_SELFTEST = False\n_ALLOWED = {"--self-test", "--selftest"}\n'
GPOS = ('import sys\nif sys.argv[1:2] and sys.argv[1] in ("--selftest", "--self-test"):\n    pass\n'
        'if sys.argv[1:] and sys.argv[1].startswith("--"):\n    sys.exit(64)\n')
APBOTH = 'import argparse\nap = argparse.ArgumentParser()\nap.add_argument("--selftest", "--self-test", action="store_true")\n'
APBOTH2 = 'import argparse\nap = argparse.ArgumentParser()\nap.add_argument("--self-test", "--selftest", action="store_true")\n'
APONE = 'import argparse\nap = argparse.ArgumentParser()\nap.add_argument("--selftest", action="store_true")\n'
BARE = 'import sys\nif "--self-test" in sys.argv:\n    pass\n'
SH_CASE = '#!/usr/bin/env bash\ncase "${1:-}" in\n  --self-test|--selftest) x ;;\n  --*) exit 64 ;;\nesac\n'
SH_CASE_REV = '#!/usr/bin/env bash\ncase "${1:-}" in\n  --selftest|--self-test) x ;;\n  --*) exit 64 ;;\nesac\n'
SH_QUOTED = ('#!/usr/bin/env bash\nif [ "$1" = "--self-test" ] || [ "$1" = "--selftest" ]; then x; fi\n'
             'case "$1" in\n  --*) exit 64 ;;\nesac\n')
SH_NOREFUSE = '#!/usr/bin/env bash\ncase "${1:-}" in\n  --self-test|--selftest) x ;;\nesac\n'
SH_ONE = '#!/usr/bin/env bash\ncase "${1:-}" in\n  --self-test) x ;;\n  --*) exit 64 ;;\nesac\n'
# a python script whose first line mentions `sh`: only the `"python" not in` clause keeps
# it out of the shell branch
PY_SH_SHEBANG = ('#!/usr/bin/env python3 # sh helper\nimport sys\n_WANT_SELFTEST = False\n'
                 '_ALLOWED = {"--self-test", "--selftest"}\nx = ("--self-test", "--selftest")\n')
UNKNOWN = "def run_checks():\n    pass\n# a self-test lives here somewhere\n"
GPOS_NO_STARTSWITH = 'import sys\nif sys.argv[1:2] and sys.argv[1] in ("--selftest", "--self-test"):\n    pass\n'
AP_NO_IMPORT = 'ap.add_argument("--selftest", "--self-test", action="store_true")\n'
MSG_ONE = "argparse accepts only ONE spelling; add the other as an alias"
MSG_BARE = 'bare `"--flag" in sys.argv`: a typo silently runs the other mode and exits 0'
MSG_SH = ("shell: needs BOTH spellings and a `--*)` arm refusing the rest; "
          "without it a typo falls through to the real work")
HEAD_FAIL = "FAIL -- %d screen(s) do not accept both spellings and refuse the rest:"


def counts(n_with, n_without):
    return "  %d screen(s) with a mode flag, %d without" % (n_with, n_without)


def make_ok_arm(label, rel, src, kind):
    @arm(FLAGS, "flags/classify-%s" % label)
    def _a(subj, c):
        root = flags_tree(subj, {rel: src})
        rc, out, err = flags_run(c, label, subj, root)
        c.eq("exit", rc, 0)
        c.line("ok line", out, okline(os.path.basename(rel), kind))
        c.line("count line", out, counts(1, FILLER))
        c.lacks("no FAIL", out, "FAIL --")
        c.lacks("no VOID", out, "VOID")
    return _a


for _l, _rel, _src, _k in [
    ("guard", "scripts/g.py", GUARD, "guard"),
    ("guard-positional", "scripts/gp.py", GPOS, "guard-positional"),
    ("argparse-both", "scripts/ab.py", APBOTH, "argparse-both"),
    ("argparse-both-reversed", "scripts/ab2.py", APBOTH2, "argparse-both"),
    ("shell-case", "scripts/s1.sh", SH_CASE, "shell-guarded"),
    ("shell-case-reversed", "scripts/s2.sh", SH_CASE_REV, "shell-guarded"),
    ("shell-quoted", "scripts/s3.sh", SH_QUOTED, "shell-guarded"),
    ("python-shebang-naming-sh", "scripts/p1.py", PY_SH_SHEBANG, "guard"),
]:
    make_ok_arm(_l, _rel, _src, _k)


def make_fail_arm(label, rel, src, msg):
    @arm(FLAGS, "flags/classify-%s" % label)
    def _a(subj, c):
        root = flags_tree(subj, {rel: src})
        rc, out, err = flags_run(c, label, subj, root)
        c.eq("exit", rc, 1)
        c.line("heading", out, HEAD_FAIL % 1)
        c.line("finding", out, itemline(os.path.basename(rel), msg))
        c.lacks("no VOID", out, "VOID")
        c.lacks("not accepted as ok", out, "ok    " + os.path.basename(rel))
    return _a


SH_QUOTED_CASE = ('#!/usr/bin/env bash\ncase "${1:-}" in\n  "--self-test"|"--selftest") x ;;\n  --*) exit 64 ;;\nesac\n')
GUARD_NO_ALLOWED = 'import sys\n_WANT_SELFTEST = False\n'
GPOS_REV = ('import sys\nif sys.argv[1:2] and sys.argv[1] in ("--self-test", "--selftest"):\n    pass\n'
            'if sys.argv[1:] and sys.argv[1].startswith("--"):\n    sys.exit(64)\n')
make_ok_arm("shell-quoted-case", "scripts/s6.sh", SH_QUOTED_CASE, "shell-guarded")
make_ok_arm("guard-positional-reversed", "scripts/gp2.py", GPOS_REV, "guard-positional")
make_fail_arm("argparse-one", "scripts/a1.py", APONE, MSG_ONE)
make_fail_arm("bare", "scripts/b1.py", BARE, MSG_BARE)
make_fail_arm("shell-no-refusing-arm", "scripts/s4.sh", SH_NOREFUSE, MSG_SH)
make_fail_arm("shell-one-spelling", "scripts/s5.sh", SH_ONE, MSG_SH)


def make_void_arm(label, rel, src):
    @arm(FLAGS, "flags/classify-%s" % label)
    def _a(subj, c):
        root = flags_tree(subj, {rel: src})
        rc, out, err = flags_run(c, label, subj, root)
        c.eq("exit", rc, 2)
        c.line("heading", out, "VOID -- 1 screen(s) have a self-test whose flag handling is unrecognised.")
        c.line("finding", out, itemline(os.path.basename(rel),
                                        "a self-test exists but its flag mechanism was not recognised"))
        c.line("why", out, "  An unrecognised shape is where the next silent-wrong-mode screen would hide.")
        c.lacks("not a FAIL", out, "FAIL --")
    return _a


make_void_arm("unknown", "scripts/u1.py", UNKNOWN)
make_void_arm("guard-needs-allowed", "scripts/u4.py", GUARD_NO_ALLOWED)
make_void_arm("guard-positional-needs-startswith", "scripts/u2.py", GPOS_NO_STARTSWITH)
make_void_arm("argparse-needs-the-import", "scripts/u3.py", AP_NO_IMPORT)


@arm(FLAGS, "flags/no-self-test-is-skipped-not-failed")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/g.py": GUARD})
    rc, out, err = flags_run(c, "skip", subj, root)
    c.eq("exit", rc, 0)
    c.line("12 skipped, 1 counted", out, counts(1, FILLER))
    c.lacks("fillers are not findings", out, "fill00.py")


@arm(FLAGS, "flags/header-counts-add-up")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/g.py": GUARD, "scripts/gp.py": GPOS, "scripts/a1.py": APONE}, fillers=11)
    rc, out, err = flags_run(c, "counts", subj, root)
    c.eq("exit", rc, 1)
    c.line("3 with a flag (2 ok + 1 bad), 11 without", out, counts(3, 11))


SORT_NAMES = ["zeta", "mu", "eta", "beta", "alpha", "omega", "pi", "kappa"]
VOID_SORT = ("VOID-ARM: this interpreter's seeded set order equals sorted order (or could not be "
             "computed), so this arm cannot observe the sort")


def sort_arm_body(subj, c, names, as_subject=None):
    """The sorted-order arm over a chosen name set. Returns True if the subject was run,
    False if the arm VOIDed (precondition false). The subject sorts a SET of path strings;
    under `-I` the hash seed is randomised (an unsorted set equals sorted with probability
    1/n!), so the subject runs under `-s` + PYTHONHASHSEED=0 where the unsorted order is
    FIXED, and the arm PROVES that fixed order differs from sorted by replaying the
    subject's own insertion sequence."""
    root = flags_tree(as_subject or subj, {"scripts/%s.py" % n: GUARD for n in names})
    mk = open(os.path.join(root, "Makefile")).read()
    seq = re.findall(r"((?:scripts|tests|hack|local)/[A-Za-z0-9_./-]+\.(?:py|sh))", mk)
    probe = ("import json,sys\ns=set()\nfor r in json.loads(sys.argv[1]):\n    s.add(r)\n"
             "print(json.dumps([r for r in s if r[8:-3] in json.loads(sys.argv[2])]))")
    pr = subprocess.run([PY, "-s", "-c", probe, json.dumps(seq), json.dumps(names)], cwd=root,
                        capture_output=True, text=True, env=seeded_env())
    unsorted_order = json.loads(pr.stdout) if pr.returncode == 0 else None
    if unsorted_order is None or unsorted_order == ["scripts/%s.py" % n for n in sorted(names)]:
        c.fails.append(VOID_SORT)
        return False
    r = subprocess.run([PY, "-s", os.path.join(root, "scripts", FLAGS)],
                       cwd=root, capture_output=True, text=True, env=seeded_env())
    c.seen("sorted", r.returncode, r.stdout, r.stderr)
    got = [ln.split()[1] for ln in r.stdout.split("\n") if ln.startswith("    ok ")]
    c.eq("exit", r.returncode, 0)
    c.eq("order", got, ["%s.py" % n for n in sorted(names)])
    return True


@arm(FLAGS, "flags/ok-lines-sorted-by-path")
def _a(subj, c):
    sort_arm_body(subj, c, SORT_NAMES)


def is_void(res):
    """True if any arm result carries a VOID-ARM -- the one predicate the baseline and
    mutation phases use to decide 'could not measure'."""
    return any(c.voids() for c in res.values())


def find_sorted_equal_names():
    """A name set whose seeded set order EQUALS sorted order, searched in one child process
    over a small pool under the same flags the arm uses. None if the pool has none."""
    import itertools
    pool = ["check-%s" % ch for ch in "abcdefghijkl"]
    cands = [list(x) for n in (2, 3, 4) for x in itertools.combinations(pool, n)]
    probe = ("import json,sys\nout=None\nfor names in json.loads(sys.argv[1]):\n"
             "    seq = sorted(['scripts/fill%02d.py' % i for i in range(" + str(FILLER) + ")] "
             "+ ['scripts/%s.py' % n for n in names])\n    s = set()\n    for r in seq:\n        s.add(r)\n"
             "    if [r for r in s if r[8:-3] in names] == ['scripts/%s.py' % n for n in sorted(names)]:\n"
             "        out = names\n        break\nprint(json.dumps(out))")
    r = subprocess.run([PY, "-s", "-c", probe, json.dumps(cands)], capture_output=True, text=True,
                       env=seeded_env())
    return json.loads(r.stdout) if r.returncode == 0 else None


def void_path_check(c, names):
    # A HARNESS CHECK, not a subject arm: it never depends on the subject, so the dead- and
    # crashing-subject controls do not apply to it. Its own control is in main(): the same
    # check over a name set whose order differs from sorted must FAIL.
    #
    # DRIVES THE SAFETY NET. The VOID-ARM branch of the sorted-order arm only fires when the
    # interpreter's seeded set order happens to equal sorted order, so nothing else ever runs
    # it -- and a broken marker would fail silently on the day it mattered. A name set with
    # exactly that property is SEARCHED for (no hard-coded pair: it is a fact about the
    # interpreter) and the arm is driven on it. The expected VOID lives in a LOCAL Check, so
    # it never reaches the run's own void list: the arm's success is the safety net firing.
    inner = Check()
    stub = Subject(FLAGS, 'open("RAN", "w").write("x")\n')
    ran = sort_arm_body(stub, inner, names, as_subject=stub)
    c.eq("the arm reports it did not run the subject", ran, False)
    c.eq("the exact VOID-ARM message", inner.fails, [VOID_SORT])
    c.eq("classified VOID by the predicate the run uses", is_void({"inner": inner}), True)
    c.eq("and is neither a kill nor a crash", inner.real_fails(), [])
    c.eq("the subject was never executed", [d for d in TMPS if os.path.exists(os.path.join(d, "RAN"))], [])


@arm(FLAGS, "flags/ok-lines-still-printed-beside-a-fail")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/g.py": GUARD, "scripts/a1.py": APONE})
    rc, out, err = flags_run(c, "mixed", subj, root)
    c.eq("exit", rc, 1)
    c.line("ok line", out, okline("g.py", "guard"))
    c.line("fail line", out, itemline("a1.py", MSG_ONE))
    if "FAIL --" in out and okline("g.py", "guard") in out:
        c.eq("ok line precedes the FAIL heading", out.index(okline("g.py", "guard")) < out.index("FAIL --"), True)


@arm(FLAGS, "flags/void-outranks-fail")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/u1.py": UNKNOWN, "scripts/a1.py": APONE})
    rc, out, err = flags_run(c, "void+fail", subj, root)
    c.eq("exit is the VOID code", rc, 2)
    c.has("VOID printed", out, "VOID -- 1 screen(s)")
    c.lacks("the FAIL is NOT printed (pinned: VOID returns first)", out, "FAIL --")


@arm(FLAGS, "flags/zero-matched-is-void")
def _a(subj, c):
    root = flags_tree(subj, {})
    rc, out, err = flags_run(c, "all skipped", subj, root)
    c.eq("exit", rc, 2)
    c.line("message", out, "VOID: zero screens matched a known mechanism, so this measured nothing.")
    c.lacks("no pass", out, "ok    ")


@arm(FLAGS, "flags/void-no-makefile")
def _a(subj, c):
    root = tmp()
    subj.install(root)
    rc, out, err = flags_run(c, "no Makefile", subj, root)
    c.eq("exit", rc, 2)
    c.line("message", out, "VOID: no Makefile, so the screen list cannot be derived.")


@arm(FLAGS, "flags/void-no-check-target")
def _a(subj, c):
    # `check-all:` must NOT satisfy `^check:`
    root = flags_tree(subj, {}, makefile="check-all: check-x\ncheck-x:\n\t@python3 -I scripts/fill00.py\n")
    rc, out, err = flags_run(c, "no check:", subj, root)
    c.eq("exit", rc, 2)
    c.line("message", out, "VOID: no `check:` target found; cannot derive the screen list.")


@arm(FLAGS, "flags/void-zero-derived")
def _a(subj, c):
    # a target on `check:` whose name lacks the `check-` prefix is not a screen target
    root = flags_tree(subj, {}, makefile="check: lint\nlint:\n\t@python3 -I scripts/fill00.py\n")
    rc, out, err = flags_run(c, "zero derived", subj, root)
    c.eq("exit", rc, 2)
    c.line("message", out, "VOID: derived zero screens from the Makefile. A clean run over zero is not a pass.")


@arm(FLAGS, "flags/void-implausibly-few")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/g.py": GUARD}, fillers=8)   # 9 files
    rc, out, err = flags_run(c, "nine files", subj, root)
    c.eq("exit", rc, 2)
    c.line("message", out, "VOID: derived only 9 screen(s) from `check:`, which is implausibly few --")
    c.line("second line", out, "      the Makefile shape probably changed. Refusing to report a pass.")


@arm(FLAGS, "flags/ten-files-is-enough")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/g.py": GUARD}, fillers=9)   # exactly 10 files
    rc, out, err = flags_run(c, "ten files", subj, root)
    c.eq("exit", rc, 0)
    c.lacks("not VOID", out, "VOID")
    c.line("counted", out, counts(1, 9))


@arm(FLAGS, "flags/only-check-prefixed-targets-are-read")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/g.py": GUARD})
    mk = open(os.path.join(root, "Makefile")).read()
    mk = mk.replace("check: ", "check: lint ", 1) + "lint:\n\t@python3 -I scripts/lintbare.py\n"
    write(os.path.join(root, "Makefile"), mk)
    write(os.path.join(root, "scripts/lintbare.py"), BARE)
    rc, out, err = flags_run(c, "non-check target", subj, root)
    c.eq("exit", rc, 0)
    c.line("the real screen was audited", out, counts(1, FILLER))
    c.lacks("bare screen under `lint` is not audited", out, "lintbare.py")


@arm(FLAGS, "flags/nonexistent-paths-are-not-counted")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/g.py": GUARD}, fillers=8)   # 9 real files
    mk = open(os.path.join(root, "Makefile")).read()
    mk += "check-ghost:\n\t@python3 -I scripts/ghost.py\n"
    mk = mk.replace("check: ", "check: check-ghost ", 1)
    write(os.path.join(root, "Makefile"), mk)
    rc, out, err = flags_run(c, "ghost", subj, root)
    c.eq("exit (9 real files is still too few)", rc, 2)
    c.line("message counts only existing files", out,
           "VOID: derived only 9 screen(s) from `check:`, which is implausibly few --")


@arm(FLAGS, "flags/directories-and-extensions")
def _a(subj, c):
    screens = {
        "tests/t1.py": BARE, "hack/h1.py": BARE, "local/l1.sh": SH_NOREFUSE,
        "other/o1.py": BARE,          # directory not in the list: invisible
        "scripts/x1.txt": BARE,       # extension not py/sh: invisible
    }
    root = flags_tree(subj, screens)
    rc, out, err = flags_run(c, "dirs", subj, root)
    c.eq("exit", rc, 1)
    c.line("heading counts exactly the three visible", out, HEAD_FAIL % 3)
    got = [ln.split()[0] for ln in out.split("\n")
           if ln.startswith("    ") and ln.split() and ln.split()[0].endswith((".py", ".sh"))]
    c.eq("findings in path order", got, ["h1.py", "l1.sh", "t1.py"])
    c.lacks("other/ not scanned", out, "o1.py")
    c.lacks(".txt not scanned", out, "x1.txt")


@arm(FLAGS, "flags/a-screen-in-two-targets-counts-once")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/g.py": GUARD})
    mk = open(os.path.join(root, "Makefile")).read()
    mk = mk.replace("check: ", "check: check-again ", 1) + "check-again:\n\t@python3 -I scripts/g.py\n"
    write(os.path.join(root, "Makefile"), mk)
    rc, out, err = flags_run(c, "dup", subj, root)
    c.eq("exit", rc, 0)
    c.line("counted once", out, counts(1, FILLER))
    c.eq("one ok line", len([ln for ln in out.split("\n") if ln.startswith("    ok ")]), 1)


@arm(FLAGS, "flags/skips-itself")
def _a(subj, c):
    root = flags_tree(subj, {"scripts/g.py": GUARD})
    mk = open(os.path.join(root, "Makefile")).read()
    mk = mk.replace("check: ", "check: check-me ", 1) + "check-me:\n\t@python3 -I scripts/%s\n" % FLAGS
    write(os.path.join(root, "Makefile"), mk)
    rc, out, err = flags_run(c, "self listed", subj, root)
    c.eq("exit", rc, 0)
    c.lacks("never classifies its own file", out, FLAGS)
    c.line("count excludes itself", out, counts(1, FILLER))


@arm(FLAGS, "flags/pinned-comment-lines-in-a-body-count")
def _a(subj, c):
    # PINS CURRENT BEHAVIOUR: the body pattern accepts column-0 `#` lines, so a screen
    # path appearing ONLY in a comment under a check- target is audited.
    root = flags_tree(subj, {"scripts/g.py": GUARD})
    write(os.path.join(root, "scripts/commented.py"), BARE)
    mk = open(os.path.join(root, "Makefile")).read()
    mk += "check-cm:\n# scripts/commented.py is only mentioned here\n\t@true\n"
    mk = mk.replace("check: ", "check: check-cm ", 1)
    write(os.path.join(root, "Makefile"), mk)
    rc, out, err = flags_run(c, "comment", subj, root)
    c.eq("exit", rc, 1)
    c.line("the comment-only file is audited", out, itemline("commented.py", MSG_BARE))


@arm(FLAGS, "flags/pinned-defect-a-text-classifier-accepts-a-disabled-guard")
def _a(subj, c):
    # PINS A DEFECT (#236): classify() reads source text, so a screen whose runtime guard
    # is DISABLED still carries `_WANT_SELFTEST` and `_ALLOWED` and is classified sound.
    # Measured 2026-12-06 on check-transition-gates.py. The fixture is a REAL script, and
    # the arm first proves it is alive: run with a bogus flag it must ACCEPT it (rc 0).
    dead_guard = ('import sys\n_WANT_SELFTEST = False\n_ALLOWED = {"--self-test", "--selftest"}\n'
                  '_unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]\n'
                  'if False and _unknown:\n    sys.exit(64)\n')
    root = flags_tree(subj, {"scripts/dead.py": dead_guard})
    rc, out, err = run([os.path.join(root, "scripts/dead.py"), "--bogus-flag-xyz"], root)
    c.eq("aliveness: the fixture really does accept a bogus flag", rc, 0)
    rc, out, err = flags_run(c, "disabled guard", subj, root)
    c.eq("exit (pinned: the disabled guard is NOT noticed)", rc, 0)
    c.line("classified as a sound guard", out, okline("dead.py", "guard"))


# ---- the two helpers, driven in a child process against synthetic screens -----
DRIVER = ("import importlib.util, json, sys\n"
          "spec = importlib.util.spec_from_file_location('sf', sys.argv[1])\n"
          "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
          "print(json.dumps(eval(sys.argv[2], {'m': m, 'sys': sys})))\n")


def call(subj, expr):
    root = tmp()
    path = subj.install(root)
    r = subprocess.run([PY, "-I", "-c", DRIVER, path, expr], cwd=root, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        return None, r.stdout, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1]), r.stdout, r.stderr


def last(err):
    """Last non-empty line of a child's stderr -- the exception, not the Traceback header."""
    ls = [ln for ln in err.strip().split("\n") if ln.strip()]
    return ls[-1] if ls else "(no stderr)"


def synth(d, name, per_flag, bogus_rc):
    """A screen whose behaviour is chosen: per_flag {flag: (rc, text)}; bogus_rc for the rest."""
    p = os.path.join(d, name)
    write(p, "import sys\nT = %r\na = sys.argv[1:]\nif a and a[0] in T:\n    print(T[a[0]][1])\n"
             "    sys.exit(T[a[0]][0])\nsys.exit(%d)\n" % (per_flag, bogus_rc))
    return p


def live(c, label, subj, per_flag, bogus_rc, want_ok, want_detail):
    d = tmp()
    p = synth(d, "s.py", per_flag, bogus_rc)
    got, out, err = call(subj, "m.live_arm(%r)" % p)
    if got is None:
        c.fails.append("CRASH: %s: subject helper raised: %s" % (label, last(err)))
        return
    c.eq(label + " verdict", got[0], want_ok)
    c.eq(label + " detail", got[1], want_detail)


def both(rc, text):
    return {"--self-test": (rc, text), "--selftest": (rc, text)}


@arm(FLAGS, "flags/live_arm-accepts-a-sound-screen")
def _a(subj, c):
    live(c, "sound", subj, both(0, "selftest: 3 cases, 0 failure(s)"), 64, True,
         "bogus-exit=64  exits=0,0      assertions=3,3")


@arm(FLAGS, "flags/live_arm-rejects-a-screen-that-accepts-a-bogus-flag")
def _a(subj, c):
    live(c, "bogus accepted", subj, both(0, "selftest: 3 cases, 0 failure(s)"), 0, False,
         "bogus-exit=0   exits=0,0      assertions=3,3")


@arm(FLAGS, "flags/live_arm-rejects-a-nonzero-exit")
def _a(subj, c):
    f = {"--self-test": (0, "selftest: 3 cases, 0 failure(s)"), "--selftest": (1, "selftest: 3 cases, 1 failure(s)")}
    live(c, "rc 1 under one spelling", subj, f, 64, False, "bogus-exit=64  exits=0,1      assertions=3,3")


@arm(FLAGS, "flags/live_arm-rejects-one-refused-spelling")
def _a(subj, c):
    f = {"--self-test": (0, "selftest: 3 cases, 0 failure(s)"),
         "--selftest": (64, "usage: x [--self-test|--selftest]")}
    live(c, "one spelling refused", subj, f, 64, False, "bogus-exit=64  exits=0,64     assertions=3,none")


@arm(FLAGS, "flags/live_arm-rejects-zero-assertions")
def _a(subj, c):
    live(c, "zero", subj, both(0, "selftest: 0 cases, 0 failure(s)"), 64, False,
         "bogus-exit=64  exits=0,0      assertions=0,0")


@arm(FLAGS, "flags/live_arm-rejects-no-reported-count")
def _a(subj, c):
    live(c, "silent", subj, both(0, "all good"), 64, False, "bogus-exit=64  exits=0,0      assertions=none,none")


@arm(FLAGS, "flags/live_arm-rejects-unequal-counts")
def _a(subj, c):
    f = {"--self-test": (0, "selftest: 3 cases, 0 failure(s)"), "--selftest": (0, "selftest: 4 cases, 0 failure(s)")}
    live(c, "3 vs 4", subj, f, 64, False, "bogus-exit=64  exits=0,0      assertions=3,4")


@arm(FLAGS, "flags/selftest_signature-reads-both-report-forms")
def _a(subj, c):
    for label, text, rc, want in [
        ("assertions form", "SELF-TEST: 11/11 assertions passed", 0, [0, 11]),
        ("passed count is the FIRST number", "SELF-TEST: 5/9 assertions passed", 0, [0, 5]),
        ("cases form", "  selftest: 57 cases, 0 failure(s)", 0, [0, 57]),
        ("exit code is passed through", "selftest: 2 cases, 1 failure(s)", 3, [3, 2]),
        ("a usage/refusal line reports no count",
         "usage: x [--self-test|--selftest]\nrefusing unrecognised argument(s): --zz", 64, [64, None]),
    ]:
        d = tmp()
        p = synth(d, "s.py", {"--self-test": (rc, text)}, 64)
        got, out, err = call(subj, "m.selftest_signature(%r, '--self-test')" % p)
        if got is None:
            c.fails.append("CRASH: %s: subject helper raised: %s" % (label, last(err)))
        else:
            c.eq(label, got, want)


@arm(FLAGS, "flags/selftest_signature-reads-stderr")
def _a(subj, c):
    d = tmp()
    p = os.path.join(d, "s.py")
    write(p, "import sys\nsys.stderr.write('selftest: 4 cases, 0 failure(s)\\n')\n")
    got, out, err = call(subj, "m.selftest_signature(%r, '--self-test')" % p)
    if got is None:
        c.fails.append("CRASH: stderr report: subject helper raised: %s" % last(err))
    else:
        c.eq("a count written to stderr is read", got, [0, 4])


# ---- dispatch: child-process runs of the subject's own mode flags --------------
@arm(FLAGS, "flags/refuses-a-mistyped-flag")
def _a(subj, c):
    root = tmp()
    p = subj.install(root)
    for args, shown in [(["--bogus-flag-xyz"], "--bogus-flag-xyz"),
                        (["--self-test", "--zz-typo"], "--zz-typo"),
                        (["--a", "--b"], "--a --b")]:
        rc, out, err = run([p] + args, root)
        c.seen(" ".join(args), rc, out, err)
        c.eq("%s exit" % args, rc, 64)
        c.eq("%s stdout empty (no mode ran)" % args, out, "")
        c.eq("%s stderr" % args, err.split("\n")[:2],
             ["usage: %s [--self-test|--selftest]" % p, "refusing unrecognised argument(s): %s" % shown])


@arm(FLAGS, "flags/both-spellings-run-the-self-test-mode", heavy=True)
def _a(subj, c):
    outs = []
    for flag in ("--self-test", "--selftest"):
        rc, out, err = run([os.path.join(subj.mirror(), "scripts", FLAGS), flag], subj.mirror())
        c.seen(flag, rc, out, err)
        c.eq("%s exit" % flag, rc, 0)
        m = re.search(r"^SELF-TEST: (\d+)/(\d+) assertions passed$", out, re.M)
        c.eq("%s reports a positive equal count" % flag,
             bool(m and m.group(1) == m.group(2) and int(m.group(1)) > 0), True)
        c.lacks("%s did not run the audit instead" % flag, out, "screen(s) with a mode flag")
        outs.append(out)
    c.eq("the two spellings did the same thing", outs[0], outs[1])


# =============================================================== check-screens-are-wired
SELF_NAME = "zz-subject.py"     # not check-*.py, so the subject does not count itself


def wired_tree(subj, mk, files, as_name=SELF_NAME):
    root = tmp()
    os.makedirs(os.path.join(root, "scripts"))
    for f in files:
        write(os.path.join(root, "scripts", f), "#\n")
    if mk is not None:
        write(os.path.join(root, "Makefile"), mk)
    subj.install(root, as_name)
    return root


# os.listdir order is a property of the FILESYSTEM (hash order on ext4, near-sorted on APFS),
# so an arm for "the screen list is sorted" that merely creates files in some order cannot
# make the unsorted order differ from the sorted one -- it passed locally and SURVIVED in CI.
# This wrapper makes listdir return REVERSE-sorted names, so dropping the sort is observable
# on any filesystem, and the arm then asserts the exact sequence.
REVERSED_LISTDIR = ("import os, runpy, sys\n_l = os.listdir\n"
                    "os.listdir = lambda p='.': sorted(_l(p), reverse=True)\n"
                    "path = sys.argv[1]\nsys.argv = [path]\n"
                    "runpy.run_path(path, run_name='__main__')\n")


def wired_run(c, label, root, as_name=SELF_NAME, reverse_listdir=False):
    path = os.path.join(root, "scripts", as_name)
    if reverse_listdir:
        r = subprocess.run([PY, "-I", "-c", REVERSED_LISTDIR, path],
                           cwd=root, capture_output=True, text=True, timeout=600)
        rc, out, err = r.returncode, r.stdout, r.stderr
    else:
        rc, out, err = run([path], root)
    c.seen(label, rc, out, err)
    return rc, out, err


BASE_MK = "check: check-a   # std\ncheck-a:\n\tpython3 -I scripts/check-a.py\n"


def stats(disk, referenced, reachable):
    return ["screens on disk (files): %d" % disk,
            "referenced anywhere in the Makefile (files): %d" % referenced,
            "reachable = named in a recipe of a target on `check:` (files): %d" % reachable,
            "limit: if this screen is unwired it stops running and cannot report its own absence."]


@arm(WIRED, "wired/pass-prints-all-four-lines-and-the-verdict")
def _a(subj, c):
    root = wired_tree(subj, BASE_MK, ["check-a.py"])
    rc, out, err = wired_run(c, "pass", root)
    c.eq("exit", rc, 0)
    c.eq("full output", out.split("\n")[:-1],
         stats(1, 1, 1) + ["PASS -- 1 of 1 screens are reachable from `check:`."])


@arm(WIRED, "wired/no-target")
def _a(subj, c):
    root = wired_tree(subj, BASE_MK, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "no-target", root)
    c.eq("exit", rc, 1)
    c.line("message", out, "FAIL NO-TARGET: scripts/check-b.py is named in no target's recipe body; "
                           "write a check-<name>: target and add it to the `check:` line")
    c.lacks("distinct from the other kind", out, "TARGET-NOT-LISTED")
    c.lacks("no PASS on a fail", out, "PASS --")
    for ln in stats(2, 1, 1):
        c.line("stat", out, ln)


@arm(WIRED, "wired/target-not-listed")
def _a(subj, c):
    mk = BASE_MK + "check-b:\n\tpython3 -I scripts/check-b.py\n"
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "not-listed", root)
    c.eq("exit", rc, 1)
    c.line("message", out, "FAIL TARGET-NOT-LISTED: scripts/check-b.py is run by target(s) check-b, none of "
                           "which is on the `check:` line; add one to it")
    c.lacks("distinct from the other kind", out, "NO-TARGET")


@arm(WIRED, "wired/both-failure-kinds-in-one-run-in-file-order")
def _a(subj, c):
    mk = BASE_MK + "check-c:\n\tpython3 -I scripts/check-c.py\n"
    root = wired_tree(subj, mk, ["check-c.py", "check-b.py", "check-a.py"])
    rc, out, err = wired_run(c, "both", root, reverse_listdir=True)
    fails = [" ".join(ln.split()[:3]) for ln in out.split("\n") if ln.startswith("FAIL ")]
    c.eq("exit", rc, 1)
    c.eq("one finding per bad file, sorted", fails,
         ["FAIL NO-TARGET: scripts/check-b.py", "FAIL TARGET-NOT-LISTED: scripts/check-c.py"])


@arm(WIRED, "wired/any-listed-owner-is-enough")
def _a(subj, c):
    mk = BASE_MK + "check-z:\n\tpython3 -I scripts/check-a.py\n"      # unlisted second owner
    root = wired_tree(subj, mk, ["check-a.py"])
    rc, out, err = wired_run(c, "two owners", root)
    c.eq("exit", rc, 0)
    c.line("verdict", out, "PASS -- 1 of 1 screens are reachable from `check:`.")


@arm(WIRED, "wired/target-not-listed-names-every-owner")
def _a(subj, c):
    mk = BASE_MK + "check-y:\n\tpython3 -I scripts/check-b.py\ncheck-x:\n\tpython3 -I scripts/check-b.py\n"
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "owners", root)
    c.eq("exit", rc, 1)
    c.has("sorted owners, comma separated", out, "is run by target(s) check-x, check-y, none of")


@arm(WIRED, "wired/a-mention-is-not-a-wiring")
def _a(subj, c):
    mk = BASE_MK + "# scripts/check-b.py mentioned only here\n.PHONY: scripts/check-b.py\n"
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "mention", root)
    c.eq("exit", rc, 1)
    c.has("still NO-TARGET", out, "FAIL NO-TARGET: scripts/check-b.py")
    for ln in stats(2, 2, 1):
        c.line("referenced beside reachable", out, ln)


@arm(WIRED, "wired/a-recipe-comment-is-not-running-it")
def _a(subj, c):
    mk = "check: check-a\ncheck-a:\n\t# scripts/check-a.py only in a shell comment\n"
    root = wired_tree(subj, mk, ["check-a.py"])
    rc, out, err = wired_run(c, "recipe comment", root)
    c.eq("exit", rc, 1)
    c.has("NO-TARGET", out, "FAIL NO-TARGET: scripts/check-a.py")


@arm(WIRED, "wired/continuation-lines-join")
def _a(subj, c):
    mk = "check: check-a\ncheck-a:\n\tpython3 -I scripts/check-a.py && \\\n\t\tpython3 -I scripts/check-b.py\n"
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "continuation", root)
    c.eq("exit", rc, 0)
    c.line("verdict", out, "PASS -- 2 of 2 screens are reachable from `check:`.")


@arm(WIRED, "wired/trailing-continuation-is-flushed")
def _a(subj, c):
    # the file ENDS on a backslash with no newline after it
    mk = "check: check-a\ncheck-a:\n\tpython3 -I scripts/check-a.py \\"
    root = wired_tree(subj, mk, ["check-a.py"])
    rc, out, err = wired_run(c, "trailing backslash", root)
    c.eq("exit", rc, 0)
    c.line("verdict", out, "PASS -- 1 of 1 screens are reachable from `check:`.")


@arm(WIRED, "wired/continued-check-line-lists-the-later-targets")
def _a(subj, c):
    mk = ("check: check-a \\\n       check-b\ncheck-a:\n\tpython3 -I scripts/check-a.py\n"
          "check-b:\n\tpython3 -I scripts/check-b.py\n")
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "continued check:", root)
    c.eq("exit", rc, 0)
    c.line("verdict", out, "PASS -- 2 of 2 screens are reachable from `check:`.")


@arm(WIRED, "wired/a-comment-on-the-check-line-lists-nothing")
def _a(subj, c):
    mk = ("check: check-a   # check-b is NOT listed\ncheck-a:\n\tpython3 -I scripts/check-a.py\n"
          "check-b:\n\tpython3 -I scripts/check-b.py\n")
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "check: comment", root)
    c.eq("exit", rc, 1)
    c.has("check-b is unlisted", out, "FAIL TARGET-NOT-LISTED: scripts/check-b.py")


@arm(WIRED, "wired/a-variable-assignment-is-not-a-target")
def _a(subj, c):
    mk = BASE_MK + "VAR := x\n\tpython3 -I scripts/check-b.py\n"
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, ":=", root)
    c.eq("exit", rc, 1)
    c.has("check-b is owned by nothing, not by a target called VAR", out, "FAIL NO-TARGET: scripts/check-b.py")
    c.lacks("VAR never becomes an owner", out, "VAR")


@arm(WIRED, "wired/a-non-target-line-ends-the-recipe")
def _a(subj, c):
    mk = BASE_MK + "FOO = bar\n\tpython3 -I scripts/check-b.py\n"
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "ends recipe", root)
    c.eq("exit", rc, 1)
    c.has("NO-TARGET, not attributed to check-a", out, "FAIL NO-TARGET: scripts/check-b.py")


@arm(WIRED, "wired/blank-and-comment-lines-do-not-end-the-recipe")
def _a(subj, c):
    mk = BASE_MK + "\n# an interleaved comment\n\tpython3 -I scripts/check-b.py\n"
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "interleaved", root)
    c.eq("exit", rc, 0)
    c.line("verdict", out, "PASS -- 2 of 2 screens are reachable from `check:`.")


@arm(WIRED, "wired/name-boundaries")
def _a(subj, c):
    # naming a LONGER or DIFFERENT file must not wire check-b.py
    mk = BASE_MK + ("check-d:\n\tpython3 -I scripts/xcheck-b.py scripts/other-check-b.py scripts/check-b.pyc "
                    "scripts/check-bb.py\n")
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "boundaries", root)
    c.eq("exit", rc, 1)
    c.has("check-b.py is still unwired", out, "FAIL NO-TARGET: scripts/check-b.py")
    c.has("and not counted as referenced", out, "referenced anywhere in the Makefile (files): 1")


@arm(WIRED, "wired/a-dotted-suffix-does-not-wire-the-screen")
def _a(subj, c):
    # #245: a backup or patch leftover is a different file. Naming it must not wire
    # check-b.py. One arm per common suffix would test the same `.` in the lookahead,
    # so the general case is covered by four suffixes in one recipe.
    mk = BASE_MK.replace("check-a.py", "check-a.py scripts/check-b.py.bak scripts/check-b.py.orig "
                                       "scripts/check-b.py.rej scripts/check-b.py.save")
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "suffix", root)
    c.eq("exit", rc, 1)
    c.has("check-b.py is unwired", out, "FAIL NO-TARGET: scripts/check-b.py")
    c.has("and not counted as referenced", out, "referenced anywhere in the Makefile (files): 1")


@arm(WIRED, "wired/the-real-name-beside-a-suffixed-one-still-wires")
def _a(subj, c):
    # positive control for the arm above: tightening the lookahead must not break the true match
    mk = BASE_MK.replace("check-a.py", "check-a.py scripts/check-b.py.bak scripts/check-b.py")
    root = wired_tree(subj, mk, ["check-a.py", "check-b.py"])
    rc, out, err = wired_run(c, "suffix and real", root)
    c.eq("exit", rc, 0)
    c.line("verdict", out, "PASS -- 2 of 2 screens are reachable from `check:`.")


@arm(WIRED, "wired/bare-filename-without-scripts-prefix-counts")
def _a(subj, c):
    mk = "check: check-a\ncheck-a:\n\tcd scripts && python3 -I check-a.py\n"
    root = wired_tree(subj, mk, ["check-a.py"])
    rc, out, err = wired_run(c, "bare name", root)
    c.eq("exit", rc, 0)
    c.line("verdict", out, "PASS -- 1 of 1 screens are reachable from `check:`.")


@arm(WIRED, "wired/the-dot-in-a-name-is-literal")
def _a(subj, c):
    mk = "check: check-a\ncheck-a:\n\tpython3 -I scripts/check-aXpy\n"
    root = wired_tree(subj, mk, ["check-a.py"])
    rc, out, err = wired_run(c, "literal dot", root)
    c.eq("exit", rc, 1)
    c.has("NO-TARGET", out, "FAIL NO-TARGET: scripts/check-a.py")


@arm(WIRED, "wired/only-check-star-py-files-are-screens")
def _a(subj, c):
    root = wired_tree(subj, BASE_MK,
                      ["check-a.py", "notcheck-b.py", "check-c.pyc", "check-d.sh", "check.py", "check-.py"])
    rc, out, err = wired_run(c, "population", root)
    c.eq("exit", rc, 0)
    c.line("only check-a.py counted on disk", out, "screens on disk (files): 1")


@arm(WIRED, "wired/the-subject-reports-itself")
def _a(subj, c):
    mk = BASE_MK + "check-w:\n\tpython3 -I scripts/%s\n" % WIRED     # a target for it, but not listed
    root = wired_tree(subj, mk, ["check-a.py"], as_name=WIRED)
    rc, out, err = wired_run(c, "unwired self", root, as_name=WIRED)
    c.eq("exit", rc, 1)
    c.has("it names itself as TARGET-NOT-LISTED", out, "FAIL TARGET-NOT-LISTED: scripts/%s" % WIRED)


@arm(WIRED, "wired/void-makefile-unreadable")
def _a(subj, c):
    for label, make in (("absent", lambda r: None), ("a directory", lambda r: os.makedirs(os.path.join(r, "Makefile")))):
        root = wired_tree(subj, None, ["check-a.py"])
        make(root)
        rc, out, err = wired_run(c, "Makefile " + label, root)
        c.eq("%s exit" % label, rc, 2)
        first = out.split("\n")[0]
        c.eq("%s message prefix" % label, first.startswith("VOID: cannot read Makefile ("), True)
        c.eq("%s message suffix" % label, first.endswith(") -- this is NOT a pass"), True)
        c.lacks("%s not FAIL" % label, out, "FAIL")


@arm(WIRED, "wired/void-scripts-dir-unlistable")
def _a(subj, c):
    if os.geteuid() == 0:
        c.fails.append("VOID-ARM: running as root, so a directory cannot be made unlistable; this arm measured nothing")
        return
    root = wired_tree(subj, BASE_MK, ["check-a.py"])
    sdir = os.path.join(root, "scripts")
    os.chmod(sdir, stat.S_IXUSR)       # traversable, not readable
    try:
        rc, out, err = wired_run(c, "unlistable", root)
    finally:
        os.chmod(sdir, stat.S_IRWXU)
    c.eq("exit", rc, 2)
    first = out.split("\n")[0]
    c.eq("prefix", first.startswith("VOID: cannot list %s (" % sdir), True)
    c.eq("suffix", first.endswith(") -- this is NOT a pass"), True)


@arm(WIRED, "wired/void-no-check-line")
def _a(subj, c):
    root = wired_tree(subj, "all:\n\ttrue\n", ["check-a.py"])
    rc, out, err = wired_run(c, "no check:", root)
    c.eq("exit", rc, 2)
    c.line("message", out, "VOID: no `check:` line in the Makefile, so the standing list cannot be derived -- NOT a pass")
    c.lacks("no pass", out, "PASS --")


@arm(WIRED, "wired/void-empty-check-line")
def _a(subj, c):
    root = wired_tree(subj, "check:   # nothing\n", ["check-a.py"])
    rc, out, err = wired_run(c, "empty check:", root)
    c.eq("exit", rc, 2)
    c.line("message", out, "VOID: the `check:` line is empty; an empty list would make every screen look unwired "
                           "or none -- NOT a pass")


@arm(WIRED, "wired/void-no-screens")
def _a(subj, c):
    root = wired_tree(subj, BASE_MK, [])
    rc, out, err = wired_run(c, "no screens", root)
    c.eq("exit", rc, 2)
    c.line("message", out, "VOID: no scripts/check-*.py found in %s; an empty population passes vacuously "
                           "-- NOT a pass" % os.path.join(root, "scripts"))
    c.lacks("no pass", out, "PASS --")


@arm(WIRED, "wired/refuses-a-mistyped-flag")
def _a(subj, c):
    root = wired_tree(subj, BASE_MK, ["check-a.py"])
    p = os.path.join(root, "scripts", SELF_NAME)
    for args, shown in [(["--bogus-flag-xyz"], "--bogus-flag-xyz"), (["--selftest", "--zz-typo"], "--zz-typo")]:
        rc, out, err = run([p] + args, root)
        c.seen(" ".join(args), rc, out, err)
        c.eq("%s exit" % args, rc, 64)
        c.eq("%s stdout empty" % args, out, "")
        c.eq("%s stderr" % args, err.split("\n")[:3],
             ["usage: %s [--self-test|--selftest]" % p,
              "refusing unrecognised argument(s): %s" % shown,
              "a mistyped mode flag would otherwise run the OTHER mode and exit 0."])


@arm(WIRED, "wired/both-spellings-run-the-self-test-mode", heavy=True)
def _a(subj, c):
    outs = []
    p = os.path.join(subj.mirror(), "scripts", WIRED)
    for flag in ("--self-test", "--selftest"):
        rc, out, err = run([p, flag], subj.mirror())
        c.seen(flag, rc, out, err)
        c.eq("%s exit" % flag, rc, 0)
        m = re.search(r"^self-test assertions: (\d+)$", out, re.M)
        c.eq("%s reports a positive count" % flag, bool(m and int(m.group(1)) > 0), True)
        c.lacks("%s did not run the audit instead" % flag, out, "PASS --")
        outs.append(out)
    c.eq("the two spellings did the same thing", outs[0], outs[1])


# ===================================================================== mutations
def M(mid, subject, rule, old, new, arms, crash_ok=False):
    """crash_ok: the mutant makes the SUBJECT raise, so a named CRASH finding is the only
    signal it can give. Reported as `killed*`, never as an ordinary kill."""
    return dict(id=mid, subject=subject, rule=rule, old=old, new=new, arms=arms, crash_ok=crash_ok)


F_ = FLAGS
W_ = WIRED
GOOD_TUPLE = '        elif kind in ("guard", "guard-positional", "argparse-both", "shell-guarded"):'
MUTATIONS = [
    # ---- check-screen-flags: dispatch
    M("F1", F_, "runtime unknown-flag guard (the 2026-12-06 measurement)",
      "    if _unknown:\n        sys.stderr.write(\"usage: %s [%s]\\n\" % (sys.argv[0], \"|\".join(sorted(_ALLOWED))))",
      "    if False and _unknown:\n        sys.stderr.write(\"usage: %s [%s]\\n\" % (sys.argv[0], \"|\".join(sorted(_ALLOWED))))",
      ["flags/refuses-a-mistyped-flag"]),
    M("F2", F_, "usage line names both spellings", '"|".join(sorted(_ALLOWED))', '"|".join(sorted(["--self-test"]))',
      ["flags/refuses-a-mistyped-flag"]),
    M("F3", F_, "unknown-flag exit code 64", "        sys.exit(64)\n    _WANT_SELFTEST", "        sys.exit(1)\n    _WANT_SELFTEST",
      ["flags/refuses-a-mistyped-flag"]),
    M("F4", F_, "`--self-test` accepted", '_ALLOWED = {"--self-test", "--selftest"}\n    _unknown',
      '_ALLOWED = {"--selftest"}\n    _unknown', ["flags/both-spellings-run-the-self-test-mode"]),
    M("F5", F_, "`--selftest` accepted", '_ALLOWED = {"--self-test", "--selftest"}\n    _unknown',
      '_ALLOWED = {"--self-test"}\n    _unknown', ["flags/both-spellings-run-the-self-test-mode"]),
    M("F6", F_, "mode selection reads the flags", "_WANT_SELFTEST = bool(_ALLOWED & set(sys.argv[1:]))",
      "_WANT_SELFTEST = False", ["flags/both-spellings-run-the-self-test-mode"]),
    # ---- check-screen-flags: derivation
    M("F7", F_, "VOID on no Makefile", "    if not os.path.isfile(mk):", "    if False and not os.path.isfile(mk):",
      ["flags/void-no-makefile"]),
    M("F8", F_, "VOID on no check: target", "    if not m:\n        print(\"VOID: no `check:`",
      "    if False and not m:\n        print(\"VOID: no `check:`", ["flags/void-no-check-target"]),
    M("F9", F_, "`check:` anchored (not check-all:)", 'r"^check:([^\\n]*)"', 'r"^check[:-]([^\\n]*)"',
      ["flags/void-no-check-target"]),
    M("F10", F_, "only check- prefixed targets", 'if t.startswith("check-")]', "if True]",
      ["flags/only-check-prefixed-targets-are-read", "flags/void-zero-derived"]),
    M("F11", F_, "only existing files", "for r in paths if os.path.isfile(os.path.join(root, r)))",
      "for r in paths)", ["flags/nonexistent-paths-are-not-counted"]),
    M("F12", F_, "VOID on zero derived", "    if not files:\n        print(\"VOID: derived zero",
      "    if False and not files:\n        print(\"VOID: derived zero", ["flags/void-zero-derived"]),
    M("F13", F_, "VOID under 10 files", "    if len(files) < 10:", "    if len(files) < 9:",
      ["flags/void-implausibly-few"]),
    M("F14", F_, "10 files is enough", "    if len(files) < 10:", "    if len(files) < 11:",
      ["flags/ten-files-is-enough"]),
    M("F15", F_, "scan dirs include tests/", "(?:scripts|tests|hack|local)", "(?:scripts|hack|local)",
      ["flags/directories-and-extensions"]),
    M("F16", F_, "scan dirs include hack/", "(?:scripts|tests|hack|local)", "(?:scripts|tests|local)",
      ["flags/directories-and-extensions"]),
    M("F17", F_, "scan dirs include local/", "(?:scripts|tests|hack|local)", "(?:scripts|tests|hack)",
      ["flags/directories-and-extensions"]),
    M("F18", F_, "extensions py and sh", r"\.(?:py|sh))", r"\.(?:py))", ["flags/directories-and-extensions"]),
    M("F19", F_, "dedup of paths", "    paths = set()", "    paths = []", ["flags/a-screen-in-two-targets-counts-once"]),
    M("F20", F_, "files sorted", "files = sorted(os.path.join(root, r) for r in paths if",
      "files = list(os.path.join(root, r) for r in paths if", ["flags/ok-lines-sorted-by-path"]),
    M("F21", F_, "skips itself", "        if name == me:\n            continue", "        if False and name == me:\n            continue",
      ["flags/skips-itself"]),
    M("F22", F_, "body accepts comment lines", "(?:(?:\\t|#)[^\\n]*\\n|\\n)*", "(?:(?:\\t)[^\\n]*\\n|\\n)*",
      ["flags/pinned-comment-lines-in-a-body-count"]),
    # ---- check-screen-flags: verdicts
    M("F23", F_, "None -> skipped", "        if kind is None:\n            skipped.append",
      "        if False and kind is None:\n            skipped.append", ["flags/no-self-test-is-skipped-not-failed"]),
    M("F24", F_, "VOID outranks FAIL", "    if void:\n        print()", "    if False and void:\n        print()",
      ["flags/void-outranks-fail", "flags/classify-unknown"]),
    M("F25", F_, "FAIL verdict", "    if bad:\n        print()", "    if False and bad:\n        print()",
      ["flags/classify-argparse-one"]),
    M("F26", F_, "VOID when nothing matched", "    if not good:\n        print(\"VOID: zero screens matched",
      "    if False and not good:\n        print(\"VOID: zero screens matched", ["flags/zero-matched-is-void"]),
    M("F27", F_, "ok lines printed", "    for n, k in good:\n        print(", "    for n, k in []:\n        print(",
      ["flags/classify-guard"]),
    M("F28", F_, "guard accepted", GOOD_TUPLE,
      '        elif kind in ("guard-positional", "argparse-both", "shell-guarded"):', ["flags/classify-guard"]),
    M("F29", F_, "guard-positional accepted", GOOD_TUPLE,
      '        elif kind in ("guard", "argparse-both", "shell-guarded"):', ["flags/classify-guard-positional"]),
    M("F30", F_, "argparse-both accepted", GOOD_TUPLE,
      '        elif kind in ("guard", "guard-positional", "shell-guarded"):', ["flags/classify-argparse-both"]),
    M("F31", F_, "shell-guarded accepted", GOOD_TUPLE,
      '        elif kind in ("guard", "guard-positional", "argparse-both"):', ["flags/classify-shell-case"]),
    M("F32", F_, "argparse-one fails", '        elif kind == "argparse-one":', '        elif False and kind == "argparse-one":',
      ["flags/classify-argparse-one"]),
    M("F33", F_, "bare fails", '        elif kind == "bare":', '        elif False and kind == "bare":',
      ["flags/classify-bare"]),
    M("F34", F_, "shell one-spelling fails", '        elif kind == "shell-one-spelling-or-unguarded":',
      '        elif False and kind == "shell-one-spelling-or-unguarded":', ["flags/classify-shell-no-refusing-arm"]),
    # ---- check-screen-flags: classify()
    M("F35", F_, "shell branch: bash/sh shebang gate", "    if re.search(r'^#!.*\\b(bash|sh)\\b', src, re.M) and \"python\" not in src.split(\"\\n\")[0]:",
      "    if False and re.search(r'^#!.*\\b(bash|sh)\\b', src, re.M) and \"python\" not in src.split(\"\\n\")[0]:",
      ["flags/classify-shell-case"]),
    M("F36", F_, "shell branch: python shebang is not shell", ' and "python" not in src.split("\\n")[0]:', ":",
      ["flags/classify-python-shebang-naming-sh"]),
    M("F37", F_, "shell: case pattern, self-test first", "--self-test\\|--selftest\\)|--selftest\\|--self-test\\)",
      "--selftest\\|--self-test\\)", ["flags/classify-shell-case"]),
    M("F38", F_, "shell: case pattern, selftest first", "--self-test\\|--selftest\\)|--selftest\\|--self-test\\)",
      "--self-test\\|--selftest\\)", ["flags/classify-shell-case-reversed"]),
    M("F39", F_, "shell: quoted spellings", "or ('\"--self-test\"' in src and '\"--selftest\"' in src) \\",
      "or (False and '\"--self-test\"' in src and '\"--selftest\"' in src) \\", ["flags/classify-shell-quoted-case"]),
    M("F40", F_, "shell: guarded needs the --*) arm", "return \"shell-guarded\" if re.search(r'--\\*\\)', src) else",
      "return \"shell-guarded\" if True else", ["flags/classify-shell-no-refusing-arm"]),
    M("F41", F_, "shell: one-spelling fallback", "        if re.search(r'--self-?test', src):\n            return \"shell-one-spelling-or-unguarded\"",
      "        if False and re.search(r'--self-?test', src):\n            return \"shell-one-spelling-or-unguarded\"",
      ["flags/classify-shell-one-spelling"]),
    M("F42", F_, "guard detection needs _WANT_SELFTEST", 'if "_WANT_SELFTEST" in src and "_ALLOWED" in src:',
      'if False and "_WANT_SELFTEST" in src and "_ALLOWED" in src:', ["flags/classify-guard"]),
    M("F43", F_, "guard detection needs _ALLOWED", 'if "_WANT_SELFTEST" in src and "_ALLOWED" in src:',
      'if "_WANT_SELFTEST" in src:', ["flags/classify-guard-needs-allowed"]),
    M("F44", F_, "guard-positional: startswith half", " \\\n            and 'startswith(\"--\")' in src:", ":",
      ["flags/classify-guard-positional-needs-startswith"]),
    M("F45", F_, "guard-positional: tuple spelling A", "if ('(\"--selftest\", \"--self-test\")' in src or '(\"--self-test\", \"--selftest\")' in src)",
      "if ('(\"--self-test\", \"--selftest\")' in src)", ["flags/classify-guard-positional"]),
    M("F46", F_, "guard-positional: tuple spelling B", "if ('(\"--selftest\", \"--self-test\")' in src or '(\"--self-test\", \"--selftest\")' in src)",
      "if ('(\"--selftest\", \"--self-test\")' in src)", ["flags/classify-guard-positional-reversed"]),
    M("F47", F_, "argparse-both needs argparse", 'if "argparse" in src and re.search(r\'add_argument\\(\\s*"--self-?test"\\s*,',
      'if re.search(r\'add_argument\\(\\s*"--self-?test"\\s*,', ["flags/classify-argparse-needs-the-import"]),
    M("F48", F_, "argparse-both: two names", 'add_argument\\(\\s*"--self-?test"\\s*,\\s*"--self-?test"', 'add_argument\\(\\s*"--self-?test"',
      ["flags/classify-argparse-one"]),
    M("F49", F_, "argparse-one", 'if "argparse" in src and re.search(r\'add_argument\\(\\s*"--self-?test"\', src):',
      'if False and "argparse" in src and re.search(r\'add_argument\\(\\s*"--self-?test"\', src):', ["flags/classify-argparse-one"]),
    M("F50", F_, "bare", 'if re.search(r\'"--self-?test" in sys\\.argv\', src):',
      'if False and re.search(r\'"--self-?test" in sys\\.argv\', src):', ["flags/classify-bare"]),
    M("F51", F_, "unknown (a self-test exists, shape unrecognised)", "    if re.search(r'self.?test', src, re.I):\n        return \"unknown\"",
      "    if False and re.search(r'self.?test', src, re.I):\n        return \"unknown\"", ["flags/classify-unknown"]),
    # ---- check-screen-flags: helpers
    M("F52", F_, "live_arm: bogus flag must be refused", "    ok = (rc_bogus != 0\n", "    ok = (True\n",
      ["flags/live_arm-rejects-a-screen-that-accepts-a-bogus-flag"]),
    M("F53", F_, "live_arm: valid flags must exit 0", "          and all(rc == 0 for rc in rcs)\n", "          and True\n",
      ["flags/live_arm-rejects-a-nonzero-exit"]),
    M("F54", F_, "live_arm: a count must be reported", "          and all(n is not None and n > 0 for n in ns)\n",
      "          and all(n is None or n > 0 for n in ns)\n", ["flags/live_arm-rejects-no-reported-count"]),
    M("F55", F_, "live_arm: a count must be positive", "          and all(n is not None and n > 0 for n in ns)\n",
      "          and all(n is not None for n in ns)\n", ["flags/live_arm-rejects-zero-assertions"]),
    M("F56", F_, "live_arm: counts must be equal", "          and ns[0] == ns[1])", "          and True)",
      ["flags/live_arm-rejects-unequal-counts"]),
    M("F57", F_, "live_arm: detail format", '"bogus-exit=%-3s exits=%-8s assertions=%s"', '"bogus-exit=%s exits=%s assertions=%s"',
      ["flags/live_arm-accepts-a-sound-screen"]),
    M("F58", F_, "signature: exit code passed through", "        return r.returncode, None\n    return r.returncode, int(",
      "        return r.returncode, None\n    return 0, int(", ["flags/selftest_signature-reads-both-report-forms"]),
    M("F59", F_, "signature: no match reports None", "    if not m:\n        return r.returncode, None",
      "    if False and not m:\n        return r.returncode, None", ["flags/selftest_signature-reads-both-report-forms"],
      crash_ok=True),
    M("F60", F_, "signature: assertions form", r"(\d+)\s*/\s*\d+\s+assertions passed|", r"(\d+)\s*/\s*\d+\s+assertionz passed|",
      ["flags/selftest_signature-reads-both-report-forms"]),
    M("F61", F_, "signature: cases form", r"|(\d+)\s+cases", r"|(\d+)\s+casez", ["flags/selftest_signature-reads-both-report-forms"]),
    M("F62", F_, "signature: stderr is read too", "m = _COUNT.search(r.stdout + r.stderr)", "m = _COUNT.search(r.stdout)",
      ["flags/selftest_signature-reads-stderr"]),
    M("P1", F_, "PIN: classifier starts noticing a disabled guard",
      'if "_WANT_SELFTEST" in src and "_ALLOWED" in src:',
      'if "_WANT_SELFTEST" in src and "_ALLOWED" in src and "if False and" not in src:',
      ["flags/pinned-defect-a-text-classifier-accepts-a-disabled-guard"]),
    # ---- check-screens-are-wired
    M("W1", W_, "runtime unknown-flag guard", "    if _unknown:\n        sys.stderr.write(\"usage",
      "    if False and _unknown:\n        sys.stderr.write(\"usage", ["wired/refuses-a-mistyped-flag"]),
    M("W2", W_, "third stderr line", '        sys.stderr.write("a mistyped mode flag would otherwise run the OTHER mode and exit 0.\\n")\n',
      "", ["wired/refuses-a-mistyped-flag"]),
    M("W3", W_, "unknown-flag exit 64", "        sys.exit(64)\n", "        sys.exit(1)\n", ["wired/refuses-a-mistyped-flag"]),
    M("W4", W_, "self-test mode dispatch", '    if {"--self-test", "--selftest"} & set(argv):\n        return self_test()',
      '    if False and {"--self-test", "--selftest"} & set(argv):\n        return self_test()', ["wired/both-spellings-run-the-self-test-mode"]),
    M("W5", W_, "`--selftest` dispatches", '    if {"--self-test", "--selftest"} & set(argv):', '    if {"--self-test"} & set(argv):',
      ["wired/both-spellings-run-the-self-test-mode"]),
    M("W6", W_, "VOID on unreadable Makefile", "    except OSError as e:\n        out(\"VOID: cannot read Makefile",
      "    except ZeroDivisionError as e:\n        out(\"VOID: cannot read Makefile", ["wired/void-makefile-unreadable"]),
    M("W7", W_, "VOID on unlistable scripts dir", "    except OSError as e:\n        out(\"VOID: cannot list",
      "    except ZeroDivisionError as e:\n        out(\"VOID: cannot list", ["wired/void-scripts-dir-unlistable"]),
    M("W8", W_, "VOID on no check: line", "    if check is None:", "    if False and check is None:", ["wired/void-no-check-line"]),
    M("W9", W_, "VOID on empty check: list", "    if not check:", "    if False and not check:", ["wired/void-empty-check-line"]),
    M("W10", W_, "VOID on no screens", "    if not screens:", "    if False and not screens:", ["wired/void-no-screens"]),
    M("W11", W_, "screen population is check-*.py", 're.fullmatch(r"check-.+\\.py", f))', 're.search(r"check-.+\\.py", f))',
      ["wired/only-check-star-py-files-are-screens"]),
    M("W12", W_, "name boundary: lookbehind", "(?<![A-Za-z0-9_.-])", "", ["wired/name-boundaries"]),
    M("W13", W_, "name boundary: lookahead", "(?![A-Za-z0-9_.-])", "", ["wired/name-boundaries"]),
    M("W13b", W_, "name boundary: a `.` suffix is another file (#245)", "(?![A-Za-z0-9_.-])", "(?![A-Za-z0-9_-])",
      ["wired/a-dotted-suffix-does-not-wire-the-screen"]),
    M("W14", W_, "name is regex-escaped", "re.escape(f)", "f", ["wired/the-dot-in-a-name-is-literal"]),
    M("W15", W_, "scripts/ prefix optional", "(?:scripts/)?", "scripts/", ["wired/bare-filename-without-scripts-prefix-counts"]),
    M("W16", W_, "referenced count", "        if pat.search(text):\n            referenced += 1",
      "        if False and pat.search(text):\n            referenced += 1", ["wired/a-mention-is-not-a-wiring"]),
    M("W17", W_, "reachable = owner listed on check:", "        wired = [t for t in owners if t in listed]", "        wired = list(owners)",
      ["wired/target-not-listed"]),
    M("W18", W_, "owners come from recipe bodies, comments skipped",
      "if cur is not None and not ln.strip().startswith(\"#\"):", "if cur is not None:", ["wired/a-recipe-comment-is-not-running-it"]),
    M("W19", W_, "reachable counted", "        if wired:\n            reachable += 1", "        if False and wired:\n            reachable += 1",
      ["wired/pass-prints-all-four-lines-and-the-verdict"]),
    M("W20", W_, "TARGET-NOT-LISTED branch", "        elif owners:\n            bad.append(", "        elif False and owners:\n            bad.append(",
      ["wired/target-not-listed"]),
    M("W21", W_, "FAIL verdict", "    if bad:\n        for b in bad:", "    if False and bad:\n        for b in bad:",
      ["wired/no-target"]),
    M("W22", W_, "owners sorted", "owners = sorted(t for t, body in targets.items()", "owners = list(t for t, body in targets.items()",
      ["wired/target-not-listed-names-every-owner"]),
    M("W23", W_, "screens sorted", "screens = sorted(f for f in os.listdir(sdir)", "screens = list(f for f in os.listdir(sdir)",
      ["wired/both-failure-kinds-in-one-run-in-file-order"]),
    M("W24", W_, "continuation lines joined", "        if raw.endswith(\"\\\\\"):", "        if False and raw.endswith(\"\\\\\"):",
      ["wired/continued-check-line-lists-the-later-targets"]),
    M("W25", W_, "trailing continuation flushed", "    if buf:\n        lines.append(buf)", "    if False and buf:\n        lines.append(buf)",
      ["wired/trailing-continuation-is-flushed"]),
    M("W26", W_, "check: comment stripped", 'check = m.group(2).split("#", 1)[0].split()', "check = m.group(2).split()",
      ["wired/a-comment-on-the-check-line-lists-nothing"]),
    M("W27", W_, "`:=` is not a target", r"\s*:(?!=)(.*)$", r"\s*:(.*)$", ["wired/a-variable-assignment-is-not-a-target"]),
    M("W28", W_, "a non-target line ends the recipe", "            cur = None if not m else cur", "            cur = cur",
      ["wired/a-non-target-line-ends-the-recipe"]),
    M("W29", W_, "blank/comment lines do not end the recipe", "        elif ln.strip() and not ln.lstrip().startswith(\"#\"):",
      "        elif True:", ["wired/blank-and-comment-lines-do-not-end-the-recipe"]),
    M("W30", W_, "tab-indented lines are recipe lines", '        if ln.startswith("\\t"):', '        if ln.startswith("\\t") and False:',
      ["wired/pass-prints-all-four-lines-and-the-verdict"]),
    M("W31", W_, "the check target is recorded", '            if cur == "check":', '            if cur == "check-never":',
      ["wired/pass-prints-all-four-lines-and-the-verdict"]),
    M("W32", W_, "stat line: screens on disk", 'out("screens on disk (files): %d" % len(screens))',
      'out("screens on disk (files): %d" % (len(screens) + 1))', ["wired/pass-prints-all-four-lines-and-the-verdict"]),
    M("W33", W_, "limit line printed", '    out("limit: if this screen is unwired', '    out("limit: if this screen is wired',
      ["wired/pass-prints-all-four-lines-and-the-verdict"]),
    M("W34", W_, "PASS verdict text", '    out("PASS -- %d of %d screens are reachable from `check:`." % (reachable, len(screens)))',
      '    out("PASS -- %d screens" % reachable)', ["wired/pass-prints-all-four-lines-and-the-verdict"]),
]

# Equivalent or unreachable mutants, with the reason. Each must SURVIVE every light arm.
RESIDUE = [
    M("R1", F_, "shell quoted `= \"--self-test\"` alternative is a subset of the plain quoted one",
      "or ('= \"--self-test\"' in src and '= \"--selftest\"' in src):", "or False:", []),
    M("R2", W_, "`not ln.startswith(\".\")`: TARGET_RE already requires an alphanumeric first character, "
                "so a `.PHONY` line never matches and the guard can never decide anything",
      "if m and not ln.startswith(\".\"):", "if m:", []),
    M("R3", W_, "`else cur` in the elif: reached only when `m` is None or the line starts with `.`, and a "
                "`.` line cannot match TARGET_RE, so `m` is always None there",
      "            cur = None if not m else cur", "            cur = None", []),
]


def apply(subject, mut):
    src = subject.text
    n = src.count(mut["old"])
    if n != 1:
        return None, "anchor matched %d times (want exactly 1): %r" % (n, mut["old"][:70])
    return Subject(subject.name, src.replace(mut["old"], mut["new"])), None


def run_arms(subj, names=None, heavy=True):
    """-> {arm name: Check}"""
    res = {}
    for name, fn, is_heavy in ARMS[subj.name]:
        if names is not None and name not in names:
            continue
        if is_heavy and not heavy:
            continue
        c = Check()
        try:
            fn(subj, c)
        except Exception as e:      # an arm that crashes is reported as one, never as a pass
            c.fails.append("ARM-ERROR: %s: %r" % (name, e))
        res[name] = c
    return res


def main():
    subjects = {n: real(n) for n in (FLAGS, WIRED)}
    verdict, void = 0, []
    total_arms = sum(len(v) for v in ARMS.values())
    print("meta-screen external arms: %d arms over 2 subjects, %d mutations, %d residue"
          % (total_arms, len(MUTATIONS), len(RESIDUE)))

    print("\n[1] controls: every arm must FAIL against a dead subject and a crashing subject")
    dead = "import sys\nsys.exit(0)\n"
    crash = "raise RuntimeError('boom')\n"
    for kind, text in (("dead", dead), ("crashing", crash)):
        for sname in (FLAGS, WIRED):
            res = run_arms(Subject(sname, text))
            for aname, c in sorted(res.items()):
                if not c.fails:
                    print("  FAIL  arm survives a %s subject (no positive assertion): %s" % (kind, aname))
                    verdict = 1
                elif kind == "crashing" and not any(
                        f.startswith(("CRASH:", "ARM-ERROR")) for f in c.fails):
                    print("  FAIL  a crash was not reported as a crash by: %s" % aname)
                    verdict = 1
            print("  %-8s %-28s %d/%d arms failed as they must"
                  % (kind, sname, len([1 for c in res.values() if c.fails]), len(res)))

    print("\n[2] baseline: every arm must PASS against the real subjects")
    for sname, subj in subjects.items():
        res = run_arms(subj)
        for aname, c in sorted(res.items()):
            if c.fails:
                verdict = 1
                print("  FAIL  %s" % aname)
                for f in c.fails[:4]:
                    print("        " + f[:300])
            if any(f.startswith("VOID-ARM:") for f in c.fails):
                void.append(aname)
        print("  %-28s %d arms, %d failing" % (sname, len(res), len([1 for c in res.values() if c.fails])))

    print("\n[2b] the VOID path of the sorted-order arm, driven on a name set whose seeded order equals sorted")
    names = find_sorted_equal_names()
    if names is None:
        print("  VOID  no name set in the pool has a seeded order equal to sorted order, so the fixture "
              "for the VOID path could not be constructed")
        void.append("void-path-fixture")
    else:
        c = Check()
        void_path_check(c, names)
        ctl = Check()
        void_path_check(ctl, SORT_NAMES)      # control: a set whose order differs must make it FAIL
        if c.fails:
            verdict = 1
            print("  FAIL  void path with %s: %s" % (names, c.fails[:3]))
        elif not ctl.fails:
            verdict = 1
            print("  FAIL  control: the VOID-path check passed on a set that does NOT trigger the VOID")
        else:
            print("  ok    VOID-ARM fires with the exact message on %s; the control (%d findings) fails as it must"
                  % (names, len(ctl.fails)))

    print("\n[3] mutations: each rule mutated out of a COPY; a named arm must fail with a non-crash finding")
    print("  %-4s %-8s %-62s %s" % ("id", "result", "rule", "killed by"))
    for mut in MUTATIONS:
        subj = subjects[mut["subject"]]
        mutated, why = apply(subj, mut)
        if mutated is None:
            print("  %-4s %-8s %-62s %s" % (mut["id"], "NO-LAND", mut["rule"][:62], why))
            void.append(mut["id"])
            continue
        res = run_arms(mutated, names=set(mut["arms"]))
        if len(res) != len(set(mut["arms"])):
            print("  %-4s %-8s %-62s unknown arm name in %s" % (mut["id"], "VOID", mut["rule"][:62], mut["arms"]))
            void.append(mut["id"])
            continue
        killers = [a for a, c in res.items() if c.real_fails()]
        crash_only = [a for a, c in res.items() if c.fails and not c.real_fails() and not c.voids()]
        if is_void(res):
            print("  %-4s %-8s %-62s %s" % (mut["id"], "VOID", mut["rule"][:62],
                                         [f for c in res.values() for f in c.voids()][0][:120]))
            void.append(mut["id"])
        elif killers:
            print("  %-4s %-8s %-62s %s" % (mut["id"], "killed", mut["rule"][:62], ", ".join(sorted(killers))))
        elif crash_only and mut["crash_ok"]:
            print("  %-4s %-8s %-62s %s" % (mut["id"], "killed*", mut["rule"][:62],
                                         ", ".join(sorted(crash_only)) + "  (the mutant raises; named CRASH finding)"))
        else:
            verdict = 1
            print("  %-4s %-8s %-62s ran %s%s" % (mut["id"], "SURVIVED", mut["rule"][:62], ",".join(sorted(res)),
                                              "  (crash-only: %s)" % crash_only if crash_only else ""))

    print("\n[4] residue: each must still survive every light arm (else it is coverable and stale)")
    for mut in RESIDUE:
        subj = subjects[mut["subject"]]
        mutated, why = apply(subj, mut)
        if mutated is None:
            print("  %-4s NO-LAND %s" % (mut["id"], why))
            void.append(mut["id"])
            continue
        res = run_arms(mutated, heavy=False)
        killers = [a for a, c in res.items() if c.real_fails()]
        if killers:
            verdict = 1
            print("  %-4s STALE   now killed by %s -- move it to MUTATIONS" % (mut["id"], ", ".join(killers)))
        else:
            print("  %-4s survives all %d light arms -- %s" % (mut["id"], len(res), mut["rule"]))

    # VOID BEFORE PASS: a run that could not measure never prints a verdict of clean
    if void:
        print("\nVOID -- %d item(s) could not be measured: %s. This is NOT a pass." % (len(void), ", ".join(void)))
        return 2
    if verdict:
        print("\nFAIL -- surviving mutant(s) or failing arm(s); see above.")
        return 1
    print("\nOK -- all arms hold on the real subjects, all controls fire, all %d mutants killed." % len(MUTATIONS))
    return 0


_WANT_SELFTEST = False

if __name__ == "__main__":
    # The Makefile runs this under `python3 -I`; the mode flag is accepted in both
    # spellings and anything else is refused, per check-screen-flags's own convention.
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.exit(64)
    _WANT_SELFTEST = bool(_ALLOWED & set(sys.argv[1:]))
    try:
        rc = main()
    finally:
        for d in TMPS:
            shutil.rmtree(d, ignore_errors=True)
    sys.exit(rc)
