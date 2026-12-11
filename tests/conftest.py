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
    try:
        yield stub
    finally:
        stub.stop()
