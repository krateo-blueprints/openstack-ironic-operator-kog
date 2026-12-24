#!/usr/bin/env python3
"""Standing screen: every `uses:` in .github/workflows is pinned by commit SHA with a
`# vX.Y.Z` comment (#240).

WHY. A tag such as `@v7` is a pointer its publisher can move, so the same line can run
different code later -- for a third-party action, that is the supply-chain risk. The
shared `pinned-uses` check (krateo-blueprints/charts) holds Krateo-owned reusable
workflows and actions to this rule; third-party actions (actions/*, azure/*) were held
to nothing, and the same action appeared both ways in this repo. This screen holds every
`uses:` here to it. Dependabot (.github/dependabot.yml, github-actions) advances the SHA
and rewrites the comment, so a pin does not freeze.

FOUR FINDINGS, each with its own message:
  TAG-PIN       `@v7`, `@1.2.3`: a version tag, movable by the publisher.
  BRANCH-PIN    `@main` or anything else that is neither a SHA nor a version: a moving ref.
  NO-VERSION    a 40-hex SHA with no comment: unreadable without resolving it.
  VAGUE-VERSION a SHA whose comment has no full X.Y.Z (`# v7`): it names a major line,
                not the release the SHA is.
Local actions (`./...`) and `docker://` images are not pinned this way and are skipped.

THREE OUTCOMES. Exit 0 pass, 1 finding, 2 VOID: no workflow file, or no `uses:` line at
all -- an empty population passes vacuously, so it is NOT a pass. 64: unknown argument.
"""
import glob
import os
import re
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USES = re.compile(r"""^\s*(?:-\s+)?uses:\s*(['"]?)([^'"\s#]+)\1\s*(?:#\s*(.*?))?\s*$""")
SHA = re.compile(r"[0-9a-f]{40}")
TAGLIKE = re.compile(r"v?\d+(?:\.\d+)*")
FULL_VERSION = re.compile(r"(?<![\d.])v?\d+\.\d+\.\d+(?![\d.])")


def findings_for(rel, text):
    """-> (number of `uses:` lines checked, [finding lines]) for one workflow file."""
    n, out = 0, []
    for lineno, line in enumerate(text.splitlines(), 1):
        m = USES.match(line)   # anchored at `uses:` after indent/`- `, so a `#` line never matches
        if not m:
            continue
        target, comment = m.group(2), (m.group(3) or "").strip()
        if target.startswith(("./", "docker://")):
            continue
        n += 1
        where = "%s:%d %s" % (rel, lineno, target)
        name, _, ref = target.rpartition("@")
        if not name:
            out.append("BRANCH-PIN %s: no `@ref` at all; pin the commit SHA with a "
                       "`# vX.Y.Z` comment" % where)
        elif SHA.fullmatch(ref):
            if not comment:
                out.append("NO-VERSION %s: a SHA with no comment; add `# vX.Y.Z`, the "
                           "release this SHA is" % where)
            elif not FULL_VERSION.search(comment):
                out.append("VAGUE-VERSION %s: comment %r has no full X.Y.Z; name the "
                           "release this SHA is" % (where, comment))
        elif TAGLIKE.fullmatch(ref):
            out.append("TAG-PIN %s: a version tag its publisher can move; pin the commit "
                       "SHA with a `# vX.Y.Z` comment" % where)
        else:
            out.append("BRANCH-PIN %s: `%s` is neither a SHA nor a version tag, so it "
                       "moves; pin the commit SHA with a `# vX.Y.Z` comment" % (where, ref))
    return n, out


def run(root=ROOT):
    files = sorted(glob.glob(os.path.join(root, ".github/workflows/*.yaml")) +
                   glob.glob(os.path.join(root, ".github/workflows/*.yml")))
    if not files:
        print("VOID: no .github/workflows/*.yaml or *.yml under %s -- NOT a pass" % root)
        return 2
    total, bad = 0, []
    for p in files:
        with open(p, encoding="utf-8") as fh:
            n, f = findings_for(os.path.relpath(p, root), fh.read())
        total += n
        bad += f
    if total == 0:
        print("VOID: %d workflow file(s) but no `uses:` line in any; an empty population "
              "passes vacuously -- NOT a pass" % len(files))
        return 2
    for b in bad:
        print("FAIL " + b)
    print("check-action-pins: %d workflow file(s), %d `uses:` line(s), %d finding(s)"
          % (len(files), total, len(bad)))
    return 1 if bad else 0


def self_test():
    import contextlib
    import io
    n = fails = 0
    tmp = tempfile.mkdtemp(prefix="action-pins-")
    S = "3d3c42e5aac5ba805825da76410c181273ba90b1"

    def check(label, ok, detail=""):
        nonlocal n, fails
        n += 1
        fails += 0 if ok else 1
        print("  %s %s%s" % ("ok  " if ok else "FAIL", label, "" if ok else detail))

    def tree(files):
        d = tempfile.mkdtemp(dir=tmp)
        if files is not None:
            os.makedirs(os.path.join(d, ".github/workflows"))
            for name, body in files.items():
                with open(os.path.join(d, ".github/workflows", name), "w") as fh:
                    fh.write(body)
        return d

    def drive(label, files, want_rc, want_lines=(), absent=()):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = run(tree(files))
        lines = buf.getvalue().splitlines()
        missing = [w for w in want_lines if w not in lines]
        extra = [a for a in absent if any(a in l for l in lines)]
        check("%s -> rc=%d" % (label, want_rc), rc == want_rc and not missing and not extra,
              " (rc=%d, missing %r, unexpected %r, output %r)" % (rc, missing, extra, lines))

    def wf(*uses):
        return "jobs:\n  j:\n    steps:\n" + "".join("      - uses: %s\n" % u for u in uses)

    drive("a SHA with a full version comment passes (negative control)",
          {"a.yaml": wf("actions/checkout@%s # v7.0.1" % S)}, 0,
          ["check-action-pins: 1 workflow file(s), 1 `uses:` line(s), 0 finding(s)"])
    drive("a tag pin is TAG-PIN", {"a.yaml": wf("actions/checkout@v7")}, 1,
          ["FAIL TAG-PIN .github/workflows/a.yaml:4 actions/checkout@v7: a version tag its "
           "publisher can move; pin the commit SHA with a `# vX.Y.Z` comment"])
    drive("a full-version tag is still TAG-PIN", {"a.yaml": wf("actions/checkout@v7.0.1")}, 1,
          ["FAIL TAG-PIN .github/workflows/a.yaml:4 actions/checkout@v7.0.1: a version tag its "
           "publisher can move; pin the commit SHA with a `# vX.Y.Z` comment"])
    drive("a branch pin is BRANCH-PIN", {"a.yaml": wf("actions/checkout@main")}, 1,
          ["FAIL BRANCH-PIN .github/workflows/a.yaml:4 actions/checkout@main: `main` is neither "
           "a SHA nor a version tag, so it moves; pin the commit SHA with a `# vX.Y.Z` comment"])
    drive("a short SHA is not a SHA", {"a.yaml": wf("actions/checkout@3d3c42e")}, 1,
          ["FAIL BRANCH-PIN .github/workflows/a.yaml:4 actions/checkout@3d3c42e: `3d3c42e` is "
           "neither a SHA nor a version tag, so it moves; pin the commit SHA with a `# vX.Y.Z` comment"])
    drive("no @ref is BRANCH-PIN", {"a.yaml": wf("actions/checkout")}, 1,
          ["FAIL BRANCH-PIN .github/workflows/a.yaml:4 actions/checkout: no `@ref` at all; pin "
           "the commit SHA with a `# vX.Y.Z` comment"])
    drive("a SHA with no comment is NO-VERSION", {"a.yaml": wf("actions/checkout@" + S)}, 1,
          ["FAIL NO-VERSION .github/workflows/a.yaml:4 actions/checkout@%s: a SHA with no "
           "comment; add `# vX.Y.Z`, the release this SHA is" % S])
    drive("a SHA with `# v7` is VAGUE-VERSION", {"a.yaml": wf("actions/checkout@%s # v7" % S)}, 1,
          ["FAIL VAGUE-VERSION .github/workflows/a.yaml:4 actions/checkout@%s: comment 'v7' has "
           "no full X.Y.Z; name the release this SHA is" % S])
    drive("a reusable workflow `# 3.11.0` (no v) passes",
          {"a.yaml": "jobs:\n  j:\n    uses: o/r/.github/workflows/x.yaml@%s # 3.11.0\n" % S}, 0,
          ["check-action-pins: 1 workflow file(s), 1 `uses:` line(s), 0 finding(s)"])
    drive("quoted uses is read", {"a.yaml": wf("'actions/checkout@v7'")}, 1,
          ["FAIL TAG-PIN .github/workflows/a.yaml:4 actions/checkout@v7: a version tag its "
           "publisher can move; pin the commit SHA with a `# vX.Y.Z` comment"])
    drive("local and docker uses are skipped, the real one still counted",
          {"a.yaml": wf("./.github/actions/x", "docker://alpine:3", "actions/checkout@%s # v7.0.1" % S)}, 0,
          ["check-action-pins: 1 workflow file(s), 1 `uses:` line(s), 0 finding(s)"])
    drive("a commented-out uses is not a pin", {"a.yaml": wf("actions/checkout@%s # v7.0.1" % S)
                                                + "      # - uses: actions/checkout@v7\n"}, 0,
          ["check-action-pins: 1 workflow file(s), 1 `uses:` line(s), 0 finding(s)"])
    drive(".yml files are read too", {"b.yml": wf("actions/checkout@v7")}, 1,
          ["FAIL TAG-PIN .github/workflows/b.yml:4 actions/checkout@v7: a version tag its "
           "publisher can move; pin the commit SHA with a `# vX.Y.Z` comment"])
    drive("VOID: no workflow directory", None, 2, absent=["check-action-pins:", "but no `uses:` line"])
    drive("VOID: workflows but no uses line", {"a.yaml": "on: push\njobs: {}\n"}, 2,
          ["VOID: 1 workflow file(s) but no `uses:` line in any; an empty population passes "
           "vacuously -- NOT a pass"], absent=["check-action-pins:"])
    # Positive control on the REAL files: plant an impossible pin beside them; the screen must
    # report it, proving it reads the directory it claims to.
    real = sorted(glob.glob(os.path.join(ROOT, ".github/workflows/*.y*ml")))
    planted = {os.path.basename(p): open(p, encoding="utf-8").read() for p in real}
    planted["zz-planted.yaml"] = wf("planted/never-real@v0")
    drive("the real workflows plus one planted tag pin -> the plant is reported",
          planted, 1, ["FAIL TAG-PIN .github/workflows/zz-planted.yaml:4 planted/never-real@v0: a "
                       "version tag its publisher can move; pin the commit SHA with a `# vX.Y.Z` comment"])
    shutil.rmtree(tmp, ignore_errors=True)
    # Expressions, not `if` statements: the nightly sweep mutates `if`s, and a summary `if`
    # is a survivor no arm can kill (a mutant that hides failures passes on a clean run).
    print("SELF-TEST FAILED" if fails else "SELF-TEST: %d/%d assertions passed" % (n, n))
    return 1 if fails else 0


_WANT_SELFTEST = False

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
    sys.exit(run())
