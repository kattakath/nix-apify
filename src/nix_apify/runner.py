"""Capped runs: reuse -> monthly check -> live price check -> start -> wait -> ledger -> fetch."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import jsonschema

from nix_apify.api import ApifyApi
from nix_apify.config import Harness
from nix_apify.cost import projected_max
from nix_apify.errors import (
    EXIT_COST,
    EXIT_DRIFT,
    EXIT_FAILURE,
    EXIT_PRICING,
    EXIT_UPSTREAM,
    EXIT_USAGE,
    HarnessError,
)
from nix_apify.ledger import TERMINAL, Ledger, validate_run_id
from nix_apify.normalize import NormalizeResult, normalize_run
from nix_apify.plan import PPE, Plan, make_plan, write_plan
from nix_apify.profile import Lock, Profile, load_lock, load_profile

DEFAULT_DEADLINE_S = 3600
POLL_PAUSE_S = 2.0
START_EVENTS = ("apify-actor-start", "actor-start")


@dataclass(frozen=True)
class RunResult:
    run_id: str
    dataset_id: str | None
    status: str
    charged_usd: float | None
    reused: bool = False


@dataclass(frozen=True)
class FetchResult:
    run_id: str
    slug: str
    path: Path
    count: int


def utc_now() -> datetime:
    return datetime.now(UTC)


def _ts(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- plan re-validation (R28) ------------------------------------------------------------
def revalidate_plan(plan: Plan, profile: Profile, lock: Lock) -> Plan:
    """A stored plan against TODAY's lock: hash drift -> 5, bad input -> 2, over cap -> 3."""
    if lock.pricing_model != PPE:
        raise HarnessError(EXIT_PRICING, f"{plan.slug}: pricing model {lock.pricing_model!r} is not {PPE}")
    digest = hashlib.sha256((plan.slug + lock.build_number + plan.canonical).encode("utf-8")).hexdigest()
    if digest[:16] != plan.plan_hash:
        raise HarnessError(
            EXIT_DRIFT, f"{plan.slug}: plan {plan.plan_hash} no longer matches the lock; re-plan"
        )
    errors = list(jsonschema.Draft202012Validator(lock.input_schema).iter_errors(plan.input))
    if errors:
        raise HarnessError(EXIT_USAGE, f"{plan.slug}: plan input no longer valid for the lock")
    projected = projected_max(profile, lock, plan.limit)
    if projected > profile.cap_usd_per_run:
        raise HarnessError(
            EXIT_COST,
            f"{plan.slug}: projected ${projected:.5f} exceeds cap ${profile.cap_usd_per_run:.5f} per run",
        )
    return dataclasses.replace(plan, projected_usd=projected, cap_usd=profile.cap_usd_per_run)


# --- live price check (R29) --------------------------------------------------------------
def _current_pricing(actor: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    infos = [p for p in actor.get("pricingInfos") or [] if isinstance(p, dict)]
    if not infos:
        return None
    stamp = _ts(now)

    def started(p: dict[str, Any]) -> str:
        return str(p.get("startedAt") or "")

    live = [p for p in infos if started(p)[:19] + "Z" <= stamp] or infos
    return max(live, key=started)


def check_live_prices(api: ApifyApi, profile: Profile, lock: Lock, now: datetime) -> None:
    actor = api.actor(lock.actor)
    pricing = _current_pricing(actor, now)
    if pricing is None or pricing.get("pricingModel") != PPE:
        raise HarnessError(EXIT_DRIFT, f"{profile.slug}: live pricing model is not {PPE}")
    live = (pricing.get("pricingPerEvent") or {}).get("actorChargeEvents") or {}

    def price(event: str) -> Decimal:
        entry = live.get(event)
        value = entry.get("eventPriceUsd") if isinstance(entry, dict) else None
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise HarnessError(EXIT_DRIFT, f"{profile.slug}: event {event!r} has no flat live price")
        return Decimal(str(value))

    for event in profile.per_item_events:
        if price(event) > Decimal(str(lock.events[event])):
            raise HarnessError(EXIT_DRIFT, f"{profile.slug}: price of event {event!r} rose since the lock")
    for name in START_EVENTS:
        if name in live:
            memory = (actor.get("defaultRunOptions") or {}).get("memoryMbytes") or 1024
            fee = price(name) * max(1, math.ceil(Decimal(str(memory)) / 1024))
            if fee > Decimal(str(lock.start_fee_usd)):
                raise HarnessError(EXIT_DRIFT, f"{profile.slug}: actor start fee rose since the lock")
            break


# --- run -----------------------------------------------------------------------------------
def _usd(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _finished_entry(run: dict[str, Any], run_id: str, now: datetime) -> dict[str, Any]:
    dataset = run.get("defaultDatasetId")
    return {
        "event": "finished",
        "ts": _ts(now),
        "run_id": run_id,
        "status": run["status"],
        "charged_usd": _usd(run.get("usageTotalUsd")),
        "dataset_id": dataset if isinstance(dataset, str) and dataset else None,
    }


def run(
    plan: Plan,
    profile: Profile,
    lock: Lock,
    harness: Harness,
    api: ApifyApi,
    ledger: Ledger,
    *,
    fresh: bool = False,
    now: Callable[[], datetime] = utc_now,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    deadline_s: float = DEFAULT_DEADLINE_S,
) -> RunResult:
    if not fresh:  # R27: a free reuse is never refused by a full month
        hit = ledger.find_succeeded(plan.plan_hash)
        if hit:
            return RunResult(hit["run_id"], hit["dataset_id"], "SUCCEEDED", hit["charged_usd"], reused=True)

    with ledger.locked():  # R26: check -> start -> `started` is one critical section
        mtd = ledger.month_to_date(now())
        if mtd + plan.projected_usd > harness.monthly_usd:
            raise HarnessError(
                EXIT_COST,
                f"monthly cap ${harness.monthly_usd:.2f} would be exceeded "
                f"(spent/committed ${mtd:.5f} + projected ${plan.projected_usd:.5f})",
            )
        check_live_prices(api, profile, lock, now())
        started = api.start_run(
            lock.actor_id, plan.input, build=lock.build_number, max_total_charge_usd=plan.cap_usd
        )
        run_id = validate_run_id(str(started.get("id", "")))
        ledger.append(
            {
                "event": "started",
                "ts": _ts(now()),
                "slug": plan.slug,
                "plan_hash": plan.plan_hash,
                "run_id": run_id,
                "build": lock.build_number,
                "projected_usd": plan.projected_usd,
                "cap_usd": plan.cap_usd,
            }
        )

    deadline = clock() + deadline_s
    while True:
        current = api.get_run(run_id, wait_s=60)
        if current.get("status") in TERMINAL:
            break
        if clock() >= deadline:
            raise HarnessError(
                EXIT_FAILURE, f"run {run_id} still running at the deadline; `ledger reconcile` later"
            )
        sleep(POLL_PAUSE_S)

    entry = _finished_entry(current, run_id, now())
    ledger.close(entry)
    result = RunResult(run_id, entry["dataset_id"], entry["status"], entry["charged_usd"])
    if result.status != "SUCCEEDED":
        raise HarnessError(EXIT_UPSTREAM, f"run {run_id} ended {result.status}")
    return result


def reconcile(ledger: Ledger, api: ApifyApi, *, now: Callable[[], datetime] = utc_now) -> list[str]:
    """Append `finished` lines for open runs that are terminal by now. Returns the run ids closed."""
    closed: list[str] = []
    for started in ledger.open_runs():
        run_id = started["run_id"]
        current = api.get_run(run_id, wait_s=0)
        if current.get("status") in TERMINAL and ledger.close(_finished_entry(current, run_id, now())):
            closed.append(run_id)
    return closed


# --- fetch -----------------------------------------------------------------------------------
def fetch(run_id: str, harness: Harness, api: ApifyApi, ledger: Ledger) -> FetchResult:
    validate_run_id(run_id)
    entry = ledger.runs().get(run_id)
    if entry is None:
        raise HarnessError(EXIT_USAGE, f"run {run_id} is not in the ledger")
    slug = entry["started"]["slug"]
    fin = entry["finished"]
    dataset_id = fin["dataset_id"] if fin else None
    if not dataset_id:
        current = api.get_run(run_id, wait_s=0)
        dataset_id = current.get("defaultDatasetId")
        if not isinstance(dataset_id, str) or not dataset_id:
            raise HarnessError(EXIT_FAILURE, f"run {run_id} has no dataset yet")
    out_dir = harness.data_root() / "raw" / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{run_id}.jsonl"
    count = 0
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=f".{run_id}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            for item in api.iter_dataset_items(dataset_id):
                f.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n")
                count += 1
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return FetchResult(run_id, slug, path, count)


# --- refresh ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class RefreshResult:
    plan: Plan
    run: RunResult
    fetched: FetchResult
    normalized: NormalizeResult


def refresh(
    slug: str,
    knobs: dict[str, str],
    harness: Harness,
    harness_path: Path,
    api: ApifyApi,
    ledger: Ledger,
    *,
    fresh: bool = False,
    **run_kw: Any,
) -> RefreshResult:
    """plan -> run -> fetch -> normalize."""
    root = Path(harness_path).parent
    profile = load_profile(root / "actors" / f"{slug}.toml")
    lock = load_lock(root / "actors" / f"{slug}.lock.json")
    plan = make_plan(profile, lock, knobs, harness.knobs)
    write_plan(harness.state_root(), plan)
    result = run(plan, profile, lock, harness, api, ledger, fresh=fresh, **run_kw)
    fetched = fetch(result.run_id, harness, api, ledger)
    return RefreshResult(plan, result, fetched, normalize_run(harness, root, result.run_id))
