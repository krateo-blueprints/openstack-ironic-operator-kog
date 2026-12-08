#!/bin/bash
# Which transition does the CHART emit at each observed provision_state?
#
# tests/verify-local-up-e2e.sh walks enroll -> active by hand-writing NodeProvision CRs, so it
# proves Ironic and rdc work and never exercises the chart's selection logic (it contains no
# `helm` call at all). This is the other half: `helm template --dry-run=server` renders
# charts/baremetal-host against a LIVE cluster, so the chart's `lookup` of the BaremetalNode
# resolves, and we assert exactly which NodeProvision/NodePower/marker objects it emits.
#
# WHAT IS INJECTED, STATED PLAINLY: the probe BaremetalNode lives in its own namespace and its
# configurationRef points at a Configuration that does not exist, so rdc cannot reconcile it.
# THIS SCRIPT WRITES status.provision_state / inspection_finished_at ITSELF through the status
# subresource and reads each write back. So a PASS is a claim about the chart's SELECTION LOGIC
# given an observed state. It is NOT a claim that Ironic accepts the transition, nor that rdc
# publishes the state in that shape (a separate real run, in the PR, saw rdc publish `enroll` and
# `manageable` as plain strings at .status.provision_state). No NodeProvision/NodePower CR is ever
# applied here; they are only rendered.
#
# THE CLEAN / PROVIDE ORDER (#259, fixed). At `manageable` with cleanSteps set the chart used to
# emit clean AND provide (or inspect) and Ironic refused whichever landed second. Now the order is
# inspect -> clean -> provide, and `provide` fires only on POSITIVE evidence that the clean
# completed: the clean NodeProvision CR exists, status.clean_step is a present empty map, and
# status.provision_updated_at is strictly after that CR's creationTimestamp. The test injects
# provision_updated_at / clean_step the same way it injects provision_state, and plants the clean
# CR itself (the only NodeProvision it ever applies; it has no Configuration, so nothing sends it
# to Ironic). creationTimestamp cannot be set, so "before the clean" is provision_updated_at in
# the year 2000 and "after" is the year 2099; the comparison is what is under test, not the clock.
# XFAIL machinery stays (a cell marked `XFAIL:<bad tokens>` must equal the bad value and FAILS if
# it changes) but no cell uses it any more.
#
# Exit: 0 all cells as expected | 1 a cell differs | 2 VOID (could not observe; never a pass).
#
#   KUBECONFIG_FILE=... KUBE_CONTEXT=... bash tests/chart-selection/transition-selection.sh
#   bash tests/chart-selection/transition-selection.sh --self-test     # no cluster
set -uo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
HERE="$(cd "$(dirname "$0")" && pwd)"
CHART="${CHART_DIR:-$HERE/../../charts/baremetal-host}"   # CHART_DIR: point at a mutated copy to prove the cells can fail
NS="csel-probe-$$-$(date +%s)"; NODE=probe; REL=rel   # per-run: a killed run must not poison the next one
NODEGVR=baremetalnodes.v1-0-0.baremetal.ogen.krateo.io

# Rendered YAML -> sorted tokens: `<transition>(<target>)` for NodeProvision/NodePower and
# `marker:<suffix>` for the ConfigMap markers. Other kinds (BaremetalNode, Port) are ignored.
extract() {
  awk -v rel="$REL" '
    function flush() {
      if (kind=="NodeProvision" || kind=="NodePower") print tr "(" tg ")"
      else if (kind=="ConfigMap" && nm!="") { sub("^" rel "-", "", nm); print "marker:" nm }
      kind=""; tr=""; tg=""; nm=""
    }
    /^---/ { flush(); next }
    /^kind: /   { kind=$2 }
    /^  name: / && nm=="" { nm=$2 }
    /baremetal.ogen.krateo.io\/transition: / { tr=$2 }
    /^  target: / { tg=$0; sub("^  target: *","",tg); gsub("\"","",tg) }
    END { flush() }
  ' | LC_ALL=C sort | paste -sd' ' -
}

self_test() {
  local out fail=0
  out=$(printf '%s\n' '---' 'kind: BaremetalNode' 'metadata:' '  name: probe' '---' 'kind: NodeProvision' \
    'metadata:' '  name: rel-provide' '  labels:' '    baremetal.ogen.krateo.io/transition: provide' \
    'spec:' '  target: provide' '---' 'kind: NodeProvision' 'metadata:' '  name: rel-clean-ab' '  labels:' \
    '    baremetal.ogen.krateo.io/transition: clean' 'spec:' '  target: clean' '---' 'kind: ConfigMap' \
    'metadata:' '  name: rel-undeploy-blocked' 'data:' '  reason: x' '---' 'kind: NodePower' 'metadata:' \
    '  name: rel-power' '  labels:' '    baremetal.ogen.krateo.io/transition: power' 'spec:' '  target: "power on"' | extract)
  [ "$out" = "clean(clean) marker:undeploy-blocked power(power on) provide(provide)" ] || { echo "SELFTEST FAIL extract: [$out]"; fail=1; }
  # Control: a BaremetalNode-only render extracts to NOTHING, so an empty reading is
  # distinguishable from a parser that found nothing in a render that had objects (above).
  out=$(printf '%s\n' '---' 'kind: BaremetalNode' 'metadata:' '  name: probe' | extract)
  [ -z "$out" ] || { echo "SELFTEST FAIL empty: [$out]"; fail=1; }
  [ $fail = 0 ] && echo "self-test ok"
  return $fail
}
# A mistyped mode flag must not fall through into the live run (arm7.sh once created a cluster
# that way). Only `--`-prefixed arguments are refused; no argument IS the live run.
case "${1:-}" in
  --self-test|--selftest) self_test; exit $? ;;
  --*) echo "unknown flag: $1 (only --self-test / --selftest)" >&2; exit 64 ;;
esac

KUBECONFIG_FILE="${KUBECONFIG_FILE:-}"; KUBE_CONTEXT="${KUBE_CONTEXT:-}"
[ -n "$KUBECONFIG_FILE" ] && [ -n "$KUBE_CONTEXT" ] || { echo "VOID: set KUBECONFIG_FILE and KUBE_CONTEXT explicitly (never ~/.kube/config)"; exit 2; }
case "$KUBE_CONTEXT $KUBECONFIG_FILE" in *ironic-kog*) echo "REFUSING: protected lab"; exit 1;; esac
[ -r "$KUBECONFIG_FILE" ] || { echo "VOID: $KUBECONFIG_FILE unreadable"; exit 2; }
kc() { kubectl --kubeconfig "$KUBECONFIG_FILE" --context "$KUBE_CONTEXT" "$@"; }

render() {  # render <nodeName> <extra helm args...> ; echoes tokens ; returns 2 on a helm error
  local f; f=$(mktemp)
  helm template "$REL" "$CHART" -n "$NS" --kubeconfig "$KUBECONFIG_FILE" --kube-context "$KUBE_CONTEXT" \
    --dry-run=server --set nodeName="$1" --set driver=fake-hardware "${@:2}" >"$f" 2>"$f.err"
  local rc=$?
  if [ $rc -ne 0 ]; then echo "HELM-ERROR: $(head -c 300 "$f.err")"; rm -f "$f" "$f.err"; return 2; fi
  extract <"$f"; rm -f "$f" "$f.err"
}

# Injected alongside provision_state; set per profile (empty = null = the field is unreadable).
PU=""        # status.provision_updated_at
STEP=""      # status.clean_step, a JSON object ("{}" = idle); empty = null
set_status() {  # set_status <state> <inspection_finished_at>; succeeds only if the write reads back
  local fj=null sj=null pj=null stj=null
  [ -n "$2" ] && fj="\"$2\""
  [ -n "$1" ] && sj="\"$1\""
  [ -n "$PU" ] && pj="\"$PU\""
  [ -n "$STEP" ] && stj="$STEP"
  kc -n "$NS" patch "$NODEGVR" "$NODE" --subresource=status --type=merge \
    -p "{\"status\":{\"provision_state\":$sj,\"inspection_finished_at\":$fj,\"provision_updated_at\":$pj,\"clean_step\":$stj}}" >/dev/null || return 1
  local got; got=$(kc -n "$NS" get "$NODEGVR" "$NODE" -o jsonpath='{.status.provision_state}|{.status.inspection_finished_at}|{.status.provision_updated_at}')
  [ "$got" = "$1|$2|$PU" ] || return 1
  # clean_step is compared as JSON: an empty object prints as {} and a null/absent one as nothing.
  got=$(kc -n "$NS" get "$NODEGVR" "$NODE" -o jsonpath='{.status.clean_step}')
  [ "$got" = "$STEP" ]
}

# The clean NodeProvision CR is the baseline for "cleaned vs not yet cleaned"; the chart looks it
# up by name. Same name the chart computes: <release>-clean-<sha256(toJson(cleanSteps))[:10]>.
CLEAN_JSON='[{"interface":"deploy","step":"erase_devices"}]'
CLEAN_CR="$REL-clean-$(printf '%s' "$CLEAN_JSON" | shasum -a 256 | cut -c1-10)"
NPGVR=nodeprovisions.v1-0-0.baremetal.ogen.krateo.io
ensure_clean_cr() {
  cat <<YAML | kc apply -f - >/dev/null || return 1
apiVersion: baremetal.ogen.krateo.io/v1-0-0
kind: NodeProvision
metadata: {name: $CLEAN_CR, namespace: $NS}
spec:
  configurationRef: {name: no-such-config, namespace: $NS}
  node_id: $NODE
  target: clean
  clean_steps: $CLEAN_JSON
YAML
  kc -n "$NS" get "$NPGVR" "$CLEAN_CR" >/dev/null
}
drop_clean_cr() {
  kc -n "$NS" patch "$NPGVR" "$CLEAN_CR" --type=merge -p '{"metadata":{"finalizers":[]}}' >/dev/null 2>&1
  kc -n "$NS" delete "$NPGVR" "$CLEAN_CR" --ignore-not-found --wait=true >/dev/null 2>&1
  ! kc -n "$NS" get "$NPGVR" "$CLEAN_CR" >/dev/null 2>&1
}

echo "== VOID checks (run first) =="
command -v helm >/dev/null && command -v kubectl >/dev/null || { echo "VOID: helm/kubectl missing"; exit 2; }
kc get crd baremetalnodes.baremetal.ogen.krateo.io >/dev/null 2>&1 || { echo "VOID: BaremetalNode CRD not reachable on $KUBE_CONTEXT"; exit 2; }
if kc get ns "$NS" >/dev/null 2>&1; then echo "VOID: namespace $NS already exists (not created by this run); refusing to reuse or delete it"; exit 2; fi
kc create ns "$NS" >/dev/null || { echo "VOID: cannot create $NS"; exit 2; }
# The probe node carries composition.krateo.io/finalizer and its Configuration does not exist, so
# the finalizer can never be released and the namespace would hang Terminating. The node was never
# sent to Ironic (no Configuration -> rdc cannot reach it), so releasing it is safe.
cleanup() {
  kc -n "$NS" patch "$NPGVR" "$CLEAN_CR" --type=merge -p '{"metadata":{"finalizers":[]}}' >/dev/null 2>&1
  kc -n "$NS" patch "$NODEGVR" "$NODE" --type=merge -p '{"metadata":{"finalizers":[]}}' >/dev/null 2>&1
  kc delete ns "$NS" --wait=false >/dev/null 2>&1
}
trap cleanup EXIT
cat <<YAML | kc apply -f - >/dev/null || { echo "VOID: cannot create probe node"; exit 2; }
apiVersion: baremetal.ogen.krateo.io/v1-0-0
kind: BaremetalNode
metadata: {name: $NODE, namespace: $NS}
spec:
  name: $NODE
  driver: fake-hardware
  configurationRef: {name: no-such-config, namespace: $NS}
YAML

# Positive control: at `enroll` the chart MUST emit manage. If not, the lookup did not resolve
# (or the status write did not land) and every empty cell below would be a broken instrument
# reading as a fact.
set_status enroll "" || { echo "VOID: status write did not read back"; exit 2; }
got=$(render "$NODE") || { echo "VOID: $got"; exit 2; }
[ "$got" = "manage(manage)" ] || { echo "VOID: positive control failed; enroll rendered [$got], wanted [manage(manage)]. The lookup is not seeing the state."; exit 2; }
echo "  positive control ok: enroll -> $got"
# Negative control: a nodeName with NO BaremetalNode renders no transition, so it is the
# looked-up state, not the values, that selects the transition.
got=$(render "no-such-node") || { echo "VOID: $got"; exit 2; }
[ -z "$got" ] || { echo "VOID: control with no node rendered [$got], wanted nothing"; exit 2; }
echo "  negative control ok: absent node -> nothing"

STATES=("" enroll verifying manageable inspecting "inspect wait" cleaning "clean wait" "clean hold" available deploying "wait call-back" active "deploy failed" "clean failed" deleting)
FAIL=0; CELLS=0; KNOWN=0

# cell_check <profile> <finished_at> <expectations> <helm args...>
# expectations: "state=tokens;state=tokens"; every state NOT listed must emit NOTHING.
# A value `XFAIL:<bad tokens>` marks a known defect: the observed output must equal <bad tokens>.
cell_check() {
  local prof="$1" fin="$2" exp="$3"; shift 3
  local st want got pair
  local -a pairs
  IFS=';' read -ra pairs <<<"$exp"
  for st in "${STATES[@]}"; do
    want=""
    for pair in "${pairs[@]}"; do [ "${pair%%=*}" = "$st" ] && want="${pair#*=}"; done
    set_status "$st" "$fin" || { echo "VOID: status write for [$st] did not read back"; exit 2; }
    got=$(render "$NODE" "$@") || { echo "VOID: $got"; exit 2; }
    CELLS=$((CELLS+1))
    if [ "${want#XFAIL:}" != "$want" ]; then
      local bad="${want#XFAIL:}"
      if [ "$got" = "$bad" ]; then printf '  KNOWN-DEFECT %-18s %-14s -> [%s] (two transitions at once)\n' "$prof" "[$st]" "$got"; KNOWN=$((KNOWN+1))
      else printf '  FAIL  %-22s %-14s -> [%s]; known-defect value was [%s]. If this is one transition the defect is FIXED: change the expectation.\n' "$prof" "[$st]" "$got" "$bad"; FAIL=1; fi
    elif [ "$got" = "$want" ]; then printf '  ok    %-22s %-14s -> %s\n' "$prof" "[$st]" "${got:-nothing}"
    else printf '  FAIL  %-22s %-14s -> [%s] wanted [%s]\n' "$prof" "[$st]" "$got" "$want"; FAIL=1; fi
  done
}

echo "== matrix: every state x every profile; unlisted cells must emit NOTHING =="
# configDrive must be non-empty: values.yaml ships `configDrive:` as a null KEY, so hasKey is true
# and an image with no configDrive renders the deploy-blocked marker instead (own arm below).
IMG=(--set image.source=http://x/i.qcow2 --set image.checksum=abc --set configDrive.metaData.hostname=probe)
CLEAN=(--set 'cleanSteps[0].interface=deploy' --set 'cleanSteps[0].step=erase_devices')
ON="power(power on)"
cell_check base            ""  "enroll=manage(manage);manageable=provide(provide)"
cell_check inspect-pending ""  "enroll=manage(manage);manageable=inspect(inspect);inspecting=inspect(inspect);inspect wait=inspect(inspect)" --set enableInspection=true
cell_check inspect-done    "2026-01-01T00:00:00Z" "enroll=manage(manage);manageable=provide(provide)" --set enableInspection=true
cell_check deploy          ""  "enroll=manage(manage);manageable=provide(provide);available=deploy(active)" "${IMG[@]}"
cell_check deploy-no-cdrive ""  "enroll=manage(manage);manageable=provide(provide);available=marker:deploy-blocked" --set image.source=http://x/i.qcow2 --set image.checksum=abc
cell_check undeploy        ""  "enroll=manage(manage);manageable=provide(provide);deploying=undeploy(deleted);wait call-back=undeploy(deleted);active=undeploy(deleted);deploy failed=undeploy(deleted);clean failed=undeploy(deleted);=marker:undeploy-blocked" "${IMG[@]}" --set undeploy=true
cell_check power-on        ""  "=$ON;enroll=manage(manage) $ON;manageable=$ON provide(provide);verifying=$ON;inspecting=$ON;inspect wait=$ON;cleaning=$ON;clean wait=$ON;clean hold=$ON;available=$ON;deploying=$ON;wait call-back=$ON;active=$ON;deploy failed=$ON;clean failed=$ON;deleting=$ON" --set online=true
cell_check detached        ""  "" --set detached=true
# Order at manageable: inspect -> clean -> provide. With NO clean CR yet, clean (or inspect while
# inspection is pending) is the ONLY transition; provide is withheld because the completion
# signal is positive-evidence-only. At `cleaning` nothing is CREATED (Ironic would refuse it).
drop_clean_cr || { echo "VOID: cannot ensure the clean CR is absent"; exit 2; }
cell_check clean           ""  "enroll=manage(manage);manageable=clean(clean)" "${CLEAN[@]}"
cell_check clean+inspect   ""  "enroll=manage(manage);manageable=inspect(inspect);inspecting=inspect(inspect);inspect wait=inspect(inspect)" --set enableInspection=true "${CLEAN[@]}"
cell_check clean+inspected "2026-01-01T00:00:00Z" "enroll=manage(manage);manageable=clean(clean)" --set enableInspection=true "${CLEAN[@]}"
# Control for the empty-read hazard: the node LOOKS cleaned (future provision_updated_at, idle
# clean_step) but the clean CR is absent, so there is no baseline. Must NOT release provide.
PU="2099-01-01T00:00:00Z"; STEP="{}"
cell_check clean-no-cr     ""  "enroll=manage(manage);manageable=clean(clean)" "${CLEAN[@]}"

# From here the clean CR exists (it is the baseline; transition-clean keeps rendering it through
# `cleaning` and after completion, so it is the same single CR and not a second dispatch).
ensure_clean_cr || { echo "VOID: cannot create the clean CR"; exit 2; }
got=$(kc -n "$NS" get "$NPGVR" "$CLEAN_CR" -o jsonpath='{.metadata.name}'); [ "$got" = "$CLEAN_CR" ] || { echo "VOID: clean CR read back as [$got]"; exit 2; }
# not completed: every one of these must emit clean and NEVER provide
PU="2000-01-01T00:00:00Z"; STEP="{}"
cell_check clean-before    ""  "enroll=manage(manage);manageable=clean(clean);cleaning=clean(clean);clean wait=clean(clean);clean hold=clean(clean)" "${CLEAN[@]}"
PU="2099-01-01T00:00:00Z"; STEP='{"interface":"deploy","step":"erase_devices"}'
cell_check clean-step-set  ""  "enroll=manage(manage);manageable=clean(clean);cleaning=clean(clean);clean wait=clean(clean);clean hold=clean(clean)" "${CLEAN[@]}"
PU="2099-01-01T00:00:00Z"; STEP=""
cell_check clean-step-null  ""  "enroll=manage(manage);manageable=clean(clean);cleaning=clean(clean);clean wait=clean(clean);clean hold=clean(clean)" "${CLEAN[@]}"
PU=""; STEP="{}"
cell_check clean-pu-null    ""  "enroll=manage(manage);manageable=clean(clean);cleaning=clean(clean);clean wait=clean(clean);clean hold=clean(clean)" "${CLEAN[@]}"
# completed: provision_updated_at after the CR's creation, clean_step an idle {}.
# provide is released; the single clean CR keeps rendering; at `cleaning` provide never renders.
PU="2099-01-01T00:00:00Z"; STEP="{}"
cell_check clean-after      ""  "enroll=manage(manage);manageable=clean(clean) provide(provide);cleaning=clean(clean);clean wait=clean(clean);clean hold=clean(clean)" "${CLEAN[@]}"
# Inspection gates clean CREATION at `manageable` only. Here the clean CR already exists, so
# cleaning / clean wait / clean hold keep rendering it even while inspection is pending:
# pruning it there would restart the clean or stall provide forever (#259).
cell_check clean-after+inspect "" "enroll=manage(manage);manageable=inspect(inspect);inspecting=inspect(inspect);inspect wait=inspect(inspect);cleaning=clean(clean);clean wait=clean(clean);clean hold=clean(clean)" --set enableInspection=true "${CLEAN[@]}"
cell_check clean-after+inspected "2026-01-01T00:00:00Z" "enroll=manage(manage);manageable=clean(clean) provide(provide);cleaning=clean(clean);clean wait=clean(clean);clean hold=clean(clean)" --set enableInspection=true "${CLEAN[@]}"
PU=""; STEP=""

echo "== $CELLS cells, $KNOWN known-defect cells =="
if [ $FAIL -ne 0 ]; then echo "FAIL"; exit 1; fi
echo "PASS (selection logic given an INJECTED observed state; not an Ironic-acceptance claim)"
