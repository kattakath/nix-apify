"""The Actor's entry point (nix-apify overlay; replaces python-start's main.py, see UPSTREAM).

Only SDK wiring lives here: read the input, fetch the page, push what `extract()` returns and charge one
`item-extracted` event per record (a no-op while actor.toml `[pricing] enabled = false`). The logic is
my_actor/extract.py, the same code tests/ run, so the image runs what is tested.
Apify SDK: https://docs.apify.com/sdk/python
"""

from __future__ import annotations

from apify import Actor
from httpx2 import AsyncClient

from .charge import charge
from .extract import extract


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}
        url = actor_input.get("url")
        if not url:
            raise ValueError('Missing "url" attribute in input!')

        async with AsyncClient() as client:
            Actor.log.info(f"Sending a request to {url}")
            response = await client.get(url, follow_redirects=True)

        for record in extract(response.text):
            await Actor.push_data(record)
            await charge("item-extracted")
