from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_HARNESS = ROOT / "examples" / "example_consumer" / "harness.toml"


@pytest.fixture
def example_harness() -> Path:
    return EXAMPLE_HARNESS


@pytest.fixture
def stub_api():
    from stub_api import StubApi

    stub = StubApi().start()
    # the token's user, unless a test registers its own: it owns none of the stub's Actors, so a PPE
    # (third-party) path passes its owner check (an Actor you own runs in compute mode only)
    stub.default("GET", "/users/me", {"data": {"id": "wdgTokenUser0001", "username": "example-user"}})
    try:
        yield stub
    finally:
        stub.stop()
