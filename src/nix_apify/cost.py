"""Worst-case cost projection for a pay-per-event run.

Pattern: agentic-jobseek scripts/ats-index-call.py `projected()` — limit x per-item price
+ start fee, rounded to 5 dp. Here the per-item price is the sum over the profile's events.
"""

from __future__ import annotations

from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.profile import Lock, Profile


def projected_max(profile: Profile, lock: Lock, limit: int) -> float:
    """Upper bound in USD: every item is charged every per-item event, plus the start fee."""
    try:
        per_item = sum(lock.events[e] for e in profile.per_item_events)
    except KeyError as e:
        raise HarnessError(
            EXIT_USAGE, f"{profile.slug}: event {e.args[0]!r} is not priced in the lock"
        ) from None
    return round(limit * per_item + lock.start_fee_usd, 5)
