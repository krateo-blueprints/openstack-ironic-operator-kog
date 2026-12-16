---
type: Runbook
title: Publishing to the Krateo Marketplace
description: How the two blueprints — kubernetes-cluster and baremetal-host — reach the Krateo Marketplace. The channel gate's three in-package requirements, the curated-index and live-index routes to a card, the one-time publish-token setup, why a chart version IS the served composition apiVersion, and why upgrading the lab stays a separate decision.
resource: oci://ghcr.io/krateo-blueprints/charts/kubernetes-cluster
tags: [marketplace, blueprints, krateo, charts, publishing, runbook]
timestamp: 2026-11-06T00:00:00Z
---

# Publishing to the Krateo Marketplace

This repo ships **two** Marketplace blueprints:

| Chart | Card | Category |
|---|---|---|
| `charts/kubernetes-cluster` | Kubernetes on Bare Metal | compute |
| `charts/baremetal-host` | Bare-Metal Host (OpenStack Ironic) | compute |

`baremetal-discovery` and `baremetal-lifecycle` are **not** blueprints and are
not published to the channel. They are the superseded discovery/lifecycle split
that `baremetal-host` absorbed into one resource. They live under `charts/`, carry
`krateo.io/publish: "false"`, and are correctly rejected by the channel gate
anyway, because neither carries an in-chart `compositiondefinition.yaml` — the
gate is doing its job, not blocking us.

The two throwaway measurement rigs, `hook-rbac-probe` and `release-adopt-probe`,
are **not under `charts/` at all**: they live in `tests/charts/`. The org's shared
release workflow discovers charts by walking the repo and pruning directories
named `test`/`tests`, so the directory excludes them with no workflow needing to
read an annotation — one mechanism rather than two. `scripts/check-chart-renders.py`
renders both roots, deliberately: `hook-rbac-probe`'s whole value is its packaged
object shape, so a probe that silently stopped being rendered would be a lost
measurement, not a saved one. The org repository standard asks for `test/charts/`;
this repo already had `tests/`, and the prune list covers both spellings.

Run `make check-blueprints` before tagging. It reproduces the gate locally and
covers six further failures the gate passes and the Marketplace then shows.

---

## How a chart becomes a card

There are two routes, and only the second is self-service.

**1. The curated catalog.** The portal reads a `blueprints-catalog-index`
ConfigMap. That ConfigMap is built by `krateo-blueprints/marketplace`'s
`hack/build-index.py`, which fetches **this same live channel index** and removes
only 18 named platform charts (`portal`, `installer`, `krateo-frontend`, …).

So publishing to the channel is enough for this route too — there is no PR to
raise and no list to be added to. What it costs is time: the ConfigMap only
learns about a new chart when `krateo-marketplace-catalog` is released again, and
that release is not ours to cut.

**2. The live index** (portal PR #292, merged 2026-10-05). The portal also reads
`https://krateo-blueprints.github.io/charts/blueprints/index.yaml` and adds a
card for every chart the ConfigMap does not already carry **whose newest version
carries the `krateo.io/source-repo` annotation**. Publishing to the channel is
then enough; nobody else has to act.

**2 is what the annotation buys: immediacy, not existence.** Without it the
blueprint still reaches the Marketplace, on route 1, whenever the catalog is next
released. With it the card appears as soon as the publish lands.

```yaml
annotations:
  krateo.io/source-repo: "krateo-blueprints/openstack-ironic-operator-kog"
```

The portal's selection predicate is literally
`(.value[0].annotations["krateo.io/source-repo"] // "") != ""`. The filter exists
because the live index also carries 18 platform charts the curation removed on
purpose (`portal`, `installer`, `krateo-frontend`, …), none of which is
annotated.

Checked against the real index on 2026-11-05: **no entry carries that
annotation yet** — not `baremetal-lifecycle` 0.3.1 (this product's own, published
before the current publisher existed), and not the `aws-*-stack` blueprints
either. portal#292's own validation table says the same thing in its third row:
*"real live index (no source-repo entries yet)"*, with the output identical to
`main`'s.

Two things follow, and both are worth saying plainly:

- Every card in the Marketplace today came through route 1. Route 2 is merely
  newer, not better-travelled, and these two blueprints would be the first
  entries to use it. If a card does not appear, that is the thing to suspect
  first, and route 1 is the fallback that needs no annotation at all.
- Nothing warns you either way. The gate does not check the annotation, the
  index does not require it, and the portal simply does not select the entry.

Note the `[0]`: the predicate reads the entry's **newest** version. An older
annotated version does not keep the card alive once a newer un-annotated one
publishes. `make check-blueprints` fails if the annotation goes missing from
either chart.

---

## The channel gate, exactly

`krateo-blueprints/charts/.github/workflows/publish-chart.yaml` admits a chart
to the `blueprints` channel only if the **packaged `.tgz`** contains:

1. `values.schema.json`
2. `compositiondefinition.yaml` (or `.yml`)

…and `Chart.yaml`'s `icon` begins with `https://`.

Three things about that are worth knowing before you trust it:

- **It reads the archive, not the source tree.** A `compositiondefinition.yaml`
  sitting *beside* the chart does not count. Ours is at
  `charts/<name>/compositiondefinition.yaml`, and `make check-blueprints` packages
  the chart and reads the archive for the same reason — `.helmignore` is
  invisible to a source-tree check.
- **The icon test is a scheme test only.** A
  `https://github.com/owner/repo/blob/main/logo.svg` URL passes it and then
  renders a blank card, because that URL serves an HTML page rather than an
  image. Our screen additionally rejects `/blob/` URLs and, with
  `BLUEPRINT_ONLINE=1`, fetches the URL and requires an `image/*` content type.
- **Names are unique per channel.** Re-measured 2026-11-07: `kubernetes-cluster`
  and `baremetal-host` are free; `baremetal-lifecycle` and `ironic` are taken.
  Who holds them is not what this section said before, and both corrections
  change what you would do about it:

  - `baremetal-lifecycle` 0.3.1 is **this repository's own chart** —
    `maintainers: openstack-ironic-operator`, with a description identical to
    `charts/baremetal-lifecycle/Chart.yaml` (now 0.3.2). The name is not held by
    a stranger.

    It does **not** follow that this repo's publish path has ever worked, and an
    earlier draft said it did ("we published it, on or before 2026-08-19, so
    this repo *has* reached the channel successfully at least once"). That date
    is the 221-millisecond import of 311 charts in the table below — somebody's
    bulk backfill, which our chart was swept into. The openstack blueprint
    reports the same of its own 0.2.0 entries (their #184: a one-off backfill,
    not that repo's pipeline). So there is **no evidence any release of ours has
    reached this channel**, which makes the 401 below the likely original and
    only state of the publish path rather than a regression.
  - `ironic` 0.2.0 is the **upstream OpenStack-Helm chart** — `maintainers:
    OpenStack-Helm Authors`, `home: docs.openstack.org/ironic/latest/`,
    `sources: opendev.org/openstack/{ironic,openstack-helm}`. This section
    previously attributed it to `krateo-blueprints/krateo-openstack-blueprint`.
    The index does not support that — the entry carries no
    `krateo.io/source-repo` annotation — and that repo reports it has never
    published to this channel at all: its cross-org feed step is skipped because
    `feed_repo` is empty, and GHCR is its only channel.

    Refined 2026-11-07, because "upstream's chart" names the metadata and not
    the publisher. This channel holds **28 charts whose `maintainers` is
    `OpenStack-Helm Authors`** — aodh through watcher — and **every one is at
    exactly 0.2.0**. Upstream does not version 28 service charts in lockstep, so
    a uniform 0.2.0 is one pipeline packaging a vendored subchart set at its
    umbrella's version. The umbrella is here too: `openstack` 0.2.0, whose
    `sources` name `github.com/<personal-predecessor>/krateo-openstack-blueprint`
    — the personal-namespace predecessor of the blueprint, which is exactly why
    `krateo-blueprints/krateo-openstack-blueprint` can truthfully report it has
    never published here.

    So the name `ironic` is held by the openstack-blueprint lineage, not by
    upstream. Practically that is better than a stranger holding it: it is one
    team's to move or rename, and a publish from the current repo extends that
    chart rather than colliding with someone unreachable. It also means the
    "stale at 0.2.0" that repo sees is not its pipeline publishing an old
    version — its pipeline has published nothing, and 0.2.0 is its
    predecessor's.

  The complementarity still holds, just not via the repo named before: the
  channel's `ironic` deploys the service, `baremetal-host` manages a machine
  through it, `kubernetes-cluster` builds a cluster out of those machines.

- **Do not reason about name ownership from `krateo.io/source-repo`.** 1551 of
  the 1558 versions in the blueprints index carry no such annotation; the only
  ones that do are `meetup-site` (4 versions), `acme-feedback` and
  `event-feedback`. An earlier draft of this section asserted the publisher
  "refuses to overwrite a name owned by a different `krateo.io/source-repo`".
  Whatever it does on a collision, the index gives no evidence it keys on that
  annotation. Treat a taken name as taken and pick another.

- **A stale channel index is the normal state.** Measured 2026-11-07:
  byte-identical at 1,618,360 bytes, 810 charts, 1558 versions, and no `created`
  later than 2026-10-09 — **nothing has entered this channel in 29 days**. A
  chart missing from the index still does not by itself prove the publish
  failed, so pair it with the job conclusion.

- **`created` DOES date a write, and an earlier draft of this bullet denied it.**
  That draft read: `generated` equals the newest `created`, "so the whole file is
  one regeneration and no `created` in it dates a publish". The first half is
  true and the inference does not follow — `created` is preserved across
  regenerations. The openstack blueprint session caught it; measuring the whole
  distribution shows five write events, not one:

  | `created` date | versions | span | reading |
  |---|---|---|---|
  | 2026-08-19 | 311 | 221 **ms** | bulk import |
  | 2026-10-06 | 7 | 17 hours | ordinary individual publishes |
  | 2026-10-07 | 206 | 29 s | batch |
  | 2026-10-08 | 828 | 53 min | batch |
  | 2026-10-09 | 206 | 73 s | batch, ending 0.9 ms *after* `generated` |

  So `generated` is stamped at the start of a regeneration run and that run's own
  `created` values straddle it — which is the whole of the coincidence that the
  draft generalised to 1558 entries. Use a `created` as the date that version
  entered the channel; use its **span** to tell a publish from an import.

Our icon is the Krateo Akmon mark, pinned to a commit:

```
https://raw.githubusercontent.com/krateo-blueprints/openstack-ironic-operator-kog/<sha>/branding/krateo-akmon-mark.svg
```

Commit-pinned rather than `main`-pinned so the card cannot change under us.
Verified 2026-11-05: HTTP 200, `content-type: image/svg+xml`.

---

## The publish path

**APPLIED AND RELEASED 2026-11-07 — this section is kept as the record of what was planned, and every "pending" below has happened.** See "The first release through the standard" at the end of this document for what actually shipped. The original text read: when
`krateo-blueprints/charts#6` and `#7` merge and the publisher is released, this
repo makes exactly two changes, together:

- `uses:` moves from `...publish-chart.yaml@main` to the publisher's **full
  commit SHA** with its version in a trailing comment, kept current by
  Dependabot. Not a major tag: a movable `@1` would let whoever moves it run
  code with `CHARTS_PUBLISH_TOKEN` in every caller at once. **There is no
  `.github/dependabot.yml` in this repo yet** — the pin needs one added for the
  `github-actions` ecosystem, or the SHA silently goes stale.
- `PUBLISH_TOKEN` drops the `|| secrets.RELEASE_FEED_TOKEN` fallback and passes
  `secrets.CHARTS_PUBLISH_TOKEN` alone.
  (Planned 2026-11-07. The org has since renamed the secret and this workflow passes
  `secrets.PACKAGES_TOKEN` alone; see "CORRECTED 2026-12-02" in the next section.)

Neither could land before then: the publisher had **no tags at all** (the tags
API 404d for the whole namespace). It has them now — 1.0.0 `a2d63ba`, 1.0.1
`36ea357`, and this repo is pinned to 1.0.1, and dropping the fallback today removes the only
token that exists, converting a legible 401 into an unresolvable-ref error.

`verify-channel-entry` **WAS DROPPED on 2026-11-28**, together with
`hack/verify-channel-entry.py` and the `check-channel-entry-selftest` target. The
condition was met by measurement, and the measurement is below. What follows is the
history of why it was kept for weeks, which is the part worth keeping.

*Why it was kept.* `krateo-blueprints/charts#7` merged 2026-11-07 and PUBLISHING.md rule 8
requires the publisher to verify, anonymously, what it published: "Callers don't need their
own check." On 2026-11-24 this file briefly said the condition was therefore met, because at
`publish-chart.yaml@70095ab` the code was there (the tarball refusal at `:296`, the
`env -u GH_TOKEN helm pull ... --repo` at `:386`). **Reading that a check exists is not
evidence that it can fail.** Asked for a positive control, the publisher's own session found
that its index arm seeded `missing=()` before the retry loop and re-seeded it only after a
successful fetch, so twenty unreadable attempts left it empty and the arm passed having read
nothing (`krateo-blueprints/charts#53`). That was the index-listing ARM, not the whole job:
the same script then ran `env -u GH_TOKEN helm pull` under `set -e`, so a wholly unreachable
repository still failed there. The exposure was the narrower one, a `curl` of
`index.yaml?nocache=...` failing where helm's own index fetch succeeds. This repo's check
failed closed on the same input, though not for the reason first written here: emptying its
retry seeding changed nothing, and what failed closed was that its verdict was read off
`found`, positive evidence, a pair entering it only when an index was actually read and
actually advertised it. The publisher derived its verdict from `missing`, seeded empty. Same
shape, opposite default. Both arms were controls in the script's `--self-test` (12 cases),
which it had never had until 2026-11-24. The condition was therefore: #53 merged *and*
carried by the publish-chart pin of whichever release-oci this repo calls.

*Measured 2026-11-25, still unmet:* #53 was merged (`b7571b9`, 2026-11-24) and NO tagged
release-oci carried it. release-oci **2.1.0** (`aa90d48`) pinned publish-chart at charts
**1.9.3** and **2.2.0** (`705b79c`) pinned **1.11.0**, both still seeding `missing=()`,
byte-identical at 18175 bytes.

*Measured 2026-11-28, met:* the fix first appears in charts **1.12.0** as
`missing=("${want[@]}")`, and charts **1.13.2** still has it; **1.9.3** and **1.11.0** read
`missing=()`. release-oci **2.3.0** (tag to commit `5787de78bab935e422e75f6eabc47fa7cc073045`)
pins `publish-chart.yaml` and `release-preflight.yaml` at `5825f896...`, charts 1.13.2. This
repo calls 2.3.0 as of that date, so the publisher it runs is the fixed one, and rule 8
finally applies to it. The reading discriminates (it separated 1.11.0 from 1.12.0), so it is
not a failed grep. The lesson that held throughout: re-measure the PIN of the release-oci a
repo calls, never the PR number, because a merged fix nothing calls changes nothing. The pin has since moved to 3.5.1
(#180, 2026-12-05), then to 3.8.1 (#228), then to 3.10.2 (#272, merged 2026-12-14). 3.8.1
pinned publish-chart at the same main commit `cf6280d1` as 3.5.1, so the property carried
over without a new reading; **3.10.2 moved it to `0b56eaea` (main 2026-12-07)**, so it was
re-probed on 2026-12-16 instead of being carried over again. It keeps the fix and the `--connect-timeout 10 --max-time 30` on the
wait loop's curls -- but every release-oci from 3.5.1 on pins publish-chart at a **main
commit** rather than a charts tag, so that property can no longer be cleared by reading
a charts version. Verified by probing the file at four refs, counting timeout
flags: charts 1.13.2 gives 0, charts 1.14.1 gives 4, `cf6280d1` gives 4, `0b56eaea` gives 4.
The 1.14.1 figure was recorded as 2 when this was first written because the unit was bounded
curls rather than flags: there are 2 curls and each carries both flags. Same bytes, same
reading, two units -- stated because a reader who greps and gets 4 against a recorded 2 has
every reason to think something regressed.

What was NOT shown: this repo's own job record was 10 green runs of 18, 2 skipped, 6 before
it existed, and it never failed. Nobody ever ran a positive control against the live job. The
deletion rests on the publisher's fix, not on that record.

Rule 11's visibility grant is **not** this chart's job: the standard puts it on
the registrar (installer `readerGroups`, or a manifest beside the
CompositionDefinition), because the chart renders per instance.


```
git tag 1.2.3 && git push --tags
      └─ release-chart.yaml / release           → krateo-platformops/.github release-oci 3.10.2, which runs
                                                   mode (decides dry-run vs publish and the commit, once,
                                                     for every job below -- new in 3.x),
                                                   index-preflight (token present, no whitespace),
                                                   verify-images, release-preflight (hack/release-preflight),
                                                   package-and-push → oci://ghcr.io/krateo-blueprints/charts/<name>
                                                   (source of truth), then collect + publish-index, which
                                                   republishes the same bytes into the `blueprints` channel
      │
```

Before 2026-11-28 this was four jobs in this repository (`publish`,
`blueprints-token-preflight`, `publish-blueprints-channel` and a rule-12 preflight);
release-oci replaced them. It discovers the charts to publish instead of being given a
list, and the index gate runs on **every** discovered package, which is why `charts/`
holds exactly the two blueprints.

### The publish token — present is not the same as valid

The reusable publisher pushes into `krateo-blueprints/charts`, so it needs a
token with write access there. **As of 2026-11-07 this repository does need
setup for that: the org secret no longer authenticates** (the measurement is
below). The history is recorded because both of the obvious conclusions have
been wrong once each — first that a PAT was required, then that none was.

`krateo-blueprints` is an **Organisation**, and it carries an organisation
secret `RELEASE_FEED_TOKEN` at `visibility=all` — so it is already reachable
from here. On 2026-11-07 the three sibling blueprint repos resolved the token exactly
this way. **That is no longer true: see "CORRECTED 2026-12-02" below. The block is the
historical configuration, not the current one.**

```yaml
# HISTORICAL (2026-11-07), NOT current: all three now read PACKAGES_TOKEN.
# krateo-aws-blueprint, krateo-azure-blueprint, krateo-gcp-blueprint
# .github/workflows/release-tag.yaml
PUBLISH_TOKEN: ${{ secrets.CHARTS_PUBLISH_TOKEN || secrets.RELEASE_FEED_TOKEN }}
```

This workflow resolved it identically at that date (it no longer does; it now passes
`secrets.PACKAGES_TOKEN` alone, see the correction below). The evidence as measured on
2026-11-07, rather than inferred:

| Check | Result |
|---|---|
| Org secrets reachable from this repo | `CLAUDE_CODE_OAUTH_TOKEN`, `RELEASE_FEED_TOKEN` |
| Same set reachable from `krateo-aws-blueprint` | identical |
| Repo-level secret on any of the three siblings | **none** — all three listings empty |
| `krateo-aws-blueprint` run `37742845675` | `publish-blueprints / publish` → **success** |

That last row is the one that matters, and it is deliberately the job's
conclusion rather than the run's. A skipped job also leaves a green run, so
"the release passed" would not have shown that the channel publish actually
happened.

On 2026-11-07 a repository secret `CHARTS_PUBLISH_TOKEN` took precedence if one was
set (none was, anywhere) — a CLASSIC PAT with the `repo` scope (classic tokens have no
granular `contents:write`). No repo here defines one now, and this workflow no longer
reads that name; see the correction below.

**The two tokens are not interchangeable in general — only here.** In order: until
2026-11-07 the channel publish in this repo resolved `CHARTS_PUBLISH_TOKEN ||
RELEASE_FEED_TOKEN`, so either one unblocked it and the 401 below is a real verdict on
the org token. On 2026-11-07 rule 7 removed that fallback everywhere, including the
preflight. Since PR #165 (merged 2026-12-01, `699e842`) the workflow passes `secrets.PACKAGES_TOKEN`
alone. The rest of this paragraph describes `krateo-openstack-blueprint`, which is
still accurate (see below). `krateo-blueprints/krateo-openstack-blueprint`
has no such fallback: its release pushes only to GHCR and never attempts an
index publish, its `RELEASE_FEED_TOKEN` is used solely by the release-notes
cross-org feed step (skipped there, `feed_repo` empty), and the publisher its
PR #186 introduces reads `CHARTS_PUBLISH_TOKEN` alone. Reported by that session
2026-11-07. So for that repo rotating the org token would not unblock the index
and creating the repo secret would not fix release-notes, while for this one the
fallback makes either sufficient for the channel. Do not carry a conclusion
about one repo's token across to the other.

**And as of 2026-11-07 one is needed, because `RELEASE_FEED_TOKEN` no longer
authenticates.** Tag `0.3.0` ran and split exactly along that line:

| job | result |
|---|---|
| `publish` (OCI → GHCR) | **success** — both charts live at 0.14.0 / 0.6.3 |
| `blueprints-token-preflight` | success — and this was the defect |
| `publish-blueprints-channel` | **failure** — `HTTP 401: Bad credentials` |

The evidence that said the token was fine was: the org secret exists at
`visibility=all`, and `krateo-aws-blueprint` run `37742845675` published with it
successfully. That run was **2026-10-08**. "Exists, and worked a month ago" is
not "authenticates now", and nothing in the earlier reasoning tested the
difference.

The preflight is what should have caught it and could not: it tested `-n` on the
secret. A check that cannot distinguish a live credential from an expired one is
not a preflight, it is a reassurance. It now calls `gh api repos/<repo>` against
both this repository and `krateo-blueprints/charts`, which fails on a dead
credential. It still does **not** prove write scope — deliberately, because a
preflight should not make writes — so a token that authenticates but lacks
`repo` can still fail inside the publisher.

**This likely affected every sibling blueprint repo**, since they all resolved the
same org secret with the same `||` fallback (as of 2026-11-07; they have since moved to
`PACKAGES_TOKEN`, see the correction below).

**An earlier version of this document said the opposite** — that a PAT had to be
created here because "this is a user account, so there are no org-level
secrets." `krateo-blueprints` is an Organisation; the claim was simply false,
and it would have cost someone a pointless credential.

**CORRECTED 2026-12-02: the org renamed the secret, and several present-tense
sentences above are history.** Everything above stays as the record of what was
measured on 2026-11-07, including the `37742845675` row and the rule that you read a
JOB's conclusion, not a RUN's. What moved since:

- **The siblings no longer use `CHARTS_PUBLISH_TOKEN`.** All three now read
  `PUBLISH_TOKEN: ${{ secrets.PACKAGES_TOKEN || secrets.RELEASE_FEED_TOKEN }}`:
  `krateo-blueprints/krateo-aws-blueprint` `release-tag.yaml:117` (ref `f1bc0808`),
  `krateo-blueprints/krateo-azure-blueprint` `:153` and `:166` (ref `2b4b45fe`),
  `krateo-blueprints/krateo-gcp-blueprint` `:149` and `:162` (ref `e7a32145`). The fenced
  block above is therefore not current configuration.

  **All five re-verified 2026-12-05 at the refs named, by fetching each file to disk and
  grepping the file.** Refs and the org were added because they were missing: these name
  OTHER repositories, where nothing we do updates the line and no later reader could check
  the claim. A cross-repo line citation without a ref is unverifiable the moment it is
  written. Note the org is `krateo-blueprints`, not `krateo-platformops` -- guessing the
  latter returns a plain `Not Found`, which is indistinguishable from the file being absent
  unless a positive control is fetched alongside.
- **This repo has no fallback and does not name the old secret.**
  `.github/workflows/release-chart.yaml` passes
  `charts_publish_token: ${{ secrets.PACKAGES_TOKEN }}` in the `publish-chart` call's
  `with:` block (PR #165, `699e842`). **This cited `:110` until PR #183 inserted ~35 lines
  of pin rationale above it, moving the line to 145 without touching it** -- the second
  citation my own same-day edit broke, after §9.25's `cert_key` passage. Cite the key, not
  the line. It has 0
  repo-level Actions secrets; the org secrets available to it are exactly
  `CHARTS_PUBLISH_TOKEN`, `CLAUDE_CODE_OAUTH_TOKEN`, `PACKAGES_TOKEN` and
  `RELEASE_FEED_TOKEN` (4, from `repos/.../actions/organization-secrets`). An exact
  grep of `.github/` here for `secrets.CHARTS_PUBLISH_TOKEN` returns 0, with
  `secrets.PACKAGES_TOKEN` present as the control. So "takes precedence if one is
  set", "resolves it identically" and "resolves `CHARTS_PUBLISH_TOKEN ||
  RELEASE_FEED_TOKEN`" above are no longer true of this repo.
- **Still true, and now measured here rather than relayed:**
  `krateo-openstack-blueprint` has no fallback. Its `release-tag.yaml` is the only
  exact reader of the old secret left in either org: `:67`
  `CHARTS_PUBLISH_TOKEN: ${{ secrets.CHARTS_PUBLISH_TOKEN }}`, inside a step named
  "The Marketplace index token must be present" whose `run:` block errors when the
  value is empty, and `:165` `PUBLISH_TOKEN: ${{ secrets.CHARTS_PUBLISH_TOKEN }}`.
  Neither has a `||`.
- **The silent-substitution hazard is bounded.** Across `krateo-blueprints` there are
  26 `||` fallback expressions in release workflows and every one names
  `PACKAGES_TOKEN`; none names `CHARTS_PUBLISH_TOKEN`. The hazard this section warns
  about, a deleted secret resolving to the empty string and falling through to a
  different identity, no longer exists for the old name anywhere measured. The one
  remaining reader fails loudly: its preflight at `:67` refuses the release when the
  value is empty, which is the behaviour this repo's notes argue for.
- **Retirement date: relayed, NOT verified by this repo.** Per a peer relay (acmp,
  relaying nova), deleting the old secret belongs to `openstack-nova-operator-kog` and
  is gated on `krateo-blueprints/krateo-openstack-blueprint#506` merging, which its
  owner holds until that repo's `0.3.75` tag (planned 2026-12-08). Nova deletes it the
  same day it confirms, after re-measuring the readers with an exact match and a
  positive control. Treat the date as stale until someone re-reads it; it is the kind
  of fact this section exists to distrust.
- **A search finds candidates, not readers.** A case-INSENSITIVE code search for
  `CHARTS_PUBLISH_TOKEN` across `krateo-platformops` and `krateo-blueprints` returns 19
  workflow files; only 2 contain the exact string `secrets.CHARTS_PUBLISH_TOKEN`, and
  one of those 2 is a comment. The inflation is the release-oci input key
  `charts_publish_token:`, which differs from the secret name only by case. This
  repo's `.github/workflows/release-chart.yaml` is among the 19 and is not a reader.
  `gh search code` cannot answer "who reads this secret"; fetch each file and count
  the case-sensitive string. The positive control for that count: 14 of the 19 files
  returned exactly one `secrets.PACKAGES_TOKEN` and none came back empty, so a zero is
  a reading and not a failed fetch. The warning was raised by acmp before it was
  measured.
- **A defect found in a file that is not ours.**
  `krateo-platformops/.github/.github/workflows/release-oci.yaml:354`, **at ref
  `5da09934` (3.5.1), which was this repo's pin when this was measured (it is now
  3.10.2, `2be040f3`, and this citation was re-measured at neither 3.8.1 nor 3.10.2)**, is the other exact hit and is a
  comment, not a reader: a migration note telling a repo that adopts the shared release to
  pass `charts_publish_token: secrets.CHARTS_PUBLISH_TOKEN`.

  **The ref is load-bearing here, and this citation is the one that proves it.** Verified
  2026-12-05 at both refs: at 3.5.1 line 354 is that comment and the token appears at 354,
  425, 520, 565, 566, 569; at the previous pin `ce078932` (2.3.2) line 354 is `fi` and the
  token appears at 136, 186, 203, 226, 227, 230. The file more than doubled between the two.
  So the claim is true only against the ref now pinned -- it would have rotted silently had
  it been measured before PR #180 moved the pin.

  **And this file is escape-inflated: 1602 lines on disk, 1612 through a shell `echo`.**
  Anyone re-checking must grep the fetched FILE. Reading it through a variable shifts every
  line after the first escape -- which is how a peer session produced five wrong coordinates
  for a chart template today. This citation survived only because it was taken with `sed -n`
  on a file, which was method rather than luck, but the method had never been extended to
  fetched content.
  It does not block the deletion, but afterwards it points the next migrating repo at
  a retired secret. Found by this repo on 2026-12-02 and reported via acmp to nova,
  who owns that file. Relayed by acmp, NOT verified here: nova has it, with the fix
  asked for either in the same change as the secret deletion or in nova's already-open
  `.github` PR #142, which touches that file.

---

### RETRACTED: "this repo is PRIVATE". It is public, and this section was wrong

Written 2026-11-07 and refuted the same day. It claimed that a valid
`CHARTS_PUBLISH_TOKEN` would not be enough, because the publisher builds each
index entry's download URL from the caller and **this repository is private**,
so the asset would 404 for anonymous `helm`. The mechanism is real and the
premise was false.

**Measured:**

| | |
|---|---|
| `git remote get-url origin` | `krateo-blueprints/openstack-ironic-operator-kog` |
| that repo's visibility | **PUBLIC** |
| the failing release run `42353202553` | lives in that repo, tag `0.3.0` |
| `github.repository` in those jobs | `krateo-blueprints/openstack-ironic-operator-kog` |

So the caller is public, its release assets are anonymously fetchable, and the
only blocker was the token after all.

**How the wrong premise got in.** `gh repo view --json isPrivate` was run with no
`-R`, from this working tree. `gh` resolves the current repository by preferring
a remote named **`upstream`** over `origin`, and this tree has both:

```
origin    https://github.com/krateo-blueprints/openstack-ironic-operator-kog.git   (PUBLIC)
upstream  https://github.com/<personal-predecessor>/openstack-ironic-operator.git
```

> The predecessor org is written as `<personal-predecessor>` throughout rather than
> spelled out. The org-wide `lint-docs` reusable workflow bans that literal as a dead
> org and fails the job wherever it appears — including, as here, where a document is
> *citing* it as the hazard. Spelling it out turns this page red and, through the
> shared workflow, every open PR in the repository. Please do not "fix" it back.

`upstream` is the personal-namespace predecessor, since transferred, so GitHub
redirects it to `krateo-blueprints/openstack-ironic-operator`, which is a
different repository and **is** private. `gh` answered about that one. The
command was correct, the question it answered was not the one being asked —
`github.repository`, the value the workflow actually uses, is `origin`.

**The refutation was already on screen.** In the same investigation, an
anonymous fetch of this chart's icon —
`raw.githubusercontent.com/krateo-blueprints/openstack-ironic-operator-kog/…` —
returned **`http=200  content-type=image/svg+xml`**. A private repository's raw
URL cannot. The evidence that settled it was in an earlier tool result, under a
different heading, and went unconnected for three commits.

**Cost.** Two commits argued from it (`f2ff1b3`, and the gate in `9153b92`), the
claim was relayed twice to the openstack blueprint session, and
`krateo-blueprints/charts#6` carries it in its title — "so a private caller's
charts still download". That PR stands on its own merits (tarball volume, the
anonymous `helm pull` verification, and decoupling the index from per-chart
releases), but its motivating example was mine and was wrong. When offering the
user a choice, "make this repository public" was listed as an option; it was
already public.

For the general rule this was supposed to illustrate — verify a published
artifact with the **consumer's** credentials, not the publisher's — see
the `verify-channel-entry` job, which existed until 2026-11-28 (see "The publish path"
above); the publisher's own anonymous `helm pull` now does it.

---

## The chart version is the API version

A chart's `version` becomes the served apiVersion, dots to dashes:
`X.Y.Z` → `composition.krateo.io/vX-Y-Z`. Three consequences:

> **Do not "fix" the literal versions in this repo.** The org publishing standard
> (`PUBLISHING.md` in `krateo-blueprints/charts`, introduced by that repo's PR #7)
> does **not** exempt this repository. It defines *three* shapes for chart
> versioning, and this repo is the second of them. Rule 4, verbatim:
>
> > **Charts that version independently:** this applies where a chart's version is
> > a served API version that other charts depend on. For example,
> > `kubernetes-cluster` names `composition.krateo.io/v0-6-3`, which must equal
> > `baremetal-host` 0.6.3. Stamping every chart from one tag would re-point and
> > stop serving versions for charts that didn't change. These repositories commit
> > literal versions, and their release refuses any chart whose
> > CompositionDefinition, or any dependent apiVersion reference, disagrees with it
> > (openstack-ironic-operator-kog's `check-examples`).
>
> Read at `a2d63ba5` (2026-11-07, the standard's first commit) and re-read
> unchanged 2026-11-22 — re-verify with
> `gh api 'repos/krateo-blueprints/charts/contents/PUBLISHING.md?ref=a2d63ba5'`.
>
> **An earlier revision of this block quoted that passage as `v0-6-5` / `0.6.4`,
> inside quotation marks.** Upstream never wrote those numbers — not on the date
> this block claimed to verify, nor since. They are this repo's own then-current
> versions, substituted into someone else's sentence, which silently turns a quote
> into a paraphrase that misrepresents the source. Quote a standard verbatim or
> drop the quotation marks.
>
> **The exemption-vs-branch distinction is load-bearing, not pedantry.** An
> exemption is something a successor standard can drop; a branch of the rule is
> something it must carry. So when a new org standard lands, the thing to check is
> that it still has a shape for independently-versioned charts — not that it still
> names this repo.
>
> Replacing these literals with a tag-derived version would re-point the parent at a
> new child apiVersion on every release and stop serving the previous one — the
> wedge `_helpers.tpl` records from when it drifted to `v0-5-5`. The guard that makes
> the literals safe is `make check-examples`; keep it.

**In chart files, state the rule and not an instance.** A header comment reading
"0.6.3 is served as v0-6-3" ages the moment the chart is bumped, and it cannot be
corrected cheaply afterwards: a published chart's bytes are frozen, so
`scripts/check-chart-version-moved.py` refuses content that moves under an unmoved
version and the org's `chart-version-guard` refuses the push. The legal fix is a
version bump — which is itself an apiVersion rename — so this file's own 0.16.1
entry records paying exactly that price for a comment-only change. **Therefore: do
not bump to fix a comment; de-instance these at the next bump that happens for a
real reason.**

**De-instanced 2026-11-28.** The four comment sites below now state the rule
(`X.Y.Z` is served as `composition.krateo.io/vX-Y-Z`, dots to dashes) and name no
version, so they cannot age again. Before the change they read:

| file | said | chart was |
|---|---|---|
| `charts/baremetal-host/Chart.yaml:6` | `0.6.3` → `v0-6-3` | 0.8.0 |
| `charts/baremetal-host/compositiondefinition.yaml:14` | `0.6.3 -> v0-6-3` | 0.8.0 |
| `charts/kubernetes-cluster/Chart.yaml:6` | `0.15.3` → `v0-15-3` | 0.17.0 |
| `charts/kubernetes-cluster/compositiondefinition.yaml:14` | `0.15.3 -> v0-15-3` | 0.17.0 |

(An earlier version of this table called the third row self-contradictory, reading
`v0-15-1`. That was fixed during the 0.17.0 work; all four were merely stale.)

**Why this was legal, and why it is not a general licence.** Both charts were at
versions that had never been published (`baremetal-host` 0.8.0 and
`kubernetes-cluster` 0.17.0 absent from the registry; 0.7.0 and 0.16.1 present),
and `check-chart-version-moved.py` compares the package against the newest TAG, not
against a branch. So the edit moved no bytes under a published version. Once a tag
publishes these versions, a comment-only edit is again content moving under an
unmoved version and is refused. The rule still holds: do not bump to fix a comment.
The edit changes no render output (checked with `helm template` before and after).

1. **Two files hold the number.** `Chart.yaml`'s `version` and the in-chart
   `compositiondefinition.yaml`'s `spec.chart.version`. `make check-blueprints`
   fails if they drift.
2. **Registering a version unserves the previous one.** Anything that renders at
   a pinned apiVersion breaks at that moment.
3. **Which makes the two blueprints a lockstep pair.** `kubernetes-cluster`
   renders `BaremetalHost` resources at its `lifecycleApiVersion`, whose
   reachable default names the `baremetal-host` version it was released against.
   Bumping `baremetal-host` without moving that default leaves every cluster
   render failing against an apiVersion nothing serves — so `make check-examples`
   asserts the two agree, and the build fails rather than a fresh cluster
   discovering it.

**Register `baremetal-host` first**, then `kubernetes-cluster`.

---

## After publishing, verify

### Two checks that once ran here, because every other one authenticates

Added 2026-11-07, after finding that a successful publish from this repository
would produce an uninstallable card (see the section above). **Both are gone and this
section is history, not the pipeline.**

**`channel-asset-host-gate`** — **DELETED 2026-11-07.** It was built on the retracted
"this repo is private" premise; with a public caller it could only ever take its pass
branch, which is the worst kind of check to keep. It refused the channel publish when
**both** hold: this repository is not public, *and* the publisher at the ref we pin still
derives the asset URL from the caller (`RELEASES_BASE: .../${{ inputs.source_repo
}}/releases/download`). It read `krateo-blueprints/charts`'s workflow directly rather than
tracking a flag here. It failed closed if it could not read the publisher.

**`verify-channel-entry`** — **DELETED 2026-11-28**, with `hack/verify-channel-entry.py`
and `check-channel-entry-selftest`; the reason and the measurement are under "The publish
path" above. It was a detector that ran after the publish: it read the URL the index
*actually advertised* and fetched it **with no credentials**, the only check in the
pipeline that used the consumer's credentials rather than the publisher's, and its
purpose was to make an unfetchable entry loud on the first release instead of silent until
someone tried to install. That job is now the publisher's (release-oci 2.3.0 at charts
1.13.2 when it was deleted; this repo is now on 3.10.2 (3.8.1 until #272), whose publish-chart pin is the main
commit `0b56eaea`, which still carries #53 and still bounds the wait loop's curls --
verified by probe, since there is no charts version number to read; PUBLISHING.md rule 8). The script is in git history before the deletion commit.

Both were exercised before shipping, each branch with a control:

| case | result |
|---|---|
| gate regex vs the current publisher | matches → gate fires |
| gate regex vs a publisher without `RELEASES_BASE` | no match → gate retires by itself |
| `baremetal-lifecycle=0.3.1` (really published) | `http=200`, exit 0 |
| version absent / chart absent | named, exit 1 |
| in the index but the `.tgz` 404s (fixture) | caught, exit 1 — **and the good URL in the same run still passed** |

To check the live channel by hand now, fetch the advertised URL without credentials
(`curl -fsSL -o /dev/null <url>` against the `urls:` entry in the served `index.yaml`).


**Check the right population.** Three different index documents all answer
HTTP 200, with different contents, and a fourth thing decides whether a card
renders:

| Document | Size | Charts | What it is |
|---|---|---|---|
| `krateo-blueprints.github.io/charts/blueprints/index.yaml` | 1,618,360 B | 810 charts / 1558 versions | the **publish** index — what the channel gate writes |
| `charts.krateo.io/index.yaml` | 687,583 B | — | a third document, not the one above |
| `marketplace.krateo.io/index.yaml` | 213,553 B | 219 entries | another, smaller still |
| `blueprints-catalog-index` ConfigMap, key `blueprints-index.json` | 284,927 B | **293** charts, one version each | the **display** population — what the portal actually reads |

Measured 2026-11-06. The curation from 810 to 293 is `build-index.py` minus
`PLATFORM_LEAVES`, and it is much heavier than "a handful": **517 charts in the
publish index are not in what the portal reads.**

So the two questions need two checks, and conflating them is how a publish gets
declared a success that shows nothing.

**Did the publish land?** Read the publish index — this is the population the
channel gate writes and therefore the one that can fail your release:

```sh
curl -sL https://krateo-blueprints.github.io/charts/blueprints/index.yaml \
  | python3 -c '
import sys, yaml
idx = yaml.safe_load(sys.stdin)["entries"]
for n in ("kubernetes-cluster", "baremetal-host"):
    e = idx.get(n)
    if not e:
        print(n, "-> ABSENT: the publish did not land")
        continue
    newest = e[0]
    src = (newest.get("annotations") or {}).get("krateo.io/source-repo", "")
    print(n, newest["version"], "source-repo=" + repr(src),
          "-> published" + ("" if src else "; NO source-repo, so no live-index immediacy"))
'
```

**Will a card appear?** That is a question about the display population, and the
publish index cannot answer it. Read the ConfigMap the portal resolves:

```sh
kubectl --context <ctx> -n krateo-system get configmap blueprints-catalog-index \
  -o jsonpath='{.data.blueprints-index\.json}' \
  | python3 -c 'import sys,json; e=json.load(sys.stdin)["entries"]; print(sorted(e)[:0] or len(e), "charts"); [print(n, "present" if n in e else "ABSENT") for n in ("kubernetes-cluster","baremetal-host")]'
```

The resolver reads it as
`filter: '{catalog: (.catalog.data["blueprints-index.json"] | fromjson)} | <postFilter>'`
— one version per chart.

**Three distinct failures hide here**, which is why there are two checks and why
neither reads only the name:

1. the chart is absent from the publish index — the publish failed;
2. it is present but carries no `krateo.io/source-repo` — it still lands, it just
   waits for the curated rebuild instead of appearing immediately;
3. it is in the publish index and **not** in the curated ConfigMap — published,
   annotated, and still showing nothing.

The third is the quiet one, and an earlier version of this document could not
see it: it checked the publish index and printed "a card appears" on the
strength of the annotation alone. Presence plus annotation is not a card.

---

## Wrong card metadata does NOT need a version bump

The section above says the chart version *is* the served composition
apiVersion, and the natural inference from that is that everything about a
published chart is frozen at its version. **Annotations are not.**

Measured 2026-11-06 with the publisher's own command, `helm repo index --merge`:

1. index a chart carrying `maturity: beta` and the old display name — the index
   entry shows `beta`;
2. republish the **same version** with corrected annotations and merge — the
   index entry becomes `alpha` with the new display name, and there is still
   exactly **one** entry for that version.

So if a card ships with wrong copy, the fix is a republish of the same version,
not a bump. The release workflow carries `workflow_dispatch: {}`, so that
republish needs no new tag — the tag pattern would refuse a second
`0.14.0` anyway.

What this does **not** cover: the CRD version, which really is fixed by the
chart version, and anything a consumer has already pinned. It is specifically
`Chart.yaml` metadata — category, display name, maturity, icon, source-repo —
that stays correctable.

Worth stating because the conservative reading costs a version. An earlier
commit message in this branch asserted that shipping `alpha` "costs a chart
bump later" to raise; that was an assumption, and measuring it showed it is
false.

---

## Upgrading the lab is a separate decision

Publishing a chart version touches no cluster. The live `CompositionDefinition`
resources keep pointing at whatever they already point at, and the fleet keeps
running it.

Moving the lab to these versions means registering both new
`CompositionDefinition`s, in order, which unserves `v0-13-26` and `v0-6-2` and
re-renders six live hosts. Three things follow from `0.14.0`'s contract change
and should be done in the same step:

- Manifests that set `ironicApiUrl` or `ironicApiVersion` must drop them (both
  removed in 0.14.0) — they
  are now rejected with `unknown field`, not ignored. Done in this repo's
  `manifests/`.
- Any `KubernetesCluster` setting `lifecycleApiVersion` explicitly must move to
  `composition.krateo.io/v0-6-5`.
- The six hosts provisioned before `baremetal-host` 0.6.4 keep their
  materialised `spec.debug: {connectorVerbose: false}`. Removing the schema
  default stops it being added to *new* hosts; it does not remove it from
  existing ones, and nothing can — see `make check-blueprints` for the mechanism.

### What the migration does to the two removed fields — measured

`0.14.0` drops `ironicApiUrl` and `ironicApiVersion`. **The migration deletes
them from storage.** It is not a read-time effect and the values do not survive
in etcd.

Measured by the core-provider session on **2.13.71**, GKE, k8s 1.36.4, three
instances, with the witness that makes the result trustworthy: it waited until
`krateo.io/composition-version` had moved to the new version on all three
(24s after the bump) and only then read the after-state.

The read that settles it is through the **old** endpoint, which still declares
the field — so absence there cannot be explained by pruning on the way out:

| | `spec` read through `v0-1-0` |
|---|---|
| before the bump | `{keptField, opt, removedField: "..."}` |
| after migration | `{keptField, opt}` |

**It is not silent.** Two detectors fire, and both are worth watching for during
convergence:

- `krateo.io/pruned-fields` on each object, carrying the lost subtree —
  `{"spec":{"removedField":"SHOULD-IT-SURVIVE-MIGRATION"}}`
- a `CompositionFieldsPruned` **Warning** event per object

**On this fleet that is ONE annotation and ONE warning, not seven.** An earlier
version of this section predicted seven — one per composition — which was wrong,
and the convergence on 2026-11-07 measured it:

| object | label moved | pruned |
|---|---|---|
| `lab-ha` (KubernetesCluster) | `v0-13-26` → `v0-14-0` | `ironicApiUrl`, `ironicApiVersion` (removed in 0.14.0) |
| six `lab-ha-*` BaremetalHosts | `v0-6-2` → `v0-6-3` | **nothing** |

Only `kubernetes-cluster` 0.14.0 removes fields. `baremetal-host` 0.6.4 removed a
schema **default**, not a field, so the six hosts migrate with nothing to prune.
Predicting seven would have had someone hunting six warnings that were never due.

Mechanism, which rules out the obvious wrong explanation: the storage version
`vacuum` is `{type: object, x-kubernetes-preserve-unknown-fields: true}` with
conversion `None`, so **storage cannot prune**. The loss is the migration's own
write through the narrower endpoint. `uid` is stable and `generation` moves
1 → 2, so it is a spec write, not a recreate.

Also measured, and it corrects "unserves `v0-13-26`" above: the old version
stays **served** while any helm release still names it, and was pruned 20s after
that last reference went. `prunableServedVersions` needs *no reference*, not
merely zero instances — all three instances had moved 40s earlier and the
version stayed.

**2.13.59 now agrees, measured on this lab.** The above was measured on 2.13.71;
an earlier probe on 2.13.59 produced no valid result, because the new controller
was unschedulable and the migration never ran — so the field appeared to survive
when nothing had happened. The real convergence on 2026-11-07 settled it, with
the same witness:

    label                 v0-13-26 -> v0-14-0        (the migration genuinely ran)
    (ironicApiUrl was removed in 0.14.0; the lines below are its pruned value)
    krateo.io/pruned-fields  {"spec":{"ironicApiUrl":"http://ironic.openstack
                              .svc.cluster.local:6385","ironicApiVersion":"1.81"}}
    pruned-fields-truncated  absent (under the 16 KiB cap)
    spec.ironicApiUrl        gone
    (ironicApiUrl: removed in 0.14.0)
    CompositionFieldsPruned  1 Warning, on lab-ha

So the two versions behave identically on this path, and the values were
recoverable from the annotation. **Always read the label before the after-state**
— it is the only thing that distinguishes "the migration ran" from "something
else wrote the object".

### The recovery annotation has a cap, and it is not where you would guess

`krateo.io/pruned-fields` holds at most **16 KiB** (`maxPrunedAnnotationBytes`),
and the limit applies to **the JSON of the removed subtree — not to the size of
the composition.** So `lab-ha` being the largest composition here is irrelevant:
`ironicApiUrl` and `ironicApiVersion` are short strings, far under the cap, and
`0.14.0` is unaffected. The cap would only bite on a future version that removed
a large object or array.

Above the cap, recovery degrades rather than failing loudly in the ordinary
sense: the annotation holds **paths only**, plus
`krateo.io/pruned-fields-truncated: "true"`, and nothing at all if even the paths
do not fit. A Warn log and a Warning event both fire, so it is not silent.

**And the event is not a backup copy.** `CompositionFieldsPruned` carries only
paths, in every case. There is a known defect here, reported by the
core-provider session: above the cap the event directs the operator to the
controller log, and a code comment and that project's own
`docs/internals/behavior.md` both state the log "always carries the full
subtree" — it does not. The Warn log emits paths and a byte count; the payload
reaches no log at all. So above 16 KiB the values are genuinely gone, while the
tooling claims otherwise.

*Provenance:* the cap, the degradation behaviour and the defect are **read from
code at 2.13.71**, not measured. The migration behaviour in the table above
**was** measured. The distinction is kept because the two carry different
weight.

---

## The first release through the standard, measured

`0.3.2`, run `42414436517`, 2026-11-07. The first complete end-to-end release
through the org publishing standard by any repo, and the first time this
channel moved since 2026-10-09.

| | baseline, before tagging | after |
|---|---|---|
| `kubernetes-cluster` 0.14.0 | ABSENT from the served index | present, `http=200` |
| `baremetal-host` 0.6.4 | ABSENT | present, `http=200` |
| index `generated` | 2026-10-09T07:23:32.658419512Z | **2026-11-07T21:09:25.307397773Z** |
| total charts | 810 | 813 |

The baseline was recorded **before** tagging, which is the only thing that makes
the second column mean anything: `hack/verify-channel-entry.py` (since deleted) reported the
absence and exited 1, so it was not passing vacuously.

Three things the table shows that no green check does:

- The `urls:` are
  `github.com/krateo-blueprints/charts/releases/download/<chart>-<ver>/…` —
  the **publisher's own public store**, not this repo. So `charts#6`'s
  private-caller property is demonstrated on a real publish.
- `baremetal-lifecycle` 0.3.1 still carries its old `github.io` URL, untouched.
  That is `helm repo index --merge` behaving as rule 1 promises: forward-only,
  nothing in the back catalogue rewritten.
- The third of the 813 is not ours — `selfservice-krateo` 0.2.58 landed at
  21:08:04, a minute earlier. The re-saved token worked for two different
  callers in the same minute, which is a stronger first proof than either
  release alone.

**It took three tags, and the two failures are the valuable part.**

| tag | outcome | what it found |
|---|---|---|
| `0.3.0` | `publish` ✓, channel ✗ 401 | the preflight tested token PRESENCE, not validity |
| `0.3.1` | preflight ✓, `publish` ✓, channel ✗ | a token can be present, authenticate as a header, and still be **unusable inside a URL** (`URL rejected: Malformed input to a URL function`) — the secret carried whitespace |
| `0.3.2` | all four jobs ✓ | — |

`0.3.1` is the one worth remembering: **presence is not validity, and validity
in one transport is not validity in another.** `gh api` sends the token as an
`Authorization` header, where trailing whitespace is tolerated; the publisher
embedded it in a clone URL, where curl rejects the same bytes. The fixes were
both sides — publisher 1.0.1 puts no token in any URL, and this repo's preflight
now rejects whitespace and runs `git ls-remote` with the token as
git-over-HTTPS credentials before the GHCR push.

**And an honest limit.** Moving the token check before the push prevents a
half-publish *the preflight can detect*. `0.3.1` half-published anyway — GHCR
had the charts, the index did not — because the failure was inside the
publisher, after the push. Strictly both-or-neither would mean publishing the
channel before GHCR, which inverts the source of truth. Rule 7's ordering is a
mitigation, not a guarantee, and the standard now says so.
