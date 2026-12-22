"""Deterministic plan: resolved actor input, limit, projected worst-case cost and a stable hash."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import jsonschema

from nix_apify.cost import projected_max
from nix_apify.errors import EXIT_COST, EXIT_USAGE, HarnessError
from nix_apify.profile import Lock, Profile, check_pricing_model, validate_against_lock

_HASH_RE = re.compile(r"^[0-9a-f]{16}$")


@dataclass(frozen=True)
class Plan:
    slug: str
    input: dict[str, Any]
    canonical: str
    plan_hash: str
    limit: int
    projected_usd: float
    cap_usd: float
    memory_mbytes: int | None = None  # compute: the run's memory and timeout (in the plan hash)
    timeout_secs: int | None = None


def _parse_knob(name: str, raw: str, declared: Any) -> Any:
    """Coerce by the locked schema's declared type: string keeps the text, other types must be JSON."""
    if declared == "string":
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        if declared is None:
            return raw
        raise HarnessError(
            EXIT_USAGE, f"knob {name!r}: value is not valid JSON for type {declared}"
        ) from None


def _canonical(inp: dict[str, Any]) -> str:
    return json.dumps(inp, sort_keys=True, separators=(",", ":"))


def _positive_int(value: Any, source: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise HarnessError(EXIT_USAGE, f"limit ({source}) must be a positive integer")
    return value


def _resolve_limit(profile: Profile, lock: Lock, field: str, knobs: dict[str, Any]) -> int:
    if "limit" in knobs:
        return _positive_int(knobs["limit"], "knob")
    if field in profile.input_defaults:
        return _positive_int(profile.input_defaults[field], "profile default")
    default = lock.input_schema.get("properties", {}).get(field, {}).get("default")
    if default is not None:
        return _positive_int(default, "schema default")
    raise HarnessError(
        EXIT_COST, f"{profile.slug}: no limit (knob, profile default or schema default); cannot project cost"
    )


def _is_set(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list | dict):
        return bool(value)
    return True


def check_required_input(profile: Profile, inp: dict[str, Any]) -> None:
    """[input] require_any: the resolved input must set at least one of the named knobs' input properties
    (a knob or a profile default), so a plan never pays for a run that can only error on its input."""
    if profile.require_any and not any(_is_set(inp.get(profile.aliases[k])) for k in profile.require_any):
        knobs = ", ".join(profile.require_any)
        raise HarnessError(
            EXIT_USAGE, f"{profile.slug}: the input needs at least one of the knobs {knobs} (--in <knob>=...)"
        )


def make_plan(profile: Profile, lock: Lock, knobs: dict[str, str], declared_knobs: list[str]) -> Plan:
    check_pricing_model(profile.slug, lock)
    validate_against_lock(profile, lock)

    parsed: dict[str, Any] = {}
    for name, raw in knobs.items():
        if name not in declared_knobs:
            raise HarnessError(EXIT_USAGE, f"unknown knob {name!r}; declared: {', '.join(declared_knobs)}")
        if name not in profile.aliases:
            raise HarnessError(EXIT_USAGE, f"knob {name!r} is not aliased by profile {profile.slug}")
        declared = lock.input_schema.get("properties", {}).get(profile.aliases[name], {}).get("type")
        parsed[name] = _parse_knob(name, raw, declared)

    inp = dict(profile.input_defaults)
    for name, value in parsed.items():
        inp[profile.aliases[name]] = value
    check_required_input(profile, inp)  # before the limit: exit 2 (fix the input) is never masked by 3
    # a compute run is bounded by its timeout, not its items (R-P2-2): its limit is optional, 0 = none
    limit = 0
    if profile.mode == "ppe" or "limit" in parsed:
        limit_field = profile.aliases["limit"]
        limit = _resolve_limit(profile, lock, limit_field, parsed)
        inp[limit_field] = limit

    return plan_from_input(profile, lock, inp, limit)


def plan_from_input(profile: Profile, lock: Lock, inp: dict[str, Any], limit: int) -> Plan:
    """The resolved input to a plan: validate against the locked schema, project, cap, hash. make_plan
    and a pipeline's enrich run (its input derived from the source run) share it."""
    check_required_input(profile, inp)
    errors = sorted(
        jsonschema.Draft202012Validator(lock.input_schema).iter_errors(inp),
        key=lambda e: list(e.absolute_path),
    )
    if errors:
        e = errors[0]
        where = "/" + "/".join(str(p) for p in e.absolute_path)
        raise HarnessError(EXIT_USAGE, f"{profile.slug}: input invalid at {where}: {e.validator}")

    projected = projected_max(profile, lock, limit)
    check_cap(profile, lock, projected)
    canonical = _canonical(inp)
    memory, timeout = profile.memory_mbytes, profile.timeout_secs
    plan_hash = plan_hash_of(profile.slug, lock.build_number, canonical, memory, timeout)
    return Plan(
        profile.slug, inp, canonical, plan_hash, limit, projected, profile.cap_usd_per_run, memory, timeout
    )


def plan_hash_of(
    slug: str, build: str, canonical: str, memory_mbytes: int | None = None, timeout_secs: int | None = None
) -> str:
    """The ONE plan-hash formula (make_plan writes it, revalidate_plan re-derives it). A compute plan also
    binds its memory and timeout; a ppe plan (neither) hashes exactly as before."""
    sized = (
        "" if memory_mbytes is None and timeout_secs is None else f"|compute:{memory_mbytes}:{timeout_secs}"
    )
    return hashlib.sha256((slug + build + canonical + sized).encode("utf-8")).hexdigest()[:16]


def check_minimal_cap(profile: Profile, minimal: Any) -> None:
    """The Actor's minimalMaxTotalChargeUsd above our cap: the server's handling is unconfirmed (it may
    raise the cap or reject), so refuse (R40)."""
    if minimal is not None and Decimal(str(profile.cap_usd_per_run)) < Decimal(str(minimal)):
        raise HarnessError(
            EXIT_COST,
            f"{profile.slug}: cap ${profile.cap_usd_per_run:.5f} per run is below the Actor's "
            f"minimalMaxTotalChargeUsd ${float(minimal):.5f}",
        )


def check_cap(profile: Profile, lock: Lock, projected: float) -> None:
    """Plan-time cap rules, shared by make_plan and revalidate_plan: projected fits, cap >= locked minimum."""
    if projected > profile.cap_usd_per_run:
        raise HarnessError(
            EXIT_COST,
            f"{profile.slug}: projected ${projected:.5f} exceeds cap ${profile.cap_usd_per_run:.5f} per run",
        )
    check_minimal_cap(profile, lock.minimal_max_total_charge_usd)


def plan_path(state_root: Path, plan_hash: str) -> Path:
    if not _HASH_RE.match(plan_hash):
        raise HarnessError(EXIT_USAGE, "plan hash must be 16 hex characters")
    return Path(state_root) / "plans" / f"{plan_hash}.json"


COMPUTE_PLAN_FIELDS = ("memory_mbytes", "timeout_secs")


def _plan_doc(plan: Plan) -> dict[str, Any]:
    """The plan file: a PPE plan leaves out the unset compute fields, so its bytes stay as before them
    (and an older nix-apify can still read it); load_plan fills them back in as None."""
    doc = asdict(plan)
    for name in COMPUTE_PLAN_FIELDS:
        if doc[name] is None:
            del doc[name]
    return doc


def write_plan(state_root: Path, plan: Plan) -> Path:
    path = plan_path(state_root, plan.plan_hash)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".plan-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(_plan_doc(plan), f, sort_keys=True, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def load_plan(state_root: Path, plan_hash: str) -> Plan:
    path = plan_path(state_root, plan_hash)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        plan = Plan(**raw)
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, f"no plan {plan_hash}") from None
    except (OSError, ValueError, TypeError):
        raise HarnessError(EXIT_USAGE, f"plan {plan_hash} is unreadable or malformed") from None
    if plan.plan_hash != plan_hash or plan.canonical != _canonical(plan.input):
        raise HarnessError(EXIT_USAGE, f"plan {plan_hash} is inconsistent")
    return plan
