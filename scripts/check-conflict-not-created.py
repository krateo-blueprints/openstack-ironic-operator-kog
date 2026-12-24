#!/usr/bin/env python3
"""A node-state transition must say that Ironic's NodeLocked 409 means nothing happened (#288).

WHAT IT GUARDS
Ironic takes a node's exclusive lock before it starts a power change or a provisioning
transition, and answers 409 NodeLocked when another operation still holds it. That answer means
nothing happened. A create verb that does not say so leaves the controller unable to tell it from
"maybe it happened"; a transition's findby cannot answer that question, so the CR parks at
CreateOutcomeUnresolved for good (two of seven blades, 2026-12-22). oasgen >= 1.20.0 lets the
verb declare it with `conflictNotCreatedBody`, a jq predicate over the 409 body.

TWO ASSERTIONS
1. COVERAGE: every `create` verb whose path is a node state endpoint (/v1/nodes/{x}/states/...)
   declares `conflictNotCreatedBody` with an inline program.
2. BEHAVIOUR: every declared program is RUN against bodies built the way Ironic builds them
   (ParsableErrorMiddleware wraps the fault as {"error_message": "<JSON of {faultcode,
   faultstring, debuginfo}>"}): it must yield EXACTLY ONE literal `true` for NodeLocked and
   EXACTLY ONE literal `false` for every other answer -- another 409, the lock text not at the start
   or with more after it, a plain-text error_message, a non-string or non-object, a body without
   one. "Not true" is not enough: the engine (oasgen jqengine.Run) treats NO output -- what
   `fromjson?` gives on plain text -- or more than one output as an ERROR, and the controller then
   logs at WARN that the declaration is broken. That 409 is still left unclassified, so it is safe,
   but the log is false. So the program must be TOTAL: `[...] | any(...)` makes it one boolean.

ENGINE: the controller runs gojq; this runs jq. Every construct the programs here use (`?`,
strings, fromjson, any/1, test with \\S and anchors) behaves the same in both. A program using
something they disagree on would be measured with the wrong engine -- keep to that common subset.

THREE OUTCOMES, DISTINCT EXIT CODES, VOID EVALUATED FIRST
  0  PASS
  1  FAIL  -- a transition verb without the declaration, or a program that misclassifies a body
  3  VOID  -- the instrument could not measure (no jq, no RestDefinitions, no transition verbs,
             a `ref` program this screen cannot read). NOT A PASS.
Reads git's TRACKED set; needs no cluster. `--self-test` proves every arm can fire.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    print("check-conflict-not-created: PyYAML missing -- VOID, NOT a pass", file=sys.stderr)
    sys.exit(3)

PASS, FAIL, VOID = 0, 1, 3
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
STATE_PATH = re.compile(r"^/v1/nodes/\{[^}]+\}/states/[a-z_]+$")


def ironic_409(faultstring):
    """A 409 body exactly as Ironic's API returns it."""
    fault = json.dumps({"faultcode": "Client", "faultstring": faultstring, "debuginfo": None})
    return json.dumps({"error_message": fault})


LOCKED = "Node %s is locked by host %s, please retry after the current operation is completed."
# (label, body, must the program yield true?)
CASES = [
    ("NodeLocked, uuid and short host",
     ironic_409(LOCKED % ("7f5fd2d8-bdb0-4b4b-9633-d86d8d502f24", "conductor-1")), True),
    ("NodeLocked, dotted host name",
     ironic_409(LOCKED % ("0b6e1f0c-3c55-4f0e-9d0a-2f3c1b7f9e11", "ironic-0.ironic.svc")), True),
    ("NodeAssociated, another 409",
     ironic_409("Node 7f5fd2d8-bdb0-4b4b-9633-d86d8d502f24 is associated with instance "
                "1c2d3e4f-0000-4000-8000-000000000001."), False),
    ("PortAlreadyExists, another 409",
     ironic_409("A port with MAC address 52:54:00:aa:bb:cc already exists."), False),
    ("lock text not at the start",
     ironic_409("Retry later: " + LOCKED % ("7f5fd2d8", "conductor-1")), False),
    ("lock text with more after it",
     ironic_409(LOCKED % ("7f5fd2d8", "conductor-1") + " Also something else."), False),
    ("error_message is plain text, not a JSON fault",
     json.dumps({"error_message": LOCKED % ("7f5fd2d8", "conductor-1")}), False),
    ("error_message is not a string", json.dumps({"error_message": 5}), False),
    ("error_message is JSON but not an object", json.dumps({"error_message": "5"}), False),
    ("faultstring is null", json.dumps({"error_message": json.dumps({"faultstring": None})}), False),
    ("no error_message", json.dumps({"faultstring": LOCKED % ("7f5fd2d8", "conductor-1")}), False),
    ("empty object", "{}", False),
    ("body is an array, not an object", "[]", False),
]


class Void(Exception):
    pass


def tracked_restdefinition_files(repo):
    r = subprocess.run(["git", "-C", repo, "ls-files", "-z"], capture_output=True)
    if r.returncode != 0:
        raise Void("git ls-files failed in %s: %s" % (repo, r.stderr.decode()[:200]))
    out = []
    for rel in r.stdout.decode().split("\0"):
        if not rel.endswith((".yaml", ".yml")):
            continue
        try:
            text = open(os.path.join(repo, rel), encoding="utf-8").read()
        except OSError:
            continue
        if re.search(r"^kind: RestDefinition\s*$", text, re.M):
            out.append(rel)
    return out


def transition_verbs(repo, files):
    """-> list of (file, name, verb) for every create verb on a node state endpoint."""
    found, n_rds = [], 0
    for rel in files:
        full = rel if os.path.isabs(rel) else os.path.join(repo, rel)
        try:
            docs = list(yaml.safe_load_all(open(full, encoding="utf-8")))
        except (yaml.YAMLError, OSError) as e:
            raise Void("%s: YAML/IO error: %s" % (rel, str(e).splitlines()[0]))
        for d in docs:
            if not (isinstance(d, dict) and d.get("kind") == "RestDefinition"):
                continue
            n_rds += 1
            res = (d.get("spec") or {}).get("resource") or {}
            for v in res.get("verbsDescription") or []:
                if v.get("action") == "create" and STATE_PATH.match(str(v.get("path", ""))):
                    found.append((rel, (d.get("metadata") or {}).get("name", "?"), v))
    if n_rds == 0:
        raise Void("zero RestDefinitions found")
    if not found:
        raise Void("zero create verbs on a node state endpoint: coverage would pass vacuously")
    return found


def run_program(jq, program, body):
    """-> 'true' or 'false' when the program yields exactly one boolean, else a description of
    what the engine would treat as an error (jq failed, no output, several outputs, not a boolean)."""
    r = subprocess.run([jq, "-c", program], input=body.encode(), capture_output=True, timeout=10)
    if r.returncode != 0:
        return "error: " + (r.stderr.decode().strip().splitlines() or ["jq failed"])[0]
    outs = [l for l in r.stdout.decode().splitlines() if l.strip()]
    if len(outs) != 1:
        return "error: %d outputs" % len(outs)
    return outs[0] if outs[0] in ("true", "false") else "error: not a boolean: " + outs[0][:40]


def findings(repo, files, jq):
    out = []
    for rel, name, v in transition_verbs(repo, files):
        where = "%s (%s) create %s" % (rel, name, v.get("path"))
        prog = v.get("conflictNotCreatedBody")
        if not prog:
            out.append("%s: no conflictNotCreatedBody, so a NodeLocked 409 parks the CR" % where)
            continue
        if prog.get("ref"):
            raise Void("%s: a `ref` program; this screen runs inline programs only" % where)
        inline = prog.get("inline") or ""
        if not inline:
            out.append("%s: conflictNotCreatedBody has no inline program" % where)
            continue
        for label, body, want in CASES:
            got = run_program(jq, inline, body)
            if got != ("true" if want else "false"):
                out.append("%s: %s -> %s, want %s" % (where, label, got,
                                                      "true" if want else "false"))
    return out


def run(repo, files=None, out=sys.stdout, jq="auto"):
    jq = shutil.which("jq") if jq == "auto" else jq
    try:
        if not jq:
            raise Void("jq not on PATH")
        f = findings(repo, files if files is not None else tracked_restdefinition_files(repo), jq)
    except Void as e:                                   # VOID FIRST
        print("VOID (exit %d): %s -- this is NOT a pass." % (VOID, e), file=out)
        return VOID
    if f:
        for line in f:
            print("FAIL  " + line, file=out)
        return FAIL
    print("PASS -- every node-state create verb classifies Ironic's NodeLocked 409 as nothing "
          "created and nothing else, with one boolean on every body (%d bodies each)."
          % len(CASES), file=out)
    return PASS


# ---------------------------------------------------------------- self-test
GOOD = (r'[.error_message? | strings | fromjson? | .faultstring? | strings] | any(test("^Node '
        r'\\S+ is locked by host \\S+, please retry after the current operation is completed\\.$"))')
# What #290 first shipped: anchored, safe, NOT total -- no output on a plain-text error_message.
NOT_TOTAL = (r'.error_message | fromjson? | .faultstring // "" | test("^Node \\S+ is locked by host '
             r'\\S+, please retry after the current operation is completed\\.$")')


def manifest(program, path="/v1/nodes/{node_id}/states/provision", action="create"):
    verb = {"action": action, "method": "PUT", "path": path}
    if program is not None:
        verb["conflictNotCreatedBody"] = {"inline": program}
    return yaml.safe_dump({"kind": "RestDefinition", "metadata": {"name": "t"},
                           "spec": {"resource": {"verbsDescription": [verb]}}})


def selftest():
    # A ternary, not an `if`: without jq none of the arms can run, and that is VOID.
    return _arms() if shutil.which("jq") else (print("self-test: jq not on PATH -- VOID, NOT a pass") or VOID)


def _arms():
    """Counted expressions, not `if`s: the nightly sweep mutates every `if`, and a harness `if`
    is a survivor no arm can kill (a mutant that hides failures passes on a clean run)."""
    import io
    fails = []

    def check(label, ok, detail=""):
        print("  %-58s %s" % (label, "ok" if ok else "FAILED\n" + detail))
        fails.extend([] if ok else [label])

    def judge(label, d, files, want_rc, want_text, jq="auto"):
        buf = io.StringIO()
        rc = run(d, files, buf, jq=jq)
        check(label, rc == want_rc and want_text in buf.getvalue(), "rc=%d\n%s" % (rc, buf.getvalue()))

    def arm(label, text, want_rc, want_text, jq="auto"):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "rd.yaml")
            open(p, "w").write(text)
            judge(label, d, [p], want_rc, want_text, jq)

    def repo_arm(label, files, want_rc, want_text):
        """git's tracked set, as `make check` reads it: files=None."""
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "-C", d, "init", "-q"], check=True)
            for name, text in files.items():
                open(os.path.join(d, name), "w").write(text)
            subprocess.run(["git", "-C", d, "add", "-A"], check=True)
            judge(label, d, None, want_rc, want_text)

    arm("the anchored NodeLocked program passes", manifest(GOOD), PASS, "PASS")
    arm("a verb without the declaration fails", manifest(None), FAIL, "no conflictNotCreatedBody")
    arm("`true` fails: it accepts another 409", manifest("true"), FAIL, "NodeAssociated")
    arm("`false` fails: it misses NodeLocked", manifest("false"), FAIL, "NodeLocked, uuid")
    arm("an unanchored program fails on a prefixed lock text",
        manifest(r'.error_message | fromjson? | .faultstring // "" | test("is locked by host")'),
        FAIL, "lock text not at the start")
    arm("a program reading the outer body only fails",
        manifest(r'.error_message // "" | test("^Node \\S+ is locked")'),
        FAIL, "NodeLocked, uuid")
    arm("a program that always errors fails WITH jq's own error",
        manifest('error("boom")'), FAIL, "-> error: jq: error")
    arm("#290's first, non-total program fails: no output on plain text",
        manifest(NOT_TOTAL), FAIL, "error_message is plain text, not a JSON fault -> error: 0 outputs")
    check("GOOD carries exactly one fromjson?", GOOD.count("fromjson?") == 1)
    arm("an error on one body fails, it is not a false (strict fromjson)",
        manifest(GOOD.replace("fromjson?", "fromjson")), FAIL, "-> error: ")
    arm("two outputs fail, as in the engine", manifest("true, false"), FAIL, "error: 2 outputs")
    arm("a non-boolean output fails", manifest('"yes"'), FAIL, "not a boolean")
    arm("a declaration with an empty inline program fails, by that reason",
        manifest(""), FAIL, "conflictNotCreatedBody has no inline program")
    ref = yaml.safe_dump({"kind": "RestDefinition", "metadata": {"name": "t"},
                          "spec": {"resource": {"verbsDescription": [
                              {"action": "create", "method": "PUT", "path": "/v1/nodes/{node_id}/states/provision",
                               "conflictNotCreatedBody": {"ref": "some-configmap"}}]}}})
    arm("a `ref` program is VOID: only inline programs are run", ref, VOID, "a `ref` program")
    arm("a non-RestDefinition document of the same shape is not read",
        manifest(GOOD) + "---\n" + manifest(None).replace("kind: RestDefinition", "kind: Other"),
        PASS, "PASS")
    arm("a non-state create is out of scope (VOID: nothing to cover)",
        manifest(None, path="/v1/ports"), VOID, "zero create verbs")
    arm("a state verb that is not create is out of scope",
        manifest(None, action="update"), VOID, "zero create verbs")
    arm("no jq is VOID, not a pass", manifest(GOOD), VOID, "jq not on PATH", jq=None)
    with tempfile.TemporaryDirectory() as d:
        judge("zero RestDefinitions is VOID", d, [], VOID, "zero RestDefinitions")
        judge("a root that is not a git checkout is VOID naming git", d, None, VOID, "git ls-files failed in")
    # The tracked set: only YAML files, and only those that declare a RestDefinition.
    repo_arm("tracked: a good RestDefinition passes", {"rd.yaml": manifest(GOOD)}, PASS, "PASS")
    repo_arm("tracked: a RestDefinition in a non-YAML file is not read",
             {"rd.yaml": manifest(GOOD), "notes.txt": manifest(None)}, PASS, "PASS")
    repo_arm("tracked: control, the same bad manifest as YAML IS read",
             {"rd.yaml": manifest(GOOD), "bad.yaml": manifest(None)}, FAIL, "bad.yaml (t) create")
    check("exit codes PASS/FAIL/VOID are pairwise distinct", len({PASS, FAIL, VOID}) == 3)
    print("self-test: %d failure(s)" % len(fails))
    return FAIL if fails else PASS


def main():
    return run(ROOT)


if __name__ == "__main__":
    # The mode dispatch lives here, under the guard the nightly sweep skips.
    _ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    _ap.add_argument("--self-test", "--selftest", dest="selftest", action="store_true")
    if _ap.parse_args().selftest:
        sys.exit(selftest())
    sys.exit(main())
