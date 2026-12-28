"""The entry point's record path, offline: main() fetches through my_actor/fetch.py (bounded, every hop
checked), pushes exactly extract()'s records, charges one `item-extracted` per record and stops at the run's
charge limit. The SDK is a stand-in (it exists only in the image); HTTP is an httpx2.MockTransport."""

import asyncio
import importlib
import sys
import types

import httpx2
import pytest

PAGE = "<h1>Widget catalogue</h1><p>https://example.invalid/widgets</p><h2>Blue widget</h2><h3>Red</h3>"


class FakeActor:
    pushed: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    @staticmethod
    async def get_input():
        return {"url": "https://example.invalid/widgets"}

    @staticmethod
    async def push_data(data):
        FakeActor.pushed.append(data)

    log = types.SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None)


async def public(host, port):
    return ["93.184.215.14"]


@pytest.fixture
def main(monkeypatch):
    monkeypatch.setitem(sys.modules, "apify", types.SimpleNamespace(Actor=FakeActor()))
    monkeypatch.delitem(sys.modules, "my_actor.main", raising=False)
    module = importlib.import_module("my_actor.main")
    monkeypatch.setattr(module, "RESOLVER", public)
    FakeActor.pushed = []
    yield module
    sys.modules.pop("my_actor.main", None)  # never leave it cached bound to the fake SDK


def serve(main, monkeypatch, handler):
    monkeypatch.setattr(main, "TRANSPORT", httpx2.MockTransport(handler))


def charges(main, monkeypatch, limit_after=None):
    charged = []

    async def charge(event, count=1):
        charged.append((event, count))
        reached = limit_after is not None and len(charged) >= limit_after
        return types.SimpleNamespace(event_charge_limit_reached=reached)

    monkeypatch.setattr(main, "charge", charge)
    return charged


def html(request):
    return httpx2.Response(200, headers={"content-type": "text/html"}, content=PAGE.encode())


def test_main_pushes_what_extract_returns_and_charges_per_record(main, monkeypatch):
    serve(main, monkeypatch, html)
    charged = charges(main, monkeypatch)
    asyncio.run(main.main())

    from my_actor.extract import extract

    assert FakeActor.pushed == extract(PAGE) and len(FakeActor.pushed) == 3
    assert charged == [("item-extracted", 1)] * 3


def test_main_stops_at_the_charge_limit(main, monkeypatch):
    serve(main, monkeypatch, html)
    charged = charges(main, monkeypatch, limit_after=1)
    asyncio.run(main.main())
    assert len(FakeActor.pushed) == 1 and len(charged) == 1


def test_main_keeps_going_while_pricing_is_off(main, monkeypatch):
    serve(main, monkeypatch, html)

    async def off(event, count=1):
        return None  # charge() while actor.toml [pricing] enabled is false

    monkeypatch.setattr(main, "charge", off)
    asyncio.run(main.main())
    assert len(FakeActor.pushed) == 3


def test_main_never_requests_a_redirect_to_a_metadata_address(main, monkeypatch):
    seen = []

    def handler(request):
        # the URL meant: the request goes to the checked address (fetch.pinned_request), the name in Host
        seen.append(str(request.url.copy_with(netloc=request.headers["host"].encode("ascii"))))
        return httpx2.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    serve(main, monkeypatch, handler)
    charged = charges(main, monkeypatch)
    with pytest.raises(RuntimeError, match="non-public address"):
        asyncio.run(main.main())
    assert seen == ["https://example.invalid/widgets"] and FakeActor.pushed == [] and charged == []
