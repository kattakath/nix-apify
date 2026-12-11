"""Declarative mapping: `path|t1|t2`, `coalesce(a|t, b)` (arms are full pipelines), `const(x)`.
Pure functions, stdlib only."""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any


class TransformError(ValueError):
    """A value could not be transformed; the row is rejected as `transform:<field>`."""


_CANONICAL_TS = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")


@dataclass(frozen=True)
class RunContext:
    """What a map may read besides the raw item: the run that produced it (never the wall clock)."""

    run_id: str
    observed_at: str  # the run's finishedAt, UTC `YYYY-MM-DDTHH:MM:SSZ`
    slug: str

    def __post_init__(self) -> None:
        if not _CANONICAL_TS.fullmatch(self.observed_at):
            raise ValueError("observed_at must be UTC YYYY-MM-DDTHH:MM:SSZ")

    @property
    def base(self) -> datetime:
        return datetime.fromisoformat(self.observed_at)


# reserved source names: a source starting with `@` must be one of these (anything else is refused at load)
CONTEXT_SOURCES: dict[str, Callable[[RunContext], str]] = {
    "@run.observed_at": lambda r: r.observed_at,
    "@run.id": lambda r: r.run_id,
    "@actor.slug": lambda r: r.slug,
}


def _int(v: Any) -> int:
    if isinstance(v, bool):
        raise TransformError("int: bool")
    try:
        if isinstance(v, int):
            return v
        f = float(str(v).strip()) if isinstance(v, str) else float(v)
    except (TypeError, ValueError, OverflowError):
        raise TransformError("int: not a number") from None
    if not math.isfinite(f) or not f.is_integer():
        raise TransformError("int: not integral")
    return int(f)


def _float(v: Any) -> float:
    if isinstance(v, bool):
        raise TransformError("float: bool")
    try:
        f = float(v.strip() if isinstance(v, str) else v)
    except (TypeError, ValueError, OverflowError):
        raise TransformError("float: not a number") from None
    if not math.isfinite(f):
        raise TransformError("float: not finite")
    return f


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
    """`now` is the run's finish time (RunContext.base); there is no wall-clock fallback."""
    if now is None:
        raise TransformError("relative_ago: no run time to count back from")
    if not isinstance(v, str):
        raise TransformError("relative_ago: not a string")
    s = v.strip().lower()
    base = now
    if s == "yesterday":
        return _fmt(base - timedelta(days=1))
    m = _AGO.match(s)
    if not m:
        raise TransformError("relative_ago: unparseable")
    n = 1 if m.group(1) in ("a", "an") else int(m.group(1))
    try:
        return _fmt(base - n * _UNITS[m.group(2)])
    except (OverflowError, ValueError):
        raise TransformError("relative_ago: out of range") from None


def _minutes_to_s(v: Any) -> int:
    try:
        return round(_float(v) * 60)
    except (OverflowError, ValueError):
        raise TransformError("minutes_to_s: out of range") from None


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


def _str(v: Any) -> str:
    """A number as a plain decimal string (never an exponent: 1e-7 -> "0.0000001", 3.0 -> "3"); a string as
    is; a bool as "true"/"false". NaN, infinities, lists and objects are errors."""
    if isinstance(v, str):
        return v
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            raise TransformError("str: not finite")
        s = format(Decimal(repr(v)), "f")
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return "0" if s == "-0" else s
    raise TransformError("str: not a scalar")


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


def _const(raw: str) -> Any:
    s = raw.strip()
    if s in ("true", "false"):
        return s == "true"
    for cast in (int, float):
        try:
            n = cast(s)
        except ValueError:
            continue
        if isinstance(n, float) and not math.isfinite(n):
            raise TransformError("const: not finite")
        return n
    if s.lower() in ("nan", "inf", "-inf", "+inf", "infinity", "-infinity"):
        raise TransformError("const: not finite")
    return s


# The ONE registry of pipeline transforms (`source|t1|t2`): every chain name is checked against it.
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
    "str": _str,
}

# The two CALL forms, which start a spec and are never pipeline steps: `coalesce(arm, ...)` (each arm a
# full spec) and `const(literal)`.
CALLS = ("coalesce", "const")
_CALL = re.compile(r"^(" + "|".join(CALLS) + r")\(")


@dataclass(frozen=True)
class Spec:
    kind: str  # "path" | "context" | "coalesce" | "const"
    args: tuple[str, ...]  # path: (path,); context: (@name,); const: (literal,); coalesce: ()
    chain: tuple[str, ...]
    arms: tuple[Spec, ...] = ()  # coalesce: each arm is a full spec (source + its own pipeline)


def _closing(s: str, open_at: int) -> int:
    """Index of the `)` closing the `(` at open_at; parentheses nest."""
    depth = 0
    for i in range(open_at, len(s)):
        if s[i] == "(":
            depth += 1
        elif s[i] == ")":
            depth -= 1
            if depth == 0:
                return i
    raise TransformError("unbalanced parentheses")


def _split_top(s: str) -> list[str]:
    """Split on commas outside any nested call: a comma inside parentheses belongs to the inner call."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(s):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(s[start:i])
            start = i + 1
    parts.append(s[start:])
    return parts


def parse_spec(spec: str) -> Spec:
    """Parse `path|t1|t2`, `coalesce(arm,arm..)|t..` (each arm a full spec), `const(x)|t..`;
    TransformError if malformed."""
    if not isinstance(spec, str) or not spec.strip():
        raise TransformError("empty spec")
    text = spec.strip()
    arms: tuple[Spec, ...] = ()
    m = _CALL.match(text)
    if m:
        kind = m.group(1)
        close = _closing(text, m.end() - 1)
        inner, rest = text[m.end() : close], text[close + 1 :].lstrip()  # `coalesce(a, b) |lower` too
        if rest and not rest.startswith("|"):
            raise TransformError(f"unexpected text after {kind}(...)")
        chain = rest[1:].split("|") if rest else []
        if kind == "const":
            if not inner.strip():
                raise TransformError("const() needs a value")
            args: tuple[str, ...] = (inner,)
            _const(inner)  # rejects non-finite literals
        else:
            parts = [p.strip() for p in _split_top(inner)]
            if not all(parts):
                raise TransformError("coalesce() needs non-empty arms")
            args, arms = (), tuple(parse_spec(p) for p in parts)
    else:
        head, *chain = text.split("|")
        kind, args = "path", (head.strip(),)
        if args[0].startswith("@"):
            if args[0] not in CONTEXT_SOURCES:
                raise TransformError(
                    f"reserved source {args[0]!r}: `@` names are {', '.join(CONTEXT_SOURCES)}"
                )
            kind = "context"
        elif "(" in head or ")" in head or not args[0]:
            raise TransformError(f"malformed source {head.strip()!r}")
        elif not all(args[0].split(".")):
            raise TransformError(f"malformed source path {head.strip()!r}")
    names = tuple(c.strip() for c in chain)
    for name in names:
        if name not in TRANSFORMS:
            raise TransformError(f"unknown transform {name!r}")
    return Spec(kind, args, names, arms)


def validate_spec(spec: str) -> None:
    parse_spec(spec)


def _paths(s: Spec) -> list[str]:
    if s.kind == "coalesce":
        return [p for arm in s.arms for p in _paths(arm)]
    return list(s.args) if s.kind == "path" else []


def source_paths(spec: str) -> list[str]:
    """The raw-item paths a spec reads, every coalesce arm included (const and `@run.*`/`@actor.*`
    read none)."""
    return _paths(parse_spec(spec))


def delete_path(item: Any, path: str) -> None:
    """Remove a dotted source path from item in place (missing is fine)."""
    *parents, last = path.strip().split(".")
    cur = item
    for seg in parents:
        if isinstance(cur, dict):
            cur = cur.get(seg)
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return
    if isinstance(cur, dict):
        cur.pop(last, None)
    elif isinstance(cur, list) and last.isdigit() and int(last) < len(cur):
        cur[int(last)] = None


def apply(spec: str, item: dict, run: RunContext | None = None) -> Any:
    """Evaluate a spec against a raw item and the run it came from. None short-circuits the transforms.
    Without a run, `@run.*`/`@actor.*` and `relative_ago` are errors (never the wall clock).

    Every failure is a TransformError; no raw ValueError/OverflowError/TypeError escapes.
    """
    s = parse_spec(spec)
    try:
        return _evaluate(s, item, run)
    except TransformError:
        raise
    except (ValueError, OverflowError, TypeError, ArithmeticError) as e:
        raise TransformError(f"{type(e).__name__}") from None


def _evaluate(s: Spec, item: dict, run: RunContext | None) -> Any:
    if s.kind == "const":
        value = _const(s.args[0])
    elif s.kind == "coalesce":  # the first arm whose whole pipeline yields non-null; an arm's error rejects
        value = None
        for arm in s.arms:
            value = _evaluate(arm, item, run)
            if value is not None:
                break
    elif s.kind == "context":
        if run is None:
            raise TransformError(f"{s.args[0]}: no run context")
        value = CONTEXT_SOURCES[s.args[0]](run)
    else:
        value = get_path(item, s.args[0])
    for name in s.chain:
        if value is None:
            return None
        if name == "relative_ago":
            value = _relative_ago(value, now=run.base if run is not None else None)
        else:
            value = TRANSFORMS[name](value)
    return value
