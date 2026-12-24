#!/usr/bin/env python3
"""Standing screen: every caller of one shared reusable-workflow repo pins the SAME commit.

WHY THIS EXISTS, AND WHO ASKED FOR IT. release-chart.yaml has carried, since #146, a comment
reading "ONE VERSION OF krateo-platformops/.github PER REPOSITORY ... a shared internal
script called at two versions is what that rule exists to prevent. NOTHING ENFORCES THIS --
it is this comment plus Dependabot's grouping, which happens to move all four at once. A
bump that split them would pass every check in this repository." That last sentence was
true. This screen is the enforcement it names.

IT REALLY HAPPENED HERE. At a19b488 (#146, "migrate the release path to release-oci 2.1.0")
release-oci sat at 2.1.0 (aa90d48e) while lint-docs, release-notes and security stayed at
2.0.0 (7da11cb6). A migration moved the caller it was about and left the other three behind
-- which is the shape this defect always takes, because nobody bumps a pin they are not
thinking about. Those four lines are the positive control in the self-test below: they are
real repository history, not a synthetic mutation, and the screen must FAIL on them.

THREE RULES, GROUPED BY <owner>/<repo> AND NOT BY NAME. The rule is a property of any shared
reusable-workflow repository, so nothing here names krateo-platformops: callers are grouped
by whatever slug they reference, and a repository with several such dependencies is held to
the rule once per dependency. That is also why this screen cannot be "fixed" by an allowlist.
  SPLIT-SHA    two callers of the same slug pinned at different commits. The defect proper.
  VERSION-SKEW one commit carrying two different `# version` labels. The sha is what Actions
               resolves, so this breaks nothing today -- it is how a reader comes to believe
               a wrong version is deployed, and every bump after it reasons from that belief.
  NO-VERSION   a sha pin with no `# version` comment at all, against the org publishing
               standard (PUBLISHING.md rule 9). A bare 40-hex sha is unreadable, so the next
               person compares shas by eye or, more often, does not compare them.

WHAT IT DELIBERATELY DOES NOT CATCH, STATED RATHER THAN IMPLIED.
  A pin that is a TAG or branch instead of a sha is invisible here -- the `pinned-uses` CI
  check owns "must be sha-pinned", and two screens on one rule is how they drift apart.
  Because of that, a commit from before sha-pinning has an EMPTY population here, which is
  a VOID and not a pass (see below).
  A STALE PROSE PARAGRAPH elsewhere in a workflow -- the thing #272 actually left behind --
  is NOT screenable. These comments legitimately discuss superseded versions (2.3.2, 3.5.1,
  charts 1.13.2) as history, and no rule separates "recording what we moved from" from
  "asserting what we are on" without inventing false positives. That class is caught by
  reading, and the fix is to write the assertion so it names the sha the file itself pins.
  Whether a sha EXISTS upstream, or which tag it peels to, needs the network. preflight-refs
  owns live resolution; this screen is offline and about internal agreement only. (3.10.2 is
  a LIGHTWEIGHT tag, so `git ls-remote 'refs/tags/3.10.2^{}'` resolves to nothing while the
  unpeeled ref resolves fine -- a check here would have to know that and would still be
  answering a different question.)

THE ZERO IT MUST NOT REPORT. "every pin agrees" is vacuously true of no pins, of one pin,
and of a workflows directory that is not there. A population with fewer than two pins in
every group is VOID (exit 2), never a pass: this screen can only report agreement where
there was something to disagree. The undecodable-file count is printed on a pass too, so a
population quietly shrinking to unreadable files is visible before it becomes a false zero.
"""

import io
import os
import re
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WF_SUBDIR = os.path.join(".github", "workflows")

# A reusable-workflow call pinned by full commit sha, with its optional version comment.
# `uses: <owner>/<repo>/.github/workflows/<file>@<40-hex>` [ `# <version>` ]
USES_RE = re.compile(
    r"uses:\s*(?P<slug>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)"
    r"/\.github/workflows/(?P<wf>[A-Za-z0-9._-]+\.ya?ml)"
    r"@(?P<sha>[0-9a-f]{40})"
    r"[ \t]*(?:#[ \t]*(?P<ver>\S+))?"
)


def workflow_files(root):
    """Every workflow file under <root>/.github/workflows, sorted. [] if the dir is absent."""
    d = os.path.join(root, WF_SUBDIR)
    if not os.path.isdir(d):
        return []
    out = []
    for name in sorted(os.listdir(d)):
        if name.endswith((".yml", ".yaml")):
            out.append(os.path.join(d, name))
    return out


def scan(root):
    """-> (findings, pins, n_files, n_undecodable, void_reason).

    A finding is (rule, relpath, lineno, text). void_reason is None on a real measurement.
    """
    files = workflow_files(root)
    if not files:
        return [], [], 0, 0, "no %s directory, or it holds no workflow files" % WF_SUBDIR

    pins, n_undecodable = [], 0
    for path in files:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except (UnicodeDecodeError, OSError):
            n_undecodable += 1
            continue
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        for i, line in enumerate(lines, 1):
            if line.lstrip().startswith("#"):
                continue  # a commented-out example is not a call
            m = USES_RE.search(line)
            if m:
                pins.append(
                    {
                        "slug": m.group("slug"),
                        "wf": m.group("wf"),
                        "sha": m.group("sha"),
                        "ver": m.group("ver"),
                        "file": rel,
                        "line": i,
                        "text": line.strip(),
                    }
                )

    if n_undecodable == len(files):
        return [], [], len(files), n_undecodable, "every workflow file failed to decode"
    if not pins:
        return [], [], len(files), n_undecodable, (
            "no sha-pinned reusable-workflow call in %d workflow file(s): nothing to compare"
            % len(files)
        )

    groups = {}
    for p in pins:
        groups.setdefault(p["slug"], []).append(p)

    # A group of one cannot disagree with itself. If NO group has two, the run proved
    # nothing about agreement and must not print a pass.
    if max(len(v) for v in groups.values()) < 2:
        return [], pins, len(files), n_undecodable, (
            "every slug is referenced exactly once (%d group(s)): nothing to compare"
            % len(groups)
        )

    findings = []
    for slug in sorted(groups):
        members = groups[slug]
        shas = sorted({p["sha"] for p in members})
        if len(shas) > 1:
            # Every line of the group is reported, each carrying the whole group's census
            # (`<sha> xN, <sha> xM`), so the 3-vs-1 shape is readable from any one line.
            # Do NOT rely on emission order here: report() is sorted by file at the end.
            by_sha = {s: [p for p in members if p["sha"] == s] for s in shas}
            for s in sorted(shas, key=lambda s: (len(by_sha[s]), s)):
                for p in by_sha[s]:
                    findings.append(
                        (
                            "SPLIT-SHA",
                            p["file"],
                            p["line"],
                            "%s pinned at %s (%s); %s is referenced at %d different commits: %s"
                            % (
                                slug,
                                s[:8],
                                p["ver"] or "no version comment",
                                slug,
                                len(shas),
                                ", ".join("%s x%d" % (x[:8], len(by_sha[x])) for x in shas),
                            ),
                        )
                    )
        for s in shas:
            labels = sorted({p["ver"] for p in members if p["sha"] == s and p["ver"]})
            if len(labels) > 1:
                for p in members:
                    if p["sha"] == s and p["ver"] and len(labels) > 1:
                        findings.append(
                            (
                                "VERSION-SKEW",
                                p["file"],
                                p["line"],
                                "%s @%s is labelled %s here, and also %s elsewhere"
                                % (slug, s[:8], p["ver"], ", ".join(l for l in labels if l != p["ver"])),
                            )
                        )
        for p in members:
            if not p["ver"]:
                findings.append(
                    (
                        "NO-VERSION",
                        p["file"],
                        p["line"],
                        "%s @%s carries no `# version` comment (PUBLISHING.md rule 9)"
                        % (slug, p["sha"][:8]),
                    )
                )

    findings.sort(key=lambda f: (f[1], f[2], f[0]))
    return findings, pins, len(files), n_undecodable, None


def report(findings, pins, n_files, n_undecodable, void_reason):
    if void_reason is not None:
        sys.stderr.write("VOID: %s\n" % void_reason)
        sys.stderr.write(
            "VOID is not a pass. This screen can only report agreement where two callers\n"
            "of one slug exist to agree. Fix the population, then re-run.\n"
        )
        return 2
    if findings:
        for rule, path, line, text in findings:
            print("FAIL %s %s:%d: %s" % (rule, path, line, text))
        print(
            "\n%d finding(s) across %d sha-pinned call(s) in %d workflow file(s)."
            % (len(findings), len(pins), n_files)
        )
        print(
            "One shared reusable repository, one commit per repository. Move every caller\n"
            "together, and write the version comment the sha actually resolves to."
        )
        return 1
    slugs = sorted({p["slug"] for p in pins})
    print(
        "ok: %d sha-pinned reusable call(s) in %d workflow file(s); %d shared repositor(y/ies)"
        % (len(pins), n_files, len(slugs))
    )
    for slug in slugs:
        members = [p for p in pins if p["slug"] == slug]
        sha = members[0]["sha"]
        print(
            "  %s @%s (%s) x%d: %s"
            % (
                slug,
                sha[:8],
                members[0]["ver"] or "no version comment",
                len(members),
                ", ".join(sorted(p["wf"] for p in members)),
            )
        )
    if n_undecodable:
        print("  %d workflow file(s) could not be decoded and were not read" % n_undecodable)
    return 0


# ---------------------------------------------------------------------------
# Self-test. Fixtures are exempt from the general-purpose rule (Diego, 2026-12-13,
# ruling 2), which is what lets the positive control below be real repository history.
# ---------------------------------------------------------------------------

# a19b488 (#146), verbatim: release-oci moved to 2.1.0, three callers left at 2.0.0.
A19B488 = {
    "lint.yaml": "    uses: krateo-platformops/.github/.github/workflows/lint-docs.yaml@7da11cb60cee5cbfc7d9e8c9328692807b43cefd # 2.0.0",
    "release-chart.yaml": "    uses: krateo-platformops/.github/.github/workflows/release-oci.yaml@aa90d48e1a101d5e9b3e547bca116b97c49513b5 # 2.1.0",
    "release-notes.yaml": "    uses: krateo-platformops/.github/.github/workflows/release-notes.yaml@7da11cb60cee5cbfc7d9e8c9328692807b43cefd # 2.0.0",
    "security.yml": "    uses: krateo-platformops/.github/.github/workflows/security.yml@7da11cb60cee5cbfc7d9e8c9328692807b43cefd # 2.0.0",
}


def _plant(td, files):
    d = os.path.join(td, WF_SUBDIR)
    os.makedirs(d, exist_ok=True)
    for name, body in files.items():
        with open(os.path.join(d, name), "w", encoding="utf-8") as fh:
            fh.write("jobs:\n  j:\n" + body + "\n")
    return td


def self_test():
    cases, failures = 0, 0

    # Counted expressions, not `if`s: the nightly sweep mutates every `if`, and a harness
    # `if` is a survivor no arm can kill (a mutant that hides failures passes on a clean run).
    def check(label, cond):
        nonlocal cases, failures
        cases += 1
        failures += 0 if cond else 1
        _ = None if cond else print("  FAIL case: %s" % label)

    def drive(result):
        """report() for real, its stdout and stderr captured: -> (rc, printed)."""
        _out, _err = sys.stdout, sys.stderr
        sys.stdout = sys.stderr = io.StringIO()
        try:
            rc = report(*result)
            printed = sys.stdout.getvalue()
        finally:
            sys.stdout, sys.stderr = _out, _err
        return rc, printed

    SHA_A = "a" * 40
    SHA_B = "b" * 40

    # --- POSITIVE: real history. The screen must fire on a19b488's own four lines. ---
    with tempfile.TemporaryDirectory() as td:
        f, pins, nf, nu, void = scan(_plant(td, dict(A19B488)))
        check("a19b488 is not VOID (4 real pins exist)", void is None)
        check("a19b488 FAILs", bool(f))
        check("a19b488 reports SPLIT-SHA", any(r == "SPLIT-SHA" for r, _, _, _ in f))
        check("a19b488 found all 4 pins", len(pins) == 4)
        # The minority is the one line the migration moved alone.
        # The census must show the 3-vs-1 split, with the lone 2.1.0 pin as the minority.
        msgs = [t for r, _, _, t in f if r == "SPLIT-SHA"]
        check("a19b488 census names the minority commit x1",
              bool(msgs) and all("aa90d48e x1" in t for t in msgs))
        check("a19b488 census names the majority commit x3",
              bool(msgs) and all("7da11cb6 x3" in t for t in msgs))
        check("a19b488 reports every one of the 4 callers",
              len({p for _, p, _, _ in f}) == 4)

    # --- POSITIVE: one commit wearing two labels. ---
    with tempfile.TemporaryDirectory() as td:
        f, _, _, _, void = scan(_plant(td, {
            "a.yaml": "    uses: o/r/.github/workflows/x.yaml@%s # 1.2.3" % SHA_A,
            "b.yaml": "    uses: o/r/.github/workflows/y.yaml@%s # 1.2.4" % SHA_A,
        }))
        check("same sha, two labels is not VOID", void is None)
        check("same sha, two labels FAILs as VERSION-SKEW",
              any(r == "VERSION-SKEW" for r, _, _, _ in f))
        check("same sha, two labels is NOT reported as SPLIT-SHA",
              not any(r == "SPLIT-SHA" for r, _, _, _ in f))

    # --- POSITIVE: a sha pin with no version comment. ---
    with tempfile.TemporaryDirectory() as td:
        f, _, _, _, void = scan(_plant(td, {
            "a.yaml": "    uses: o/r/.github/workflows/x.yaml@%s # 1.2.3" % SHA_A,
            "b.yaml": "    uses: o/r/.github/workflows/y.yaml@%s" % SHA_A,
        }))
        check("missing version comment FAILs as NO-VERSION",
              any(r == "NO-VERSION" for r, _, _, _ in f))

    # --- NEGATIVE: four callers, one commit, one label. The shape main must have. ---
    with tempfile.TemporaryDirectory() as td:
        f, pins, _, _, void = scan(_plant(td, {
            "a.yaml": "    uses: o/r/.github/workflows/w.yaml@%s # 9.9.9" % SHA_A,
            "b.yaml": "    uses: o/r/.github/workflows/x.yaml@%s # 9.9.9" % SHA_A,
            "c.yaml": "    uses: o/r/.github/workflows/y.yaml@%s # 9.9.9" % SHA_A,
            "d.yaml": "    uses: o/r/.github/workflows/z.yaml@%s # 9.9.9" % SHA_A,
        }))
        check("four in agreement is not VOID", void is None)
        check("four in agreement PASSes", f == [])
        check("four in agreement found 4 pins", len(pins) == 4)

    # --- NEGATIVE: two DIFFERENT slugs may differ. Grouping must not cross them. ---
    with tempfile.TemporaryDirectory() as td:
        f, _, _, _, void = scan(_plant(td, {
            "a.yaml": "    uses: o/one/.github/workflows/x.yaml@%s # 1.0.0" % SHA_A,
            "b.yaml": "    uses: o/one/.github/workflows/y.yaml@%s # 1.0.0" % SHA_A,
            "c.yaml": "    uses: o/two/.github/workflows/x.yaml@%s # 2.0.0" % SHA_B,
            "d.yaml": "    uses: o/two/.github/workflows/y.yaml@%s # 2.0.0" % SHA_B,
        }))
        check("two independent slugs do not cross-contaminate", void is None and f == [])

    # --- NEGATIVE: a commented-out example is not a call. ---
    with tempfile.TemporaryDirectory() as td:
        f, pins, _, _, void = scan(_plant(td, {
            "a.yaml": "    uses: o/r/.github/workflows/x.yaml@%s # 1.0.0" % SHA_A,
            "b.yaml": "    uses: o/r/.github/workflows/y.yaml@%s # 1.0.0" % SHA_A,
            "c.yaml": "    # uses: o/r/.github/workflows/z.yaml@%s # 4.0.0" % SHA_B,
        }))
        check("a commented-out uses: is ignored", void is None and f == [] and len(pins) == 2)

    # --- VOID: no workflows directory. ---
    with tempfile.TemporaryDirectory() as td:
        f, _, _, _, void = scan(td)
        check("no workflows dir is VOID, for that reason",
              (void or "").startswith("no %s directory" % WF_SUBDIR) and not f)

    # --- VOID: workflow files, but nothing sha-pinned (this repo before sha pinning). ---
    with tempfile.TemporaryDirectory() as td:
        f, _, _, _, void = scan(_plant(td, {
            "a.yaml": "    uses: krateo-platformops/.github/.github/workflows/x.yaml@2.0.0",
        }))
        check("tag-pinned only is VOID, not a pass, for that reason",
              (void or "").startswith("no sha-pinned reusable-workflow call in 1 workflow file") and not f)

    # --- VOID: one pin has nobody to disagree with. ---
    with tempfile.TemporaryDirectory() as td:
        f, _, _, _, void = scan(_plant(td, {
            "a.yaml": "    uses: o/r/.github/workflows/x.yaml@%s # 1.0.0" % SHA_A,
        }))
        check("a single pin is VOID, not a pass, for that reason",
              (void or "").startswith("every slug is referenced exactly once") and not f)

    # --- VOID: every file unreadable. ---
    with tempfile.TemporaryDirectory() as td:
        d = os.path.join(td, WF_SUBDIR)
        os.makedirs(d)
        with open(os.path.join(d, "a.yaml"), "wb") as fh:
            fh.write(b"\xff\xfe\x00bad")
        f, _, _, nu, void = scan(td)
        check("all-undecodable is VOID, for that reason",
              void == "every workflow file failed to decode" and nu == 1 and not f)

    # --- VOID ordering: a VOID must not print a pass verdict. report() is called for
    # real here, so its output is captured: a passing self-test that prints "VOID:" reads
    # as a failure, and a check whose green looks red teaches people to ignore it.
    with tempfile.TemporaryDirectory() as td:
        rc, printed = drive(scan(td))
        check("VOID exits 2, distinct from FAIL(1) and PASS(0)", rc == 2)
        check("a VOID prints no pass verdict", "ok:" not in printed and "VOID: " in printed)

    # --- report(), the two verdicts a reader acts on, each by what it prints. ---
    with tempfile.TemporaryDirectory() as td:
        rc, printed = drive(scan(_plant(td, dict(A19B488))))
        check("a finding exits 1", rc == 1)
        check("a finding prints its FAIL lines and the remedy",
              printed.count("FAIL SPLIT-SHA ") == 4 and "Move every caller" in printed and "ok:" not in printed)
    with tempfile.TemporaryDirectory() as td:
        root = _plant(td, {
            "a.yaml": "    uses: o/r/.github/workflows/x.yaml@%s # 1.0.0" % SHA_A,
            "b.yaml": "    uses: o/r/.github/workflows/y.yaml@%s # 1.0.0" % SHA_A,
        })
        rc, printed = drive(scan(root))
        check("agreement exits 0 with the ok line and no undecodable line",
              rc == 0 and "ok: 2 sha-pinned reusable call(s) in 2 workflow file(s)" in printed
              and "could not be decoded" not in printed)
        with open(os.path.join(root, WF_SUBDIR, "c.yaml"), "wb") as fh:
            fh.write(b"\xff\xfe\x00bad")
        rc, printed = drive(scan(root))
        check("a pass with an undecodable file SAYS so",
              rc == 0 and "1 workflow file(s) could not be decoded and were not read" in printed)

    # --- SELF: this repository's own run is not vacuous. ---
    f, pins, nf, nu, void = scan(REPO)
    check("the real run has a population (not VOID)", void is None)
    check("the real run compares at least two pins of one slug", len(pins) >= 2)

    print("  self-test: %d cases, %d failure(s)" % (cases, failures))
    return 1 if failures else 0


def main():
    return report(*scan(REPO))


if __name__ == "__main__":
    # MODE FLAGS: both spellings, anything else REFUSED. A bare membership test silently
    # runs the other mode on a typo and exits 0; see scripts/check-screen-flags.py. Parsed
    # here, under the guard the nightly sweep skips.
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
