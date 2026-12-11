"""Append-only run ledger ($STATE/ledger.jsonl) with an flock that serialises the cap check.

A `started` line carries the projected worst case; a `finished` line fills in the actual.
Nothing is ever rewritten. Month = UTC month of the `started` line.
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

    def runs(self) -> dict[str, dict[str, Any]]:
        """run_id -> {"started": entry, "finished": entry | None}; first `finished` wins."""
        runs: dict[str, dict[str, Any]] = {}
        for n, e in enumerate(self.entries(), 1):
            rid = e["run_id"]
            if e["event"] == "started":
                if rid in runs:
                    raise HarnessError(EXIT_FAILURE, f"ledger line {n}: duplicate started for a run")
                runs[rid] = {"started": e, "finished": None}
            elif rid not in runs:
                raise HarnessError(EXIT_FAILURE, f"ledger line {n}: finished without a started line")
            elif runs[rid]["finished"] is None:
                runs[rid]["finished"] = e
        return runs

    def cost_of(self, run: dict[str, Any]) -> float:
        fin = run["finished"]
        if fin is not None and fin["charged_usd"] is not None:
            return float(fin["charged_usd"])
        return float(run["started"]["projected_usd"])

    def month_to_date(self, now: datetime) -> float:
        month = now.strftime("%Y-%m")
        return sum(self.cost_of(r) for r in self.runs().values() if r["started"]["ts"].startswith(month))

    def months(self) -> dict[str, float]:
        totals: dict[str, float] = {}
        for r in self.runs().values():
            m = r["started"]["ts"][:7]
            totals[m] = totals.get(m, 0.0) + self.cost_of(r)
        return totals

    def spend(self, month: str) -> dict[str, float]:
        totals: dict[str, float] = {}
        for r in self.runs().values():
            if r["started"]["ts"].startswith(month):
                slug = r["started"]["slug"]
                totals[slug] = totals.get(slug, 0.0) + self.cost_of(r)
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
                    "charged_usd": fin["charged_usd"],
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
