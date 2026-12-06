#!/usr/bin/env python3
"""docs/release.md's version table must agree with charts/*/Chart.yaml.

WHY THIS EXISTS. The table went stale FOUR times. Twice it was corrected by hand the
same day it drifted; the fourth time it drifted inside the very pull request whose
commit message said it had been updated -- a rebase dropped the hunk and nothing
noticed, because a markdown table is not code and no screen read it.

WHY IT IS CHECKABLE ONLY NOW. The table was headed "Current published versions", which
is a claim about the REGISTRY. Charts here are bumped when their content changes, which
happens BEFORE the tag, so between a bump and a release the table was legitimately
ahead of what was published -- and a screen enforcing "table == Chart.yaml" would have
contradicted its own heading, while one enforcing "table == newest tag" would have been
red for most of the repo's life. Neither is a usable gate.

Retitled to "Versions the next tag will publish", the table states what is in the
working tree, which is exactly what a tag pushed from this commit would publish. That
makes it a mechanical fact with a single source, and this screen enforces it.

VOID IS NOT A PASS. A missing table, an unparsable one, or a chart set that does not
line up is reported as VOID -- the screen formed no opinion -- rather than silently
passing on nothing. An empty table that matched an empty chart set would otherwise be
the quietest possible success.
"""
import glob
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOC = os.path.join(REPO, "docs", "release.md")
HEADING = "Versions the next tag will publish"
PUBLISH_ANNOTATION = "krateo.io/publish"

ROW = re.compile(r"^\|\s*`([a-z0-9-]+)`\s*\|\s*`([0-9][^`]*)`\s*\|\s*$", re.M)


class Void(Exception):
    """The screen could not form an opinion. NOT a pass."""


def table_versions(text):
    """chart -> version, read from the table under HEADING."""
    i = text.find("## " + HEADING)
    if i < 0:
        raise Void("docs/release.md has no '## %s' section, so there is no table to "
                   "check. If it was renamed, this screen is now checking nothing"
                   % HEADING)
    # stop at the next heading so a later table cannot be mistaken for this one
    j = text.find("\n## ", i + 1)
    body = text[i: j if j > 0 else len(text)]
    rows = ROW.findall(body)
    if not rows:
        raise Void("the '%s' table parsed to ZERO rows. An empty table trivially "
                   "agrees with everything" % HEADING)
    out = {}
    for name, ver in rows:
        if name in out:
            raise Void("chart %r appears twice in the table, so it cannot be compared "
                       "against one version" % name)
        out[name] = ver.strip()
    return out


def chart_versions(repo=REPO):
    """chart -> version, for charts that declare themselves published.

    `repo` is a parameter only so the self-test can point it at a fixture tree."""
    out = {}
    for path in sorted(glob.glob(os.path.join(repo, "charts/*/Chart.yaml"))):
        text = open(path).read()
        published = re.search(r'["\']?%s["\']?\s*:\s*["\']?true["\']?'
                              % re.escape(PUBLISH_ANNOTATION), text)
        if not published:
            continue
        ver = None
        for line in text.split("\n"):
            if line.startswith("version:"):
                ver = line.split(":", 1)[1].strip()
                break
        name = os.path.basename(os.path.dirname(path))
        if ver is None:
            raise Void("charts/%s/Chart.yaml declares no `version:`, so the table "
                       "cannot be compared against it" % name)
        out[name] = ver
    if not out:
        raise Void("no chart declares `%s: true`, so this screen compared the table "
                   "against an empty set" % PUBLISH_ANNOTATION)
    return out


def compare(table, charts):
    """Return a list of (chart, table_version, chart_version, message)."""
    findings = []
    for name in sorted(set(table) | set(charts)):
        t, c = table.get(name), charts.get(name)
        if t is None:
            findings.append((name, "-", c,
                             "published chart is MISSING from the table, so a reader "
                             "cannot see what the next tag will publish for it"))
        elif c is None:
            findings.append((name, t, "-",
                             "table lists a chart that is not a published chart here. "
                             "Either it was unpublished and the row outlived it, or the "
                             "name is wrong"))
        elif t != c:
            findings.append((name, t, c,
                             "table says %s, Chart.yaml says %s. The chart is the "
                             "source of truth" % (t, c)))
    return findings


def run(doc=DOC, repo=REPO):
    """`doc` and `repo` are parameters only so the self-test can drive the real flow."""
    try:
        text = open(doc).read()
    except OSError as e:
        raise Void("cannot read docs/release.md (%s)" % e)
    table, charts = table_versions(text), chart_versions(repo)
    findings = compare(table, charts)

    print("checked %d table row(s) against %d published chart(s)"
          % (len(table), len(charts)))
    for name in sorted(charts):
        print("  %-24s table=%-10s chart=%s"
              % (name, table.get(name, "(missing)"), charts[name]))
    if findings:
        print("\nACTIONABLE (%d):" % len(findings))
        for name, t, c, msg in findings:
            print("  %-24s %s" % (name, msg))
        print("\nFAIL -- docs/release.md disagrees with the charts.")
        return 1
    print("\nPASS -- the table matches every published chart.")
    return 0


def selftest():
    cases, failures = [], []

    def case(n, ok):
        cases.append((n, ok))
        if not ok:
            failures.append(n)

    doc = ("# x\n\n## " + HEADING + "\n\nblurb\n\n| chart | version |\n|---|---|\n"
           "| `a` | `1.0.0` |\n| `b` | `2.0.0` |\n\n## Something else\n\n"
           "| `c` | `9.9.9` |\n")
    t = table_versions(doc)
    case("reads the rows under the heading", t == {"a": "1.0.0", "b": "2.0.0"})
    case("a table under a LATER heading is not absorbed", "c" not in t)

    case("agreement -> no findings", compare({"a": "1.0.0"}, {"a": "1.0.0"}) == [])

    f = compare({"a": "1.0.0"}, {"a": "1.0.1"})
    case("a version mismatch -> FINDING",
         len(f) == 1 and "source of truth" in f[0][3])

    f = compare({}, {"a": "1.0.0"})
    case("a published chart missing from the table -> FINDING",
         len(f) == 1 and "MISSING from the table" in f[0][3])

    f = compare({"ghost": "1.0.0"}, {"a": "1.0.0"})
    case("a table row for no published chart -> FINDING", len(f) == 2)

    # VOID arms: an absence must not read as a pass
    # Each VOID arm asserts the EXACT reason, not merely that a Void was raised: with the
    # heading check disabled the "no heading" input still raised a Void (the zero-rows one),
    # so an `except Void` arm could not tell the two apart.
    def void_is(name, fn, want):
        try:
            fn()
            case("VOID: %s (no Void raised)" % name, False)
        except Void as e:
            if str(e) == want:
                case("VOID: %s" % name, True)
            else:
                case("VOID: %s (right exit, WRONG reason: %s)" % (name, e), False)

    void_is("no heading", lambda: table_versions("# x\n\nnothing here\n"),
            "docs/release.md has no '## %s' section, so there is no table to "
            "check. If it was renamed, this screen is now checking nothing" % HEADING)
    void_is("heading but no rows",
            lambda: table_versions("## " + HEADING + "\n\nprose only\n"),
            "the '%s' table parsed to ZERO rows. An empty table trivially "
            "agrees with everything" % HEADING)
    void_is("a chart listed twice",
            lambda: table_versions("## " + HEADING +
                                   "\n\n| `a` | `1.0.0` |\n| `a` | `2.0.0` |\n"),
            "chart 'a' appears twice in the table, so it cannot be compared "
            "against one version")

    # compare(): whole findings, so each rule is pinned by its own message
    MISSING = ("published chart is MISSING from the table, so a reader "
               "cannot see what the next tag will publish for it")
    GHOST = ("table lists a chart that is not a published chart here. "
             "Either it was unpublished and the row outlived it, or the "
             "name is wrong")
    case("a table row for no published chart -> BOTH findings, exact",
         compare({"ghost": "1.0.0"}, {"a": "1.0.0"})
         == [("a", "-", "1.0.0", MISSING), ("ghost", "1.0.0", "-", GHOST)])
    case("a version mismatch -> exact finding",
         compare({"a": "1.0.0"}, {"a": "1.0.1"})
         == [("a", "1.0.0", "1.0.1",
              "table says 1.0.0, Chart.yaml says 1.0.1. The chart is the source of truth")])

    # chart_versions() and run() against a fixture tree (they read the filesystem)
    import tempfile
    import shutil
    import io
    import contextlib
    tmp = tempfile.mkdtemp(prefix="rt-selftest-")
    try:
        def tree(name, charts, doc_text):
            root = os.path.join(tmp, name)
            for cname, body in charts.items():
                os.makedirs(os.path.join(root, "charts", cname))
                with open(os.path.join(root, "charts", cname, "Chart.yaml"), "w") as fh:
                    fh.write(body)
            os.makedirs(os.path.join(root, "docs"))
            with open(os.path.join(root, "docs", "release.md"), "w") as fh:
                fh.write(doc_text)
            return root

        PUB = 'annotations:\n  "krateo.io/publish": "true"\n'
        r1 = tree("one", {"a": "name: a\nappVersion: 7.7.7\nversion: 1.0.0\n" + PUB,
                          "b": "name: b\nversion: 2.0.0\n"}, "")
        try:
            read = chart_versions(r1)
        except Void as e:
            read = "VOID: %s" % e
        case("chart_versions: published chart read, unpublished one excluded, "
             "appVersion not mistaken for version", read == {"a": "1.0.0"})
        r2 = tree("two", {"a": "name: a\n" + PUB}, "")
        void_is("a published chart with no `version:`", lambda: chart_versions(r2),
                "charts/a/Chart.yaml declares no `version:`, so the table "
                "cannot be compared against it")
        r3 = tree("three", {"a": "name: a\nversion: 1.0.0\n"}, "")
        void_is("no published chart at all", lambda: chart_versions(r3),
                "no chart declares `krateo.io/publish: true`, so this screen compared "
                "the table against an empty set")

        def drive(root, doc_text=None):
            """run() against `root`; -> (rc, stdout lines)."""
            d = os.path.join(root, "docs", "release.md")
            if doc_text is not None:
                with open(d, "w") as fh:
                    fh.write(doc_text)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                try:
                    rc = run(d, root)
                except Void as e:
                    return -1, ["VOID: %s" % e]
            return rc, buf.getvalue().split("\n")

        def drive_case(name, got, want_rc, must, emit=case):
            rc, lines = got
            if rc != want_rc:
                emit("%s (wrong exit %d, want %d)" % (name, rc, want_rc), False)
                return
            lacking = [m for m in must if m not in lines]
            if lacking:
                emit("%s (right exit, WRONG reason: missing line %r)" % (name, lacking[0]),
                     False)
                return
            emit(name, True)

        head = "## " + HEADING + "\n\n| `a` | `%s` |\n"
        drive_case("run: table agrees -> PASS",
                   drive(r1, head % "1.0.0"), 0,
                   ["checked 1 table row(s) against 1 published chart(s)",
                    "PASS -- the table matches every published chart."])
        drive_case("run: table disagrees -> FAIL, with the finding printed",
                   drive(r1, head % "1.0.1"), 1,
                   ["ACTIONABLE (1):",
                    "  %-24s table says 1.0.1, Chart.yaml says 1.0.0. The chart is the "
                    "source of truth" % "a",
                    "FAIL -- docs/release.md disagrees with the charts."])
        # The helper's two failure messages must be distinguishable, and must FAIL: a helper
        # that cannot report is the same as no arm. Driven with deliberately wrong wants.
        sink = []
        drive_case("probe", (1, ["x"]), 0, [], emit=lambda n, ok: sink.append((n, ok)))
        drive_case("probe", (1, ["x"]), 1, ["y"], emit=lambda n, ok: sink.append((n, ok)))
        drive_case("probe", (1, ["x"]), 1, ["x"], emit=lambda n, ok: sink.append((n, ok)))
        case("drive_case reports wrong-exit, wrong-reason and pass as three distinct results",
             sink == [("probe (wrong exit 1, want 0)", False),
                      ("probe (right exit, WRONG reason: missing line 'y')", False),
                      ("probe", True)])
        try:
            run(os.path.join(tmp, "no-such-file.md"), r1)
            case("run: unreadable doc -> VOID (no Void raised)", False)
        except Void as e:
            case("run: unreadable doc -> VOID" if str(e).startswith(
                "cannot read docs/release.md (") else
                 "run: unreadable doc (right exit, WRONG reason: %s)" % e,
                 str(e).startswith("cannot read docs/release.md ("))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # DISCRIMINATOR: compare must be able to return a finding at all. Three arms above
    # expect "clean"; without this they would pass against a compare() that never
    # reports anything.
    case("DISCRIMINATOR: compare CAN return a finding",
         len(compare({"a": "1.0.0"}, {"a": "9.9.9"})) == 1)

    for n, ok in cases:
        print("  %-58s %s" % (n, "ok" if ok else "FAIL"))
    print("selftest: %d cases, %d failure(s)" % (len(cases), len(failures)))
    for x in failures:
        print("  failed: %s" % x)
    return 1 if failures else 0


_WANT_SELFTEST = False

if __name__ == "__main__":
    # MODE FLAGS: both spellings accepted, anything else REFUSED.
    # This repo spells it `--selftest` on some screens and `--self-test` on others, and a
    # bare `in sys.argv` test SILENTLY RUNS THE OTHER MODE on a typo, exiting 0. That
    # produced two false conclusions in one session: a screen was reported as "not running
    # its controls" when the flag was merely misspelt, and a second was read as failing
    # when argparse had refused the argument. The argparse-based screens caught it; these
    # could not.
    #
    # Inlined rather than shared because the Makefile runs these under `python3 -I`, which
    # removes the script's directory from sys.path -- verified, not assumed -- so a sibling
    # import fails. Six duplicated lines are the price of that isolation.
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.stderr.write("a mistyped mode flag would otherwise run the OTHER mode and exit 0.\n")
        sys.exit(64)
    _WANT_SELFTEST = bool({"--self-test", "--selftest"} & set(sys.argv[1:]))
    if _WANT_SELFTEST:
        sys.exit(selftest())
    try:
        sys.exit(run())
    except Void as v:
        print("VOID: %s" % v)
        print("NOT a pass.")
        sys.exit(2)
