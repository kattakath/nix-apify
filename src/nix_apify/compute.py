"""Compute mode: capped runs of the operator's OWN Actors (Plan 2, R-P2-1, R-P2-2).

A private Actor run by its owner is billed as platform compute, not pay-per-event, so `maxTotalChargeUsd`
does not bind. The cap is the run's size instead: every run sends `memory` and `timeout` (the server kills
it at the timeout), and the projection is memory_GB x timeout_h x compute_unit_usd. Apify has no API for
an account's compute-unit price, so it is operator-declared (`harness.toml [budget] compute_unit_usd`),
recorded in the lock, and a rise since the lock refuses the run (exit 5).
"""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any

from nix_apify.errors import EXIT_DRIFT, EXIT_PRICING, EXIT_USAGE, HarnessError
from nix_apify.pricing import PPE, current_pricing

DEFAULT_TIMEOUT_SECS = 300
DEFAULT_MEMORY_MBYTES = 1024
# Apify's run memory: a power of 2 from 128 MB to 32 GB (the profile schema carries the same list)
MEMORY_MBYTES = tuple(128 * 2**i for i in range(9))


def projected_max(memory_mbytes: int, timeout_secs: int, cu_usd: float) -> float:
    """memory_GB x timeout_h x $/CU, exact decimal arithmetic, rounded UP at 5 dp (never under-projects).
    One CU = 1 GB for 1 hour."""
    total = Decimal(memory_mbytes) * Decimal(timeout_secs) * Decimal(str(cu_usd)) / Decimal(1024 * 3600)
    return float(total.quantize(Decimal("0.00001"), rounding=ROUND_CEILING))


def _user_id(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def check_owner(actor: dict[str, Any], me: dict[str, Any]) -> None:
    """The Actor's `userId` must be the token's user (`GET /users/me` id). Fails closed: a missing or
    unreadable id on either side refuses (exit 4), never compares None to None."""
    owner, user = _user_id(actor.get("userId")), _user_id(me.get("id"))
    if owner is None or user is None or owner != user:
        raise HarnessError(
            EXIT_PRICING,
            "compute mode is only for your own Actors: the Actor's owner is not the token's user",
        )


def harness_cu(compute_unit_usd: float | None, slug: str) -> Decimal:
    """The operator-declared $/CU; a compute profile without it is a config error (exit 2)."""
    if compute_unit_usd is None:
        raise HarnessError(EXIT_USAGE, f"{slug}: compute mode needs harness.toml [budget] compute_unit_usd")
    return Decimal(str(compute_unit_usd))


def check_live(api: Any, slug: str, lock: Any, compute_unit_usd: float | None, now: datetime) -> None:
    """The live re-check before a compute run (the PPE path's check_live_prices): harness CU declared
    (2), same Actor id (5), the token's user owns it (4) and is the owner the lock was made for (5), its
    pricing is still not pay-per-event (5: re-lock), and the declared CU price has not risen (5)."""
    cu = harness_cu(compute_unit_usd, slug)  # before any request
    actor = api.actor(lock.actor)
    if actor.get("id") != lock.actor_id:
        raise HarnessError(EXIT_DRIFT, f"{slug}: actor identity changed since the lock (id differs)")
    check_owner(actor, api.me())
    if actor.get("userId") != lock.owner_user_id:
        raise HarnessError(EXIT_DRIFT, f"{slug}: actor owner changed since the lock; re-lock")
    pricing = current_pricing(actor, now)
    if pricing is not None and pricing.get("pricingModel") == PPE:
        raise HarnessError(EXIT_DRIFT, f"{slug}: pricing model changed to {PPE} since the lock; re-lock")
    if cu > Decimal(str(lock.compute_unit_usd)):
        raise HarnessError(EXIT_DRIFT, f"{slug}: harness compute_unit_usd rose above the lock's; re-lock")
