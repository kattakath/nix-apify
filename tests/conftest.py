from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_HARNESS = ROOT / "examples" / "example_consumer" / "harness.toml"


@pytest.fixture
def example_harness() -> Path:
    return EXAMPLE_HARNESS
