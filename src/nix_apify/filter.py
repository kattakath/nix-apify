"""Consumer record-filter hook: `module:function`, fail closed (exit 7)."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nix_apify.errors import EXIT_FILTER, HarnessError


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


def preflight_filter(harness: Any) -> Callable[[dict], FilterDecision] | None:
    """Load the harness's configured filter (None when there is none). `plan`, `run` and `refresh` call
    this before any network request, ledger line or plan file, so a filter that cannot load costs nothing.
    The later load in `normalize` is a `sys.modules` cache hit, not a re-initialisation."""
    if not harness.filter_entry:
        return None
    return load_filter(harness.filter_entry, harness.python_path)
