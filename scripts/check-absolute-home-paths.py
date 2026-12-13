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
    """Plant a case for every branch and assert each one fires. Counted, never asserted
    by eye: an arm that stops running is invisible unless the reported total moves."""
    cases, failures = [], []

    def case(label, files, want_rc, want_rules=()):
        cases.append(label)
        with tempfile.TemporaryDirectory() as d:
            _git_repo(d, files)
            findings, n, undec, void = scan(d)
            rc = report(findings, n, undec, void)
            if rc != want_rc:
                failures.append("%s: rc=%d want %d (findings=%r void=%r)"
                                % (label, rc, want_rc, findings, void))
            got = tuple(sorted(f[2] for f in findings))
            if tuple(sorted(want_rules)) != got:
                failures.append("%s: rules=%r want %r" % (label, got, tuple(sorted(want_rules))))
            return findings

    # POSITIVE CONTROLS -- each must FAIL, and for the stated rule.
    f = case("mac home", {"a.py": 'REPO = "' + MAC_HOME + 'alice/' + PROJECT + '"\n'}, 1, ["MAC-HOME"])
    cases.append("mac home reports the line")
    if not f or f[0][1] != 1:
        failures.append("mac home: reported line %r, want 1 -- the message must be actionable"
                        % (f[0][1] if f else None,))
    case("linux checkout", {"b.sh": 'cd /home/bob/src/' + PROJECT + ' || exit 1\n'}, 1, ["CHECKOUT"])
    case("both at once", {"a.py": MAC_HOME + "a/x\n", "b.sh": "/home/b/" + PROJECT + "\n"},
         1, ["MAC-HOME", "CHECKOUT"])

    # NEGATIVE CONTROLS -- each must PASS, or the screen is too wide to live in `check:`.
    case("guest home is not a checkout", {"ci.yaml": "  - path: /home/debian/.ssh/authorized_keys\n"}, 0)
    case("portable forms", {"ok.sh": 'cd "$(dirname "$0")/.." || exit 1\ncat ~/.kube/config\n'
                                     'X="$HOME/x"\nexport PATH=/usr/local/bin\n'}, 0)
    case("project name without a path", {"README.md": "github.com/krateo-blueprints/" + PROJECT + "-kog\n"}, 0)

    # VOID CONTROLS -- and VOID must differ from FAIL, not merely from PASS.
    case("empty population", {}, 2)
    case("all undecodable", {"img.png": b"\x89PNG\r\n\x1a\n\xff\xfe\x00"}, 2)
    cases.append("not a git repo")
    with tempfile.TemporaryDirectory() as d:
        _plant(d, "a.py", MAC_HOME + "x\n")
        if report(*scan(d)) != 2:
            failures.append("not a git repo: want rc 2 -- a findable hit outside git must not pass")

    # This file must be INSIDE its own population and clean: a detector exempted from its
    # own scan cannot fail where it guards.
    cases.append("self is where the scan looks")
    if not os.path.exists(os.path.join(REPO, "scripts", os.path.basename(__file__))):
        failures.append("self: this screen is not where the scan will look for it")
    cases.append("self spells no needle")
    with open(os.path.abspath(__file__), "r") as fh:
        src = fh.read()
    if MAC_HOME in src or CHECKOUT_RE.search(src):
        failures.append("self: this screen contains a needle it would flag; assemble it, do not spell it")

    for f in failures:
        print("SELF-TEST FAIL: " + f)
    print("  self-test: %d cases, %d failure(s)" % (len(cases), len(failures)))
    return 1 if failures else 0


def main():
    args = sys.argv[1:]
    # MODE FLAGS: both spellings, anything else REFUSED. A bare membership test silently
    # runs the other mode on a typo and exits 0; see scripts/check-screen-flags.py for the
    # two false conclusions that produced.
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in args if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [--self-test|--selftest]\n" % sys.argv[0])
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        return 64
    _WANT_SELFTEST = bool(_ALLOWED & set(args))
    if _WANT_SELFTEST:
        return self_test()
    return report(*scan(REPO))


if __name__ == "__main__":
    sys.exit(main())
