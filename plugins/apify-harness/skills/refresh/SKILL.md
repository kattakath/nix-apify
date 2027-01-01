---
name: refresh
description: "Get fresh data from an Apify Actor profile in a nix-apify consumer: plan it offline first, then `nix run .#refresh -- <slug>` when the flake has that app, else `<cli> refresh <slug>`. This is a PAID run that the hook asks the operator to approve. Report counts and paths, never rows. Use when the operator says \"refresh\", \"update the data\", \"sync\", \"pull new results\", \"get the latest\", \"re-run <slug>\" or \"how much would a refresh cost\", or when a refresh exited non-zero and needs reading, in a project with a harness.toml."
---

# Refresh one profile (a paid run, inside the caps)

`refresh` runs plan → run → fetch → normalize in one step. It is the ONE paid path: every run is
capped per run (`[cost] cap_usd_per_run`) and per month (`harness.toml [budget]`), and recorded in
the ledger. `<cli>` is `harness.toml [consumer] cli`.

## Steps

1. **Plan offline first:** `<cli> plan <slug> --in limit=N` (plus any other knobs the operator
   named). It spends nothing. Show the operator `projected: $…` against `cap: $…`. The projection
   is the worst case: `limit` × every per-item event, plus the start fee.
2. **Run it**, with the same `--in` knobs:
   - `nix run .#refresh -- <slug> --in limit=N` when the flake has the refresh app.
   - Otherwise `<cli> refresh <slug> --in limit=N`.

   The hook **asks** the operator on both forms. That prompt is the approval, so approve only the
   run the operator asked for, with the plan they saw. A refresh of a plan that already succeeded
   reuses that run at no charge (`(reused, no charge)`). Pass `--fresh` only when the operator
   wants a new paid run of the same plan.
3. **Report counts and paths only.** The output lines are `run:`, `charged:` (with the projection),
   `fetched:`, `kept:`, `rejected <reason>: N`, `raw:` and `records:`. Relay them. Add `--json`
   for a small JSON summary.

## Never read rows into context

Raw rows, records and rejects live under `$<data_env>`, outside the repo:

| What | Where |
|---|---|
| raw dataset | `$<data_env>/raw/<slug>/<run-id>.jsonl` |
| records | `$<data_env>/records/<record>/<slug>/<run-id>.jsonl` |
| rejects | `$<data_env>/rejects/<record>/<slug>/<run-id>.jsonl` |
| ledger, plans | `$<state_env>/ledger.jsonl`, `$<state_env>/plans/<hash>.json` |

When a question needs the data, answer it with a `jq` slice that prints a number or a few field
names, never whole rows:

```sh
jq -s 'length' "$EXAMPLE_DATA/records/widget.v1/alpha/<run-id>.jsonl"
jq -r '.reason' "$EXAMPLE_DATA/rejects/widget.v1/alpha/<run-id>.jsonl" | sort | uniq -c
```

The write hook blocks hand edits under the data and state roots, and any `.jsonl` in the repo.

## Exit codes (the core's docs/cli.md)

| Code | Meaning | What to do |
|---|---|---|
| 0 | ok | report counts and paths |
| 1 | failure | read the one-line error; do not retry blindly |
| 2 | usage or config: bad flag, harness, profile, lock, contract, or an env var unset (the token, the data or state root) | fix the named input; `<cli> profile validate <slug>` checks a profile offline |
| 3 | cost refusal: over the per-run or monthly cap, a cap below the Actor's minimum, or no limit | lower `limit`, or ask the operator to raise the cap; never work around it |
| 4 | unsupported pricing (not pay-per-event, or platform usage billed to the user) | the Actor cannot run under this harness; tell the operator |
| 5 | drift: the live Actor (id, pricing) or the plan differs from its lock | use the **drift** skill before any further run |
| 6 | the upstream run did not end SUCCEEDED | `<cli> ledger` shows open runs; `<cli> ledger reconcile` closes finished ones. Report before re-running: it costs again |
| 7 | the record filter failed closed (nothing published) | report it; the raw rows stay under `raw/`; `<cli> normalize <run-id>` re-runs offline after a fix |

`<cli> ledger resolve <intent-id> --run-id <id>` (or `--no-run`) settles an open intent by hand. It
settles money, so the hook asks, and it is the operator's call.

## Spend

- `<cli> spend` gives $ per profile for the month (offline).
- `<cli> ledger` gives monthly totals and open runs (offline).
- `ledger reconcile` and `ledger resolve --run-id` call the API.

## Don'ts

- Never `curl` the Apify API, `apify call`, or use the Apify MCP `call-actor` /
  `get-dataset-items`. The hooks block them, because they bypass the caps and the ledger, or pull
  rows into context.
- Never expand `$<token_env>` on a command line. Only the CLI reads it.
- Never loop refreshes to "get more": raise `limit` in one planned run.
