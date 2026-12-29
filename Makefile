# openstack-ironic-operator - Ironic + Krateo integration
.PHONY: help apply-oas apply-restdef deploy-ironic validate-chart \
        kind-up kind-down local-up local-down ironic-up ironic-image ironic-down ironic-forward smoke-test kubeconfig \
        ironic-backend-direct ironic-backend-local sweep-uncovered-rules check-sweep-selftest check-chart-selection-selftest test-chart-selection check-meta-screen-arms check-release-notes-fallback release-notes-fallback-live

HELM_NAMESPACE ?= default
IRONIC_NS ?= openstack
SCRATCH_CONF ?= /tmp/ironic.conf.redfish

# --- Local test environment (isolated kind cluster; never touches ~/.kube/config) ---
KIND_CLUSTER ?= ironic-kog
KUBECONFIG_FILE ?= local/kubeconfig.$(KIND_CLUSTER)
KCTX := kind-$(KIND_CLUSTER)
KUBECTL := kubectl --kubeconfig $(KUBECONFIG_FILE) --context $(KCTX)
HELMK := helm --kubeconfig $(KUBECONFIG_FILE) --kube-context $(KCTX)

# ---------------------------------------------------------------------------------
# TARGETS NOTHING EXERCISES -- a SNAPSHOT taken 2026-11-12, not a guarantee.
#
# Asking "what ships that nothing exercises" of this Makefile found 43 targets, of
# which 8 are referenced by no prerequisite, no CI workflow, no doc and no script:
#
#     check-schema-warnings
#     deploy-chart        (removed 2026-11-25 with baremetal-lifecycle)
#     deploy-ironic
#     ironic-down
#     lab-down
#     lab-up
#     template-chart      (removed 2026-11-25 with baremetal-lifecycle)
#     validate-chart
#
# Only one of them was a real defect: LAB_CLUSTER named `ironic-lab`, a cluster that
# does not exist, so `lab-up` would have built a second empty one and `lab-down` was
# a no-op reading as "delete my lab". Fixed, and `lab-down` is now guarded.
#
# THE REST ARE UNPROVEN RATHER THAN BROKEN, and the distinction matters. Every path
# their recipes name resolves -- but that is a weak test: the rot this repo has
# actually hit was a MISSING LIST ITEM (`apply-restdef` omitted power while NodePower
# was live) and a MISSING SECRET (`local-up` left every controller a credential it
# could not resolve). Neither is a bad path, so a static check cannot see either.
#
# Treat anything on this list as never having been run. If you run one and it works,
# say so somewhere -- a target referenced by a doc leaves this list and gains a
# witness. A target that is broken and never run is indistinguishable from one that
# works, which is how all four of this week's Makefile defects survived.
#
# The list is deliberately NOT enforced by a screen. It would have to be
# hand-maintained, and a hand-maintained list of hand-maintained lists is where this
# started.
# ---------------------------------------------------------------------------------
# PROTECT_LAB -- a refusal shared by every target that deletes a kind cluster.
#
# DEFINED ONCE ON PURPOSE. `lab-down` and `local-down` both resolve to
# `kind delete cluster --name ironic-kog` by default, and two copies of a safety
# check is exactly the hand-maintained duplication this Makefile has already been
# bitten by four times. Call it with $(call PROTECT_LAB,<cluster>).
#
# WHY ironic-kog SPECIFICALLY. On a fresh machine `make local-up` creates a
# disposable cluster of that name and `local-down` removing it is correct. On THIS
# machine that name belongs to a long-lived lab holding 8 provisioned blades, 16
# Ports, a 3+4 HA Kubernetes cluster and 32 Ready CRs. The chart inputs are in git;
# the PROVISIONED state is not, so a rebuild is hours and `kind delete` cannot be
# undone. Diego, asked directly 2026-11-11: keep it stopped, do not delete.
#
# So the refusal is overridable and SAYS SO, because for most readers it will be a
# false alarm about their own throwaway cluster.
define PROTECT_LAB
@if [ "$(1)" = "ironic-kog" ] && [ "$(I_MEAN_IT)" != "1" ]; then \
		echo "REFUSING to delete kind cluster '$(1)'."; \
		echo ""; \
		echo "  On this machine that name is a long-lived lab: 8 provisioned blades,"; \
		echo "  16 Ports, a 3+4 HA Kubernetes cluster, 32 Ready CRs. The provisioned"; \
		echo "  state is NOT in git, so a rebuild is hours and this cannot be undone."; \
		echo ""; \
		echo "  To free its resources instead (0 CPU, 0 memory, fully resumable):"; \
		echo "      docker stop $(1)-control-plane"; \
		echo ""; \
		echo "  If '$(1)' is your own disposable cluster and you mean to destroy it,"; \
		echo "  re-run the same target with I_MEAN_IT=1"; \
	exit 1; \
fi
endef

help:
	@echo "Targets:"
	@echo "  apply-oas      - Create ConfigMap with OAS in cluster"
	@echo "  apply-restdef  - Apply RestDefinition (requires apply-oas first)"
	@echo "  validate-chart - Render the live chart, assert the BaremetalNode CR is there"
	@echo "  deploy-ironic  - Helm install Ironic with overrides (req: openstack-helm repo, backends)"
	@echo "Local test env (isolated kind cluster, never touches ~/.kube/config):"
	@echo "  local-up       - Full local stack: kind + Ironic + Krateo + RestDefinition"
	@echo "  krateo-up      - Install Krateo KOG (oasgen) + composition (core) providers"
	@echo "  restdef-up     - Apply OAS ConfigMaps + RestDefinitions (Node + Port + NodeProvision) + singleton Node/PortConfiguration"
	@echo "  ironic-up      - (Re)deploy standalone Ironic into the kind cluster"
	@echo "  composition-up - Host the chart + install the CompositionDefinition (real cdc path)"
	@echo "  composition-demo - Create a fake-hardware BaremetalHost; cdc walks it to active"
	@echo "  bifrost-up     - Point the operator at a remote standalone Ironic (BIFROST_URL=http://host:6385)"
	@echo "  ironic-backend-direct - Point Service/ironic at IRONIC_BACKEND_MANIFEST's endpoint"
	@echo "  ironic-backend-local  - Point Service/ironic at the in-cluster fake Ironic"
	@echo "Dedicated lab cluster (WireGuard tunnel runs in-cluster, host networking untouched):"
	@echo "  lab-up         - Spin up a separate kind cluster with WG + Keystone proxy + operator"
	@echo "  lab-down       - Delete the lab kind cluster"
	@echo "  ironic-forward - Port-forward Ironic API to localhost:6385"
	@echo "  smoke-test     - Drive a fake node enroll->active against local Ironic"
	@echo "  local-down     - Delete the local kind cluster"

apply-oas:
	KUBECTL="$(KUBECTL)" ./scripts/create-ironic-oas-configmap.sh $(IRONIC_NS)

apply-restdef: apply-oas
	# All SEVEN definitions. restdefinition-power was once missing here while
	# being live in the cluster, so `apply-restdef` silently left the NodePower
	# definition at whatever an earlier apply had put there.
	#
	# allocation / deploy-template / portgroup were added 2026-11-12. They had
	# shipped for months with nothing installing them, nothing referencing them
	# from a chart and no test touching them -- and the note that used to live
	# here said "add them here when they are", which is what this is.
	# scripts/check-restdefinition-shape.py screens all seven statically; it
	# found these three structurally sound, and better formed than the live ones.
	$(KUBECTL) apply -f manifests/restdefinition-node.yaml
	$(KUBECTL) apply -f manifests/restdefinition-port.yaml
	$(KUBECTL) apply -f manifests/restdefinition-provision.yaml
	$(KUBECTL) apply -f manifests/restdefinition-power.yaml
	$(KUBECTL) apply -f manifests/restdefinition-allocation.yaml
	$(KUBECTL) apply -f manifests/restdefinition-deploy-template.yaml
	$(KUBECTL) apply -f manifests/restdefinition-portgroup.yaml

# deploy-chart, package-chart and template-chart removed 2026-11-25 with the
# baremetal-lifecycle chart they operated. Each named that chart directly and
# nothing else, and none was in `check:`. To render the live chart use
# validate-chart below; for packaging, CI does its own `helm package` over every
# chart directory.

# BROKEN FROM 2026-06-11 TO 2026-11-22, and nothing noticed because `check:` does not
# run this target -- only `make help` advertised it. Two separate defects:
#
#   1. It rendered the DEPRECATED baremetal-lifecycle chart without setting
#      instance_info, so helm aborted at node.yaml:6 and the FIRST recipe line exited
#      1. The target could not reach its second line, let alone pass.
#   2. That second line asserted `grep -q "kind: Node"` -- an UNANCHORED PREFIX that
#      also matches `kind: NodePower` and `kind: NodeProvision`. Measured: a
#      NodePower-only render satisfies it. So even once reachable it was true for
#      free, exactly the failure its sibling assertion at `ironic-image` warns about.
#
# Now renders the LIVE chart and anchors the kind. The screen CI actually runs is
# scripts/check-chart-renders.py (in `check:`), which covers both arms across every
# chart; this stays a convenience target rather than a second implementation.
validate-chart:
	@helm template baremetal-host ./charts/baremetal-host \
		-n $(HELM_NAMESPACE) \
		--set nodeName=test-node \
		--set driver=redfish > /dev/null && echo "Chart templates render OK"
	@helm template baremetal-host ./charts/baremetal-host -n $(HELM_NAMESPACE) \
		--set nodeName=test-node --set driver=redfish \
		| grep -qE '^kind: BaremetalNode$$' && echo "BaremetalNode CR present: OK"

# Deploy Ironic via openstack-helm (requires: helm repo add openstack-helm, rabbitmq/mariadb/memcached/keystone/glance/neutron)
deploy-ironic:
	$(HELMK) upgrade --install ironic openstack-helm/ironic \
		--namespace=$(IRONIC_NS) \
		-f deploy/values/ironic-overrides.yaml

# --- Local test environment ----------------------------------------------------
# An isolated kind cluster + standalone Ironic (official openstack-helm image, fake
# drivers, noauth). All kubectl/helm calls use --kubeconfig $(KUBECONFIG_FILE) and
# --context $(KCTX), so the default ~/.kube/config is never touched.

kubeconfig:   # (re)write the isolated kubeconfig for the kind cluster
	kind export kubeconfig --name $(KIND_CLUSTER) --kubeconfig $(KUBECONFIG_FILE)

KIND_CONFIG   ?= local/kind-config.yaml
# kind's own readiness bound, separate from the kubeadm timeouts in KIND_CONFIG and not
# reachable from them. On an emulated amd64 node (KIND_PLATFORM, forced because the
# airshipit images publish no linux/arm64) the control plane needs well over the 60s
# default, and the failure reads as a cluster that would not come up rather than as a
# deadline that was too short.
KIND_WAIT     ?= 300s

kind-up:      # create the local kind cluster (idempotent; isolated kubeconfig)
	@kind get clusters 2>/dev/null | grep -qx $(KIND_CLUSTER) || \
		kind create cluster --name $(KIND_CLUSTER) --kubeconfig $(KUBECONFIG_FILE) \
			--config $(KIND_CONFIG) --wait $(KIND_WAIT)
	@kind export kubeconfig --name $(KIND_CLUSTER) --kubeconfig $(KUBECONFIG_FILE) >/dev/null
	@echo "kubeconfig=$(KUBECONFIG_FILE) context=$(KCTX)"

IRONIC_IMAGE ?= quay.io/airshipit/ironic:2026.2-ubuntu_resolute

ironic-image: # pull the Ironic image for the node's platform and side-load it
	# The airshipit Ironic images are published for linux/amd64 ONLY. On an
	# arm64 host, containerd inside the kind node refuses the pull with
	# "no match for platform in manifest: not found", so `ironic-up` could
	# never work on a fresh Apple Silicon cluster -- measured 2026-11-04.
	#
	# The long-lived lab cluster worked only because the image had been
	# side-loaded by hand at some point, and NOTHING in this repo recorded
	# that step. So the documented path was broken while a working cluster
	# sat beside it as evidence that it was fine.
	#
	# --platform is explicit rather than inherited: on an arm64 host the
	# daemon would otherwise pick the host platform and fail the same way.
	docker pull --platform linux/amd64 $(IRONIC_IMAGE)
	kind load docker-image $(IRONIC_IMAGE) --name $(KIND_CLUSTER)
	# Assert it actually landed: `kind load` exits 0 on some no-ops, and a
	# missing image here reappears later as an ImagePullBackOff that looks
	# like a registry problem.
	# Match repo AND tag. Grepping the repo alone would pass on any stale
	# ironic tag already in the node -- an assertion that is true for free,
	# which is the failure mode this assertion exists to prevent.
	@docker exec $(KIND_CLUSTER)-control-plane crictl images \
		| grep -q "$(word 1,$(subst :, ,$(IRONIC_IMAGE))).*$(word 2,$(subst :, ,$(IRONIC_IMAGE)))" \
		|| { echo "FATAL: $(IRONIC_IMAGE) not present in $(KIND_CLUSTER) after kind load" >&2; exit 1; }

ironic-up: ironic-image  # deploy standalone Ironic (fake drivers, noauth) into the kind cluster
	$(KUBECTL) apply -f local/ironic-standalone.yaml
	$(KUBECTL) -n $(IRONIC_NS) create configmap ironic-config \
		--from-file=ironic.conf=local/ironic.conf --dry-run=client -o yaml | $(KUBECTL) apply -f -
	$(KUBECTL) -n $(IRONIC_NS) rollout restart deploy/ironic
	$(KUBECTL) -n $(IRONIC_NS) rollout status deploy/ironic --timeout=240s

sushy-pod:   # just the Redfish BMC pod -- NO cluster-wide change
# THE PREFERRED ROUTE SINCE 2026-11-15, and the one the arms should use.
# local/ironic.conf already ENABLES redfish (`enabled_power_interfaces =
# fake,redfish`) while leaving both defaults `fake`, and local-up installs that
# file verbatim. So a node can ask for `power_interface: redfish` by itself --
# the field exists in oas/ironic-node.yaml -- and every other node stays fake.
# Nothing cluster-wide moves and Ironic does not restart, which also saves the
# 240s rollout `sushy-up` spends.
#
# WHY THIS IS A CORRECTNESS MATTER AND NOT A TIDINESS ONE: `sushy-up` switches
# `default_management_interface` as well. Under it, a node that explicitly asks
# for FAKE power still inherits REDFISH management -- and a node with no redfish
# `driver_info` is then carrying an interface it cannot satisfy. An arm that wants
# a fake node and a redfish node SIDE BY SIDE in one cluster must use this target.
# `management_interface` is deliberately absent from the node OAS, so there is no
# per-node way to opt back out; leaving the default alone is the only clean route.
#
# A side benefit worth stating: with the default left at `fake`, a node reading
# back `power_interface=redfish` can ONLY have got there through the per-node
# field, so any arm using this target also verifies that field end to end.
	$(call PROTECT_LAB,$(KIND_CLUSTER))
	@grep -q '^enabled_power_interfaces = .*redfish' local/ironic.conf || \
		{ echo "GUARD: redfish is not in enabled_power_interfaces -- a per-node request would be rejected, not honoured"; exit 1; }
	@grep -q '^default_power_interface = fake$$' local/ironic.conf || \
		{ echo "GUARD: default_power_interface is not fake -- this target's premise (defaults untouched) does not hold"; exit 1; }
	$(KUBECTL) apply -f local/sushy-emulator.yaml
	$(KUBECTL) -n $(IRONIC_NS) rollout status deploy/sushy-emulator --timeout=180s
	@echo "redfish BMC up; cluster defaults untouched. Ask per node: spec.power_interface: redfish"

sushy-up: sushy-pod   # ... and ALSO switch Ironic's cluster defaults to redfish
# NOT part of local-up, on purpose: nothing in the default stack needs a BMC, and
# an idle emulator is one more pod on a contended host.
#
# THE DEFAULT SWITCH IS NOW A CONVENIENCE, NOT THE ONLY ROUTE. It was the only
# route until 2026-11-15: `BaremetalNode` could not express `power_interface`, so
# the sole way to put a node on the redfish power driver through the KOG path was
# to make it Ironic's cluster DEFAULT.
#
# Use this only when you want an UNMODIFIED fixture to land on redfish -- which is
# what arms 1-5 wanted. For anything that needs two interfaces at once, use
# `sushy-pod` and set the field per node. It remains a whole-cluster change, so
# the lab guard stays: throwaway clusters only.
	sed -e 's/^default_power_interface = fake$$/default_power_interface = redfish/' \
	    -e 's/^default_management_interface = fake$$/default_management_interface = redfish/' \
	    local/ironic.conf > $(SCRATCH_CONF)
	@grep -q '^default_power_interface = redfish$$' $(SCRATCH_CONF) || \
		{ echo "SUBSTITUTION FAILED: default_power_interface not switched"; exit 1; }
	@grep -q '^default_management_interface = redfish$$' $(SCRATCH_CONF) || \
		{ echo "SUBSTITUTION FAILED: default_management_interface not switched"; exit 1; }
	$(KUBECTL) -n $(IRONIC_NS) create configmap ironic-config \
		--from-file=ironic.conf=$(SCRATCH_CONF) --dry-run=client -o yaml | $(KUBECTL) apply -f -
	$(KUBECTL) -n $(IRONIC_NS) rollout restart deploy/ironic
	$(KUBECTL) -n $(IRONIC_NS) rollout status deploy/ironic --timeout=240s
	@echo "redfish BMC at http://sushy-emulator.$(IRONIC_NS).svc:8000 -- the system UUID is"
	@echo "an undocumented constant of this image's fake driver -- discover it from"
	@echo "/redfish/v1/Systems rather than pinning it to one image digest."

ironic-down:  # remove standalone Ironic from the kind cluster
	-$(KUBECTL) delete -f local/ironic-standalone.yaml

ironic-forward: # port-forward the Ironic API to localhost:6385 (run in a separate shell)
	$(KUBECTL) -n $(IRONIC_NS) port-forward svc/ironic 6385:6385

smoke-test:   # drive a fake node enroll->active against the local Ironic (CLEANUP=1 to delete after)
	@$(KUBECTL) -n $(IRONIC_NS) port-forward svc/ironic 6385:6385 >/tmp/ironic-pf.log 2>&1 & \
	pf=$$!; sleep 4; \
	IRONIC_API=http://localhost:6385 CLEANUP=$${CLEANUP:-1} ./scripts/smoke-test-ironic.sh; rc=$$?; \
	kill $$pf 2>/dev/null; exit $$rc

# 2.13.65, corrected 2026-11-09 -- the number BELOW the comment was 2.13.62 and
# the cluster had been running 2.13.65 since 2026-11-05, so this pin had become a
# DOWNGRADE waiting for the next `make krateo-up`. Forensics, since `kubectl set
# image` records no change-cause:
#
#   managedFields   manager=helm        2026-11-04T21:08Z  owns containers
#                   manager=kubectl-set 2026-11-05T12:03Z  owns .image
#   ReplicaSets     rev 10  2.13.62  replicas=0   <- what helm last applied
#                   rev 11  2.13.65  replicas=1   <- what actually runs
#   helm manifest   core-provider:2.13.62        <- what helm still believes
#
# So `helm upgrade --version 2.13.62` would have reverted the composition engine
# and reported success. The upgrade was deliberate and is recorded in
# docs/IMPLEMENTATION.md §9.20 (adoption variants + the readinessProbe 2.13.65
# adds to each generated cdc Deployment) -- I asked who set it before reading my
# own repo, which had the answer.
#
# WHAT THE NEXT RUN ALSO CHANGES: core-provider and chart-inspector already run
# 2.13.65, but the five generated cdc controllers still run
# composition-dynamic-controller:2.13.62, because core-provider spawns them from
# the image reference helm gave it. Chart 2.13.65 carries 2.13.65 for all three
# (measured with `helm template --kube-version 1.36.1`), so this pin converges
# the cdc controllers too. That is the intent, not a side effect.
#
# A note on reading this state: `helm get manifest` is what helm BELIEVES, not
# what runs. I reported chart-inspector as 2.13.62 from it while the cluster ran
# 2.13.65. Read the Deployment.
#
# The CHANGE OF SOURCE below matters as much as the number. This said 1.0.0, installed from the https://charts.krateo.io
# index -- and that index's newest core-provider chart IS 1.0.0 (appVersion
# 1.0.0), a different and older lineage from the 2.13.x this cluster actually
# runs, which the index does not carry at all. So `make krateo-up` would have
# REPLACED a working composition engine with a years-old one, in the same way
# the comment below describes for oasgen, and for the same reason: the real
# releases live in the OCI registry.
#
# Found by not running the target. I needed to upgrade oasgen only, read what
# krateo-up would also touch, and checked the installed version first -- which
# is also how I learned this cluster is 2.13.62 and not the 2.13.59 I had been
# telling people and had named a branch after.
#
# Not just ours: the core-provider session measured that index afterwards and
# found 71 core-provider versions there, newest 1.0.1-rc1 / 1.0.0, NO 2.x at
# all, and no core-provider-crds chart -- which is why the CRDs line above also
# has to come from OCI. Their own README example pinned a stale 2.12.4, the same
# trap from the right registry. Being fixed upstream in
# krateo-platformops/core-provider#389 ("install the current release from OCI,
# and warn off the charts.krateo.io index"), open as of 2026-11-07. Until that
# lands, assume any core-provider or oasgen version you find in that index is
# the wrong lineage rather than merely old.
# 2.13.160 adopted 2026-12-05, Diego's call, BECAUSE adopting oasgen/rdc 1.8.3 earlier the
# same day made this pin load-bearing in a way it had not been. Measured by the core-provider
# session, reading rdc 1.8.3's condition/condition.go against childhealth.go per tag: with rdc
# 1.8.3 under a 2.13.65 cdc, SIX Ready=False reasons that rdc means as "this will not progress
# on its own" are read as CONVERGING, leaving a composition silently stuck in Creating with
# nothing alerting.
#   rdc 1.8.3 reason                                  2.13.65 reads   first mapped in
#   CreateUnreachable                                 converging      2.13.96
#   NoCreateVerbDeclared                              converging      2.13.96
#   NoIdentifierRecorded                              converging      2.13.99
#   CreateRefusedPersistently                         converging      2.13.125
#   SpecChangeNoUpdateVerb / SpecChangeOutsideCompareScope  converging 2.13.156
#   CreateFailed / UpdateFailed / AuthorizationDenied / DriftNotConverging -> failed already
# So the floor that reads ALL of 1.8.3's terminal reasons as failed is 2.13.156. 2.13.160 is
# the latest release and the one with fleet evidence (core-provider reports it verified and
# running on 057), which is why the pin is 2.13.160 and not the bare floor.
# AssumedUpToDate is Ready=TRUE in 1.8.3, so a 2.13.65 cdc already reads it as healthy; only
# its dedicated arm arrived later (2.13.104). That one was never a gap.
# SCOPE OF THAT MEASUREMENT, stated because it bounds what this pin fixes: it covers the
# reasons in rdc's condition.go ONLY. Reasons written by unstructured-runtime itself, such as
# the observe-failure family, are not in that file and are not covered. And it was read from
# the tags, not from a live run.
# Verified before changing the pin, index digests via `buildx imagetools inspect --raw |
# shasum -a 256`:
#   core-provider                   sha256:559a355c075f77e69e3f9e206dbfdc71ab7a1c5c43f5ad572a7411a0664c40f7
#   composition-dynamic-controller  sha256:f422b43cfc2c225b64094fc597c0c7e8bf4bd7217d9cddfae18fc9b680dd809c
# Chart pulls: 2.13.160 -> 40397 bytes, 2.13.156 -> 39578, 2.13.65 -> 26193 (positive
# control), 99.99.99 -> refused (negative control). The chart carries
# composition-dynamic-controller on the empty-tag/appVersion idiom, so moving the chart version
# moves the spawned cdc image too -- which is the half that matters, since core-provider spawns
# those controllers from the image reference helm gave it (see the note above).
# MUST come from the OCI registry, never the charts.krateo.io index: that index carries only
# the 1.0.x lineage and NO 2.x at all, so a version-only bump against it would cross lineages.
# NOT YET INSTALLED: the lab is still on 2.13.65 and this pin is now AHEAD of it rather than
# behind, the safe direction. The pin moving is not the lab moving.
# Still true after the correction, and it is why this cost a PR edit rather than a stuck
# cluster: nothing has rolled, so the forbidden jump was never taken.
# CORRECTION, before anything rolled: 2.13.65 -> 2.13.160 IN ONE STEP IS FORBIDDEN by the
# vendor's own documentation, and this pin read 2.13.160 for about fifteen minutes. Caught by
# the core-provider session, who volunteered it as their own omission rather than waiting to be
# asked. Verified at the primary source, core-provider docs/usage.md section "Upgrading to
# 2.13.159 or later (provider-runtime v1.28.0)", and then independently against each tag's
# go/core-provider/go.mod rather than taking the table on trust:
#   tag        provider-runtime   finalizer the runtime ADDS            removes
#   2.13.65    v1.7.2             finalizer.managedresource.krateo.io   old name only
#   2.13.156   v1.25.0            finalizer.managedresource.krateo.io   old name only
#   2.13.158   v1.27.0            finalizer.managedresource.krateo.io   BOTH names
#   2.13.160   v1.28.0            managedresource.krateo.io/finalizer   BOTH names
# All four rows measured from go.mod at that tag; the doc's own table agrees.
# FORWARD RULE: a cluster must already run 2.13.157 or later, FULLY ROLLED OUT (one ReplicaSet,
# every pod on the new image), before 2.13.159+ is pinned. From 2.13.156 or older, go to
# 2.13.157 or 2.13.158 first -- either is a valid v1.27.0 intermediate -- wait for the rollout,
# then take 2.13.159+.
# BACKWARD RULE: once 2.13.159 has run, NEVER roll back below 2.13.157.
# WHY, because the failure is silent: after v1.28.0 runs, objects carry only the new finalizer
# name, and a pre-v1.27.0 build cannot remove a name it does not know -- so deleting such an
# object hangs in Terminating WITH NO EVENT AND NO ERROR. v1.27.0 removes both names, which is
# why 2.13.157 is the floor. And during a roll, a pre-v1.27.0 pod and a v1.28.0 pod write
# against each other one write per pass until one is gone, which is why the forward rule wants
# a full rollout and not merely a started one.
# SO THIS PIN IS 2.13.158, THE INTERMEDIATE, not the destination. Step two is 2.13.160, and it
# is gated on a VERIFIED rollout of this one: one ReplicaSet, every pod on the new image. Do
# not take step two from a pin bump alone.
# AND STEP TWO CLOSES NOTHING, which is worth knowing before anyone treats it as owed work.
# The six reasons sit on only FOUR distinct version boundaries -- 2.13.96 (two of them),
# 2.13.99, 2.13.125 and 2.13.156 -- and every one of those is at or below 2.13.158. So:
#   reasons closed at 2.13.158                    6 of 6
#   reasons closed ONLY by going on to 2.13.160   0
# 2.13.160 was chosen as the destination for being latest and having fleet evidence, not
# because it fixes anything 2.13.158 does not. Meanwhile step two is the step that CROSSES
# provider-runtime v1.28.0, after which rolling back below 2.13.157 is forbidden. So the
# ordering is not merely "intermediate then destination": the intermediate is where the benefit
# already is, and the destination is where the irreversibility starts. Step two needs its own
# reason, and "we were heading there" is not one.
# NOTE ON THE COUNT: six reasons, four boundaries. A first pass at this arithmetic printed
# "5 of 5" because the table keys the two SpecChange reasons together and 2.13.96 appears
# twice -- reasons and boundaries are different populations, and the collapsed key made the
# count of one read as the count of the other.
# DECIDED 2026-12-05, Diego's call, once the arithmetic above was in front of him: STOP AT
# 2.13.158. There is NO step two planned. The pin is not an intermediate parked on the way to
# 2.13.160 -- it is the destination, chosen because it carries the whole benefit and keeps the
# ability to roll back. Diego's earlier answer had been 2.13.160, taken before anyone had
# established that 2.13.160 closes nothing 2.13.158 does not; he changed it on the arithmetic,
# so this supersedes that choice rather than contradicting it.
# WHAT THIS MEANS FOR A FUTURE READER: do not take 2.13.159+ as owed work, and do not read the
# gap to latest as drift to be closed. Crossing provider-runtime v1.28.0 renames the finalizer
# on every managed object and forbids rolling back below 2.13.157 afterwards, so it needs a
# reason of its own -- some behaviour only available above 2.13.158 that we actually want. The
# forward and backward rules above stay recorded precisely so that whoever has that reason
# follows them, and scripts/check-core-provider-upgrade-path.py refuses the jump without a
# dated, digest-based record that the v1.27.0 build rolled out fully.
# 2.13.158 verified before pinning, index digests via `buildx imagetools inspect --raw |
# shasum -a 256`:
#   core-provider                   sha256:54b67545355b480b83b9beb00cdee8fb3e427bbe999e8d13d57ae6a99f5dabcd
#   composition-dynamic-controller  sha256:b89e1215689d7d9951dd918f9fb3256e1b06a05bd77ff9d91d18aef24dfaa68c
# Chart pull: 2.13.158 -> 40385 bytes (2.13.160 -> 40397, 2.13.65 -> 26193 positive control,
# 99.99.99 refused negative control).
# ON THE 057 EVIDENCE for 2.13.160, re-weighted after asking: core-provider calls it a partial
# proxy. It proves THE RELEASE WORKS -- a real multi-node GKE fleet, 90 CompositionDefinitions
# Ready=True, clean cdc replacement -- but NOT that this upgrade PATH works, because 057 came
# from 2.13.157, not from 2.13.65, and our shape is a single kind node with 7 generated
# controllers and 32 CRs under rdc 1.8.3. "The release works" is not "your jump works".
KRATEO_CORE_VERSION ?= 2.13.158
# The https://charts.krateo.io index stops at oasgen 0.11.1; the real releases
# live in the OCI registry, which is where the 0.47.0 install actually came
# from. Pinning the stale index version here meant `make krateo-up` would have
# silently reinstalled a years-old provider over a working one.
# 0.54.1, bumped from 0.50.0 on 2026-11-07. Not 0.52.0 (which is the first with
# #421) and emphatically not 0.53.0 or 0.54.0: a resource whose Configuration
# uses an `apiKey` security scheme IN A HEADER cannot read its credential on
# those two, so nothing reconciles and there is no workaround. This repo's OAS
# declares exactly that -- `securitySchemes: {apiKey: {type: apiKey, in: header,
# name: X-Auth-Token}}` with `security: [{apiKey: []}]` -- so 0.53.0 and 0.54.0
# are both unusable here. Reported by the oasgen-provider session, which
# corrected its own first answer that scoped the defect to 0.54.0 alone.
# Safe pins are therefore <= 0.52.0 or >= 0.54.1.
# 0.59.0 is what the lab ACTUALLY runs. This read 0.54.1 until 2026-11-12, five
# minor versions behind, so `make` would have DOWNGRADED a working cluster -- the
# same shape as the core-provider pin that was a downgrade waiting to happen.
# Found by scripts/check-restdefinition-shape.py needing a version to answer for:
# checks C and E depend on oasgen #421 (0.52.0), so the screen reads this pin, and
# a pin that disagrees with reality gives the wrong verdict rather than no verdict.
# 0.60.0 is released and NOT adopted here yet -- deliberately, it is unmeasured.
# 0.61.0 adopted 2026-11-12, Diego's call, with the index digest verified against
# what the oasgen-provider session published BEFORE installing:
#   oasgen-provider         sha256:ed4bb706a55bd0f483238780ccaa5aa63b4c21b342cccb064ddd45b818ef28c7
#   rest-dynamic-controller sha256:9a334aecbe2e9fd7a17d026f8cedf7c41a2961224dddaf0b1d1afa4577cd841f
# Computed with `buildx imagetools inspect --raw | shasum -a 256`, NOT with
# `docker manifest inspect -v`, which returns a list of PER-PLATFORM manifests --
# reading element [0] publishes the amd64 manifest as though it were the image.
# 0.61.0's per-platform manifest is 44bfa207, which is what a pod's imageID reports.
# 1.8.3 adopted 2026-12-05, Diego's call, to make #171's symptom land at the edit instead of
# at a PXE-looping blade. Prerequisite shipped FIRST on purpose: NodePatch now carries
# `driver` and `parent_node`, so the new SpecChangeOutsideCompareScope reporting arrives after
# the only chart-reachable field it would have flagged is gone. Without that order a values
# default rendering `driver: ipmi` over a redfish node would have turned a healthy node
# `Ready=False`.
# CORRECTION 2026-12-05, same day, and the consequence is the OPPOSITE of what the line above
# originally said. I wrote "which the cdc reads as failed". Measured false for this lab by the
# core-provider session, read per-tag from childhealth.go rather than from a cluster: at
# 2.13.65 those reasons hit the `default:` arm of `krateoReady` and return childConverging, so
# the PARENT composition reads converging (Ready=False/Creating), NOT failed. The mapping to
# failed first appears in 2.13.156 (#770, 3c8ac48b); the earlier SpecChangeNotApplied arm is
# #757. TerminalByDesign first appears in 2.13.99 (25422dc7), AssumedUpToDate in 2.13.104
# (b615b611), and the lab is on 2.13.65, below all of them.
# UPDATE same day: the PIN is now 2.13.160 (see KRATEO_CORE_VERSION), which maps all six of
# 1.8.3's terminal reasons to failed. The LAB is still 2.13.65 until an install runs, so
# everything above stays true of the lab right now.
# So on this lab the hazard is QUIETER AND ARGUABLY WORSE than a red composition: a dropped
# edit would leave the composition sitting in Creating forever, never failing, with nothing
# alerting. Below 2.13.156 the child's own Ready reason is the only place it is visible at all.
# The prerequisite ordering was still right -- more right, not less -- but it was right for a
# reason I had not measured when I wrote it down.
# THIS PIN WAS A DOWNGRADE WAITING TO HAPPEN, for the third time in this file: it read 0.61.0
# while the lab runs 0.99.0 (see the comment on check-spec-update-path), so `make krateo-up`
# would have rolled the lab BACKWARDS by many versions. Same shape as the two downgrades
# fixed on 2026-11-12, in the same two lines.
# Verified before changing the pin, index digests computed with
# `buildx imagetools inspect --raw | shasum -a 256` (NOT `docker manifest inspect -v`, which
# returns per-platform manifests -- reading element [0] publishes the amd64 manifest as the
# image):
# RE-MEASURED 2026-12-06 for the 1.8.5 bump. 1.8.3's digests are KEPT as the control that the
# method still reproduces a recorded number -- it did, byte-exact, which is what makes the 1.8.5
# digests below trustworthy rather than merely fresh:
#   oasgen-provider          1.8.5  sha256:cecec7f0e809d1719ff8e06b602d364ee4adec3e6c072e8d9e357bf524c24d7c
#   rest-dynamic-controller  1.8.5  sha256:55d7d97349c6cae787d2704be6cb18d1bb41211e633cf549c8eb2364acf03f2b
#   oasgen-provider          1.8.3  sha256:aedbad5b0f221785f38002751c85aad51d1ce65d734e03641008b7a0f03c3097  (control, reproduced)
#   rest-dynamic-controller  1.8.3  sha256:66581ecb2ef2f8472074142c1e1dfa5b46c83825b38aacfe59895c9e506e55ea
# A TAG IS NOT A PULLABLE VERSION, so the chart was pulled too, with both controls:
# oasgen-provider 1.8.5 pulled at 25219 bytes, 1.8.3 at 25221 and 0.61.0 at 12742 as positive
# controls, and 99.99.99 failed as the negative. 1.8.5 also satisfies the apiKey-in-header rule
# above (>= 0.54.1).
# The empty-tag convention was re-checked AT 1.8.5 rather than carried over, because the comment
# this replaces said to re-check it instead of assuming: 1.8.5 ships `image.tag: ""` and
# `rdc.image.tag: ""` with unchanged repositories and appVersion == version (1.8.5/1.8.5).
# Keeping both pins explicit stays correct.
# WHY 1.8.5 AND NOT 1.8.7 (current), Diego's call 2026-12-06: 1.8.4 and 1.8.5 fix things we can
# read and justify. 1.8.4 fixes a Helm wait that PASSED on 1.8.3 against a resource that was
# NEVER CREATED -- a false pass, and the exact class this repo spends its time on. 1.8.5 fixes a
# condition being set and then DISCARDED by the status write, whose own notes say "a feature
# shipped in 1.8.x did nothing". 1.8.6 and 1.8.7 ship `krateo-release-notes:fallback` bodies, so
# their deltas are UNDOCUMENTED -- a fallback body means the notes generator failed, NOT that
# nothing changed. Pinned on evidence, not on recency.
# NOT YET INSTALLED ON THE LAB: that needs one `heavy.sh` call (a kind cluster is a heavy job
# for its whole life) and host load1 was 32 against a gate of 8 with all three slots busy.
# Until that install runs, the lab is still on 0.99.0 and this pin is ahead of it rather than
# behind -- which is the safe direction.
# 1.20.0 adopted 2026-12-22, Diego's call: it is the first release with
# `conflictNotCreatedBody` (oasgen-provider#1330, part 1 of #1317), which lets a create verb say
# that Ironic's NodeLocked 409 means nothing happened. Without it a transition issued while
# Ironic still holds the node lock parks for good (#288; two of seven blades on 2026-12-22).
# Verified before changing the pin, with the anonymous ghcr.io token (helm and buildx on the Mac
# failed authorisation for EVERY version, 1.8.5 included, so they measured nothing). Index
# digests are sha256 of the raw index, the same method as above; it reproduced 1.8.5's and
# 1.8.3's recorded digests byte-exact, and 9.99.99 answered 404:
#   oasgen-provider          1.20.0  sha256:f1964cdfb6a66a1e04019e0e8beea06742dbc1086978313fcc41b0ed4c571b99
#   rest-dynamic-controller  1.20.0  sha256:10dc425562cf41393ca33cdf194c144a68c9f8fbae2927dfd1cc54b88f71c869
# The charts were pulled too: oasgen-provider 1.20.0 at 26900 bytes (1.8.5 at 25219, matching
# the number recorded above) and oasgen-provider-crds 1.20.0, whose RestDefinition CRD declares
# conflictNotCreatedBody. 1.20.0 still ships `image.tag: ""` and `rdc.image.tag: ""` with the
# same repositories and appVersion == version, and its values differ from 1.8.5's only in
# comments.
# Breaking changes 1.8.6..1.20.0, read against this repo: findby query parameters are no longer
# auto-filled (1.9.0) -- our seven findby verbs declare none, so at most an implicit filter stops
# being sent, which widens the list rather than narrowing it; pageNumber needs an end signal
# (1.14.0), a string status.observedGeneration is refused (1.16.0) and allowlist entries with
# userinfo are refused (1.19.0/1.20.0) -- none of the three is used here. 1.16.0 also makes a
# rollback past provider-runtime v1.28.0 unsafe (deletes hang on the new finalizer name), so
# this pin must not be lowered on a cluster that ran it.
# 1.24.0 adopted 2026-12-26, Diego's call: updating to 1.24.0 is recommended upstream. Never
# pin 1.23.0.
# Verified the same way, anonymous ghcr.io token, raw index sha256; the 1.20.0 digests above
# reproduced byte-exact and 9.99.99 answered 404:
#   oasgen-provider          1.24.0  sha256:8665892006e280cde77275973b9e0eaa7d3daa93c8c823b9b5db0b9e12caff3f
#   rest-dynamic-controller  1.24.0  sha256:b5b38a53655adae591a3d5a114a8b7cc8f65f3fca108adf5917bf7b5e1c80837
# Chart oasgen-provider 1.24.0 pulled at 28688 bytes (1.20.0 again at 26900): appVersion ==
# version, values identical to 1.20.0 outside comments. From 1.21.0 `rdc.image.tag` defaults to
# the chart's appVersion; the explicit pin below still overrides it and is kept equal.
# Breaking changes 1.21.0..1.24.0, read against this repo: all generated controllers restart once
# on upgrade (1.21.0); downgrading the CRD chart prunes the new optional `omitUnchanged`, which
# nothing here sets (1.21.0); upgrading with async operations in flight can duplicate vendor
# resources (1.22.0) -- no RestDefinition here declares an async block, and the lab installs a
# fresh cluster per run.
# NO CI JOB INSTALLS THIS PIN: the proof that it works with these RestDefinitions is the
# lab run, which installs it with `make krateo-up`.
KRATEO_OASGEN_VERSION ?= 1.24.0
# Kept explicit and equal rather than letting the chart default it. The 0.54.1
# chart ships `rdc.image.tag: ""`, the helm idiom for "use appVersion", so the
# default would resolve to the same thing -- but silently, and a future chart
# could change what empty means. Both image tags verified present in GHCR
# before this bump, because a tag that does not exist fails as ImagePullBackOff
# several minutes into `helm --wait`.
# 0.54.1 until 2026-11-12, while the lab ran rdc 0.59.0 on all four generated
# controllers -- a SECOND downgrade waiting to happen, in the line directly above the
# provider pin that had the same defect and was fixed hours earlier. I corrected one
# pin and did not audit its neighbour: checks on the value you changed pass by
# construction, and the damage is in what you inherited.
KRATEO_RDC_VERSION    ?= 1.24.0
# Both pins VERIFIED ON THE LAB 2026-11-12: provider and all seven generated
# controllers rolled to 0.61.0, 32 CRs survived uid-for-uid at 32/32 Ready, and the
# running pod's imageID matched the index digest verified before install.
KRATEO_OCI            ?= oci://ghcr.io/krateo-platformops/charts

krateo-up:    # install Krateo KOG (oasgen-provider) + composition engine (core-provider)
	helm repo add krateo https://charts.krateo.io 2>/dev/null || true
	helm repo update krateo
	$(HELMK) upgrade --install krateo-core-provider-crds $(KRATEO_OCI)/core-provider-crds \
		-n krateo-system --create-namespace --version $(KRATEO_CORE_VERSION) --wait --timeout 5m
	$(HELMK) upgrade --install krateo-core-provider $(KRATEO_OCI)/core-provider \
		-n krateo-system --create-namespace --version $(KRATEO_CORE_VERSION) --wait --timeout 6m
	$(HELMK) upgrade --install krateo-oasgen-provider-crds $(KRATEO_OCI)/oasgen-provider-crds \
		-n krateo-system --create-namespace --version $(KRATEO_OASGEN_VERSION) --wait --timeout 5m
	$(HELMK) upgrade --install krateo-oasgen-provider $(KRATEO_OCI)/oasgen-provider \
		-n krateo-system --version $(KRATEO_OASGEN_VERSION) \
		--set rdc.image.registry=ghcr.io/krateo-platformops \
		--set rdc.image.repository=rest-dynamic-controller \
		--set rdc.image.tag=$(KRATEO_RDC_VERSION) \
		--set rdc.image.pullPolicy=IfNotPresent \
		--wait --timeout 8m
	$(KUBECTL) -n krateo-system get pods

restdef-up:   # apply OAS ConfigMaps + all SEVEN RestDefinitions + endpoint singletons
	KUBECTL="$(KUBECTL)" ./scripts/create-ironic-oas-configmap.sh $(IRONIC_NS)
	$(KUBECTL) apply -f manifests/restdefinition-node.yaml
	$(KUBECTL) apply -f manifests/restdefinition-port.yaml
	$(KUBECTL) apply -f manifests/restdefinition-provision.yaml
	$(KUBECTL) apply -f manifests/restdefinition-power.yaml
	$(KUBECTL) apply -f manifests/restdefinition-allocation.yaml
	$(KUBECTL) apply -f manifests/restdefinition-deploy-template.yaml
	$(KUBECTL) apply -f manifests/restdefinition-portgroup.yaml
	$(KUBECTL) -n $(IRONIC_NS) wait --for=condition=Ready restdefinition/ironic-node --timeout=180s
	$(KUBECTL) -n $(IRONIC_NS) wait --for=condition=Ready restdefinition/ironic-port --timeout=180s
	$(KUBECTL) -n $(IRONIC_NS) wait --for=condition=Ready restdefinition/ironic-node-provision --timeout=180s
	$(KUBECTL) -n $(IRONIC_NS) wait --for=condition=Ready restdefinition/ironic-node-power --timeout=180s
	$(KUBECTL) -n $(IRONIC_NS) wait --for=condition=Ready restdefinition/ironic-allocation --timeout=300s
	$(KUBECTL) -n $(IRONIC_NS) wait --for=condition=Ready restdefinition/ironic-deploy-template --timeout=180s
	$(KUBECTL) -n $(IRONIC_NS) wait --for=condition=Ready restdefinition/ironic-portgroup --timeout=180s
	# Singleton NodeConfiguration + PortConfiguration. Applied AFTER the RestDefinitions are
	# Ready so the *Configuration CRDs exist. Kept OUT of the per-node chart (then
	# baremetal-lifecycle, retired 2026-11-25; now baremetal-host) so RDC
	# can still resolve spec.configurationRef during the per-node delete drain (see
	# manifests/nodeconfiguration-ironic.yaml header for the orphan-on-uninstall race).
	$(KUBECTL) apply -f manifests/nodeconfiguration-ironic.yaml
	$(KUBECTL) apply -f manifests/portconfiguration-ironic.yaml
	# The three added 2026-11-12. Installing a KOG kind is THREE objects, not two:
	# the OAS ConfigMap, the RestDefinition, AND a Configuration of that kind's own
	# generated *Configuration type. Without the third the controller cannot resolve
	# the endpoint or the credential and the CR sits with NO STATUS AT ALL -- no
	# uuid, no conditions. Measured: all three kinds did exactly that for 180s.
	$(KUBECTL) apply -f manifests/allocationconfiguration-ironic.yaml
	$(KUBECTL) apply -f manifests/deploytemplateconfiguration-ironic.yaml
	$(KUBECTL) apply -f manifests/portgroupconfiguration-ironic.yaml
	# THE TRANSITION CONFIGURATIONS, added 2026-11-12, and without them NOTHING
	# PROVISIONS. This one file holds BOTH NodeProvisionConfiguration and
	# NodePowerConfiguration (two documents, both named ironic-endpoint), and it was
	# applied by NO target -- zero mentions anywhere in this Makefile.
	#
	# Measured on a fresh cluster built by `make local-up`: 5 Configuration objects
	# present, nodeprovisionconfigurations=0, nodepowerconfigurations=0. Every
	# transition CR the charts render then fails to reconcile:
	#
	#   alloc01-manage  Ready=Unknown/ObserveFailed  Synced=False/ReconcileError
	#   observe failed: nodeprovisionconfigurations... "ironic-endpoint" not found
	#
	# so a node sits at `enroll` forever. 40 reconciles rendered `target: manage`
	# every time and none of them could be observed. The provisioning state machine --
	# the core of this product -- is dead on any new install.
	#
	# The lab does not show it because these two were applied there by hand long ago.
	# I added the three Configurations above this line earlier today and did NOT audit
	# the ones already present: I was reading the list of what to ADD rather than
	# checking what the list was missing.
	$(KUBECTL) apply -f manifests/transitionconfiguration-ironic.yaml

# provision-demo and PROVISION_NODE removed 2026-11-25. It provisioned a fake node by
# running `helm upgrade` forty times against charts/baremetal-lifecycle, simulating the
# reconcile loop because a LEAF chart renders the NodeProvision CR for the current state
# and nothing advanced it. baremetal-host is a COMPOSITION chart: one install creates the
# BaremetalNode CR and composition-dynamic-controller drives the state machine, so there
# is no loop left to simulate -- and walking the transitions by hand is the YAML
# choreography this repo rules out. To provision against the lab, install baremetal-host
# once with image.source set (the node then walks available -> deploy -> active) and
# watch the CR.
# REMOVED rather than re-pointed: the replacement renders correctly offline (checked --
# one BaremetalNode, with and without a port) but cannot be proven against a live Ironic
# while the lab is stopped, and this repo has already shipped a chart target that was
# broken for five months because nothing ran it.

# LIFECYCLE_CHART_VERSION removed 2026-11-08. Its only consumer was the
# `kubectl cp` of the lifecycle tgz, deleted when chart-host became
# ConfigMap-backed and that chart was deprecated. It had exactly one mention
# left -- its own definition -- while sitting next to three CHART_VERSION
# variables that are still live, so the next reader bumping versions would have
# updated an input nothing consumes. /code-review caught it.
# DISCOVERY_CHART_VERSION removed 2026-11-25 with charts/baremetal-discovery, for the
# same reason LIFECYCLE_CHART_VERSION went below: an input nothing consumes, sitting
# beside live ones, is a thing the next reader bumps.
HOST_CHART_VERSION      ?= $(shell awk '/^version:/ {print $$2; exit}' charts/baremetal-host/Chart.yaml)
CLUSTER_CHART_VERSION   ?= $(shell awk '/^version:/ {print $$2; exit}' charts/kubernetes-cluster/Chart.yaml)
chart-host:   # package both blueprint charts and serve them from a ConfigMap-backed nginx
	# The charts are served from a ConfigMap mounted into nginx, NOT copied into
	# a running container. See local/chartrepo.yaml for the whole story: the
	# `kubectl cp` version wrote into the container filesystem with no volume
	# mounted, so every pod restart emptied the repo. That wedged all seven
	# compositions from 2026-11-04T14:17 until 2026-11-07, and the condition it
	# produced (reason=Unavailable, a chart-inspector 500 wrapping a 404) sent me
	# looking at child health for three days.
	# baremetal-lifecycle and baremetal-discovery were RETIRED (2026-11-25) and are no
	# longer packaged or served here. The ConfigMap MERGES, so copies already in it stay
	# served and a composition pinning lifecycle 0.3.2 or a discovery version still
	# resolves -- retiring a chart does not withdraw what was already published.
	helm package charts/baremetal-host      -d dist/
	helm package charts/kubernetes-cluster  -d dist/
	# The readiness probe in local/chartrepo.yaml names ONE chart by version, so
	# that "Ready" means "this repo is serving that chart". Assert the version
	# rather than rewrite it: a silently-stamped probe could go green while
	# serving a chart nobody asked for.
	@grep -q 'path: /baremetal-host-$(HOST_CHART_VERSION).tgz' local/chartrepo.yaml || { \
		echo "ERROR: local/chartrepo.yaml's readiness probe does not name baremetal-host-$(HOST_CHART_VERSION).tgz."; \
		echo "       Update the probe path when HOST_CHART_VERSION changes, or Ready stops meaning anything."; \
		exit 1; }
	# MERGE, never regenerate. `create configmap --from-file=... | apply` used to
	# build the ConfigMap from only today's versions, and apply PRUNES keys
	# it no longer lists -- so bumping baremetal-host to 0.6.4 would DELETE
	# baremetal-host-0.6.3.tgz, which manifests/compositiondefinition-baremetal-host.yaml
	# still pins, bringing back the chart-inspector 500-wrapping-404 this whole
	# arrangement exists to prevent. Found by /code-review before it happened.
	# hack/chartrepo-sync.py reads the live ConfigMap, adds today's packages, and
	# refuses to grow past a budget rather than failing inside the API server.
	python3 hack/chartrepo-sync.py \
		--namespace $(IRONIC_NS) --kubeconfig $(KUBECONFIG_FILE) --context $(KCTX) \
		dist/baremetal-host-$(HOST_CHART_VERSION).tgz \
		dist/kubernetes-cluster-$(CLUSTER_CHART_VERSION).tgz \
		| $(KUBECTL) apply --server-side --force-conflicts -f -
	$(KUBECTL) -n $(IRONIC_NS) apply -f local/chartrepo.yaml
	# The rollout is necessary and NOT sufficient. The claim that it "IS the
	# verification" was wrong and /code-review caught it: on a RE-RUN the
	# Deployment spec is unchanged, so `apply` is a no-op, the pod is already
	# Ready against the OLD ConfigMap, and `rollout status` returns in
	# milliseconds. kubelet propagates the new ConfigMap on its periodic sync, up
	# to a minute later, and for that window nginx 404s the version just
	# published while this target reports success. The readiness probe only ever
	# proved the first run.
	$(KUBECTL) -n $(IRONIC_NS) rollout status deploy/chartrepo --timeout=120s
	# So assert what actually matters: the pod SERVES every version the ConfigMap
	# holds. Kept in a script rather than inline shell -- the first attempt at
	# this was a nested Makefile loop that a safety check refused because a stray
	# character made it unparseable, which is the right verdict for that shape.
	python3 hack/chartrepo-wait.py --namespace $(IRONIC_NS) \
		--kubeconfig $(KUBECONFIG_FILE) --context $(KCTX)

check-examples:   # every manifest a reader is told to apply would actually apply
	# Catches the two defect classes that `helm lint` and kubeconform cannot see
	# and only the API server rejects: a kind no RestDefinition makes real, and a
	# composition apiVersion from a pruned chart version. Both found in this repo
	# on 2026-11-04. Historical test fixtures are deliberately out of scope.
	#
	# The self-test runs FIRST and the && is load-bearing: it proves the check can
	# still fail, against real files built to be broken, so a pass below means
	# something. Without it a screen that silently stopped detecting would report
	# OK forever -- which is the failure mode the check itself exists to catch,
	# one level up.
	python3 scripts/check-example-manifests.py --self-test && \
		python3 scripts/check-example-manifests.py

check-mapping-sources:   # every request-direction fieldMapping reads from a field that EXISTS
	# A mapping declares `inPath: X <- inCustomResource: spec.Y`, and declaring it
	# has a side effect: oasgen removes X's spec property. So when Y == X the
	# mapping's own declaration deletes the field it reads from, and the parameter
	# resolves to nothing on the wire -- oasgen-provider #419, which cost five days
	# here because the 406 it produced went unread.
	#
	# This reads the DOCUMENTS, so it answers before a single API call.
	#
	# CORRECTED 2026-11-07. This comment said #421 was "merged (8461460), in no
	# released tag", that "the generator here is 0.50.0", that node_id was "ABSENT
	# from both served CRD schemas", and that "a clean run means the screen broke".
	# All four were true when written; three are now false. #421 shipped in
	# 0.52.0, this cluster runs 0.54.1, and the served CRDs regenerated -- measured
	# on both, node_id present AND required. So the suppression the screen looked
	# for has no remaining case, since every mapping it examines is an `inPath`
	# mapping and #421 restores exactly those. It now checks what is still real:
	# excludedSpecFields suppression, and status sources missing from
	# additionalStatusFields or identifiers.
	#
	# A clean run is therefore good news, and `--self-test` is what makes it
	# meaningful -- which is the honest version of the calibration this comment
	# used to assert.
	# Self-test FIRST and the && is load-bearing, as with the other three
	# screens. This one had no self-test and used a hand-maintained KNOWN_BROKEN
	# list instead, which rotted into a false alarm -- see the script docstring.
	python3 -I scripts/check-mapping-sources.py --self-test && \
		python3 -I scripts/check-mapping-sources.py

regenerate-crds:   # force oasgen to re-read the OAS and rewrite the generated CRDs
	# oasgen does NOT regenerate an existing CRD when the provider is upgraded --
	# Observe compares four hashes and none covers the generator version (#453).
	# So a version that fixes a schema defect leaves every already-generated CRD
	# exactly as the broken version wrote it. Upgrading is not the procedure;
	# upgrading and then regenerating is, and `oasHash` is the hash that moves.
	#
	# The script VERIFIES the nudge took rather than reporting success because the
	# commands ran: if oasHash does not move, it says the procedure failed and
	# refuses to let you read the stored side as a verdict on the generator.
	#
	# SCOPE: oasgen is implementing #453, which makes an upgrade regenerate by
	# itself. From whatever release carries that, this stops being the mechanism
	# and becomes the pre-#453 procedure, the opt-out path, and the recovery path
	# for anyone already sitting on a stale schema. Check whether your build
	# regenerates on its own first.
	python3 -I scripts/regenerate-restdefinition-crds.py --kubectl "$(KUBECTL)"

regenerate-crds-check:   # read the stored side only; change nothing
	python3 -I scripts/regenerate-restdefinition-crds.py --kubectl "$(KUBECTL)" --check-only

check-schema-warnings:   # read status.schemaWarnings off every LIVE RestDefinition
	# NEEDS A LIVE CLUSTER, like regenerate-crds-check, which is the ONLY reason it is
	# not in `make check`. Its selftest is, and that runs offline.
	#
	# It now PASSES: actionable=0, blocked-upstream=5. It classifies each warning and
	# fails only on ACTIONABLE ones, because a gate that fails forever on a defect
	# someone else has to fix trains people to ignore it -- the same way a gate that is
	# red on main does. And it prints its own BLIND SPOT on every run, including a
	# passing one, so the reason zero is unreachable survives whoever knew it. That
	# design is the nova session's; theirs announces "SKIPPED, and this is not a pass"
	# rather than going quiet.
	#
	# This repo spent two days deriving by hand a rule that oasgen states in a warning,
	# because docs/IMPLEMENTATION.md said twice that the warnings are emitted "as a
	# Kubernetes Warning Event and NOWHERE ELSE" and that "no condition carries them".
	# Both wrong: `status.schemaWarnings` is a shipped status field, written on EVERY
	# render unconditionally, so it persists past the 1h event TTL and clears when the
	# cause is fixed. Nothing here had ever read it.
	python3 -I scripts/check-schema-warnings.py "$(KUBECTL)"

check-serving-window-selftest:   # the manual serving-window tool's controls, no cluster needed
	# The tool itself needs a cluster and stays manual; its self-test drives a stub kubectl
	# so the version-keyed watch (#237) and all three outcomes stay tested.
	@python3 -I scripts/measure-serving-window.py --self-test

check-schema-warnings-selftest:   # prove the schemaWarnings screen's controls can fire
	# NEEDS NO CLUSTER, so this one IS in `make check`. It drives the screen's pure
	# core with synthetic inputs and asserts that each of the three ways an empty
	# result can be a lie actually VOIDs:
	#   no RestDefinitions / no status.schemaWarnings field / no status.generatorBuild
	# plus that a clean corpus still passes and warnings are still counted.
	#
	# Here because a check that cannot fail reports success, and the live screen's
	# own controls are the part nothing else exercises.
	python3 -I scripts/check-schema-warnings.py --selftest

check-oas-defaults:   # no OAS body schema may acquire the v1.26.x defaulting shape
	# An OPTIONAL object property with a reachable defaulted descendant and no
	# required properties of its own gains `default: {}` under plumbing v1.26.x.
	# The apiserver materialises defaults on READ, and rdc sends top-level spec
	# values whole, so a re-render would put a stanza on the wire that nobody
	# authored -- arriving at the next re-render rather than at the upgrade.
	#
	# This is a STANDING check, not a one-off reading, because the exposure
	# arrives with a NEW OAS document and because it is NOT REVERSIBLE: once a
	# default is materialised, one unrelated write persists it to etcd, pinning
	# the CRD back does not remove it, and the field is unowned in managedFields
	# so `kubectl apply` will not prune it. Measured by the aruba fleet, which
	# found the only field instances anyone has (2 of 35).
	python3 -I scripts/check-defaulted-optional-objects.py

check-chart-version-form:   # every PUBLISHED chart version is a plain X.Y.Z (rule 13)
# WHY IT RUNS HERE AND NOT ONLY AT RELEASE TIME. The index refuses a non-X.Y.Z version
# at INDEX time -- after the GHCR push -- so the artifact is published and the index entry
# is not, and the run fails having already written to the registry. This screen makes
# that unreachable: it runs on every pull request, which is where a bad version belongs:
# at the commit that writes it.
#
# hack/release-preflight (the charts rule-12 hook, which release-oci's release-preflight
# job runs before anything is pushed) calls this same file, so rule 13 has ONE
# implementation here rather than a copy in the hook and another in a screen.
#
# The chart list is DERIVED by release-oci's own discovery rule (every first-class
# Chart.yaml, minus the pruned directory names), never restated, and the screen VOIDs
# rather than passing if discovery finds nothing.
	python3 -I scripts/check-chart-version-form.py --self-test && \
		python3 -I scripts/check-chart-version-form.py

check-release-table:   # docs/release.md's table must agree with charts/*/Chart.yaml
	# The table went STALE FOUR TIMES -- most recently inside the very pull request whose
	# commit message said it had been updated, where a rebase dropped the hunk and nothing
	# noticed, because a markdown table is not code and no screen read it.
	#
	# It is checkable only since being retitled. Headed "Current published versions" it was
	# a claim about the REGISTRY, and charts here are bumped BEFORE the tag -- so "table ==
	# Chart.yaml" contradicted the heading and "table == newest tag" would have been red for
	# most of this repo's life. "Versions the next tag will publish" states what is in the
	# working tree, which is a mechanical fact with one source.
	python3 -I scripts/check-release-table.py --selftest && \
		python3 -I scripts/check-release-table.py

check-ingress-docs:   # the guide's HA controlPlane.endpoint claims must match what the chart enforces (#216)
	# The guide told operators to put an external LB or a DNS name in controlPlane.endpoint;
	# the blade requires an IPv4 address inside one of its own subnets. Self-test first, with
	# a mutant per option annotation and one for the constraint sentence, each asserted by message.
	python3 -I scripts/check-ingress-docs.py --selftest && \
		python3 -I scripts/check-ingress-docs.py

check-retired-key-instructions:   # a retired values key may only be mentioned beside its removal marker (#216 follow-up)
	# apiUrl / serviceAccountName (0.13.25) and ironicApiUrl (0.14.0) are gone from the schema, and the docs
	# kept telling operators to set them. Every mention must carry the retiring version and a removal word
	# within 2 lines. Self-test first; the real pre-#218 guide text is a permanent failing case.
	python3 -I scripts/check-retired-key-instructions.py --selftest && \
		python3 -I scripts/check-retired-key-instructions.py

check-worker-node-ip:   # the worker's node-ip must honour the subnet mask the blade has (#128)
	# Through kubernetes-cluster 0.16.1 the join matched the VIP's first three octets as a
	# string -- a /24 assumption. This renders the REAL worker userData with helm, cuts the
	# node-ip block out of the rendered join.sh and EXECUTES it against a case table (/24,
	# /22, /16, a different subnet, ordering, no match) plus a random sweep judged by
	# Python's ipaddress module. It does not copy the algorithm: the shell runs on a blade
	# and cannot source a repo file, so a duplicate here would drift. Self-test first,
	# including a negative control that splices the old /24 code back in and must fail.
	python3 -I scripts/check-worker-node-ip.py --self-test && \
		python3 -I scripts/check-worker-node-ip.py

check-undeploy-blocked-marker:   # undeploy=true with an empty state lookup must render a marker (#253)
	# helm `lookup` is empty with no cluster, so plain `helm template` renders the condition.
	# Asserts the marker by exact text, its ABSENCE when undeploy is false or detached, and
	# that the marker drives no NodeProvision. The self-test drives every rule with planted renders.
	@python3 -I scripts/check-undeploy-blocked-marker.py --self-test
	python3 -I scripts/check-undeploy-blocked-marker.py

check-publisher-keys:   # the publisher/receiver contract's key table must equal what the publishers send
	# docs/IMPLEMENTATION.md section 9.25 declares, per node.extra key, its writer and blade
	# reader. This reads the publishers out of _helpers.tpl (cloud-init write_files, not
	# files on disk) and the table out of the doc and fails when they disagree in EITHER
	# direction: a key a publisher sends that the contract omits (a bypass of the new path),
	# or a key the contract declares that nothing writes or reads (a dead entry). Exit 2 is
	# VOID, never a pass. The self-test runs FIRST and its VOID cases prove the real run
	# cannot pass having parsed nothing.
	python3 -I scripts/check-publisher-keys-covered.py --self-test && \
		python3 -I scripts/check-publisher-keys-covered.py

check-lab-cd-versions:   # the LAB-path CompositionDefinitions must pin their chart's current version
	# manifests/compositiondefinition-<chart>.yaml is what `make composition-up` applies; the
	# in-chart marketplace copy is already screened by check-blueprint-metadata.py, this one
	# was screened by nothing and lagged two charts (kubernetes-cluster 0.15.1 vs 0.17.0,
	# baremetal-host 0.6.3 vs 0.7.0). Asserts `version:` AND the `url:` filename; a chart
	# with no lab manifest is not a finding. Self-test first, with negative controls.
	python3 -I scripts/check-lab-cd-versions.py --self-test && \
		python3 -I scripts/check-lab-cd-versions.py

check-bmc-passthrough:   # the BMC-secret pointer survives parent -> child -> resolver
# WHY A SCREEN AND NOT A RENDER, in one line because the script says it at length:
# every BaremetalHost render in kubernetes-cluster is gated on a `lookup` of a live
# Secret, and `lookup` returns nothing under `helm template` -- so the parent emits
# its PKI Secret and NOTHING ELSE offline. There is no flag that fakes it. The
# alternative to this screen is a cluster, not a better template.
#
# It checks COUNTS per node variable, not names. lifecycle-workers.yaml passes $w
# through at three sites, and a set-membership version of this check called
# two-of-three a pass -- caught by its own positive control before it shipped.
	python3 -I scripts/check-bmc-secret-passthrough.py --self-test && \
		python3 -I scripts/check-bmc-secret-passthrough.py

check-policy-override:   # an Ironic policy override that fails SILENTLY must fail HERE
# A policy override is a mapping of rule name to check string, and every realistic mistake in
# one is silent: a misspelled rule name is ignored (the default stays in force), a project
# NAME where an ID belongs matches nothing (refused-on-every-probe reads as correct scoping),
# and an EMPTY check string means ALLOW (oslo_policy/_parser.py). The self-test runs FIRST and
# the && is load-bearing: it proves the screen can fail before its silence on the example is
# believed. The example is screened too, so a future edit to it cannot rot unnoticed.
	python3 -I scripts/check-ironic-policy-override.py --self-test && \
		python3 -I scripts/check-ironic-policy-override.py local/ironic-policy-override.example.yaml

check-lab-probe-dryrun:   # the lab probe's ~30 dry-run arms, which CI never ran
# THE PROBE'S DRY-RUN IS A SELF-TEST THAT NOTHING EXERCISED -- 101 arms, wired here 2026-12-05.
#
# CORRECTING MY OWN EARLIER COMMENT, which claimed "of the six shell scripts here carrying a
# self-test, THREE are reachable from `check:` and three were not", and called wiring one in
# "the established convention". THAT POPULATION IS NOT REPRODUCIBLE. It came from grepping for
# the STRING `--dry-run|--self-test`, not for the concept, and re-measured with a different
# glob it gives five, not six. Counting arms instead did not rescue it either: a regex over
# three helper names (chk|assert|verdict) reports verify-publisher-scope.sh as having ZERO.
# MEASURED, not inferred: that script runs 91 self-test cases ("self-test: 91 cases, 0
# failure(s)", exit 0), under the idiom `check_eq` (81 line-start occurrences) and `check` (11).
# My regex guessed three helper names and the file uses two others, so the zero was my
# vocabulary, not its coverage. I first justified this by pointing at its shell-guarded
# CLASS, which is the same substituting-an-inference-for-a-measurement move this comment
# exists to correct. And `classify()` in check-screen-flags.py cannot settle it -- it classifies
# FLAG-HANDLING SHAPE, not whether a script is a screen. So the repo has no instrument for
# "is this a screen with arms", and I should not have asserted a count as measured.
#
# WHAT IS ACTUALLY MEASURED, and it is the more useful fact: `--dry-run` MEANS THREE DIFFERENT
# THINGS across these scripts, which is the real reason only one of them can be wired:
#   lab-probe-receiver-questions.sh  a SELF-TEST against recording stand-ins. exit 0, 101 arms,
#                                    no daemon, no network. THE ONLY ONE THAT IS A SCREEN.
#   create-ironic-oas-configmap.sh   KUBECTL's server-side dry-run. exit 1 reaching
#                                    localhost:8080/openapi/v2; needs a live apiserver. 0 arms.
#                                    Not a screen at all -- same flag, unrelated meaning.
#   probe-0430-config-header.sh      A REAL PROBE that still intends a `kind create`, refusing
#                                    on a load ceiling: exit 2 "ABORT: max load above the
#                                    ceiling" (measured at MAX=37.36 vs ceiling 25). Its arms
#                                    are real, but wiring it would create clusters in CI.
#
# So the other two stay unwired because of what their flag DOES, not because of a convention
# nobody wrote down. Wiring all three would have broken the build twice over -- one needs an
# apiserver, one builds a cluster.
# The other two stay unwired on purpose. Their dry-runs would fail in CI for reasons unrelated
# to the arms they contain, and a check that reaches for a Docker daemon is a liability rather
# than a screen. Wiring all three "for consistency" would have broken the build.
# WHAT THE ARMS COVER, and why losing them silently would matter: the trap is installed before
# the docker start; `--lab-already-running` never invokes start or stop; a stopped container in
# that mode is a VOID with text distinct from all four other VOIDs; every kubectl call carries
# --kubeconfig and --context; and a mistyped mode flag exits 64 instead of running the OTHER
# mode. That last one is not hypothetical -- a mistyped flag in this file once created a kind
# cluster and probed a live Ironic.
# ITS OWN POSITIVE CONTROL IS A MUTATION, not a passing arm: a `docker start` planted in the
# new-mode branch of a temp copy made the dry-run fail on three trace arms. A trace arm that
# passes proves nothing on its own; the planted start is what proves it can disagree.
# NOT COVERED: real docker, kind and kubectl behaviour, and any live run. This target exercises
# the arms, not the lab.
	@./scripts/lab-probe-receiver-questions.sh --dry-run

check-screens-are-wired:   # every scripts/check-*.py must be REACHABLE from `check:`
# THE RECIPE RUNS THE SELF-TEST FIRST, because 31 of the 34 standing targets do and the three
# that do not are the exception, not the pattern -- measured, after my first wiring made this a
# fourth. A self-test that CI never runs is a self-test that rots: its arms would keep asserting
# message text that the script had stopped producing, and nothing would say so.
# A SCREEN NOBODY RUNS REPORTS SUCCESS BY NEVER REPORTING ANYTHING, and until this target
# existed nothing guarded that. Found 2026-12-05 the only way it can be found -- by accident:
# check-findby-resolves.py classified correctly when classify() was called directly, but
# `make check-screen-flags` DID NOT LIST IT, because that meta-screen derives its list from the
# `check:` line below. So every meta-screen we have is blind to a screen that is on disk and
# unwired. Measured then: 26 on disk, 25 reachable, 1 unwired.
# IT COMPARES TWO POPULATIONS THAT ARE EASY TO CONFLATE, and reports both so the difference
# cannot hide: "named anywhere in the Makefile" and "named in the recipe of a target that is on
# the `check:` line". A screen can have a target that nobody lists, and that screen never runs
# either -- so the two FAIL messages are deliberately distinct (NO-TARGET vs TARGET-NOT-LISTED),
# because the remedies differ.
# NO ALLOWLIST, AND THAT IS A DELIBERATE CHOICE. The invariant held at 26 of 26 the moment it
# was written, so there was no legitimate exception to encode -- and an allowlist is a record
# only for as long as nobody can re-label an entry into it. If a future screen seems to need an
# exemption, the honest move is to wire it or delete it.
# ITS OWN SELF-TEST COULD NOT PASS UNTIL THIS TARGET EXISTED: the "real repo passes" case failed
# while the screen was unwired, because the screen correctly reported ITSELF. That is the
# property to preserve -- it is self-referential and it does not exempt itself.
# THE LIMIT IT CANNOT FIX, printed in its own output rather than left implicit: if someone
# unwires THIS screen, it stops running and cannot report its own absence. Nothing inside the
# repo can close that, and a self-exemption would only hide it. CI counting files is the
# external check -- see the 223-vs-224 instance where the missing file WAS the screen.
	@python3 -I scripts/check-screens-are-wired.py --self-test
	@python3 -I scripts/check-screens-are-wired.py

check-meta-screen-arms:   # external arms for the two meta-screens, which are otherwise their own oracle
# check-screen-flags.py and check-screens-are-wired.py audit the OTHER screens, so each one's
# `--self-test` is the oracle for its own rules and cannot observe its own harness failing to
# fail. MEASURED 2026-12-06: with the runtime unknown-flag guard disabled in
# check-transition-gates.py (`if _unknown:` -> `if False and _unknown:`) that screen accepted
# `--bogus-flag-xyz` and check-screen-flags STILL exited 0, because it classifies source text.
# tests/meta-screens/run-arms.py treats both as SUBJECTS: fixture trees, child processes,
# exact messages. In ONE run it proves every arm fails against a dead and a crashing subject,
# passes on the real ones, and that mutating each rule out of a copy makes a named arm fail.
# NEEDS NO CLUSTER and no network, which is why it is in `make check`.
# NOT COVERED: the subjects' own self_test() bodies (they are the oracle being replaced, not
# rules), and three equivalent mutants listed in the file's RESIDUE with the reason for each.
	@python3 -I tests/meta-screens/run-arms.py --self-test

check-findby-resolves:   # a `findby` whose method+path does not exist in any OAS document
# rest-dynamic-controller's #1080 path A is guarded on "API call not found for FindBy". If a
# declared `findby` resolves to nothing, that branch fires. MEASURED HERE: it does not -- all 7
# kinds resolve, 0 unresolvable, 0 without a findby. So this repo provides NO positive control
# for path A, which the aruba-provider-kog session had also measured as unreachable across all
# 36 of their kinds. A measured zero in two independent providers, not an unrun check.
# IT RESOLVES AGAINST EVERY DOCUMENT IN oas/, not against the one a definition names. That way
# which document a path lives in is a RESULT rather than an input, and a definition pointing at
# the wrong document is a FAIL instead of an assumption. Method from the aruba session.
# `findby` AND `get` ARE SEPARATE COLUMNS ON PURPOSE. findby is normally a COLLECTION GET;
# `get` is the item GET. NodeProvision has no `get` and its `findby` still resolves, so letting
# one stand in for the other would have reported a defect that is not there.
# WHAT IT DOES NOT TEST: that the findby call is ever REACHED. Declaring one and the call being
# findable are different claims -- the aruba session withdrew a conclusion over exactly that
# conflation -- and the manifests record that only Port and NodeProvision reach findby at all.
# `/v1/nodes` resolves in FOUR documents, one of which (arm-identifier-match) is a TEST FIXTURE
# no definition names. The count is of documents containing the path, not of candidate sources.
# "ALSO NOT SCREENED: literal-vs-normalised path shape ... that gap is real and is not covered"
# -- REFUTED 2026-12-05 by a planted defect, a few hours after I merged it. I had reasoned about
# what THIS screen does not do and wrote the conclusion as though it were about all 27 of them,
# which is an absence claim with no positive control behind it.
# WHAT THE PROBE DID: changed power's `/v1/nodes/{node_id}` to `/v1/nodes/{uuid}` -- the exact
# confusion the sentence named -- in all 5 occurrences, ran `make -k check`, reverted via a trap.
# Clean tree: those screens exit 0. Planted tree: they exit non-zero and the run never prints
# "all standing screens passed". So the mismatch IS detected, by at least check-mapping-sources,
# check-restdefinition-shape and check-findby-reachability.
# BUT IT IS DETECTED AS A **VOID**, NOT DIAGNOSED AS A FAIL, which is the finding worth keeping
# and is neither "covered" nor "uncovered":
#     check-mapping-sources        VOID  "OAS document not resolved -- not audited, not cleared"
#     check-restdefinition-shape   VOID  "no verbs"
# A VOID is correct -- it refuses to claim a pass over something it could not read -- and it is
# strictly weaker than a FAIL naming the cause. A reader who breaks a path param gets told a
# document would not resolve, and has to work back from that to "a parameter was renamed". The
# screens will not let a mismatch through silently; they also will not tell you what you did.
# Not citing exit codes here beyond zero-versus-non-zero: the -k run and the individual runs
# disagreed on 1 vs 2, which I did not chase, and an unexplained number does not belong in a
# comment that will be read as measured.
# THE FAIL SEVERITY IS NOW VENDOR-CONFIRMED, not my inference. I asked the oasgen-provider
# session whether an unresolvable findby is ever a LEGITIMATE state, saying that if it were I
# would soften this screen to a warning, because a FAIL asserting a non-invariant is worse than
# no screen. Answered from their code, 2026-12-05, and filed as their #1103: it is NEVER
# legitimate, so this stays a FAIL. Do not soften it.
# THEIR REASON IS BETTER THAN MY INVARIANT. Two sides of their own system disagree on exactly
# this input, and both read green:
#   generation  unanswerable_existence.go:78-79  a declared findby makes the resource
#               answerable regardless of the get, "BECAUSE FINDBY IS THE FALLBACK THE RUNTIME
#               REACHES FOR"
#   observe     restResources.go:569             "Resource is assumed to be up-to-date. API
#               call not found for FindBy."
# The generation-side exemption is granted on the DECLARATION and justified by the runtime's
# behaviour. When the call does not resolve the runtime never reaches for it, so the
# justification is false for precisely that input: one check exempts the resource because the
# other will handle it, and the other asserts up-to-date because it cannot. Their own comment
# two lines on already says "A FALSE NEGATIVE IS POSSIBLE AND A FALSE POSITIVE IS NOT" -- this
# is that false negative, and it is not an edge case but the only input path A exists for.
# So the invariant does not rest on "nobody has declared one". It rests on the exemption's own
# reasoning REQUIRING the call to resolve.
# THE ENFORCEMENT POINT IS STILL OPEN, but the SHAPE of the defect is now measured -- by me,
# here, at 1.8.3, which is the tag this lab would run and not just the main the vendor reads:
#     restResources.go @ 1.8.3
#       :509   comment: "...only the second is a defect, and declaresVerb is what separates them"
#       :525   if declaresVerb(clientInfo.Resource.VerbsDescription, string(apiaction.Get)) {
#     declaresVerb occurrences in the whole file: 2 -- the comment, and that one call.
#     Control: apiaction.Get|FindBy appears 9 times, so the query reaches the file.
# SO THE SEPARATION EXISTS FOR `get` AND NOT FOR `findby`:
#     get      declared but broken   separated, reported as a defect, returns an error
#     findby   declared but broken   NOT separated -> lands in the "unobservable by
#                                    declaration" branch, whose comment is true of the next
#                                    row and false of this one
#     findby   not declared          same branch, which is CORRECT
# A declared-but-unresolvable findby is therefore handled identically to declaring none at all.
# That asymmetry is the finding, and this screen is the thing that catches it from outside.
# WHAT IS STILL THEIRS AND STILL MOVING: the oasgen session's current direction is to extend the
# existing `NoIdentifierRecorded` + `ReadyAssessed(error)` pattern to the second verb rather than
# add a condition type or refuse at admission -- the `ReadyAssessed` wrapper being load-bearing
# because the plain error path replaces the reason with a generic ObserveFailed. RECORDED AS
# THEIR DIRECTION, NOT AS SETTLED. I have written a peer's in-flight conclusion into this file as
# settled once today already and had to unwrite it; the asymmetry above is measured, the remedy
# is not mine, and #1103 is where it lands. I had recorded "not an admission refusal" with
# two reasons attributed to them; they then verified both in their own code and both are wrong.
# The first quoted a comment about returning an error from OBSERVE to reject refusing at
# ADMISSION -- two different enforcement points, and admission never runs inside a reconcile
# pass so it cannot truncate one. The second claimed a bad findby would stop the definition's
# other resources reconciling; a RestDefinition carries exactly ONE resource
# (apis/restdefinitions/v1alpha1/types.go:1651, with zero list-form declarations), so "the
# other resources" is an empty set. What survives: the predicate, and the severity below.
# THE SEVERITY IS WORSE THAN A STALE ASSERTION, verified by them at restResources.go:949/965:
# path A returns ExternalObservation{ResourceExists: true, ResourceUpToDate: true} from inside
# the FINDBY branch. Create is therefore never dispatched and THE RESOURCE IS NEVER PROVISIONED
# AT ALL. What the CR then REPORTS was wrong in the version I merged, and is corrected here from
# the source at the tag the lab runs, 0.99.0 :544-545:
#     unstructuredtools.SetConditions(mg, customcondition.AssumedUpToDate(
#         "Resource is assumed to be up-to-date. API call not found for FindBy."))
# So it is Ready=True with reason AssumedUpToDate -- NOT Available -- and this handler sets no
# Synced of its own. THE ASSERTED STATE NAMES ITSELF, and the message even says which path
# produced it ("API call not found for FindBy" vs "Returned body is nil"), so one read of
# .status.conditions[?(@.type=="Ready")].reason answers two questions at once.
# I MERGED THE WRONG STATE BECAUSE A MIDDLE CLAUSE OF A COMMENT SAID SO. Corrected again after
# reading the WHOLE paragraph, which is a different finding from the one I first recorded: the
# comment does NOT mislead. At 0.99.0 it opens at :527 with
#     // ASSERTED, NOT OBSERVED, AND THE REASON NOW SAYS SO (#709).
# then describes what it USED TO do (:529 "This used to set condition.Available() ..."), then
# gives the rationale. IT LEADS WITH THE CURRENT STATE. The author did this right; two readers,
# in two different sessions and from two different refs, each quoted the middle clause.
# SO THE RULE IS NOT "DISTRUST COMMENTS", IT IS: READ TO THE START OF THE PARAGRAPH, NOT THE
# START OF THE LINE -- and prefer the declaration a comment describes over the comment. A tense
# mismatch is invisible to grepping, invisible to opening the file, and invisible to reading the
# line; only the paragraph carries it, and this author put the live state in the HEADING, which
# is exactly where a line-range quote cannot see it. Credit to the aruba-provider-kog session,
# whose rule this is; my "a comment can be a changelog entry" was half of it.
# AND NAME THE REF WHEN YOU CITE A LINE. That block is :527-532 at 0.99.0 and :551-556 at 1.8.3,
# a 24-line shift, and the AssumedUpToDate constructor is not in restResources.go at all. Two
# sessions quoted the same prose at different numbers and nearly concluded the other was reading
# the wrong file. File, ref, line: we each had two.
# WHAT THIS CHANGES ABOUT THE SEVERITY, and it is not smaller: the signal is NOT missing. The
# reason is distinct and greppable. What cannot distinguish it is a CONSUMER -- a composition
# rollup reading only status: True -- so the gap is a consumer, not an absent signal, and the
# remedy that follows is a different one from what a missing-signal reading suggests.
# THERE MAY BE NO EXISTS-SIDE REMEDY AT ALL, which the same paragraph says and which changes
# what #1103 can deliver. Verified present at both 0.99.0 and 1.8.3:
#     // THE RETURN VALUE BELOW IS UNCHANGED, also on purpose. Reporting exists:false here would
#     // make the runtime dispatch a create on every reconcile for a kind that can never be
#     // observed, which is the duplicate-create shape. The defect was the asserted CONDITION,
#     // not the assumed existence.
# So exists:true is DELIBERATE and the alternative is named and rejected. The choice is three-way
# -- exists:true never creates, exists:false creates every reconcile, or the kind is refused --
# and oasgen's "a condition-only fix leaves exists:true in place" describes an accepted cost
# rather than an oversight. THIS REPO REACHED THE SAME CONCLUSION FROM THE OTHER SIDE on
# 2026-11-12 and recorded it as a property, not a bug: a fire-once action modelled as a CR has no
# observable existence, because Ironic exposes no endpoint that 404s before the transition and
# 200s after. Diego accepted it and we read provision_state off the BaremetalNode instead. Two
# estates converging on "unobservable by construction", neither having read the other, is worth
# more than either note alone. A
# condition-only fix leaves exists:true in place: the failure becomes visible and the resource
# still never works. So this screen guards an outage, not drift.
# BUT "IT FIRES ON THE FIRST OBSERVE" IS NOT TRUE OF EVERY KIND HERE, measured today against
# this repo rather than relayed. Observe picks get-vs-findby per CR via IsResourceKnown, a dry
# run of the get call; BuildCallConfig step 3 auto-populates path params FROM SPEC BY NAME
# before any mapping runs, so a fresh CR whose get param comes from a required spec field
# builds its get on reconcile 1 and never takes findby at all:
#   NodePower        node_id required, every CR carries a value   -> GET on reconcile 1
#   BaremetalNode    uuid settable but optional                   -> per-CR; findby if unpinned
#   Port PortGroup Allocation DeployTemplate  uuid NOT a create property  -> findby first
#   NodeProvision    no get verb at all                           -> findby always
# So the first-Observe exposure is 5 kinds outright, 1 conditional and 1 never -- not "all 7"
# and not the "2" I previously stated, which was the steady-state set and a different quantity.
# The node_id required-ness is measured from the served CRD and six live CRs (2026-11-07); the
# present-AND-non-empty rule for path params is my 2026-11-12 reading of the real client, which
# is why tests/oasgen-generator/ironic_provision_get_routing_test.go carries its own
# paramCheckingClient -- oasgen's own mockUnstructuredClient ignores params entirely and cannot
# answer this question.
# MEASURED BY THEM: nothing in either repo checks this today. Their only grep hit,
# identifiers_match_policy.go:93, is about a findby's RESPONSE SCHEMA (#445), not its call.
# Both of this screen's limits went into #1103 as implementation requirements rather than
# footnotes -- resolve against every document, and beware that "resolves in >= 1 document" is
# satisfiable by a fixture sitting in the directory.
	python3 -I scripts/check-findby-resolves.py --self-test && \
		python3 -I scripts/check-findby-resolves.py

check-findby-identifier-in-item:   # every declared identifier must resolve in the findby RESPONSE ITEM (or be a shape-exempt action-only kind)
# See the docstring: the generator's schemaWarning is accurate and the inference "so lift the field"
# is the error for NodeProvision (reverted twice, 40bf2ed and 52ebe5d; check F in
# check-restdefinition-shape.py). The exemption is keyed on SHAPE (findby+create, no get, no update).
	python3 -I scripts/check-findby-identifier-in-item.py --self-test && \
		python3 -I scripts/check-findby-identifier-in-item.py

check-core-provider-upgrade-path:   # pinning core-provider >= 2.13.159 without a recorded rollout of the v1.27.0 intermediate
# The vendor forbids 2.13.159+ unless the cluster ALREADY runs 2.13.157 or later, fully rolled
# out. It is crossing to 2.13.159+ that renames the finalizer -- NOT reaching .157/.158. The
# rename lands with provider-runtime v1.28.0, and .157/.158 are v1.27.0, which still writes the
# OLD name (measured per tag in the script's header). So objects created under .158 carry the
# old name and an older build can still remove it; the hazard begins only after a .159+ build
# has run on them, when a rollback below .157 leaves objects hanging in Terminating WITH NO
# EVENT AND NO ERROR. Read "crossing it" as crossing the 159 line: I read it as the 157 line on
# 2026-12-06, told Diego that rolling the lab to .158 was irreversible, and it is not. A rule whose violation is silent cannot be left to a
# comment, which is why this is a screen and not a paragraph.
# IT READS THE PIN FROM THIS FILE, NEVER FROM THE ENVIRONMENT, and that is tested: an env
# override would make the screen answer about something other than what ships. I made exactly
# that mistake on 2026-12-05 against check-restdefinition-shape -- overrode an env var it does
# not read, got two identical readings, and nearly reported them as agreement.
# ITS POSITIVE CASE IS A CONFIGURATION WE HAVE DECIDED NEVER TO CREATE: we stop at 2.13.158,
# so no healthy state of this repo can make this screen fire. The self-test IS the coverage,
# permanently. Do not delete either as "unexercised" -- unexercised is the goal here.
# WHAT A PASS DOES NOT MEAN: it proves the acknowledgement record is well-formed and
# internally consistent, NOT that a cluster ever looked that way -- someone could write
# consistent numbers that were never observed. It does not compare the recorded digest against
# the registry, because an index digest and a pod's per-platform imageID are different values,
# so that comparison is left to the person filling the record. And the backward rule -- never
# roll back below 2.13.157 -- is not enforceable from a repo file at all.
	python3 -I scripts/check-core-provider-upgrade-path.py --self-test && \
		python3 -I scripts/check-core-provider-upgrade-path.py

check-spec-update-path:   # a settable spec field on a kind with no `update` verb is silently unappliable
# A kind that exposes settable spec fields and declares no `update` action has nothing to
# call when a user edits one: the edit changes nothing and the CR keeps reading healthy.
# oasgen 1.8.2 made SpecChangeNoUpdateVerb able to fire. The install pin is now 1.24.0
# (2026-12-26; 1.20.0 from 2026-12-22, 1.8.5 from 2026-12-06, 1.8.3 from 2026-12-05). A pin moving is not a cluster
# moving: only a cluster installed by `make krateo-up` at this pin runs it.
# 1.8.5 MATTERS TO THIS CONDITION IN PARTICULAR: it fixes a condition being set and then
# discarded by the status write. So from 1.8.2 to 1.8.4 this condition could fire and be dropped
# before anything could read it -- "able to fire" was necessary and NOT sufficient.
# The allowlist (scripts/spec-field-update-allowlist.yaml) records a reason AND a shape per
# kind, and goes STALE -- a failure -- when the shape moves. The self-test runs FIRST; the
# real run is over the repo's own manifests, so the screen cannot be vacuous in CI.
	python3 -I scripts/check-spec-field-has-an-update-path.py --self-test && \
		python3 -I scripts/check-spec-field-has-an-update-path.py

check-chart-renders:   # what a chart RENDERS must be a kind that exists, at a served version
	# check-examples screens manifests, examples and README fences -- everything a reader
	# COPIES. Nothing screened what a chart PRODUCES. So baremetal-discovery shipped,
	# published and documented, rendering `kind: Node` at `v1alpha1` for its entire life,
	# while no RestDefinition here declares a kind called Node. Its own `lookup` used the
	# same non-existent kind, so every transition guard failed silently and the chart
	# rendered ONE resource and nothing else: it appeared to install and did nothing.
	#
	# check-example-manifests.py's own docstring records this exact defect being fixed in
	# the quickstart -- "shipped `kind: Node` at an unserved apiVersion for months". It was
	# fixed where readers copy it and left in the chart that generates it.
	#
	# VOID IS NOT A PASS: a chart whose output is lookup-gated renders nothing of ours
	# offline, and is reported as unscreened rather than clean.
	python3 -I scripts/check-chart-renders.py --selftest && \
		python3 -I scripts/check-chart-renders.py

check-charts-render-something:   # the image gate passes a chart that renders NOTHING
	# release-oci's verify-images renders every chart from its defaults and reported
	# "checked 0 image reference(s) across 2 chart(s)": baremetal-host is wrapped in
	# `if .Values.nodeName`, so it renders successfully and emits nothing, and the gate
	# fails only on a render FAILURE. This renders each chart as the gate does
	# (ci/*-values.yaml as -f) and fails on zero documents. Self-test first.
	python3 -I scripts/check-charts-render-something.py --self-test && \
		python3 -I scripts/check-charts-render-something.py

check-chart-version-moved:   # a published chart whose CONTENT moved must move its VERSION
	# `helm push` OVERWRITES an existing version, and a tag re-pushes every published
	# chart at whatever its Chart.yaml currently says. So a chart whose content changed
	# while its version did not silently replaces bytes consumers already hold -- and a
	# consumer who pinned that version gets different bytes than they pinned.
	#
	# MEASURED 2026-11-13 preparing 0.3.9: TWO of four published charts were in exactly
	# that state (baremetal-discovery 0.1.2, baremetal-lifecycle 0.3.3, both having
	# gained a krateo.io/publish annotation). Semantically inert, bytes not. Nothing in
	# `make check` caught it and the tag was one command away.
	#
	# docs/release.md records the same hazard reached from the other side
	# (kubernetes-cluster 0.15.2, left immutable rather than overwritten). This is the
	# preventive half. The comparison is against the newest TAG, because that is the
	# only thing a consumer can be holding.
	python3 -I scripts/check-chart-version-moved.py --selftest && \
		python3 -I scripts/check-chart-version-moved.py

# check-publish-set was RETIRED 2026-11-28. It policed the hand-maintained
# `helm lint`/`helm package` chart list in release-chart.yaml against each chart's
# `krateo.io/publish` annotation. The release now calls release-oci, which DISCOVERS the
# charts to publish, so there is no list left to drift and the screen had no subject
# (it would have VOIDed on every run). check-blueprint-metadata.py now carries the
# gate-reproduction role (see check-blueprints below).

check-restdefinition-shape:   # every declared verb/identifier/mapping resolves against its OAS
	# The two most expensive defects this repo has had were both a reference from one
	# document to another that does not resolve, and both passed review:
	#   power's `get` addressed a path the OAS never declared -- the verb was INERT, so
	#     the repair path for a wedge was silent (a day of diagnosis; PR #30)
	#   provision's `findby` matched on a field the Ironic collection does not return,
	#     so findby could never match (PR #34, fixed with a responseTransform)
	#
	# NEEDS NO CLUSTER: it reads the manifests and the OAS documents and checks they
	# meet. Three kinds in this repo (allocation, deploy-template, portgroup) ship and
	# are exercised by nothing at all, so a static screen is the only thing that looks
	# at them before a user does.
	#
	# It is NOT silent about what it cannot fail on. Three live kinds sit in a state
	# caused by an upstream generation bug (a mapped path param's spec property is
	# pruned), which is reported on every run and never fatal -- a gate that is red on
	# main is not a gate. Those three rows are also ASSERTED to still match, so a
	# refactor that stops reading the file cannot pass silently.
	python3 -I scripts/check-restdefinition-shape.py --selftest && \
		python3 -I scripts/check-restdefinition-shape.py

check-path-forms:   # no RestDefinition uses the dotted-index path form oasgen 0.57.0 drops
	# oasgen #544 drops `foo.0.bar` and `foo[0]` in any JSONPath that reads INTO the
	# custom resource. A RestDefinition carrying one stops resolving after the bump.
	#
	# This is a STANDING check, not a one-off reading, because the exposure arrives
	# with a NEW verb or a new dependentLookup, not with the upgrade.
	#
	# Two defects in the screen itself were caught by its own positive control, and
	# both would have produced a clean nobody had measured:
	#   1. a SUBSTRING exclusion for jq bodies matched `verbsDescription`
	#      ("De-script-ion"), hiding every requestFieldMapping in the repo;
	#   2. the key list omitted `dependentLookups`, which is its own field on
	#      spec.resource, so the walk never reached the lookup subtree.
	# The control therefore plants a hit INSIDE every container, never at the top
	# level: a control proves the instrument fires where it is planted, nowhere else.
	# --self-test first: this screen had NONE, so nothing showed it could detect anything.
	python3 -I scripts/check-oasgen-path-forms.py --self-test && \
		python3 -I scripts/check-oasgen-path-forms.py manifests/restdefinition-*.yaml tests/identifier-arms/restdefinitions.yaml

check-blueprints:   # the two Marketplace blueprints would publish AND render a usable form
	# Four of the ten checks reproduce the index's own content gate
	# (krateo-blueprints/charts index-gate, run by release-oci before anything is
	# pushed): values.schema.json and compositiondefinition.yaml must be in the
	# PACKAGED .tgz, `icon` must be an absolute https URL, and Chart.yaml `sources:`
	# must list this repository (checked 2026-11-28 -- no screen did before, and it
	# is the rule that fails a whole release). We package and read the archive rather
	# than the source tree, because .helmignore is invisible to a source-tree check.
	#
	# The other six cover what the gate passes and the Marketplace then shows:
	#
	#  - no `krateo.io/source-repo` -> the card waits for the next catalog release
	#    instead of appearing when the publish lands. Checked 2026-11-05: NO entry
	#    in the live index carries it yet, this product's own baremetal-lifecycle
	#    0.3.1 included, so these two would be the first to use that route.
	#  - a github /blob/ icon -> passes the gate's scheme test, serves an HTML page,
	#    renders a blank card.
	#  - a CD version drifting from Chart.yaml -> the chart version IS the served
	#    apiVersion, so the two cannot differ.
	#  - an undocumented property -> the form is the only interface a Marketplace
	#    user has, and it would show a bare key with no help text.
	#  - a default under an OPTIONAL object -> crdgen gives the parent `default: {}`
	#    and the apiserver materialises a stanza nobody authored, IRREVERSIBLY.
	#    Measured here on 2026-11-05: all six live BaremetalHosts carry a
	#    `spec.debug: {connectorVerbose: false}` no manifest ever wrote.
	#  - additionalProperties:false -> an opaque chart-inspector 500 (#325).
	#
	# The self-test runs first and the && is load-bearing, as everywhere here: 20
	# cases, five of which must NOT fire, so the screen is shown to discriminate
	# rather than merely to complain.
	#
	# Pass BLUEPRINT_ONLINE=1 to resolve the icon URL as well. Off by default so
	# the screen stays usable with no network.
	python3 -I scripts/check-blueprint-metadata.py --self-test && \
		python3 -I scripts/check-blueprint-metadata.py $(if $(BLUEPRINT_ONLINE),--online,)

# NIGHTLY, NOT PART OF `check`. Mutates every if/elif of every scripts/check-*.py and
# reports the rules no self-test arm covers (~800 self-test runs). Exit 0 clean, 1 survivors
# or a stale exemption, 2 VOID (could not measure -- NOT a pass), 3 missing dependency.
# Scheduled by .github/workflows/sweep-uncovered-rules.yaml; run by hand with
# `make sweep-uncovered-rules` (SWEEP_JOBS=4 for more parallelism).
SWEEP_JOBS ?= 2
sweep-uncovered-rules:
	python3 -I scripts/sweep-uncovered-rules.py --jobs $(SWEEP_JOBS)

# The driver's own self-test IS in `check` (a few seconds); the sweep it drives is not.
check-sweep-selftest:   # prove the sweep can find an uncovered rule, and can VOID, before trusting its silence
	python3 -I scripts/sweep-uncovered-rules.py --self-test

# #257: a published release body carrying the release-notes FALLBACK marker. `check` runs only the
# OFFLINE halves -- the self-test (stub gh, fixtures) and `--history` (no tag added to the baseline).
# The read of the live releases needs gh auth and the network, so it runs in
# .github/workflows/release-notes-fallback.yaml; run it by hand with `make release-notes-fallback-live`.
check-release-notes-fallback:
	python3 -I scripts/check-release-notes-fallback.py --self-test
	python3 -I scripts/check-release-notes-fallback.py --history

release-notes-fallback-live:   # networked; VOID (exit 2, NOT a pass) without gh auth
	python3 -I scripts/check-release-notes-fallback.py

check: check-release-set-selftest check-serving-window-selftest check-action-pins check-screen-flags check-go-fmt check-findby-reachability check-upstream-arm-drift check-properties-fixture check-examples check-mapping-sources check-oas-defaults check-path-forms check-schema-warnings-selftest check-blueprints check-restdefinition-shape check-chart-version-moved check-chart-version-form check-chart-renders check-charts-render-something check-release-table check-ingress-docs check-retired-key-instructions check-worker-node-ip check-undeploy-blocked-marker check-publisher-keys check-lab-cd-versions check-bmc-passthrough check-policy-override check-spec-update-path check-publisher-scope-selftest check-transition-gates check-arm7-selftest check-chart-selection-selftest check-absolute-home-paths check-reusable-pin-agreement check-committed-credentials check-condition-flap-watcher-selftest check-capture-watch-stream-selftest check-resync-cadence-selftest check-core-provider-upgrade-path check-findby-resolves check-findby-identifier-in-item check-screens-are-wired check-lab-probe-dryrun check-sweep-selftest check-meta-screen-arms check-release-notes-fallback check-bmc-secret-in-status check-conflict-not-created check-cp-stage-reporting check-drain-kubeconfig-publishing check-fail-messages-fixed check-sources-overridable check-node-network check-configuration-ref check-text-fields   # every standing screen
	@echo "all standing screens passed"

# check-channel-entry-selftest stood here and went on 2026-11-28 with the release-chart
# `verify-channel-entry` job and hack/verify-channel-entry.py: release-oci 2.3.0 ran
# publish-chart at charts 1.13.2, which carries krateo-blueprints/charts#53. This repo is
# now on 3.10.2 (it read 2.3.2 here until 2026-12-16), whose publish-chart pin is the main
# commit 0b56eaea rather than a charts version -- re-probed 2026-12-16, it still carries #53
# and still bounds the wait loop's curls, so the condition still holds. RE-PROBE IT, do not
# read a version number: there is none to read. Its history is in docs/MARKETPLACE.md.

check-cp-stage-reporting:   # the bootstrap CP must publish WHERE cp-init.sh stopped (0.17.8)
# Renders the REAL cpUserData with helm and EXECUTES its cp-init.sh CNI block and publish-stage.sh
# with stubbed tools: every failing exit must publish failed-after-<stage>-line-<N>-exit-<rc>, each
# failed CNI attempt its reason, twelve failures must abort (not exit 0), and a marker must stay
# valid JSON whatever its text. Exit 0 PASS, 1 FAIL, 3 VOID (= NOT a pass). The self-test runs
# first, its mutants put each removed behaviour back, and the && is load-bearing.
	python3 -I scripts/check-cp-stage-reporting.py --self-test && \
		python3 -I scripts/check-cp-stage-reporting.py

check-drain-kubeconfig-publishing:   # the bootstrap CP must publish its drain credential through a slow start (0.17.10)
# Renders the REAL cpUserData with helm and EXECUTES publish-drain-kubeconfig.sh with stubbed kubectl,
# curl, base64 and sleep: a slow apply, a slow token controller and Ironic 429/503 must be ridden out
# (Retry-After honoured), a 403 must fail at once, every failure must publish
# drain-kubeconfig-failed:<step>:<reason>, and publish-join.sh must run first. Exit 0 PASS, 1 FAIL,
# 3 VOID (= NOT a pass). The self-test runs first and the && is load-bearing.
	python3 -I scripts/check-drain-kubeconfig-publishing.py --self-test && \
		python3 -I scripts/check-drain-kubeconfig-publishing.py

check-fail-messages-fixed:   # a chart's error messages carry nothing from a field (0.17.11)
# Static: every `fail` / `required` message must be a string literal, or a printf whose only
# arguments are .Chart.Name/.Chart.Version/.Release.Name/.Release.Namespace. Both charts. Exit 0 PASS, 1 FAIL, 3 VOID (= NOT a pass); self-test first.
	python3 -I scripts/check-fail-messages-fixed.py --self-test && \
		python3 -I scripts/check-fail-messages-fixed.py charts/kubernetes-cluster charts/baremetal-host

check-sources-overridable:   # every source the blades fetch from must be overridable (#282, 0.17.14)
# Renders the REAL cpUserData, cpReplicaUserData and workerUserData with helm. With nothing set they
# must fetch from exactly today's upstream URLs; with every source pointed at a mirror, no literal
# URL may be left whose host is not the mirror (a census, so a NEW hard-coded download fails it);
# registry mirrors must render parseable hosts.toml files, and the config_path guard is executed.
# Exit 0 PASS, 1 FAIL, 3 VOID (= NOT a pass). The self-test runs first and the && is load-bearing.
	python3 -I scripts/check-sources-overridable.py --self-test && \
		python3 -I scripts/check-sources-overridable.py

check-node-network:   # resolvers, link labels and the advertised address come from values (#282, 0.17.14)
# Renders the REAL chart: the bootstrap BaremetalHost's network_data must carry `port<i>` links with
# their MACs and exactly the resolvers network.dnsServers names. Cuts the single-CP address block
# out of the rendered cp-init.sh and EXECUTES it with a stubbed `ip`: default route, no route with
# one or two addresses, controlPlane.advertiseSubnet. Exit 0 PASS, 1 FAIL, 3 VOID (= NOT a pass).
# The self-test runs first and the && is load-bearing.
	python3 -I scripts/check-node-network.py --self-test && \
		python3 -I scripts/check-node-network.py

check-configuration-ref:   # configurationRef.namespace is the namespace used, or refused (0.17.15)
# Renders the REAL chart with `helm template --namespace`: the defaults render in any namespace,
# every BaremetalHost child gets the namespace its resources are created in, and a value naming
# another namespace is refused by validate.yaml alone, with the chart's own message. Every lifecycle
# template must take configurationRef from the helper. Exit 0 PASS, 1 FAIL, 3 VOID (= NOT a pass).
# The self-test runs first and the && is load-bearing.
	python3 -I scripts/check-configuration-ref.py --self-test && \
		python3 -I scripts/check-configuration-ref.py

check-text-fields:   # text fields are checked: declared, with a form, on one line (0.8.4 / 0.17.16)
# Static: every .Values path a template of either chart reads is declared in values.schema.json,
# every text field has a pattern or an enum, no pattern accepts a line break or control character
# (read as Go reads it), and name fields are DNS-1123 names. Needs no helm or cluster. Exit 0 PASS,
# 1 FAIL, 3 VOID (= NOT a pass). The self-test runs first and the && is load-bearing.
	python3 -I scripts/check-text-fields.py --self-test && \
		python3 -I scripts/check-text-fields.py

check-conflict-not-created:   # a node-state create must classify Ironic's NodeLocked 409 as nothing created (#288)
# Runs every declared conflictNotCreatedBody program in jq against 409 bodies built the way
# Ironic builds them, and fails a create on /v1/nodes/{x}/states/... that declares none. Reads
# git's TRACKED set; needs no cluster. Exit 0 PASS, 1 FAIL, 3 VOID (= NOT a pass). The
# self-test runs first and the && is load-bearing.
	python3 -I scripts/check-conflict-not-created.py --self-test && \
		python3 -I scripts/check-conflict-not-created.py

check-bmc-secret-in-status:   # a BMC password must not be able to reach CR status (#261)
# Two layers keep driver_info.redfish_password out of status: no allowlist admits it, and
# node's observe verbs strip it. Both are measured safe and neither was enforced. Reads
# git's TRACKED set (never .claude/worktrees); needs no cluster. Exit 0 PASS, 1 FAIL,
# 3 VOID (= NOT a pass). The self-test runs first and the && is load-bearing.
	python3 -I scripts/check-bmc-secret-in-status.py --self-test && \
		python3 -I scripts/check-bmc-secret-in-status.py

check-release-set-selftest:   # prove the built-set check can FAIL before trusting its silence
# hack/verify-release-set.py compares what release-oci built with charts/*/Chart.yaml, in
# the release workflow's verify-release-set job. The real run needs the release artifact
# and belongs there; this target is the controls only, the same split as
# check-schema-warnings-selftest. An empty artifact must FAIL, and a mutation arm must show
# that seeding `missing` the other way would let it pass.
	python3 -I hack/verify-release-set.py --self-test

check-findby-reachability:   # a findby verb that can NEVER fire, carrying dead config
# Observe consults findby only when IsResourceKnown is false, and IsResourceKnown has
# NO observation counter -- it is a pure function of the current spec. So if the get's
# path params all resolve at reconcile 1, findby is structurally unreachable and its
# queries and responseTransform are dead config that looks load-bearing.
#
# WHY: NodePower gained a get on 2026-11-08, which silently retired its findby --
# including an include_children query added after measuring 3 nodes vs 17 on the
# collection. Nothing noticed for FOUR MONTHS and the manifest asserted the opposite.
#
# BY-NAME IS ONE OF TWO ROUTES, which is why this is a screen and not a grep: a param
# resolves via step 3 (a spec field of the same name) OR step 5 (a mapping to a spec.*
# path). A mapping to status.* does NOT resolve pre-create -- the only reason Port's
# findby is reachable and the other five are not. Measured at oasgen 0.61.0 and 0.80.0.
#
# A param it cannot classify is VOID, not a pass. Deliberate keeps go in ACCEPTED with
# a reason, and an ACCEPTED entry matching nothing is itself a failure.
	python3 -I scripts/check-findby-reachability.py --self-test && \
		python3 -I scripts/check-findby-reachability.py

check-upstream-arm-drift:   # the contributed arm still matches the documents it copies
# tests/upstream-arms/ironic_real_definitions_test.go was contributed to oasgen as the
# over-eagerness arm for #455/#456, and its value rests entirely on being a faithful
# copy of manifests that change independently. Nothing kept them in step.
#
# It cost two stale claims, found 2026-11-21: ports' by-uuid GET gained a mapping at
# 000f05c (nine days earlier), and excludedSpecFields -- the file's stated premise --
# is gone from all four manifests. gofmt cannot see either; it reads syntax, not
# whether a Go literal still matches a YAML document elsewhere.
#
# DIVERGENCE IS ALLOWED AND MUST BE DECLARED, with a DATE, the same constraint this
# repo sent upstream for charts' float exemptions: an exemption a gate cannot verify is
# the shape that already failed here once. A verb the fixture merely does not model is
# a note, not a contradiction -- a subset is not a false claim.
	python3 -I scripts/check-upstream-arm-drift.py --self-test && \
		python3 -I scripts/check-upstream-arm-drift.py

check-properties-fixture:   # status.properties fixture still holds its three measured facts
# tests/properties-inspection/ pins what a BaremetalNode's inspection fields really look
# like (flat string map, `+00:00` offset timestamp, Ready=True/Available), measured on the
# lab 2026-11-28. The lab is an EMULATED BMC, so the fixture cannot exercise multi-key
# `properties` and the screen refuses a fixture that claims to. Controls run first.
	python3 -I scripts/check-properties-fixture.py --self-test && \
		python3 -I scripts/check-properties-fixture.py

check-screen-flags:   # every screen's mode flag takes both spellings and refuses the rest
# This repo spelled it `--selftest` on 7 screens and `--self-test` on 11, and the ones
# testing it with a bare `"--flag" in sys.argv` SILENTLY RAN THE OTHER MODE on a typo
# and exited 0. That produced two false conclusions in one session on 2026-11-21: a
# screen reported as "not running its controls" when the flag was merely misspelt, and
# a second read as failing when argparse had refused the argument.
#
# A SOURCE check, deliberately: `make check` already runs all the self-tests, so
# re-running them here would double the slowest part of the suite to re-learn what it
# knows. What it cannot know is whether a NEW screen follows the convention. Two live
# arms are kept because a source check proves the text and not the behaviour -- which
# is the whole lesson. An unrecognised shape is VOID, not a pass.
	python3 -I scripts/check-screen-flags.py --self-test && \
		python3 -I scripts/check-screen-flags.py

check-go-fmt:   # the Go files nothing in this repo compiles
# tests/oasgen-generator/ and tests/upstream-arms/ hold 8 Go files that NOTHING here
# builds, vets or formats -- they import another module's internal packages and there
# is no go.mod, so they are unbuildable by construction and run only when copied into
# the oasgen tree -- and when you copy them, set IRONIC_REPO to a checkout of this repo:
# they read its manifests/ and oas/, and since check-absolute-home-paths they carry no
# default pointing at one person's laptop. Unset, they VOID rather than pass.
# That is also why `security / go` and `security / codeql` correctly
# SKIP on every PR (measured: #125, #126, #127 all skip the same three).
#
# So a syntax error or formatting drift in any of them lands on main with all 12
# checks green and surfaces only when someone next copies the file upstream. gofmt
# needs no module and no imports, so it is the one part of the toolchain that runs
# here. It was not hypothetical: one file was ALREADY flagged when this was added.
#
# It sees syntax and layout, never types or semantics. See the script's header for
# what it deliberately does not catch.
	bash scripts/check-go-fmt.sh --self-test && bash scripts/check-go-fmt.sh

check-absolute-home-paths:   # no tracked file carries one machine's checkout path
# Diego's hard requirement, 2026-12-13: source is always general-purpose, never written for
# one specific use case. A path baked to one workstation is the smallest instance -- it works
# for exactly one person, and in a PUBLIC repo it publishes the account name. Six files
# carried one when this was added, four of them Go tests that `check-go-fmt` can only gofmt:
# they are unbuildable here by construction, so the path breaks when someone ELSE copies
# them upstream, which is the moment nobody is watching.
#
# TWO NARROW RULES: the macOS home root (never legitimate in tracked content) and
# /home/<user>/<...>/<this project> (a Linux checkout). The /home root ALONE is not a
# finding -- cloud-init writes /home/<distro user> on a provisioned blade and that is the
# guest's own path. A checkout under any other root is NOT caught; the script's header says
# so rather than guessing at roots.
#
# The screen is inside its own population: both needles are assembled from fragments so the
# file passes its own scan instead of being exempted from it.
	python3 -I scripts/check-absolute-home-paths.py --self-test && \
		python3 -I scripts/check-absolute-home-paths.py

check-action-pins:   # every `uses:` is a commit SHA with a `# vX.Y.Z` comment (#240)
# The shared pinned-uses check holds Krateo-owned workflows and actions to this; third-party
# actions were held to nothing, and the same action was pinned both ways here.
	@python3 -I scripts/check-action-pins.py --self-test
	@python3 -I scripts/check-action-pins.py

check-reusable-pin-agreement:   # one shared reusable-workflow repo, one commit per repository
# release-chart.yaml has said since #146 that this call, security.yml, lint.yaml and
# release-notes.yaml must all sit at ONE version of krateo-platformops/.github, because a
# shared internal script called at two versions is what that rule exists to prevent -- and
# said, correctly, that NOTHING ENFORCED IT. This is that enforcement.
#
# IT REALLY HAPPENED HERE. At a19b488 (#146) release-oci sat at 2.1.0 (aa90d48e) while
# security.yml, lint.yaml and release-notes.yaml stayed at 2.0.0 (7da11cb6): a migration
# moved the caller it was about and left the other three behind. Those four lines are the
# positive control in the self-test -- real repository history, not a synthetic mutation --
# and the screen run against that tree FAILS with 4 SPLIT-SHA findings naming all four.
#
# Grouped by whatever <owner>/<repo> each call references, so nothing here names an
# organisation, and a repo with several shared dependencies is held to the rule once per
# dependency. Three rules: SPLIT-SHA (two callers, two commits), VERSION-SKEW (one commit
# wearing two `# version` labels) and NO-VERSION (a bare sha, against PUBLISHING.md rule 9).
#
# NOT COVERED, DELIBERATELY, AND SAID OUT LOUD RATHER THAN IMPLIED: a tag or branch pin,
# which `pinned-uses` owns -- two screens on one rule is how they drift apart; whether a sha
# exists upstream or which tag it peels to, which needs the network and is preflight-refs'
# job; and a stale PROSE paragraph, which is what #272 actually left behind and which no
# rule separates from the legitimate historical discussion in those same comments.
#
# Fewer than two pins in every group is VOID (exit 2), never a pass -- agreement is vacuous
# where nothing existed to disagree, and this repo's own pre-sha-pinning commits are exactly
# that population. Exit 0 PASS, 1 FAIL, 2 VOID.
	python3 -I scripts/check-reusable-pin-agreement.py --self-test && \
		python3 -I scripts/check-reusable-pin-agreement.py

check-committed-credentials:   # no plaintext credential value in any tracked file
# WHY THIS EXISTS WHEN THE ORG ALREADY SCANS. It does: `security / filesystem` runs
# Trivy with scanners=vuln,secret,misconfig AND gitleaks. Both missed a jump host's
# password and a password-login example that sat in docs/ until #115, because the
# shared gitleaks allowlist classifies "documentation ... sample manifests" as "not
# secret stores". That is right about entropy false positives and wrong about a
# BLUEPRINT repo, whose product IS runbooks and sample manifests -- so the classes
# the org scanner excludes were the classes nothing checked.
#
# Proven, not assumed: run against e7ad134 (the commit before the #115 scrub) this
# screen FAILS and names all six real instances, including the jump-host password;
# on main it PASSES. A screen that cannot fail is worth less than no screen.
#
# It does NOT read git history, and that bound is the point: a green run here says
# nothing about what earlier commits contained. Scope any claim to what this screen
# actually measures -- the tracked working tree -- and never read a pass as a
# statement about history.
	python3 -I scripts/check-committed-credentials.py --self-test && \
		python3 -I scripts/check-committed-credentials.py

check-transition-gates:   # every NodeProvision render stays bounded by a live state gate
# WHAT THIS PROTECTS, because neither side says it alone. NodeProvision's create is
# dispatched by Observe reporting ABSENT, and for this kind findby can NEVER match
# (node_id absent from /v1/nodes items; no responseTransform, deliberately).
#
# CORRECTED 2026-11-16, AND THE OLD CLAIM WAS MINE: this comment said rdc
# "re-dispatches the provision PUT on every resync for as long as the CR exists".
# MEASURED TWICE -- at 0.61.0 and 0.73.0 -- that is FALSE for a create that lands.
# The 202 sets Pending, and the Pending guard then returns exists-and-up-to-date, so
# the dispatch count stays at 1 (ordering A) across 6.4 resync periods. The latch is
# the suppression, so re-dispatch-forever was never the steady state.
#
# THE GATE IS STILL JUSTIFIED, on two narrower mechanisms that the overstatement was
# hiding rather than supporting:
#   * the absence counters are keyed on `gen=<generation>;<kind>`, so a SPEC EDIT
#     resets them and re-enables dispatch -- the bound matters per generation, not
#     once per CR (oasgen, verified at their latched_absence.go);
#   * a create that ERRORS leaves Pending unset, so there is no latch and that case
#     DOES re-dispatch every resync. Ordering B's 2 dispatches are this path.
# So the gate bounds how long a CR exists to be re-dispatched into, which is a real
# bound on both mechanisms -- just not the one previously written down. An
# overstated justification is worse than a narrow one: it invites someone to check
# it, find it false, and remove the screen it was defending. The only
# thing bounding that is the chart: each transition is gated on a `lookup` of the live
# BaremetalNode's status.provision_state, so the gate closes when the node leaves the
# gating state and cdc removes the CR. An empty lookup yields "" and every eq-comparison
# is false, so the gates fail CLOSED.
#
# Nothing in the RestDefinition says "a chart limits my blast radius" and nothing in the
# chart says "without this gate the action re-fires forever". Change a gate to a values
# flag, or add a transition template without one, and the bound vanishes silently -- the
# only symptom being a provision transition re-issued every 3 minutes at a live node.
	python3 -I scripts/check-transition-gates.py --self-test && \
		python3 -I scripts/check-transition-gates.py

check-arm7-selftest:   # the premise arm's verdict mapping stays correct
# WHY A MEASUREMENT ARM IS SCREENED IN CI. The arm itself needs a kind cluster and
# cannot run here. Its VERDICT LOGIC can, and that is the part that has been wrong
# every time: v1 accepted an invalid Ironic transition and counted a line that was
# structurally always 0; v6 wired the dispatch count to `latched-absence-repeats` and
# so read 5 SUPPRESSIONS as 5 DISPATCHES, printing RE-DISPATCH_LOOP on a run that
# confirmed the premise. That nearly went to two repos as "0.73.0 regresses
# NodeProvision into a re-dispatch loop".
#
# The suite also could not FAIL until today -- it printed "exit 4 (want 4)" without
# comparing them, and --self-test ended in a hardcoded `exit 0`. Both fixed, and the
# suite is mutation-tested: reintroducing the v6 defect, or deleting either CSV-width
# gate or the version gate, each turns it red. Case 9 pins the mapping that actually
# broke (a flat `inferred` with a climbing `latched` MUST read premise-holds), and
# case 10 exists because a mutation proved nothing covered a wrong-width header.
	bash tests/provision-arms/arm7.sh --self-test

check-chart-selection-selftest:   # the transition-selection test's output parser can still see an object and an absence
# tests/chart-selection/transition-selection.sh renders charts/baremetal-host against a LIVE
# cluster and asserts which transition it emits per observed provision_state. The live run is
# `make test-chart-selection KIND_CLUSTER=<name>` and is NOT in `check`. Only its parser self-test
# is: a parser that returned "" for everything would read every negative cell as a pass.
	bash tests/chart-selection/transition-selection.sh --self-test

test-chart-selection:   # LIVE: chart transition selection per observed state; needs an explicit KIND_CLUSTER
# KIND_CLUSTER defaults to the protected lab above, so this target REFUSES unless it was given
# on the command line, and the script itself refuses that lab by name.
	@if [ "$(origin KIND_CLUSTER)" != "command line" ]; then echo "REFUSING: pass KIND_CLUSTER=<throwaway cluster> explicitly (the default is the protected lab)"; exit 1; fi
	KUBECONFIG_FILE=local/kubeconfig.$(KIND_CLUSTER) KUBE_CONTEXT=kind-$(KIND_CLUSTER) bash tests/chart-selection/transition-selection.sh

check-condition-flap-watcher-selftest:   # the Ready-flap instrument can still return FLAP, NO FLAP and VOID
# hack/watch-condition-flap.py is a TOOL, not a standing screen: it needs a live cluster and
# is run by hand for one experiment (does oasgen-provider 0.99.0's post-create recheck make
# Ready oscillate?). It is wired in here, and only its self-test, so the instrument cannot rot
# unnoticed between experiments. A flap detector that silently stopped detecting reads as
# "no flap" -- the exact false negative it exists to rule out -- so the self-test carries a
# mutation arm (a verdict ignoring the second transition must turn FLAP into NO FLAP).
# Fully offline: synthetic streams plus fake `kubectl` scripts, no cluster is touched.
# Three outcomes, not two (#189): a live arm whose fake kubectl never started inside its window
# (no start receipt, written as the stub's first act) or was cut off mid-stream (no done
# receipt, written after its emit loop) is VOID, not FAIL -- on a loaded host
# the subject was never observed, and FAIL would accuse it. The receipt is judged BEFORE the
# verdict. This target therefore exits 0 (all passed), 1 (an arm genuinely failed) or 2 (VOID:
# not a pass, re-run on a quieter host). A genuine wrong verdict from a stub that ran stays FAIL.
	python3 -I hack/watch-condition-flap.py --self-test

check-capture-watch-stream-selftest:   # the watch-stream recorder still labels its time bases and always writes a summary
# hack/capture-watch-stream.py is a TOOL: it reads a `kubectl get --watch` stream from stdin.
# Only its self-test is a standing screen, so the recorder cannot rot between experiments. A
# recorder that silently dropped its header, its re-list flag or its exit-cause summary still
# produces a plausible-looking file -- the exact failure it exists to make visible. Offline:
# in-memory feeds and child processes of the script itself; no kubectl, no cluster.
	python3 -I hack/capture-watch-stream.py --self-test

check-resync-cadence-selftest:   # the cadence tool still tells a starved worker pool from a slipped scheduler
# hack/resync-cadence.py is a TOOL: it reads a rest-dynamic-controller log from a file or
# stdin. Only its self-test is a standing screen, so the instrument cannot rot between
# experiments. A tool that grouped passes by line count or by the exact queuedAt string
# published "a tick was dropped" for a run whose enqueue clock never missed one; the
# self-test carries each of those regressions as a named case. Offline: it spawns only
# itself, never kubectl, and touches no cluster.
	python3 -I hack/resync-cadence.py --self-test

check-publisher-scope-selftest:   # the scope verifier can still tell a 403 from a failure
# The verifier itself needs a live OpenStack and so cannot run in CI. Its CLASSIFIER
# can: it is the part that decides whether a refusal is a reading, and the failure it
# exists to prevent is reading "the command failed" as "permission denied" -- which
# turns a wrong node name or an unreachable Keystone into a scoping PASS. So the
# classifier is self-tested here, including the two cases that must NOT read as
# FORBIDDEN (a 401 and a 404).
	./scripts/verify-publisher-scope.sh --self-test

chart-host-pinned:   # add the chart versions the LIVE CompositionDefinitions pin
	# NO LONGER NEEDED ON EVERY RESUME. It used to be, because the chartrepo pod
	# had no volumes and a restart wiped everything it served. The ConfigMap-backed
	# chartrepo (local/chartrepo.yaml) keeps its content in etcd, so it survives
	# pod restarts, node restarts and `docker stop`, and `chart-host` now MERGES
	# rather than replacing. Run this once after a chart bump, when a
	# CompositionDefinition still pins a version no longer in Chart.yaml -- it
	# rebuilds that version from git and merges it in.
	./scripts/chart-host-pinned.sh

composition-up: chart-host   # install both CompositionDefinitions
	$(KUBECTL) apply -f manifests/compositiondefinition-baremetal-host.yaml
	$(KUBECTL) apply -f manifests/compositiondefinition-kubernetes-cluster.yaml
	$(KUBECTL) -n krateo-system wait --for=condition=Ready compositiondefinition/baremetal-host --timeout=180s
	$(KUBECTL) -n krateo-system wait --for=condition=Ready compositiondefinition/kubernetes-cluster --timeout=180s

# RE-POINTED 2026-11-25. It applied manifests/baremetallifecycle-example.yaml, a
# BaremetalLifecycle instance of the retired chart. It now applies a BaremetalHost, so
# the free local demo survives the retirement -- deliberately NOT one of the
# baremetalhost-blade*.yaml manifests, which address real lab blades over Redfish: a
# demo target must never power-cycle hardware.
composition-demo: # create a fake-hardware BaremetalHost; cdc walks it enroll -> active
	$(KUBECTL) apply -f manifests/baremetalhost-fake-demo.yaml
	@echo "watch: $(KUBECTL) -n $(IRONIC_NS) get node.baremetal.ogen.krateo.io metal-a -o jsonpath='{.status.provision_state}'"

# --- Real Ironic via a Keystone-auth proxy --------------------------------------
# Point the operator at any Keystone-protected Ironic (on-prem or hosted) without changing the
# operator: a proxy authenticates with your clouds.yaml and the `ironic` Service is repointed
# at it. The OAS server URL never changes.
CLOUDS_FILE ?= clouds.yaml
# Default cloud entry name used by the openstack client in lab tooling when
# authenticating to the lab Keystone. Must match an entry in clouds.yaml.
# `ironic-system` is the system-scoped admin entry used in the integration lab.
# WHY, stated as the rule rather than as the symptom: `baremetal:port:create` is
# `(role:admin and system_scope:all) or ... or (role:admin and project_id:%(node.owner)s)
# or (role:manager and project_id:%(node.owner)s) or (role:service and project_id:%(node.owner)s)`
# -- measured 2026-11-28 from `ironic.common.policy.list_policies()` in the running
# conductor. So a project-scoped admin is refused on a node whose `owner` does NOT match
# its project, which at the deploy walk is every freshly enrolled node, because nothing
# sets `owner` yet. It is a property of the NODE, not of project scope.
OS_CLOUD ?= ironic-system

# --- What backs Service/ironic ---------------------------------------------------
#
# AGNOSTIC BY CONSTRUCTION, and verified rather than asserted on 2026-11-04:
# every OAS document addresses `ironic.openstack.svc.cluster.local:6385`, and a
# server-side render of kubernetes-cluster contains ZERO occurrences of
# `wireguard`, `wg0`, `bifrost` or `wg-lab-route`. The operator and the charts
# cannot tell whether Ironic is in-cluster, on another host, or across a VPN.
# The only addresses in the render come from values (environment input) or are
# derived at runtime -- the VIP the bootstrap node picks with `arping -D`.
#
# So "which Ironic" is a property of THIS layer only, and switching it is
# ALWAYS EXPLICIT. There is deliberately no `*-down` target any more: the two
# that existed patched `selector: {app: ironic}`, which selects the in-cluster
# FAKE Ironic holding zero nodes. They read as "undo" and silently repointed
# Krateo at an empty Ironic -- every node would appear to vanish, with nothing
# erroring. Measured 2026-11-04.
#
# Point this at your own environment's manifest; nothing below assumes a VPN.
IRONIC_BACKEND_MANIFEST ?= manifests/wg-lab-route.yaml

ironic-backend-direct: # Service/ironic -> the endpoint IRONIC_BACKEND_MANIFEST declares (no proxy)
	@test -f "$(IRONIC_BACKEND_MANIFEST)" || { echo "ERROR: IRONIC_BACKEND_MANIFEST not found: '$(IRONIC_BACKEND_MANIFEST)'"; exit 1; }
	# selector:null FIRST. A Service with any selector makes Kubernetes manage
	# its EndpointSlices, which silently overrides the hand-written one -- so
	# applying the manifest while a selector is still set does nothing useful.
	-$(KUBECTL) -n $(IRONIC_NS) patch service ironic --type=merge -p '{"spec":{"selector":null}}'
	$(KUBECTL) apply -f $(IRONIC_BACKEND_MANIFEST)
	@echo "ironic Service -> endpoint from $(IRONIC_BACKEND_MANIFEST). Operator endpoint (OAS) unchanged."
	$(KUBECTL) -n $(IRONIC_NS) get endpointslice -l kubernetes.io/service-name=ironic \
		-o custom-columns=NAME:.metadata.name,ENDPOINTS:.endpoints[*].addresses

ironic-backend-local: # Service/ironic -> the in-cluster fake Ironic (local testing ONLY)
	@echo "NOTE: this selects the in-cluster fake Ironic. It holds no real nodes."
	$(KUBECTL) -n $(IRONIC_NS) patch service ironic -p '{"spec":{"selector":{"app":"ironic"}}}'

# --- Remote standalone Ironic (Bifrost) -----------------------------------------
# Point the operator at a real Bifrost on a remote Linux host. See docs/BIFROST.md.
bifrost-up:   # deploy the in-cluster proxy and point `ironic` Service at a remote Bifrost (set BIFROST_URL=http://host:6385)
	@test -n "$(BIFROST_URL)" || { echo "ERROR: set BIFROST_URL=http://<bifrost-host>:6385"; exit 1; }
	@sed 's|__UPSTREAM__|$(BIFROST_URL)|' manifests/bifrost-nginx.conf.tpl > /tmp/bifrost-nginx.conf
	$(KUBECTL) -n $(IRONIC_NS) create configmap bifrost-proxy-nginx \
		--from-file=nginx.conf=/tmp/bifrost-nginx.conf --dry-run=client -o yaml | $(KUBECTL) apply -f -
	$(KUBECTL) apply -f manifests/bifrost-proxy.yaml
	$(KUBECTL) -n $(IRONIC_NS) rollout restart deploy/bifrost-proxy
	$(KUBECTL) -n $(IRONIC_NS) rollout status deploy/bifrost-proxy --timeout=120s
	# Setting ANY selector makes Kubernetes manage this Service's EndpointSlices,
	# which overrides the hand-written one. That is intended here and it is also
	# destructive: it replaces whatever backend was in place.
	@echo "WARNING: this replaces the current Service/ironic backend. Restore afterwards with"
	@echo "         make ironic-backend-direct   (or ironic-backend-local for the fake)"
	$(KUBECTL) -n $(IRONIC_NS) patch service ironic -p '{"spec":{"selector":{"app":"bifrost-proxy"}}}'
	@echo "ironic Service -> Bifrost at $(BIFROST_URL). Operator endpoint (OAS) unchanged."

# bifrost-down REMOVED 2026-11-04: it patched `selector: {app: ironic}`, i.e. the
# in-cluster fake Ironic. To leave bifrost mode, say which backend you want:
#   make ironic-backend-direct   (the endpoint IRONIC_BACKEND_MANIFEST declares)
#   make ironic-backend-local    (the in-cluster fake, for local testing)

# --- Lab cluster: dedicated kind cluster with in-cluster WireGuard + Keystone proxy ----
# A separate kind cluster (default name: ironic-lab) where the WireGuard tunnel runs inside the
# proxy pod, so the host's networking stays untouched. The operator pods talk to
# `ironic.openstack.svc.cluster.local:6385` and traffic exits via WG to the real Ironic.
# ironic-kog, NOT ironic-lab. This said `ironic-lab` until 2026-11-12, and no such
# cluster exists -- measured: `kind get clusters` lists ironic-kog (plus other
# sessions'), and the docs say ironic-kog 22 times against ironic-lab 5. A stale
# local/kubeconfig.ironic-lab is still on disk, which is what makes the dead name
# look live.
#
# So `make lab-up` would have built a SECOND, EMPTY cluster while the operator
# believed they had rebuilt the lab, and `make lab-down` would have deleted nothing
# while reading as "delete my lab". Neither was noticed because nothing runs either
# target -- the fourth target this week that was broken and invisible for exactly
# that reason, after apply-restdef omitting power, the publish list silently
# dropping a chart, and local-up's unresolvable credential.
LAB_CLUSTER ?= ironic-kog
WG_CONF     ?= local/wireguard/ironic-lab.conf
# NOTE: `managementCluster.apiUrl` (http://198.51.100.5:8443; removed in chart 0.13.25) had no listener.
#
# Measured 2026-11-04, and the ADDRESS is fine -- the LISTENER is gone:
#   * the live wg-lab-route pod still holds 198.51.100.5/32 on wg0, and the
#     lab routes 198.51.100.0/28 through the tunnel, so the address resolves
#     and routes. (198.51.100.0/24 is RFC 5737 TEST-NET-2, chosen deliberately
#     as an overlay range precisely because it is not routed on the internet.)
#   * but :8443 was served by a `mgmt-api-proxy` kubectl-proxy SIDECAR inside
#     the wg-ironic-proxy pod. wg-lab-route has ONE container and no such
#     sidecar, and nothing listens on 8443 on that address.
#
# So the CP cloud-init's publish-workload-kubeconfig.sh POSTs into a refused
# connection, retries 5 times, logs to the blade and exits 1 without gating
# bring-up -- which is why the <cluster>-workload-kubeconfig Secret has never
# existed. Tracked separately; do NOT "fix" it by reinstating the proxy, which
# would overwrite Service/ironic and break the route to Ironic.
# Project-scoped admin works for node:create and port:create when `node.owner` matches the
# caller's project -- the parenthetical this comment already had is the whole mechanism.
# THE MICROVERSION NUMBERS HERE WERE WRONG and are removed rather than corrected in place,
# because they named the wrong variable: measured from `ironic.api.controllers.v1.versions`
# in the running pod, v1.109 adds a `health` field to the node object and has nothing to do
# with ports, scope or ownership; v1.99 gates nothing relevant either. The microversions that
# DO touch this are v1.50 (owner on the node), v1.65 (lessee), v1.71 (scope-based roles) and
# v1.80 (project create/delete of nodes). None of them is what produced the 403 -- an unset
# `owner` is.
# OS_CLOUD default is set above (currently `ironic-system`); lab tooling only.

# v2026-11-04: applies wg-lab-route, NOT the removed wg-ironic-proxy.
#
# The proxy was superseded by the "zero proxies" work: wg-lab-route is a
# DaemonSet that terminates the tunnel and publishes `ironic` and `keystone`
# Services backed by EndpointSlices pointing straight at the lab gateway. Both
# manifests declared `Service/ironic`, so this target used to OVERWRITE the
# working Service with a selector aimed at proxy pods that no longer exist --
# i.e. running it would have broken Krateo's only route to Ironic. Measured
# 2026-11-04; the proxy manifest is deleted.
lab-tunnel-up: # apply the WG route DaemonSet + the extra-bridge + their Secrets/ConfigMaps
	@test -f "$(WG_CONF)" || { echo "ERROR: set WG_CONF (got '$(WG_CONF)')"; exit 1; }
	@test -f "$(CLOUDS_FILE)" || { echo "ERROR: set CLOUDS_FILE (got '$(CLOUDS_FILE)')"; exit 1; }
	$(KUBECTL) apply -f manifests/wg-lab-route.yaml
	$(KUBECTL) -n $(IRONIC_NS) create secret generic ironic-wg-config \
		--from-file=wg0.conf="$(WG_CONF)" --dry-run=client -o yaml | $(KUBECTL) apply -f -
	$(KUBECTL) -n $(IRONIC_NS) create secret generic ironic-clouds \
		--from-file=clouds.yaml="$(CLOUDS_FILE)" --dry-run=client -o yaml | $(KUBECTL) apply -f -
	$(KUBECTL) -n $(IRONIC_NS) create configmap ironic-extra-bridge-script \
		--from-file=ironic-node-extra-bridge.py=scripts/ironic-node-extra-bridge.py --dry-run=client -o yaml | $(KUBECTL) apply -f -
	$(KUBECTL) apply -f manifests/ironic-extra-bridge.yaml
	$(KUBECTL) -n $(IRONIC_NS) rollout status ds/wg-lab-route --timeout=300s
	$(KUBECTL) -n $(IRONIC_NS) rollout status deploy/ironic-extra-bridge --timeout=300s

lab-up: # bring up the lab cluster end-to-end (kind + Krateo + WG/proxy + RestDefinitions)
	$(MAKE) KIND_CLUSTER=$(LAB_CLUSTER) KUBECONFIG_FILE=local/kubeconfig.$(LAB_CLUSTER) \
		kind-up krateo-up lab-tunnel-up restdef-up

lab-down: # delete the lab kind cluster (REFUSES on the protected lab unless forced)
	# NAMING REALITY MADE THIS TARGET DANGEROUS, so it is guarded in the same change.
	# While LAB_CLUSTER was a cluster that did not exist, `lab-down` was a no-op. Now
	# that it names the real lab, it would delete 8 provisioned blades, 16 Ports, a
	# 3+4 HA Kubernetes cluster and 32 Ready CRs.
	#
	# The chart inputs are in git; the PROVISIONED state is not -- blade disks, the
	# enrolment, the Keystone token -- so a rebuild is hours, and `kind delete` is
	# irreversible. Diego, asked directly on 2026-11-11: keep it stopped, do not
	# delete. Stopping costs 0 CPU and 0 memory, measured, so there is no pressure
	# to delete it at all.
	#
	# Any OTHER lab cluster deletes normally; only the protected name is refused.
	$(call PROTECT_LAB,$(LAB_CLUSTER))
	-kind delete cluster --name $(LAB_CLUSTER) --kubeconfig local/kubeconfig.$(LAB_CLUSTER)

ironic-noauth-token:   # a placeholder token so the Configurations can RESOLVE on noauth Ironic
	# The local standalone Ironic runs NOAUTH, but all six applied Configurations
	# declare `authentication.apiKey.tokenRef` -> secret/ironic-keystone-token.
	# Nothing creates that secret locally, so on a fresh `make local-up` every
	# generated controller has a credential reference it cannot resolve.
	#
	# The endpoint ignores the header; the reference just has to resolve. This repo
	# already established that pattern -- scripts/probe-0430-config-header.sh creates
	# `--from-literal=token=dummy` against its mock for exactly this reason.
	#
	# CREATE-IF-ABSENT, deliberately, and this is the load-bearing part. On the real
	# lab the token is a LIVE Keystone token rewritten every 20 minutes by the
	# keystone-token-refresher CronJob. An unconditional `create --dry-run | apply`
	# would overwrite a working credential with the literal string "dummy-noauth" and
	# every call to Ironic would start failing 401 -- so this target is wired into
	# `local-up` only, never into `restdef-up`, which both environments run.
	@$(KUBECTL) -n $(IRONIC_NS) get secret ironic-keystone-token >/dev/null 2>&1 \
		&& echo "secret/ironic-keystone-token already exists -- left alone (this may be a REAL token)" \
		|| { $(KUBECTL) -n $(IRONIC_NS) create secret generic ironic-keystone-token \
			--from-literal=token=dummy-noauth \
			&& echo "created placeholder secret/ironic-keystone-token (noauth Ironic ignores it)"; }

# NOTE: this target relies on prerequisites running LEFT TO RIGHT, which plain
# `make` does and `make -j` does not. That was already true before
# ironic-noauth-token was added -- kind must exist before Ironic is deployed into
# it, and Krateo before the RestDefinitions it generates CRDs from -- so a parallel
# run was never going to work here. Stated rather than fixed, because serialising it
# with order-only prerequisites would imply the rest is parallel-safe, and it is not.
local-up: kind-up ironic-up krateo-up ironic-noauth-token restdef-up   # full local stack: kind + Ironic + Krateo + RestDefinitions

local-down:   # delete the whole local kind cluster (REFUSES on the protected lab)
	# README.md and docs/usage.md both present this as the plain "tear down" step of
	# the quickstart -- and with no arguments it resolved to
	# `kind delete cluster --name ironic-kog`, the protected lab. Anyone following
	# the README on this machine destroyed it. Guarded 2026-11-12.
	$(call PROTECT_LAB,$(KIND_CLUSTER))
	-kind delete cluster --name $(KIND_CLUSTER) --kubeconfig $(KUBECONFIG_FILE)
