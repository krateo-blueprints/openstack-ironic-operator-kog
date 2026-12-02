#!/usr/bin/env python3
"""Screen: a kind that exposes a settable spec field must have a way to APPLY an edit to it.

THE DEFECT. A KOG RestDefinition declares verbs. A kind with settable spec properties and
NO `update` verb has nothing to call when a user edits one of them on a live CR, so the edit
changes nothing -- and the CR keeps reading healthy, because from the controller's side
nothing is wrong. Ironic would accept the edit; the repo simply never sends it.

WHY NOW. oasgen-provider 1.8.2 fixed an internal `covered()` predicate so that, under the
default `fullSpec` compare scope, the conditions SpecChangeNoUpdateVerb and
SpecChangeOutsideCompareScope can fire where they previously could not fire at all (the
maintainers' words: "compositions that read healthy may start reading failed, because they
always were"). The lab runs 0.99.0, far below that, so nothing breaks today. The defect is
real now and merely invisible; the upgrade would make it loud. RECORDED, NOT ACTED ON.

WHAT IT DOES, per manifests/restdefinition-*.yaml:

  1. UPDATE PATH. The kind has one iff `verbsDescription` contains `action: update`. That is
     the only way this repo expresses it. Looked for and NOT counted: a `create` whose
     method is PUT (NodePower's create and update are both `PUT .../states/power`, but it
     ALSO declares `update`; a create alone fires once, on a CR that does not yet exist),
     and any non-standard action name (reported, never treated as an update).
  2. SPEC PROPERTIES. oasPath is `configmap://<ns>/<configmap>/<key>`, which names no file.
     The configmap -> file mapping is read from scripts/create-ironic-oas-configmap.sh, the
     one place that puts the file on disk into the cluster. A pair it does not map is VOID.
     The spec is built from the CREATE verb's request body (the repo's own measurement,
     restdefinition-port.yaml: "oasgen builds the spec from the *Create* schema"): its
     top-level properties, following $ref and allOf/anyOf/oneOf. A dangling $ref, a missing
     file, a missing create verb or a missing operation is VOID, never a pass.
  3. IDENTITY IS NOT A FIELD TO EDIT. Excluded, and each exclusion is a rule, not a name list:
       * every entry of `resource.identifiers` (how the CR finds its resource: an edit
         there is a DIFFERENT resource, not an update);
       * every `{param}` in any verb's path (the address of the resource);
       * every spec.X a fieldMapping reads into a path param (`uuid <- spec.name` makes
         `name` the address, whatever `identifiers` says);
       * `resource.excludedSpecFields`, and properties the schema marks `readOnly`
         (nothing can set them).
     Everything left is a SETTABLE property. Query parameters are NOT counted: this screen
     asks about body fields, and says so rather than guessing at oasgen's query handling.
  4. FAIL when a kind has >= 1 settable property and no update path, unless allowlisted.

ALLOWLIST: scripts/spec-field-update-allowlist.yaml. One entry per kind: manifest, kind,
a REASON, and the SHAPE it was allowlisted at (`update: false` + the settable property
list). If the live shape no longer equals the recorded one -- the kind gained an update
action, gained or lost a property, was renamed, or its manifest is gone -- the entry is
STALE and that is a finding. An allowlist that keeps passing after the thing it describes
changed is the failure mode this exists to prevent.

ENTRY STATUS. `status: deliberate` is a design decision (needs a reason). `status:
known_defect` is NOT one: it records a defect that is tracked and not yet fixed, must name an
`issue` (#N), and its reason must say that the entry is a pointer and deleting it is not the
fix. A known_defect passes the exit code but is NEVER silent: every run prints one NOTE line
per kind (kind, issue, field count), and the verdict line counts deliberate and known-defect
kinds separately. The same staleness rules apply to both statuses. An optional
`unverified: <what would settle it>` marks a reason that rests on something not measured;
it is printed on the ALLOWED line.

VERDICTS / EXIT CODES: 0 pass, 1 at least one finding (NO UPDATE PATH, STALE ALLOWLIST or
BAD ALLOWLIST), 2 VOID (nothing resolvable to check, or any kind unresolvable and no
finding), 64 usage. VOID is evaluated before PASS and never shares a code with a finding.
When a finding and a VOID coexist the exit is 1 and both are printed. A run that examined
zero kinds, or resolved zero properties in total, is VOID.

Usage: check-spec-field-has-an-update-path.py [--self-test|--selftest] [restdefinition.yaml ...]
No file arguments = every manifests/restdefinition-*.yaml, which is also the only mode that
can call an allowlist entry stale for a manifest that has disappeared.
Written to run under `python3 -I`; no sibling imports.
"""
import glob
import os
import re
import subprocess
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ALLOWLIST_REL = "scripts/spec-field-update-allowlist.yaml"
CMSCRIPT_REL = "scripts/create-ironic-oas-configmap.sh"
STANDARD_ACTIONS = {"get", "findby", "create", "update", "delete"}
APPLY_RE = re.compile(r'^\s*apply_oas_cm\s+(\S+)\s+(\S+)\s+"\$REPO_ROOT/([^"]+)"', re.M)
OASPATH_RE = re.compile(r"^configmap://[^/]+/([^/]+)/([^/]+)$")


class Void(Exception):
    """A kind (or the whole run) cannot be resolved. Never a pass."""


# ---------------------------------------------------------------- schema resolution

def deref(schema, oas, depth=0):
    if depth > 12:
        raise Void("$ref chain deeper than 12 -- cyclic or pathological")
    if isinstance(schema, dict) and "$ref" in schema:
        ref = schema["$ref"]
        if not ref.startswith("#/"):
            raise Void("external $ref %r is not resolvable here" % ref)
        node = oas
        for seg in ref[2:].split("/"):
            if not isinstance(node, dict) or seg not in node:
                raise Void("dangling $ref %s" % ref)
            node = node[seg]
        return deref(node, oas, depth + 1)
    return schema


def schema_props(schema, oas, depth=0):
    """name -> property schema, top level only, through $ref and the composition keywords."""
    if depth > 12:
        raise Void("schema composition deeper than 12")
    schema = deref(schema, oas)
    if not isinstance(schema, dict):
        raise Void("request body schema is not a mapping")
    out = dict(schema.get("properties") or {})
    for key in ("allOf", "anyOf", "oneOf"):
        for sub in schema.get(key) or []:
            out.update(schema_props(sub, oas, depth + 1))
    return out


def create_body_props(rd_res, oas):
    verbs = rd_res.get("verbsDescription")
    if not isinstance(verbs, list) or not verbs:
        raise Void("no verbsDescription")
    create = [v for v in verbs if v.get("action") == "create"]
    if not create:
        raise Void("no create verb: cannot tell what the spec holds")
    v = create[0]
    op = ((oas.get("paths") or {}).get(v.get("path"), {}) or {}).get((v.get("method") or "").lower())
    if not isinstance(op, dict):
        raise Void("create %s %s has no operation in the OAS document" % (v.get("method"), v.get("path")))
    content = (op.get("requestBody") or {}).get("content") or {}
    if not content:
        return {}
    media = content.get("application/json") or next(iter(content.values()))
    return schema_props(media.get("schema"), oas)


def identity_names(rd_res):
    """The names that ADDRESS the resource. See docstring item 3."""
    ids = set(rd_res.get("identifiers") or [])
    ids |= set(rd_res.get("excludedSpecFields") or [])
    for v in rd_res.get("verbsDescription") or []:
        ids |= set(re.findall(r"\{([^}]+)\}", v.get("path") or ""))
        for fm in v.get("fieldMapping") or []:
            src = fm.get("inCustomResource") or ""
            if fm.get("inPath") and src.startswith("spec."):
                ids.add(src.split(".")[1])
    return ids


# ---------------------------------------------------------------- the audit

def load_restdefinition(text):
    try:
        docs = [d for d in yaml.safe_load_all(text) if isinstance(d, dict)]
    except yaml.YAMLError as e:
        raise Void("manifest is not parseable YAML (%s)" % str(e).splitlines()[0])
    rds = [d for d in docs if d.get("kind") == "RestDefinition"]
    if len(rds) != 1:
        raise Void("expected exactly one RestDefinition document, found %d" % len(rds))
    res = (rds[0].get("spec") or {}).get("resource")
    if not isinstance(res, dict) or not res.get("kind"):
        raise Void("no spec.resource.kind")
    return rds[0]


def kind_shape(read, root, mpath, cmmap):
    text = read(mpath)
    if text is None:
        raise Void("manifest unreadable")
    rd = load_restdefinition(text)
    res = rd["spec"]["resource"]
    m = OASPATH_RE.match(rd["spec"].get("oasPath") or "")
    if not m:
        raise Void("oasPath %r is not configmap://<ns>/<name>/<key>" % rd["spec"].get("oasPath"))
    rel = cmmap.get((m.group(1), m.group(2)))
    if rel is None:
        raise Void("oasPath names configmap %s key %s, which %s does not map to any file"
                   % (m.group(1), m.group(2), CMSCRIPT_REL))
    otext = read("%s/%s" % (root, rel))
    if otext is None:
        raise Void("OAS document %s is missing" % rel)
    try:
        oas = yaml.safe_load(otext)
    except yaml.YAMLError as e:
        raise Void("OAS document %s is not parseable YAML (%s)" % (rel, str(e).splitlines()[0]))
    if not isinstance(oas, dict):
        raise Void("OAS document %s is not a mapping" % rel)
    props = create_body_props(res, oas)
    ident = identity_names(res)
    settable = sorted(
        n for n, s in props.items()
        if n not in ident and not (isinstance(deref(s, oas), dict) and deref(s, oas).get("readOnly") is True))
    actions = [v.get("action") for v in res["verbsDescription"]]
    return {
        "kind": res["kind"],
        "update": "update" in actions,
        "other_actions": sorted(a for a in actions if a not in STANDARD_ACTIONS),
        "settable": settable,
        "identity_seen": sorted(n for n in props if n in ident),
    }


def check_allowlist(text):
    """-> (entries by manifest, problems). Raises Void when the file cannot be parsed."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise Void("allowlist is not parseable YAML (%s)" % str(e).splitlines()[0])
    if not isinstance(doc, dict) or not isinstance(doc.get("allow"), list):
        raise Void("allowlist has no `allow:` list")
    entries, problems = {}, []
    for i, e in enumerate(doc["allow"]):
        name = e.get("manifest") if isinstance(e, dict) else None
        if not name:
            problems.append("BAD ALLOWLIST: entry #%d has no `manifest`" % (i + 1))
            continue
        shape = e.get("shape")
        status = e.get("status")
        if status not in ("deliberate", "known_defect"):
            problems.append("BAD ALLOWLIST: %s needs `status: deliberate` or `status: known_defect`" % name)
            continue
        if status == "deliberate" and (
                "issue" in e or re.search(r"#\d+", str(e.get("reason")))
                or "not the fix" in " ".join(str(e.get("reason")).split())):
            problems.append("BAD ALLOWLIST: %s is filed as deliberate but carries an issue reference or the "
                            "\"not the fix\" wording -- this reads as a known defect filed as a design "
                            "decision. If it really is deliberate, rewrite the reason without the issue "
                            "reference and drop `issue:`; if it is a defect, restore `status: known_defect`"
                            % name)
            continue
        if status == "known_defect" and not (
                re.fullmatch(r"#\d+", str(e.get("issue") or ""))
                and "not the fix" in " ".join(str(e.get("reason")).split())):
            problems.append("BAD ALLOWLIST: %s is a known_defect and needs `issue: \"#N\"` and a reason "
                            "stating that deleting the entry is not the fix" % name)
            continue
        if "unverified" in e and not (isinstance(e["unverified"], str) and len(e["unverified"].strip()) >= 20):
            problems.append("BAD ALLOWLIST: %s `unverified` must say what would settle it" % name)
            continue
        if (not isinstance(e.get("reason"), str) or len(e["reason"].strip()) < 20
                or not e.get("kind") or not isinstance(shape, dict)
                or shape.get("update") is not False or not isinstance(shape.get("properties"), list)):
            problems.append("BAD ALLOWLIST: %s needs `kind`, a `reason` (>= 20 chars), and "
                            "`shape: {update: false, properties: [...]}`" % name)
            continue
        if name in entries:
            problems.append("BAD ALLOWLIST: %s is listed twice" % name)
            continue
        entries[name] = e
    return entries, problems


def audit(read, root, manifests, full_run):
    """Pure over `read`. Returns a dict; main()/self_test() turn it into a verdict."""
    r = {"findings": [], "voids": [], "allowed": [], "notes": [], "deliberate": 0, "known_defect": 0, "kinds": 0, "props": 0, "ok": []}
    try:
        script = read("%s/%s" % (root, CMSCRIPT_REL))
        if script is None:
            raise Void("%s is missing, so no oasPath can be resolved" % CMSCRIPT_REL)
        cmmap = {(a, b): c for a, b, c in APPLY_RE.findall(script)}
        if not cmmap:
            raise Void("%s maps no configmap to a file" % CMSCRIPT_REL)
        atext = read("%s/%s" % (root, ALLOWLIST_REL))
        if atext is None:
            raise Void("%s is missing" % ALLOWLIST_REL)
        entries, problems = check_allowlist(atext)
    except Void as e:
        r["voids"].append("VOID: run-level: %s" % e)
        return r
    r["findings"] += problems

    seen = set()
    for mpath in manifests:
        slug = os.path.basename(mpath)
        seen.add(slug)
        try:
            shape = kind_shape(read, root, mpath, cmmap)
        except Void as e:
            r["voids"].append("VOID: %s: %s" % (slug, e))
            continue
        r["kinds"] += 1
        r["props"] += len(shape["settable"])
        ent = entries.get(slug)
        live = "update=%s settable=%s" % (shape["update"], shape["settable"])
        if ent is not None:
            rec = ent["shape"]
            stale = []
            if ent["kind"] != shape["kind"]:
                stale.append("kind renamed %s -> %s" % (ent["kind"], shape["kind"]))
            if shape["update"]:
                stale.append("the kind gained an update action")
            added = sorted(set(shape["settable"]) - set(rec["properties"]))
            lost = sorted(set(rec["properties"]) - set(shape["settable"]))
            if added:
                stale.append("gained spec propert%s %s" % ("y" if len(added) == 1 else "ies", ", ".join(added)))
            if lost:
                stale.append("lost spec propert%s %s" % ("y" if len(lost) == 1 else "ies", ", ".join(lost)))
            if stale:
                r["findings"].append(
                    "STALE ALLOWLIST: %s (%s): %s -- re-examine the entry; recorded shape was "
                    "update=False settable=%s, live is %s"
                    % (slug, shape["kind"], "; ".join(stale), sorted(rec["properties"]), live))
            else:
                if ent["status"] == "known_defect":
                    r["known_defect"] += 1
                    r["notes"].append(
                        "NOTE: KNOWN DEFECT %s (%s): %d settable field(s) with no update path, tracked in %s "
                        "-- allowlisted so the screen can stay green, NOT fixed"
                        % (slug, shape["kind"], len(shape["settable"]), ent["issue"]))
                else:
                    r["deliberate"] += 1
                    r["allowed"].append("ALLOWED: %s (%s) %d propert(ies) with no update path -- %s%s"
                                        % (slug, shape["kind"], len(shape["settable"]),
                                           " ".join(ent["reason"].split())[:110],
                                           "" if "unverified" not in ent else
                                           " [UNVERIFIED -- settle with: %s]" % " ".join(ent["unverified"].split())))
            continue
        if shape["settable"] and not shape["update"]:
            r["findings"].append(
                "NO UPDATE PATH: %s (%s) exposes settable spec field(s) %s but declares no `update` action%s"
                % (slug, shape["kind"], ", ".join(shape["settable"]),
                   "" if not shape["other_actions"] else
                   " (non-standard action(s) %s are not counted as an update)" % shape["other_actions"]))
        else:
            r["ok"].append("ok: %s (%s) update=%s settable=%d" % (slug, shape["kind"], shape["update"], len(shape["settable"])))
    if full_run:
        for name in sorted(set(entries) - seen):
            r["findings"].append("STALE ALLOWLIST: %s: manifest no longer exists -- delete or re-examine the entry" % name)
    return r


def verdict(r):
    """VOID is decided BEFORE pass. Returns (exit code, lines)."""
    lines = list(r["ok"]) + list(r["allowed"]) + list(r["notes"])
    lines += r["voids"] + r["findings"]
    summary = ("%d kind(s) and %d settable propert(ies) examined; %d allowlisted as deliberate, "
               "%d as known defects" % (r["kinds"], r["props"], r["deliberate"], r["known_defect"]))
    if r["findings"]:
        lines.append("FAIL -- %s; %d finding(s)%s" % (summary, len(r["findings"]),
                     "" if not r["voids"] else ", and %d kind(s) VOID (unresolvable, unchecked)" % len(r["voids"])))
        return 1, lines
    if r["voids"]:
        lines.append("VOID -- %s; %d unresolvable. This is not a pass." % (summary, len(r["voids"])))
        return 2, lines
    if r["kinds"] == 0 or r["props"] == 0:
        lines.append("VOID -- %s. A run that resolved nothing is not a pass." % summary)
        return 2, lines
    tail = "" if not r["known_defect"] else " %d known defect(s) remain UNFIXED (see NOTE lines)." % r["known_defect"]
    lines.append("PASS -- %s; every kind with a settable field has an update path or a current allowlist entry.%s" % (summary, tail))
    return 0, lines


# ---------------------------------------------------------------- self-test

def _rd(kind="Thing", verbs=("get", "create"), ident=("name",), cm="thing-oas", key="thing.yaml",
        extra_verbs=()):
    v = [{"action": a, "method": "POST" if a == "create" else "GET", "path": "/v1/things"} for a in verbs]
    for a in extra_verbs:
        v.append({"action": a, "method": "PATCH", "path": "/v1/things/{uuid}"})
    v.append({"action": "delete", "method": "DELETE", "path": "/v1/things/{uuid}",
              "fieldMapping": [{"inPath": "uuid", "inCustomResource": "spec.name"}]})
    return yaml.safe_dump({"apiVersion": "ogen.krateo.io/v1alpha1", "kind": "RestDefinition",
                           "spec": {"oasPath": "configmap://openstack/%s/%s" % (cm, key),
                                    "resource": {"kind": kind, "identifiers": list(ident),
                                                 "verbsDescription": v}}})


def _oas(props=None, create_schema=None, ro=()):
    props = props if props is not None else {"name": {"type": "string"}, "pxe": {"type": "boolean"}, "extra": {"type": "object"}}
    props = {k: dict(v) for k, v in props.items()}
    for k in ro:
        props[k]["readOnly"] = True
    schema = create_schema or {"$ref": "#/components/schemas/ThingCreate"}
    return yaml.safe_dump({"paths": {"/v1/things": {"post": {"requestBody": {"content": {
        "application/json": {"schema": schema}}}}}},
        "components": {"schemas": {"ThingCreate": {"type": "object", "properties": props}}}})


CMSCRIPT = 'apply_oas_cm thing-oas      thing.yaml "$REPO_ROOT/oas/thing.yaml"\n'


def _allow(entries):
    return yaml.safe_dump({"allow": entries})


def _entry(props=("extra", "pxe"), manifest="restdefinition-thing.yaml", kind="Thing",
           reason="Deliberately fire-once; the fixture says so at length.", status="deliberate"):
    return {"manifest": manifest, "kind": kind, "reason": reason, "status": status,
            "shape": {"update": False, "properties": list(props)}}


def _tree(rd=None, oas=None, allow=None, script=CMSCRIPT, extra=None):
    t = {"R/manifests/restdefinition-thing.yaml": rd if rd is not None else _rd(),
         "R/oas/thing.yaml": oas if oas is not None else _oas(),
         "R/" + ALLOWLIST_REL: allow if allow is not None else _allow([]),
         "R/" + CMSCRIPT_REL: script}
    t.update(extra or {})
    return t


def _run(tree, manifests=None, full=False):
    manifests = manifests if manifests is not None else ["R/manifests/restdefinition-thing.yaml"]
    return verdict(audit(lambda p: tree.get(p), "R", manifests, full))


def self_test():
    cases, failures = [0], [0]

    def case(label, got, want_code, want=(), forbid=()):
        cases[0] += 1
        code, lines = got
        out = "\n".join(lines)
        bad = []
        if code != want_code:
            bad.append("exit %s != %s" % (code, want_code))
        for s in want:
            if s not in out:
                bad.append("missing %r" % s)
        for s in forbid:
            if s in out:
                bad.append("must not contain %r" % s)
        print("  %-74s %s" % (label, "ok" if not bad else "FAILED"))
        if bad:
            failures[0] += 1
            print("      %s\n      output:\n        %s" % ("; ".join(bad), out.replace("\n", "\n        ")))

    # Tokens only ONE branch may emit. Cross-checked in the forbid lists below.
    NOUP, STALE, VOIDT, BADAL, PASS, FAIL, VOIDV = ("NO UPDATE PATH:", "STALE ALLOWLIST:", "VOID: ",
                                                    "BAD ALLOWLIST:", "PASS -- ", "FAIL -- ", "VOID -- ")

    case("update verb + settable props -> PASS",
         _run(_tree(rd=_rd(extra_verbs=("update",)))), 0,
         [PASS, "1 kind(s) and 2 settable propert(ies) examined"], [NOUP, STALE, VOIDT, FAIL])
    case("no update + settable props, not allowlisted -> NO UPDATE PATH",
         _run(_tree()), 1,
         [NOUP + " restdefinition-thing.yaml (Thing)", "field(s) extra, pxe", FAIL], [PASS, STALE, VOIDT])
    case("only identity props (name is the address) -> not a finding",
         _run(_tree(oas=_oas(props={"name": {"type": "string"}}))), 2,
         [VOIDV, "1 kind(s) and 0 settable propert(ies)"], [NOUP, PASS])
    case("identifier excluded, other prop still found",
         _run(_tree(oas=_oas(props={"name": {}, "uuid_like": {}}))), 1, ["field(s) uuid_like"], ["field(s) name"])
    case("a property named like a {path param} is identity, not settable",
         _run(_tree(oas=_oas(props={"name": {}, "uuid": {}, "pxe": {}}))), 1,
         ["field(s) pxe but"], ["uuid", "name,"])
    case("spec.X read into a path param is identity even with no identifiers",
         _run(_tree(rd=_rd(ident=()), oas=_oas(props={"name": {}, "pxe": {}}))), 1,
         ["field(s) pxe but"], ["field(s) name", "name,"])
    case("readOnly property is not settable",
         _run(_tree(oas=_oas(ro=("pxe", "extra")))), 2, [VOIDV, "1 kind(s) and 0 settable propert(ies)"], [NOUP])
    case("allOf composition contributes properties",
         _run(_tree(oas=_oas(create_schema={"allOf": [{"properties": {"a1": {}}}, {"properties": {"b2": {}}}]}))), 1,
         ["field(s) a1, b2"], [VOIDT])
    case("a non-standard action is NOT an update",
         _run(_tree(rd=_rd(extra_verbs=("patch",)))), 1,
         [NOUP, "non-standard action(s) ['patch']"], [PASS])
    case("allowlisted at its current shape -> allowed, with the reason",
         _run(_tree(allow=_allow([_entry()]))), 0,
         ["ALLOWED: restdefinition-thing.yaml (Thing) 2 propert(ies)", "Deliberately fire-once", PASS],
         [NOUP, STALE, BADAL])
    KD = dict(status="known_defect", issue="#171",
              reason="Tracked defect. This entry is a pointer to the issue; deleting it is not the fix.")
    case("known_defect: exit 0 but a NOTE per kind naming kind, issue, field count",
         _run(_tree(allow=_allow([dict(_entry(), **KD)]))), 0,
         ["NOTE: KNOWN DEFECT restdefinition-thing.yaml (Thing): 2 settable field(s) with no update path, tracked in #171",
          "0 allowlisted as deliberate, 1 as known defects", "1 known defect(s) remain UNFIXED", PASS],
         ["ALLOWED:", NOUP, STALE])
    case("deliberate entry prints no KNOWN DEFECT note and counts as deliberate",
         _run(_tree(allow=_allow([_entry()]))), 0,
         ["1 allowlisted as deliberate, 0 as known defects"], ["KNOWN DEFECT", "remain UNFIXED"])
    case("known_defect kind gains an update action -> STALE, no NOTE",
         _run(_tree(rd=_rd(extra_verbs=("update",)), allow=_allow([dict(_entry(), **KD)]))), 1,
         [STALE + " restdefinition-thing.yaml", "the kind gained an update action"], ["NOTE:", PASS])
    case("known_defect without an issue number -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([dict(_entry(), **dict(KD, issue=""))]))), 1,
         [BADAL + " restdefinition-thing.yaml is a known_defect and needs"], [PASS, "NOTE:"])
    case("known_defect whose reason omits that deleting it is not the fix -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([dict(_entry(), **dict(KD, reason="Tracked defect, see the issue for detail."))]))), 1,
         [BADAL + " restdefinition-thing.yaml is a known_defect and needs"], [PASS])
    FLIP = "filed as deliberate but carries an issue reference"
    case("known_defect flipped to deliberate, issue: field kept -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([dict(_entry(), status="deliberate", issue="#171")]))), 1,
         [BADAL + " restdefinition-thing.yaml is " + FLIP], [PASS, "ALLOWED:", "NOTE:"])
    case("flipped to deliberate, only the 'not the fix' wording kept -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([dict(_entry(), reason="A pointer to the tracker; deleting it is not the fix.")]))), 1,
         [BADAL + " restdefinition-thing.yaml is " + FLIP], [PASS, "ALLOWED:"])
    case("flipped to deliberate, only an issue number kept in the reason -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([dict(_entry(), reason="Decided on purpose, see the discussion in #171 for detail.")]))), 1,
         [BADAL + " restdefinition-thing.yaml is " + FLIP], [PASS, "ALLOWED:"])
    case("REGRESSION: a genuinely deliberate entry with neither still passes",
         _run(_tree(allow=_allow([_entry()]))), 0,
         ["ALLOWED: restdefinition-thing.yaml", PASS], [BADAL, FLIP])
    case("unknown status -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([dict(_entry(), status="whatever")]))), 1,
         [BADAL + " restdefinition-thing.yaml needs `status:"], [PASS])
    case("unverified reason is printed on the ALLOWED line",
         _run(_tree(allow=_allow([dict(_entry(), unverified="read the Ironic PATCH whitelist in the API source")]))), 0,
         ["[UNVERIFIED -- settle with: read the Ironic PATCH whitelist"], ["KNOWN DEFECT"])
    case("unverified with no stated settle-path -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([dict(_entry(), unverified="maybe")]))), 1,
         [BADAL + " restdefinition-thing.yaml `unverified` must say"], [PASS])
    case("allowlisted kind gains an update action -> STALE, not PASS",
         _run(_tree(rd=_rd(extra_verbs=("update",)), allow=_allow([_entry()]))), 1,
         [STALE + " restdefinition-thing.yaml", "the kind gained an update action"], [PASS, NOUP, "gained spec", "lost spec"])
    case("allowlisted kind gains a property -> STALE names it",
         _run(_tree(oas=_oas(props={"name": {}, "pxe": {}, "extra": {}, "brandnew": {}}), allow=_allow([_entry()]))), 1,
         [STALE, "gained spec property brandnew"], [PASS, "lost spec", "gained an update"])
    case("allowlisted kind loses a property -> STALE names it",
         _run(_tree(oas=_oas(props={"name": {}, "pxe": {}}), allow=_allow([_entry()]))), 1,
         [STALE, "lost spec property extra"], [PASS, "gained spec", "gained an update"])
    case("allowlisted kind renamed -> STALE",
         _run(_tree(rd=_rd(kind="Other"), allow=_allow([_entry()]))), 1,
         [STALE, "kind renamed Thing -> Other"], [PASS])
    case("allowlist names a vanished manifest (full run) -> STALE",
         _run(_tree(rd=_rd(extra_verbs=("update",)), allow=_allow([_entry(), _entry(manifest="restdefinition-gone.yaml")])),
              full=True), 1,
         [STALE + " restdefinition-gone.yaml: manifest no longer exists"], [PASS])
    case("same vanished entry on a SUBSET run is not claimed stale",
         _run(_tree(rd=_rd(extra_verbs=("update",)), allow=_allow([_entry(manifest="restdefinition-gone.yaml")]))), 0,
         [PASS], [STALE])
    case("one unallowlisted kind among an allowlisted one -> names only the former",
         _run(_tree(allow=_allow([_entry()]),
                    extra={"R/manifests/restdefinition-two.yaml": _rd(kind="Two")}),
              manifests=["R/manifests/restdefinition-thing.yaml", "R/manifests/restdefinition-two.yaml"]), 1,
         [NOUP + " restdefinition-two.yaml (Two)", "ALLOWED: restdefinition-thing.yaml"], [NOUP + " restdefinition-thing"])
    case("allowlist entry without a reason -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([dict(_entry(), reason="")]))), 1, [BADAL + " restdefinition-thing.yaml needs"], [PASS, "ALLOWED:"])
    case("allowlist entry listed twice -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([_entry(), _entry()]))), 1, [BADAL + " restdefinition-thing.yaml is listed twice"], [PASS])
    case("allowlist shape claiming update:true -> BAD ALLOWLIST",
         _run(_tree(allow=_allow([dict(_entry(), shape={"update": True, "properties": []})]))), 1, [BADAL], [PASS])
    case("allowlist unparseable -> VOID, not a finding",
         _run(_tree(allow="allow: [unclosed")), 2, [VOIDT + "run-level: allowlist is not parseable"], [PASS, NOUP])
    case("allowlist file missing -> VOID",
         _run({k: v for k, v in _tree().items() if k != "R/" + ALLOWLIST_REL}), 2, [VOIDT + "run-level: " + ALLOWLIST_REL + " is missing"], [PASS])
    case("oasPath names a configmap the script does not map -> VOID",
         _run(_tree(rd=_rd(cm="elsewhere-oas"))), 2, [VOIDT + "restdefinition-thing.yaml:", "does not map to any file"], [PASS, NOUP])
    case("mapped OAS file absent on disk -> VOID",
         _run({k: v for k, v in _tree().items() if k != "R/oas/thing.yaml"}), 2, ["OAS document oas/thing.yaml is missing"], [PASS])
    case("dangling $ref in the create schema -> VOID",
         _run(_tree(oas=_oas(create_schema={"$ref": "#/components/schemas/Nope"}))), 2, ["dangling $ref #/components/schemas/Nope"], [PASS])
    case("no create verb -> VOID",
         _run(_tree(rd=_rd(verbs=("get",)))), 2, ["no create verb"], [PASS, NOUP])
    case("create path absent from the OAS -> VOID",
         _run(_tree(oas=yaml.safe_dump({"paths": {}, "components": {}}))), 2, ["has no operation in the OAS document"], [PASS])
    case("manifest that is not a RestDefinition -> VOID",
         _run(_tree(rd="kind: ConfigMap\n")), 2, ["expected exactly one RestDefinition"], [PASS])
    case("one good kind + one unresolvable kind must NOT print PASS",
         _run(_tree(rd=_rd(extra_verbs=("update",)),
                    extra={"R/manifests/restdefinition-bad.yaml": _rd(kind="Bad", cm="elsewhere-oas")}),
              manifests=["R/manifests/restdefinition-thing.yaml", "R/manifests/restdefinition-bad.yaml"]), 2,
         [VOIDV, "1 kind(s) and 2 settable propert(ies) examined", VOIDT + "restdefinition-bad.yaml"], [PASS, FAIL])
    case("a finding and a VOID together -> exit 1 AND the VOID is printed",
         _run(_tree(extra={"R/manifests/restdefinition-bad.yaml": _rd(kind="Bad", cm="elsewhere-oas")}),
              manifests=["R/manifests/restdefinition-thing.yaml", "R/manifests/restdefinition-bad.yaml"]), 1,
         [FAIL, "1 kind(s) VOID", VOIDT + "restdefinition-bad.yaml", NOUP], [PASS])
    case("zero manifests -> VOID, not a pass",
         _run(_tree(), manifests=[]), 2, [VOIDV, "0 kind(s) and 0 settable"], [PASS, FAIL])

    # The real repo: it must RESOLVE (no VOID) across all seven kinds. Whether it has findings
    # is the screen's real run, not the self-test's business.
    def real(p):
        try:
            with open(p, encoding="utf-8") as f:
                return f.read()
        except OSError:
            return None
    real_manifests = sorted(glob.glob(os.path.join(ROOT, "manifests", "restdefinition-*.yaml")))
    res = audit(real, ROOT, real_manifests, True)
    cases[0] += 1
    ok = res["kinds"] == 7 and not res["voids"] and res["props"] > 0
    print("  %-74s %s" % ("the repo's own 7 manifests all resolve (kinds=%d voids=%d)" % (res["kinds"], len(res["voids"])),
                          "ok" if ok else "FAILED"))
    failures[0] += 0 if ok else 1
    cases[0] += 1
    # CALIBRATION: the two kinds whose shape the repo records in prose must read as such.
    byname = {os.path.basename(m): kind_shape(real, ROOT, m, {(a, b): c for a, b, c in APPLY_RE.findall(real(os.path.join(ROOT, CMSCRIPT_REL)))})
              for m in real_manifests} if ok else {}
    cal = ok and byname["restdefinition-node.yaml"]["update"] and byname["restdefinition-power.yaml"]["update"] \
        and not byname["restdefinition-provision.yaml"]["update"] and "target" in byname["restdefinition-provision.yaml"]["settable"] \
        and "node_id" not in byname["restdefinition-power.yaml"]["settable"]
    print("  %-74s %s" % ("calibration: node/power have update, provision does not, node_id is identity", "ok" if cal else "FAILED"))
    failures[0] += 0 if cal else 1

    # Usage: an unknown flag must exit 64, never run a mode.
    cases[0] += 1
    p = subprocess.run([sys.executable, "-I", os.path.abspath(__file__), "--selftst"], capture_output=True, text=True)
    ok = p.returncode == 64 and "refusing unrecognised argument" in p.stderr
    print("  %-74s %s" % ("a mistyped mode flag exits 64", "ok" if ok else "FAILED"))
    failures[0] += 0 if ok else 1

    print("selftest: %d cases, %d failure(s)" % (cases[0], failures[0]))
    return failures[0]


def main(args):
    if args and args[0] in ("--self-test", "--selftest"):
        if self_test():
            return 1
        print("  self-test: OK (the check demonstrably still fails on bad input)")
        return 0

    def real(p):
        try:
            with open(p, encoding="utf-8") as f:
                return f.read()
        except OSError:
            return None
    full = not args
    manifests = sorted(glob.glob(os.path.join(ROOT, "manifests", "restdefinition-*.yaml"))) if full else args
    code, lines = verdict(audit(real, ROOT, manifests, full))
    print("\n".join(lines))
    return code


if __name__ == "__main__":
    # Mode flag: both spellings accepted, any other `--` argument REFUSED (64). See
    # scripts/check-screen-flags.py for why a mistyped flag must not run the other mode.
    _MODE = ("--self-test", "--selftest")
    _args = sys.argv[1:]
    _unknown = [a for a in _args if a.startswith("--") and a not in _MODE]
    if _unknown or (_args and _args[0] in _MODE and len(_args) > 1):
        sys.stderr.write("usage: %s [--self-test|--selftest] [restdefinition.yaml ...]\n" % sys.argv[0])
        sys.stderr.write("refusing unrecognised argument(s): %s\n" % " ".join(_unknown or _args[1:]))
        sys.stderr.write("a mistyped mode flag would otherwise run the OTHER mode and exit 0.\n")
        sys.exit(64)
    sys.exit(main(_args))
