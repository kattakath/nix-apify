# nix-apify Plan 2 — producing Actors Implementation Plan

> **Status: EXECUTED** (stamped 2026-12-28). Built from `235eec0` (actor gen-schemas) through `3c5e389`
> (templates.actor) on 2026-12-11; the final whole-branch review landed as `6f14319` (2026-12-21, spec §9
> amendments A1–A13). The first Actor (Task 7) is the kattakath/apify-structured-data repository. The
> checkboxes below were never ticked: read them as the plan as written, not as open work.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A tested producer path in the nix-apify core (compute-capped own-Actor runs, `actor gen-schemas`, `actor push-check` / `actor push`, `actor publish-check`, `templates.actor`, ADR NA-0001) and a first generic Actor, a structured-data extractor, taken to a private push and one capped cloud run.

**Architecture:** Everything Actor-specific is new code in `src/nix_apify/actor.py` (gates, schema generation) plus a new compute pricing mode threaded through the existing profile → lock → plan → run → ledger path; the template is Apify's `python-start` vendored into `templates/actor/` with a drift check against a pinned flake input, plus a nix-apify overlay that makes the Actor repo its own `mkConsumer` consumer.

**Tech Stack:** Python 3.13 stdlib + jsonschema (core); nixpkgs `apify-cli` 1.14.0; Apify Python SDK inside the Actor's Docker build only; `extruct` + `httpx` (nixpkgs for tests, `requirements.txt` for the image).

**Spec:** `docs/superpowers/specs/2026-12-11-nix-apify-actors-design.md` (approved 2026-12-11); the main spec `docs/superpowers/specs/2026-12-11-nix-apify-design.md` and its "Amendments from the build" still bind.

## Global Constraints

- Third-party Store Actors stay **PAY_PER_EVENT only**; the compute mode applies only when the Actor's owner is the token's user (`GET /v2/users/me` id == actor `userId`), else exit 4.
- Compute projected max = `ceil5(memory_mbytes/1024 × timeout_secs/3600 × compute_unit_usd)`; every compute run sends `memory` and `timeout` (and `build`); never `latest`.
- `compute_unit_usd` comes from `harness.toml [budget] compute_unit_usd` (operator-declared, required for compute profiles); see Ruling R-P2-1.
- Monthly check unchanged in shape: MTD + per-run cap ≤ `monthly_usd`; a compute run is unsettled until `usageTotalUsd` is reported and > 0, and (operator decision 2026-12-11, review E1) it always counts in MTD at max(`cap_usd`, highest settled charge), settled or not; reconcile still records the real figure.
- `dataset_schema.json` is generated from `records/<name>.v1.json`, never hand-edited; `--check` is the drift gate.
- Gates refuse with exit 2 (config/content) and never print file contents that matched — `file:line` only (names-gate convention).
- Token only via `secret exec <keychain item NAME>`; never printed, never on a command line.
- Public trees: synthetic `example.invalid` fixtures; no private names; no adult-domain vocabulary (scrape-harness `lib.adultVocab`).
- Lands under fleet rules: `ci-land`, push to `main`. Creating the first Actor's repo, the private `apify push`, and the paid cloud run each need the operator's live yes.

## Rulings made while planning (operator: check)

- **R-P2-1** Apify reports an account's compute-unit price only optionally (`GET /v2/users/me/usage/monthly`, `ACTOR_COMPUTE_UNITS.baseUnitPriceUsd`, absent in a month with no usage), so the spec's "re-checked live like PPE prices" cannot fail closed (a warn-only cross-check is future work): the price is operator-declared in `harness.toml`, recorded in the lock, and `profile check` reports `compute_unit_usd` drift when the harness value changes. Cost if wrong: one field moves.
- **R-P2-2** Compute profiles declare `[cost] mode = "compute"`, `memory_mbytes`, `timeout_secs`; a compute profile has no `[cost] events` and no `limit` requirement (the timeout bounds cost, not items). The `limit` alias stays optional for them.
- **R-P2-3** The first Actor's repo is `kattakath/apify-structured-data`, public, created at Task 7 behind a live yes.

## Review Focus

1. **A compute run whose timeout is not sent** (or is overridden by the Actor's default) would be uncapped — Task 1 asserts the POST query carries `memory` and `timeout` on every compute run.
2. **Someone else's Actor with mode = "compute"** — Task 1 test: owner mismatch → exit 4, zero POSTs.
3. **A contract field the dataset view cannot express** (nested object/array) — Task 2 test: nested fields become a `object`/`array` typed field and the view lists only top-level fields.
4. **A vendored template file edited by hand** — Task 5's drift check goes red (test by mutating one file in a scratch copy).
5. **`actor push` with a dirty or unchecked tree** — Task 3 test: push-check failure → `apify` is never invoked (stub `apify` on PATH records calls).

---

## File Structure

```
src/nix_apify/compute.py        compute-mode projection + owner check (Task 1)
src/nix_apify/actor.py          gen_schemas, push_check, push, publish_check (Tasks 2–4)
schemas/actor-manifest.v1.json  actor.toml schema (Task 3)
schemas/actor-profile.v1.json, actor-lock.v1.json, harness.v1.json, ledger-entry.v1.json   (Task 1, modified)
templates/actor/                vendored python-start + overlay (Task 5)
docs/decisions/NA-0001-producing-actors.md   (Task 6)
tests/test_compute.py, test_actor_schemas.py, test_actor_push.py, test_actor_publish.py
```

### Task 1: Compute-capped runs of your own Actors

**Files:** Create `src/nix_apify/compute.py`, `tests/test_compute.py`; Modify `schemas/{actor-profile,actor-lock,harness}.v1.json`, `src/nix_apify/{profile,config,api,plan,cost,runner,ledger,profile_add}.py`, `tests/stub_api.py` fixtures.

**Interfaces:**
- Produces: `Profile.mode: Literal["ppe","compute"]`, `Profile.memory_mbytes: int | None`, `Profile.timeout_secs: int | None`; `Lock.pricing_model` may be `"COMPUTE"`, `Lock.compute_unit_usd: float | None`, `Lock.owner_user_id: str | None`; `Harness.compute_unit_usd: float | None`; `ApifyApi.me() -> dict` (`GET /users/me`); `ApifyApi.start_run(..., memory_mbytes: int | None = None, timeout_secs: int | None = None)`; `compute.projected_max(memory_mbytes, timeout_secs, cu_usd) -> float`; `compute.check_owner(actor: dict, me: dict) -> None` (exit 4 on mismatch).
- `profile add --mode compute <owner/name>` writes a compute draft + lock (`pricing_model = "COMPUTE"`, owner id, CU price from harness).

- [ ] **Step 1: failing tests** — `test_compute_projection` (`1024 MB, 600 s, 0.4` → `0.06667`; rounding is ceil at 5 dp); `test_compute_run_sends_memory_and_timeout` (stub POST query has `build`, `memory=1024`, `timeout=600`, `maxTotalChargeUsd` absent); `test_compute_owner_mismatch_exit_4_zero_posts`; `test_compute_without_harness_cu_exit_2`; `test_compute_over_cap_exit_3`; `test_compute_unsettled_until_usage_positive` (finished with usage 0 → counts at cap; reconcile with 0.05 → settled); `test_ppe_third_party_unchanged` (existing suite green); `test_profile_check_reports_cu_drift`.
- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3:** implement; the settled rule for compute lines: unsettled iff `charged_usd` is None or ≤ 0 (`ledger.charge_unsettled` gains the mode from the run line's `pricing_model`).
- [ ] **Step 4:** full suite + `nix flake check` → green; spec Amendments row (R-P2-1, R-P2-2); regenerate `docs/cli.md` copies.
- [ ] **Step 5:** commit `feat: compute-capped runs of your own Actors`.

### Task 2: `actor gen-schemas`

**Files:** Create `src/nix_apify/actor.py`, `tests/test_actor_schemas.py`, `tests/fixtures/actor/{records/widget.v1.json,golden/dataset_schema.json}`; Modify `cli.py`.

**Interfaces:** Produces `actor.gen_schemas(root: Path, check: bool) -> list[Path]` (reads `actor.toml [contract] name`, writes `.actor/dataset_schema.json`; `check=True` → exit 1 listing drifted paths, writes nothing). CLI `actor gen-schemas [--check]`.

- [ ] **Step 1: failing tests** — `test_gen_matches_golden` (byte-equal to the golden file: `actorSpecification: 1`, `fields` = the contract, one `views.overview` with `transformation.fields` = top-level contract properties in contract order, `display.component = "table"`); `test_check_red_on_drift`; `test_nested_fields_top_level_only`; `test_deterministic` (two runs byte-identical).
- [ ] **Step 2–4:** fail → implement → pass; regenerate `docs/cli.md` copies.
- [ ] **Step 5:** commit `feat: actor gen-schemas from the record contract`.

### Task 3: `actor push-check` and `actor push`

**Files:** Create `schemas/actor-manifest.v1.json`, `tests/test_actor_push.py`, `tests/fixtures/actor/tree/**`; Modify `actor.py`, `cli.py`, `flake.nix` (`apify-cli` in the dev shell and the CLI wrapper's PATH).

**Interfaces:** `actor.toml` (`actor-manifest.v1`): `[actor] name`, `[contract] name`, `[pricing] enabled = false`, `[publish] intent = "private" | "client" | "store"`, `[secrets] apify_token_item`. Produces `actor.push_check(root: Path) -> list[str]` (problems; empty = pass) and `actor.push(root: Path, run=subprocess.run) -> int`. Checks: `gen_schemas(check=True)` clean; `.actor/actor.json` valid (`actorSpecification == 1`, name `^[a-z0-9-]{3,63}$`, version `^\d+\.\d+$`); `.actor/input_schema.json` is a valid Apify input schema shape (`title`, `type: object`, `schemaVersion: 1`, `properties`); adult vocab (`lib.adultVocab` passed in via env `NIX_APIFY_ADULT_VOCAB` by the flake wrapper) and token-shaped strings (`apify_api_[A-Za-z0-9]{20,}`) across tracked text files → `file:line` only; `pytest` green (`--no-tests` only for unit tests of the checker itself).

- [ ] **Step 1: failing tests** — one per check (red fixture → its problem line; green fixture → `[]`); `test_push_refuses_without_invoking_apify` (a stub `apify` on PATH records argv; failing check → zero calls, exit 2); `test_push_invokes_secret_exec_with_item_name` (argv is `secret exec <item> -- apify push`; the item NAME only); `test_hit_prints_file_line_not_text`.
- [ ] **Step 2–4:** fail → implement → pass.
- [ ] **Step 5:** commit `feat: actor push-check and a gated actor push`.

### Task 4: `actor publish-check` (offline)

**Files:** Modify `actor.py`, `cli.py`; Create `tests/test_actor_publish.py`.

**Interfaces:** `actor.publish_check(root: Path) -> list[str]` = push_check problems + README has headings `## What it does`, `## Input`, `## Output`, `## Pricing`, `## Limits`, `## Legal`; `[publish] intent == "store"`; `[pricing] enabled = true` and every event in `.actor/pay_per_event.json` priced > 0; manifest `[publish] generic = true` and `[publish] target_sites = []`; no contract property name in the personal-data field denylist (`email`, `phone`, `address`, `birth`, `first_name`, `last_name`, `full_name`, `ssn`, `passport` — exact or `_`-suffixed match).

- [ ] **Step 1: failing tests** — one red fixture per rule, one all-green fixture.
- [ ] **Step 2–4:** fail → implement → pass; regenerate docs.
- [ ] **Step 5:** commit `feat: actor publish-check (offline)`.

### Task 5: `templates.actor`

**Files:** Create `templates/actor/**`; Modify `flake.nix` (input `apify-actor-templates` = `github:apify/actor-templates/<pinned rev>`, `flake = false`; `templates.actor`; checks `actor-template-upstream-drift`, `actor-template-wiring`, `actor-template-check`).

**Interfaces:** Vendored files = `templates/python-start/` of the pinned rev, copied verbatim (list them in `templates/actor/UPSTREAM`); overlay adds `flake.nix` (uses `inputs.nix-apify.lib.mkConsumer` + `actor` checks), `harness.toml` (cli `my-actor`, compute_unit_usd placeholder commented), `actor.toml`, `records/item.v1.json` (widget), `actors/` (empty, with a README line on `profile add --mode compute`), `tests/test_extract.py` (offline), `.gitignore` (data refusals), README skeleton with the publish-check headings, `.actor/pay_per_event.json` (one example event, unused while `[pricing] enabled = false`) and `src/charge.py: charge(event: str, count: int = 1) -> None` (a no-op unless pricing is enabled — PPE wired, off by default).

- [ ] **Step 1:** checks first — `actor-template-upstream-drift` compares every path in `UPSTREAM` byte-for-byte to the pinned input (prove red by mutating a copy in a scratch dir); `actor-template-check` = `nix flake init -t path:<core>#actor` in `$TMPDIR` + `actor gen-schemas --check` + `actor push-check` there.
- [ ] **Step 2–4:** fail → vendor + overlay → green (`nix flake check`, plus the R37-style scratch `nix flake check --override-input nix-apify path:<worktree>`).
- [ ] **Step 5:** commit `feat: templates.actor (pinned Apify python-start + nix-apify overlay)`.

### Task 6: ADR NA-0001 and the SH-0001 pointer

**Files:** Create `docs/decisions/NA-0001-producing-actors.md` (MADR: context — SH-0001's three kills and why; decision — producer path in scope, Store publishing for generic Actors behind `publish-check`, adult-domain and per-site personal-data never publishable; consequences; alternatives A/B/C from the design).

- [ ] **Step 1:** write the ADR; README links it.
- [ ] **Step 2:** brief the scrape-harness session (SendMessage): add ONE line to SH-0001 "Store Actor" section pointing at `kattakath/nix-apify` NA-0001 for generic Actors; no private names in the brief.
- [ ] **Step 3:** commit `docs: NA-0001 producing and publishing Actors`; record the scrape-harness pointer sha in the report.

### Task 7: First Actor — structured-data extractor

**Repo:** `kattakath/apify-structured-data` (R-P2-3; create PUBLIC behind the operator's live yes; then fleet landing).

**Interfaces:** contract `records/structured_page.v1.json`: `url` (uri), `fetched_at` (date-time), `status` (int), `types` (array of string), `jsonld` (array), `microdata` (array), `opengraph` (object), `error` (string|null); input: `startUrls`, `maxPages` (default 10, max 1000), `formats` (enum list, default all four), `respectRobotsTxt` (default true), `maxRequestsPerMinute` (default 30, max 120). `src/extract.py: extract(html: str, base_url: str, formats: list[str]) -> dict` — SDK-free; `src/main.py` wires the SDK, robots.txt, rate limit and (when pricing enabled) `Actor.charge("page-extracted")`.

- [ ] **Step 1: failing tests** — `extract` on synthetic HTML fixtures: JSON-LD only, microdata only, OG only, none (`types == []`), malformed JSON-LD (row has `error`, no crash); every record validates against the contract.
- [ ] **Step 2–4:** fail → implement → pass; `actor gen-schemas`; `actor push-check` green; `apify run` locally on a fixture-served page.
- [ ] **Step 5:** operator live yes → `actor push` (private).
- [ ] **Step 6:** operator live yes → `profile add --mode compute <owner>/apify-structured-data` in the repo's own harness, `plan` with `maxPages = 5`, `memory 1024`, `timeout 300`, then `run` (capped) on 5 public schema.org example pages; normalize; records valid.
- [ ] **Step 7:** land; report the run id, charged $, and record count.
