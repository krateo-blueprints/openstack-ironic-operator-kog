#!/usr/bin/env bash
# lab-probe-receiver-questions.sh -- one bounded window on the stopped ironic-kog lab.
#
#   ~/krateo/heavy.sh ./scripts/lab-probe-receiver-questions.sh
#   ./scripts/lab-probe-receiver-questions.sh --dry-run     # touches no container
#
# A local kind cluster is a heavy job for its WHOLE life (~/krateo/HEAVY-JOBS.md), so this script
# is the entire window: install trap -> docker start -> probe -> docker stop. Run it under heavy.sh.
#
# Hard constraints (each one is checked by --dry-run where it can be):
#   * the only container verbs are `start`, `stop`, `inspect`, `exec` (curl, read-only) -- never a
#     kind cluster delete, and no flag or env var selects another cluster or another verb;
#   * ~/.kube/config is never written: the kubeconfig is exported under the results directory and
#     every kubectl call passes --kubeconfig and --context;
#   * Ironic is only ever READ (GET). No power operation, no Keystone POST. A probe that would need
#     a write prints "VOID: would require a write" and names the write;
#   * every wait is bounded (kubectl --request-timeout, curl --max-time, counted loops, one global
#     window budget). No gtimeout: it is not installed here, the bounds are in the loops.
#
# Verdicts: PASS | FAIL | VOID ("could not observe"). VOID is evaluated before PASS. Exit codes:
#   0 all PASS | 1 at least one FAIL | 3 no FAIL but at least one VOID | 2 usage/precheck/refused.
# A VOID never shares an exit code with a finding, and is never a pass.
#
# Raw bodies are written to a 0700 results directory OUTSIDE the repo (a node body can carry
# driver_info). The Keystone token is passed to curl on stdin and is never written anywhere.

set -u -o pipefail
umask 077

# ---- constants: deliberately not overridable from the environment ------------------------------
readonly CONTAINER="ironic-kog-control-plane"
readonly CLUSTER_NAME="ironic-kog"
readonly KCTX="kind-ironic-kog"
readonly IRONIC_NS="openstack"
readonly IRONIC_PORT=6385
readonly MICROVERSION="1.109"
readonly WINDOW_BUDGET_S=900          # whole window, start to stop
readonly API_WAIT_TRIES=24            # x 5 s
readonly IRONIC_WAIT_TRIES=24         # x 5 s
readonly REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
readonly FIXTURES="$REPO/tests/lab-probe-receiver-questions"
readonly RESULTS_ROOT="$HOME/krateo/lab-probe-results/receiver-questions"

export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
unset KUBECONFIG
GREP=/usr/bin/grep

# kind -> "oas-file|collection-path|list-key"; the single-resource GET path comes from the OAS.
KINDS=(node port portgroup allocation deploy_template power)
declare_kind() {
  case "$1" in
    node)            echo "ironic-node.yaml|/v1/nodes|nodes" ;;
    port)            echo "ironic-port.yaml|/v1/ports|ports" ;;
    portgroup)       echo "ironic-portgroup.yaml|/v1/portgroups|portgroups" ;;
    allocation)      echo "ironic-allocation.yaml|/v1/allocations|allocations" ;;
    deploy_template) echo "ironic-deploy-template.yaml|/v1/deploy_templates|deploy_templates" ;;
    power)           echo "ironic-power.yaml|/v1/nodes|nodes" ;;
  esac
}

DOCKER=docker          # replaced by a recorder ONLY inside the dry-run trap test
DRY=0
WE_STARTED=0
FINAL_RC=""
RES=""
KC=""
START_EPOCH=$(date +%s)

die()  { printf 'ERROR: %s\n' "$*" >&2; exit 2; }
note() { printf '%s\n' "$*"; }

# ---- verdicts -----------------------------------------------------------------------------------
VERDICTS=""    # tab-separated lines: probe<TAB>verdict<TAB>reason
verdict() {    # $1 probe  $2 PASS|FAIL|VOID  $3 reason
  case "$2" in PASS|FAIL|VOID) ;; *) die "internal: bad verdict '$2'" ;; esac
  VERDICTS="${VERDICTS}$1"$'\t'"$2"$'\t'"$3"$'\n'
  printf '[%s] %s: %s\n' "$2" "$1" "$3"
  [ -n "$RES" ] && printf '%s\t%s\t%s\n' "$1" "$2" "$3" >> "$RES/verdicts.tsv"
}

summarise() {   # VOID first, then FAIL, then PASS -- the order is the gate
  local v
  printf '\n== verdicts (VOID first, then FAIL, then PASS) ==\n'
  for v in VOID FAIL PASS; do
    printf '%s' "$VERDICTS" | awk -F'\t' -v v="$v" '$2==v {printf "  %-4s %s -- %s\n", $2, $1, $3}'
  done
  local nfail nvoid
  nfail=$(printf '%s' "$VERDICTS" | awk -F'\t' '$2=="FAIL"' | wc -l | tr -d ' ')
  nvoid=$(printf '%s' "$VERDICTS" | awk -F'\t' '$2=="VOID"' | wc -l | tr -d ' ')
  if   [ "$nfail" -gt 0 ]; then return 1
  elif [ "$nvoid" -gt 0 ]; then return 3
  else return 0; fi
}

# ---- python helper: OAS parsing and key-set diff (stdin-free, -I = no cwd imports) --------------
read -r -d '' PYSRC <<'PY'
import sys, json, yaml

def load(f):
    with open(f) as fh:
        return yaml.safe_load(fh)

def deref(doc, s):
    seen = 0
    while isinstance(s, dict) and "$ref" in s:
        node = doc
        for part in s["$ref"].lstrip("#/").split("/"):
            node = node[part]
        s = node
        seen += 1
        if seen > 20:
            raise SystemExit("ref loop")
    return s

def props(doc, s):
    s = deref(doc, s)
    out = {}
    for sub in s.get("allOf", []):
        out.update(props(doc, sub))
    out.update(s.get("properties", {}) or {})
    return out

def single_get(doc):
    for path, item in doc["paths"].items():
        if "{" in path and "get" in item:
            ok = item["get"]["responses"].get("200", {})
            sch = ok.get("content", {}).get("application/json", {}).get("schema")
            if sch is not None:
                return path, sch
    return None, None

cmd = sys.argv[1]
try:
    if cmd == "oasinfo":
        doc = load(sys.argv[2])
        path, sch = single_get(doc)
        if path is None:
            print(json.dumps({"path": None}))
            sys.exit(3)
        if not path.endswith("}") or path.count("{") != 1:
            print(json.dumps({"path": path, "error": "template does not end in one {param}"}))
            sys.exit(4)
        print(json.dumps({"path": path, "prefix": path[:path.index("{")],
                          "keys": sorted(props(doc, sch))}))
    elif cmd == "keydiff":
        doc = load(sys.argv[2])
        path, sch = single_get(doc)
        if path is None:
            print(json.dumps({"error": "no single-resource GET declared"}))
            sys.exit(3)
        with open(sys.argv[3]) as fh:
            body = json.load(fh)
        if not isinstance(body, dict):
            print(json.dumps({"error": "body is not a JSON object"}))
            sys.exit(4)
        declared = set(props(doc, sch))
        sent = set(body)
        print(json.dumps({"declared_path": path,
                          "declared": sorted(declared), "sent": sorted(sent),
                          "sent_not_declared": sorted(sent - declared),
                          "declared_not_sent": sorted(declared - sent)}))
    else:
        sys.exit(5)
except SystemExit:
    raise
except Exception as e:  # a parse failure must be loud and distinct, never an empty diff
    print(json.dumps({"error": "%s: %s" % (type(e).__name__, e)}))
    sys.exit(4)
PY
pyrun() { python3 -I -c "$PYSRC" "$@"; }

# ---- probe 1 parsing: one kind, given a body file ------------------------------------------------
# Prints a one-line verdict through verdict(); writes $2.diff.json. $1 kind, $2 body file, $3 url used.
p1_diff() {
  local kind="$1" body="$2" url="$3" spec oas out rc nu nm bytes empty
  spec=$(declare_kind "$kind"); oas="$REPO/oas/${spec%%|*}"
  # Body-length column (oasgen-provider #1080 path B): is a 2xx GET body EMPTY? Recorded for every kind,
  # whether or not the diff then runs. An empty 2xx is a successful read of NOTHING; a non-object body is a
  # parse failure. They are different observations and get different verdict text.
  bytes=$(wc -c < "$body" | tr -d ' ')
  if [ -z "$(tr -d '[:space:]' < "$body")" ]; then empty=EMPTY; else empty=non-empty; fi
  [ -n "${P1_COLS:-}" ] && printf '%s\t%s\t%s\t%s\n' "$kind" "$url" "$bytes" "$empty" >> "$P1_COLS"
  if [ "$empty" = EMPTY ]; then
    verdict "probe1/$kind" VOID "EMPTY 2xx body ($bytes bytes): the read succeeded and returned nothing, so there is no key set to diff (not a parse failure); url=$url"
    return
  fi
  out=$(pyrun keydiff "$oas" "$body"); rc=$?
  printf '%s\n' "$out" > "$body.diff.json"
  if [ "$rc" -ne 0 ]; then
    verdict "probe1/$kind" VOID "NON-OBJECT/UNPARSEABLE body ($bytes bytes, non-empty): diff could not run (py rc=$rc): $(printf '%s' "$out" | head -c 200); url=$url"
    return
  fi
  nu=$(printf '%s' "$out" | jq -r '.sent_not_declared|length')
  nm=$(printf '%s' "$out" | jq -r '.declared_not_sent|length')
  if [ "$nu" = 0 ] && [ "$nm" = 0 ]; then
    verdict "probe1/$kind" PASS "key sets identical; url=$url oas=${spec%%|*}"
  else
    verdict "probe1/$kind" FAIL "vendor sent but undeclared: $(printf '%s' "$out" | jq -c '.sent_not_declared'); declared but not sent: $(printf '%s' "$out" | jq -c '.declared_not_sent'); url=$url oas=${spec%%|*}"
  fi
}

# ---- probe 2 parsing: reduced secrets file -> counts --------------------------------------------
# Echoes: inspected without_field empty_field total ; names go to stdout of p2_names.
P2_SELECT='[.[] | select(.component=="kubeadm-pki" or (.name|endswith("-kubeadm-pki")))]'
p2_counts() {   # $1 reduced-secrets json
  jq -r "$P2_SELECT as \$p | [(\$p|length), ([\$p[]|select(.certKeyBytes==null)]|length), ([\$p[]|select(.certKeyBytes==0)]|length), length] | @tsv" "$1"
}
p2_names() { jq -r "$P2_SELECT | .[] | \"\\(.namespace)/\\(.name) cert-key=\\(if .certKeyBytes==null then \"ABSENT\" elif .certKeyBytes==0 then \"EMPTY\" else \"present\" end)\"" "$1"; }

p2_verdict() {  # $1 reduced-secrets json
  local c total insp absent empty
  c=$(p2_counts "$1") || { verdict probe2 VOID "could not parse the reduced secrets file"; return; }
  insp=$(printf '%s' "$c" | cut -f1); absent=$(printf '%s' "$c" | cut -f2)
  empty=$(printf '%s' "$c" | cut -f3); total=$(printf '%s' "$c" | cut -f4)
  if [ "$total" -eq 0 ]; then verdict probe2 VOID "instrument check failed: the Secret list is empty (cluster has no Secrets at all)"; return; fi
  if [ "$insp" -eq 0 ]; then
    verdict probe2 VOID "this lab cannot answer it: 0 kubernetes-cluster PKI Secrets exist among $total Secrets (this is not a zero count of the migration branch)"
    return
  fi
  # the helper's $stored is falsy for an absent field AND for an empty one -> both enter the migration branch
  if [ $((absent + empty)) -gt 0 ]; then
    verdict probe2 FAIL "$((absent+empty)) of $insp PKI Secret(s) would take the cluster-name-derived branch (absent=$absent empty=$empty): $(p2_names "$1" | $GREP -v 'cert-key=present' | tr '\n' ';')"
  else
    verdict probe2 PASS "all $insp PKI Secret(s) carry a non-empty cert-key: $(p2_names "$1" | tr '\n' ';')"
  fi
}

# ---- probe 3 parsing: reduced nodes -> vantage feasibility ---------------------------------------
p3_workers() { jq -r '[.[]|select(.controlPlane==false)]|length' "$1"; }

# ---- cleanup trap --------------------------------------------------------------------------------
cleanup() {
  local rc=$?
  trap - EXIT INT TERM HUP
  if [ "$WE_STARTED" = 1 ]; then
    printf '\n== stopping %s (trap) ==\n' "$CONTAINER"
    "$DOCKER" stop --time 30 "$CONTAINER" || printf 'ERROR: docker stop FAILED -- the lab may still be running\n' >&2
    if [ "$DOCKER" = docker ]; then
      local st; st=$(docker inspect -f '{{.State.Running}}' "$CONTAINER") || st="inspect-failed"
      if [ "$st" = false ]; then printf 'stopped: confirmed (State.Running=false)\n'
      else printf 'ERROR: after stop, State.Running=%s -- LAB MAY STILL BE UP\n' "$st" >&2; [ "$rc" = 0 ] && rc=2; fi
    fi
  fi
  [ -n "$RES" ] && printf 'results: %s\n' "$RES"
  exit "${FINAL_RC:-$rc}"
}
install_trap() { trap 'exit 130' INT; trap 'exit 143' TERM HUP; trap cleanup EXIT; }

# ---- static self-screens (dry-run) ---------------------------------------------------------------
# Patterns are assembled from fragments so this file does not match its own screen.
# The exemption is BOUNDED. A marker "# FORBID-OK:<id>" at the END of a line exempts that line only if
#   (a) <id> is in the fixed list below AND the line contains that id's needle (so an id cannot be
#       reused on another line), and
#   (b) the line really matches a forbidden pattern (a marker on a line that matches nothing is a DEAD
#       marker and fails the screen).
# EXPECTED_EXEMPT is the number of exempt lines in THIS file; adding an exemption means editing the
# list, the needle and this count on purpose -- typing a comment is not enough.
readonly EXPECTED_EXEMPT=1
exempt_needle() {   # id -> the substring the exempt line must contain; empty = id unknown
  case "$1" in
    screen-pattern) echo 'local pat=' ;;               # the screen's own pattern definition names every forbidden token
  esac
}
# screen_file FILE -> sets SCREEN_VIOL (text), SCREEN_EXEMPT (count); returns 0 if clean.
screen_file() {
  local k="kind"; local d="delete" f="$1" line id needle
  local pat="(^|[^[:alnum:]_])${k} +${d}([^[:alnum:]_]|$)|-X +(POST|PUT|PATCH|DELETE)|--request +(POST|PUT|PATCH|DELETE)|\\.kube/config|2>/dev/null|(^|[^[:alnum:]_/])gtimeout|kubectl +(apply|create|patch|delete|replace|edit)|states/(power|provision)"  # FORBID-OK:screen-pattern
  local matched marked
  SCREEN_VIOL=""; SCREEN_EXEMPT=0
  matched=$($GREP -nE "$pat" "$f" | $GREP -v '^[0-9]*:[[:space:]]*#')
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    id=$(printf '%s' "$line" | sed -n 's/.*# FORBID-OK:\([a-z0-9-]*\)$/\1/p')
    needle=""; [ -n "$id" ] && needle=$(exempt_needle "$id")
    if [ -n "$id" ] && [ -n "$needle" ] && printf '%s' "$line" | $GREP -qF -- "$needle"; then
      SCREEN_EXEMPT=$((SCREEN_EXEMPT+1))
    else
      SCREEN_VIOL="${SCREEN_VIOL}${line}"$'\n'"$( [ -n "$id" ] && printf '        (marker id=%s is unknown or its needle is absent from the line)' "$id")"$'\n'
    fi
  done <<EOF
$matched
EOF
  marked=$($GREP -cE '# FORBID-OK:[a-z0-9-]+$' "$f")
  if [ "$marked" -ne "$SCREEN_EXEMPT" ]; then
    SCREEN_VIOL="${SCREEN_VIOL}DEAD MARKER(S): $marked line(s) carry a FORBID-OK marker but only $SCREEN_EXEMPT matched a forbidden pattern"$'\n'
  fi
  [ -z "$SCREEN_VIOL" ]
}

# ---- argument handling --------------------------------------------------------------------------
case "${1:-}" in
  "")        ;;
  --dry-run) DRY=1; [ "$#" -eq 1 ] || die "--dry-run takes no further arguments" ;;
  -h|--help) sed -n '2,24p' "${BASH_SOURCE[0]}"; exit 0 ;;
  *)         die "unknown argument '$1' (accepted: --dry-run, --help). No flag selects a cluster or verb." ;;
esac
[ "$#" -le 1 ] || die "too many arguments"

for t in jq python3 curl awk sed cut tr date; do command -v "$t" >/dev/null || die "missing tool: $t"; done
if [ "$DRY" = 0 ]; then for t in docker kind kubectl; do command -v "$t" >/dev/null || die "missing tool: $t"; done; else
  for t in docker kind kubectl; do command -v "$t" >/dev/null || die "missing tool: $t (needed in real mode; found-ness only, not invoked)"; done; fi
python3 -I -c 'import yaml' || die "python3 lacks PyYAML"

# =================================================================================================
if [ "$DRY" = 1 ]; then
  fails=0
  chk() { # $1 label, then command
    local l="$1"; shift
    if "$@"; then printf '  ok   %s\n' "$l"; else printf '  FAIL %s\n' "$l"; fails=$((fails+1)); fi
  }
  TOUCHED=""
  docker()  { TOUCHED="$TOUCHED docker $*;";  return 99; }   # shadows: any call from the dry-run body is recorded and fails
  kind()    { TOUCHED="$TOUCHED kind $*;";    return 99; }
  kubectl() { TOUCHED="$TOUCHED kubectl $*;"; return 99; }
  DRYTMP=$(mktemp -d "${TMPDIR:-/tmp}/lab-probe-dry.XXXXXX") || die "mktemp failed"
  RES="$DRYTMP"; : > "$RES/verdicts.tsv"
  note "== dry-run: no container, no cluster, no network =="

  note "-- local inputs"
  for f in node-get-planted.json secrets-reduced.json nodes-single.json nodes-with-worker.json; do
    chk "fixture $f exists" test -s "$FIXTURES/$f"
  done
  for k in "${KINDS[@]}"; do
    spec=$(declare_kind "$k"); chk "oas/${spec%%|*} exists" test -s "$REPO/oas/${spec%%|*}"
  done
  chk "~/krateo/heavy.sh exists" test -x "$HOME/krateo/heavy.sh"

  note "-- results directory creatable"
  mkdir -p "$RESULTS_ROOT" && chk "results root writable ($RESULTS_ROOT)" test -w "$RESULTS_ROOT"
  chk "scratch dir created" test -d "$DRYTMP"

  note "-- OAS documents parse; single-GET path and declared key set per kind"
  for k in "${KINDS[@]}"; do
    spec=$(declare_kind "$k"); out=$(pyrun oasinfo "$REPO/oas/${spec%%|*}"); rc=$?
    chk "$k: oasinfo rc=0 ($(printf '%s' "$out" | jq -c '[.path, (.keys|length)]'))" test "$rc" = 0
  done
  out=$(pyrun oasinfo "$REPO/oas/ironic-provision.yaml"); rc=$?
  chk "provision: declares no single GET (rc=3, expected; reported as VOID in real mode)" test "$rc" = 3

  note "-- probe 1 parsing against fixtures (a diff that can only say PASS is not a diff)"
  chk "forced failure: oasinfo on a missing file is loud, not empty" bash -c '! python3 -I -c "$0" oasinfo /nonexistent >/dev/null' "$PYSRC"
  # positive control A: planted nodecidr + missing owner -> FAIL naming both
  : > "$RES/verdicts.tsv"; VERDICTS=""
  cp "$FIXTURES/node-get-planted.json" "$RES/node.fixture.json"
  o=$(pyrun keydiff "$REPO/oas/ironic-node.yaml" "$RES/node.fixture.json")
  chk "planted extra key 'nodecidr' is reported as sent-not-declared" test "$(printf '%s' "$o" | jq '.sent_not_declared|index("nodecidr")!=null')" = true
  chk "planted extra keys links+ports reported" test "$(printf '%s' "$o" | jq '(.sent_not_declared|index("links")!=null) and (.sent_not_declared|index("ports")!=null)')" = true
  chk "planted omission 'owner' is reported as declared-not-sent" test "$(printf '%s' "$o" | jq '.declared_not_sent|index("owner")!=null')" = true
  chk "'uuid' (sent and declared) is in neither list" test "$(printf '%s' "$o" | jq '((.sent_not_declared+.declared_not_sent)|index("uuid"))==null')" = true
  p1_diff node "$RES/node.fixture.json" "FIXTURE" > "$RES/p1.out"
  chk "p1_diff turns the planted body into FAIL" $GREP -q '^\[FAIL\] probe1/node' "$RES/p1.out"
  # positive control B: a body built from the declared keys -> PASS
  jq -n --argjson k "$(pyrun oasinfo "$REPO/oas/ironic-node.yaml" | jq '.keys')" 'reduce $k[] as $x ({}; .[$x]=null)' > "$RES/node.clean.json"
  p1_diff node "$RES/node.clean.json" "FIXTURE" > "$RES/p1b.out"
  chk "a body with exactly the declared keys is PASS" $GREP -q '^\[PASS\] probe1/node' "$RES/p1b.out"
  # control C: unparseable body -> VOID (distinct from FAIL)
  printf '[1,2]\n' > "$RES/node.bad.json"
  p1_diff node "$RES/node.bad.json" "FIXTURE" > "$RES/p1c.out"
  chk "a non-object body is VOID, not FAIL and not PASS" $GREP -q '^\[VOID\] probe1/node' "$RES/p1c.out"
  # control C2: EMPTY 2xx body -> VOID with its OWN text, column row recorded, not the parse-failure text
  : > "$RES/node.empty.json"; P1_COLS="$RES/cols.tsv"; : > "$P1_COLS"
  p1_diff node "$RES/node.empty.json" "FIXTURE" > "$RES/p1e.out"
  chk "an EMPTY body is VOID with the 'EMPTY 2xx' text, distinct from the non-object VOID" $GREP -q '^\[VOID\] probe1/node: EMPTY 2xx body (0 bytes)' "$RES/p1e.out"
  chk "the non-object VOID does not say EMPTY" bash -c '! /usr/bin/grep -q EMPTY "$0"' "$RES/p1c.out"
  printf '  \n' > "$RES/node.ws.json"; p1_diff node "$RES/node.ws.json" "FIXTURE" > "$RES/p1f.out"
  chk "a whitespace-only body counts as EMPTY" $GREP -q 'EMPTY 2xx' "$RES/p1f.out"
  p1_diff node "$RES/node.fixture.json" "FIXTURE" > "$RES/p1g.out"
  chk "column rows: EMPTY 0, EMPTY 3, non-empty (got: $(awk -F'\t' '{printf "%s/%s ",$4,$3}' "$P1_COLS"))" test "$(awk -F'\t' '{print $4}' "$P1_COLS" | tr '\n' ' ')" = "EMPTY EMPTY non-empty "
  unset P1_COLS
  # control D: Node vs the power document differ, so the same body must not give the same answer
  o2=$(pyrun keydiff "$REPO/oas/ironic-power.yaml" "$RES/node.fixture.json")
  chk "same body against ironic-power.yaml gives a DIFFERENT diff (the diff reads the document)" test "$(printf '%s' "$o" | jq -c '.declared')" != "$(printf '%s' "$o2" | jq -c '.declared')"

  note "-- probe 2 parsing against fixture"
  c=$(p2_counts "$FIXTURES/secrets-reduced.json")
  chk "inspected=3 absent=1 empty=1 total=4 (got: $(printf '%s' "$c" | tr '\t' ' '))" test "$c" = "$(printf '3\t1\t1\t4')"
  : > "$RES/verdicts.tsv"; VERDICTS=""
  p2_verdict "$FIXTURES/secrets-reduced.json" > "$RES/p2.out"
  chk "fixture with 2 migration-branch Secrets is FAIL" $GREP -q '^\[FAIL\] probe2' "$RES/p2.out"
  jq '[.[0]]' "$FIXTURES/secrets-reduced.json" > "$RES/p2-clean.json"
  p2_verdict "$RES/p2-clean.json" > "$RES/p2b.out"
  chk "only a Secret with cert-key is PASS" $GREP -q '^\[PASS\] probe2' "$RES/p2b.out"
  jq '[.[3]]' "$FIXTURES/secrets-reduced.json" > "$RES/p2-none.json"
  p2_verdict "$RES/p2-none.json" > "$RES/p2c.out"
  chk "no PKI Secret among others is VOID ('this lab cannot answer it'), not zero" $GREP -q '^\[VOID\] probe2.*cannot answer' "$RES/p2c.out"
  printf '[]\n' > "$RES/p2-empty.json"
  p2_verdict "$RES/p2-empty.json" > "$RES/p2d.out"
  chk "an empty Secret list is VOID (instrument), distinct text from the no-PKI case" $GREP -q '^\[VOID\] probe2.*instrument' "$RES/p2d.out"

  note "-- probe 3 parsing against fixtures"
  chk "single-node fixture: 0 workers" test "$(p3_workers "$FIXTURES/nodes-single.json")" = 0
  chk "control: fixture with a worker: 1 worker" test "$(p3_workers "$FIXTURES/nodes-with-worker.json")" = 1

  note "-- trap and cluster-safety"
  tp=$($GREP -n 'TRAP-FIRST$' "${BASH_SOURCE[0]}" | head -1 | cut -d: -f1)
  ds=$($GREP -n 'REAL-START$' "${BASH_SOURCE[0]}" | head -1 | cut -d: -f1)
  chk "install_trap call (line $tp) precedes the docker start (line $ds)" test -n "$tp" -a -n "$ds" -a "${tp:-0}" -lt "${ds:-0}"
  fake="$RES/fake-docker.log"; : > "$fake"
  fake_docker() { printf '%s\n' "$*" >> "$fake"; return 0; }
  ( DOCKER=fake_docker; WE_STARTED=1; install_trap; exit 7 ) > "$RES/trap.out"; trc=$?
  chk "trap fired on a FAILING exit and ran 'stop $CONTAINER' via the recorder (log: $(tr '\n' '|' < "$fake"))" $GREP -qx "stop --time 30 $CONTAINER" "$fake"
  chk "trap preserved the failing exit code (7)" test "$trc" = 7
  : > "$fake"
  ( DOCKER=fake_docker; WE_STARTED=0; install_trap; exit 0 ) > "$RES/trap2.out"
  chk "control: trap does NOT stop a container this run never started" test ! -s "$fake"
  : > "$fake"
  ( DOCKER=fake_docker; WE_STARTED=1; install_trap; kill -TERM "$(sh -c 'echo $PPID')"; sleep 1 ) > "$RES/trap3.out"; trc=$?
  chk "SIGTERM also reaches the stop (rc=$trc)" $GREP -qx "stop --time 30 $CONTAINER" "$fake"

  # Plants are assembled from fragments, so no line of this script needs an exemption for them.
  printf 'x\n%s%s%s cluster --name a\n' "ki" "nd d" "elete" > "$RES/plant1.txt"
  printf 'curl -X %s http://x\n' POST > "$RES/plant2.txt"
  printf 'echo hi 2>%s\n' /dev/null > "$RES/plant3.txt"
  printf 'echo "$HOME/.%s/config"\n' kube > "$RES/plant4.txt"
  printf '%s%s%s -f x\n' "kube" "ctl ap" "ply" > "$RES/plant5.txt"
  has_forbidden() { ! screen_file "$1"; }
  for p in 1 2 3 4 5; do chk "screen positive control: planted violation $p is caught" has_forbidden "$RES/plant$p.txt"; done
  # bounded-exemption proofs, both sides
  V=$(printf '%s%s%s -f x' "kube" "ctl ap" "ply")
  printf '%s  # FORBID-OK:%s\n' "$V" bogus > "$RES/bx1.txt"
  chk "a real violation carrying an UNKNOWN FORBID-OK id still FAILS" has_forbidden "$RES/bx1.txt"
  printf '%s  # FORBID-OK:%s\n' "$V" screen-pattern > "$RES/bx2.txt"
  chk "a real violation REUSING a legitimate id (needle absent) still FAILS" has_forbidden "$RES/bx2.txt"
  printf 'echo hi  # FORBID-OK:%s\n' screen-msg > "$RES/bx3.txt"
  chk "a marker on a line matching nothing is a DEAD MARKER and FAILS" has_forbidden "$RES/bx3.txt"
  printf 'local pat= 2>%s  # FORBID-OK:%s\n' /dev/null screen-pattern > "$RES/bx4.txt"
  screen_file "$RES/bx4.txt"; chk "control: a line satisfying id+needle+pattern IS exempt (count=$SCREEN_EXEMPT, violations none)" test "$SCREEN_EXEMPT" = 1 -a -z "$SCREEN_VIOL"
  if screen_file "${BASH_SOURCE[0]}"; then
    chk "this script is clean against the forbidden-pattern screen, with exempt lines == EXPECTED_EXEMPT ($SCREEN_EXEMPT vs $EXPECTED_EXEMPT)" test "$SCREEN_EXEMPT" = "$EXPECTED_EXEMPT"
  else
    printf '  FAIL script fails its own bounded screen:\n'; printf '%s' "$SCREEN_VIOL" | sed 's/^/        /'; fails=$((fails+1))
  fi
  chk "no env var can override the container name (constant is readonly)" $GREP -q '^readonly CONTAINER=' "${BASH_SOURCE[0]}"

  note "-- docker/kind/kubectl were never invoked by the dry-run body"
  chk "no container or cluster verb ran (shadow functions record any call: '${TOUCHED:-none}')" test -z "$TOUCHED"
  rm -rf "$DRYTMP"
  if [ "$fails" -eq 0 ]; then note "DRY-RUN OK: all checks passed"; exit 0; fi
  note "DRY-RUN FAILED: $fails check(s)"; exit 1
fi

# =================================================================================================
# REAL MODE
# =================================================================================================
TS=$(date -u +%Y%m%dT%H%M%SZ)
RES="$RESULTS_ROOT/$TS"
mkdir -p "$RES" || die "cannot create $RES"
: > "$RES/verdicts.tsv"
KC="$RES/kubeconfig"
note "results: $RES"

# Refuse before touching anything if another session may be using the lab.
st=$(docker inspect -f '{{.State.Running}}' "$CONTAINER") || die "docker inspect $CONTAINER failed (is the container present?)"
[ "$st" = false ] || die "$CONTAINER is already running (State.Running=$st): another session may be using it; refusing to start/stop it"

install_trap                                   # FIRST: before the container is started  TRAP-FIRST
WE_STARTED=1                                   # set before the verb, so a half-started container is still stopped
docker start "$CONTAINER" || { FINAL_RC=2; die "docker start failed"; }   # REAL-START
note "started $CONTAINER at $(date -u +%H:%M:%SZ)"

budget_left() { echo $(( WINDOW_BUDGET_S - ($(date +%s) - START_EPOCH) )); }

kind export kubeconfig --name "$CLUSTER_NAME" --kubeconfig "$KC" || { FINAL_RC=2; die "kind export kubeconfig failed"; }
KUBECTL=(kubectl --kubeconfig "$KC" --context "$KCTX" --request-timeout=10s)
kc() { "${KUBECTL[@]}" "$@"; }

ready=0
for i in $(seq 1 "$API_WAIT_TRIES"); do
  if kc get --raw /readyz >/dev/null; then ready=1; break; fi   # a failure here is retried, not asserted
  sleep 5
done
if [ "$ready" = 0 ]; then
  for p in probe1 probe2 probe3a probe3b; do verdict "$p" VOID "API server not ready after $((API_WAIT_TRIES*5))s"; done
  summarise; FINAL_RC=$?; exit "$FINAL_RC"
fi
note "API ready after ~$(( (i-1)*5 ))s"

# ---------------------------------------------------------------------------------------------
# Probe 1 -- key-set diff (route: curl INSIDE the kind node, to the ironic Service ClusterIP --
# the route the operator's controllers use; the wg0 DaemonSet is hostNetwork on that node).
# ---------------------------------------------------------------------------------------------
note ""; note "== probe 1: vendor key set vs declared key set =="
P1=$RES/probe1; mkdir -p "$P1"
P1_COLS=$RES/probe1.body-columns.tsv; printf 'kind\turl\tbytes\tbody\n' > "$P1_COLS"
IRONIC_IP=$(kc -n "$IRONIC_NS" get service ironic -o jsonpath='{.spec.clusterIP}') || IRONIC_IP=""
TOKEN=""
if kc -n "$IRONIC_NS" get secret ironic-keystone-token >/dev/null; then
  TOKEN=$(kc -n "$IRONIC_NS" get secret ironic-keystone-token -o jsonpath='{.data.token}' | base64 -d) || TOKEN=""
  [ -n "$TOKEN" ] || note "note: secret ironic-keystone-token exists but .data.token is empty"
else
  note "note: no secret openstack/ironic-keystone-token; sending no token (valid only for a noauth Ironic)"
fi
HDRS="X-OpenStack-Ironic-API-Version: $MICROVERSION"$'\n'"Accept: application/json"
[ -n "$TOKEN" ] && HDRS="$HDRS"$'\n'"X-Auth-Token: $TOKEN"

ironic_get() {   # $1 path $2 outfile -> echoes HTTP code (000 = transport failure). READ ONLY: curl default method GET.
  local raw rc code
  raw=$(printf '%s\n' "$HDRS" | docker exec -i "$CONTAINER" curl -sS --max-time 20 -H @- -w '\n%{http_code}' "http://$IRONIC_IP:$IRONIC_PORT$1"); rc=$?
  if [ "$rc" -ne 0 ]; then printf '%s\n' "transport-error rc=$rc" > "$2"; echo 000; return; fi
  code=${raw##*$'\n'}; printf '%s' "${raw%$'\n'*}" > "$2"; echo "$code"
}

p1_ok=1
if [ -z "$IRONIC_IP" ]; then
  for k in "${KINDS[@]}" provision; do verdict "probe1/$k" VOID "no ClusterIP for service $IRONIC_NS/ironic"; done; p1_ok=0
elif ! docker exec "$CONTAINER" sh -c 'command -v curl' >/dev/null; then
  for k in "${KINDS[@]}" provision; do verdict "probe1/$k" VOID "curl is not present inside $CONTAINER"; done; p1_ok=0
else
  reach=0
  for i in $(seq 1 "$IRONIC_WAIT_TRIES"); do
    c=$(ironic_get /v1 "$P1/root.json"); case "$c" in 200|401|403) reach=1; break ;; esac; sleep 5
  done
  if [ "$reach" = 0 ]; then
    for k in "${KINDS[@]}" provision; do verdict "probe1/$k" VOID "Ironic $IRONIC_IP:$IRONIC_PORT not reachable from inside the kind node after $((IRONIC_WAIT_TRIES*5))s (last http=$c; wg0 up?)"; done; p1_ok=0
  fi
fi

if [ "$p1_ok" = 1 ]; then
  for k in "${KINDS[@]}"; do
    if [ "$(budget_left)" -le 0 ]; then verdict "probe1/$k" VOID "window budget exhausted"; continue; fi
    spec=$(declare_kind "$k"); oasf=${spec%%|*}; rest=${spec#*|}; cpath=${rest%%|*}; lkey=${rest#*|}
    info=$(pyrun oasinfo "$REPO/oas/$oasf"); irc=$?
    if [ "$irc" -ne 0 ]; then verdict "probe1/$k" VOID "oasinfo rc=$irc: $(printf '%s' "$info" | head -c 160)"; continue; fi
    prefix=$(printf '%s' "$info" | jq -r .prefix)
    ccode=$(ironic_get "$cpath" "$P1/$k.collection.json")
    if [ "$ccode" = 401 ] || [ "$ccode" = 403 ]; then
      verdict "probe1/$k" VOID "GET $cpath -> $ccode: the stored Keystone token is rejected (or its header was not delivered); refreshing it would be a POST to Keystone, which this run does not do"; continue
    fi
    if [ "$ccode" != 200 ]; then verdict "probe1/$k" VOID "GET $cpath -> http $ccode"; continue; fi
    if ! jq -e --arg l "$lkey" 'has($l)' "$P1/$k.collection.json" >/dev/null; then
      verdict "probe1/$k" VOID "collection body has no '$lkey' key (shape differs from the document; instrument, not an empty fleet)"; continue
    fi
    n=$(jq -r --arg l "$lkey" '.[$l]|length' "$P1/$k.collection.json")
    uuid=$(jq -r --arg l "$lkey" '.[$l][0].uuid // empty' "$P1/$k.collection.json")
    if [ "${n:-0}" = 0 ] || [ -z "$uuid" ]; then verdict "probe1/$k" VOID "zero objects examined: GET $cpath returned $n item(s) (control: 200 and key '$lkey' present)"; continue; fi
    url="$prefix$uuid"
    ocode=$(ironic_get "$url" "$P1/$k.object.json")
    case "$ocode" in 2??) ;; *) verdict "probe1/$k" VOID "GET $url -> http $ocode"; continue ;; esac
    p1_diff "$k" "$P1/$k.object.json" "GET $url (collection $cpath had $n item(s); microversion $MICROVERSION)"
  done
  note ""; note "probe 1 body-length column (2xx single-resource GET; EMPTY = zero non-whitespace bytes):"
  awk -F'\t' '{printf "  %-16s %-8s %-10s %s\n", $1, $3, $4, $2}' "$P1_COLS"
  verdict "probe1/provision" VOID "ironic-provision.yaml declares no single-resource GET response schema, so there is nothing to diff against; checking would mean diffing /v1/nodes/{uuid} against a schema the document does not declare for it"
fi

# ---------------------------------------------------------------------------------------------
# Probe 2 -- cert_key migration-branch population
# ---------------------------------------------------------------------------------------------
note ""; note "== probe 2: kubernetes-cluster PKI Secrets without a cert-key field =="
P2=$RES/probe2.secrets-reduced.json
# Reduced on the fly: names, key NAMES, and the BYTE LENGTH of cert-key. No secret value is stored.
if kc get secrets --all-namespaces -o json | jq '[.items[] | {namespace:.metadata.namespace, name:.metadata.name, component:(.metadata.labels["app.kubernetes.io/component"] // null), keys:((.data // {})|keys), certKeyBytes:(if (.data // {}) | has("cert-key") then (.data["cert-key"]|@base64d|length) else null end)}]' > "$P2"; then
  p2_verdict "$P2"
else
  verdict probe2 VOID "could not list/reduce Secrets (kubectl or jq failed)"
fi

# ---------------------------------------------------------------------------------------------
# Probe 3 -- feasibility FIRST, reported separately from any measurement
# ---------------------------------------------------------------------------------------------
note ""; note "== probe 3: feasibility (separate from measurement) =="
P3=$RES/probe3.nodes-reduced.json
if kc get nodes -o json | jq '[.items[] | {name:.metadata.name, controlPlane:((.metadata.labels // {}) | has("node-role.kubernetes.io/control-plane"))}]' > "$P3"; then
  total=$(jq 'length' "$P3")
  if [ "$total" -lt 1 ]; then
    verdict probe3a VOID "instrument check failed: kubectl listed 0 nodes (the control plane itself must appear)"
    verdict probe3b VOID "instrument check failed: kubectl listed 0 nodes"
  else
    w=$(p3_workers "$P3")
    # blade evidence from the probe-1 node collection, if we have it (reads only)
    blades="unknown"
    if [ -s "$RES/probe1/node.collection.json" ] && jq -e 'has("nodes")' "$RES/probe1/node.collection.json" >/dev/null; then
      blades=$(jq -r '.nodes | map("\(.name // .uuid):\(.provision_state // "?")/\(.power_state // "?")") | join(", ")' "$RES/probe1/node.collection.json")
    fi
    note "feasibility: kind cluster has $total node(s), $w non-control-plane. Ironic nodes seen: $blades"
    if [ "$w" -eq 0 ]; then
      note "feasibility verdict: NO VANTAGE. Nothing here runs on a blade. The only process able to curl from this lab is the kind node itself, which sits on the MANAGEMENT side."
      verdict probe3a VOID "feasibility=NO. Question: can a blade reach a management-side address. Needs a process ON a blade; this lab is single-node ($total node, 0 workers) and its Ironic nodes ($blades) offer no execution channel. A reading from the kind node would be the wrong vantage (management-to-management) and is deliberately not taken"
      verdict probe3b VOID "feasibility=NO. Question: can a drain consumer mint a credential on demand. Needs a drain consumer vantage (none) AND minting is a write (a TokenRequest or Keystone POST), which this run does not perform -- would require a write: POST authentication/token or serviceaccounts/<sa>/token"
    else
      note "feasibility verdict: CANDIDATE VANTAGE EXISTS ($w worker node(s)), but a measurement needs a pod exec on it and a route-specific probe with its own control; not implemented in this script."
      verdict probe3a VOID "feasibility=CANDIDATE, measurement not implemented (would need exec into a pod on a worker node; extend this script with one probe + control + named route)"
      verdict probe3b VOID "feasibility=CANDIDATE, measurement not implemented; also would require a write (credential mint): POST authentication/token or serviceaccounts/<sa>/token"
    fi
  fi
else
  verdict probe3a VOID "could not list nodes"; verdict probe3b VOID "could not list nodes"
fi

summarise; FINAL_RC=$?
exit "$FINAL_RC"
