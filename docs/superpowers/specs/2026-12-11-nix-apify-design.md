# nix-apify — design (2026-12-11)

> Approved 2026-12-11. Consumer specifics live in the private consumer's own repo, never here.

## 1. Intent and why

A **deterministic, profile-driven framework for using and producing Apify Actors**, Nix-flake based,
drivable from Claude Code and Grok Build. One framework serves four purposes the operator named:

1. standalone normalized datasets (run on demand, later on a schedule);
2. a feed for a private recommendation pipeline (via a private consumer, § 9);
3. producing own Actors (build, private deploy, **Store publishing**);
4. a reusable, public core fit for client work.

**Success:** adding a new Store Actor is **one TOML profile and zero core code**; a run is
reproducible (pinned build, canonical input, recorded plan hash) and can never exceed its $ cap.

## 2. Goals / non-goals / anti-goals

| Goals | Non-goals (now) | Anti-goals (failure even if it "works") |
|---|---|---|
| Actor = declarative profile (pin, inputs, mapping, cap) | Scheduling (phase 2: Apify schedules or launchd) | A site name, fixture or real record in the public repo |
| Code-enforced spend cap, client + server side | Drive / Sheets / Neon sinks (phase 2; JSONL sink first) | An Actor run that can exceed its cap |
| Schema-drift detection vs the pinned build | Downloading media files | A profile that silently follows `latest` |
| Output normalized to a consumer-owned record contract | A web UI | Per-actor Python code to make an actor "fit" |
| Produce Actors from a template whose schemas derive from the record contract | Replacing scrape-harness | Agent-only behaviour that a hook/CLI should enforce |

## 3. Constraints (checked at the source)

- **Prior art to reuse, not duplicate:** scrape-harness (core + consumer + `kattakath/skills`
  plugin split; `nix flake init -t`; `checks.no-consumer-names` with an adult-vocabulary denylist;
  SH-0001 dual-use posture); agentic-jobseek ADR-0010 + `scripts/ats-index-call.py` (pinned
  build, projected-max formula, `maxTotalChargeUsd`).
- **nixpkgs:** `apify-cli` 1.14.0 exists; `apify call` takes `-b/--build` but has **no max-charge
  flag** (checked `apify call --help`, 2026-12-11) → it cannot enforce the cap. No Python
  `apify-client` in nixpkgs. **Call:** the core uses a thin `urllib` REST client (runs, datasets,
  actor/build metadata); third-party Python deps only from nixpkgs (`jsonschema`, `tomllib` stdlib).
  Beat: `apify-cli` (no cap flag), vendoring `apify-client` (unpinned PyPI outside Nix).
- **Server cap applies to pay-per-event (PPE) only** (Apify SDK/client docs: `maxTotalChargeUsd`
  "is used only for pay-per-event Actors"). **Call:** `run` refuses any non-PPE actor in v1;
  rental/usage-priced actors are a later, separate design (needs memory × timeout × CU projection).
- **Cost model (call):** projected max = `limit × Σ(per-item events)` + start fee, worst case
  (every item fires every per-item event, e.g. Result **and** Detail). Every PPE profile must alias
  `limit`; no limit → refusal. Detail-only fields are optional in contracts (some actors gate them
  behind paid plans).
- **Grok Build** (docs.grok.com/build, read 2026-12-11, vendor docs, not run): reads CLAUDE.md /
  AGENTS.md, `.claude/skills`, `.claude-plugin/` plugins (off until enabled), `.claude/settings.json`
  permissions and Claude-format hooks (exit 2 = deny). **Gaps:** MCP tool names are `server__tool`
  (not `mcp__server__tool`); project hooks need `/hooks-trust`. **Call:** one plugin, hook matchers
  written to match both name forms; the **CLI is the real gate** (cap, PPE-only, plan hash), so a
  harness that skips hooks still cannot overspend.
- **Secrets:** `APIFY_TOKEN` is read only by the CLI, via `secret exec` (Keychain item NAME);
  never printed, never in the repo.
- **No data in repos:** datasets, run ledger and state live under `$<PREFIX>_DATA` / `$<PREFIX>_STATE`,
  outside any git tree. Tests use synthetic fixtures only.
- **SH-0001 (2026-12-03)** killed selling a per-site data Actor. **Superseded in part on
  2026-12-11 (operator):** Store publishing is in scope for **generic** Actors. A new ADR in
  nix-apify records it; adult-domain and per-site-personal-data Actors stay unpublishable
  (the publish gate refuses them via the same denylist).

## 4. Approaches (operator picked A, 2026-12-11)

| | A. New core + plugin ✅ | B. Apify driver in scrape-harness | C. Plugin only |
|---|---|---|---|
| Why it won / lost | Actors are data (profiles); cost gate in code; production fits | Its Touch-ID crawl-approval model is built for politeness, not billing; producing Actors doesn't fit | Can't enforce caps or mapping; non-deterministic |

## 5. Architecture

```
public  kattakath/nix-apify   core (stdlib Python CLI) + schemas + flake templates
public  kattakath/skills/plugins/apify-harness   skills, hooks, agent (Claude Code + Grok Build)   (plugin keeps a Nix-agnostic name: skills stays Nix-agnostic)
private <consumer repo>                 harness.toml + actors/*.toml + records/*.json  (flake input → core)
```

### 5.1 Consumer layout (what `nix flake init -t github:kattakath/nix-apify` writes)

```
harness.toml              # schema harness.v1: cli name, env prefix, data/state env names, denylist file, sinks
actors/<slug>.toml        # schema actor-profile.v1, one per Store Actor
records/<name>.v1.json    # JSON Schema of the normalized record (consumer-owned; core ships none)
actors/<slug>.lock.json   # generated: pinned build id, input/output schema snapshot + sha256, pricing snapshot
flake.nix                 # inputs.nix-apify; apps: run, check-drift; checks: profiles valid
```

### 5.2 Actor profile (`actor-profile.v1`)

```toml
actor   = "owner/name"            # full name; id recorded in the lock
build   = "1.2.3"                 # pinned; never "latest"
record  = "item.v1"               # target contract in records/
[cost]
cap_usd_per_run = 0.50            # hard; projected max must fit, and sent as maxTotalChargeUsd
events  = { result = "Result", detail = "Detail record" }   # which pricing events scale with items
[input.defaults]                  # merged under the caller's input, then validated vs the locked input schema
withDetails = true
[input.aliases]                   # canonical knob → this actor's field (the agnostic input surface)
query = "searchQuery"
limit = "maxItems"
urls  = "startUrls"
[map]                             # record field = source path | transform pipeline
id            = "id"
duration_s    = "durationSeconds|int"
uploaded_at   = "uploadDate|iso8601"
hd            = "isHd|bool"
[map.drop]                        # fields never stored
fields = ["videoFileUrl"]
```

- **Transforms** are a small fixed set in core (`int`, `float`, `bool`, `iso8601`, `relative_ago`,
  `minutes_to_s`, `list`, `lower`, `first`, `str`, `coalesce(a|t,b)`, `concat(a,b|t)`, `const(x)`, `each(<pipeline>)`). A new transform is a core
  change with a test; a new actor is never one.
- **Canonical input knobs** (`query`, `queries`, `limit`, `urls`, `sort`, `since_days`, …) are
  declared in `harness.toml`; each profile aliases them. Unknown/unsupported knob → refusal, not
  silent drop.

### 5.3 CLI (`<cli>`; consumer names it, like scrape-harness)

| Command | Network | What it does |
|---|---|---|
| `profile add <owner/name>` | read-only API | Fetches details, writes a profile **draft** + lock (build, schemas, pricing). Draft map is proposed from output-schema field names; operator/agent completes it |
| `profile check [slug…]` | read-only | Drift: live build/input/output/pricing vs lock → exit 5 with a diff |
| `plan <slug> --in k=v…` | offline | Resolve knobs → canonical input (sorted JSON) → validate vs lock → projected max $ → `plan_hash`. Refuses over cap (exit 3) |
| `run <slug> --plan-hash H` | paid | POST run with `build` + `maxTotalChargeUsd`; waits with `waitForFinish` loops; records ledger line (plan_hash → run id, charged $) |
| `fetch <run-id>` | read-only | Pages dataset items to `$DATA/raw/<slug>/<run-id>.jsonl` |
| `normalize <run-id>` | offline | Map → **record filter** (optional, `harness.toml [filter] entry = "module:function"`, returns keep + rule ids) → validate vs record contract → `$DATA/records/<record>/<slug>.jsonl`; filtered and invalid rows go to a rejects file with rule ids / reasons. A configured filter that fails to import **fails closed** |
| `refresh <slug>` | paid | plan → run → fetch → normalize, one command |
| `ledger` / `spend` | offline | Runs and $ per actor/day/month from the ledger |
| `validate <contract> -` | offline | Schema-checks an agent's final object (as scrape-harness) |

**Determinism:** same profile + lock + knobs ⇒ same canonical input ⇒ same `plan_hash`. A second
`run` of a plan already succeeded reuses its dataset unless `--fresh`. Exit codes are a fixed table.

**Budget (operator, 2026-12-11): per-run + monthly.** `harness.toml [budget] monthly_usd`.
Before every paid run: month-to-date charged (ledger, actual `usageTotalUsd` fetched after each run)
+ projected max ≤ monthly cap, else refuse (exit 3). The ledger is append-only JSONL with a file lock.

### 5.4 Producing Actors

- `nix flake init -t github:kattakath/nix-apify#actor` → an Actor project:
  `.actor/actor.json`, `input_schema.json`, `dataset_schema.json`, `src/`, `Dockerfile`.
- **One source:** `dataset_schema.json` and the output-schema views are **generated** from the
  consumer's `records/<name>.v1.json` (`<cli> actor gen-schemas`); a flake check fails on drift.
- Local loop: `apify run` (nixpkgs `apify-cli`) against fixtures; `apify push` to the private
  account. Language: builder's call between the Python and JS SDK templates (Apify's own); the SDK
  is installed inside Apify's Docker build, not via Nix.
- **Publish gate** (`<cli> actor publish-check`): denylist scan, README/pricing present, schemas
  generated, tests green. The plugin hook asks before `apify push` and blocks a publish whose
  check failed.

### 5.5 Plugin (`kattakath/skills/plugins/apify-harness`)

| Part | Behaviour |
|---|---|
| `PreToolUse(Bash)` hook | Blocks `curl`/`http` to `api.apify.com` and direct `apify call`; asks on `<cli> run/refresh` (paid), `apify push`; blocks token expansion |
| `PreToolUse(mcp__*apify__call-actor)` hook | Blocks in a consumer project: paid runs go through the capped CLI (read-only MCP tools stay allowed for recon) |
| `PreToolUse(Write|Edit)` hook | No dataset/record files and no denylisted literals in the repo |
| Skills | `add-actor` (profile add → map → check), `refresh`, `drift`, `build-actor`, `publish-actor` — each with a "Use when …" clause |
| Agent | `profile-author`: completes a draft map from the lock's output schema; ends with a schema-checked `profile_review.v1` |
| `AGENTS.md` | generated from the consumer's CLAUDE.md by `<cli> claude-md` (one source) |

Every gate reads `harness.toml`; fails closed when it is missing or broken.

### 5.6 Nix

flake-parts, `nixfmt-tree`, treefmt (nixfmt + ruff), `nix flake check` = pytest + ruff + gitleaks +
`no-consumer-names` + profile/contract schema validation; templates `default` (consumer) and
`actor`; Cachix substituter as fleet repos. Lands under fleet rules (ci-land, push to main);
add to `fleet-repos.txt` like scrape-harness.

## 6. Testing

- Core: pytest with a **stub Apify API** (local HTTP server) and synthetic actors on
  `example.invalid` vocabulary (widgets). No test hits the network.
- Agnosticity: the example consumer carries ≥3 synthetic profiles with deliberately different
  shapes (field names, units, enum styles, id fields); one test asserts all normalize to the same
  contract.
- Plugin: stdlib tests with a synthetic consumer and stub CLI (scrape-harness pattern); routing
  evals for "add this actor", "refresh", "is it drifting".

## 6a. Token efficiency (measurable)

- The CLI prints **counts, $ and paths, never rows**; `--json` summaries ≤ 1 KB.
- In a consumer the hook blocks MCP `get-dataset-items` and `call-actor` (rows stay on disk; agents
  read with `jq` slices).
- Skills ≤ 150 lines; profiles are the only per-actor text an agent reads.

## 6b. Calls I made (operator: check these)

| Call | Why / what it beat |
|---|---|
| Repo `kattakath/nix-apify`; the first consumer is private and unnamed here | the operator's pick (2026-12-11) |
| Shared pieces (`validate`, name check, env-doctor) **reused from scrape-harness's flake `lib`/`consumerTools`** where exported; otherwise extracted in a later task, never copied | one source; copying beat on drift |
| Core ships a **baseline denylist** (as scrape-harness); consumers extend, never shrink, it | an empty consumer list can't open the publish gate |
| Produced Actors: one repo per Actor from the `actor` template; record contract arrives as a flake input from its consumer | gen-schemas needs one source |
| Sinks: JSONL first; Drive/Sheets/Neon later | smallest deterministic sink |
| The paid smoke trial (≤ $1, three actors) is **in this plan**, behind one explicit approval | the brief asks to try the actors |
| SH-0001 gets a one-line pointer to nix-apify's new ADR | the decision keeps one home |
| `kattakath/skills` work is briefed to its project session with a "patterns followed" report; the brief never names a private consumer | fleet rules + private-consumer separation |

## 7. Left to the builder

Package layout inside `src/`; transform implementation; exit-code numbering (fixed table, documented);
`waitForFinish` loop timing; which Actor SDK template; CLI help generation (`docs/cli.md`, generated).

## 8. Weakest assumption

Profiles + a fixed transform set cover real Actors without per-actor code. § 9's three actors are the
test: if any needs code, the transform set grows (core change, tested), never an actor-specific branch.


## Amendments from the build (2026-12-11)

The build and its final review changed these points. Where a section above and this table disagree,
this table wins. The implementation plan is left as written: it is the record of the original argument.

| Section | Was | Now | Ruling |
|---|---|---|---|
| §3 cost model, §5.3 budget | month-to-date + projected max ≤ monthly cap | month-to-date + **per-run cap** ≤ monthly cap; a run with no actual charge yet (open run, open intent, `finished` without a charge) counts at its cap. The server enforces the cap, not the projection, and charges outside the profile (one-time or unlisted events) can exceed the projection up to the cap. The projection still has to fit the per-run cap | R39 |
| §3 cost model | tiered event prices refused | tiered prices accepted: the user's tier when the Actor reports one listed for the event, else the highest tier price; the lock records the tier used (`price_tier`: a tier, `MAX` or `FLAT`) | R38 |
| §3, §5.2 build pin | the profile must not name `latest` | the profile `build` and the lock `build_number` must be a build number `N.N` or `N.N.N`; every tag is refused (exit 2) | R40 |
| §3 PPE only | non-PPE refused (exit 4) | also refused with exit 4: `isPPEPlatformUsagePaidByUser` other than absent or `false`, because platform compute has no term in the projection. The lock records `minimal_max_total_charge_usd` (nullable); a per-run cap below the Actor's minimum is refused with exit 3 at plan time and at the live re-check | R40 |
| §3 PPE only, §5.3 `run` | non-PPE → exit 4 | a lock that is not PPE still exits 4; a **live** Actor that is no longer PPE at run time exits 5, as drift from its lock. The live re-check also refuses (5) when the Actor fetched by name has a different id from `lock.actor_id`; `profile check` reports that as `actor_id` drift | R29, R40 |
| §3 cost model | no `limit` alias → exit 3 | a profile without a `limit` alias fails to load (exit 2); a plan with no limit value from the knob, profile default or schema default exits 3 | R21 |
| §5.1 consumer flake | apps `run` and `check-drift` | `apps.<cli>` (the CLI under the consumer's name) and `apps.refresh`; drift is `<cli> profile check`; checks `profiles-valid`, `cli-spec-drift`, `agents-md-drift` | consumer app names |
| §5.3 `run` order | monthly check, then price check, then reuse | reuse first (a free reuse is never refused by a full month), then under one lock: reuse again, monthly check, live price check, write-ahead intent, start | R27 |
| §5.3 ledger | `started` and `finished` lines; CLI `ledger`, `spend` | also `starting` (write-ahead intent before the POST) and `cancelled` (the POST provably created no run); `ledger reconcile` closes finished open runs and `ledger resolve` settles an intent whose outcome is unknown | R30 |
| §5.3 normalize | `records/<record>/<slug>.jsonl` | `records/<record>/<slug>/<run-id>.jsonl`, rejects likewise: per-run outputs make normalize idempotent | R17 |
| §5.3 CLI table | the commands listed there | also `profile validate` (offline), `cli spec` (renders `docs/cli.md`) and `claude-md` (writes `AGENTS.md`) | R35 |
| §3 secrets | the token is read only via `secret exec` | the CLI reads the token from the environment variable `harness.toml` names (default `APIFY_TOKEN`); `secret exec` is one optional way to set it, used by `apps.refresh` | wording |
| §8 weakest assumption | profiles + a fixed transform set cover real Actors | still the bet. Known gap from the example consumer: a value that must become a boolean by equality (for example a quality label to a flag) needs a source field already shaped as 1/0; there is no `eq(x)` transform yet | wording |
| §5.2 transforms (2026-12-11, from consumer feedback) | no way to turn a numeric id into the string a contract requires | `str`: an int or float becomes a plain decimal string, never an exponent (`3` → `"3"`, `2.5` → `"2.5"`, `1e-7` → `"0.0000001"`, an integral float `3.0` → `"3"`); a string passes through; a bool becomes `"true"`/`"false"`; null stays null; NaN, an infinity, a list or an object rejects the row (`transform:<field>`) | consumer feedback |
| §5.2 map specs (2026-12-11, from consumer feedback) | `coalesce(a,b)` takes bare paths only | each `coalesce` arm is a full spec (a path, a nested `coalesce`, `const(x)`, each with its own transforms), e.g. `coalesce(madeIso\|iso8601, madeAgo\|relative_ago)`: the value is the first arm whose whole pipeline yields non-null. Arms split on commas outside nested parentheses, and parentheses nest, so a `const(...)` literal cannot contain an unbalanced parenthesis. A transform error inside an arm rejects the row; it does not fall through to the next arm. Profile load validates every arm's transforms, and the drop denylist checks every arm's source paths | consumer feedback |
| §5.2 map specs, §5.3 `fetch` / `normalize` (2026-12-11, from consumer feedback) | a map reads only the raw item; `relative_ago` counts back from the wall clock, so re-normalizing the same raw later gives different dates | a map may also read the run: `@run.observed_at` (the run's `finishedAt`, UTC `YYYY-MM-DDTHH:MM:SSZ`), `@run.id`, `@actor.slug` (the profile slug), as a whole spec or a `coalesce` arm, with transforms after. Any other source starting with `@` is refused at load (exit 2): the `@run.*`/`@actor.*` names are reserved, so a raw key that starts with `@` is not mappable. `relative_ago` counts back from `@run.observed_at`, never the wall clock. `fetch` always re-reads the run object (even when the ledger line is closed) and refuses (exit 1, no raw file or sidecar written; an open ledger line is still closed first) a run with no readable zoned `finishedAt`; after the rows it writes `$DATA/raw/<slug>/<run-id>.run.json` (`id`, `finished_at`, `act_id`, `build_number`) atomically. `normalize` reads that sidecar, never the network: missing or unusable (another run's id, a `finished_at` not in the canonical form) is exit 2 "re-fetch <run-id>". The same raw + sidecar give byte-identical records and rejects at any wall-clock time. Raw files fetched before this change have no sidecar and need a re-fetch (impossible once Apify's dataset retention has expired) | consumer feedback |
| §5.1 consumer flake, §5.6 Nix (2026-12-11, from consumer feedback) | a `[filter] entry` module can import only the CLI's own Python closure | `lib.mkConsumer` takes `filterPythonPackages ? (ps: [ ])`, picked from the CLI's own Python package set; those packages join the CLI's environment (nixpkgs `overridePythonAttrs`, pytest not re-run on the already-tested source). Empty by default, so the CLI is then the core package unchanged. `checks.filter-python-packages` proves a filter importing `pyyaml` runs through the wrapped CLI and that the same filter fails closed (exit 7) through the default | consumer feedback |
| §5.3 `plan`, `run`, `refresh` (2026-12-11, from consumer feedback) | the record filter loads only inside `normalize`, so a filter that cannot load is found after the run was paid for | when `harness.toml [filter] entry` is set, `plan`, `run` and `refresh` load it first (`filter.preflight_filter`, the same loader and `python_path` handling `normalize` uses), before any request, the ledger lock, the `starting` line or a plan file. A load failure exits 7 with nothing paid, no ledger line of any kind and (for `plan`) no plan file; `run --plan-hash` refuses a plan whose filter broke after planning. No filter configured: unchanged. Only loading is checked, not a call, so a filter that raises on a row still fails at `normalize` | consumer feedback |
| §5.2 map specs (2026-12-11, from consumer feedback) | transforms act on a whole value; a list field cannot have its items converted (`categories` as numbers, `tags` to lower case) | `each(<pipeline>)` is a chain step that applies an inner pipeline (value transforms chained with `\|`, e.g. `ids\|each(int\|str)`) to every item of a list. Null in gives null out; a non-list input rejects the row; an item that is null stays null and skips the inner transforms (the chain rule for null); any failing item rejects the whole row as `transform:<field>`. `each` is a call form in `CALLS` but, unlike `coalesce` and `const`, it takes a value, so it is valid only after a pipe: `each(str)` as a whole spec (or `coalesce` arm) has no source and is refused at load (exit 2), and `coalesce`/`const` are refused as steps. The inner pipeline is validated at load like any chain (unknown inner transform: exit 2). `each` nests (`each(each(str))` on `[[1],[2]]` gives `[["1"],["2"]]`); `@run.*` and `relative_ago` work inside | consumer feedback |
| §3 cost model, §5.3 ledger (2026-12-11, from consumer feedback) | a `finished` line's charge is final; `ledger reconcile` touches only open runs | Apify can report `usageTotalUsd` 0 at the end of a run whose `chargedEventCounts` already show charged events, and the charge lands later; a non-zero preliminary figure can also be too low. The `starting`/`started` lines now record the prices the run was projected with (`start_fee_usd`, `event_prices`, `price_tier`, from the lock; absent on older lines). `finished` records `charged_event_counts`, left out when the run object has none or ANY entry is unreadable. One rule (`ledger.charge_unsettled`, used by month-to-date, the post-run polls, reconcile and the summaries): a charge is **unsettled** when it is null, or has no recorded counts, or `charged_usd + 1e-9 <` the **floor** `start_fee_usd + Σ count × event_prices[event]` (an event with no price adds 0; a start event is already the start fee). Under a `MAX`-tier lock the event prices are the worst tier's, not the user's, so they add 0 (the floor is the start fee) and a run that charged any event must cost strictly more than the start fee; `FLAT` and named-tier locks keep the full floor. Under any tier, a counted (non-start) event the lock does not price adds 0 to the floor, so the charge must then be strictly above the floor. A line without prices uses today's lock for its slug (prices and tier); with no readable lock, only a $0 charge is unsettled. Migration: `finished` lines written before this change have no counts, so they count at the cap until one `ledger reconcile` in the current month settles them; earlier months are not re-read, so their `ledger`/`spend` totals stay at the cap (display only; the monthly check reads the current month). An unsettled run counts at its per-run cap in month-to-date, `ledger` and `spend`, like an open run (R39). After the terminal status `run` (and `fetch`/`reconcile` when they close a run) re-reads once after the settle delay and, while the charge is unsettled under this rule, up to 3 more times at the same interval; still unsettled, `finished` is written anyway. New line `settled` {`run_id`, `charged_usd`, `charged_event_counts` (optional)}. While a run's latest charge line (its last `settled`, else `finished`) is unsettled it counts at the cap; otherwise it counts at the **highest** settled figure across its `finished` and `settled` lines, so a stale, lower re-read from a concurrent reconcile never lowers it, and `settle` never appends a figure below that highest one. `ledger reconcile` also re-reads every closed run whose `started` line is in the current UTC month (one GET each, no other month) and, under the ledger lock, appends `settled` only when the live charge or counts differ from the latest recorded. A run the API shows as not terminal again (for example resurrected) gets a `settled` line with a null charge, so it counts at its cap. A terminal run with no charge figure, or one the API no longer has (HTTP 404), records nothing; any other API error fails the command. It reports runs checked / settled / still unsettled. The `run`, `refresh` and `fetch` summaries never show an unsettled charge as a figure: the text says `unsettled (counted at cap <cap, 5 decimals>)` and `--json` has `"charged_usd": null, "unsettled": true` (`unsettled` is always present) | consumer feedback |
| §5.3 `normalize`, harness.toml `[filter]` (2026-12-11, from consumer feedback) | a row reaches the filter whatever its metadata; `[filter]` requires `entry` | optional safety-metadata **hold**: `[filter] require_any = ["<record field>", ...]` (non-empty, unique) and `require_rule = "<rule id>"`, each required by the other (harness schema `dependentRequired` both ways, and the `Harness` constructor). `[filter]` now needs `entry` or `require_any`; `python_path` needs `entry`. After mapping (and `drop`), before the filter, a record whose every listed field is null, `""`, `[]` or `{}` (0 and false are values) is rejected exactly like a filter rejection: reason `filter`, `rules: [require_rule]`, and the filter is not called for it. A transform failure still rejects first. Works with or without `entry`; unset, behaviour is unchanged. A listed field that is not a key of the profile's `[map]` exits 2 naming it in the one preflight (`filter.preflight`: filter load, then this check) that `plan`, `run` and `refresh` run before any request, ledger line or plan file and `normalize` runs before any output, and in `profile validate` | consumer feedback |
| §5.2 map specs (2026-12-11, from consumer feedback) | values from several sources can only be chosen (`coalesce`: the first arm that is not null, so `[]` and `""` count as values and end the search; unchanged), never combined | `concat(a, b, ...)` is a head call form in `CALLS` like `coalesce` (refused after a pipe): each arm is a full pipeline, parsed the same nesting-aware way (paths, `@run.*`/`@actor.*`, `const(x)`, nested `coalesce`/`concat`, `each(...)` steps). The arms' results are joined in arm order: a list contributes its items, any other non-null value (a scalar, `""`, a dict) itself, null and `[]` contribute nothing. Duplicates are dropped, first occurrence wins, compared as canonical JSON (dicts and lists by value; `1`, `1.0` and `true` stay distinct). No item at all gives null. A transform error in any arm rejects the row. Profile load validates every arm's transforms and the `[map.drop]` denylist checks every arm's source paths | consumer feedback |
| §3 PPE only, §3 cost model, §5.3 `run`, ledger (2026-12-11, Plan 2 Task 1) | every Actor must be pay-per-event (exit 4) | a second pricing mode for the operator's **own** Actors only. A profile with `[cost] mode = "compute"` declares `memory_mbytes` (an Apify size, 128..32768, a power of 2) and `timeout_secs`, no `events`, and no required `limit` alias (the timeout bounds cost, not items; a `limit` knob still applies when aliased). `harness.toml [budget] compute_unit_usd` declares the $/CU (R-P2-1 stands: operator-declared; Apify's monthly usage endpoint `GET /v2/users/me/usage/monthly`, `ACTOR_COMPUTE_UNITS.baseUnitPriceUsd`, reports it only optionally and only for a month with usage, so a warn-only cross-check against it is future work); a compute profile without it exits 2 at `profile add` and before a run. `profile add --mode compute <owner/name>` needs the Actor's `userId` to equal `GET /users/me` `id` (fail closed on a missing id; exit 4, nothing written) and refuses a PPE Actor (4). It writes a lock with `pricing_model = "COMPUTE"`, `compute_unit_usd`, `owner_user_id`, `events = {}`, `start_fee_usd = 0`, `minimal_max_total_charge_usd = null`, and a draft with memory from the Actor's default run options (else 1024), timeout 300 and the cap = the projection rounded up to the cent. Projection = `ceil5(memory_mbytes × timeout_secs × lock compute_unit_usd / (1024 × 3600))`; the plan carries memory and timeout and its hash binds them (a PPE plan hashes as before, and its plan file leaves the unset compute fields out, so its bytes are unchanged). A compute run sends `build`, `memory` and `timeout` and never `maxTotalChargeUsd` (`start_run` refuses any request without exactly one complete cap, and a size that is not bounded: memory outside Apify's sizes, a timeout that is not an int ≥ 1). Before the `starting` line the run re-checks: the plan's size is bounded (2) and its projection at the lock's $/CU fits the plan's per-run cap (3), so a hand-built plan cannot pass the month at one figure and run longer; harness $/CU present (2), same Actor id (5), the token's user owns it (4), the owner is still the lock's (5), the Actor did not become PPE (5, re-lock), the harness $/CU is not above the lock's (5). Its `starting`/`started` lines carry `pricing_model = "COMPUTE"`, `memory_mbytes`, `timeout_secs`, `compute_unit_usd` instead of PPE prices, and `ledger resolve` copies them. The settled rule dispatches on that mode: a compute charge is unsettled while it is null or ≤ 0. Operator decision (2026-12-11, review E1), superseding "settled when the charge is > 0" for the totals: a compute run has no floor to catch a low preliminary figure, so it **always** counts in month-to-date, `ledger` and `spend` at max(`cap_usd`, highest settled charge), settled or not; reconcile still records the real figure (max rule, never clamped). The monthly check (MTD + per-run cap ≤ `monthly_usd`) is unchanged. `profile check` on a compute lock reports `pricing_model` (now PPE), `owner_user_id` and `compute_unit_usd` (the harness value differs from or lacks the locked one) drift. Weakest assumption: no server-side $ cap binds a compute run and `usageTotalUsd` includes storage, proxy and transfer, so a settled compute charge can exceed `cap_usd_per_run`; the ledger records the real figure. The only spend bound Apify itself enforces on compute is the account's `maxMonthlyUsageUsd` (`PUT /v2/users/me/limits`); child runs an Actor starts via `Actor.call`/`start` outlive the parent's timeout and are not ledgered, so a compute Actor run through nix-apify must not start child runs | R-P2-1, R-P2-2, review E1/E2 |
| §5.3 CLI (2026-12-11, Plan 2 Task 2) | no producer commands | `actor gen-schemas [--root PATH] [--check]` writes `.actor/dataset_schema.json` (Apify `actorSpecification` 1: `fields` = the record contract minus `$schema`/`$id`; one `overview` table view over the top-level properties, a column format from each property's type). Deterministic; `--check` writes nothing and exits 1 listing drifted files. Reads `[contract] name` from `actor.toml` (Task 3 replaces the read with the schema-validated manifest). The example's raw field `link` became `href` so core may name Apify's `link` display format | Plan 2 Task 2 |
| §5.3 `normalize` (2026-12-11, from consumer feedback) | every normalize passes the `[filter]` hook and the `require_any` hold; a consumer cannot inspect what the gate rejects | `normalize --no-filter <run-id>` skips the `[filter]` hook (no import, no call, and no filter preflight, so a broken `[filter] entry` does not block it) and the `require_any` hold. Map, `drop`, transforms and contract validation still apply, and `upstream_error`, `transform:<field>` and `schema:<pointer>` rows are still rejected. Output goes to a distinct path so ungated rows are never mistaken for gated ones: records to `$DATA/records-unfiltered/<record>/<slug>/<run-id>.jsonl`, rejects to `$DATA/rejects-unfiltered/...` (same atomic write order, rejects then records). It never writes or touches `records/` or `rejects/`. Text output begins with a line `UNFILTERED`; `--json` (new on `normalize`) adds `"unfiltered": true`. Exit codes unchanged. One code path: a `filtered` parameter on `normalize`/`normalize_run`. `refresh` has no such option. **This bypasses the consumer's safety hook by design**, so an agent plugin should ask the user before running it | consumer feedback |
| §5.3 CLI, §3 secrets (2026-12-11, Plan 2 Task 3) | no push gate | `actor push-check [--root PATH] [--json]` (exit 2 lists problems; `.actor/actor.json` valid, input schema shape, draft-07-only contract keywords by JSON pointer, schema drift, adult-vocabulary and `apify_api_` token-shaped strings in tracked text files as `file:line` only, untracked-not-ignored files refused because `apify push` would upload them unscanned, `python -m pytest -q` green) and `actor push` (push-check, then `secret exec APIFY_TOKEN=<item> -- apify push`, the item NAME from `actor.toml [secrets] apify_token_item`; a failed check exits 2 and starts nothing). `actor.toml` is validated by `schemas/actor-manifest.v1.json` (`load_manifest`; only `[contract] name` is required). The denylist is read from `NIX_APIFY_ADULT_VOCAB`, exported by the flake wrapper from scrape-harness `lib.adultVocab`; unset or empty fails closed. | `secret exec` refuses a bare item that has no env binding (checked in its source), so the argv binds the item name to `APIFY_TOKEN`; the token value never touches nix-apify. |
| §5.3 CLI, Plan 2 spec §5.4 (2026-12-11, Plan 2 Task 4) | no Store gate | `actor publish-check [--root PATH] [--json]`: push-check's problems plus the Store rules, offline (the "read-only API" part of the Plan 2 spec row is not built; nothing here calls the network). Rules: README (path from `.actor/actor.json` `readme`, else `README.md`; fenced code ignored) has each of `## What it does`, `## Input`, `## Output`, `## Pricing`, `## Limits`, `## Legal` exactly once, case-sensitive; `[publish] intent = "store"`; `[publish] generic = true` and `target_sites = []`; `[pricing] enabled = true` and `.actor/pay_per_event.json` (Apify's map `{eventName: {eventTitle, eventDescription, eventPriceUsd}}`, or a list of such objects each with `eventName`) has at least one event and every `eventPriceUsd` a number above 0 (tiered pricing is not read: it fails as unpriced); no contract property name at any depth equal to, or joined by `_` to, a term of `actor.PERSONAL_DATA_TERMS` (a starting set: email, phone, address, birth, first_name, last_name, full_name, ssn, passport; names normalised first: `-` `.` space as `_`, acronym-aware camelCase split, case folded, trailing digits and a plural `s` / `es` dropped, `_` ignored for an exact match, so `e.mail` and `SSNValue` match; `birth` also matches as a prefix, so `birthday` is refused as a birth date), reported by JSON pointer. `schemas/actor-manifest.v1.json` gains `[publish] generic` (bool, default false) and `target_sites` (string array, default `[]`), so existing manifests stay valid. `--json` prints `{ok, count, problems}` capped at 1 KB (each problem cut to 120 characters; `count` is the full total) | Plan 2 Task 4 |
| §5.3 CLI (2026-12-11, profiles.v1) | no way to hand every profile and lock to an outside program | `profiles export [--out PATH] [--allow-dirty]` writes ONE `profiles.v1` JSON document (`schemas/profiles.v1.json`, shipped in the wheel) for an external consumer's interpreter: `version`, `source_commit` (the consumer's full git HEAD), `record_schema` (the one record contract every profile uses; mixed contracts exit 2 naming the slugs) and `profiles`: per slug `actor`, `build`, `record`, `cost`, `input` (`defaults`, `aliases`), `map` (the lines verbatim; each already parsed by `transforms.parse_spec`) and `drop`. `cost` is read as plan and cost read it: `cap_usd_per_run` from the profile; `price_tier`, `start_usd` and each `[cost] events` label's `{title: the Apify event name, price_usd}` from the lock, so `limit x sum(price_usd) + start_usd` equals `cost.projected_max`. A compute profile (lock pricing model COMPUTE) exports `price_tier` `COMPUTE`, `start_usd` 0 and `events` `{}`: it has no per-event price, and its cap is the bound. The document is validated against the schema before it is written (exit 2, JSON pointer and keyword only, never a value), is deterministic (sorted keys, indent 2, trailing newline), is written atomically, and defaults to stdout. Uncommitted changes (tracked or untracked) under `actors/`, `records/` or `harness.toml`, or a root that is not a git repository, exit 2 (`--allow-dirty` lifts the first); git runs with `-C <consumer root>`, so a consumer in a subdirectory of a repository works. An invalid profile exits as `profile validate` does: 2, or 4/5. Numbers are JSON floats (`5e-05` is possible): a consumer must parse numbers, not match their text. `transforms.py`'s map grammar is a `profiles.v1` compatibility surface: a grammar change is a compatibility event for external interpreters. | an outside interpreter needs the cost and map data without running the harness; one document with one pinned commit keeps it from reading a half-edited tree. |
| §5.1 consumer flake, Plan 2 spec §5.2 (2026-12-11, Plan 2 Task 5) | no Actor template | `templates.actor` (`nix flake init -t github:kattakath/nix-apify#actor`). Flake input `apify-actor-templates` = `github:apify/actor-templates/a54e6087056a6b4cb058484d172b3d3fe60c58a4` (`flake = false`, HEAD on 2026-12-11; a bump is a reviewed PR). `templates/actor/UPSTREAM` accounts for every file of upstream `templates/python-start`: a plain line is vendored byte-equal (`.actor/actor.json`, `input_schema.json`, `output_schema.json`, `.dockerignore`, `Dockerfile`, `my_actor/*`, `requirements.txt`); `+.gitignore` is upstream's bytes plus an appended data-refusal block; `-` lines are replaced by ours: `.actor/dataset_schema.json` (generated from the contract), `AGENTS.md` and `CLAUDE.md` (mkConsumer's `agents-md-drift` renders AGENTS.md from CLAUDE.md; upstream's tells agents to run a raw `apify push`), `README.md` (the publish-check sections). `checks.actor-template-upstream-drift` (`nix/upstream-check.py`) fails on a differing or missing vendored file, a `+` file not starting with upstream's bytes, an unaccounted upstream file, a listed path upstream lacks, or a `NOTICE` or `CLAUDE.md` that does not name the pinned rev, and proves itself red on a copy with one vendored file edited; `treefmt.nix` excludes the vendored paths, read from `UPSTREAM`. Upstream's layout is a `my_actor/` package, not `src/`, so the overlay is `my_actor/extract.py` (SDK-free, stdlib) and `my_actor/charge.py` (`async def charge(event: str, count: int = 1) -> None`: `Actor.charge` is awaited; a no-op unless `actor.toml [pricing] enabled = true`, the SDK imported only then); the vendored `main.py` does not call them. Upstream ships no LICENSE file (its `package.json` declares ISC); `templates/actor/NOTICE` records that. `lib.mkConsumer` gains `actor ? false` (adds `checks.actor`: in a fresh git work tree of the consumer's tracked files, `actor gen-schemas --check` and `actor push-check` with pytest really run, then red on a drifted schema and on an untracked file; and `packages.test-python`) and `testPythonPackages ? (ps: [ ])`. `actor push-check` runs the tests with `$NIX_APIFY_TEST_PYTHON` when set, else `python`: the CLI's Python wrapper puts its own bare interpreter first on `PATH`, so a plain `python` there never had pytest; mkConsumer sets it in `apps.<cli>` and the check. Core checks: `actor-template-check` (= the template's `checks.actor`; the sandbox copies `templates/actor`, which is what `flake init` copies; a nested `nix flake init` is not run in the sandbox, it is proved outside it), `actor-template-wiring` (template-wiring, now one function for both templates) and the template's mkConsumer checks and apps (`actor-template-*`) | Plan 2 Task 5 |
| Plan 2 Task 5 row above (2026-12-11, Task 5 review) | vendored `my_actor/main.py` (its own bs4 extractor; calls neither `extract` nor `charge`); push-check passes when pytest exits 0; `actor push` accepts the template's name | `-my_actor/main.py`: ours calls `extract(response.text)`, pushes each record and `await charge("item-extracted")` per record (the one extractor; `tests/test_main.py` drives `main()` with stand-in SDK and client and asserts it pushes exactly `extract()`'s records). push-check runs `<python> -m pytest -q --junitxml=<temp dir outside the root>` and refuses a green run with no passed test (all skipped, none collected, or no report). `actor push` and `actor publish-check` (not push-check, so a fresh `flake init` stays green) refuse `.actor/actor.json` `name` equal to its `meta.templateId` or `python-start`, and a `meta.generatedBy` starting `<FILL-IN`. `+` in UPSTREAM is allowed for `.gitignore` only and its appended part may not hold a `!` line; the drift check proves red in the sandbox for an edited vendored file, a changed `.gitignore` prefix, an appended `!` line, an unlisted file and a `+` on another path; `checks.actor` also proves red on a failing test. `NOTICE` carries the ISC permission text, attributed to the `license` field of apify/actor-templates `package.json` at the rev (no copyright holder is named: upstream gives none). `secret` is not a Nix package: `actor push` needs it on the host PATH (`apify` is on the CLI wrapper's PATH already) | Task 5 review I1-I3, M1-M6 |
| §3 PPE only, Plan 2 Task 1 row above (2026-12-21, Plan 2 final review I1) | compute mode refuses an Actor whose pricing is pay-per-event (`profile add` exit 4; a live switch to PPE exit 5, `profile check` reports `pricing_model`); PPE mode never asks who owns the Actor | **an Actor you own runs in compute mode ALWAYS**, whatever its pricing model: compute mode accepts an owned PPE-priced Actor (no PPE refusal in `profile add --mode compute`, the live re-check or `profile check`). PPE mode refuses an Actor the token's user owns (exit 4, `<name>: your own Actor: use profile add --mode compute`), checked via `GET /users/me` at `profile add` (before the build is read) and before every PPE run (after the identity check, before the price check and any POST). The PPE owner check fails closed: an unreadable `userId` or token user id also exits 4 | operator ruling 2026-12-21 |
| Plan 2 Task 3 row above, Plan 2 spec §5.5 `actor push` (2026-12-21, Plan 2 final review I2) | `actor push` runs push-check only (plus the unrenamed check) | with `actor.toml [publish] intent = "store"`, `actor push` also requires publish-check's Store rules (README sections, `generic = true`, no target sites, pricing enabled with every event priced, no personal-data field names; one helper shared with publish-check): any problem exits 2 and `apify` is never started. A push builds the `latest` tag, which is what Store users run once the Actor is listed | final review I2 |
| profiles.v1 row above (2026-12-21, Plan 2 final review I3) | a COMPUTE profile exports `price_tier: COMPUTE`, `start_usd: 0`, `events: {}` and nothing else, so an interpreter projects $0 and cannot send the run's bound | `cost` also carries `memory_mbytes` and `timeout_secs` (from the profile) and `compute_unit_usd` (from the lock), required by an `if price_tier == COMPUTE / then` in `schemas/profiles.v1.json` and refused otherwise; together they reproduce `cost.projected_max` (memory GB x timeout h x $/CU, rounded up at 5 dp). A `profiles.v1` compatibility event, recorded in the CHANGELOG | final review I3 |
| Plan 2 Task 5 rows above (2026-12-21, Plan 2 final review I4) | the template fetches with `follow_redirects=True` (no per-hop address check, no body, time or content-type bound) and `charge()` returns None, so `main()` keeps charging past the run's limit | the first Actor's fixes back-ported: `my_actor/fetch.py` (SDK-free, `httpx2` as vendored `requirements.txt` already lists): redirects followed by hand (at most 5 hops), every hop http(s) and resolving only to global addresses before it is requested, each request inside a 60 s deadline, a body over 5 MB refused, only HTML read; `charge()` returns the SDK's ChargeResult and `main()` stops at `event_charge_limit_reached`. robots.txt and a rate ceiling are not back-ported (the template fetches one URL). Offline tests via `httpx2.MockTransport`; `testPythonPackages = ps: [ ps.httpx2 ]` in the template flake and the core's `actorTemplate` | final review I4 |
| §5.2 profile, Plan 2 spec §5.2 manifest (2026-12-21, Plan 2 final review parked Minor) | a profile's `record` is any non-empty string; the manifest's `[contract] name` refuses only control characters, separators and a leading dot | both must match `^[A-Za-z0-9][A-Za-z0-9._-]*$` (one `RECORD_RE`, fullmatched in code so a trailing newline is refused, and pinned equal to both schemas' `pattern` by a test), since the name becomes a path part (`records/<record>.json`, `<data root>/records/<record>/<slug>/`); exit 2 otherwise | final review (parked Minor) |
| §3 cost model, §5.3 ledger, B1 row above (2026-12-21, consumer incident) | a charge is settled once it covers its own counts at the projection prices, judged on the post-run re-read | a figure counts only once **confirmed**: two terminal reads at least one settle delay (`SETTLE_S`, 10 s) apart agree on `usageTotalUsd` and `chargedEventCounts`, and `accountedChargedEventCounts` (pay-per-event only; "charges that have already been accounted for billing", docs.apify.com/api/v2/actor-run-get) covers every charged event (a missing event counts as 0; no map at all: agreement alone). Apify exposes no final-usage flag; its docs say `usageTotalUsd` "can still change after the run finishes, while Apify accounts for the last charged events" (docs.apify.com/integrations/whitelabel). The B1 floor rule still applies on top. `finished`/`settled` lines record `confirmed` (bool); false or absent is unsettled, so pre-fix lines count at the cap until one `ledger reconcile` in the current month confirms them (earlier months: display only). `run`/`fetch` poll until confirmed and settled (at most `1 + SETTLE_POLLS` re-reads). `ledger reconcile` confirms a run whose live figure matches a recorded line at least one delay old; a moved or too-recent figure is read once more after ONE shared delay and confirmed when both reads agree; `Ledger.settle` appends an equal figure only when it upgrades an unconfirmed line. Weakest assumption: that `accountedChargedEventCounts` covering the counts means the total has landed (inferred from the two docs, not stated); runs that do not report the map rely on agreement alone | consumer incident ($0.011 recorded, $0.014 settled) |
| §5.2 lock (2026-12-21, operator decision) | `actor-lock.v1` stores the build's full input schema, prose included (titles, descriptions, examples, prefills, enum titles, text defaults), and those can name real people | `actor-lock.v2`: required `lock_version: 2`; `input_schema` keeps only its validation core (`schema_scrub.scrub_schema`, an ALLOWLIST of JSON Schema validation keywords with their subschemas, field names kept, and a `default` only when it is a number or a boolean, as the limit's schema default is the only one the core reads). `jsonschema` ignores unknown keywords, so the kept schema accepts and rejects what the full one did (a test over 19 inputs); a local `$ref`/`$dynamicRef` keeps its target at the same pointer (scrubbed, chains followed) when the allowlist would drop it, and a reference to a non-schema is refused, exit 2, naming the reference's pointer. `input_schema_sha256` stays the hash of the FULL upstream schema as fetched, so `profile check` drift is unchanged. `profile add` writes v2. `load_lock` refuses a v1 lock, or a v2 lock whose `input_schema` is not already its own scrub, with exit 2 naming `profile check --rewrite-lock <slug>`, which migrates OFFLINE (before the token is read): scrub, set the version, keep every other field; idempotent; atomic. Validation strings stay verbatim (`enum`/`const` values, `pattern`, `format`, `$id`/`$ref`/`$anchor`, field names): a consumer scans its rewritten locks for them before committing. Not a `profiles.v1` or map-grammar change: `profiles export` never reads `input_schema`, and a test shows its output byte-identical across the migration. Rollback is one-way: an older core refuses a v2 lock (exit 2) | operator decision 2026-12-21 |
