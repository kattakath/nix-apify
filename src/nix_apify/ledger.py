"""Append-only run ledger ($STATE/ledger.jsonl) with an flock that serialises the cap check.

A `starting`/`started` line carries the per-run cap (the server-enforced `maxTotalChargeUsd`), the
projection and the prices it was projected with; a `finished` line fills in the actual and the run's
charged event counts, and later `settled` lines (from `ledger reconcile`) re-read that charge. Until a
run's latest charge is SETTLED (it covers its own counts at those prices: `charge_unsettled`) it counts
at its CAP, the only enforced worst case (R39); once settled it counts at its HIGHEST settled figure.
A compute run (your own Actor) records its mode and size instead of prices, is settled once its charge
is reported and above $0, and always counts at max(cap, highest settled). Every charge line also records
`confirmed`: two terminal reads a settle delay apart agreed and Apify had accounted every charged event;
an unconfirmed line (or one from before the field) is unsettled whatever its figure. Nothing is ever rewritten. Month = UTC month of the `started` line.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import jsonschema

from nix_apify.config import schema_path
from nix_apify.errors import EXIT_FAILURE, EXIT_USAGE, HarnessError
from nix_apify.pricing import COMPUTE, MAX, START_EVENTS
from nix_apify.transforms import month_key, week_key

RUN_ID_RE = re.compile(r"[A-Za-z0-9]{1,64}")
TERMINAL = ("SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED")


# (start fee, event -> price, price tier) a PPE run was projected with; a compute run's basis is the
# string COMPUTE (its lines carry COMPUTE_FIELDS instead): the settled rule dispatches on it
Prices = tuple[float, dict[str, float], str] | str
SETTLE_EPSILON = 1e-9
PRICE_FIELDS = ("start_fee_usd", "event_prices", "price_tier")  # on PPE starting/started lines
COMPUTE_FIELDS = ("pricing_model", "memory_mbytes", "timeout_secs", "compute_unit_usd")  # compute lines


def price_fields(prices: Prices) -> dict[str, Any]:
    fee, events, tier = prices
    return {"start_fee_usd": fee, "event_prices": events, "price_tier": tier}


def prices_of_lock(lock: Any) -> Prices:
    """A lock's projection prices, as recorded on the run line and read back as the legacy fallback."""
    if lock.pricing_model == COMPUTE:
        return COMPUTE
    return float(lock.start_fee_usd), {k: float(v) for k, v in lock.events.items()}, str(lock.price_tier)


def run_line_fields(lock: Any, memory_mbytes: int | None, timeout_secs: int | None) -> dict[str, Any]:
    """What a starting/started line records about the run's pricing: the PPE projection prices, or the
    compute mode and size with its $/CU (the settled rule reads the mode back from the line)."""
    prices = prices_of_lock(lock)
    if prices != COMPUTE:
        return price_fields(prices)
    return {
        "pricing_model": COMPUTE,
        "memory_mbytes": memory_mbytes,
        "timeout_secs": timeout_secs,
        "compute_unit_usd": float(lock.compute_unit_usd),
    }


def _counted(counts: dict[str, Any]) -> dict[str, Any]:
    """The charged events other than the start event (that one is the start fee)."""
    return {name: n for name, n in counts.items() if name not in START_EVENTS}


def _charged_any(counts: dict[str, Any]) -> bool:
    """Did the run charge any event at all (the start event included)?"""
    return any(float(n) > 0 for n in counts.values())


def charge_floor(counts: dict[str, Any], prices: Prices) -> float:
    """What the counted events cost at least: the start fee + count x price per priced event (an
    unpriced event adds 0). A MAX-tier lock holds the WORST tier price, not the user's, so its events
    add 0 and the floor is the start fee."""
    fee, events, tier = prices
    if tier == MAX:
        return fee
    return fee + sum(float(n) * float(events[name]) for name, n in _counted(counts).items() if name in events)


def charge_unsettled(charged: Any, counts: Any, prices: Prices | None) -> bool:
    """THE settled rule (month-to-date, the post-run polls, reconcile, summaries). A charge is unsettled
    when there is no figure, no readable counts, or the figure does not cover its own counts at the
    projection prices; a run that charged an event the floor prices at 0 (every event under a MAX-tier
    lock, an event the lock does not price under any tier) must cost strictly MORE than the floor.
    A $0 figure with no event counted above 0 (the start event included) is settled: nothing was charged.
    Without prices (a legacy line and no lock to read) only a $0 figure is unsettled.
    A COMPUTE run has no events to cover: it is unsettled until its figure is reported and above $0."""
    if prices == COMPUTE:
        return charged is None or float(charged) <= 0
    if charged is None or not isinstance(counts, dict):
        return True
    if prices is None:
        return charged == 0
    charged = float(charged)
    if charged <= SETTLE_EPSILON and not _charged_any(counts):
        # a run that charged NOTHING (no event counted above 0, the start event included: e.g. it failed
        # on bad input before the start event) owes nothing; the start fee is in the floor only once
        # charged. Settling still needs `confirmed` (two agreeing reads), so a $0 that is merely
        # preliminary with no event reported yet stays at the cap until reads agree.
        return False
    floor = charge_floor(counts, prices)
    if charged + SETTLE_EPSILON < floor:
        return True
    # events the floor priced at 0 (all of them under MAX; any the lock does not price under every tier)
    # have landed only if the charge is strictly above the floor
    fee, events, tier = prices
    zero_priced = [n for name, n in _counted(counts).items() if tier == MAX or name not in events]
    return sum(float(n) for n in zero_priced) > 0 and charged <= floor + SETTLE_EPSILON


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise HarnessError(EXIT_USAGE, "run id must be 1-64 alphanumeric characters")
    return run_id


def _validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(schema_path("ledger-entry.v1.json").read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


class Ledger:
    def __init__(self, path: Path, lock_prices: Callable[[str], Prices | None] | None = None) -> None:
        """`lock_prices(slug)`: today's lock prices, the fallback for a run line written before the
        projection prices were recorded on it (None when there is no readable lock)."""
        self.path = Path(path)
        self._lock_path = self.path.with_name("ledger.lock")
        self._lock_prices = lock_prices

    @contextmanager
    def locked(self, blocking: bool = True) -> Iterator[None]:
        """Exclusive flock held across the monthly check -> start_run -> `started` append."""
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self._lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            yield
        finally:
            os.close(fd)  # closing releases the flock

    def append(self, entry: dict[str, Any]) -> None:
        errors = list(_validator().iter_errors(entry))
        if errors:
            raise HarnessError(EXIT_FAILURE, f"ledger entry invalid: {errors[0].message[:120]}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o644)
        try:
            os.write(fd, data)  # one write: O_APPEND keeps concurrent lines whole
            os.fsync(fd)
        finally:
            os.close(fd)

    def entries(self) -> list[dict[str, Any]]:
        """Every line, validated. A corrupt line is a hard failure naming its number."""
        if not self.path.exists():
            return []
        validator = _validator()
        out: list[dict[str, Any]] = []
        with open(self.path, encoding="utf-8", newline="\n") as f:
            for n, line in enumerate(f, 1):
                try:
                    entry = json.loads(line)
                except ValueError:
                    raise HarnessError(EXIT_FAILURE, f"ledger line {n} is corrupt (not JSON)") from None
                if not validator.is_valid(entry):
                    raise HarnessError(EXIT_FAILURE, f"ledger line {n} is corrupt (schema)")
                out.append(entry)
        return out

    def _index(self) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        """(runs, intents). run: {"started", "finished"|None, "settled": [lines, in order]};
        intent: {"starting", "resolved"}.

        First `finished` wins; a started/cancelled line that names no known intent, or a
        finished/settled line that names no started run, is corruption."""
        runs: dict[str, dict[str, Any]] = {}
        intents: dict[str, dict[str, Any]] = {}
        for n, e in enumerate(self.entries(), 1):
            kind = e["event"]
            if kind == "starting":
                if e["intent_id"] in intents:
                    raise HarnessError(EXIT_FAILURE, f"ledger line {n}: duplicate intent")
                intents[e["intent_id"]] = {"starting": e, "resolved": False}
            elif kind == "cancelled":
                if e["intent_id"] not in intents:
                    raise HarnessError(EXIT_FAILURE, f"ledger line {n}: cancelled without a starting line")
                intents[e["intent_id"]]["resolved"] = True
            elif kind == "started":
                rid = e["run_id"]
                if rid in runs:
                    raise HarnessError(EXIT_FAILURE, f"ledger line {n}: duplicate started for a run")
                if "intent_id" in e:
                    if e["intent_id"] not in intents:
                        raise HarnessError(EXIT_FAILURE, f"ledger line {n}: started names an unknown intent")
                    intents[e["intent_id"]]["resolved"] = True
                runs[rid] = {"started": e, "finished": None, "settled": []}
            else:
                rid = e["run_id"]
                if rid not in runs:
                    raise HarnessError(EXIT_FAILURE, f"ledger line {n}: {kind} without a started line")
                if kind == "settled":
                    runs[rid]["settled"].append(e)
                elif runs[rid]["finished"] is None:
                    runs[rid]["finished"] = e
        return runs, intents

    def runs(self) -> dict[str, dict[str, Any]]:
        return self._index()[0]

    def open_intents(self) -> list[dict[str, Any]]:
        """Intents with neither a `started` nor a `cancelled` line: a run may exist; counted at its cap."""
        return [i["starting"] for i in self._index()[1].values() if not i["resolved"]]

    @staticmethod
    def charge_line(run: dict[str, Any]) -> dict[str, Any] | None:
        """The line holding the run's latest charge: its last `settled`, else its `finished`, else None."""
        return run["settled"][-1] if run["settled"] else run["finished"]

    def prices_of(self, run: dict[str, Any]) -> Prices | None:
        """The prices the run was projected with (its started line), else today's lock, else None.
        A compute line returns COMPUTE (its mode is on the line, never read from a lock)."""
        started = run["started"]
        if started.get("pricing_model") == COMPUTE:
            return COMPUTE
        if all(k in started for k in PRICE_FIELDS):
            return float(started["start_fee_usd"]), dict(started["event_prices"]), started["price_tier"]
        return self._lock_prices(started["slug"]) if self._lock_prices else None

    def unsettled(self, run: dict[str, Any], line: dict[str, Any] | None) -> bool:
        """THE settled rule for one of this run's charge lines (None: no line yet). A figure counts only
        once CONFIRMED (two agreeing terminal reads a settle delay apart, every charged event accounted by
        Apify); a line without `confirmed` predates the rule and is unsettled until `ledger reconcile`.
        A COMPUTE line ignores `confirmed`: it counts at max(cap, charge) settled or not (E1), so an
        unconfirmed figure above the cap must still count, never drop to the cap."""
        if line is None:
            return True
        prices = self.prices_of(run)
        if prices != COMPUTE and line.get("confirmed") is not True:
            return True
        return charge_unsettled(line["charged_usd"], line.get("charged_event_counts"), prices)

    def settled_charge(self, run: dict[str, Any]) -> float | None:
        """The run's charge for every total: None while its latest charge line is unsettled, else the
        HIGHEST settled figure across its `finished` and `settled` lines (a stale, lower re-read that
        landed last never lowers it)."""
        latest = self.charge_line(run)
        if self.unsettled(run, latest):
            return None
        lines = [x for x in (run["finished"], *run["settled"]) if x is not None]
        return max(float(x["charged_usd"]) for x in lines if not self.unsettled(run, x))

    def charge_status(self, run_id: str) -> tuple[float | None, bool, float]:
        """(settled charge or None, unsettled?, per-run cap) of a run in the ledger, for a summary."""
        run = self.runs()[run_id]
        charged = self.settled_charge(run)
        return charged, charged is None, float(run["started"]["cap_usd"])

    def cost_of(self, run: dict[str, Any]) -> float:
        """The settled charge once known, else the per-run cap the server enforces (R39). A compute run
        counts at max(cap, highest settled), settled or not (operator, 2026-12-11): it has no floor to
        catch a low preliminary figure, so it never counts below its cap, and above it at the real figure."""
        cap = float(run["started"]["cap_usd"])
        charged = self.settled_charge(run)
        if run["started"].get("pricing_model") == COMPUTE:
            return cap if charged is None else max(cap, charged)
        return cap if charged is None else charged

    def _costs(self) -> list[tuple[str, str, float]]:
        """(ts, slug, usd) for every run and every dangling intent."""
        runs, intents = self._index()
        out = [(r["started"]["ts"], r["started"]["slug"], self.cost_of(r)) for r in runs.values()]
        out += [
            (i["starting"]["ts"], i["starting"]["slug"], float(i["starting"]["cap_usd"]))
            for i in intents.values()
            if not i["resolved"]
        ]
        return out

    def month_to_date(self, now: datetime) -> float:
        month = month_key(now)
        return sum(usd for ts, _slug, usd in self._costs() if ts.startswith(month))

    def week_to_date(self, now: datetime) -> float:
        """Spent/committed in `now`'s ISO week (UTC), from the same `_costs()` as the month total."""
        week = week_key(now)
        return sum(usd for ts, _slug, usd in self._costs() if week_key(datetime.fromisoformat(ts)) == week)

    def months(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for ts, _slug, usd in self._costs():
            totals[ts[:7]] = totals.get(ts[:7], 0.0) + usd
        return totals

    def spend(self, month: str) -> dict[str, float]:
        totals: dict[str, float] = {}
        for ts, slug, usd in self._costs():
            if ts.startswith(month):
                totals[slug] = totals.get(slug, 0.0) + usd
        return totals

    def open_runs(self) -> list[dict[str, Any]]:
        return [r["started"] for r in self.runs().values() if r["finished"] is None]

    def find_succeeded(self, plan_hash: str) -> dict[str, Any] | None:
        """Latest SUCCEEDED run of this plan with a dataset, or None."""
        found = None
        for r in self.runs().values():
            fin = r["finished"]
            if (
                r["started"]["plan_hash"] == plan_hash
                and fin is not None
                and fin["status"] == "SUCCEEDED"
                and fin["dataset_id"]
            ):
                charged = self.settled_charge(r)
                found = {
                    "run_id": fin["run_id"],
                    "dataset_id": fin["dataset_id"],
                    "charged_usd": charged,
                    "unsettled": charged is None,
                    "slug": r["started"]["slug"],
                }
        return found

    def close(self, finished: dict[str, Any]) -> bool:
        """Append `finished` unless the run already has one (idempotent under concurrent reconcile)."""
        with self.locked():
            run = self.runs().get(finished["run_id"])
            if run is None or run["finished"] is not None:
                return False
            self.append(finished)
            return True

    def settle(self, settled: dict[str, Any]) -> bool:
        """Append `settled` when the run is closed and its charge or counts differ from the latest
        recorded ones, or they are equal and this line confirms an unconfirmed (or legacy) one; and its
        figure is not below the highest settled charge already recorded (a stale re-read from a
        concurrent reconcile). Idempotent under concurrent reconcile."""
        with self.locked():
            run = self.runs().get(settled["run_id"])
            if run is None or run["finished"] is None:
                return False
            latest = self.charge_line(run)
            upgrade = settled.get("confirmed") is True and latest.get("confirmed") is not True
            if same_charge(latest, settled) and not upgrade:
                return False
            lines = [run["finished"], *run["settled"]]
            settled_figures = [float(x["charged_usd"]) for x in lines if not self.unsettled(run, x)]
            new = settled["charged_usd"]
            if new is not None and settled_figures and float(new) + SETTLE_EPSILON < max(settled_figures):
                return False
            self.append(settled)
            return True


def same_charge(line: dict[str, Any], other: dict[str, Any]) -> bool:
    """Equal charge and equal recorded counts (a missing counts field differs from `{}`)."""
    a, b = line["charged_usd"], other["charged_usd"]
    if (a is None) != (b is None) or (a is not None and abs(float(a) - float(b)) > 1e-9):
        return False
    return line.get("charged_event_counts") == other.get("charged_event_counts")
