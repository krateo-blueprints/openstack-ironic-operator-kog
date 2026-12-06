#!/usr/bin/env python3
"""Screen: pinning core-provider >= 2.13.159 requires a recorded, dated rollout of the v1.27.0 intermediate.

THE DEFECT. core-provider 2.13.159 bumped provider-runtime to v1.28.0, which RENAMED the
finalizer the runtime writes. After v1.28.0 has run, objects carry only the new name, and a
pre-v1.27.0 build cannot remove a name it does not know, so deleting such an object hangs in
Terminating with NO event and NO error. Nothing fails loudly; that is why this is a screen.

VENDOR RULE (core-provider docs/usage.md, "Upgrading to 2.13.159 or later"):
  FORWARD:  the cluster must already run 2.13.157 or later, FULLY rolled out (one ReplicaSet,
            every pod on the new image) before 2.13.159+ is pinned. From 2.13.156 or older go
            to 2.13.157 or 2.13.158 first (either is a valid v1.27.0 intermediate), wait for
            the rollout, then take 2.13.159+.
  BACKWARD: once 2.13.159 has run, never roll back below 2.13.157.
Measured provider-runtime per tag (go/core-provider/go.mod): 2.13.65 v1.7.2, 2.13.156 v1.25.0,
2.13.158 v1.27.0, 2.13.160 v1.28.0.

WHAT IT READS. KRATEO_CORE_VERSION is parsed FROM THE Makefile FILE, never from the
environment (an env override would make the screen answer about something other than what
ships). Exactly one assignment must exist.
  pin <= 2.13.156                  PASS (nothing to check)
  pin 2.13.157 or 2.13.158         PASS (the valid intermediate)
  pin >= 2.13.159                  needs scripts/core-provider-upgrade-ack.yaml, else FAIL.

THE ACKNOWLEDGEMENT. A person writes it after reading the CORE-PROVIDER Deployment (not the
cdc: provider-runtime is linked into core-provider, which owns the CompositionDefinitions and
their finalizers). It carries OBSERVED VALUES and a time, not an assertion that someone looked,
and is DIGEST-based: a tag proves nothing about what is running. Required, each checked:
  pinned_version          must EQUAL the Makefile pin (an ack for another version is no ack)
  intermediate_version    2.13.157 or 2.13.158
  observed_at             RFC3339 timestamp WITH a time of day, not in the future
  kube_context            the explicit --context the reads used (non-empty)
  deployment              name containing "core-provider" (refuses the cdc)
  generation, observed_generation        equal integers
  replicas, updated_replicas, ready_replicas, available_replicas   equal positive integers
  replicasets             list of {name, count}; exactly ONE non-zero, and its count == replicas
  expected_image_digest   sha256:<64 hex>, the registry digest the human verified for the intermediate
  pods                    list of {name, image_id}; one per replica, unique names; EVERY image_id
                          ends in @sha256:<64 hex> equal to expected_image_digest
  rollout_status_exit     the integer 0 (`kubectl rollout status deploy/<name> --timeout=0s`)
What it does NOT do: compare expected_image_digest to the registry. An index digest and a pod's
per-platform imageID are different values; that comparison is left to the human who fills the
record. The screen proves the record is internally consistent and well-formed, not that it is true.
Re-bumping the pin invalidates the ack by construction (pinned_version stops matching).

VERDICTS / EXIT CODES: 0 PASS, 1 FAIL (a finding), 2 VOID (could not determine: pin missing,
duplicated or unparseable, Makefile unreadable), 64 usage. VOID is evaluated BEFORE any pass
verdict and never shares a code or text with FAIL.

Usage: check-core-provider-upgrade-path.py [--self-test|--selftest]   (any other argument: exit 64)
Written to run under `python3 -I`; no sibling imports besides PyYAML.
"""
import datetime
import os
import re
import sys
import tempfile

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAKEFILE = os.path.join(ROOT, "Makefile")
ACK = os.path.join(ROOT, "scripts", "core-provider-upgrade-ack.yaml")
ACK_REL = "scripts/core-provider-upgrade-ack.yaml"
FIRST_NEW_FINALIZER = (2, 13, 159)
INTERMEDIATES = {(2, 13, 157), (2, 13, 158)}
ASSIGN = re.compile(r"^KRATEO_CORE_VERSION[ \t]*(?:\?|:|::)?=[ \t]*(.*?)[ \t]*(?:#.*)?$")
VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")

RULE = ("THIS STEP IS IRREVERSIBLE AND CLOSES NOTHING: every known reason sits on a boundary at or "
        "below 2.13.158 (2.13.96 twice, 2.13.99, 2.13.125, 2.13.156), so 2.13.158 already closes 6 of 6 "
        "and going on to 2.13.159+ closes ZERO, while crossing provider-runtime v1.28.0 renames the "
        "finalizer: after it runs, rolling back below 2.13.157 leaves objects that hang in Terminating "
        "with no event and no error. FORWARD RULE (core-provider docs/usage.md, 'Upgrading to 2.13.159 "
        "or later'): the cluster must already run 2.13.157 or later, FULLY rolled out, before 2.13.159+ "
        "is pinned. Go to 2.13.157 (or 2.13.158) FIRST, wait for the rollout, record the observed "
        "Deployment state and per-pod imageIDs in %s, then take 2.13.159+." % ACK_REL)


def vstr(t):
    return "%d.%d.%d" % t


def read_pin(path):
    """-> ('ok', tuple, raw) or ('void', message)."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError as e:
        return ("void", "cannot read %s: %s" % (path, e))
    hits = [(i + 1, m.group(1)) for i, l in enumerate(lines) for m in [ASSIGN.match(l)] if m]
    if not hits:
        return ("void", "no KRATEO_CORE_VERSION assignment found in %s" % path)
    if len(hits) > 1:
        return ("void", "KRATEO_CORE_VERSION assigned %d times (lines %s); which one ships is "
                "not determinable" % (len(hits), ", ".join(str(h[0]) for h in hits)))
    raw = hits[0][1]
    m = VERSION.match(raw)
    if not m:
        return ("void", "KRATEO_CORE_VERSION value %r (line %d) is not a literal MAJOR.MINOR.PATCH"
                % (raw, hits[0][0]))
    return ("ok", tuple(int(x) for x in m.groups()), raw)


SHA = re.compile(r"^sha256:[0-9a-f]{64}$")
IMG = re.compile(r"@(sha256:[0-9a-f]{64})$")


def _int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def check_ack(path, pin):
    """-> list of problems (empty = valid)."""
    if not os.path.exists(path):
        return ["%s does not exist" % ACK_REL]
    try:
        with open(path, encoding="utf-8") as f:
            doc = yaml.safe_load(f)
    except (OSError, yaml.YAMLError) as e:
        return ["%s is unreadable or not YAML: %s" % (ACK_REL, e)]
    if not isinstance(doc, dict):
        return ["%s is not a mapping" % ACK_REL]
    p = []
    pv = doc.get("pinned_version")
    if pv != vstr(pin):
        p.append("pinned_version is %r but the Makefile pins %r (an ack for another version is no ack)"
                 % (pv, vstr(pin)))
    iv = doc.get("intermediate_version")
    ivt = tuple(int(x) for x in VERSION.match(iv).groups()) if isinstance(iv, str) and VERSION.match(iv) else None
    if ivt not in INTERMEDIATES:
        p.append("intermediate_version is %r, must be 2.13.157 or 2.13.158" % (iv,))
    ts = doc.get("observed_at")
    if isinstance(ts, str) and not re.search(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:\d{2})$", ts):
        ts = None
    if isinstance(ts, str):
        try:
            ts = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            ts = None
    if not isinstance(ts, datetime.datetime):
        p.append("observed_at must be an RFC3339 timestamp with a time of day, got %r" % (doc.get("observed_at"),))
    else:
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=datetime.timezone.utc)
        if ts > datetime.datetime.now(datetime.timezone.utc):
            p.append("observed_at %s is in the future" % ts.isoformat())
    kc = doc.get("kube_context")
    if not (isinstance(kc, str) and kc.strip()):
        p.append("kube_context must name the explicit --context the reads used")
    dep = doc.get("deployment")
    if not (isinstance(dep, str) and "core-provider" in dep):
        p.append("deployment must be the CORE-PROVIDER Deployment (name containing 'core-provider'), got %r" % (dep,))
    g, og = doc.get("generation"), doc.get("observed_generation")
    if not (_int(g) and _int(og) and g == og):
        p.append("generation and observed_generation must be equal integers, got %r and %r" % (g, og))
    cnt = [doc.get(k) for k in ("replicas", "updated_replicas", "ready_replicas", "available_replicas")]
    if not (all(_int(x) for x in cnt) and cnt[0] >= 1 and len(set(cnt)) == 1):
        p.append("replicas, updated_replicas, ready_replicas and available_replicas must all be the "
                 "same positive integer (mid-roll otherwise), got %r" % (cnt,))
    reps = cnt[0] if all(_int(x) for x in cnt) else None
    rs = doc.get("replicasets")
    if not (isinstance(rs, list) and rs and all(isinstance(r, dict) and isinstance(r.get("name"), str)
                                                and _int(r.get("count")) and r["count"] >= 0 for r in rs)):
        p.append("replicasets must be a list of {name, count}, got %r" % (rs,))
    else:
        nz = [r for r in rs if r["count"] > 0]
        if len(nz) != 1:
            p.append("exactly ONE ReplicaSet must have a non-zero count, got %d (%s)"
                     % (len(nz), ", ".join("%s=%d" % (r["name"], r["count"]) for r in nz) or "none"))
        elif reps is not None and nz[0]["count"] != reps:
            p.append("the one live ReplicaSet has count %d but the Deployment has %d replicas" % (nz[0]["count"], reps))
    ed = doc.get("expected_image_digest")
    if not (isinstance(ed, str) and SHA.match(ed)):
        p.append("expected_image_digest must be sha256:<64 hex>, got %r" % (ed,))
    pods = doc.get("pods")
    if not (isinstance(pods, list) and pods and all(isinstance(x, dict) and isinstance(x.get("name"), str)
                                                    and isinstance(x.get("image_id"), str) for x in pods)):
        p.append("pods must be a non-empty list of {name, image_id}, got %r" % (pods,))
    else:
        names = [x["name"] for x in pods]
        if len(set(names)) != len(names):
            p.append("pod names are not unique")
        if reps is not None and len(pods) != reps:
            p.append("pods lists %d pods but the Deployment has %d replicas (per pod, not a sample)" % (len(pods), reps))
        for x in pods:
            m = IMG.search(x["image_id"])
            if not m:
                p.append("pod %s image_id %r does not end in @sha256:<64 hex>" % (x["name"], x["image_id"]))
            elif isinstance(ed, str) and SHA.match(ed) and m.group(1) != ed:
                p.append("pod %s image_id digest %s != expected_image_digest %s" % (x["name"], m.group(1), ed))
    ex = doc.get("rollout_status_exit")
    if not (_int(ex) and ex == 0):
        p.append("rollout_status_exit must be the integer 0 (kubectl rollout status --timeout=0s), got %r" % (ex,))
    return p


def evaluate(makefile, ack):
    """-> (code, verdict line). VOID first; pass only after everything else is ruled out."""
    r = read_pin(makefile)
    if r[0] == "void":
        return 2, "VOID: could not determine the core-provider pin: %s. This is NOT a pass." % r[1]
    pin, raw = r[1], r[2]
    if pin < FIRST_NEW_FINALIZER:
        kind = "valid v1.27.0 intermediate" if pin in INTERMEDIATES else "predates the finalizer rename"
        return 0, "PASS: KRATEO_CORE_VERSION=%s %s; no upgrade-path acknowledgement needed." % (raw, kind)
    problems = check_ack(ack, pin)
    if problems:
        return 1, ("FAIL: KRATEO_CORE_VERSION=%s is >= 2.13.159 (provider-runtime v1.28.0, renamed "
                   "finalizer) and the repo records no valid rollout of the v1.27.0 intermediate: %s. %s"
                   % (raw, "; ".join(problems), RULE))
    return 0, "PASS: KRATEO_CORE_VERSION=%s, with an acknowledgement of the rolled-out intermediate in %s." % (raw, ACK_REL)


def self_test():
    D1, D2 = "sha256:" + "a1" * 32, "sha256:" + "b2" * 32
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    good = {"pinned_version": "2.13.160", "intermediate_version": "2.13.158", "observed_at": now,
            "kube_context": "kind-lab", "deployment": "core-provider", "generation": 7, "observed_generation": 7,
            "replicas": 2, "updated_replicas": 2, "ready_replicas": 2, "available_replicas": 2,
            "replicasets": [{"name": "core-provider-6d9f", "count": 2}, {"name": "core-provider-5c1a", "count": 0}],
            "expected_image_digest": D1,
            "pods": [{"name": "core-provider-6d9f-aaaaa", "image_id": "registry.example/core-provider@" + D1},
                     {"name": "core-provider-6d9f-bbbbb", "image_id": "registry.example/core-provider@" + D1}],
            "rollout_status_exit": 0}
    tomorrow = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)).isoformat()
    pod2 = lambda img: [good["pods"][0], {"name": "core-provider-6d9f-bbbbb", "image_id": img}]
    fails = []
    with tempfile.TemporaryDirectory() as d:
        def mk(name, text):
            p = os.path.join(d, name)
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
            return p

        # `want` is the WHOLE verdict line, with "{mf}" standing for the fixture Makefile's
        # path. This used to be a substring needle ("mid-roll", "no ack", "PASS"), which
        # said the screen rejected the fixture and that some word appeared, but not that the
        # fixture produced ONE finding or the finding it is named for: a second problem
        # riding along, or the verdict head changing, stayed green. Exact equality fails
        # both, and the arm reports "right exit, wrong reason" apart from a wrong exit.
        def case(label, pin_line, ack, code, want, absent=None):
            mf = mk("Makefile", pin_line)
            ap = os.path.join(d, "ack.yaml")
            if os.path.exists(ap):
                os.remove(ap)
            if ack is not None:
                mk("ack.yaml", yaml.safe_dump(ack) if isinstance(ack, dict) else ack)
            c, msg = evaluate(mf, ap)
            want = want.replace("{mf}", mf)
            if c != code:
                why = "wrong exit: wanted %d, got %d" % (code, c)
            elif msg != want:
                why = "right exit, wrong reason"
            elif absent is not None and absent in msg:
                why = "right exit, wrong reason: %r present" % absent
            else:
                why = None
            print("  %-4s %s -> exit %d" % ("ok" if why is None else "BAD", label, c))
            if why:
                fails.append("%s: %s\n      want: %s\n      got:  %s" % (label, why, want, msg))
            return msg

        P = lambda v: "KRATEO_CORE_VERSION ?= %s\n" % v

        def FAIL(raw, problem):
            return ("FAIL: KRATEO_CORE_VERSION=%s is >= 2.13.159 (provider-runtime v1.28.0, renamed "
                    "finalizer) and the repo records no valid rollout of the v1.27.0 intermediate: "
                    "%s. %s" % (raw, problem, RULE))

        def PASS_ACK(raw):
            return ("PASS: KRATEO_CORE_VERSION=%s, with an acknowledgement of the rolled-out "
                    "intermediate in scripts/core-provider-upgrade-ack.yaml." % raw)

        def PASS_PIN(raw, kind):
            return "PASS: KRATEO_CORE_VERSION=%s %s; no upgrade-path acknowledgement needed." % (raw, kind)

        def VOID(why):
            return "VOID: could not determine the core-provider pin: %s. This is NOT a pass." % why

        CNT = ("replicas, updated_replicas, ready_replicas and available_replicas must all be the "
               "same positive integer (mid-roll otherwise), got %r")
        ACK_MISSING = "scripts/core-provider-upgrade-ack.yaml does not exist"
        F160 = lambda problem: FAIL("2.13.160", problem)
        case("2.13.160, no ack", P("2.13.160"), None, 1, F160(ACK_MISSING))
        m = case("2.13.160, no ack names the intermediate", P("2.13.160"), None, 1, F160(ACK_MISSING))
        # Not an `assert`: these are the ONLY check that the rule text names the forward rule,
        # because `want` above is built from the same RULE constant. `python -O` deletes an
        # assert and the arm would pass having checked nothing.
        if not ("FORWARD RULE" in m and "2.13.157" in m):
            fails.append("FAIL text does not name the FORWARD RULE and the 2.13.157 intermediate: " + m)
        case("2.13.160, good ack", P("2.13.160"), good, 0, PASS_ACK("2.13.160"))
        case("2.13.160, ack for other version", P("2.13.160"), dict(good, pinned_version="2.13.159"), 1,
             F160("pinned_version is '2.13.159' but the Makefile pins '2.13.160' "
                  "(an ack for another version is no ack)"))
        m = case("2.13.160, FAIL says irreversible and closes nothing", P("2.13.160"), None, 1, F160(ACK_MISSING))
        if "IRREVERSIBLE AND CLOSES NOTHING" not in m:
            fails.append("FAIL text does not say the step is IRREVERSIBLE AND CLOSES NOTHING: " + m)
        case("two live ReplicaSets", P("2.13.160"), dict(good, replicasets=[{"name": "a", "count": 1}, {"name": "b", "count": 1}]), 1,
             F160("exactly ONE ReplicaSet must have a non-zero count, got 2 (a=1, b=1)"))
        # One live ReplicaSet is not enough: its count must be the Deployment's replicas.
        # Without this arm that comparison is unexercised (every other fixture either has
        # two live sets or a count that matches).
        case("one live ReplicaSet, but not at the Deployment's replica count", P("2.13.160"),
             dict(good, replicasets=[{"name": "a", "count": 1}, {"name": "b", "count": 0}]), 1,
             F160("the one live ReplicaSet has count 1 but the Deployment has 2 replicas"))
        # the two list-shaped fields, malformed: each has its own message
        case("replicasets is not a list of {name, count}", P("2.13.160"), dict(good, replicasets="x"), 1,
             F160("replicasets must be a list of {name, count}, got 'x'"))
        case("pods is not a non-empty list of {name, image_id}", P("2.13.160"), dict(good, pods="x"), 1,
             F160("pods must be a non-empty list of {name, image_id}, got 'x'"))
        # an ack that is not YAML at all. The parser's own detail is part of the message, so
        # the expectation is built from the same parser rather than typed.
        _bad = "pinned_version: [unclosed\n"
        _ap = mk("ack.yaml", _bad)  # same path the case reads, so the parser names the same file
        try:
            with open(_ap, encoding="utf-8") as _f:
                yaml.safe_load(_f)
            raise AssertionError("fixture is valid YAML; the arm would test nothing")
        except yaml.YAMLError as _e:
            _yerr = _e
        case("2.13.160, ack is not YAML", P("2.13.160"), _bad, 1,
             F160("scripts/core-provider-upgrade-ack.yaml is unreadable or not YAML: %s" % _yerr))
        case("generation != observedGeneration", P("2.13.160"), dict(good, observed_generation=6), 1,
             F160("generation and observed_generation must be equal integers, got 7 and 6"))
        case("updated_replicas lags", P("2.13.160"), dict(good, updated_replicas=1), 1, F160(CNT % ([2, 1, 2, 2],)))
        case("available_replicas lags", P("2.13.160"), dict(good, available_replicas=1), 1, F160(CNT % ([2, 2, 2, 1],)))
        case("one pod on a different digest", P("2.13.160"), dict(good, pods=pod2("registry.example/core-provider@" + D2)), 1,
             F160("pod core-provider-6d9f-bbbbb image_id digest %s != expected_image_digest %s" % (D2, D1)))
        case("pod imageID is a tag, not a digest", P("2.13.160"), dict(good, pods=pod2("registry.example/core-provider:2.13.158")), 1,
             F160("pod core-provider-6d9f-bbbbb image_id 'registry.example/core-provider:2.13.158' "
                  "does not end in @sha256:<64 hex>"))
        case("fewer pods listed than replicas", P("2.13.160"), dict(good, pods=good["pods"][:1]), 1,
             F160("pods lists 1 pods but the Deployment has 2 replicas (per pod, not a sample)"))
        case("duplicate pod names", P("2.13.160"), dict(good, pods=[good["pods"][0], good["pods"][0]]), 1,
             F160("pod names are not unique"))
        case("malformed expected digest", P("2.13.160"), dict(good, expected_image_digest="sha256:abc"), 1,
             F160("expected_image_digest must be sha256:<64 hex>, got 'sha256:abc'"))
        case("rollout status nonzero", P("2.13.160"), dict(good, rollout_status_exit=1), 1,
             F160("rollout_status_exit must be the integer 0 (kubectl rollout status --timeout=0s), got 1"))
        case("observed the cdc, not core-provider", P("2.13.160"), dict(good, deployment="composition-dynamic-controller"), 1,
             F160("deployment must be the CORE-PROVIDER Deployment (name containing 'core-provider'), "
                  "got 'composition-dynamic-controller'"))
        case("no kube_context", P("2.13.160"), dict(good, kube_context=""), 1,
             F160("kube_context must name the explicit --context the reads used"))
        case("date only, no time of day", P("2.13.160"), dict(good, observed_at="2026-12-05"), 1,
             F160("observed_at must be an RFC3339 timestamp with a time of day, got '2026-12-05'"))
        case("2.13.160, ack intermediate 2.13.156", P("2.13.160"), dict(good, intermediate_version="2.13.156"), 1,
             F160("intermediate_version is '2.13.156', must be 2.13.157 or 2.13.158"))
        case("2.13.160, ack observed tomorrow", P("2.13.160"), dict(good, observed_at=tomorrow), 1,
             F160("observed_at %s is in the future" % tomorrow))
        case("2.13.160, ack empty", P("2.13.160"), "", 1, F160("scripts/core-provider-upgrade-ack.yaml is not a mapping"))
        case("2.13.159, good ack for 160 only", P("2.13.159"), good, 1,
             FAIL("2.13.159", "pinned_version is '2.13.160' but the Makefile pins '2.13.159' "
                              "(an ack for another version is no ack)"))
        case("2.13.158", P("2.13.158"), None, 0, PASS_PIN("2.13.158", "valid v1.27.0 intermediate"))
        case("2.13.157", P("2.13.157"), None, 0, PASS_PIN("2.13.157", "valid v1.27.0 intermediate"))
        case("2.13.65", P("2.13.65"), None, 0, PASS_PIN("2.13.65", "predates the finalizer rename"))
        case("pin missing", "FOO ?= 1\n", None, 2,
             VOID("no KRATEO_CORE_VERSION assignment found in {mf}"), absent="FAIL")
        case("pin garbage", P("$(OTHER)"), None, 2,
             VOID("KRATEO_CORE_VERSION value '$(OTHER)' (line 1) is not a literal MAJOR.MINOR.PATCH"),
             absent="FAIL")
        case("pin duplicated", P("2.13.158") + P("2.13.160"), None, 2,
             VOID("KRATEO_CORE_VERSION assigned 2 times (lines 1, 2); which one ships is not determinable"))
        case("commented-out pin only", "# KRATEO_CORE_VERSION ?= 2.13.158\n", None, 2,
             VOID("no KRATEO_CORE_VERSION assignment found in {mf}"))
        # A Makefile that cannot be read is VOID with the OS error named, never a pass.
        gone = os.path.join(d, "no-such-Makefile")
        c, msg = evaluate(gone, ACK)
        want = VOID("cannot read %s: [Errno 2] No such file or directory: %r" % (gone, gone))
        print("  %-4s unreadable Makefile -> exit %d" % ("ok" if (c, msg) == (2, want) else "BAD", c))
        if (c, msg) != (2, want):
            fails.append("unreadable Makefile: want exit 2 %r, got %d %r" % (want, c, msg))
        # Plant an impossible value in a copy of the REAL Makefile: proves the file read is live.
        with open(MAKEFILE, encoding="utf-8") as f:
            real = f.read()
        planted = re.sub(r"(?m)^KRATEO_CORE_VERSION\s*\?=.*$", "KRATEO_CORE_VERSION ?= 2.13.999", real, count=1)
        pm = mk("Makefile.planted", planted)
        c, msg = evaluate(pm, os.path.join(d, "none.yaml"))
        ok = c == 1 and msg == FAIL("2.13.999", ACK_MISSING)
        print("  %-4s planted 2.13.999 in a copy of the real Makefile -> exit %d" % ("ok" if ok else "BAD", c))
        if not ok:
            fails.append("planted value not read: %s" % msg)
        # VOID and FAIL must be distinguishable by both code and text.
        v = evaluate(mk("M2", "x\n"), ACK)
        f_ = evaluate(mk("M3", P("2.13.160")), os.path.join(d, "none.yaml"))
        if v[0] == f_[0] or v[1].split(":")[0] == f_[1].split(":")[0]:
            fails.append("VOID and FAIL are not distinguishable")
        # A mistyped mode flag must be REFUSED, never fall through to the real run.
        import subprocess
        for bad in ("--self-tset", "--selftest=1", "bogus"):
            r = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), bad],
                               capture_output=True, text=True)
            out = r.stdout + r.stderr
            ok = r.returncode == 64 and "PASS" not in out and "VOID" not in out and "refusing unrecognised" in out
            print("  %-4s mistyped flag %r -> exit %d" % ("ok" if ok else "BAD", bad, r.returncode))
            if not ok:
                fails.append("mistyped flag %r not refused: exit %d, %s" % (bad, r.returncode, out.strip()))
        r = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--selftest", "--self-tset"],
                           capture_output=True, text=True)
        if r.returncode != 64 or "SELF-TEST" in r.stdout:
            fails.append("a typo beside a valid flag ran a mode: exit %d" % r.returncode)
        # The two content checks above must hold under `python -O`. Run THIS file with the RULE
        # text edited so each check has something to catch, with and without -O: both must give
        # the SAME verdict (exit 1, the named failure, no PASS, no Traceback). Skipped in the
        # child, which is itself a self-test run and would recurse.
        _nested = os.environ.get("UPGRADE_PATH_NESTED_SELFTEST")
        _meta = []
        if not _nested:
            launcher = (
                "import sys\n"
                "path, old, new = sys.argv[1:4]\n"
                "src = open(path, encoding='utf-8').read()\n"
                "if src.count(old) != 1:\n"
                "    sys.stderr.write('LAUNCHER: anchor matched %d times, not 1\\n' % src.count(old))\n"
                "    sys.exit(97)\n"
                "sys.argv = [path, '--self-test']\n"
                "exec(compile(src.replace(old, new), path, 'exec'), {'__name__': '__main__', '__file__': path})\n")
            # Anchors are built from pieces so this very text cannot match them a second time.
            for what, old, new, named in (
                    ("FORWARD RULE", "FORWARD " + "RULE (core", "FORWARD " + "RULX (core",
                     "FAIL text does not name the FORWARD RULE"),
                    ("IRREVERSIBLE", "THIS STEP IS " + "IRREVERSIBLE AND CLOSES NOTHING: every",
                     "THIS STEP IS " + "REVERSIBLE: every", "FAIL text does not say the step is IRREVERSIBLE")):
                seen = []
                for flags in ([], ["-O"]):
                    r = subprocess.run([sys.executable] + flags + ["-I", "-c", launcher, os.path.abspath(__file__), old, new],
                                       capture_output=True, text=True,
                                       env=dict(os.environ, UPGRADE_PATH_NESTED_SELFTEST="1"))
                    out = r.stdout + r.stderr
                    seen.append((r.returncode, named in out, "SELF-TEST PASS" in out, "Traceback" in out))
                ok = seen[0] == seen[1] == (1, True, False, False)
                print("  %-4s edited RULE (%s) -> same verdict under -O" % ("ok" if ok else "BAD", what))
                _meta.append(ok)
                fails += [] if ok else ["edited RULE (%s) differs under -O: plain/-O=%r" % (what, seen)]
        # The guard above must not be able to skip the arms silently. Expressions, not an `if`,
        # so this is not another rule that needs its own arm.
        fails += [] if (_nested or _meta) else ["the -O arms did not run and this is not the nested child"]
        # The real repo, whatever it says.
        c, msg = evaluate(MAKEFILE, ACK)
        print("  real repo: exit %d: %s" % (c, msg.split(". ")[0]))
    if fails:
        print("SELF-TEST FAIL:")
        for x in fails:
            print("  - " + x)
        return 1
    print("SELF-TEST PASS")
    return 0


_WANT_SELFTEST = False

if __name__ == "__main__":
    # MODE FLAGS: both spellings accepted, anything else REFUSED (see check-screen-flags.py).
    _ALLOWED = {"--self-test", "--selftest"}
    _unknown = [a for a in sys.argv[1:] if a not in _ALLOWED]
    if _unknown:
        sys.stderr.write("usage: %s [%s]\n" % (sys.argv[0], "|".join(sorted(_ALLOWED))))
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown))
        sys.stderr.write("a mistyped mode flag would otherwise run the OTHER mode and exit 0.\n")
        sys.exit(64)
    _WANT_SELFTEST = bool({"--self-test", "--selftest"} & set(sys.argv[1:]))
    if _WANT_SELFTEST:
        sys.exit(self_test())
    code, msg = evaluate(MAKEFILE, ACK)
    print(msg)
    sys.exit(code)
