#!/usr/bin/env bash
# lab-probe-receiver-questions.sh -- one bounded window on a stopped kind lab
# (CLUSTER_NAME, default ironic-kog).
#
#   ~/krateo/heavy.sh ./scripts/lab-probe-receiver-questions.sh
#   ./scripts/lab-probe-receiver-questions.sh --dry-run     # touches no container (aliases: --self-test, --selftest)
#   ./scripts/lab-probe-receiver-questions.sh --lab-already-running
#       the lab was started by someone else, who owns that action and its lifetime. This mode NEVER calls
#       docker start or docker stop; it asserts the container is running first and otherwise reports VOID.
#       Any other argument is refused with exit 64.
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
#   0 all PASS | 1 at least one FAIL | 3 no FAIL but at least one VOID | 2 precheck/refused | 64 bad argument.
# A VOID never shares an exit code with a finding, and is never a pass.
#
# Raw bodies are written to a 0700 results directory OUTSIDE the repo (a node body can carry
# driver_info). The Keystone token is passed to curl on stdin and is never written anywhere.

set -u -o pipefail
umask 077

# ---- the cluster under probe: ONE knob, the lab as its default ---------------------------------
# Diego, 2026-12-13: probe and eval tooling is allowed but must be PARAMETERISED. These three
# were `readonly` literals, which made this script runnable against exactly one cluster.
#
# ONE knob, not three. The container, the kube context and (below) the kubeconfig all DERIVE
# from CLUSTER_NAME, so they cannot drift apart -- three independent overrides could name a
# container from one cluster and a context from another, and the probe would start the wrong
# machine and read the right one. They stay `readonly` AFTER the default is applied, so nothing
# downstream can move them mid-run.
readonly CLUSTER_NAME="${CLUSTER_NAME:-ironic-kog}"
readonly CONTAINER="${CLUSTER_NAME}-control-plane"
readonly KCTX="kind-${CLUSTER_NAME}"
readonly IRONIC_NS="${IRONIC_NS:-openstack}"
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
LAB_RUNNING=0
RES_BASE="$RESULTS_ROOT"      # a plain variable (never read from the environment); the dry-run simulation points it at a scratch dir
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
# attrib_for CLASS HTTP -> aruba's reading of rdc 1.8.2 for what a body of this class does. ATTRIBUTION, not measured.
attrib_for() {
  case "$1" in
    NO-BODY) case "$2" in 200|201|202|203|204|205|304) echo "nil(path-B)" ;; n/a) echo "n/a" ;; *) echo "hard-error(requires-a-body)" ;; esac ;;
    WHITESPACE-ONLY) echo "hard-error(handling-response)" ;;
    EMPTY-OBJECT)    echo "empty-map(passes-guard)" ;;
    EMPTY-ARRAY)     echo "map-assertion-fails" ;;
    *)               echo "-" ;;
  esac
}

# attribution_text: printed under the probe 1 table. It must carry all six rows AND the verification boundary.
attribution_text() {
  cat <<'TXT'
  ATTRIBUTION -- aruba-provider-kog's reading of rdc 1.8.2 source (#1080 path B). NOT measured here. The 'attrib' column applies it.
    vendor sends                                  ResponseBody  1.8.2 behaviour (their reading)
    any status in the verb's tolerateCodes        nil           path B -- BODY NEVER READ
    0 bytes, status in {200,201,202,203,204,205,304}  nil       path B
    0 bytes, any other status                     --            hard error, "requires a body"
    whitespace only                               --            hard error, "handling response"
    {}                                            empty map     passes guard, compares an empty object
    []                                            empty slice   passes guard, map assertion fails
  SCOPE OF THIS PROBE:
    - it examines 2xx single-resource GETs only. 304 is in the nil-status set but is NOT 2xx: unreachable here.
    - NO-BODY observes only the STATUS-GATED nil route. The tolerateCodes route never reads the body, so it is invisible to a
      body-content probe by construction. It is out of scope because this repo declares zero tolerateCodes (measured 2026-12-05 with a
      planted positive control and a traversal control; the repo measured the same on 2026-11-07).
    - "bodyless 2xx" is not one category: a bodyless 206 (or other non-listed 2xx) hard-errors instead of returning nil (see 'attrib').
    - mechanism note (their reading): handleResponse parses the body as JSON unconditionally, so the response Content-Type has no
      consumer on the parse path and is deliberately NOT recorded. handleResponse ALSO has its own zero-length check
      (len(data)==0 -> nil), separate from the two in the caller; our NO-BODY still corresponds to a nil ResponseBody.
    - not visible to a body-class probe: a declared NotFoundBody predicate (a body-based counterpart to notFoundCodes) would treat the
      resource as absent from the BODY. This repo declares zero (measured, with a planted positive control). If a body shape here ever
      looks unexpected, that is a mechanism to check first.
    - both nil blocks are mirrored in CallForPagination: a paginated read behaves the same. The single-resource GETs here are not
      paginated; the collection GETs (first page only, body not classified) can be, see the 'next' line below.
TXT
}

# body_class FILE HTTP -> one label. WHAT WAS TRANSMITTED, not what the parsed document holds:
#   NO-BODY          zero bytes transmitted, or HTTP 204
#   WHITESPACE-ONLY  bytes were transmitted but all of them whitespace
#   EMPTY-OBJECT     a JSON document that is {} (zero members)
#   EMPTY-ARRAY      a JSON document that is [] (zero elements)
#   NOT-AN-OBJECT    non-empty array, scalar, null, or unparseable
#   DOCUMENT         a non-empty JSON object (the ordinary case)
body_class() {
  local f="$1" http="$2" t
  if [ "$http" = 204 ] || [ "$(wc -c < "$f" | tr -d ' ')" = 0 ]; then echo NO-BODY; return; fi
  if [ -z "$(tr -d '[:space:]' < "$f")" ]; then echo WHITESPACE-ONLY; return; fi
  t=$(jq -r 'if type=="object" or type=="array" then "\(type) \(length)" else type end' "$f") || { echo NOT-AN-OBJECT; return; }
  case "$t" in
    "object 0") echo EMPTY-OBJECT ;;
    "array 0")  echo EMPTY-ARRAY ;;
    "object "*) echo DOCUMENT ;;
    *)          echo NOT-AN-OBJECT ;;
  esac
}
BODY_LABELS="NO-BODY WHITESPACE-ONLY EMPTY-OBJECT EMPTY-ARRAY NOT-AN-OBJECT DOCUMENT"

# ---- probe 1 parsing: one kind, given a body file ------------------------------------------------
# Writes a verdict and one column row. $1 kind, $2 body file, $3 url used. HTTP status and the server's
# content-length come from "$2.meta" (written by ironic_get: "<http>\t<content-length|absent>"); a fixture
# without one records "n/a".
p1_diff() {
  local kind="$1" body="$2" url="$3" spec oas out rc nu nm bytes cls http cl first tag att
  spec=$(declare_kind "$kind"); oas="$REPO/oas/${spec%%|*}"
  http="n/a"; cl="n/a"
  if [ -s "$body.meta" ]; then http=$(cut -f1 "$body.meta"); cl=$(cut -f2 "$body.meta"); fi
  bytes=$(wc -c < "$body" | tr -d ' ')
  first=$(LC_ALL=C tr -d ' \t\r\n' < "$body" | head -c1); [ -n "$first" ] || first="(none)"
  cls=$(body_class "$body" "$http")
  tag="[body=$cls http=$http content-length=$cl bytes=$bytes first-byte=$first]"
  att=$(attrib_for "$cls" "$http")
  [ -n "${P1_COLS:-}" ] && printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$kind" "$http" "$cl" "$bytes" "$first" "$cls" "$att" "$url" >> "$P1_COLS"
  case "$cls" in
    NO-BODY)         verdict "probe1/$kind" VOID "$tag nothing was transmitted: a successful read of nothing, no key set to diff; url=$url"; return ;;
    WHITESPACE-ONLY) verdict "probe1/$kind" VOID "$tag bytes were transmitted but all whitespace: a body, though no document; no key set to diff; url=$url"; return ;;
    EMPTY-ARRAY)     verdict "probe1/$kind" VOID "$tag the document is [] where an object is declared: no key set to diff; url=$url"; return ;;
    NOT-AN-OBJECT)   verdict "probe1/$kind" VOID "$tag the body is not a JSON object (non-empty array, scalar, null or unparseable): diff cannot run; url=$url"; return ;;
  esac
  out=$(pyrun keydiff "$oas" "$body"); rc=$?
  printf '%s\n' "$out" > "$body.diff.json"
  if [ "$rc" -ne 0 ]; then
    verdict "probe1/$kind" VOID "$tag diff could not run (py rc=$rc): $(printf '%s' "$out" | head -c 200); url=$url"
    return
  fi
  nu=$(printf '%s' "$out" | jq -r '.sent_not_declared|length')
  nm=$(printf '%s' "$out" | jq -r '.declared_not_sent|length')
  if [ "$nu" = 0 ] && [ "$nm" = 0 ]; then
    verdict "probe1/$kind" PASS "$tag key sets identical; url=$url oas=${spec%%|*}"
  else
    verdict "probe1/$kind" FAIL "$tag vendor sent but undeclared: $(printf '%s' "$out" | jq -c '.sent_not_declared'); declared but not sent: $(printf '%s' "$out" | jq -c '.declared_not_sent'); url=$url oas=${spec%%|*}"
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
# A function so the dry-run can drive the REAL guard with typos. House shape: both self-test spellings
# accepted and a `--*)` arm that REFUSES the rest (exit 64) -- a mistyped flag must never fall through
# to real mode, which starts a container.
refuse_arg() {
  printf 'usage: %s [--dry-run|--self-test|--selftest|--lab-already-running|--help]\n' "$(basename "${BASH_SOURCE[0]}")" >&2
  printf 'refusing unrecognised argument(s): %s\n' "$*" >&2
  printf 'a mistyped mode flag would otherwise run the OTHER mode.\n' >&2
  exit 64
}
parse_args() {
  case "${1:-}" in
    "")                                  ;;
    --dry-run|--self-test|--selftest)    DRY=1; [ "$#" -eq 1 ] || refuse_arg "$@" ;;
    --lab-already-running)               LAB_RUNNING=1; [ "$#" -eq 1 ] || refuse_arg "$@" ;;
    -h|--help)                           sed -n '2,32p' "${BASH_SOURCE[0]}"; exit 0 ;;
    --*)                                 refuse_arg "$@" ;;
    *)                                   refuse_arg "$@" ;;
  esac
  [ "$#" -le 1 ] || refuse_arg "$@"
}
parse_args "$@"

for t in jq python3 curl awk sed cut tr date; do command -v "$t" >/dev/null || die "missing tool: $t"; done
# REAL MODE REQUIRES THE LAB TOOLING. The dry-run does NOT, and must not: it never invokes
# docker, kind or kubectl -- the trace arms PROVE that, by asserting on a captured trace -- so
# demanding their presence asserts something the dry-run does not test, namely whether this host
# could run the lab. That made the dry-run undiagnosably fatal in CI, which has no `kind`, and
# a screen that cannot run where it is wired reports nothing at all.
if [ "$DRY" = 0 ]; then
  for t in docker kind kubectl; do command -v "$t" >/dev/null || die "missing tool: $t"; done
else
  _absent=
  for t in docker kind kubectl; do command -v "$t" >/dev/null || _absent="$_absent $t"; done
  [ -z "$_absent" ] || printf 'NOTE: lab tooling absent here (%s); the dry-run does not invoke it, so the arms still run. REAL MODE WOULD REFUSE ON THIS HOST.\n' "${_absent# }"
fi
python3 -I -c 'import yaml' || die "python3 lacks PyYAML"

# =================================================================================================
# REAL MODE (a function, so the dry-run can drive it against recording stand-ins)
# =================================================================================================
real_mode() {
TS=$(date -u +%Y%m%dT%H%M%SZ)
RES="$RES_BASE/$TS"
mkdir -p "$RES" || die "cannot create $RES"
: > "$RES/verdicts.tsv"
KC="$RES/kubeconfig"
note "results: $RES"

void_all() {   # $1 text: every probe VOID with the same cause, then the summary and exit
  local p
  for p in probe1 probe2 probe3a probe3b; do verdict "$p" VOID "$1"; done
  summarise; FINAL_RC=$?; exit "$FINAL_RC"
}

if [ "$LAB_RUNNING" = 1 ]; then
  # The lab belongs to whoever started it. The trap is still installed (it prints the results path and keeps
  # the exit code); WE_STARTED stays 0, so it never stops anything.
  install_trap
  note "NOTICE: --lab-already-running: this run did not start or stop the lab; its lifetime belongs to whoever started it."
  st=$(docker inspect -f '{{.State.Running}}' "$CONTAINER") || void_all "cannot inspect container $CONTAINER (docker inspect failed): its state is unknown, and this mode does not start it"
  [ "$st" = true ] || void_all "lab is not running; this mode cannot start it, and a not-running lab is not a measurement"
else
  # Refuse before touching anything if another session may be using the lab.
  st=$(docker inspect -f '{{.State.Running}}' "$CONTAINER") || die "docker inspect $CONTAINER failed (is the container present?)"
  [ "$st" = false ] || die "$CONTAINER is already running (State.Running=$st): another session may be using it; refusing to start/stop it"

  install_trap                                   # FIRST: before the container is started  TRAP-FIRST
  WE_STARTED=1                                   # set before the verb, so a half-started container is still stopped
  docker start "$CONTAINER" || { FINAL_RC=2; die "docker start failed"; }   # REAL-START
  note "started $CONTAINER at $(date -u +%H:%M:%SZ)"
fi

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
  void_all "API server not ready after $((API_WAIT_TRIES*5))s"
fi
note "API ready after ~$(( (i-1)*5 ))s"

# ---------------------------------------------------------------------------------------------
# Probe 1 -- key-set diff (route: curl INSIDE the kind node, to the ironic Service ClusterIP --
# the route the operator's controllers use; the wg0 DaemonSet is hostNetwork on that node).
# ---------------------------------------------------------------------------------------------
note ""; note "== probe 1: vendor key set vs declared key set =="
P1=$RES/probe1; mkdir -p "$P1"
P1_COLS=$RES/probe1.body-columns.tsv; printf 'kind\thttp\tcontent-length\tbytes\tfirst-byte\tclass\tattrib(aruba)\turl\n' > "$P1_COLS"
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
  local raw rc code tail cl
  raw=$(printf '%s\n' "$HDRS" | docker exec -i "$CONTAINER" curl -sS --max-time 20 -H @- -w '\n%{http_code}\t%header{content-length}' "http://$IRONIC_IP:$IRONIC_PORT$1"); rc=$?
  if [ "$rc" -ne 0 ]; then printf '%s\n' "transport-error rc=$rc" > "$2"; echo 000; return; fi
  tail=${raw##*$'\n'}; code=${tail%%$'\t'*}; cl=${tail#*$'\t'}
  [ "$tail" = "$code" ] && cl="UNKNOWN"
  case "$cl" in "") cl=absent ;; UNKNOWN) ;; *[!0-9]*) cl="UNKNOWN(curl without %header{})" ;; esac
  printf '%s' "${raw%$'\n'*}" > "$2"; printf '%s\t%s\n' "$code" "$cl" > "$2.meta"; echo "$code"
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
    if jq -e 'has("next")' "$P1/$k.collection.json" >/dev/null; then P1_NEXT="${P1_NEXT:-}$k "; fi
    uuid=$(jq -r --arg l "$lkey" '.[$l][0].uuid // empty' "$P1/$k.collection.json")
    if [ "${n:-0}" = 0 ] || [ -z "$uuid" ]; then verdict "probe1/$k" VOID "zero objects examined: GET $cpath returned $n item(s) (control: 200 and key '$lkey' present)"; continue; fi
    url="$prefix$uuid"
    ocode=$(ironic_get "$url" "$P1/$k.object.json")
    case "$ocode" in 2??) ;; *) verdict "probe1/$k" VOID "GET $url -> http $ocode"; continue ;; esac
    p1_diff "$k" "$P1/$k.object.json" "GET $url (collection $cpath had $n item(s); microversion $MICROVERSION)"
  done
  note ""; note "probe 1 body column (what the vendor TRANSMITTED on the 2xx single-resource GET; content-length 'absent' is not 0):"
  awk -F'\t' 'NR>1 {printf "  %-16s http=%-4s cl=%-8s bytes=%-6s first=%-7s %-16s attrib=%s  %s\n", $1, $2, $3, $4, $5, $6, $7, $8}' "$P1_COLS"
  note "  collections with a 'next' link on page 1 (only page 1 is read): ${P1_NEXT:-none}"
  attribution_text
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
}

# =================================================================================================
if [ "$DRY" = 1 ]; then
  fails=0; passes=0; nas=0; NA_LIST=""
  chk() { # $1 label, then command. Two outcomes: ok / FAIL.
    local l="$1"; shift
    if "$@"; then printf '  ok   %s\n' "$l"; passes=$((passes+1)); else printf '  FAIL %s\n' "$l"; fails=$((fails+1)); fi
  }
  # THIRD OUTCOME: "not applicable on this host". Neither a pass nor a failure; counted, named in the verdict line.
  # An arm that asserts a property of the HOST (not of the script) uses these instead of chk.
  na() {  # $1 label  $2 reason
    printf '  n/a  %s (%s)\n' "$1" "$2"; nas=$((nas+1)); NA_LIST="${NA_LIST:+$NA_LIST; }$1"
  }
  operator_host() { [ -e "$HOME/krateo/heavy.sh" ]; }   # the one host where host-property arms mean something
  # host_exec_arm LABEL PATH REASON: absent -> n/a; present and executable -> ok; present and NOT executable -> FAIL.
  host_exec_arm() {
    if [ ! -e "$2" ]; then na "$1" "absent here; $3"; else chk "$1" test -x "$2"; fi
  }
  # dry_verdict: prints the final line; returns 0 OK, 1 FAILED, 3 VOID (observed nothing). Never prints "all checks passed" unless nas=0.
  dry_verdict() {
    if [ "$fails" -gt 0 ]; then
      printf 'DRY-RUN FAILED: %s check(s) failed, %s passed, %s not applicable on this host\n' "$fails" "$passes" "$nas"; return 1
    elif [ "$passes" -eq 0 ]; then
      printf 'DRY-RUN VOID: 0 checks passed, %s not applicable on this host (%s); nothing was observed, this is not a pass\n' "$nas" "${NA_LIST:-none}"; return 3
    elif [ "$nas" -eq 0 ]; then
      printf 'DRY-RUN OK: all %s checks passed\n' "$passes"; return 0
    else
      printf 'DRY-RUN OK: %s passed, %s not applicable on this host (%s)\n' "$passes" "$nas" "$NA_LIST"; return 0
    fi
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
  host_exec_arm "~/krateo/heavy.sh exists and is executable" "$HOME/krateo/heavy.sh" "the header's run-under-heavy.sh claim cannot be checked on this host"

  note "-- results directory creatable"
  if mkdir -p "$RESULTS_ROOT"; then chk "results root writable ($RESULTS_ROOT)" test -w "$RESULTS_ROOT"
  elif operator_host; then chk "results root creatable ($RESULTS_ROOT)" false
  else na "results root creatable ($RESULTS_ROOT)" "cannot create it on this host, and this is not the operator host"; fi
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
  # control C2: the four outcomes (+2 more) are distinguished by LABEL in the verdict text
  P1_COLS="$RES/cols.tsv"; : > "$P1_COLS"
  mk() { printf "$2" > "$RES/b-$1.json"; }
  mk nobody ''; mk ws '  \n\t\n'; mk eobj '{}'; mk earr '[]'; mk doc '{"uuid":"u"}'; mk scalar '"x"'
  for c in nobody ws eobj earr doc scalar; do p1_diff node "$RES/b-$c.json" FIXTURE > "$RES/c2-$c.out"; done
  printf '204\tabsent\n' > "$RES/b-nobody.json.meta"; : > "$RES/b-204.json"; printf '204\tabsent\n' > "$RES/b-204.json.meta"
  printf '{}' > "$RES/b-204x.json"; printf '204\t2\n' > "$RES/b-204x.json.meta"
  chk "outcome 1: zero bytes -> NO-BODY"                   test "$(body_class "$RES/b-nobody.json" 200)" = NO-BODY
  chk "outcome 1: HTTP 204 -> NO-BODY even if bytes appear" test "$(body_class "$RES/b-204x.json" 204)" = NO-BODY
  chk "outcome 2: whitespace-only -> WHITESPACE-ONLY (explicitly NOT NO-BODY)" test "$(body_class "$RES/b-ws.json" 200)" = WHITESPACE-ONLY
  chk "outcome 3a: {} -> EMPTY-OBJECT"                     test "$(body_class "$RES/b-eobj.json" 200)" = EMPTY-OBJECT
  chk "outcome 3b: [] -> EMPTY-ARRAY (different label from {})" test "$(body_class "$RES/b-earr.json" 200)" = EMPTY-ARRAY
  chk "outcome 4: non-empty object -> DOCUMENT"            test "$(body_class "$RES/b-doc.json" 200)" = DOCUMENT
  chk "scalar -> NOT-AN-OBJECT"                            test "$(body_class "$RES/b-scalar.json" 200)" = NOT-AN-OBJECT
  # mutual distinctness IN THE OUTPUT TEXT: each verdict line carries exactly its own label, none of the others
  distinct=1
  for pair in nobody:NO-BODY ws:WHITESPACE-ONLY eobj:EMPTY-OBJECT earr:EMPTY-ARRAY doc:DOCUMENT scalar:NOT-AN-OBJECT; do
    f=${pair%%:*}; want=${pair#*:}; n=0
    for l in $BODY_LABELS; do
      if $GREP -q "body=$l " "$RES/c2-$f.out"; then n=$((n+1)); [ "$l" = "$want" ] || distinct=0; fi
    done
    [ "$n" = 1 ] || distinct=0
  done
  chk "six body outcomes print six mutually distinct labels, each line carrying exactly one (no label a substring-clash)" test "$distinct" = 1
  g_has() { $GREP -q "^\[$2\] probe1/node: \[body=$3 " "$RES/c2-$1.out"; }
  all_verdicts_ok() { g_has nobody VOID NO-BODY && g_has ws VOID WHITESPACE-ONLY && g_has earr VOID EMPTY-ARRAY && g_has scalar VOID NOT-AN-OBJECT && g_has eobj FAIL EMPTY-OBJECT && g_has doc FAIL DOCUMENT; }
  chk "VOID for NO-BODY / WHITESPACE-ONLY / EMPTY-ARRAY / NOT-AN-OBJECT; {} and a document reach the diff (FAIL here: declared keys absent)" all_verdicts_ok
  chk "the column row carries first-byte: { for {}, [ for [], (none) for NO-BODY" test "$(awk -F'\t' '$6=="EMPTY-OBJECT"{a=$5} $6=="EMPTY-ARRAY"{b=$5} $6=="NO-BODY"{c=$5} END{print a b c}' "$P1_COLS")" = '{[(none)'
  p1_diff node "$RES/b-204.json" FIXTURE > "$RES/c2-204.out"
  chk "the status and content-length from the .meta file reach the row (http=204 cl=absent)" $GREP -q 'body=NO-BODY http=204 content-length=absent' "$RES/c2-204.out"
  printf '200\t0\n' > "$RES/b-nobody.json.meta"; p1_diff node "$RES/b-nobody.json" FIXTURE > "$RES/c2-cl0.out"
  chk "content-length 0 and content-length absent are recorded differently" bash -c '! /usr/bin/grep -q "content-length=absent" "$0" && /usr/bin/grep -q "content-length=0 " "$0"' "$RES/c2-cl0.out"
  chk "a non-object body's text does not contain any other label" test "$($GREP -o 'body=[A-Z-]*' "$RES/p1c.out")" = "body=NOT-AN-OBJECT"
  # attribution
  chk "attrib: bodyless 200 -> nil(path-B); bodyless 206 -> hard error (not nil)" test "$(attrib_for NO-BODY 200)|$(attrib_for NO-BODY 206)" = "nil(path-B)|hard-error(requires-a-body)"
  chk "attrib: whitespace, {} and [] map to three different attributions" test "$(attrib_for WHITESPACE-ONLY 200)|$(attrib_for EMPTY-OBJECT 200)|$(attrib_for EMPTY-ARRAY 200)" = "hard-error(handling-response)|empty-map(passes-guard)|map-assertion-fails"
  attribution_text > "$RES/attrib.txt"
  chk "attribution text carries all six rows" bash -c 'for r in "tolerateCodes" "0 bytes, status in" "0 bytes, any other status" "whitespace only" "empty map" "empty slice"; do /usr/bin/grep -qF -- "$r" "$0" || exit 1; done' "$RES/attrib.txt"
  chk "attribution text carries the boundary: 2xx only, 304 unreachable, tolerateCodes invisible, 206 not nil, second zero-length check, NotFoundBody, pagination mirror" bash -c 'for r in "2xx single-resource GETs only" "304" "invisible to a" "bodyless 206" "len(data)==0" "NotFoundBody" "CallForPagination"; do /usr/bin/grep -qF -- "$r" "$0" || exit 1; done' "$RES/attrib.txt"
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

  note "-- argument guard (the REAL parse_args, driven with typos)"
  ( parse_args --lab-already-runing ) > "$RES/pa1.out" 2>&1; rc=$?
  chk "a typo of --lab-already-running exits 64 and falls through to nothing (rc=$rc)" test "$rc" = 64
  chk "the refusal names the bad argument" $GREP -q 'refusing unrecognised argument(s): --lab-already-runing' "$RES/pa1.out"
  ( parse_args --lab-already-running extra ) > "$RES/pa2.out" 2>&1; rc=$?
  chk "the flag plus any extra argument exits 64 (rc=$rc)" test "$rc" = 64
  ( parse_args bogus ) > "$RES/pa3.out" 2>&1; rc=$?
  chk "a bare word exits 64 (rc=$rc)" test "$rc" = 64
  chk "--lab-already-running sets LAB_RUNNING=1 and DRY=0" test "$( DRY=0; LAB_RUNNING=0; parse_args --lab-already-running; echo "$LAB_RUNNING$DRY" )" = 10
  chk "--selftest and --self-test are accepted as the dry-run mode" test "$( DRY=0; parse_args --selftest; echo "$DRY" )$( DRY=0; parse_args --self-test; echo "$DRY" )" = 11
  chk "no argument leaves both modes off (default = start/probe/stop)" test "$( DRY=0; LAB_RUNNING=0; parse_args; echo "$LAB_RUNNING$DRY" )" = 00

  note "-- real_mode driven against RECORDING stand-ins (trace captured from the run, not read from the source)"
  sim() {   # $1 label  $2 LAB_RUNNING  $3 what 'docker inspect' reports
    SIMTRACE="$RES/trace-$1.log"; : > "$SIMTRACE"; SIMOUT="$RES/out-$1.txt"
    (
      LAB_RUNNING="$2"; SIMRUN="$3"; RES_BASE="$RES/sim-$1"; VERDICTS=""; WE_STARTED=0; FINAL_RC=""
      docker()  { printf 'docker %s\n' "$*" >> "$SIMTRACE"; case "$1" in inspect) echo "$SIMRUN" ;; esac; return 0; }
      kind()    { printf 'kind %s\n' "$*" >> "$SIMTRACE"; return 0; }
      kubectl() { printf 'kubectl %s\n' "$*" >> "$SIMTRACE"; case " $* " in *" /readyz "*) return 0 ;; esac; return 1; }
      sleep()   { :; }
      real_mode
    ) > "$SIMOUT" 2>&1
    SIMRC=$?
  }
  NEWVOID='lab is not running; this mode cannot start it, and a not-running lab is not a measurement'
  NOTICE='this run did not start or stop the lab'

  sim stopped 1 false
  chk "--lab-already-running on a STOPPED container: exit 3 (VOID, not a finding) (rc=$SIMRC)" test "$SIMRC" = 3
  chk "...its VOID text is exactly the new one" $GREP -qF "VOID] probe1: $NEWVOID" "$SIMOUT"
  chk "...and it is NOT any other VOID's text (API-not-ready / no-ClusterIP / could-not-list absent)" bash -c '! /usr/bin/grep -qE "API server not ready|no ClusterIP|could not list|cannot inspect" "$0"' "$SIMOUT"
  chk "...trace positive control: the run DID inspect the container" $GREP -q '^docker inspect' "$SIMTRACE"
  chk "...trace: no docker start and no docker stop" bash -c '! /usr/bin/grep -qE "^docker (start|stop)" "$0"' "$SIMTRACE"
  chk "...trace: no kubectl was issued against a lab that is not running" bash -c '! /usr/bin/grep -q "^kubectl" "$0"' "$SIMTRACE"
  chk "...the notice that this run did not manage the lab is printed" $GREP -q "$NOTICE" "$SIMOUT"

  sim running 1 true
  chk "--lab-already-running on a RUNNING container proceeds past the assertion (not the new VOID)" bash -c '! /usr/bin/grep -qF "$1" "$0"' "$SIMOUT" "$NEWVOID"
  chk "...trace positive control: it reached kubectl (readyz) and kind export" bash -c '/usr/bin/grep -q "^kubectl.*/readyz" "$0" && /usr/bin/grep -q "^kind export kubeconfig" "$0"' "$SIMTRACE"
  chk "...trace: no docker start and no docker stop (stand-in cannot make probes PASS, so the run ends VOID rc=3: $SIMRC)" bash -c '! /usr/bin/grep -qE "^docker (start|stop)" "$0"' "$SIMTRACE"
  chk "...trace: the only docker verb used is inspect" test "$($GREP '^docker' "$SIMTRACE" | cut -d' ' -f2 | sort -u | tr '\n' ' ')" = "inspect "
  chk "...every kubectl call carried --kubeconfig and --context" bash -c '! /usr/bin/grep "^kubectl" "$0" | /usr/bin/grep -qv -- "--kubeconfig .*--context $1"' "$SIMTRACE" "$KCTX"
  chk "...the notice is printed" $GREP -q "$NOTICE" "$SIMOUT"

  sim default 0 false
  chk "DEFAULT mode still starts the container (trace has docker start)" $GREP -q "^docker start $CONTAINER" "$SIMTRACE"
  chk "DEFAULT mode still stops it from the trap (trace has docker stop)" $GREP -q "^docker stop .*$CONTAINER" "$SIMTRACE"
  chk "DEFAULT mode: inspect, then start, then stop, in that order" test "$($GREP -nE '^docker (inspect|start|stop)' "$SIMTRACE" | sed -n '1p;2p;3p' | cut -d' ' -f2 | tr '\n' ' ')" = "inspect start stop "
  chk "DEFAULT mode does NOT print the did-not-manage-the-lab notice" bash -c '! /usr/bin/grep -q "$1" "$0"' "$SIMOUT" "$NOTICE"
  chk "DEFAULT mode does not emit the new VOID text" bash -c '! /usr/bin/grep -qF "$1" "$0"' "$SIMOUT" "$NEWVOID"

  sim default-up 0 true
  chk "DEFAULT mode against an already-running container still REFUSES (rc 2) and does not start or stop it (rc=$SIMRC)" test "$SIMRC" = 2
  chk "...trace: no start, no stop" bash -c '! /usr/bin/grep -qE "^docker (start|stop)" "$0"' "$SIMTRACE"

  note "-- docker/kind/kubectl were never invoked by the dry-run body"
  chk "no container or cluster verb ran (shadow functions record any call: '${TOUCHED:-none}')" test -z "$TOUCHED"
  note "-- third outcome (not applicable on this host), counted and named in the verdict line"
  t3() { ( fails=0; passes=0; nas=0; NA_LIST=""; "$@"; dry_verdict; echo "rc=$? passes=$passes fails=$fails nas=$nas" ); }
  : > "$RES/h-exec"; chmod 755 "$RES/h-exec"; : > "$RES/h-noexec"; chmod 644 "$RES/h-noexec"
  o=$(t3 host_exec_arm "H" "$RES/h-absent" "R"); printf '%s\n' "$o" > "$RES/t3-absent.out"
  chk "heavy.sh absent: the n/a line carries the label and reason" $GREP -qxF '  n/a  H (absent here; R)' "$RES/t3-absent.out"
  chk "heavy.sh absent: skip count 1, no failure, and with nothing else passing the verdict is VOID rc=3, not a pass" $GREP -q 'rc=3 passes=0 fails=0 nas=1' "$RES/t3-absent.out"
  chk "...and the VOID line names the skipped arm and does not say 'all checks passed'" bash -c '/usr/bin/grep -q "^DRY-RUN VOID: 0 checks passed, 1 not applicable on this host (H)" "$0" && ! /usr/bin/grep -q "all .* checks passed" "$0"' "$RES/t3-absent.out"
  o=$(t3 eval 'host_exec_arm H2 "'"$RES/h-absent"'" R; chk another true'); printf '%s\n' "$o" > "$RES/t3-mixed.out"
  chk "one arm n/a plus one ok: exit 0 and the 'N passed, M not applicable' form NAMING the arm" $GREP -qxF 'DRY-RUN OK: 1 passed, 1 not applicable on this host (H2)' "$RES/t3-mixed.out"
  o=$(t3 eval 'host_exec_arm H3 "'"$RES/h-exec"'" R; chk another true'); printf '%s\n' "$o" > "$RES/t3-present.out"
  chk "heavy.sh present and executable: ok, skip count 0, the 'all 2 checks passed' form" bash -c '/usr/bin/grep -q "^  ok   H3" "$0" && /usr/bin/grep -qx "DRY-RUN OK: all 2 checks passed" "$0" && /usr/bin/grep -q "rc=0 passes=2 fails=0 nas=0" "$0"' "$RES/t3-present.out"
  o=$(t3 eval 'host_exec_arm H4 "'"$RES/h-noexec"'" R; chk another true'); printf '%s\n' "$o" > "$RES/t3-false.out"
  chk "heavy.sh present but NOT executable: FAIL and rc=1 (the check is not weakened where the file exists)" bash -c '/usr/bin/grep -q "^  FAIL H4" "$0" && /usr/bin/grep -q "rc=1 passes=1 fails=1 nas=0" "$0" && /usr/bin/grep -q "^DRY-RUN FAILED" "$0"' "$RES/t3-false.out"
  o=$(t3 eval 'na A1 r; na A2 r'); printf '%s\n' "$o" > "$RES/t3-all.out"
  chk "EVERY arm skipping never prints 'all checks passed' and is not rc=0" bash -c '! /usr/bin/grep -q "checks passed\$" "$0" && /usr/bin/grep -q "^DRY-RUN VOID: 0 checks passed, 2 not applicable on this host (A1; A2)" "$0" && /usr/bin/grep -q "rc=3" "$0"' "$RES/t3-all.out"
  rm -rf "$DRYTMP"
  dry_verdict; vrc=$?
  exit "$vrc"
fi


# =================================================================================================
real_mode
