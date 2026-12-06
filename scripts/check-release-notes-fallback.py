#!/usr/bin/env python3
"""Fail when a PUBLISHED release body carries the release-notes FALLBACK marker.

THE DEFECT (#257). 10 of this repo's 16 releases shipped with a fallback body ("Generated
notes are unavailable for this release.") instead of release notes, and every run was
green: a missing credential makes the reusable's job SKIP (green) and an exhausted org
usage limit makes it SUCCEED with the fallback (green). There was no failing case, so a
month went by unnoticed. This screen is the failing case.

THE MARKER. Matched exactly as the reusable's own "Claim this tag" step matches it
(krateo-platformops/.github @ 3.5.1, .github/workflows/release-notes.yaml, lines 215-226):
a body is OUR FALLBACK when it carries MARKER `<!-- krateo-release-notes -->` and, AFTER it,
either FALLBACK `<!-- krateo-release-notes:fallback -->` or LEGACY_FALLBACK
`Generated notes are unavailable for this release.` The reusable relies on this to reclaim
a tag, so it is stable by design. A body WITHOUT the leading MARKER is not ours (hand
written, or another action) and is never flagged, same as upstream.

WHERE IT RUNS, and why. Two halves, because the instrument has two needs:
  * `make check` (offline): `--self-test` (fixtures + a stub `gh`, no network) and
    `--history` (history only: did any commit ADD a tag to the baseline?). Both are
    deterministic and need no auth, so a local `make check` never VOIDs on them.
  * .github/workflows/release-notes-fallback.yaml (networked): the real read of every
    release, nightly and after each release-notes run, where `gh` is authenticated.
    Not in `check:` because most local runs have no auth and would all be VOID, and
    because a PR gate that depends on the GitHub API turns an outage into red PRs.
The cost of that split is that `make check` never reads the live releases. That is stated,
not hidden: the self-test proves the instrument CAN fail; the workflow is what uses it.

THE BASELINE (baseline-release-notes-fallback.yaml). The known-fallback tags are recorded
and are NOT a failure: they are backfilled after 0.3.15. Only a NEW fallback fails. It is a
ratchet, not a mute button, three ways:
  * a baseline tag whose body is now CLEAN       -> STALE-BASELINE-ENTRY (backfill happened)
  * a baseline tag that no longer exists         -> STALE-BASELINE-ENTRY
  * a commit that ADDS a tag to the baseline     -> BASELINE-GROWN, from `--history`

EXIT CODES: 0 pass; 1 FINDINGS; 2 VOID -- could not measure, NOT a pass (no gh, not
authenticated, API failure, unparseable answer, zero releases, a release body that could
not be read, a history that cannot be seen); 3 baseline unreadable or PyYAML missing.
VOID is decided BEFORE the comparison: an unread tag is never "known fallback".
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_BASELINE = "baseline-release-notes-fallback.yaml"
MARKER = "<!-- krateo-release-notes -->"
FALLBACKS = ("<!-- krateo-release-notes:fallback -->",
             "Generated notes are unavailable for this release.")
TAG_RE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?")


def is_fallback(body):
    """Mirror of the reusable's `*"$MARKER"*"$FALLBACK"*` glob: a fallback after the marker."""
    i = body.find(MARKER)
    if i < 0:
        return False
    rest = body[i + len(MARKER):]
    return any(f in rest for f in FALLBACKS)


def parse_baseline(text):
    """-> sorted list of tags. Raises ValueError, with the reason, on anything malformed."""
    import yaml
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValueError("not parseable: %s" % e)
    if not isinstance(doc, dict) or set(doc) != {"tags"}:
        raise ValueError("must be a mapping with exactly the key `tags`")
    tags = doc["tags"]
    if not isinstance(tags, list):
        raise ValueError("`tags` must be a list")
    for t in tags:
        if not isinstance(t, str) or not TAG_RE.fullmatch(t):
            raise ValueError("`tags` entry %r is not a version tag string" % (t,))
    if len(set(tags)) != len(tags):
        raise ValueError("`tags` has a duplicate entry")
    return sorted(tags)


def decode_stream(text):
    """gh --paginate prints one JSON array per page, back to back. -> list of objects."""
    dec, i, out = json.JSONDecoder(), 0, []
    text = text.strip()
    while i < len(text):
        page, j = dec.raw_decode(text, i)
        if not isinstance(page, list):
            raise ValueError("a page was not a JSON array")
        out.extend(page)
        i = j
        while i < len(text) and text[i].isspace():
            i += 1
    return out


def fetch_releases(repo):
    """-> (releases, why). releases is None when the read failed, and `why` says so.
    A release is (tag, body_or_None) for every PUBLISHED (non-draft) release."""
    if not shutil.which("gh"):
        return None, "`gh` is not on PATH"
    try:
        r = subprocess.run(["gh", "api", "--paginate", "repos/%s/releases?per_page=100" % repo],
                           capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, "`gh api` did not run to completion: %s" % e
    if r.returncode != 0:
        return None, "`gh api` exited %d: %s" % (r.returncode, " ".join(r.stderr.split())[:200])
    try:
        raw = decode_stream(r.stdout)
    except ValueError as e:
        return None, "the API answer was not parseable: %s" % e
    rels = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("tag_name"), str):
            return None, "a release entry had no tag_name"
        if item.get("draft"):
            continue
        body = item.get("body")
        rels.append((item["tag_name"], body if isinstance(body, str) else None))
    return rels, ""


def judge(releases, baseline):
    """Pure. -> (findings, voids, notes, counts). VOID is decided before the comparison."""
    findings, voids, notes = [], [], []
    base = set(baseline)
    unread = {t for t, b in releases if b is None}
    for t in sorted(unread):
        voids.append("VOID %s: its body could not be read -- not judged, and NOT known-fallback "
                     "even if recorded in the baseline" % t)
    existing = {t for t, _ in releases}
    n_clean = n_known = 0
    for tag, body in sorted(releases):
        if body is None:
            continue
        fb = is_fallback(body)
        if fb and tag not in base:
            findings.append("NEW-FALLBACK %s: published with the fallback body and not in the "
                            "baseline -- re-run release-notes for this tag after the org usage "
                            "limit resets; do NOT add it to the baseline" % tag)
        elif fb:
            n_known += 1
            notes.append("KNOWN-FALLBACK %s: recorded in the baseline, awaiting backfill" % tag)
        elif tag in base:
            findings.append("STALE-BASELINE-ENTRY %s: in the baseline but its body is now CLEAN "
                            "-- the backfill happened, delete the entry" % tag)
        else:
            n_clean += 1
    for tag in sorted(base - existing):
        findings.append("STALE-BASELINE-ENTRY %s: in the baseline but no such published "
                        "release exists -- delete the entry" % tag)
    return findings, voids, notes, (len(releases), n_known, n_clean)


def run_live(repo, baseline_path, out):
    try:
        with open(baseline_path, encoding="utf-8") as fh:
            baseline = parse_baseline(fh.read())
    except ImportError:
        out("MISSING DEPENDENCY: PyYAML. This is NOT a pass.")
        return 3
    except (OSError, ValueError) as e:
        out("BASELINE UNREADABLE: %s: %s. This is NOT a pass." % (baseline_path, e))
        return 3
    rels, why = fetch_releases(repo)
    if rels is None:
        out("VOID: could not read the releases of %s: %s. This is NOT a pass: nothing was "
            "observed, so 'no fallbacks found' would be a claim about a dead instrument."
            % (repo, why))
        return 2
    if not rels:
        out("VOID: %s has zero published releases. This is NOT a pass: an empty window cannot "
            "show that no release carries the fallback." % repo)
        return 2
    findings, voids, notes, (n, known, clean) = judge(rels, baseline)
    for line in notes + findings + voids:
        out(line)
    if findings:
        out("FAIL: %d finding(s) over %d release(s) (%d known fallback, %d clean)%s"
            % (len(findings), n, known, clean,
               "; %d VOID, also NOT a pass" % len(voids) if voids else ""))
        return 1
    if voids:
        out("VOID: %d of %d release(s) could not be read. This is NOT a pass." % (len(voids), n))
        return 2
    out("PASS: %d release(s) read in %s, %d known fallback (recorded), %d clean, 0 new"
        % (n, repo, known, clean))
    return 0


def _vcs(root, *a):
    return subprocess.run(["git", "-C", root] + list(a), capture_output=True, text=True)


def baseline_versions(root, rel):
    """-> (versions, skipped). Every committed version of `rel` (oldest first), then the
    working copy when it differs. versions: [(label, [tags])]."""
    shas = _vcs(root, "log", "--reverse", "--format=%H", "--", rel).stdout.split()
    versions, skipped = [], []
    for sha in shas:
        shown = _vcs(root, "show", "%s:%s" % (sha, rel))
        try:
            if shown.returncode != 0:
                raise ValueError("file absent in that commit")
            versions.append((sha[:7], parse_baseline(shown.stdout)))
        except ValueError as e:
            skipped.append("%s: %s" % (sha[:7], e))
    path = os.path.join(root, rel)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            cur = parse_baseline(fh.read())
        if not versions or versions[-1][1] != cur:
            versions.append(("working tree", cur))
    return versions, skipped


def find_growth(versions):
    """[(label, [tags])] oldest first -> problems. A tag may not APPEAR in a later version
    that the previous version lacked; the first version is the seed."""
    problems = []
    for i in range(1, len(versions)):
        prev, (label, cur) = set(versions[i - 1][1]), versions[i]
        for t in sorted(set(cur) - prev):
            problems.append("BASELINE-GROWN %s: added to the baseline in %s -- the baseline can "
                            "only SHRINK. A new fallback is a failure to fix (re-run "
                            "release-notes), never an entry to record" % (t, label))
    return problems


def run_history(root, rel, out):
    if not shutil.which("git") or not os.path.exists(os.path.join(root, ".git")):
        out("VOID: no history to read for %s. This is NOT a pass." % rel)
        return 2
    if _vcs(root, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
        out("VOID: shallow clone -- earlier versions of %s are not visible, so growth cannot be "
            "ruled out. This is NOT a pass. Fetch full history (fetch-depth: 0)." % rel)
        return 2
    try:
        versions, skipped = baseline_versions(root, rel)
    except ImportError:
        out("MISSING DEPENDENCY: PyYAML. This is NOT a pass.")
        return 3
    except (OSError, ValueError) as e:
        out("BASELINE UNREADABLE: %s: %s. This is NOT a pass." % (rel, e))
        return 3
    for s in skipped:
        out("SKIPPED-VERSION %s" % s)
    if not versions:
        out("VOID: no version of %s found in history or on disk. This is NOT a pass." % rel)
        return 2
    problems = find_growth(versions)
    for p in problems:
        out(p)
    out("BASELINE-HISTORY: %d version(s) of %s checked, %d growth" % (len(versions), rel,
                                                                      len(problems)))
    return 1 if problems else 0


# --------------------------------------------------------------------------- self-test

def finish(ran, fails, floor):
    if ran < floor:
        print("VOID: only %d arm(s) ran (floor %d). This is NOT a pass." % (ran, floor))
        return 2
    # An expression, not an `if`: the sweep mutates `if` statements, and a mutated verdict
    # function would report its OWN broken verdict as a pass (it is the reporter). The
    # `verdict logic` arms below run this function through a second process instead.
    print(("SELF-TEST FAIL: %d of %d arm(s): %s" % (len(fails), ran, "; ".join(fails)),
           "SELF-TEST PASS: %d arm(s)" % ran)[not fails])
    return int(bool(fails))


def self_test(stmode=None):
    me = os.path.abspath(__file__)
    fails, ran = [], [0]
    tmp = tempfile.mkdtemp(prefix="rnf-selftest-")
    stubdir = os.path.join(tmp, "bin")
    os.mkdir(stubdir)
    stub = os.path.join(stubdir, "gh")
    with open(stub, "w") as fh:   # a fake `gh`: emits $FAKE_GH_OUT, exits $FAKE_GH_RC
        fh.write('#!/bin/sh\n'
                 'if [ "$1" = repo ]; then [ "${FAKE_REPO_RC:-0}" = 0 ] && echo o/r; '
                 'exit "${FAKE_REPO_RC:-0}"; fi\n'
                 'cat "$FAKE_GH_OUT"\nexit "${FAKE_GH_RC:-0}"\n')
    os.chmod(stub, 0o755)

    def check(name, cond, detail=""):
        ran[0] += 1
        fails.extend([] if cond else [name])   # no `if`: see finish()
        print("  %s: %s%s" % ("ok  " if cond else "FAIL", name,
                              "" if cond else "  [%s]" % detail))

    if stmode is not None:
        # Internal modes, run by the self-test on ITSELF so the verdict logic is exercised:
        # `fail` must exit 1 (one true arm, one false), `void` must exit 2 (no arm ran).
        if stmode == "fail":
            check("injected true arm", True)
            check("injected false arm", False)
        shutil.rmtree(tmp, ignore_errors=True)
        return finish(ran[0], fails, 1 if stmode == "fail" else 30)

    def live(releases_json, tags, rc=0, gh=True, baseline_text=None, raw=None, repo_args=True,
             repo_rc=0):
        d = tempfile.mkdtemp(dir=tmp)
        fo = os.path.join(d, "out.json")
        with open(fo, "w") as fh:
            fh.write(raw if raw is not None else json.dumps(releases_json))
        bp = os.path.join(d, "b.yaml")
        with open(bp, "w") as fh:
            fh.write(baseline_text if baseline_text is not None
                     else "tags: [%s]\n" % ", ".join(tags))
        path = stubdir + os.pathsep + "/usr/bin:/bin" if gh else os.path.join(tmp, "nogh")
        env = dict(os.environ, PATH=path, FAKE_GH_OUT=fo, FAKE_GH_RC=str(rc),
                   FAKE_REPO_RC=str(repo_rc))
        env.pop("GITHUB_REPOSITORY", None)
        r = subprocess.run([sys.executable, "-I", me] + (["--repo", "o/r"] if repo_args else [])
                           + ["--baseline", bp, "--root", "/"],
                           capture_output=True, text=True, env=env)
        return r.returncode, r.stdout + r.stderr

    def rel(tag, body, draft=False):
        return {"tag_name": tag, "draft": draft, "body": body}
    FB = MARKER + "\n\nGenerated notes are unavailable for this release. The org's token...\n"
    FB2 = MARKER + "\n" + FALLBACKS[0] + "\nCommits\n"
    OK = MARKER + "\n\n## 1.0.0\n\nReal notes.\n"
    CLEAN = [rel("1.0.0", OK)]

    # ---- VOID FIRST: a run that never observed the window must never print PASS
    print("VOID arms (first):")
    rc, o = live(CLEAN, [], gh=False)
    check("void: no gh -> exit 2, NOT a pass",
          rc == 2 and "NOT a pass" in o and "PASS:" not in o
          and "not on PATH" in o, o)
    rc, o = live(CLEAN, [], rc=1)
    check("void: gh fails (unauthenticated/API down) -> exit 2, NOT a pass",
          rc == 2 and "NOT a pass" in o and "PASS:" not in o and "exited 1" in o, o)
    rc, o = live(None, [], raw="<html>rate limited</html>")
    check("void: unparseable answer -> exit 2, no Traceback",
          rc == 2 and "not parseable" in o and "Traceback" not in o, o)
    rc, o = live([], [])
    check("void: zero releases -> exit 2, NOT a pass",
          rc == 2 and "zero published releases" in o and "NOT a pass" in o
          and "PASS:" not in o, o)
    rc, o = live([rel("1.0.0", None)], [])
    check("void: a body that cannot be read -> exit 2, NOT a pass",
          rc == 2 and "VOID 1.0.0" in o and "PASS:" not in o, o)
    rc, o = live([rel("1.0.0", None)], ["1.0.0"])
    check("void outranks the baseline: an unread RECORDED tag is not 'known fallback'",
          rc == 2 and "VOID 1.0.0" in o and "KNOWN-FALLBACK" not in o and "PASS:" not in o, o)
    rc, o = live([{"draft": False}], [])
    check("void: an entry with no tag_name -> exit 2, no Traceback",
          rc == 2 and "no tag_name" in o and "Traceback" not in o, o)
    rc, o = live([rel("1.0.0", None), rel("2.0.0", FB)], [])
    check("a finding AND a void: exit 1, both printed, void flagged NOT a pass",
          rc == 1 and "NEW-FALLBACK 2.0.0" in o and "VOID 1.0.0" in o and "NOT a pass" in o, o)
    rc, o = live(None, [], raw='{"a": 1}')
    check("void: an answer that is not an array -> exit 2, names why, no Traceback",
          rc == 2 and "not a JSON array" in o and "Traceback" not in o, o)
    rc, o = live(CLEAN, [], repo_args=False, repo_rc=1)
    check("void: no --repo, no env, gh cannot resolve one -> exit 2, NOT a pass",
          rc == 2 and "cannot tell which repository" in o and "NOT a pass" in o, o)
    rc, o = live(CLEAN, [], repo_args=False, gh=False)
    check("void: no --repo, no env, no gh -> exit 2, NOT a pass",
          rc == 2 and "cannot tell which repository" in o, o)
    check("void arms ran before any other arm", ran[0] == 11, str(ran[0]))

    print("comparison arms:")
    rc, o = live([rel("2.0.0", FB), rel("1.0.0", OK)], [])
    check("1. new fallback not in baseline -> exit 1 naming the tag",
          rc == 1 and "NEW-FALLBACK 2.0.0" in o and "NEW-FALLBACK 1.0.0" not in o, o)
    rc, o = live([rel("2.0.0", FB2)], [])
    check("1b. the newer `:fallback` marker is caught too",
          rc == 1 and "NEW-FALLBACK 2.0.0" in o, o)
    rc, o = live([rel("2.0.0", FB), rel("1.0.0", OK)], ["2.0.0"])
    check("2. fallback IN the baseline -> pass, recorded not new",
          rc == 0 and "KNOWN-FALLBACK 2.0.0" in o and "1 known fallback" in o
          and "NEW-FALLBACK" not in o, o)
    rc, o = live([rel("2.0.0", OK)], ["2.0.0"])
    check("3. baseline tag whose body is now clean -> STALE finding naming it",
          rc == 1 and "STALE-BASELINE-ENTRY 2.0.0" in o and "CLEAN" in o, o)
    rc, o = live([rel("1.0.0", OK)], ["0.9.9"])
    check("4. baseline tag that no longer exists -> STALE finding naming it",
          rc == 1 and "STALE-BASELINE-ENTRY 0.9.9" in o and "no such published" in o, o)
    rc, o = live(CLEAN, [])
    check("positive control: a clean release -> PASS counting 1 read, 1 clean, 0 known",
          rc == 0 and "PASS: 1 release(s) read" in o and "1 clean" in o
          and "0 known" in o, o)
    rc, o = live([rel("2.0.0", "Hand written release, long enough to outrun the marker. "
                      "Generated notes are unavailable for this release.")], [])
    check("a body without our leading marker is not ours and is not flagged", rc == 0, o)
    rc, o = live([rel("2.0.0", "Generated notes are unavailable for this release.\n" + MARKER)],
                 [])
    check("the fallback sentence BEFORE the marker does not match (upstream glob order)",
          rc == 0, o)
    rc, o = live([rel("2.0.0", FB, draft=True), rel("1.0.0", OK)], [])
    check("a draft is not published and is skipped", rc == 0 and "1 release(s) read" in o, o)
    two_pages = json.dumps([rel("2.0.0", FB)]) + "\n" + json.dumps([rel("1.0.0", OK)])
    rc, o = live(None, [], raw=two_pages)
    check("paginated output (two arrays back to back) is read whole",
          rc == 1 and "NEW-FALLBACK 2.0.0" in o and "over 2 release(s)" in o, o)
    rc, o = live(CLEAN, [], baseline_text="tags: [not-a-tag]\n")
    check("malformed baseline -> exit 3, NOT a pass, no Traceback",
          rc == 3 and "NOT a pass" in o and "Traceback" not in o, o)
    rc, o = live(CLEAN, [], baseline_text="tags: [1.0.0, 1.0.0]\n")
    check("duplicate baseline tag -> exit 3", rc == 3 and "duplicate" in o, o)
    rc, o = live(CLEAN, [], baseline_text="tags: []\nextra: 1\n")
    check("extra key in baseline -> exit 3", rc == 3 and "exactly the key" in o, o)
    rc, o = live(CLEAN, [], baseline_text="tags: 5\n")
    check("non-list tags -> exit 3", rc == 3 and "must be a list" in o, o)
    rc, o = live(CLEAN, [], baseline_text="tags: [1.0.0\n")
    check("unparseable yaml -> exit 3, no Traceback",
          rc == 3 and "not parseable" in o and "Traceback" not in o, o)
    r = subprocess.run([sys.executable, "-I", me, "--repo", "o/r", "--baseline",
                        os.path.join(tmp, "absent.yaml"), "--root", "/"],
                       capture_output=True, text=True)
    check("absent baseline -> exit 3, no Traceback",
          r.returncode == 3 and "Traceback" not in r.stdout + r.stderr, r.stdout + r.stderr)

    print("verdict logic (the self-test run on itself):")
    for mode, want, text in (("fail", 1, "SELF-TEST FAIL: 1 of 2 arm(s): injected false arm"),
                             ("void", 2, "VOID: only 0 arm(s) ran")):
        r = subprocess.run([sys.executable, "-I", me, "--self-test", "--self-test-mode", mode],
                           capture_output=True, text=True)
        check("verdict: injected %s -> exit %d naming it" % (mode, want),
              r.returncode == want and text in r.stdout and "SELF-TEST PASS" not in r.stdout,
              r.stdout + r.stderr)

    print("matcher units:")
    check("matcher: the real 0.3.14 body shape is a fallback",
          is_fallback(MARKER + "\n\nGenerated notes are unavailable for this release. The org's "
                      "Claude subscription token has hit its usage limit"))
    check("matcher: real notes are not", not is_fallback(OK))
    check("live: resolving the repo through gh works (positive control for the VOID above)",
          live(CLEAN, [], repo_args=False)[0] == 0)
    check("matcher: empty body is not", not is_fallback(""))
    check("find_growth: a re-added tag counts as growth",
          len(find_growth([("a", ["1.0.0"]), ("b", []), ("c", ["1.0.0"])])) == 1)

    print("baseline growth (--history) arms:")
    try:
        genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                    GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        d = os.path.join(tmp, "repo")
        os.mkdir(d)

        def vcs(*a):
            subprocess.run(["git", "-C", d] + list(a), check=True, capture_output=True,
                           env=genv)

        def commit(tags):
            with open(os.path.join(d, "b.yaml"), "w") as fh:
                fh.write("tags: [%s]\n" % ", ".join(tags))
            vcs("add", "b.yaml")
            vcs("commit", "-q", "-m", "baseline")

        def hist(root=None):
            r = subprocess.run([sys.executable, "-I", me, "--history", "--root", root or d,
                                "--baseline", "b.yaml"], capture_output=True, text=True)
            return r.returncode, r.stdout + r.stderr
        vcs("init", "-q")
        commit(["1.0.0", "1.0.1"])
        rc, o = hist()
        check("seed commit (first version) is allowed", rc == 0 and "0 growth" in o, o)
        commit(["1.0.1"])
        rc, o = hist()
        check("a SHRINK passes", rc == 0 and "0 growth" in o, o)
        commit(["1.0.1", "2.0.0"])
        rc, o = hist()
        check("5. a commit ADDING a tag to the baseline -> exit 1, message names the tag",
              rc == 1 and "BASELINE-GROWN 2.0.0" in o and "can only SHRINK" in o
              and "BASELINE-GROWN 1.0.1" not in o, o)
        with open(os.path.join(d, "b.yaml"), "w") as fh:
            fh.write("tags: [1.0.1, 2.0.0, 3.0.0]\n")
        rc, o = hist()
        check("5b. an UNCOMMITTED addition is caught too (working tree)",
              rc == 1 and "BASELINE-GROWN 3.0.0" in o and "working tree" in o, o)
        vcs("checkout", "-q", "--", "b.yaml")
        with open(os.path.join(d, "b.yaml"), "w") as fh:
            fh.write("tags: [broken\n")
        rc, o = hist()
        check("5c. an unreadable working copy -> exit 3, no Traceback",
              rc == 3 and "NOT a pass" in o and "Traceback" not in o, o)
        vcs("checkout", "-q", "--", "b.yaml")
        vcs("rm", "-q", "b.yaml")
        vcs("commit", "-q", "-m", "delete baseline")
        commit(["1.0.1", "2.0.0", "4.0.0"])
        rc, o = hist()
        check("5d. delete then re-add with MORE tags: the deleting commit is named as "
              "skipped (file absent) and the growth is still caught",
              rc == 1 and "file absent" in o and "BASELINE-GROWN 4.0.0" in o, o)
        clone = os.path.join(tmp, "shallow")
        subprocess.run(["git", "clone", "-q", "--depth", "1", "file://" + d, clone],
                       check=True, capture_output=True, env=genv)
        rc, o = hist(clone)
        check("void: shallow clone -> exit 2, NOT a pass",
              rc == 2 and "NOT a pass" in o and "shallow" in o, o)
        rc, o = hist(tmp)
        check("void: no history -> exit 2, NOT a pass, no Traceback",
              rc == 2 and "no history to read" in o and "NOT a pass" in o
              and "Traceback" not in o, o)
        os.mkdir(os.path.join(tmp, "empty"))
        subprocess.run(["git", "-C", os.path.join(tmp, "empty"), "init", "-q"], check=True,
                       capture_output=True, env=genv)
        rc, o = hist(os.path.join(tmp, "empty"))
        check("void: a repo that never held the baseline -> exit 2, NOT a pass",
              rc == 2 and "no version" in o and "NOT a pass" in o, o)
    except (OSError, subprocess.CalledProcessError) as e:
        check("history arms ran to completion", False, repr(e))

    print("the shipped baseline:")
    try:
        with open(os.path.join(REPO_ROOT, DEFAULT_BASELINE), encoding="utf-8") as fh:
            shipped = parse_baseline(fh.read())
        check("shipped baseline parses and is non-empty", len(shipped) > 0, str(shipped))
    except (OSError, ValueError, ImportError) as e:
        check("shipped baseline parses", False, repr(e))

    shutil.rmtree(tmp, ignore_errors=True)
    return finish(ran[0], fails, 30)


def mode_selftest(a):
    return self_test(a.stmode)


def mode_history(a):
    return run_history(a.root, a.baseline, print)


def mode_live(a):
    repo = a.repo or os.environ.get("GITHUB_REPOSITORY")
    if not repo and shutil.which("gh"):
        r = subprocess.run(["gh", "repo", "view", "--json", "nameWithOwner", "-q",
                            ".nameWithOwner"], capture_output=True, text=True, cwd=a.root)
        repo = r.stdout.strip() if r.returncode == 0 else None
    if not repo:
        print("VOID: cannot tell which repository to read (no --repo, no $GITHUB_REPOSITORY, "
              "gh could not resolve one). This is NOT a pass.")
        return 2
    return run_live(repo, os.path.join(a.root, a.baseline), print)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--self-test", "--selftest", dest="mode", action="store_const",
                    const=mode_selftest)
    ap.add_argument("--history", dest="mode", action="store_const", const=mode_history,
                    help="offline: fail if any commit ADDED a tag to the baseline")
    ap.add_argument("--self-test-mode", dest="stmode", choices=["fail", "void"],
                    help=argparse.SUPPRESS)
    ap.add_argument("--repo", help="OWNER/NAME (default: $GITHUB_REPOSITORY, else gh's repo)")
    ap.add_argument("--root", default=REPO_ROOT)
    ap.add_argument("--baseline", default=DEFAULT_BASELINE)
    ap.set_defaults(mode=mode_live, stmode=None)
    a = ap.parse_args()
    return a.mode(a)


if __name__ == "__main__":
    sys.exit(main())
