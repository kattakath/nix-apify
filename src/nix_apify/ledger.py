"""Append-only run ledger ($STATE/ledger.jsonl) with an flock that serialises the cap check.

A `starting`/`started` line carries the per-run cap (the server-enforced `maxTotalChargeUsd`) and the
projection; a `finished` line fills in the actual and the run's charged event counts, and a later
`settled` line (from `ledger reconcile`) overrides that charge. Until a run's latest charge is SETTLED
it counts at its CAP, the only enforced worst case (R39). Nothing is ever rewritten. Month = UTC month
of the `started` line.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import jsonschema

from nix_apify.config import schema_path
from nix_apify.errors import EXIT_FAILURE, EXIT_USAGE, HarnessError

RUN_ID_RE = re.compile(r"[A-Za-z0-9]{1,64}")
TERMINAL = ("SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED")


def charge_unsettled(charged: Any, counts: Any) -> bool:
    """A charge figure that cannot be trusted yet: none at all, or $0 while events were charged, or $0
    with no counts recorded (a line written before counts were kept). `counts` None = not recorded."""
    if charged is None:
        return True
    if charged != 0:
        return False
    if not isinstance(counts, dict):
        return True
    return any(isinstance(v, int | float) and not isinstance(v, bool) and v > 0 for v in counts.values())


def line_unsettled(line: dict[str, Any]) -> bool:
    """The rule above for a `finished` or `settled` ledger line."""
    return charge_unsettled(line["charged_usd"], line.get("charged_event_counts"))


def validate_run_id(run_id: str) -> str:
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise HarnessError(EXIT_USAGE, "run id must be 1-64 alphanumeric characters")
    return run_id


def _validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(schema_path("ledger-entry.v1.json").read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema)


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock_path = self.path.with_name("ledger.lock")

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
        """(runs, intents). run: {"started", "finished"|None, "settled"|None}; intent: {"starting", "resolved"}.

        First `finished` wins, the latest `settled` wins; a started/cancelled line that names no known
        intent, or a finished/settled line that names no started run, is corruption."""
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
                runs[rid] = {"started": e, "finished": None, "settled": None}
            else:
                rid = e["run_id"]
                if rid not in runs:
                    raise HarnessError(EXIT_FAILURE, f"ledger line {n}: {kind} without a started line")
                if kind == "settled":
                    runs[rid]["settled"] = e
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
        return run.get("settled") or run["finished"]

    def charge_status(self, run_id: str) -> tuple[float | None, bool, float]:
        """(recorded charge, unsettled?, per-run cap) of a run in the ledger, for a summary line."""
        run = self.runs()[run_id]
        line = self.charge_line(run)
        unsettled = line is None or line_unsettled(line)
        charged = None if line is None else line["charged_usd"]
        return charged, unsettled, float(run["started"]["cap_usd"])

    def cost_of(self, run: dict[str, Any]) -> float:
        """The settled charge once known, else the per-run cap the server enforces (R39)."""
        line = self.charge_line(run)
        if line is not None and not line_unsettled(line):
            return float(line["charged_usd"])
        return float(run["started"]["cap_usd"])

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
        month = now.strftime("%Y-%m")
        return sum(usd for ts, _slug, usd in self._costs() if ts.startswith(month))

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
                found = {
                    "run_id": fin["run_id"],
                    "dataset_id": fin["dataset_id"],
                    "charged_usd": self.charge_line(r)["charged_usd"],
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
        recorded ones (idempotent under concurrent reconcile)."""
        with self.locked():
            run = self.runs().get(settled["run_id"])
            if run is None or run["finished"] is None:
                return False
            line = self.charge_line(run)
            if same_charge(line, settled):
                return False
            self.append(settled)
            return True


def same_charge(line: dict[str, Any], other: dict[str, Any]) -> bool:
    """Equal charge and equal recorded counts (a missing counts field differs from `{}`)."""
    a, b = line["charged_usd"], other["charged_usd"]
    if (a is None) != (b is None) or (a is not None and abs(float(a) - float(b)) > 1e-9):
        return False
    return line.get("charged_event_counts") == other.get("charged_event_counts")
