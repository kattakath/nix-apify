"""normalize: raw JSONL -> mapped records + rejects. Offline, atomic, idempotent per run."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import jsonschema

from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.filter import held, preflight, preflight_filter
from nix_apify.ledger import validate_run_id
from nix_apify.profile import load_contract, load_profile
from nix_apify.transforms import RunContext, TransformError, apply, delete_path, iso_utc


@dataclass(frozen=True)
class NormalizeResult:
    kept: int
    rejected: dict[str, int]
    records_path: Path
    rejects_path: Path
    filtered: bool = True


def _read_rows(raw_path: Path) -> list[Any]:
    rows: list[Any] = []
    try:
        # newline="\n": only \n ends a line (str.splitlines also splits on U+2028, U+0085, \x0b, \x0c)
        with open(raw_path, encoding="utf-8", newline="\n") as f:
            for line in f:
                if line.strip():
                    rows.append(json.loads(line))
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, f"raw file not found: {Path(raw_path).name}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise HarnessError(EXIT_USAGE, f"cannot read raw {Path(raw_path).name}: {type(e).__name__}") from None
    return rows


def _pointer(err: jsonschema.ValidationError) -> str:
    return "/" + "/".join(str(p) for p in err.absolute_path)


def _publish(files: list[tuple[Path, list[str]]]) -> None:
    """Write every temp first, then rename in the given order (the last file is the commit marker)."""
    temps: list[tuple[Path, Path]] = []
    try:
        for path, lines in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            temps.append((tmp, path))
            tmp.write_text("".join(lines), encoding="utf-8")
        for tmp, path in temps:
            os.replace(tmp, path)
    finally:
        for tmp, _ in temps:
            tmp.unlink(missing_ok=True)


SIDECAR_SUFFIX = ".run.json"


def sidecar_path(raw_path: Path) -> Path:
    """$DATA/raw/<slug>/<run-id>.run.json beside the run's raw rows."""
    raw_path = Path(raw_path)
    return raw_path.with_name(raw_path.name.removesuffix(".jsonl") + SIDECAR_SUFFIX)


def canonical_ts(value: Any) -> str | None:
    """An ISO 8601 timestamp WITH a zone as UTC `YYYY-MM-DDTHH:MM:SSZ`; None when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        return None
    return iso_utc(moment)


def write_run_context(raw_path: Path, run: dict[str, Any]) -> Path:
    """Atomically write the run-context sidecar from the run object `fetch` read. The caller has checked
    finishedAt (canonical_ts is not None)."""
    path = sidecar_path(raw_path)
    body = {
        "id": run["id"],
        "finished_at": canonical_ts(run.get("finishedAt")),
        "act_id": run.get("actId"),
        "build_number": run.get("buildNumber"),
    }
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps(body, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def read_run_context(raw_path: Path, run_id: str, slug: str) -> RunContext:
    """The run-context sidecar `fetch` wrote; no network. Missing or unusable -> exit 2, re-fetch."""
    refetch = HarnessError(
        EXIT_USAGE, f"run {run_id}: no usable run context ({SIDECAR_SUFFIX}); re-fetch {run_id}"
    )
    try:
        body = json.loads(sidecar_path(raw_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):  # missing, unreadable, bad UTF-8, not JSON
        raise refetch from None
    if not isinstance(body, dict) or body.get("id") != run_id:
        raise refetch
    finished = body.get("finished_at")
    if not isinstance(finished, str) or canonical_ts(finished) != finished:
        raise refetch
    return RunContext(run_id=run_id, observed_at=finished, slug=slug)


def normalize(
    raw_path: Path,
    profile,
    harness,
    contract: dict,
    *,
    run: RunContext,
    out_dir: Path | None = None,
    run_id: str | None = None,
    filtered: bool = True,
    hold: bool = True,
) -> NormalizeResult:
    """`run` carries the run's id and finish time: `@run.*`, `@actor.*` and `relative_ago`'s base. The same
    raw rows and run give byte-identical records and rejects, whatever the wall clock says.
    `filtered=False` skips the `[filter]` hook and the `require_any` hold (no preflight, no import, no call) and
    writes to `records-unfiltered/` and `rejects-unfiltered/`, so ungated rows never sit beside gated ones.
    `hold=False` (a pipeline side: the hold runs on the merged line) runs the filter hook but not the
    `require_any` hold, and writes to `records-unheld/` and `rejects-unheld/` for the same reason."""
    raw_path = Path(raw_path)
    run_id = run_id or raw_path.stem
    out_dir = Path(out_dir) if out_dir is not None else harness.data_root()
    suffix = "" if filtered and hold else "-unfiltered" if not filtered else "-unheld"
    records_path = out_dir / f"records{suffix}" / profile.record / profile.slug / f"{run_id}.jsonl"
    rejects_path = out_dir / f"rejects{suffix}" / profile.record / profile.slug / f"{run_id}.jsonl"

    # before any row is read or anything published; --no-filter never loads the filter
    if not filtered:
        flt = None
    elif hold:
        flt = preflight(harness, profile)
    else:
        flt = preflight_filter(harness)
    try:
        jsonschema.Draft202012Validator.check_schema(contract)
    except jsonschema.SchemaError:
        raise HarnessError(EXIT_USAGE, "record contract is not a valid JSON Schema") from None
    validator = jsonschema.Draft202012Validator(contract)
    rows = _read_rows(raw_path)

    records: list[str] = []
    rejects: list[dict] = []
    counts: dict[str, int] = {}

    def reject(index: int, reason: str, rules: list[str], record: dict | None = None) -> None:
        entry: dict[str, Any] = {"reason": reason, "rules": rules, "index": index}
        rid = record.get("id") if record else None
        if isinstance(rid, str | int) and not isinstance(rid, bool):
            entry["id"] = rid
        rejects.append(entry)
        counts[reason] = counts.get(reason, 0) + 1

    for i, item in enumerate(rows):
        if not isinstance(item, dict) or item.get("error"):
            reject(i, "upstream_error", [])
            continue
        item = copy.deepcopy(item)
        for d in profile.drop:  # drop is a SOURCE denylist: gone before any spec can read it
            delete_path(item, d)
        record: dict[str, Any] = {}
        failed = None
        for name, spec in profile.map.items():
            try:
                record[name] = apply(spec, item, run)
            except TransformError:
                failed = name
                break
        if failed:
            reject(i, f"transform:{failed}", [], record)
            continue
        # gate order: filter hook -> require_any hold -> contract (the hook first, so a thin row that also
        # trips a safety rule is recorded under that rule's ids, not only the hold's)
        if flt:
            decision = flt(copy.deepcopy(record))  # raises HarnessError(7): nothing published
            if not decision.keep:
                reject(i, "filter", list(decision.rules), record)
                continue
        if filtered and hold and held(record, harness):  # no safety metadata at all: rejected like a rule
            reject(i, "filter", [harness.require_rule], record)
            continue
        errs = sorted(validator.iter_errors(record), key=lambda e: list(e.absolute_path))
        if errs:
            reject(i, f"schema:{_pointer(errs[0])}", [], record)
            continue
        try:
            records.append(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        except (ValueError, TypeError):
            reject(i, "encode", [], record)

    _publish(
        [
            (rejects_path, [json.dumps(r, ensure_ascii=False) + "\n" for r in rejects]),
            (records_path, records),  # records last: the commit marker
        ]
    )
    return NormalizeResult(len(records), counts, records_path, rejects_path, filtered)


def normalize_run(
    harness, root: Path, run_id: str, *, filtered: bool = True, hold: bool = True
) -> NormalizeResult:
    """Locate the run's raw file under $DATA/raw/*/, load its profile + record contract, normalize."""
    validate_run_id(run_id)
    matches = sorted(harness.data_root().glob(f"raw/*/{run_id}.jsonl"))
    if len(matches) != 1:
        raise HarnessError(EXIT_USAGE, f"run {run_id!r}: expected exactly one raw file, found {len(matches)}")
    raw = matches[0]
    profile = load_profile(root / "actors" / f"{raw.parent.name}.toml")
    contract = load_contract(root, profile.record)
    run = read_run_context(raw, run_id, profile.slug)
    return normalize(raw, profile, harness, contract, run=run, run_id=run_id, filtered=filtered, hold=hold)
