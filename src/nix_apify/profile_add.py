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
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

from nix_apify import compute
from nix_apify.api import ApifyApi, input_schema_of
from nix_apify.errors import EXIT_DRIFT, EXIT_FAILURE, EXIT_PRICING, EXIT_USAGE, HarnessError
from nix_apify.pricing import (
    COMPUTE,
    FLAT,
    PPE,
    current_pricing,
    lock_tier,
    minimal_max_charge,
    platform_usage_paid_by_user,
    resolve_events,
    start_fee,
)
from nix_apify.profile import Lock, _pinned, load_lock, load_profile, lock_text, validate_against_lock
from nix_apify.runner import ts, utc_now
from nix_apify.schema_scrub import LOCK_VERSION, scrub_schema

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
    "owner_user_id",
    "compute_unit_usd",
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


@dataclass(frozen=True)
class _Sizing:
    """A compute draft's [cost]: memory, timeout and the cap (the projection rounded up to the cent)."""

    memory_mbytes: int
    timeout_secs: int
    cap_usd: str


# Rendered by hand, not by a TOML writer (fleet d4-068): the draft carries guidance comments (`# TODO`, `# hard
# $ cap per run`) that a writer cannot emit (nixpkgs `python3Packages.tomli-w` 1.2.0 writes no comments),
# and the CLI stays stdlib-first (`jsonschema` its one dependency). Every string goes through `_q`, and
# the draft is re-read with `tomllib` (validate_against_lock) before it is kept.
def _render_toml(
    full_name: str,
    build: str,
    slug: str,
    events: list[str],
    knobs: list[str],
    aliases: dict[str, str],
    fields: list[str],
    sizing: _Sizing | None = None,
) -> str:
    lines = [
        f"actor  = {_q(full_name)}",
        f"build  = {_q(build)}",
        f"record = {_q(slug + '.v1')}  # TODO: placeholder record schema name",
        "",
        "[cost]",
    ]
    if sizing is None:
        lines += [
            f"cap_usd_per_run = {DEFAULT_CAP_USD}  # hard $ cap per run; set deliberately",
            "# every per-item event the Actor charges; remove the ones this profile does not use",
            "events = { " + ", ".join(f"{_q(e)} = {_q(e)}" for e in events) + " }",
        ]
    else:
        lines += [
            'mode = "compute"  # your own Actor: capped by memory x timeout x harness compute_unit_usd',
            f"memory_mbytes = {sizing.memory_mbytes}  # sent on every run",
            f"timeout_secs = {sizing.timeout_secs}  # sent on every run; the server kills the run at it",
            f"cap_usd_per_run = {sizing.cap_usd}  # the projection rounded up to the cent; set deliberately",
        ]
    lines += ["", "[input.aliases]"]
    for knob in knobs:
        if knob in aliases:
            lines.append(f"{_q(knob)} = {_q(aliases[knob])}")
        elif knob != "limit" or sizing is not None:  # a compute profile needs no limit alias (R-P2-2)
            lines.append(f"# {_q(knob)} = ...  # TODO: no input property matched")
    if "limit" not in aliases and sizing is None:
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


def _ppe_pricing(full_name: str, actor: dict[str, Any], me: dict[str, Any], now: datetime) -> dict[str, Any]:
    """A PPE lock's pricing fields from the live Actor, or a refusal (exit 4). An Actor the token's user
    owns is refused first: it runs in compute mode always (operator ruling 2026-12-21)."""
    compute.check_not_owner(actor, me, full_name)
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
    return {
        "pricing_model": PPE,
        "events": {k: float(v) for k, v in live.events.items() if v is not None},
        "price_tier": live.tier,
        "start_fee_usd": float(live.start_fee),
        "minimal_max_total_charge_usd": None if live.minimal is None else float(live.minimal),
    }


def _compute_pricing(actor: dict[str, Any], me: dict[str, Any], cu: Decimal) -> dict[str, Any]:
    """A COMPUTE lock's pricing fields: the token's user owns the Actor (4), whatever its pricing model (an
    Actor you own runs in compute mode always, operator ruling 2026-12-21). No events, no start fee, no
    minimum: the cap is the run's size."""
    compute.check_owner(actor, me)
    return {
        "pricing_model": COMPUTE,
        "events": {},
        "price_tier": FLAT,
        "start_fee_usd": 0,
        "minimal_max_total_charge_usd": None,
        "compute_unit_usd": float(cu),
        "owner_user_id": str(actor["userId"]),
    }


def _sizing(actor: dict[str, Any], cu: Decimal) -> _Sizing:
    """Memory from the Actor's defaultRunOptions (when it is an Apify size, else 1024), timeout 300 s, and
    the cap = the projection rounded UP to the cent."""
    memory = (actor.get("defaultRunOptions") or {}).get("memoryMbytes")
    if isinstance(memory, bool) or memory not in compute.MEMORY_MBYTES:
        memory = compute.DEFAULT_MEMORY_MBYTES
    timeout = compute.DEFAULT_TIMEOUT_SECS
    projected = Decimal(str(compute.projected_max(memory, timeout, float(cu))))
    cap = max(projected.quantize(Decimal("0.01"), rounding=ROUND_CEILING), Decimal("0.01"))
    return _Sizing(int(memory), timeout, str(cap))


def _lock_of(
    full_name: str,
    actor: dict[str, Any],
    build_number: str,
    build_id: str,
    build: dict[str, Any],
    pricing: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """The ONE lock layout (add writes it, repin rewrites it)."""
    input_schema = input_schema_of(build)
    dataset = _dataset_schema(build)
    return {
        "lock_version": LOCK_VERSION,
        "actor_id": str(actor.get("id") or ""),
        "actor": full_name,
        "build_number": build_number,
        "build_id": build_id,
        **pricing,
        "input_schema_sha256": _canonical_hash(input_schema),  # the FULL upstream schema: the drift check's
        "output_schema_sha256": _canonical_hash(dataset),
        "input_schema": scrub_schema(input_schema),  # its validation core only: upstream prose stays out
        "output_fields": _output_fields(dataset),
        "locked_at": ts(now),
    }


def add(
    full_name: str,
    actors_dir: Path,
    knobs: list[str],
    api: ApifyApi,
    now: datetime | None = None,
    *,
    mode: str = "ppe",
    compute_unit_usd: float | None = None,
) -> tuple[Path, Path]:
    """Lock the current pricing and latest build; write <slug>.toml (draft) and <slug>.lock.json.
    mode "ppe": a pay-per-event Actor. mode "compute": your own Actor (owner == the token's user),
    priced at the harness's declared $/CU (required, exit 2 before any request)."""
    now = now or utc_now()
    slug = _slug_of(full_name)
    if mode not in ("ppe", "compute"):
        raise HarnessError(EXIT_USAGE, f"unknown mode {mode!r}")
    cu = compute.harness_cu(compute_unit_usd, slug) if mode == "compute" else None
    actors_dir = Path(actors_dir)
    toml_path, lock_path = actors_dir / f"{slug}.toml", actors_dir / f"{slug}.lock.json"
    if any(p.exists() or p.is_symlink() for p in (toml_path, lock_path)):
        raise HarnessError(EXIT_USAGE, f"profile {slug!r} already exists; edit or remove it first")

    actor = api.actor(full_name)
    sizing = None
    if cu is None:
        pricing = _ppe_pricing(full_name, actor, api.me(), now)
    else:
        pricing = _compute_pricing(actor, api.me(), cu)
        sizing = _sizing(actor, cu)
    tagged = (actor.get("taggedBuilds") or {}).get("latest")
    if not isinstance(tagged, dict) or not tagged.get("buildId") or not tagged.get("buildNumber"):
        raise HarnessError(EXIT_FAILURE, f"{full_name}: no latest tagged build")
    build = api.build(str(tagged["buildId"]))
    input_schema = input_schema_of(build)
    lock = _lock_of(full_name, actor, str(tagged["buildNumber"]), str(tagged["buildId"]), build, pricing, now)
    fields = lock["output_fields"]
    properties = input_schema.get("properties")
    aliases = _guess_aliases(knobs, set(properties) if isinstance(properties, dict) else set())
    toml_text = _render_toml(
        full_name, lock["build_number"], slug, list(lock["events"]), knobs, aliases, fields, sizing
    )
    lock_json = lock_text(lock)

    actors_dir.mkdir(parents=True, exist_ok=True)
    toml_tmp = lock_tmp = None
    try:
        toml_tmp, lock_tmp = (
            _tmp(actors_dir, toml_text, ".toml.tmp"),
            _tmp(actors_dir, lock_json, ".json.tmp"),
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


def check(
    slug: str,
    actors_dir: Path,
    api: ApifyApi,
    now: datetime | None = None,
    *,
    compute_unit_usd: float | None = None,
) -> Drift:
    """Compare the lock with the live Actor: pinned build's schemas, newest build, pricing (rise or fall).
    A COMPUTE lock is compared with the harness's declared `compute_unit_usd` instead of a live price."""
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

    if lock.pricing_model == COMPUTE:
        # your own Actor: no live price exists (R-P2-1) and its pricing model does not matter (owned =
        # compute always); the drift is a new owner, or the harness's declared $/CU differing from the
        # locked one (a missing one differs too)
        if actor.get("userId") != lock.owner_user_id:
            changed.add("owner_user_id")
        if compute_unit_usd is None or Decimal(str(compute_unit_usd)) != Decimal(str(lock.compute_unit_usd)):
            changed.add("compute_unit_usd")
        return Drift(changed=[f for f in DRIFT_FIELDS if f in changed])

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


# --- repin -----------------------------------------------------------------------------------
# What a repin reports, in this order; events are reported one by one (`events.<name>`)
REPIN_FIELDS = (
    "build_number",
    "build_id",
    "pricing_model",
    "events",
    "price_tier",
    "start_fee_usd",
    "minimal_max_total_charge_usd",
    "input_schema_sha256",
    "output_schema_sha256",
    "output_fields",
)
CORE_FIELD = "input_schema (core)"  # the scrubbed input schema the lock keeps
_BUILD_LINE = re.compile(r'^(build\s*=\s*)"([^"\n]*)"', re.MULTILINE)


@dataclass(frozen=True)
class Change:
    field: str
    old: Any
    new: Any


@dataclass(frozen=True)
class Repin:
    slug: str
    build: str
    changes: list[Change]
    written: bool


def _diff(old: dict[str, Any], new: dict[str, Any]) -> list[Change]:
    out: list[Change] = []
    for name in REPIN_FIELDS:
        if name == "events":
            before, after = old.get("events") or {}, new.get("events") or {}
            for event in sorted({*before, *after}):
                if before.get(event) != after.get(event):
                    out.append(Change(f"events.{event}", before.get(event), after.get(event)))
        elif old.get(name) != new.get(name):
            out.append(Change(name, old.get(name), new.get(name)))
    if old.get("input_schema") != new.get("input_schema"):
        # same upstream schema (or not), different kept core: e.g. a lock scrubbed before a keyword was kept.
        # Reported by short hash: the core is schema text, not a value to print.
        short = {k: _canonical_hash(d.get("input_schema"))[:12] for k, d in (("old", old), ("new", new))}
        out.append(Change(CORE_FIELD, short["old"], short["new"]))
    return out


def _pick_build(actor: dict[str, Any], api: ApifyApi, build: str | None, name: str) -> tuple[str, str]:
    """(build number, build id): the `latest` tag, or a named build that SUCCEEDED."""
    if build is None:
        tagged = (actor.get("taggedBuilds") or {}).get("latest")
        if not isinstance(tagged, dict) or not tagged.get("buildId") or not tagged.get("buildNumber"):
            raise HarnessError(EXIT_FAILURE, f"{name}: no latest tagged build")
        return str(tagged["buildNumber"]), str(tagged["buildId"])
    _pinned(build, "--build")
    for item in api.iter_builds(str(actor.get("id") or "")):
        if str(item.get("buildNumber")) == build:
            if item.get("status") != "SUCCEEDED" or not item.get("id"):
                raise HarnessError(
                    EXIT_USAGE, f"{name}: build {build} is {item.get('status')}, not SUCCEEDED"
                )
            return build, str(item["id"])
    raise HarnessError(EXIT_USAGE, f"{name}: no build {build}")


def repin(
    slug: str, actors_dir: Path, api: ApifyApi, now: datetime | None = None, *, build: str | None = None
) -> Repin:
    """Re-pin a pay-per-event profile to its Actor's latest build, or to `build` (N.N.N), reading the Actor
    live (read-only). Rewrites the lock (build, prices and tier, scrubbed input schema, hashes, locked_at)
    and ONLY the profile's `build` line; map, aliases and defaults are never touched. Refuses what `add`
    refuses (exit 4), a name that now resolves to another Actor (5), and a lock whose new prices no longer
    cover the profile's events. Nothing changed: nothing is written."""
    now = now or utc_now()
    actors_dir = Path(actors_dir)
    toml_path, lock_path = actors_dir / f"{slug}.toml", actors_dir / f"{slug}.lock.json"
    profile, lock = load_profile(toml_path), load_lock(lock_path)
    if lock.pricing_model != PPE:
        raise HarnessError(
            EXIT_PRICING, f"{slug}: repin re-pins pay-per-event locks only (this one is {lock.pricing_model})"
        )
    actor = api.actor(lock.actor)
    if actor.get("id") != lock.actor_id:
        raise HarnessError(EXIT_DRIFT, f"{slug}: {lock.actor} now resolves to another Actor; add it afresh")
    pricing = _ppe_pricing(lock.actor, actor, api.me(), now)
    number, build_id = _pick_build(actor, api, build, lock.actor)
    new = _lock_of(lock.actor, actor, number, build_id, api.build(build_id), pricing, now)
    old = json.loads(lock_path.read_text(encoding="utf-8"))
    changes = _diff(old, new)
    if not changes:
        return Repin(slug, number, [], written=False)

    toml_text = toml_path.read_text(encoding="utf-8")
    lines = _BUILD_LINE.findall(toml_text)
    if len(lines) != 1 or lines[0][1] != profile.build:
        raise HarnessError(EXIT_USAGE, f'{toml_path.name}: expected exactly one `build = "..."` line')
    new_toml = _BUILD_LINE.sub(lambda m: f'{m.group(1)}"{number}"', toml_text, count=1)
    toml_tmp = lock_tmp = None
    try:
        toml_tmp, lock_tmp = (
            _tmp(actors_dir, new_toml, ".toml.tmp"),
            _tmp(actors_dir, lock_text(new), ".json.tmp"),
        )
        validate_against_lock(
            load_profile(Path(toml_tmp)), load_lock(Path(lock_tmp))
        )  # both must still agree
        os.replace(lock_tmp, lock_path)
        lock_tmp = None
        os.replace(toml_tmp, toml_path)
        toml_tmp = None
    finally:
        for leftover in (toml_tmp, lock_tmp):
            if leftover:
                os.unlink(leftover)
    return Repin(slug, number, changes, written=True)
