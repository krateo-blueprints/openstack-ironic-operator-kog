#!/usr/bin/env python3
"""Screen an Ironic policy override (rule name -> oslo.policy check string).

An override is a flat mapping, supplied as `spec.componentValues.ironic.conf.policy` or as
a policy.yaml at /etc/ironic/policy.yaml. oslo.policy merges it over the in-code defaults,
so only listed rules change. EVERY realistic mistake in one fails SILENTLY, and three of
them read exactly like success:

  * a misspelled rule name registers a rule nobody consults: the default stays in force
    and nothing reports it (oslo.policy loads override names without validating them
    against the registered rules; policy.py only LOGS redundant ones);
  * a project NAME where a project ID belongs matches nothing, so the publisher is
    refused on every probe -- which is what perfect scoping looks like;
  * an EMPTY check string is TrueCheck, i.e. allow-everything. Read in oslo_policy/
    _parser.py `_parse_text_rule`: `if not rule: return TrueCheck()` ("Empty rule means
    always accept"), master as fetched 2026-12-02. The obvious reading is the opposite.
    A whitespace-only string is NOT empty to that test: it tokenises to nothing, the parse
    stack is empty, `result` raises, and the parser FAILS CLOSED (FalseCheck). Both are
    failures here; the messages say which is which.

Written without importing oslo.policy on purpose (the screen runs offline under -I).
Exit codes: 0 pass, 1 finding, 2 nothing checked (no files, empty or unparseable file --
deliberately NOT shared with 1), 64 usage.

Check 7 (system_scope:all) is decided PER CONJUNCTION, not per occurrence. The hazard is a
weak role at system scope: `role:member and system_scope:all` satisfies the first clause of
essentially every baremetal rule. `role:admin|manager|service and system_scope:all` is the
shipped default's own admin clause -- the thing that keeps the operator working -- so it is
a NOTE (visible, not silent), not a failure. `(role:member and project_id:X) or (role:admin
and system_scope:all)` passes: the system scope is in the admin branch.

Opt-out for check 7: a comment line `# policy-override: allow-system-scope` in the file.
It disarms check 7 for the WHOLE FILE, including against a genuinely dangerous
`role:member and system_scope:all` elsewhere in it, so it is the LAST RESORT, not the first:
the admin/system-scope clauses that used to need it no longer do.
"""
import difflib
import os
import re
import subprocess
import sys
import tempfile

import yaml

KINDS = ("role", "project_id", "system_scope", "rule", "is_admin", "domain_id", "user_id")
NAME_RE = re.compile(r"^baremetal(:[a-z0-9_]+)+$")
HEX_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SUBST_RE = re.compile(r"^%\([A-Za-z_][A-Za-z0-9_.]*\)s$")
OPT_OUT_RE = re.compile(r"^\s*#\s*policy-override:\s*allow-system-scope\s*$", re.M)
OPT_OUT = "# policy-override: allow-system-scope"

# HOW check 7 decides which roles are safe at system scope. It reads the STRUCTURE of the check
# string: the flat conjunction (a chain of `and`, nested parentheses flattened) that contains
# `system_scope:all`, and every `role:` atom anywhere in that conjunction's other operands
# (so `(role:admin or role:member) and system_scope:all` sees both roles). Ironic's role
# ladder is reader < member < manager < admin, with `service` a separate non-human role; its
# shipped defaults give admin, manager and service the owner-project and system clauses and
# give member and reader the narrow ones. So a role is STRONG iff it is admin, manager or
# service; EVERYTHING else (member, reader, and any role this screen has never heard of) is
# WEAK, because a role we cannot place is not one we can call safe, and the failure is silent.
# A conjunction with NO role atom (bare `system_scope:all`, or only `rule:` / `project_id:`)
# is also a failure: nothing in the string establishes who is admitted. `not (...)` subtrees
# are skipped -- negation narrows. Role names are compared case-insensitively, as oslo does.
STRONG_ROLES = frozenset(("admin", "manager", "service"))

# PROVENANCE of this list. 122 names, taken from the quoted 'baremetal:...' strings in Ironic
# MASTER's ironic/common/policy.py, fetched 2026-12-02. It is MASTER, not the build running in
# our lab: `ironic.common.policy.list_policies()` inside the lab's API pod reported 133 rules
# on 2026-11-28. The two numbers are not in conflict (list_policies() can include base rules
# and aliases not written as separate RuleDefault entries, and the lab is not master), but the
# gap is real. Same coordinate caveat for the oslo.policy claim in the module docstring: it
# cites oslo.policy MASTER as fetched on that date, not the version Ironic ships.
# A name that PASSES the shape test but is a near-miss of one of these is a typo: shape alone
# cannot see `update_extr`. A name far from every entry is a NOTE, not a failure.
#
# KNOWN FALSE-POSITIVE MODE: a VALID rule name that is ABSENT from this list but within one
# edit of a listed name is reported as a FAILURE ("one edit from ..."). If you hit that, it is
# a property of this list, not of your file: check the name against list_policies() on the
# Ironic you actually run and, if it is real, add it here.
KNOWN_RULES = frozenset((
    'baremetal:allocation:create', 'baremetal:allocation:create_pre_rbac',
    'baremetal:allocation:create_restricted', 'baremetal:allocation:delete',
    'baremetal:allocation:get', 'baremetal:allocation:list', 'baremetal:allocation:list_all',
    'baremetal:allocation:update', 'baremetal:chassis:create', 'baremetal:chassis:delete',
    'baremetal:chassis:get', 'baremetal:chassis:update', 'baremetal:conductor:get',
    'baremetal:deploy_template:create', 'baremetal:deploy_template:delete',
    'baremetal:deploy_template:get', 'baremetal:deploy_template:update', 'baremetal:driver:get',
    'baremetal:driver:get_properties', 'baremetal:driver:get_raid_logical_disk_properties',
    'baremetal:driver:ipa_continue_inspection', 'baremetal:driver:ipa_lookup',
    'baremetal:driver:vendor_passthru', 'baremetal:events:post',
    'baremetal:inspection_rule:create', 'baremetal:inspection_rule:delete',
    'baremetal:inspection_rule:get', 'baremetal:inspection_rule:list_all',
    'baremetal:inspection_rule:update', 'baremetal:node:bios:get',
    'baremetal:node:clear_maintenance', 'baremetal:node:create',
    'baremetal:node:create:self_owned_node', 'baremetal:node:delete',
    'baremetal:node:delete:self_owned_node', 'baremetal:node:disable_cleaning',
    'baremetal:node:firmware:get', 'baremetal:node:get', 'baremetal:node:get_boot_device',
    'baremetal:node:get_console', 'baremetal:node:get_indicator_state',
    'baremetal:node:get_states', 'baremetal:node:get:driver_info',
    'baremetal:node:get:driver_internal_info', 'baremetal:node:get:filter_threshold',
    'baremetal:node:get:last_error', 'baremetal:node:get:reservation',
    'baremetal:node:history:get', 'baremetal:node:inject_nmi', 'baremetal:node:inventory:get',
    'baremetal:node:ipa_heartbeat', 'baremetal:node:list', 'baremetal:node:list_all',
    'baremetal:node:set_boot_device', 'baremetal:node:set_boot_mode',
    'baremetal:node:set_console_state', 'baremetal:node:set_indicator_state',
    'baremetal:node:set_maintenance', 'baremetal:node:set_power_state',
    'baremetal:node:set_provision_state', 'baremetal:node:set_provision_state:clean_steps',
    'baremetal:node:set_provision_state:service_steps', 'baremetal:node:set_raid_state',
    'baremetal:node:set_secure_boot', 'baremetal:node:traits:delete',
    'baremetal:node:traits:list', 'baremetal:node:traits:set', 'baremetal:node:update',
    'baremetal:node:update_extra', 'baremetal:node:update_instance_info',
    'baremetal:node:update_owner_provisioned', 'baremetal:node:update:chassis_uuid',
    'baremetal:node:update:conductor_group', 'baremetal:node:update:disable_power_off',
    'baremetal:node:update:driver_info', 'baremetal:node:update:driver_interfaces',
    'baremetal:node:update:instance_uuid', 'baremetal:node:update:lessee',
    'baremetal:node:update:name', 'baremetal:node:update:network_data',
    'baremetal:node:update:owner', 'baremetal:node:update:parent_node',
    'baremetal:node:update:properties', 'baremetal:node:update:retired',
    'baremetal:node:update:shard', 'baremetal:node:validate', 'baremetal:node:vendor_passthru',
    'baremetal:node:vif:attach', 'baremetal:node:vif:detach', 'baremetal:node:vif:list',
    'baremetal:node:vmedia:attach', 'baremetal:node:vmedia:detach', 'baremetal:node:vmedia:get',
    'baremetal:port:create', 'baremetal:port:delete', 'baremetal:port:get',
    'baremetal:port:list', 'baremetal:port:list_all', 'baremetal:port:update',
    'baremetal:portgroup:create', 'baremetal:portgroup:delete', 'baremetal:portgroup:get',
    'baremetal:portgroup:list', 'baremetal:portgroup:list_all', 'baremetal:portgroup:update',
    'baremetal:runbook:create', 'baremetal:runbook:delete', 'baremetal:runbook:get',
    'baremetal:runbook:list', 'baremetal:runbook:list_all', 'baremetal:runbook:update',
    'baremetal:runbook:update:owner', 'baremetal:runbook:update:public',
    'baremetal:runbook:use', 'baremetal:shards:get', 'baremetal:volume:create',
    'baremetal:volume:delete', 'baremetal:volume:get', 'baremetal:volume:list',
    'baremetal:volume:list_all', 'baremetal:volume:update',
    'baremetal:volume:view_target_properties'
))


class ParseError(Exception):
    pass


def tokenize(text):
    """Whitespace split, then peel leading '(' and trailing ')' per token, as oslo does."""
    out = []
    for tok in text.split():
        lead = len(tok) - len(tok.lstrip("("))
        out.extend("(" * lead)
        core = tok[lead:]
        trail = len(core) - len(core.rstrip(")"))
        core = core[: len(core) - trail]
        if core:
            out.append(core)
        out.extend(")" * trail)
    return out


def parse(text):
    """Return (atoms, tree). atoms: the (kind, value) operands. tree: ("atom", kind, value),
    ("and", [nodes]), ("or", [nodes]) or ("not", node). Raises ParseError naming the token."""
    toks = tokenize(text)
    pos = [0]
    atoms = []

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def take():
        t = peek()
        pos[0] += 1
        return t

    def expr(after):
        kids = [term(after)]
        while peek() is not None and peek().lower() == "or":
            take()
            kids.append(term("or"))
        return kids[0] if len(kids) == 1 else ("or", kids)

    def term(after):
        kids = [factor(after)]
        while peek() is not None and peek().lower() == "and":
            take()
            kids.append(factor("and"))
        return kids[0] if len(kids) == 1 else ("and", kids)

    def factor(after):
        t = take()
        if t is None:
            raise ParseError(f"dangling operator: the expression ends after '{after}' with no operand")
        if t == "(":
            if peek() == ")":
                raise ParseError("empty parenthesised group '()'")
            node = expr("(")
            if take() != ")":
                raise ParseError("unbalanced parentheses: a '(' is never closed")
            return node
        if t == ")":
            raise ParseError(f"unbalanced parentheses: ')' after '{after}' with no matching '('")
        if t.lower() == "not":
            return ("not", factor("not"))
        if t.lower() in ("and", "or"):
            raise ParseError(f"dangling operator: '{t}' where an operand was expected (after '{after}')")
        if t in ("@", "!"):
            atoms.append((t, after))  # value slot carries the operator it followed
            return ("atom", t, after)
        kind, sep, val = t.partition(":")
        if not sep:
            raise ParseError(f"token '{t}' is not an operand (no 'kind:' prefix)")
        if kind not in KINDS:
            raise ParseError(f"unknown operand kind '{kind}' in token '{t}' (known: {', '.join(KINDS)})")
        if not val:
            raise ParseError(f"operand '{t}' has an empty value")
        atoms.append((kind, val))
        return ("atom", kind, val)

    if not toks:
        raise ParseError("no tokens")
    tree = expr("start")
    leftover = peek()
    if leftover is not None:
        if leftover == ")":
            raise ParseError("unbalanced parentheses: ')' with no matching '('")
        raise ParseError(f"two operands with no operator between them: '{toks[pos[0] - 1]}' then '{leftover}'")
    return atoms, tree


def _roles_in(node):
    """Every role: value under node, skipping `not` subtrees (negation narrows)."""
    if node[0] == "atom":
        return [node[2].lower()] if node[1] == "role" else []
    if node[0] == "not":
        return []
    return [r for kid in node[1] for r in _roles_in(kid)]


def system_scope_hits(node):
    """Return one list of roles per `system_scope:all` occurrence: the roles in the flat
    conjunction that contains it ([] when it stands alone or beside no role)."""
    hits = []

    def is_ss(n):
        return n[0] == "atom" and n[1] == "system_scope" and n[2] == "all"

    def flatten(n):
        return [m for kid in n[1] for m in flatten(kid)] if n[0] == "and" else [n]

    def walk(n):
        if n[0] == "not":
            return  # negation narrows: `not system_scope:all` is not a widening
        if n[0] == "atom":
            if is_ss(n):
                hits.append([])
            return
        if n[0] == "and":
            ops = flatten(n)
            for i, op in enumerate(ops):
                if is_ss(op):
                    hits.append([r for j, o in enumerate(ops) if j != i for r in _roles_in(o)])
                else:
                    walk(op)
            return
        for kid in n[1]:
            walk(kid)

    walk(node)
    return hits


def check_rule(name, value, opted_out):
    """Return (failures, notes) for one rule."""
    fails, notes = [], []
    if not NAME_RE.match(name):
        fails.append(
            f"rule name '{name}' does not look like an Ironic policy name (lowercase, colon-separated, "
            f"starting 'baremetal:'). oslo.policy would ignore it SILENTLY rather than reject it -- the "
            f"default would stay in force -- so this screen is the only thing that can catch it")
    elif name not in KNOWN_RULES:
        near = difflib.get_close_matches(name, sorted(KNOWN_RULES), n=1, cutoff=0.85)
        if near:
            fails.append(
                f"rule name '{name}' is not a rule Ironic registers but is one edit from '{near[0]}'. "
                f"oslo.policy would ignore the misspelling SILENTLY rather than reject it -- the default "
                f"would stay in force")
        else:
            notes.append(f"rule name '{name}' is not in the screen's list of Ironic rules (read 2026-12-02); "
                         f"if it is a misspelling oslo.policy ignores it SILENTLY")
    if value is None:
        fails.append(f"'{name}' is null (a key with no value); that is not a check string and is not "
                     f"guaranteed to deny. Write '!' if deny-all is meant")
        return fails, notes
    if not isinstance(value, str):
        fails.append(f"'{name}' value is a {type(value).__name__} ({value!r}), not a string")
        return fails, notes
    stripped = value.strip()
    if value == "":
        fails.append(f"'{name}' is the EMPTY string: oslo.policy reads an empty check as allow-everything "
                     f"(TrueCheck), the opposite of 'no rule, so nothing permitted'. Write '!' to deny")
        return fails, notes
    if not stripped:
        fails.append(f"'{name}' is whitespace-only: not a valid rule. oslo.policy reads the EMPTY string as "
                     f"allow-everything; this parses to nothing and fails closed (deny) by accident -- "
                     f"either way it is wrong. Write '!' to deny")
        return fails, notes
    if stripped == "@":
        fails.append(f"'{name}' is a bare '@', which allows everyone unconditionally")
        return fails, notes
    if stripped == "!":
        notes.append(f"'{name}' is '!': a DELIBERATE DENY-ALL (nobody can do this) -- confirm that is intended")
        return fails, notes
    try:
        atoms, tree = parse(value)
    except ParseError as e:
        fails.append(f"'{name}': check string does not parse: {e}")
        return fails, notes
    for kind, val in atoms:
        if kind == "@":
            where = {"start": "at the start of the check string", "(": "right after '('"}.get(
                val, f"after '{val}'")
            fails.append(
                f"'{name}': an '@' operand appears {where}. '@' is always true: 'X or @' makes the WHOLE "
                f"rule allow-everyone (it reads as though it has a condition, which is why it is the "
                f"dangerous shape), while 'X and @' is merely redundant. Neither belongs in a narrowing "
                f"override, so any '@' is a failure; remove it")
        if kind == "project_id" and not (HEX_ID_RE.match(val) or SUBST_RE.match(val)):
            hint = ""
            if re.fullmatch(r"[0-9a-fA-F]+", val):
                hint = " (it is hex, but not 32 characters, or not lowercase)"
            fails.append(
                f"'{name}': project_id:{val} is neither a 32-character lowercase hex project ID nor a "
                f"%(...)s substitution{hint}. Ironic compares against the project ID; a project NAME "
                f"matches nothing, and the symptom -- the publisher refused on every probe -- reads as "
                f"correct scoping")
    strong_seen = set()
    for roles in system_scope_hits(tree):
        weak = sorted({r for r in roles if r not in STRONG_ROLES})
        if weak or not roles:
            who = (f"the role(s) {', '.join(weak)}, which are weaker than admin" if weak
                   else "no role at all, so nothing in the string says who is admitted")
            if opted_out:
                notes.append(f"'{name}': system_scope:all with {who} is ALLOWED only by the file-wide "
                             f"'{OPT_OUT}' line, which disarms check 7 for every rule in this file")
            else:
                fails.append(
                    f"'{name}': system_scope:all WIDENS rather than narrows -- at system scope a role "
                    f"satisfies the first clause of essentially every baremetal rule, so this grants far "
                    f"more than it appears to. Here it is conjoined with {who}. If that is really meant, "
                    f"add the line '{OPT_OUT}' to the file; that line disarms this check for the WHOLE "
                    f"file, so use it as a last resort")
        else:
            strong_seen.update(roles)
    if strong_seen:
        notes.append(f"'{name}': grants at system scope to {', '.join(sorted(strong_seen))} only "
                     f"(admin-level, not a failure: the shipped default's own clause, which keeps the "
                     f"operator working) -- confirm that is meant")
    return fails, notes


class _Loader(yaml.SafeLoader):
    """SafeLoader that records duplicate mapping keys (safe_load keeps only the last)."""
    dups = None


def _construct(loader, node):
    seen = set()
    if loader.dups is None:
        loader.dups = []
    for k, _ in node.value:
        key = loader.construct_object(k, deep=True)
        try:
            if key in seen:
                loader.dups.append(key)
            seen.add(key)
        except TypeError:
            pass
    return yaml.SafeLoader.construct_mapping(loader, node, deep=True)


_Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct)


def check_file(path):
    """Return (status, rules, fails, notes); status 'ok' or 'void' (void: notes hold the reason)."""
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        return "void", 0, [], [f"{path}: unreadable: {e}"]
    loader = _Loader(text)
    try:
        doc = loader.get_single_data()
    except yaml.YAMLError as e:
        return "void", 0, [], [f"{path}: not parseable as YAML: {str(e).splitlines()[0]}"]
    finally:
        loader.dispose()
    if doc is None or doc == {}:
        return "void", 0, [], [f"{path}: empty (no rules), so nothing was checked"]
    if not isinstance(doc, dict):
        kind = "a list" if isinstance(doc, list) else f"a {type(doc).__name__}"
        return "ok", 0, [f"{path}: top level is {kind}, not a mapping of rule name to check string"], []
    fails, notes = [], []
    for d in loader.dups or []:
        fails.append(f"{path}: duplicate key '{d}': YAML keeps only the LAST, silently dropping the earlier rule")
    opted_out = bool(OPT_OUT_RE.search(text))
    for k, v in doc.items():
        if not isinstance(k, str):
            fails.append(f"{path}: key {k!r} is a {type(k).__name__}, not a string")
            continue
        if isinstance(v, dict):
            fails.append(f"{path}: '{k}' is a nested mapping, not a check string")
            continue
        f_, n_ = check_rule(k, v, opted_out)
        fails += [f"{path}: {m}" for m in f_]
        notes += [f"{path}: {m}" for m in n_]
    return "ok", len(doc), fails, notes


def run(paths):
    if not paths:
        print("VOID -- no files given, so nothing was checked")
        return 2
    nfiles = nrules = 0
    all_fails, all_notes, voids = [], [], []
    for p in paths:
        status, n, fails, notes = check_file(p)
        if status == "void":
            voids += notes
            continue
        nfiles += 1
        nrules += n
        all_fails += fails
        all_notes += notes
    for m in all_notes:
        print(f"  NOTE  {m}")
    for m in voids:
        print(f"  VOID  {m}")
    for m in all_fails:
        print(f"  FAIL  {m}")
    tally = f"{nfiles} file(s), {nrules} rule(s) checked"
    if all_fails:
        print(f"FAIL -- {tally}; {len(all_fails)} problem(s)")
        return 1
    if voids or nrules == 0:
        print(f"VOID -- {tally}; {len(voids)} file(s) could not be checked")
        return 2
    print(f"PASS -- {tally}")
    return 0


GOOD_ID = "3f2a9c41d8e7406b9a15c0d2e4f6a8b1"
GOOD = f'"baremetal:node:update_extra": "role:member and project_id:{GOOD_ID}"\n'


def self_test():
    asserts = 0
    failed = []
    here = os.path.abspath(__file__)

    def sh(content, args=None):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            if content is not None:
                for i, c in enumerate([content] if isinstance(content, str) else content):
                    p = os.path.join(d, f"p{i}.yaml")
                    with open(p, "w") as f:
                        f.write(c)
                    paths.append(p)
            r = subprocess.run([sys.executable, "-I", here] + (paths if args is None else args),
                               capture_output=True, text=True)
            return r.returncode, r.stdout

    def expect(label, content, rc, *needles, absent=(), args=None, lines=()):
        """lines: (prefix, needle, count) -- exactly `count` output lines that start with
        `prefix` (after indentation) AND contain `needle`. This is what lets a case say 'the FAIL
        names this rule and NOT that one' when a NOTE line may legitimately name the other."""
        nonlocal asserts
        got_rc, out = sh(content, args)
        checks = [(got_rc == rc, f"exit {got_rc}, want {rc}")]
        checks += [(n in out, f"message lacks {n!r}") for n in needles]
        checks += [(n not in out, f"message wrongly contains {n!r}") for n in absent]
        for prefix, needle, count in lines:
            got = sum(1 for ln in out.splitlines() if ln.strip().startswith(prefix) and needle in ln)
            checks.append((got == count, f"{got} {prefix} line(s) containing {needle!r}, want {count}"))
        bad = []
        for ok, why in checks:
            asserts += 1
            if not ok:
                bad.append(why)
        print(f"  {label:<66} {'ok' if not bad else 'FAILED'}")
        if bad:
            failed.append(label)
            print(f"      {bad}\n      output: {out.strip()}")

    expect("intended rule, real-looking 32-hex ID -> PASS", GOOD, 0, "PASS -- 1 file(s), 1 rule(s) checked")
    expect("substitution %(node.owner)s accepted",
           '"baremetal:node:update_extra": "role:member and project_id:%(node.owner)s"\n', 0, "PASS")
    expect("1 list at top level", "- a\n- b\n", 1, "top level is a list")
    expect("1 nested mapping value", '"baremetal:node:get":\n  x: y\n', 1, "nested mapping")
    expect("1 non-string value", '"baremetal:node:get": 5\n', 1, "int (5)")
    expect("1 null value", '"baremetal:node:get":\n', 1, "null (a key with no value)")
    expect("1 non-string key", '1: "role:member"\n', 1, "is a int, not a string")
    expect("1 duplicate key", GOOD + GOOD, 1, "duplicate key")
    expect("2 misspelled rule name", '"baremetal:node:update_extr": "role:member"\n', 1,
           "one edit from 'baremetal:node:update_extra'", "ignore the misspelling SILENTLY rather than reject it")
    expect("2 unregistered name far from any rule is a NOTE, not a failure",
           '"baremetal:node:zzz_future_rule": "role:member"\n', 0, "NOTE", "not in the screen's list", "PASS")
    expect("2 name without baremetal: prefix", '"node:update_extra": "role:member"\n', 1,
           "does not look like an Ironic policy name", "ignore it SILENTLY rather than reject it")
    expect("2 uppercase / single segment", '"Baremetal": "role:member"\n', 1,
           "does not look like an Ironic policy name")
    expect("3 unbalanced: unclosed (", '"baremetal:node:get": "(role:member and role:reader"\n', 1,
           "a '(' is never closed")
    expect("3 unbalanced: leading )", '"baremetal:node:get": ") role:member"\n', 1,
           "after 'start' with no matching '('")
    expect("3 token with no kind: prefix", '"baremetal:node:get": "admin"\n', 1, "is not an operand")
    expect("3 operand with an empty value", '"baremetal:node:get": "role:"\n', 1, "has an empty value")
    expect("3 unbalanced: stray )", '"baremetal:node:get": "role:member)"\n', 1, "')' with no matching '('")
    expect("3 dangling trailing operator", '"baremetal:node:get": "role:member and"\n', 1, "ends after 'and'")
    expect("3 dangling leading operator", '"baremetal:node:get": "or role:member"\n', 1,
           "'or' where an operand was expected")
    expect("3 unknown operand kind", '"baremetal:node:get": "grup:admins"\n', 1, "unknown operand kind 'grup'")
    expect("3 empty parenthesised group", '"baremetal:node:get": "role:member and ()"\n', 1,
           "empty parenthesised group")
    expect("3 two operands, no operator", '"baremetal:node:get": "role:member role:reader"\n', 1,
           "no operator between them")
    expect("3 nested parens + not parse fine",
           '"baremetal:node:get": "not (role:a or (role:b and rule:c))"\n', 0, "PASS")
    expect("4 empty string is allow-everything", '"baremetal:node:get": ""\n', 1,
           "is the EMPTY string", "allow-everything", absent=("whitespace-only",))
    expect("4 whitespace-only", '"baremetal:node:get": "   "\n', 1, "whitespace-only")
    expect("5 bare @", '"baremetal:node:get": "@"\n', 1, "bare '@'", "allows everyone")
    expect("5 'X or @' is allow-all", '"baremetal:node:get": "role:member or @"\n', 1,
           "appears after 'or'", "makes the WHOLE rule allow-everyone", "merely redundant")
    expect("5 'X and @' is redundant but still a failure", '"baremetal:node:get": "role:member and @"\n', 1,
           "appears after 'and'", "merely redundant")
    expect("5 '(X and project_id:ID) or @' is caught",
           f'"baremetal:node:update_extra": "(role:member and project_id:{GOOD_ID}) or @"\n', 1,
           "appears after 'or'", "makes the WHOLE rule allow-everyone")
    expect("5 '@' at the start is located", '"baremetal:node:get": "@ and role:member"\n', 1,
           "at the start of the check string")
    expect("5 'not @' is caught", '"baremetal:node:get": "role:member and not @"\n', 1, "appears after 'not'")
    expect("5 bare ! passes but is reported", '"baremetal:node:get": "!"\n', 0, "DELIBERATE DENY-ALL", "PASS")
    expect("6 project NAME instead of ID",
           '"baremetal:node:update_extra": "role:member and project_id:ironic-publishers"\n', 1,
           "project_id:ironic-publishers", "project NAME", "matches nothing", "refused on every probe")
    expect("6 uppercase hex ID", f'"baremetal:node:update_extra": "project_id:{GOOD_ID.upper()}"\n', 1,
           f"project_id:{GOOD_ID.upper()} is neither", "it is hex, but not 32 characters, or not lowercase")
    expect("6 31-char hex ID", f'"baremetal:node:update_extra": "project_id:{GOOD_ID[:-1]}"\n', 1,
           f"project_id:{GOOD_ID[:-1]} is neither", "it is hex, but not 32 characters, or not lowercase")
    expect("7 system_scope:all widens",
           '"baremetal:node:update_extra": "role:member and system_scope:all"\n', 1, "WIDENS", OPT_OUT)
    expect("7 system_scope:all with the opt-out marker -> PASS",
           OPT_OUT + '\n"baremetal:node:update_extra": "role:member and system_scope:all"\n', 0, "PASS",
           "ALLOWED only by the file-wide", absent=("FAIL",))
    # --- check 7, decided per conjunction -------------------------------------------------
    # The shape the lab actually needs: the shipped default minus its `role:member` clause.
    ADMIN_SS = ("(role:admin and system_scope:all) or (role:service and system_scope:all) "
                "or (role:admin and project_id:%(node.owner)s) or (role:manager and project_id:%(node.owner)s)")
    THREE = "".join(f'"baremetal:node:{r}": "{ADMIN_SS}"\n'
                    for r in ("set_power_state", "set_provision_state", "update_instance_info"))
    expect("7 three-rule override (admin/service at system scope) -> PASS, a NOTE per rule", THREE, 0,
           "PASS -- 1 file(s), 3 rule(s) checked", absent=("FAIL", "WIDENS"),
           lines=[("NOTE", "grants at system scope to admin, service only", 3),
                  ("NOTE", "'baremetal:node:set_power_state'", 1),
                  ("NOTE", "'baremetal:node:set_provision_state'", 1),
                  ("NOTE", "'baremetal:node:update_instance_info'", 1)])
    expect("7 member and system_scope:all still FAILS, with the original wording",
           '"baremetal:node:set_power_state": "role:member and system_scope:all"\n', 1,
           "system_scope:all WIDENS rather than narrows",
           "at system scope a role satisfies the first clause of essentially every baremetal rule",
           "the role(s) member, which are weaker than admin", OPT_OUT, "disarms this check for the WHOLE file",
           lines=[("FAIL", "'baremetal:node:set_power_state'", 1)], absent=("grants at system scope",))
    expect("7 reader and system_scope:all FAILS",
           '"baremetal:node:get": "role:reader and system_scope:all"\n', 1,
           "the role(s) reader, which are weaker than admin", lines=[("FAIL", "'baremetal:node:get'", 1)])
    expect("7 system scope in the admin BRANCH of an or -> PASS",
           f'"baremetal:node:set_power_state": "(role:member and project_id:{GOOD_ID}) or '
           f'(role:admin and system_scope:all)"\n', 0, "PASS", "grants at system scope to admin only",
           absent=("FAIL", "WIDENS", "member"))
    expect("7 the same or-branches the other way round -> FAIL (member holds the system scope)",
           f'"baremetal:node:set_power_state": "(role:admin and project_id:{GOOD_ID}) or '
           f'(role:member and system_scope:all)"\n', 1, "the role(s) member, which are weaker than admin",
           absent=("grants at system scope",))
    # The case the coarse, file-wide opt-out could not express.
    expect("7 BOTH a benign admin rule and a member rule: FAIL names ONLY the member one",
           '"baremetal:node:set_power_state": "(role:admin and system_scope:all) or (role:service and system_scope:all)"\n'
           '"baremetal:node:set_provision_state": "role:member and system_scope:all"\n', 1,
           "2 rule(s) checked", "1 problem(s)", "the role(s) member, which are weaker than admin",
           lines=[("FAIL", "'baremetal:node:set_provision_state'", 1),
                  ("FAIL", "'baremetal:node:set_power_state'", 0),
                  ("NOTE", "'baremetal:node:set_power_state'", 1),
                  ("NOTE", "'baremetal:node:set_provision_state'", 0)])
    expect("7 or-group of roles beside system scope: the weak one is seen",
           '"baremetal:node:get": "(role:admin or role:member) and system_scope:all"\n', 1,
           "the role(s) member, which are weaker than admin")
    expect("7 nested and: member outside the parentheses still conjoins with system scope",
           '"baremetal:node:get": "role:member and (role:admin and system_scope:all)"\n', 1,
           "the role(s) member, which are weaker than admin")
    expect("7 admin and member in one conjunction: FAIL (member is there)",
           '"baremetal:node:get": "role:admin and role:member and system_scope:all"\n', 1,
           "the role(s) member, which are weaker than admin")
    expect("7 an unknown role is WEAK until placed",
           '"baremetal:node:get": "role:auditor and system_scope:all"\n', 1,
           "the role(s) auditor, which are weaker than admin")
    expect("7 bare system_scope:all (no role) FAILS, and says so",
           '"baremetal:node:get": "system_scope:all"\n', 1,
           "conjoined with no role at all", lines=[("FAIL", "'baremetal:node:get'", 1)])
    expect("7 `rule:` beside system scope names no role -> FAIL",
           '"baremetal:node:get": "rule:service_role and system_scope:all"\n', 1,
           "conjoined with no role at all")
    expect("7 role names compare case-insensitively (Admin is strong)",
           '"baremetal:node:get": "role:Admin and system_scope:all"\n', 0, "PASS", "grants at system scope to admin only",
           absent=("WIDENS", "FAIL"))
    expect("7 negated system scope is a narrowing, not a failure",
           '"baremetal:node:get": "role:member and not system_scope:all"\n', 0, "PASS", absent=("WIDENS", "grants at system scope"))
    expect("7 opt-out silences a weak hit but a NOTE says the whole file is disarmed",
           OPT_OUT + '\n"baremetal:node:update_extra": "role:member and system_scope:all"\n', 0, "PASS",
           "ALLOWED only by the file-wide", "disarms check 7 for every rule in this file", absent=("FAIL",))
    expect("exit 2, not 1: empty file", "", 2, "empty (no rules)", absent=("FAIL",))
    expect("exit 2, not 1: comment-only file", "# nothing\n", 2, "empty (no rules)", absent=("FAIL",))
    expect("exit 2: a good file plus an empty one is NOT a pass", [GOOD, ""], 2, "empty (no rules)",
           "1 file(s), 1 rule(s) checked", absent=("PASS --", "FAIL"))
    expect("exit 1 beats exit 2: a bad file plus an empty one", ['"baremetal:node:get": "@"\n', ""], 1,
           "bare '@'", "empty (no rules)")
    expect("exit 2, not 1: malformed YAML", "a: [unclosed\n", 2, "not parseable as YAML", absent=("FAIL",))
    expect("exit 2, not 1: no files", None, 2, "no files given", absent=("FAIL",))
    expect("exit 2, not 1: missing file", None, 2, "unreadable", absent=("FAIL",),
           args=["/nonexistent/policy.yaml"])
    expect("exit 64: unknown flag is a usage error, not a run", None, 64, args=["--selftst"])
    print(f"selftest: {asserts} assertions, {len(failed)} failure(s)")
    return 1 if failed else 0


def main(argv):
    # Takes positional FILE arguments, so it cannot refuse unknown args wholesale: it refuses
    # anything flag-shaped instead (`--` or a single `-`), so a mistyped mode flag is a usage
    # error rather than a file name that "was not readable" (exit 2, which reads as VOID).
    _MODES = ("--selftest", "--self-test")
    flags = [a for a in argv if a.startswith("--") or a.startswith("-")]
    if flags:
        if len(argv) == 1 and argv[0] in _MODES:
            rc = self_test()
            if rc == 0:
                print("  self-test: OK (the screen demonstrably still fails on bad input)")
            return rc
        sys.stderr.write("usage: check-ironic-policy-override.py FILE.yaml [FILE.yaml ...] | --self-test\n")
        sys.stderr.write(f"refusing unrecognised argument(s): {' '.join(flags)}\n")
        return 64
    return run(argv)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
