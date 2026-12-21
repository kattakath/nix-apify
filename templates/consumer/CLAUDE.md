# my-actors (a nix-apify consumer)

What this consumer collects, and why, goes here. AGENTS.md is GENERATED from this file plus the profile
list: after editing either, run `my-actors claude-md` and commit both (`nix flake check` fails on drift).

## Rules

- **Paid commands** (`my-actors run`, `my-actors refresh`, `my-actors pipeline run`,
  `my-actors pipeline refresh`, `nix run .#refresh`) spend money: ask the
  operator first. Each run is capped per run (`[cost] cap_usd_per_run`) and per month
  (`harness.toml [budget] monthly_usd`).
- **Offline first:** `my-actors profile validate`, `my-actors plan <slug>` and
  `my-actors normalize <run-id>` need no token and spend nothing.
- **No data in this repo:** raw rows, records and rejects live under `$MY_ACTORS_DATA`; the ledger
  and plans under `$MY_ACTORS_STATE`. Read rows with `jq` slices; never paste them into the chat.
- **A new Actor is a profile, never code:** `my-actors profile add <owner/name>` writes a draft
  profile and its lock; complete its `[map]`, then `my-actors profile validate <slug>`.
- `actors/alpha.*` is a synthetic starter profile: replace it with your first real one.

The full command reference is `docs/cli.md` (generated: `my-actors cli spec --format md`).
