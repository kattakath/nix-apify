# nix-apify

[![ci: build status on main](https://github.com/kattakath/nix-apify/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/kattakath/nix-apify/actions/workflows/ci.yml)
[![license: from the repository's LICENSE file](https://img.shields.io/github/license/kattakath/nix-apify)](LICENSE)
[![built with Nix](https://img.shields.io/badge/built%20with-Nix-5277C3?logo=nixos&logoColor=white)](https://nixos.org)

Run pay-per-event [Apify](https://apify.com) Actors from TOML profiles, under hard dollar caps, and
normalize what they return to a record contract **you** own.

A stdlib-first Python CLI, packaged as a Nix flake. A consumer repository holds only config
(`harness.toml`, one TOML profile per Actor, its record contracts); the flake gives it a CLI under its
own name, plus checks that keep the profiles and the generated docs honest.

## Background

Store Actors on Apify are cheap and capable, but each one returns its own shape: a different id field,
seconds here and minutes there, ISO dates or "3 days ago". Paid runs can also overspend quietly when
nobody pins a build or a cap. nix-apify keeps both problems out of the consumer's code:

- **Hard caps.** Every paid run pins the Actor build and sends its per-run cap as
  `maxTotalChargeUsd`. The projected worst case must fit that cap, **and** the month-to-date total
  plus the full per-run cap must fit `harness.toml [budget] monthly_usd`, or the run is refused
  (exit 3) before any spend. A run counts at its cap until its actual charge is known and settled:
  a charge below the start fee plus its own charged events at the locked prices (the start fee alone,
  exceeded, for a `MAX`-tier lock) is preliminary, and `ledger reconcile` re-reads this month's runs
  to record the charge once it lands. A run that charged nothing (every count 0 or no counts, start
  event included, and a $0 charge: e.g. it failed on its input) settles at $0 once confirmed. A figure is never trusted from one read: it is **confirmed** only
  when two terminal reads at least a settle delay apart agree and Apify has accounted every charged event
  (`accountedChargedEventCounts` covers `chargedEventCounts`, when reported); until then the run counts
  at its cap. Ledger lines written before either rule (no charged event counts, or no `confirmed`)
  count at the cap until one `ledger reconcile` in the current month confirms them.
- **Optional weekly cap.** `harness.toml [budget] weekly_usd` applies the same rule per ISO-8601 week
  in UTC (Monday 00:00Z to Sunday 23:59:59Z; 2027-01-01 falls in 2026-W53). The week's spent/committed
  total plus the full per-run cap (and a pipeline's reserved enrich cap) must fit, or the run is refused
  (exit 3) before any start request, `--fresh` and a different plan included. It is checked beside the
  monthly cap under the same ledger lock and counts runs the same way: at the cap until settled, $0
  once confirmed at $0. A free reuse of a finished run is never refused. Absent: no weekly check.
- **Pay-per-event only (for other people's Actors).** Any other pricing model, or platform usage billed to the user, is refused
  (exit 4). So is an Actor the token's user owns (exit 4, `use profile add --mode compute`), checked via
  `GET /users/me` at `profile add` and before every pay-per-event run: your own Actor runs in compute mode
  always. A lock (`actor-lock.v2`) records the pinned build number (never a tag such as `latest`), the
  Actor's id, prices and minimum charge cap, the hash of each upstream schema, and only the validation
  core of the input schema (no upstream titles, descriptions, examples or prefills, which can name
  people; migrate a v1 lock with `profile check --rewrite-lock`); `profile check` reports drift (exit 5), and every paid run
  re-checks the live Actor's id and prices before it starts.
- **Your own Actors: a compute cap.** A run of an Actor the token's user owns is billed as compute,
  where `maxTotalChargeUsd` does not bind, so it takes compute mode whatever its pricing model (pay-per-event
  included). `profile add --mode compute <owner/name>` locks it (owner
  checked via `GET /users/me`, else exit 4) at `harness.toml [budget] compute_unit_usd` (declared by
  you, never read from Apify: R-P2-1, the actors spec's amendment row A1; missing: exit 2). Every run sends `memory` and `timeout`, re-checked to be bounded (exit 2) and to fit the
  per-run cap (exit 3); the projection is memory GB x timeout h x $/CU. A run re-checks the owner,
  refuses (exit 5) when the owner changed or the declared $/CU rose above the lock's,
  and always counts at the larger of its cap and its highest settled charge. The only spend bound
  Apify itself enforces on compute is the account's `maxMonthlyUsageUsd` (set it); child runs an
  Actor starts with `Actor.call` outlive its timeout and are not in the ledger.
- **A new Actor is a profile, never code.** A profile maps raw fields to the record through a small
  fixed set of transforms (`int`, `float`, `bool`, `iso8601`, `relative_ago`, `minutes_to_s`,
  `list`, `lower`, `first`, `str`, `coalesce(a|t,b)` (the first arm that is not null, so `[]` and
  `""` count as values), `concat(a,b|t)` (the arms' lists and scalars unioned in order, duplicates
  dropped, null and `[]` skipped), both with arms that are full pipelines, `const(x)`, and
  `each(<pipeline>)` after a source to transform every list item, e.g. `tags|each(lower)`), and
  besides raw paths it may read the run itself: `@run.observed_at` (its finish time, also the base of
  `relative_ago`), `@run.id`, `@actor.slug`. The example consumer proves it: three synthetic
  Actors with different shapes normalize to one contract
  ([examples/example_consumer](examples/example_consumer), `tests/test_agnostic.py`).
- **No data in any repository.** Raw rows, records and rejects live under `$<data_env>`; the spend
  ledger and plans under `$<state_env>`. The CLI prints counts, dollars and paths, never rows.

The design, with the alternatives that lost, is
[docs/superpowers/specs/2026-12-11-nix-apify-design.md](docs/superpowers/specs/2026-12-11-nix-apify-design.md).

## Install

Start a consumer from the template, in an empty directory:

```sh
nix flake init -t github:kattakath/nix-apify
# edit flake.nix: fill the repoKit throws (repository name, license year and holder)
git init && git add -A
nix run .#write-files    # LICENSE, .envrc, .editorconfig, .devcontainer, dependabot.yml, .claude/settings.json
git add -A
nix flake check          # profiles valid, docs/cli.md and AGENTS.md current, the repo-kit drift checks
```

The template builds on [repo-kit](https://github.com/ismailkattakath/repo-kit)'s flake module, and
evaluation stops on a `throw` until those three fields are set, so a placeholder LICENSE is never
generated.

Then rename `[consumer]` in `harness.toml` (the CLI's name and env vars) and regenerate the two
generated files with `nix run .#<cli> -- cli spec --format md > docs/cli.md` and
`nix run .#<cli> -- claude-md`.

Or wire an existing flake to the library function:

```nix
{
  inputs.nix-apify.url = "github:kattakath/nix-apify";
  inputs.nixpkgs.follows = "nix-apify/nixpkgs";
  outputs = { nixpkgs, nix-apify, ... }:
    let
      tools = pkgs: nix-apify.lib.mkConsumer {
        inherit pkgs;
        harness = ./harness.toml;
        secretItems = { APIFY_TOKEN = "apify:api.apify.com:token"; }; # a Keychain item NAME, never a value
        # filterPythonPackages = ps: [ ps.pyyaml ];     # what a [filter] entry module imports (default: none)
      };
    in {
      # (tools pkgs).apps / .packages / .checks per system
    };
}
```

`mkConsumer` returns `apps.<cli>` (the CLI renamed, run against the checkout's `harness.toml`),
`apps.refresh` (reads the token by Keychain item name through `secret exec`), and the checks
`profiles-valid`, `cli-spec-drift` and `agents-md-drift`. With `actor = true` (an Actor repo) it adds
`checks.actor` (`actor gen-schemas --check` and `actor push-check`, pytest included) and
`packages.test-python` (pytest plus `testPythonPackages`), the interpreter push-check runs the tests with.

### Producing an Actor

Start an Apify Actor (Python) from the actor template, in an empty directory:

```sh
nix flake init -t github:kattakath/nix-apify#actor
# edit flake.nix: fill the repoKit throws; rename heartbeat-slug in .github/workflows/update-flake-lock.yml
git init && git add -A
nix run .#write-files && git add -A
nix flake check          # gen-schemas --check, push-check (pytest), profiles, docs/cli.md, AGENTS.md, repo-shape
```

The template is Apify's `python-start` at a pinned commit (the files `templates/actor/UPSTREAM` lists,
copied unmodified; `checks.actor-template-upstream-drift` holds them byte-equal to the pin, and a bump
is a reviewed PR) plus the nix-apify overlay: `actor.toml`, a record contract in `records/` that
`.actor/dataset_schema.json` is generated from, SDK-free logic and offline tests, pay-per-event wired
but off (`my_actor/charge.py`, `.actor/pay_per_event.json`), a Store-page README skeleton, and its own
`harness.toml` for capped cloud test runs. The upstream files' licence is noted in
`templates/actor/NOTICE` (the upstream repository declares ISC and ships no LICENSE file).
The `secret` tool is optional: export `APIFY_TOKEN` (or your `token_env`) yourself and run `apps.<cli>`.

## Usage

| Command | Network | What it does |
|---|---|---|
| `nix-apify profile add <owner/name>` | read-only | write a draft profile and its lock from a live Actor |
| `nix-apify profile check [slug…]` | read-only | compare locks with the live Actors (exit 5 on drift) |
| `nix-apify profile repin <slug> [--build N.N.N \| --latest]` | read-only API, writes the lock | re-pin a pay-per-event profile to another build: rewrites the lock and only the profile's `build` line, prints the field diff |
| `nix-apify profile validate [slug…]` | offline | profile + lock + record contract + map, every slug reported |
| `nix-apify profiles export [--out PATH] [--allow-dirty]` | offline | every profile and lock as one `profiles.v1` JSON document for an external interpreter (exit 2 on uncommitted changes under `actors/`, `records/`, `pipelines/` or `harness.toml`, or mixed record contracts; an invalid profile exits 2, or 4/5 as `profile validate`) |
| `nix-apify validate <contract> -` | offline | one JSON object on stdin against `schemas/<contract>.json` (exit 2 invalid, 1 unknown contract) |
| `nix-apify plan <slug> --in k=v` | offline | resolve input, project the worst-case cost, write a plan; a profile's optional `[input] require_any = ["query", "urls"]` (knob names) refuses (exit 2, naming them) a plan whose input sets none of them |
| `nix-apify run --plan-hash H` | **paid** | run a stored plan under the per-run, weekly (if set) and monthly caps |
| `nix-apify fetch <run-id>` | read-only | download a run's dataset to `$DATA/raw/<slug>/<run-id>.jsonl`, its run context (finish time) to `<run-id>.run.json` |
| `nix-apify normalize [--no-filter] <run-id>` | offline | map, filter and validate the raw rows into records + rejects (an optional `[filter] require_any` hold, after the filter, rejects a row with none of the listed fields); same raw + run context → same bytes; `--no-filter` skips the filter and the hold and writes to `records-unfiltered/` and `rejects-unfiltered/` (first output line `UNFILTERED`), never to `records/` |
| `nix-apify refresh <slug>` | **paid** | plan, run, fetch and normalize in one step |
| `nix-apify pipeline plan <name> --in k=v` | offline | `pipelines/<name>.toml`: plan the source run (knobs apply to it) and the enrich run at its worst case (N urls, N = the source's limit); each must fit its own cap; writes `plans/<hash>.pipeline.json` |
| `nix-apify pipeline refresh <name>` | **paid** | `pipeline plan`, then `pipeline run`, in one step |
| `nix-apify pipeline run --plan-hash H` | **paid** | source run (its monthly check reserves the enrich run's cap) → its mapped `url_field` values feed the enrich run's `urls` → the two record sets merge on `join` into `$DATA/records/<record>/<name>/<runA>+<runB>.jsonl`, each record labelled `enrich: merged\|missing\|extra`; a rerun reuses a finished source run. Rules: `src/nix_apify/enrich.py`; parity fixtures for other interpreters: [`golden/enrich/`](golden/enrich/) |
| `nix-apify ledger [reconcile\|resolve]` | offline / read-only | month totals, open runs; close or resolve them, and settle this month's charges |
| `nix-apify spend [--month YYYY-MM]` | offline | dollars per profile for a month |
| `nix-apify cli spec [--format md]` | offline | this command tree; `md` renders `docs/cli.md` |
| `nix-apify actor gen-schemas [--root PATH] [--check]` | offline | write an Actor's `.actor/dataset_schema.json` from its record contract (`actor.toml [contract] name`); `--check` exits 1 listing drifted files and writes nothing |
| `nix-apify actor push-check [--root PATH] [--json]` | offline | the gate before any push: schema drift, `.actor/actor.json` and input schema shape, draft-07-only dataset fields, adult-vocabulary and token-shaped strings in tracked files (`file:line` only, never the text), tests green; exit 2 lists the problems |
| `nix-apify actor publish-check [--root PATH] [--json]` | offline | the gate before any Store publish: everything `push-check` checks, plus the README's six `##` sections (`What it does`, `Input`, `Output`, `Pricing`, `Limits`, `Legal`), `actor.toml [publish] intent = "store"`, `generic = true` with empty `target_sites`, `[pricing] enabled = true` with every event in `.actor/pay_per_event.json` (a map or list of `{eventName, eventPriceUsd}`) priced above 0, and no personal-data field name (the terms in `PERSONAL_DATA_TERMS`, `src/nix_apify/actor.py`, after normalising case, separators, plurals and trailing digits; `birthday` counts as `birth`) in the record contract or in the input schema's property names, at any depth; the problem names the file and JSON pointer only); exit 2 lists the problems; `--json` is at most 1 KB |
| `nix-apify actor push [--root PATH]` | offline gate, then pushes to your Apify account | `push-check` (with `[publish] intent = "store"` also publish-check's Store rules: a push to a listed Actor builds what Store users run), then `secret exec APIFY_TOKEN=<item> -- apify push` (item NAME from `actor.toml [secrets] apify_token_item`); a failed check exits 2 and never starts `apify` |
| `nix-apify claude-md [--check]` | offline | write a consumer's `AGENTS.md` from its `CLAUDE.md` + profiles |

In a consumer, the CLI carries the consumer's name (`harness.toml [consumer].cli`). Every command,
argument and default: [docs/cli.md](docs/cli.md) (generated).

Exit codes (a fixed table; these rows are checked against the generated reference):

| Code | Meaning |
|---|---|
| 0 | ok |
| 1 | failure (also: a generated file differs, `--check`) |
| 2 | usage, config, or an invalid document (bad flag, harness, profile, lock, contract; env var unset) |
| 3 | cost refusal: over the per-run, the weekly or the monthly cap, a cap below the Actor's minimum, or no limit to project from |
| 4 | unsupported pricing (not pay-per-event, or platform usage billed to the user; compute mode on an Actor the token's user does not own; pay-per-event mode on one it owns; a token that cannot read /users/me for the owner check) |
| 5 | drift: the live Actor (or the profile) differs from its lock |
| 6 | the upstream run did not end SUCCEEDED |
| 7 | the record filter failed closed (nothing published; plan, run and refresh check it first, before anything is paid) |

## Claude Code plugin

`plugins/apify-harness` (marketplace `nix-apify`, `.claude-plugin/`) holds the hooks, runbooks and
reviewer agent for a consumer project: every rule comes from its `harness.toml`. It ships beside the CLI it
guards, so both come from one rev. Without Nix:

```
/plugin marketplace add kattakath/nix-apify
/plugin install apify-harness@nix-apify
```

With Nix, `packages.<system>.marketplace` is the same tree as one store path, to register as a directory
marketplace. `checks.apify-harness-cases` runs the plugin's own suite, and `checks.plugin-lib-parity`
holds its `hooks/shellseg.py` byte-identical to `kattakath/plugin-lib` at the locked rev.

## Decisions

Decision records (MADR, series `NA-NNNN`) live in [`docs/decisions/`](docs/decisions/); start with
[NA-0001: producing and publishing Actors](docs/decisions/NA-0001-producing-actors.md).

## Development

| Command | What it does |
|---|---|
| `nix develop` | Python 3.13 with jsonschema and pytest, ruff, gitleaks |
| `nix fmt` | format (nixfmt, ruff format) |
| `nix flake check` | the package build (runs pytest), ruff, gitleaks, the name gate, the generated-doc drift checks, and the example's and both templates' consumer checks, plus the actor template's upstream drift, wiring and push-check |
