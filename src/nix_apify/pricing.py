"""The single resolver from a live Actor's event pricing to one $ price per event (R38).

Used by `profile add`, `profile check` and the runner's live price re-check, so all three agree.
A flat `eventPriceUsd` is taken as is. A tiered event (documented map `eventTieredPricingUsd:
{TIER: {tieredEventPriceUsd}}` or array `tieredPricing: [{tier, priceUsd}]`) resolves to the price of
the Actor's `userTier` when that tier is listed for the event, else to the HIGHEST tier price (worst case).
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

PPE = "PAY_PER_EVENT"
COMPUTE = "COMPUTE"  # a lock's pricing_model for the operator's OWN Actor, capped by memory x timeout
FLAT = "FLAT"
MAX = "MAX"
START_EVENTS = ("apify-actor-start", "actor-start")
DEFAULT_START_PRICE = Decimal("0.00005")  # documented apify-actor-start default (api-shapes.md section 2)


def _number(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        out = Decimal(str(value))
    except InvalidOperation:
        return None
    return out if out.is_finite() and out >= 0 else None


def _tier_prices(entry: dict[str, Any]) -> dict[str, Decimal] | None:
    """tier -> price from either tiered shape; None when absent or any listed tier is unreadable."""
    prices: dict[str, Decimal] = {}
    mapped, listed = entry.get("eventTieredPricingUsd"), entry.get("tieredPricing")
    if isinstance(mapped, dict) and mapped:
        pairs = [
            (k, v.get("tieredEventPriceUsd") if isinstance(v, dict) else None) for k, v in mapped.items()
        ]
    elif isinstance(listed, list) and listed:
        pairs = [(t.get("tier"), t.get("priceUsd")) if isinstance(t, dict) else (None, None) for t in listed]
    else:
        return None
    for tier, raw in pairs:
        price = _number(raw)
        if not isinstance(tier, str) or price is None:
            return None
        prices[tier] = price
    return prices


def event_price(entry: Any, user_tier: str | None) -> tuple[Decimal, str] | None:
    """(price, tier used) of one actorChargeEvents entry; tier is FLAT, the user's tier or MAX.

    None when the entry carries no readable price (the caller refuses, never guesses)."""
    if not isinstance(entry, dict):
        return None
    flat = _number(entry.get("eventPriceUsd"))
    if flat is not None:
        return flat, FLAT
    prices = _tier_prices(entry)
    if not prices:
        return None
    if user_tier is not None and user_tier in prices:
        return prices[user_tier], user_tier
    return max(prices.values()), MAX


def user_tier_of(actor: dict[str, Any]) -> str | None:
    tier = actor.get("userTier")
    return tier if isinstance(tier, str) and tier else None


def resolve_events(actor: dict[str, Any], charge: dict[str, Any]) -> dict[str, tuple[Decimal, str] | None]:
    """Per-item events (start events excluded) -> (price, tier), None where unreadable."""
    tier = user_tier_of(actor)
    return {k: event_price(v, tier) for k, v in charge.items() if k not in START_EVENTS}


def start_fee(actor: dict[str, Any], charge: dict[str, Any]) -> tuple[Decimal, str] | None:
    """Start event price x ceil(default memory GB), min 1 (R6); None when it cannot be read."""
    entry = next((charge[n] for n in START_EVENTS if n in charge), None)
    priced = (DEFAULT_START_PRICE, FLAT) if entry is None else event_price(entry, user_tier_of(actor))
    memory = (actor.get("defaultRunOptions") or {}).get("memoryMbytes") or 1024
    try:
        gigabytes = math.ceil(Decimal(str(memory)) / 1024)
    except (InvalidOperation, ValueError, OverflowError):
        return None
    if priced is None:
        return None
    return priced[0] * max(1, gigabytes), priced[1]


def lock_tier(tags: list[str]) -> str:
    """One label for the whole lock: FLAT when nothing is tiered, the user's tier when every tiered
    event resolved to it, else MAX."""
    tiered = {t for t in tags if t != FLAT}
    if not tiered:
        return FLAT
    return tiered.pop() if len(tiered) == 1 else MAX


def current_pricing(actor: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """The pricingInfo in force now: the latest `startedAt` <= now. None when none has started yet
    (a future-only price list is never read as current)."""
    infos = [p for p in actor.get("pricingInfos") or [] if isinstance(p, dict)]
    stamp = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def started(p: dict[str, Any]) -> str:
        return str(p.get("startedAt") or "")

    live = [p for p in infos if started(p)[:19] + "Z" <= stamp]
    return max(live, key=started) if live else None


def platform_usage_paid_by_user(pricing: dict[str, Any]) -> bool:
    """True unless `isPPEPlatformUsagePaidByUser` is absent or exactly false (fail closed): platform
    compute billed to the user has no term in the projection, so v1 refuses it (R40)."""
    return "isPPEPlatformUsagePaidByUser" in pricing and pricing["isPPEPlatformUsagePaidByUser"] is not False


def minimal_max_charge(pricing: dict[str, Any]) -> tuple[bool, Decimal | None]:
    """(readable, value) of `minimalMaxTotalChargeUsd`: absent or null -> (True, None)."""
    raw = pricing.get("minimalMaxTotalChargeUsd")
    if raw is None:
        return True, None
    value = _number(raw)
    return value is not None, value
