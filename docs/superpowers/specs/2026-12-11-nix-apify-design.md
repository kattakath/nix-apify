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
  `minutes_to_s`, `list`, `lower`, `first`, `coalesce(a,b)`, `const(x)`). A new transform is a core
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

