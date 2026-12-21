"""PPE is wired but off: charge() is a no-op until actor.toml enables pricing (offline; no SDK)."""

import asyncio
import sys
import types

from my_actor import charge as charging


def _manifest(tmp_path, enabled):
    manifest = tmp_path / "actor.toml"
    manifest.write_text(f'[contract]\nname = "item.v1"\n[pricing]\nenabled = {enabled}\n', encoding="utf-8")
    return manifest


def test_charge_is_a_no_op_while_pricing_is_off(monkeypatch, tmp_path):
    monkeypatch.setattr(charging, "MANIFEST", _manifest(tmp_path, "false"))
    monkeypatch.delitem(sys.modules, "apify", raising=False)
    assert asyncio.run(charging.charge("item-extracted")) is None
    assert "apify" not in sys.modules  # the SDK was never imported


def test_charge_calls_the_sdk_when_pricing_is_on(monkeypatch, tmp_path):
    monkeypatch.setattr(charging, "MANIFEST", _manifest(tmp_path, "true"))
    calls = []

    class Actor:
        @staticmethod
        async def charge(event_name, *, count):
            calls.append((event_name, count))

    monkeypatch.setitem(sys.modules, "apify", types.SimpleNamespace(Actor=Actor))
    asyncio.run(charging.charge("item-extracted", count=3))
    assert calls == [("item-extracted", 3)]


def test_charge_returns_the_sdks_charge_result(monkeypatch, tmp_path):
    # main() stops at the run's charge limit, so the SDK's ChargeResult must reach it
    monkeypatch.setattr(charging, "MANIFEST", _manifest(tmp_path, "true"))
    result = types.SimpleNamespace(event_charge_limit_reached=True)

    class Actor:
        @staticmethod
        async def charge(event_name, *, count):
            return result

    monkeypatch.setitem(sys.modules, "apify", types.SimpleNamespace(Actor=Actor))
    assert asyncio.run(charging.charge("item-extracted")) is result
