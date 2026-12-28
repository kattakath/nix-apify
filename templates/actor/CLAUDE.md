# my-actor (an Apify Actor, built with nix-apify)

What this Actor does, and why, goes here. AGENTS.md is GENERATED from this file plus the profile list:
after editing either, run `my-actor claude-md` and commit both (`nix flake check` fails on drift).

## First steps after `nix flake init`

1. Fill the `throw`s in `flake.nix` (`repoKit.name`, the license year and holder), then `git init && git add -A`,
   `nix run .#write-files` (LICENSE, .envrc, .editorconfig, .devcontainer, .github/dependabot.yml,
   .claude/settings.json) and `git add -A`; rename the `heartbeat-slug` in
   `.github/workflows/update-flake-lock.yml`. Then `nix flake check`; `git add flake.lock` (push-check
   refuses untracked files).
2. Set `name`, `title`, `description` and `version` in `.actor/actor.json` (still Apify's `python-start`
   values) before any push: the name there is the Actor's name on Apify.
3. Rename `[consumer]` in `harness.toml`, then regenerate `docs/cli.md`
   (`nix run .#<cli> -- cli spec --format md > docs/cli.md`) and `AGENTS.md` (`nix run .#<cli> -- claude-md`).
4. Replace `records/item.v1.json` with your record contract, run `actor gen-schemas`, and put the logic in
   `my_actor/extract.py`.

## Layout

- **Apify's python-start template** (the files `UPSTREAM` lists, from the commit `NOTICE` names):
  `Dockerfile`, `requirements.txt`, `.actor/actor.json`, `.actor/input_schema.json`,
  `.actor/output_schema.json`. (`requirements.txt` still lists Beautiful Soup, which nothing imports now;
  drop it when you pin your own dependencies.) Apify's own agent guidance for them is
  https://github.com/apify/actor-templates/blob/a54e6087056a6b4cb058484d172b3d3fe60c58a4/templates/python-start/AGENTS.md
  (the template's AGENTS.md at that commit); where it says `apify push`, use `actor push`.
- **nix-apify overlay:** `my_actor/main.py` (the SDK entry point: input, fetch, `Actor.push_data` of what
  `extract()` returns, `await charge("item-extracted")` per record, stopping at the run's charge limit),
  `my_actor/fetch.py` (SDK-free bounded fetching: every redirect hop must resolve to public addresses;
  size, time and HTML-only bounds; keep fetching there), `actor.toml` (manifest),
  `records/item.v1.json` (the record contract),
  `my_actor/extract.py` (SDK-free logic), `my_actor/charge.py` (pay-per-event, off by default),
  `tests/` (offline), `harness.toml` + `actors/` (capped cloud test runs).

## Rules

- **The record contract is the one source of the output shape:** after changing `records/item.v1.json`,
  run `my-actor actor gen-schemas`; never hand-edit `.actor/dataset_schema.json`.
- **Logic goes in `my_actor/extract.py`, SDK-free,** with an offline test in `tests/`; `my_actor/main.py`
  only wires the SDK (input, `Actor.push_data`, `await charge(...)` from `my_actor/charge.py`).
- **Push only through the gate:** `nix run .#my-actor -- actor push` (push-check, then `apify push` with
  the token read by Keychain item NAME). Never a raw `apify push`; ask the operator first either way.
  `secret` is the operator's own tool, not a Nix package: it must be on your PATH (run from your shell
  or `nix develop`). Push refuses an Actor still named `python-start` or with a `<FILL-IN...>` generatedBy.
- **Paid commands** (`my-actor run`, `my-actor refresh`, `nix run .#refresh`) spend money: ask the
  operator first. A test run of this Actor is capped (`profile add --mode compute`, `actors/README.md`).
- **No data in this repo:** raw rows, records and rejects live under `$MY_ACTOR_DATA`; the ledger and
  plans under `$MY_ACTOR_STATE`. Fixtures are synthetic (`example.invalid`).
- **A Store listing** needs `my-actor actor publish-check` green: README sections, `[publish] intent =
  "store"`, `generic = true`, pricing enabled with every event priced, no personal-data field names.

The full command reference is `docs/cli.md` (generated: `my-actor cli spec --format md`).
