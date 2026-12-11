"""Worst-case cost projection for a pay-per-event run.

Pattern: agentic-jobseek scripts/ats-index-call.py `projected()` — limit x per-item price
+ start fee, rounded to 5 dp. Here the per-item price is the sum over the profile's events.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

from nix_apify import compute
from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.profile import Lock, Profile


def projected_max(profile: Profile, lock: Lock, limit: int) -> float:
    """Upper bound in USD, exact decimal arithmetic, rounded UP at 5 dp so a plan never under-projects.
    A compute profile projects its size at the LOCKED $/CU (the live re-check refuses a rise above it)."""
    if profile.mode == "compute":
        if profile.memory_mbytes is None or profile.timeout_secs is None or lock.compute_unit_usd is None:
            raise HarnessError(
                EXIT_USAGE, f"{profile.slug}: compute mode needs memory, timeout and a CU price"
            )
        return compute.projected_max(profile.memory_mbytes, profile.timeout_secs, lock.compute_unit_usd)
    try:
        per_item = sum((Decimal(str(lock.events[e])) for e in profile.per_item_events), Decimal(0))
    except KeyError as e:
        raise HarnessError(
            EXIT_USAGE, f"{profile.slug}: event {e.args[0]!r} is not priced in the lock"
        ) from None
    total = Decimal(limit) * per_item + Decimal(str(lock.start_fee_usd))
    return float(total.quantize(Decimal("0.00001"), rounding=ROUND_CEILING))
