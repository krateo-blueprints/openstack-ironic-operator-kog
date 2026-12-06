#!/usr/bin/env python3
"""Nightly sweep: find screen rules that NO self-test arm covers.

THE DEFECT THIS FINDS. A screen's self-test can be green while a rule inside the
screen has no arm at all. Tightening the arms that exist cannot help: a rule with
zero arms has nothing to tighten. The method (commit d26c02a, #230) is mutation:

  1. for every `if`/`elif` in a screen, rewrite the condition to
     `False and (<original>)`;
  2. assert the mutation LANDED before running anything;
  3. run that screen's `--self-test`;
  4. a SURVIVOR -- the self-test still passes -- is a rule no arm covers.

WHY NIGHTLY AND NOT A PR GATE. ~27 mutants per screen, ~800 across the screens, each
costing a self-test run. The owner chose a schedule explicitly.

EXIT CODES (this repo's convention):
  0  clean: every rule covered, every exemption still justified
  1  FINDINGS: a survivor not exempted, or an exemption that is stale/malformed
  2  VOID: it could not measure. THIS IS NOT A PASS.
  3  missing dependency (PyYAML, git, helm), or an unreadable exemptions file

VOID BEFORE PASS. The VOID conditions are all computed BEFORE the verdict is chosen:
a mutation that did not land, a baseline self-test that does not pass on the
unmutated copy, a screen where mutants landed but NONE was killed (the instrument
cannot be shown to detect anything -- a positive control per screen), and a run
where nothing landed anywhere. A run that mutated nothing can never print CLEAN.
When both findings and VOIDs exist the exit is 1 and both are printed.

THE EXEMPTION REGISTRY (exemptions-uncovered-rules.yaml). An exemption whose rule is
now COVERED, or that no longer matches any rule, is a FINDING. That is the point of
the file: an exemption that outlives its reason is how a registry starts suppressing
a real defect.

THE RATCHET (baseline-uncovered-rules.yaml). 322 survivors across 30 screens is a backlog,
not a regression, and a nightly that is red until the backlog reaches zero is one nobody
opens. So by default the run fails on survivors ABOVE a per-screen baseline, not on all of
them. Per screen, never a single total: a total lets a new survivor in one screen hide
behind a fix in another. The baseline can only SHRINK, enforced three ways:
  * above baseline, any screen -> RATCHET-EXCEEDED, naming screen, baseline and actual;
  * below baseline -> RATCHET-SLACK, also a FAILURE (exit 1), and the run prints the whole
    lowered file as a BASELINE-PROPOSAL. It is not auto-lowered (CI has read-only
    contents and could not persist it) and it is not a pass: unrecorded slack is room
    for a later regression to refill unseen, so a fix must be written down;
  * a commit that RAISES a number fails its own check: `--check-baseline-history` walks
    every committed version of the file and rejects any per-screen rise (a screen first
    appearing after the first version must be 0). `--self-test` (in `make check`) runs it
    on this repo. A shallow clone sees fewer versions and says so.
THE BASELINE IS ENVIRONMENT-DEPENDENT AND IS BOUND TO ONE. Survivor counts differ between
machines (mutant W23 survived in GitHub CI and was killed on macOS: filesystem enumeration
order, see 9c6a322). The file records the `environment` that measured it; the driver
computes its own (`github-actions` when GITHUB_ACTIONS=true, else `local`) and on a
mismatch refuses to compare: VOID (exit 2), not a pass, not a fail. So the file is
produced by CI (the BASELINE-PROPOSAL in the nightly log, with `commit` and `run` noted)
and judged by CI. Run locally, use `--no-baseline` to get every survivor as a finding.
VOID OUTRANKS THE RATCHET: a screen that could not be measured is reported VOID, never as
AT-BASELINE.

OPERATES ON COPIES. Each worker gets its own copy of the tracked tree (plus
untracked-not-ignored files); the working tree is never written. Copies are removed
in a `finally`.

SCOPE BOUNDS, stated so nobody over-reads a clean run:
  * only `if`/`elif` statements are mutated -- not ternaries, comprehension filters,
    `while`, or a clause inside a compound condition (`a and b` is mutated whole);
  * `if`s inside the module-level `if __name__ == "__main__":` block are skipped:
    mutating the dispatch makes the self-test not run at all, a false survivor;
  * a killed mutant may have been killed by a crash rather than an arm's assertion;
    the screen's own self-test is the only judge available;
  * this driver is `sweep-*`, not `check-*`, so the `scripts/check-*.py` glob does
    not reach it. That exemption is BOUNDED and deliberate: it is covered by its own
    `--self-test` (wired into `make check`) and can be swept explicitly with
    `--pattern scripts/sweep-uncovered-rules.py`.
"""
import argparse
import ast
import glob
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from concurrent.futures import ThreadPoolExecutor

DEFAULT_PATTERN = "scripts/check-*.py"
DEFAULT_EXEMPTIONS = "exemptions-uncovered-rules.yaml"
DEFAULT_BASELINE = "baseline-uncovered-rules.yaml"
BASELINE_KEYS = {"environment", "commit", "run", "survivors"}
ENTRY_KEYS = {"screen", "condition", "function", "reason"}


class Void(Exception):
    """A measurement that could not be made. Never a pass."""


class Rule:
    def __init__(self, screen, line, off, end_off, seg, func):
        self.screen = screen          # basename, e.g. check-foo.py
        self.line = line
        self.off = off                # byte offsets of the condition in the source
        self.end_off = end_off
        self.seg = seg                # condition bytes, exactly as written
        self.func = func              # enclosing function name or "<module>"

    @property
    def cond(self):
        return " ".join(self.seg.decode("utf-8", "replace").split())


def _is_main_guard(node):
    t = node.test
    return (isinstance(t, ast.Compare) and isinstance(t.left, ast.Name)
            and t.left.id == "__name__")


def find_rules(src, screen):
    """Every if/elif condition outside the __main__ guard, as byte-offset Rules."""
    with warnings.catch_warnings():
        # the swept screens' own invalid escapes are theirs to report, not this driver's
        warnings.simplefilter("ignore")
        tree = ast.parse(src)
    starts, pos = [], 0
    for ln in src.splitlines(keepends=True):
        starts.append(pos)
        pos += len(ln)
    rules = []

    def visit(node, func):
        for ch in ast.iter_child_nodes(node):
            f = ch.name if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
            if isinstance(ch, ast.If):
                if node is tree and _is_main_guard(ch):
                    continue
                t = ch.test
                off = starts[t.lineno - 1] + t.col_offset
                end = starts[t.end_lineno - 1] + t.end_col_offset
                rules.append(Rule(screen, t.lineno, off, end, src[off:end], func))
            visit(ch, f)

    visit(tree, "<module>")
    return rules


def apply_mutation(src, rule):
    """-> mutated bytes. Raises Void unless the mutation provably landed exactly once."""
    seg = src[rule.off:rule.end_off]
    if seg != rule.seg or not seg:
        raise Void("condition not found at its recorded position")
    new = src[:rule.off] + b"False and (" + seg + b")" + src[rule.end_off:]
    marker = b"False and (" + seg + b")"
    # The required "exactly 1" assertion. KNOWN UNREACHABLE: the slice check above fixes the
    # position, so the count can only differ if the marker overlaps itself. Sweeping this file
    # reports this line as its one survivor; it is kept as defence in depth, not covered.
    if new.count(marker) - src.count(marker) != 1:
        raise Void("mutation count is not exactly 1")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            compile(new, rule.screen, "exec")
    except SyntaxError as e:
        raise Void("mutant does not compile: %s" % e)
    return new


def tree_files(root):
    if os.path.isdir(os.path.join(root, ".git")):
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
            cwd=root, capture_output=True, check=True).stdout
        return [p for p in out.decode().split("\0")
                if p and os.path.isfile(os.path.join(root, p))]
    rel = []
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in (".git", "__pycache__")]
        rel += [os.path.relpath(os.path.join(d, f), root) for f in files]
    return rel


def make_copy(root, files, dest):
    for p in files:
        s, d = os.path.join(root, p), os.path.join(dest, p)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.copy2(s, d)
    if os.path.isdir(os.path.join(root, ".git")):
        # read-only use by screens that compare against tags/history
        os.symlink(os.path.join(root, ".git"), os.path.join(dest, ".git"))


def run_selftest(copy, relscreen, timeout):
    t0 = time.time()
    try:
        r = subprocess.run([sys.executable, "-I", relscreen, "--self-test"], cwd=copy,
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr), time.time() - t0
    except subprocess.TimeoutExpired:
        return None, "timeout after %ss" % timeout, time.time() - t0


def load_exemptions(path):
    """-> (entries, problems). Raises OSError / ImportError for the exit-3 cases."""
    import yaml
    with open(path) as fh:
        doc = yaml.safe_load(fh)
    if doc is None:
        return [], []
    problems = []
    if not isinstance(doc, dict) or set(doc) - {"exemptions"}:
        return [], ["registry must be a mapping with only the key `exemptions`"]
    items = doc.get("exemptions") or []
    if not isinstance(items, list):
        return [], ["`exemptions` must be a list"]
    entries, seen = [], set()
    for i, e in enumerate(items):
        tag = "entry %d" % (i + 1)
        if not isinstance(e, dict):
            problems.append("%s: not a mapping" % tag)
            continue
        bad = sorted(set(e) - ENTRY_KEYS)
        if bad:
            problems.append("%s: unknown key(s) %s" % (tag, ", ".join(bad)))
        scr, cond = e.get("screen"), e.get("condition")
        reason = e.get("reason")
        if not isinstance(scr, str) or not scr or not isinstance(cond, str) or not cond.strip():
            problems.append("%s: `screen` and `condition` are required strings" % tag)
            continue
        if not isinstance(reason, str) or not reason.strip():
            problems.append("%s (%s: %s): no `reason` -- an exemption must say why the rule "
                            "is unreachable" % (tag, scr, " ".join(cond.split())))
            continue
        key = (scr, " ".join(cond.split()), e.get("function"))
        if key in seen:
            problems.append("%s: duplicate of an earlier entry" % tag)
            continue
        seen.add(key)
        entries.append({"screen": scr, "condition": " ".join(cond.split()),
                        "function": e.get("function"), "reason": " ".join(reason.split())})
    return entries, problems


def current_environment():
    """The environment this run measures in. Counts are only comparable within one."""
    return "github-actions" if os.environ.get("GITHUB_ACTIONS") == "true" else "local"


def parse_baseline(text):
    """-> dict. Raises ValueError, with the reason, on anything malformed."""
    import yaml
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValueError("not parseable: %s" % e)
    if not isinstance(doc, dict) or set(doc) != BASELINE_KEYS:
        raise ValueError("must be a mapping with exactly the keys %s"
                         % ", ".join(sorted(BASELINE_KEYS)))
    env, commit, surv = doc["environment"], doc["commit"], doc["survivors"]
    if not isinstance(env, str) or not env.strip():
        raise ValueError("`environment` must be a non-empty string")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        raise ValueError("`commit` must be a 7-40 character lowercase hex string")
    if not isinstance(surv, dict) or not surv:
        raise ValueError("`survivors` must be a non-empty mapping of screen -> count")
    for k, v in surv.items():
        if not isinstance(k, str) or isinstance(v, bool) or not isinstance(v, int) or v < 0:
            raise ValueError("`survivors` entry %r: %r is not a non-negative integer" % (k, v))
    return doc


def load_baseline(path):
    with open(path) as fh:
        return parse_baseline(fh.read())


def judge_baseline(bl, env, counts, unmeasured, filtered, existing):
    """-> (findings, voids, notes). Pure: the ratchet's whole decision.

    counts: screen basename -> unexempted survivors; unmeasured: basenames that could not
    be measured; filtered: True when --only narrowed the run; existing: baseline basenames
    whose screen file exists on disk.
    """
    findings, voids, notes = [], [], []
    if bl["environment"] != env:
        voids.append("VOID baseline: it was measured in environment %r but this run is %r. "
                     "Survivor counts are environment-dependent, so they are NOT compared -- "
                     "this is neither a pass nor a failure. Run it where the baseline was "
                     "measured, or use --no-baseline." % (bl["environment"], env))
        return findings, voids, notes
    for name in sorted(counts):
        base, n = bl["survivors"].get(name, 0), counts[name]
        if name in unmeasured:
            voids.append("VOID %s: unmeasured, not compared to its baseline of %d" % (name, base))
        elif n > base:
            findings.append("RATCHET-EXCEEDED %s: baseline %d, actual %d (+%d new survivor(s)%s)"
                            % (name, base, n, n - base,
                               "" if name in bl["survivors"] else "; not in the baseline file"))
        elif n < base:
            findings.append("RATCHET-SLACK %s: baseline %d, actual %d -- the baseline is NOT "
                            "auto-lowered and slack is not a pass: record the lower number"
                            % (name, base, n))
        else:
            notes.append("AT-BASELINE %s: %d" % (name, n))
    if not filtered:
        for name in sorted(set(bl["survivors"]) - set(counts)):
            why = ("the screen was not swept by this pattern" if name in existing
                   else "the screen no longer exists")
            findings.append("RATCHET-STALE-ENTRY %s: in the baseline (%d) but %s -- delete the "
                            "entry" % (name, bl["survivors"][name], why))
    return findings, voids, notes


def render_baseline(env, commit, run, counts):
    return ("environment: %s\ncommit: %s\nrun: %s\nsurvivors:\n%s"
            % (env, commit, run, "".join("  %s: %d\n" % (k, counts[k]) for k in sorted(counts))))


def find_raises(versions):
    """versions: [(label, {screen: n})] oldest first -> problems. A number may only fall."""
    problems, lowest = [], {}
    for i, (label, surv) in enumerate(versions):
        for name in sorted(surv):
            n = surv[name]
            if name in lowest:
                if n > lowest[name][0]:
                    problems.append("BASELINE-RAISED %s: lowest earlier value %d (%s), now %d (%s)"
                                    % (name, lowest[name][0], lowest[name][1], n, label))
            elif i > 0 and n > 0:
                problems.append("BASELINE-RAISED %s: new entry with %d survivor(s) in %s, after "
                                "the first version -- a new screen starts at 0"
                                % (name, n, label))
            if name not in lowest or n < lowest[name][0]:
                lowest[name] = (n, label)
    return problems


def baseline_versions(root, rel):
    """-> (versions, shallow, skipped). Every committed version of `rel`, then the working copy."""
    def git(*a):
        return subprocess.run(["git", "-C", root] + list(a), capture_output=True, text=True)
    shas = git("log", "--reverse", "--format=%H", "--", rel).stdout.split()
    versions, skipped = [], []
    for sha in shas:
        try:
            versions.append((sha[:7], parse_baseline(git("show", "%s:%s" % (sha, rel)).stdout)
                             ["survivors"]))
        except ValueError as e:
            skipped.append("%s: %s" % (sha[:7], e))
    path = os.path.join(root, rel)
    if os.path.exists(path):
        cur = load_baseline(path)["survivors"]
        if not versions or versions[-1][1] != cur:
            versions.append(("working tree", cur))
    shallow = git("rev-parse", "--is-shallow-repository").stdout.strip() == "true"
    return versions, shallow, skipped


def check_baseline_history(root, rel, out):
    """Print the verdict on the file's history; -> exit code. A rise is a failure."""
    if not shutil.which("git") or not os.path.exists(os.path.join(root, ".git")):
        out("MISSING DEPENDENCY: git history for %s" % rel)
        return 3
    try:
        versions, shallow, skipped = baseline_versions(root, rel)
    except (OSError, ValueError) as e:
        out("MISSING DEPENDENCY: baseline unreadable: %s" % e)
        return 3
    for sk in skipped:
        out("SKIPPED-VERSION %s" % sk)
    problems = find_raises(versions)
    for pr in problems:
        out(pr)
    out("BASELINE-HISTORY: %d version(s) of %s checked%s, %d raise(s)"
        % (len(versions), rel, " (SHALLOW clone: older versions are not visible)" if shallow
           else "", len(problems)))
    return 1 if problems else 0


def sweep(root, patterns, exemptions_path, jobs, only, tfactor, out, mutate=None,
          baseline=None, environment=None):
    """Run the sweep; print the report to `out`; return the exit code."""
    root = os.path.abspath(root)
    mutate = mutate or apply_mutation
    try:
        import yaml  # noqa: F401
    except ImportError:
        out("MISSING DEPENDENCY: PyYAML")
        return 3
    if os.path.isdir(os.path.join(root, ".git")) and not shutil.which("git"):
        out("MISSING DEPENDENCY: git")
        return 3
    if os.path.isdir(os.path.join(root, "charts")) and not shutil.which("helm"):
        out("MISSING DEPENDENCY: helm (the chart screens' self-tests cannot run without it)")
        return 3
    try:
        entries, reg_problems = load_exemptions(os.path.join(root, exemptions_path))
    except OSError as e:
        out("MISSING DEPENDENCY: exemptions registry unreadable: %s" % e)
        return 3
    except Exception as e:  # yaml.YAMLError and friends
        out("MISSING DEPENDENCY: exemptions registry unparseable: %s" % e)
        return 3
    bl = None
    if baseline is not None:
        try:
            bl = load_baseline(os.path.join(root, baseline))
        except OSError as e:
            out("MISSING DEPENDENCY: baseline unreadable: %s" % e)
            return 3
        except ValueError as e:
            out("MISSING DEPENDENCY: baseline malformed: %s" % e)
            return 3

    screens = sorted({os.path.relpath(p, root) for pat in patterns
                      for p in glob.glob(os.path.join(root, pat))})
    if only:
        screens = [s for s in screens if only in os.path.basename(s)]

    findings, voids, exempt_lines, report = [], [], [], []
    unmeasured = set()   # basenames the ratchet must not call "unchanged"
    for p in reg_problems:
        findings.append("MALFORMED-EXEMPTION %s" % p)

    files = tree_files(root)
    tmp = tempfile.mkdtemp(prefix="sweep-uncovered-")
    try:
        pool = queue.Queue()
        for n in range(jobs):
            d = os.path.join(tmp, "w%d" % n)
            os.makedirs(d)
            make_copy(root, files, d)
            pool.put(d)

        def with_copy(fn):
            d = pool.get()
            try:
                return fn(d)
            finally:
                pool.put(d)

        orig = {}
        for s in screens:
            with open(os.path.join(root, s), "rb") as fh:
                orig[s] = fh.read()
        rules, base = {}, {}
        for s in screens:
            try:
                rules[s] = find_rules(orig[s], os.path.basename(s))
            except SyntaxError as e:
                rules[s] = []
                voids.append("VOID %s: does not parse (%s)" % (s, e))
                unmeasured.add(os.path.basename(s))

        def unmutated_run(s):
            return with_copy(lambda d: run_selftest(d, s, 900))

        with ThreadPoolExecutor(max_workers=jobs) as ex:
            for s, res in zip(screens, ex.map(unmutated_run, screens)):
                base[s] = res

        tasks = []
        for s in screens:
            rc, text, _ = base[s]
            if rc != 0:
                tail = " ".join(text.split())[-160:]
                voids.append("VOID %s: baseline --self-test does not pass on the UNMUTATED "
                             "copy (rc=%s: %s)" % (s, rc, tail))
                unmeasured.add(os.path.basename(s))
                continue
            for r in rules[s]:
                tasks.append((s, r))

        def mutant(task):
            s, r = task
            try:
                new = mutate(orig[s], r)
            except Void as e:
                return "void", str(e)

            def go(d):
                path = os.path.join(d, s)
                try:
                    with open(path, "wb") as fh:
                        fh.write(new)
                    return run_selftest(d, s, max(30, base[s][2] * tfactor))
                finally:
                    with open(path, "wb") as fh:
                        fh.write(orig[s])
            rc, text, _ = with_copy(go)
            if rc == 0:
                return "survived", ""
            return "killed", ("timeout" if rc is None else "rc=%s" % rc)

        with ThreadPoolExecutor(max_workers=jobs) as ex:
            results = list(ex.map(mutant, tasks))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    status = {}   # (screen, offset) -> status
    per = {s: {"attempted": 0, "landed": 0, "killed": 0, "survived": 0, "void": 0}
           for s in screens}
    survivors = []
    for (s, r), (st, why) in zip(tasks, results):
        c = per[s]
        c["attempted"] += 1
        status[(s, r.off)] = st
        if st == "void":
            c["void"] += 1
            unmeasured.add(os.path.basename(s))
            voids.append("VOID %s:%d: mutation did not land (%s): %s" % (s, r.line, why, r.cond))
            continue
        c["landed"] += 1
        c[st] += 1
        if st == "survived":
            survivors.append((s, r))
    for s in screens:
        c = per[s]
        if c["landed"] and not c["killed"]:
            unmeasured.add(os.path.basename(s))
            voids.append("VOID %s: %d mutants landed and NONE was killed -- the self-test "
                         "cannot be shown to detect anything" % (s, c["landed"]))
        report.append("%s: attempted %d, landed %d, killed %d, survivors %d, void %d"
                      % (s, c["attempted"], c["landed"], c["killed"], c["survived"], c["void"]))

    # ---- exemptions: judged against what the sweep actually measured
    exempted = set()
    for e in entries:
        full = [s for s in screens if os.path.basename(s) == e["screen"]]
        if not full:
            if only:
                continue   # a filtered run cannot judge entries for screens it skipped
            why = ("the screen no longer exists" if not os.path.exists(
                os.path.join(root, "scripts", e["screen"]))
                else "the screen was not swept by this pattern")
            findings.append("STALE-EXEMPTION %s: %s -- %s (reason was: %s)"
                            % (e["screen"], e["condition"], why, e["reason"]))
            continue
        s = full[0]
        matched = [r for r in rules[s] if r.cond == e["condition"]
                   and (e["function"] is None or r.func == e["function"])]
        if not matched:
            findings.append("STALE-EXEMPTION %s: %s -- matches no rule in the screen any more "
                            "(reason was: %s)" % (e["screen"], e["condition"], e["reason"]))
            continue
        sts = [status.get((s, r.off)) for r in matched]
        if any(x is None or x == "void" for x in sts):
            voids.append("VOID exemption %s: %s -- cannot be judged, its rule was not measured"
                         % (e["screen"], e["condition"]))
        elif any(x == "killed" for x in sts):
            findings.append("STALE-EXEMPTION %s: %s -- the rule is now COVERED by an arm; delete "
                            "the exemption (reason was: %s)" % (e["screen"], e["condition"],
                                                               e["reason"]))
        else:
            for r in matched:
                exempted.add((s, r.off))
                exempt_lines.append("EXEMPT %s:%d: %s -- %s" % (s, r.line, r.cond, e["reason"]))

    counts = {os.path.basename(s): 0 for s in screens}
    for s, r in survivors:
        if (s, r.off) not in exempted:
            counts[os.path.basename(s)] += 1
            line = "SURVIVOR %s:%d: %s" % (s, r.line, r.cond)
            if bl is None:
                findings.append(line)
            else:
                exempt_lines.append(line)   # listed, but only the ratchet decides

    ratchet, notes = [], []
    env = environment or current_environment()
    if bl is not None:
        existing = {n for n in bl["survivors"]
                    if os.path.exists(os.path.join(root, "scripts", n))}
        ratchet, rvoids, notes = judge_baseline(bl, env, counts, unmeasured, bool(only), existing)
        voids += rvoids

    landed = sum(c["landed"] for c in per.values())
    if landed == 0:
        voids.append("VOID the whole run: no mutation landed anywhere (%d screen(s) matched)"
                     % len(screens))

    # VOIDs are all computed above, BEFORE the verdict is chosen.
    for line in report:
        out(line)
    if bl is not None:
        out("BASELINE: environment %s, measured at %s, run %s; this run is environment %s at %s"
            % (bl["environment"], bl["commit"], bl["run"], env, _head(root)))
    for line in exempt_lines + notes + sorted(set(findings)) + ratchet + voids:
        out(line)
    if ratchet and all(x.startswith("RATCHET-SLACK") for x in ratchet) \
            and not voids and not only:
        out("BASELINE-PROPOSAL (every number is <= the current one; commit this over %s, "
            "from this environment's run):" % baseline)
        for line in render_baseline(env, _head(root, True),
                                    os.environ.get("GITHUB_RUN_ID", "local"),
                                    counts).splitlines():
            out("  | " + line)
    out("TOTAL: %d screens, %d landed, %d survivors (%d exempt), %d stale/malformed, %d void%s"
        % (len(screens), landed, len(survivors), len(exempted),
           sum(1 for f in findings if not f.startswith("SURVIVOR")), len(voids),
           "" if bl is None else ", %d ratchet" % len(ratchet)))
    if findings or ratchet:
        out("VERDICT: FINDINGS (exit 1)" + (" -- and VOID items above mean the sweep is also "
                                            "incomplete" if voids else ""))
        return 1
    if voids:
        out("VERDICT: VOID (exit 2) -- could not measure; this is NOT a pass")
        return 2
    out("VERDICT: CLEAN (exit 0)")
    return 0


def _head(root, full=False):
    r = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True, text=True)
    sha = r.stdout.strip()
    return (sha if full else sha[:7]) if r.returncode == 0 and sha else "unknown"


# ------------------------------------------------------------------ self-test
SYNTH_COVERED = '''\
import sys


def classify(n):
    if n < 0:
        return "neg"
    if n > 100:
        return "big"
    return "ok"


def pick(a, b):
    if (a and
            b):
        return 1
    elif a:
        return 2
    return 3


def self_test():
    assert classify(-1) == "neg"
    assert classify(1000) == "big"
    assert classify(5) == "ok"
    assert pick(1, 1) == 1
    assert pick(1, 0) == 2
    assert pick(0, 0) == 3
    print("self-test: 6 cases")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
'''
# Same screen, but NO arm drives the `n > 100` rule.
SYNTH_UNCOVERED = SYNTH_COVERED.replace('    assert classify(1000) == "big"\n', "")
# A screen whose self-test needs the VCS dir visible from its cwd (as version-moved does).
SYNTH_NEEDS_GIT = '''\
import os
import sys


def f(x):
    if x:
        return 1
    return 0


def self_test():
    assert os.path.isdir(".git")
    assert f(1) == 1
    assert f(0) == 0
    print("self-test: 3 cases")


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
'''
SYNTH_NORULES = '''\
import sys
print("self-test: 1 cases")
'''
SYNTH_BROKEN_BASELINE = SYNTH_COVERED.replace('    assert classify(5) == "ok"',
                                              '    assert classify(5) == "WRONG"')
# A self-test that asserts nothing: every mutant survives and none is killed.
SYNTH_DEAD = '''\
import sys


def classify(n):
    if n < 0:
        return "neg"
    return "ok"


if __name__ == "__main__":
    print("self-test: 0 cases")
'''


class Checker:
    def __init__(self, quiet=False):
        self.n, self.failures, self.quiet = 0, [], quiet

    def check(self, name, cond, detail=""):
        self.n += 1
        if not cond:
            self.failures.append("%s %s" % (name, detail))
            if not self.quiet:
                print("  FAIL: %s %s" % (name, detail))
        elif not self.quiet:
            print("  ok:   %s" % name)


def self_test():
    ck = Checker()
    check = ck.check
    me = os.path.abspath(__file__)

    def run(screens, exemptions=None, raw_exemptions=None, registry=True, args=(),
            mkdirs=(), env=None, baseline=None):
        d = tempfile.mkdtemp(prefix="sweep-selftest-")
        try:
            os.makedirs(os.path.join(d, "scripts"))
            for nm, body in screens.items():
                with open(os.path.join(d, "scripts", nm), "w") as fh:
                    fh.write(body)
            if raw_exemptions is not None:
                text = raw_exemptions
            elif exemptions:
                text = "exemptions:\n" + "".join(
                    "  - screen: %s\n    condition: \"%s\"\n    reason: \"%s\"\n" % x
                    for x in exemptions)
            else:
                text = "exemptions: []\n"
            if registry:
                with open(os.path.join(d, "reg.yaml"), "w") as fh:
                    fh.write(text)
            for m in mkdirs:
                os.makedirs(os.path.join(d, m))
            if baseline is None:
                bargs = ["--no-baseline"]
            else:
                bargs = ["--baseline", "bl.yaml"]
                if baseline is not False:   # False: the file is deliberately absent
                    with open(os.path.join(d, "bl.yaml"), "w") as fh:
                        fh.write(baseline)
            r = subprocess.run([sys.executable, "-I", me, "--root", d,
                                "--exemptions", "reg.yaml", "--jobs", "1"] + bargs + list(args),
                               capture_output=True, text=True, env=env)
            tree = {}
            for nm in screens:
                with open(os.path.join(d, "scripts", nm)) as fh:
                    tree[nm] = fh.read()
            return r.returncode, r.stdout.splitlines(), tree
        finally:
            shutil.rmtree(d, ignore_errors=True)

    uncovered_line = SYNTH_UNCOVERED.splitlines().index("    if n > 100:") + 1
    survivor = "SURVIVOR scripts/check-synth.py:%d: n > 100" % uncovered_line
    S = "scripts/check-synth.py"

    # finding arm: exactly the planted rule, nothing else
    rc, ls, tree = run({"check-synth.py": SYNTH_UNCOVERED})
    surv = [x for x in ls if x.startswith("SURVIVOR")]
    check("finding-arm: exactly the planted survivor, by file:line and condition",
          surv == [survivor], repr(surv))
    check("finding-arm: exit 1", rc == 1, "rc=%s" % rc)
    check("finding-arm: 4 landed, 3 killed, 1 survived",
          S + ": attempted 4, landed 4, killed 3, survivors 1, void 0" in ls, repr(ls))
    check("untouched-arm: the swept tree is byte-identical afterwards",
          tree["check-synth.py"] == SYNTH_UNCOVERED)

    # covered arm: zero survivors, and mutants really ran (not vacuous)
    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED})
    check("covered-arm: zero survivors", not [x for x in ls if x.startswith("SURVIVOR")], repr(ls))
    check("covered-arm: 4 landed 4 killed (multi-line and elif conditions included)",
          S + ": attempted 4, landed 4, killed 4, survivors 0, void 0" in ls, repr(ls))
    check("covered-arm: exit 0 and verdict CLEAN", rc == 0 and "VERDICT: CLEAN (exit 0)" in ls,
          "rc=%s" % rc)

    # nothing mutated -> VOID, never CLEAN
    rc, ls, _ = run({"check-synth.py": SYNTH_NORULES})
    check("void-arm (no rules anywhere): exit 2, never CLEAN",
          rc == 2 and "VERDICT: CLEAN (exit 0)" not in ls
          and "VOID the whole run: no mutation landed anywhere (1 screen(s) matched)" in ls,
          "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({})
    check("void-arm (no screens match): exit 2",
          rc == 2 and "VOID the whole run: no mutation landed anywhere (0 screen(s) matched)" in ls,
          "rc=%s %r" % (rc, ls))

    # baseline fails on the unmutated copy -> VOID that names why
    rc, ls, _ = run({"check-synth.py": SYNTH_BROKEN_BASELINE})
    check("void-arm (baseline fails): exit 2 and names the baseline",
          rc == 2 and any(x.startswith("VOID " + S + ": baseline --self-test does not pass on "
                                       "the UNMUTATED copy") for x in ls), "rc=%s %r" % (rc, ls))

    # dead instrument -> VOID, with the survivors still reported (exit never 0)
    rc, ls, _ = run({"check-synth.py": SYNTH_DEAD})
    check("void-arm (dead instrument): says NONE was killed",
          any(x.startswith("VOID " + S + ": 1 mutants landed and NONE was killed") for x in ls),
          repr(ls))
    check("void-arm (dead instrument): exit is not 0", rc != 0, "rc=%s" % rc)

    # mutation landing is asserted -- three ways to not land, each by reason
    src = SYNTH_COVERED.encode()
    rule = find_rules(src, "check-synth.py")[0]
    want = "condition not found at its recorded position"
    for label, bad in (
            ("stale position", Rule("x", rule.line, rule.off + 1, rule.end_off + 1,
                                    rule.seg, "f")),
            ("empty condition", Rule("x", rule.line, rule.off, rule.off, b"", "f")),
            ("seg mismatch", Rule("x", rule.line, rule.off, rule.end_off, b"n < 1", "f"))):
        try:
            apply_mutation(src, bad)
            check("landing-arm (%s): raises Void" % label, False, "no exception")
        except Void as e:
            check("landing-arm (%s): raises Void, right reason" % label, str(e) == want, str(e))
    dup = b"x = 1\nif a:\n    pass\nif a:\n    pass\n"
    dr = find_rules(dup, "d.py")
    check("landing-arm: a condition written twice mutates the intended one only",
          [apply_mutation(dup, r).count(b"False and (a)") for r in dr] == [1, 1]
          and apply_mutation(dup, dr[0]) != apply_mutation(dup, dr[1]))
    check("landing-arm: a good mutation lands exactly once",
          apply_mutation(src, rule).count(b"False and (n < 0)") == 1)
    check("landing-arm: the main-guard `if` is NOT a rule",
          all(r.cond != '"--self-test" in sys.argv' for r in find_rules(src, "x")))

    # the exemption registry
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED},
                    [("check-synth.py", "n > 100", "SYNTHETIC: planted unreachable rule")])
    check("exempt-arm (live exemption): suppresses the survivor, exit 0, listed as EXEMPT",
          rc == 0 and not [x for x in ls if x.startswith("SURVIVOR")]
          and ("EXEMPT %s:%d: n > 100 -- SYNTHETIC: planted unreachable rule"
               % (S, uncovered_line)) in ls, "rc=%s %r" % (rc, ls))

    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED},
                    [("check-synth.py", "n > 100", "SYNTHETIC: was unreachable")])
    stale = [x for x in ls if x.startswith("STALE-EXEMPTION")]
    check("stale-arm (rule now COVERED): a finding, exit 1, says COVERED",
          rc == 1 and len(stale) == 1 and "the rule is now COVERED by an arm" in stale[0],
          "rc=%s %r" % (rc, stale))

    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED},
                    [("check-synth.py", "n > 9999", "SYNTHETIC: matches nothing")])
    stale = [x for x in ls if x.startswith("STALE-EXEMPTION")]
    check("stale-arm (matches no rule): a finding, exit 1, says matches no rule",
          rc == 1 and len(stale) == 1 and "matches no rule in the screen any more" in stale[0],
          "rc=%s %r" % (rc, stale))

    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED},
                    [("check-gone.py", "n > 100", "SYNTHETIC: screen deleted")])
    stale = [x for x in ls if x.startswith("STALE-EXEMPTION")]
    check("stale-arm (screen no longer exists): a finding, exit 1",
          rc == 1 and len(stale) == 1 and "the screen no longer exists" in stale[0],
          "rc=%s %r" % (rc, stale))

    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED},
                    raw_exemptions="exemptions:\n  - screen: check-synth.py\n"
                                   "    condition: \"n > 100\"\n")
    check("malformed-arm (no reason): a finding, exit 1, and the survivor is NOT suppressed",
          rc == 1 and any(x.startswith("MALFORMED-EXEMPTION") and "no `reason`" in x for x in ls)
          and survivor in ls, "rc=%s %r" % (rc, ls))

    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED},
                    raw_exemptions="exemptions:\n  - screen: check-synth.py\n"
                                   "    condition: \"n > 100\"\n    reason: \"x\"\n"
                                   "    why: \"typo\"\n")
    check("malformed-arm (unknown key): a finding, exit 1",
          rc == 1 and any(x.startswith("MALFORMED-EXEMPTION") and "unknown key(s) why" in x
                          for x in ls), "rc=%s %r" % (rc, ls))

    # an exemption on a screen whose baseline VOIDs cannot be judged -> VOID, no stale claim
    rc, ls, _ = run({"check-synth.py": SYNTH_BROKEN_BASELINE},
                    [("check-synth.py", "n > 100", "SYNTHETIC: cannot be judged")])
    check("void-arm (exemption on an unmeasured screen): exit 2, no STALE claim",
          rc == 2 and not [x for x in ls if x.startswith("STALE")], "rc=%s %r" % (rc, ls))

    # exit 3 -- an unreadable registry is a missing dependency, not a pass
    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED}, registry=False)
    check("exit3-arm (registry missing): exit 3, never 0",
          rc == 3 and any(x.startswith("MISSING DEPENDENCY: exemptions registry unreadable")
                          for x in ls), "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED}, raw_exemptions="exemptions: [\n")
    check("exit3-arm (registry unparseable): exit 3, never 0",
          rc == 3 and any(x.startswith("MISSING DEPENDENCY: exemptions registry unparseable")
                          for x in ls), "rc=%s %r" % (rc, ls))

    # ---- registry shape arms (each kills one validation branch)
    def malformed(label, raw, needle, keeps=True):
        rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED}, raw_exemptions=raw)
        check("malformed-arm (%s): a MALFORMED-EXEMPTION finding, exit 1%s"
              % (label, ", survivor kept" if keeps else ""),
              rc == 1 and any(x.startswith("MALFORMED-EXEMPTION") and needle in x for x in ls)
              and ((survivor in ls) == keeps), "rc=%s %r" % (rc, ls))
    malformed("top level not a mapping", "- a\n- b\n",
              "registry must be a mapping with only the key `exemptions`")
    malformed("extra top-level key", "exemptions: []\nother: 1\n",
              "registry must be a mapping with only the key `exemptions`")
    malformed("exemptions not a list", "exemptions: {a: 1}\n", "`exemptions` must be a list")
    malformed("entry not a mapping", "exemptions:\n  - just-a-string\n", "entry 1: not a mapping")
    malformed("missing condition", "exemptions:\n  - screen: check-synth.py\n    reason: r\n",
              "`screen` and `condition` are required strings")
    malformed("duplicate entry",
              "exemptions:\n" + ("  - screen: check-synth.py\n    condition: \"n > 100\"\n"
                                 "    reason: r\n") * 2, "entry 2: duplicate of an earlier entry",
              keeps=False)  # the first copy is valid, so it still exempts the survivor
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED}, raw_exemptions="")
    check("registry-arm (empty file): treated as no exemptions, the survivor is reported",
          rc == 1 and survivor in ls and not [x for x in ls if x.startswith("MALFORMED")],
          "rc=%s %r" % (rc, ls))

    # ---- --only and --pattern
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED, "check-other.py": SYNTH_COVERED},
                    args=["--only", "synth"])
    check("only-arm: only the matching screen is swept",
          S + ": attempted 4, landed 4, killed 3, survivors 1, void 0" in ls
          and not any("check-other.py" in x for x in ls), repr(ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED, "check-other.py": SYNTH_COVERED},
                    [("check-gone.py", "n > 100", "SYNTHETIC")], args=["--only", "other"])
    check("only-arm: a filtered run does not call an unswept screen's exemption stale",
          rc == 0 and not [x for x in ls if x.startswith("STALE")], "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED, "check-other.py": SYNTH_COVERED},
                    [("check-other.py", "n > 100", "SYNTHETIC")],
                    args=["--pattern", "scripts/check-synth.py"])
    stale = [x for x in ls if x.startswith("STALE-EXEMPTION")]
    check("pattern-arm: an exemption for a screen the pattern skipped is a finding",
          len(stale) == 1 and "the screen was not swept by this pattern" in stale[0],
          "rc=%s %r" % (rc, ls))

    # ---- dependency arms: PATH emptied so shutil.which finds nothing
    nopath = dict(os.environ, PATH="")
    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED}, mkdirs=[".git"], env=nopath)
    check("exit3-arm (git absent): exit 3 naming git",
          rc == 3 and "MISSING DEPENDENCY: git" in ls, "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED}, mkdirs=["charts"], env=nopath)
    check("exit3-arm (helm absent, charts/ present): exit 3 naming helm",
          rc == 3 and any(x.startswith("MISSING DEPENDENCY: helm") for x in ls),
          "rc=%s %r" % (rc, ls))

    # ---- a real git root: files come from git and .git is shared read-only
    if shutil.which("git"):
        d = tempfile.mkdtemp(prefix="sweep-selftest-")
        try:
            os.makedirs(os.path.join(d, "scripts"))
            with open(os.path.join(d, "scripts", "check-synth.py"), "w") as fh:
                fh.write(SYNTH_UNCOVERED)
            with open(os.path.join(d, "scripts", "check-needsgit.py"), "w") as fh:
                fh.write(SYNTH_NEEDS_GIT)
            with open(os.path.join(d, "reg.yaml"), "w") as fh:
                fh.write("exemptions: []\n")
            with open(os.path.join(d, "ignored.txt"), "w") as fh:
                fh.write("x")
            with open(os.path.join(d, ".gitignore"), "w") as fh:
                fh.write("ignored.txt\n")
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            r = subprocess.run([sys.executable, "-I", me, "--root", d, "--exemptions",
                                "reg.yaml", "--jobs", "1", "--no-baseline"],
                               capture_output=True, text=True)
            check("git-arm: sweeps a git root (untracked-not-ignored files included), finds the "
                  "planted survivor", r.returncode == 1 and survivor in r.stdout.splitlines(),
                  "rc=%s %r" % (r.returncode, r.stdout))
            check("git-arm: the VCS dir is visible to the screen's self-test (no VOID, 1 rule "
                  "landed and killed)", "scripts/check-needsgit.py: attempted 1, landed 1, "
                  "killed 1, survivors 0, void 0" in r.stdout.splitlines()
                  and not [x for x in r.stdout.splitlines() if x.startswith("VOID")],
                  repr(r.stdout))
            check("git-arm: tree_files omits ignored files and includes untracked ones",
                  sorted(tree_files(d)) == [".gitignore", "reg.yaml", "scripts/check-needsgit.py",
                                            "scripts/check-synth.py"],
                  repr(sorted(tree_files(d))))
        finally:
            shutil.rmtree(d, ignore_errors=True)
    else:
        check("git-arm: git available", False, "git missing; cannot run the git-root arm")

    # ---- in-process arms: a mutation that does NOT land, and an unmeasurable exemption
    import importlib.util
    spec = importlib.util.spec_from_file_location("sweep_under_test", me)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    def never_lands(src, rule):
        raise mod.Void("synthetic non-landing")

    def inproc(screens, exemptions, mutate):
        d = tempfile.mkdtemp(prefix="sweep-selftest-")
        try:
            os.makedirs(os.path.join(d, "scripts"))
            for nm, body in screens.items():
                with open(os.path.join(d, "scripts", nm), "w") as fh:
                    fh.write(body)
            with open(os.path.join(d, "reg.yaml"), "w") as fh:
                fh.write("exemptions:\n" + "".join(
                    "  - screen: %s\n    condition: \"%s\"\n    reason: \"%s\"\n" % x
                    for x in exemptions) if exemptions else "exemptions: []\n")
            lines = []
            rc = mod.sweep(d, ["scripts/check-*.py"], "reg.yaml", 1, None, 4.0, lines.append,
                           mutate=mutate)
            return rc, lines
        finally:
            shutil.rmtree(d, ignore_errors=True)

    rc, ls = inproc({"check-synth.py": SYNTH_COVERED}, [], never_lands)
    voids = [x for x in ls if x.startswith("VOID " + S + ":") and "did not land" in x]
    check("landing-arm (end to end): every non-landing mutant is a VOID line, none counted "
          "as covered", len(voids) == 4 and S + ": attempted 4, landed 0, killed 0, survivors 0, "
          "void 4" in ls, repr(ls))
    check("landing-arm (end to end): all mutants void -> exit 2 and never CLEAN",
          rc == 2 and "VERDICT: CLEAN (exit 0)" not in ls, "rc=%s" % rc)
    rc, ls = inproc({"check-synth.py": SYNTH_UNCOVERED},
                    [("check-synth.py", "n > 100", "SYNTHETIC")], never_lands)
    check("void-arm (exemption whose rule never landed): VOID, not stale, not exempt",
          any(x.startswith("VOID exemption check-synth.py: n > 100 -- cannot be judged")
              for x in ls) and not [x for x in ls if x.startswith(("STALE", "EXEMPT"))],
          repr(ls))

    # ---- the ratchet. Environment is pinned through GITHUB_ACTIONS so a local run and CI
    # judge the same arms the same way; the mismatch arm flips it on purpose.
    ci = dict(os.environ, GITHUB_ACTIONS="true")
    nonci = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"}
    SHA = "0123456789abcdef0123456789abcdef01234567"

    def bl(n, env="github-actions", extra=""):
        return ("environment: %s\ncommit: %s\nrun: 7\nsurvivors:\n  check-synth.py: %s\n%s"
                % (env, SHA, n, extra))

    def ratchet_lines(ls):
        return [x for x in ls if x.startswith(("RATCHET", "AT-BASELINE"))]

    # equal -> exit 0, and it says AT-BASELINE rather than saying nothing
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED}, baseline=bl(1), env=ci)
    check("ratchet-arm (equal): exit 0, the survivor is listed but is not a finding",
          rc == 0 and "AT-BASELINE check-synth.py: 1" in ls and survivor in ls
          and "VERDICT: CLEAN (exit 0)" in ls
          and not [x for x in ls if x.startswith("RATCHET")], "rc=%s %r" % (rc, ls))
    check("ratchet-arm (equal): the BASELINE line names its commit and environment",
          "BASELINE: environment github-actions, measured at %s, run 7; this run is environment "
          "github-actions at unknown" % SHA in ls, repr([x for x in ls if x.startswith("BASELINE")]))

    # above -> non-zero, naming screen, baseline and actual
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED}, baseline=bl(0), env=ci)
    check("ratchet-arm (above): exit 1 and the line carries screen, baseline 0 and actual 1",
          rc == 1 and ratchet_lines(ls) == [
              "RATCHET-EXCEEDED check-synth.py: baseline 0, actual 1 (+1 new survivor(s))"]
          and "VERDICT: CLEAN (exit 0)" not in ls, "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED, "check-new.py": SYNTH_UNCOVERED},
                    baseline=bl(1), env=ci)
    check("ratchet-arm (a screen missing from the baseline starts at 0)",
          rc == 1 and "RATCHET-EXCEEDED check-new.py: baseline 0, actual 1 (+1 new survivor(s); "
          "not in the baseline file)" in ls and "AT-BASELINE check-synth.py: 1" in ls,
          "rc=%s %r" % (rc, ls))

    # per screen: a fix in one screen must not hide a regression in another
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED, "check-other.py": SYNTH_COVERED},
                    baseline=bl(0, extra="  check-other.py: 1\n"), env=ci)
    check("ratchet-arm (per screen): a fix in one screen does not offset a regression in another",
          rc == 1 and "RATCHET-EXCEEDED check-synth.py: baseline 0, actual 1 (+1 new survivor(s))"
          in ls and any(x.startswith("RATCHET-SLACK check-other.py: baseline 1, actual 0") for x in ls),
          "rc=%s %r" % (rc, ls))

    # below -> FAILS, says it is not auto-lowered, and proposes the lowered file
    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED}, baseline=bl(1), env=ci)
    slack = [x for x in ls if x.startswith("RATCHET-SLACK")]
    check("ratchet-arm (below): exit 1, says baseline 1 actual 0 and NOT auto-lowered",
          rc == 1 and len(slack) == 1 and slack[0].startswith(
              "RATCHET-SLACK check-synth.py: baseline 1, actual 0 -- the baseline is NOT "
              "auto-lowered"), "rc=%s %r" % (rc, ls))
    check("ratchet-arm (below): prints the lowered baseline as a proposal",
          "BASELINE-PROPOSAL (every number is <= the current one; commit this over bl.yaml, "
          "from this environment's run):" in ls and "  |   check-synth.py: 0" in ls
          and "  | environment: github-actions" in ls, repr(ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED, "check-other.py": SYNTH_COVERED},
                    baseline=bl(0, extra="  check-other.py: 1\n"), env=ci)
    check("ratchet-arm (no proposal while any screen is above baseline)",
          not [x for x in ls if x.startswith("BASELINE-PROPOSAL")], repr(ls))

    # VOID outranks the ratchet: an unmeasured screen is never "at baseline"
    rc, ls, _ = run({"check-synth.py": SYNTH_BROKEN_BASELINE}, baseline=bl(0), env=ci)
    check("void-arm (ratchet): an unmeasurable screen is VOID, never AT-BASELINE, exit 2",
          rc == 2 and "VOID check-synth.py: unmeasured, not compared to its baseline of 0" in ls
          and not [x for x in ls if x.startswith("AT-BASELINE")]
          and "VERDICT: CLEAN (exit 0)" not in ls, "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_DEAD}, baseline=bl(1), env=ci)
    check("void-arm (ratchet): a dead instrument at its baseline count is VOID, not unchanged",
          rc != 0 and "VOID check-synth.py: unmeasured, not compared to its baseline of 1" in ls
          and not [x for x in ls if x.startswith("AT-BASELINE")], "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED}, baseline=bl(1), env=ci,
                    args=["--only", "nomatch"])
    check("void-arm (ratchet): a run that matched no screen is VOID, not at baseline",
          rc == 2 and not [x for x in ls if x.startswith("AT-BASELINE")], "rc=%s %r" % (rc, ls))

    # environment: a baseline measured elsewhere is not compared
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED}, baseline=bl(0), env=nonci)
    check("env-arm (mismatch): VOID naming both environments, exit 2, no verdict on the counts",
          rc == 2 and any(x.startswith("VOID baseline: it was measured in environment "
                                       "'github-actions' but this run is 'local'") for x in ls)
          and not ratchet_lines(ls), "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_COVERED}, baseline=bl(5, env="local"), env=ci)
    check("env-arm (mismatch, the other direction): VOID, exit 2",
          rc == 2 and any(x.startswith("VOID baseline:") for x in ls) and not ratchet_lines(ls),
          "rc=%s %r" % (rc, ls))

    # stale baseline entries: a deleted screen's number must be deleted too
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED}, baseline=bl(1, extra="  check-gone.py: 3\n"),
                    env=ci)
    check("ratchet-arm (stale entry): a baseline row for a missing screen is a finding",
          rc == 1 and "RATCHET-STALE-ENTRY check-gone.py: in the baseline (3) but the screen no "
          "longer exists -- delete the entry" in ls, "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED, "check-other.py": SYNTH_COVERED},
                    baseline=bl(1, extra="  check-other.py: 0\n"), env=ci,
                    args=["--only", "synth"])
    check("ratchet-arm (--only): the screens it skipped are not called stale",
          rc == 0 and not [x for x in ls if "STALE" in x], "rc=%s %r" % (rc, ls))
    rc, ls, _ = run({"check-synth.py": SYNTH_UNCOVERED, "check-other.py": SYNTH_COVERED},
                    baseline=bl(1, extra="  check-other.py: 0\n"), env=ci,
                    args=["--pattern", "scripts/check-synth.py"])
    check("ratchet-arm (pattern skipped a baselined screen): a finding saying it was not swept",
          rc == 1 and "RATCHET-STALE-ENTRY check-other.py: in the baseline (0) but the screen "
          "was not swept by this pattern -- delete the entry" in ls, "rc=%s %r" % (rc, ls))

    # a malformed or absent baseline is exit 3, never a pass
    for label, text, needle in (
            ("missing file", False, "MISSING DEPENDENCY: baseline unreadable"),
            ("unparseable", "survivors: [\n", "MISSING DEPENDENCY: baseline malformed: not parseable"),
            ("wrong keys", "survivors: {a: 1}\n", "MISSING DEPENDENCY: baseline malformed: must be "
                                                  "a mapping with exactly the keys"),
            ("bad commit", bl(0).replace(SHA, "HEAD"), "`commit` must be a 7-40 character"),
            ("negative count", bl(-1), "is not a non-negative integer"),
            ("boolean count", bl("true"), "is not a non-negative integer"),
            ("empty environment", bl(0, env='""'), "`environment` must be a non-empty string"),
            ("empty survivors", bl(0).replace("  check-synth.py: 0\n", "").replace(
                "survivors:", "survivors: {}"), "`survivors` must be a non-empty mapping")):
        rc, ls, _ = run({"check-synth.py": SYNTH_COVERED}, baseline=text, env=ci)
        check("exit3-arm (baseline %s): exit 3, names why, never 0" % label,
              rc == 3 and any(needle in x for x in ls), "rc=%s %r" % (rc, ls))

    # ---- a RAISED baseline must fail its own check (the safeguard: raisable == mute button)
    versions = [("a1", {"x.py": 4, "y.py": 2}), ("b2", {"x.py": 3, "y.py": 2}),
                ("c3", {"x.py": 3, "y.py": 0})]
    check("raise-arm (pure): a monotone history has no problem", find_raises(versions) == [],
          repr(find_raises(versions)))
    check("raise-arm (pure): a rise is named with screen, the lowest earlier value and the new one",
          find_raises(versions + [("d4", {"x.py": 4, "y.py": 0})])
          == ["BASELINE-RAISED x.py: lowest earlier value 3 (b2), now 4 (d4)"],
          repr(find_raises(versions + [("d4", {"x.py": 4, "y.py": 0})])))
    check("raise-arm (pure): a rise back to the ORIGINAL value after a fall is still a rise",
          len(find_raises(versions + [("d4", {"x.py": 3, "y.py": 2})])) == 1)
    check("raise-arm (pure): a screen first appearing after v1 above 0 is a raise",
          find_raises([("a1", {"x.py": 1}), ("b2", {"x.py": 1, "z.py": 2})])
          == ["BASELINE-RAISED z.py: new entry with 2 survivor(s) in b2, after the first version "
              "-- a new screen starts at 0"])
    check("raise-arm (pure): a new screen at 0 is allowed",
          find_raises([("a1", {"x.py": 1}), ("b2", {"x.py": 1, "z.py": 0})]) == [])
    check("raise-arm (pure): deleting an entry and re-adding it higher is still a raise",
          len(find_raises([("a1", {"x.py": 1}), ("b2", {"y.py": 0}), ("c3", {"x.py": 2})])) == 1)
    check("raise-arm (pure): the FIRST version may hold any number",
          find_raises([("a1", {"x.py": 99})]) == [])

    if shutil.which("git"):
        d = tempfile.mkdtemp(prefix="sweep-selftest-")
        genv = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                    GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")

        def git(*a):
            subprocess.run(["git", "-C", d] + list(a), check=True, capture_output=True, env=genv)

        def history(*a):
            r = subprocess.run([sys.executable, "-I", me, "--root", d, "--baseline", "bl.yaml",
                                "--check-baseline-history"] + list(a), capture_output=True,
                               text=True)
            return r.returncode, r.stdout.splitlines()

        def commit_baseline(n, extra=""):
            with open(os.path.join(d, "bl.yaml"), "w") as fh:
                fh.write(bl(n, extra=extra))
            git("add", "bl.yaml")
            git("commit", "-q", "-m", "baseline %d" % n)
        try:
            git("init", "-q")
            commit_baseline(3)
            commit_baseline(2)
            rc, ls = history()
            check("raise-arm (git): a history that only falls passes, 2 versions checked",
                  rc == 0 and ls[-1] == "BASELINE-HISTORY: 2 version(s) of bl.yaml checked, "
                  "0 raise(s)", "rc=%s %r" % (rc, ls))
            commit_baseline(3)
            rc, ls = history()
            raised = [x for x in ls if x.startswith("BASELINE-RAISED")]
            check("raise-arm (git): a COMMITTED raise 2 -> 3 fails its own check (exit 1), naming "
                  "the screen and both numbers",
                  rc == 1 and len(raised) == 1 and re.fullmatch(
                      r"BASELINE-RAISED check-synth\.py: lowest earlier value 2 \([0-9a-f]{7}\), "
                      r"now 3 \([0-9a-f]{7}\)", raised[0]) is not None, "rc=%s %r" % (rc, ls))
            git("reset", "-q", "--hard", "HEAD~1")
            with open(os.path.join(d, "bl.yaml"), "w") as fh:
                fh.write(bl(5))
            rc, ls = history()
            check("raise-arm (git): an UNCOMMITTED raise in the working tree fails too",
                  rc == 1 and any(x.startswith("BASELINE-RAISED check-synth.py: lowest earlier "
                                               "value 2") and x.endswith("now 5 (working tree)")
                                  for x in ls), "rc=%s %r" % (rc, ls))
            git("checkout", "-q", "--", "bl.yaml")
            commit_baseline(2, extra="  check-new.py: 1\n")
            rc, ls = history()
            check("raise-arm (git): a new screen added with survivors fails",
                  rc == 1 and any(x.startswith("BASELINE-RAISED check-new.py: new entry with 1 "
                                               "survivor(s)") for x in ls), "rc=%s %r" % (rc, ls))
        finally:
            shutil.rmtree(d, ignore_errors=True)
        d = tempfile.mkdtemp(prefix="sweep-selftest-")
        try:
            rc, ls = history()
            check("raise-arm (no git repo): exit 3, never 0",
                  rc == 3 and ls == ["MISSING DEPENDENCY: git history for bl.yaml"],
                  "rc=%s %r" % (rc, ls))
        finally:
            shutil.rmtree(d, ignore_errors=True)
    else:
        check("raise-arm (git): git available", False, "git missing; cannot run the history arms")

    # ---- this repo's own committed baseline: valid, and never raised in its history
    here = os.path.dirname(os.path.dirname(me))
    try:
        real = load_baseline(os.path.join(here, DEFAULT_BASELINE))
        check("baseline-arm (this repo): %s parses and names a CI environment" % DEFAULT_BASELINE,
              real["environment"] == "github-actions", repr(real["environment"]))
    except (OSError, ValueError) as e:
        check("baseline-arm (this repo): %s parses" % DEFAULT_BASELINE, False, str(e))
    lines = []
    rc = check_baseline_history(here, DEFAULT_BASELINE, lines.append)
    check("baseline-arm (this repo): no commit ever raised a number", rc == 0, repr(lines))
    if "SHALLOW" in " ".join(lines):
        print("  note: shallow clone -- the history check only saw the versions present")

    # ---- the Checker itself can fail. A self-test whose check() cannot fail proves nothing,
    # and these arms must NOT go through Checker.check: sweeping this file mutates that very
    # method, so an arm reporting via the mutated copy would be silenced by the mutant it is
    # meant to catch (measured: 3 survivors until these used plain raises).
    import contextlib
    import io

    def verify_checker(cls):
        """Raise SystemExit unless `cls` records and prints exactly what a Checker must."""
        q = cls(quiet=True)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            q.check("passes", True)
            q.check("fails", False, "detail")
        if not (q.n == 2 and q.failures == ["fails detail"] and buf.getvalue() == ""):
            raise SystemExit("checker (quiet): wrong record %r %r" % (q.failures, buf.getvalue()))
        loud = cls()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            loud.check("good", True)
            loud.check("bad", False, "why")
        if buf.getvalue() != "  ok:   good\n  FAIL: bad why\n" or loud.failures != ["bad why"]:
            raise SystemExit("checker (loud): wrong output %r" % buf.getvalue())

    class NeverFails(Checker):
        def check(self, name, cond, detail=""):
            self.n += 1

    class SilentWhenLoud(Checker):
        def __init__(self, quiet=False):
            Checker.__init__(self, True)

    class NoisyWhenQuiet(Checker):
        def __init__(self, quiet=False):
            Checker.__init__(self, False)

    verify_checker(Checker)
    for broken in (NeverFails, SilentWhenLoud, NoisyWhenQuiet):
        try:
            verify_checker(broken)
        except SystemExit:
            continue
        raise SystemExit("checker-arm: verify_checker accepted a broken %s" % broken.__name__)
    print("  ok:   checker-arm: Checker passes verification; three broken Checkers are refused")
    ck.n += 1

    print("  self-test: %d assertions, %d failure(s)" % (ck.n, len(ck.failures)))
    return 1 if ck.failures else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--self-test", "--selftest", action="store_true", dest="selftest")
    ap.add_argument("--root", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    ap.add_argument("--pattern", action="append",
                    help="glob under --root (repeatable); default %s" % DEFAULT_PATTERN)
    ap.add_argument("--exemptions", default=DEFAULT_EXEMPTIONS,
                    help="registry path relative to --root")
    ap.add_argument("--baseline", default=DEFAULT_BASELINE,
                    help="per-screen survivor baseline relative to --root (default %s)"
                    % DEFAULT_BASELINE)
    ap.add_argument("--no-baseline", action="store_true",
                    help="no ratchet: every non-exempt survivor is a finding")
    ap.add_argument("--check-baseline-history", action="store_true",
                    help="fail if any committed version of the baseline raised a number")
    ap.add_argument("--jobs", type=int, default=2)
    ap.add_argument("--only", help="only screens whose basename contains this")
    ap.add_argument("--timeout-factor", type=float, default=4.0)
    a = ap.parse_args()
    if a.selftest:
        return self_test()
    if a.check_baseline_history:
        return check_baseline_history(os.path.abspath(a.root), a.baseline,
                                      lambda s: print(s, flush=True))
    return sweep(a.root, a.pattern or [DEFAULT_PATTERN], a.exemptions, max(1, a.jobs),
                 a.only, a.timeout_factor, lambda s: print(s, flush=True),
                 baseline=None if a.no_baseline else a.baseline)


if __name__ == "__main__":
    sys.exit(main())
