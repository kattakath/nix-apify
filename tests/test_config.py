import re
from pathlib import Path

import pytest

from nix_apify.config import load_harness
from nix_apify.errors import EXIT_USAGE, HarnessError


def test_load_harness_valid(example_harness):
    h = load_harness(example_harness)
    assert h.cli == "widgets"
    assert h.env_prefix == "EXAMPLE"
    assert h.token_env == "APIFY_TOKEN"
    assert h.monthly_usd == 5.0
    assert h.knobs == ["query", "limit", "urls"]
    assert h.filter_entry is None
    assert h.python_path == []


def test_weekly_usd_is_optional(example_harness):
    assert load_harness(example_harness).weekly_usd is None


def test_weekly_usd_loads(tmp_path, example_harness):
    p = tmp_path / "harness.toml"
    p.write_text(example_harness.read_text().replace("[budget]", "[budget]\nweekly_usd = 0.25"))
    assert load_harness(p).weekly_usd == 0.25


@pytest.mark.parametrize("value", ["0", "-1.0", '"0.25"'])
def test_weekly_usd_must_be_a_positive_number(tmp_path, example_harness, value):
    p = tmp_path / "harness.toml"
    p.write_text(example_harness.read_text().replace("[budget]", f"[budget]\nweekly_usd = {value}"))
    with pytest.raises(HarnessError) as e:
        load_harness(p)
    assert e.value.code == EXIT_USAGE and "weekly_usd" in e.value.msg


def test_harness_schema_rejects_unknown_key(tmp_path, example_harness):
    bad = tmp_path / "harness.toml"
    bad.write_text(example_harness.read_text() + "\n[surprise]\nx = 1\n")
    with pytest.raises(HarnessError) as e:
        load_harness(bad)
    assert e.value.code == EXIT_USAGE == 2


def test_harness_rejects_unknown_key_inside_section(tmp_path, example_harness):
    bad = tmp_path / "harness.toml"
    bad.write_text(example_harness.read_text().replace("[budget]", "[budget]\ndaily_usd = 1.0"))
    with pytest.raises(HarnessError) as e:
        load_harness(bad)
    assert e.value.code == 2


def test_harness_missing_file_is_usage_error(tmp_path):
    with pytest.raises(HarnessError) as e:
        load_harness(tmp_path / "nope.toml")
    assert e.value.code == 2


def test_filter_and_python_path_resolve_relative_to_harness(tmp_path, example_harness):
    h = tmp_path / "harness.toml"
    h.write_text(example_harness.read_text() + '\n[filter]\nentry = "mod:fn"\npython_path = ["hooks"]\n')
    loaded = load_harness(h)
    assert loaded.filter_entry == "mod:fn"
    assert loaded.python_path == [tmp_path / "hooks"]


def test_data_root_unset_names_var_not_value(monkeypatch, example_harness):
    monkeypatch.delenv("EXAMPLE_DATA", raising=False)
    h = load_harness(example_harness)
    with pytest.raises(HarnessError) as e:
        h.data_root()
    assert e.value.code == 2
    assert "EXAMPLE_DATA" in e.value.msg
    assert "/" not in e.value.msg


def test_roots_return_env_paths(monkeypatch, tmp_path, example_harness):
    monkeypatch.setenv("EXAMPLE_DATA", str(tmp_path / "d"))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "s"))
    h = load_harness(example_harness)
    assert h.data_root() == tmp_path / "d"
    assert h.state_root() == tmp_path / "s"


def test_state_root_unset_names_var(monkeypatch, example_harness):
    monkeypatch.delenv("EXAMPLE_STATE", raising=False)
    h = load_harness(example_harness)
    with pytest.raises(HarnessError) as e:
        h.state_root()
    assert "EXAMPLE_STATE" in e.value.msg
    assert re.search(r"[/\\]", e.value.msg) is None


def test_token_never_in_error(monkeypatch, example_harness):
    monkeypatch.setenv("APIFY_TOKEN", "sekrit-token-value")
    monkeypatch.delenv("EXAMPLE_DATA", raising=False)
    h = load_harness(example_harness)
    with pytest.raises(HarnessError) as e:
        h.data_root()
    assert "sekrit-token-value" not in e.value.msg


def test_exit_codes_table():
    from nix_apify import errors

    assert (
        errors.EXIT_OK,
        errors.EXIT_FAILURE,
        errors.EXIT_USAGE,
        errors.EXIT_COST,
        errors.EXIT_PRICING,
        errors.EXIT_DRIFT,
        errors.EXIT_UPSTREAM,
        errors.EXIT_FILTER,
    ) == (0, 1, 2, 3, 4, 5, 6, 7)


def test_path_type():
    assert isinstance(Path("."), Path)
