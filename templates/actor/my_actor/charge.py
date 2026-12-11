"""Pay-per-event charging, wired and OFF by default (nix-apify overlay).

`await charge("item-extracted")` wherever the Actor does a billable thing (my_actor/main.py: per record). While actor.toml `[pricing] enabled` is
not true it does nothing, so a private or client Actor needs no prices. When it is true it calls the SDK's
`Actor.charge`, and `actor publish-check` requires every event in .actor/pay_per_event.json priced above 0.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

MANIFEST = Path(__file__).resolve().parent.parent / "actor.toml"  # copied into the image by the Dockerfile


def pricing_enabled(manifest: Path | None = None) -> bool:
    with (manifest or MANIFEST).open("rb") as f:
        return tomllib.load(f).get("pricing", {}).get("enabled") is True


async def charge(event: str, count: int = 1) -> None:
    """Charge `count` of `event` (a key of .actor/pay_per_event.json); a no-op unless pricing is enabled."""
    if not pricing_enabled():
        return
    from apify import Actor  # the SDK exists only in the Actor's Docker image, never in the offline tests

    await Actor.charge(event, count=count)
