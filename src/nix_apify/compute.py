"""Compute mode: capped runs of the operator's OWN Actors (Plan 2, R-P2-1, R-P2-2).

A private Actor run by its owner is billed as platform compute, not pay-per-event, so `maxTotalChargeUsd`
does not bind. The cap is the run's size instead: every run sends `memory` and `timeout` (the server kills
it at the timeout), and the projection is memory_GB x timeout_h x compute_unit_usd. The compute-unit price
is operator-declared (`harness.toml [budget] compute_unit_usd`, R-P2-1), recorded in the lock, and a rise
since the lock refuses the run (exit 5). Apify's monthly usage endpoint (`GET /v2/users/me/usage/monthly`,
`ACTOR_COMPUTE_UNITS.baseUnitPriceUsd`) can report it, optionally and only for a month with usage, so it
cannot be the source; a warn-only cross-check against it is future work.

An Actor you own runs in compute mode ALWAYS, whatever its pricing model (operator ruling 2026-12-21): a
pay-per-event price on your own Actor does not make `maxTotalChargeUsd` bind your own runs, so PPE mode
refuses an owned Actor (`check_not_owner`, exit 4).
"""

from __future__ import annotations

from decimal import ROUND_CEILING, Decimal
from typing import Any

from nix_apify.errors import EXIT_COST, EXIT_DRIFT, EXIT_PRICING, EXIT_USAGE, HarnessError

DEFAULT_TIMEOUT_SECS = 300
DEFAULT_MEMORY_MBYTES = 1024
# Apify's run memory: a power of 2 from 128 MB to 32,768 MB (the profile schema carries the same list, pinned
# equal by a test). Source: https://docs.apify.com/actors/running/usage-and-resources (Memory limits)
MEMORY_MBYTES = tuple(128 * 2**i for i in range(9))


def projected_max(memory_mbytes: int, timeout_secs: int, cu_usd: float) -> float:
    """memory_GB x timeout_h x $/CU, exact decimal arithmetic, rounded UP at 5 dp (never under-projects).
    One CU = 1 GB for 1 hour."""
    total = Decimal(memory_mbytes) * Decimal(timeout_secs) * Decimal(str(cu_usd)) / Decimal(1024 * 3600)
    return float(total.quantize(Decimal("0.00001"), rounding=ROUND_CEILING))


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def check_size(memory_mbytes: Any, timeout_secs: Any) -> None:
    """The size a compute run sends must be bounded: memory an Apify size, timeout an int >= 1 (never 0,
    negative, a bool or a float). Exit 2 otherwise."""
    if not (
        _int(memory_mbytes) and memory_mbytes in MEMORY_MBYTES and _int(timeout_secs) and timeout_secs >= 1
    ):
        raise HarnessError(
            EXIT_USAGE,
            "a compute run needs memory in Apify's sizes (128..32768 MB) and an integer timeout >= 1 s",
        )


def check_fits(memory_mbytes: Any, timeout_secs: Any, cu_usd: float, cap_usd: float, slug: str) -> None:
    """Before a compute run: the size is bounded (2) and its projection at the locked $/CU fits the per-run
    cap the month admitted (3), so the server's timeout and the ledger's figure cannot drift apart."""
    check_size(memory_mbytes, timeout_secs)
    projected = projected_max(memory_mbytes, timeout_secs, cu_usd)
    if projected > cap_usd:
        raise HarnessError(
            EXIT_COST, f"{slug}: compute size projects ${projected:.5f}, above the cap ${cap_usd:.5f} per run"
        )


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


def check_not_owner(actor: dict[str, Any], me: dict[str, Any], name: str) -> None:
    """The PPE path's inverse of check_owner (operator ruling 2026-12-21: an Actor you own runs in compute
    mode ALWAYS, since an owner's run may be billed as platform usage, where `maxTotalChargeUsd` does not
    bind). Exit 4 when the token's user owns the Actor; fails closed (4) when either id is unreadable."""
    owner, user = _user_id(actor.get("userId")), _user_id(me.get("id"))
    if owner is None or user is None:
        raise HarnessError(EXIT_PRICING, f"{name}: the Actor's owner or the token's user is unreadable")
    if owner == user:
        raise HarnessError(EXIT_PRICING, f"{name}: your own Actor: use profile add --mode compute")


def harness_cu(compute_unit_usd: float | None, slug: str) -> Decimal:
    """The operator-declared $/CU; a compute profile without it is a config error (exit 2)."""
    if compute_unit_usd is None:
        raise HarnessError(EXIT_USAGE, f"{slug}: compute mode needs harness.toml [budget] compute_unit_usd")
    return Decimal(str(compute_unit_usd))


def check_live(api: Any, slug: str, lock: Any, compute_unit_usd: float | None) -> None:
    """The live re-check before a compute run (the PPE path's check_live_prices): harness CU declared
    (2), same Actor id (5), the token's user owns it (4) and is the owner the lock was made for (5), and
    the declared CU price has not risen (5). Its pricing model does not matter: an Actor you own runs in
    compute mode always (operator ruling 2026-12-21), pay-per-event priced or not."""
    cu = harness_cu(compute_unit_usd, slug)  # before any request
    actor = api.actor(lock.actor)
    if actor.get("id") != lock.actor_id:
        raise HarnessError(EXIT_DRIFT, f"{slug}: actor identity changed since the lock (id differs)")
    check_owner(actor, api.me())
    if actor.get("userId") != lock.owner_user_id:
        raise HarnessError(EXIT_DRIFT, f"{slug}: actor owner changed since the lock; re-lock")
    if cu > Decimal(str(lock.compute_unit_usd)):
        raise HarnessError(EXIT_DRIFT, f"{slug}: harness compute_unit_usd rose above the lock's; re-lock")
