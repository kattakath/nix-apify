# Changelog

All notable changes to nix-apify are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- `templates.actor` (`nix flake init -t github:kattakath/nix-apify#actor`): Apify's `python-start` at a
  pinned commit (`templates/actor/UPSTREAM`, held byte-equal by `checks.actor-template-upstream-drift`) plus
  the nix-apify overlay (manifest, record contract, generated dataset schema, offline tests, pay-per-event
  off by default, Store README skeleton, its own harness). `lib.mkConsumer` gains `actor` (adds
  `checks.actor` and `packages.test-python`) and `testPythonPackages`.
- `profiles export [--out PATH] [--allow-dirty]`: every profile and its lock as one `profiles.v1` JSON
  document (`schemas/profiles.v1.json`) for an external consumer's interpreter. It carries the consumer's git
  HEAD, the one record contract, and per profile the actor, build, record, cost (cap from the profile;
  price tier, start fee and event prices from the lock), input defaults and aliases, the map lines
  verbatim, and `drop`. Validated against the schema before it is written; deterministic; atomic.

### Fixed

- The token's user (`GET /users/me`, the pay-per-event owner check) is read once per API client and kept
  in memory only (never on disk); a failed read is not kept. The CLI already made one call per command, so
  a single-run process is unchanged; a library caller that runs several times on one client now makes one
  call (#3).
- A token whose scope cannot read `GET /users/me` (401/403) now exits 4 with
  `token cannot read /users/me (scope); the owner check needs it`, instead of exit 1. The owner check
  stays fail-closed: there is no fallback (operator ruling 2026-12-21) (#4).
- **Money:** `run`, `fetch` and `ledger reconcile` declared a pay-per-event charge settled from one
  post-run re-read once it covered its own counts. A consumer recorded $0.011 (`unsettled: false`) for a
  run Apify settled at $0.014 seconds later. A charge now counts only once **confirmed**: two terminal
  reads a settle delay apart agree (charge and counts), and Apify has accounted every charged event
  (`accountedChargedEventCounts` covers `chargedEventCounts`, when the run reports it; an event missing
  from that map counts as unaccounted). Until then the run counts at its per-run cap. Ledger
  `finished`/`settled` lines gain `confirmed` (`schemas/ledger-entry.v1.json`); `ledger reconcile`
  confirms a line whose figure still agrees after the delay, or reads a moved figure once more after one
  shared delay and confirms it when both reads agree.
- **Migration:** a ledger line without `confirmed` (every line written before this fix) is unsettled and
  counts at its cap. Month-to-date therefore rises to the caps of this month's earlier runs until one
  `ledger reconcile` confirms them, and a run Apify no longer has (HTTP 404) stays at its cap. Earlier
  months are not re-read, so their `ledger`/`spend` totals show caps (display only). Not a `profiles.v1`
  or transforms-grammar change. A compute (own-Actor) line ignores `confirmed`: it still counts at
  max(cap, charge), so an unconfirmed figure above its cap is never lowered to the cap.
- **Rollback is one-way:** `ledger-entry.v1` refuses unknown keys, so an older CLI reads a ledger line
  that carries `confirmed` as corrupt (exit 1). Do not downgrade past this change with a ledger it wrote.
- `actor push-check` ran the tests with `python` from `PATH`, which the CLI's own wrapper shadows with an
  interpreter that has no pytest; it now uses `$NIX_APIFY_TEST_PYTHON` when set (mkConsumer sets it).
- ISO-8601 output zero-pads years < 1000 on Linux (now matches macOS): one `iso_utc` helper formats
  explicitly instead of `strftime("%Y")`, which glibc does not pad. An output change on Linux only; the
  `iso8601` and `relative_ago` transforms, timestamps and month keys all use it.

### Changed

- `actor publish-check` (and a `store`-intent `actor push`) also refuses personal-data field names in the
  Actor's input schema (`.actor/input_schema.json` `properties`, at any depth), with the same normalised
  denylist as the record contract; the problem names the file and JSON pointer only.
- `actor-profile.v1` `record` and `actor-manifest.v1` `[contract] name` must be a plain file name,
  `^[A-Za-z0-9][A-Za-z0-9._-]*$` (no separator, no leading dot, no space; a trailing newline is refused
  too): the name becomes `records/<name>.json` and a directory under the data root. One rule
  (`profile.RECORD_RE`) for both, pinned to both schemas by a test. A name outside it no longer loads (exit 2).

### Notes

- Numbers in the export are plain JSON numbers and may be written in exponent form (for example `5e-05`):
  consumers must parse numbers, not match their text.
- The dirty check covers only what the export reads (`actors/`, `records/`, `harness.toml`), and git runs
  with `-C <consumer root>`.

- `transforms.py`'s map grammar is a `profiles.v1` compatibility surface: any grammar change is a
  compatibility event for external interpreters.
- **`profiles.v1` compatibility event (before any external pin):** a profile whose `cost.price_tier` is
  `COMPUTE` (your own Actor) now also carries `cost.memory_mbytes` (integer >= 128), `cost.timeout_secs`
  (integer >= 1) and `cost.compute_unit_usd` (number >= 0), required by the schema for that tier and
  refused for every other tier. The projection is `memory_mbytes / 1024 x timeout_secs / 3600 x
  compute_unit_usd`, rounded UP at 5 dp (the core's own); an interpreter that starts a run sends
  `memory` and `timeout` as the only server-side bound. A document without them no longer validates.
- **`profiles.v1` schema TIGHTENING (before any external pin):** the compute cost fields now follow the
  lock's rules. `cost.compute_unit_usd` must be > 0 (was >= 0), and `cost.memory_mbytes` must be one of
  Apify's run sizes (128, 256, 512, 1024, 2048, 4096, 8192, 16384, 32768; was any integer >= 128). A
  consumer that relied on the looser values (a zero price, a size such as 1000) must update; `core` itself
  never wrote them. `cost.timeout_secs` stays an integer >= 1. The enum is pinned equal to
  `compute.MEMORY_MBYTES` by a test.
