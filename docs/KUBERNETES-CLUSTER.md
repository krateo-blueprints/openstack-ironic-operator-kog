---
type: Architecture
title: kubernetes-cluster composition
description: The layered kubernetes-cluster composition — provision a real Kubernetes cluster on Ironic-managed bare-metal nodes from one Custom Resource, the Ironic provision FSM, the CP/worker rendezvous, and the HA/etcd model.
resource: oci://ghcr.io/krateo-blueprints/charts/baremetal-host
tags: [ironic, kubernetes-cluster, composition, kubeadm, architecture]
timestamp: 2026-08-11T00:00:00Z
---

# `kubernetes-cluster` composition

Provision a real Kubernetes cluster on Ironic-managed bare-metal nodes by applying **one** Custom Resource. No Go operator, no extra controllers — a layered Krateo composition that decomposes into well-known primitives and ends up calling Ironic's REST API.

> **v0.11.0 architecture change.** HA clusters (cpNodes > 1) now run etcd as a host **systemd unit** on each CP, bootstrapped from a static `initial-cluster=` list. kubeadm sees etcd as **external** and skips the join-time etcd-member-dance that broke v0.10.15 HA with an irrecoverable ghost-member loop. Single-CP path is unchanged (kubeadm stacked etcd). Full design rationale and bootstrap sequence: [`KUBERNETES-CLUSTER-V0.11.0-DESIGN.md`](KUBERNETES-CLUSTER-V0.11.0-DESIGN.md). Restore runbook: [`RUNBOOK-ETCD-RESTORE.md`](RUNBOOK-ETCD-RESTORE.md).
>
> **Superseded again in v0.12.0: etcd went BACK to kubeadm-stacked, and the
> snapshot CronJob described in the restore runbook was deleted with it.** So the
> "host systemd unit" architecture above describes v0.11.x only, and
> `controlPlane.etcd.*` is vestigial on current charts. There are no scheduled
> etcd backups. Recorded 2026-11-17; until then the only trace of the revert was
> a comment in an empty template file.
>
> New required value for HA: `controlPlane.nodes[].oobIp` (the OOB-network IP — etcd peer URLs are hard-pinned there). New optional values: `controlPlane.etcd.{aptPackage,snapshotImage,snapshotSchedule,snapshotRetentionDays}`.
>
> **Superseded in v0.13.2, and this note is kept only because it dates the change.** `controlPlane.nodes[].oobIp` is **vestigial and read by nothing** — measured 2026-11-12: zero template interpolations, against 15 for `.nodeUuid` as a control. etcd's address is resolved at runtime from the bootstrap's own `spec.extra.etcd_ip`. The "hard-pinned" mechanism described above is the one v0.13.2 removed, because a render-time read happens before the bootstrap has booted.

## Table of contents

- [Layered architecture](#layered-architecture)
- [Ironic provision-state FSM](#ironic-provision-state-fsm)
- [Cluster bringup — sequence diagram](#cluster-bringup--sequence-diagram)
- [The rendezvous: how the worker finds the CP](#the-rendezvous-how-the-worker-finds-the-cp)
- [Bridge sidecar — state machine](#bridge-sidecar--state-machine)
- [Workload kubeconfig delivery (v0.10.13)](#workload-kubeconfig-delivery-v01013)
- [What each embedded script does](#what-each-embedded-script-does)
- [Spec reference](#spec-reference)
- [Day-2 operations](#day-2-operations)
- [Accessing the provisioned cluster](#accessing-the-provisioned-cluster)
- [Troubleshooting playbook](#troubleshooting-playbook)
- [Related docs](#related-docs)

---

## Layered architecture

Every chart below ships its own [`CompositionDefinition`](https://docs.krateo.io/key-concepts/composition-definition/); Krateo's `composition-dynamic-controller` (cdc) turns each CR into a Helm release at the next layer down.

```mermaid
flowchart TB
  user(["👤 user"])
  KC["<b>KubernetesCluster</b> CR<br/><i>kubernetes-cluster chart</i><br/>lifecycle-cp · lifecycle-cp-replicas · lifecycle-cp-recovery<br/>lifecycle-workers · drain-jobs · rbac"]
  BH["<b>BaremetalHost</b> CR × N (one per blade)<br/><i>baremetal-host chart</i><br/>node · ports · transition-{manage,provide,deploy,<br/>undeploy,inspect,clean,power}"]
  KOG["<b>KOG primitives</b><br/>Node · Port · NodeProvision · NodePower<br/>Allocation · DeployTemplate · PortGroup<br/><i>generated from oas/ironic-*.yaml by oasgen-provider</i><br/>NodeConfiguration + PortConfiguration singletons"]
  Ironic["<b>Ironic REST API</b><br/>/v1/nodes · /v1/ports · /v1/nodes/{id}/states/provision<br/>/v1/nodes/{id}/states/power"]
  HW(["🖥️ bare-metal blades<br/>(Redfish/IPMI BMC)"])

  user -->|kubectl apply| KC
  KC -->|cdc renders BHs| BH
  BH -->|cdc-bh renders primitives| KOG
  KOG -->|rest-dynamic-controller fires REST| Ironic
  Ironic -->|drives| HW

  classDef topLayer fill:#1f2937,color:#fff,stroke:#0ea5e9,stroke-width:2px
  classDef layer fill:#0f172a,color:#fff,stroke:#475569
  class KC,BH,KOG,Ironic layer
  class user,HW topLayer
```

The siblings `BaremetalLifecycle` (a slim `enroll → active` with no rebuild lifecycle) and `BaremetalDiscovery` (a manage + inspect pass surfacing inventory in `Node.status`) used to ship separate composition charts at narrower scopes. Both were **retired on 2026-11-25**: `baremetal-host` absorbed the split, and `kubernetes-cluster` always rendered `BaremetalHost` directly because it needs the full state machine.

---

## Ironic provision-state FSM

KOG's `NodeProvision` rdc drives Ironic through the state machine by `PUT`ing a `target` on `/v1/nodes/{id}/states/provision`. The `baremetal-host` chart renders one `NodeProvision` CR per transition, gated on the current `provision_state`.

```mermaid
stateDiagram-v2
    [*] --> enroll: POST /v1/nodes
    enroll --> verifying: target=manage
    verifying --> manageable: ok
    manageable --> inspecting: target=inspect
    inspecting --> manageable: ok
    manageable --> cleaning: target=provide
    cleaning --> available: ok
    available --> deploying: target=active
    deploying --> wait_call_back: image written
    wait_call_back --> active: ramdisk done
    active --> deleting: target=deleted (undeploy)
    deleting --> available: ok
    active --> rescue_wait: target=rescue
    rescue_wait --> rescue: ok
    rescue --> active: target=unrescue
    manageable --> [*]: DELETE /v1/nodes/{id}

    enroll --> error: failure
    verifying --> error: driver_info bad
    cleaning --> error: clean step failed
    deploying --> error: image fetch/write failed
    inspecting --> error: agent timeout
    error --> manageable: target=manage<br/>(operator-driven recovery)
```

The chart's `lifecycle-cp.yaml` template renders the BH with `spec.image`, `configDrive`, and `online: true`. KOG walks the state machine forward automatically; the chart only re-renders to inject the right `NodeProvision` per state.

---

## Cluster bringup — sequence diagram

End-to-end on a fresh apply of `KubernetesCluster sample`. Real timing measured on the integration lab, Debian 13 trixie, k8s 1.36.2: **23-24 min hands-off, 0 pod restarts** (since v0.10.12 aligned cgroup drivers).

```mermaid
sequenceDiagram
  actor user as 👤 user
  participant mgmt as Mgmt cluster (kind)
  participant ironic as 🛢️ Ironic
  participant cp as blade06 (CP)
  participant worker as blade10 (worker)

  user->>mgmt: kubectl apply KubernetesCluster sample
  Note over mgmt: cdc helm-installs<br/>kubernetes-cluster chart

  mgmt->>mgmt: renders sample-cp-blade06 BH
  Note over mgmt: cdc-bh helm-installs<br/>baremetal-host chart →<br/>Node + Port×2 + NodeProvision

  mgmt->>ironic: POST /v1/nodes (blade06)
  mgmt->>ironic: POST /v1/ports × 2
  mgmt->>ironic: PUT manage
  Note over ironic: enroll → verifying → manageable
  mgmt->>ironic: PUT provide
  Note over ironic: cleaning → available
  mgmt->>ironic: PUT active + configdrive
  Note over ironic: deploying → wait call-back → active
  ironic->>cp: ✨ boot with cloud-init

  cp->>cp: install-k8s.sh<br/>(containerd cfg + SystemdCgroup=true)
  cp->>cp: cp-init.sh<br/>(kubeadm init + flannel)
  cp->>mgmt: POST Secret<br/>sample-workload-kubeconfig
  cp->>ironic: PATCH node.extra<br/>{kubeadm_join, cert_key}

  loop every 10s
    mgmt->>ironic: GET /v1/nodes/blade06<br/>(bridge sidecar)
  end
  mgmt->>mgmt: PATCH Node.spec.extra<br/>(bridge mirrors)
  Note over mgmt: cdc re-reconciles sample CR;<br/>joinCommand lookup resolves;<br/>renders sample-worker-blade10 BH

  mgmt->>ironic: POST /v1/nodes (blade10) + ports
  mgmt->>ironic: PUT active + worker configdrive
  Note over ironic: deploying → active
  ironic->>worker: ✨ boot

  worker->>worker: install-k8s.sh
  worker->>worker: join.sh (30 × 20s retry)
  worker->>cp: kubeadm join 192.168.0.206:6443
  Note over cp,worker: TLS handshake + bootstrap

  cp-->>user: blade06 Ready + blade10 Ready<br/>(via sample-workload-kubeconfig)
```

---

## The rendezvous: how the worker finds the CP

The bare-metal blade can reach Ironic on the lab's OOB network, but it CAN'T reach the management cluster directly — the WG tunnel routes mgmt → lab, not the reverse. So the worker's `kubeadm join …` command must be embedded in its userData at chart-render time, but that command doesn't exist until the CP has run `kubeadm init`.

The chart resolves the chicken-and-egg through **Ironic `node.extra` as a publish-board**, plus a bridge sidecar that mirrors back into the management cluster:

```mermaid
sequenceDiagram
    participant cp as blade06 (CP)
    participant ironic as 🛢️ Ironic node.extra
    participant bridge as bridge sidecar<br/>(wg-pod)
    participant nodecr as Node CR<br/>(mgmt cluster)
    participant cdc as cdc-kubernetes-cluster
    participant wbh as sample-worker-blade10 BH

    cp->>ironic: 1️⃣ publish-join.sh PATCH<br/>extra: { kubeadm_join, cert_key }

    loop every 10s
      bridge->>ironic: 2️⃣ GET /v1/nodes/blade06
      ironic-->>bridge: extra: {...}
    end

    bridge->>nodecr: 3️⃣ PATCH spec.extra<br/>(mirrors Ironic.extra)

    Note over cdc: natural reconcile cadence;<br/>helm-templates the chart;<br/>joinCommand lookup<br/>now finds Node.spec.extra<br/>.kubeadm_join

    cdc->>wbh: 4️⃣ renders BH with<br/>kubeadm join 192.168.0.206:6443<br/>--token ... --discovery-token-ca-cert-hash ...<br/>embedded in spec.configDrive.userData
```

The publish-board pattern means the worker BH simply doesn't render until the CP has published. The cdc picks up the bridged value on its next reconcile.

For HA the same pattern carries `cert_key` — the encryption key for kubeadm's `kubeadm-certs` Secret, so replica CPs can `kubeadm join --control-plane --certificate-key`.

---

## Bridge sidecar — state machine

`scripts/ironic-node-extra-bridge.py` runs in its own **`ironic-extra-bridge` Deployment** (it was a sidecar in the `wg-ironic-proxy` pod until that manifest was deleted on 2026-11-04). Two responsibilities, run in every 10s tick:

```mermaid
flowchart TB
  start([⏱ 10s tick])
  start --> list[list Node CRs in openstack<br/>via mgmt-api SA]
  list --> forEachNode{for each Node CR}

  forEachNode --> getIronic[GET /v1/nodes/uuid<br/>via keystone proxy]
  getIronic --> chkState{provision_state in<br/>active, deploying,<br/>wait call-back?}

  chkState -->|yes| chkDiff{Ironic.extra ≠<br/>Node.spec.extra<br/>for managed keys?}
  chkDiff -->|yes| patchCR[PATCH Node.spec.extra<br/>with new values<br/><i>log: bridged extra keys</i>]
  chkDiff -->|no| nodeDone([done for this CR])
  patchCR --> nodeDone

  chkState -->|no| clearBoth[Clear managed keys from BOTH:<br/>• PATCH Ironic.extra — remove<br/>• PATCH Node.spec.extra — remove<br/><i>stops stale CA hashes leaking<br/>into next deploy</i>]
  clearBoth --> nodeDone

  nodeDone --> reaperStart

  reaperStart[list Port + Node +<br/>NodeProvision + NodePower CRs]
  reaperStart --> listSecrets[list helm release secrets in ns]
  listSecrets --> forEachPrim{for each<br/>KOG primitive}
  forEachPrim --> hasAnn{has annotation<br/>meta.helm.sh<br/>/release-name?}
  hasAnn -->|no| skip([skip])
  hasAnn -->|yes| matchSec{secret with that<br/>release-name exists?}
  matchSec -->|yes| skip
  matchSec -->|no| ageCheck{CR ≥ 60s old?}
  ageCheck -->|no| skip
  ageCheck -->|yes| reap[strip finalizer +<br/>DELETE the CR<br/><i>log: reaped orphan</i>]
  reap --> skip

  skip --> done([tick complete])

  classDef branch fill:#1e3a8a,color:#fff
  class chkState,chkDiff,hasAnn,matchSec,ageCheck branch
```

Logs to inspect: `kubectl -n openstack logs <wg-pod> -c ironic-extra-bridge -f`. Expected log lines: `bridged extra keys ['kubeadm_join', 'cert_key'] from Ironic to CR blade06`, `cleared Ironic.extra keys ['kubeadm_join'] on blade06 (state=available)`, `reaped orphan ports/blade10-00-60-2f-3a-81-01 (release=... not tracked)`.

---

## Workload kubeconfig delivery (v0.10.13)

The CP's cloud-init publishes `/etc/kubernetes/admin.conf` as a Secret in the management cluster, so external users get the workload kubeconfig with one `kubectl` call instead of SSH-scping the file off the blade.

```mermaid
sequenceDiagram
    participant cp as blade06 cloud-init
    participant proxy as kubectl-proxy<br/>(wg-pod, 198.51.100.5:8443)
    participant api as kind apiserver

    Note over cp: publish-workload-kubeconfig.sh<br/>runs after cp-init.sh

    cp->>cp: base64 -w0 /etc/kubernetes/admin.conf
    cp->>proxy: POST /api/v1/namespaces/openstack/secrets<br/>Authorization: Bearer <cp-publisher token><br/>{ kind: Secret,<br/>  metadata: { name: sample-workload-kubeconfig },<br/>  data: { kubeconfig: <b64> } }
    proxy->>api: forwards with proxy's SA token
    api-->>proxy: 201 Created
    proxy-->>cp: 201 Created

    alt 409 Conflict (Secret exists)
      cp->>proxy: PATCH .../secrets/sample-workload-kubeconfig<br/>Content-Type: application/merge-patch+json<br/>{ data: { kubeconfig: <b64> } }
      proxy->>api: forwards
      api-->>proxy: 200 OK
      proxy-->>cp: 200 OK
    end

    Note over cp: on any other error:<br/>5× retry, backoff attempt × 10s<br/>logs to /var/log/publish-workload-kubeconfig.log
```

The `<clusterName>-cp-publisher` SA is created by the chart's `rbac.yaml` with `secrets: create, get` in the openstack namespace. Its bearer token is read at helm-template time via `lookup` and baked into the userData — same machinery used by the join-publish path.

The Secret carries:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: sample-workload-kubeconfig
  namespace: openstack
  labels:
    kubernetescluster.ogen.krateo.io/cluster: sample
type: Opaque
data:
  kubeconfig: <base64 of admin.conf>
```

The decoded `admin.conf` server URL is `https://<cp-data-ip>:6443` — the IP `cp-init.sh` pinned via `--apiserver-advertise-address` since v0.10.10.

---

## What each embedded script does

Each script is dropped into the CP's cloud-init `write_files:` by the chart and called from `runcmd:`. The CP runcmd order is:

```mermaid
flowchart LR
  A[install-k8s.sh] --> B[cp-init.sh]
  B --> C[publish-workload-kubeconfig.sh]
  C --> D[publish-join.sh]
  D --> E[systemctl enable<br/>kubeadm-token-refresh.timer]
```

| Script | Logs to | What it does |
|---|---|---|
| `install-k8s.sh` | `/var/log/install-k8s.log` | apt-install `kubeadm`/`kubelet`/`kubectl`/`containerd`; rewrite `/etc/containerd/config.toml` (`bin_dir=/opt/cni/bin`, **`SystemdCgroup=true`** — fixes the etcd-flap, v0.10.12); restart containerd; switch iptables/ip6tables to `legacy`; `modprobe overlay br_netfilter` + sysctls (`net.ipv4.ip_forward=1`, bridge-nf-call-*) |
| `cp-init.sh` | `/var/log/cp-init.log` | detect `ADVERTISE_IP` from `ip route get 8.8.8.8`; `openssl rand -hex 32 > /etc/kubernetes/cert-key`; `kubeadm init --apiserver-advertise-address=$ADVERTISE_IP` (pinned in v0.10.10 to remove dual-NIC autodetect race); copy `admin.conf` to `/root/.kube/config`; `kubectl apply` flannel |
| `publish-workload-kubeconfig.sh` | `/var/log/publish-workload-kubeconfig.log` | base64 `admin.conf` → POST Secret (or PATCH on 409) to mgmt cluster's openstack namespace as `<clusterName>-workload-kubeconfig`; 5× retry on transient failures (v0.10.13) |
| `publish-join.sh` | `/var/log/publish-join.log` | `kubeadm token create --print-join-command` (24h TTL); Keystone v3 password auth to lab Keystone (system_scope); PATCH `/v1/nodes/<uuid>` with JSON-Patch `add` of `/extra/kubeadm_join` and `/extra/cert_key`; 5× retry |
| `kubeadm-token-refresh.timer` (systemd) | journal | Re-runs `publish-join.sh` every 12h (50% margin under the 24h token TTL) so workers joining beyond day 1 get a valid token |

The worker's runcmd is simpler:

```mermaid
flowchart LR
  WA[install-k8s.sh] --> WB[join.sh]
```

| Script | Logs to | What it does |
|---|---|---|
| `install-k8s.sh` (worker variant) | `/var/log/install-k8s.log` | same as the CP version minus `kubectl` install — `kubeadm`/`kubelet`/`containerd` is enough for a worker |
| `join.sh` | `/var/log/join.log` | 30 × 20s retry loop running the join command embedded by the chart at render time. Was added in v0.10.9 (before v0.10.12 made the flap go away entirely; still useful for any transient CP unreachability). |

---

## Spec reference

### Identity + image

```yaml
spec:
  clusterName: sample
  k8sVersion: v1.36.2                   # any v1.30+ that pkgs.k8s.io publishes
  image:
    source: http://172.19.74.1:8089/debian-13-genericcloud-amd64.qcow2
    checksum: http://172.19.74.1:8089/CHECKSUM
```

`k8sVersion` is matched to the latest `-X.X` Debian package suffix at install time via `apt-cache madison` (v0.10.11 fix — older minors ship `-1.1`, v1.36+ ships `-2.1`).

### CNI + network

```yaml
spec:
  cni:
    install: flannel
    manifestUrl: https://github.com/flannel-io/flannel/releases/download/v0.29.0/kube-flannel.yml
  network:
    podCIDR: 10.244.0.0/16
    serviceCIDR: 10.96.0.0/12
    managementApiReachability: nodeport-dns
    dnsServers: []                      # 0.17.14+: added to DHCP's resolvers; default [] = DHCP's only (0.17.13 and earlier always added 8.8.8.8)
  controlPlane:
    advertiseSubnet: 10.0.0.0/24        # 0.17.14+, single control plane only; see below
```

Each blade gets one DHCP network per declared port. The network_data link ids are labels
(`port0`, `port1`, ...): cloud-init names each NIC by its MAC, so servers whose NICs are named
differently need nothing. A single control plane advertises the source address of its default
route; with no default route it uses its only global IPv4 address, and with several it stops and
asks for `controlPlane.advertiseSubnet`, the CIDR whose address it should use. An HA control plane
derives its address from `controlPlane.endpoint` instead.

### Package and image sources (0.17.14+)

Every address a blade fetches from is a value, with the upstream address as its default, so a
cluster that sets none behaves as before. Point them at mirrors for a network that cannot reach
upstream, air-gapped included. A mirror must serve the same paths as the source it replaces.

```yaml
spec:
  sources:
    kubernetesApt: https://apt.example.com/k8s      # + /<minor>/deb/; default https://pkgs.k8s.io/core:/stable:
    containerdApt: https://apt.example.com/docker   # default https://download.docker.com/linux/debian
    containerdAptSuite: trixie                      # Debian release of image.source
    helm: https://files.example.com/helm            # helm-<cni.helmVersion>-linux-amd64.tar.gz; default https://get.helm.sh
    ciliumCharts: https://charts.example.com/cilium # default https://helm.cilium.io/
    hydrophone: https://files.example.com/hydrophone # <conformance.version>/...; default GitHub releases
    registryMirrors:                                # containerd hosts.toml on every blade
      - registry: registry.k8s.io
        url: https://mirror.example.com
      - registry: docker.io
        url: https://harbor.example.com/v2/dockerhub-proxy
        overridePath: true                          # the url already carries /v2 and a project path
  kubeVip:
    image: registry.example.com/kube-vip/kube-vip:v0.8.7
  cni:
    manifestUrl: https://files.example.com/kube-flannel.yml   # flannel path only
```

`registryMirrors` covers every image the blades pull (kubeadm's control-plane images, the pause
image, the CNI, kube-vip) without renaming any: containerd tries each mirror for that registry in
order, then the registry itself. The install script stops if containerd's config does not read
`/etc/containerd/certs.d`, rather than ignore the mirrors. The drain Job runs in the management
cluster, not on a blade: mirror it with `workers.drainImage`.

### Ironic endpoint + auth

```yaml
spec:
  ironicAuth:
    authUrl:    http://172.19.74.1:5000
    ironicUrl:  http://172.19.74.1:6385
    username:   admin
    password:   <…>
    userDomain: Default
  configurationRef:
    name:      ironic-endpoint
    namespace: openstack
```

`configurationRef` is what the KOG primitives use to talk to Ironic. The configuration is read from the namespace the blades' resources are created in (`lifecycleNamespace`, or the composition's namespace when that is empty), so it must live there; since 0.17.15 a `namespace` naming any other namespace is refused at render instead of being silently ignored. `ironicAuth` is what the CP's `publish-join.sh` uses to PATCH Ironic from the blade itself (Keystone auth, system_scope).

The two inert inputs that used to sit in this block, `ironicApiUrl` and `ironicApiVersion`, were **removed from the input contract in 0.14.0** -- schema, `values.yaml` and manifests. They are no longer accepted: a CR that sets either is rejected by the API server with `unknown field`, rather than accepted and ignored.

### Management-cluster ingress

```yaml
spec:
  managementCluster:
    serviceAccountNamespace: openstack   # optional
    caBundle: ""                         # optional escape hatch
```

`managementCluster.apiUrl` and `serviceAccountName` were **removed in 0.13.25**: the CP no longer talks to the management apiserver, and what it publishes travels through Ironic's `node.extra`. See docs/USER-GUIDE.md "Cluster ingress" for how blades reach the management cluster and for the workload `controlPlane.endpoint` rule.

### Control plane

```yaml
spec:
  controlPlane:
    endpoint: ""                                # empty = derived on HA; if set: IPv4 inside a blade subnet (not a hostname) -- #216
    node:                                       # bootstrap CP (index 0)
      nodeName: blade06
      nodeUuid: 2f05176e-…
      driver: redfish
      driver_info:
        redfish_address:   http://172.19.74.11:8000
        redfish_system_id: /redfish/v1/Systems/blade06
        redfish_username:  ironic
        redfish_password:  "<bmc-password>"
        redfish_verify_ca: false
      parentNode: 5113ab44-…
      ports:
        - { address: "00:60:2f:36:81:01", pxe_enabled: true }
        - { address: "00:60:2f:36:81:02", pxe_enabled: false }
    # day-2 levers
    upgrade:
      targetNode: ""                            # set to CP nodeName to re-image
    recovery:
      failedNodes: []
```

### Workers

```yaml
spec:
  workers:
    drainTimeout: 5m
    # drainImage: registry.example.com/kubectl:v1.36.6   # optional mirror; default is upstream kubectl at k8sVersion
    nodes:
      - nodeName: blade10
        nodeUuid: fcae4724-…
        driver: redfish
        driver_info: { … }
        parentNode: 5113ab44-…
        ports: [ … ]
    removed: []                                 # move entry here to drain+undeploy
```

---

## Day-2 operations

| Goal | What to change in the CR |
|---|---|
| Add a worker | append to `spec.workers.nodes[]` |
| Drain + remove a worker | move entry from `workers.nodes[]` to `workers.removed[]` — the chart renders a drain Job mounting `<cluster>-workload-kubeconfig`, then sets `spec.undeploy: true` on the BH once drain succeeds; once the BaremetalNode reports `available` (0.17.13+) a second Job, `delete-node-<cluster>-<node>`, deletes the worker's Node from the workload cluster, so a worker listed again registers a fresh, uncordoned Node. Remove the entry from `workers.removed[]` only after that Job has completed |
| Add an HA replica CP | append to `spec.controlPlane.nodes[]` — gates on bootstrap CP's `cert_key` being present in the Node CR |
| Reimage a CP for a k8s patch upgrade | set `spec.controlPlane.upgrade.targetNode` to the nodeName; chart re-renders BH with `undeploy: true, undeployMode: full`; clear once Ironic walks back to `available` |
| Recover a failed CP | add nodeName to `spec.controlPlane.recovery.failedNodes` |
| Refresh kubeadm join token | nothing — `kubeadm-token-refresh.timer` re-runs `publish-join.sh` every 12h |
| Rotate the workload-kubeconfig Secret | `kubectl -n openstack delete secret <cluster>-workload-kubeconfig` then annotate the KubernetesCluster CR to nudge cdc; OR just wait for the next CP reboot |

---

## Accessing the provisioned cluster

### Recommended — workload-kubeconfig Secret (v0.10.13)

```sh
kubectl -n openstack get secret <cluster>-workload-kubeconfig \
  -o jsonpath='{.data.kubeconfig}' | base64 -d > my.kubeconfig
sudo chmod 600 ./my.kubeconfig

KUBECONFIG=./my.kubeconfig kubectl get nodes -o wide
```

The decoded server URL is `https://<cp-data-ip>:6443`. Anyone with network access to the data network gets a working kubeconfig.

### Fallback — SSH-tunnel from a workstation that only reaches OOB

> **You need `nodeAccess` set for this to work, from chart 0.15.0 onwards.**
> Until 0.14.0 every node was provisioned with an unlocked `ironic` account,
> the password `baremetal` and `ssh_pwauth: true`, hardcoded — so `ssh
> ironic@...` below simply worked, and that is exactly why it was a defect.
> 0.15.0 is default-safe: with `nodeAccess` unset the account is **locked** and
> password authentication is **off**, so both commands in this section fail with
> no way in. Set one of:
>
> ```yaml
> nodeAccess:
>   sshAuthorizedKeys:
>     - "ssh-ed25519 AAAA... operator@workstation"   # preferred
> ```
>
> ```yaml
> nodeAccess:                      # lab only; rotate after
>   password: "<choose one>"
>   allowPasswordAuth: true        # BOTH are required
> ```
>
> These apply at provisioning time, via cloud-init. An already-provisioned node
> is not changed by editing them.

```sh
ssh -L 6443:192.168.0.206:6443 ironic@<cp-OOB-ip>

# in another shell — rewrite the server URL in the kubeconfig:
kubectl --kubeconfig=./my.kubeconfig config set-cluster <cluster> \
  --server=https://127.0.0.1:6443 --insecure-skip-tls-verify=true
```

The TLS SAN covers the apiserver's actual IP, so the tunnel breaks SAN verification — `--insecure-skip-tls-verify` is required.

### On-blade — when you're already SSHed in for debugging

```sh
ssh ironic@<cp-OOB-ip>
sudo KUBECONFIG=/etc/kubernetes/admin.conf kubectl get nodes
```

`/root/.kube/config` is the same file (`cp-init.sh` `cp`'d it on first boot).

---

## Troubleshooting playbook

Order matters: top of the table = check first.

| Symptom | Where to look | Often-true root cause |
|---|---|---|
| Bootstrap CP's `cp_stage` starts with `failed-after-`, `cilium-attempt-`, `cni-attempt-` or `cni-failed-12-attempts:` (0.17.8+) | Read it without logging in: `kubectl get baremetalnode <cp> -o jsonpath='{.spec.extra.cp_stage}'`, or Ironic's `node.extra`. `failed-after-<stage>-line-<N>-exit-<rc>` names the last stage reached and the failing line of the RENDERED `cp-init.sh` (`helm template` the chart with the cluster's values to read line N; `unknown` means the failure was inside a function or a deliberate abort, whose message is in `/var/log/cp-init.log`). A CNI marker carries the attempt number and the tool's last output line. | `cp-init.sh` stopped there. Until 0.17.8 the marker was written only on success, so a failure after `kubeadm-init-ok` left `kubeadm-init-ok` standing, and twelve failed CNI attempts exited 0. The drain credential (`drain_kubeconfig`) is published only after `cp-init.sh` ends, so it is absent while the CNI step is failing. A healthy bootstrap ends at `cp-init-done`. |
| No `<cluster>-workload-kubeconfig` Secret, and the bootstrap CP's `drain_kubeconfig` never appears (its `cp_stage` may read `cp-init-done`) | `kubectl get baremetalnode <cp> -o jsonpath='{.spec.extra.cp_stage}'`. From 0.17.10 a failed publish reads `drain-kubeconfig-failed:<step>:<reason>`: `apply:` (the identity manifest never applied), `token:` (the token controller never populated the Secret), `publish:ironic-http-<code>` or `publish:keystone-auth-failed-after-<n>-attempts` (Ironic or Keystone refused or stayed busy), `<step>:exit-<rc>` (an exit nobody planned). The blade's `/var/log/publish-drain-kubeconfig.log` has the rest. | `publish-drain-kubeconfig.sh` gave up. Before 0.17.10 it waited 60s for the token and gave Ironic 5 attempts in about 2.5 minutes, and said nothing outside the blade. It runs once, from cloud-init, after `publish-join.sh`: the cluster comes up without it, but no worker can be drained until it is published. |
| Worker moved to `workers.removed[]` is cordoned (`SchedulingDisabled`) but the drain Job fails within seconds and never undeploys | `kubectl -n <ns> logs -l kubernetescluster.ogen.krateo.io/role=drain` (0.17.9+ keeps failed drain pods; earlier charts let the Job delete them). A forbidden error naming `daemonsets` in API group `apps` is this row. | **The cluster was built by a chart before 0.17.9.** Its drain ServiceAccount (`<clusterName>-drainer`, minted once by the bootstrap CP) may not GET DaemonSets, which `kubectl drain --ignore-daemonsets` needs for every DaemonSet pod on the node, so no drain can succeed. A chart upgrade does not fix it: the role is created once from cloud-init and a userData change never redeploys an active blade. One-time fix, as a cluster-admin of the WORKLOAD cluster: `kubectl patch clusterrole <clusterName>-drainer --type=json -p '[{"op":"add","path":"/rules/-","value":{"apiGroups":["apps"],"resources":["daemonsets"],"verbs":["get"]}}]'`; the failed drain Job is removed by its `ttlSecondsAfterFinished` (1 h) and the next reconcile renders a new one; deleting it yourself only skips that wait. |
| A worker listed in `workers.nodes[]` again rejoins `Ready` but `SchedulingDisabled`, or the `delete-node-<cluster>-<node>` Job fails within seconds | `kubectl -n <ns> logs -l kubernetescluster.ogen.krateo.io/role=delete-node`. A forbidden error saying it `cannot delete resource "nodes"` is this row. | **The cluster was built by a chart before 0.17.13** (#297). Its drain ServiceAccount (`<clusterName>-drainer`) may not delete Nodes, so the removed worker's old Node, cordoned by the drain, survives the undeploy and the re-added worker re-registers onto it. As above, a chart upgrade does not change the role. One-time fix, as a cluster-admin of the WORKLOAD cluster: `kubectl patch clusterrole <clusterName>-drainer --type=json -p '[{"op":"add","path":"/rules/-","value":{"apiGroups":[""],"resources":["nodes"],"verbs":["delete"]}}]'`; the failed Job is removed by its `ttlSecondsAfterFinished` (1 h) and the next reconcile renders a new one while the entry is still in `workers.removed[]`. A worker that already rejoined cordoned needs `kubectl uncordon <node>` once. |
| Node reaches Ironic `active` but publishes NOTHING (empty `spec.extra`, no `cp_stage`) | **First `sudo tail /var/log/publish-stage.log`** — it says `stage=… NOT PUBLISHED: …` when the REPORTER failed rather than the thing it reports on, which looks identical from the cluster and points at the wrong cause below. If that log is clean or absent, then `sudo tail -30 /var/log/install-k8s.log` | **A NIC missing from the node's `ports` list.** `networkData` is derived from `ports`, one link per entry, so an undeclared port is an interface the OS never configures. With only the PXE NIC declared the blade has no default route, `apt-get update` cannot resolve `deb.debian.org`/`pkgs.k8s.io`, `apt-cache madison kubelet` returns empty, and `install-k8s.sh` dies on `test -n "$K8S_PKG_VER"` before anything k8s-related. Ironic still says `active` — writing the image DID succeed. Check `ip route show default` on the blade; compare `/sys/class/net/*/address` against the `ports` you declared. |
| All `BaremetalNode` CRs stuck `Terminating`, rdc looping `DELETE /v1/nodes/<id>` | `kubectl get baremetalnodes -o json \| jq '.items[].metadata.deletionTimestamp'` | **A node was removed from spec while Ironic-`active`.** Ironic refuses DELETE on an active node, so the finalizer never clears. The teardown LOOKS successful first — the BaremetalHost disappears, the release manifest shrinks, the composition reports `Ready=True` — because only the Kubernetes objects went. Fixed by baremetal-host 0.5.6's `pre-delete` hook (drives undeploy first, fails closed). Pre-0.5.6: re-add the node with `upgrade.targetNode` so a NodeProvision walks it to `available`, after which the pending DELETE completes by itself. |
| etcd / apiserver restart counter climbing every ~11s | `grep cgroupDriver /var/lib/kubelet/config.yaml` vs `grep SystemdCgroup /etc/containerd/config.toml` on the CP | cgroup-driver mismatch. Aligned to `systemd` since v0.10.12. If you see it again, the chart's containerd config rewrite was overridden by something. |
| `KubernetesCluster` stuck `Ready: False` | `kubectl -n krateo-system logs deploy/kubernetesclusters-v0-X-X-controller` | core-provider regenerated the cdc; the sample CR may be at an apiVersion no longer served. Re-apply the manifest with the latest `composition.krateo.io/v0-X-X`. |
| `BaremetalHost` stuck `Synced: False` "exists and cannot be imported" | `kubectl -n openstack get port,nodeprovision,nodepower` for orphans | half-failed prior helm install. Bridge reaper deletes them after 60s (v0.10.8). If reaper isn't running, restart wg pod. |
| Worker never joins, `kubelet.conf` missing on blade10 | `sudo tail /var/log/join.log` on blade10 | apiserver was flapping at join time (pre-v0.10.12) or worker has a stale join command (pre-v0.10.8 bridge clear-on-non-active). |
| Worker has `kubelet.conf` but says `connect: connection refused` | check the CP's apiserver | same etcd-flap cluster of symptoms. v0.10.12 fix should hold. |
| `<cluster>-workload-kubeconfig` Secret missing | `sudo tail /var/log/publish-workload-kubeconfig.log` on CP | SA token wasn't rendered (rbac.yaml race) — re-render BH by annotating the KubernetesCluster CR. |
| `<cluster>-workload-kubeconfig` exists but points at the wrong IP | decode it: `… \| base64 -d \| grep server:` | `--apiserver-advertise-address` resolved to an unexpected NIC. Check `ip route get 8.8.8.8` on the CP — should print the data network IP. |
| Bridge log spams `HTTP Error 403` | the SA's Role is missing a verb | patch `manifests/ironic-extra-bridge.yaml` Role; re-`make lab-tunnel-up`. The bridge needs `get,list,patch,delete` on `nodes,ports,nodeprovisions,nodepowers`. |
| `kubectl get bh -o yaml` shows the OLD `kubeadm_join` after a redeploy | check Ironic `node.provision_state` | bridge clears extra only when state is NOT `{active, deploying, wait call-back}` (v0.10.8). If clearing isn't happening, restart the wg pod. |
| New worker BH never renders even though blade06 is Ready | check Node CR | `Node.spec.extra.kubeadm_join` is the gate. Verify bridge mirrored it; if not, `kubectl -n openstack logs <wg-pod> -c ironic-extra-bridge --tail=30`. |

### Data-driven debug discipline

When a symptom survives one chart cut, the next move is **diagnostics on the live cluster, not the next chart cut**.

Concretely: SSH into the CP, run the relevant `grep`/`journalctl`/`crictl` commands, read the output. The 11-second etcd kill that started this whole journey was visible from `grep cgroupDriver` + `grep SystemdCgroup` in under a minute — we'd burned nine chart cuts speculating before doing that. Don't repeat that mistake.

### Four traps that report success

Each of these cost most of a day, and all share a shape: **the layer you are watching reports success while the thing you care about has failed.**

**Ironic `active` is not "the node booted".** It means Ironic wrote a disk image, which it did. Whether cloud-init then ran, got a route, installed packages or reached `kubeadm init` is invisible from Ironic — and invisible from the cluster, because a node whose cloud-init aborted publishes nothing, which is indistinguishable from a node whose cloud-init is still running. Port probes do not disambiguate it either: an installed-but-unconfigured kubelet listens on nothing, exactly like an uninstalled one. The only instrument that answers is the blade's own `/var/log/install-k8s.log`.

**Deleting the CR is not decommissioning the machine.** See the Terminating row above.

**Invalid cloud-config is discarded in silence, and the network stage still runs.** cloud-init parses user-data as one YAML document. If any part of it is malformed the whole thing is dropped — no error on the console, nothing in Ironic, nothing in the CR. But `network_data` is a *separate* document, so the machine still boots, still configures both NICs, still answers SSH on its data address, and Ironic still reports `active`. What it does **not** do is apply `ssh_pwauth`, `write_files` or `runcmd` — so there is no kubelet, no kubeadm, and an empty `/etc/kubernetes`.

Two full six-node rebuilds died on this. The cause was a multi-line `python3 -c` snippet whose continuation lines sat at column 3 and so dedented out of the enclosing `content: |` block scalar:

```
ParserError: expected <block end>, but found '?'
in "<unicode string>", line 903, column 3:   try:
```

49,704 bytes of user-data, attached to the node, entirely inert. The tell is **sshd offering only `publickey`** long after deploy while the NICs are up: network stage yes, config stage no.

`baremetal-host` ≥ 0.6.2 fails the render when `configDrive.userData` does not parse, naming the node and quoting the parser. Keep that guard. And when editing an embedded script, keep every line indented inside its block — a single-line `python3 -c` instead of a multi-line one, as the node-uuid lookup already does.

**A served CRD version with no controller accepts your object and reconciles nothing.**

`KubernetesCluster.spec.lifecycleApiVersion` pins the apiVersion the parent renders its
`BaremetalHost` children at. core-provider deploys exactly **one** controller per
CompositionDefinition, at the chart's *current* version. When the pin goes stale — `v0-6-2`
while the installed chart is `0.6.3` — the CRD still **serves** `v0-6-2`, because old versions
stay served. So the object validates, `kubectl apply --dry-run=server` accepts it, and it is
created successfully.

Then nothing happens. No helm release, no `BaremetalNode`, no error, no event, no failed
condition, nothing red anywhere. Measured 2026-11-10: a newly added worker sat inert for
**45 minutes** before we concluded it never would reconcile.

**Fixing the pin is not sufficient, and this is the part that will catch you.**
`krateo.io/composition-version` is stamped onto the object **at creation**. Moving the
parent's pin leaves the existing child still labelled with the dead version and still inert —
so the fix looks applied and changes nothing. Recovery is two steps:

1. correct `spec.lifecycleApiVersion` to the served-and-controlled version, then
2. **delete the inert child** so the parent re-renders it.

After that it enrolled normally: 723s from delete to `active`, through the full
`enroll → manageable → available → deploying → active` walk.

> **Served and controlled are different populations.** `kubectl get crd -o jsonpath=…versions`
> tells you what is served. Only the Deployment list tells you what is *controlled*. No API
> joins the two, which is why this is invisible from the client side.

If you build a check for this, scope it to **resource** kinds. The `<Kind>Configuration` CRDs
are served and intentionally uncontrolled — they are resolved through `configurationRef`
rather than reconciled — so a naive "every served version must have a controller" assertion
flags them as broken and points the operator at the harmless half. Thanks to
`openstack-nova-operator-kog` for measuring that distinction on their own corpus.

### Never drive a destructive one-shot from observed state

A re-image gate once inferred "wipe this node" from `provision_state == active AND spec.extra empty`. That is not a transient condition — it is the **steady state of a node whose cloud-init failed**, so the wipe never cleared the condition that triggered it. The blade was re-imaged four times in thirty minutes.

The rule, which generalises past this repo (two Krateo components hit the same shape — a drain wait keyed on "could not observe the pod", and an existence check that cannot answer during `Pending`):

> If an action fails and leaves its own trigger intact, it repeats forever. The "attempted" record must be written **before** acting, by whatever owns the action, and must not depend on the state the action changes.

Corollary for the chart: `deployedConfigDriveHash` is `.Chart.Version`, **not** a content hash. Changing configdrive content within one chart version is therefore invisible to drift detection. Making it a real content hash is correct, but needs the empty-observed suppression reasoned through first — otherwise a node that never publishes gets re-imaged on every reconcile, which is the loop above.

### Calibrate a negative before believing it

Every wrong conclusion in this repo's history has been a negative result trusted before the instrument was tested. Real examples, all of which produced confident wrong answers:

| The "finding" | What was actually wrong |
|---|---|
| "`1.36.6` is not in the apt repo" | `curl` without `-L`; the repo answers 302 |
| "the configdrive is empty" | queried `.userData`; the chart emits `user_data` |
| "core-provider lacks pods RBAC" | `can-i` named a non-existent SA (`core-provider`, not `krateo-core-provider`) |
| "the release renders 0 BaremetalHosts" | wrong release name; cdc suffixes it (use the `krateo.io/release-name` label) |
| "five children were orphaned" | looked 60s after apply; they were mid-deletion |
| "exactly one conformance spec failed" | the grep matched one of **two** failure formats; counting distinct `In [It] at:` sites gave 2 |
| "cdc never surfaces helm's client log" | the logger **is** wired; its output is discarded behind *two* gates (a `connector-verbose` annotation **and** controller debug logging). Satisfying one gives silence identical to satisfying neither |
| "`k8sServiceHost` is already set" | `grep -c` returned 1 — matching a **comment**, not the flag. `grep -c -- '--set k8sServiceHost'` returned 0 |
| "hydrophone failed to start" | the blade had been **re-imaged**; anything installed on it by hand was gone with the disk |
| "the run is already in progress" | `pgrep -f "hydrophone --conformance"` matched **its own command line** |
| "six reconciles show `deleted:0`, so deletion is broken" | none of those reconciles **removed** anything; `deleted:0` is correct for a render with nothing to delete |
| "revision 40 and 41 both show 0 BaremetalHosts" | both revisions had been **pruned** by helm's history limit — the control (`wc -l` = 0) proved the read failed, not that the manifest was empty |

**Pair every negative with a known positive.** `grep` for a string you know exists. Probe a host you know answers. If the control fails too, you have an instrument problem, not a finding.

### A render-time value that can only be known at runtime

The chart renders **before the machine exists**. So any value derived from the provisioned machine — the VIP chosen by `arping`, the join token, the etcd endpoint — is **empty at render time**, always, on a fresh HA deploy. And Helm's `{{ if $x }}` / `{{ with $x }}` *silently omit the whole block* when `$x` is empty, so the failure presents as an **absence** rather than an error.

Four surfaces hit this in a single day, each with a different downstream symptom:

| Where | What was baked | Symptom |
|---|---|---|
| `join.sh` | `VIP={{ controlPlaneEndpoint }}` | `curl -k https:///healthz` — a URL with no host — 120 times, then abort |
| `kubeadm-init.yaml` | `{{ if $cpe }}controlPlaneEndpoint{{ end }}` | line omitted entirely; kubeadm refuses `--control-plane` joins forever after, so the cluster can never become HA |
| `kubeadm-join.yaml` | `apiServerEndpoint: {{ $cpe }}` | `APIServerEndpoint is not set`, five attempts per replica — while `join.sh` had *already resolved the VIP correctly* |
| Cilium install | `{{ with controlPlaneVip }}--set k8sServiceHost{{ end }}` | flags omitted. Harmless while kube-proxy existed; the moment it was replaced, nothing implemented the `kubernetes` Service, cilium-agent could not reach the apiserver, and `helm --wait` burned 10 minutes per attempt |

The rule:

> If a value is derived from the provisioned machine, resolve it **at runtime, on the machine, from the store the machine publishes to**. Never bake it at render time. Keep the rendered value only as an explicitly-documented fallback for the topology where it *is* knowable (single-CP), and make the failure path say which value was missing.

`resolve-node-extra.sh <key>` is that mechanism: it reads `node.extra` from Ironic — the store the blade itself publishes to, over the OOB network it already uses — so it depends on neither the management API nor the CR mirror.

**Auditing for the rest of the class is harder than it looks.** Grepping for `NAME={{ include ... }}` finds nothing, because the real instances are a local template variable (`{{- $cpe := include ... }}` used far below) or a flag inside a `with` block. The pass that works:

1. find every `define` whose body contains `lookup` — those are the render-time-empty helpers;
2. close over helpers that *include* one of those;
3. find local `$vars` assigned from any of them;
4. then search for uses of those vars **and** of the helpers directly, anywhere in emitted content.

That found 22 emission sites, of which two were still genuine risks after the first three were fixed.

---

## Related docs

- [USER-GUIDE.md](USER-GUIDE.md) — the `BaremetalHost` spec, transition-by-transition
- [E2E.md](E2E.md) — end-to-end timing breakdown + fixture manifests
- [KUBERNETES-CLUSTER-PLAN.md](KUBERNETES-CLUSTER-PLAN.md) — design rationale, milestones
- [REAL-IRONIC.md](REAL-IRONIC.md) — pointing the operator at a Keystone-protected Ironic
- [ORPHAN-RECOVERY.md](ORPHAN-RECOVERY.md) — the orphan KOG primitive story
- [BIFROST.md](BIFROST.md) — pointing the operator at a remote Bifrost
- [VS-METAL3.md](VS-METAL3.md) — comparison with Metal3
- [quickstart.md](quickstart.md) — bring up the local stack in 5 minutes
