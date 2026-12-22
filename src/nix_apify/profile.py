"""Actor profile (TOML) and lock (JSON) loaders, validated against schemas/ (actor-profile.v1,
actor-lock.v2)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import jsonschema

from nix_apify.config import schema_path
from nix_apify.errors import EXIT_DRIFT, EXIT_PRICING, EXIT_USAGE, HarnessError
from nix_apify.pricing import COMPUTE, PPE
from nix_apify.schema_scrub import LOCK_VERSION, scrub_schema
from nix_apify.transforms import TransformError, parse_spec, source_paths

# a profile's [cost] mode -> the lock pricing_model it must sit on
MODE_MODEL = {"ppe": PPE, "compute": COMPUTE}


@dataclass(frozen=True)
class Profile:
    slug: str
    actor: str
    build: str
    record: str
    cap_usd_per_run: float
    events: dict[str, str] = field(default_factory=dict)  # [cost] events: label -> Apify event name
    input_defaults: dict[str, Any] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    require_any: list[str] = field(default_factory=list)  # [input] require_any: knob names, one must be set
    map: dict[str, str] = field(default_factory=dict)
    drop: list[str] = field(default_factory=list)
    mode: Literal["ppe", "compute"] = "ppe"  # [cost] mode: compute = your own Actor (R-P2-2)
    memory_mbytes: int | None = None  # compute: sent as the run's `memory`
    timeout_secs: int | None = None  # compute: sent as the run's `timeout`

    @property
    def per_item_events(self) -> list[str]:
        """The Apify event names, in order (the values of `events`): the ONE source is `events`."""
        return list(self.events.values())


@dataclass(frozen=True)
class Lock:
    actor_id: str
    actor: str
    build_number: str
    build_id: str
    pricing_model: str
    events: dict[str, float]
    price_tier: str
    start_fee_usd: float
    minimal_max_total_charge_usd: float | None  # the Actor's minimum maxTotalChargeUsd; None when unset
    input_schema_sha256: str
    output_schema_sha256: str
    input_schema: dict[str, Any]
    output_fields: list[str]
    locked_at: str
    compute_unit_usd: float | None = None  # COMPUTE locks: $ per compute unit at lock time (R-P2-1)
    owner_user_id: str | None = None  # COMPUTE locks: the Actor's userId == the token's user


def _validate(raw: Any, schema_name: str, label: str) -> None:
    schema = json.loads(schema_path(schema_name).read_text(encoding="utf-8"))
    errors = sorted(
        jsonschema.Draft202012Validator(schema).iter_errors(raw),
        key=lambda e: list(e.absolute_path),
    )
    if errors:
        e = errors[0]
        where = ".".join(str(p) for p in e.absolute_path) or "<root>"
        raise HarnessError(EXIT_USAGE, f"{label}: {where}: {e.message}")


# A pinned build NUMBER, never a moving tag (R40). The schemas carry the same pattern (a test keeps them
# equal); this fullmatch also refuses what `re.search` lets through (a trailing newline).
BUILD_RE = re.compile(r"[0-9]+\.[0-9]+(\.[0-9]+)?")
# A record contract name: a plain file name (records/<name>.json, and a directory under the data root), so
# no separator, no leading dot, no control character. The profile and manifest schemas carry the same
# pattern (a test keeps them equal); the fullmatch also refuses a trailing newline.
RECORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _pinned(value: str, label: str) -> None:
    if not BUILD_RE.fullmatch(value):
        raise HarnessError(EXIT_USAGE, f"{label} must be a build number N.N or N.N.N, never a tag")


def _read(path: Path, parse, kind: str):
    try:
        return parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, f"{kind} file not found: {path.name}") from None
    except (OSError, UnicodeDecodeError) as e:
        raise HarnessError(EXIT_USAGE, f"cannot read {path.name}: {type(e).__name__}") from None
    except (tomllib.TOMLDecodeError, json.JSONDecodeError) as e:
        raise HarnessError(EXIT_USAGE, f"{path.name} is not valid {kind}: {e}") from None


def _reaches(source: str, dropped: str) -> bool:
    return source == dropped or source.startswith(dropped + ".") or dropped.startswith(source + ".")


def _check_map(slug: str, mapping: dict[str, str], drop: list[str]) -> None:
    for name, spec in mapping.items():
        try:
            parse_spec(spec)
            sources = source_paths(spec)
        except TransformError as e:
            raise HarnessError(EXIT_USAGE, f"{slug}: map field {name!r}: {e}") from None
        for src in sources:
            for d in drop:
                if _reaches(src.strip(), d.strip()):
                    raise HarnessError(
                        EXIT_USAGE, f"{slug}: map field {name!r} reads {src!r}, which drop removes ({d!r})"
                    )


def load_profile(path: Path) -> Profile:
    path = Path(path)
    raw = _read(path, tomllib.loads, "TOML")
    _validate(raw, "actor-profile.v1.json", path.name)
    _pinned(raw["build"], f"{path.name}: build")
    if not RECORD_RE.fullmatch(raw["record"]):
        raise HarnessError(EXIT_USAGE, f"{path.name}: record must be a plain record contract name")
    mapping = dict(raw["map"])
    drop = list(mapping.pop("drop", {}).get("fields", []))
    inp = raw["input"]
    slug = path.name.removesuffix(".toml")
    _check_map(slug, mapping, drop)
    require_any = list(inp.get("require_any", []))
    unaliased = [k for k in require_any if k not in inp["aliases"]]
    if unaliased:
        raise HarnessError(
            EXIT_USAGE,
            f"{slug}: [input] require_any names knob(s) {unaliased} that [input.aliases] does not map",
        )
    cost = raw["cost"]
    return Profile(
        slug=path.name.removesuffix(".toml"),
        actor=raw["actor"],
        build=raw["build"],
        record=raw["record"],
        cap_usd_per_run=float(cost["cap_usd_per_run"]),
        events=dict(cost.get("events", {})),  # the schema requires events for ppe
        input_defaults=dict(inp.get("defaults", {})),
        aliases=dict(inp["aliases"]),
        require_any=require_any,
        map=mapping,
        drop=drop,
        mode=cost.get("mode", "ppe"),
        memory_mbytes=cost.get("memory_mbytes"),
        timeout_secs=cost.get("timeout_secs"),
    )


LOCK_SCHEMA = f"actor-lock.v{LOCK_VERSION}.json"


def _slug_of_lock(path: Path) -> str:
    return path.name.removesuffix(".lock.json")


def load_lock(path: Path) -> Lock:
    """An actor-lock.v2 file. A v1 lock (no lock_version), or a lock whose input_schema still carries
    upstream prose, exits 2 naming the offline migration (`profile check --rewrite-lock <slug>`)."""
    path = Path(path)
    raw = _read(path, json.loads, "JSON")
    migrate = f"run `profile check --rewrite-lock {_slug_of_lock(path)}`"
    if isinstance(raw, dict) and "lock_version" not in raw:
        raise HarnessError(EXIT_USAGE, f"{path.name}: an actor-lock.v1 lock: {migrate}")
    _validate(raw, LOCK_SCHEMA, path.name)
    if scrub_schema(raw["input_schema"]) != raw["input_schema"]:
        raise HarnessError(
            EXIT_USAGE, f"{path.name}: input_schema carries more than its validation core: {migrate}"
        )
    _pinned(raw["build_number"], f"{path.name}: build_number")
    raw = {k: v for k, v in raw.items() if k != "lock_version"}
    return Lock(
        **{
            **raw,
            "events": {k: float(v) for k, v in raw["events"].items()},
            "start_fee_usd": float(raw["start_fee_usd"]),
            "minimal_max_total_charge_usd": (
                None
                if raw["minimal_max_total_charge_usd"] is None
                else float(raw["minimal_max_total_charge_usd"])
            ),
        }
    )


def lock_text(lock: dict[str, Any]) -> str:
    """The one on-disk form of a lock: sorted keys, indent 2, trailing newline."""
    return json.dumps(lock, sort_keys=True, indent=2) + "\n"


def rewrite_lock(path: Path) -> bool:
    """Migrate one lock to actor-lock.v2 offline: scrub its input_schema to the validation core and set
    lock_version. Every other field, the drift hash of the full upstream schema included, is kept as is.
    A v1 lock must be a valid v1 lock first (exit 2, nothing written). Atomic; True when the file changed."""
    path = Path(path)
    raw = _read(path, json.loads, "JSON")
    if isinstance(raw, dict) and "lock_version" not in raw:
        _validate(raw, "actor-lock.v1.json", path.name)
    elif not isinstance(raw, dict) or not isinstance(raw.get("input_schema"), dict):
        _validate(raw, LOCK_SCHEMA, path.name)  # names the problem
    new = {**raw, "lock_version": LOCK_VERSION, "input_schema": scrub_schema(raw["input_schema"])}
    _validate(new, LOCK_SCHEMA, path.name)
    text = lock_text(new)
    if text == path.read_text(encoding="utf-8"):
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".lock-", suffix=".json.tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    return True


def profile_slugs(actors: Path) -> list[str]:
    """Every profile slug under actors/ (`<slug>.toml`), sorted."""
    return sorted(p.name.removesuffix(".toml") for p in Path(actors).glob("*.toml"))


def load_contract(root: Path, record: str) -> dict[str, Any]:
    """records/<record>.json: readable JSON and a valid JSON Schema (Draft 2020-12)."""
    path = Path(root) / "records" / f"{record}.json"
    contract = _read(path, json.loads, "JSON")
    try:
        jsonschema.Draft202012Validator.check_schema(contract)
    except jsonschema.SchemaError:
        raise HarnessError(EXIT_USAGE, f"record contract {path.name} is not a valid JSON Schema") from None
    return contract


def validate_profile(root: Path, slug: str, knobs: list[str]) -> Profile:
    """Offline: profile + lock load, agree with each other, the record contract exists and covers the map,
    and every input alias is a knob harness.toml declares. Raises the first HarnessError."""
    actors = Path(root) / "actors"
    profile = load_profile(actors / f"{slug}.toml")
    lock = load_lock(actors / f"{slug}.lock.json")
    check_pricing_model(slug, lock)
    validate_against_lock(profile, lock)
    # `limit` is schema-required and read by plan whether or not it is a declared knob
    undeclared = sorted(set(profile.aliases) - set(knobs) - {"limit"})
    if undeclared:
        raise HarnessError(EXIT_USAGE, f"{slug}: input alias(es) {undeclared} are not knobs in harness.toml")
    contract = load_contract(root, profile.record)
    props = contract.get("properties")
    if isinstance(props, dict) and contract.get("additionalProperties") is False:
        outside = sorted(set(profile.map) - set(props))
        if outside:
            raise HarnessError(EXIT_USAGE, f"{slug}: map field(s) {outside} are not in {profile.record}")
    unmapped = sorted(set(contract.get("required", [])) - set(profile.map))
    if unmapped:
        raise HarnessError(EXIT_USAGE, f"{slug}: {profile.record} requires unmapped field(s) {unmapped}")
    return profile


def check_pricing_model(slug: str, lock: Lock) -> None:
    """A lock must be PPE or COMPUTE (the only two capped paths); anything else exits 4."""
    if lock.pricing_model not in (PPE, COMPUTE):
        raise HarnessError(
            EXIT_PRICING, f"{slug}: pricing model {lock.pricing_model!r} is neither {PPE} nor {COMPUTE}"
        )


def validate_against_lock(profile: Profile, lock: Lock) -> None:
    """Profile and lock must describe the same pinned build, the profile's mode must sit on the lock's
    pricing model, and the profile's events must be priced."""
    if profile.actor != lock.actor:
        raise HarnessError(
            EXIT_USAGE, f"{profile.slug}: lock is for {lock.actor}, profile for {profile.actor}"
        )
    if MODE_MODEL.get(profile.mode) != lock.pricing_model:
        raise HarnessError(
            EXIT_USAGE,
            f"{profile.slug}: profile mode {profile.mode!r} does not match lock pricing model "
            f"{lock.pricing_model!r}",
        )
    if profile.build != lock.build_number:
        raise HarnessError(
            EXIT_DRIFT, f"{profile.slug}: profile build {profile.build} != locked build {lock.build_number}"
        )
    for event in profile.per_item_events:
        if event not in lock.events:
            raise HarnessError(EXIT_USAGE, f"{profile.slug}: event {event!r} is not priced in the lock")
