"""Producing Actors: `actor gen-schemas` writes .actor/dataset_schema.json from the record contract.

The record contract (records/<name>.json, a JSON Schema) is the ONE source of an Actor's output shape; the
dataset schema is derived from it, never hand-edited. Output is deterministic (fixed key order, no
clock), so `--check` is a byte comparison and the flake drift gate.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Any

from nix_apify.errors import EXIT_FAILURE, EXIT_USAGE, HarnessError

DATASET_SCHEMA = Path(".actor") / "dataset_schema.json"
_DROPPED = ("$schema", "$id")  # identify the contract document, not the fields it describes


def _contract_name(root: Path) -> str:
    """`[contract] name` of <root>/actor.toml. Task 3's schema-validated manifest loader replaces this."""
    path = root / "actor.toml"
    try:
        manifest = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, "actor.toml not found in the Actor root") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise HarnessError(EXIT_USAGE, "actor.toml is unreadable or not valid TOML") from None
    contract = manifest.get("contract")
    name = contract.get("name") if isinstance(contract, dict) else None
    if (
        not isinstance(name, str)
        or not name
        or "/" in name
        or "\\" in name
        or name.startswith(".")
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
    ):
        raise HarnessError(EXIT_USAGE, "actor.toml: [contract] name is required (a record contract name)")
    return name


def _load_contract(root: Path, name: str) -> dict[str, Any]:
    rel = Path("records") / f"{name}.json"
    try:
        doc = json.loads((root / rel).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, f"record contract {rel} not found") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise HarnessError(EXIT_USAGE, f"record contract {rel} is unreadable or not valid JSON") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("properties"), dict):
        raise HarnessError(EXIT_USAGE, f"record contract {rel} must be an object schema with `properties`")
    return doc


def _column_format(prop: Any) -> str:
    """The Apify display format of one top-level property, from its JSON Schema type (nested values stay
    one `object` / `array` cell; only top-level properties become columns)."""
    kind = prop.get("type") if isinstance(prop, dict) else None
    if kind == "string":
        return {"uri": "link", "date-time": "date"}.get(prop.get("format"), "text")
    return {
        "integer": "number",
        "number": "number",
        "boolean": "boolean",
        "array": "array",
        "object": "object",
    }.get(kind, "text")


def render_dataset_schema(contract: dict[str, Any]) -> str:
    fields = {k: v for k, v in contract.items() if k not in _DROPPED}
    props = contract["properties"]
    doc = {
        "actorSpecification": 1,
        "fields": fields,
        "views": {
            "overview": {
                "title": "Overview",
                "transformation": {"fields": list(props)},
                "display": {
                    "component": "table",
                    "properties": {n: {"label": n, "format": _column_format(p)} for n, p in props.items()},
                },
            }
        },
    }
    return json.dumps(doc, indent=2, sort_keys=False) + "\n"


def _write_atomic(target: Path, data: bytes, rel: Path) -> None:
    """Temp file in the target's directory, then os.replace; a failure names the path only."""
    tmp = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".gen-schemas-")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, target)
        tmp = None
    except OSError:
        raise HarnessError(EXIT_FAILURE, f"cannot write {rel}") from None
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def gen_schemas(root: Path, check: bool) -> list[Path]:
    """Write the generated schema files under `root`; returns the paths (relative to `root`) that were
    written, or with `check=True` the ones that differ (missing counts) and nothing is written."""
    want = render_dataset_schema(_load_contract(root, _contract_name(root))).encode("utf-8")
    target = root / DATASET_SCHEMA
    current = target.read_bytes() if target.is_file() else None
    if current == want:
        return []
    if not check:
        _write_atomic(target, want, DATASET_SCHEMA)
    return [DATASET_SCHEMA]
