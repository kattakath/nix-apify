# Changelog

All notable changes to nix-apify are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Added

- **`ledger reconcile` auto-resolves an unambiguous open intent** (operator ruling 2026-12-28, fleet
  audit d4-035). Before closing runs, it lists the account's runs that started within 5 minutes of each
  open intent (`GET /actor-runs?startedAfter=&startedBefore=`).
  - A candidate has the lock's `actId`, the intent's build, `meta.origin` `API`, and is not already in
    the ledger.
  - An intent resolves only with exactly one candidate that no other open intent also claims. It goes
    through the same path as `ledger resolve --run-id`, which re-reads the run and re-checks it belongs.
  - Anything else stays open and counted at its cap, for `ledger resolve` by hand: a wrong match would
    move money between runs, while an open intent only over-counts.

### Changed

- **repo-kit v1.1.0: the shared lib functions come from the kit** (fleet audit d3b-13, d3b-14, d3b-04).
  - `checks.no-consumer-names` is now `repoKit.namesGate`, and the push-check denylist is
    `repo-kit.lib.adultVocab`, both moved byte-for-byte from scrape-harness. The scrape-harness input
    is gone, and its transitive lock nodes with it.
  - `apps.refresh`'s Keychain step is `repo-kit.lib.secretExec`, with the same messages and exit codes.
    Both `cli-spec-drift` checks (core and `mkConsumer`) are `repo-kit.lib.cliSpecDrift`.
- **Both templates build on repo-kit's flake module** (fleet audit d3b-15, d3b-16). A fresh consumer or
  Actor repo gets LICENSE (MIT), .envrc, .editorconfig, .devcontainer, .github/dependabot.yml and
  .claude/settings.json from `nix run .#write-files`, each drift-checked after that.
  - `repoKit.name` and the license year and holder are `throw`s: fill them after `nix flake init`.
  - The actor template also ships the kit's arm-dependabot, status-labels and update-flake-lock
    callers, and turns on the `repo-shape` check.
  - The `templates` workflow runs init, fill, write-files and check for both templates on every
    change (`nix/template-init-check.sh`), where that step used to be run by hand.
- **Fix — actor template: a fetch connects to the address it checked** (fleet audit d4-014). The address
  check and the request used to resolve the host separately, so a DNS answer that changed in between
  could reach a private address. The request now goes to the checked address, with the host in the
  Host header and as the TLS server name. It sends `Connection: close` and no cookies, because the
  client keys both by address.

- **Lock v2 keeps a wire-shape `editor`** (operator ruling 2026-12-21, consumer finding). The scrub now
  keeps `editor` when it is `stringList` (an array of strings) or `requestListSources` (an array of
  `{"url": ...}` objects), and still drops every other editor value. `jsonschema` ignores the keyword,
  so validation is unchanged.
  - `pipeline plan` reads the editor first, then falls back to `items.type`. An upstream urls array
    declared only as `{"type": "array", "editor": "stringList"}` no longer refuses.
  - The lock format is unchanged (still actor-lock.v2). `--rewrite-lock` re-migrates a v1 lock offline,
    editor kept.
  - An existing v2 lock has already lost its editor, and the full upstream schema is not stored. Refresh
    it read-only with `profile repin <slug> --build <its build>`. The refusal names that exact command.
- **Compatibility event: `[enrich]` gating moves to the merged line** (operator ruling 2026-12-21). It is
  a semantics change that external interpreters must mirror, and `profiles.v1` changes too.
  - **Before:** the merge consumed per-side records that had already been filtered and held. A listing-only
    source lost every row to a `[filter] require_any` hold (no url, then zero_urls, then 0 merged), and the
    merged record, the one that ships, never passed the hook or the hold.
  - **Source side:** map, drop, the filter hook and the contract, but NOT the hold. A condemned source row
    derives no url and triggers no paid run.
  - **Enrich side:** map, drop and the contract only.
  - **Every merged, missing and extra line** then passes the filter hook, the `require_any` hold and the
    contract, in that order. A reject keeps its line's side; its reasons are `filter` (the hook's rules),
    `require_any` (rules `[require_rule]`) and `schema:<ptr>`.
  - **`schema:<ptr>`:** the smallest instance location among all errors (ordering rule in the golden
    README). It replaces the merged-path `schema`.
  - **Hold fields** are checked against the union of the source and enrich maps.
  - **Side outputs** go to `records-unheld/` (source) and `records-unfiltered/` (enrich), never beside
    gated records.
- **`profiles.v1`:** each `pipelines.<name>` entry gains a required
  `gate: {stage: "merged", order: ["filter", "require_any", "contract"], require_any, require_rule}`.
  The hook itself is not exported. The pipeline plan hash is unchanged: the gate runs after both paid runs.
- **Plain `normalize` now runs the filter hook before the `require_any` hold.** The reject reasons for a
  row that is both thin and hard-blocked change: it is now recorded under the hook's rule ids, not
  `[require_rule]`. The hook is now also called for thin rows.
- **Golden set:** a `key_order` case pins the two key orderings (UTF-16 code unit for output lines,
  code point for `schema:<ptr>`); three new cases (`gate_thin_source`, `gate_enrich_term`, `gate_order`). Every
  `case.json` gains `pipeline.gate` and `filter_stub`. The `join_edges` expected rejects now carry
  `schema:<ptr>`.
- **Lock format `actor-lock.v2` (migration required):** a lock no longer stores the upstream input
  schema's prose (titles, descriptions, examples, prefills, enum titles, editor hints, text defaults),
  which can name real people. `input_schema` keeps only its validation core: validation keywords and their
  subschemas, field names, enum values, and a `default` only when it is a number or a boolean. It accepts
  and rejects the same inputs as the full schema (unknown keywords are ignored by the validator). A local
  `$ref`/`$dynamicRef` (`#/...`) whose target the allowlist would drop (a custom container such as
  `#/x-shared/name`) keeps that target at the same pointer, itself scrubbed, and chained references are
  followed; a reference to something that is not a schema (an example value, or nothing) is refused with
  exit 2 naming the reference's JSON pointer, never a value (`profile add` and `--rewrite-lock` alike). `input_schema_sha256` is still the hash of the
  FULL upstream schema, so `profile check` drift is unchanged. Locks gain a required `"lock_version": 2`;
  `schemas/actor-lock.v2.json` is the new contract (v1 stays shipped, for the migration).
- **Migration:** a v1 lock now exits 2 with `run profile check --rewrite-lock <slug>`. That flag rewrites
  each named lock (or every lock) OFFLINE before the live check (no token needed for the rewrite):
  scrub, set the version, keep every other field byte-for-byte in value; a second run changes nothing.
  Validation strings stay verbatim (validation needs them): `enum` and `const` values, `pattern`,
  `format`, `$id`/`$ref`/`$anchor`, and field names; scan the rewritten locks for them before committing.
  The rewrite also writes the canonical key order (`profile add`'s), so a hand-edited lock shows a
  whole-file diff. `--rewrite-lock` exits with the live check's code (2 without a token, 5 on drift)
  even when the rewrite succeeded. A v2 lock whose `input_schema` is not already its own scrub is refused
  too (exit 2, same message).
- **Not a `profiles.v1` or map-grammar change:** `profiles export` never reads `input_schema`; its output
  is byte-identical across the migration (tested). **Rollback is one-way:** an older core refuses a v2
  lock (exit 2, unknown `lock_version`).
- `actor publish-check` (and a `store`-intent `actor push`) also refuses personal-data field names in the
  Actor's input schema (`.actor/input_schema.json` `properties`, at any depth), with the same normalised
  denylist as the record contract; the problem names the file and JSON pointer only.
- `actor-profile.v1` `record` and `actor-manifest.v1` `[contract] name` must be a plain file name,
  `^[A-Za-z0-9][A-Za-z0-9._-]*$` (no separator, no leading dot, no space; a trailing newline is refused
  too): the name becomes `records/<name>.json` and a directory under the data root. One rule
  (`profile.RECORD_RE`) for both, pinned to both schemas by a test. A name outside it no longer loads (exit 2).

### Added

- **Optional weekly cap, `[budget] weekly_usd`** (operator-approved 2026-12-23, for a consumer that pulls
  weekly with `--fresh`). It is counted per ISO-8601 week in UTC by `Ledger.week_to_date(now)`, from the same
  costs as the monthly total. `run()` checks it beside the monthly cap under the same `ledger.locked()`.
  A paid run is refused with exit 3 before any start request when the week's spent/committed total plus
  its per-run cap and any reserved enrich cap exceeds it. That covers `--fresh` and a different plan; a free
  reuse is never refused. Absent: behaviour is unchanged. `harness.v1` gains the optional key; a harness
  that sets it is refused (exit 2) by an older nix-apify.
- **`reserved_usd` on a pipeline source run's `starting` line:** the sum its monthly check admitted (its own
  `cap_usd` plus the enrich run's cap), so the reservation shows in the ledger. It is display only:
  month-to-date never reads it (tested). **Rollback is one-way:** the ledger validates every line on
  read, so an older core refuses a ledger that holds this field (exit 1 naming the line).

- **`[input] require_any`** in `actor-profile.v1` (optional): a list of knob names (keys of
  `[input.aliases]`). `plan`, `refresh` and `pipeline plan` refuse with exit 2, naming the knobs, unless the
  resolved input (a knob or a profile default) sets at least one of their input properties. Null, a blank
  string, `[]` and `{}` do not count. `run` re-checks a stored plan the same way.
  - **Why:** a search-style Actor planned with none of its query inputs was paid for and returned only an
    error row.
  - **Load:** a name that `[input.aliases]` does not map exits 2.
  - **Unchanged:** the plan hash and `profiles.v1` (byte-identical, tested). A profile using the key does
    not load on an older core (`additionalProperties: false`).

- `profile repin <slug> [--build N.N.N | --latest]`: re-pins a pay-per-event profile to its Actor's
  `latest` build (default) or a named SUCCEEDED build, reading the Actor live and read-only. It rewrites
  the lock (build id and number, prices and tier, scrubbed input schema, schema hashes, `locked_at`) and
  only the profile's `build` line; map, aliases and defaults are never touched. It prints a field-level
  diff (`build_*`, `pricing_model`, `events.<name>`, tier and fees, schema hashes, `output_fields`, and
  `input_schema (core)` by short hash when the kept scrubbed schema differs) and writes nothing when
  nothing changed. `--build <the lock's own build>` thus refreshes a v2 lock scrubbed before the wire
  `editor` was kept, leaving the profile untouched. It refuses what `profile add` refuses (non-PPE, an Actor you own:
  exit 4), a name that now resolves to another Actor (exit 5), and a build whose prices no longer cover
  the profile's events. Named builds come from `GET /acts/{id}/builds`.
- **Compatibility event — `profiles.v1` gains an optional `pipelines` key** (`schemas/profiles.v1.json`).
  A consumer without `pipelines/` exports byte-identical documents; an interpreter that validates
  `profiles.v1` strictly against an older copy of the schema refuses a document that carries the key.
  Each `pipelines.<name>` entry is self-contained beside the two profiles' own entries: `source`,
  `source_limit_default` (N without a `limit` knob: the source profile's resolved default limit; export
  exits 2 when there is none),
  `enrich`, `url_field`, `url_item` (`string` | `request`), `join`, `precedence` (`default` + per-field),
  `label_field`, `label_values` and `encoding` (`canonical-json-v1`). `profiles export` also refuses
  uncommitted changes under `pipelines/`.
- `[enrich]` pipelines: `pipelines/<name>.toml` (`schemas/pipeline.v1.json`) and
  `pipeline {plan,run,refresh}`. A source profile runs; its mapped `url_field` values (non-empty strings,
  file order, deduplicated, at most the source plan's limit) become the enrich profile's `urls`, with its
  `limit` set to their count; the two record sets merge on `join` (equal by type and value) with
  per-field precedence, each output record labelled in the contract's optional `enrich` field
  (`merged`/`missing`/`extra`), written to `$DATA/records/<record>/<name>/<runA>+<runB>.jsonl` (`+none`
  when no url was derived) with its rejects (`enrich:no_join`, `enrich:duplicate_id`, `schema`, `encode`).
  Each run keeps its own per-run cap; the source run's monthly check also reserves the enrich cap; both
  ledger lines carry `pipeline_id` (`schemas/ledger-entry.v1.json`; rollback is one-way once a pipeline
  has run: an older core validates every ledger line and refuses one that carries it). A source failure never starts the
  enrich run (exit 6); an enrich failure writes no merged file, and a rerun reuses the source run.
  Output bytes are canonical-json-v1 (`src/nix_apify/canonical.py`: UTF-16 key order, ECMAScript number
  layout, integers past 2^53−1 rejected), so another interpreter can reproduce them; `golden/enrich/`
  holds language-neutral parity cases that nix-apify's own tests read.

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

- **Money: a run that charged nothing never settled.** The floor always added the start fee, so a run
  that charged no event at all (for example, it failed on bad input before the start event) and reported
  $0 stayed unsettled at its cap for good, and month-to-date over-counted.
  - **Now:** a $0 charge with no event counted above 0 (the start event included) is settled at $0. It
    still needs `confirmed` (two agreeing terminal reads a settle delay apart), as every figure does.
  - **Absent counts** (`chargedEventCounts` missing or null) on a $0 read are recorded as `{}`. Absent
    counts beside a charge, and unreadable counts, are still left out, so that run stays at its cap.
  - **Unchanged (fail-safe):** $0 with any event counted (start included) stays unsettled, as does a
    figure above $0 but below the start fee with nothing counted, and a line without prices.
  - **Existing lines heal:** `ledger reconcile` re-reads a $0 run recorded without counts, records `{}`,
    and confirms it once two reads agree. This revises ruling I1 ("$0 + `{}` is below the floor").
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
