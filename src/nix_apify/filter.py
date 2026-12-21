"""Consumer record-filter hook: `module:function`, fail closed (exit 7); and the safety-metadata hold
(`[filter] require_any`) that rejects a record the filter kept. Order on every gated line: filter hook ->
hold -> contract (a pipeline gates its merged lines the same way)."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nix_apify.errors import EXIT_FILTER, EXIT_USAGE, HarnessError


@dataclass(frozen=True)
class FilterDecision:
    keep: bool
    rules: list[str] = field(default_factory=list)


def load_filter(entry: str, python_path: list[Path]) -> Callable[[dict], FilterDecision]:
    def fail(why: str) -> HarnessError:
        return HarnessError(EXIT_FILTER, f"filter {entry!r} failed to load: {why}")

    module_name, sep, func_name = entry.partition(":")
    if not sep or not module_name or not func_name:
        raise fail("entry must be module:function")
    added = [str(p) for p in python_path]
    saved_path = list(sys.path)
    sys.path[:0] = added
    try:
        mod = importlib.import_module(module_name)
        fn = getattr(mod, func_name)
    except Exception as e:  # any import-time failure fails closed
        raise fail(type(e).__name__) from None
    finally:
        sys.path[:] = saved_path
    if not callable(fn):
        raise fail("not callable")

    def call(row: dict) -> FilterDecision:
        try:
            out = fn(row)
            if isinstance(out, FilterDecision):
                return out
            keep, rules = out
            return FilterDecision(bool(keep), [str(r) for r in rules])
        except Exception as e:
            raise HarnessError(EXIT_FILTER, f"filter {entry!r} raised {type(e).__name__}") from None

    return call


def _empty(value: Any) -> bool:
    """Null, "", [] or {}; 0 and false are values."""
    return value is None or (isinstance(value, str | list | dict) and len(value) == 0)


def check_hold(profile: Any, harness: Any) -> None:
    """Every `[filter] require_any` field must be a key of the profile's [map] (exit 2 naming it)."""
    missing = [f for f in harness.require_any if f not in profile.map]
    if missing:
        raise HarnessError(
            EXIT_USAGE,
            f"{profile.slug}: [filter] require_any field(s) {missing} are not keys of the profile's [map]",
        )


def held(record: dict, harness: Any) -> bool:
    """The safety-metadata hold: every `require_any` field of the mapped record is empty."""
    return bool(harness.require_any) and all(_empty(record.get(f)) for f in harness.require_any)


def preflight(harness: Any, profile: Any) -> Callable[[dict], FilterDecision] | None:
    """The ONE preflight for a profile under this harness: the filter loads (exit 7) and every
    `require_any` field is a [map] key (exit 2). `plan`, `run`, `refresh` and `normalize` call it before
    any request, ledger line, plan file or output."""
    flt = preflight_filter(harness)
    check_hold(profile, harness)
    return flt


def preflight_filter(harness: Any) -> Callable[[dict], FilterDecision] | None:
    """Load the harness's configured filter (None when there is none). `plan`, `run` and `refresh` call
    this before any network request, ledger line or plan file, so a filter that cannot load costs nothing.
    The later load in `normalize` is a `sys.modules` cache hit, not a re-initialisation."""
    if not harness.filter_entry:
        return None
    return load_filter(harness.filter_entry, harness.python_path)
