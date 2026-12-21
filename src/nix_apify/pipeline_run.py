"""A pipeline's paid run: source run -> fetch -> normalize -> derive urls -> enrich run -> fetch -> normalize
-> merge -> one atomic write of the merged records and their rejects.

Each run goes through runner.run (reuse, monthly check, live price check, ledger); the source run's monthly
check also reserves the enrich run's cap, and both runs' ledger lines carry the pipeline plan's hash as
`pipeline_id`. A source failure stops before the enrich run (exit 6); an enrich failure leaves no merged
file, and a rerun of the same plan reuses the source run (its plan hash is unchanged).

Gating (operator ruling 2026-12-21): the source side runs the filter hook but not the `require_any` hold
(a condemned source row derives no url, so it never triggers a paid enrich run; a thin one still can);
the enrich side runs neither (map, drop and contract only). Every merged, missing and extra line then
passes the hook, the hold and the contract, in that order (enrich.GATE_ORDER). The side outputs go to
`records-unheld/` and `records-unfiltered/`, never beside gated records.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nix_apify.api import ApifyApi
from nix_apify.config import Harness
from nix_apify.enrich import Gate, Merged, derive_urls, gate_of, merge
from nix_apify.errors import EXIT_DRIFT, EXIT_USAGE, HarnessError
from nix_apify.filter import FilterDecision, check_hold, preflight_filter
from nix_apify.ledger import Ledger
from nix_apify.normalize import NormalizeResult, _publish, normalize_run
from nix_apify.pipeline import (
    Pipeline,
    PipelinePlan,
    enrich_plan,
    make_pipeline_plan,
    pipeline_hash_of,
    write_pipeline_plan,
)
from nix_apify.plan import Plan, write_plan
from nix_apify.profile import Lock, Profile
from nix_apify.runner import RunResult, fetch, revalidate_plan, run

NO_ENRICH_RUN = "none"  # the output name's second part when the source run gave no url


@dataclass(frozen=True)
class PipelineResult:
    plan: PipelinePlan
    source: RunResult
    enrich: RunResult | None  # None: no url, so no enrich run
    urls: int
    merged: Merged
    records_path: Path
    rejects_path: Path


def _records(result: NormalizeResult) -> list[Any]:
    with open(result.records_path, encoding="utf-8", newline="\n") as f:
        return [json.loads(line) for line in f if line.strip()]


def _one_run(
    harness: Harness,
    root: Path,
    api: ApifyApi,
    ledger: Ledger,
    plan: Plan,
    profile: Profile,
    lock: Lock,
    *,
    filtered: bool,
    **kw: Any,
) -> tuple[RunResult, list[Any]]:
    result = run(plan, profile, lock, harness, api, ledger, hold=False, **kw)
    fetch(result.run_id, harness, api, ledger)
    return result, _records(normalize_run(harness, root, result.run_id, filtered=filtered, hold=False))


@dataclass(frozen=True)
class _Both:  # check_hold's view of a pipeline: a merged line carries the fields of either map
    slug: str
    map: dict[str, Any]


def preflight_pipeline(harness: Harness, p: Pipeline) -> Gate:
    """Before any request: the filter loads (exit 7) and every `require_any` field is a key of the source
    or the enrich [map] (exit 2). Returns the merged-line gate."""
    flt = preflight_filter(harness)
    check_hold(_Both(f"pipeline {p.name}", {**p.enrich.map, **p.source.map}), harness)

    def hook(line: dict[str, Any]) -> tuple[bool, list[str]]:
        decision: FilterDecision = flt(line)  # raises HarnessError(7): nothing published
        return decision.keep, list(decision.rules)

    return gate_of(hook if flt else None, list(harness.require_any), harness.require_rule)


def run_pipeline(
    p: Pipeline,
    pp: PipelinePlan,
    harness: Harness,
    root: Path,
    api: ApifyApi,
    ledger: Ledger,
    *,
    fresh: bool = False,
    **run_kw: Any,
) -> PipelineResult:
    root = Path(root)
    gate = preflight_pipeline(harness, p)  # before any request: a filter or hold that cannot work stops both
    if pipeline_hash_of(p, pp.source.plan_hash) != pp.pipeline_hash:
        raise HarnessError(
            EXIT_DRIFT, f"pipeline {p.name}: plan {pp.pipeline_hash} no longer matches; re-plan"
        )
    if pp.name != p.name:
        raise HarnessError(EXIT_USAGE, f"pipeline plan {pp.pipeline_hash} is for {pp.name}, not {p.name}")
    source_plan = revalidate_plan(pp.source, p.source, p.source_lock)
    tag = {"pipeline_id": pp.pipeline_hash, **run_kw}

    source, source_rows = _one_run(
        harness,
        root,
        api,
        ledger,
        source_plan,
        p.source,
        p.source_lock,
        fresh=fresh,
        filtered=True,  # the hook, not the hold: a condemned source row derives no url
        reserve_usd=pp.enrich_cap_usd,
        **tag,
    )
    urls = derive_urls(source_rows, p.rules.url_field, pp.n)
    enrich: RunResult | None = None
    enrich_rows: list[Any] = []
    if urls:
        plan_b = enrich_plan(p, urls)
        write_plan(harness.state_root(), plan_b)
        enrich, enrich_rows = _one_run(
            harness,
            root,
            api,
            ledger,
            plan_b,
            p.enrich,
            p.enrich_lock,
            fresh=fresh,
            filtered=False,  # map, drop and contract only: the gate runs on the merged line
            **tag,
        )

    merged = merge(source_rows, enrich_rows, p.rules, p.contract, gate)
    name = f"{source.run_id}+{enrich.run_id if enrich else NO_ENRICH_RUN}.jsonl"
    data = harness.data_root()
    records_path = data / "records" / p.source.record / p.name / name
    rejects_path = data / "rejects" / p.source.record / p.name / name
    _publish([(rejects_path, list(merged.rejects)), (records_path, list(merged.lines))])  # records last
    return PipelineResult(pp, source, enrich, len(urls), merged, records_path, rejects_path)


def refresh_pipeline(
    p: Pipeline,
    knobs: dict[str, str],
    harness: Harness,
    root: Path,
    api: ApifyApi,
    ledger: Ledger,
    *,
    fresh: bool = False,
    **run_kw: Any,
) -> PipelineResult:
    """plan -> run, as `refresh` is for one profile."""
    preflight_pipeline(harness, p)
    pp = make_pipeline_plan(p, knobs, harness.knobs)
    write_pipeline_plan(harness.state_root(), pp)
    return run_pipeline(p, pp, harness, root, api, ledger, fresh=fresh, **run_kw)
