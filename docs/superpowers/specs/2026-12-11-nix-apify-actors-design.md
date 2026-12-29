# nix-apify Plan 2: producing and publishing Actors (design, 2026-12-11)

> Status: approved by the operator 2026-12-11. Extends § 5.4 of `2026-12-11-nix-apify-design.md`; where they
> differ, this document wins. Nothing here names a private consumer.

## 1. Intent and why

Turn nix-apify from a **consumer** of Store Actors into a **producer** too: one tested path that takes a
record contract and yields an Apify Actor that can be run privately, handed to a client, or published to
the Apify Store.

The operator wants all four outcomes (2026-12-11): **PPE revenue**, a **public portfolio**, **client
delivery**, and **own-pipeline use**. So the path serves every Actor the same way; the Store listing is
one destination among four, never the default.

**Success:** a new generic Actor is `nix flake init -t github:kattakath/nix-apify#actor` + a record
contract + its extraction code; everything else (schemas, gates, the local loop, capped cloud test runs)
comes from the core. The first such Actor, a **structured-data extractor**, reaches a private push.

## 2. Goals / non-goals / anti-goals

| Goals | Non-goals (Plan 2) | Anti-goals (failure even if it "works") |
|---|---|---|
| `templates.actor`: Apify's official Python template, pinned, plus nix-apify glue | A Store listing (a separate operator go/no-go later) | A publishable Actor that targets adult-domain content or one named site's personal data |
| `<cli> actor gen-schemas` from the record contract, with a drift check | A JS/TS template | A hand-edited `dataset_schema.json` (second source) |
| Two gates: `actor push-check`, `actor publish-check` | Choosing PPE prices for the first Actor | `apify push` or a publish that skipped its gate |
| The first Actor: structured-data extractor, to a private push | Scheduling, Standby mode, MCP server mode | Test runs of our own Actor that bypass the per-run and monthly caps |
| ADR NA-0001 (+ one-line SH-0001 pointer) | Selling a crawl engine or a per-site data product (SH-0001 still holds there) | A token in a repo, a log, or a command line |

## 3. Constraints (checked at the source)

- **Prior decision:** scrape-harness SH-0001 (2026-12-03) killed three Store products: the engine as an
  Actor/template, a generic change-monitor, and a per-site data product. Its business finding: Store
  buyers pay for **data**, templates have no revenue mechanism. **What changes now:** the goal is a
  reusable producer path serving four outcomes, not one product; a revenue Actor must still justify
  itself one at a time at its own publish go/no-go. The per-site personal-data kill and the adult-domain
  ban stand unchanged.
- **Apify template:** Apify's official Python template (`apify/actor-templates`, `python-start`) ships
  `.actor/actor.json`, `input_schema.json`, `dataset_schema.json`, a `Dockerfile` on
  `apify/actor-python:<ver>`, `requirements.txt` and the entry point (the docs say `src/main.py`; the
  pinned tree has `my_actor/main.py`, checked at the pin, A9); PPE templates add
  `.actor/pay_per_event.json` and `Actor.charge({...})` (Apify docs via Context7, 2026-12-11). The SDK is
  installed inside Apify's Docker build, not via Nix (spec § 5.4).
- **Local tooling:** nixpkgs `apify-cli` 1.14.0 runs `apify run` / `apify push` (spec § 3); it has no
  max-charge flag, which is why cloud runs go through nix-apify's capped `run`.
- **Denylist:** scrape-harness `lib.adultVocab` (pinned input already in the flake) — the same pattern as
  `checks.no-consumer-names`.
- **Secrets:** the Apify token reaches `apify push` only via `secret exec` (Keychain item NAME);
  never printed.
- **Public:** the template and the first Actor's repo are public-bound; synthetic `example.invalid`
  fixtures only.

## 4. Approaches (operator picked A, 2026-12-11)

| | **A. Pinned Apify template + nix-apify gates ✅** | B. One monorepo for all Actors | C. `apify create` + gates per Actor |
|---|---|---|---|
| What | `templates.actor` overlays Apify's official Python template at a pinned ref; one repo per Actor | `kattakath/apify-actors`, a folder per Actor, one flake | No template of ours; flake + gates added by hand per Actor |
| Why it won / lost | Max reuse of Apify's maintained SDK/Dockerfile; each Actor publishes, hands off, or stays private cleanly | A client hand-off or one public listing drags the whole repo | Glue copied per Actor drifts |

## 5. Design

### 5.1 Pieces and where they live

```
kattakath/nix-apify (core)
  templates/actor/            Apify python-start at a pinned ref + nix-apify overlay (flake, tests, gates)
  src/nix_apify/actor.py      gen-schemas, push-check, publish-check
  schemas/actor-manifest.v1.json   the overlay's own config (contract name, pricing on/off, publish intent)
  docs/decisions/NA-0001-producing-actors.md
kattakath/<first-actor repo>  from the template: the structured-data extractor
```

### 5.2 Template (`nix flake init -t github:kattakath/nix-apify#actor`)

- **Upstream part, pinned:** Apify's `python-start` files at a recorded commit of `apify/actor-templates`
  (the pin lives in the core flake; a bump is a reviewed PR — third-party pin rule).
- **Overlay part:** `flake.nix` (inputs.nix-apify; `checks`: schema drift, tests, `push-check`),
  `actor.toml` (manifest, `actor-manifest.v1`), `records/<name>.v1.json` (the contract, or a flake input
  from a consumer — § 6b of the main spec), `tests/` with fixtures, a README skeleton, `.gitignore`
  refusing data.
- **PPE wired, off by default:** `actor.toml [pricing] enabled = false`; when true, the template's
  `pay_per_event.json` and a `charge()` helper are active and `publish-check` requires prices.
- **A `template-wiring` check** (scrape-harness pattern) keeps the template and the core in step.

### 5.3 One source: `<cli> actor gen-schemas`

- Reads `records/<name>.v1.json` and writes `.actor/dataset_schema.json` (fields + a default overview
  view) and the output-schema views. Deterministic; `--check` mode is the flake drift check.
- Input schema stays hand-written (it is the Actor's UI), but `push-check` validates it is a valid
  Apify input schema and that every input the code reads is declared.

### 5.4 Gates

| Gate | Runs | Refuses when |
|---|---|---|
| `actor push-check` (before any `apify push`) | offline | schemas drift from the contract; tests not green; denylist hit (adult vocab, private names via ci-land literals at landing) in the tree; `actor.json` name/version invalid; token-shaped strings present |
| `actor publish-check` (before any Store publish) | offline + read-only API | everything in push-check, plus: README sections present (what, input, output, pricing, limits, legal note); pricing enabled with every charged event priced; the manifest declares the Actor **generic** (no single named target site) and no personal-data fields in the contract (a field-name denylist + a manifest attestation the operator signs off at go/no-go) |

- The kattakath/skills plugin (Task 10 territory, briefed separately) asks before `apify push` and
  blocks a publish whose check failed; the CLI gates are the real enforcement.

### 5.5 The local loop and capped cloud runs

(Amended in place 2026-12-21 after the Plan 2 final review: § 9 rows A1, A2 and A6.)

- `apify run` against fixtures locally (no cost) where the SDK is available; it is not in nixpkgs, so the
  offline tests (SDK stand-ins) are the local loop under Nix (§ 9 A7).
- `apify push` → private Actor on the operator's account (via `secret exec`).
- Cloud test runs of our own Actor go through the **existing** capped path (`plan` → `run` → ledger →
  monthly cap). **Operator decision (2026-12-11): a compute cap.** Running your own private Actor is
  billed as compute, not PPE, so `maxTotalChargeUsd` does not bind. A second pricing mode, **for the
  operator's own Actors only** (owner = the token's user, `GET /users/me`), projects
  `memory_GB × timeout_h × compute_unit_usd` and sends both `memory` and `timeout` on every run
  (server-enforced; the run is killed at the timeout).
- **The CU price is operator-declared** (`harness.toml [budget] compute_unit_usd`, R-P2-1), recorded in
  the lock; a declared price above the lock's refuses the run (exit 5). Why it is never read from Apify:
  amendment row A1.
- **A compute run counts at max(cap, charge), always** (E1): settled or not, it never counts below its
  per-run cap, so a low or preliminary `usageTotalUsd` cannot shrink the month's figure.
- **An Actor you own runs in compute mode ALWAYS** (operator ruling 2026-12-21), whatever its pricing
  model: compute mode accepts an owned pay-per-event Actor, and PPE mode refuses an Actor you own (exit 4,
  "use profile add --mode compute"), checked at `profile add` and before every PPE run. Any other non-PPE
  Actor that you do not own is still refused (exit 4). Same ledger lines and the same monthly check.
- **The Actor repo is its own consumer (builder-check call):** the template ships `harness.toml` and
  `actors/README.md` and uses `lib.mkConsumer`; the profile and lock for the Actor itself are made with
  `profile add --mode compute` after the first push (a lock needs the pushed Actor's id). The repo's
  monthly budget covers its own test runs.
- **`actor push` (builder-check call):** runs `push-check` (plus publish-check's Store rules when
  `[publish] intent = "store"`), then `secret exec APIFY_TOKEN=<item> -- apify push`; the raw
  `apify push` is the plugin hook's job to ask about. No `actor publish` in Plan 2 (no Store listing).

### 5.6 The first Actor: structured-data extractor

- **Input:** `startUrls` (list), `maxPages` (limit alias), `formats` (json-ld / microdata / opengraph /
  rdfa; default all), `respectRobotsTxt` (default true), `maxRequestsPerMinute`.
- **Output record** `structured_page.v1`: `url`, `fetched_at`, `status`, `types[]` (schema.org types
  found), `jsonld[]`, `microdata[]`, `opengraph{}`, `error` (null when ok). No per-person fields.
- **Code:** Python, Apify SDK + `extruct` + `httpx` (pinned in `requirements.txt`); polite by default
  (robots.txt, rate ceiling — the scrape-harness safeguards, restated, not imported: the cloud runtime
  is Apify's, not Nix's).
- **PPE events (prices TBD at publish go/no-go):** `page-extracted` per page; Apify's start event.
- **Done = private push + one capped cloud run on `example.invalid`-free public test URLs the builder
  picks from schema.org's own example pages, with records valid against the contract.**

### 5.7 ADR NA-0001

nix-apify's first decision record (MADR, series `NA-NNNN`): producing Actors is in scope; Store publishing
allowed for **generic** Actors behind `publish-check`; adult-domain and per-site personal-data Actors never
publishable; supersedes SH-0001 only for "generic Actors"; SH-0001 gets one pointer line (sent to the
scrape-harness session, never edited from here).

The record: [`docs/decisions/NA-0001-producing-actors.md`](../../decisions/NA-0001-producing-actors.md).

## 6. Testing

- Core: `gen-schemas` golden tests from a widget contract; `--check` red on drift; push/publish-check
  red/green fixtures (denylist hit, missing README section, unpriced event, personal-data field).
- Template: `checks.actor-template-check` in `nix flake check`, and the scratch init (`nix flake init`,
  fill, write-files, `nix flake check --override-input`) as code in the `templates` workflow (A8).
- First Actor: unit tests on local HTML fixtures (synthetic pages with JSON-LD/microdata/OG);
  offline tests and a localhost smoke test stand in for `apify run` (the SDK is not in nixpkgs: A7);
  then one capped cloud run (operator's live yes: paid).

## 7. Left to the builder

The pinned `actor-templates` commit; file layout inside the overlay; the README skeleton's wording; the
personal-data field-name denylist contents (start small, documented); httpx vs the SDK's own client;
the first Actor's repo name (proposal: `kattakath/apify-structured-data`, public-bound).

## 8. Calls I made (operator: check these)

| Call | Why / what it beat |
|---|---|
| Two gates (push-check, publish-check), not one | a private/client push must not need Store-only items (README, prices) |
| PPE wired but off by default | pipeline and client Actors need no pricing |
| Input schema hand-written, dataset schema generated | input is UI (Actor-specific); output is the contract (one source) |
| Cloud test runs reuse the capped `run` path | no second spend path; anti-goal "test runs bypass caps" |
| Python + extruct for the first Actor | scrape-harness already uses extruct; same language as the core |
| First Actor's prices deferred to the publish go/no-go | Plan 2 stops at a private push |
| Template = upstream files **vendored** into `templates/actor/` + a drift check against the pinned `apify/actor-templates` input (bump = reviewed PR) | `flake init` copies one path; vendor + drift check beats a derived template path (simpler, same one-source guarantee) |
| Extraction code is SDK-free; `import apify` only in `my_actor/main.py` (A9); tests run under Nix with nixpkgs `extruct` + `httpx` | the SDK installs in Apify's Docker build, not Nix; keeps `push-check`'s tests offline |
| `push-check` scans adult vocab + token-shaped strings; private names stay ci-land's job at landing | the literal list lives outside public repos |
| `publish-check` is offline-only in Plan 2; its read-only API step (name free, build exists, pricing set) arrives with the Store go/no-go | no Store listing in Plan 2 |
| Compute-cap mode applies to the operator's own Actors only (owner = the token's user) | keeps the PPE-only rule for third-party Actors |

## 9. Amendments from the build (2026-12-21, Plan 2 final review)

The build and its final whole-branch review changed these points. Where a section above and this table
disagree, this table wins. The main spec's "Amendments from the build" carries the matching code rows.

| # | Section | Was | Now | Ruling |
|---|---|---|---|---|
| A1 | §5.5 CU price (review D1 / I6) | the $/CU from Apify's pricing at lock time, re-checked live like PPE prices | operator-declared in `harness.toml [budget] compute_unit_usd`, recorded in the lock; a rise refuses (5). Why not Apify's figure: its monthly usage endpoint (`GET /v2/users/me/usage/monthly`, `ACTOR_COMPUTE_UNITS.baseUnitPriceUsd`) reports a CU price only optionally, and only for a month with usage, so it cannot fail closed; a warn-only cross-check against it is optional and not built. This row is the one statement of R-P2-1 | R-P2-1 |
| A2 | §5.5 settled rule (review D1 / I6) | a compute charge is settled when `usageTotalUsd` is reported | a compute run counts at max(cap, charge), settled or not; the run's bound in practice is its timeout | R-P2-2, E1 |
| A3 | §5.3 gen-schemas (review D2) | writes the dataset schema **and the output-schema views** | writes `.actor/dataset_schema.json` only (fields plus the default `overview` view); `.actor/output_schema.json` is python-start's file, vendored verbatim | build |
| A4 | §5.3 push-check (review D3; parked T3) | validates that every input the code reads is declared | **not implemented** (a known gap): push-check validates the input schema's shape only. Static analysis of what the code reads is out of scope for Plan 2 (T3 ruling); code later | T3 ruling |
| A5 | §5.5 template (review D5) | the template ships a profile and a lock for the Actor itself | ships `actors/README.md`; the lock is made by `profile add --mode compute` after the first push, since it needs the pushed Actor's id | build |
| A6 | §5.5 own Actors (review I1) | compute mode refuses a pay-per-event Actor; PPE mode never checks the owner | an Actor you own runs in compute mode always; PPE mode refuses an owned Actor (exit 4) at `profile add` and before every PPE run | operator ruling 2026-12-21 |
| A7 | §5.5, §6 `apify run` (review D9) | `apify run` locally for the first Actor | skipped: the Apify SDK is not in nixpkgs. The offline tests (SDK stand-ins, `MockTransport`) plus a localhost smoke test stood in; the capped cloud run was the end-to-end proof | build |
| A8 | §6 template test (review D6) | `nix flake init -t path:<core>#actor` in a scratch dir, then `nix flake check --override-input` | in `nix flake check`: `actor-template-check` (mkConsumer's actor check on the template tree), `actor-template-wiring` (the template flake's text names only real lib functions, arguments and outputs), `actor-template-upstream-drift` and `actor-template-ci-drift`. The scratch `flake init` + `flake check --override-input` runs as code, not as a flake check (it locks the template's own inputs, which needs the network a sandboxed check does not have): `nix/template-init-check.sh <template> .`, in the `templates` workflow on every change under `templates/`, `nix/`, `src/`, `schemas/` or the flake, for both templates (it also fills the repo-kit `throw`s, runs `write-files`, and proves the unfilled template refuses to evaluate). Was run by hand until 2026-12-28 | build |
| A9 | §3, §5.2, §8 layout (review D7) | `src/main.py` | `my_actor/main.py`, python-start's layout at the pin; SDK-free logic in `my_actor/extract.py` and `my_actor/fetch.py` | wording |
| A10 | §5.2 template fetching (review I4) | python-start's unbounded fetch | `my_actor/fetch.py`: every redirect hop address-checked, size, time and HTML-only bounds; `charge()` returns the ChargeResult and `main()` stops at the run's charge limit | final review I4 |
| A11 | §5.5 `actor push` (review I2) | push-check only | with `[publish] intent = "store"`, publish-check's Store rules too | final review I2 |
| A12 | §5.3, §7 publish-check (2026-12-21, parked T4 input-schema) | the personal-data field-name denylist runs on the record contract only | it also runs on the input schema: every name under a `properties` map of `.actor/input_schema.json`, at any depth, through the same `_schema_keys` walker and `_personal` normaliser; a hit is `.actor/input_schema.json:<JSON pointer>: personal-data field name` (names only, never a value). An unreadable or missing input schema adds nothing (push-check reports it). Closes the parked T4 note | parked T4, closed |
| A13 | A6 owner check (2026-12-21, issues #3, #4) | `GET /users/me` before every PPE run; a token that cannot read it fails with exit 1 | read once per API client, in memory only (the CLI already made one call per command); a 401/403 from `/users/me` exits 4 `token cannot read /users/me (scope); the owner check needs it`, on every owner-check path. A6 stands: the check stays fail-closed, with no fallback; any other failure is unchanged (exit 1) | operator ruling 2026-12-21 (#4: option A) |
