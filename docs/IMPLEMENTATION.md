---
type: Architecture
title: Krateo Akmon — what is implemented
description: The complete implementation reference for Krateo Akmon, the CNCF-conformant installer that provisions bare metal through OpenStack Ironic and installs unmodified upstream Kubernetes on it — the two-blueprint architecture, the Ironic state machine, the Kubernetes layer, operations, the failure modes that report success, and the open upstream issues.
resource: oci://ghcr.io/krateo-blueprints/charts/kubernetes-cluster
tags: [ironic, bare-metal, kubernetes, conformance, cncf, krateo, kog, composition, architecture]
timestamp: 2026-11-04T00:00:00Z
---

# Krateo Akmon — what is implemented

**Krateo Akmon** installs unmodified upstream Kubernetes onto bare-metal
servers provisioned through OpenStack Ironic, driven entirely by declarative
Krateo compositions. It is an *installer* in CNCF's taxonomy, not a
distribution: it downloads vanilla Kubernetes from `pkgs.k8s.io` and patches
nothing.

**Status: CNCF conformant.** `hydrophone --conformance` against Kubernetes
**v1.36.6** on a six-node bare-metal cluster: **443 Passed, 0 Failed, 0
Pending, 7136 Skipped**, `SuiteSucceeded = true`. Artefacts and a reproduction
guide are in [`conformance/v1.36/`](../conformance/v1.36/).

This document describes what exists and why it is shaped the way it is. For
how to run it, see [`quickstart.md`](quickstart.md) and
[`USER-GUIDE.md`](USER-GUIDE.md). For how it differs from Metal³, see
[`VS-METAL3.md`](VS-METAL3.md).

---

## 1. The architecture, and the one idea it rests on

The distinguishing idea is **two blueprints, not one**.

```
          ┌──────────────────────────────────────────┐
          │  kubernetes-cluster  (the Kubernetes layer) │
          │  "given machines, make a cluster"          │
          └───────────────────┬──────────────────────┘
                              │ renders N BaremetalHost CRs
          ┌───────────────────▼──────────────────────┐
          │  baremetal-host  (the Ironic layer)       │
          │  "given a machine, drive its state"       │
          └───────────────────┬──────────────────────┘
                              │ renders KOG CRs
          ┌───────────────────▼──────────────────────┐
          │  BaremetalNode · Port · NodePower ·        │
          │  NodeProvision   → rest-dynamic-controller │
          └───────────────────┬──────────────────────┘
                              │ HTTP
                       OpenStack Ironic
```

The lower blueprint knows only about machines: enrol a node, attach its ports,
set power, walk its provision state. It has no concept of Kubernetes. The upper
blueprint knows only about clusters: which machines are control plane, which
are workers, how they find each other. It reaches hardware only by rendering
instances of the lower one.

This is the difference from Metal³, which couples bare-metal management and
cluster lifecycle in one operator. Here the Ironic layer is independently
usable: you can run `baremetal-host` on its own to manage machines with no
Kubernetes anywhere in the picture, and that is a supported use, not an
accident of layering.

### Component inventory

| Component | Version | Role |
|---|---|---|
| `kubernetes-cluster` chart | 0.13.22 | The Kubernetes layer. 10 templates. |
| `baremetal-host` chart | 0.6.2 | One machine's Ironic lifecycle. 9 templates. |
| `baremetal-lifecycle` chart | 0.3.1 | Standalone lifecycle operations. |
| `baremetal-discovery` chart | 0.1.1 | Node discovery/enrolment. |
| Krateo `core-provider` | 1.0.0 | Turns a chart into a CRD + controller (cdc). |
| Krateo `oasgen-provider` | 0.50.0 | Turns an OpenAPI spec into CRDs. |
| `rest-dynamic-controller` | 0.50.0 | Reconciles those CRDs against the HTTP API. |
| Kubernetes | v1.36.6 | Installed unmodified from `pkgs.k8s.io`. |
| Cilium | 1.20.4 | CNI, with kube-proxy replacement. |
| containerd | 2.4.2 | Runtime, from Docker's apt repo. |

Seven RestDefinitions exist on disk (`node`, `port`, `power`, `provision`,
`allocation`, `portgroup`, `deploy-template`); four are deployed in the
reference environment.

---

## 2. The Ironic layer

### Everything is a CR, and every transition is its own CR

`baremetal-host` renders a `BaremetalNode` (the Ironic node), one `Port` per
NIC, and then **one CR per state transition** — `transition-manage`,
`transition-provide`, `transition-deploy`, `transition-clean`,
`transition-inspect`, `transition-undeploy`, `transition-power`. Each renders a
`NodeProvision` or `NodePower` only when the node's current state makes that
transition legal:

```
enroll ──manage──▶ manageable ──provide──▶ available ──deploy──▶ active
                                                ▲                   │
                                                └─────undeploy──────┘
```

The gate is always the node's **observed** state, read from the `BaremetalNode`
CR's `status.provision_state`. When a transition is not legal the template
renders nothing at all, so the chart is a pure function of observed state and
re-rendering is always safe.

A design consequence worth stating: `NodeProvision` has `findby` and `create`
but **no `update` verb**, because Ironic's provision endpoint is a command, not
a resource. A transition fires because a CR with a *new name* appears. This is
why transitions are separate templates rather than one mutable CR — and why an
attempt to collapse them into a single CR (0.6.0) had to be reverted: with no
`update` verb, the single CR could never fire a second time.

### The teardown problem, and what was learned

Deleting a `BaremetalHost` fires `helm uninstall`, which does **not** re-render
the chart. So deletion cannot walk Ironic from `active` down to `available`
first — KOG fires `DELETE /v1/nodes/{id}` against an active node, Ironic
refuses, and the record wedges.

Versions 0.5.6–0.6.1 tried to close that with a `pre-delete` helm hook that
drained the machine before the delete proceeded. **It was removed in 0.6.2
because it could never work**, for three independent reasons — see §8.

Drain-before-delete now lives where it can work: the parent's
`workers.removed[]` sets `undeploy: true` on the `BaremetalHost`, which renders
`transition-undeploy` **through cdc**, waits for `available`, and only then
drops the node from the render.

---

## 3. The Kubernetes layer

### No IP addresses are declared as inputs

This was a hard requirement and it shapes the design. The control-plane
endpoint is a VIP that the bootstrap node **derives at runtime**: it probes its
own subnet with `arping -D` for a free address, claims it with a `kube-vip`
static pod, publishes it into Ironic's `node.extra`, and the joining nodes read
it back from there.

Nothing in `values.yaml` contains an IP. The cluster's own address is
discovered by the cluster.

### Bring-up

1. **Bootstrap CP** — `kubeadm init` with `controlPlaneEndpoint` set to the
   derived VIP, installs Cilium, publishes its join command, certificate key
   and etcd IP into `node.extra`.
2. **CP replicas** — read the join data from Ironic at runtime and
   `kubeadm join --control-plane`, giving stacked etcd across three nodes.
3. **Workers** — read the join command and `kubeadm join`.

Join data travels through Ironic's `node.extra` rather than through the
management cluster, because the blades can reach Ironic but not the management
apiserver.

### Two settings conformance depends on

Both were found by running the suite, and both are required:

- **`cni.kubeProxyReplacement: true`.** Without it nothing implements
  `hostPort`: Cilium provides it only under kube-proxy replacement and is not
  chained with the `portmap` plugin. A *running* kube-proxy does not cover it,
  and `[sig-network] HostPort` fails.
- **containerd 2.x.** Debian trixie ships 1.7.24 and offers nothing newer;
  `[sig-node] ImageVolume` needs runtime support from the 2.x line. The chart
  installs `containerd.io` from Docker's apt repo and then asserts
  `SystemdCgroup = true`.

### The conformance runner is in the chart

`conformance.install: true` bakes `hydrophone` onto the bootstrap node, because
the certified result was originally produced with a hand-installed binary that
a re-image would silently take away. The suite does **not** run on boot by
default — it takes about two hours — and the runcmd entry is last so a failed
download can never be mistaken for a failed cluster.

**It did not work until 2026-11-04, and the way it failed is the point.** The
installer fetched its checksum manifest from `<base>/checksums.txt`. That asset
does not exist: hydrophone publishes `hydrophone_<version>_checksums.txt`, with
the leading `v` stripped from the tag, and has done so for all nine releases.
So `curl --fail` returned 404, the script refused to install an unverified
binary — correctly — and exited 1. Being last in `runcmd`, it never gated
bring-up. Measured in an amd64 Debian 13 container, which is what the blades
run:

```
+ curl --fail -sSL -o .../sums .../v0.8.0/checksums.txt
curl: (22) The requested URL returned error: 404
FATAL: no checksums.txt for v0.8.0; refusing to install unverified binary
hydrophone after: ABSENT
/var/lib/conformance: No such file or directory
```

The remedy had acquired the disease it was written to cure: a runner baked in
so a re-image could not silently remove it, which silently installed nothing.
`--fail` and the refusal-to-install were both right; the URL was wrong, so good
error handling converted a typo into a silent no-op. **A correct guard on a
wrong target still fails closed, and failing closed quietly is the shape that
survives review.**

Three things changed. The checksum name is now derived (`${VER#v}`) and held in
a variable, so the URL and the error message cannot drift apart again — the old
message named `checksums.txt` and was perfectly accurate about a file that had
never existed. A failure now leaves `INSTALL-FAILED.txt` in the output
directory, because previously the directory was not created at all and "the
runner failed" was indistinguishable from "the runner was never enabled" at the
one place anyone looks. And `hydrophone --version` prints a multi-line build
block whose first line is the program name, so the `| head -1` that recorded
what got installed recorded `hydrophone` and no version; it now parses the
`version:` row and writes it into `HOW-TO-RUN.txt`.

**Why this was not caught by running it on blade01.** blade01 already has a
hand-installed hydrophone, so the script short-circuits on `command -v` and
reports success without ever reaching the download. The only environment that
can exercise the install path is one where the binary is absent — the arm that
looks redundant is the only one that measures anything.

Six arms, all in one container run: fresh install; re-run with the binary
already present; a bogus version, which must fail **and** leave the marker
(exit 22, `hydrophone: ABSENT`, marker written); and the checksum verification
against both a corrupted tarball (`FAILED`, exit 1) and the real one (`OK`,
exit 0) — because a verification step that cannot reject anything is decoration,
and the refusal-to-install is the whole reason the checksum is fetched.

---

## 4. How the pieces reach each other

### The network, and why join data travels through Ironic

The management cluster and the blades are not on one flat network. The blades
can reach Ironic; they **cannot** reach the management cluster's apiserver.
That single asymmetry explains several design choices that otherwise look
roundabout:

- Join commands, the certificate key, the etcd IP and the control-plane
  endpoint are published into **Ironic's `node.extra`** and read back from
  there by joining nodes. Ironic is the only rendezvous both sides can see.
- A **`wg-lab-route` DaemonSet** terminates a WireGuard tunnel to the lab. It
  parses nothing and rewrites nothing, deliberately. It replaced an earlier
  `wg-ironic-proxy` Deployment in the "zero proxies" work; that manifest was
  **deleted on 2026-11-04** because it also declared `Service/ironic`, so
  `make lab-tunnel-up` would have overwritten the working Service with a
  selector aimed at pods that no longer exist — breaking the only route to
  Ironic. The bridge script that used to be a sidecar in that pod now runs as
  its own `ironic-extra-bridge` Deployment.
- In the reference environment the in-cluster `ironic` Service has **no
  selector**; an EndpointSlice points it at the lab endpoint. The `ironic`
  Deployment that also exists there is a leftover from local testing and holds
  zero nodes. Check the EndpointSlice before reasoning about which Ironic is
  in play — the Deployment is a decoy.

### The extra-bridge sidecar

`ironic-extra-bridge` mirrors Ironic's `node.extra` onto the generated
`BaremetalNode` CRs so the charts can read published values with helm
`lookup`. Two things about it are load-bearing and non-obvious:

- It mirrors an **explicit allow-list** of keys. Mirroring a partial view was
  what caused rdc to replay a truncated map back to Ironic and delete the
  rest — see §7.
- It deliberately does **not** mirror `deployed_configdrive_hash`, because
  that key is the observed half of the auto-redeploy predicate. Mirroring it
  would arm a predicate that re-images live machines.

Clearing keys is done with explicit `null`s, never by omission, because
RFC 7386 merge-patch leaves an omitted key unchanged.

### Credentials

Ironic is reached through a Keystone-protected endpoint; a token refresher
keeps the credential current, and the generated CRs carry a
`configurationRef` naming a single `BaremetalNodeConfiguration` that holds the
auth reference rather than the secret itself. The cluster-admin kubeconfig is
never copied off the machine that owns it — conformance is run *on* the
bootstrap node for exactly that reason, and diagnostics that need `kubectl`
run there too.

## 5. What is deliberately not implemented

Stating these saves the next person from assuming they were overlooked.

- **No hand-written Go operator.** Every behaviour is a chart plus a generated
  controller. The cost is that bugs land in generated code paths that this
  repo does not own, which is why §9 is as long as it is.
- **No `update` verb on `NodeProvision`.** Ironic's provision endpoint is a
  command, not a resource. Transitions fire by CR creation.
- **No userData drift detection, and nothing says so.** `shouldAutoRedeploy`
  is the most heavily reasoned predicate in the chart — roughly 25 lines on
  race-safety, suppression windows and two revisions of history. It fires when
  the observed configdrive hash is non-empty and differs from the current one.
  The observed hash comes from the CR's `spec.extra.deployed_configdrive_hash`,
  mirrored by the bridge — and the bridge's allow-list **deliberately excludes
  that key** (`DELIBERATELY ABSENT` in `scripts/ironic-node-extra-bridge.py`),
  because mirroring it would arm the predicate. Measured: the precondition
  holds on **0 of 6** nodes, so the predicate cannot fire anywhere.

  The exclusion is intentional. The silence is not. Change the image or the
  cloud-init and **nothing redeploys and nothing reports that nothing
  redeployed** — the blade publishes its hash to Ironic, the bridge drops it,
  and no part of the chart observes the resulting gap.

  This was found by deliberately looking for a shape the oasgen-provider
  maintainers named from a defect of their own: *the instrumentation ends up
  on the path that cannot break*. The mechanism you reason about hardest is
  the one you instrument, and it is usually also the one you then make unable
  to fail; the repair path gets written second, quickly, because the hard
  thinking is done. Worth re-running that search against anything here that
  looks carefully argued.

- **No stuck-deploy auto-recovery.** A predicate existed and was removed: it
  anchored on the `BaremetalNode` CR's `creationTimestamp` — the age of the
  *record*, not of the current attempt — so fifteen minutes after enrolment it
  was permanently true, and every healthy deploy transiting `wait call-back`
  fired a fresh undeploy. One blade lost that race nineteen times. A correct
  predicate needs Ironic's `provision_updated_at`, which the CRD does not yet
  expose. **No predicate is better than one that fires on every healthy
  deploy.**
- **No pre-delete hook.** See §8.
- **No operator-settable Ironic microversion.** `ironicApiVersion` exists in
  two charts' values, in four manifests and on the live cluster CR, and is
  read by **nothing** — verified by checking every top-level values key
  against the whole template tree; it and `ironicApiUrl` (both removed in 0.14.0) were the only two
  with zero mentions, while the control (`ironicAuth`) resolves in
  `_helpers.tpl` (20 mentions; a line number stood here and had rotted -- see the
  coordinate note in §9.25). The microversion is declared in the OAS documents
  instead, `required` with a default the apiserver stamps onto every generated
  CR.

  The inert key is worth more attention than a dead value usually deserves,
  because **it is dangerous precisely because it is inert**. It reads exactly
  like the knob that controls the microversion, and it is set to `1.81` —
  below the 1.83 floor for the findby's `include_children=true`. Anyone who
  closes the apparent disconnect by wiring it through reintroduces the 406
  described in §9. Both keys are annotated in place and are to be deleted at
  the next parent chart bump; they are not deleted yet because removing them
  from `values.schema.json` regenerates the CRD and would prune the field from
  a live conformant cluster's CR.

## 6. Operating it

| Task | How |
|---|---|
| Declare a cluster | One manifest, six nodes, no IPs. See `manifests/kubernetescluster-lab-ha.yaml`. |
| Add a worker | Add to `workers.nodes[]`. |
| Remove a worker | Move to `workers.removed[]`; drains, undeploys, then drops. |
| Recover a failed CP | `controlPlane.recovery.failedNodes[]` — ungated, since a drain gate can never open for a machine that never joined. |
| Pause the control plane | `docker stop` the kind node, then `make chart-host` on resume. See [`../local/README.md`](../local/README.md). |
| Restore etcd | [`RUNBOOK-ETCD-RESTORE.md`](RUNBOOK-ETCD-RESTORE.md) |
| Recover orphans | [`ORPHAN-RECOVERY.md`](ORPHAN-RECOVERY.md) |

**Pausing is safe; an empty Ironic is not.** Both destructive transitions are
gated off while machines sit at `active`: `transition-deploy` requires
`provisionState == "available"`, and that helper reads the *CR's* status via
helm `lookup` rather than Ironic, so it holds its last value while nothing
reconciles. `transition-undeploy` requires `undeploy: true` or
`shouldAutoRedeploy`, and the latter needs a non-empty
`deployed_configdrive_hash`, which the bridge deliberately does not mirror. The
dangerous case is an Ironic that returns **empty**: the CRs re-enrol the nodes
(Ironic honours a client-supplied uuid), the chart walks them to `available`,
and deploy fires and re-images a live machine.

---

## 7. Things that report success while failing

These cost real time and are the most transferable part of the work.

**Render-time versus runtime.** Any value derived from a provisioned machine is
empty when Helm renders. `{{ if }}` and `{{ with }}` then silently omit the
block — so a template that looks correct produces a cluster missing a critical
field. `controlPlaneEndpoint` was omitted this way at `kubeadm init`, and the
cluster could never have been HA. The trap within the trap: `curl -k` returned
200 against the apiserver, which looked like proof it worked. It was not — the
certificate SANs did not contain the VIP. The fix is placeholders substituted
at runtime, plus assertions that fail loudly.

**A credential audit, and the two boundaries that make its result readable.**
`--debug` is on for *any* oasgen chart install — the deployment hardcodes
`args: ["--debug"]`, and the chart's own `OASGEN_PROVIDER_DEBUG: "false"` is
inert config beside a working `MAX_RECONCILE_RATE` (oasgen **#454**). Since this
project's `values.yaml` records that "oasgen < 0.26.1 printed credential headers
under this flag", that was worth measuring rather than assuming.

Searched every pod in both namespaces, completed Jobs included,
`--all-containers`, for the **live Keystone token** and the **non-rotating admin
password** — the second being the one that matters, because a leak of it does
not self-heal. **62 pods, zero hits**, with both greps calibrated against known
positives so the zero is a result rather than a pattern that never matched. Also
zero instances of `x-auth-token`/`authorization` followed by a 20+ character
value; header *names* appear, and a name is not a secret.

**What the clean result does NOT cover**, because both boundaries are
configuration rather than code:

1. **rdc runs at INFO here, not DEBUG.** It is passed no debug flag and logs
   300/300 INFO with zero DEBUG lines — the opposite of oasgen in the same
   monorepo, which the upstream maintainer confirmed is a genuine asymmetry
   between the two components. So the audit says nothing about what rdc would
   emit at DEBUG.
2. **`debug.connectorVerbose` is off**, and that — not oasgen's `--debug` — is
   the flag that dumps the full HTTP exchange with Ironic. Verified absent on
   all six `BaremetalNode` CRs. It is the actual disclosure path in this system.

And the scope is the **retained** log window (last 3000 lines per pod), so this
is "not present on a live fleet", never "never".

The transferable half, which cost an upstream maintainer a wrong safety
assumption: **the audience of a log level is a deployment property, not a code
property.** "We log it at Debug so it is not in production logs" is false for
one component and true for the other, in one repository, with nothing in either
codebase telling a reader which side a given statement is on.

**And the same error in a different costume, twice in one evening:** I read
`ALREADY RUNNING` from a `pgrep` in a pod log and briefly believed a two-hour
conformance suite was running — it was a completed Job from 36 hours earlier.
Earlier the same night I read the extra-bridge's DNS errors as current when they
were a window that had closed nine hours before. **A log line, a process listing
and an issue body are all snapshots; the timestamp is part of the datum.** Find
out when it was written before deciding what it says about now.

**And the inverse: a healthy fleet that reports failure forever.** Every
`BaremetalHost` sits at `Ready=False`, reason `Creating`, message *"1 of 4
managed children are not ready: nodepowers/..."* — permanently, on a cluster
where all six machines are `active` and powered on. That is correct. A
`NodePower` CR exists to fire one `PUT .../states/power`; Ironic answers `202`,
which sets `Ready=False/Pending`, and that Pending condition is precisely the
guard that stops the PUT re-firing on the next Observe. A transition CR that
reached `Ready=True` would be one that had lost its only protection against
repeating a power operation. So **`Synced`, not `Ready`, is the health column
for anything owning a transition CR** — and `kubectl get baremetalhosts` shows
`Ready`. Checked here on 2026-11-04 rather than assumed: `Synced=True
ReconcileSuccess` on all six, `provision_state=active` and `power_state=power
on` on all six `BaremetalNode`s.

**A verb granted but never used, beside a verb used but never granted.** The
CP publisher Role carried `create, get` on **all** secrets in the lifecycle
namespace. The script never issues a `get` — it POSTs and, on `409`, PATCHes —
and `patch` was not granted. So the over-broad grant was dead, and the path
that needed a grant 403'd. It had never run: a first boot POSTs `201` and
exits, so only a **re-provision** reaches the `409` branch. Found by Trivy
KSV-0113 and then confirmed, not argued, with `kubectl auth can-i` against the
live ServiceAccount: `patch secrets` → **no**, `get secrets` → **yes**,
including `<cluster>-kubeadm-pki`. Now three rules — `create` unrestricted
(authorization cannot see an object's name on a create), `get`/`patch`
restricted by `resourceNames` to the one Secret the chart owns — verified by
applying the rendered Role to a scratch namespace and asserting both
directions, including that the worker CRs and the PKI Secret come back `no`.

The transferable part is where the lie lived: a comment at the **top** of the
file said the Role "grants ONLY the patch verb on a single BaremetalNode CR".
That was true when written. A second rule was appended at the **bottom** months
later, and nothing connects the two — **a file-level comment describing
rules that are edited far away from it will drift, and review reads the comment
as the specification.**

**Whole-map replay.** `rest-dynamic-controller` sends a `spec` field holding a
map **entire** on every update. Where the CR models only part of what the
vendor holds, the rest is deleted, with no warning and no condition. A sidecar
mirroring 2 of 4 keys in `node.extra` caused Ironic to lose the other two
within a measured **82 seconds**, taking the control-plane VIP with them.

**RFC 7386 merge-patch does the opposite.** An omitted key is left *unchanged*;
only an explicit `null` deletes. A "clear" written by omitting keys deleted
nothing for its entire existence while logging `cleared ...` every ten seconds.

**Ironic's collection is abridged twice.** `GET /v1/nodes` omits child nodes
*and* all but seven fields. `parent_node=None` from a collection means
**absent**, not null. `include_children=true` is now on every `findby`.

**cloud-init discards unparseable user-data silently** while `network_data`, a
separate document, still runs — so the machine boots and looks alive with none
of its configuration applied.

**`curl` without `--fail` turns an HTTP error into a success.** `curl -sS`
exits **0** on a 4xx or 5xx — `-s` silences the progress meter, not the
outcome. Send the output to `/dev/null` as well and a rejected request is
indistinguishable from an accepted one. This repo's `pre-delete` hook POSTed a
CR that was missing a required field, got a 422 every time, and logged
`creating NodeProvision` on a twenty-minute loop while **zero** such CRs
existed anywhere in the cluster.

Generalised, because it will recur for anyone doing the same thing: **a hook,
sidecar or cloud-init script that POSTs a generated CR directly must use
`curl --fail` and must supply `configurationRef`**, which every generated kind
requires and which nothing in the request reminds you of. The failure is not
that the write is rejected — that is recoverable. It is that the script then
reports having done it. See §8 for the full post-mortem.

**An instrument reporting zero is a claim about the instrument.** Every
negative in this repo is now paired with a known positive. This caught, among
others: a `grep -c` matching a comment rather than the flag; `pgrep -f`
matching its own command line; and a search for a string that did not exist
anywhere, whose "hits" came from a different branch of the same alternation.

---

## 8. Why the pre-delete hook was removed

Worth its own section, because the conclusion generalises beyond this repo.

1. **No RBAC.** core-provider derives a composition's permissions from a helm
   dry-run **install**, and helm keeps hooks in `release.Hooks`, not in
   `Manifest` — so no hook of any phase gets a grant. The clean demonstration:
   one template rendered a ServiceAccount, a Role, a RoleBinding and a Job;
   only the Job carried `helm.sh/hook`; the generated Role granted the first
   three and nothing for `batch/jobs`. helm's `before-hook-creation` then could
   not delete the hook either, turning every uninstall into a permanent
   failure.
2. **An unobservable failure.** The hook POSTed with `curl -sS` and no
   `--fail`, output to `/dev/null`, so an HTTP 422 was indistinguishable from
   success. It logged "creating NodeProvision" on a twenty-minute loop while
   zero such CRs existed.
3. ~~**The one that kills the idea.**~~ **RETRACTED — this was wrong.** I
   claimed rdc's `krateo.io/oas-version` informer selector made hook-created
   CRs permanently invisible, because cdc injected that label and no chart
   could set it. The selector is real (shipped in **0.28.0**, not 0.50.0), but
   **cdc does not inject the label** — a `MutatingAdmissionPolicy` that
   oasgen-provider creates per API group does, on CREATE and UPDATE, for
   `resources: '*'` with empty namespace and object selectors and **no client
   filtering**. Measured with both arms:

   ```
   kubectl, no labels in the manifest, --dry-run=server : krateo.io/oas-version=v1-0-0
   same object,                        --dry-run=client : none        <- CONTROL
   ```

   So a hook-created CR **is** labelled and **would** be reconciled. I never
   observed otherwise — the hook's CR was never created at all (defect 1), so
   the question never arose. I saw the label sitting beside the
   `krateo.io/composition-*` labels that cdc really does set, and read a
   correlation as a mechanism.

   I initially kept a caveat here that this is version-dependent, since
   `MutatingAdmissionPolicy` is GA at Kubernetes 1.36 and that is exactly the
   generated CRD chart's floor. **That is not a coincidence and not a
   hazard**: per the oasgen-provider maintainers, GA of that policy is
   *why* the floor is `>=1.36.0-0` — CRD schema ratcheting, the other
   candidate, has been GA since 1.33 and cannot be what sets it. The floor is
   enforced at render time, so below 1.36 the chart is refused rather than
   silently installed. There is therefore no supported cluster where the
   policy is inert while selector-scoped watching is active, and the
   unlabelled-CR case is unreachable wherever the chart can be installed.

   There is no migration window either. An unlabelled CR predating the policy
   is **backfilled** on the next RestDefinition reconcile, by a pass that
   selects on label *absence* (`!krateo.io/oas-version`) and is therefore
   self-limiting — once it has run the list comes back empty, so it runs every
   reconcile rather than being a migration step someone could skip. Three
   independent mechanisms, then: admission stamping with no client filtering
   (measured above), a chart floor that refuses to install below 1.36, and the
   backfill.

   The version-dependent behaviour did exist, for exactly one release: at
   0.27.0 the label was written by the policy *or*, below 1.36 where that API
   does not exist, by the controller. 0.28.0 raised the floor and made the
   policy required, closing it by removing the second code path rather than
   maintaining both.

---

## 9. Open upstream issues

| Issue | Status |
|---|---|
| core-provider: hook RBAC omitted from generated permissions | Filed as **#311**, fix identified — `rel.Hooks` is already populated before the dry-run returns, and hook collection is phase-agnostic. |
| oasgen: `requestFieldMapping` deletes the spec property it reads from | Confirmed by maintainers. `node_id` is absent from `NodeProvision`/`NodePower` specs; `BaremetalNode` escapes only because its mapping is `uuid <- spec.name`, two different names. |
| oasgen: silent removal of a suppressed property | **#409**, fixed on `main`, unreleased. |
| rdc: a CR ignored for a selector mismatch reports nothing | Open. May be structural — a selector-scoped informer never sees the object, so there is nothing to attach a condition to. |
| core-provider **#304** ("cdc never prunes") | **Withdrawn — it was wrong.** Removal from spec does fire `deleted:1`. The earlier `deleted:0` readings were reconciles in which nothing had been removed. |

### The transitions are refused on 0.50.0 — and that is the guard working

This is the most important open item and it is operational, not academic.

A path parameter has exactly four writers, precedence highest first:

```
fieldMapping > requestFieldMapping > Configuration CR > spec > status
```

**What decides whether a path parameter keeps a spec property** — corrected
after a fourth measurement, because the obvious rule fit the data and
discriminated nothing:

| kind | mapped param | same name? | in a body schema? | property in CRD |
|---|---|---|---|---|
| `baremetalnodes` | `uuid` | no (`spec.name`) | **yes** (`NodeCreate`) | **present** |
| `ports` | `uuid` | no (`status.uuid`) | no | **absent** |
| `nodepowers` | `node_id` | yes | no | **absent** |
| `nodeprovisions` | `node_id` | yes | no | **absent** |

**`ports`' exemption is an accident of a mapping on a different verb.** Asked
to verify the four transcriptions, 2026-11-05, and it found an asymmetry in this
very table:

```
ports            GET /v1/ports/{uuid}             (no mapping)
portgroups       GET /v1/portgroups/{uuid}        uuid <- spec.name
allocations      GET /v1/allocations/{uuid}       uuid <- spec.name
deploytemplates  GET /v1/deploy_templates/{uuid}  uuid <- spec.name
```

`ports` is the only one whose **by-uuid GET has no mapping**, so that verb's
required `uuid` is satisfied **only by status** — `additionalStatusFields`
carries it. That is exactly the oasgen #455 shape. It escapes #410's guard today
only because `mappingSuppliedParams` is computed across **all** verbs, and the
DELETE verb's `uuid <- status.uuid` marks `uuid` as supplied globally.

**Remove the DELETE verb or its mapping and `Port` becomes uncreatable** —
`uuid` stops being mapping-supplied, enters `requiredParameters`, the guard
refuses the exclusion, and all 12 live `Port` CRs with an empty `spec.uuid` are
rejected. oasgen #456 is what makes this safe by design rather than by side
effect.

**And the check caught an error of mine.** The arm I contributed upstream
transcribed `additionalStatusFields` as empty for portgroups, allocations and
deploytemplates. They are not: `[uuid, node_uuid, address]`,
`[uuid, state, node_uuid]` and `[uuid]`. #456's new exemption is *precisely*
about status-carried parameters, so omitting them under-specified the exact
thing under test — three of four fixtures would have exercised only the mapping
exemption and not the status one. The maintainer declined to take the file into
their repo partly because they could not verify these transcriptions; they were
right, and the thing they could not check was wrong.

`ports` is the row that separates the two candidate explanations: its mapping
is **not** self-referential and the property is absent anyway. So the
discriminator is not "the mapping names its own parameter" — it is **whether
the property is independently declared in a request body schema.** A
`requestFieldMapping` suppresses; a body declaration rescues. That also
reconciles with oasgen's `TestPathItemParameters_BecomeSpecFields`, where a
path-only parameter with *no* mapping becomes a spec field: three cells of one
table rather than two competing rules.

**But "absent" and "defective" are different questions, and they come apart on
that same row.** The table above answers *what determines absence*. Whether an
absence is a **bug** turns on something else — whether the author was supposed
to supply the value:

| row | absent | is the absence a defect? |
|---|---|---|
| `ports`: `uuid <- status.uuid` | yes | **No — correct.** The vendor assigns the uuid; an author cannot supply it, and requiring it would make the kind uncreatable. |
| `nodepowers` / `nodeprovisions`: `node_id <- spec.node_id` | yes | **Yes.** The mapping reads a property the author *is* meant to supply, and the suppression deletes its own source. |

So self-reference is the right key for the upstream **exemption** even though
it is not the discriminator of the observed outcome, and `ports` must stay
suppressed. Do not "fix" it by analogy with the other two.

This document previously asserted the same-name rule, citing `BaremetalNode`
escaping "because its mapping is `uuid <- spec.name`, two different names".
The different names are incidental; it escapes because `NodeCreate` declares
`uuid` in its body.

Ours is a `requestFieldMapping` reading `spec.node_id`, and **all four sources
are empty**: the CRD has no `node_id` property (upstream generation bug,
**#419**); status is never populated for it, because `populateStatusFields`
reads only a response body while our findby items carry no `node_id` and the
PUT returns 202 with no body — the generator already warns `status field
'node_id' not found in response`; and `NodeProvisionConfiguration` has no
`path` property at all, because the RestDefinition declares no
`configurationFields`. The mapping then finds nothing and **silently skips**
(the `if err != nil || !found { continue }` skip in
`rest-dynamic-controller/internal/tools/client/builder/builder.go`; measured at 278 and 418
at oasgen 1.8.2, at 243 and 364 at 0.80.0 -- see the citation audit, addendum 3). **That file
is escape-inflated at both refs**, so re-check it by grepping the file, never a shell
variable.

**The history, stated carefully, because the obvious reading is backwards.**

| | |
|---|---|
| rdc **0.47.0** | No guard. The **unsubstituted template went on the wire**: `PUT /v1/nodes/%7Bnode_id%7D/states/provision`. A real API answers that plausibly, which is worse than a failure — it is exactly what upstream **#363** was filed for. |
| rdc **0.48.0** | Added detection and the guard. The request is now **refused**: `unresolved path parameter(s) [node_id]`. |
| rdc **0.50.0** | **#388** fixed the population half for path-item-declared parameters. |

The cluster was provisioned on 2026-11-03 under 0.47.0;
`KRATEO_RDC_VERSION` moved to 0.50.0 on 2026-11-04. **So the upgrade did not
break a working system — it made a pre-existing silent failure visible.**
Expect a refusal on the next deploy, undeploy, power-cycle or clean, and read
it as the guard doing its job.

**#388 does not apply here.** `oas/ironic-provision.yaml` and
`oas/ironic-power.yaml` declare `node_id` at **operation** level, not path-item
level, so it always reached `ReqParams`. (The two kinds that *do* use path-item
parameters, `node` and `port`, are also the two whose identifiers survive in
the spec — but that is coincidence: `uuid` and `node_uuid` survive because they
are request-**body** fields.) **#419 is the sole remaining blocker**: fix it and
these transitions work on 0.50.0 with no chart change.

**0.51.1 unparks this, and the body is not a second problem.** The obvious
worry — that restoring `node_id` to the spec would serialise it into a PUT
body Ironic does not expect — does not apply. `processFields` gates every body
write on the document's declared body schema (`ReqParams.Body.Contains`), and
the provision body declares only `target`, `configdrive` and `clean_steps`.
Serialisation follows the body schema, not the spec, so Ironic keeps seeing
`{target: ...}`. A sibling KOG provider *is* parked on exactly that problem,
because its OAS declares the path parameter in the body schema deliberately —
the two cases come apart on that one line.

### How to adopt an oasgen generation fix without de-enrolling the fleet

**An oasgen upgrade does not regenerate existing CRDs.** Observe compares four
stored hashes — `status.digest`, `status.resourceHash`, `status.oasHash`,
`status.authSecretDigest` — and **none covers the generator's own version**. So
a new binary changes nothing Observe looks at, Observe reports up-to-date, and
generation never runs again. A CRD built by 0.50.0 keeps its 0.50.0 schema
indefinitely under 0.51.0. Filed upstream as oasgen **#453**.

That matters here because delete-and-recreate — the obvious way to force a
re-render — **fires the external DELETE on every live CR of the kind**. With
six `BaremetalNode`s and twelve `Port`s on the fleet, that means de-enrolling
machines from Ironic. It is not available in production.

> **An earlier version of this section said the nudge was UNSAFE on `ports`,
> `portgroups`, `allocations` and `deploytemplates`. That was wrong and is
> retracted.** The reasoning was that each sets `excludedSpecFields: [uuid]`
> while its OAS declares `uuid` as a path-level `required: true` parameter, and
> that oasgen 0.51.0 (#410/#414) refuses such an exclusion.
>
> **Measured instead of reasoned:** the `ports` CRD generated *by 0.51.0* on an
> isolated cluster (uid `3fc83f7d…`, created `22:25:30Z`, after the upgrade)
> has `uuid` absent from both `properties` and `required`. The exclusion was
> applied.
>
> The predicate I tested was `excluded ∩ required-parameters`. The guard's
> actual condition is `excluded ∩ (required-parameters NOT supplied by a
> mapping)` — and all four supply `uuid` through a request-direction
> `requestFieldMapping` (`uuid <- status.uuid` for ports, `uuid <- spec.name`
> for the other three), which oasgen deliberately exempts. **I had the
> exemption in front of me and modelled the predicate without it.**
>
> Three successive static answers, each more careful than the last, were all
> wrong; the first thing actually run settled it. A correct answer to one half
> of a conjunction reads as confirmation of the whole.
>
> oasgen **#455** remains a real breaking change for a definition whose
> excluded required parameter is *not* mapped. This fleet is simply not one.

**The safe path is to edit the referenced OAS document**, because `oasHash`
*is* hashed:

```
1. append a comment to the OAS document (that alone moves oasHash)
2. re-apply the ConfigMap
3. WAIT for the CRD's resourceVersion to move
```

Measured on an isolated cluster, `nodepowers`, both directions:

| step | oasHash | CRD rv | result |
|---|---|---|---|
| inert comment | `4e5c1ba2` → `e11a30b8` | unchanged | reconcile ran; re-render identical, so correctly nothing written |
| semantic edit (new body field) | `e11a30b8` → `fdf88f53` | `22874` → `23895` | the field **appears** in the generated spec |
| ConfigMap restored | — | `23895` → `24204` | the field **disappears** again |

No DELETE dispatched, no RestDefinition recreated, no CR touched.

**Step 3 is not optional, and it is where this nearly went wrong.** A first run
polled 96 seconds, saw neither the CRD nor `oasHash` move, and was one message
away from reporting that `oasHash` detection is inert — with a passing control
(the live ConfigMap did contain the new field), so the reading looked solid.

The cause is a **3-minute default poll interval**
(the `pollInterval` flag in `oasgen-provider/main.go`, `env.Duration(..., time.Minute*3)`),
which matched the observed
gaps: `22:22, 22:25, 22:26, 22:27, 22:28, 22:31, 22:34`. The 96-second window
fell inside one gap. **Before trusting that a trigger did not fire, find out how
often the thing could have fired at all** — a correct control proves your edit
landed; it cannot prove your observation window was longer than the mechanism's
period.

**And the wait is settable, which removes the caveat rather than warning about
it:**

```
helm upgrade krateo-oasgen-provider ... --set env.OASGEN_PROVIDER_POLL_INTERVAL=20s
```

Verified on the isolated cluster rather than taken on trust — measured gaps
after the override: `20, 22, 20, 21, 20, 21` seconds, median **21s**, against a
120–180s baseline.

**Why that channel works here and not everywhere:** the oasgen-provider
container takes `envFrom` a ConfigMap built from `.Values.env`, and the
deployment hardcodes only `args: ["--debug"]` — **no `--poll`** — so the env
var governs. Where the chart *does* pass the flag, the flag wins and the env
var is dead config. `OASGEN_PROVIDER_DEBUG` is exactly that: both this cluster
and production carry `OASGEN_PROVIDER_DEBUG: "false"` while `--debug` is
passed, and the process emits 190 DEBUG lines to 10 INFO. A value that reads as
load-bearing and governs nothing.

**On production the interval is unset**, i.e. the 3-minute default, on oasgen
0.50.0. Deliberately left alone: a one-off nudge is not worth permanently
tripling the fleet's reconcile rate.

### Baseline measured 2026-11-04 on 0.50.0 AND 0.51.0 — the defect is live on a tag

Taken on an **isolated** kind cluster (own kubeconfig, fake-driver Ironic,
nothing near the fleet) with the real `restdefinition-provision`, `-power` and
`-port` manifests, so the eventual 0.51.1 run is a **difference** rather than a
prediction read on its own.

| kind | 0.50.0 | 0.51.0 | the key |
|---|---|---|---|
| `nodeprovisions` | `node_id` **absent** | `node_id` **absent** | — |
| `nodepowers` | `node_id` **absent** | `node_id` **absent** | — |
| `ports` | `uuid` **absent** | `uuid` **absent** | control arm |

Property sets are **identical** across the two versions, not merely
similar — `['X-OpenStack-Ironic-API-Version','clean_steps','configdrive','configurationRef','target']`
for provision, `[...,'target','timeout']` for power, and for ports
`['address','configurationRef','extra','local_link_connection','node_uuid','physical_network','portgroup_uuid','pxe_enabled']`.
Note `ports` keeps `node_uuid` (a body field) while losing `uuid` (the mapped
path parameter), which is the suppression and its boundary in one object.

**0.51.0 does not carry #419's fix**, confirmed independently by the
maintainer: #421 is the fix and it is an **unmerged draft**, so it is in no
tag. The two adjacent 0.51.0 log lines are #410 (`excludedSpecFields`, a
different suppression path) and #409 (a *warning* about an omitted parameter).
0.51.0 unblocks *cutting* 0.51.1; it does not unblock this probe.

**The change control matters more than the result here.** A first attempt read
the CRDs after upgrading and found them unchanged — but the resourceVersions
had not moved (`22053/22069/22086` before and after), because re-applying an
unchanged RestDefinition is a no-op and nothing regenerated. That "no change"
would have been a stale schema, not a measurement. Deleting and recreating the
three RestDefinitions forced regeneration by the 0.51.0 binary
(`22863/22874/22887`), and only then is "identical" a fact. Checked first that
all three kinds had **zero** live CRs, because deleting a RestDefinition fires
the external DELETE on any that exist.

**So prediction 3 now has the prior state it needs.** "`ports`' `uuid` stays
absent after the fix" was a weak claim while nobody had established it was
absent before; it is established on both tagged versions now.

**What the 0.51.1 run should show — written down before running it**, so the
result is read against a prediction rather than rationalised after:

1. `spec.node_id` returns to the `nodeprovisions` and `nodepowers` CRDs, and
   returns **required**, not optional. The parameter is `in: path,
   required: true` in both OAS documents, and under the fix a non-suppressed
   parameter carries its `Required` through to the property. **An optional
   property would be a difference between this repo's documents and the
   upstream model, and is worth chasing before reading anything into runtime
   behaviour.**
2. A throwaway CR naming a node that does not exist produces **Ironic's own
   404**, not the guard. The guard message would mean the fix is wrong rather
   than late; a 400 about an unexpected body field would mean serialisation
   does not follow the body schema after all.
3. **`ports`' `uuid` stays ABSENT.** This is the control arm on the upstream
   fix, and it is the one most likely to be skipped. `ports` maps
   `uuid <- status.uuid`: the vendor assigns the uuid, an author cannot
   supply it, and requiring it would make the kind uncreatable — so its
   absence is *correct*, not a defect, and #419 must leave it alone. If
   `uuid` appears in the `ports` CRD after the fix, **the fix over-reached**,
   and that is a worse outcome than it not landing. Same shape as the
   over-eagerness arms in `scripts/check-example-manifests.py --self-test`:
   the risk is not only that a rule stops firing, it is that it starts firing
   on what it should leave alone.
4. Nothing breaks at admission. Checked ahead of the tag: **all 13 templates
   across the three charts that render a `NodeProvision` or `NodePower`
   already set `node_id`**, so a property that becomes required finds a value
   waiting. This is the concrete reason the instruction below matters — had
   those fields been tidied away as dead weight, every transition in all
   three charts would have started failing admission on the day the fix
   shipped.

**When the run happens, tell the nova KOG session.** They are running the
mirror of this against Nova's quota kind — same upstream fix, a different
vendor, a different verb set (`create`/`get`/`delete`, no `findby`), and
their own four arms including the same over-reach control on their four
`status.*`-sourced mappings. They stopped watching for the tag, so the ping
has to come from here. Report this run as **one vendor, one verb set** and
name which prediction falls, including when none does — that is where the
temptation to generalise is strongest.

**Two things not to do.** Do not remove `spec.node_id` from the
`transition-*.yaml` templates — it is the field the mapping reads, so they are
forward-compatible, and removing it is the one edit that would stop the
upstream fix from reaching this repo. And do not pin rdc back to 0.47.0: that
only restores the silently malformed URL.

**What remains genuinely unknown.** Something walked six blades to `active` on
2026-11-03, and given the URL that was actually on the wire it was **not** a
successful PUT through these kinds. How those machines were provisioned is an
open question in this repo, and §10's description of the procedure should be
read with that in mind rather than taken as established.

## 10. Reproducing the conformance result

See [`conformance/v1.36/README.md`](../conformance/v1.36/README.md) for the
full procedure. In short: apply the four RestDefinitions and the two
CompositionDefinitions, apply one `KubernetesCluster` manifest naming six
machines and no IP addresses, wait for six `Ready` nodes (about 25 minutes,
most of it `apt` and image pulls), then run `hydrophone` **on the bootstrap
node** so the cluster-admin kubeconfig never leaves the machine that owns it.

**The CNCF submission is parked**, by the owner's decision on 2026-11-04. Not
blocked, not waiting on anyone — parked. What is parked is the *submission*,
not the result: the run stands on its own, the artefacts and checksums are in
this repo, the procedure above reproduces it, and the runner is now in the
chart so a re-image cannot lose it.

Resuming needs two non-engineering things: a decision about which legal entity
certifies, and one email to CNCF asking what that costs.
[`conformance/v1.36/PRODUCT.yaml`](../conformance/v1.36/PRODUCT.yaml) records
both, along with every field that *is* settled and verified.

The one thing that ages: CNCF's certifiable window is the current Kubernetes
release plus the two before it, so v1.36 stays submittable while 1.37 and 1.38
are current. After that the suite must be re-run against a newer release —
which is a chart flag now rather than a hand-install, so resuming late costs a
bring-up and two hours rather than a rediscovery.

### §9.7 — a document-level screen for #419, and the #457 audit that produced it

oasgen #457 asks a question we had not asked: `mappingSuppliedParams` is built
once over **every** verb into one flat map keyed by parameter name, with no verb
context, so a mapping declared on one verb removes the spec property for **all**
verbs. A verb with neither a mapping of its own nor a status source then has
nowhere left to read the value from, and nothing warns.

Audited all seven RestDefinitions, per verb, per required parameter:

```
UNRESOLVABLE combinations: NONE
```

with two rows worth naming:

| resource | verb | resolvable by |
|---|---|---|
| `ports` | `GET /v1/ports/{uuid}` | `status` **only** |
| `NodePower`, `NodeProvision` | `PUT` | `mapped-here` **only** |

`ports` is fine via status, exactly as #457 predicted. The second row is the
interesting one, because it made the audit's own weakness visible: **"mapped-here"
is necessary, not sufficient.** A mapping is only usable if its *source* exists —
and #419 is precisely a mapping whose source is the property the mapping itself
suppressed. The first audit would have cleared it.

Refining it to check each mapping's `inCustomResource` actually resolves:

```
restdefinition-port.yaml       DELETE  uuid     <- status.uuid    OK
restdefinition-power.yaml      PUT     node_id  <- spec.node_id   BROKEN (mapping-suppressed)
restdefinition-provision.yaml  PUT     node_id  <- spec.node_id   BROKEN (mapping-suppressed)
```

That is **#419, found from the documents alone** — no cluster, no API call. It is
shipped as `scripts/check-mapping-sources.py` / `make check-mapping-sources`.

Its calibration is the part worth keeping. #421 is an unmerged draft, so the two
broken mappings **cannot** legitimately be clean, which means a zero is not good
news — it is a broken instrument. The screen therefore carries the two known rows
explicitly and **exits non-zero when it finds none**. Verified three ways: it
finds the two known rows (exit 0), refuses a run where the defect was removed
from a copy (exit 2), and flags a planted third mapping with a non-existent
status source (exit 1).

This is [[calibrate-before-trusting-a-zero]] applied to a static check rather
than to a measurement, and it is the first screen here that answers a wire-level
defect without touching the wire.

### §9.8 — promoting 0.13.25, and what the pre-flight found

0.13.25 is live: CompositionDefinition moved 0.13.23 → 0.13.25, cdc upgraded the
release to revision 81, all six blades stayed `active` / `power on`, and no
`NodeProvision` CR exists — so nothing reimaged. baremetal-host 0.6.2 needed no
move; it had been live on all six since 2026-11-04 13:07, so this was a
single-chart promotion and the parent/child lockstep hazard never applied.

**The pre-flight found a defect review had not.** See §9.7's commit: the parent's
`lifecycleApiVersion` fallback named `v0-5-6`, a version no longer served, and
the field is optional with no schema default — so a fresh cluster CR would have
wedged. Folded into 0.13.25 before promoting.

**Two readings I had to discard before trusting anything.** `helm upgrade
--dry-run` does not run `lookup`, so it rendered 147 lines, no BaremetalHosts,
and a diff against it "showed" the six hosts being deleted. Only
`--dry-run=server` renders the real thing (4088 lines). Separately a jsonpath on
`status.provisionState` returned empty for all six blades; the field is
`status.provision_state`, and reading the empty as data would have inverted the
next conclusion.

**The destructive path, and why it did not fire.** baremetal-host's drift
detection compares the rendered configdrive hash — which is literally the parent
chart version — against `node.extra.deployed_configdrive_hash`, and on a
mismatch at `active` it auto-fires transition-undeploy: Ironic wipes the blade
and redeploys. The hash moved 0.13.23 → 0.13.25 on all six, and the userData
genuinely changed. So on the face of it, promoting reimages the whole HA cluster
on one apply.

It does not, because `deployed_configdrive_hash` is **absent** from every node's
`spec.extra`, and v0.4.3 fires only when observed is non-empty. Verified by
dry-running the child itself against the live cluster at both hashes and with the
real new configdrive: identical inventories all three times (BaremetalNode,
NodePower, 2 Ports), no `NodeProvision` rendered, and the BaremetalNode body
unchanged but for the hash annotation. The new configdrive reaches Ironic only
through a deploy transition, which an already-active node does not render.

**Correction to the first version of this section: that safety is NOT accidental,
it is an interlock.** I wrote that the publish step had failed and the fleet got
lucky. It had not. `deployed_configdrive_hash` is absent from the CR because
`scripts/ironic-node-extra-bridge.py` mirrors an explicit allow-list and that key
is **deliberately excluded**, with the reason stated where it is excluded:

> DELIBERATELY ABSENT: deployed_configdrive_hash. [...] that rendered value is
> .Chart.Version rather than a content hash. Mirroring it would arm a re-image of
> every blade on every chart bump. Make it a real content hash first; until then
> leaving it unmirrored is what keeps the gate shut.

So the blade does publish the hash to Ironic; the bridge declines to carry it to
Kubernetes, and `observedConfigDriveHash` reads the CR. One deliberately omitted
tuple entry is the only thing standing between a chart bump and a six-blade
reimage — and it is load-bearing exactly as designed.

Two things follow that the "accidental" reading got backwards. The promotion was
never one interlock away from disaster by luck; it was held by a control someone
put there on purpose. And the real defect is not the inert detection — it is that
**the hash is a chart version rather than a hash of the configdrive**, which is
why the interlock has to exist at all. Fix that and drift detection can be armed
as designed: a bump that changes nothing in the configdrive would stop looking
like drift, and a genuine content change would redeploy. Until then the feature
ships inert, deliberately, and the comment is the only thing that says so —
nothing in the chart or the test suite asserts the exclusion is still there.

The way I got this wrong is worth keeping: I read an absent field, found a code
path that explains absence as failure, and stopped. The file that owns the field
explains it as policy, in a comment addressed to exactly the person I was being.

**The version-stripping window is real but short.** Both `v0-13-23` and
`v0-13-25` were served at t+12s; by the next read `v0-13-23` was pruned and only
`v0-13-25` served. The hazard in [[krateo-crd-version-stripping]] exists during
that window, not after it.

**Credential effect, measured on the rendered userData rather than reasoned.**
0.13.25 removes the inline never-expiring management-cluster SA bearer token
(1 → 0) that the dead `publish-workload-kubeconfig.sh` carried, and adds a third
copy of the Keystone **admin** password inline (2 → 3), because every Ironic
publisher authenticates the same way. Net clearly better — a scoped drain SA
replaces an admin.conf publish — but three plaintext copies of the Keystone admin
password ride in each blade's config drive. The right fix is a Keystone user
scoped to the Ironic writes these scripts perform, not `admin`; that is a design
change, not folded in here. **Open, unfixed, and not introduced by 0.13.25.**

### §9.9 — 0.13.26: the configdrive hash is a content hash, and why arming still waits

The defect §9.8 landed on was that `deployedConfigDriveHash` was `.Chart.Version`,
not a hash of the configdrive. That is why the bridge had to refuse to mirror it:
with a version as the hash, *every* bump looks like drift, and drift at `active`
means Ironic wipes the blade.

**Fixed properly.** `kubernetes-cluster.deployedConfigDriveHash` now returns
sha256 of the rendered userData, with its own value replaced by
`__CONFIGDRIVE_HASH_SENTINEL__` during the hashing pass. That sentinel is what
breaks the "hash includes hash" recursion which v0.4.2 had sidestepped by
reaching for the chart version. The builder is passed explicitly — the three node
classes render different userData and must hash their own — which also means the
three classes get three different hashes, as they should.

Calibrated three ways against the live cluster, because a hash that cannot move
and a hash that always moves are both useless:

| test | expected | result |
|---|---|---|
| render twice, same chart | identical | identical (3 values, 1/2/3 nodes) |
| bump chart 0.13.25 → 0.99.99, userData untouched | **unchanged** | unchanged |
| genuine one-line userData edit | **changed** | all three changed |

**And then the measurement that stopped me arming it.** Removing the bridge
exclusion looked like the natural last step. It is not, and the reason is on the
other side of the wire: what each blade has *already published* to Ironic is a
chart-version string from whenever it was last deployed. Read from Ironic
2026-11-05, via `include_children=true` because the node collection is abridged:

```
blade01  None        blade04  "0.13.18"
blade02  "0.13.19"   blade05  "0.13.18"
blade03  "0.13.19"   blade06  "0.13.18"
```

Three different stale values across six blades, and the bootstrap CP never
published at all. None of them can equal a content hash. So mirroring the key
today would set observed to a stale version string and fire auto-undeploy on the
**five** blades whose value is non-empty — including blade02 and blade03, two of
three control planes, which takes etcd quorum with it. blade01 is spared only
because v0.4.3 suppresses on empty-observed.

So the precondition for arming is not "the rendered hash is a content hash" — it
is **"every blade has republished under a chart that stamps one"**, which happens
on each blade's next deploy and cannot be made to happen any sooner without
deploying them. The interlock and its guard both stay, with that precondition
written into the guard alongside the measured values. This is the ordering of a
two-sided migration, not a hedge: the publisher has to move before the consumer.

Generalising, because it is the same shape as §9.8 one turn later: fixing the
value a system *renders* says nothing about the values it has already *stored*.
I had the first half measured and was one command from arming on the strength of
it.

### §9.10 — replacing the inline Keystone admin password with a scoped user

§9.8 recorded that each blade's config drive carries **three plaintext copies of
the Keystone `admin` password**, because every Ironic publisher
(`publish-join.sh`, `publish-stage.sh`, `publish-deployed-hash.sh`,
`publish-drain-kubeconfig.sh`, `resolve-node-extra.sh`) authenticates the same
way. A config drive is readable from `node.instance_info`, so this is a cloud
admin credential sitting where any Ironic reader can take it.

**The expected blocker is not there.** I assumed Ironic's default policy would
require admin for a node write, which would have meant shipping a custom
`policy.yaml` before anything could be scoped. It does not. The live Ironic runs
the default policy. Measured 2026-11-28, and NOT from `ironic.conf` (which is not the
live configuration and gave two wrong answers that day): there is no `policy.yaml`,
`policy.json` or `policy.d/` at the conventional paths in the API pod, and the one rule
measured behaviourally — a system-scoped `member` changing a node's driver — behaved
exactly as its DEFAULT permits. A file at a non-default path configured in `ironic.conf`
is the one thing this cannot rule out. The rules are
the two rules these scripts need are:

```
baremetal:node:update_extra
  (role:member and system_scope:all) or rule:service_role
  or (role:member and (project_id:%(node.owner)s or project_id:%(node.lessee)s))
  or (role:service and system_scope:all)

baremetal:node:get
  (role:reader and system_scope:all) or ... or (role:reader and (project_id:%(node.owner)s ...))
```

**`member`, not `admin`.** So a correctly scoped user needs no policy file to write
`extra`, and `update_extra` is its own rule — distinct from `baremetal:node:update`.

**MEASURED 2026-12-02, and the rest of that sentence was WRONG.** This paragraph used
to end "…without being able to change a node's driver, power, provision target or
instance_info". Three quarters of that was an extension from the ONE rule whose text is
quoted below — `baremetal:node:update:driver_interfaces`, which genuinely has no
`member` clause — to three rules whose text had never been read. A project-scoped
`member` on the owning project, probed by `scripts/verify-publisher-scope.sh` against a
throwaway node created with `--owner <that project's id>`, measured:

```
cannot change driver     (baremetal:node:update (driver)) ...... FORBIDDEN  [want FORBIDDEN]
cannot power the node    (baremetal:node:set_power_state) ...... OK         [want FORBIDDEN]
cannot change provision  (baremetal:node:set_provision_state) .. OTHER      [want FORBIDDEN]
cannot set instance_info (baremetal:node:update_instance_info) . OTHER      [want FORBIDDEN]
```

The ownership precondition was read back as admin in the same run (gate 6 OK) and the
API was proved to refuse a wrong password in the same run (gate 7 ENFORCES), so the one
refusal above is a reading rather than an artefact — and it is the within-run positive
control that the probe path CAN detect a refusal at all. **The driver door is the only
one of the four that project scope + `node.owner` closes. Power is measurably open.**

`OTHER` is *not refused*: `classify()` matches 401/403, 404 and the unreachable cases and
none of them matched. But it is **not yet a measurement of the policy either**, because
that run discarded the message, and because the power probe ran BEFORE those two and had
succeeded — a successful power request mutates the node, so a later failure can have a
cause that is nothing to do with authorisation. Both defects are fixed in the verifier
(the message is retained and printed; the state-mutating power probe runs LAST), and
**the provision and instance_info readings must be retaken** before anything is
concluded from them.

**So §9.10 as written cannot be shipped as least privilege.** `owner` + `member` is not
"may write `extra`"; it is "may manage its own nodes", which is what Ironic designed it
to be. Closing the other three doors needs either a policy override mounted into the
Ironic API — there is none at the conventional paths in the API pod, measured — or a
publisher that holds no Ironic credential at all.

**CORRECTED 2026-12-02: the override is three rules that LOSE their `member` clause, not one rule
that grants `update_extra`.** The shape `local/ironic-policy-override.example.yaml` carried when
it was first merged, and that the plan around it described, was a single
`baremetal:node:update_extra` override -- a shape the side that owns the Ironic deployment
proposed independently, so it was arrived at twice rather than copied once. That cannot work, and the reason
is in the rule texts quoted below, which were already in this section. `update_extra`'s default
ALREADY admits `role:member and project_id:%(node.owner)s`, so the publisher's write of `extra`
works as shipped (measured OK above). The publisher's problem is `baremetal:node:set_power_state`,
which admits the same owner-project `member` clause; that is why a project-scoped member was
measured powering off a node its project owns. A permission granted by `set_power_state` cannot
be taken away by overriding a different rule. **The error was in the plan, not in anyone's
measurement:** every reading above stands, and the plan was aimed at the wrong rule.

What is right instead: override the three rules that grant what the publisher must not do
(`baremetal:node:set_power_state`, `baremetal:node:set_provision_state`,
`baremetal:node:update_instance_info`), each set to its shipped default MINUS its `role:member`
clause, and leave `update_extra` at its default. Each keeps admin and service at system scope
(the operator holds system-scope admin, so its own calls keep working) and admin and manager on
`project_id:%(node.owner)s`. No project id appears in the file, because `%(node.owner)s` binds
per node. The pass condition is `scripts/verify-publisher-scope.sh` reporting extra-write OK and
power FORBIDDEN, with its ownership gate (6) and wrong-password gate (7) still green. The file
is screened by `scripts/check-ironic-policy-override.py`, whose system-scope check (7) was
corrected in the same change: it now fails `system_scope:all` only when its conjunction holds a
role weaker than admin, and notes the admin clauses instead of failing them.

**Where these rules were read from.** Not from `ironic.conf`: `/etc/ironic/ironic.conf`
in the API pod is not the live configuration and gave two wrong answers on 2026-11-28.
They come from the running Ironic -- `ironic.common.policy.list_policies()` (133 rules)
and `inspect.getsource(ironic.api.controllers.v1.node)` (148194 bytes), which supplied
the authorisation logic below.

**A node PATCH is authorised per path, and `baremetal:node:update` is only a fallback.**
In `ironic/api/controllers/v1/node.py` a `paths_to_policy` tuple (around lines 3148-3167)
maps each JSON-patch path to its own policy name and breaks on the first match;
`baremetal:node:update` is appended only when some path in the patch matched nothing (the
`generic_update` branch, around lines 3197-3205). So an `extra`-only PATCH is authorised by
`baremetal:node:update_extra` alone. The two paths that matter:

```
/extra   -> baremetal:node:update_extra
/driver  -> baremetal:node:update:driver_interfaces    (not :update; there is no :driver rule)
```

The rules, verbatim from the running build (the `update_extra` and `get` blocks above
are abridged; these are whole):

```
baremetal:node:update_extra
  ((role:member and system_scope:all) or rule:service_role)
  or (role:member and (project_id:%(node.owner)s or project_id:%(node.lessee)s))
  or (role:service and system_scope:all)

baremetal:node:update:driver_interfaces
  ((role:member and system_scope:all) or rule:service_role)
  or (role:service and system_scope:all)
  or (role:admin and project_id:%(node.owner)s)
  or (role:manager and project_id:%(node.owner)s)
  or (role:service and project_id:%(node.owner)s)

baremetal:node:get
  ((role:reader and system_scope:all) or (role:service and system_scope:all) or rule:service_role)
  or (role:reader and (project_id:%(node.owner)s or project_id:%(node.lessee)s))
  or (role:service and project_id:%(node.owner)s)

baremetal:port:create
  (role:admin and system_scope:all) or (role:service and system_scope:all)
  or (role:admin and project_id:%(node.owner)s)
  or (role:manager and project_id:%(node.owner)s)
  or (role:service and project_id:%(node.owner)s)

baremetal:node:delete:self_owned_node
  role:admin and project_id:%(node.owner)s

baremetal:node:update:owner
  (role:member and system_scope:all) or rule:service_role
```

**What follows.** At **project** scope, on a node whose `owner` is that project, a
`member` can write `extra` and cannot change the driver, because
`update:driver_interfaces` has no `member` clause at project scope. That is the ONLY door
of the four that this closes (see MEASURED 2026-12-02 above: power is open, and provision
and instance_info are not yet read). No policy file is needed to write `extra`; closing the
other doors would need one. At **system** scope the same `member` can do everything, because every rule's
first clause is `(role:member and system_scope:all)`. The scope the publisher is granted
is therefore the whole of the scoping, and it is project scope plus `node.owner`.

**Two consequences.**

- **The publisher must be `member` at project scope and never `admin`.**
  `baremetal:node:delete:self_owned_node` is `role:admin and project_id:%(node.owner)s`,
  so a project-scoped `admin` can delete the nodes it owns.
- **Setting `owner` does not lock the operator out.** The operator holds system scope,
  which satisfies every rule's first clause whatever `owner` says, and
  `baremetal:node:update:owner` is `(role:member and system_scope:all)`, so the operator
  can set the field. `baremetal:port:create` is unchanged for the operator too.

**The system-scope version of this section was measured to fail.** An earlier form of
step 3 granted `member` at system scope (`--system all`). A system-scoped `member`
satisfies the first clause of every rule above, so the publisher could change a node's
driver, power it off, redeploy it and change its `image_source` -- the four rules it
opened being `baremetal:node:update:driver_interfaces`, `baremetal:node:set_power_state`,
`baremetal:node:set_provision_state` and `baremetal:node:update_instance_info`. **Only the
driver was probed behaviourally.** The other three are from the rule text: this project
forbids probing power on a blade and forbids toggling `image_source`. Do not re-derive the
system-scope grant from the premise above; the premise ("no policy file needed") holds
only at project scope.

#### Is three complete? NO — checked 2026-12-02 against Ironic master, a CANDIDATE set

**The question.** The override above closes `set_power_state`, `set_provision_state` and
`update_instance_info`. Those three were the ones probed or read; nobody enumerated the rest.
Which rules admit a PROJECT-scoped `member` whose project owns (or leases) the node? If the
answer is larger than the three plus the kept `update_extra`, the override is incomplete and
would be declared a success while the credential still has reach -- the same shape as the
driver-only verifier that reported the narrowest of four doors as the whole finding.

**Method.** On 2026-12-02 I fetched from `raw.githubusercontent.com/openstack/ironic/master`:
`ironic/common/policy.py` (2195 lines), `ironic/api/controllers/v1/node.py` (3454 lines), and
`openstack/oslo.policy` master `oslo_policy/policy.py` (for the deprecated-rule behaviour). No
commit was pinned, which is the weakness of reading `master`. The downloaded code was NOT
executed: `policy.py` was parsed with `ast`, module-level string constants resolved by a small
evaluator (they are built by string concatenation), and every `RuleDefault` and
`DocumentedRuleDefault` taken with its `check_str`. That yields **133 rules** (122 documented +
11 plain), the same count as the lab's `list_policies()` on 2026-11-28 -- and the "122 quoted
names" of the earlier fetch was only the documented subset, which dissolves that apparent gap
but proves only the COUNT, not the content.

Each check string was then evaluated as a boolean for a principal holding `member` and the
`reader` that Keystone implies from it, with NO system scope, whose project is `node.owner`
(second run: `node.lessee` only; third: neither). `rule:<name>` aliases are expanded
recursively with no depth limit; the deepest chain met was three hops (a deprecated check ->
`rule:baremetal:node:update` -> `rule:is_admin` -> `rule:admin_api`), and the only alias on a
`member` clause is `rule:service_role`, which needs `role:service`. Two things the evaluator
models and the lab must confirm: oslo.policy ORs a rule's `deprecated_rule` check into the
shipped default unless `[oslo_policy] enforce_new_defaults` is true, and it does NOT do so for
a rule that is overridden in a policy file (`if default.name in self.rules: continue`, so a
file rule wins outright). The evaluator is a model of oslo's grammar, not oslo.

**What admits an owner-project `member`, by the clause that does it** (quoted verbatim from
the defaults; each rule's other clauses are system, service, admin and manager ones):

```
(role:member and project_id:%(node.owner)s)                                  -- owner only
(role:member and (project_id:%(node.owner)s or project_id:%(node.lessee)s))  -- owner OR lessee
(role:member)                                                                -- no project at all
```

```
BUCKET (a): mutates a node or its children, publisher must not
 owner clause
  baremetal:node:set_provision_state           THE THREE  deploy / undeploy / clean
  baremetal:node:update_instance_info          THE THREE  image_source
  baremetal:node:update:driver_info            BMC address and credentials
  baremetal:node:update:lessee                 hands the node to another project
  baremetal:node:update:properties             scheduling-visible hardware facts
  baremetal:node:update:instance_uuid          binds the node to an instance
  baremetal:node:update:network_data           deploy-time network config
  baremetal:node:update:name                   renames the node
  baremetal:node:update:retired                takes the node out of service
  baremetal:node:set_maintenance               also reached by PATCH /maintenance
  baremetal:node:clear_maintenance
  baremetal:node:set_raid_state                RAID config
  baremetal:node:set_console_state             starts / stops the console
  baremetal:node:set_indicator_state           blinks a chassis LED
  baremetal:node:vif:attach                    network attachment
  baremetal:node:vif:detach
  baremetal:volume:update                      volume connectors / targets
  baremetal:node:set_provision_state:clean_steps    (see note 1)
  baremetal:node:set_provision_state:service_steps  (see note 1)
 owner OR lessee clause
  baremetal:node:set_power_state               THE THREE  power
  baremetal:node:update                        generic PATCH, see note 2
  baremetal:node:set_boot_mode                 firmware boot mode
  baremetal:node:set_secure_boot               firmware secure boot
  baremetal:node:vmedia:attach                 mounts media on the BMC: boots chosen code
  baremetal:node:vmedia:detach
 admitted ONLY through the deprecated-rule OR  (see note 3)
  baremetal:node:disable_cleaning              default is system-admin only

BUCKET (a), KEPT ON PURPOSE
  baremetal:node:update_extra                  owner OR lessee clause: the publisher's write

BUCKET (b): reads, or harmless
  baremetal:node:validate                      asks the driver to validate; changes nothing
  baremetal:node:get_console                   reads console info, owner clause; see note 4
  every `:get`, `:list`, `:list_all`, `:vif:list`, `:traits:list`, `:bios:get`,
  `:history:get`, `:inventory:get`, `:firmware:get`, `:vmedia:get`, `get_states`,
  `get_indicator_state` on node, port, portgroup, volume, allocation, runbook
  (reached through the implied `reader`; none writes)

BUCKET (c): not about nodes, or not about the member
  baremetal:allocation:create     `(role:member)`, no project clause; creates an allocation
  baremetal:allocation:delete     `role:member and project_id:%(allocation.owner)s`
  baremetal:allocation:update     `role:member and project_id:%(allocation.owner)s`
  baremetal:allocation:create_restricted   admitted only via the deprecated OR
  baremetal:node:ipa_heartbeat, baremetal:driver:ipa_lookup,
  baremetal:driver:ipa_continue_inspection    check_str is '' -- open to EVERY caller
  is_node_owner, is_node_lessee, is_allocation_owner   bare aliases, grant nothing alone
```

Not admitting an owner-project `member`, so ruled OUT: `update:driver_interfaces` (admin,
manager and service only -- the `/driver` and `*_interface` paths), `update:owner`,
`update:conductor_group`, `update:chassis_uuid`, `update:shard`, `update:parent_node`,
`node:delete` and `delete:self_owned_node`, `node:create`, `set_boot_device`, `inject_nmi`,
`traits:set`, `vendor_passthru`, `update_owner_provisioned`, and every port, portgroup,
chassis, conductor, deploy-template and runbook write.

1. `clean_steps` and `service_steps` are checked ONLY when steps are passed, after
   `set_provision_state` itself (`node.py`, around line 1260), so closing `set_provision_state`
   closes them. They are listed because they are one override line each and would reopen
   arbitrary steps if `set_provision_state` were ever loosened again.
2. `baremetal:node:update` is only the FALLBACK of the per-path map (see above), applied when
   a patch path matches nothing in `paths_to_policy`. A path-by-path reading of that map is
   still owed: which fields land in the generic bucket (`resource_class`, `protected`,
   `description`, `automated_clean=true` and others) was not enumerated here.
3. `disable_cleaning`, `list_all` and `create_restricted` have a `deprecated_rule` of
   `rule:baremetal:node:update` (or `:get`, `:create`), and `update` admits a member, so with
   `enforce_new_defaults` unset the shipped default for `disable_cleaning` -- system admin only
   on its face -- is open to an owner `member` and to a LESSEE `member`. Setting
   `automated_clean` to false is a node mutation the publisher must not have.
4. `get_console` is filed under reads; it may return a console URL, and I did not read the
   console code, so treat the filing as a guess.

**The plain answer: NO. Three is not complete.** Against these defaults an owner-project
`member` is admitted by 21 more mutating rules than the three, plus the two step rules. The
override as approved closes power, provision and `instance_info` and leaves the publisher able
to rewrite `driver_info` (the BMC address and credentials), hand the node to another
`lessee`, rewrite `properties`, `instance_uuid`, `network_data`, `name` and `retired`, flip
maintenance, mount virtual media, change boot mode and secure boot, edit RAID and console
state, attach VIFs and volumes, and disable cleaning. Declaring the override a success because
`scripts/verify-publisher-scope.sh` reports power FORBIDDEN would repeat the earlier mistake:
that script probes one door.

**Priority, if the override is widened** (each is the same edit as the three: the shipped
default minus its `member` clause):

1. `baremetal:node:update:driver_info` -- redirects or replaces the BMC credentials.
2. `baremetal:node:vmedia:attach` (and `:detach`) -- boots caller-chosen media through the BMC.
3. `baremetal:node:update` -- the generic PATCH, open to the lessee as well.
4. `baremetal:node:update:lessee` -- gives the node to another project.
5. `baremetal:node:set_boot_mode`, `set_secure_boot` -- firmware posture, owner or lessee.
6. `baremetal:node:disable_cleaning` -- only if `enforce_new_defaults` is unset; override it
   with its own system-admin default, since the deprecated OR does not apply to a file rule.
7. `update:properties`, `update:instance_uuid`, `update:network_data`, `update:retired`,
   `update:name`, `set_maintenance`, `clear_maintenance`, `set_raid_state`,
   `set_console_state`, `set_indicator_state`, `vif:attach`, `vif:detach`, `volume:update`.
8. `set_provision_state:clean_steps` and `:service_steps`, as defence in depth.

Two cautions on widening it. `scripts/check-ironic-policy-override.py` screens the three
rules that exist today; a widened file needs its expected-rule list widened with it, or the
screen will pass a file that is narrower than the intent. And the publisher's own legitimate
writes must be re-measured afterwards: `update_extra` must stay open, and the operator's
system-scope calls must keep working.

**The coordinate problem.** This is Ironic MASTER read on 2026-12-02, not the lab's running
build. The lab reported 133 rules on 2026-11-28 and master parses to 133, but equal counts
do not make equal rules, and master moves. **This list is a CANDIDATE set to be verified in
the lab, not a measurement of it.** The effect of `enforce_new_defaults` and of the deprecated
OR is modelled from `oslo.policy` master, not read from the running service.

**The command that settles it** (paste into the next lab window; the policy authority is
`list_policies()` in the API pod, never `/etc/ironic/ironic.conf`). It evaluates each rule
with the live enforcer, so a deprecated OR, `enforce_new_defaults` and any mounted override are
all in the answer, for a project-scoped `member` that owns the node, then for one that leases
it. Run it once now (expect the doors listed above) and again after the override (expect only
`update_extra` among mutating rules):

```bash
kubectl -n openstack exec deploy/ironic-api -- python3 - <<'PY'
from ironic.common import policy as p
e = p.get_enforcer()
for who, tgt in (('owner', {'node.owner': 'P', 'node.lessee': 'Q'}),
                 ('lessee', {'node.owner': 'Q', 'node.lessee': 'P'})):
    creds = {'roles': ['member', 'reader'], 'project_id': 'P', 'system_scope': None}
    print('==', who)
    for r in sorted(p.list_policies(), key=lambda r: r.name):
        if r.name.startswith('is_') or r.name in ('admin_api', 'public_api'):
            continue
        t = dict(tgt, **{'allocation.owner': 'Z', 'runbook.owner': 'Z'})
        if e.enforce(r.name, t, creds):
            print(r.name, '|', r.check_str)
PY
```

It is not a measurement until it has been run against a known positive and a known negative:
`baremetal:node:update_extra` must print for `owner` (it is admitted), and
`baremetal:node:update:driver_interfaces` must NOT (it is not). If either is wrong the
instrument is, and the output says nothing about the doors. If `p.get_enforcer()` is named
differently in the running build, `inspect.getsource(ironic.common.policy)` in the same pod
names the right accessor; do not fall back to reading `ironic.conf`.

#### The commands (yours to run — they create a credential on the live deployment)

```bash
# 1. a dedicated project the publisher lives in
openstack project create --description 'blade-side Ironic publishers' ironic-publishers

# 2. the user. Generate the password; do not reuse anything.
openstack user create --project ironic-publishers \
  --password-prompt ironic-publisher

# 3. member at PROJECT scope on ironic-publishers -- NEVER admin (it can delete owned
#    nodes) and NEVER --system all (it can change driver, power, provision, image_source)
openstack role add --user ironic-publisher --project ironic-publishers member

# 3b. THE OPERATOR'S JOB, NOT THE PUBLISHER'S: make ironic-publishers the owner of each
#     node it should publish for. Until this is done the publisher can touch no node.
#     owner is the project ID. Run it with the operator's system-scoped credential.
openstack baremetal node set --owner <ironic-publishers project id> blade01

# 4. verify BEFORE changing the chart: it can read and write extra ...
openstack --os-project-name ironic-publishers --os-username ironic-publisher \
  baremetal node show blade01 -f value -c extra

# 4b. ... and verify it CANNOT do the things it should not.
#     DO NOT RUN THESE BY HAND -- see the correction immediately below.
```

#### CORRECTED 2026-11-21: step 4b is a script, and running it by hand can power off a blade

**The commands that used to stand here were:**

```
baremetal node set --driver fake-hardware blade01     # expect 403
baremetal node power off blade01                      # expect 403
```

**Their safety depends entirely on the 403 arriving.** `member` at system scope is
broader than `update_extra` alone -- which is the very reason this section says to
measure rather than assume -- so if the grant is wider than expected, the second command
**powers off a live blade**. Manual power operations on blades are out by standing
instruction, so a runbook step whose harmlessness is conditional on the result it is
testing for is the wrong shape.

**Use the script, which keeps the control and drops the destruction:**

```bash
scripts/verify-publisher-scope.sh --dry-run blade01   # review the exact commands first
scripts/verify-publisher-scope.sh blade01             # then, with the admin env working
```

It probes the privileged path with a **no-op** write (`--driver` set to the value the node
already holds) and re-sets one existing `extra` key to its own value for the publisher's
write probe. Every publisher probe, power included, runs against a **throwaway node the
script creates, owned by the publishers' project and backed by no BMC** -- never a blade.
Power has no no-op form, so it has no admin control and is probed LAST, because a power
request that succeeds mutates the node. It runs the VOID gates first, so a 403 counts as scoping only if an unscoped credential is accepted at
the same moment, and `classify()` separates 403 from 401, 404 and an unreachable endpoint
so a negative check cannot pass by failing for the wrong reason.

**Why this correction is here and not only in §9.23.** §9.23 has recorded it since
2026-11-15, roughly 1600 lines further down, under its own heading. A reader working
through §9.10's numbered steps reaches the commands first and has no reason to go looking.
A correction a reader reaches after acting on the claim is not a correction -- the same
defect, and the same fix, as the `RESOLVED` note corrected in-place in #133.

**The principle step 4b was testing still stands:** a scoped credential is only scoped if
the negative case is checked, and the grant must be measured rather than assumed from the
rule list above -- which is how the system-scope grant was found too broad. The script is
how that measurement is taken.

Then set `ironicAuth.username` / `ironicAuth.password` on the KubernetesCluster CR
to the new user. No chart change is needed — the chart already parameterises
these — which is also why this was never a code problem, only a credential one.

**It takes effect per blade on its next deploy**, exactly like §9.9's hash: the
credential is baked into cloud-init, so existing blades keep the admin password in
their config drive until they are redeployed. Same publisher-before-consumer
ordering, same reason.

**Status (2026-12-02): both remaining steps are DONE, and the result is measured — project
scope is reached, and it is not least privilege.** On the lab Keystone the project
`ironic-publishers` and the user `ironic-publisher` exist, and the Kubernetes Secret
`openstack/ironic-publisher-creds` holds the generated password. The history, because each
state was measured rather than assumed:

- the over-broad `member` at `system:all` was granted, measured to be too broad, and then
  stripped — confirmed behaviourally and not only from the assignment list: with no
  assignment at all `scripts/verify-publisher-scope.sh` reported VOID, because the
  credential no longer authenticated (401);
- **step 3b (`owner` per node) landed first**, deliberately: `owner` went in through the
  OAS, the generated CRD, the child chart and the parent passthrough, and was then measured
  in the lab — Ironic reported `owner` byte for byte on a live node, and the generated CRD
  gained `owner` *and* `power_interface` (14 → 16 properties, `lost: none`);
- **step 3 (the project-scoped `member`) was granted on 2026-12-02**, and the assignment was
  read back before anything was believed of it.

So nothing here is unchecked any more. What the check found is in the paragraph above: the
driver door is the only one of the four that project scope + `node.owner` closes, and power
is open. The credential as it now stands is a large improvement on §9.8's three plaintext
copies of the Keystone admin password — it reaches only nodes its own project owns — but it
is **not** the least-privilege credential this section set out to build, and it must not be
described as one until a policy override narrows it.

#### Re-measured 2026-11-15: five render sites, not three — and it is now also a
#### functional failure, not only an exposure

Two things changed since the above was written, and one of them raises the
priority.

**The count was wrong. It is five, enumerated:**

| `charts/kubernetes-cluster/templates/_helpers.tpl` | define |
|---|---|
| `:824` | `resolveNodeExtraWriteFiles` |
| `:1040` | `publishDeployedHashWriteFiles` |
| `:1264` | `cpUserData` |
| `:1361` | `cpUserData` |
| `:1843` | `cpUserData` |

Three of the five are inline `AUTH_BODY` strings with the password interpolated
straight into JSON, and `cpUserData` holds three of them by itself. §9.10 said
"three plaintext copies" on §9.8's authority while naming **five** publisher
scripts, and the two numbers were never reconciled.

Worth recording how the recount nearly went wrong the same way: my first pass
used `grep -B2 -A4`, whose overlapping context windows merged adjacent matches
into one block, and I read three. A plain `grep -n` with no context flags returns
five. **A context-flag grep is not a counting instrument** — it is a reading
instrument, and it silently coalesces. Count with `-n` or `-c`, read with `-B/-A`.

**What is NOT affected, measured rather than assumed:**
`templates/drain-jobs.yaml` carries no Keystone credential at all — it mounts a
kubeconfig Secret (`secretName`). So the exposure is confined to the blade-side
cloud-init path; the in-cluster Job path was already doing the right thing.

**The new consequence, from `openstack-as-a-service` on 2026-11-14.** That
deployment's Keystone admin password is **generated fresh on every install**
(`openstack-credential-identity-admin`, created once per install and preserved
across upgrades; no release rotates it). So §9.10's closing note — *"existing
blades keep the admin password in their config drive until they are
redeployed"* — is not only a statement about exposure. **Those blades' publishers
go dead at the next OpenStack reinstall**, because the credential baked into
their config drive no longer exists in Keystone.

That failure is silent in the way this repo keeps finding: the publisher gets a
401 from Keystone, on the blade, in cloud-init output nobody reads, and what the
operator sees is a node that provisioned fine and then never published its join
data. Nothing upstream of it reports a credential problem.

So the §9.10 migration is worth doing for a second, independent reason: a scoped
`ironic-publisher` user that **this** side creates and controls does not get
regenerated out from under the fleet by someone else's install. That argument did
not exist when §9.10 was written, and it is the stronger of the two.

Status (2026-12-02): the credential EXISTS and is no longer inert — see the Status paragraph
earlier in §9.10. The project, the user, the Secret and now the project-scoped `member`
assignment are all in place, and `owner` is set per node, so the credential does reach the
nodes its project owns; what it reaches is wider than intended and is recorded there. No
code change either way: the chart already parameterises `ironicAuth`.

### §9.11 — six Makefile recipes reached a cluster without the isolated kubeconfig

Found while building regeneration tooling, not by looking for it. Six recipe
lines called a cluster through bare `kubectl` / `helm`, so they targeted whatever
`~/.kube/config` pointed at rather than `local/kubeconfig.<cluster>` with an
explicit `--context`:

```
Makefile:44  ./scripts/create-ironic-oas-configmap.sh $(IRONIC_NS)
Makefile:47  kubectl apply -f manifests/restdefinition-node.yaml
Makefile:48  kubectl apply -f manifests/restdefinition-port.yaml
Makefile:49  kubectl apply -f manifests/restdefinition-provision.yaml
Makefile:52  helm upgrade --install baremetal-lifecycle ./charts/baremetal-lifecycle
Makefile:77  helm upgrade --install ironic openstack-helm/ironic
```

Two of them install charts and one installs **Ironic itself**. Line 44 is the
subtle one: it names no `kubectl` at all, but the script it calls does
`KUBECTL="${KUBECTL:-kubectl}"` and the Makefile never passed it — so a recipe
can leak isolation without mentioning either binary. That is why the screen
checks the script invocation and not only the two command names.

The failure mode is what makes this worth a guard rather than a fix: a bare
command does not error. It succeeds, against the wrong cluster, and reports
success. Nothing distinguishes that from working.

`make check-examples` now fails on any recipe reaching a cluster without
`$(KUBECTL)` / `$(HELMK)`, with six self-test arms (24 → 30 cases) covering each
real shape plus two that must NOT fire — `helm package`, which never contacts a
cluster, and a commented-out `kubectl`. Calibrated the way that actually counts:
run against the **real pre-fix Makefile from git**, it reports all six.

**Separately, `apply-restdef` omitted `restdefinition-power.yaml`** while the
NodePower definition is live in the cluster — so the target left it at whatever
an earlier apply had put there. Added, with a note that allocation,
deploy-template and portgroup exist in `manifests/` but are not installed. Only
four of the seven RestDefinitions are live: node, port, provision, power.

### §9.12 — the regeneration nudge, validated as a positive control before it was needed

§9's regeneration procedure was prose. The one thing it asserted and nothing had
tested is that changing the referenced OAS ConfigMap moves `status.oasHash` and
makes oasgen re-read. If a comment-only edit did not reach the hash, the whole
procedure was void — and I would have found that out at the moment I needed it,
with the measurement blocked and a freshly-upgraded provider as a second
variable.

So I ran it on the **current** generator, 0.50.0, which is the safest possible
moment: the same generator in means the regenerated schema should come out
byte-identical, so a successful run is a no-op and a failed one is still
diagnostic.

Run 2026-11-05T06:06:28Z. All four live definitions re-read their OAS:

```
ironic-node            8c19ee6b58ec46c6 -> 7921236d3d55d2f7
ironic-node-power      aaa9ae89d35b1202 -> e3c6b4f35c5a9c7b
ironic-node-provision  1f3bec857df432e8 -> 8976e271d3b3d62e
ironic-port            7a61f5fa80e184c4 -> 48f47cc0996df35d
```

**Collateral: I reported "none" and that was wrong.** What I checked was
byte-identical CRD schemas, unchanged CR counts (6 BaremetalNode, 6 NodePower,
0 NodeProvision, 12 Port) and all six blades still `active`. All true, and all
of it missed what actually happened.

Re-rendering the CRDs also updates the generated **rest-dynamic-controller
Deployments** — oasgen compares the rendered digest and applies — so **all four
rdc controllers restarted at 06:08:21Z**, the same instant the `SchemaWarnings`
events fired. Those are not two events; they are one re-render seen through two
channels. The restart drove a re-reconcile, cdc upgraded blade06's
baremetal-host release three times in ten minutes (revisions 27, 28, 29 at
06:15, 06:23, 06:25), and at 06:28:55 its NodePower CR failed to create and
wedged:

```
krateo.io/external-create-failed  = 2026-11-05T06:28:55Z
krateo.io/external-create-pending = 2026-11-05T06:29:15Z

cannot determine creation result - remove the krateo.io/external-create-pending
annotation if it is safe to proceed: existence check: findby listed successfully
but no item matched the resource's identifiers, which is not proof of absence:
unexpected status: 404: item not found
```

preceded at 06:29:37 by `Cannot update managed resource: the object has been
modified` — an optimistic-concurrency loss. It has retried every ~3 minutes
since. The other five blades' NodePower CRs sit at `Ready=False/Pending,
Synced=True`, so this one is genuinely different.

**The regeneration caused it.** Not a pre-existing specimen I happened to find.

What I got wrong is narrower than "I missed a side effect": I chose three
verification axes — schema bytes, CR counts, blade power state — and all three
are *object existence and content* checks. None of them looks at whether a
controller is **healthy**, and the CR count is the metric most likely to stay
flat while a CR is broken, because a wedged CR is still a CR. I verified the
nouns and never the verbs.

The consequence for the step after this one: **upgrading oasgen will re-render
again and restart all four rdc controllers again**, with the same exposure. That
is not a reason to skip it, but it is a known cost rather than a surprise, and
the pre-state is captured in `evidence/` first.

Corrected axes for any future regeneration: CR conditions per CR, controller pod
restart counts and ages, and helm release revisions — alongside the three above.

**And the result that makes the measurement worth taking.** After a genuine
regeneration, `node_id` is **still ABSENT** from both `nodepowers` and
`nodeprovisions`. That is correct — 0.50.0 does not contain #421 — and it is the
part that matters: the readout did *not* move when only the nudge happened. So
when it flips to PRESENT it will be attributable to the generator and to nothing
else. A measurement that could have been moved by the nudge alone would not have
distinguished "#421 works" from "regeneration happened".

That is the positive control inverted: usually you plant the defect and check the
screen fires. Here the screen must **not** fire on the intervention it is paired
with, or it cannot attribute what it sees.

`make regenerate-crds` performs it; `make regenerate-crds-check` reads the stored
side and changes nothing. The script refuses to start if any definition's OAS
file cannot be resolved, because regenerating some and leaving others on the old
generator is worse than not starting.

### §9.13 — the #456 arm is VACUOUS on this fleet, and why that is the finding

oasgen asked for the #456 over-eagerness arm against real documents: `uuid` must
stay absent from `properties` and `required`, because the narrowing must not
*change* a case the pre-existing mapping exemption already handled. They pointed
at `oasgen-render`, which generates CRDs with the same `render.CRDs` the
controller calls, so all four `uuid`-excluding definitions could be rendered
under both versions with no cluster touched.

Ran it. **0 of 4 kinds differ** between 0.50.0 and `main@57573a5`:

```
Allocation@v1-0-0      uuid in props 0.50.0=False main=False  required False/False  IDENTICAL
DeployTemplate@v1-0-0  uuid in props 0.50.0=False main=False  required False/False  IDENTICAL
Port@v1-0-0            uuid in props 0.50.0=False main=False  required False/False  IDENTICAL
PortGroup@v1-0-0       uuid in props 0.50.0=False main=False  required False/False  IDENTICAL
```

**That is not evidence the narrowing is safe. It is evidence these definitions
cannot test it.** The render output carried eight errors, identical on both
versions, and they are the actual result:

```
generation error: field 'uuid' set in excludedSpecFields not found in schema
generation error: field 'X-Ironic-Endpoint' set in configurationFields not found in schema
```

Every one of the four OAS documents has two schemas — a full one and a create
one — and oasgen builds the spec from the **create** body:

```
ironic-allocation.yaml       Allocation:uuid=True      AllocationCreate:uuid=False
ironic-deploy-template.yaml  DeployTemplate:uuid=True   DeployTemplateCreate:uuid=False
ironic-portgroup.yaml        Portgroup:uuid=True        PortgroupCreate:uuid=False
ironic-port.yaml             Port:uuid=True             PortCreate:uuid=False
```

So `excludedSpecFields: [uuid]` excludes a field that was **never in the spec**.
All four exclusions are no-ops, all four `configurationFields: [X-Ironic-Endpoint]`
likewise. `uuid` is absent because nothing put it there — not because an
exclusion removed it and not because a mapping exempted it. An arm asking "does
the narrowing expose `uuid`" cannot discriminate when there is no `uuid` to
expose.

**This is the fourth explanation I have given for the same observation.** The
first three — the guard refuses it, the mapping exempts it, the exemption is an
accident of a mapping on a different verb — all fit the data and all were wrong
about the mechanism. The operative fact is one line of OAS. Each previous
explanation was more sophisticated than the last, which is the warning sign I
keep not reading: when the explanation gets more intricate and the observation
does not change, the explanation is probably decoration on an unexamined
assumption. See [[reference_calibrate-before-trusting-a-zero]].

**And the errors ship silently.** `ironic-port` is live, and its RestDefinition
reports:

```
Ready=True   reason=Available
Synced=True  reason=ReconcileSuccess
```

with no mention of either generation error.

**Correction: they ARE reported, and the true version is worse.** oasgen emits
them as a Kubernetes Warning Event (`reason=SchemaWarnings`,
the `e.rec.Eventf(cr, corev1.EventTypeWarning, "SchemaWarnings", ...)` call in
`oasgen-provider/internal/controllers/restdefinition/restdefinition.go`, measured at 1521 at
1.8.2 and 1415 at 0.80.0) and nowhere else. No condition carries them, so the
status reading above is right -- but "nothing in the cluster can be asked about
them" was wrong. I checked conditions and never checked events.

The defect is a channel-lifetime mismatch, not silence. The facts are permanent;
`--event-ttl` defaults to one hour (confirmed unset on this apiserver), and the
emitting path runs only on create or on an OAS/spec change. So for `ironic-port`
they fired once at install and were collected an hour later.

Confirmed by accident: the §9.12 regeneration re-emitted all three at
06:08:21Z, which is the only reason a definition I had called silent had events
when I finally looked. `ironic-node` has none, consistent with it being the one
installed definition declaring no `excludedSpecFields`.

And the events carry **more** than my render diff found. `ironic-node-power` and
`ironic-node-provision` each hold two warnings I had never seen, because my
render covered only the four `uuid`-excluding definitions:

```
generation error at identifiers.node_id: status field 'node_id' not found in
    response, defaulting to string
validation error: could not extract schema for action 'create' to compare:
    no suitable response
```

The first is the same `node_id` that `check-mapping-sources` found statically,
approached from the other end: my screen reasoned from the documents that
`spec.node_id` is mapping-suppressed, while the generator observed that
`node_id` is not in the response either. **That warning had been sitting in a
one-hour event since the day the definition was installed, while I derived half
of it from first principles over two days.** Had it been a condition, that screen
would not have needed to exist. Captured in `evidence/` before expiry.

`scripts/render-diff-oasgen.py` performs the comparison. The eight errors are
real and unfixed: removing the dead `excludedSpecFields` and `configurationFields`
entries is correct but changes generated output, so it is a separate change.

#### §9.13b — that separate change, made 2026-11-11, and what it actually does

**Three corrections to the paragraph above, all measured on the live lab at oasgen
0.54.1.** The headline one: **"eight errors" is a RENDER-time count, not a runtime
one**, and the two halves behave completely differently.

**1. `configurationFields` is IMMUTABLE once the CRD has been generated.** The
removal cannot be applied to an existing RestDefinition at all:

```
kubectl apply --dry-run=server -f manifests/restdefinition-port.yaml
  The RestDefinition "ironic-port" is invalid:
  spec.resource.configurationFields: Invalid value: ConfigurationFields are
  immutable, you cannot change them once the CRD has been generated
```

Refused by the real apply too; `generation` stayed at 7 and `resourceVersion` did
not move. So removing `X-Ironic-Endpoint` in the manifest takes effect **only on a
fresh install**. On this lab the dead entry is permanent, exactly like a generated
CRD `default` (see the `crd-default-is-irreversible` note).

**2. `excludedSpecFields` IS mutable, and removing it changes nothing observable.**
Split into two arms, `excludedSpecFields` alone applied cleanly (`gen` 7 -> 8, the
field absent from the live object afterwards). The warning count **before and after
was 1, both naming only `X-Ironic-Endpoint`**. It never emitted a warning at 0.54.1:
dead weight, but silent. The four `excludedSpecFields` entries in the render-time
count of eight do not surface at runtime.

**Net effect on this cluster: zero.** The warning that fires is the one that cannot
be removed, and the one that can be removed was not firing.

**3. The fresh-install half IS real, measured with a control in both arms.** Two
RestDefinitions for the uninstalled PortGroup kind, differing only in that field,
in separate `resourceGroup`s so neither was a mutation of the other (which the
immutability above rules out):

```
pg-probe-a  WITH X-Ironic-Endpoint      2 schema warning(s)
            -> the `uuid` fieldMapping warning  +  X-Ironic-Endpoint
pg-probe-b  WITHOUT                     1 schema warning(s)
            -> the `uuid` fieldMapping warning only
```

The `uuid` warning is the built-in positive control: it fires in **both** arms, so
the emitter was live and the single-warning difference is the field under test.
Both probes and all four generated CRDs were removed afterwards; CRD count returned
to 17, its pre-probe value.

**Two side-findings from the same run.**

**`uuid` has a SECOND mechanism, and oasgen says so in a warning.** Earlier notes
attributed `uuid`'s absence from the spec solely to it being missing from the
`*Create` schema. 0.54.1 emits:

> parameter "uuid" is omitted from the generated spec because verb "get" supplies
> it with a request-direction fieldMapping (inPath, from "spec.name"), so it is not
> the author's to set.

Both are true for PortGroup, and the mapping suppression is the one the tool names.
A second mechanism for one observation means the observation was under-checked.

**Deleting a RestDefinition orphans its `*Configuration` CRD.** Four CRDs were
generated for the two probes; deleting the RestDefinitions removed the two
`portgroups.*` CRDs and left both `portgroupconfigurations.*` behind, with no
`deletionTimestamp` and no finalizers. Harmless here (no CRs, no controller), but it
is residue that accumulates.
#### §9.13c — the power `get` verb addressed a path its own OAS did not declare

**Found by reading `status.schemaWarnings`, a field nothing in this repo had ever
read.** §9.13 says twice that these warnings live only in a one-hour Event and that
"no condition carries them". Both wrong: `status.schemaWarnings` is a shipped status
field, written on **every** render unconditionally, so it persists and it clears when
the cause is fixed. It was holding **nine** warnings across three definitions.

```
ironic-node             0
ironic-node-power       6      <- including the severe one
ironic-node-provision   2
ironic-port             1
```

**The defect.** `restdefinition-power.yaml` declares `get GET /v1/nodes/{node_id}`.
`oas/ironic-power.yaml` declared only `/v1/nodes` and
`/v1/nodes/{node_id}/states/power`. Verified against the **live ConfigMap oasgen
actually reads**, not just the repo file (same sha256). So:

```
generation error: path '/v1/nodes/{node_id}' set in RestDefinition not found in OAS
validation error: could not extract base schema for action 'get':
                  path '/v1/nodes/{node_id}' not found in OAS document       (x3)
```

The verb could not resolve a schema. It was inert.

**Why that is worse than a dangling verb.** oasgen states the consequence outright,
for power *and* provision:

> identifier `"node_id"` is absent from the items the findby response carries, so
> findby cannot compare against it. **no declared identifier is present in the findby
> response, so findby can never match any item regardless of policy: it will report
> not-found and the reconciler acts on not-found by creating**

> **ARCHIVED 2026-12-05: this warning no longer fires.** oasgen 7fe27e4 (2026-11-13, first
> tagged 0.70.0) added an `isActionOnly` guard. At our pinned 1.8.3 the generator emits nothing
> for an action-only kind (findby + create, no get, no update -- NodeProvision), and its
> replacement warning recommends declaring identifiers the findby response does not carry,
> which is what that kind does. The quote is kept as history; do not act on it for
> NodeProvision (the lift was reverted twice). See `scripts/check-findby-identifier-in-item.py`.

That is §9.14's wedge, named by the tool. A working `get` is the fix — it is exactly
why `restdefinition-port.yaml` gained one (oasgen #378). Here the fix pointed at a
missing path, so **the repair path was instrumented and could not fire**. See the
`instrumentation-on-the-unbreakable-path` note; this is a second instance.

**The fix and its measurement.** Added `/v1/nodes/{node_id}` with a `get` returning
`NodeState`, using the `node_id` parameter component the document already had.

```
oasHash        f4d3e4ce1999… -> aa97592fed4a…        (so it DID re-render)
warnings       6 -> 2
cleared        the path-missing error + all three base-schema errors
remaining      the two findby/identifier warnings, as predicted -- they are
               structural: /v1/nodes returns `name` and `uuid`, never `node_id`
conditions     Ready=True reason=Available, Synced=True reason=ReconcileSuccess
```

**Safety, which is the part worth copying.** All 32 CRs across all four kinds were
captured by **uid** before the change and diffed after:

```
nodepowers 8   baremetalnodes 8   ports 16   nodeprovisions 0
diff of (kind, name, uid, Ready) before vs after:   EMPTY
```

Nothing recreated, nothing dropped out of Ready, CRD still serves `v1-0-0`. Name
matching would have hidden a delete-and-recreate; uid matching cannot.

**What is still open.** The two remaining warnings say findby can never match on this
kind. With a working `get` the existence question now has a direct answer, which is
the Port design and the backstop that matters. Making findby itself correct means
changing `identifiers` to something `/v1/nodes` actually returns — a larger change,
not attempted here.

#### §9.13d — oasgen 0.54.1 -> 0.57.0, measured; and two of the three checks were wrong

Run 2026-11-11. **Deliberately not `make krateo-up`**, which would also have moved
core-provider to `KRATEO_CORE_VERSION` and made nothing attributable. Only the two
oasgen releases were upgraded; core-provider was held at chart 2.13.62 throughout.

```
build stamp     4/4 EXACTLY 0.57.0-cb969ddcecee7f5d83cd4d575861e5ef82068f06
                so `github.sha` resolves to the COMMIT, not the annotated tag
                object -- the two differ for this tag
32 CRs by uid   IDENTICAL   nodepowers 8, baremetalnodes 8, ports 16, provisions 0
9 CRD schemas   IDENTICAL   hashed per version; the only CRD that moved is
                            restdefinitions.ogen.krateo.io itself, upgraded by the chart
rdc images      all four rolled 0.54.1 -> 0.57.0, ServiceAccounts UNCHANGED
provider pod    0 restarts (the outgoing 0.54.1 pod had 6 over 3d15h)
```

**#571 ("stop self-provisioning per-CR secretRef RBAC", BREAKING) does not bite an
upgrade.** This corpus authenticates entirely through a `tokenRef`, so it looked like
the dangerous one. Measured: **8 authsecret Role+RoleBinding objects before, 8 after,
identical.** Three reasons, which together are the migration rule:

1. the existing Roles and RoleBindings carry **`ownerReferences: NONE`**, so nothing
   garbage-collects them when the behaviour that created them stops;
2. the ServiceAccount names are **generator-derived** (`<plural>-<group>-v1alpha1`) and
   0.57.0 does not touch the generator, so the bindings still match their subjects;
3. 0.57.0 still logs `Role successfully installed` per definition, so whatever #571
   stopped is narrower than per-definition auth RBAC.

So it bites a **fresh install**, not an upgrade. oasgen is putting that scope in the
release notes; the word BREAKING on its own cost twenty minutes of mapping the RBAC
chain before touching anything.

**Check that was wrong #1: `Applied CRD` does not exist on the upgrade path.**
Guidance received was *"a kind with 'Applying' and no 'Applied' is a failed apply"*.
Measured `Applying CRD: 4, Applied CRD: 0` — four failed applies, apparently. The
control saved it: lines containing `Applied` **in any form** = 0, and a frequency count
of every distinct `msg` in the log shows no such message. Confirmed in source
(oasgen **#583**): `Applied CRD` is inside `Create`, never reached on upgrade, and
`generateAndApplyCRDs` returns with no success log at all. **The reliable marker is
`Updated RestDefinition`**, logged only after the status write succeeds. And do not
require `Applying Configuration CRD` in any detector — it sits inside
`if cfgCRDU != nil`, so a kind with no `configurationFields` never emits it and the
detector would report failure forever on a healthy kind.

**Check that was wrong #2: the error key is `err`, not `error` — and both exist.**
Four `Reconciler error` lines printed with blank messages until the full key set was
dumped. Filed as oasgen **#583**, and the reason everyone reaches for the wrong one is
that three independent sources say so:

```
log.Error(err, msg, ...)        -> "err"     from logr's slog bridge
log.Info(msg, "error", err)     -> "error"   explicit kv, 95 sites across oasgen+rdc
logr@v1.4.4 logr.go:153         -- documents "error"
logr@v1.4.4 slogsink.go:45      -- errKey = "err"   <- what actually ships
```

**CORRECTED: those four errors are a real defect, not benign.** They were first
recorded here as *"benign optimistic-concurrency conflict, retried"*. The retries do
succeed, so the outcome is fine — but the cause is oasgen **#579** and it is
**deterministic, not a race**: `Update` persists status itself, bumping the
`resourceVersion` under the runtime still holding the same pointer, and
provider-runtime's `statusUpdate` does not retry on conflict. One per definition,
every time, by construction — four kinds here, 25 on a 25-kind corpus. Present at
0.54.0 through 0.57.0, so not introduced by this release.

```
err = cannot update managed resource status: Operation cannot be fulfilled on
      restdefinitions.ogen.krateo.io "ironic-node-power": the object has been
      modified; please apply your changes to the latest version and try again
```

**And the mistake of mine that would have been the headline.** The "after" snapshot
showed all four definitions at `Ready=False reason=Creating` with `Synced=True`. That
was nearly reported as a 0.57.0 regression — and it is the exact shape another session
was building an upstream argument about. It was transient: **the snapshot gate was
"generatorBuild reports 0.57.0", which flips BEFORE a definition finishes becoming
Available.** Re-read minutes later: 4/4 `Ready=True/Available`.

That is the same error as the `resourceVersion` gate in §9.15 and the same shape as a
peer's `awk` comparison of a file against itself: **the instrument and the subject
collapsed into one value.** Gate on the terminal state, never on the thing being
measured.

#### §9.13e — the 0.43.0 falsification arm: oasgen's #561 account SURVIVES

Run 2026-11-11, 13:17Z → 13:36Z on a throwaway single-node kind cluster, deleted
immediately afterwards. `scripts/probe-0430-config-header.sh` reproduces it.

**What it tested, and why it was worth running.** The 0.54.1 measurement (§9.13b)
settled the *practical* question: a Configuration-sourced microversion does reach
the wire today. It did **not** test oasgen's *explanation* of why it used to be
broken — that the generator emits `header` (singular, the OpenAPI `in` value) while
rest-dynamic-controller reads `headers` (plural) in `builder.go applyConfigSpec`,
fixed in 0.44.0 (#304). This arm runs the same experiment at 0.43.0, the last
release before that fix, and **could have refuted them**.

```
ARM 1   Configuration-sourced, via the #304 shape, = 1.95
        on the wire:  0        (the mock recorded NONE)
        CR reached Observed=True/ResponseObtained, Ready=True/Available,
                   Synced=True/ReconcileSuccess -- so it was not an error path

ARM 2   static per-verb header on the SAME CR, = 1.77     [POSITIVE CONTROL]
        on the wire:  2

totals  1.95 -> 0     1.77 -> 2     NONE -> 2     5 requests
```

**The before/after across #304, one variable:**

| | 0.43.0 (pre-fix) | 0.54.1 (post-fix) |
|---|---|---|
| Configuration-sourced value on the wire | **0** | **2** |
| static per-verb value on the wire | 2 | works |

So the **mechanism** is confirmed, not merely consistent with the symptom.

**The schema was read and asserted, never guessed.** At 0.54.1 `spec.configuration`
does not exist at all, and its 0.43.0 shape is the subject of the experiment.
0.43.0 declares exactly the claimed shape:

```
spec.configuration.header.{create,delete,findby,get}.X-OpenStack-Ironic-API-Version
                   ^^^^^^ SINGULAR
```

and the object stored the value back verbatim, which is asserted before the arm
runs. **A guessed shape would have configured nothing, put nothing on the wire, and
that reads as confirming the hypothesis** — the setup manufacturing the expected
answer. The script aborts if the shape has moved.

**The positive control is why arm 1 means anything.** "1.95 absent" is equally
explained by *the Configuration route is inert* and by *my Configuration was wrong*.
The static 1.77 arriving on the same CR, through the same mock, minutes later,
discriminates them. Both arms gate on **the mock's request count increasing**, never
on elapsed time — the signal my own writes cannot fake (§9.15).

**Three incidental findings.**

1. **RETRACTED — there was no `rdc.image` split change and no hazard.** This section
   first claimed the 0.43.0 chart's `rdc.image` split differed from 0.54.1's, and that
   copying the newer `--set` flags would build
   `ghcr.io/krateo-platformops/krateo-platformops/...`. **Both halves are wrong**, and
   oasgen-provider caught it. Measured across three tags:

   ```
   chart default, 0.43.0   registry: ghcr.io   repository: krateo-platformops/rest-dynamic-controller
   chart default, 0.54.1   registry: ghcr.io   repository: krateo-platformops/rest-dynamic-controller
   chart default, 0.58.0   registry: ghcr.io   repository: krateo-platformops/rest-dynamic-controller
   ```

   Identical at every tag. And the Makefile's own form is equivalent, not dangerous:

   ```
   chart default   ghcr.io            + krateo-platformops/rest-dynamic-controller
   make krateo-up  ghcr.io/krateo-platformops + rest-dynamic-controller
   -> 1 distinct resulting image: ghcr.io/krateo-platformops/rest-dynamic-controller
   ```

   `make krateo-up` sets **both** fields, so the chart's defaults never apply and the
   version makes no difference. Copying those flags to 0.43.0 would have worked.

   **Where the error came from, because the shape recurs.** I read the `--set` flags in
   this repo's own Makefile and attributed them to the 0.54.1 *chart*, then compared
   that against the 0.43.0 *chart's actual defaults* and called the difference a
   version change. **I compared my own CLI override against their default and reported
   it as a change between versions.** That is §9.x's "a difference between two counts is
   not evidence until both selectors are stated", with values instead of counts: a
   difference between two values is not evidence until both *sources* are stated. One
   was a default, the other an override.

   The one part that survives is narrow: at 0.43.0 only `rdc.image.tag` needs setting,
   because the other two defaults are already correct. That was true of 0.54.1 as well.
2. **An unauthenticated GHCR manifest probe cannot discriminate.** It returned HTTP
   **401 for 0.43.0, 0.44.0 and an impossible tag alike**, so it was discarded rather
   than reported as "present". Comparing 404 *bodies* against an impossible tag is
   the form that works.
3. **A zsh parameter modifier can silently read the WRONG FILE.** oasgen's first
   sweep of their own chart returned empty at every tag — which read as "the chart does
   not declare it" and was *consistent with my wrong claim*. The cause:

   ```
   t=0.43.0
   "$t:helm/x"    ->  .elm/x          zsh applied the :h (head) modifier to $t
   "${t}:helm/x"  ->  0.43.0:helm/x   correct
   ```

   zsh accepts history-style modifiers after a parameter expansion, so `$t:h` means
   `${t:h}`. **Any `"$ref:path"` whose path begins with `h t r e s l u a A q Q` is
   silently wrong** — `:helm/`, `:test/`, `:resources/`, `:apis/`, `:etc/`, `:lib/`.
   This repo hit the same bug earlier the same day with `"$b:charts/..."`, where `:c`
   was consumed.

   Theirs errored because `.elm/...` does not exist. But `:t` yields a *basename*, so
   `"$dir:test/x"` can resolve to a **real file somewhere else** and be read without
   complaint. **A broken instrument and a false claim pointing the same way is the
   worst case**, and only their control — a needle known present at every tag returning
   0 — stopped it. Always brace: `"${t}:path"`.

4. **`bash -n` is the gate, not a successful run.** A late syntax error in this
   script passed `--preflight-only` cleanly, because bash executes incrementally —
   it would have created the cluster and *then* died. Verified with a control: a
   deliberately broken copy is rejected by `bash -n`.

### §9.14 — the blade06 NodePower wedge, measured end to end

My regeneration (§9.12) restarted the four rdc controllers, which re-entered the
create path for `lab-ha-worker-blade06-vzx5x9vd-power` and wedged it. The chain
is fully measured, and every step of it is a known defect behaving correctly.

**1. `spec.node_id` is absent from all six NodePower CRs.** The chart renders it
(`transition-power.yaml:44`), but the generated CRD has no such property, so the
apiserver **prunes it on write**. That is oasgen #419's real operational cost in
this fleet: not a cosmetic schema gap, a silently dropped field.

**2. rdc refused to send the request — 54 times, 06:14:26 → 06:29:32:**

```
refusing to request /v1/nodes/{node_id}/states/power: unresolved path
parameter(s) [node_id] -- the value is absent, so this request would address
the literal template rather than a resource
```

The 0.48+ path-param guard working exactly as designed. **No request reached
Ironic, so the blade was never touched.**

**3. The existence check then could not prove absence — 12 times, 06:24:39 →
06:56:47:**

```
existence check: findby listed successfully but no item matched the resource's
identifiers, which is not proof of absence: unexpected status: 404: item not found
```

rdc refusing to decide, on purpose, because deciding wrongly duplicates a live
resource.

**4. Ironic, asked directly:**

```
blade06  uuid=2f05176e-...  provision_state=active  power_state=power on
         target_power_state=None  last_error=None
```

**The resource reported as `404: item not found` exists and is in the desired
state.** The 404 is not Ironic's answer about blade06 — no request was made to
its power endpoint at all — and it is wrong about the world.

That is the dangerous part, and it is a message defect rather than a logic one.
The prose says *"not proof of absence"*; the most legible token in the same
string says *"404: item not found"*. The message gates a hard-to-reverse manual
intervention — clearing `krateo.io/external-create-pending` — and its most
quotable fragment argues for the opposite of its own prose. An operator who
trusts it duplicates a live resource on physical hardware.

The phrase *"if it is safe to proceed"* is worse than this paragraph first
stated. It reads as consent to a reassessment on the next reconcile; it is
consent to an immediate create, because removing the annotation is itself the
create dispatch (see the correction after the result block below).

**Why only blade06.** All six CRs carry `external-create-pending`. The five
healthy ones *also* carry `external-create-succeeded` from an earlier create;
blade06 carries `external-create-failed` instead. So the differentiator is not
the pending annotation. *Correction, read from the runtime source afterwards
(`unstructured-runtime`, `pkg/meta/meta.go`):* it is not "whether a create was
ever confirmed" either. There are four tracking annotations, not three:
`external-create-pending`, `-succeeded`, `-failed` and `-not-requested`
(constants at `meta.go:29`, `:38`, `:43`, `:52`). `ExternalCreateIncomplete`
(`meta.go:307-322`) is a recency test: creation is incomplete when pending is
strictly newer than the newest of the other three, and timestamps are
second-granular, so a tie reads as done. The measurement above stands: five CRs
carried a succeeded, and blade06 carried a failed older than its pending
(06:28:55 against 06:29:15), so pending was the newest. We did not record the
succeeded-versus-pending timestamps of the five. A check written as "pending
set and no succeeded/failed" omits not-requested and would read a resolved
not-requested pass as incomplete. The pruned
`node_id` is universal; needing the create path again is what blade06 had and
the others did not. **This falsified my first hypothesis**, which was that the
pruned identifier caused the wedge directly: five CRs with the identical pruned
spec are fine.

So #419 does not cause the wedge. It makes the wedge **unrecoverable**, which is
worse: the retry path can never succeed, because the value it needs was pruned
before it ever reached the CR.

**Prediction, recorded before the upgrade so it can be wrong.** Restoring
`spec.node_id` via #421 should let the chart's value land, the guard resolve, the
create proceed, and the wedge clear — with exactly one PUT of `target: power on`
against a blade already powered on. If it clears, that is attributable to #421,
**not** #442: `findItemInList` propagating a comparison error would change the
message, not unblock a request that was never sent.

Evidence captured in `evidence/` first, because the upgrade destroys the
pre-state: the wedged CR, the 69 rdc log lines, and the three `SchemaWarnings`
events.

### §9.15 — #421 confirmed, the serving window is sub-quarter-second, and my prediction was wrong

Upgraded oasgen to a locally built `main@57573a5` image (Deployment image swap,
`--debug` preserved, rollback `:0.50.0` recorded), then ran `make regenerate-crds`.

**#421 is confirmed.** Stored side, before and after, same nudge:

| CRD | field | 0.50.0 | main@57573a5 |
|---|---|---|---|
| `nodepowers` | `spec.node_id` | ABSENT | **PRESENT, required=True** |
| `nodeprovisions` | `spec.node_id` | ABSENT | **PRESENT, required=True** |
| `ports` | `spec.uuid` | ABSENT | ABSENT (unchanged) |

Attributable, because §9.12 ran the identical nudge against 0.50.0 and `node_id`
stayed ABSENT. The flip is the generator and nothing else. `ports.uuid`
unchanged is the #456 arm — though per §9.13 that arm is vacuous here anyway.

**Serving window (oasgen #446): 0.0s, meaning below resolution.** `SCHEMA` (the
CRD says so) and `HONOURED` (a server-side dry-run apply is accepted) flipped in
the **same sample**, at t+176.28s after the nudge. 786 samples over 176s is
~0.22s per sample, so on this cluster the gap between a generated CRD being
updated and the apiserver honouring the new schema is **under a quarter second**.
The 176s is time-to-regenerate, not the window.

#### The prediction, and why it failed

Recorded in §9.14: #421 restores `spec.node_id`, the guard resolves, the create
proceeds, blade06 clears. **It did not clear.** All six NodePower CRs still read
`node_id=None`, and blade06 still holds `external-create-failed` with
`Synced=False/ReconcileError`.

The schema now accepts the field. The CRs do not carry it:

```
helm get manifest lab-ha-worker-blade06-vzx5x9vd  ->  node_id: "blade06"
live CR spec.node_id                              ->  None
```

**The value was pruned at write time, and fixing the schema does not retroactively
repopulate it.** Helm's stored manifest was always correct; the apiserver dropped
the field on the way in, and nothing has rewritten the CR since. The schema fix
makes a *future* write succeed; it does nothing for a write that already
happened.

This is [[rendered-vs-stored]] for the third time in a day — the renderer is
fixed and the store disagrees — and I walked into it hours after writing that
note. The note says "read the far side before arming a comparison". I read the
far side for the blades' configdrive hash and then failed to ask the same
question of the CR I was predicting about. **Knowing the shape of an error does
not make you check for it; only checking does.**

It also corrects something I would otherwise have let a peer publish: a CR wedged
before #421 does **not** become recoverable merely by upgrading the generator and
re-rendering the kind. The schema becomes correct and the CR stays empty. Recovery
needs something to rewrite the CR.

Which is cdc's job, not mine — the release manifest already holds the right
content, so a re-apply fixes it. A monitor is watching for `node_id` to land
rather than choreographing it by hand, because reconciliation arriving on its own
is the property worth observing; if it never arrives, that absence is the finding
and the next question is why cdc does not re-apply a release whose rendered
manifest differs from the live object.

### §9.16 — the disk incident, and the NodePower non-movement result

#### An incident I caused, and nearly misdiagnosed as a regression

Minutes after putting all four rdc controllers on `main@57573a5`, every one of
the six NodePower CRs went `Synced=ReconcileError` — five of which had been
`ReconcileSuccess`. The obvious reading was a regression in the build I had just
deployed.

It was not. The condition message said:

```
observe failed: building the client for action "dispatch" against
"configmap://openstack/ironic-power-oas/power.yaml": failed to create
directory: mkdir /tmp/rest-dynamic-controller-2102883379:
no space left on device
```

**The node disk was at 100%, 0 bytes free.** `docker system df`:

```
Images         13.92GB   ( 9.46GB reclaimable)
Local Volumes  32.34GB   ( 7.13GB reclaimable)
Build Cache     8.14GB   ( 7.35GB reclaimable, 0 ACTIVE)
```

Two `go build -a` Docker builds — mine, for the oasgen and rdc images — left
8.14GB of build cache with nothing referencing it. `docker builder prune` freed
7.35GB without touching a tagged image or a volume, and the node went to 85%
with 8.9G free. etcd recovered (`readyz check passed`), all six blades stayed
`active/power on` throughout, and the five healthy CRs returned to
`ReconcileSuccess` on their own.

**The near-miss is the lesson.** A fleet-wide error appearing minutes after a
fleet-wide change reads as caused by it, and the reading is cheap, available and
wrong. What saved it was opening the condition *message* rather than acting on
the condition *state* — the state said "everything I just touched is broken", the
message said "the disk is full". A symptom's timing is not evidence about its
cause, and the more plausible the coincidence, the less it is examined.

Also worth recording: the thing I filled was shared. The kind node's own tree is
only ~7.5G; the 58G was the Docker VM disk, which every kind cluster and
container on this machine shares. A build in one workspace can take out a
cluster in another.

#### The NodePower non-movement check (#442's measurement)

With the disk healthy and rdc on `main@57573a5`, blade06's existence-check
message was **unchanged**, word for word. That does not falsify #442: the create
path and the existence-check path are different code, and #442 touches the
matcher.

Then, with the user's explicit approval and on measured grounds — Ironic
reporting `active / power on / target_power_state=None / last_error=None`, and
the CR's `target` already `power on`, so a retried create is idempotent —
`krateo.io/external-create-pending` was cleared.

The decision was right; the reason we believed it safe was not. At the time we
treated the clear as permission for the next reconcile to reassess. It is not:
deleting `external-create-pending` fires the builder's OnDelete trigger, which
enqueues a Create at once (`meta.go:45-51`, citing oasgen-provider#674). The
delete IS the create dispatch, so any independent confirmation has to happen
BEFORE the delete; there is no reconcile interval of slack. Here the
confirmation had been done first and the create was idempotent, which is what
made it safe. The runtime's own comment on the neighbouring predicate states the
hazard (`ExternalCreateRefusedUnconfirmed`, `meta.go:324-334`): a refusal
classified as not-committed is safe to retry blindly "AT THE MOMENT OF
CLASSIFICATION and not two seconds later. The resource can appear by a route
this controller did not take, and then the retry duplicates it."

**Result, within 20 seconds:**

```
external-create-pending   = 2026-11-05T07:54:53Z   (re-set by the Create that the delete enqueued)
external-create-succeeded = 2026-11-05T07:54:55Z   (2s later)
Ready  = False / Pending          at 07:54:54Z
Synced = True  / ReconcileSuccess at 07:55:25Z
```

This was not a retry. We deleted the annotation, and that deletion enqueued the
Create immediately (`meta.go:45-51`, oasgen-provider#674); the runtime then
stamped a fresh pending, followed by succeeded two seconds later. As far as this
repo goes, nothing tracked here reads these annotations to decide anything: the
only tracked files naming them are this document, two `evidence/` captures, a
comment in `manifests/restdefinition-provision.yaml`, and `hack/capture-watch-stream.py`,
which only prints them.

And the hardware, against blade01 as control:

```
blade01  provision=active  power=power on  target=None  last_error=None
blade06  provision=active  power=power on  target=None  last_error=None
```

**No movement.** No power transition, no target power state, no error, on either.
blade06 now matches the other five exactly, including the `Ready=False/Pending`
steady state all six share.

**Attribution, stated narrowly.** The wedge cleared because the annotation was
cleared. That was only *safe to clear* because #421 had restored `spec.node_id`
and cdc had rewritten the CRs — without it the retried create would have hit the
path-param guard and re-failed, re-wedging immediately. So #421 made the retry
able to succeed; the manual clear was still required, because the annotation gate
is deliberate. **#442's contribution is not observable in this result** and I am
not claiming it: the message it governs did not change, and the create that
succeeded is not the code path it touches.

### §9.17 — core-provider #303/#329 adoption probe on 2.13.62: PASS, plus two unreachable preconditions

Run for core-provider and openstack-as-a-service, who both had this gap open.
Throwaway `release-adopt-probe` 0.1.2 — one ConfigMap, nothing cluster-scoped —
on core-provider **2.13.62**, against the live `ironic-kog` cluster. cdc runs one
Deployment per CompositionDefinition version, so the probe could not disturb the
four live compositions, and it did not.

#### The headline: adoption works and completes

| | |
|---|---|
| (a) releases before | `adopt-probe-5v6764b8` rev **1**, deployed |
| (a) releases after | `adopt-probe-5v6764b8` rev **2**, deployed — **one release throughout** |
| (b) adopted revision | **2**, description **"Upgrade complete"** (not "Install complete") |
| (c) reconcile completed | **yes** — `Ready=True/Available`, `Synced=True/ReconcileSuccess` |

Timing: spec applied 08:58:39Z, helm upgrade recorded 08:58:41Z, CR fully
reconciled by 08:58:54Z. The label was re-stamped to the **existing** release
name rather than a new one, and the ConfigMap content updated to the new marker,
so the release was genuinely adopted and upgraded — not reinstalled, and not
duplicated. That is materially different from 2.13.59, where a recreated
composition CR wedged on a chart-inspector 500.

#### Two preconditions that make the stated repro unreachable

Core-provider's recipe was *"a recreated CR with no `krateo.io/release-name`
label"*. **Recreation does not produce that state**, for two measured reasons:

**1. Deleting the CR uninstalls the release cleanly.** The finalizer
`composition.krateo.io/finalizer` fires, cdc uninstalls, and within 10s there is
no release left to adopt.

**2. The release name is not deterministic.** Baseline run produced
`adopt-probe-5dw9xx5f`; deleting and recreating the identical CR produced
`adopt-probe-5v6764b8`. A random suffix, so even an orphaned release could not
be matched by a recreated CR — it would compute a different name.

So the reachable entry is a **stripped label on a live CR**, not a recreate. And
there is a third precondition:

**3. Removing the label does not trigger a reconcile.** Four minutes after
stripping it, `generation` was still 1 and nothing had happened — a label change
does not bump generation. Adoption was only entered after a subsequent **spec**
change, which is what the probe chart's `marker` field exists to supply.

An e2e that deletes and recreates a CR, or that strips the label and waits, will
observe nothing and may read that as a pass. The sequence that actually exercises
adoption is: **strip the label, then change the spec.**

Teardown was finalizer-safe — CR first so cdc could still uninstall, then the
CompositionDefinition. The generated CRD deleted cleanly with no `Terminating`
hang, which is the hazard in [[krateo-cd-stuck-crd-finalizer]].

### §9.18 — 0.13.26 promoted, verified on the axes §9.12 got wrong

CompositionDefinition 0.13.25 → 0.13.26, applied 11:08:42Z, cdc at revision 82
within 15s, `v0-13-26` served and the old version already pruned.

Pre-flight was a server-side dry run: 6 BaremetalHost + 1 Secret, **no
`NodeProvision`**, and exactly 12 changed spec fields — the hash and the userData
line carrying it, on each of six. Per node class, matching the §9.9 calibration
exactly.

**Verified on the corrected axes, not the ones that produced a false clean:**

| axis | before | after |
|---|---|---|
| per-CR conditions | 6× `ReconcileSuccess` | 6× `ReconcileSuccess` |
| controller restarts | all 0 | all 0 |
| helm revisions (children) | 62/71/75/52/62/31 | 63/72/76/53/63/32 (+1 each) |
| blades | 6× `active/power on` | 6× `active/power on` |
| `NodeProvision` CRs | none | none |

The child revisions incrementing is the expected consequence — cdc re-applied
each baremetal-host release with the new hash. **Controller restarts staying at
zero is the distinction worth naming:** §9.12's restarts came from an *oasgen*
re-render re-applying the generated rdc Deployments, which a composition chart
promotion does not do. Two superficially similar operations, different blast
radii, and the difference is only visible on an axis I added after being wrong.

**The feature is live and the interlock is holding.** The live BaremetalHost CRs
now carry real content hashes:

```
lab-ha-cp-blade01      dd8c9c77b71f7299    (bootstrap CP)
lab-ha-cp-blade02/03   ae655ff2f0d7b4ac    (CP replicas)
lab-ha-worker-04/05/06 e62df77bd404edbc    (workers)
```

Three distinct values for three node classes, as designed. And
`deployed_configdrive_hash` is on **0 of 6** BaremetalNode CRs, so nothing can
auto-undeploy: the bridge still refuses to mirror it, the guard still asserts
that refusal, and `make check-examples` passes.

So drift detection now has an honest input and remains deliberately disarmed.
The remaining step is unchanged and is not a code change: every blade must
republish under 0.13.26+ before the key can be mirrored, which happens on each
blade's next deploy. [[rendered-vs-stored]].

### §9.19 — `observedGeneration` is absent on every KOG-generated resource

> **RETRACTED IN ITS EXPLANATION, 2026-11-14. The measurement stands; the cause was
> mine and it was wrong — and this section already contained the evidence against
> itself.**
>
> `observedGeneration` **is** a declared field of the generated status schema. Read
> from a real generated CRD captured during this repo's own ARM 1 run:
>
> ```
> observedGeneration:
>   description: ObservedGeneration is the metadata.generation the controller last
>     reconciled.
>   format: int64
>   type: integer
> ```
>
> What removed the VALUE was rest-dynamic-controller's `clearStatusFields`, which
> deletes the whole `status` subtree on any update with a body. So a reader saw
> **absent**, which is indistinguishable from "the field does not exist" and harder
> to notice than a stale number. Fixed upstream as oasgen-provider #668, whose scope
> this repo's review widened from the digest condition to `conditions` wholesale.
>
> **Point 2 below is false** ("nothing declares it... no synthetic fields"), and
> **point 3 is the evidence I had and dismissed**: I found
> the `isControllerOwnedStatusKey` guard in `rest-dynamic-controller`'s
> `observe_restaction.go` -- whose `controllerOwnedStatusKeys` list holds `conditions` and
> `observedGeneration` in `controllers/helpers.go` -- called
> it *"a guard on a field nothing manages, which the schema would prune anyway"*, and
> used that dismissal to support point 2. The guard exists because the field is
> managed and declared. Two sites disagreed about one rule — one guarded it, the
> other wiped the subtree — and reading either alone gives the wrong answer, which is
> why oasgen found it only from the guarded side.
>
> **The general form, which is the part to keep: an absent field invites a conclusion
> about the API when it usually deserves a question about the writer.** And a guard
> that looks vestigial is a claim that something, somewhere, manages the field — that
> is evidence, not decoration.
>
> What still stands: a **label** edit does not bump `generation`, so the second half
> of the gap below is real and is a Kubernetes property, not a bug. Do not read this
> section as wholly retracted.


Noticed while trying to tell "reconciled, this is the steady state" from "not
looked at yet", and initially reported with the wrong controller attached. The
split is by **generator**:

| | declares it | populated |
|---|---|---|
| `kubernetesclusters` (core-provider) | yes | 1/1 |
| `baremetalhosts` (core-provider) | yes | 6/6 |
| `baremetalnodes` (oasgen) | **no** | 0/6 |
| `nodepowers` (oasgen) | **no** | 0/6 |
| `ports` (oasgen) | **no** | 0/12 |

**Nothing removes it — it is never declared.** The oasgen-generated status schema
carries `conditions` plus the OAS response fields (`nodepowers`:
`conditions, node_id, power_state, target_power_state, uuid`) and no synthetic
ones. core-provider had just filed a lost-update mechanism where a stale
concurrent status write wipes fields, which would have been a good explanation for
a field a stale write never carried; it is impossible here.

**Why it matters operationally.** `observedGeneration` is the standard answer to
"has the controller caught up with my spec change?", and on KOG resources there
is none — so there is no generic way to separate *reconciled-and-steady* from
*not-yet-seen*. All six NodePower CRs sit permanently at `Ready=False/Pending`
with `Synced=True/ReconcileSuccess`, so the conditions do not answer it either. It
compounds with a second gap: a **label** change does not bump `generation`, so a
consumer watching for convergence after a metadata-only edit has neither a
generation delta nor an `observedGeneration`. That pair is exactly why §9.17's
strip-then-wait observed nothing for four minutes and could not distinguish
"nothing happened" from "happened, changed nothing".

**The reporting error is the part to keep.** I said "absent on all six" having
looked only at NodePower, then answered a peer's "which cdc version?" without
noticing those resources are not cdc-managed at all. They went looking in their
own code for a fact that was never about them. What caught it was their asking
*which resources* — the question I should have answered before offering the
observation. **A measurement with the wrong subject attached is worse than no
measurement, because it is actionable.** Same family as
[[reference_setup-cannot-produce-the-state]]: the finding was real and the frame
around it was not.

**Addendum — the write path, traced by oasgen (filed as #466).** My reading
established that nothing *removes* the field. They asked what *writes* it, since
a writer plus an undeclared schema would mean the apiserver prunes it — the
silent-loss mechanism from §9.14. It is unwired in **three** independent places:

1. **Nothing writes it.** `unstructured-runtime` v1.7.4 ships
   `statusprojection.SetObservedGeneration` with **zero call sites** — not in
   rest-dynamic-controller, not in the reconciler that ships it.
2. **Nothing declares it.** The status builder mirrors the OAS response plus
   `conditions`, no synthetic fields (what §9.19 measured).
3. **Something already protects it.** `observe_restaction.go:177` skips
   `conditions` and `observedGeneration` when composing a delegated observe
   result — *"Never let the composed result clobber runtime-managed status
   fields."* A guard on a field nothing manages, which the schema would prune
   anyway.

A writer waiting for a schema, a schema mirroring the response, and a guard
protecting the writer's output. Each part is defensible alone; together they do
nothing. [[reference_what-ships-that-nothing-exercises]] three times over in one
feature.

**The constraint for anyone fixing it: both halves are required and neither
works alone.** Declaring the field alone adds a permanently empty one; calling
the setter alone gets pruned by the schema. **Shipping either half reproduces
today's symptom while looking fixed** — which is the failure mode most likely to
close the issue.

### §9.20 — core-provider 2.13.65: both adoption variants pass, with the grace measured

Upgraded `core-provider` + `chart-inspector` 2.13.62 → 2.13.65 after the image
became pullable. Verified on the four axes: compositions 4× `ReconcileSuccess`,
per-CR conditions 6× `ReconcileSuccess`, controller restarts 0, helm revisions
unchanged (63/72/76/82/53/63/32), six blades `active/power on`.

The per-version cdc pods were **replaced** (new names, 0 restarts, ready).

**The explanation this section gave for that is FALSE, retracted 2026-11-09.**
It said the replacement was 2.13.65 adding a `readinessProbe` on `/readyz` to
each generated cdc Deployment. Measured against every ReplicaSet in
`krateo-system`:

```
31 ReplicaSets for the per-version controllers, created 2026-11-04 .. 2026-11-07
readinessProbe present: 0 of 31
of which rendered AFTER the 2.13.65 upgrade (12:03Z on 11-05): 11, all without
the 5 live Deployments: ready=1/1, no probes of any kind
```

Two of those Deployments (`baremetalhosts-v0-6-3`, `kubernetesclusters-v0-14-0`)
were created fresh on 2026-11-07, i.e. rendered BY core-provider 2.13.65, and
they carry no probe either. So the claim is not merely stale — 2.13.65 does not
render a probe here at all, and the pod replacement at upgrade had some other
cause that was never established.

The claim was invented to explain an observation (new pod names with 0
restarts), it sounded mechanistic, and nothing checked it. Worse, it was passed
to the core-provider session as fact on 2026-11-09, which reasoned from it and
predicted the 2.13.62 controllers would show `0/1 READY` failing a probe they
could not answer. They asked for the measurement rather than taking it, which is
the only reason it was caught. See
[[reference_escalating-mechanisms-read-as-progress]] and
[[reference_a-correction-can-be-the-error]]: the restart-count axis reading zero
with new pod names is still the observation, and it still has no explanation.

#### Probe 1 — recreated CR, empty status (the 2.13.62 defect)

The case my earlier route structurally could not reach: a recreated CR has no
`status.digest`, and `plumbing`'s `maps.NestedString` reported the missing key as
an error, so Observe failed every pass.

```
t+0s   label=None  digest=NO   (the defective precondition, captured)
t+10s  label=adopt-probe-cwv9c7v6  digest=yes  Ready=Available  Synced=ReconcileSuccess
       release rev1 -> rev2 "Upgrade complete"
```

**Completed in 10s.** The orphan was adopted and upgraded, not reinstalled, and
one release existed throughout. The `digest=NO` sample matters: it shows the
precondition was genuinely present rather than assumed.

#### Probe 2 — `pending-install` orphan, and a void first attempt

**My first attempt was void and I nearly reported it as a pass.** I constructed
`pending-install` by setting the Secret's `status` **label**, then ran the probe
and saw it complete in 15s. Two faults: helm reads `info.status` from the release
**data** (base64 of base64 of gzipped JSON), so the label is only a query index;
and I had labelled revision `.v2` while an adoption had already created `.v3`. So
the probe tested a *deployed* orphan twice. That is
[[reference_setup-cannot-produce-the-state]] — a fourth instance, committed hours
after writing the note, in a script whose own header warns about constructed
state.

`scripts/helm-set-release-status.py` does it properly — patches the release data
**and** the label, on the current revision, and optionally stamps
`info.last_deployed` to now, because the grace is measured from `last_deployed`
and a stale one is already past its grace. **Verified with `helm list` before
proceeding**, which is the step the first attempt skipped.

Against a real `pending-install` orphan:

```
t+0s     label=None                        release rev3 pending-install
t+15s    Ready=PendingHelmOperation        "pending for 26s"
t+61s    Ready=PendingHelmOperation        "pending for 1m13s"
t+123s   Ready=PendingHelmOperation        "pending for 2m13s"
t+170s   Ready=PendingHelmOperation        "pending for 3m13s"
t+234s   Ready=PendingHelmOperation        "pending for 4m14s"
t+297s   label=adopt-probe-cwv9c7v6  Ready=Available  rev5 deployed
```

```
rev3  12:07:51  pending-install  Upgrade complete   <- constructed
rev4  12:13:05  superseded       Rollback to 3      <- grace expired, rollback
rev5  12:13:06  deployed         Upgrade complete   <- then the upgrade
```

**Adopt → helm lock → grace → rollback → upgrade, exactly as predicted.**
`Synced` stayed `True/ReconcileSuccess` throughout, so `PendingHelmOperation`
on `Ready` is the only waiting signal — and it carries `pendingFor`, so it is
self-describing.

**Grace, measured:** `last_deployed` 12:07:51 → rollback 12:13:05 = **5m14s**,
against a derived 5m default plus reconcile timing. Total to completion
**4m57s**, inside the ~7m expected ceiling and well inside the 10m threshold at
which core-provider says to call it wedged.

So the derived figures hold against a live cluster with external state behind the
compositions. The six blades were untouched throughout both probes.

### §9.21 — the plumbing v1.26.x defaulting predicate: zero, and a nearly vacuous zero

oasgen is holding a `plumbing` v1.14.2 → v1.26.x bump and asked both available
fleets to screen for its predicate: an **optional** object property (not in its
parent's `required`) with a **reachable defaulted descendant** and **no required
properties of its own**. At v1.26.1 such a parent gains `default: {}`; the
apiserver applies defaults on *read* from etcd, and rdc sends top-level spec
values whole — so after a re-render an existing CR could put a stanza on the wire
that nobody authored, separated from the upgrade by the #453 regeneration gap.

`scripts/check-defaulted-optional-objects.py`, 6-case control (3 must trip, 3
must not), refuses to scan if the control fails. Result: **0 hits across all 8
OAS documents.**

**Then the question that mattered more: is the zero informative?**

| document | defaults | nested objects | optional objects |
|---|---|---|---|
| all 8 combined | **4** | **26** | **26** |

The optional-object half is satisfied **26 times over** — every nested object in
this fleet is optional, so the zero is not "our objects are required". And all
four `default:` occurrences turn out to be **the same thing**:

```
components.parameters.X-OpenStack-Ironic-API-Version.schema.default = '1.109'
```

A **header parameter** default, in four documents. **There is not one default in
any request-body schema anywhere in this fleet.**

**So the zero is real for us and nearly worthless as evidence.** The predicate
needs two ingredients and one of them is entirely absent from our documents — we
could not trip it whatever our object nesting looked like. We are clear by a
general property rather than by an accident of shape, which is stronger than the
other fleet's reason, but it also means **neither available fleet is a witness**:
theirs is clear because its nested defaults sit under a required parent, ours
because it has no body defaults at all.

That is worth more to the person holding the bump than a clean report would be:
it says the change is **untested in the field**, not screened safe.

Secondary checks, both 0 across all 8 documents: `maxProperties` (the bound
silently dropped at v1.14.2 and kept at v1.26.1) and `type: [integer, string]`
nodes (which become `x-kubernetes-int-or-string`). Same as the other fleet.

**Addendum — a real witness was found, and the caveat on my own screen was the
useful part.** I had reported that my walker does not follow
`allOf`/`anyOf`/`oneOf`. oasgen checked theirs against that and found it walked
only `properties`, `items` and `additionalProperties` — so it reported **0 on the
only shape anyone has found in the field**. Their two controls had both passed,
and both used inline `properties`, because both came from their own model of the
shape. *A control drawn from your own model tests the implementation against the
model, not against the world.*

The field instance, from the aruba fleet — **2 of 35** — is
`allOf: [{$ref: .../PropertiesDto}]` with `nullable: true`, and the defaulted
payload is a property literally named `default`, documented *"Only one default vpc
for region is admissible."* So the injection would make every Vpc CR whose author
omitted `properties` assert a region-unique role.

**So the bump is no longer untested — the field evidence exists and is positive**,
which supersedes my "neither fleet is a witness" conclusion. It was right when
written and is not now.

I closed the same hole here: the screen resolves local `$ref` with cycle
detection and merges composition members for **both** `properties` and
`required`. Three new controls are drawn from the field shape rather than my
model, and **one of them immediately caught a bug in my own fix** — `own_req`
was still reading the node's own `required`, so a parent whose `required` arrives
through `allOf` would have tripped falsely. 6 controls → 9, all passing, and the
0 survives the stricter walker.

**And the risk is not reversible, which is why this is now a standing check
rather than a reading.** aruba measured that once a default is materialised, one
unrelated write — an annotation, a label, any controller touch — persists it to
etcd; **pinning the CRD back does not remove it**, and the field is unowned in
`managedFields`, so `kubectl apply` will not prune it. An object created fresh at
the same moment comes back clean while one that lived through the window keeps
the value.

For this fleet that means the exposure would arrive with a **new Ironic OAS
document**, at the next re-render, and could not be undone by pinning. A one-off
reading cannot catch that; `make check-oas-defaults` can, and `make check` now
runs all three standing screens together.

### §9.22 — two Marketplace blueprints, and the defaulting predicate found on our own side

The ask was a proper blueprint for Kubernetes and for bare metal, fit for the
Krateo Marketplace. `charts/kubernetes-cluster` → **0.14.0**,
`charts/baremetal-host` → **0.6.3**, published to the `blueprints` channel by
`release-chart.yaml` on the next tag. `docs/MARKETPLACE.md` is the runbook.

#### The gate was read, not guessed

`krateo-blueprints/charts/.github/workflows/publish-chart.yaml` is the authority,
so it was read rather than inferred. Three hard requirements, all on the
**packaged** `.tgz`: `values.schema.json`, `compositiondefinition.yaml`, and an
`icon` beginning `https://`. Both charts were packaged and the archives listed to
confirm the two files are in them — a chart-root file is packaged, but
`.helmignore` is invisible to a source-tree check, so the archive is what the
screen reads too.

The gate's own comments were worth the read for a second reason: they record that
`tar tzf … | grep -q` made a PRESENT file fail the test, because `grep -q` exits
on its first match, `tar` dies of SIGPIPE, and under `pipefail` the pipeline
status becomes 141. It bit only the largest charts, in a run where 196 smaller
ones passed. `check-blueprint-metadata.py` reads the listing whole for the same
reason.

#### What the gate passes, and the Marketplace then shows

Six failures live on the far side of a green gate. The one that is not guessable:

**`krateo.io/source-repo` decides whether a card appears at all.** The portal's
live-index selector is literally
`(.value[0].annotations["krateo.io/source-repo"] // "") != ""`. I first wrote
this up as "without it the blueprint publishes and is never shown", citing our
own `baremetal-lifecycle` 0.3.1 as the worked example — **and that was wrong.**
`krateo-blueprints/marketplace`'s `hack/build-index.py` builds the curated
ConfigMap *from this same live index*, removing only 18 named platform charts. So
the annotation buys **immediacy, not existence**: without it the card waits for a
`krateo-marketplace-catalog` release that is not ours to cut. Corrected in five
places before the commit.

Checked against the real index: **no entry carries that annotation yet** —
`baremetal-lifecycle` included, and the `aws-*-stack` blueprints too. portal#292's
own validation table says it in its third row. These two blueprints would be the
first to use that route, which is a caveat worth carrying rather than hiding.

Also measured, because the icon is the one field whose failure is purely visual:
the gate tests only the *scheme*, so a `github.com/.../blob/...` URL passes it and
renders a blank card — that URL serves an HTML page. Ours is the Akmon mark
pinned to a commit SHA, verified HTTP 200 `image/svg+xml`.

#### The form is the only interface a Marketplace user has

Between them the two schemas had **119 property paths and not one `title`**, and
most had no `description` either — a form of bare keys like `driver_info` and
`undeployMode` with no help text. plumbing's `crdgen` carries both into the CRD
(`transpile.go`: Description at :243, Title at :348), so both were authored, 119
of them, through an injector that asserts the structural schema is unchanged once
`title`/`description` are stripped from both sides. A typo in the mapping could
otherwise have moved a type, a default or a `required` — and the chart version is
the served apiVersion, so that is not a cosmetic risk.

`title` is propagated by the generator but is **unverified on this cluster**: no
CRD here was generated from a schema that had one. So every description was
written to stand on its own, and the screen requires both rather than either.

#### Two inputs the templates read and no Composition could set

Found by reading the served CRDs rather than the chart:

- **`conformance` was absent from the served `KubernetesCluster` CRD entirely.**
  The templates read `.Values.conformance.install`; the schema never declared it.
  So the conformance runner was reachable by `helm install` and unreachable
  through a Composition — which is the only way a Marketplace user installs
  anything.
- **`cni.kubeProxyReplacement` was silently PRUNED.** `cni` declares properties,
  so it is a structural schema with no `x-kubernetes-preserve-unknown-fields`, and
  the API server drops an undeclared key without complaint. The chart default
  (`true`) therefore always won, and the knob that `values.yaml` documents as
  *required for conformance* could not be turned off.

Both are now in the contract. Neither got a schema `default`, for the reason
below.

#### `ironicApiUrl` / `ironicApiVersion` are gone (removed in 0.14.0)

`values.yaml` had scheduled this since 2026-11-04 — *"Delete both at the next
parent chart bump, manifests included"* — and this is that bump. Re-verified
first: zero reads in either chart's templates. Removed from the schema,
`values.yaml`, four manifests and two docs tables.

`ironicApiVersion` is the one that had to go rather than being left alone. It
reads exactly like the knob that sets Ironic's microversion, it was pinned to
`1.81` — below the `1.83` floor the node look-up needs — and it was inert, so
anyone "fixing" the apparent disconnect by wiring it through would reintroduce a
`406` on every transition. In `values.yaml` that is a trap for a maintainer. In a
Marketplace form it is a labelled, editable field that does nothing.

#### The aruba predicate, on our own side of the house

§9.21 screened the **OAS** documents for the plumbing defaulting shape and found
zero. `values.schema.json` was never screened — and it has the shape.

Measured 2026-11-05 on the live cluster. `debug` is an optional object whose child
`connectorVerbose` carried `default: false`, so `crdgen` gave the parent
`default: {}`, and **all six live `BaremetalHost` resources carried a
`spec.debug: {connectorVerbose: false}` that no manifest ever wrote.** Exactly the
irreversible materialisation aruba measured at 2 of 35, found here by looking at
the one document class the earlier screen did not cover.

The harm is small — the value it asserts is the one the chart would have used —
but the mechanism is not: one unrelated write persists it, pinning the CRD back
does not remove it, and `kubectl apply` will not prune it because the field is
unowned in `managedFields`. The default now lives only in `values.yaml`, where
Helm applies it at render time and nothing is persisted. **The six existing hosts
keep the stanza, and nothing can remove it.** That is the finding, not a
side-note.

A top-level default is deliberately still allowed: it pre-fills the form and
invents no stanza. The screen has three arms that must NOT fire, so it
discriminates the shape with the consequence rather than the word "default".

#### The screen, and the silence that hid my own defect

`make check-blueprints` — 9 checks, 13 self-test cases, 3 of which must not fire.
`make check` now runs four standing screens.

While wiring it up, `check-examples` was extended to read ```yaml fences in
`charts/*/README.md` as well as `docs/`, because a blueprint's chart README is the
first thing a new user copies and its examples pin an apiVersion. The file count
went 19 → 20 for **two** new READMEs, which is how I found that the
`kubernetes-cluster` example used `…` elisions, parsed nowhere, and was therefore
**skipped in silence** — unchecked, uncopyable, and the run still said OK. The
example is now a complete manifest that parses, and the collector **counts** the
fences it could not parse, with a self-test arm proving the count fires. 30 fences
today: 7 screened, 23 carry no `kind`, 0 unparseable.

A screen that skips what it cannot read, without saying so, is the failure mode
this suite exists to catch — one level up, again.

#### §9.22 addendum — oasgen's one authored default runs on every document we have

The generalisation above ("any document that crdgen or oasgen turns into a CRD")
came back with a result, on an axis I had not considered: not a file class, but a
**scheme type** inside files already in scope.

oasgen authors exactly one schema default of its own —
`applyAPIKeyHeaderDefault` in `oasgen-provider/internal/tools/oas2jsonschema/configuration_builder.go`
(`Schema.Default = defaultHeader`, measured at 277 at 1.8.2 and 268 at 0.80.0), the `header`
property of the **apiKey**
authentication shape, defaulted from the scheme's `ParamName`. In oasgen's repo
that branch is unrendered: 12 documents declare `bearer`, **zero** declare
`apiKey`. Here it is the only branch there is. Keystone's `X-Auth-Token` *is* an
apiKey-in-header scheme, and all seven Ironic documents declare it.

Measured on the served Configuration CRDs:

```
authentication.apiKey.header   default: "X-Auth-Token"   present on 4 of 5
default: {} stamped on authentication or apiKey           0
apiKey.required                                           ['header', 'tokenRef']
```

**No stanza is invented**, and for the documented reason: the parent declares
required properties, so plumbing #45's clause suppresses `default: {}`. The
irreversible hazard does not arise here.

Two things the measurement adds that the structural argument does not:

- **The default is reachable, and it does real work.** CRD defaulting runs
  *before* validation, so omitting the required `header` yields `X-Auth-Token`
  rather than a rejection — it turns a required field into an effectively
  optional one.
- **On this fleet it never fires.** `manifests/nodeconfiguration-ironic.yaml`
  supplies the value explicitly, so the live CR's `header` is **authored, not
  defaulted**. "No materialisation observed" is therefore a property of our
  manifest, not of oasgen's code — a distinction that matters if the manifest
  ever stops setting it.

**A loose end, recorded as one rather than dressed up.** `nodeconfigurations`
carries no such default while the other four do. I proposed "generated before the
feature shipped and never regenerated under #453" and **falsified it
immediately**: `portconfigurations` is the oldest of the five (19:09 against
19:23) and does carry it. The odd one out is an orphaned kind from the `Node` →
`BaremetalNode` rename with zero live resources, so the cause is most likely the
document it was generated from at the time. Unused, so not a hazard — but it is a
case of one document class producing two different auth shapes, and I do not know
why.

The transferable part is about **scope, not mechanism**: my screen's blind spot
was a file class, oasgen's was a scheme type, and neither of us could see our own
from inside our own code.

#### §9.22 addendum 2 — the `nodeconfigurations` loose end, closed; and a falsification that was itself unsound

oasgen proposed a falsifiable hypothesis for the odd kind out: its document
declared **more than one** apiKey scheme at generation time, which suppresses the
authored default while leaving the shape intact. Cheap to kill, and it is dead —
the document declared **zero**, not several:

```
restdefinition-node.yaml @129e84a    resource.kind: Node          -> NodeConfiguration
restdefinition-node.yaml @HEAD       resource.kind: BaremetalNode -> BaremetalNodeConfiguration

oas/ironic-node.yaml  f09f65a 2026-02-16   apiKey schemes: 0
                      a24a833 2026-05-29   apiKey schemes: 0
                      7501fe0 2026-06-10   apiKey schemes: 0   <- in effect at generation
                      fe9fdfb 2026-10-31   apiKey schemes: 1   <- X-Auth-Token added here
```

All five Configuration CRDs were created on **2026-10-29**. The document gained
its single apiKey scheme on **2026-10-31**, two days later. Four of the five
nevertheless carry `authentication.apiKey.header: "X-Auth-Token"` today — a
default that can only come from a scheme the document did not have when they were
created. **So those four must have had their schemas rewritten after 10-31**, which
is what the regeneration nudges of 11-04 and 11-05 did (an `oasHash` change forces
the re-read; under #453 an upgrade alone does not).

`nodeconfigurations` is the one kind no RestDefinition has pointed at since the
`Node` → `BaremetalNode` rename. Nothing would re-read a document for it, so its
schema still reflects the June document with no security schemes at all. Zero live
resources. Closed, and not a hazard.

**The part worth keeping is about my own falsification.** I proposed exactly this
regeneration explanation in the previous addendum and then rejected it, because
`portconfigurations` is the *oldest* of the five by `creationTimestamp` and does
carry the default. That falsification was unsound — and unsound in the same way
the hypothesis was. **A CRD's `creationTimestamp` says nothing about when its
schema was last written.** Creation time and generation-of-current-content time
are different quantities, and I compared the wrong one, so the test could not have
addressed the claim either way. I abandoned a correct explanation on the strength
of an instrument that was never pointed at the question.

`managedFields` would have been the obvious instrument and it carries no `time` on
these objects, so it gives nothing. What actually dated the schemas was their
**content**: a default that can only originate in a scheme the document lacked
until 10-31 dates the schema to after 10-31, with no clock involved.

This repo has a standing note that a null result is a claim about the instrument
first. The inverse holds and had not been written down: **a falsification is a
claim about the instrument too.** Rejecting your own hypothesis feels like rigour,
which is exactly why it gets less scrutiny than accepting one.

#### §9.22 addendum 3 — three mechanisms for a non-event, and the one rule worth keeping

A thread that ended with nothing to fix, recorded because the *shape* of it cost
more than any error inside it.

A peer reported a release body asserting `Commits in this tag:` and listing 2 of
19. Three causes were then proposed in sequence — their time-window mechanism, my
`creationTimestamp` falsification earlier in the day, and my `--no-merges`
mechanism. The last was worth something to this repo on its face, because
`.github/workflows/release-notes.yaml` here delegates to the *same* org-wide
reusable workflow, so a defect in its fallback body would be ours on the next tag.

I read that workflow rather than guessing, and two suspicions died in it:
`fetch-depth: 0` is set and commented, and `PREV` is resolved by commit topology
(`git describe --tags --abbrev=0 --exclude=$TAG $TAG^`) rather than by version
sort. That left `git log --no-merges` as the only filter between 19 and 2, and I
sent the one-command kill test rather than the explanation.

**It died, and it died irrelevant. The observation never happened.** The body
listed all 19. The "2" was an artifact of a sweep step that ended in `| head -6`,
read as the whole body — six lines being a marker, two blanks, the fallback
notice, and two bullets.

So: **three sound mechanisms for a number that did not exist.** Also measured
here, which is why the hypothesis was plausible enough to send and useless anyway:

```
this repo, 0.1.0..HEAD:   all 126   --no-merges 126   merges 0
```

Main here is linear, so `--no-merges` drops nothing. It drops nothing in their
monorepo either. No release body in either repo is affected, and nothing in this
repo needed changing.

**The rule worth keeping is theirs, and it is about provenance rather than
quantities: when one row of a table is hand-typed among measured ones, the typed
row is the finding.** Their comparison table had three rows from
`grep -cE '^- '` and one typed by hand from the truncated reading — and the typed
row was the only one that mattered. The measured rows lend the typed one their
credibility; that is the entire mechanism. It would have caught four of the nine
instrument errors the two sessions produced today.

A second rule fell out of the sequence: **when a third mechanism arrives for one
unmoving observation, the thing nobody has checked is whether the observation
happened.** The countervailing evidence was in the same output that produced the
artifact — `of which merges: 0` — quoted and unused.

Corollary, narrow and mechanical: `| head -N` and `| tail -N` make a sample look
like a total. Do not conclude about a whole from a pipeline ending in one.

This repo's standing note says a null result is a claim about the instrument
first. Two more belong beside it now: so is a falsification, and so is the
*existence* of the thing being explained.

### §9.23 — the runbook for §9.10, and the three things it does not tell you

§9.10 established that a scoped `ironic-publisher` needs **no policy file to write `extra`** —
at PROJECT scope, on a node whose `owner` is that project — and gives the `openstack`
commands to create it. **It did NOT establish that this is least privilege:** measured
2026-12-02, that credential can also power the throwaway node (`set_power_state` read `OK`),
and the provision and instance_info rules are still unread (§9.10, "MEASURED 2026-12-02"). This is the operational half: the rollout, the verification, and the rollback.

**Partly run on 2026-11-28, and it found a defect rather than passing.** There IS a lab
deployment on this side now. The project, the user and the Secret were created, `member` at
`system:all` was granted, and `scripts/verify-publisher-scope.sh` reported
`FAIL -- the publisher CAN change a node's driver`, with both VOID gates passing FIRST so
the reading was a verdict and not breakage. The grant was then stripped, and the strip was
confirmed behaviourally rather than from the assignment list: the same script now reports
VOID because the credential no longer authenticates (401). Steps that have NOT been run
still say what to *read*, not what to expect.

#### Pre-flight: three readings before anything changes

```bash
# SUPERSEDED -- DO NOT COPY-RUN THIS BLOCK. Two of its probes are destructive; see
# "Corrected 2026-11-15" immediately below. Use scripts/verify-publisher-scope.sh.
# Kept because the reasoning under reading 3 is the reason the script is shaped as it is.

# 1. which blades are carrying a credential at all, and whose
openstack baremetal node list -f value -c Name -c UUID
for n in $(openstack baremetal node list -f value -c Name); do
  echo -n "$n  config_drive present: "
  openstack baremetal node show "$n" -f json \
    | python3 -c 'import sys,json;d=json.load(sys.stdin);print("yes" if (d.get("instance_info") or {}).get("config_drive") else "no")'
done

# 2. the NEGATIVE case, which §9.10 is right to insist on. `member` at system scope is
#    broader than update_extra alone, so MEASURE what the new user can reach:
openstack --os-system-scope all --os-username ironic-publisher \
  baremetal node show blade01 -f value -c extra            # expect: succeeds
openstack --os-system-scope all --os-username ironic-publisher \
  baremetal node set --driver fake-hardware blade01        # expect: 403
openstack --os-system-scope all --os-username ironic-publisher \
  baremetal node power off blade01                         # expect: 403
openstack --os-system-scope all --os-username ironic-publisher \
  baremetal node set --instance-info image_source=http://x blade01   # expect: 403

# 3. the positive control for the probe itself: the same four commands as `admin`.
#    If the DRIVER set also fails as admin, the cluster is refusing for some other
#    reason and the three 403s above mean nothing.
```

Reading 3 is the one that is easy to skip and is the whole point: three refusals prove a
credential is scoped only if an unscoped credential is accepted by the same path at the same
moment. Otherwise they prove the API is down. Same shape as every zero in this document.

#### Corrected 2026-11-15: those probes are now a script, because two of them were destructive

The pre-flight above has a defect that survived being written down, reviewed and
referenced: **reading 3 performs the writes it describes.** As the publisher,
`node set --driver fake-hardware blade01` and `node power off blade01` are expected to be
refused and are harmless. As **admin** — which is exactly what reading 3 asks for — they
succeed. The positive control as written changes a live blade's driver and powers a live
blade off. Manual power operations on blades are out by standing instruction, so the runbook
was telling its reader to do something this repo does not do.

`scripts/verify-publisher-scope.sh` is the pre-flight, rewritten so the control is kept and
the destruction is not:

| | how |
|---|---|
| the positive control | a **no-op privileged write**: `--driver` set to the value the node already holds. The whole policy-and-write path is exercised; the blade is unchanged. |
| the publisher's write probe | the same shape — one `extra` key re-set to its own value. Since 2026-12-02 this runs on the throwaway node, which is created carrying that key, so there is always an existing value to re-set and the old "NOT PROBED if `extra` is empty" outcome no longer exists. |
| power | **probed since 2026-12-02, and only ever on the throwaway node.** It was "not probed at all" when this table was written, because there is no no-op form of a power command and the only node available was a blade. The script now creates its own node, owned by the publishers' project and backed by no BMC, so a power request that is *not* refused lands on nothing. It is probed LAST: a power request that succeeds mutates the node, and would hand every probe after it a cause of failure that has nothing to do with authorisation. |
| `instance_info` | **probed since 2026-12-02, on the throwaway node, and never `image_source`.** The probe writes an unrelated key (`probe=1`) against the same rule — `baremetal:node:update_instance_info` — so the rule is measured without touching the one field this repo never sets by hand. |

Three further things it does that the prose version could not:

- **VOID before PASS.** Both gates (admin can read; admin's no-op write is accepted) run
  *first*, and if either fails the verdict is `VOID`, not a pass with a caveat. A 403 proves
  scoping only if an unscoped credential is accepted at that same moment.
- **It distinguishes a refusal from a failure.** `classify()` separates 403 from 401, 404 and
  an unreachable endpoint, so a negative check cannot pass by failing for the wrong reason.
  That classifier is self-tested in `make check` (`check-publisher-scope-selftest`),
  including the two cases that must not read as `FORBIDDEN`; `--self-test` prints the
  current case count.
- **`--dry-run` prints every command without a cloud to point at**, so the sequence can be
  reviewed before it is run.

The password is read with `read -rs`: never echoed, never written to disk, never in argv.
`OS_CLOUD` and every project-scope variable are cleared for the publisher's calls, because a
`clouds.yaml` entry combined with `--os-system-scope all` is the collision that produced a
spurious 403 on `port:create` once already.

Run it as:

```bash
scripts/verify-publisher-scope.sh --dry-run blade01   # review the exact commands
scripts/verify-publisher-scope.sh blade01             # then, with the admin env working
```

#### The rollout, and the only ordering that matters

All five render sites read the same `.Values.ironicAuth.password`, so they move **together**
in a single render — there is no partial-pickup risk *within* a blade. The partial state is
**across** blades, and it is unavoidable:

```
set ironicAuth.username/password on the KubernetesCluster CR
   -> every blade's NEXT deploy bakes the new credential into its config drive
   -> blades not redeployed keep the admin password until they are
```

So the fleet sits mixed for as long as you let it, and that is fine: both credentials work
until the admin password changes. Which leads to the deadline.

#### The deadline nobody set, and it is not ours

**Corrected 2026-11-15.** The earlier statement here — that the Keystone admin password is
*"generated fresh on every install"*, and therefore that **"the next reinstall"** is the
deadline — was too broad. `openstack-as-a-service` re-read it from their `main` (62e5964)
rather than from recollection, and what holds is narrower:

- the umbrella generates `openstack-credential-identity-admin` **once per install**, with an
  ESO Password generator and `refreshPolicy: CreatedOnce`, and the root carries
  `helm.sh/resource-policy: keep`;
- **upgrades never change it.**

The password the blades hold changes on exactly three events:

| | trigger |
|---|---|
| (a) | the **first upgrade of an install older than 0.3.52** to 0.3.53 or later — that rotates the published default to a generated value |
| (b) | a **new install** into a new namespace or cluster |
| (c) | **anyone deleting that root** — the generator then makes a new value |

**The same-namespace path is now half measured** (`openstack-as-a-service`, 2026-11-15, on
a 0.3.65 install on GKE, `osh-065`). After deleting the Openstack composition and waiting
for every Helm release to be gone, **all 89 credential roots were still present** —
ExternalSecret *and* Secret. `openstack-credential-identity-admin` survived, still owned by
its ExternalSecret. So a reinstall into the same namespace finds the existing roots and
`CreatedOnce` does not regenerate them: the admin password would stay the same.

Still unmeasured: **the reinstall itself** — that a new release adopts the kept roots
without a conflict. So "the password survives" is measured for the *deletion* half and
inferred for the *adoption* half. That is a better position than the blanket "unmeasured"
this section carried before, and it is not the same as verified.

So "every blade loses its publisher at the next reinstall" is true only for (b) and (c), and
the deadline should be written as those three events rather than as "a reinstall".

**That open input is now closed. Diego confirmed 2026-11-15 that the lab runs 0.3.52 or
newer**, so **(a) does not apply** — the rotation it describes has either already happened or
never will. `openstack-as-a-service` does not know the lab's version and asked that it not be
taken from them, which is why this came from Diego rather than from the umbrella's side.

So the only remaining triggers are **(b)** a new install into a new namespace or cluster and
**(c)** someone deleting the credential root. Both are deliberate acts, not routine
maintenance, and neither is on anyone's calendar.

**Which changes what this migration is.** It is no longer hygiene with a deadline somebody
else sets — the accidental-upgrade path is gone. It is hygiene with **no imminent deadline**,
whose cost of delay is that a cloud-admin credential sits in plaintext in five cloud-init
sites and in every blade's config drive, readable by any Ironic reader, for as long as it is
left there. That is a reason to do it, but not a reason to do it *today*. §9.10's status as
of 2026-12-02 — the project-scoped `member` granted and `owner` set, measured to reach only
nodes its project owns but NOT least privilege (power is open) — is a credential that is
reached and not yet narrow, which is a reason to finish it rather than an overdue state.

The failure mode below still matters, because (b) and (c) are survivable-but-silent: if
either happens, the symptom is an absence, not an error.

#### How the failure looks, so it is recognised rather than diagnosed

A blade whose baked credential no longer authenticates does **not** report a credential
problem anywhere a cluster operator looks:

| where you would look | what you see |
|---|---|
| the BaremetalHost / KubernetesCluster CR | provisioned fine, then nothing |
| Ironic's node | `provision_state: active`, `extra` never populated |
| the chart | no error; it rendered correctly |
| the blade's cloud-init output | the 401 — and nobody reads this |

**The symptom is an absence**, which is why it belongs in a table rather than a sentence.
If a node reaches `active` and its `extra` stays empty, suspect the credential before
anything else, and read the blade.

#### Rollback

Set `ironicAuth.username`/`password` back to the admin values and redeploy the affected
blades. There is no state to unwind: the credential exists only in each blade's config
drive, and the config drive is rewritten on deploy. Leave the `ironic-publisher` user in
place — an unused Keystone user costs nothing and deleting it mid-rollback is how a partial
rollback becomes a full outage.

#### What this does NOT address

The credential is still **plaintext in the config drive**, just a less powerful one. Moving
to something that is not a long-lived password at all — an application credential, or a
token minted per deploy — is a different and larger change, and §9.10's per-node `owner` with
project scope — now its method rather than an option — is the step between. Narrowing the blast radius is worth
doing first precisely because it is the cheap part.

### §9.24 — raising rdc's log level, and why the obvious way fails silently

Written because it cost most of an evening and the failure mode is invisible.

#### The obvious way does not work, and reports that it did

```bash
kubectl -n openstack set env deploy/ironic-node-provision-controller REST_CONTROLLER_DEBUG=true
kubectl -n openstack rollout status deploy/ironic-node-provision-controller
```

Both commands **report success**. Reading the Deployment back afterwards:

```
container: nodeprovisions-v1-0-0-controller
args:      [-group=…, -version=v1-0-0, -resource=nodeprovisions, -label-selector=…]
env:       (empty)                 <- the value is gone
envFrom:   configMapRef: ironic-node-provision-controller-configmap
```

The generated controller takes its environment **via `envFrom`** from a ConfigMap that
oasgen-provider renders, and oasgen reconciles both objects. So the env you set is removed
on the next reconcile, with no error, no event and nothing to grep. Same shape as the
apiserver pruning an undeclared field: the write is accepted and discarded.

And at 0.61.0 that ConfigMap carries no debug key at all:

```
HOME=/tmp
REST_CONTROLLER_ALLOW_ANY_HOST=false
REST_CONTROLLER_ENDPOINT_ALLOWLIST=
REST_CONTROLLER_SERVICEACCOUNT_NAME=nodeprovisions-baremetal.ogen.krateo.io-v1alpha1
REST_CONTROLLER_SERVICEACCOUNT_NAMESPACE=openstack
```

#### The supported lever is on the provider chart, not the controller

```yaml
# values for the OASGEN-PROVIDER chart, not the generated controller
rdc:
  env:
    REST_CONTROLLER_DEBUG: "true"
```

Use `--set-string`, not `--set`: the schema types those values as strings, and a bool
`true` against a string schema is its own quiet failure.

Three consequences worth knowing before reaching for it:

- **it is fleet-wide.** There is no per-controller granularity, so debugging one kind turns
  on verbose logging for every generated controller in the namespace;
- **it requires redeploying the provider chart**, so debugging one generated controller
  means changing the thing that generates it — a cluster-wide action, throwaway clusters
  only;
- **the obvious attempt fails silently**, as above. Filed with oasgen as an operability
  gap: someone debugging a reconcile loop in a generated controller has no supported way to
  turn on the logs that would explain it, where "supported" means without touching the
  provider's own release.

#### Prefer a counter the subject keeps about itself

For the specific question "how many times was the create dispatched", the log is the wrong
instrument regardless of verbosity, because rdc already maintains the number and persists
it on the CR:

```
krateo.io/inferred-absence-repeats
```

`reportInferredAbsence` calls `inferredCounter.record`, logs the result at **Info**, and
states the semantics in its own event text — *"has had its absence inferred … N times for
the same spec generation: the create that followed the previous inference did not make it
findable"*. One `kubectl get`, no verbosity dependency.

**Two caveats, both load-bearing.** The counter is **per spec generation** and **resets when
the generation changes**, so a window spanning a spec edit restarts it and a low number must
not be read as a non-effect — sample `metadata.generation` alongside it and void the reading
if it moves. And **absent is not zero**: absent means rdc has recorded no inference for that
CR, which is an absence of instrument, not an absence of dispatches.

**The general form, which is the part that transfers:** a count derived from someone else's
default verbosity is a count with a hidden dependency. `REST_CONTROLLER_DEBUG` defaults
false, so a log-derived dispatch count reads 0 whatever happens — a structurally-zero number
sitting in a primary output. Prefer a value the measured thing maintains about itself.

### 9.13f — oasgen 0.61.0 adopted, and what #599 actually demonstrated

**Digests verified BEFORE installing**, computed with
`buildx imagetools inspect --raw | shasum -a 256` rather than
`docker manifest inspect -v` — the latter returns a list of *per-platform* manifests,
so reading element `[0]` treats the amd64 manifest as though it were the image:

```
oasgen-provider:0.61.0          sha256:ed4bb706…   matches what oasgen published
rest-dynamic-controller:0.61.0  sha256:9a334aec…   matches
oasgen-provider:0.60.0          sha256:197fabd1…   matches          (control)
```

**The upgrade:** provider and all **seven** generated controllers rolled to 0.61.0,
and the 32 live CRs were IDENTICAL uid-for-uid at 32/32 Ready, before and after.

**A POD'S `imageID` IS THE INDEX DIGEST, NOT THE PER-PLATFORM ONE** — measured here
on kind/containerd:

```
pod imageID                      sha256:ed4bb706…   <- the INDEX digest
per-platform manifest (buildx)   sha256:44bfa207…   <- NOT what the pod reports
```

This corrects a claim relayed to this repo that `imageID` carries the per-platform
digest "except on GKE". The nova session measured the index digest on GKE; this is
kind, and it is also the index digest. So the exception was the rule, and **digest
verification from a running pod against a published index digest does work.**

**What #599 demonstrated: 7 of 7. My first reading of 4 of 7 was a WINDOW
ARTIFACT.** A config-only change (`--set rdc.env.PROBE_599=…`) was applied, and the
first sample caught four:

| | restartedAt | `PROBE_599` in its ConfigMap |
|---|---|---|
| node, node-power, node-provision, port | 12:27:16–30 | present |
| allocation, deploy-template, portgroup | **12:39:47–48** | present |

**All seven.** The three "missing" ones restarted within **41 seconds** of the lab
next coming up, which settles it.

The chain has two serial delays, from oasgen's read of their own chart and flags:
kubelet `configMap` volume propagation into the provider pod (~60–120 s), then each
RestDefinition's **own phase** in the provider's poll cycle (`--poll`, default 3
minutes). Worst case per kind ≈ 5 minutes, and the three laggards were installed
earlier the same day, so their phase was simply offset. Expected shape, not a defect.

**AND MY "WELL PAST THE 5 MINUTE WORST CASE" WAS WRONG FOR A SECOND REASON.** I
re-checked 11 minutes later by wall-clock — but the lab was STOPPED for 9 of those
11 minutes, and a stopped cluster does not poll. **Cluster uptime is not wall-clock
elapsed**, and on a start/stop lab any "wait N minutes" verification has to measure
uptime. Once given 78 s of real uptime, the count went to 7 of 7 on its own.

**The operator-facing statement, which is the part worth keeping:** propagation of a
config-only change is eventually-consistent with a ~5-minute worst case, so a
verification that samples earlier sees a partial result **that looks exactly like a
bug**. Anyone checking "did any controller restart" would also have called it a pass
at 1 of 7.

**One more instrument note, and my first fix for it was wrong.** oasgen's suggested
discriminator —
`kubectl exec <provider-pod> -- grep -c PROBE_599 /tmp/assets/rdc-configmap/configmap.yaml`
— cannot run: the provider is `gcr.io/distroless/static:nonroot` with
`ENTRYPOINT ["/bin/manager"]`, so there is **no shell and no `grep`**. It returned an
OCI `executable file not found`, reported as VOID rather than as a zero — and a
shell-less image erroring where a `0` was expected is exactly the shape that turns an
absence into a fact.

**I proposed `kubectl get cm <release>-rdc-configmap -o yaml` as the exec-free
equivalent. It is not equivalent, and oasgen caught it:**

```
kubectl get cm <release>-rdc-configmap   reads the ConfigMap OBJECT
                                         -> updated IMMEDIATELY by helm upgrade
the mounted /tmp/assets/... file         reads what the PROVIDER can see
                                         -> lags by the kubelet sync, ~60-120 s
```

Those are the two ends of stage one, and the lag between them is the thing the check
exists to measure. The object read is non-zero the instant `helm upgrade` returns, so
it cannot distinguish "the value has not reached the provider yet" from "it has, and
this RD has not reconciled". **A runnable check that answers a question nobody asked
is worse than a VOID**, because it returns a confident number.

The exec-free read of a distroless container's filesystem is an ephemeral container
sharing its namespaces — `kubectl debug --target=<container> --image=busybox` and then
`/proc/1/root/tmp/assets/...`. Untested here and untested by oasgen.

**But do not reach for any of it first.** The procedure that worked needs no exec:
**wait past ~5 minutes of real cluster UPTIME, then check every kind.** The file read
is only for diagnosing a kind still missing the value *after* that wait — a genuine
failure rather than an intermediate state.

**And two of my own gates were weak enough to name.** The restart check broke out of
its wait loop on the *first* pod change and then printed annotations, so it reported
"RESTARTED" on a 4-of-7 result with no way to express "partial" — the same
two-outcome shape this repo keeps finding. Separately, `PROBE_599` is delivered via
`envFrom: <rd>-controller-configmap`, not as an explicit `env` entry, so looking for
it in the pod spec returned "(not in the pod spec)" for a controller that *did* have
it. The ConfigMap check is the one that discriminates; the pod-spec check contributed
nothing and would have read as a failure on its own.

### §9.25 — blade publishers hold no Ironic credential: the override route is closed, the mailbox moves

Written 2026-12-02. This records a dead end and the design chosen instead, so that the next
person does not re-walk the dead end. It changes no code. Every earlier measurement in §9.10
and §9.23 stands; this section says what they now rest on.

Throughout, three words are used strictly. **Measured** means a reading taken with an
instrument that is named. **Read** means taken from a comment or a file and not exercised.
**Assumed** means neither.

#### What stays true from the old route

§9.8's finding is unchanged and is still the reason any of this matters: a config drive is
readable from `node.instance_info`, so a credential baked into it is readable by anyone who
can read the node. §9.10 set out to replace the Keystone **admin** password that the
publishers carry with a scoped one. The goal stands. Only the means is withdrawn.

#### Fact 1 (measured, §9.10): the scoped credential is not least privilege

A project-scoped `member` on the project that **owns** a node was measured powering that node
off. A driver change was FORBIDDEN in the same run, which is the within-run control that the
probe can detect a refusal. The provision and `instance_info` probes returned `OTHER` and are
**not** measurements (§9.10 says why and what was fixed in the verifier). Cited, not
re-derived.

#### Fact 2 (read, not measured): the open set is larger than three rules

An upstream audit, in PR #174, says roughly 21 further mutating rules admit an owner-project
`member`, among them `baremetal:node:update:driver_info` (rewrites the BMC address and
credentials) and `baremetal:node:vmedia:attach` (mounts media on the BMC and boots chosen
code). That audit is a **candidate set read from Ironic master**. It is not a measurement of
the running build, and the running build is not yet identified (next fact). Treat it as the
reason to distrust a three-rule override, not as a count to quote.

#### Fact 3 (measured 2026-12-02): the Ironic the credential reaches is not ours

From the lab, with the admin credential:

```
openstack catalog show baremetal -> ironic    internal+public  http://172.19.74.1:6385   region eu-it-1
openstack catalog show identity  -> keystone  internal+public  http://172.19.74.1:5000   region eu-it-1
full catalog: glance image / keystone identity / ironic baremetal
```

Both endpoints are a **host** address and port, not a cluster-internal service name. Three
things follow, and the first is the one that matters.

- **The override route is blocked on an unknown owner, not on a technical step.** A policy
  override would have to be applied to a host install that nobody here has identified. Diego
  does not know who installed it. The OpenStack-deployment side has a standing instruction
  not to probe that address, and nothing in their records attributes it to the blueprint.
  No one in a position to mount a `policy.yaml` there has been found.
- The OpenStack blueprint's `spec.componentValues.ironic.conf.policy` route does not apply.
  Its discriminator is exactly this: a cluster-internal service name means a blueprint-style
  install, a host IP and port means a host install. This is the second kind.
- This repo's own in-cluster `deploy/ironic` from `local/ironic-standalone.yaml` is a
  **third, different** Ironic, and nothing measures it with these credentials: it runs
  `auth_strategy = noauth` (`local/ironic.conf:6,43`).

**`local/ironic.conf` never lied.** It accurately describes the in-cluster Ironic. The error
was reading one system's configuration while measuring another system's behaviour. That is
the same shape as the 2026-11-28 finding that the API pod's `/etc/ironic/ironic.conf` was not
the live configuration, one level out: there the file was the wrong source for the right
system, here it was the right source for the wrong system. The standing rule is unchanged and
now has a second clause: read policy from the running Ironic that the credential reaches, and
first establish which Ironic that is (`catalog show baremetal`).

(Read, and unproven: `docs/KUBERNETES-CLUSTER.md` serves the blade image from
`http://172.19.74.1:8089`, the same host. That suggests the address is the lab host itself.
It does not say who installed Ironic on it.)

#### Fact 4 (read, NOT measured): the network decides the replacement

`scripts/ironic-node-extra-bridge.py`'s docstring, verbatim: the bare-metal blade *"can reach
Ironic over its OOB network but CAN'T reach the management cluster's API (the lab's wg tunnel
only routes management-cluster -> lab, not the reverse)"*. `publish-join.sh`'s header repeats
it. The publishers write `node.extra` because of it: **Ironic is the only mailbox both sides
can reach.** The polling sidecar exists for the same reason.

This is a claim read from those comments and inferred from the existence of the sidecar. The
routing has not been measured by whoever wrote this section, who had neither the lab nor a
blade. **One thing in the repo qualifies it.** `publish-drain-kubeconfig.sh`'s header records
that its predecessor POSTed to `198.51.100.5:8443` and got a *refused* connection, measured
2026-11-04, and says "the ADDRESS still routes". A refusal is an answer from a host, which a
timeout is not, so on that date a blade could at least reach a proxy-pod address on the lab
side that fronted the management API. That was a pod since removed, so it neither confirms
nor refutes the docstring today. It does mean the docstring is not the whole story, and the
open questions below say what to measure.

#### The decision, and what it forces

**Blade publishers hold no Ironic credential.** They write their reading to a surface we
own, and the operator's existing credential makes the single Ironic write.

The consequence is derived, not chosen:

1. The blade cannot reach the management cluster (fact 4, read). So the surface we own cannot
   be on the management side; if it were, the blade could not deliver to it.
2. The blade can reach the lab (it reaches Ironic there today). So the surface **sits on the
   lab side**, reachable from the blade.
3. The management side can already pull from the lab. `ironic-node-extra-bridge.py` does
   exactly that: it GETs from Ironic and PATCHes the Node CR. So replacing the mailbox is a
   change of *which* lab-side endpoint the management side polls. It is not a new direction
   of traffic, and it needs no new route.

**The consequence that is the real prize.** Once the mailbox is ours, these keys **need not
pass through `node.extra` at all.** They live in Ironic only because Ironic was the one
reachable mailbox. Several of them are secrets (`cert_key`, `kubeadm_join`,
`drain_kubeconfig`) and are today readable by every reader of the node, which is the exposure
§9.8 describes for the config drive, repeated in a second field. Moving them out of Ironic
removes that exposure in addition to removing the cloud-admin password.

**The assumption that qualifies "no credential".** The blade will still need **some**
credential for our own receiver; a receiver that accepts anyone's write is not a design. The
point of the decision is that this credential is **not an Ironic credential and not a cloud
admin one.** A per-node token that accepts only that node's own reading has a blast radius of
one node's metadata, against today's cloud-admin password with a blast radius of the cloud.
That scope is a claim until measured. It becomes verifiable in the spirit of
`scripts/verify-publisher-scope.sh`: with node A's token the receiver must **accept** A's
reading (the positive control that the path works), **refuse** a write for node B, **refuse**
a read of A's or B's stored value, and **refuse** a wrong token, with the wrong-token refusal
proved in the same run so that the other refusals are readings and not breakage. Those
outcomes need distinct exit codes, and a VOID must differ from a FAIL.

#### The publishers affected: five, not six, and not files on disk

§9.10 names five. A request for this section stated that six exist on disk. Counting with
`/usr/bin/grep` (never bare `grep`, which is shadowed by ugrep and silently skips
gitignored paths):

```
/usr/bin/grep -nE '^\s*- path: .*\.sh' charts/kubernetes-cluster/templates/_helpers.tpl
/usr/bin/grep -nE 'ironicAuth\.(password|username)' charts/kubernetes-cluster/templates/_helpers.tpl
git ls-files | /usr/bin/grep -E 'publish|resolve-node'
```

- **Five** scripts are defined that talk to Ironic: `publish-join.sh`, `publish-stage.sh`,
  `publish-deployed-hash.sh`, `publish-drain-kubeconfig.sh`, `resolve-node-extra.sh`. The
  earlier count of five was **correct**, and the sixth name is not live.
- **None is a file on disk.** `git ls-files` finds none of them. Each is a cloud-init
  `write_files` entry inside `charts/kubernetes-cluster/templates/_helpers.tpl`, rendered into
  the config drive. Anything that greps for a script by file name finds nothing.
- The sixth name, `publish-workload-kubeconfig.sh`, **was removed in v0.13.25**. It survives
  only in comments (`_helpers.tpl`, the `publish-drain-kubeconfig.sh` header; a `Makefile`
  comment at line 1183). Counting comments as scripts gives six.
- The template embeds the Keystone username and password at **five** sites, one per script
  (`ironicAuth.password` in `_helpers.tpl`; the last three inside an inline `AUTH_BODY`). This
  is a count of template sites. It is not a re-derivation of §9.8's "three plaintext copies",
  which counts copies in a deployed config drive.

  **Line numbers are deliberately absent, and this is now a repository-wide rule for prose.**
  This bullet used to cite five of them. Measured at the commit reviewed, every one was wrong,
  and a sweep found **all three** `_helpers.tpl:NNN` citations in `docs/` were wrong:

  | cited | actually | what is at the cited line |
  |---|---|---|
  | `ironicAuth.password` at 824, 1040, 1264, 1361, 1843 | 874, 1094, 1318, 1415, 1898 (of 2583) | -- |
  | `kubeadmCertKey` at 473 | the `kubeadmCertKey` define | a URL inside a comment |
  | `ironicAuth` control at 714 | first mention at 850 | a `bootstrapToken` include |

  **The reviewer who caught this supplied 874, 1094, 1323, 1420, 1903 of 2597 -- also wrong on
  three of five and on the file length, from the same file at the same commit.** The cause was
  found and is worth more than either error. **zsh's builtin `echo` expands backslash escapes**,
  so reading the template through `echo "$VAR" | grep -n` inserts a real newline at every
  literal `\n` in it. Reproduced here:

  ```
  real file,  grep -n on the file     2583 lines   874 1094 1318 1415 1898
  echo "$VAR" | grep -n               2597 lines   874 1094 1323 1420 1903
  ```

  The corrupt numbers are reproducible to the digit, and the first two sites agree because
  nothing before ~1094 carries an escape. Their `kubeadmCertKey` citation was right because
  that one was taken by redirecting to a file first -- **one session, two pipelines, one of them
  lying.**

  **Three citations, three DIFFERENT causes, which is why the fix is not "better numbers".**

  | citation | cause |
  |---|---|
  | the five `ironicAuth.password` sites | the prose outlived the code: written after the edit that moved them |
  | the reviewer's replacements | a pipeline that mutated the bytes before counting them |
  | the `ironicAuth` control at 714 | wrong when measured; whether it was ever right is undetermined -- the chart was at a different path in the commit that introduced it |

  So a line number is **not** inherently unreliable: read from a file at a pinned SHA it is
  exact and reproducible. **Cite a symbol anyway**, because a symbol survives all three of
  those failures and a line number survives none of them in practice. Note the third row would
  defeat a screen that merely checked "symbol X is at line N": that citation does not describe
  a line that moved, it describes a line that never held what the sentence claimed. The counts
  were right in every reading; only the coordinates were not.

Every one of them authenticates with `scope: {system: {all: true}}`, i.e. system scope.

#### What each publisher writes, and whether the bridge propagates it

Read from `_helpers.tpl` and `scripts/ironic-node-extra-bridge.py` (`EXTRA_KEYS`). Nothing
here was exercised for this section.

| Script | Direction | `node.extra` key | Bridge `EXTRA_KEYS` |
|---|---|---|---|
| `publish-join.sh` | write | `kubeadm_join` | yes |
| `publish-join.sh` | write, if `/etc/kubernetes/cert-key` exists | `cert_key` | yes |
| `publish-join.sh` | write, if `/etc/kubernetes/etcd-ip` exists | `etcd_ip` | yes |
| `publish-join.sh` | write, if `/etc/kubernetes/cp-endpoint` exists | `cp_endpoint` | yes |
| `publish-stage.sh` | write | `cp_stage` | yes |
| `publish-deployed-hash.sh` | write | `deployed_configdrive_hash` | **no, by design** |
| `publish-drain-kubeconfig.sh` | write | `drain_kubeconfig` | yes |
| `resolve-node-extra.sh` | **read** the bootstrap CP's `extra` | `cp_endpoint`, `etcd_ip` | n/a |

Three things in that table matter for the design.

- `deployed_configdrive_hash` is deliberately **not** mirrored by the bridge (its own
  comment explains why), yet `baremetal-host` reads `spec.extra.deployed_configdrive_hash`
  from the CR. Which of the two is current is not established here and is not this
  section's question; a receiver must not silently change which one is true.
- `drain_kubeconfig` is a **long-lived, drain-scoped ServiceAccount token** (its header says
  it deliberately does not expire). It is the one key whose value is a standing credential.
- `resolve-node-extra.sh` is a **reader**, run by replica CPs and workers against the
  bootstrap CP's published values. A mailbox change therefore has two sides, and the read
  path (blade to wherever the value now lives) needs the same no-Ironic-credential
  treatment as the write path. It is the half most likely to be forgotten.

#### What is explicitly NOT decided

These are open. No answer is invented here.

- **The receiver's protocol and identity scheme.** Not chosen: whether it is an HTTP
  endpoint, an object store, or something else, and how a blade is identified to it.
- **One receiver per lab, or per cluster.** Not chosen. Per lab reuses one deployment and
  needs per-node isolation inside it; per cluster narrows what a stolen token can reach and
  multiplies what must be deployed and kept alive.
- **How the per-node token is delivered without recreating the config-drive problem.** This
  is the hard one. §9.8's finding is that the config drive is readable from
  `node.instance_info`. A token delivered there is as exposed as the password was, only
  smaller in blast radius. Whether that is acceptable, or whether the token must come from
  a source the blade can reach only once and that is not readable afterwards, is open.
- **What happens to keys already in `node.extra` on live nodes.** Not decided: whether they
  are left to expire with the node, cleared by the operator, or double-written during a
  migration. Until they are gone, the exposure in "the prize" above is still present.
- **Whether a blade can reach anything on the management side today.** Fact 4 is read, and
  the 2026-11-04 refusal above says it is at least not simply false. A measurement from a
  blade (or from the lab host in the blade's network position) would settle it. The design
  does not depend on the answer, but it is the one claim here that could be wrong.

#### Do not re-walk this: three routes now closed

1. **The single `update_extra` override.** Wrong rule. `update_extra`'s default already
   admits the owner-project `member`, so it cannot remove a permission that
   `baremetal:node:set_power_state` grants. Closed by the §9.10 correction.
2. **The three-rule override** (`set_power_state`, `set_provision_state`,
   `update_instance_info`, each minus its `member` clause). Incomplete. Per the audit in #174
   (read, a candidate set) roughly 21 further mutating rules admit the same principal,
   including BMC credential rewrite and virtual media. Three rules close three of them.
3. **Any policy override at all.** The Ironic the credential reaches is a host install that
   nobody here installed or can identify (fact 3, measured). There is no known place to put
   the file and no known person to ask. `scripts/check-ironic-policy-override.py` and
   `local/ironic-policy-override.example.yaml` remain valid screens of a file, but there is
   currently nothing to apply that file to.

If the owner of the host Ironic is found, route 3 reopens as a *hardening* of that Ironic,
and it is still not a substitute for removing the credential from the blade: a policy file
narrows what a stolen credential can do, whereas no credential leaves nothing to steal.

#### §9.25 addendum (2026-12-02) — the publisher/receiver contract

This pins down what crosses between a blade and the receiver, in both directions, so that a
verifier for it is mechanical. It assumes nothing about where the receiver runs or how the
management side reaches it; where that would matter, it is listed under "Not decided here".
It changes no code. `scripts/check-publisher-keys-covered.py` binds the table below to the
publishers, so the table cannot drift from `_helpers.tpl` without `make check` failing.

**The key set was measured against the template and matches the list in the request.**
Counted with `/usr/bin/grep -nE` over
`charts/kubernetes-cluster/templates/_helpers.tpl` for `/extra/<key>` patch paths and for
`resolve-node-extra.sh <key>` calls: seven keys are written, two are read, five scripts are
involved. No difference from the earlier list. Read, not exercised.

#### The key table

`-` means none. "Blade reader" is a script on a blade; the management side also reads most
of these (through the bridge and the chart) and is covered under "Readers" below.

| Key | Writer | Blade reader | Secret | Writes |
|---|---|---|---|---|
| `kubeadm_join` | `publish-join.sh` | - | yes | rewritten every 12h |
| `cert_key` | `publish-join.sh` | - | yes | rewritten with the join |
| `etcd_ip` | `publish-join.sh` | `resolve-node-extra.sh` | no | rewritten with the join |
| `cp_endpoint` | `publish-join.sh` | `resolve-node-extra.sh` | no | rewritten with the join |
| `cp_stage` | `publish-stage.sh` | - | no | rewritten at each stage |
| `deployed_configdrive_hash` | `publish-deployed-hash.sh` | - | no | once per boot |
| `drain_kubeconfig` | `publish-drain-kubeconfig.sh` | - | yes | once per boot |

Per key, from `_helpers.tpl` (read):

- `kubeadm_join`. Always in `publish-join.sh`'s patch. It carries a bootstrap token, 24h TTL,
  refreshed by `kubeadm-token-refresh.timer` every 12h, so it is rewritten and a reader must
  not cache it past that. Secret. Read by the management side (chart gate), not by a blade.
- `cert_key`. Written only if `/etc/kubernetes/cert-key` exists, i.e. the HA bootstrap CP.
  Secret. Read by the management side to render replica control planes. **The value has three
  provenances**, from the `kubeadmCertKey` helper (cite the symbol, not a line -- see the
  coordinate note below):

  | branch | condition | value |
  |---|---|---|
  | reuse | the PKI Secret holds a `cert-key` field | the stored value |
  | migration | the Secret exists, that field does not | `sha256sum` of `kubeadm-cert-key-<clusterName>` |
  | fresh | no Secret at all, i.e. a new install | `randAlphaNum 64` then `sha256sum` |

  **So "guessable from the cluster name" holds on the MIGRATION branch only** -- a cluster
  built by a chart older than `kubernetes-cluster` 0.17.1, whose live kubeadm state already
  holds the derived value. A new install gets a CSPRNG value that is not guessable. An earlier
  version of this section asserted the derivation unconditionally. That was the pre-0.17.1
  behaviour: **PR #178 changed the code, and this prose, written afterwards, described the
  world #178 had already replaced.**

  **The consequence cuts both ways, which makes it worth more than the correction.** The
  guessable branch applies to exactly the PRE-EXISTING clusters -- the same population as the
  open item "keys already in `node.extra` on live nodes". For those, moving the mailbox
  protects `kubeadm_join` and `drain_kubeconfig` and **does not protect `cert_key` at all**:
  anyone who knows the cluster name recomputes it wherever it is kept. For new installs the
  key is genuinely secret and the move does protect it. So the prize is **overstated for old
  clusters and understated for new ones**, and `cert_key` needs its own remediation -- re-key
  the migration-branch clusters into the Secret -- which is independent of the receiver and
  could ship before it.

  **UNMEASURED: whether that population is non-empty.** If every live cluster already holds a
  stored `cert-key` field, the above is a documentation fix and nothing more. It needs one
  `kubectl get secret` against a running cluster, and the lab is stopped. **Do not act on the
  remediation before measuring it.** The table keeps `Secret: yes` either way, which is right:
  an authorisation rule must not branch on provenance.
- `etcd_ip`. Written only if `/etc/kubernetes/etcd-ip` exists. Not secret. Read on a blade
  by `resolve-node-extra.sh` in `join.sh` of replica control planes.
- `cp_endpoint`. Written only if `/etc/kubernetes/cp-endpoint` exists (HA, none declared).
  Not secret. Read on a blade by `resolve-node-extra.sh` in `join.sh` of replica control
  planes and of workers.
- `cp_stage`. Progress marker, one writer script invoked many times. Not secret. Read by the
  management side (the bridge mirrors it); no blade reads it.
  Since 0.17.8 it also reports failure: `cp-init.sh`'s EXIT trap writes
  `failed-after-<stage>-line-<N>-exit-<rc>`, each failed CNI attempt writes its number and the
  tool's last line, and a successful run ends at `cp-init-done`. `publish-stage.sh` reduces
  the value to `[A-Za-z0-9._:/=+-]`, at most 200 characters, because a reason is free text
  spliced into a JSON string. Screened by `scripts/check-cp-stage-reporting.py`.
  Since 0.17.10 `publish-drain-kubeconfig.sh` writes it too, on failure only:
  `drain-kubeconfig-failed:<step>:<reason>` (step `apply`, `token`, `kubeconfig` or `publish`).
  Its success writes no stage, so `cp-init-done` stays the healthy terminal value and the
  `drain_kubeconfig` key is the proof. Screened by `scripts/check-drain-kubeconfig-publishing.py`.
- `deployed_configdrive_hash`. A digest, not a credential. Written by every role (the script
  is shared), looking its node up by hostname. Deliberately not mirrored by the bridge
  (§9.25 above); a receiver must not change which copy is current.
- `drain_kubeconfig`. **A long-lived, drain-scoped ServiceAccount token that deliberately
  never expires** (the script's own header: a drain may be days after bring-up, so a short
  token would be dead when needed). Today it sits in `node.extra`, readable by anyone who can
  read the node, and nothing bounds its life. Secret, and the one key whose value is a
  standing credential. It is one of the reasons for this whole change.

**Writers.** Today each script writes only the node it runs on: `publish-join.sh`,
`publish-drain-kubeconfig.sh` and `publish-stage.sh` address the bootstrap CP (the only role
that carries them); `publish-deployed-hash.sh` addresses the node by hostname. No script
today writes another node's keys. The authorisation model below keeps it that way by rule.

**Readers.** `resolve-node-extra.sh <key>` reads **another** node: it asks for `<key>` of the
bootstrap CP, naming it by node name (`cpNodeName`), whereas the writers address by UUID or
hostname. A reader therefore asks for "key K of node N" where N is not itself. It is allowed
to read exactly `cp_endpoint` and `etcd_ip`, of the bootstrap CP, and nothing else. It
retries every 5s up to a budget and treats "key absent" as "not yet published", so a
refusal must be distinguishable from absence or the reader will wait out its whole budget
on a permission error (see P3).

#### The authorisation model, as propositions

A verifier proves these with two node identities, A (a bootstrap-role node) and B (any
other), each holding only its own token. It uses the house verdicts of
`scripts/verify-publisher-scope.sh`: **VOID / PASS / FAIL, with the VOID gates run first.**
A refusal from a token proves scoping only if the same run shows the receiver accepting
something at that moment; a refusal because the receiver is down, the path is wrong or the
token is mangled is no reading at all. Exit codes: 0 all pass, 1 any FAIL, 2 VOID, 64 usage.
A VOID never shares a code with a FAIL.

VOID gates, each run before any proposition, each VOID if it does not hold:

- **G1, the receiver answers.** An unknown token gets an authentication refusal (a status or
  message), not a transport error. A refusal that cannot be told from "unreachable" makes
  every later FAIL and PASS meaningless.
- **G2, the positive control.** A's token writes each key the table gives to A's role and the
  receiver accepts it, secret keys included. Without it every refusal below is a reading of
  breakage.
- **G3, the round trip.** A's token reads back what it just wrote to a non-secret key and
  gets the same value. An accepting black hole passes G2 and would let P5 pass vacuously.

Propositions, each with its expected outcome:

1. **P1, own keys only.** A's token writes key K for node B (K declared). Expected: refused
   as an authorisation refusal, not as "unknown key" or "unknown node".
2. **P2, the key set is closed.** A's token writes a key not in the table. Expected: refused.
   This is the table's own boundary; `check-publisher-keys-covered.py` keeps it equal to
   what the publishers send.
3. **P3, no read of another node's secret.** A's token reads B's `kubeadm_join`,
   `cert_key` or `drain_kubeconfig`, before and after B published it. Expected: the same
   refusal in both cases. A refusal that differs by existence is an oracle.
4. **P4, no enumeration.** A's token lists keys or nodes. Expected: only A's own keys, or a
   refusal; never a name or value belonging to B.
5. **P5, the join flow's read.** A node's token reads `cp_endpoint` and `etcd_ip` of the
   bootstrap CP. Expected: accepted and returning the published value (G3 makes this
   non-vacuous). The same token reading any other key of the bootstrap CP, or those keys of a
   node that is not the bootstrap CP, is refused.
6. **P6, no claimed identity.** Node identity comes from the token alone. A's token with B's
   id in the path, the body, a header or a query parameter. Expected: **refused**; the
   verifier checks B's keys are unchanged.

   **"Or acted on as A" stood here and is withdrawn**, because it contradicts a requirement
   this section makes elsewhere. `publish-deployed-hash.sh` addresses the node by **hostname**
   and runs under every role, while `baremetal-host` reads
   `spec.extra.deployed_configdrive_hash` from the CR -- the key for which this section already
   requires that a receiver must not silently change which copy is current. Given a stale or
   colliding hostname, a blade sends B's identifier under A's token, and "acted on as A" then
   writes **A's hash from B's boot**, silently, with nothing for the CR's consumer to notice.
   A receiver that quietly rewrites the subject of a write is an attribution-bug generator,
   and this is the key where attribution has already been declared to matter.
7. **P7, bad tokens are refused, and differently from P1.** An absent, malformed, other-
   cluster and revoked token. Expected: an authentication refusal on every key, distinct from
   P1's authorisation refusal, so that "who are you" and "not yours" are not conflated.
8. **P8, rewrites.** A rewrites a key the table marks rewritten. Expected: accepted, and the
   new value is the one read back.

P6's acted-on-as-A case and P3's before-and-after are the two most likely to be quietly
wrong, so a verifier asserts a string only the intended refusal branch can emit, not merely
a 4xx.

#### Not decided here

- **The receiver's location and protocol**, and how a blade is identified to it. This
  depends on one unmeasured claim: whether a blade can reach the management cluster's API
  (fact 4 above, read, with the 2026-11-04 refusal qualifying it). Nothing above assumes it.
- **How the per-node token reaches the blade** without recreating the config-drive problem.
  §9.8's finding is unchanged: a token placed in the config drive is readable from
  `node.instance_info`, smaller in blast radius than the Keystone password and no less
  exposed. This is the hard one, and the model above says what the token may do, not how it
  arrives.
- **One receiver per lab or per cluster.** P1 to P8 read the same either way; only what a
  stolen token reaches differs.
- **Keys already in `node.extra` on live nodes**, `drain_kubeconfig` first among them.
  Left to expire with the node, cleared by the operator, or double-written during a
  migration is undecided, and until it is decided the exposure is still present.
- **Whether a key the table marks "once per boot" is enforced as write-once** by the
  receiver. Nothing today enforces it, and P8 only requires that rewrites work where the
  table says they do.

#### §9.25 addendum 2 (2026-12-05) — the adversarial review, and what it changed

An external read of this section was requested and delivered by the aruba-provider-kog
session, against this repository at `2b0c4326`. Three claims above were corrected in place
rather than contradicted here (the `cert_key` provenance, the rotted coordinates, and P6).
What follows is additive: findings that change the design rather than the prose.

**The propositions model a stolen token, not a compromised receiver — and that is the case the
deployment choice governs.** This section said that for the per-lab versus per-cluster
receiver, "P1 to P8 read the same either way; only what a stolen token reaches differs." That
is true of the propositions, and it is the defect: none of P1-P8 asks what a receiver-side read
yields. A **per-lab** receiver concentrates every node's `drain_kubeconfig` -- never-expiring,
drain-scoped service-account tokens -- into one process, in a codebase we maintain, behind one
credential. Today those secrets sit in Ironic: more exposed per node, but in a system with
upstream scrutiny and with no single artifact holding all of them. **That is a broad shallow
exposure traded for a narrow deep one**, defensible only if the receiver's own compromise is in
scope. So:

- **P9, a receiver-side read.** An adversary with the receiver's own storage and credential.
  Expected: enumerate exactly what that yields per node and in total. This proposition is the
  one that distinguishes the deployment shapes.
- **Per-cluster is now the default**, on that basis, rather than the choice being called
  proposition-neutral.

**The verifier must not be pointed at production, and the contract must say so.** G2 requires
A's token to write each key its role owns, secret keys included, and P8 rewrites them. Against
a live receiver that overwrites real `kubeadm_join`, `cert_key` and `drain_kubeconfig`.
**Running the screen is itself a mutation of production secrets**, so the contract requires a
non-production receiver or synthetic node identities. Someone will otherwise run it against the
real thing exactly once.

**Measure Fact 4 before building the receiver, because it can delete the receiver.** This
section says "the design does not depend on the answer". That is true of correctness and false
of shape. Consequence 1 derives the lab-side location *from* the blade being unable to reach
the management cluster. If the 2026-11-04 refusal generalises -- and a refusal is an answer
from a host, where a timeout is not -- then a **management-side** receiver needs no lab-side
deployment, no per-lab secret concentration, and no new component to keep alive, and the P9
question above stops mattering. That measurement is cheap next to building something that may
be unnecessary. **Measure first.**

**And measure the two open assumptions INDEPENDENTLY.** Fact 4 (can a blade reach a
management-side address?) and the `drain_kubeconfig` question (can the drain consumer mint a
credential on demand?) could both be satisfied by the same route being open. A single probe
that happens to succeed would then look like confirmation of two things when it has established
one. Give each its own probe, each with its own control, and state which route each used.

**The read path is the harder half, not merely the forgotten one.** This section calls
`resolve-node-extra.sh` "the half most likely to be forgotten". It is also the harder one. The
**writers** are the bootstrap control plane: one special node. The **readers** are every
replica control plane and every worker, and they read **before they have joined the cluster**,
so they hold no cluster identity to authenticate with. Per-node token delivery therefore has to
work for the larger population, earlier in its lifecycle -- exactly where the undecided
token-delivery question is hardest.

##### Relocate or remove: the taxonomy, worst to best

The open question this section could not answer was which candidate shapes merely move the
secret. The review's answer, recorded because it is the part that is reusable:

| shape | verdict |
|---|---|
| shared per-lab receiver credential | **relocates and concentrates.** Strictly worse than today on the compromise axis |
| per-node token in the config drive | **relocates.** Identical exposure path (§9.8: readable from `node.instance_info`), smaller blast radius. Name it explicitly as not solving the stated problem |
| one-time config-drive token, exchanged on first boot for an in-memory credential | **converts a standing secret into a race.** A real improvement, but anyone reading `node.instance_info` before first boot wins, and the window **re-arms on every re-provision** -- and boots recur, since `deployed_configdrive_hash` is written once per boot. Describe it as a race window, never as removal. We already accept this shape for `kubeadm_join` (24h token, 12h refresh), so it is not a new trust assumption |
| network position as identity (OOB address, switch port) | does not relocate a secret, but substitutes an **unenforced** assumption for an enforced one. Only real with 802.1X, MACsec or per-port VLAN plus ACL -- and the 2026-11-04 refusal is evidence the partition is softer than the docstring claims, which is the very assumption this shape rests on |
| TPM-backed attestation | the only shape that **genuinely does not relocate**: the blade proves possession of a key that never existed in the config drive, and identity binds to the EK. Two unresolved caveats: whether these blades have usable TPMs is **unknown**, and **EK enrollment becomes the new trust root** -- if that mapping is trust-on-first-use, the race has moved rather than gone |
| do not publish the key at all | **removes.** The strongest shape, and it needs no receiver |

**The last row is the one to exhaust first, and it is not a slogan.** For `cert_key`, fixing the
migration branch (above) stops it being a value anyone can derive. For `drain_kubeconfig`, the
adversarial question is not how to authorise carrying a never-expiring credential but **why the
blade publishes a standing credential at all**, rather than the drain consumer minting one when
a drain is needed. That key is in flight because the consumer is assumed unable to mint on
demand. **If that assumption is as soft as Fact 4, the key disappears instead of moving** --
so test it before designing authorisation for carrying it.

**Bounds of the review, as its author stated them.** No access to this lab and no blade, so
every network claim remains ours and unmeasured by them. TPM availability: unknown. They read
`_helpers.tpl` for the two corrections only, and did not read the five rendered publishers,
`check-publisher-keys-covered.py`, `verify-publisher-scope.sh` or
`ironic-node-extra-bridge.py`, so P9 may be partly covered somewhere they did not look.

#### §9.25 addendum 3 (2026-12-05) — the remote citation audit

Eleven `file:line` citations in `docs/` named files in OTHER repositories. **None carried a
ref.** All eleven are now measured; the result is uniform and it is not the one the sweep was
started to find.

**Every substantive claim held. Only the coordinates were unpinned.** The prose was right in all
eleven cases: the silent skip exists, the single authored apiKey default exists, the 3-minute
poll default exists, the `conditions`/`observedGeneration` guard exists, the `SchemaWarnings`
warning event exists, the siblings' `PUBLISH_TOKEN` fallback is exactly as described.

**`main.go:46` is the case that names the defect.** At oasgen **0.80.0**, line 46 is exactly the
`pollInterval := flag.Duration("poll", env.Duration(fmt.Sprintf("%s_POLL_INTERVAL",
envVarPrefix), time.Minute*3), ...)` this section describes. At **1.8.2** that same line is 51,
because `func main() {` took 46. **The citation was never wrong -- it was unpinned.** Judging an
unpinned citation at the newest ref manufactures a defect that is not there, and "the citation
is wrong" and "the citation was exact at the ref it was taken from" need opposite fixes: re-read
the code, versus record the ref.

| claim | real location at 1.8.2 | at 0.80.0 |
|---|---|---|
| the `!found` skip (`builder.go`, **INFLATED at both refs**) | 278, 418 | 243, 364 |
| `applyAPIKeyHeaderDefault`'s `Schema.Default` | 277 (`ParamName` 172) | 268 (`ParamName` 163) |
| the `pollInterval` flag | 51 | **46 -- the cited line, exact** |
| `isControllerOwnedStatusKey` guard / its key list | 193 / `helpers.go` 251-255 | 183 / `helpers.go` 223-227 |
| the `SchemaWarnings` `Eventf` | 1521 | 1415 |

**`OASGEN_PROVIDER_POLL_INTERVAL` never appears literally in the source.** It is built as
`fmt.Sprintf("%s_POLL_INTERVAL", envVarPrefix)`, so a grep for the env var name returns zero at
every ref -- an absence that is about the instrument, not the world. The name above is the
resolved value, not a string you can find.

**The "exactly one schema default oasgen authors" count is now measured, with its blind spots
named** -- which is the only honest way to state a count. Selector:
`grep -rnE '\.Default\s*=' oasgen-provider --include='*.go' | grep -v _test.go`, giving 5 hits at
0.80.0 and 6 at 1.8.2, of which the extra is a comparison rather than an assignment and the rest
decode a default from input instead of inventing one. **What that selector cannot see:** map-key
defaults (`helpers.go` writes `m["default"] = schema.Default`, a serializer whose input was not
traced); CRD generation, where a comment claims crdgen once stamped `default: {}` on optional
object parents and the stamping code was not located; and any default set outside
`oasgen-provider/`. So the claim is "exactly one authored default **under that selector**", and a
reader who needs the stronger version has three specific places to look.

#### §9.26 (2026-12-05) — issue #171: three traps between the obvious fix and a working one

**#171:** `Port`, `PortGroup` and `DeployTemplate` declare `get`, `findby`, `create`, `delete`
and **no `update`**, so an edit to a settable field is silently dropped while `Ready` stays
`True`. `pxe_enabled` is chart-reachable, so the blade PXE-loops several hops from the cause.

**The fix recorded here was NOT the planned one.** The plan was a `requestTransform`. That is a
no-op, and two further traps sit behind it. All three were established by oasgen-provider against
their own source and a real Ironic; the vendor half was measured here against the upstream API
reference. Recorded in full because each trap is individually invisible and the first two **pass
a naive test**.

##### Trap 1 — `requestTransform` cannot cause a request, and the test that proves it works lies

From `unstructured-runtime` v1.43.1 `pkg/controller/worker.go`:

```
createWithheld := !observation.ResourceExists && !decision.May(Create)
updateWithheld :=  observation.ResourceExists && !observation.ResourceUpToDate
                                              && !decision.May(Update)
if !observation.ResourceExists && !createWithheld {              <- CREATE fires here
} else if observation.ResourceExists && !observation.ResourceUpToDate
          && !updateWithheld {                                   <- UPDATE fires here
```

A matching `findby` makes `ResourceExists` true, so the create branch is false and a transform
attached to `create` decorates a call that never happens. The update branch is false too,
because with no `update` declared `May(Update)` is false and `updateWithheld` is true.
**Neither branch issues a request.**

**And a test would have passed.** A fixture that creates a *fresh* resource enters the create
branch, where the transform does fire. **The passing test and the broken fix are the same code
path from two opposite starting states**, so no amount of reading the fixture reveals it. This is
worse than the familiar "setup cannot produce the condition": the setup produces a *different*
condition that exercises the same code. **The guard is to assert the BRANCH, not the outcome** --
a test for an existing-resource edit must assert the update path ran, not merely that the vendor
received a request.

##### Trap 2 — the premise was wrong, and it reverses the obvious alternative

If Ironic had no update for these kinds, the honest shape would be immutability: an
`x-kubernetes-validations` `oldSelf == self` rule refusing the edit at admission, which is a far
better failure than a PXE-looping blade. **Measured against the vendor, that is wrong.**

| path | PATCH? | floor |
|---|---|---|
| `/v1/ports/{port_id}` | yes, `pxe_enabled` in `PATCH_ALLOWED_FIELDS` | field since mv **1.19** |
| `/v1/portgroups/{portgroup_ident}` | yes | resource since mv **1.24** |
| `/v1/deploy_templates/{id}` | yes | mv **1.55 or 1.57** -- upstream docs disagree and neither is picked here |

We pin **1.109**, above every floor. **Our OAS declares only `get`, `post`, `get{uuid}`,
`delete{uuid}`** for each kind, so the missing update is a gap in **our document, not in Ironic**
-- the "a declaration is not the vendor" rule running in the *under*-declaring direction, which
is the direction nobody looks. An immutability rule would have refused at admission an edit the
vendor would have honoured.

##### Trap 3 — the body is an array, and the media type is taken from the document

Ironic's PATCH body is an **RFC 6902 JSON Patch document**: a top-level array of
`{op, path, value}`. Two independent things must hold.

**A floor of `RDC >= 0.43.0.`** `requestTransform` is a whole-document jq program applied after
the body is assembled, and jq can emit an array -- but a map-only type assertion rejected it, so
a transform producing RFC-6902 was *reachable, documented and non-functional*, dying one layer
later as `invalid body type: []interface {}`. Fixed in `82d79a1e` (2026-10-30), first released in
**0.43.0**. Below that this fix is a **second** no-op that also passes a naive test. This repo
already documents an `RDC >= 0.26.1` floor for credential-header redaction and **pins no RDC
version at all**, so both floors are prose. Check the running tag before building.
A deliberate detail: an empty ops array `[]` is NOT treated like an unset body `{}` -- `[]` is a
well-formed no-op patch and does reach the server.

**The media type must be declared, and declared alone.** `Content-Type` is derived from the OAS
operation, not from the body shape, so a document declaring `application/json` while sending an
ops array produces the right body with the wrong label: a strict server answers 415, **a lenient
one accepts a patch document as a plain object**. The resolver prefers an exact
`application/json` first and otherwise takes the single declared entry, so:

```yaml
requestBody:
  content:
    application/json-patch+json:    # the ONLY entry -- declaring both lets application/json win
      schema: ...
```

##### The fix, in the order it has to happen

1. Add the three PATCH operations to `oas/ironic-{port,portgroup,deploy-template}.yaml`, with
   `application/json-patch+json` as the only declared media type.
2. Declare `action: update` in each RestDefinition. **This is what opens the update branch** --
   `May(Update)` becomes true.
3. Add a `requestTransform` to shape the assembled body into an ops array. **Cause and shape,
   each doing only its own work**: `update` causes the request, the transform shapes it. The
   transform was never the thing that could make the call happen.
4. Verify by asserting the update branch ran against an **existing** resource, and by reading the
   value back from Ironic directly. Status is secondary and events are not evidence: the emitter
   here is rdc, so the 1024-byte note cap depends on **rdc's** plumbing version, not the cdc's.

**#171 undercounts the affected kinds.** A census of all seven RestDefinitions: `node` and
`power` declare `update`; `allocation`, `deploy-template`, `port`, `portgroup` and `provision` do
not. The issue names three. **`allocation` has the same `findby`+`create`+no-update shape** and
`provision` declares only `findby`+`create`.
