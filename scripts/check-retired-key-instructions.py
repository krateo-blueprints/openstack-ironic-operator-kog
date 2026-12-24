#!/usr/bin/env python3
"""A retired values key may only be MENTIONED next to the marker that says it is gone.

WHY (#216 follow-up). `managementCluster.apiUrl` left the kubernetes-cluster schema in
0.13.25, yet the docs went on telling operators to "change spec.managementCluster.apiUrl
and pick the matching ..." PR #217 claimed five corrections; the real surface was 21
mentions and #218 fixed 7 live instructions. Nothing detected the class, so it can come
back.

THE RULE, inverted into a positive requirement instead of classifying intent. Every
mention of a retired key must have, within WINDOW lines either side (the same line, or
two lines of context -- enough for a wrapped comment or a markdown bullet, not enough to
borrow the marker of the paragraph next door):

    (a) the version that retired it (`0.13.25`, `v0.13.25`, or `v0-13-25`), AND
    (b) a removal word (removed, gone, drops, replaced, no longer, until now, ...).

A death notice carries both and passes; "change spec.managementCluster.apiUrl" carries
neither and fails. Requiring the VERSION as well as the word stops "removed" elsewhere
in the window from vouching for a key that is a different key's story.

RETIRED is declared data below. Each entry was checked against values.schema.json: the
key must be ABSENT from every chart schema (an entry for a live key would demand a death
notice on a live field), and the self-test re-asserts that on every run.

SCOPE: every tracked-looking text file in the repo (walked, not listed, so the scope
cannot silently narrow), minus .git, this script, and any NESTED CHECKOUT -- a directory
with its own .git, such as an agent worktree, which holds a second copy of every file
here and is not content of this repo. Pruned checkouts are counted and named on every
run; walk() says why that test is derived rather than a hardcoded path. Exemptions are bounded and PRINTED:
  SKIP_SCRIPT  this file, which must name the keys to declare them;
  KEY_SKIP     serviceAccountName is a live PodSpec field in manifests that are not
               KubernetesCluster CRs; those files are skipped for that one key only;
  FROZEN       chart bytes already published at an unreleased-but-immutable version
               (editing a template or values.yaml comment moves the chart's content and
               would demand a version bump). Each is pinned by (path, exact line text),
               so a moved or reworded line is NOT exempt and a new mention is not either.

Exit: 0 PASS, 1 FAIL, 2 VOID (could not read the tree it is meant to scan -- NOT a
pass), 64 bad flag.
"""
import fnmatch
import os
import re
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SELF = os.path.join("scripts", "check-retired-key-instructions.py")
WINDOW = 2
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv"}
# (name, regex for the mention, retiring chart version)
RETIRED = [
    ("apiUrl", r"(?<![A-Za-z0-9_])apiUrl\b", "0.13.25"),
    ("serviceAccountName", r"(?<![A-Za-z0-9_])serviceAccountName\b", "0.13.25"),
    ("ironicApiUrl", r"(?<![A-Za-z0-9_])ironicApiUrl\b", "0.14.0"),
]
REMOVAL = re.compile(r"removed|\bgone\b|\bdrops?\b|dropped|replace[sd]?\b|no longer|until now|retired|no longer exists", re.I)
# key -> globs (relative, posix) not scanned for that key
KEY_SKIP = {"serviceAccountName": ["manifests/*.yaml"]}
KEY_SKIP_KEEP = {"serviceAccountName": ["manifests/kubernetescluster-*.yaml"]}
# (path, exact stripped line) of published-chart notes that cannot take a marker
# without moving the chart's bytes. Filled from a measured run, see below.
FROZEN = [
    ("charts/kubernetes-cluster/values.yaml",
     "# management cluster's apiserver (which the chart's mgmtCluster.apiUrl"),
    ("charts/kubernetes-cluster/templates/_helpers.tpl",
     "#  1. THE CHANNEL WAS DEAD. apiUrl was http://198.51.100.5:8443, served"),
]


class Void(Exception):
    pass


def ver_re(v):
    return re.compile(r"(?<![0-9])v?%s(?![0-9])" % re.escape(v).replace(r"\.", "[.-]"))


def skipped(path, key):
    if any(fnmatch.fnmatch(path, g) for g in KEY_SKIP.get(key, [])):
        return not any(fnmatch.fnmatch(path, g) for g in KEY_SKIP_KEEP.get(key, []))
    return False


def scan_text(path, text, retired=RETIRED, frozen=FROZEN):
    """-> (mentions, failures, frozen_used). Pure: no filesystem."""
    lines = text.splitlines()
    mentions, fails, used = 0, [], []
    for key, rx, ver in retired:
        mrx, vrx = re.compile(rx), ver_re(ver)
        if skipped(path, key):
            continue
        for i, line in enumerate(lines):
            if not mrx.search(line):
                continue
            mentions += 1
            win = "\n".join(lines[max(0, i - WINDOW):i + WINDOW + 1])
            if vrx.search(win) and REMOVAL.search(win):
                continue
            if (path, line.strip()) in frozen:
                used.append((path, line.strip()))
                continue
            fails.append("%s:%d: `%s` is mentioned with no removal marker (need %s and a removal word within %d lines): %s"
                         % (path, i + 1, key, ver, WINDOW, line.strip()[:110]))
    return mentions, fails, used


def walk(root):
    """-> (relative paths, pruned nested-checkout dirs).

    STILL WALKED, NOT LISTED: the scope must not silently narrow, which is why this does
    not ask `git ls-files` -- a file that fell out of the index would vanish from the scan
    with nothing to say so. But a directory holding its OWN `.git` is a DIFFERENT
    CHECKOUT, not content of this one: an agent worktree under .claude/worktrees/, a
    vendored clone, a submodule. Each carries a second copy of every file here, so
    scanning them reported 204 failures about files that are not this repo, on every
    local run, while CI (a clean checkout) stayed green. A screen that is red for a reason
    the reader cannot act on teaches them to ignore a red check.

    DERIVED, NOT A PATH GUESS: the test is "<dir>/.git exists", so a nested checkout is
    skipped wherever it lives and .claude/ itself is still scanned. Pruned directories are
    RETURNED and printed, because a scope that narrows in silence is the very thing the
    walk exists to prevent.
    """
    out, pruned = [], []
    for d, ds, fs in os.walk(root):
        keep = []
        for x in sorted(ds):
            if x in SKIP_DIRS:
                continue
            if os.path.exists(os.path.join(d, x, ".git")):
                pruned.append(os.path.relpath(os.path.join(d, x), root).replace(os.sep, "/"))
                continue
            keep.append(x)
        ds[:] = keep
        for f in sorted(fs):
            p = os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
            if p == SELF.replace(os.sep, "/"):
                continue
            out.append(p)
    return out, sorted(pruned)


def run(root):
    if not os.path.isfile(os.path.join(root, "Makefile")) or not os.path.isdir(os.path.join(root, "docs")):
        raise Void("%s has no Makefile and docs/: nothing to scan" % root)
    files, pruned = walk(root)
    scanned, mentions, fails, used = 0, 0, [], []
    per_file = {}
    for p in files:
        try:
            text = open(os.path.join(root, p), encoding="utf-8").read()
        except (UnicodeDecodeError, OSError):
            continue
        scanned += 1
        m, f, u = scan_text(p, text)
        mentions += m
        fails += f
        used += u
        if m:
            per_file[p] = m
    if scanned == 0 or mentions == 0:
        raise Void("scanned %d files and saw %d mentions: a tree that has documented these keys cannot have none" % (scanned, mentions))
    return scanned, mentions, per_file, fails, used, pruned


def selftest():
    n = ok = 0

    def case(name, cond, detail=""):
        nonlocal n, ok
        n += 1
        ok += bool(cond)
        print("%s %s%s" % ("ok  " if cond else "FAIL", name, (" -- " + detail) if detail and not cond else ""))

    def fails_for(text, path="docs/x.md", frozen=()):
        return scan_text(path, text, frozen=frozen)[1]

    # control: the keys are really retired in every chart schema
    for key, _, _ in RETIRED:
        schemas = [(d, os.path.join(REPO, "charts", d, "values.schema.json"))
                   for d in sorted(os.listdir(os.path.join(REPO, "charts")))]
        hit = [d for d, s in schemas
               if os.path.isfile(s) and re.search(r'"%s"\s*:' % key, open(s, encoding="utf-8").read())]
        # serviceAccountName is retired for managementCluster only; no chart schema declares it either
        case("schema control: %s is absent from every chart schema" % key, not hit, "declared in %s" % hit)

    good = ["`managementCluster.apiUrl` and `serviceAccountName` were **removed in 0.13.25**: x",
            "    # apiUrl / serviceAccountName REMOVED in chart 0.13.25: the CP no longer",
            "`apiUrl` was removed in 0.13.25 and is not in the schema.",
            "`ironicApiUrl` and `ironicApiVersion` were **removed from the input contract in 0.14.0**",
            "| `lab-ha` | `v0-14-0` | `ironicApiUrl` gone |"]
    for g in good:
        case("passes a death notice: %s" % g[:50], not fails_for(g))
    # the REAL pre-#218 text of USER-GUIDE.md (git show c2d697c^:docs/USER-GUIDE.md, lines 1030-1041)
    real = ("   The lab manifest's `spec.managementCluster.apiUrl` is\n"
            "   `http://198.51.100.5:8443`, which has no listener.\n\n"
            "   If your management cluster is reached some other way (a LB, NodePort,\n"
            "   etc.), change `spec.managementCluster.apiUrl` and pick the matching\n"
            "   `spec.network.managementApiReachability`.\n")
    f = fails_for(real, "docs/USER-GUIDE.md")
    case("REAL #218 text FAILS, both mentions", len(f) == 2 and all("`apiUrl` is mentioned with no removal marker" in x for x in f), str(f))
    case("  message carries path:line", f and f[0].startswith("docs/USER-GUIDE.md:1:"), str(f[:1]))
    # the same, read live from history: the whole pre-#218 file, not my transcription of it
    import subprocess
    g = subprocess.run(["git", "-C", REPO, "show", "c2d697c^:docs/USER-GUIDE.md"], capture_output=True, text=True)
    # Expressions, not an `if`: a clone without that commit (shallow) skips the arm and SAYS
    # so; the arm is not counted then, so the total moves and the skip is visible.
    gf = [x for x in fails_for(g.stdout, "docs/USER-GUIDE.md") if "`apiUrl`" in x] if g.returncode == 0 else None
    _ = (case("git show c2d697c^:docs/USER-GUIDE.md: the 3 live apiUrl instructions FAIL (line 584 is a death notice and passes)",
              len(gf) == 3, "%d: %s" % (len(gf), gf)) if gf is not None else
         print("note: c2d697c^ not in this clone (shallow?); the git-history arm did NOT run -- not counted as a pass"))
    real2 = "- CP cloud-init reaching `managementCluster.apiUrl` for the publish\n"
    case("REAL #218 text (line 1097) FAILS", len(fails_for(real2)) == 1)
    # mutants of a passing notice
    base = "`apiUrl` was removed in 0.13.25 and is not in the schema."
    m = fails_for(base.replace("0.13.25", "0.13.24"))
    case("mutant: wrong version FAILS with the version named", len(m) == 1 and "need 0.13.25" in m[0], str(m))
    m = fails_for(base.replace("removed", "kept"))
    case("mutant: removal word absent FAILS", len(m) == 1 and "no removal marker" in m[0], str(m))
    m = fails_for("see apiUrl\n\n\n\nremoved in 0.13.25")
    case("mutant: marker 4 lines away FAILS (window is %d)" % WINDOW, len(m) == 1, str(m))
    case("boundary: marker exactly %d lines away PASSES" % WINDOW, not fails_for("see apiUrl\n\nremoved in 0.13.25"))
    m = fails_for("set `ironicApiUrl` to your Ironic")
    case("mutant: ironicApiUrl live instruction FAILS naming 0.14.0", len(m) == 1 and "need 0.14.0" in m[0], str(m))
    case("ironicApiUrl is not matched by the apiUrl entry (case-sensitive)", fails_for("ironicApiUrl removed in 0.14.0") == [])
    case("mutant: 0.13.25 marker does NOT vouch for ironicApiUrl", len(fails_for("ironicApiUrl removed in 0.13.25")) == 1)
    case("serviceAccountNamespace is not a mention", scan_text("docs/x.md", "serviceAccountNamespace: openstack")[0] == 0)
    # bounded exemptions
    m = fails_for("    serviceAccountName: keystone-token-refresher", "manifests/keystone-token-refresher.yaml")
    case("KEY_SKIP: pod manifest serviceAccountName is skipped", m == [])
    m = fails_for("    serviceAccountName: keystone-token-refresher", "manifests/kubernetescluster-x.yaml")
    case("KEY_SKIP cannot widen: a KubernetesCluster manifest is scanned", len(m) == 1)
    m = fails_for("    serviceAccountName: x", "docs/x.md")
    case("KEY_SKIP cannot widen: docs are scanned", len(m) == 1)
    m = fails_for("    apiUrl: x", "manifests/keystone-token-refresher.yaml")
    case("KEY_SKIP is per-key: apiUrl in a pod manifest is scanned", len(m) == 1)
    fz = [("charts/c/values.yaml", "# the chart's mgmtCluster.apiUrl")]
    case("FROZEN: exact (path, line) is exempt", not fails_for("# the chart's mgmtCluster.apiUrl", "charts/c/values.yaml", fz))
    case("FROZEN cannot widen: reworded line FAILS", len(fails_for("# the chart's mgmtCluster.apiUrl was", "charts/c/values.yaml", fz)) == 1)
    case("FROZEN cannot widen: other file FAILS", len(fails_for("# the chart's mgmtCluster.apiUrl", "docs/x.md", fz)) == 1)
    case("FROZEN cannot widen: a second mention in the same file FAILS", len(fails_for("# the chart's mgmtCluster.apiUrl\nset apiUrl", "charts/c/values.yaml", fz)) == 1)
    # every FROZEN and SKIP entry is still live (an exemption outliving its line is dead weight)
    for p, line in FROZEN:
        try:
            alive = any(l.strip() == line for l in open(os.path.join(REPO, p), encoding="utf-8"))
        except OSError:
            alive = False
        case("FROZEN entry still present: %s" % p, alive)
    # the real tree: every scanned file read, planted impossible value proves it
    scanned, mentions, per_file, fl, used, _ = run(REPO)
    case("real tree: no failures", not fl, str(fl[:2]))
    case("real tree: FROZEN used == declared", sorted(used) == sorted(FROZEN), "%d used, %d declared" % (len(used), len(FROZEN)))
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "docs"))
        open(os.path.join(td, "Makefile"), "w").write("all:\n")
        for p in ("docs/a.md", "docs/b.md"):
            open(os.path.join(td, p), "w").write("x\n")
        open(os.path.join(td, "docs", "b.md"), "w").write("`apiUrl` planted-impossible-value\n")
        _, _, pf, fl2, _, _ = run(td)
        case("planted mention in docs/b.md is READ and FAILS", pf == {"docs/b.md": 1} and len(fl2) == 1 and fl2[0].startswith("docs/b.md:1:"), str(fl2))
        os.makedirs(os.path.join(td, "deep", "er"))
        open(os.path.join(td, "deep", "er", "c.txt"), "w").write("serviceAccountName\n")
        _, _, pf, fl2, _, _ = run(td)
        case("planted mention in a nested new dir is READ", "deep/er/c.txt" in pf)
        # THE PRUNE, both directions. The same bad line must FAIL in this repo and be
        # SKIPPED inside a nested checkout -- otherwise the prune is indistinguishable
        # from the screen having gone blind to that path.
        bad = "change `spec.managementCluster.apiUrl` and pick the matching\n"
        os.makedirs(os.path.join(td, "sub", "docs"))
        open(os.path.join(td, "sub", "docs", "guide.md"), "w").write(bad)
        _, _, pf, fl3, _, pruned3 = run(td)
        case("control: a bad line in an ORDINARY subdir FAILS",
             any(f.startswith("sub/docs/guide.md:") for f in fl3), str(fl3[:2]))
        case("control: nothing pruned yet", pruned3 == [], str(pruned3))
        # SKIP_DIRS, both directions: the same line under node_modules/ is never read, and
        # is not reported as a pruned checkout either (it has no .git).
        os.makedirs(os.path.join(td, "node_modules", "docs"))
        open(os.path.join(td, "node_modules", "docs", "guide.md"), "w").write(bad)
        _, _, _, flsk, _, prsk = run(td)
        case("SKIP_DIRS: a bad line under node_modules/ is not read",
             not any(f.startswith("node_modules/") for f in flsk) and any(f.startswith("sub/docs/guide.md:") for f in flsk), str(flsk[:3]))
        case("SKIP_DIRS: a skipped dir is not reported as a pruned checkout", prsk == [], str(prsk))
        open(os.path.join(td, "sub", ".git"), "w").write("gitdir: /elsewhere/.git/worktrees/x\n")
        _, _, pf, fl4, _, pruned4 = run(td)
        case("a .git FILE (worktree) prunes the dir: the same line no longer FAILS",
             not any(f.startswith("sub/docs/guide.md:") for f in fl4), str(fl4[:2]))
        case("the prune is REPORTED by name, not silent", pruned4 == ["sub"], str(pruned4))
        case("pruning one dir leaves the rest of the tree scanned", "docs/b.md" in pf)
        os.remove(os.path.join(td, "sub", ".git"))
        os.makedirs(os.path.join(td, "sub", ".git"))
        _, _, _, fl5, _, pruned5 = run(td)
        case("a .git DIRECTORY (clone/submodule) prunes it too",
             not any(f.startswith("sub/docs/guide.md:") for f in fl5) and pruned5 == ["sub"], str(pruned5))
    # main(): what the reader sees, for a pass, a finding with a pruned checkout, and a VOID
    import contextlib
    import io

    def drive(root):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(root)
        return rc, buf.getvalue()
    with tempfile.TemporaryDirectory() as td:
        os.makedirs(os.path.join(td, "docs"))
        open(os.path.join(td, "Makefile"), "w").write("all:\n")
        open(os.path.join(td, "docs", "a.md"), "w").write("`apiUrl` was removed in 0.13.25 and is not in the schema.\n")
        rc, out = drive(td)
        case("main(): a clean tree -> rc 0, the ok line, no pruned line",
             rc == 0 and "ok: every mention of a retired key carries its removal marker" in out and "pruned" not in out, repr(out))
        os.makedirs(os.path.join(td, "sub", ".git"))
        open(os.path.join(td, "docs", "b.md"), "w").write("set `apiUrl` to your endpoint\n")
        rc, out = drive(td)
        case("main(): a finding -> rc 1, the FAIL line and the remedy",
             rc == 1 and "FAIL: docs/b.md:1:" in out and "A retired key may only be mentioned beside its removal marker" in out, repr(out))
        case("main(): a pruned checkout is printed by name", "pruned 1 nested checkout(s)" in out and ": sub" in out, repr(out))
    with tempfile.TemporaryDirectory() as td:
        rc, out = drive(td)
        case("main(): VOID -> rc 2, never a pass", rc == 2 and "VOID:" in out and "this is NOT a pass" in out, repr(out))
    # VOID is distinct from PASS and FAIL
    with tempfile.TemporaryDirectory() as td:
        try:
            run(td)
            case("VOID: empty tree raises Void", False)
        except Void as e:
            case("VOID: empty tree raises Void", "nothing to scan" in str(e))
        os.makedirs(os.path.join(td, "docs"))
        open(os.path.join(td, "Makefile"), "w").write("all:\n")
        try:
            run(td)
            case("VOID: tree with files but zero mentions raises Void", False)
        except Void as e:
            case("VOID: tree with files but zero mentions raises Void", "zero" in str(e) or "mentions" in str(e))
    print("SELF-TEST: %d/%d assertions passed" % (ok, n))
    return ok == n


def main(root=REPO):
    try:
        scanned, mentions, per_file, fails, used, pruned = run(root)
    except Void as e:
        print("VOID: %s (this is NOT a pass)" % e)
        return 2
    skipped_files = [p for p in walk(root)[0] if p.startswith("manifests/") and p.endswith(".yaml")
                     and skipped(p, "serviceAccountName")]
    print("scanned %d files, %d mentions of %d retired keys, window +/-%d lines"
          % (scanned, mentions, len(RETIRED), WINDOW))
    print("exemptions: SKIP_SCRIPT=1 (%s); KEY_SKIP serviceAccountName in %d pod manifests; FROZEN used %d of %d declared"
          % (SELF, len(skipped_files), len(used), len(FROZEN)))
    if pruned:
        print("pruned %d nested checkout(s), each with its own .git and so not content of"
              " this repo: %s%s"
              % (len(pruned), ", ".join(pruned[:3]), " ..." if len(pruned) > 3 else ""))
    for f in fails:
        print("FAIL: " + f)
    if fails:
        print("A retired key may only be mentioned beside its removal marker. Say it is removed (and in which version), or delete the mention.")
        return 1
    print("ok: every mention of a retired key carries its removal marker")
    return 0


if __name__ == "__main__":
    # MODE FLAGS: both spellings accepted, anything else REFUSED (exit 64).
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.exit(64)
    _WANT_SELFTEST = bool(_ALLOWED & set(sys.argv[1:]))
    if _WANT_SELFTEST:
        sys.exit(0 if selftest() else 1)
    sys.exit(main())
