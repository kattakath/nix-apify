# nix-apify core Implementation Plan

> **Status: EXECUTED** (stamped 2026-12-28). Built from `3f947ac` (skeleton, harness.toml loader, flake
> checks) to `92aa94c` (example consumer, mkConsumer, template), all on 2026-12-11; the plugin side lives in
> kattakath/skills `plugins/apify-harness`. The checkboxes below were never ticked: read them as the plan
> as written, not as open work. Where the build diverged, the spec's "Amendments from the build" table
> says so.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A Nix flake whose CLI runs any pay-per-event Apify Store Actor from a declarative TOML profile — pinned build, hard per-run and monthly $ caps, drift detection, normalization to a consumer-owned record contract — plus a Claude Code / Grok Build plugin that routes agents through it.

**Architecture:** Stdlib-first Python core (`src/nix_apify`) with a thin `urllib` REST client; every actor-specific fact lives in a consumer's `actors/<slug>.toml` + generated `<slug>.lock.json`. The flake exposes `lib.mkConsumer` (one generator of a consumer's apps/checks, the scrape-harness `consumerTools` pattern) and a `templates.default` consumer. The plugin lives in `kattakath/skills/plugins/apify-harness` and only gates; the CLI enforces.

**Tech Stack:** Python 3.13 (nixpkgs), `jsonschema` (nixpkgs), `tomllib`, pytest, ruff, flake-parts, nixfmt-tree/treefmt, gitleaks.

**Spec:** `docs/superpowers/specs/2026-12-11-nix-apify-design.md`

**Out of this plan (plan 2, after the trial):** producing Actors (`templates.actor`, `actor gen-schemas`, `publish-check`, the Store-publishing ADR), Drive/Sheets/Neon sinks, scheduling.

## Global Constraints

- Paid runs only for **pay-per-event** actors; any other pricing model → exit 4.
- Every paid run sends `build=<pinned>` and `maxTotalChargeUsd=<cap>`; never `latest`.
- Projected max = `limit × Σ(per-item event prices)` + start fee (worst case: every per-item event fires per item). A profile without a `limit` alias → exit 3.
- Monthly cap: month-to-date charged (ledger) + projected max ≤ `harness.toml [budget] monthly_usd`, else exit 3.
- CLI stdout: counts, $, paths, hashes; **never dataset rows**. `--json` summaries ≤ 1 KB.
- Token is read from the env var named by `harness.toml [consumer] token_env` (default `APIFY_TOKEN`); never printed, never logged, never in an error message.
- No data in the repo: raw, records, rejects under `$<data_env>`; ledger under `$<state_env>`. Unset → exit 2.
- Public tree: no private consumer name, no adult-domain vocabulary (`checks.no-consumer-names`, sourced from scrape-harness `lib`). Examples use the synthetic `example.invalid` / widget vocabulary.
- Exit codes (fixed): 0 ok · 1 failure · 2 usage/config · 3 cost refusal · 4 unsupported pricing · 5 drift · 6 upstream run not `SUCCEEDED` · 7 filter failed closed.
- Lands under fleet rules: `ci-land`, push to `main`, no PR.

## Review Focus

1. **Lock vs live price change between `plan` and `run`** — `run` re-reads live pricing; if any per-item price rose, refuse (exit 5) rather than run on a stale projection. Test in Task 6.
2. **Ledger written but run crashed mid-wait** — a `started` ledger line without `charged_usd` must count its *projected max* toward the month until `fetch`/`ledger reconcile` fills the actual. Test in Task 6.
3. **Actor returns items whose `error` field is set** — such rows go to rejects with reason `upstream_error`, never into records. Test in Task 5.
4. **Caller passes a knob the profile doesn't alias** — exit 2 naming the knob; never silently dropped. Test in Task 5 (plan).
5. **Filter entry configured but import fails** — exit 7, nothing written to records. Test in Task 4.

---

## File Structure

```
flake.nix                      # flake-parts; packages.default, lib.mkConsumer, templates.default, checks
treefmt.nix  pyproject.toml  .gitignore  .gitleaksignore  README.md  LICENSE  CONTRIBUTING.md  SECURITY.md
schemas/harness.v1.json  actor-profile.v1.json  actor-lock.v1.json  ledger-entry.v1.json
src/nix_apify/
  errors.py      # HarnessError(code:int, msg:str); EXIT_* constants
  config.py      # load_harness(path) -> Harness; data/state roots
  profile.py     # load_profile(path) -> Profile; load_lock(path) -> Lock
  api.py         # ApifyApi: actor(), build(), start_run(), get_run(), dataset_items()
  transforms.py  # TRANSFORMS registry; apply(spec, item)
  normalize.py   # normalize(run_id, profile, harness) -> NormalizeResult
  filter.py      # load_filter(entry) -> Callable[[dict], FilterDecision]
  cost.py        # projected_max(profile, lock, limit) -> float
  plan.py        # make_plan(profile, lock, knobs) -> Plan
  ledger.py      # Ledger(path): append(), month_to_date(), find_succeeded(plan_hash)
  runner.py      # run(plan, ...), fetch(run_id, ...), refresh(...)
  profile_add.py # add(actor_full_name, ...) -> (Profile draft path, Lock path); check(slug) -> Drift
  cli.py         # argparse entry `nix-apify` (renamed per consumer by mkConsumer)
examples/example_consumer/   harness.toml  actors/{alpha,beta,gamma}.toml + .lock.json  records/widget.v1.json
tests/  conftest.py  stub_api.py  test_*.py  fixtures/
templates/consumer/          # what `nix flake init -t` writes
docs/cli.md                  # generated by `nix-apify cli spec --format md`; checks.cli-spec-drift
```

---

### Task 0: Export the names gate from scrape-harness (other repo)

**Repo:** `github.com/ismailkattakath/scrape-harness` — send to **its project session** (it is running), with the "patterns followed" report requirement.

**Files:** Modify `flake.nix` (the `no-consumer-names` let-binding near the `vocab` list, ~line 530).

**Interfaces:**
- Produces: `scrape-harness.lib.adultVocab :: string` (the existing word-bounded regex, unchanged) and `scrape-harness.lib.namesGate :: { pkgs, src, privateNames ? null } -> derivation` (the existing two-grep check, parameterized).

- [ ] **Step 1:** Brief the scrape-harness session: lift `vocab` into `lib.adultVocab`, and the check body into `lib.namesGate`; its own `checks.no-consumer-names` must call `lib.namesGate` (one source). Do not name any private consumer in the brief.
- [ ] **Step 2:** Verify: `nix eval github:ismailkattakath/scrape-harness#lib --apply builtins.attrNames` lists `adultVocab` and `namesGate`; scrape-harness `nix flake check` green (ci-watch GREEN).
- [ ] **Step 3:** Record the landed rev; Task 1 pins it.

### Task 1: Repo skeleton, config, and a green `nix flake check`

**Files:**
- Create: `flake.nix`, `treefmt.nix`, `pyproject.toml`, `.gitignore`, `README.md`, `LICENSE` (MIT), `CONTRIBUTING.md`, `SECURITY.md`, `src/nix_apify/{__init__,errors,config,cli}.py`, `schemas/harness.v1.json`, `tests/test_config.py`
- Model on: scrape-harness `flake.nix` (flake-parts, systems, Cachix block, `nixfmt-tree` comment), `treefmt.nix`, `.gitignore` data-format refusals.

**Interfaces:**
- Produces: `HarnessError(code: int, msg: str)`; `load_harness(path: Path) -> Harness` with fields `cli: str, env_prefix: str, data_env: str, state_env: str, token_env: str = "APIFY_TOKEN", knobs: list[str], monthly_usd: float, filter_entry: str | None, python_path: list[Path]`; `Harness.data_root() -> Path`, `Harness.state_root() -> Path` (raise `HarnessError(2, ...)` naming the env var, never its value, when unset).

- [ ] **Step 1: failing tests** — `test_load_harness_valid` (example harness → `cli == "widgets"`, `monthly_usd == 5.0`); `test_harness_schema_rejects_unknown_key` → `HarnessError.code == 2`; `test_data_root_unset_names_var_not_value` (message contains `EXAMPLE_DATA`, contains no path).
- [ ] **Step 2:** `pytest tests/test_config.py -v` → FAIL (module missing).
- [ ] **Step 3:** Implement `errors.py`, `config.py` (tomllib + jsonschema against `schemas/harness.v1.json`), `cli.py` skeleton with `--version` and the exit-code mapping (`HarnessError` → its code, message to stderr).
- [ ] **Step 4:** flake: `packages.default` (python app, pytest in `checkPhase`), `devShells.default`, `formatter` (treefmt: nixfmt + ruff), `checks.{package,ruff,gitleaks,no-consumer-names}`; `inputs.scrape-harness` pinned to Task 0's rev; `checks.no-consumer-names = scrape-harness.lib.namesGate { inherit pkgs; src = self; }`.
- [ ] **Step 5:** `nix flake check` → all green; plant a denylisted word in a scratch copy and confirm `no-consumer-names` fails (then discard).
- [ ] **Step 6:** Commit `feat: skeleton, harness.toml loader, flake checks`.

### Task 2: Profiles, locks and their schemas

**Files:** Create `src/nix_apify/profile.py`, `schemas/{actor-profile,actor-lock}.v1.json`, `tests/test_profile.py`, `tests/fixtures/profiles/*.toml`.

**Interfaces:**
- Produces: `Profile(slug, actor, build, record, cap_usd_per_run, per_item_events: list[str], input_defaults: dict, aliases: dict[str,str], map: dict[str,str], drop: list[str])`; `Lock(actor_id, actor, build_number, build_id, pricing_model: str, events: dict[str, float], start_fee_usd: float, input_schema_sha256, output_schema_sha256, input_schema: dict, output_fields: list[str], locked_at)`; `load_profile(path) -> Profile`; `load_lock(path) -> Lock`.

- [ ] **Step 1: failing tests** — `test_profile_build_latest_refused` (`build = "latest"` → code 2); `test_profile_requires_limit_alias` → code 2 message `limit`; `test_lock_round_trip` (load → fields equal fixture); `test_profile_build_must_match_lock` (mismatch → code 5).
- [ ] **Step 2:** run → FAIL.
- [ ] **Step 3:** Implement loaders with schema validation; `per_item_events` = TOML `[cost] events` values.
- [ ] **Step 4:** run → PASS. Commit `feat: actor profile and lock`.

### Task 3: REST client + stub API

**Files:** Create `src/nix_apify/api.py`, `tests/stub_api.py` (threaded `http.server` on 127.0.0.1:0 serving fixture JSON), `tests/test_api.py`, `tests/fixtures/api/*.json` (synthetic, `example.invalid`).

**Interfaces:**
- Produces: `ApifyApi(token: str, base: str = "https://api.apify.com/v2")` with
  `actor(full_name) -> dict` (`GET /acts/{owner~name}`),
  `build(build_id) -> dict` (`GET /actor-builds/{id}`; uses `inputSchema`, `actorDefinition.storages.dataset`),
  `start_run(actor_id, input: dict, build: str, max_total_charge_usd: float) -> dict` (`POST /acts/{id}/runs?build=&maxTotalChargeUsd=`),
  `get_run(run_id, wait_s: int = 60) -> dict` (`GET /actor-runs/{id}?waitForFinish=`),
  `dataset_items(dataset_id, offset, limit) -> list[dict]` (`GET /datasets/{id}/items?clean=true&format=json`).
  Token sent as `Authorization: Bearer`; never in URLs.

- [ ] **Step 1: failing tests** — `test_start_run_sends_build_and_cap` (stub records query: `build=1.2.3`, `maxTotalChargeUsd=0.5`); `test_token_never_in_url_or_error` (stub returns 401 → `HarnessError(1)`; message lacks the token); `test_dataset_items_pages` (3 pages of 2 → 6 items).
- [ ] **Step 2–4:** fail → implement (urllib, JSON, retries: 3 on 429/5xx with backoff) → pass.
- [ ] **Step 5:** Commit `feat: stdlib Apify REST client`.

### Task 4: Transforms, filter hook, normalize

**Files:** Create `src/nix_apify/{transforms,filter,normalize}.py`, `schemas/` none, `tests/test_transforms.py`, `tests/test_normalize.py`, `tests/fixtures/records/widget.v1.json`.

**Interfaces:**
- Produces: `TRANSFORMS: dict[str, Callable]` with exactly `int, float, bool, iso8601, relative_ago, minutes_to_s, list, lower, first, coalesce, const`; `apply(spec: str, item: dict) -> Any` (spec grammar `path|t1|t2`, `coalesce(a,b)`, `const(x)`; dotted paths); `FilterDecision(keep: bool, rules: list[str])`; `load_filter(entry: str, python_path: list[Path]) -> Callable[[dict], FilterDecision]` (import failure → `HarnessError(7)`); `normalize(raw_path: Path, profile, harness, contract: dict) -> NormalizeResult(kept: int, rejected: dict[str,int], records_path: Path, rejects_path: Path)`.
- Order per row: upstream `error` set → reject `upstream_error`; map + drop; filter → reject with its rule ids; contract validation → reject `schema:<pointer>`.

- [ ] **Step 1: failing tests** — one per transform with exact values (`minutes_to_s("12") == 720`, `iso8601("2026-12-01T10:00:00Z")` round-trips, `relative_ago("3 days ago", now=2026-12-11T00:00Z) == "2026-12-08T00:00:00Z"`, `coalesce(a,b)` takes first non-null); `test_error_rows_rejected`; `test_filter_rejects_with_rule_ids` (stub filter `tests/fixtures/stub_filter.py:decide` blocks `title=="blocked widget"` with `["H-TEST"]`); `test_filter_import_failure_exit_7_writes_nothing`; `test_dropped_fields_absent`.
- [ ] **Step 2–4:** fail → implement → pass.
- [ ] **Step 5:** Commit `feat: declarative mapping, filter hook, normalize`.

### Task 5: Cost and plan

**Files:** Create `src/nix_apify/{cost,plan}.py`, `tests/test_plan.py`.

**Interfaces:**
- Consumes: `Profile`, `Lock`, `Harness.knobs`.
- Produces: `projected_max(profile, lock, limit: int) -> float` (rounded to 5 dp); `Plan(slug, input: dict, canonical: str, plan_hash: str, limit: int, projected_usd: float, cap_usd: float)`; `make_plan(profile, lock, knobs: dict[str,str]) -> Plan`. Canonical = `json.dumps(input, sort_keys=True, separators=(",",":"))`; `plan_hash = sha256(slug + build_number + canonical)[:16]`.

- [ ] **Step 1: failing tests** — `test_projected_max_worst_case` (events `{Result: 0.008, "Detail record": 0.009231}`, limit 10, start 0.00005 → `0.17236`); `test_plan_hash_stable_across_knob_order`; `test_unknown_knob_exit_2_names_it`; `test_over_cap_exit_3`; `test_non_ppe_exit_4`; `test_input_validated_against_locked_schema` (wrong type → code 2).
- [ ] **Step 2–4:** fail → implement → pass. Commit `feat: deterministic plan and cost projection`.

### Task 6: Ledger, run, fetch, refresh

**Files:** Create `src/nix_apify/{ledger,runner}.py`, `schemas/ledger-entry.v1.json`, `tests/test_runner.py`.

**Interfaces:**
- Produces: `Ledger(path)`: `append(entry: dict)` (fcntl lock, JSONL), `month_to_date(now) -> float` (actual `charged_usd`, else `projected_usd` for open entries), `find_succeeded(plan_hash) -> dict | None`; `run(plan, profile, lock, harness, api, fresh=False) -> RunResult(run_id, dataset_id, status, charged_usd)`; `fetch(run_id, ...) -> Path`; `refresh(slug, knobs, ...) -> RefreshResult`.
- `run` steps: monthly check → live price re-check vs lock (rise → exit 5) → reuse `find_succeeded` unless `fresh` → `start_run` → ledger `started` → `get_run` loop until terminal → ledger `finished` with `usageTotalUsd` → non-`SUCCEEDED` → exit 6.

- [ ] **Step 1: failing tests** — `test_monthly_cap_refuses` (ledger MTD 4.9, cap 5.0, projected 0.17 → exit 3); `test_open_entry_counts_projected`; `test_price_rise_refuses_exit_5`; `test_second_run_reuses_dataset`; `test_failed_run_exit_6_ledgered`; `test_stdout_has_no_rows` (capture stdout of `refresh` CLI on stub: no fixture title string present).
- [ ] **Step 2–4:** fail → implement → pass. Commit `feat: capped runs, ledger, refresh`.

### Task 7: `profile add` and `profile check`

**Files:** Create `src/nix_apify/profile_add.py`, `tests/test_profile_add.py`.

**Interfaces:**
- Consumes: `ApifyApi.actor/build`.
- Produces: `add(full_name, actors_dir, knobs) -> tuple[Path, Path]` — writes `<slug>.toml` draft (build = latest tag's `buildNumber`, aliases guessed by exact/synonym match of knob → input property, `map` entries commented `# TODO` per output field) and `<slug>.lock.json`; `check(slug, ...) -> Drift(changed: list[str])` comparing build number, both schema hashes, pricing; any change → exit 5 with a field list.

- [ ] **Step 1: failing tests** — `test_add_writes_draft_and_lock` (stub actor → files exist; lock `pricing_model == "PAY_PER_EVENT"`); `test_add_refuses_existing_slug`; `test_check_detects_input_schema_change`; `test_check_clean_exit_0`.
- [ ] **Step 2–4:** fail → implement → pass. Commit `feat: profile add and drift check`.

### Task 8: Example consumer, agnosticity test, `mkConsumer`, template, docs

**Files:** Create `examples/example_consumer/**` (3 synthetic actors `alpha`, `beta`, `gamma` with deliberately different shapes: id field, seconds vs minutes, `isHd` vs `isHD`, ISO vs relative date), `tests/test_agnostic.py`, `templates/consumer/**`, `docs/cli.md`; Modify `flake.nix`.

**Interfaces:**
- Produces: `lib.mkConsumer { pkgs, harness ? ./harness.toml, secretItems ? {} } -> { apps, packages, checks }` — `apps.<cli>` (wrapper renames the CLI), `apps.refresh` (reads token by Keychain item NAME via `secret exec`), `checks.profiles-valid`, `checks.cli-spec-drift`.

- [ ] **Step 1: failing test** — `test_three_shapes_one_contract`: normalize each example raw fixture → all records validate against `widget.v1`, equal field sets; and `git diff --stat` of `src/` between adding profile alpha and gamma is empty (asserted by the test reading only TOML — profiles carry zero Python).
- [ ] **Step 2–4:** fail → implement fixtures/profiles/`mkConsumer` → pass.
- [ ] **Step 5:** `nix flake init -t path:.` in a mktemp dir → `nix flake check` green there.
- [ ] **Step 5b:** `cli claude-md` → writes the consumer's `AGENTS.md` from its `CLAUDE.md` + profile list (one source; `checks.agents-md-drift`). Test: `test_agents_md_lists_profiles`.
- [ ] **Step 6:** Generate `docs/cli.md`; README per fleet shape (badges, Background, Install, Usage table). Commit `feat: example consumer, mkConsumer, template`.

### Task 9: Land and register

- [ ] **Step 1:** Leak check: `rg -niE 'private consumer names'` via `checks.no-consumer-names`; `gitleaks detect`.
- [ ] **Step 2:** Create the public GitHub repo `kattakath/nix-apify` (`gh repo create --public --source . --push` — outward: confirm with the operator first).
- [ ] **Step 3:** Land with `ci-land`; ci-watch reports.
- [ ] **Step 4:** Brief the nix-config session: one line in `fleet-repos.txt` (`# operator's choice 2026-12-11: run under fleet rules; NOT orbit`). No private name in the brief.

### Task 10: Plugin `apify-harness` (kattakath/skills; via its project session)

**Files (in kattakath/skills):** `plugins/apify-harness/{README.md, .claude-plugin/plugin.json, hooks/{hooks.json,run,guard.py}, skills/{add-actor,refresh,drift}/SKILL.md, agents/profile-author.md, tests/{run.sh,test_guard.py,fixtures/}}`. Model on `plugins/scrape-harness` (guard.py fail-closed, `run` wrapper, tests with a synthetic consumer + stub CLI).

**Interfaces:**
- Consumes: the consumer's `harness.toml` (`cli`, `token_env`), found from the project root.
- Produces: PreToolUse `Bash`: block `curl|wget|http(ie)?` to `api.apify.com`, `apify call`, any expansion of `$<token_env>`; ask on `<cli> (run|refresh)` and `nix run .#refresh`. PreToolUse `mcp__.*apify.*__(call-actor|get-dataset-items)|apify__(call-actor|get-dataset-items)` (both Claude and Grok name forms): block inside a consumer. PreToolUse `Write|Edit`: block `*.jsonl` and paths under the data/state roots.

- [ ] **Step 1: failing tests** — one per rule above, plus `test_no_harness_toml_passes_through` and `test_broken_harness_toml_fails_closed`.
- [ ] **Step 2–4:** fail → implement → pass (`bash plugins/apify-harness/tests/run.sh`).
- [ ] **Step 5:** Skills each with a "Use when …" clause; `profile-author` ends with one JSON object validated by `<cli> validate profile_review.v1 -` (add the contract to the core in this task: `schemas/profile_review.v1.json` + `cli validate`).
- [ ] **Step 6:** Land via the skills session; report "patterns followed".
