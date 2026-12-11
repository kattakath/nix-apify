"""Declarative mapping: `path|t1|t2`, `coalesce(a,b)`, `const(x)`. Pure functions, stdlib only."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any


class TransformError(ValueError):
    """A value could not be transformed; the row is rejected as `transform:<field>`."""


def _now() -> datetime:
    return datetime.now(UTC)


def _int(v: Any) -> int:
    if isinstance(v, bool):
        raise TransformError("int: bool")
    try:
        if isinstance(v, int):
            return v
        f = float(str(v).strip()) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        raise TransformError("int: not a number") from None
    if f != f or f in (float("inf"), float("-inf")) or not f.is_integer():
        raise TransformError("int: not integral")
    return int(f)


def _float(v: Any) -> float:
    if isinstance(v, bool):
        raise TransformError("float: bool")
    try:
        return float(v.strip() if isinstance(v, str) else v)
    except (TypeError, ValueError):
        raise TransformError("float: not a number") from None


_TRUE = {"true", "yes", "1"}
_FALSE = {"false", "no", "0"}


def _bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, int | float) and v in (0, 1):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _TRUE:
            return True
        if s in _FALSE:
            return False
    raise TransformError("bool: unrecognised value")


def _fmt(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso8601(v: Any) -> str:
    if isinstance(v, bool):
        raise TransformError("iso8601: bool")
    if isinstance(v, int | float):
        try:
            return _fmt(datetime.fromtimestamp(v, UTC))
        except (OverflowError, OSError, ValueError):
            raise TransformError("iso8601: bad epoch") from None
    if not isinstance(v, str):
        raise TransformError("iso8601: not a string")
    try:
        return _fmt(datetime.fromisoformat(v.strip()))
    except ValueError:
        raise TransformError("iso8601: unparseable") from None


_UNITS = {
    "second": timedelta(seconds=1),
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
    "month": timedelta(days=30),
    "year": timedelta(days=365),
}
_AGO = re.compile(r"^(\d+|an?)\s+(second|minute|hour|day|week|month|year)s?\s+ago$")


def _relative_ago(v: Any, now: datetime | None = None) -> str:
    if not isinstance(v, str):
        raise TransformError("relative_ago: not a string")
    s = v.strip().lower()
    base = now if now is not None else _now()
    if s == "yesterday":
        return _fmt(base - timedelta(days=1))
    m = _AGO.match(s)
    if not m:
        raise TransformError("relative_ago: unparseable")
    n = 1 if m.group(1) in ("a", "an") else int(m.group(1))
    return _fmt(base - n * _UNITS[m.group(2)])


def _minutes_to_s(v: Any) -> int:
    return round(_float(v) * 60)


def _list(v: Any) -> list:
    return v if isinstance(v, list) else [v]


def _lower(v: Any) -> str:
    if not isinstance(v, str):
        raise TransformError("lower: not a string")
    return v.lower()


def _first(v: Any) -> Any:
    if not isinstance(v, list):
        raise TransformError("first: not a list")
    return v[0] if v else None


def get_path(item: Any, path: str) -> Any:
    """Dotted path; list segments are indexes. Missing anything -> None."""
    cur = item
    for seg in path.strip().split("."):
        if isinstance(cur, dict):
            cur = cur.get(seg)
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return None
        if cur is None:
            return None
    return cur


def _coalesce(item: dict, *paths: str) -> Any:
    for p in paths:
        v = get_path(item, p)
        if v is not None:
            return v
    return None


def _const(raw: str) -> Any:
    s = raw.strip()
    if s in ("true", "false"):
        return s == "true"
    for cast in (int, float):
        try:
            return cast(s)
        except ValueError:
            pass
    return s


TRANSFORMS: dict[str, Callable] = {
    "int": _int,
    "float": _float,
    "bool": _bool,
    "iso8601": _iso8601,
    "relative_ago": _relative_ago,
    "minutes_to_s": _minutes_to_s,
    "list": _list,
    "lower": _lower,
    "first": _first,
    "coalesce": _coalesce,
    "const": _const,
}

_CALL = re.compile(r"^(coalesce|const)\((.*)\)$", re.S)
_VALUE_TRANSFORMS = {k for k in TRANSFORMS if k not in ("coalesce", "const")}


def apply(spec: str, item: dict) -> Any:
    """Evaluate `head|t1|t2` against a raw item. None short-circuits the transforms."""
    head, *chain = spec.split("|")
    head = head.strip()
    m = _CALL.match(head)
    if m and m.group(1) == "const":
        value = _const(m.group(2))
    elif m:
        value = _coalesce(item, *(p.strip() for p in m.group(2).split(",")))
    else:
        value = get_path(item, head)
    for name in (c.strip() for c in chain):
        if name not in _VALUE_TRANSFORMS:
            raise TransformError(f"unknown transform {name!r}")
        if value is None:
            return None
        value = TRANSFORMS[name](value)
    return value
