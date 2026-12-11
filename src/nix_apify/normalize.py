"""normalize: raw JSONL -> mapped records + rejects. Offline, atomic, idempotent per run."""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema

from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.filter import load_filter
from nix_apify.transforms import TransformError, apply, delete_path


@dataclass(frozen=True)
class NormalizeResult:
    kept: int
    rejected: dict[str, int]
    records_path: Path
    rejects_path: Path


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


def normalize(
    raw_path: Path,
    profile,
    harness,
    contract: dict,
    *,
    out_dir: Path | None = None,
    run_id: str | None = None,
) -> NormalizeResult:
    raw_path = Path(raw_path)
    run_id = run_id or raw_path.stem
    out_dir = Path(out_dir) if out_dir is not None else harness.data_root()
    records_path = out_dir / "records" / profile.record / profile.slug / f"{run_id}.jsonl"
    rejects_path = out_dir / "rejects" / profile.record / profile.slug / f"{run_id}.jsonl"

    flt = load_filter(harness.filter_entry, harness.python_path) if harness.filter_entry else None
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
                record[name] = apply(spec, item)
            except TransformError:
                failed = name
                break
        if failed:
            reject(i, f"transform:{failed}", [], record)
            continue
        if flt:
            decision = flt(copy.deepcopy(record))  # raises HarnessError(7): nothing published
            if not decision.keep:
                reject(i, "filter", list(decision.rules), record)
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
    return NormalizeResult(len(records), counts, records_path, rejects_path)
