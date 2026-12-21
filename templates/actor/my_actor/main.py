"""The Actor's entry point (nix-apify overlay; replaces python-start's main.py, see UPSTREAM).

Only SDK wiring lives here: read the input, fetch the page through my_actor/fetch.py (every redirect hop
address-checked, bounded in size and time, HTML only), push what `extract()` returns and charge one
`item-extracted` event per record (a no-op while actor.toml `[pricing] enabled = false`); stop when the
run's charge limit is reached. The logic is my_actor/extract.py and my_actor/fetch.py, the same code tests/
run, so the image runs what is tested.
Apify SDK: https://docs.apify.com/sdk/python
"""

from __future__ import annotations

from apify import Actor

from .charge import charge
from .extract import extract
from .fetch import fetch_page, make_client, resolve

TRANSPORT = None  # the HTTP transport (tests put an httpx2.MockTransport here)
RESOLVER = resolve  # host -> addresses for the address check (tests replace it)


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}
        url = actor_input.get("url")
        if not url:
            raise ValueError('Missing "url" attribute in input!')

        async with make_client(TRANSPORT) as client:
            Actor.log.info(f"Sending a request to {url}")
            page = await fetch_page(client, url, RESOLVER)
        if page.text is None:
            raise RuntimeError(f"{url}: {page.error}")

        for record in extract(page.text):
            await Actor.push_data(record)
            result = await charge("item-extracted")
            if result is not None and result.event_charge_limit_reached:
                Actor.log.info("The run's charge limit is reached: stopping")
                break
