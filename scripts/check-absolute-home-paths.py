#!/usr/bin/env python3
"""Standing screen: no tracked file carries an absolute path into one machine's checkout.

Diego's hard requirement, 2026-12-13: source must always be general-purpose, never written
for one specific use case. A path baked to one workstation is the smallest instance of that
defect -- the file works for exactly one person, and in a PUBLIC repo it also publishes the
account name. Six tracked files carried one when this screen was written: four Go tests, one
Python differ and one shell e2e driver, all naming the same Mac checkout.

WHY NOTHING ELSE CAUGHT IT. `make check` gofmt-checks the four Go files and nothing more --
they import another module's internal packages, there is no go.mod, and they are unbuildable
here by construction (see check-go-fmt). They run only when copied into the oasgen tree, so
the path breaks at the moment someone ELSE copies them, which is the moment nobody is
watching. The shell driver and the differ are run by hand. There was no screen on the class.

TWO RULES, BOTH NARROW, AND WHAT THEY DELIBERATELY MISS.
  MAC-HOME   any absolute path under the macOS home root. That root only ever means one
             person's laptop, so there is no legitimate use in tracked content.
  CHECKOUT   /home/<user>/<...>/<this project>: a Linux checkout of this repo. The /home
             root alone is NOT a finding -- cloud-init legitimately writes /home/<distro
             user> on a provisioned blade, which is the guest's own path and is general.
  NOT CAUGHT: a checkout under /opt, /srv, /data or any other root. Those have never
             appeared here; stating the gap beats a pattern that guesses at roots. Nor does
             it see a path built at runtime from pieces.

THE REPLACEMENT IS NOT "A BETTER CONSTANT". Derive it: os.path.abspath(__file__) for Python,
$(dirname "$0") for shell. For the Go corpus neither works, because the file is copied into
another tree -- there the general form is an environment variable that FAILS LOUDLY when
unset (t.Fatalf), never a default that silently points somewhere.

THIS SCREEN IS INSIDE ITS OWN SCAN, on purpose: a detector exempted from its own population
cannot fail where it guards. That is why both needles are assembled from fragments at import
time instead of being spelled out -- this file is scanned like every other, and it passes
because it contains neither literal.

THE ZERO IT MUST NOT REPORT. "no absolute paths" is a measurement only if the walk found
files to read. An empty `git ls-files`, a root that is not a git repo, a missing git, or a
population in which EVERY file failed to decode is VOID (exit 2), never a pass. The count of
undecodable files is printed on a pass too, so a population quietly shrinking to binaries is
visible before it becomes a false zero.

EXIT: 0 pass, 1 finding, 2 VOID, 64 usage.
"""
import os
import re
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Assembled, not spelled: see the docstring. Spelling either literal here would make this
# file the only one its own scan has to skip.
MAC_HOME = "/" + "Users" + "/"
PROJECT = "openstack" + "-ironic-operator"
CHECKOUT_RE = re.compile(r"/home/[^/\s\"']+/[^\s\"']*" + re.escape(PROJECT))


def tracked(root):
    """-> (files, error). The population is git's, never a hand-kept list."""
    try:
        p = subprocess.run(["git", "-C", root, "ls-files", "-z"],
                           capture_output=True, text=True)
    except FileNotFoundError:
        return None, "git not found"
    if p.returncode != 0:
        return None, "git ls-files failed in %s: %s" % (root, p.stderr.strip())
    return [f for f in p.stdout.split("\0") if f], None


def scan(root):
    """-> (findings, n_files, n_undecodable, void_reason)."""
    files, err = tracked(root)
    if err:
        return [], 0, 0, err
    if not files:
        return [], 0, 0, "git ls-files returned nothing in %s" % root
    findings, undecodable = [], 0
    for rel in files:
        path = os.path.join(root, rel)
        try:
            with open(path, "rb") as fh:
                text = fh.read().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            undecodable += 1
            continue
        for n, line in enumerate(text.split("\n"), 1):
            if MAC_HOME in line:
                findings.append((rel, n, "MAC-HOME", line.strip()[:120]))
            elif CHECKOUT_RE.search(line):
                findings.append((rel, n, "CHECKOUT", line.strip()[:120]))
    if undecodable == len(files):
        return [], len(files), undecodable, "every one of %d tracked files failed to decode" % len(files)
    return findings, len(files), undecodable, None


def report(findings, n_files, undecodable, void_reason):
    if void_reason:
        print("VOID: " + void_reason, file=sys.stderr)
        return 2
    for rel, n, rule, line in findings:
        print("FAIL %s %s:%d: %s" % (rule, rel, n, line))
    if findings:
        print("\n%d absolute checkout path(s) in tracked files. Derive the root instead:"
              " os.path.abspath(__file__) in Python, $(dirname \"$0\") in shell, and for a"
              " file copied into another tree an env var that t.Fatalf's when unset."
              % len(findings))
        return 1
    print("check-absolute-home-paths: OK (%d tracked files, %d undecodable and skipped)"
          % (n_files, undecodable))
    return 0


def _plant(d, name, body):
    p = os.path.join(d, name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    mode = "wb" if isinstance(body, bytes) else "w"
    with open(p, mode) as fh:
        fh.write(body)


def _git_repo(d, files):
    subprocess.run(["git", "-C", d, "init", "-q"], check=True)
    for name, body in files.items():
        _plant(d, name, body)
    if files:
        subprocess.run(["git", "-C", d, "add", "-A"], check=True)


def self_test():
    """Plant a case for every branch and assert each one fires, by its reason and not only its
    exit code. Assertions are counted expressions, never `if` statements: the nightly sweep
    (scripts/sweep-uncovered-rules.py) mutates every `if`, and an `if` in the harness is a
    survivor no arm can kill -- a mutant that hides a failure passes on a clean run."""
    n = bad = 0

    def check(label, ok, detail=""):
        nonlocal n, bad
        n += 1
        bad += 0 if ok else 1
        print("  %s %s%s" % ("ok  " if ok else "FAIL", label, "" if ok else "  " + detail))

    def judge(label, result, want_rc, want_rules=(), want_void=None):
        findings, _n, _u, void = result
        rc = report(*result)
        got = tuple(sorted(f[2] for f in findings))
        check(label + ": rc %d" % want_rc, rc == want_rc, "rc=%d (findings=%r void=%r)" % (rc, findings, void))
        check(label + ": rules", got == tuple(sorted(want_rules)), "rules=%r want %r" % (got, tuple(sorted(want_rules))))
        check(label + ": void reason", void is None if want_void is None else (void or "").startswith(want_void),
              "void=%r want %r" % (void, want_void))
        return findings

    def case(label, files, want_rc, want_rules=(), want_void=None):
        with tempfile.TemporaryDirectory() as d:
            _git_repo(d, files)
            return judge(label, scan(d), want_rc, want_rules, want_void)

    # POSITIVE CONTROLS -- each must FAIL, and for the stated rule.
    f = case("mac home", {"a.py": 'REPO = "' + MAC_HOME + 'alice/' + PROJECT + '"\n'}, 1, ["MAC-HOME"])
    check("mac home reports line 1 -- the message must be actionable", bool(f) and f[0][1] == 1,
          "line %r" % (f[0][1] if f else None,))
    case("linux checkout", {"b.sh": 'cd /home/bob/src/' + PROJECT + ' || exit 1\n'}, 1, ["CHECKOUT"])
    case("both at once", {"a.py": MAC_HOME + "a/x\n", "b.sh": "/home/b/" + PROJECT + "\n"},
         1, ["MAC-HOME", "CHECKOUT"])

    # NEGATIVE CONTROLS -- each must PASS, or the screen is too wide to live in `check:`.
    case("guest home is not a checkout", {"ci.yaml": "  - path: /home/debian/.ssh/authorized_keys\n"}, 0)
    case("portable forms", {"ok.sh": 'cd "$(dirname "$0")/.." || exit 1\ncat ~/.kube/config\n'
                                     'X="$HOME/x"\nexport PATH=/usr/local/bin\n'}, 0)
    case("project name without a path", {"README.md": "github.com/krateo-blueprints/" + PROJECT + "-kog\n"}, 0)

    # VOID CONTROLS -- VOID must differ from FAIL, and each VOID must say WHICH cause it saw.
    case("empty population", {}, 2, want_void="git ls-files returned nothing in ")
    case("all undecodable", {"img.png": b"\x89PNG\r\n\x1a\n\xff\xfe\x00"}, 2,
         want_void="every one of 1 tracked files failed to decode")
    with tempfile.TemporaryDirectory() as d:
        _plant(d, "a.py", MAC_HOME + "x\n")
        judge("not a git repo (a findable hit outside git must not pass)", scan(d), 2,
              want_void="git ls-files failed in ")
    _run = subprocess.run

    def _no_git(*_a, **_k):
        raise FileNotFoundError("git")
    subprocess.run = _no_git
    try:
        missing = scan(REPO)
    finally:
        subprocess.run = _run
    judge("git missing", missing, 2, want_void="git not found")

    # This file must be INSIDE its own population and clean: a detector exempted from its
    # own scan cannot fail where it guards.
    check("self is where the scan looks",
          os.path.exists(os.path.join(REPO, "scripts", os.path.basename(__file__))),
          "this screen is not where the scan will look for it")
    with open(os.path.abspath(__file__), "r") as fh:
        src = fh.read()
    check("self spells no needle", not (MAC_HOME in src or CHECKOUT_RE.search(src)),
          "this screen contains a needle it would flag; assemble it, do not spell it")

    print("SELF-TEST FAILED" if bad else "SELF-TEST: %d/%d assertions passed" % (n, n))
    return 1 if bad else 0


def main():
    return report(*scan(REPO))


if __name__ == "__main__":
    # MODE FLAGS: both spellings, anything else REFUSED. A bare membership test silently
    # runs the other mode on a typo and exits 0; see scripts/check-screen-flags.py for the
    # two false conclusions that produced. Parsed here, under the guard the nightly sweep
    # skips, so the flag handling is not counted as an unarmed rule.
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [--self-test|--selftest]\n" % sys.argv[0])
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.exit(64)
    _WANT_SELFTEST = bool(_ALLOWED & set(sys.argv[1:]))
    if _WANT_SELFTEST:
        sys.exit(self_test())
    sys.exit(main())
