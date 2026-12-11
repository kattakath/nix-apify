"""A configured filter that cannot load fails closed BEFORE any paid or ledgered step (exit 7)."""

import json
import shutil
from pathlib import Path

import pytest
from test_runner import FIX, _wire

from nix_apify import cli

FILTER_DIR = Path(__file__).parent / "fixtures"
RUN_ARGS = ["--in", "limit=10", "--in", "query=gadgets"]


def _consumer(tmp_path, example_harness, entry):
    root = tmp_path / "consumer"
    (root / "actors").mkdir(parents=True)
    (root / "records").mkdir()
    text = Path(example_harness).read_text()
    text += f"\n[filter]\nentry = {json.dumps(entry)}\npython_path = [{json.dumps(str(FILTER_DIR))}]\n"
    (root / "harness.toml").write_text(text)
    shutil.copy(FIX / "widget-finder.toml", root / "actors" / "widget-finder.toml")
    shutil.copy(FIX / "widget-finder.lock.json", root / "actors" / "widget-finder.lock.json")
    (root / "records" / "widget.v1.json").write_text(
        json.dumps({"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}})
    )
    return root / "harness.toml"


def _env(monkeypatch, stub_api, tmp_path):
    monkeypatch.setenv("EXAMPLE_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    monkeypatch.setattr("nix_apify.runner.SETTLE_S", 0.0)


def _main(h, *argv):
    return cli.main(["--harness", str(h), *argv])


BROKEN = [
    "no_such_filter_module:decide",
    "stub_filter:no_such_function",
]  # a malformed entry is the schema's exit 2


@pytest.mark.parametrize("entry", BROKEN)
def test_refresh_with_a_broken_filter_pays_and_writes_nothing(
    entry, tmp_path, example_harness, stub_api, monkeypatch
):
    _env(monkeypatch, stub_api, tmp_path)
    _wire(stub_api)
    h = _consumer(tmp_path, example_harness, entry)
    assert _main(h, "refresh", "widget-finder", *RUN_ARGS) == 7
    assert stub_api.requests == []  # not one request, let alone a POST
    assert not (tmp_path / "state" / "ledger.jsonl").exists()
    assert not (tmp_path / "state" / "plans").exists()  # refresh writes its plan after the preflight


def test_run_with_a_filter_that_broke_after_planning_pays_nothing(
    tmp_path, example_harness, stub_api, monkeypatch, capsys
):
    _env(monkeypatch, stub_api, tmp_path)
    _wire(stub_api)
    h = _consumer(tmp_path, example_harness, "stub_filter:decide")
    assert _main(h, "plan", "widget-finder", *RUN_ARGS, "--json") == 0
    plan_hash = json.loads(capsys.readouterr().out)["plan_hash"]
    h.write_text(h.read_text().replace("stub_filter:decide", "stub_filter:gone"))  # the filter broke
    assert _main(h, "run", "--plan-hash", plan_hash) == 7
    assert stub_api.requests == []
    assert not (tmp_path / "state" / "ledger.jsonl").exists()


def test_plan_with_a_broken_filter_writes_no_plan_file(tmp_path, example_harness, stub_api, monkeypatch):
    _env(monkeypatch, stub_api, tmp_path)
    h = _consumer(tmp_path, example_harness, "no_such_filter_module:decide")
    assert _main(h, "plan", "widget-finder", *RUN_ARGS) == 7
    assert not (tmp_path / "state" / "plans").exists()
    assert stub_api.requests == []


def test_library_run_preflights_the_filter_itself(tmp_path, example_harness, stub_api, monkeypatch):
    from nix_apify.api import ApifyApi
    from nix_apify.config import load_harness
    from nix_apify.errors import HarnessError
    from nix_apify.ledger import Ledger
    from nix_apify.plan import make_plan
    from nix_apify.profile import load_lock, load_profile
    from nix_apify.runner import run

    _env(monkeypatch, stub_api, tmp_path)
    _wire(stub_api)
    harness = load_harness(_consumer(tmp_path, example_harness, "no_such_filter_module:decide"))
    profile, lock = load_profile(FIX / "widget-finder.toml"), load_lock(FIX / "widget-finder.lock.json")
    plan = make_plan(profile, lock, {"query": "gadgets", "limit": "10"}, ["query", "limit", "urls"])
    api = ApifyApi("tok-test", stub_api.base, sleep=lambda s: None)
    ledger = Ledger(tmp_path / "state" / "ledger.jsonl")
    with pytest.raises(HarnessError) as e:
        run(plan, profile, lock, harness, api, ledger)
    assert e.value.code == 7
    assert stub_api.requests == []
    assert not (tmp_path / "state" / "ledger.jsonl").exists()


def test_a_working_filter_lets_refresh_proceed(tmp_path, example_harness, stub_api, monkeypatch):
    _env(monkeypatch, stub_api, tmp_path)
    _wire(stub_api)
    h = _consumer(tmp_path, example_harness, "stub_filter:decide")
    assert _main(h, "refresh", "widget-finder", *RUN_ARGS) == 0
    assert len(stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")) == 1


def test_no_filter_configured_is_unchanged(tmp_path, example_harness, stub_api, monkeypatch):
    _env(monkeypatch, stub_api, tmp_path)
    _wire(stub_api)
    h = _consumer(tmp_path, example_harness, "stub_filter:decide")
    h.write_text(Path(example_harness).read_text())  # no [filter] table at all
    assert _main(h, "refresh", "widget-finder", *RUN_ARGS) == 0
