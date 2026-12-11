"""Worst-case cost projection for a pay-per-event run.

Pattern: agentic-jobseek scripts/ats-index-call.py `projected()` — limit x per-item price
+ start fee, rounded to 5 dp. Here the per-item price is the sum over the profile's events.
"""

from __future__ import annotations

from decimal import ROUND_CEILING, Decimal

from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.profile import Lock, Profile


def projected_max(profile: Profile, lock: Lock, limit: int) -> float:
    """Upper bound in USD, exact decimal arithmetic, rounded UP at 5 dp so a plan never under-projects."""
    try:
        per_item = sum((Decimal(str(lock.events[e])) for e in profile.per_item_events), Decimal(0))
    except KeyError as e:
        raise HarnessError(
            EXIT_USAGE, f"{profile.slug}: event {e.args[0]!r} is not priced in the lock"
        ) from None
    total = Decimal(limit) * per_item + Decimal(str(lock.start_fee_usd))
    return float(total.quantize(Decimal("0.00001"), rounding=ROUND_CEILING))
