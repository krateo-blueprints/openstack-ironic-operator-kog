#!/usr/bin/env bash
# The drain path of kubernetes-cluster, driven the way cdc drives it: real `helm install` and
# `helm upgrade` against a real apiserver, so every `lookup` sees live objects (#285).
#
# WHY A CLUSTER. Offline `helm template` returns empty from every lookup, so the worker
# BaremetalHost never renders (kubeadmPkiReady is a lookup) and no arm below can be observed.
#
# THE REMOVED WORKER IS A REAL NODE: one of kind's two workers. The drain Job really runs
# `kubectl drain` against it, so "the drain succeeded" is a Job the Job controller completed,
# not a status this script wrote, and a canary pod pinned to that node must be evicted.
#
# ONE HARNESS ARTIFACT, stated: in a lab the drain Job runs in the MANAGEMENT cluster and drains
# a node of the WORKLOAD cluster. Here both are one kind cluster, so a Job scheduled onto the node
# it drains would evict itself (inferred, not measured: the first run timed out at the drain with
# no pod logs, on a cluster whose only schedulable node was the target). The
# target is therefore cordoned before the Job exists, which keeps the Job on the other worker; the
# canary's eviction is what proves the drain itself ran.
#
# Steps, each followed by an assertion on the live BaremetalHost and drain Job:
#   1  worker in workers.nodes[] (install + one upgrade: the PKI Secret is the 2-pass gate)
#   2  moved to workers.removed[], drain not finished  -> BH still there, NOT undeploying
#   3  the drain Job completes                          -> the node is cordoned
#   4  upgrade                                          -> BH undeploy: true
#   5  upgrade again                                    -> the Job is still there (keep)
#   6  Job deleted (what ttlSecondsAfterFinished does), upgrade -> BH STILL undeploy, no new Job
#   7  BaremetalNode `deleting` (undeploy under way)    -> no delete-node Job, the Node keeps its cordon
#   8  BaremetalNode `available`, upgrade               -> the delete-node Job deletes the old Node (#297)
#   9  the worker's kubelet registers again             -> a NEW Node, schedulable, the canary runs on it
#  10  entry removed from workers.removed[], upgrade    -> BH gone (documented clean-up)
#
# Steps 7-9 stand in for Ironic and the blade: the BaremetalNode's provision_state is written by
# this script (in a lab rdc copies it from Ironic), and "the blade rejoins" is a kubelet restart on
# the same kind node, which registers its Node the way a fresh `kubeadm join` does.
#
# Usage: run.sh CHART_DIR. Exit 0 pass, 1 finding (the chart misbehaved), 2 VOID (the
# cluster or a tool could not be set up: NOT a finding about the chart, and never a pass).
set -uo pipefail

CHART="${1:?usage: run.sh CHART_DIR}"
HERE="$(cd "$(dirname "$0")" && pwd)"
CL="dg-$$"; NS=dg; REL=dg; CLUSTER=kt
KIND_NODE_IMAGE="kindest/node:v1.34.0"; K8S="v1.34.0"
work="$(mktemp -d)"; export KUBECONFIG="$work/kubeconfig"

void()  { echo "VOID: $*"; exit 2; }
fail()  { echo "FAIL (step $step): $*"; dump; exit 1; }
dump()  {
  echo "--- live objects"; kubectl -n "$NS" get baremetalhosts.$BHV.composition.krateo.io,jobs -o wide 2>&1 | sed 's/^/  /'
  echo "--- helm"; helm -n "$NS" history "$REL" 2>&1 | tail -5 | sed 's/^/  /'
  echo "--- drain Job and pods"; kubectl -n "$NS" describe job "${JOB:-none}" 2>&1 | tail -25 | sed 's/^/  /'
  kubectl -n "$NS" get pods -o wide 2>&1 | sed 's/^/  /'
  kubectl -n "$NS" logs -l kubernetescluster.ogen.krateo.io/role=drain --tail=30 2>&1 | sed 's/^/  /'
  kubectl -n "$NS" logs -l kubernetescluster.ogen.krateo.io/role=delete-node --tail=30 2>&1 | sed 's/^/  /'
  kubectl get nodes -o wide 2>&1 | sed 's/^/  /'
  kubectl -n "$NS" get events --sort-by=.lastTimestamp 2>&1 | tail -15 | sed 's/^/  /'
}
cleanup() { kind delete cluster --name "$CL" >/dev/null 2>&1 || true; rm -rf "$work"; }
trap cleanup EXIT

for t in kind kubectl helm jq python3 docker; do command -v "$t" >/dev/null || void "$t is not on PATH"; done
[ -f "$CHART/Chart.yaml" ] || void "$CHART is not a chart"
echo "chart: $(awk '/^version:/{print $2; exit}' "$CHART/Chart.yaml") at $CHART"
# The BaremetalHost version the chart renders by default (lifecycleApiVersion), read from the
# chart under test: the controls are older charts and render older versions.
BHV="$(sed -n 's#.*default "composition.krateo.io/\(v[0-9-]*\)" .Values.lifecycleApiVersion.*#\1#p' "$CHART/templates/_helpers.tpl" | head -1)"
[ -n "$BHV" ] || void "cannot read the chart's default lifecycleApiVersion"
echo "BaremetalHost version: $BHV"

step=0
cat > "$work/kind.yaml" <<'K'
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
  - role: worker
  - role: worker
K
kind create cluster --name "$CL" --image "$KIND_NODE_IMAGE" --config "$work/kind.yaml" --kubeconfig "$KUBECONFIG" --wait 180s \
  > "$work/kind.log" 2>&1 || { tail -20 "$work/kind.log"; void "kind create failed"; }
W="$(kubectl get nodes -l '!node-role.kubernetes.io/control-plane' -o jsonpath='{.items[0].metadata.name}')"
W2="$(kubectl get nodes -l '!node-role.kubernetes.io/control-plane' -o jsonpath='{.items[1].metadata.name}')"
[ -n "$W" ] && [ -n "$W2" ] || void "kind did not create two worker nodes"
echo "removed worker = kind node $W"

kubectl create namespace "$NS" >/dev/null || void "namespace"
# The BaremetalHost kind the chart renders. In a lab it is generated by core-provider from the
# baremetal-host CompositionDefinition; here only its existence matters, nothing reconciles it.
kubectl apply -f - >/dev/null <<C || void "BaremetalHost CRD"
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: baremetalhosts.composition.krateo.io}
spec:
  group: composition.krateo.io
  scope: Namespaced
  names: {kind: BaremetalHost, plural: baremetalhosts, singular: baremetalhost}
  versions:
    - name: $BHV
      served: true
      storage: true
      schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
C
# The chart also LOOKS UP the control plane's BaremetalNode (the rendezvous values). Helm's
# lookup errors on a kind the apiserver does not serve, so it has to exist; no object of it
# does, which is the state of a cluster whose bootstrap CP has published nothing yet.
kubectl apply -f - >/dev/null <<'C' || void "BaremetalNode CRD"
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata: {name: baremetalnodes.baremetal.ogen.krateo.io}
spec:
  group: baremetal.ogen.krateo.io
  scope: Namespaced
  names: {kind: BaremetalNode, plural: baremetalnodes, singular: baremetalnode}
  versions:
    - name: v1-0-0
      served: true
      storage: true
      schema: {openAPIV3Schema: {type: object, x-kubernetes-preserve-unknown-fields: true}}
C
kubectl wait --for condition=Established --timeout 60s crd/baremetalhosts.composition.krateo.io crd/baremetalnodes.baremetal.ogen.krateo.io >/dev/null || void "CRDs not established"

worker_yaml() {  # the same entry, wherever it is listed
  cat <<V
      - nodeName: "$W"
        driver: redfish
        driver_info: {redfish_address: "http://192.0.2.20:8000", redfish_system_id: /redfish/v1/Systems/w}
        ports: [{address: "00:60:2f:00:00:20", pxe_enabled: true}]
V
}
values() {  # values <nodes|removed|none>
  cat <<V
clusterName: $CLUSTER
k8sVersion: $K8S
network: {podCIDR: 10.244.0.0/16, serviceCIDR: 10.96.0.0/12, managementApiReachability: external-lb}
image: {source: "http://192.0.2.1/img.qcow2", checksum: "http://192.0.2.1/img.CHECKSUM"}
configurationRef: {name: ironic-config, namespace: $NS}
managementCluster: {serviceAccountNamespace: $NS}
controlPlane:
  endpoint: "192.0.2.10"
  node:
    nodeName: cp1
    driver: redfish
    driver_info: {redfish_address: "http://192.0.2.10:8000", redfish_system_id: /redfish/v1/Systems/cp1}
    ports: [{address: "00:60:2f:00:00:10", pxe_enabled: true}]
workers:
  drainTimeout: 2m
V
  case "$1" in
    nodes)   echo "  nodes:"; worker_yaml; echo "  removed: []" ;;
    removed) echo "  nodes: []"; echo "  removed:"; worker_yaml ;;
    none)    echo "  nodes: []"; echo "  removed: []" ;;
  esac
}
up() {  # up <list>: one reconcile, as cdc does it
  values "$1" > "$work/values.yaml"
  helm upgrade --install "$REL" "$CHART" -n "$NS" -f "$work/values.yaml" > "$work/helm.log" 2>&1 \
    || { cat "$work/helm.log"; fail "helm upgrade failed"; }
}
BH="$CLUSTER-worker-$W"; JOB="drain-$CLUSTER-$W"
bh()  {  # absent | normal | undeploy
  local u
  u="$(kubectl -n "$NS" get baremetalhosts.$BHV.composition.krateo.io "$BH" -o jsonpath='{.spec.undeploy}' 2>/dev/null)" || { echo absent; return; }
  [ "$u" = true ] && echo undeploy || echo normal
}
job() { kubectl -n "$NS" get job "$JOB" >/dev/null 2>&1 && echo present || echo absent; }
expect() {  # expect <what> <got> <want>
  [ "$2" = "$3" ] || fail "$1: got $2, want $3"
  echo "  ok  step $step: $1 = $2"
}

# The drain credential, minted the way the bootstrap CP mints it. In a lab
# publish-drain-kubeconfig.sh applies a ServiceAccount, a ClusterRole scoped to what
# `kubectl drain` needs, a binding and a token Secret. drain-identity.py takes that manifest
# from the chart's own rendered cpUserData. Until 2026-12-23 this was kind's ADMIN kubeconfig,
# so a verb missing from that ClusterRole could never fail the gate, and the first real drain
# failed on exactly that (apps/daemonsets get).
values none > "$work/values.yaml"
python3 "$HERE/drain-identity.py" "$CHART" "$work/values.yaml" "$NS" > "$work/drain-identity.yaml" || void "drain identity not extracted"
kubectl apply -f "$work/drain-identity.yaml" >/dev/null || void "drain identity not applied"
TOKSEC="$(kubectl get -f "$work/drain-identity.yaml" -o jsonpath='{range .items[?(@.kind=="Secret")]}{.metadata.namespace}/{.metadata.name}{end}')"
TOKEN=""
for _ in $(seq 1 30); do
  TOKEN="$(kubectl -n "${TOKSEC%/*}" get secret "${TOKSEC#*/}" -o jsonpath='{.data.token}' | base64 -d)"
  [ -n "$TOKEN" ] && break; sleep 2
done
[ -n "$TOKEN" ] || void "the drain token Secret $TOKSEC never populated"
CA="$(kubectl -n "${TOKSEC%/*}" get secret "${TOKSEC#*/}" -o jsonpath='{.data.ca\.crt}')"
# Aimed at the in-cluster Service name, which is in the apiserver's certificate.
cat > "$work/workload.kc" <<KC
apiVersion: v1
kind: Config
clusters: [{name: workload, cluster: {server: "https://kubernetes.default.svc", certificate-authority-data: "$CA"}}]
users: [{name: drainer, user: {token: "$TOKEN"}}]
contexts: [{name: drainer, context: {cluster: workload, user: drainer}}]
current-context: drainer
KC
# Prove the Secret will hold THAT identity and not a broader one: it may patch nodes (the
# positive control for this probe) and may not read secrets. Checked from outside the cluster
# with the same token, since kubernetes.default.svc only resolves inside it.
sed -E "s#server: \"https://kubernetes.default.svc\"#server: \"$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')\"#" \
  "$work/workload.kc" > "$work/workload-outside.kc"
[ "$(kubectl --kubeconfig "$work/workload-outside.kc" auth can-i patch nodes)" = yes ] || void "the drain identity cannot patch nodes"
[ "$(kubectl --kubeconfig "$work/workload-outside.kc" auth can-i get secrets --all-namespaces)" = no ] \
  || void "the drain identity can read secrets: the gate would not be testing the scoped role"
kubectl -n "$NS" create secret generic "$CLUSTER-workload-kubeconfig" --from-file=kubeconfig="$work/workload.kc" >/dev/null \
  || void "workload kubeconfig Secret"
echo "  drain credential: the chart's own scoped ServiceAccount ($TOKSEC)"

step=1; up nodes; up nodes
expect "BaremetalHost" "$(bh)" normal
expect "drain Job" "$(job)" absent
kubectl -n "$NS" get baremetalhosts.$BHV.composition.krateo.io "$BH" -o json | jq -S .spec > "$work/bh-normal.json"

# The canary: an ordinary Deployment pod on the target node, which a real drain must evict.
# Created already pinned: a create-then-patch leaves the first, unpinned pod running beside it.
kubectl -n "$NS" apply -f - >/dev/null <<D || void "canary"
apiVersion: apps/v1
kind: Deployment
metadata: {name: canary}
spec:
  replicas: 1
  selector: {matchLabels: {app: canary}}
  template:
    metadata: {labels: {app: canary}}
    spec:
      nodeSelector: {kubernetes.io/hostname: "$W"}
      containers: [{name: pause, image: "registry.k8s.io/pause:3.10"}]
D
kubectl -n "$NS" rollout status deployment/canary --timeout=120s >/dev/null || void "canary never ran on $W"
canary_on_w() { kubectl -n "$NS" get pods -l app=canary --field-selector "spec.nodeName=$W,status.phase=Running" -o name | wc -l | tr -d ' '; }
[ "$(canary_on_w)" = 1 ] || { kubectl -n "$NS" get pods -o wide; void "want 1 canary pod Running on $W, got $(canary_on_w)"; }
kubectl cordon "$W" >/dev/null || void "cordon $W"   # the harness artifact above; not what the drain proves

step=2; up removed
expect "BaremetalHost while draining" "$(bh)" normal
kubectl -n "$NS" get baremetalhosts.$BHV.composition.krateo.io "$BH" -o json | jq -S .spec > "$work/bh-draining.json"
cmp -s "$work/bh-normal.json" "$work/bh-draining.json" \
  || { diff "$work/bh-normal.json" "$work/bh-draining.json"; fail "the BaremetalHost spec changed when the worker moved to removed[]"; }
echo "  ok  step $step: BaremetalHost spec unchanged"
expect "drain Job" "$(job)" present
expect "drain Job resource-policy" "$(kubectl -n "$NS" get job "$JOB" -o jsonpath='{.metadata.annotations.helm\.sh/resource-policy}')" keep

step=3
# Polled rather than `kubectl wait`, keeping every drain pod's log as it goes: a chart whose
# Job restarts in place (restartPolicy OnFailure, <= 0.17.8) deletes the pod and its log at
# the backoff limit, and the reason a drain failed is what this gate must be able to print.
state=""
for _ in $(seq 1 240); do
  state="$(kubectl -n "$NS" get job "$JOB" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type} {end}')"
  for p in $(kubectl -n "$NS" get pods -l "job-name=$JOB" -o name); do
    for prev in "" --previous; do
      kubectl -n "$NS" logs "$p" $prev 2>/dev/null >> "$work/drain-pods.log"
    done
  done
  case " $state" in *" Complete "*|*" Failed "*) break ;; esac
  sleep 1
done
case " $state" in
  *" Complete "*) ;;
  *) echo "--- drain pod logs (deduplicated)"; awk '!seen[$0]++' "$work/drain-pods.log" 2>/dev/null | tail -30 | sed 's/^/  /'
     fail "the drain Job did not complete (conditions: ${state:-none})" ;;
esac
expect "drain Job ran on" "$(kubectl -n "$NS" get pods -l kubernetescluster.ogen.krateo.io/role=drain -o jsonpath='{.items[0].spec.nodeName}')" "$W2"
expect "canary pods still running on $W" "$(canary_on_w)" 0

step=4; up removed
expect "BaremetalHost after the drain" "$(bh)" undeploy

step=5; up removed
expect "BaremetalHost" "$(bh)" undeploy
expect "drain Job after two more upgrades" "$(job)" present

step=6
kubectl -n "$NS" delete job "$JOB" --wait=true >/dev/null || void "could not delete the Job"
up removed
expect "BaremetalHost with the Job gone" "$(bh)" undeploy
expect "drain Job re-rendered" "$(job)" absent

DJOB="delete-node-$CLUSTER-$W"
djob() { kubectl -n "$NS" get job "$DJOB" >/dev/null 2>&1 && echo present || echo absent; }
node_uid()   { kubectl get node "$W" -o jsonpath='{.metadata.uid}' 2>/dev/null; }
node_unsch() { local u; u="$(kubectl get node "$W" -o jsonpath='{.spec.unschedulable}' 2>/dev/null)"; [ "$u" = true ] && echo true || echo false; }
bmnode() {  # bmnode <provision_state>: the worker's BaremetalNode as rdc would report it
  kubectl -n "$NS" apply -f - >/dev/null <<N || void "BaremetalNode $W"
apiVersion: baremetal.ogen.krateo.io/v1-0-0
kind: BaremetalNode
metadata: {name: "$W", namespace: "$NS"}
spec: {name: "$W"}
status: {provision_state: "$1"}
N
  [ "$(kubectl -n "$NS" get baremetalnodes.v1-0-0.baremetal.ogen.krateo.io "$W" -o jsonpath='{.status.provision_state}')" = "$1" ] \
    || void "the BaremetalNode status did not hold provision_state=$1"
}
OLD_UID="$(node_uid)"; [ -n "$OLD_UID" ] || void "cannot read the Node uid of $W"

step=7; bmnode deleting; up removed
expect "delete-node Job while Ironic is still undeploying" "$(djob)" absent
expect "Node uid (the drained object)" "$(node_uid)" "$OLD_UID"
expect "Node unschedulable (the drain's cordon)" "$(node_unsch)" true

step=8; bmnode available; up removed
expect "delete-node Job once the undeploy finished" "$(djob)" present
expect "delete-node Job resource-policy" "$(kubectl -n "$NS" get job "$DJOB" -o jsonpath='{.metadata.annotations.helm\.sh/resource-policy}')" keep
state=""
for _ in $(seq 1 240); do
  state="$(kubectl -n "$NS" get job "$DJOB" -o jsonpath='{range .status.conditions[?(@.status=="True")]}{.type} {end}')"
  for p in $(kubectl -n "$NS" get pods -l "job-name=$DJOB" -o name); do
    kubectl -n "$NS" logs "$p" 2>/dev/null >> "$work/delete-node-pods.log"
  done
  case " $state" in *" Complete "*|*" Failed "*) break ;; esac
  sleep 1
done
case " $state" in
  *" Complete "*) ;;
  *) echo "--- delete-node pod logs (deduplicated)"; awk '!seen[$0]++' "$work/delete-node-pods.log" 2>/dev/null | tail -30 | sed 's/^/  /'
     fail "the delete-node Job did not complete (conditions: ${state:-none})" ;;
esac
# The kind kubelet is still running, unlike a blade Ironic powered off, so it may re-create the
# Node at any moment. What must hold is that the drained OBJECT is gone.
[ "$(node_uid)" != "$OLD_UID" ] || fail "the Node $W is still the drained object (uid $OLD_UID)"
echo "  ok  step $step: the drained Node object is gone"

step=9
docker exec "$W" systemctl restart kubelet || void "cannot restart the kubelet on $W"
NEW_UID=""
for _ in $(seq 1 90); do
  NEW_UID="$(node_uid)"
  [ -n "$NEW_UID" ] && [ "$NEW_UID" != "$OLD_UID" ] && break
  sleep 2
done
[ -n "$NEW_UID" ] && [ "$NEW_UID" != "$OLD_UID" ] || fail "the kubelet on $W registered no new Node"
echo "  ok  step $step: $W registered a new Node"
expect "Node unschedulable after rejoining" "$(node_unsch)" false
kubectl wait --for condition=Ready --timeout 120s "node/$W" >/dev/null || fail "the new Node $W never became Ready"
# The canary has been Pending since the drain (pinned to $W). A schedulable Node takes it back.
for _ in $(seq 1 60); do [ "$(canary_on_w)" = 1 ] && break; sleep 2; done
expect "canary pods running on the rejoined $W" "$(canary_on_w)" 1

step=10; up none
expect "BaremetalHost after the entry is removed" "$(bh)" absent

echo "PASS: drain gate holds through 10 steps"
