# widgets (example nix-apify consumer)

A synthetic consumer: three made-up Actors (`alpha`, `beta`, `gamma`) whose raw rows differ in every
way (id field, duration unit, date style, HD flag), all normalized to one record contract,
`records/widget.v1.json`. It exists to prove that a profile is TOML only. Nothing here is real data.

## Rules

- **Paid commands** (`widgets run`, `widgets refresh`, `widgets pipeline run`, `widgets pipeline refresh`) spend money: ask the operator first. Every
  paid run is capped per run (`[cost] cap_usd_per_run`) and per month (`harness.toml [budget]`).
- **Offline first:** `widgets profile validate`, `widgets plan <slug>`, `widgets normalize <run-id>`
  need no token and spend nothing.
- **No data in this repo:** raw rows, records and rejects live under `$EXAMPLE_DATA`; the ledger and
  plans under `$EXAMPLE_STATE`. Read rows with `jq` slices, never paste them into the chat.
- **A new Actor is a profile, never code:** `widgets profile add <owner/name>`, complete the `[map]`,
  then `widgets profile validate <slug>`.
- After changing this file or a profile, run `widgets claude-md` (AGENTS.md is generated from both).

The full command reference is `docs/cli.md` (generated: `widgets cli spec --format md`).
