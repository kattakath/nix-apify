"""Capped runs: reuse -> monthly check -> live price check -> start -> wait -> ledger -> fetch."""

from __future__ import annotations

import dataclasses
import json
import os
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import jsonschema

from nix_apify import compute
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
from nix_apify.filter import preflight, preflight_filter
from nix_apify.ledger import (
    COMPUTE_FIELDS,
    PRICE_FIELDS,
    SETTLE_EPSILON,
    TERMINAL,
    Ledger,
    Prices,
    charge_unsettled,
    prices_of_lock,
    run_line_fields,
    same_charge,
    validate_run_id,
)
from nix_apify.normalize import NormalizeResult, canonical_ts, normalize_run, write_run_context
from nix_apify.plan import (
    Plan,
    check_cap,
    check_minimal_cap,
    check_required_input,
    make_plan,
    plan_hash_of,
    write_plan,
)
from nix_apify.pricing import (
    COMPUTE,
    PPE,
    current_pricing,
    minimal_max_charge,
    platform_usage_paid_by_user,
    resolve_events,
    start_fee,
)
from nix_apify.profile import (
    Lock,
    Profile,
    check_pricing_model,
    load_lock,
    load_profile,
    validate_against_lock,
)
from nix_apify.transforms import iso_utc, month_key

DEFAULT_DEADLINE_S = 3600
POLL_PAUSE_S = 2.0
# the gap between two reads that must agree before a charge is confirmed (`_settled`, `settle_month`).
# Apify gives no fixed delay: usageTotalUsd "can still change after the run finishes, while Apify accounts
# for the last charged events" (docs.apify.com/integrations/whitelabel), so agreement plus
# accountedChargedEventCounts (`_accounted`) decide, and this only spaces the reads
SETTLE_S = 10.0
SETTLE_POLLS = 3  # extra re-reads, SETTLE_S apart, while the charge is unconfirmed or still unsettled


@dataclass(frozen=True)
class RunResult:
    run_id: str
    dataset_id: str | None
    status: str
    charged_usd: float | None
    reused: bool = False
    unsettled: bool = False  # the recorded charge is not settled yet: it counts at the per-run cap


@dataclass(frozen=True)
class FetchResult:
    run_id: str
    slug: str
    path: Path
    count: int


def utc_now() -> datetime:
    return datetime.now(UTC)


def ts(moment: datetime) -> str:
    return iso_utc(moment)


# --- plan re-validation (R28) ------------------------------------------------------------
def revalidate_plan(plan: Plan, profile: Profile, lock: Lock) -> Plan:
    """A stored plan against TODAY's lock: hash drift -> 5, bad input -> 2, over cap -> 3. A compute plan
    must also carry today's profile memory and timeout (5 when the profile was resized: re-plan)."""
    check_pricing_model(plan.slug, lock)
    validate_against_lock(profile, lock)  # one home for the profile <-> lock agreement rules
    if (plan.memory_mbytes, plan.timeout_secs) != (profile.memory_mbytes, profile.timeout_secs):
        raise HarnessError(
            EXIT_DRIFT, f"{plan.slug}: plan {plan.plan_hash} memory/timeout differ from the profile; re-plan"
        )
    hashed = plan_hash_of(plan.slug, lock.build_number, plan.canonical, plan.memory_mbytes, plan.timeout_secs)
    if hashed != plan.plan_hash:
        raise HarnessError(
            EXIT_DRIFT, f"{plan.slug}: plan {plan.plan_hash} no longer matches the lock; re-plan"
        )
    check_required_input(profile, plan.input)  # a plan stored before the profile required a knob
    errors = list(jsonschema.Draft202012Validator(lock.input_schema).iter_errors(plan.input))
    if errors:
        raise HarnessError(EXIT_USAGE, f"{plan.slug}: plan input no longer valid for the lock")
    projected = projected_max(profile, lock, plan.limit)
    check_cap(profile, lock, projected)
    return dataclasses.replace(plan, projected_usd=projected, cap_usd=profile.cap_usd_per_run)


# --- live price check (R29, R40) -----------------------------------------------------------
def check_live_prices(api: ApifyApi, profile: Profile, lock: Lock, now: datetime) -> None:
    actor = api.actor(lock.actor)
    # I4: prices are read by name but the run starts by id; both must name the same Actor
    if actor.get("id") != lock.actor_id:
        raise HarnessError(EXIT_DRIFT, f"{profile.slug}: actor identity changed since the lock (id differs)")
    compute.check_not_owner(actor, api.me(), profile.slug)  # an Actor you own runs in compute mode only
    pricing = current_pricing(actor, now)
    if pricing is None or pricing.get("pricingModel") != PPE:
        raise HarnessError(EXIT_DRIFT, f"{profile.slug}: live pricing model is not {PPE}")
    if platform_usage_paid_by_user(pricing):
        raise HarnessError(
            EXIT_PRICING, f"{profile.slug}: platform usage billed to the user: not projectable in v1"
        )
    readable, minimal = minimal_max_charge(pricing)
    if not readable:
        raise HarnessError(EXIT_DRIFT, f"{profile.slug}: live minimalMaxTotalChargeUsd is unreadable")
    check_minimal_cap(profile, minimal)
    charge = (pricing.get("pricingPerEvent") or {}).get("actorChargeEvents")
    charge = charge if isinstance(charge, dict) else {}
    resolved = resolve_events(actor, charge)  # the shared resolver: flat, or the user's tier / worst case
    for event in profile.per_item_events:
        priced = resolved.get(event)
        if priced is None:
            raise HarnessError(EXIT_DRIFT, f"{profile.slug}: event {event!r} has no readable live price")
        if priced[0] > Decimal(str(lock.events[event])):
            raise HarnessError(EXIT_DRIFT, f"{profile.slug}: price of event {event!r} rose since the lock")
    fee = start_fee(actor, charge)
    if fee is None:
        raise HarnessError(EXIT_DRIFT, f"{profile.slug}: live start fee (or default memory) is unreadable")
    if fee[0] > Decimal(str(lock.start_fee_usd)):
        raise HarnessError(EXIT_DRIFT, f"{profile.slug}: actor start fee rose since the lock")


# --- run -----------------------------------------------------------------------------------
def _usd(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


MAX_COUNTED_EVENTS = 256


def _event_counts(run: dict[str, Any]) -> dict[str, Any] | None:
    """The run's chargedEventCounts, or None when it is missing, not an object, too large to record, or
    ANY entry is unreadable (a name and a finite count >= 0): partial counts would understate the floor."""
    raw = run.get("chargedEventCounts")
    if not isinstance(raw, dict) or len(raw) > MAX_COUNTED_EVENTS:
        return None
    for name, count in raw.items():
        n = _usd(count)  # the same "a JSON number, not a bool" reading
        if not (isinstance(name, str) and 0 < len(name) <= 256 and n is not None and 0 <= n < float("inf")):
            return None
    return dict(raw)


def _charge(run: dict[str, Any]) -> tuple[float | None, dict[str, Any] | None]:
    """(usageTotalUsd, chargedEventCounts). Counts that are ABSENT (missing or null) on a run that
    charged exactly $0 read as `{}`, nothing charged, so the run can settle at $0 once two reads agree;
    absent counts beside a charge, or unreadable ones, stay None (unsettled)."""
    charged, counts = _usd(run.get("usageTotalUsd")), _event_counts(run)
    if counts is None and charged == 0 and run.get("chargedEventCounts") is None:
        counts = {}
    return charged, counts


def _with_counts(entry: dict[str, Any], counts: dict[str, Any] | None) -> dict[str, Any]:
    """Unreadable counts are left out, never recorded as `{}`: the line then stays unsettled."""
    return entry if counts is None else {**entry, "charged_event_counts": counts}


def _accounted(run: dict[str, Any]) -> bool:
    """Has Apify accounted every charged event for billing? `accountedChargedEventCounts` (pay-per-event
    runs only) counts the charges already accounted; until it covers `chargedEventCounts`, `usageTotalUsd`
    can still rise (docs.apify.com/api/v2/actor-run-get; docs.apify.com/integrations/whitelabel: "The value
    can still change after the run finishes, while Apify accounts for the last charged events"). An event
    missing from the map has 0 accounted. No map at all (compute runs, or not reported): no signal, so two
    agreeing reads must do. Unreadable: not accounted (fail closed)."""
    accounted = run.get("accountedChargedEventCounts")
    if accounted is None:
        return True
    counts = _event_counts(run)
    if not isinstance(accounted, dict) or counts is None:
        return False
    for name, n in counts.items():
        got = _usd(accounted.get(name, 0))
        if got is None or got + SETTLE_EPSILON < float(n):
            return False
    return True


def _agree(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Two terminal reads show the same charge and the same charged event counts."""
    (ca, na), (cb, nb) = _charge(a), _charge(b)
    if ca is None or cb is None or abs(ca - cb) > SETTLE_EPSILON:
        return False
    return na == nb


def _matches(line: dict[str, Any], run: dict[str, Any]) -> bool:
    """A recorded charge line shows the same charge and counts as this read."""
    charged, counts = _charge(run)
    return charged is not None and same_charge(line, _with_counts({"charged_usd": charged}, counts))


def _finished_entry(run: dict[str, Any], run_id: str, now: datetime, confirmed: bool) -> dict[str, Any]:
    dataset = run.get("defaultDatasetId")
    charged, counts = _charge(run)
    entry = {
        "event": "finished",
        "ts": ts(now),
        "run_id": run_id,
        "status": run["status"],
        "charged_usd": charged,
        "dataset_id": dataset if isinstance(dataset, str) and dataset else None,
        "confirmed": confirmed,
    }
    return _with_counts(entry, counts)


def _settle_entry(run: dict[str, Any] | None, run_id: str, now: datetime, confirmed: bool) -> dict[str, Any]:
    """A `settled` line from a read; None: the run is running again, so its charge is not final."""
    charged, counts = _charge(run) if run is not None else (None, None)
    entry = {
        "event": "settled",
        "ts": ts(now),
        "run_id": run_id,
        "charged_usd": charged,
        "confirmed": confirmed,
    }
    return _with_counts(entry, counts)


def _settled(
    api: ApifyApi,
    run_id: str,
    first: dict[str, Any],
    sleep: Callable[[float], None],
    settle_s: float | None,
    polls: int = SETTLE_POLLS,
    prices: Prices | None = None,
) -> tuple[dict[str, Any], bool]:
    """Re-read a terminal run after the settle delay, never trusting the first terminal read: a figure is
    CONFIRMED when two terminal reads one delay apart agree (charge and counts) and Apify has accounted
    every charged event (`_accounted`). While it is unconfirmed or still unsettled under the ledger's rule
    (at the run's projection prices), poll up to `polls` more times. Returns (last read, confirmed)."""
    delay = SETTLE_S if settle_s is None else settle_s
    current, confirmed = first, False
    for _attempt in range(1 + max(0, polls)):
        sleep(delay)
        again = api.get_run(run_id, wait_s=0)
        if again.get("status") not in TERMINAL:
            continue
        previous, current = current, again
        confirmed = _agree(previous, current) and _accounted(current)
        if confirmed and not charge_unsettled(*_charge(current), prices):
            break
    return current, confirmed


def _unknown(intent_id: str, why: str) -> HarnessError:
    return HarnessError(
        EXIT_FAILURE,
        f"{why}: outcome unknown; `ledger reconcile` resolves it when exactly one run matches, else check "
        f"the Apify console; intent {intent_id} stays counted "
        f"until `ledger resolve {intent_id} --run-id R` or `--no-run`",
    )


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
    settle_s: float | None = None,
    settle_polls: int = SETTLE_POLLS,
    reserve_usd: float = 0.0,
    pipeline_id: str | None = None,
    hold: bool = True,
) -> RunResult:
    """`reserve_usd`: a pipeline's source run also holds room in the month for the enrich run's cap, so the
    pair never starts when the second could not. `pipeline_id`: written on both ledger lines. `hold=False`
    (a pipeline side, whose gate runs on the merged line): the filter must load, but the profile's [map]
    need not carry the `require_any` fields; the pipeline checks them against both maps."""
    # library callers cannot skip it; refuses even a free reuse, since the reused rows are normalized next
    if hold:
        preflight(harness, profile)
    elif pipeline_id is None:
        raise HarnessError(EXIT_USAGE, "run(hold=False) is for a pipeline side only")
    else:
        preflight_filter(harness)

    def reuse() -> RunResult | None:
        hit = None if fresh else ledger.find_succeeded(plan.plan_hash)
        if hit:
            return RunResult(
                hit["run_id"],
                hit["dataset_id"],
                "SUCCEEDED",
                hit["charged_usd"],
                reused=True,
                unsettled=hit["unsettled"],
            )
        return None

    # R27: a free reuse is never refused by a full month
    if (hit := reuse()) is not None:
        return hit

    with ledger.locked():  # R26: check -> intent -> start -> `started` is one critical section
        if (hit := reuse()) is not None:  # a concurrent run of this plan may have landed meanwhile
            return hit
        # R39: the month admits a run at its per-run cap, the bound the server enforces; the projection can
        # be exceeded by charges outside the profile (one-time or unlisted events) up to that cap
        mtd = ledger.month_to_date(now())
        if mtd + plan.cap_usd + reserve_usd > harness.monthly_usd:
            reserved = f" + reserved ${reserve_usd:.5f}" if reserve_usd else ""
            raise HarnessError(
                EXIT_COST,
                f"monthly cap ${harness.monthly_usd:.2f} would be exceeded "
                f"(spent/committed ${mtd:.5f} + per-run cap ${plan.cap_usd:.5f}{reserved})",
            )
        if harness.weekly_usd is not None:  # same rule per ISO week (UTC); a free reuse returned above
            wtd = ledger.week_to_date(now())
            if wtd + plan.cap_usd + reserve_usd > harness.weekly_usd:
                reserved = f" + reserved ${reserve_usd:.5f}" if reserve_usd else ""
                raise HarnessError(
                    EXIT_COST,
                    f"weekly cap ${harness.weekly_usd:.2f} would be exceeded "
                    f"(spent/committed this ISO week ${wtd:.5f} + per-run cap ${plan.cap_usd:.5f}{reserved})",
                )
        if lock.pricing_model == COMPUTE:  # your own Actor: owner, pricing model and $/CU re-checked
            # the size sent is the only server bound: it must be bounded and fit the cap the month admitted
            compute.check_fits(
                plan.memory_mbytes, plan.timeout_secs, float(lock.compute_unit_usd), plan.cap_usd, plan.slug
            )
            compute.check_live(api, plan.slug, lock, harness.compute_unit_usd)
            cap: dict[str, Any] = {"memory_mbytes": plan.memory_mbytes, "timeout_secs": plan.timeout_secs}
        else:
            check_live_prices(api, profile, lock, now())
            cap = {"max_total_charge_usd": plan.cap_usd}
        prices = prices_of_lock(lock)
        # the settled rule's basis (ledger.charge_unsettled): PPE prices, or the compute mode and size
        projected = run_line_fields(lock, plan.memory_mbytes, plan.timeout_secs)
        intent_id = uuid.uuid4().hex
        tag = {} if pipeline_id is None else {"pipeline_id": pipeline_id}
        # display only (never summed): what the month check above admitted, this cap + the reserved one
        reserved = {"reserved_usd": plan.cap_usd + reserve_usd} if reserve_usd else {}
        ledger.append(  # write-ahead: a lost response or a crash still counts the run (R30)
            {
                "event": "starting",
                "ts": ts(now()),
                "intent_id": intent_id,
                "slug": plan.slug,
                "plan_hash": plan.plan_hash,
                **tag,
                "build": lock.build_number,
                "projected_usd": plan.projected_usd,
                "cap_usd": plan.cap_usd,
                **reserved,
                **projected,
            }
        )
        try:
            started = api.start_run(lock.actor_id, plan.input, build=lock.build_number, **cap)
        except HarnessError as err:
            if err.unprocessed:  # provably rejected before any run existed
                ledger.append({"event": "cancelled", "ts": ts(now()), "intent_id": intent_id})
                raise
            raise _unknown(intent_id, err.msg) from None
        try:
            run_id = validate_run_id(str(started.get("id", "")))
            ledger.append(
                {
                    "event": "started",
                    "ts": ts(now()),
                    "intent_id": intent_id,
                    "slug": plan.slug,
                    "plan_hash": plan.plan_hash,
                    **tag,
                    "run_id": run_id,
                    "build": lock.build_number,
                    "projected_usd": plan.projected_usd,
                    "cap_usd": plan.cap_usd,
                    **projected,
                }
            )
        except HarnessError:
            raise _unknown(intent_id, "the start response was unusable or could not be recorded") from None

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

    # still unsettled after the polls: `finished` is written anyway and counts at the cap until reconcile
    current, confirmed = _settled(api, run_id, current, sleep, settle_s, settle_polls, prices)
    entry = _finished_entry(current, run_id, now(), confirmed)
    ledger.close(entry)
    _charged, unsettled, _cap = ledger.charge_status(run_id)
    result = RunResult(
        run_id, entry["dataset_id"], entry["status"], entry["charged_usd"], unsettled=unsettled
    )
    if result.status != "SUCCEEDED":
        raise HarnessError(EXIT_UPSTREAM, f"run {run_id} ended {result.status}")
    return result


def reconcile(
    ledger: Ledger,
    api: ApifyApi,
    *,
    now: Callable[[], datetime] = utc_now,
    sleep: Callable[[float], None] = time.sleep,
    settle_s: float | None = None,
    settle_polls: int = SETTLE_POLLS,
) -> list[str]:
    """Append `finished` lines for open runs that are terminal by now. Returns the run ids closed."""
    closed: list[str] = []
    for run_id, run in ledger.runs().items():
        if run["finished"] is not None:
            continue
        current = api.get_run(run_id, wait_s=0)
        if current.get("status") not in TERMINAL:
            continue
        current, confirmed = _settled(
            api, run_id, current, sleep, settle_s, settle_polls, ledger.prices_of(run)
        )
        if ledger.close(_finished_entry(current, run_id, now(), confirmed)):
            closed.append(run_id)
    return closed


@dataclass(frozen=True)
class SettleReport:
    checked: int  # closed runs of this month re-read
    settled: int  # `settled` lines appended
    unsettled: int  # closed runs of this month still counted at their cap


def _reread(api: ApifyApi, run_id: str) -> dict[str, Any] | None:
    """The live run, or None when it is gone (HTTP 404, e.g. past retention: it keeps its recorded line)."""
    try:
        return api.get_run(run_id, wait_s=0)
    except HarnessError as err:
        if err.status == 404:
            return None
        raise  # auth, 5xx, network: the operator must see it


def settle_month(
    ledger: Ledger,
    api: ApifyApi,
    *,
    now: Callable[[], datetime] = utc_now,
    sleep: Callable[[float], None] = time.sleep,
    settle_s: float | None = None,
) -> SettleReport:
    """Re-read every CLOSED run whose `started` line is in the current UTC month (no other month) and
    CONFIRM its charge: two terminal reads at least one settle delay apart that agree, with every charged
    event accounted (`_accounted`). The first read is compared with the latest recorded line when that
    line is old enough; otherwise (the figure moved, or the line is too recent) the run is read once more
    after ONE shared delay. A `settled` line is appended when the charge or counts changed, or when an
    unconfirmed (or legacy) line is now confirmed; never below the highest settled charge (`Ledger.settle`).
    A run the API shows as not terminal again (e.g. resurrected) gets a `settled` line with a null charge,
    so it counts at its cap. A terminal run with no charge figure, or one that is gone (HTTP 404), records
    nothing."""
    delay = SETTLE_S if settle_s is None else settle_s
    month = month_key(now())
    checked = settled = 0
    again: list[tuple[str, dict[str, Any]]] = []  # (run id, first read) to read once more after the delay
    for run_id, run in ledger.runs().items():
        if run["finished"] is None or not run["started"]["ts"].startswith(month):
            continue
        checked += 1
        current = _reread(api, run_id)
        if current is None:
            continue
        if current.get("status") not in TERMINAL:  # running again: whatever it shows now is not final
            settled += ledger.settle(_settle_entry(None, run_id, now(), False))
            continue
        if _charge(current)[0] is None:
            continue
        latest = ledger.charge_line(run)  # a closed run always has one: its finished line
        if latest is not None and _matches(latest, current):
            if latest.get("confirmed") is True:
                continue  # nothing changed since a confirmed figure
            aged = (now() - _parse_ts(latest["ts"])).total_seconds() >= delay
            if aged and _accounted(current):  # the recorded read and this one, a delay apart, agree
                settled += ledger.settle(_settle_entry(current, run_id, now(), True))
                continue
        again.append((run_id, current))
    if again:
        sleep(delay)
    for run_id, first in again:
        current = _reread(api, run_id)
        if current is None:
            continue
        if current.get("status") not in TERMINAL:
            settled += ledger.settle(_settle_entry(None, run_id, now(), False))
            continue
        if _charge(current)[0] is None:
            continue
        confirmed = _agree(first, current) and _accounted(current)
        settled += ledger.settle(_settle_entry(current, run_id, now(), confirmed))
    unsettled = sum(
        1
        for run in ledger.runs().values()
        if run["finished"] is not None
        and run["started"]["ts"].startswith(month)
        and ledger.settled_charge(run) is None
    )
    return SettleReport(checked, settled, unsettled)


RESOLVE_SKEW = timedelta(minutes=5)


def _parse_ts(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _check_run_belongs(found: dict[str, Any], start: dict[str, Any], lock: Lock) -> None:
    """A pasted run id must be this intent's run: same actor, same build, started no earlier than the intent."""
    mismatched = []
    if found.get("actId") != lock.actor_id:
        mismatched.append("actId")
    if found.get("buildNumber") != start["build"]:
        mismatched.append("buildNumber")
    try:
        began = _parse_ts(found.get("startedAt"))
        if began.tzinfo is None or began < _parse_ts(start["ts"]) - RESOLVE_SKEW:
            mismatched.append("startedAt")
    except ValueError:
        mismatched.append("startedAt")
    if mismatched:
        raise HarnessError(
            EXIT_USAGE,
            f"run does not belong to intent {start['intent_id']}: mismatched {', '.join(mismatched)}",
        )


def resolve_intent(
    ledger: Ledger,
    api: ApifyApi | None,
    intent_id: str,
    *,
    run_id: str | None,
    lock_for: Callable[[str], Lock] | None = None,
    now: Callable[[], datetime] = utc_now,
) -> None:
    """Operator resolution of a dangling intent: the console showed a run (`run_id`) or none."""
    if run_id is not None:
        validate_run_id(run_id)
        if api is None or lock_for is None:
            raise HarnessError(EXIT_USAGE, "resolving with a run id needs the API and the actor lock")
        peek = ledger._index()[1].get(intent_id)
        if peek is None or peek["resolved"]:
            raise HarnessError(EXIT_USAGE, f"intent {intent_id} is not open")
        start = peek["starting"]
        found = api.get_run(run_id, wait_s=0)  # the run must exist; a typo exits 1 here
        _check_run_belongs(found, start, lock_for(start["slug"]))
    with ledger.locked():
        _runs, intents = ledger._index()
        intent = intents.get(intent_id)
        if intent is None or intent["resolved"]:
            raise HarnessError(EXIT_USAGE, f"intent {intent_id} is not open")
        start = intent["starting"]
        if run_id is None:
            ledger.append({"event": "cancelled", "ts": ts(now()), "intent_id": intent_id})
            return
        if run_id in _runs:
            raise HarnessError(EXIT_USAGE, f"run {run_id} is already in the ledger")
        ledger.append(
            {
                "event": "started",
                "ts": start["ts"],  # stays in the intent's month
                "intent_id": intent_id,
                "slug": start["slug"],
                "plan_hash": start["plan_hash"],
                "run_id": run_id,
                "build": start["build"],
                "projected_usd": start["projected_usd"],
                "cap_usd": start["cap_usd"],
                **{k: start[k] for k in (*PRICE_FIELDS, *COMPUTE_FIELDS, "pipeline_id") if k in start},
            }
        )


@dataclass(frozen=True)
class AutoResolveReport:
    resolved: list[tuple[str, str]]  # (intent id, run id)
    left_open: list[str]  # intents with no match, more than one, or a run another intent also matches


def auto_resolve_intents(
    ledger: Ledger,
    api: ApifyApi,
    lock_for: Callable[[str], Lock],
    *,
    now: Callable[[], datetime] = utc_now,
) -> AutoResolveReport:
    """Resolve each open intent whose run is unambiguous (operator ruling 2026-12-28, fleet audit d4-035).

    A candidate is a run of the token's user that started within RESOLVE_SKEW of the intent line (the
    start request follows that line at once, and is never retried), of the lock's actId and the intent's
    build, started through the API (`meta.origin` API, as `start_run` does), and not already in the
    ledger. An intent resolves only when it has exactly ONE candidate and no other open intent claims
    that run; it then goes through `resolve_intent`, which re-reads the run and re-checks it belongs.
    Anything else stays open, counted at its cap, for `ledger resolve` by hand: a wrong match would move
    money between runs, an open intent only over-counts."""
    known = set(ledger.runs())
    matches: dict[str, list[str]] = {}
    unreadable: list[str] = []
    for start in ledger.open_intents():
        began = _parse_ts(start["ts"])
        try:
            actor_id = lock_for(start["slug"]).actor_id
        except (HarnessError, OSError):  # the profile or its lock is gone: leave it to `ledger resolve`
            unreadable.append(start["intent_id"])
            continue
        matches[start["intent_id"]] = [
            str(r.get("id"))
            for r in api.iter_runs_started(ts(began - RESOLVE_SKEW), ts(began + RESOLVE_SKEW))
            if r.get("actId") == actor_id
            and r.get("buildNumber") == start["build"]
            and isinstance(r.get("meta"), dict)
            and r["meta"].get("origin") == "API"
            and r.get("id") not in known
        ]
    claims: dict[str, int] = {}
    for found in matches.values():
        for run_id in set(found):
            claims[run_id] = claims.get(run_id, 0) + 1
    resolved: list[tuple[str, str]] = []
    left_open: list[str] = list(unreadable)
    for intent_id, found in matches.items():
        if len(found) == 1 and claims[found[0]] == 1:
            try:
                resolve_intent(ledger, api, intent_id, run_id=found[0], lock_for=lock_for, now=now)
            except HarnessError as err:
                if err.code != EXIT_USAGE:  # auth, 5xx, network: the operator must see it
                    raise
                left_open.append(intent_id)  # the re-read run did not belong after all
                continue
            resolved.append((intent_id, found[0]))
        else:
            left_open.append(intent_id)
    return AutoResolveReport(resolved, left_open)


# --- fetch -----------------------------------------------------------------------------------
def fetch(
    run_id: str,
    harness: Harness,
    api: ApifyApi,
    ledger: Ledger,
    *,
    now: Callable[[], datetime] = utc_now,
    sleep: Callable[[float], None] = time.sleep,
    settle_s: float | None = None,
    settle_polls: int = SETTLE_POLLS,
) -> FetchResult:
    validate_run_id(run_id)
    entry = ledger.runs().get(run_id)
    if entry is None:
        raise HarnessError(EXIT_USAGE, f"run {run_id} is not in the ledger")
    slug = entry["started"]["slug"]
    fin = entry["finished"]
    # the run object, always: its finishedAt is the run context normalize reads (never the wall clock)
    current = api.get_run(run_id, wait_s=0)
    if fin is None:  # open line: only a terminal run may be downloaded, and it gets closed first
        status = current.get("status")
        if status not in TERMINAL:
            raise HarnessError(EXIT_FAILURE, f"run {run_id} is still {status}; fetch it when it has ended")
        current, confirmed = _settled(
            api, run_id, current, sleep, settle_s, settle_polls, ledger.prices_of(entry)
        )
        fin = _finished_entry(current, run_id, now(), confirmed)
        ledger.close(fin)
    if fin["status"] != "SUCCEEDED":
        raise HarnessError(EXIT_UPSTREAM, f"run {run_id} ended {fin['status']}; nothing to fetch")
    dataset_id = fin["dataset_id"]
    if not dataset_id:
        raise HarnessError(EXIT_FAILURE, f"run {run_id} has no dataset")
    if canonical_ts(current.get("finishedAt")) is None:
        raise HarnessError(
            EXIT_FAILURE, f"run {run_id}: finishedAt is missing or unreadable; nothing fetched"
        )
    out_dir = harness.data_root() / "raw" / slug
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{run_id}.jsonl"
    count = 0
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=f".{run_id}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            for item in api.iter_dataset_items(dataset_id):
                try:
                    f.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + "\n")
                except ValueError:
                    raise HarnessError(EXIT_FAILURE, f"dataset item {count} is not strict JSON") from None
                count += 1
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    # after the rows: a raw file without its sidecar is refused by normalize ("re-fetch"), never misread
    write_run_context(path, {**current, "id": run_id})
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
    preflight(harness, profile)  # before the plan file, the ledger lock and every request
    lock = load_lock(root / "actors" / f"{slug}.lock.json")
    plan = make_plan(profile, lock, knobs, harness.knobs)
    write_plan(harness.state_root(), plan)
    result = run(plan, profile, lock, harness, api, ledger, fresh=fresh, **run_kw)
    fetched = fetch(result.run_id, harness, api, ledger)
    return RefreshResult(plan, result, fetched, normalize_run(harness, root, result.run_id))
