"""`profile add` (draft profile + lock from the live Actor) and `profile check` (drift vs the lock).

Read-only against the API: only GET calls. The draft TOML is generated text (stdlib has no TOML writer)
and is re-loaded through load_profile/load_lock before it is published.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from nix_apify.api import ApifyApi, input_schema_of
from nix_apify.errors import EXIT_FAILURE, EXIT_PRICING, EXIT_USAGE, HarnessError
from nix_apify.pricing import (
    FLAT,
    PPE,
    current_pricing,
    lock_tier,
    minimal_max_charge,
    platform_usage_paid_by_user,
    resolve_events,
    start_fee,
)
from nix_apify.profile import Lock, load_lock, load_profile, validate_against_lock
from nix_apify.runner import ts, utc_now

DEFAULT_CAP_USD = "0.50"
DRIFT_FIELDS = (
    "actor_id",
    "build",
    "input_schema",
    "output_schema",
    "pricing_model",
    "events",
    "price_tier",
    "start_fee",
    "minimal_max_total_charge_usd",
)
# knob -> input properties it commonly maps to, after an exact-name match fails
SYNONYMS: dict[str, tuple[str, ...]] = {
    "limit": ("maxItems", "maxResults", "resultsLimit", "maxCrawledItems", "maxCrawledPlaces", "maxRecords"),
    "query": ("searchQuery", "search", "searchTerm", "searchTerms", "keyword", "keywords", "queries"),
    "urls": ("startUrls", "url", "startUrl", "urlList"),
}


@dataclass(frozen=True)
class Drift:
    changed: list[str]


def _canonical_hash(obj: Any) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _dataset_schema(build: dict[str, Any]) -> dict[str, Any]:
    storages = (build.get("actorDefinition") or {}).get("storages") or {}
    dataset = storages.get("dataset") if isinstance(storages, dict) else None
    return dataset if isinstance(dataset, dict) else {}


def _output_fields(dataset: dict[str, Any]) -> list[str]:
    fields = dataset.get("fields")
    # documented build shape (top-level properties) first, then the dataset-schema spec's fields.properties
    for props in (dataset.get("properties"), fields.get("properties") if isinstance(fields, dict) else None):
        if isinstance(props, dict) and props:
            return [str(k) for k in props]
    found: list[str] = []
    views = dataset.get("views")
    for view in views.values() if isinstance(views, dict) else []:
        transformation = view.get("transformation") if isinstance(view, dict) else None
        listed = transformation.get("fields") if isinstance(transformation, dict) else None
        for name in listed if isinstance(listed, list) else []:
            if isinstance(name, str) and name not in found:
                found.append(name)
    return found


@dataclass(frozen=True)
class _Live:
    model: str | None
    events: dict[str, Decimal | None]  # resolved price per event; None when unreadable
    start_fee: Decimal | None
    tier: str
    unreadable: bool
    platform_paid: bool = False  # isPPEPlatformUsagePaidByUser: compute billed to the user (R40)
    minimal_readable: bool = True
    minimal: Decimal | None = None  # minimalMaxTotalChargeUsd


def _live_pricing(actor: dict[str, Any], now: datetime) -> _Live:
    """The current pricingInfo resolved through the shared pricing resolver."""
    pricing = current_pricing(actor, now)
    if pricing is None:
        return _Live(None, {}, None, FLAT, False)
    charge = (pricing.get("pricingPerEvent") or {}).get("actorChargeEvents")
    charge = charge if isinstance(charge, dict) else {}
    resolved = resolve_events(actor, charge)
    fee = start_fee(actor, charge)
    priced = [v for v in (*resolved.values(), fee) if v is not None]
    minimal_readable, minimal = minimal_max_charge(pricing)
    return _Live(
        pricing.get("pricingModel"),
        {k: v[0] if v else None for k, v in resolved.items()},
        fee[0] if fee else None,
        lock_tier([tag for _, tag in priced]),
        unreadable=fee is None or any(v is None for v in resolved.values()),
        platform_paid=platform_usage_paid_by_user(pricing),
        minimal_readable=minimal_readable,
        minimal=minimal,
    )


def _refuse_platform_usage(name: str, live: _Live) -> None:
    if live.model == PPE and live.platform_paid:
        raise HarnessError(EXIT_PRICING, f"{name}: platform usage billed to the user: not projectable in v1")


def _slug_of(full_name: str) -> str:
    if not re.fullmatch(r"[^/\s]+/[^/\s]+", full_name):
        raise HarnessError(EXIT_USAGE, "actor must be written owner/name")
    slug = re.sub(r"[^a-z0-9-]+", "-", full_name.split("/")[1].lower()).strip("-")
    if not slug:
        raise HarnessError(EXIT_USAGE, "actor name yields no usable profile slug")
    return slug


def _guess_aliases(knobs: list[str], properties: set[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for knob in knobs:
        candidates = (knob, *SYNONYMS.get(knob, ()))
        match = next((c for c in candidates if c in properties), None)
        if match:
            found[knob] = match
    return found


def _q(text: str) -> str:
    return json.dumps(text)  # a TOML basic string; also keeps remote text from breaking out of a comment


def _render_toml(
    full_name: str,
    build: str,
    slug: str,
    events: list[str],
    knobs: list[str],
    aliases: dict[str, str],
    fields: list[str],
) -> str:
    lines = [
        f"actor  = {_q(full_name)}",
        f"build  = {_q(build)}",
        f"record = {_q(slug + '.v1')}  # TODO: placeholder record schema name",
        "",
        "[cost]",
        f"cap_usd_per_run = {DEFAULT_CAP_USD}  # hard $ cap per run; set deliberately",
        "# every per-item event the Actor charges; remove the ones this profile does not use",
        "events = { " + ", ".join(f"{_q(e)} = {_q(e)}" for e in events) + " }",
        "",
        "[input.aliases]",
    ]
    for knob in knobs:
        if knob in aliases:
            lines.append(f"{_q(knob)} = {_q(aliases[knob])}")
        elif knob != "limit":
            lines.append(f"# {_q(knob)} = ...  # TODO: no input property matched")
    if "limit" not in aliases:
        lines.append(
            '"limit" = "limit"  # TODO: no input property matched; the profile requires a limit alias'
        )
    lines += ["", "[map]"]
    for name in fields:
        if name == "id":
            lines.append('"id" = "id"')
        else:
            lines.append(f"# TODO {_q(name)} = {_q(name)}")
    return "\n".join(lines) + "\n"


def _tmp(directory: Path, text: str, suffix: str) -> str:
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".profile-", suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    except BaseException:
        os.unlink(tmp)
        raise
    return tmp


def add(
    full_name: str, actors_dir: Path, knobs: list[str], api: ApifyApi, now: datetime | None = None
) -> tuple[Path, Path]:
    """Lock the current PPE pricing and latest build; write <slug>.toml (draft) and <slug>.lock.json."""
    now = now or utc_now()
    slug = _slug_of(full_name)
    actors_dir = Path(actors_dir)
    toml_path, lock_path = actors_dir / f"{slug}.toml", actors_dir / f"{slug}.lock.json"
    if any(p.exists() or p.is_symlink() for p in (toml_path, lock_path)):
        raise HarnessError(EXIT_USAGE, f"profile {slug!r} already exists; edit or remove it first")

    actor = api.actor(full_name)
    live = _live_pricing(actor, now)
    if live.model != PPE:
        raise HarnessError(EXIT_PRICING, f"{full_name}: pricing model {live.model!r} is not {PPE}")
    if not live.events:
        raise HarnessError(EXIT_PRICING, f"{full_name}: no per-item pay-per-event events to price")
    _refuse_platform_usage(full_name, live)
    if live.unreadable or live.start_fee is None or not live.minimal_readable:
        raise HarnessError(
            EXIT_PRICING,
            f"{full_name}: an event price, the start fee or minimalMaxTotalChargeUsd is unreadable",
        )
    tagged = (actor.get("taggedBuilds") or {}).get("latest")
    if not isinstance(tagged, dict) or not tagged.get("buildId") or not tagged.get("buildNumber"):
        raise HarnessError(EXIT_FAILURE, f"{full_name}: no latest tagged build")
    build = api.build(str(tagged["buildId"]))
    input_schema = input_schema_of(build)
    dataset = _dataset_schema(build)
    fields = _output_fields(dataset)

    lock = {
        "actor_id": str(actor.get("id") or ""),
        "actor": full_name,
        "build_number": str(tagged["buildNumber"]),
        "build_id": str(tagged["buildId"]),
        "pricing_model": PPE,
        "events": {k: float(v) for k, v in live.events.items() if v is not None},
        "price_tier": live.tier,
        "start_fee_usd": float(live.start_fee),
        "minimal_max_total_charge_usd": None if live.minimal is None else float(live.minimal),
        "input_schema_sha256": _canonical_hash(input_schema),
        "output_schema_sha256": _canonical_hash(dataset),
        "input_schema": input_schema,
        "output_fields": fields,
        "locked_at": ts(now),
    }
    properties = input_schema.get("properties")
    aliases = _guess_aliases(knobs, set(properties) if isinstance(properties, dict) else set())
    toml_text = _render_toml(
        full_name, lock["build_number"], slug, list(lock["events"]), knobs, aliases, fields
    )
    lock_text = json.dumps(lock, sort_keys=True, indent=2) + "\n"

    actors_dir.mkdir(parents=True, exist_ok=True)
    toml_tmp = lock_tmp = None
    try:
        toml_tmp, lock_tmp = (
            _tmp(actors_dir, toml_text, ".toml.tmp"),
            _tmp(actors_dir, lock_text, ".json.tmp"),
        )
        validate_against_lock(load_profile(Path(toml_tmp)), load_lock(Path(lock_tmp)))  # the draft must load
        os.replace(lock_tmp, lock_path)
        lock_tmp = None
        os.replace(toml_tmp, toml_path)
        toml_tmp = None
    finally:
        for leftover in (toml_tmp, lock_tmp):
            if leftover:
                os.unlink(leftover)
    return toml_path, lock_path


def check(slug: str, actors_dir: Path, api: ApifyApi, now: datetime | None = None) -> Drift:
    """Compare the lock with the live Actor: pinned build's schemas, newest build, pricing (rise or fall)."""
    now = now or utc_now()
    lock: Lock = load_lock(Path(actors_dir) / f"{slug}.lock.json")
    actor = api.actor(lock.actor)
    changed: set[str] = set()
    if actor.get("id") != lock.actor_id:  # the name now resolves to a different Actor than the lock's
        changed.add("actor_id")

    latest = (actor.get("taggedBuilds") or {}).get("latest")
    if not isinstance(latest, dict) or str(latest.get("buildNumber")) != lock.build_number:
        changed.add("build")

    try:
        pinned = api.build(lock.build_id)
    except HarnessError as exc:
        if "HTTP 404" not in exc.msg:
            raise
        changed.add("build")  # the pinned build is gone: the lock can no longer be used
    else:
        if _canonical_hash(input_schema_of(pinned)) != lock.input_schema_sha256:
            changed.add("input_schema")
        if _canonical_hash(_dataset_schema(pinned)) != lock.output_schema_sha256:
            changed.add("output_schema")

    live = _live_pricing(actor, now)
    _refuse_platform_usage(slug, live)
    if live.model != lock.pricing_model:
        changed.add("pricing_model")
    else:
        locked_min = lock.minimal_max_total_charge_usd
        if not live.minimal_readable or live.minimal != (
            None if locked_min is None else Decimal(str(locked_min))
        ):
            changed.add("minimal_max_total_charge_usd")
        locked = {k: Decimal(str(v)) for k, v in lock.events.items()}
        if live.events != locked:
            changed.add("events")
        if live.tier != lock.price_tier:
            changed.add("price_tier")
        if live.start_fee != Decimal(str(lock.start_fee_usd)):
            changed.add("start_fee")
    return Drift(changed=[f for f in DRIFT_FIELDS if f in changed])
