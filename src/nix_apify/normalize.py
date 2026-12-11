"""normalize: raw JSONL -> mapped records + rejects. Offline, atomic, idempotent per run."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema

from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.filter import load_filter
from nix_apify.transforms import TransformError, apply


@dataclass(frozen=True)
class NormalizeResult:
    kept: int
    rejected: dict[str, int]
    records_path: Path
    rejects_path: Path


def _read_rows(raw_path: Path) -> list[Any]:
    rows: list[Any] = []
    try:
        for line in Path(raw_path).read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, f"raw file not found: {Path(raw_path).name}") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise HarnessError(EXIT_USAGE, f"cannot read raw {Path(raw_path).name}: {type(e).__name__}") from None
    return rows


def _pointer(err: jsonschema.ValidationError) -> str:
    return "/" + "/".join(str(p) for p in err.absolute_path)


def _atomic_write(path: Path, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    os.replace(tmp, path)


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
    validator = jsonschema.Draft202012Validator(contract)
    rows = _read_rows(raw_path)

    records: list[dict] = []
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
        for name in profile.drop:
            record.pop(name, None)
        if flt:
            decision = flt(record)  # raises HarnessError(7): nothing published
            if not decision.keep:
                reject(i, "filter", list(decision.rules), record)
                continue
        errs = sorted(validator.iter_errors(record), key=lambda e: list(e.absolute_path))
        if errs:
            reject(i, f"schema:{_pointer(errs[0])}", [], record)
            continue
        records.append(record)

    _atomic_write(records_path, records)
    _atomic_write(rejects_path, rejects)
    return NormalizeResult(len(records), counts, records_path, rejects_path)
