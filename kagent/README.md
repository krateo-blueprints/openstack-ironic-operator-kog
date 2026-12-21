# kagent Agent: `ironic-kog-expert`

A [kagent](https://kagent.dev) Agent CRD that turns an LLM into a
subject-matter expert on this blueprint:

- The two-layer architecture (KOG-generated Ironic primitives + the
  `BaremetalHost` Helm chart reconciled as an FSM by Krateo core-provider).
- State-machine semantics, stuck-state recovery via `spec.undeploy`,
  `undeployMode=none` fast path.
- Comparison against `metal3-io/baremetal-operator` (see
  [`docs/VS-METAL3.md`](../docs/VS-METAL3.md)).

The system prompt embeds the non-obvious gotchas (port ordering, CRD
version stripping, stuck CRD finalizer, `system_scope:all` workaround,
no-manual-power-ops) and the triage recipe.

## What it looks like

![ironic-kog-expert answering "How does the BaremetalHost composition drive Ironic state transitions?"](./screenshots/ironic-kog-expert-chat.png)

The agent picks apart the FSM exactly the way the blueprint is wired:
`composition-dynamic-controller` reconciles the `BaremetalHost`, the chart
re-renders with a Helm `lookup` reading live `provision_state` from the
`nodes.baremetal.ogen.krateo.io` primitive, `transition-*.yaml` templates
gate on that state and render a `NodeProvision` / `NodePower` primitive
CR, and the Layer-1 `rest-dynamic-controller` for that primitive issues
the Ironic REST call. Right pane shows the wired-in `k8s_*` tools the
agent uses to inspect/patch resources on the cluster.

## Prerequisites

### 1. Install kagent

Pulled directly from the GHCR OCI registry — no `helm repo add` needed.
Verified working on kagent v0.9.6.

```bash
kubectl create ns kagent --dry-run=client -o yaml | kubectl apply -f -

helm upgrade --install kagent-crds \
  oci://ghcr.io/kagent-dev/kagent/helm/kagent-crds \
  --version 0.9.6 --namespace kagent --wait --timeout 5m

helm upgrade --install kagent \
  oci://ghcr.io/kagent-dev/kagent/helm/kagent \
  --version 0.9.6 --namespace kagent \
  --set providers.default=anthropic \
  --set providers.anthropic.model=claude-sonnet-4-6 \
  --timeout 10m
```

Swap `providers.default` for `openAI`, `gemini`, `azureOpenAI`, or
`ollama` if you want a non-Anthropic auto-`ModelConfig`. The chart
auto-creates a `ModelConfig` named `default-model-config` matching
whichever provider you pick.

### 2. Choose a model provider

This repo ships no provider. The Agent references **`default-model-config`**,
the `ModelConfig` the kagent chart creates for the `providers.default` you
installed it with. Create the Secret that provider expects and nothing here
needs editing. For the Anthropic example above:

```bash
kubectl -n kagent create secret generic kagent-anthropic \
  --from-literal=ANTHROPIC_API_KEY='sk-ant-...'
```

| `providers.default` | secret name        | secret key          |
|---------------------|--------------------|---------------------|
| `anthropic`         | `kagent-anthropic` | `ANTHROPIC_API_KEY` |
| `openAI`            | `kagent-openai`    | `OPENAI_API_KEY`    |
| `gemini`            | `kagent-gemini`    | `GOOGLE_API_KEY`    |

#### Through an LLM gateway

On a Krateo platform, models are reached through its LLM gateway, which holds
the provider credentials. Any OpenAI-compatible endpoint works the same way:
apply a `ModelConfig` like this one and set `spec.declarative.modelConfig` in
[`agent-ironic-expert.yaml`](./agent-ironic-expert.yaml) to its name.

```yaml
apiVersion: kagent.dev/v1alpha2
kind: ModelConfig
metadata:
  name: llm-gateway
  namespace: kagent
spec:
  provider: OpenAI                 # the API the gateway speaks, not the model behind it
  model: <model-name>
  openAI:
    baseUrl: http://<gateway-host>/llm/v1
  apiKeySecret: llm-gateway        # a Secret you create in this namespace
  apiKeySecretKey: OPENAI_API_KEY
```

kagent supports more providers; see its
[documentation](https://kagent.dev/docs/kagent/supported-providers).

### 3. Built-in `kagent-tool-server`

Shipped automatically by the kagent helm chart as a `RemoteMCPServer`.
Provides the `k8s_*` tool family the Agent uses. No extra setup.

## Apply

```bash
kubectl apply -f kagent/agent-ironic-expert.yaml
kubectl -n kagent get agent ironic-kog-expert
```

Then open the kagent UI (or the A2A endpoint) and ask one of the example
prompts under `spec.declarative.a2aConfig.skills`:

- "How does the `BaremetalHost` composition drive Ironic state transitions?"
- "`blade07` has been in `wait call-back` for 20 minutes — what now?"
- "Why would I pick this over metal3?"
- "Walk me through the `spec.undeploy` widening introduced in v0.3.4."

## What the agent can do

- Read `BaremetalHost`, `BaremetalNode`, `Port`, `NodeProvision`, `NodePower` CRs
  and explain the live FSM position.
- Patch `spec.undeploy`, `spec.online`, `spec.image` on a `BaremetalHost`
  to drive the FSM (with confirmation).
- Tail pod logs from the `rest-dynamic-controller`s and the cdc when diagnosing
  reconciliation hangs. (Corrected 2026-11-16: this said `keystone-ironic-proxy`,
  deleted 2026-11-04 -- authentication is a Configuration CR plus the
  `keystone-token-refresher` CronJob, and nothing sits in the request path.)
- Cite the canonical docs (`USER-GUIDE.md`, `VS-METAL3.md`,
  `TEST-PLAN.md`, `ORPHAN-RECOVERY.md`) verbatim where relevant.

## What the agent will not do

- Curl Ironic power endpoints directly (always goes through `spec.online`).
- Recommend `kubectl delete bh <name>` on an `active` blade — it walks
  you through `spec.undeploy: true` first.
- Mock or invent Ironic state — it reads `provision_state` from the live
  `BaremetalNode` CR via `k8s_get_resource_yaml`.
