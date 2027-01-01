---
name: drift
description: "Check whether the live Apify Actors still match their locks (`<cli> profile check [slug]`, read-only, a non-zero drift exit), read which locked fields changed, and re-lock a drifted profile through `<cli> profile add` plus the profile-author agent re-mapping it, always to a build NUMBER, never a tag. Use when the operator asks \"did the Actor change\", \"check for drift\", \"is the lock stale\", \"bump the build\" or \"re-lock\", when a refresh or run exited 5, or before the first refresh in a while, in a project with a harness.toml."
---

# Drift: the live Actor against its lock

Exit codes are named here, never numbered: the numbers are the core's, in its own table (the
core's `docs/cli.md`; the refresh skill's `## Exit codes` mirrors it, pinned by `tests/exit-codes.py`).

Each profile runs one pinned build at the prices it was locked at (`actors/<slug>.lock.json`). An
Actor owner can ship a new build, change the input or output schema, or re-price it.

- **What `run` itself refuses with the drift exit:** a changed Actor id, a pricing model that is no
  longer pay-per-event, a price or start fee that rose, an unreadable live price, or a plan that
  no longer matches its lock.
- **What only `profile check` reports:** a new build, a schema change, or a price that fell.
  These do not stop a run, so check before trusting the map.

## 1. Check (read-only, spends nothing)

`<cli> profile check` checks every lock. `<cli> profile check <slug> …` checks only those slugs.

- It makes GET calls only and needs the network.
- It needs the token already in the CLI's environment: only `nix run .#refresh` injects the token
  itself. The operator supplies it, and never as a `$<token_env>` expansion on a command line,
  which the hook blocks.
- It prints one line per slug, `<slug>: ok` or `<slug>: drift: <field>, <field>`. Exit 0 means
  all ok, and the drift exit means at least one drifted. `--json` gives `{"checked", "drift", "drift_total"}`.
- No locks means `no locks found`, with no network call.

## 2. Read what changed

The output names lock fields, not a textual diff. Each field means:

| Field | What changed | Risk |
|---|---|---|
| `actor_id` | the name now points at a different Actor | **stop**: treat it as a new Actor (the **add-actor** skill) |
| `build` | a newer build is tagged, or the pinned build is gone | a gone build cannot run: re-lock |
| `input_schema` | the pinned build's input schema hash changed | aliases may point at removed or renamed properties |
| `output_schema` | the pinned build's dataset schema hash changed | `[map]` sources may be gone: rows reject as `transform:<field>` or miss required fields |
| `pricing_model` | no longer pay-per-event | a run refuses (drift exit); the Actor cannot stay under this harness |
| `events` | an event was added or removed, or its price moved (up or down) | the projected cost is wrong |
| `price_tier`, `start_fee`, `minimal_max_total_charge_usd` | the pricing details moved | the cap may now be below the Actor's minimum (cost-refusal exit) |

To see a field's old value, read it from the lock (`jq '.events' actors/<slug>.lock.json`). The new
value is on the Actor's Store page, or comes from the MCP `fetch-actor-details` (recon is allowed).
Tell the operator what moved and what it does to the cost and the map. Re-locking is their call.

## 3. Re-lock (only when the operator says so)

`profile add` refuses while `actors/<slug>.toml` or its lock exists. So:

1. Move the old pair aside, out of `actors/`, keeping it for the map (`mv` it to a scratch dir, not
   the data root).
2. `<cli> profile add <owner/name>` writes a fresh draft and lock (the latest build, current
   prices, schemas).
3. Port the old profile's `record`, `[cost]` and `[input.defaults]` into the draft yourself.
4. Dispatch the **profile-author** agent with the slug and the old profile's path.
   - **What it writes:** `[map]`, `[map.drop]` and any missing `[input.aliases]`, into
     `actors/<slug>.toml` only. It reuses the old map where the sources still exist and fixes what
     the schema change broke, with the core's transforms only.
   - **What it returns:** a `profile_review.v1`.
   - **On `needs-operator`:** show the operator its `risks`.
5. `<cli> profile validate <slug>`, then `<cli> plan <slug> --in limit=N` (offline) to show the new
   projected cost.
6. `<cli> profile check <slug>` gives `ok`. Then `<cli> claude-md`. Delete the old pair only once
   the operator agrees.

## Build pins

- `build` is a build **number** (`1.0.4`, `0.3`), copied from the lock's `build_number`.
- Never write a **tag** (`latest`, `beta`): a tag moves under you, and the profile schema rejects it.
- `profile add` always locks the build tagged `latest` **at that moment**, as its number. Pinning
  an older build is not a supported path.

## Don'ts

- Never edit a lock by hand to make `profile check` pass. The lock is what the operator reviewed,
  so a hand edit hides the drift instead of resolving it.
- Never run a drifted profile "just once" without telling the operator what drifted. When the
  run refuses with the drift exit, that refusal is the gate.
