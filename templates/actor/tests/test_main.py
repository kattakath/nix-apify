"""The entry point's record path, offline: main() pushes exactly extract()'s records and charges one
`item-extracted` per record. The SDK and the HTTP client are stand-ins (they exist only in the image)."""

import asyncio
import importlib
import sys
import types

PAGE = "<h1>Widget catalogue</h1><p>https://example.invalid/widgets</p><h2>Blue widget</h2>"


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

    log = types.SimpleNamespace(info=lambda *a, **k: None)


class FakeClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kw):
        return types.SimpleNamespace(text=PAGE, content=PAGE.encode())


def test_main_pushes_what_extract_returns_and_charges_per_record(monkeypatch):
    monkeypatch.setitem(sys.modules, "apify", types.SimpleNamespace(Actor=FakeActor()))
    monkeypatch.setitem(sys.modules, "httpx2", types.SimpleNamespace(AsyncClient=FakeClient))
    monkeypatch.delitem(sys.modules, "my_actor.main", raising=False)
    main = importlib.import_module("my_actor.main")
    charged = []

    async def charge(event, count=1):
        charged.append((event, count))

    monkeypatch.setattr(main, "charge", charge)
    FakeActor.pushed = []
    asyncio.run(main.main())

    from my_actor.extract import extract

    assert FakeActor.pushed == extract(PAGE) and len(FakeActor.pushed) == 2
    assert charged == [("item-extracted", 1)] * 2
