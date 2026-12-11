import dataclasses
import fcntl
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nix_apify import cli
from nix_apify.api import ApifyApi
from nix_apify.config import load_harness
from nix_apify.errors import (
    EXIT_COST,
    EXIT_DRIFT,
    EXIT_FAILURE,
    EXIT_UPSTREAM,
    EXIT_USAGE,
    HarnessError,
)
from nix_apify.ledger import Ledger
from nix_apify.plan import make_plan
from nix_apify.profile import load_lock, load_profile
from nix_apify.runner import fetch, revalidate_plan, run

FIX = Path(__file__).parent / "fixtures" / "profiles"
KNOBS = ["query", "limit", "urls"]
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
RUN_ID = "wdgRun000000001"
DATASET = "wdgDataset00001"
TITLE = "FIXTURE-TITLE-ZZZ"
ROW_ID = "ROW-ID-QQQ"


def _live_actor(result=0.002, detail=0.004, start=0.00005, model="PAY_PER_EVENT"):
    events = {
        "widget-result": {"eventTitle": "r", "eventDescription": "r", "eventPriceUsd": result},
        "widget-detail": {"eventTitle": "d", "eventDescription": "d", "eventPriceUsd": detail},
        "apify-actor-start": {"eventTitle": "s", "eventDescription": "s", "eventPriceUsd": start},
    }
    return {
        "data": {
            "id": "AbCdEfGh12345678",
            "defaultRunOptions": {"memoryMbytes": 1024},
            "pricingInfos": [
                {
                    "pricingModel": model,
                    "startedAt": "2026-01-01T00:00:00.000Z",
                    "pricingPerEvent": {"actorChargeEvents": events},
                }
            ],
        }
    }


def _run_body(status="SUCCEEDED", usage=0.0123):
    return {
        "data": {
            "id": RUN_ID,
            "status": status,
            "defaultDatasetId": DATASET,
            "usageTotalUsd": usage,
        }
    }


@pytest.fixture
def profile():
    return load_profile(FIX / "widget-finder.toml")


@pytest.fixture
def lock():
    return load_lock(FIX / "widget-finder.lock.json")


@pytest.fixture
def harness(example_harness, tmp_path, monkeypatch):
    monkeypatch.setenv("EXAMPLE_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    return load_harness(example_harness)


@pytest.fixture
def ledger(harness):
    harness.state_root().mkdir(parents=True, exist_ok=True)
    return Ledger(harness.state_root() / "ledger.jsonl")


@pytest.fixture
def plan(profile, lock):
    return make_plan(profile, lock, {"query": "gadgets", "limit": "10"}, KNOBS)


@pytest.fixture
def api(stub_api):
    return ApifyApi("tok-test", stub_api.base, sleep=lambda s: None)


def _wire(stub, status="SUCCEEDED", usage=0.0123, live=None, rows=None):
    stub.register("GET", "/acts/example~widget-finder", live or _live_actor())
    stub.register("POST", "/acts/AbCdEfGh12345678/runs", _run_body("READY", None), status=201)
    stub.register("GET", f"/actor-runs/{RUN_ID}", _run_body(status, usage))
    stub.register(
        "GET", f"/datasets/{DATASET}/items", rows if rows is not None else [{"id": ROW_ID, "title": TITLE}]
    )
    stub.register("GET", f"/datasets/{DATASET}/items", [])


def _started(run_id="oldRun1", plan_hash="0" * 16, projected=0.17, ts="2026-12-02T00:00:00Z"):
    return {
        "event": "started",
        "ts": ts,
        "slug": "widget-finder",
        "plan_hash": plan_hash,
        "run_id": run_id,
        "build": "1.2.3",
        "projected_usd": projected,
        "cap_usd": 0.5,
    }


def _finished(run_id="oldRun1", status="SUCCEEDED", charged=0.1, ds="oldDs1", ts="2026-12-02T00:01:00Z"):
    return {
        "event": "finished",
        "ts": ts,
        "run_id": run_id,
        "status": status,
        "charged_usd": charged,
        "dataset_id": ds,
    }


def _go(plan, profile, lock, harness, api, ledger, **kw):
    kw.setdefault("now", lambda: NOW)
    kw.setdefault("sleep", lambda s: None)
    return run(plan, profile, lock, harness, api, ledger, **kw)


# --- the six required -------------------------------------------------------------------
def test_monthly_cap_refuses(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api)
    ledger.append(_started("a1", projected=4.9))
    ledger.append(_finished("a1", charged=4.9))
    assert ledger.month_to_date(NOW) == pytest.approx(4.9)
    plan = dataclasses.replace(plan, projected_usd=0.17)
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_COST
    assert not stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")


def test_open_entry_counts_projected(ledger):
    ledger.append(_started("open1", projected=0.17))
    assert ledger.month_to_date(NOW) == pytest.approx(0.17)
    ledger.append(_finished("open1", charged=0.05))
    assert ledger.month_to_date(NOW) == pytest.approx(0.05)
    ledger.append(_started("old", projected=9.0, ts="2026-11-30T23:59:59Z"))
    assert ledger.month_to_date(NOW) == pytest.approx(0.05)  # other month ignored


def test_price_rise_refuses_exit_5(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api, live=_live_actor(detail=0.005))
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_DRIFT and "widget-detail" in e.value.msg
    assert not stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")


def test_second_run_reuses_dataset(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api)
    first = _go(plan, profile, lock, harness, api, ledger)
    second = _go(plan, profile, lock, harness, api, ledger)
    assert first.status == "SUCCEEDED" and first.charged_usd == pytest.approx(0.0123)
    assert second.run_id == first.run_id and second.dataset_id == DATASET and second.reused
    assert len(stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")) == 1
    other = {"data": {"id": "wdgRun000000002", "status": "READY"}}
    stub_api._routes[("POST", "/acts/AbCdEfGh12345678/runs")] = []  # replace the first reply
    stub_api.register("POST", "/acts/AbCdEfGh12345678/runs", other, status=201)
    stub_api.register("GET", "/actor-runs/wdgRun000000002", _run_body("SUCCEEDED", 0.01))
    third = _go(plan, profile, lock, harness, api, ledger, fresh=True)
    assert not third.reused
    assert len(stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")) == 2


def test_failed_run_exit_6_ledgered(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api, status="FAILED", usage=0.01)
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_UPSTREAM
    lines = [json.loads(x) for x in ledger.path.read_text().splitlines()]
    assert [x["event"] for x in lines] == ["started", "finished"]
    assert lines[1]["status"] == "FAILED" and lines[1]["charged_usd"] == 0.01
    assert ledger.find_succeeded(plan.plan_hash) is None


@pytest.fixture
def consumer(tmp_path, example_harness, harness):
    root = tmp_path / "consumer"
    (root / "actors").mkdir(parents=True)
    (root / "records").mkdir()
    shutil.copy(example_harness, root / "harness.toml")
    shutil.copy(FIX / "widget-finder.toml", root / "actors" / "widget-finder.toml")
    shutil.copy(FIX / "widget-finder.lock.json", root / "actors" / "widget-finder.lock.json")
    (root / "records" / "widget.v1.json").write_text(
        json.dumps({"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}})
    )
    return root / "harness.toml"


def test_stdout_has_no_rows(consumer, stub_api, monkeypatch, capsys):
    _wire(stub_api, rows=[{"id": ROW_ID, "title": TITLE, "weightGrams": "7"}])
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    code = cli.main(
        ["--harness", str(consumer), "refresh", "widget-finder", "--in", "limit=10", "--in", "query=gadgets"]
    )
    out = capsys.readouterr()
    assert code == 0, out.err
    assert TITLE not in out.out and TITLE not in out.err
    assert ROW_ID not in out.out
    assert "kept" in out.out
    raw = list((Path(__import__("os").environ["EXAMPLE_DATA"]) / "raw" / "widget-finder").glob("*.jsonl"))
    assert len(raw) == 1 and TITLE in raw[0].read_text()
    # --json summary stays small and also carries no rows
    code = cli.main(
        [
            "--harness",
            str(consumer),
            "refresh",
            "widget-finder",
            "--in",
            "limit=10",
            "--in",
            "query=gadgets",
            "--json",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0 and len(out.encode()) <= 1024 and TITLE not in out


# --- extras ------------------------------------------------------------------------------
def test_reuse_precedes_monthly_check(plan, profile, lock, harness, api, ledger, stub_api):
    ledger.append(_started("r1", plan_hash=plan.plan_hash, projected=4.99))
    ledger.append(_finished("r1", charged=4.99, ds="ds-r1"))
    res = _go(plan, profile, lock, harness, api, ledger)  # month is full, reuse is free
    assert res.reused and res.run_id == "r1" and res.dataset_id == "ds-r1"
    assert not stub_api.requests
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger, fresh=True)
    assert e.value.code == EXIT_COST


def test_plan_hash_mismatch_after_lock_build_change(plan, profile, lock):
    newer = dataclasses.replace(lock, build_number="1.2.4")
    with pytest.raises(HarnessError) as e:
        revalidate_plan(plan, profile, newer)
    assert e.value.code == EXIT_DRIFT
    assert revalidate_plan(plan, profile, lock).plan_hash == plan.plan_hash


def test_revalidate_reprojects_with_current_prices(plan, profile, lock):
    dearer = dataclasses.replace(lock, events={"widget-result": 0.2, "widget-detail": 0.4})
    with pytest.raises(HarnessError) as e:
        revalidate_plan(plan, profile, dearer)
    assert e.value.code == EXIT_COST


def test_deadline_leaves_open_line_then_reconcile_closes(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api, status="RUNNING", usage=None)
    ticks = iter(range(0, 10_000, 4000))
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger, deadline_s=3600, clock=lambda: float(next(ticks)))
    assert e.value.code == EXIT_FAILURE and "reconcile" in e.value.msg
    assert [x["event"] for x in ledger.entries()] == ["started"]
    assert ledger.month_to_date(NOW) == pytest.approx(plan.projected_usd)
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", _run_body("SUCCEEDED", 0.02))
    api.get_run(RUN_ID, wait_s=0)  # the stub serves the queued RUNNING reply once more first
    from nix_apify.runner import reconcile

    closed = reconcile(ledger, api, now=lambda: NOW)
    assert closed == [RUN_ID]
    assert ledger.month_to_date(NOW) == pytest.approx(0.02)
    assert reconcile(ledger, api, now=lambda: NOW) == []


def test_concurrent_cap_lock_blocks_second_locker(ledger):
    with ledger.locked():
        other = Ledger(ledger.path)
        with pytest.raises(BlockingIOError), other.locked(blocking=False):
            pass
    with Ledger(ledger.path).locked(blocking=False):
        pass
    assert fcntl  # flock is the mechanism


def test_corrupt_line_exit_1_names_line(ledger):
    ledger.append(_started("c1"))
    with open(ledger.path, "a") as f:
        f.write("{not json\n")
    with pytest.raises(HarnessError) as e:
        ledger.entries()
    assert e.value.code == EXIT_FAILURE and "line 2" in e.value.msg


def test_append_validates_schema(ledger):
    bad = _started("x1")
    bad["surprise"] = 1
    with pytest.raises(HarnessError):
        ledger.append(bad)
    assert not ledger.path.exists() or ledger.path.read_text() == ""


@pytest.mark.parametrize("bad", ["../etc/passwd", "a/b", "", "x" * 65, "a b", ".."])
def test_run_id_traversal_refused(bad, harness, api, ledger):
    with pytest.raises(HarnessError) as e:
        fetch(bad, harness, api, ledger)
    assert e.value.code == EXIT_USAGE


def test_normalize_cli_refuses_traversal_run_id(consumer, capsys):
    assert cli.main(["--harness", str(consumer), "normalize", "../x"]) == EXIT_USAGE


def test_fetch_writes_raw_atomically(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api, rows=[{"id": "a", "n": "é"}, {"id": "b"}])
    res = _go(plan, profile, lock, harness, api, ledger)
    out = fetch(res.run_id, harness, api, ledger)
    assert out.count == 2
    assert out.path == harness.data_root() / "raw" / "widget-finder" / f"{RUN_ID}.jsonl"
    assert [json.loads(x)["id"] for x in out.path.read_text(encoding="utf-8").splitlines()] == ["a", "b"]
    assert not list(out.path.parent.glob("*.tmp"))


def test_missing_token_exit_2_names_var(consumer, monkeypatch, capsys):
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    assert cli.main(["--harness", str(consumer), "refresh", "widget-finder", "--in", "limit=1"]) == EXIT_USAGE
    assert "APIFY_TOKEN" in capsys.readouterr().err


def test_ledger_and_spend_cli(consumer, harness, ledger, capsys):
    ledger.append(_started("s1", projected=0.3, ts="2026-12-03T00:00:00Z"))
    ledger.append(_finished("s1", charged=0.25))
    ledger.append(_started("s2", projected=0.1, ts="2026-12-04T00:00:00Z"))
    assert cli.main(["--harness", str(consumer), "ledger", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["open_runs"] == 1 and summary["months"]["2026-12"] == pytest.approx(0.35)
    assert cli.main(["--harness", str(consumer), "spend", "--month", "2026-12", "--json"]) == 0
    spend = json.loads(capsys.readouterr().out)
    assert spend["slugs"]["widget-finder"] == pytest.approx(0.35)
