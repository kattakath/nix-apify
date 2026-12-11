"""Agnosticity (spec section 6, ruling R9): three synthetic actors with deliberately different raw shapes
normalize to ONE record contract through TOML profiles alone; no actor-specific Python exists in core."""

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import jsonschema
import pytest

from nix_apify import transforms
from nix_apify.config import load_harness
from nix_apify.normalize import normalize
from nix_apify.profile import load_lock, load_profile, validate_against_lock
from nix_apify.transforms import source_paths

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "example_consumer"
RAW = Path(__file__).parent / "fixtures" / "example_raw"
SLUGS = ("alpha", "beta", "gamma")
NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=UTC)  # fixed clock for beta's relative dates


def _contract() -> dict:
    return json.loads((EXAMPLE / "records" / "widget.v1.json").read_text(encoding="utf-8"))


def _rows(slug: str) -> int:
    return sum(1 for line in (RAW / f"{slug}.jsonl").read_text(encoding="utf-8").splitlines() if line.strip())


def _records(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x]


@pytest.fixture
def normalized(tmp_path, monkeypatch):
    monkeypatch.setattr(transforms, "_now", lambda: NOW)
    harness = load_harness(EXAMPLE / "harness.toml")
    out: dict[str, list[dict]] = {}
    for slug in SLUGS:
        profile = load_profile(EXAMPLE / "actors" / f"{slug}.toml")
        validate_against_lock(profile, load_lock(EXAMPLE / "actors" / f"{slug}.lock.json"))
        res = normalize(RAW / f"{slug}.jsonl", profile, harness, _contract(), out_dir=tmp_path, run_id="r1")
        # not vacuous: every fixture row is kept, nothing rejected
        assert res.rejected == {}, (slug, res.rejected)
        assert res.kept == _rows(slug) >= 3, slug
        out[slug] = _records(res.records_path)
    return out


def test_three_shapes_one_contract(normalized):
    validator = jsonschema.Draft202012Validator(_contract())
    field_sets = set()
    for slug, records in normalized.items():
        for r in records:
            assert not list(validator.iter_errors(r)), (slug, r)
            field_sets.add(frozenset(r))
    assert len(field_sets) == 1, field_sets  # equal field sets across all three actors
    # stronger: the three raw shapes describe the same widgets, so the records are identical
    assert normalized["alpha"] == normalized["beta"] == normalized["gamma"]


def test_raw_shapes_really_differ():
    """The fixture is only a test of agnosticity if the raw field names differ across actors."""
    keys = {}
    for slug in SLUGS:
        first = json.loads((RAW / f"{slug}.jsonl").read_text(encoding="utf-8").splitlines()[0])
        keys[slug] = set(first)
    assert keys["alpha"] != keys["beta"] != keys["gamma"] != keys["alpha"]
    id_fields = {load_profile(EXAMPLE / "actors" / f"{s}.toml").map["id"] for s in SLUGS}
    assert len(id_fields) == 3  # three different id fields


def _example_names() -> set[str]:
    """Slugs + every raw source path segment the example profiles read, minus the contract's own field
    names (those are the record vocabulary core legitimately knows, e.g. normalize reads `id`)."""
    contract_fields = set(_contract()["properties"])
    names = set(SLUGS)
    for slug in SLUGS:
        for spec in load_profile(EXAMPLE / "actors" / f"{slug}.toml").map.values():
            for path in source_paths(spec):
                names |= {seg for seg in path.split(".") if not seg.isdigit()}
    return names - contract_fields


def test_profiles_carry_zero_python():
    """R9(b): no file under src/ names an example actor or any of its raw field names."""
    names = _example_names()
    assert {"widgetId", "sku", "isHD", "lengthMinutes"} <= names  # the check reads the real profiles
    pattern = re.compile(r"\b(" + "|".join(map(re.escape, sorted(names))) + r")\b", re.I)
    hits = [
        f"{p.relative_to(ROOT)}:{n}"
        for p in sorted((ROOT / "src").rglob("*.py"))
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert hits == []


def test_example_consumer_is_config_only():
    """Profiles, locks, contracts, docs: no Python, no data, no record filter."""
    files = sorted(p.relative_to(EXAMPLE).as_posix() for p in EXAMPLE.rglob("*") if p.is_file())
    assert not [f for f in files if f.endswith((".py", ".jsonl", ".csv", ".ndjson"))], files
    assert {f"actors/{s}.toml" for s in SLUGS} | {f"actors/{s}.lock.json" for s in SLUGS} <= set(files)
    assert load_harness(EXAMPLE / "harness.toml").filter_entry is None


def test_one_lock_is_tier_priced():
    tiers = {s: load_lock(EXAMPLE / "actors" / f"{s}.lock.json").price_tier for s in SLUGS}
    assert any(t != "FLAT" for t in tiers.values()), tiers
