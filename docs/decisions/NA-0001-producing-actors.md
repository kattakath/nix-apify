# NA-0001: nix-apify produces Actors too; the Store is for generic ones, behind a gate

- **Status:** accepted
- **Date:** 2026-12-11
- **Deciders:** the operator
- **Format:** [MADR](https://adr.github.io/madr/). This repository's own series is `NA-NNNN`.

## Context and problem

nix-apify began as a **consumer** of Store Actors: it runs them under hard dollar caps and normalizes
what they return. The operator now wants it to be a **producer** as well: one tested path from a record
contract to an Apify Actor that can be run privately, handed to a client, or published.

A prior decision stands in the way. scrape-harness assessed three Store products on 2026-12-03 and killed
all three: the engine as an Actor or template, a generic change-monitor, and a per-site data product. Its
business finding was that **Store buyers pay for data, and templates have no revenue mechanism**. See
SH-0001 (`github.com/ismailkattakath/scrape-harness`, `docs/decisions/SH-0001-dual-use-posture.md`).
Moved 2027-01-01: scrape-harness now lives at `github.com/kattakath/scrape-harness` (the old URL redirects).

What differs now: the goal is a reusable producer path serving four outcomes, not one product.

## Decision

**Producing Actors is in scope for nix-apify**, for four outcomes:

1. pay-per-event (PPE) revenue,
2. a public portfolio,
3. client delivery,
4. use in the operator's own pipelines.

The path serves every Actor the same way. A Store listing is one destination among four, never the
default.

### Rules that come with it

| Rule | How it is enforced |
|---|---|
| Store publishing is allowed only for **generic** Actors, and only behind `actor publish-check`. | The manifest must declare `generic = true` and `target_sites = []`; the check also needs the README sections, `[publish] intent = "store"`, and every charged event priced. |
| Adult-domain Actors are **never publishable**. | repo-kit `lib.adultVocab` (moved from scrape-harness 2026-12-28), scanned over the tracked tree by `actor push-check`. |
| Actors that extract per-site personal data are **never publishable**. | The personal-data field-name denylist on the record contract and the input schema, plus the `generic` / `target_sites` attestation. |
| Cloud test runs of the operator's **own** Actors are compute-capped and ledgered. | They reuse the capped `run` path: memory and timeout are sent on every run, and a run counts at `max(cap, charge)` until settled. Third-party Actors stay PPE-only. |
| A revenue Actor still justifies itself. | Each one passes its own Store go/no-go; this record authorizes the path, not any listing. |

### What this supersedes

SH-0001's "A commercial Store Actor: assessed and killed" is superseded **only for generic Actors built
in this repository**. SH-0001's per-site personal-data kill and its adult-domain ban stand unchanged.
Selling a crawl engine or a per-site data product remains out of scope.

SH-0001 gets one pointer line to this record. That edit is made in the scrape-harness repository, never
from here.

## Alternatives considered

| Option | What | Verdict |
|---|---|---|
| **A. Pinned Apify template + nix-apify gates, one repo per Actor** | `templates.actor` overlays Apify's official Python template at a pinned commit; each Actor is its own repository. | **Chosen.** Maximum reuse of Apify's maintained SDK and Dockerfile, and each Actor can publish, be handed to a client, or stay private on its own. |
| B. One monorepo for all Actors | A single repository with a folder per Actor and one flake. | Lost: a client hand-off or one public listing would expose or drag the whole repository. |
| C. `apify create` plus gates per Actor | No template of ours; the flake and gates are added by hand for each Actor. | Lost: the glue is copied per Actor, so the copies drift. |

## Consequences

**Good**

- One path for every Actor: a new one is `nix flake init -t github:kattakath/nix-apify#actor`, a record
  contract and its extraction code.
- The gates are code, not review habit. A publish that skipped its gate is an anti-goal.
- Own-Actor test runs cannot bypass the per-run and monthly caps.
- Upstream is pinned and drift-checked; a bump is a reviewed PR.

**Bad, and accepted**

- The compute cap **over-counts** monthly spend: a run counts at `max(cap, charge)` always, settled or
  not, so the month can look fuller than it is.
- `actor publish-check` is **offline-only** for now. Its read-only API step (name free, build exists,
  pricing set) arrives with the first Store go/no-go.
- The personal-data field-name denylist is a **starting set**, not a proof. The `generic` attestation is
  the operator's signed claim, and the weakest link: a field called something unlisted passes the denylist.
- The adult-vocabulary pattern lives in scrape-harness, so nix-apify depends on that pinned input for the
  gate.

**What a tracked lock may carry (operator ruling, 2026-12-21)**

- Apify user ids and Actor ids are **public metadata**, not personal data: identifiers, like the
  `owner/name` an Actor is called by, not facts about a person. So a compute lock for your own Actor
  (`owner_user_id`, `actor_id`) may be tracked in a public Actor repo, like a third-party Store Actor's lock.
- A compute-unit price (`compute_unit_usd`, in `harness.toml` and the lock) is **operator config**, not
  personal data: it is the plan price the caps are computed from, and it reads the same for anyone on that
  plan.
- Upstream schema **prose** is not tracked (operator decision, 2026-12-21; `actor-lock.v2`): titles,
  descriptions, examples, prefills, enum titles and text defaults can name real people, so a lock keeps
  only the input schema's validation core (types, enums, bounds, patterns, field names, numeric or
  boolean defaults) plus the hash of the full upstream schema for drift.
- Neither is a credential. Tokens still never enter a repo: `actor push` and `refresh` read them by
  Keychain item name only.
