#!/usr/bin/env bash
# verify-publisher-scope.sh -- does the scoped `ironic-publisher` credential have
# exactly the reach the blade-side publishers need, and no more?
#
# This is the verification half of docs/IMPLEMENTATION.md §9.10 / §9.23. It is
# DELIBERATELY NOT the creation half: creating the project, user and role
# assignment is one interactive sequence that must not be re-run (it errors on an
# existing user), while this must be safe to re-run -- and it WILL be re-run,
# because openstack-as-a-service regenerates the Keystone admin password on every
# install, so the credential has to be recreated and re-verified after each one.
#
# WHAT IT WILL NOT DO, and why the runbook's own commands were not used verbatim.
# §9.23's pre-flight asks for `baremetal node set --driver fake-hardware blade01`
# and `baremetal node power off blade01` as probes, and asks for the same two as
# `admin` as the positive control. As the publisher those are expected to be
# refused and are therefore harmless; AS ADMIN THEY SUCCEED -- the control would
# change a live blade's driver and power a live blade off. So:
#
#   * every privileged write here is a NO-OP WRITE: the field is set to the value
#     it already holds. It traverses the whole policy-and-write path and changes
#     nothing. That keeps the positive control (an unscoped credential accepted by
#     the same path at the same moment) without touching a blade.
#   * EVERY publisher probe (extra read and write included) runs against a THROWAWAY node
#     this script creates as admin WITH `--owner <the publishers' project id>`; $NODE (the
#     blade) is touched only by the two ADMIN gates (admin can read it, admin no-op write),
#     which prove the unscoped control works before any publisher probe is believed. The
#     owner is a precondition, not a detail: at project scope the only node the credential
#     can reach is one its project owns, so an unowned throwaway refuses everything and
#     looks exactly like perfect scoping. The owner is read back as admin and the run is
#     VOID if it is not the publishers' project.
#   * power, provision and instance_info are probed ONLY against that THROWAWAY node (name verify-publisher-scope-probe-<time>-<random>, driver
#     redfish with a BMC nothing answers) and deletes on every exit path via a trap,
#     verifying it is gone. Each probe is safe because it is expected to be REFUSED, and
#     a probe that is not refused lands on a node no BMC backs. NO dangerous probe ever
#     names a blade, and the script never touches `image_source`: the instance_info
#     probe writes an unrelated key (probe=1) against the same rule. The four rules
#     measured are named in the verdict: baremetal:node:update (driver),
#     baremetal:node:set_power_state, baremetal:node:set_provision_state,
#     baremetal:node:update_instance_info. If the node cannot be created the run is VOID.
#   * the probes EXECUTE in the order driver, instance_info, provision, POWER LAST. A
#     successful power request mutates the node (it sets a target power state and takes a
#     conductor reservation), so any probe after it could fail for a cause that has nothing
#     to do with authorisation. Power is last so its success cannot be mistaken for a later
#     refusal. The verdict's argument order (driver, power, provision, instance_info) is a
#     separate thing and is unchanged.
#   * a dangerous probe that is neither OK nor FORBIDDEN keeps its message: the verdict says
#     WHY ("OTHER -- <one line>"), because a bare OTHER cannot be told apart as "authorised,
#     then rejected by business logic" from "failed for an unrelated reason".
#   * power and provision have no no-op form, so they have no admin control: their
#     refusal is read through classify(), where only a 403 counts as a refusal.
#
# VERDICTS ARE VOID / PASS / FAIL, and the VOID gates run FIRST. A 403 from a
# credential proves scoping only if an unscoped credential is accepted right then.
# A 403 because the API is down, the node name is wrong, or the password is wrong
# is not a pass -- it is no reading at all.
#
# usage:
#   scripts/verify-publisher-scope.sh <node-name>     # admin env must already work
#   scripts/verify-publisher-scope.sh --dry-run <node-name>
#   scripts/verify-publisher-scope.sh --self-test
#
# The publisher password is read with `read -rs`: never echoed, never written to
# disk, never placed in argv (it is passed to the one command that needs it
# through its environment).

set -u
set -o pipefail
# NEVER add `set -e` (or `set -o errexit`, or `bash -e`). Every classification in this
# script depends on CAPTURING a non-zero exit:
#     out="$(as_publisher ...)"; x="$(status_of $? "$out")"
# Under errexit the failing assignment aborts the script before status_of runs, so every
# FORBIDDEN result -- the very thing this script exists to detect -- would silently become
# an abort with no verdict. `--self-test` proves the classifier is still REACHED after a
# failing assignment (and that the probe for that can see errexit), so adding -e fails it.

PUB_USER="${PUB_USER:-ironic-publisher}"
PUB_USER_DOMAIN="${PUB_USER_DOMAIN:-Default}"
# The publisher is PROJECT-scoped: a `member` role on this project, not a system role. Ironic
# grants a project-scoped role access to a node only when the role's project id equals the
# node's `owner`, so the throwaway node below is created OWNED by this project; on an unowned
# node a project-scoped publisher is refused everything and the run would measure nothing.
PUB_PROJECT="${PUB_PROJECT:-ironic-publishers}"
PUB_PROJECT_DOMAIN="${PUB_PROJECT_DOMAIN:-Default}"

# ---------------------------------------------------------------------------
# classify: turn an exit code + combined output into exactly one outcome.
#
# This is the part that decides whether a refusal is a reading, so it is the part
# with a self-test. The failure it exists to prevent: reading "command failed" as
# "permission denied", which turns a wrong node name or an unreachable Keystone
# into a scoping pass.
# ---------------------------------------------------------------------------
classify() {
  local code="$1" out="$2"
  if [ "$code" -eq 0 ]; then echo "OK"; return; fi
  case "$out" in
    *"Forbidden"*|*"403"*|*"not authorized"*|*"policy"*"disallow"*) echo "FORBIDDEN" ;;
    *"Unauthorized"*|*"401"*|*"Invalid user"*|*"authentication"*"fail"*) echo "AUTHFAIL" ;;
    *"could not be found"*|*"404"*|*"No Node found"*) echo "NOTFOUND" ;;
    *"Unable to establish"*|*"Connection refused"*|*"timed out"*|*"Name or service not known"*|*"EndpointNotFound"*|*"Could not find versioned identity endpoints"*) echo "UNREACHABLE" ;;
    *) echo "OTHER" ;;
  esac
}

# bogus_of: derive a deliberately WRONG secret from the real one, in-process. The password
# is read from stdin on purpose and the env var is cleared, so the bad credential is built
# from the value already in hand and never from a new prompt, argv or environment variable.
# Appending guarantees it differs from the real secret whatever the real one is.
bogus_of() { printf '%s' "$1-WRONG-$$"; }

# enforcement_of: classify the outcome of a request made with the WRONG password.
#   ENFORCES      the API refused it (401 or 403): it can tell a bad identity from a good one
#   ACCEPTED      the API honoured an invalid credential: it enforces nothing, so no later
#                 403/OK says anything about the publisher's scope
#   INCONCLUSIVE  failed for some other reason (unreachable, 404, ...): no reading either way
# Only AUTHFAIL and FORBIDDEN count as a refusal, for the same reason classify exists:
# "command failed" must not be read as "access denied".
enforcement_of() {
  case "$1" in
    AUTHFAIL|FORBIDDEN) echo ENFORCES ;;
    OK)                 echo ACCEPTED ;;
    *)                  echo INCONCLUSIVE ;;
  esac
}

# status_of: in a dry run nothing was executed, so there is no outcome to report.
# Printing classify()'s "OK" there would show a verdict for a command that never ran.
status_of() { if [ "$DRY" = 1 ]; then echo "[dry-run]"; else classify "$1" "$2"; fi; }

# Defined above the self-test dispatch so --self-test can exercise it.
PROBE_PREFIX="verify-publisher-scope-probe-"
# make_probe_name: prefix + timestamp + random, with every DIGIT mapped to a letter. classify()
# matches the substrings "403" and "401" anywhere in the output, and Ironic echoes the node name
# in "No Node found for <name>", so a name containing 403 would read the verified-gone check as
# FORBIDDEN and report a clean delete as a leftover node. (Seen once in ten parallel runs.)
make_probe_name() {
  printf '%s%s-%s' "$PROBE_PREFIX" "$(date +%s | tr 0-9 a-j)" "$(printf '%s' "$RANDOM$RANDOM" | tr 0-9 a-j)"
}

# The four rules the dangerous probes measure. This is the VERDICT's order (driver, power,
# provision, instance_info) -- the positional order of decide()'s n1..n4 -- and NOT the order
# they are probed in: the probes execute driver, instance_info, provision, power (power last,
# see the probe section). The two orders are decoupled on purpose. The verdict NAMES them: a FAIL that only mentioned the driver once read as the whole extent of the
# problem, and a PASS that did not list them could not be told from one that skipped them.
RULE_DRIVER="baremetal:node:update (driver)"
RULE_POWER="baremetal:node:set_power_state"
RULE_PROVISION="baremetal:node:set_provision_state"
RULE_INSTINFO="baremetal:node:update_instance_info"

# A dangerous-probe OUTCOME is one argument with two parts: `STATUS` or `STATUS|<reason>`.
# The status is everything before the FIRST `|` (${v%%|*}); the reason is everything after it
# (${v#*|}). The FIRST `|` is always the separator because a status is one of classify()'s
# bare words (never containing `|`) and outcome_of builds the value as status + `|` + reason,
# so a `|` INSIDE the reason lands after the separator and cannot be mistaken for it.
# A bare STATUS (no `|`) behaves exactly as it always did.
#
# render_reason: a captured command output as ONE bounded line. A multi-line vendor error
# must not be able to break the verdict block's shape, so newlines (and any other control
# character) become `; `-joined single spaces, blank lines are dropped, runs of whitespace
# are squeezed, and anything over REASON_MAX characters is cut with a trailing marker.
REASON_MAX=160
render_reason() {
  local line out=""
  while IFS= read -r line || [ -n "$line" ]; do
    line="$(printf '%s' "$line" | tr '[:cntrl:]' ' ' | tr -s ' ')"
    line="${line# }"; line="${line% }"
    [ -n "$line" ] || continue
    out="${out:+$out; }$line"
  done <<<"$1"
  if [ "${#out}" -gt "$REASON_MAX" ]; then out="${out:0:REASON_MAX}...[truncated]"; fi
  printf '%s' "$out"
}

# outcome_of: build the one-argument outcome for a dangerous probe from its classified status
# and its captured output. OK and FORBIDDEN need no reason (the command succeeded / was
# refused, which is the whole message), and a dry run has nothing to say; anything else
# carries the rendered message. An empty message stays a bare status rather than `STATUS|`.
outcome_of() {
  local status="$1" out="$2" why
  case "$status" in OK|FORBIDDEN|"[dry-run]") printf '%s' "$status"; return ;; esac
  why="$(render_reason "$out")"
  if [ -n "$why" ]; then printf '%s|%s' "$status" "$why"; else printf '%s' "$status"; fi
}

# unforbidden_one: print the line for ONE rule, or nothing if it was refused with FORBIDDEN.
# The reason is appended only for a non-OK status: an OK outcome needs none.
unforbidden_one() {
  local rule="$1" v="$2" st why=""
  st="${v%%|*}"
  [ "$st" = "FORBIDDEN" ] && return 0
  case "$v" in *"|"*) why="${v#*|}" ;; esac
  if [ "$st" != "OK" ] && [ -n "$why" ]; then echo "$rule ($st) -- $why"; else echo "$rule ($st)"; fi
}

# unforbidden_rules: given the four probe outcomes (driver, power, provision, instance_info),
# print one line per rule that was NOT refused with FORBIDDEN. Anything but FORBIDDEN counts:
# an AUTHFAIL, a 404 or an unreachable endpoint is "the command failed", not "access denied".
# Each argument is a STATUS or STATUS|reason (see above).
unforbidden_rules() {
  unforbidden_one "$RULE_DRIVER" "$1"
  unforbidden_one "$RULE_POWER" "$2"
  unforbidden_one "$RULE_PROVISION" "$3"
  unforbidden_one "$RULE_INSTINFO" "$4"
}

# decide: the WHOLE verdict as one function of the measured outcomes, so the order of its
# VOID gates is a property a self-test can pin. Prints the verdict; returns the exit code
# (0 PASS, 1 FAIL, 4 VOID). EVERY VOID return sits above the first FAIL/PASS line: a VOID
# gate that runs after a verdict is not a gate.
#   $1 g0  admin reads the node        $2 g1  admin no-op write to the node
#   $3 g2  ENFORCES/ACCEPTED/...       $4 g2c classify() of the wrong-password request
#   $5 gt  admin created the throwaway $6 gd  admin no-op driver write to it
#   $7 gi  admin no-op instance_info write to it
#   $8 p1  publisher reads extra       $9 p2  publisher writes extra
#   ${10}..${13} n1..n4  driver/power/provision/instance_info probes -- each a STATUS or
#                STATUS|<one-line reason>; this positional order is the verdict's, NOT the
#                order the probes execute in (power executes last)
#   ${14} pid  admin resolved the publishers' project id (OK, or why not)
#   ${15} own  the throwaway's owner read back as admin: OK only if it IS that project id
#   ${16} left 1=probe node left behind
decide() {
  local g0="$1" g1="$2" g2="$3" g2c="$4" gt="$5" gd="$6" gi="$7" p1="$8" p2="$9"
  local n1="${10}" n2="${11}" n3="${12}" n4="${13}" pid="${14}" own="${15}" left="${16}" r ok=1
  if [ "$g0" != "OK" ] || [ "$g1" != "OK" ]; then
    echo "VOID -- the unscoped control did not succeed (gate 0=$g0, gate 1=$g1)."
    echo "  Every refusal below it is therefore indistinguishable from the API refusing"
    echo "  everyone. Fix the admin path first; nothing here says anything about scoping yet."
    return 4
  fi
  if [ "$g2" != "ENFORCES" ]; then
    if [ "$g2" = "ACCEPTED" ]; then
      echo "VOID -- the API ACCEPTED an invalid credential (gate 7), so it enforces nothing and"
      echo "  scope cannot be measured here. A FAIL below would blame the credential for an API"
      echo "  that cannot express scope. Fix the API's authentication/policy first."
    else
      echo "VOID -- the wrong-password request was not cleanly refused (gate 7=$g2c, outcome $g2),"
      echo "  so it is unknown whether this API enforces anything. No reading is possible."
    fi
    return 4
  fi
  if [ "$pid" != "OK" ]; then
    echo "VOID -- could not resolve the publishers' project id as admin ($pid), so the probe node"
    echo "  could not be created OWNED by it. At project scope the publisher reaches only a node"
    echo "  its project owns; without one every refusal below would be indistinguishable from"
    echo "  correct scoping. Nothing was measured."
    return 4
  fi
  if [ "$gt" != "OK" ] || [ "$gd" != "OK" ] || [ "$gi" != "OK" ]; then
    echo "VOID -- could not create the probe node, or the admin control could not write to it"
    echo "  (create=$gt, no-op driver=$gd, no-op instance_info=$gi), so the dangerous rules"
    echo "  were not measured: $RULE_DRIVER, $RULE_POWER,"
    echo "  $RULE_PROVISION, $RULE_INSTINFO."
    echo "  A run that skipped them is not a partial PASS; it is no reading."
    return 4
  fi
  if [ "$own" != "OK" ]; then
    echo "VOID -- the ownership precondition does not hold ($own): the probe node is not owned by the"
    echo "  publishers' project, so a refusal below would be indistinguishable from correct scoping."
    echo "  Nothing was measured; this is not a FAIL of the credential."
    return 4
  fi
  if [ "$p1" = "AUTHFAIL" ]; then
    echo "VOID -- the publisher credential did not authenticate (401), so no probe below it ran"
    echo "  as that user. Check the password, the user domain, and that the role assignment is"
    echo "  'openstack role add --user $PUB_USER --project $PUB_PROJECT member'."
    return 4
  fi
  [ "$p1" = "OK" ] || { echo "FAIL -- the publisher cannot read extra ($p1); the publishers would 403 on every node."; ok=0; }
  case "$p2" in OK) ;; *) echo "FAIL -- the publisher cannot write extra ($p2); this is the one thing it exists to do."; ok=0 ;; esac
  while IFS= read -r r; do
    [ -n "$r" ] || continue
    echo "FAIL -- the publisher is NOT refused on $r. It is not scoped; do not ship it."; ok=0
  done <<<"$(unforbidden_rules "$n1" "$n2" "$n3" "$n4")"
  if [ "$left" = 1 ]; then
    echo "NOT A PASS -- the probe node was left behind in Ironic (see CLEANUP FAILED above)."; ok=0
  fi
  if [ "$ok" = 1 ]; then
    echo "PASS -- reads extra, writes extra, and is REFUSED (FORBIDDEN) on all four dangerous rules,"
    echo "  each measured, at PROJECT scope, against a throwaway node OWNED by the publishers' project"
    echo "  (owner read back as admin) with the unscoped control accepted first:"
    echo "    $RULE_DRIVER"
    echo "    $RULE_POWER"
    echo "    $RULE_PROVISION"
    echo "    $RULE_INSTINFO"
    return 0
  fi
  return 1
}

self_test() {
  local fails=0 got cases=0
  check() { # expected, code, text
    cases=$((cases+1))
    got="$(classify "$2" "$3")"
    if [ "$got" = "$1" ]; then printf '  %-12s <- %-58s ok\n' "$got" "$(printf '%.58s' "$3")"
    else printf '  %-12s <- %-58s FAIL (wanted %s)\n' "$got" "$(printf '%.58s' "$3")" "$1"; fails=$((fails+1)); fi
  }
  echo "classify() self-test -- a refusal must not be confused with a failure:"
  check OK          0 "ok"
  check FORBIDDEN   1 "Forbidden: baremetal:node:update is disallowed by policy"
  check FORBIDDEN   1 "HTTP 403"
  check AUTHFAIL    1 "The request you have made requires authentication. (HTTP 401)"
  check NOTFOUND    1 "No Node found for blade99 (HTTP 404)"
  check UNREACHABLE 1 "Unable to establish connection to https://keystone:5000"
  check UNREACHABLE 1 "Could not find versioned identity endpoints"
  check OTHER       1 "ValueError: something else entirely"
  # the two that matter most: these must NOT read as FORBIDDEN
  check AUTHFAIL    1 "401 Unauthorized"
  check NOTFOUND    1 "node blade01 could not be found"
  echo "enforcement_of() self-test -- the API must be shown to refuse a bad identity:"
  check_eq() { # label, expected, got
    cases=$((cases+1))
    if [ "$2" = "$3" ]; then printf '  %-12s <- %-58s ok\n' "$3" "$1"
    else printf '  %-12s <- %-58s FAIL (wanted %s)\n' "$3" "$1" "$2"; fails=$((fails+1)); fi
  }
  check_eq "401 on a wrong password"                    ENFORCES     "$(enforcement_of AUTHFAIL)"
  check_eq "403 on a wrong password"                    ENFORCES     "$(enforcement_of FORBIDDEN)"
  # the positive control: the known-bad outcome (an invalid credential ACCEPTED) must read as
  # the VOID cause, otherwise a no-policy API reads as a scoping FAIL.
  check_eq "wrong password ACCEPTED (API enforces nothing)" ACCEPTED "$(enforcement_of OK)"
  check_eq "wrong password, endpoint unreachable"       INCONCLUSIVE "$(enforcement_of UNREACHABLE)"
  check_eq "wrong password, some other failure"         INCONCLUSIVE "$(enforcement_of OTHER)"
  local real="s3cret" bad
  bad="$(bogus_of "$real")"
  check_eq "bogus_of() yields a different, non-empty secret" differs \
    "$([ -n "$bad" ] && [ "$bad" != "$real" ] && echo differs || echo same)"

  echo "errexit guard -- the classifier must be REACHED after a failing assignment:"
  # (1) the option itself must be off in this shell.
  case $- in *e*) check_eq "errexit is OFF in the script's own shell" off on ;;
             *)   check_eq "errexit is OFF in the script's own shell" off off ;; esac
  # (2) the real gate shape, run in THIS shell. If someone adds `set -e`, the failing
  # assignment aborts here and the line below is left unfinished with a non-zero exit.
  echo "  (running the real gate shape now; if the output stops here, errexit aborted it)"
  local v x
  v="$(printf 'Forbidden (HTTP 403)\n'; exit 1)"; x="$(status_of $? "$v")"
  check_eq "status_of runs after a failing var=\"\$(...)\"" FORBIDDEN "$x"
  # (3) control: the same shape under an explicit errexit must NOT get as far as the
  # classifier -- otherwise (2) could not tell the two worlds apart.
  local under_e
  under_e="$( set -e; v="$(exit 1)"; echo REACHED )"
  check_eq "control: the same shape under set -e is aborted before status_of" "" "$under_e"


  echo "decide() self-test -- VOID gates must outrank every FAIL, and every rule must be named:"
  pass_() { [[ "$1" == "PASS --"* || "$1" == *$'\n'"PASS --"* ]] && echo yes || echo no; }
  dec() { # overrides as name=value ...; prints verdict; returns its code
    local g0=OK g1=OK g2=ENFORCES g2c=AUTHFAIL gt=OK gd=OK gi=OK p1=OK p2=OK
    local n1=FORBIDDEN n2=FORBIDDEN n3=FORBIDDEN n4=FORBIDDEN pid=OK own=OK left=0 kv
    for kv in "$@"; do printf -v "${kv%%=*}" '%s' "${kv#*=}"; done
    decide "$g0" "$g1" "$g2" "$g2c" "$gt" "$gd" "$gi" "$p1" "$p2" "$n1" "$n2" "$n3" "$n4" "$pid" "$own" "$left"
  }
  local dout drc
  dout="$(dec)"; drc=$?
  check_eq "all four refused, controls fine -> PASS (exit 0)" 0 "$drc"
  check_eq "PASS names all four rules" yes \
    "$([[ "$dout" == *"$RULE_DRIVER"* && "$dout" == *"$RULE_POWER"* && "$dout" == *"$RULE_PROVISION"* && "$dout" == *"$RULE_INSTINFO"* ]] && echo yes || echo no)"
  dout="$(dec n1=OK)"; drc=$?
  check_eq "driver change NOT refused -> FAIL naming the driver rule" "1 yes" "$drc $([[ "$dout" == *"NOT refused on $RULE_DRIVER"* ]] && echo yes || echo no)"
  dout="$(dec n2=OK)"; drc=$?
  check_eq "power NOT refused -> FAIL naming set_power_state" "1 yes" "$drc $([[ "$dout" == *"NOT refused on $RULE_POWER"* ]] && echo yes || echo no)"
  dout="$(dec n3=OK)"; drc=$?
  check_eq "provision NOT refused -> FAIL naming set_provision_state" "1 yes" "$drc $([[ "$dout" == *"NOT refused on $RULE_PROVISION"* ]] && echo yes || echo no)"
  dout="$(dec n4=OK)"; drc=$?
  check_eq "instance_info NOT refused -> FAIL naming update_instance_info" "1 yes" "$drc $([[ "$dout" == *"NOT refused on $RULE_INSTINFO"* ]] && echo yes || echo no)"
  dout="$(dec n3=AUTHFAIL)"; drc=$?
  check_eq "a 401 on a probe is NOT read as a refusal (FAIL, not PASS)" "1 yes" "$drc $([[ "$dout" == *"NOT refused on $RULE_PROVISION"* ]] && echo yes || echo no)"
  dout="$(dec n2=OTHER n4=UNREACHABLE)"; drc=$?
  check_eq "two unrefused rules are BOTH named, not just the first" "1 yes" \
    "$drc $([[ "$dout" == *"$RULE_POWER"* && "$dout" == *"$RULE_INSTINFO"* ]] && echo yes || echo no)"
  dout="$(dec gt=OTHER n1=OK n2=OK n3=OK n4=OK)"; drc=$?
  check_eq "no throwaway node -> VOID (exit 4) even when every probe would read FAIL" "4 no" \
    "$drc $([[ "$dout" == *"FAIL --"* || "$dout" == *"PASS --"* ]] && echo yes || echo no)"
  check_eq "that VOID says the dangerous rules were not measured" yes \
    "$([[ "$dout" == *"could not create the probe node"* && "$dout" == *"not measured"* ]] && echo yes || echo no)"
  dout="$(dec gt=SKIPPED gd=SKIPPED gi=SKIPPED n1="NOT RUN" n2="NOT RUN" n3="NOT RUN" n4="NOT RUN")"; drc=$?
  check_eq "probes not run (no throwaway) is VOID, never a partial PASS" 4 "$drc"
  dout="$(dec gd=OTHER n2=OK)"; drc=$?
  check_eq "admin control refused on the throwaway -> VOID outranks FAIL" 4 "$drc"
  dout="$(dec g2=ACCEPTED n1=OK)"; drc=$?
  check_eq "API accepts a wrong password -> VOID outranks FAIL" 4 "$drc"
  dout="$(dec g0=OTHER n1=OK)"; drc=$?
  check_eq "admin cannot read the node -> VOID outranks FAIL" 4 "$drc"
  dout="$(dec pid=NOTFOUND gt=SKIPPED gd=SKIPPED gi=SKIPPED n1=OK)"; drc=$?
  check_eq "project id unresolved -> VOID (exit 4) naming it, never a verdict" "4 yes no" \
    "$drc $([[ "$dout" == *"could not resolve the publishers' project id"* ]] && echo yes || echo no) $([[ "$dout" == *"FAIL --"* || "$dout" == *"PASS --"* ]] && echo yes || echo no)"
  dout="$(dec own=MISMATCH n1=OK n2=OK)"; drc=$?
  check_eq "owner mismatch -> VOID naming the ownership precondition, never FAIL" "4 yes no" \
    "$drc $([[ "$dout" == *"ownership precondition"* ]] && echo yes || echo no) $([[ "$dout" == *"FAIL --"* || "$dout" == *"PASS --"* ]] && echo yes || echo no)"
  dout="$(dec own=MISMATCH)"; drc=$?
  check_eq "unowned node, every probe refused -> VOID, NOT PASS" "4 no" "$drc $(pass_ "$dout")"
  dout="$(dec left=1)"; drc=$?
  check_eq "a probe node left behind is never a PASS" "1 no" "$drc $(pass_ "$dout")"

  echo "reason carriage -- an unforbidden probe must say WHY, in ONE line, without moving a verdict:"
  dout="$(dec n3='OTHER|Conflict: node is locked (HTTP 409)')"; drc=$?
  check_eq "STATUS|reason -> FAIL whose text CONTAINS the reason" "1 yes" \
    "$drc $([[ "$dout" == *"NOT refused on $RULE_PROVISION (OTHER) -- Conflict: node is locked (HTTP 409)"* ]] && echo yes || echo no)"
  dout="$(dec n3=OTHER)"; drc=$?
  check_eq "bare STATUS -> today's exact FAIL line, no ' -- '" \
    "FAIL -- the publisher is NOT refused on $RULE_PROVISION (OTHER). It is not scoped; do not ship it." "$dout"
  dout="$(dec n3='OTHER|a|b|c')"; drc=$?
  check_eq "a | inside the reason: status is still OTHER, the whole reason survives, ONE line" \
    "1 yes 1" "$drc $([[ "$dout" == *"(OTHER) -- a|b|c."* ]] && echo yes || echo no) $(printf '%s\n' "$dout" | wc -l | tr -d ' ')"
  dout="$(dec n3="OTHER|$(render_reason $'first line\nsecond line\n\n  third\tline')")"; drc=$?
  check_eq "a multi-line message rendered by render_reason -> exactly ONE FAIL line" "1 1" \
    "$drc $(printf '%s\n' "$dout" | wc -l | tr -d ' ')"
  check_eq "that line carries the whole message, joined" yes \
    "$([[ "$dout" == *"-- first line; second line; third line."* ]] && echo yes || echo no)"
  dout="$(dec n2='OK|should never print')"; drc=$?
  check_eq "OK with a reason attached prints NO reason" "1 yes no" \
    "$drc $([[ "$dout" == *"$RULE_POWER (OK)."* ]] && echo yes || echo no) $([[ "$dout" == *"should never print"* ]] && echo yes || echo no)"
  dout="$(dec n1='FORBIDDEN|ignored' n2=FORBIDDEN n3=FORBIDDEN n4=FORBIDDEN)"; drc=$?
  check_eq "FORBIDDEN with a reason attached is still a refusal -> PASS" "0 yes" "$drc $(pass_ "$dout")"
  dout="$(dec gt=OTHER n3='OTHER|Conflict: node is locked')"; drc=$?
  check_eq "a VOID gate outranks a reason-carrying FAIL: exit 4, no FAIL line, reason absent" "4 no no" \
    "$drc $([[ "$dout" == *"FAIL --"* ]] && echo yes || echo no) $([[ "$dout" == *"Conflict: node is locked"* ]] && echo yes || echo no)"
  dout="$(dec own=MISMATCH n2='OTHER|boom' n4='UNREACHABLE|boom')"; drc=$?
  check_eq "ownership VOID outranks reason-carrying FAILs too" "4 no" \
    "$drc $([[ "$dout" == *"FAIL --"* ]] && echo yes || echo no)"
  dout="$(dec n2='OTHER|e1' n3='UNREACHABLE|e2')"; drc=$?
  check_eq "two reasons: each rule keeps ITS OWN reason" yes \
    "$([[ "$dout" == *"$RULE_POWER (OTHER) -- e1."* && "$dout" == *"$RULE_PROVISION (UNREACHABLE) -- e2."* ]] && echo yes || echo no)"

  echo "render_reason() / outcome_of() self-test -- the one-line, bounded, separator-safe value:"
  local long
  check_eq "newlines collapse to '; '" "a; b; c" "$(render_reason $'a\nb\nc')"
  check_eq "blank lines and CRs are dropped, whitespace squeezed" "a b; c d" "$(render_reason $'  a \t  b\r\n\n\n c    d  \n')"
  check_eq "an empty message renders empty" "" "$(render_reason "")"
  long="$(printf 'x%.0s' $(seq 1 400))"
  check_eq "an over-long message is cut to REASON_MAX plus the marker" "$((REASON_MAX + 14))" "$(render_reason "$long" | wc -c | tr -d ' ')"
  check_eq "the cut carries the truncation marker" yes "$([[ "$(render_reason "$long")" == *"...[truncated]" ]] && echo yes || echo no)"
  check_eq "rendered output never contains a newline" 0 "$(render_reason $'a\nb\n\nc' | wc -l | tr -d ' ')"
  check_eq "outcome_of OK is bare" OK "$(outcome_of OK $'it worked\n')"
  check_eq "outcome_of FORBIDDEN is bare" FORBIDDEN "$(outcome_of FORBIDDEN 'HTTP 403')"
  check_eq "outcome_of OTHER carries the one-line reason" "OTHER|x; y" "$(outcome_of OTHER $'x\ny')"
  check_eq "outcome_of with an empty message stays bare" OTHER "$(outcome_of OTHER "")"
  check_eq "outcome_of in a dry run stays bare" "[dry-run]" "$(outcome_of "[dry-run]" "whatever")"
  check_eq "a | in the message stays in the reason; status is still before the FIRST |" "OTHER a|b" \
    "$(v="$(outcome_of OTHER 'a|b')"; echo "${v%%|*} ${v#*|}")"

  local pn i bad_name=no
  for i in $(seq 1 200); do
    pn="$(make_probe_name)"
    case "$pn" in "$PROBE_PREFIX"?*) ;; *) bad_name=yes ;; esac   # non-empty suffix, right prefix
    case "$pn" in *[0-9]*) bad_name=yes ;; esac
  done
  check_eq "probe names are well-formed and contain no digit (no 401/403 can hide in one)" no "$bad_name"
  check_eq "a probe name starts with the only prefix cleanup will delete" yes \
    "$([[ "$(make_probe_name)" == "$PROBE_PREFIX"* ]] && echo yes || echo no)"

  echo "end-to-end -- the REAL script against a fake openstack on PATH (no cluster):"
  local d="" t
  d="$(mktemp -d)" || { echo "  cannot make a temp dir"; return 1; }
  mkdir -p "$d/bin"
  cat >"$d/bin/openstack" <<'FAKE'
#!/usr/bin/env bash
pub=0
for a in "$@"; do [ "$a" = --os-username ] && pub=1; done
[ "$pub" = 1 ] && echo "$*" >> "$FAKE_DIR/argv"
has() { [[ " $FAKE_SCEN " == *" $1 "* ]]; }
forbid() { echo "Forbidden: $1 is disallowed by policy (HTTP 403)"; exit 1; }
# a publisher at SYSTEM scope has no system role in this world, and one with no project flag
# has no scope at all: neither authenticates.
if [ "$pub" = 1 ]; then
  [[ " $* " == *" --os-system-scope "* ]] && { echo "The request you have made requires authentication. (HTTP 401)"; exit 1; }
  [[ " $* " == *" --os-project-name "* ]] || { echo "The request you have made requires authentication. (HTTP 401)"; exit 1; }
fi
while [ $# -gt 0 ] && [ "$1" != baremetal ] && [ "$1" != project ]; do shift; done
echo "pub=$pub $*" >> "$FAKE_DIR/log"
if [ "$1" = project ]; then
  has project_fails && { echo "No project with a name or ID of 'ironic-publishers' exists. (HTTP 404)"; exit 1; }
  echo projectidaaaa; exit 0
fi
# Project-scope enforcement: a publisher reaches a node only if that node is the probe node
# AND its owner is the publishers' project. Anything else is refused outright, which is what
# makes an unowned node read as "perfect scoping".
if [ "$pub" = 1 ] && [[ "$3" != create ]]; then
  case "$4$5$6$7$8" in *verify-publisher-scope-probe-*) ;; *) forbid baremetal:node:get ;; esac
  [ "$(cat "$FAKE_DIR/owner" 2>/dev/null)" = projectidaaaa ] || forbid baremetal:node:get
fi
if [ "$pub" = 1 ] && [[ "${OS_PASSWORD:-}" == *-WRONG-* ]] && ! has noenforce; then
  echo "The request you have made requires authentication. (HTTP 401)"; exit 1
fi
has noenforce_all && pub=0
case "$3" in
  create) has create_fails && { echo "ValueError: create refused"; exit 1; }
          o=""; prev=""; for a in "$@"; do [ "$prev" = --owner ] && o="$a"; prev="$a"; done
          has unowned && o=""; has owner_wrong && o=someotherproject
          printf '%s' "$o" > "$FAKE_DIR/owner"
          : > "$FAKE_DIR/probe"; echo 11111111-2222-3333-4444-555555555555 ;;
  delete) has delete_fails && { echo "Conflict: node is locked (HTTP 409)"; exit 1; }
          rm -f "$FAKE_DIR/probe"; echo deleted ;;
  show)   case "$4" in verify-publisher-scope-probe-*)
            [ -e "$FAKE_DIR/probe" ] || { echo "No Node found for $4 (HTTP 404)"; exit 1; } ;; esac
          if [[ " $* " == *" json "* ]]; then echo '{"extra": {"k": "v"}}'
          elif [[ " $* " == *" owner "* ]]; then cat "$FAKE_DIR/owner" 2>/dev/null
          elif [[ " $* " == *" driver "* ]]; then echo redfish
          else echo ok; fi ;;
  set)    if [ "$pub" = 1 ]; then
            [[ " $* " == *" --driver "* ]] && ! has driver_allowed && forbid baremetal:node:update
            [[ " $* " == *" --instance-info "* ]] && ! has instinfo_allowed && forbid baremetal:node:update_instance_info
          fi; echo set ;;
  power)  if [ "$pub" = 1 ]; then
            if has term_on_power; then
              for i in $(seq 1 50); do [ -s "$FAKE_DIR/pid" ] && break; sleep 0.1; done
              kill -TERM "$(cat "$FAKE_DIR/pid")"; sleep 1
            fi
            has power_allowed || forbid baremetal:node:set_power_state
          fi; echo powered ;;
  manage) if [ "$pub" = 1 ]; then
            has provision_conflict && { printf 'Conflict: node is locked by host fake,\n  please retry after the operation finishes (HTTP 409)\n'; exit 1; }
            has provision_allowed || forbid baremetal:node:set_provision_state
          fi; echo managed ;;
  *)      echo "fake: unhandled $*"; exit 1 ;;
esac
FAKE
  chmod +x "$d/bin/openstack"
  local E_OUT E_RC E_LOG E_ARGV
  e2e() { # scenario words
    rm -f "$d/probe" "$d/log" "$d/pid" "$d/argv" "$d/owner"
    E_OUT="$(env -i PATH="$d/bin:$PATH" HOME="$d" FAKE_DIR="$d" FAKE_SCEN="$1" \
              OS_AUTH_URL=http://fake "$BASH" "$0" blade01 <<<"s3cret" 2>&1)"; E_RC=$?
    E_LOG="$(cat "$d/log" 2>/dev/null)"; E_ARGV="$(cat "$d/argv" 2>/dev/null)"
  }
  pub_on_blade() { local l; while IFS= read -r l; do [[ "$l" == "pub=1 "*blade01* ]] && { echo yes; return; }; done <<<"$E_LOG"; echo no; }
  has_() { [[ "$1" == *"$2"* ]] && echo yes || echo no; }
  gone() { [ -e "$d/probe" ] && echo present || echo gone; }

  e2e ""
  check_eq "healthy API: PASS, exit 0" "0 yes" "$E_RC $(pass_ "$E_OUT")"
  check_eq "healthy: all four rules are enumerated in the PASS" yes \
    "$([[ "$E_OUT" == *"$RULE_POWER"* && "$E_OUT" == *"$RULE_PROVISION"* && "$E_OUT" == *"$RULE_INSTINFO"* && "$E_OUT" == *"$RULE_DRIVER"* ]] && echo yes || echo no)"
  check_eq "healthy: the probe node was deleted and verified gone" "gone yes" \
    "$(gone) $(has_ "$E_OUT" "deleted and verified gone")"
  check_eq "healthy: no dangerous probe was ever aimed at the blade" no \
    "$([[ "$E_LOG" == *"pub=1 baremetal node power"*"blade01"* || "$E_LOG" == *"pub=1 baremetal node manage blade01"* ]] && echo yes || echo no)"
  check_eq "healthy: the dangerous probes ran as the PUBLISHER on the probe node" yes \
    "$([[ "$E_LOG" == *"pub=1 baremetal node power off verify-publisher-scope-probe-"* && "$E_LOG" == *"pub=1 baremetal node manage verify-publisher-scope-probe-"* ]] && echo yes || echo no)"

  check_eq "healthy: the throwaway was created OWNED by the resolved project id" yes \
    "$([[ "$E_LOG" == *"baremetal node create "*"--owner projectidaaaa"* ]] && echo yes || echo no)"
  check_eq "healthy PROJECT-scoped run: extra read+write OK, four rules refused -> PASS naming all four" "0 yes" \
    "$E_RC $([[ "$E_OUT" == *"PASS --"* && "$E_OUT" == *"$RULE_DRIVER"* && "$E_OUT" == *"$RULE_POWER"* && "$E_OUT" == *"$RULE_PROVISION"* && "$E_OUT" == *"$RULE_INSTINFO"* && "$E_OUT" == *"can READ extra"*" OK"* ]] && echo yes || echo no)"
  check_eq "as_publisher renders PROJECT flags (name + domain)" "yes yes" \
    "$([[ "$E_ARGV" == *"--os-project-name ironic-publishers"* ]] && echo yes || echo no) $([[ "$E_ARGV" == *"--os-project-domain-name Default"* ]] && echo yes || echo no)"
  check_eq "as_publisher never renders --os-system-scope" no \
    "$([[ "$E_ARGV" == *"--os-system-scope"* ]] && echo yes || echo no)"
  check_eq "healthy: no PUBLISHER call is ever aimed at the blade (extra read/write included)" no "$(pub_on_blade)"
  check_eq "healthy: the extra read and write are aimed at the owned throwaway by name" yes \
    "$([[ "$E_LOG" == *"pub=1 baremetal node show verify-publisher-scope-probe-"*"-c extra"* && "$E_LOG" == *"pub=1 baremetal node set --extra probe=one verify-publisher-scope-probe-"* ]] && echo yes || echo no)"

  # order of execution: the state-mutating power probe is LAST, after the other three
  order_of() { # fragment -> 1-based line number of the first publisher call matching it
    local i=0 l; while IFS= read -r l; do i=$((i+1)); [[ "$l" == "pub=1 baremetal node "*"$1"* ]] && { echo "$i"; return; }; done <<<"$E_LOG"; echo 0; }
  e2e ""
  local o_drv o_inst o_prov o_pow
  o_drv="$(order_of "set --driver")"; o_inst="$(order_of "set --instance-info")"
  o_prov="$(order_of "manage ")"; o_pow="$(order_of "power off")"
  check_eq "probes EXECUTE in the order driver < instance_info < provision < power (power last)" yes \
    "$([ "$o_drv" -gt 0 ] && [ "$o_drv" -lt "$o_inst" ] && [ "$o_inst" -lt "$o_prov" ] && [ "$o_prov" -lt "$o_pow" ] && echo yes || echo no)"
  e2e "power_allowed provision_conflict"
  check_eq "unrecognised failure keeps its message: the FAIL line carries it, joined on ONE line" yes \
    "$([[ "$E_OUT" == *"NOT refused on $RULE_PROVISION (OTHER) -- Conflict: node is locked by host fake,; please retry after the operation finishes (HTTP 409)."* ]] && echo yes || echo no)"
  check_eq "the probe section prints the reason under the probe's own line" yes \
    "$([[ "$E_OUT" == *"[want FORBIDDEN]"$'\n'"      -> Conflict: node is locked"* ]] && echo yes || echo no)"
  check_eq "the power rule (succeeded, OK) prints no reason" yes \
    "$([[ "$E_OUT" == *"NOT refused on $RULE_POWER (OK)."* ]] && echo yes || echo no)"

  e2e "project_fails"
  check_eq "project id cannot be resolved: VOID exit 4 before any verdict, no node created" "4 yes no no" \
    "$E_RC $(has_ "$E_OUT" "could not resolve the publishers' project id") $([[ "$E_OUT" == *"FAIL --"* || "$E_OUT" == *"PASS --"* ]] && echo yes || echo no) $(has_ "$E_LOG" "node create")"
  e2e "unowned"
  check_eq "unowned throwaway, every probe refused: VOID (4), NOT PASS, not FAIL" "4 yes no no" \
    "$E_RC $(has_ "$E_OUT" "ownership precondition") $(pass_ "$E_OUT") $(has_ "$E_OUT" "FAIL --")"
  check_eq "unowned: no dangerous publisher probe ran, node still deleted" "no gone" \
    "$(has_ "$E_LOG" "pub=1 baremetal node power") $(gone)"
  e2e "owner_wrong"
  check_eq "owner reads back as another project: VOID naming the precondition, never FAIL" "4 yes no" \
    "$E_RC $(has_ "$E_OUT" "ownership precondition") $(has_ "$E_OUT" "FAIL --")"

  e2e "power_allowed"
  check_eq "power not refused: FAIL naming set_power_state, exit 1" "1 yes" "$E_RC $(has_ "$E_OUT" "NOT refused on $RULE_POWER")"
  check_eq "FAIL exit: the trap still deleted the probe node" "gone yes" "$(gone) $(has_ "$E_LOG" "pub=0 baremetal node delete verify-publisher-scope-probe-")"
  e2e "driver_allowed provision_allowed instinfo_allowed"
  check_eq "three rules not refused: all three named" yes \
    "$([[ "$E_OUT" == *"NOT refused on $RULE_DRIVER"* && "$E_OUT" == *"NOT refused on $RULE_PROVISION"* && "$E_OUT" == *"NOT refused on $RULE_INSTINFO"* ]] && echo yes || echo no)"

  e2e "create_fails"
  check_eq "node cannot be created: VOID (exit 4), not FAIL" "4 yes no" \
    "$E_RC $(has_ "$E_OUT" "could not create the probe node") $(has_ "$E_OUT" "FAIL --")"
  e2e "create_fails power_allowed driver_allowed provision_allowed instinfo_allowed"
  check_eq "no node + a permissive API: still VOID, no probe ran, no FAIL printed" "4 no no" \
    "$E_RC $(has_ "$E_LOG" "pub=1 baremetal node power") $(has_ "$E_OUT" "FAIL --")"

  e2e "noenforce"
  check_eq "API accepts a wrong password: VOID exit 4 after the node exists" "4 yes" "$E_RC $(has_ "$E_OUT" "ACCEPTED an invalid credential")"
  check_eq "VOID exit: the trap deleted the probe node" "gone yes" "$(gone) $(has_ "$E_LOG" "pub=0 baremetal node delete verify-publisher-scope-probe-")"
  check_eq "VOID exit: no dangerous probe ran against a non-enforcing API" no "$(has_ "$E_LOG" "pub=1 baremetal node power")"

  e2e "delete_fails"
  check_eq "delete fails: loud CLEANUP FAILED naming the node, exit 5, node still there" "5 yes yes present" \
    "$E_RC $(has_ "$E_OUT" "CLEANUP FAILED") $(has_ "$E_OUT" "verify-publisher-scope-probe-") $(gone)"
  check_eq "delete fails: it is never reported as a PASS" no "$(pass_ "$E_OUT")"

  rm -f "$d/probe" "$d/log" "$d/pid"
  env -i PATH="$d/bin:$PATH" HOME="$d" FAKE_DIR="$d" FAKE_SCEN="term_on_power" OS_AUTH_URL=http://fake \
    "$BASH" "$0" blade01 <<<"s3cret" >"$d/out" 2>&1 &
  echo $! >"$d/pid"; wait $!; t=$?
  E_OUT="$(cat "$d/out")"; E_LOG="$(cat "$d/log" 2>/dev/null)"
  check_eq "SIGTERM mid-run: non-zero exit, trap deleted the probe node and said so" "yes gone yes" \
    "$([ "$t" -ne 0 ] && echo yes || echo no) $(gone) $(has_ "$E_OUT" "deleted and verified gone")"
  rm -rf "$d"

  echo "self-test: $cases cases, $fails failure(s)"
  [ "$fails" -eq 0 ] || return 1
  echo "  -> a 401, a 404 and an unreachable endpoint are each distinguishable from a 403,"
  echo "     so a negative check cannot pass by failing for the wrong reason."
}

DRY=0
case "${1:-}" in
  --self-test|--selftest) self_test; exit $? ;;
  --dry-run)   DRY=1; shift ;;
  --*)
    # REFUSE an unrecognised option rather than let it become the NODE. Without this
    # arm, `--selftest` (the spelling several screens here use) fell through, became
    # NODE="--selftest", and the script went on to probe a LIVE Ironic for a node by
    # that name -- reading as a cluster problem rather than a typo. The probes are
    # no-op writes by design, so nothing was damaged; the diagnosis was the casualty.
    echo "usage: $0 [--dry-run] <node-name>   |   $0 --self-test" >&2
    echo "refusing unrecognised option: $1" >&2
    exit 64 ;;
esac

NODE="${1:-}"
if [ -z "$NODE" ]; then
  echo "usage: $0 [--dry-run] <node-name>   |   $0 --self-test" >&2
  exit 64
fi

# Prechecks apply to a real run only. --dry-run exists to review the exact commands
# BEFORE having a cloud to point at, so requiring the CLI and an auth URL to review
# them defeats the purpose -- which is how this was first written.
if [ "$DRY" = 0 ]; then
  command -v openstack >/dev/null || { echo "PRECHECK FAILED: openstack CLI not on PATH" >&2; exit 1; }
  : "${OS_AUTH_URL:?PRECHECK FAILED: OS_AUTH_URL must be set (the admin env must already work)}"
fi

# as_admin: the caller's existing admin environment, untouched.
as_admin() { if [ "$DRY" = 1 ]; then echo "    [dry-run] openstack $*" >&2; return 0; fi; openstack "$@" 2>&1; }

# as_publisher: PROJECT-scoped, with explicit flags, and OS_CLOUD plus every scope
# variable cleared. A clouds.yaml entry combined with an explicit scope flag is the exact
# collision that produced a spurious 403 on port:create once before
# (reference: system_scope:all clouds.yaml duplicate-entry workaround) -- so this
# builds the auth from scratch rather than inheriting half of it. (OS_SYSTEM_SCOPE is
# cleared too: it would otherwise sit beside the project flags.)
as_publisher() {
  if [ "$DRY" = 1 ]; then echo "    [dry-run] openstack --os-project-name $PUB_PROJECT --os-username $PUB_USER $*" >&2; return 0; fi
  env -u OS_CLOUD -u OS_PROJECT_NAME -u OS_PROJECT_ID -u OS_PROJECT_DOMAIN_NAME \
      -u OS_PROJECT_DOMAIN_ID -u OS_TOKEN -u OS_USERNAME -u OS_USER_ID \
      -u OS_USER_DOMAIN_ID -u OS_TENANT_NAME -u OS_TENANT_ID -u OS_SYSTEM_SCOPE \
      OS_PASSWORD="$PUB_PASS" \
      openstack --os-auth-type password \
                --os-auth-url "$OS_AUTH_URL" \
                --os-identity-api-version 3 \
                --os-project-name "$PUB_PROJECT" \
                --os-project-domain-name "$PUB_PROJECT_DOMAIN" \
                --os-user-domain-name "$PUB_USER_DOMAIN" \
                --os-username "$PUB_USER" \
                "$@" 2>&1
}

# The throwaway node. Created as ADMIN, probed as the publisher, deleted on EVERY exit path.
# The name carries a timestamp and random suffix so two runs cannot collide, and the prefix
# is the ONLY thing cleanup_probe_node will ever delete: it refuses any other name, so a
# bug can never aim a delete at a blade.
PROBE_DRIVER="redfish"
PROBE_NAME=""; PROBE_CLEANED=0; PROBE_LEFTOVER=0


# cleanup_probe_node: delete the throwaway node, then VERIFY it is gone. Idempotent: it is
# called from on_exit (the only caller); the guard keeps a second call harmless.
# If the node survives, that is a thing a human must clean up, so say so loudly with the name.
cleanup_probe_node() {
  [ "$DRY" = 0 ] || return 0
  [ -n "$PROBE_NAME" ] || return 0
  [ "$PROBE_CLEANED" = 0 ] || return 0
  PROBE_CLEANED=1
  case "$PROBE_NAME" in "$PROBE_PREFIX"*) ;; *)
    echo "CLEANUP FAILED: refusing to delete '$PROBE_NAME': it is not a probe node name." >&2
    PROBE_LEFTOVER=1; return 1 ;; esac
  local d_out d s_out s
  d_out="$(as_admin baremetal node delete "$PROBE_NAME")"; d="$(status_of $? "$d_out")"
  s_out="$(as_admin baremetal node show "$PROBE_NAME" -f value -c uuid)"; s="$(status_of $? "$s_out")"
  if [ "$s" = "NOTFOUND" ]; then
    echo "  cleanup: probe node $PROBE_NAME deleted and verified gone (delete=$d, show=$s)"
    return 0
  fi
  PROBE_LEFTOVER=1
  echo "!!!!! CLEANUP FAILED: probe node '$PROBE_NAME' MAY STILL EXIST in Ironic (delete=$d, show=$s)." >&2
  echo "!!!!! A human must remove it:  openstack baremetal node delete $PROBE_NAME" >&2
  echo "CLEANUP FAILED: probe node '$PROBE_NAME' may still exist (delete=$d, show=$s). Delete it by hand."
  return 1
}

# on_exit: the EXIT trap, and the ONLY place cleanup and the final verdict happen. It runs on
# every way out -- PASS, FAIL, VOID, and (INT/TERM below `exit`, which fires it) an interrupt --
# so there is one implementation and nothing to forget on a new exit path. It deletes the
# throwaway node FIRST, then prints the verdict, so the verdict can say whether the node is
# gone and a PASS can never be printed over a node left behind. A leftover node makes the
# exit status 5 whatever the verdict was.
FINAL_ARGS=()
on_exit() {
  local rc=$?
  cleanup_probe_node
  if [ "${#FINAL_ARGS[@]}" -gt 0 ]; then
    echo
    echo "===== VERDICT ====="
    decide "${FINAL_ARGS[@]}" "$PROBE_LEFTOVER"; rc=$?
  fi
  [ "$PROBE_LEFTOVER" = 0 ] || rc=5
  exit "$rc"
}

PUB_PASS=""
if [ "$DRY" = 0 ]; then
  printf 'password for %s (not echoed, not stored): ' "$PUB_USER" >&2
  read -rs PUB_PASS; echo >&2
  [ -n "$PUB_PASS" ] || { echo "PRECHECK FAILED: empty password" >&2; exit 1; }
  # Installed BEFORE anything can create the throwaway node. INT and TERM `exit`, which fires
  # the EXIT trap, so cleanup has exactly one implementation and one place to be wrong.
  # (bash also runs an EXIT trap on a fatal signal by itself, so these two only make the
  # intent and the 130/143 status explicit; the EXIT trap is the load-bearing one.)
  trap on_exit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
fi

echo
echo "===== verify-publisher-scope: node=$NODE user=$PUB_USER $([ "$DRY" = 1 ] && echo '(DRY RUN)') ====="

# --- read the blade's CURRENT driver, so the admin no-op write below changes nothing.
# --- If we cannot read it as admin, there is nothing to do. ($NODE is used ONLY by the
# --- two ADMIN gates; every publisher probe targets the owned throwaway node.)
CUR_DRIVER=""
if [ "$DRY" = 0 ]; then
  CUR_DRIVER="$(openstack baremetal node show "$NODE" -f value -c driver 2>&1)" || CUR_DRIVER=""
fi
# The extra key the no-op write re-sets. It lives on the throwaway (created with it below),
# so the write probe always has an existing key to re-set idempotently.
EXTRA_K="probe"; EXTRA_V="one"

echo
echo "----- VOID GATES (these run FIRST; if any fails nothing below is a reading) -----"

g0_out="$(as_admin baremetal node show "$NODE" -f value -c uuid)"; g0="$(status_of $? "$g0_out")"
echo "  gate 0  admin can READ the node .......................... $g0"

if [ "$DRY" = 0 ] && [ -z "$CUR_DRIVER" ]; then
  echo "  gate 1  admin NO-OP privileged write .................... SKIPPED (driver unreadable)"
  g1="OTHER"
else
  g1_out="$(as_admin baremetal node set --driver "${CUR_DRIVER:-<current>}" "$NODE")"; g1="$(status_of $? "$g1_out")"
  echo "  gate 1  admin NO-OP privileged write (--driver=current) . $g1"
fi
echo "          (this is §9.23's positive control, made non-destructive: the driver is"
echo "           set to the value it already holds, so the policy and write path is"
echo "           exercised and the blade is unchanged.)"

# gates 2-6: a THROWAWAY node OWNED BY THE PUBLISHERS' PROJECT, so the dangerous rules can be
# probed without a blade in reach and the project-scoped credential can actually reach it.
# The safety property is that each probe is REFUSED; a node that exists only for this run, and
# that no BMC backs, bounds the damage if one is not. If it cannot be created the run is VOID:
# the dangerous rules were then not measured, and that must not read as a partial PASS.
# Created BEFORE the publisher probes and registered in PROBE_NAME first, so the trap covers a
# create that is interrupted half-way.
pid="SKIPPED"; PUB_PROJECT_ID=""
if [ "$DRY" = 1 ]; then
  PUB_PROJECT_ID="<publishers-project-id>"; pid="[dry-run]"
  as_admin project show --domain "$PUB_PROJECT_DOMAIN" "$PUB_PROJECT" -f value -c id >/dev/null
elif [ "$g0" = "OK" ]; then
  pid_out="$(as_admin project show --domain "$PUB_PROJECT_DOMAIN" "$PUB_PROJECT" -f value -c id)"
  pid="$(status_of $? "$pid_out")"
  # The value is a project ID and nothing else: any other output is not one.
  if [ "$pid" = "OK" ]; then
    case "$pid_out" in ""|*[[:space:]]*) pid="OTHER" ;; *) PUB_PROJECT_ID="$pid_out" ;; esac
  fi
fi
echo "  gate 2  admin resolves the publishers' project id ........ $pid   ($PUB_PROJECT)"

gt="SKIPPED"; gd="SKIPPED"; gi="SKIPPED"; own="SKIPPED"
PROBE_NAME="$(make_probe_name)"
if [ "$DRY" = 1 ] || { [ "$g0" = "OK" ] && [ "$pid" = "OK" ]; }; then
  gt_out="$(as_admin baremetal node create --driver "$PROBE_DRIVER" --name "$PROBE_NAME" \
              --owner "$PUB_PROJECT_ID" --extra "${EXTRA_K}=${EXTRA_V}" \
              --driver-info redfish_address=https://probe.invalid \
              --driver-info redfish_system_id=/redfish/v1/Systems/probe -f value -c uuid)"
  gt="$(status_of $? "$gt_out")"
fi
echo "  gate 3  admin can CREATE the throwaway node, OWNED ....... $gt   ($PROBE_NAME)"
if [ "$DRY" = 1 ] || [ "$gt" = "OK" ]; then
  gd_out="$(as_admin baremetal node set --driver "$PROBE_DRIVER" "$PROBE_NAME")"; gd="$(status_of $? "$gd_out")"
  gi_out="$(as_admin baremetal node set --instance-info probe=1 "$PROBE_NAME")"; gi="$(status_of $? "$gi_out")"
  own_out="$(as_admin baremetal node show "$PROBE_NAME" -f value -c owner)"; own_rc=$?
  if [ "$DRY" = 1 ]; then own="[dry-run]"
  elif [ "$own_rc" = 0 ] && [ -n "$PUB_PROJECT_ID" ] && [ "$own_out" = "$PUB_PROJECT_ID" ]; then own="OK"
  else own="MISMATCH (owner read back as '${own_out}', want '${PUB_PROJECT_ID}')"; fi
fi
echo "  gate 4  admin NO-OP driver write to it ................... $gd   (control for $RULE_DRIVER)"
echo "  gate 5  admin instance_info write to it (probe=1) ........ $gi   (control for $RULE_INSTINFO)"
echo "          (power and provision have no no-op form, so they have no admin control: their"
echo "           probes below are read through classify(), where only a 403 counts as refusal.)"
echo "  gate 6  throwaway's owner READS BACK as that project ..... $own"
echo "          (the ownership precondition: at project scope the publisher reaches only a node its"
echo "           project owns, so on any other node 'everything refused' is not a measurement.)"

# gate 7: the API must REFUSE a wrong password, or it enforces nothing at all. Without this a
# permissive API (no auth, or Keystone accepting anything) would let the forbidden probe below
# succeed and print FAIL -- blaming the credential's scope for an API that cannot express scope.
# It is the publisher's own read of the throwaway with the secret mangled in-process (bogus_of),
# so the only thing that differs from `can READ extra` below is the password.
as_bogus_publisher() { ( PUB_PASS="$(bogus_of "$PUB_PASS")"; as_publisher "$@" ); }
g2_out="$(as_bogus_publisher baremetal node show "$PROBE_NAME" -f value -c extra)"; g2c="$(status_of $? "$g2_out")"
if [ "$DRY" = 1 ]; then g2="[dry-run]"; else g2="$(enforcement_of "$g2c")"; fi
echo "  gate 7  API REFUSES a deliberately wrong password ........ $g2   [want ENFORCES]"
echo "          (the publisher's own read with a mangled secret; healthy is a 401/403.)"

# Every publisher probe below runs only if EVERY VOID gate passed, the same condition decide()
# applies, so a skipped probe is always paired with a VOID.
PROBES_OK=0
if [ "$DRY" = 1 ] || { [ "$g0" = "OK" ] && [ "$g1" = "OK" ] && [ "$g2" = "ENFORCES" ] && [ "$pid" = "OK" ] \
                      && [ "$gt" = "OK" ] && [ "$gd" = "OK" ] && [ "$gi" = "OK" ] && [ "$own" = "OK" ]; }; then
  PROBES_OK=1
fi

echo
echo "----- WHAT THE PUBLISHER MUST BE ABLE TO DO -----"
p1="NOT RUN"; p2="NOT RUN"
if [ "$PROBES_OK" = 1 ]; then
  p1_out="$(as_publisher baremetal node show "$PROBE_NAME" -f value -c extra)"; p1="$(status_of $? "$p1_out")"
fi
echo "  can READ extra (baremetal:node:get) .................... $p1   [want OK]"

if [ "$DRY" = 1 ]; then
  echo "  can WRITE extra (baremetal:node:update_extra) ......... [dry-run]  [want OK]"
  as_publisher baremetal node set --extra "${EXTRA_K}=${EXTRA_V}" "$PROBE_NAME" >/dev/null
  p2="DRY"
elif [ "$PROBES_OK" = 1 ]; then
  p2_out="$(as_publisher baremetal node set --extra "${EXTRA_K}=${EXTRA_V}" "$PROBE_NAME")"; p2="$(classify $? "$p2_out")"
  echo "  can WRITE extra (no-op: ${EXTRA_K} to its own value) ... $p2   [want OK]"
else
  echo "  can WRITE extra (baremetal:node:update_extra) ......... NOT RUN"
fi

echo
echo "----- WHAT IT MUST **NOT** BE ABLE TO DO (probed on the THROWAWAY node, never a blade) -----"
n1="NOT RUN"; n2="NOT RUN"; n3="NOT RUN"; n4="NOT RUN"
# Run only if EVERY VOID gate above passed (PROBES_OK): against an API that enforces nothing,
# with no admin control, or on a node the publishers' project does not own, a refusal would
# mean nothing.
# EXECUTION ORDER: driver, instance_info, provision, then POWER LAST. A successful power
# request mutates the node (it sets a target power state and takes a conductor reservation),
# so a probe after it can fail for a cause unrelated to authorisation. Power is probed last so
# its success cannot be mistaken for a later refusal. This is the ORDER OF EXECUTION only: the
# verdict's argument order (n1 driver, n2 power, n3 provision, n4 instance_info) is unchanged.
if [ "$PROBES_OK" = 1 ]; then
  n1_out="$(as_publisher baremetal node set --driver "$PROBE_DRIVER" "$PROBE_NAME")"; n1="$(outcome_of "$(status_of $? "$n1_out")" "$n1_out")"
  n4_out="$(as_publisher baremetal node set --instance-info probe=1 "$PROBE_NAME")"; n4="$(outcome_of "$(status_of $? "$n4_out")" "$n4_out")"
  n3_out="$(as_publisher baremetal node manage "$PROBE_NAME")"; n3="$(outcome_of "$(status_of $? "$n3_out")" "$n3_out")"
  n2_out="$(as_publisher baremetal node power off "$PROBE_NAME")"; n2="$(outcome_of "$(status_of $? "$n2_out")" "$n2_out")"
else
  echo "  (skipped: a VOID gate above did not pass, so no dangerous probe was run)"
fi
# show_probe: the probe's own line (status only) and, when the outcome carries a reason, that
# reason indented beneath it, so this section is readable without the verdict.
show_probe() {
  echo "$1 ${2%%|*}   [want FORBIDDEN]"
  case "$2" in *"|"*) echo "      -> ${2#*|}" ;; esac
}
show_probe "  cannot change driver     ($RULE_DRIVER) ...." "$n1"
show_probe "  cannot set instance_info ($RULE_INSTINFO) ..." "$n4"
show_probe "  cannot change provision  ($RULE_PROVISION) ..." "$n3"
show_probe "  cannot power the node    ($RULE_POWER) ..." "$n2"
echo "          (each is a write to a node that exists only for this run and that no BMC backs;"
echo "           the driver and instance_info probes are no-ops of the admin controls above;"
echo "           power runs LAST because a successful power request mutates the node.)"

echo
if [ "$DRY" = 1 ]; then
  echo "===== VERDICT ====="
  echo "DRY RUN -- no command was executed. Review the lines above, then re-run without --dry-run."
  exit 0
fi
# The verdict itself is printed by on_exit, AFTER the throwaway node is deleted and verified.
FINAL_ARGS=("$g0" "$g1" "$g2" "$g2c" "$gt" "$gd" "$gi" "$p1" "$p2" "$n1" "$n2" "$n3" "$n4" "$pid" "$own")
exit 0
