import dataclasses
import json
import os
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
    EXIT_PRICING,
    EXIT_UPSTREAM,
    EXIT_USAGE,
    HarnessError,
)
from nix_apify.ledger import Ledger
from nix_apify.plan import make_plan
from nix_apify.profile import load_lock, load_profile
from nix_apify.runner import (
    auto_resolve_intents,
    check_live_prices,
    fetch,
    reconcile,
    resolve_intent,
    revalidate_plan,
    run,
    settle_month,
)

FIX = Path(__file__).parent / "fixtures" / "profiles"
KNOBS = ["query", "limit", "urls"]
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
RUN_ID = "wdgRun000000001"
DATASET = "wdgDataset00001"
TITLE = "FIXTURE-TITLE-ZZZ"
ROW_ID = "ROW-ID-QQQ"
STORE_OWNER = "wdgStoreOwner001"  # a third-party Store Actor's owner: never the stub's token user


def _live_actor(result=0.002, detail=0.004, start=0.00005, model="PAY_PER_EVENT"):
    events = {
        "widget-result": {"eventTitle": "r", "eventDescription": "r", "eventPriceUsd": result},
        "widget-detail": {"eventTitle": "d", "eventDescription": "d", "eventPriceUsd": detail},
        "apify-actor-start": {"eventTitle": "s", "eventDescription": "s", "eventPriceUsd": start},
    }
    return {
        "data": {
            "id": "AbCdEfGh12345678",
            "userId": STORE_OWNER,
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


FINISHED_AT = "2026-12-11T12:01:00.250Z"  # Apify's shape: milliseconds, Z


def _run_body(status="SUCCEEDED", usage=0.0123):
    return {
        "data": {
            "id": RUN_ID,
            "actId": "AbCdEfGh12345678",
            "buildNumber": "1.2.3",
            "startedAt": "2026-12-11T12:00:01.000Z",
            "finishedAt": FINISHED_AT if status in ("SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT") else None,
            "status": status,
            "defaultDatasetId": DATASET,
            "usageTotalUsd": usage,
            "chargedEventCounts": {},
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


def _finished(
    run_id="oldRun1",
    status="SUCCEEDED",
    charged=0.1,
    ds="oldDs1",
    ts="2026-12-02T00:01:00Z",
    counts=(),
    confirmed: bool | None = True,
):
    """counts: the recorded charged_event_counts (default {}); None writes a legacy line without it.
    confirmed: two agreeing, fully accounted reads stood behind the figure; None writes a line from before
    it was recorded (unsettled until `ledger reconcile` confirms it)."""
    counts = {} if counts == () else counts
    line = {
        "event": "finished",
        "ts": ts,
        "run_id": run_id,
        "status": status,
        "charged_usd": charged,
        "dataset_id": ds,
    }
    if confirmed is not None:
        line["confirmed"] = confirmed
    return line if counts is None else {**line, "charged_event_counts": counts}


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


def test_open_entry_counts_cap(ledger):
    # R39: until `finished` fills the actual, a run counts its server-enforced cap, not its projection
    ledger.append(_started("open1", projected=0.17))
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)
    ledger.append(_finished("open1", charged=0.05))
    assert ledger.month_to_date(NOW) == pytest.approx(0.05)
    ledger.append(_started("old", projected=9.0, ts="2026-11-30T23:59:59Z"))
    assert ledger.month_to_date(NOW) == pytest.approx(0.05)  # other month ignored


def test_finished_without_charge_counts_cap(ledger):
    ledger.append(_started("nochg", projected=0.17))
    ledger.append(_finished("nochg", charged=None))
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)


def test_open_intent_counts_cap(ledger):
    ledger.append(
        {
            "event": "starting",
            "ts": "2026-12-02T00:00:00Z",
            "intent_id": "a" * 32,
            "slug": "widget-finder",
            "plan_hash": "0" * 16,
            "build": "1.2.3",
            "projected_usd": 0.17,
            "cap_usd": 0.5,
        }
    )
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)


def test_monthly_check_uses_cap_not_projected(plan, profile, lock, harness, api, ledger, stub_api):
    # final review I1: MTD 4.6 + projected 0.17 fits $5, but MTD 4.6 + cap 0.5 does not
    _wire(stub_api)
    ledger.append(_started("m1", projected=4.6))
    ledger.append(_finished("m1", charged=4.6))
    plan = dataclasses.replace(plan, projected_usd=0.17, cap_usd=0.5)
    assert harness.monthly_usd == 5.0
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_COST and "cap" in e.value.msg
    assert not stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")


def test_monthly_check_admits_cap_exactly_at_the_limit(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api)
    ledger.append(_started("m2", projected=4.5))
    ledger.append(_finished("m2", charged=4.5))
    _go(plan, profile, lock, harness, api, ledger)  # 4.5 + 0.5 == 5.0 fits
    assert len(stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")) == 1


def test_price_rise_refuses_exit_5(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api, live=_live_actor(detail=0.005))
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_DRIFT and "widget-detail" in e.value.msg
    assert not stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")


def test_ppe_run_of_your_own_actor_exit_4_zero_posts(plan, profile, lock, harness, api, ledger, stub_api):
    # operator ruling 2026-12-21: an Actor you own runs in compute mode ALWAYS; its PPE cap may not bind
    _wire(stub_api)
    stub_api.register("GET", "/users/me", {"data": {"id": STORE_OWNER}})  # the token's user owns it now
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_PRICING and "use profile add --mode compute" in e.value.msg
    assert not stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")
    assert ledger.entries() == []


def test_ppe_run_token_cannot_read_users_me_exit_4_zero_posts(
    plan, profile, lock, harness, api, ledger, stub_api
):
    # issue #4 (ruling 2026-12-21, A): fail closed with exit 4 and the scope named, never exit 1
    _wire(stub_api)
    stub_api.register("GET", "/users/me", {"error": {"type": "x", "message": "no"}}, status=403)
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_PRICING and "/users/me (scope)" in e.value.msg
    assert not stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")
    assert ledger.entries() == []


def test_two_ppe_live_checks_one_client_read_users_me_once(profile, lock, api, stub_api):
    # issue #3: the owner check reads the token's user once per client (per process), not once per run
    _wire(stub_api)
    check_live_prices(api, profile, lock, NOW)
    check_live_prices(api, profile, lock, NOW)
    assert len(stub_api.calls("GET", "/acts/example~widget-finder")) == 2  # prices are re-read every time
    assert len(stub_api.calls("GET", "/users/me")) == 1


@pytest.mark.parametrize("owner, me", [(None, "wdgUser00000002"), (STORE_OWNER, None), (7, 7)])
def test_ppe_run_owner_check_fails_closed(plan, profile, lock, harness, api, ledger, stub_api, owner, me):
    live = _live_actor()
    live["data"]["userId"] = owner
    _wire(stub_api, live=live)
    stub_api.register("GET", "/users/me", {"data": {"id": me}})
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_PRICING
    assert not stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")


def _tiered_live(user_tier="FREE", result=0.008, detail=0.009):
    def tiered(price):
        return {
            "eventTitle": "t",
            "eventDescription": "d",
            "tieredPricing": [{"tier": "FREE", "priceUsd": price}, {"tier": "GOLD", "priceUsd": price / 2}],
        }

    live = _live_actor()
    events = live["data"]["pricingInfos"][0]["pricingPerEvent"]["actorChargeEvents"]
    events["widget-result"], events["widget-detail"] = tiered(result), tiered(detail)
    live["data"]["userTier"] = user_tier
    return live


@pytest.fixture
def tiered_lock(lock):
    return dataclasses.replace(
        lock, events={"widget-result": 0.008, "widget-detail": 0.009}, price_tier="FREE"
    )


def test_tiered_unchanged_passes_live_check(plan, profile, tiered_lock, harness, api, ledger, stub_api):
    _wire(stub_api, live=_tiered_live())
    _go(plan, profile, tiered_lock, harness, api, ledger)
    assert stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")


def test_tiered_user_tier_price_rise_refuses_exit_5(
    plan, profile, tiered_lock, harness, api, ledger, stub_api
):
    _wire(stub_api, live=_tiered_live(detail=0.0095))
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, tiered_lock, harness, api, ledger)
    assert e.value.code == EXIT_DRIFT and "widget-detail" in e.value.msg
    assert not stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")


def test_tier_upgrade_alone_does_not_refuse(plan, profile, tiered_lock, harness, api, ledger, stub_api):
    _wire(stub_api, live=_tiered_live(user_tier="GOLD"))  # cheaper tier now
    _go(plan, profile, tiered_lock, harness, api, ledger)
    assert stub_api.calls("POST", "/acts/AbCdEfGh12345678/runs")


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
    assert [x["event"] for x in lines] == ["starting", "started", "finished"]
    lines = lines[1:]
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
    monkeypatch.setattr("nix_apify.runner.SETTLE_S", 0.0)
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
    raw = list((Path(os.environ["EXAMPLE_DATA"]) / "raw" / "widget-finder").glob("*.jsonl"))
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
    assert [x["event"] for x in ledger.entries()] == ["starting", "started"]
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", _run_body("SUCCEEDED", 0.02))
    api.get_run(RUN_ID, wait_s=0)  # the stub serves the queued RUNNING reply once more first
    closed = reconcile(ledger, api, now=lambda: NOW, sleep=lambda s: None)
    assert closed == [RUN_ID]
    assert ledger.month_to_date(NOW) == pytest.approx(0.02)
    assert reconcile(ledger, api, now=lambda: NOW, sleep=lambda s: None) == []


def test_concurrent_cap_lock_blocks_second_locker(ledger):
    with ledger.locked():
        other = Ledger(ledger.path)
        with pytest.raises(BlockingIOError), other.locked(blocking=False):
            pass
    with Ledger(ledger.path).locked(blocking=False):
        pass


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


def test_fetch_writes_the_run_context_sidecar(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api)
    res = _go(plan, profile, lock, harness, api, ledger)  # closes the ledger line: fetch must re-read the run
    out = fetch(res.run_id, harness, api, ledger)
    sidecar = out.path.parent / f"{RUN_ID}.run.json"
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {
        "id": RUN_ID,
        "finished_at": "2026-12-11T12:01:00Z",
        "act_id": "AbCdEfGh12345678",
        "build_number": "1.2.3",
    }
    assert sorted(p.name for p in out.path.parent.iterdir()) == [f"{RUN_ID}.jsonl", f"{RUN_ID}.run.json"]


@pytest.mark.parametrize("finished", [None, "soon", "2026-12-11T12:01:00"])
def test_fetch_without_a_readable_finished_at_writes_nothing(
    finished, plan, profile, lock, harness, api, ledger, stub_api
):
    _wire(stub_api)
    res = _go(plan, profile, lock, harness, api, ledger)
    body = _run_body("SUCCEEDED")
    body["data"]["finishedAt"] = finished
    stub_api._routes[("GET", f"/actor-runs/{RUN_ID}")] = []  # replace the run reply
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", body)
    with pytest.raises(HarnessError) as e:
        fetch(res.run_id, harness, api, ledger)
    assert e.value.code == EXIT_FAILURE and "finishedAt" in e.value.msg
    raw = harness.data_root() / "raw" / "widget-finder"
    assert not raw.exists() or not list(raw.iterdir())
    assert not stub_api.calls("GET", f"/datasets/{DATASET}/items")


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
    assert summary["open_runs"] == 1 and summary["months"]["2026-12"] == pytest.approx(0.75)
    assert cli.main(["--harness", str(consumer), "spend", "--month", "2026-12", "--json"]) == 0
    spend = json.loads(capsys.readouterr().out)
    assert spend["slugs"]["widget-finder"] == pytest.approx(0.75)


# --- fix round 1 ---------------------------------------------------------------------------
POST = "/acts/AbCdEfGh12345678/runs"


def _intents(ledger):
    return [e for e in ledger.entries() if e["event"] == "starting"]


def _post_fails(stub, status, body):
    stub.register("GET", "/acts/example~widget-finder", _live_actor())
    stub.register("POST", POST, body, status=status)


def test_post_503_leaves_intent_open_and_counted(plan, profile, lock, harness, api, ledger, stub_api):
    _post_fails(stub_api, 503, {"error": {"type": "server-error", "message": "x"}})
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_FAILURE and "console" in e.value.msg
    assert len(_intents(ledger)) == 1 and [x["event"] for x in ledger.entries()] == ["starting"]
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)
    assert len(ledger.open_intents()) == 1


def test_post_400_cancels_intent(plan, profile, lock, harness, api, ledger, stub_api):
    _post_fails(stub_api, 400, {"error": {"type": "invalid-input", "message": "x"}})
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_FAILURE
    assert [x["event"] for x in ledger.entries()] == ["starting", "cancelled"]
    assert ledger.month_to_date(NOW) == 0 and not ledger.open_intents()


@pytest.mark.parametrize("body", [{"nodata": 1}, {"data": {"id": "../x", "status": "READY"}}, {"data": {}}])
def test_malformed_201_leaves_intent_open(body, plan, profile, lock, harness, api, ledger, stub_api):
    _post_fails(stub_api, 201, body)
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_FAILURE and "console" in e.value.msg
    assert [x["event"] for x in ledger.entries()] == ["starting"]
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)


def test_resolve_run_id_then_reconcile_closes_with_actual(
    plan, profile, lock, harness, api, ledger, stub_api
):
    _post_fails(stub_api, 503, {"error": {"type": "server-error", "message": "x"}})
    with pytest.raises(HarnessError):
        _go(plan, profile, lock, harness, api, ledger)
    intent = _intents(ledger)[0]["intent_id"]
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", _run_body("SUCCEEDED", 0.03))
    resolve_intent(ledger, api, intent, run_id=RUN_ID, lock_for=lambda slug: lock, now=lambda: NOW)
    assert not ledger.open_intents() and len(ledger.open_runs()) == 1
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)  # not double counted
    assert reconcile(ledger, api, now=lambda: NOW, sleep=lambda s: None) == [RUN_ID]
    assert ledger.month_to_date(NOW) == pytest.approx(0.03)
    with pytest.raises(HarnessError) as e:  # already resolved
        resolve_intent(ledger, api, intent, run_id=None, now=lambda: NOW)
    assert e.value.code == EXIT_USAGE


def test_resolve_no_run_cancels(plan, profile, lock, harness, api, ledger, stub_api):
    _post_fails(stub_api, 503, {"error": {"type": "server-error", "message": "x"}})
    with pytest.raises(HarnessError):
        _go(plan, profile, lock, harness, api, ledger)
    resolve_intent(ledger, api, _intents(ledger)[0]["intent_id"], run_id=None, now=lambda: NOW)
    assert ledger.month_to_date(NOW) == 0


def _open_intent(plan, profile, lock, harness, api, ledger, stub_api):
    _post_fails(stub_api, 503, {"error": {"type": "server-error", "message": "x"}})
    with pytest.raises(HarnessError):
        _go(plan, profile, lock, harness, api, ledger)
    return _intents(ledger)[0]["intent_id"]


def _resolve_with(stub_api, api, ledger, lock, intent, **fields):
    body = _run_body("SUCCEEDED", 0.03)
    body["data"].update(fields)
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", body)
    return resolve_intent(ledger, api, intent, run_id=RUN_ID, lock_for=lambda slug: lock, now=lambda: NOW)


@pytest.mark.parametrize(
    ("fields", "name"),
    [
        ({"actId": "OtherActor9999999"}, "actId"),
        ({"buildNumber": "9.9.9"}, "buildNumber"),
        ({"startedAt": "2026-12-11T11:54:59.000Z"}, "startedAt"),  # 5m01s before the intent
        ({"startedAt": "not-a-date"}, "startedAt"),
        ({"buildNumber": None}, "buildNumber"),
    ],
)
def test_resolve_run_must_belong_to_intent(fields, name, plan, profile, lock, harness, api, ledger, stub_api):
    intent = _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    with pytest.raises(HarnessError) as e:
        _resolve_with(stub_api, api, ledger, lock, intent, **fields)
    assert e.value.code == EXIT_USAGE and name in e.value.msg
    assert len(ledger.open_intents()) == 1 and not ledger.open_runs()  # nothing appended


def test_resolve_accepts_skewed_earlier_start(plan, profile, lock, harness, api, ledger, stub_api):
    intent = _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    _resolve_with(stub_api, api, ledger, lock, intent, startedAt="2026-12-11T11:55:30.000Z")
    assert not ledger.open_intents() and len(ledger.open_runs()) == 1


def _listed(stub_api, *runs):
    items = [
        {
            "id": RUN_ID,
            "actId": "AbCdEfGh12345678",
            "buildNumber": "1.2.3",
            "startedAt": "2026-12-11T12:00:01.000Z",
            "meta": {"origin": "API"},
            **r,
        }
        for r in runs
    ]
    n = len(items)
    stub_api.register(
        "GET", "/actor-runs", {"data": {"total": n, "offset": 0, "limit": 1000, "count": n, "items": items}}
    )


def _auto(api, ledger, lock):
    return auto_resolve_intents(ledger, api, lambda slug: lock, now=lambda: NOW)


def test_auto_resolve_one_match_then_reconcile_closes_with_actual(
    plan, profile, lock, harness, api, ledger, stub_api
):
    intent = _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    _listed(stub_api, {})
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", _run_body("SUCCEEDED", 0.03))
    report = _auto(api, ledger, lock)
    assert report.resolved == [(intent, RUN_ID)] and report.left_open == []
    assert not ledger.open_intents() and len(ledger.open_runs()) == 1
    assert reconcile(ledger, api, now=lambda: NOW, sleep=lambda s: None) == [RUN_ID]
    assert ledger.month_to_date(NOW) == pytest.approx(0.03)
    listed = [r for r in stub_api.requests if r.path == "/actor-runs"]
    starting_ts = _intents(ledger)[0]["ts"]
    assert starting_ts.startswith("2026-12-11T12:00")
    assert listed[0].query["startedAfter"].startswith("2026-12-11T11:55")
    assert listed[0].query["startedBefore"].startswith("2026-12-11T12:05")


@pytest.mark.parametrize(
    "runs",
    [
        (),  # no run: the start never reached Apify, or is not listed yet
        ({}, {"id": "wdgRun000000002"}),  # two candidates
        ({"meta": {"origin": "WEB"}},),  # started from the console, not by this harness
        ({"meta": {}},),
        ({"buildNumber": "9.9.9"},),
        ({"actId": "OtherActor9999999"},),
    ],
)
def test_auto_resolve_leaves_an_unclear_intent_open(
    runs, plan, profile, lock, harness, api, ledger, stub_api
):
    intent = _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    _listed(stub_api, *runs)
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", _run_body("SUCCEEDED", 0.03))
    report = _auto(api, ledger, lock)
    assert report.resolved == [] and report.left_open == [intent]
    assert len(ledger.open_intents()) == 1 and ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)


def test_auto_resolve_with_a_missing_lock_leaves_the_intent_and_reconcile_still_closes(
    plan, profile, lock, harness, api, ledger, stub_api
):
    intent = _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    ledger.append(_started("otherRun0000001", plan_hash=plan.plan_hash, ts="2026-12-11T11:00:00Z"))
    stub_api.register("GET", "/actor-runs/otherRun0000001", _run_body("SUCCEEDED", 0.01))

    def gone(slug):
        raise HarnessError(EXIT_USAGE, f"{slug}: lock not found")

    report = auto_resolve_intents(ledger, api, gone, now=lambda: NOW)
    assert report.resolved == [] and report.left_open == [intent]
    assert not [r for r in stub_api.requests if r.path == "/actor-runs"]  # no list call without a lock
    assert reconcile(ledger, api, now=lambda: NOW, sleep=lambda s: None) == ["otherRun0000001"]


def test_auto_resolve_skips_a_run_already_in_the_ledger(plan, profile, lock, harness, api, ledger, stub_api):
    intent = _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    ledger.append(_started(RUN_ID, plan_hash=plan.plan_hash, ts="2026-12-11T12:00:00Z"))
    _listed(stub_api, {})
    assert _auto(api, ledger, lock).left_open == [intent]


def test_auto_resolve_one_run_claimed_by_two_intents_resolves_neither(
    plan, profile, lock, harness, api, ledger, stub_api
):
    _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    first, second = (i["intent_id"] for i in ledger.open_intents())
    _listed(stub_api, {})
    report = _auto(api, ledger, lock)
    assert report.resolved == [] and sorted(report.left_open) == sorted([first, second])
    assert len(ledger.open_intents()) == 2


def test_auto_resolve_rereads_the_run_and_keeps_a_mismatch_open(
    plan, profile, lock, harness, api, ledger, stub_api
):
    intent = _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    _listed(stub_api, {})
    body = _run_body("SUCCEEDED", 0.03)
    body["data"]["actId"] = "OtherActor9999999"  # the list said one thing, the run read says another
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", body)
    assert _auto(api, ledger, lock).left_open == [intent] and len(ledger.open_intents()) == 1


def test_resolve_cli_run_id_mismatch_exit_2(
    consumer, plan, profile, lock, harness, api, ledger, stub_api, monkeypatch, capsys
):
    intent = _open_intent(plan, profile, lock, harness, api, ledger, stub_api)
    body = _run_body("SUCCEEDED", 0.03)
    body["data"]["actId"] = "OtherActor9999999"
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", body)
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    argv = ["--harness", str(consumer), "ledger", "resolve", intent, "--run-id", RUN_ID]
    assert cli.main(argv) == EXIT_USAGE
    assert "actId" in capsys.readouterr().err and len(ledger.open_intents()) == 1


def test_ledger_rejects_stray_arguments(consumer, ledger):
    base = ["--harness", str(consumer), "ledger"]
    assert cli.main([*base, "reconcile", "extra"]) == EXIT_USAGE
    assert cli.main([*base, "--run-id", RUN_ID]) == EXIT_USAGE
    assert cli.main([*base, "reconcile", "--no-run"]) == EXIT_USAGE


def test_resolve_cli_flags(consumer, ledger, capsys):
    assert cli.main(["--harness", str(consumer), "ledger", "resolve", "0" * 32]) == EXIT_USAGE
    assert (
        cli.main(["--harness", str(consumer), "ledger", "resolve", "0" * 32, "--no-run"]) == EXIT_USAGE
    )  # unknown


def test_finished_charge_is_the_settled_reread(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api, usage=0.01)
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", _run_body("SUCCEEDED", 0.02))
    slept = []
    res = _go(plan, profile, lock, harness, api, ledger, sleep=slept.append, settle_s=10)
    assert res.charged_usd == pytest.approx(0.02) and 10 in slept
    assert ledger.month_to_date(NOW) == pytest.approx(0.02)


def _open_run(ledger, plan):
    ledger.append(_started(RUN_ID, plan_hash=plan.plan_hash, projected=0.17, ts="2026-12-05T00:00:00Z"))


def test_fetch_refuses_running_run(plan, harness, api, ledger, stub_api):
    _open_run(ledger, plan)
    _wire(stub_api, status="RUNNING", usage=None)
    with pytest.raises(HarnessError) as e:
        fetch(RUN_ID, harness, api, ledger, sleep=lambda s: None)
    assert e.value.code == EXIT_FAILURE and "RUNNING" in e.value.msg
    assert not (harness.data_root() / "raw").exists()
    assert not stub_api.calls("GET", f"/datasets/{DATASET}/items")


def test_fetch_closes_open_line_on_terminal(plan, harness, api, ledger, stub_api):
    _open_run(ledger, plan)
    _wire(stub_api, usage=0.04)
    out = fetch(RUN_ID, harness, api, ledger, sleep=lambda s: None, now=lambda: NOW)
    assert out.count == 1 and not ledger.open_runs()
    assert ledger.month_to_date(NOW) == pytest.approx(0.04)


def test_fetch_failed_open_run_closes_then_exit_6(plan, harness, api, ledger, stub_api):
    _open_run(ledger, plan)
    _wire(stub_api, status="FAILED", usage=0.02)
    with pytest.raises(HarnessError) as e:
        fetch(RUN_ID, harness, api, ledger, sleep=lambda s: None, now=lambda: NOW)
    assert e.value.code == EXIT_UPSTREAM and not ledger.open_runs()
    assert not (harness.data_root() / "raw").exists()


def test_reuse_rechecked_inside_the_lock(plan, profile, lock, harness, api, ledger, stub_api):
    ledger.append(_started("r1", plan_hash=plan.plan_hash))
    ledger.append(_finished("r1", ds="ds-r1"))
    real, calls = ledger.find_succeeded, []

    def racy(plan_hash):  # a concurrent run lands between the free check and the lock
        calls.append(1)
        return None if len(calls) == 1 else real(plan_hash)

    ledger.find_succeeded = racy
    res = _go(plan, profile, lock, harness, api, ledger)
    assert res.reused and len(calls) == 2 and not stub_api.requests


def test_nan_item_is_a_handled_failure(plan, profile, lock, harness, api, ledger, stub_api):
    _open_run(ledger, plan)
    _wire(stub_api, rows=[{"id": "a", "v": float("nan")}])
    with pytest.raises(HarnessError) as e:
        fetch(RUN_ID, harness, api, ledger, sleep=lambda s: None, now=lambda: NOW)
    assert e.value.code == EXIT_FAILURE
    raw = harness.data_root() / "raw" / "widget-finder"
    assert not list(raw.glob("*"))


def test_unreadable_live_memory_exit_5(plan, profile, lock, harness, api, ledger, stub_api):
    live = _live_actor()
    live["data"]["defaultRunOptions"]["memoryMbytes"] = "lots"
    _wire(stub_api, live=live)
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_DRIFT and not stub_api.calls("POST", POST)


@pytest.mark.parametrize("memory", [float("inf"), 1e999])
def test_infinite_live_memory_exit_5(memory, plan, profile, lock, harness, api, ledger, stub_api):
    live = _live_actor()
    live["data"]["defaultRunOptions"]["memoryMbytes"] = memory
    _wire(stub_api, live=live)
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_DRIFT and not stub_api.calls("POST", POST)


# --- final review I3 / I4 / I5: the paid path, end to end ---------------------------------------
def _mutated(change):
    live = _live_actor()
    change(live["data"])
    return live


def _info(d):
    return d["pricingInfos"][0]


def _charge_events(d):
    return _info(d)["pricingPerEvent"]["actorChargeEvents"]


LIVE_REFUSALS = {
    # R29: live model is not pay-per-event -> 5 (drift against the lock)
    "non-ppe": (lambda d: _info(d).update(pricingModel="FLAT_PRICE_PER_MONTH"), EXIT_DRIFT),
    "start-fee-price-rise": (
        lambda d: _charge_events(d)["apify-actor-start"].update(eventPriceUsd=0.0001),
        EXIT_DRIFT,
    ),
    "start-fee-memory-rise": (lambda d: d["defaultRunOptions"].update(memoryMbytes=4096), EXIT_DRIFT),
    "event-removed": (lambda d: _charge_events(d).pop("widget-detail"), EXIT_DRIFT),
    # I4: the price list checked must be the actor that will be charged
    "actor-id-mismatch": (lambda d: d.update(id="ZzOtherActor0001"), EXIT_DRIFT),
    # I3: platform compute billed to the user is not projectable -> 4
    "platform-usage-paid": (lambda d: _info(d).update(isPPEPlatformUsagePaidByUser=True), EXIT_PRICING),
    "platform-usage-unreadable": (lambda d: _info(d).update(isPPEPlatformUsagePaidByUser="no"), EXIT_PRICING),
    # I3: the server's minimum cap rose above this profile's cap -> 3
    "minimal-above-cap": (lambda d: _info(d).update(minimalMaxTotalChargeUsd=0.75), EXIT_COST),
    "minimal-unreadable": (lambda d: _info(d).update(minimalMaxTotalChargeUsd="lots"), EXIT_DRIFT),
    # Minor 7: a price list that has not started yet is never read as current
    "future-only-pricing": (lambda d: _info(d).update(startedAt="2027-01-01T00:00:00.000Z"), EXIT_DRIFT),
    "pricing-without-startedAt": (lambda d: _info(d).pop("startedAt"), EXIT_DRIFT),
}


def test_revalidate_checks_profile_lock_agreement(plan, profile, lock):
    # Minor 5: a stored plan re-run against a lock for another actor is refused (one home for the rule)
    with pytest.raises(HarnessError) as e:
        revalidate_plan(plan, profile, dataclasses.replace(lock, actor="example/other-widget"))
    assert e.value.code == EXIT_USAGE


@pytest.mark.parametrize("case", sorted(LIVE_REFUSALS))
def test_live_check_refuses_with_zero_posts(case, plan, profile, lock, harness, api, ledger, stub_api):
    change, code = LIVE_REFUSALS[case]
    _wire(stub_api, live=_mutated(change))
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == code, e.value.msg
    assert stub_api.calls("POST", POST) == []
    assert ledger.entries() == []  # refused before the write-ahead intent


def test_live_minimal_at_cap_passes(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api, live=_mutated(lambda d: _info(d).update(minimalMaxTotalChargeUsd=0.5)))
    _go(plan, profile, lock, harness, api, ledger)
    assert len(stub_api.calls("POST", POST)) == 1


def test_ledger_and_spend_json_stay_under_1kb(consumer, harness, ledger, capsys):
    # T6 M8: 30 months, 40 max-length slugs; --json stays <= 1 KB and the shown parts add up
    lines = []
    for m in range(30):
        year, month = 2024 + m // 12, m % 12 + 1
        for s in range(40):
            slug = f"s{s:02d}" + "x" * 61  # 64 characters, the slug maximum
            rid = f"r{m:02d}{s:02d}"
            when = f"{year}-{month:02d}-02T00:00:00Z"
            lines.append(json.dumps({**_started(rid, ts=when), "slug": slug}))
            lines.append(json.dumps(_finished(rid, charged=0.01 * (s + 1), ts=when)))
    ledger.path.write_text("\n".join(lines) + "\n")
    assert cli.main(["--harness", str(consumer), "ledger", "--json"]) == 0
    out = capsys.readouterr().out
    summary = json.loads(out)
    assert len(out.encode()) <= 1024
    assert len(summary["months"]) == 12 and summary["months_total"] == 30
    assert max(summary["months"]) == "2026-06"  # the LAST 12 months are shown
    assert cli.main(["--harness", str(consumer), "spend", "--month", "2026-06", "--json"]) == 0
    out = capsys.readouterr().out
    spend = json.loads(out)
    assert len(out.encode()) <= 1024
    assert spend["slugs_total"] == 40 and len(spend["slugs"]) < 40
    assert "s39" + "x" * 61 in spend["slugs"]  # the dearest slug is shown first
    total = sum(0.01 * (s + 1) for s in range(40))
    assert sum(spend["slugs"].values()) + spend["other_usd"] == pytest.approx(total)


def _paid_query(stub_api, lock):
    posts = stub_api.calls("POST", POST)
    assert len(posts) == 1
    return posts[0].query


def test_cli_run_posts_pinned_build_and_cap(consumer, stub_api, monkeypatch, capsys, lock):
    monkeypatch.setattr("nix_apify.runner.SETTLE_S", 0.0)
    _wire(stub_api)
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    args = ["--harness", str(consumer), "plan", "widget-finder", "--in", "limit=10", "--json"]
    assert cli.main(args) == 0
    plan_hash = json.loads(capsys.readouterr().out)["plan_hash"]
    assert cli.main(["--harness", str(consumer), "run", "--plan-hash", plan_hash]) == 0
    assert _paid_query(stub_api, lock) == {"build": lock.build_number, "maxTotalChargeUsd": "0.5"}


def test_cli_refresh_posts_pinned_build_and_cap(consumer, stub_api, monkeypatch, capsys, lock):
    monkeypatch.setattr("nix_apify.runner.SETTLE_S", 0.0)
    _wire(stub_api)
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    args = ["--harness", str(consumer), "refresh", "widget-finder", "--in", "limit=10"]
    assert cli.main(args) == 0, capsys.readouterr().err
    assert _paid_query(stub_api, lock) == {"build": lock.build_number, "maxTotalChargeUsd": "0.5"}


# --- B1: an unsettled charge counts at the cap; reconcile settles finished runs -------------------
RUN_PATH = f"/actor-runs/{RUN_ID}"


def _charged(usage, counts):
    body = _run_body("SUCCEEDED", usage)
    body["data"]["chargedEventCounts"] = counts
    return body


def _replies(stub, *bodies):
    stub._routes[("GET", RUN_PATH)] = []  # replace the run reply queue (the last one repeats)
    for b in bodies:
        stub.register("GET", RUN_PATH, b)


def _reconcile_all(ledger, api, **kw):
    kw.setdefault("now", lambda: NOW)
    kw.setdefault("sleep", lambda s: None)
    settle = {k: kw[k] for k in ("now", "sleep", "settle_s") if k in kw}
    return reconcile(ledger, api, **kw), settle_month(ledger, api, **settle)


def test_zero_charge_with_counted_events_finishes_at_cap(plan, profile, lock, harness, api, ledger, stub_api):
    # (a) every re-read says $0 but 10 result events were charged: the charge has not landed yet
    _wire(stub_api)
    _replies(stub_api, _charged(0, {"widget-result": 10}))
    res = _go(plan, profile, lock, harness, api, ledger, settle_s=1)
    fin = [e for e in ledger.entries() if e["event"] == "finished"][0]
    assert fin["charged_usd"] == 0 and fin["charged_event_counts"] == {"widget-result": 10}
    assert res.charged_usd == 0
    assert len(stub_api.calls("GET", RUN_PATH)) == 1 + 1 + 3  # wait, settle re-read, 3 more polls
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)  # the CAP, not 0
    # (b) the charge lands: reconcile appends `settled` and MTD drops to the actual
    _replies(stub_api, _charged(0.08, {"widget-result": 10}))
    closed, rep = _reconcile_all(ledger, api)
    assert closed == [] and (rep.checked, rep.settled, rep.unsettled) == (1, 1, 0)
    settled = [e for e in ledger.entries() if e["event"] == "settled"]
    assert len(settled) == 1 and settled[0]["charged_usd"] == pytest.approx(0.08)
    assert settled[0]["charged_event_counts"] == {"widget-result": 10}
    assert ledger.month_to_date(NOW) == pytest.approx(0.08)
    # (c) nothing changed live: a second reconcile appends nothing
    n = len(ledger.entries())
    _closed, rep = _reconcile_all(ledger, api)
    assert len(ledger.entries()) == n and (rep.checked, rep.settled, rep.unsettled) == (1, 0, 0)


def test_post_terminal_poll_catches_the_charge(plan, profile, lock, harness, api, ledger, stub_api):
    # (d) $0 at the end and at the settle re-read, $0.08 on the first extra poll and again on the next:
    # two agreeing reads confirm it, no cap needed
    _wire(stub_api)
    b0 = _charged(0, {"widget-result": 10})
    _replies(stub_api, b0, b0, _charged(0.08, {"widget-result": 10}))
    slept = []
    res = _go(plan, profile, lock, harness, api, ledger, sleep=slept.append, settle_s=7)
    assert res.charged_usd == pytest.approx(0.08) and slept.count(7) == 3
    assert len(stub_api.calls("GET", RUN_PATH)) == 4
    assert ledger.month_to_date(NOW) == pytest.approx(0.08)


def test_settle_polls_are_injectable(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api)
    _replies(stub_api, _charged(0, {"widget-result": 1}))
    _go(plan, profile, lock, harness, api, ledger, settle_polls=0)
    assert len(stub_api.calls("GET", RUN_PATH)) == 2


PRICES = {
    "start_fee_usd": 0.00005,
    "event_prices": {"widget-result": 0.002, "widget-detail": 0.004},
    "price_tier": "FLAT",
}


def _priced(run_id, **prices):
    return {**_started(run_id), **PRICES, **prices}


@pytest.mark.parametrize(
    ("tier", "charged", "mtd"),
    [
        # MAX: the tier price is a worst case, so a correct charge can sit below count x price; the floor
        # is the start fee, and with charged events the figure must exceed it
        ("MAX", 0.05, 0.05),  # below 10 x $0.008 = $0.08, above the start fee: settled
        ("MAX", 0.00005, 0.5),  # only the start fee although 10 events were charged: unsettled
        ("FLAT", 0.05, 0.5),  # a flat price is exact: $0.05 < $0.08005 stays unsettled
        ("FREE", 0.05, 0.5),  # a named tier is exact too
        ("FLAT", 0.08005, 0.08005),
    ],
)
def test_a_max_tier_floor_is_the_start_fee(ledger, tier, charged, mtd):
    ledger.append(_priced("t1", price_tier=tier, event_prices={"widget-result": 0.008}))
    ledger.append(_finished("t1", charged=charged, counts={"widget-result": 10}))
    assert ledger.month_to_date(NOW) == pytest.approx(mtd)


@pytest.mark.parametrize(
    ("tier", "charged", "mtd"),
    [
        ("FLAT", 0.08005, 0.5),  # exactly the priced floor, but the unpriced event must add something
        ("FLAT", 0.081, 0.081),  # strictly above the floor: settled
        ("MAX", 0.00005, 0.5),  # MAX: the floor is the start fee, and it must be exceeded
        ("MAX", 0.0001, 0.0001),
    ],
)
def test_an_unpriced_counted_event_needs_a_charge_above_the_floor(ledger, tier, charged, mtd):
    # N2: an event the lock does not price adds 0 to the floor, so the floor alone cannot prove it landed
    ledger.append(_priced("n2", price_tier=tier))
    ledger.append(_finished("n2", charged=charged, counts={"widget-result": 40, "unpriced-event": 3}))
    assert ledger.month_to_date(NOW) == pytest.approx(mtd)


def test_a_counted_start_event_is_not_unpriced(ledger):
    ledger.append(_priced("n3"))
    ledger.append(_finished("n3", charged=0.08005, counts={"widget-result": 40, "apify-actor-start": 1}))
    assert ledger.month_to_date(NOW) == pytest.approx(0.08005)


def test_max_tier_with_nothing_counted_needs_only_the_start_fee(ledger):
    ledger.append(_priced("t2", price_tier="MAX"))
    ledger.append(_finished("t2", charged=0.00005, counts={"widget-result": 0}))
    assert ledger.month_to_date(NOW) == pytest.approx(0.00005)


def test_legacy_line_uses_the_current_locks_tier(ledger):
    priced = Ledger(ledger.path, lock_prices=lambda slug: (0.00005, {"widget-result": 0.008}, "MAX"))
    ledger.append(_started("l3"))
    ledger.append(_finished("l3", charged=0.05, counts={"widget-result": 10}))
    assert priced.month_to_date(NOW) == pytest.approx(0.05)


def test_started_line_records_the_lock_tier(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api)
    _go(plan, profile, lock, harness, api, ledger)
    for kind in ("starting", "started"):
        assert [e for e in ledger.entries() if e["event"] == kind][0]["price_tier"] == lock.price_tier


def test_zero_with_no_counted_events_settles_at_zero_once_confirmed(ledger):
    # I1, revised: the start fee is in the floor only once the run charged something; a confirmed $0
    # with nothing counted owes nothing, with or without a start fee in the lock
    ledger.append(_priced("z1"))
    ledger.append(_finished("z1", charged=0.0, counts={}))
    assert ledger.month_to_date(NOW) == pytest.approx(0.0)
    ledger.append(_priced("z2", start_fee_usd=0.0, event_prices={"widget-result": 0.002}))
    ledger.append(_finished("z2", charged=0.0, counts={"widget-result": 0}))
    assert ledger.month_to_date(NOW) == pytest.approx(0.0)


def test_legacy_line_without_prices_trusts_only_a_nonzero_charge(ledger):
    ledger.append(_started("l1"))
    ledger.append(_finished("l1", charged=0.0, counts={}))
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)
    ledger.append(_started("l2"))
    ledger.append(_finished("l2", charged=0.03, counts={"widget-result": 40}))
    assert ledger.month_to_date(NOW) == pytest.approx(0.5 + 0.03)


def test_legacy_line_falls_back_to_the_current_lock_prices(ledger):
    priced = Ledger(ledger.path, lock_prices=lambda slug: (0.00005, {"widget-result": 0.002}, "FLAT"))
    ledger.append(_started("l2"))
    ledger.append(_finished("l2", charged=0.03, counts={"widget-result": 40}))  # floor $0.08005
    assert priced.month_to_date(NOW) == pytest.approx(0.5)
    assert ledger.month_to_date(NOW) == pytest.approx(0.03)  # no lock to read: the legacy rule


@pytest.mark.parametrize(
    ("charged", "counts", "mtd"),
    [
        (0.03, {"widget-result": 40}, 0.5),  # counts imply $0.08005: the figure is preliminary
        (0.08005, {"widget-result": 40}, 0.08005),  # covers its own counts: settled
        (0.1, {"widget-result": 40, "unpriced-event": 9}, 0.1),  # an event without a price adds 0
        (0.1, None, 0.5),  # no counts recorded: not settled
    ],
)
def test_a_charge_is_settled_only_when_it_covers_its_counts(ledger, charged, counts, mtd):
    ledger.append(_priced("f1"))
    ledger.append(_finished("f1", charged=charged, counts=counts))
    assert ledger.month_to_date(NOW) == pytest.approx(mtd)


def test_unreadable_counts_are_not_recorded_so_the_run_counts_at_cap(
    plan, profile, lock, harness, api, ledger, stub_api
):
    _wire(stub_api)
    _replies(stub_api, _charged(0.08, {"widget-result": "5"}))
    res = _go(plan, profile, lock, harness, api, ledger)
    fin = [e for e in ledger.entries() if e["event"] == "finished"][0]
    assert "charged_event_counts" not in fin and res.unsettled is True
    assert len(stub_api.calls("GET", RUN_PATH)) == 1 + 1 + 3
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)


def test_started_line_records_the_projection_prices(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api)
    res = _go(plan, profile, lock, harness, api, ledger)
    for kind in ("starting", "started"):
        line = [e for e in ledger.entries() if e["event"] == kind][0]
        assert line["start_fee_usd"] == lock.start_fee_usd and line["event_prices"] == lock.events
    assert res.unsettled is False


def test_post_terminal_poll_catches_a_nonzero_preliminary_figure(
    plan, profile, lock, harness, api, ledger, stub_api
):
    _wire(stub_api)
    low = _charged(0.03, {"widget-result": 40})
    _replies(stub_api, low, low, _charged(0.08005, {"widget-result": 40}))
    res = _go(plan, profile, lock, harness, api, ledger)
    assert res.charged_usd == pytest.approx(0.08005) and res.unsettled is False
    assert ledger.month_to_date(NOW) == pytest.approx(0.08005)


def test_reuse_reports_unsettled(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api)
    _replies(stub_api, _charged(0, {"widget-result": 10}))
    assert _go(plan, profile, lock, harness, api, ledger).unsettled is True
    again = _go(plan, profile, lock, harness, api, ledger)
    assert again.reused and again.unsettled is True


def test_mtd_keeps_the_highest_settled_charge(ledger):
    # I2: two reconciles race; the one that read earlier lands last with a lower figure
    ledger.append(_priced("m1"))
    ledger.append(_finished("m1", charged=0.0, counts={"widget-result": 10}))
    settled = {"event": "settled", "ts": "2026-12-03T00:00:00Z", "run_id": "m1",
               "charged_event_counts": {"widget-result": 10}, "confirmed": True}  # fmt: skip
    assert ledger.settle({**settled, "charged_usd": 0.30})
    assert not ledger.settle({**settled, "charged_usd": 0.10})  # stale and lower: not appended
    assert [e["charged_usd"] for e in ledger.entries() if e["event"] == "settled"] == [0.30]
    assert ledger.month_to_date(NOW) == pytest.approx(0.30)
    ledger.append({**settled, "charged_usd": 0.10})  # had it landed anyway, the max still wins
    assert ledger.month_to_date(NOW) == pytest.approx(0.30)


def test_reconcile_marks_a_live_run_that_is_running_again(ledger, api, stub_api):
    # M2: a closed run the API shows as not terminal (e.g. resurrected) counts at its cap again
    ledger.append(_priced(RUN_ID))
    ledger.append(_finished(RUN_ID, charged=0.1, counts={"widget-result": 10}))
    _replies(stub_api, _run_body("RUNNING", 0.1))
    _closed, rep = _reconcile_all(ledger, api)
    settled = [e for e in ledger.entries() if e["event"] == "settled"]
    assert len(settled) == 1 and settled[0]["charged_usd"] is None
    assert rep.settled == 1 and rep.unsettled == 1
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)
    _closed, rep = _reconcile_all(ledger, api)
    assert rep.settled == 0 and len([e for e in ledger.entries() if e["event"] == "settled"]) == 1


def test_legacy_zero_finished_counts_cap_until_settled(ledger, api, stub_api):
    # (e) a line written before counts were recorded: its charge is not trusted
    ledger.append(_started(RUN_ID, ts="2026-12-02T00:00:00Z"))
    ledger.append(_finished(RUN_ID, charged=0.0, counts=None))
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)
    assert ledger.spend("2026-12") == {"widget-finder": pytest.approx(0.5)}
    _replies(stub_api, _charged(0.03, {"widget-result": 3}))
    _closed, rep = _reconcile_all(ledger, api)
    assert (rep.checked, rep.settled, rep.unsettled) == (1, 1, 0)
    assert ledger.month_to_date(NOW) == pytest.approx(0.03)
    assert ledger.months()["2026-12"] == pytest.approx(0.03)
    assert ledger.spend("2026-12") == {"widget-finder": pytest.approx(0.03)}


def test_settled_line_obeys_the_unsettled_rule(ledger):
    ledger.append(_started("u1"))
    ledger.append(_finished("u1", charged=0.2))
    ledger.append(
        {"event": "settled", "ts": "2026-12-03T00:00:00Z", "run_id": "u1", "charged_usd": 0.0,
         "charged_event_counts": {"widget-result": 4}, "confirmed": True}
    )  # fmt: skip
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)  # latest line wins, and it is unsettled
    ledger.append(
        {"event": "settled", "ts": "2026-12-04T00:00:00Z", "run_id": "u1", "charged_usd": 0.04,
         "charged_event_counts": {"widget-result": 4}, "confirmed": True}
    )  # fmt: skip
    assert ledger.month_to_date(NOW) == pytest.approx(0.2)  # settled again: the highest settled charge
    ledger.append(
        {"event": "settled", "ts": "2026-12-05T00:00:00Z", "run_id": "u1", "charged_usd": 0.04,
         "charged_event_counts": {"widget-result": 4}, "confirmed": False}
    )  # fmt: skip
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)  # an unconfirmed latest line: the cap again


def test_settled_without_a_started_line_is_corruption(ledger):
    ledger.append(
        {"event": "settled", "ts": "2026-12-03T00:00:00Z", "run_id": "ghost", "charged_usd": 0.1,
         "charged_event_counts": {}}
    )  # fmt: skip
    with pytest.raises(HarnessError) as e:
        ledger.month_to_date(NOW)
    assert e.value.code == EXIT_FAILURE and "line 1" in e.value.msg


def test_reconcile_reads_only_this_months_finished_runs(ledger, api, stub_api):
    ledger.append(_started("prev1", ts="2026-11-20T00:00:00Z"))
    ledger.append(_finished("prev1", charged=0.0))  # unsettled, but last month: not re-read
    ledger.append(_started(RUN_ID, ts="2026-12-02T00:00:00Z"))
    ledger.append(_finished(RUN_ID, charged=0.1))
    _replies(stub_api, _charged(0.1, {"widget-result": 5}))
    _closed, rep = _reconcile_all(ledger, api)
    assert not stub_api.calls("GET", "/actor-runs/prev1")
    assert rep.checked == 1 and rep.settled == 1  # counts were missing on the old line: now recorded
    _closed, rep = _reconcile_all(ledger, api)
    assert rep.settled == 0


def test_reconcile_records_a_changed_live_charge(ledger, api, stub_api):
    ledger.append(_started(RUN_ID, ts="2026-12-02T00:00:00Z"))
    ledger.append({**_finished(RUN_ID, charged=0.05), "charged_event_counts": {"widget-result": 5}})
    _replies(stub_api, _charged(0.06, {"widget-result": 6}))
    _closed, rep = _reconcile_all(ledger, api)
    assert rep.settled == 1 and ledger.month_to_date(NOW) == pytest.approx(0.06)


def test_reconcile_still_unsettled_is_counted(ledger, api, stub_api):
    ledger.append(_started(RUN_ID, ts="2026-12-02T00:00:00Z"))
    ledger.append({**_finished(RUN_ID, charged=0.0), "charged_event_counts": {"widget-result": 5}})
    _replies(stub_api, _charged(0, {"widget-result": 5}))
    _closed, rep = _reconcile_all(ledger, api)
    assert (rep.checked, rep.settled, rep.unsettled) == (1, 0, 1)
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)


def test_reconcile_skips_a_run_that_is_gone(ledger, api, stub_api):
    # the stub answers 404 for an unregistered run: that run keeps its line, the others still settle
    ledger.append(_started("goneRun1", ts="2026-12-02T00:00:00Z"))
    ledger.append(_finished("goneRun1", charged=0.0))
    ledger.append(_started(RUN_ID, ts="2026-12-03T00:00:00Z"))
    ledger.append(_finished(RUN_ID, charged=0.0))
    _replies(stub_api, _charged(0.02, {"widget-result": 2}))
    _closed, rep = _reconcile_all(ledger, api)
    assert (rep.checked, rep.settled, rep.unsettled) == (2, 1, 1)
    assert ledger.month_to_date(NOW) == pytest.approx(0.5 + 0.02)


def test_reconcile_surfaces_an_auth_failure(ledger, api, stub_api):
    ledger.append(_started(RUN_ID, ts="2026-12-02T00:00:00Z"))
    ledger.append(_finished(RUN_ID, charged=0.0))
    stub_api.register("GET", RUN_PATH, {"error": {"type": "token-not-valid"}}, status=401)
    with pytest.raises(HarnessError) as e:
        settle_month(ledger, api, now=lambda: NOW)
    assert e.value.status == 401


def test_reconcile_ignores_a_live_run_without_a_charge_figure(ledger, api, stub_api):
    ledger.append(_started(RUN_ID, ts="2026-12-02T00:00:00Z"))
    ledger.append({**_finished(RUN_ID, charged=0.05), "charged_event_counts": {"widget-result": 5}})
    _replies(stub_api, _charged(None, {"widget-result": 5}))
    _closed, rep = _reconcile_all(ledger, api)
    assert rep.settled == 0 and ledger.month_to_date(NOW) == pytest.approx(0.05)


def test_monthly_check_counts_an_unsettled_run_at_its_cap(
    plan, profile, lock, harness, api, ledger, stub_api
):
    # (f) $4.50 settled + one run that says $0 with 1 charged event. At $0 the month has $0.50 left,
    # exactly this plan's cap; at its $0.50 cap the month is full, so the run is refused, unpaid
    _wire(stub_api)
    ledger.append(_started("paid"))
    ledger.append({**_finished("paid", charged=4.5), "charged_event_counts": {"widget-result": 9}})
    ledger.append(_started("u1"))
    ledger.append({**_finished("u1", charged=0.0), "charged_event_counts": {"widget-result": 1}})
    assert plan.cap_usd == pytest.approx(0.5) and harness.monthly_usd == pytest.approx(5.0)
    assert ledger.month_to_date(NOW) == pytest.approx(5.0)
    with pytest.raises(HarnessError) as e:
        _go(plan, profile, lock, harness, api, ledger)
    assert e.value.code == EXIT_COST
    assert not stub_api.calls("POST", POST)


def test_cli_reconcile_reports_settle_counts(consumer, ledger, stub_api, monkeypatch, capsys):
    monkeypatch.setattr("nix_apify.cli.utc_now", lambda: NOW)
    monkeypatch.setattr("nix_apify.runner.SETTLE_S", 0.0)  # the moved figure's re-read: no real wait
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    ledger.append(_started(RUN_ID, ts="2026-12-02T00:00:00Z"))
    ledger.append({**_finished(RUN_ID, charged=0.0), "charged_event_counts": {"widget-result": 5}})
    _replies(stub_api, _charged(0.05, {"widget-result": 5}))
    assert cli.main(["--harness", str(consumer), "ledger", "reconcile", "--json"]) == 0
    out = capsys.readouterr().out
    summary = json.loads(out)
    assert len(out.encode()) <= 1024
    assert (summary["checked"], summary["settled"], summary["unsettled"]) == (1, 1, 0)
    assert summary["months"]["2026-12"] == pytest.approx(0.05)
    assert cli.main(["--harness", str(consumer), "ledger", "reconcile"]) == 0
    assert "checked: 1, settled: 0, still unsettled: 0" in capsys.readouterr().out


# --- round 2: the hold misconfig refuses before paying; summaries flag an unsettled charge ---------
def _online(monkeypatch, stub_api):
    monkeypatch.setattr("nix_apify.runner.SETTLE_S", 0.0)
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)


def _hold(consumer, fields):
    consumer.write_text(
        consumer.read_text() + f'\n[filter]\nrequire_any = {json.dumps(fields)}\nrequire_rule = "H-META"\n'
    )


@pytest.mark.parametrize("command", ["refresh", "plan"])
def test_hold_field_outside_the_map_refuses_before_any_request(
    command, consumer, harness, stub_api, monkeypatch, capsys
):
    _online(monkeypatch, stub_api)
    _wire(stub_api)
    _hold(consumer, ["weight_g", "colour"])
    assert cli.main(["--harness", str(consumer), command, "widget-finder", "--in", "limit=10"]) == EXIT_USAGE
    assert "colour" in capsys.readouterr().err
    assert stub_api.requests == []
    assert not (harness.state_root() / "ledger.jsonl").exists()
    assert not list(harness.state_root().rglob("*.json"))  # no plan file


def test_run_refuses_a_stored_plan_whose_hold_broke(consumer, harness, stub_api, monkeypatch, capsys):
    _online(monkeypatch, stub_api)
    _wire(stub_api)
    assert cli.main(["--harness", str(consumer), "plan", "widget-finder", "--in", "limit=10", "--json"]) == 0
    plan_hash = json.loads(capsys.readouterr().out)["plan_hash"]
    _hold(consumer, ["colour"])
    assert cli.main(["--harness", str(consumer), "run", "--plan-hash", plan_hash]) == EXIT_USAGE
    assert stub_api.requests == [] and not (harness.state_root() / "ledger.jsonl").exists()


def test_hold_inside_the_map_lets_refresh_run(consumer, stub_api, monkeypatch, capsys):
    _online(monkeypatch, stub_api)
    _wire(stub_api)
    _hold(consumer, ["weight_g", "made_at"])
    assert cli.main(["--harness", str(consumer), "refresh", "widget-finder", "--in", "limit=10"]) == 0


def _plan_hash(consumer, capsys):
    assert cli.main(["--harness", str(consumer), "plan", "widget-finder", "--in", "limit=10", "--json"]) == 0
    return json.loads(capsys.readouterr().out)["plan_hash"]


def test_summaries_flag_an_unsettled_charge(consumer, stub_api, monkeypatch, capsys):
    _online(monkeypatch, stub_api)
    _wire(stub_api)
    _replies(stub_api, _charged(0, {"widget-result": 10}))
    h = ["--harness", str(consumer)]
    plan_hash = _plan_hash(consumer, capsys)
    assert cli.main([*h, "run", "--plan-hash", plan_hash]) == 0
    assert "charged_usd: unsettled (counted at cap 0.50000)" in capsys.readouterr().out
    assert cli.main([*h, "run", "--plan-hash", plan_hash, "--json"]) == 0  # the reuse reports it too
    summary = json.loads(capsys.readouterr().out)
    assert summary["charged_usd"] is None and summary["unsettled"] is True
    assert cli.main([*h, "fetch", RUN_ID]) == 0
    assert "charged_usd: unsettled (counted at cap 0.50000)" in capsys.readouterr().out
    assert cli.main([*h, "fetch", RUN_ID, "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["charged_usd"] is None and summary["unsettled"] is True
    assert cli.main([*h, "refresh", "widget-finder", "--in", "limit=10"]) == 0
    assert "charged: unsettled (counted at cap 0.50000)" in capsys.readouterr().out
    assert cli.main([*h, "refresh", "widget-finder", "--in", "limit=10", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["charged_usd"] is None and summary["unsettled"] is True


def test_summaries_show_a_settled_charge(consumer, stub_api, monkeypatch, capsys):
    _online(monkeypatch, stub_api)
    _wire(stub_api, usage=0.02)
    h = ["--harness", str(consumer)]
    plan_hash = _plan_hash(consumer, capsys)
    assert cli.main([*h, "run", "--plan-hash", plan_hash, "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["charged_usd"] == pytest.approx(0.02) and summary["unsettled"] is False
    assert cli.main([*h, "fetch", RUN_ID, "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["charged_usd"] == pytest.approx(0.02) and summary["unsettled"] is False
    assert cli.main([*h, "refresh", "widget-finder", "--in", "limit=10"]) == 0
    assert "unsettled" not in capsys.readouterr().out


# --- B2: a charge is settled only when two terminal reads agree and Apify has accounted every charge --
LATER = datetime(2026, 12, 11, 12, 5, tzinfo=UTC)  # a reconcile minutes after the run


def _usage(usage, counts=None, accounted=None):
    """A terminal run read: usageTotalUsd, chargedEventCounts and (when given) accountedChargedEventCounts."""
    body = _charged(usage, {"widget-result": 5} if counts is None else counts)
    if accounted is not None:
        body["data"]["accountedChargedEventCounts"] = accounted
    return body


def _charge_lines(ledger):
    return [e for e in ledger.entries() if e["event"] in ("finished", "settled")]


def test_two_reads_that_disagree_leave_the_run_unsettled(plan, profile, lock, harness, api, ledger, stub_api):
    # the consumer's case: $0.011 covers its counts, so the old rule settled it; Apify then settled at $0.014
    _wire(stub_api)
    _replies(stub_api, _usage(0.011), _usage(0.014))
    res = _go(plan, profile, lock, harness, api, ledger, settle_polls=0)
    assert res.unsettled is True
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)  # the cap, never $0.011 or $0.014
    assert _charge_lines(ledger)[-1]["confirmed"] is False
    # reconcile minutes later reads $0.014 again: two reads agree, apart by more than the settle delay
    _closed, rep = _reconcile_all(ledger, api, now=lambda: LATER)
    assert (rep.checked, rep.settled, rep.unsettled) == (1, 1, 0)
    last = _charge_lines(ledger)[-1]
    assert last["event"] == "settled" and last["confirmed"] is True
    assert last["charged_usd"] == pytest.approx(0.014)
    assert ledger.month_to_date(LATER) == pytest.approx(0.014)


def test_a_figure_that_keeps_moving_through_every_poll_is_settled_by_reconcile(
    plan, profile, lock, harness, api, ledger, stub_api
):
    _wire(stub_api)
    _replies(stub_api, *[_usage(x) for x in (0.011, 0.012, 0.013, 0.0135, 0.0138)])
    res = _go(plan, profile, lock, harness, api, ledger)
    assert res.unsettled is True and len(stub_api.calls("GET", RUN_PATH)) == 1 + 1 + 3
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)
    # one reconcile: the live figure moved ($0.014), so it re-reads once after the delay and both agree
    _replies(stub_api, _usage(0.014))
    slept = []
    _closed, rep = _reconcile_all(ledger, api, now=lambda: LATER, sleep=slept.append, settle_s=10)
    assert rep.unsettled == 0 and 10 in slept
    assert _charge_lines(ledger)[-1]["charged_usd"] == pytest.approx(0.014)
    assert ledger.month_to_date(LATER) == pytest.approx(0.014)


def test_agreeing_reads_are_not_enough_while_apify_has_not_accounted_every_charge(
    plan, profile, lock, harness, api, ledger, stub_api
):
    # every in-run read says $0.011, but only 4 of the 5 charged events are accounted for billing yet
    _wire(stub_api)
    _replies(stub_api, _usage(0.011, accounted={"widget-result": 4}))
    res = _go(plan, profile, lock, harness, api, ledger)
    assert res.unsettled is True
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)
    # the last charge is accounted and the total lands at $0.014: one reconcile confirms it
    _replies(stub_api, _usage(0.014, accounted={"widget-result": 5}))
    _closed, rep = _reconcile_all(ledger, api, now=lambda: LATER)
    assert rep.unsettled == 0
    assert ledger.month_to_date(LATER) == pytest.approx(0.014)


def test_an_event_missing_from_the_accounted_map_counts_as_unaccounted(
    plan, profile, lock, harness, api, ledger, stub_api
):
    _wire(stub_api)
    counts = {"widget-result": 5, "widget-detail": 1}
    _replies(stub_api, _usage(0.02, counts=counts, accounted={"widget-result": 5}))
    assert _go(plan, profile, lock, harness, api, ledger).unsettled is True


def test_agreeing_accounted_reads_settle_inside_the_run(plan, profile, lock, harness, api, ledger, stub_api):
    _wire(stub_api)
    _replies(stub_api, _usage(0.011, accounted={"widget-result": 5}))
    res = _go(plan, profile, lock, harness, api, ledger)
    assert res.unsettled is False and res.charged_usd == pytest.approx(0.011)
    assert _charge_lines(ledger)[-1]["confirmed"] is True
    # nothing changed live: reconcile appends nothing and never downgrades the confirmed line
    n = len(ledger.entries())
    _closed, rep = _reconcile_all(ledger, api, now=lambda: LATER)
    assert len(ledger.entries()) == n and rep.unsettled == 0


def test_reconcile_needs_a_second_read_for_a_line_written_moments_ago(ledger, api, stub_api):
    ledger.append(_priced(RUN_ID, ts="2026-12-11T11:59:00Z"))
    ledger.append(
        {**_finished(RUN_ID, charged=0.011, ts="2026-12-11T12:00:00Z", counts={"widget-result": 5}),
         "confirmed": False}
    )  # fmt: skip
    _replies(stub_api, _usage(0.011), _usage(0.014))  # same figure now, moved by the re-read
    _closed, rep = _reconcile_all(ledger, api, now=lambda: NOW)
    assert rep.unsettled == 1 and ledger.month_to_date(NOW) == pytest.approx(0.5)
    assert _charge_lines(ledger)[-1]["charged_usd"] == pytest.approx(0.014)


def test_a_legacy_line_counts_at_its_cap_until_reconcile_confirms_the_real_charge(ledger, api, stub_api):
    # the run that exposed this: a line written by the old rule, settled at $0.011; the true charge is $0.014
    ledger.append(_priced(RUN_ID, ts="2026-12-11T11:00:00Z"))
    ledger.append(_finished(RUN_ID, charged=0.011, ts="2026-12-11T11:01:00Z", counts={"widget-result": 5},
                            confirmed=None))  # fmt: skip
    assert "confirmed" not in _charge_lines(ledger)[-1]
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)  # no longer trusted at $0.011
    _replies(stub_api, _usage(0.014))
    _closed, rep = _reconcile_all(ledger, api, now=lambda: LATER)
    assert (rep.checked, rep.settled, rep.unsettled) == (1, 1, 0)
    last = _charge_lines(ledger)[-1]
    assert last["confirmed"] is True and last["charged_usd"] == pytest.approx(0.014)
    assert ledger.month_to_date(LATER) == pytest.approx(0.014)


def test_a_legacy_line_whose_live_charge_agrees_is_confirmed_by_reconcile(ledger, api, stub_api):
    ledger.append(_priced(RUN_ID, ts="2026-12-11T11:00:00Z"))
    ledger.append(_finished(RUN_ID, charged=0.014, ts="2026-12-11T11:01:00Z", counts={"widget-result": 5},
                            confirmed=None))  # fmt: skip
    _replies(stub_api, _usage(0.014))
    _closed, rep = _reconcile_all(ledger, api, now=lambda: LATER)
    assert rep.settled == 1 and ledger.month_to_date(LATER) == pytest.approx(0.014)


# --- a run that charged nothing settles at $0 -------------------------------------------------
def _absent(usage, status="FAILED"):
    """A terminal read without chargedEventCounts at all (the key is missing)."""
    body = _run_body(status, usage)
    del body["data"]["chargedEventCounts"]
    return body


@pytest.mark.parametrize(
    ("counts", "confirmed", "mtd"),
    [
        ({}, True, 0.0),  # charged nothing, two agreeing reads: settled at $0
        ({"apify-actor-start": 0, "widget-result": 0}, True, 0.0),  # all-zero counts are nothing charged
        ({}, False, 0.5),  # the reads did not agree: still at the cap
        ({}, None, 0.5),  # a line from before `confirmed`: at the cap until reconcile confirms it
        ({"apify-actor-start": 1}, True, 0.5),  # the start event was charged: $0 has not landed
        ({"widget-result": 5}, True, 0.5),  # a priced event was charged: $0 has not landed
        ({"unpriced-event": 2}, True, 0.5),  # an event the lock does not price: $0 has not landed
        (None, True, 0.5),  # no counts recorded (absent at a charge, or unreadable): at the cap
    ],
)
def test_a_run_that_charged_nothing_settles_at_zero_only_when_confirmed(ledger, counts, confirmed, mtd):
    ledger.append(_priced("c0"))
    ledger.append(_finished("c0", charged=0.0, counts=counts, confirmed=confirmed))
    assert ledger.month_to_date(NOW) == pytest.approx(mtd)


@pytest.mark.parametrize("tier", ["FLAT", "MAX"])
def test_nothing_charged_settles_at_zero_under_every_tier(ledger, tier):
    ledger.append(_priced("c1", price_tier=tier))
    ledger.append(_finished("c1", charged=0.0, counts={}))
    assert ledger.month_to_date(NOW) == pytest.approx(0.0)


def test_nothing_charged_below_the_start_fee_stays_unsettled(ledger):
    # a figure above $0 with no charged event is not "nothing charged": the start-fee floor still applies
    ledger.append(_priced("c2"))
    ledger.append(_finished("c2", charged=0.00001, counts={}))
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)


def test_a_line_without_prices_still_needs_a_nonzero_charge(ledger):
    ledger.append(_started("c3"))  # legacy: no prices, no lock to read
    ledger.append(_finished("c3", charged=0.0, counts={}))
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)


@pytest.mark.parametrize("absent", ["missing", "null"])
def test_a_failed_run_with_no_counts_and_no_charge_settles_at_zero(
    plan, profile, lock, harness, api, ledger, stub_api, absent
):
    _wire(stub_api)
    body = _absent(0)
    if absent == "null":
        body["data"]["chargedEventCounts"] = None
    _replies(stub_api, body)
    with pytest.raises(HarnessError):
        _go(plan, profile, lock, harness, api, ledger)
    fin = _charge_lines(ledger)[-1]
    assert fin["charged_usd"] == 0 and fin["charged_event_counts"] == {} and fin["confirmed"] is True
    assert ledger.month_to_date(NOW) == pytest.approx(0.0)


def test_absent_counts_with_a_charge_are_still_not_recorded(
    plan, profile, lock, harness, api, ledger, stub_api
):
    _wire(stub_api)
    _replies(stub_api, _absent(0.02, status="SUCCEEDED"))
    res = _go(plan, profile, lock, harness, api, ledger)
    assert "charged_event_counts" not in _charge_lines(ledger)[-1] and res.unsettled is True
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)


def test_a_zero_run_whose_reads_disagree_stays_at_the_cap(
    plan, profile, lock, harness, api, ledger, stub_api
):
    _wire(stub_api)
    landed = _absent(0.00005)
    landed["data"]["chargedEventCounts"] = {"apify-actor-start": 1}
    _replies(stub_api, _absent(0), landed)
    with pytest.raises(HarnessError):
        _go(plan, profile, lock, harness, api, ledger, settle_polls=0)
    assert _charge_lines(ledger)[-1]["confirmed"] is False
    assert ledger.month_to_date(NOW) == pytest.approx(plan.cap_usd)


def test_reconcile_heals_a_zero_line_written_without_counts(ledger, api, stub_api):
    # a $0 run recorded without counts stayed at its cap for good; reconcile now settles it at $0
    ledger.append(_priced(RUN_ID, ts="2026-12-11T11:00:00Z"))
    ledger.append(_finished(RUN_ID, status="FAILED", charged=0.0, ts="2026-12-11T11:01:00Z", counts=None))
    assert ledger.month_to_date(NOW) == pytest.approx(0.5)
    _replies(stub_api, _absent(0))
    _closed, rep = _reconcile_all(ledger, api, now=lambda: LATER)
    assert (rep.checked, rep.unsettled) == (1, 0)
    assert ledger.month_to_date(NOW) == pytest.approx(0.0)


# --- [budget] weekly_usd: an optional cap per ISO week (UTC), checked beside the monthly one ---------
WEEK_NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)  # Thursday of ISO week 2026-W53


@pytest.fixture
def weekly(tmp_path, example_harness, monkeypatch):
    """The example harness with `weekly_usd = 0.25`, and the same env roots as `harness`."""
    path = tmp_path / "harness-weekly.toml"
    path.write_text(example_harness.read_text().replace("[budget]", "[budget]\nweekly_usd = 0.25"))
    monkeypatch.setenv("EXAMPLE_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    return load_harness(path)


def _quarter(plan):
    return dataclasses.replace(plan, cap_usd=0.25, projected_usd=0.2)


def _weekly_go(plan, profile, lock, harness, api, ledger, now=WEEK_NOW, **kw):
    return _go(plan, profile, lock, harness, api, ledger, now=lambda: now, **kw)


def _spent(run_id, ts, charged=0.25, **kw):
    """A $0.25-cap run started and finished at `ts`."""
    return {**_priced(run_id), "ts": ts, "cap_usd": 0.25}, _finished(run_id, charged=charged, ts=ts, **kw)


def test_weekly_absent_keeps_todays_behaviour(plan, profile, lock, harness, api, ledger, stub_api):
    # no weekly_usd: a week that already holds a $0.25 run still admits a second one, as before
    assert harness.weekly_usd is None
    _wire(stub_api)
    for line in _spent("w0", "2026-12-29T00:00:00Z"):
        ledger.append(line)
    assert ledger.week_to_date(WEEK_NOW) == pytest.approx(0.25)
    _weekly_go(_quarter(plan), profile, lock, harness, api, ledger, fresh=True)
    assert len(stub_api.calls("POST", POST)) == 1


def test_weekly_second_run_same_week_refused_fresh_included(
    plan, profile, lock, weekly, api, ledger, stub_api
):
    _wire(stub_api)
    p = _quarter(plan)
    first = _weekly_go(p, profile, lock, weekly, api, ledger)
    assert not first.reused and len(stub_api.calls("POST", POST)) == 1
    with pytest.raises(HarnessError) as e:
        _weekly_go(p, profile, lock, weekly, api, ledger, fresh=True)
    assert e.value.code == EXIT_COST and "weekly cap $0.25" in e.value.msg
    assert len(stub_api.calls("POST", POST)) == 1  # no second start request


def test_weekly_free_reuse_is_never_refused(plan, profile, lock, weekly, api, ledger, stub_api):
    _wire(stub_api)
    p = _quarter(plan)
    _weekly_go(p, profile, lock, weekly, api, ledger)
    again = _weekly_go(p, profile, lock, weekly, api, ledger)  # same plan, no --fresh: reuse, $0
    assert again.reused and len(stub_api.calls("POST", POST)) == 1


def test_weekly_refuses_a_different_plan(plan, profile, lock, weekly, api, ledger, stub_api):
    _wire(stub_api)
    _weekly_go(_quarter(plan), profile, lock, weekly, api, ledger)
    other = _quarter(make_plan(profile, lock, {"query": "sprockets", "limit": "10"}, KNOBS))
    assert other.plan_hash != plan.plan_hash
    with pytest.raises(HarnessError) as e:
        _weekly_go(other, profile, lock, weekly, api, ledger)
    assert e.value.code == EXIT_COST and "weekly" in e.value.msg
    assert len(stub_api.calls("POST", POST)) == 1


@pytest.mark.parametrize(
    ("spent_ts", "now", "same_week"),
    [
        ("2026-12-27T23:59:59Z", datetime(2026, 12, 28, 0, 0, tzinfo=UTC), False),  # Sun W52 -> Mon W53
        ("2026-12-28T00:00:00Z", datetime(2026, 12, 28, 0, 0, 1, tzinfo=UTC), True),  # Mon W53, same week
        ("2026-12-31T23:59:59Z", datetime(2027, 1, 1, 0, 0, tzinfo=UTC), True),  # year end inside 2026-W53
        ("2027-01-03T23:59:59Z", datetime(2027, 1, 4, 0, 0, tzinfo=UTC), False),  # Sun 2026-W53 -> 2027-W01
    ],
)
def test_weekly_boundary_is_iso_week_utc(spent_ts, now, same_week, ledger):
    for line in _spent("w1", spent_ts):
        ledger.append(line)
    assert ledger.week_to_date(now) == pytest.approx(0.25 if same_week else 0.0)


def test_weekly_admits_monday_after_a_full_sunday(plan, profile, lock, weekly, api, ledger, stub_api):
    _wire(stub_api)
    for line in _spent("sun", "2027-01-03T23:59:59Z"):
        ledger.append(line)
    monday = datetime(2027, 1, 4, 0, 0, tzinfo=UTC)
    _weekly_go(_quarter(plan), profile, lock, weekly, api, ledger, now=monday)
    assert len(stub_api.calls("POST", POST)) == 1


def test_weekly_counts_a_failed_unsettled_run_at_its_cap(plan, profile, lock, weekly, api, ledger, stub_api):
    # FAILED, $0 reported with 1 charged event: unsettled, so it counts at its $0.25 cap; the week is full
    _wire(stub_api)
    for line in _spent(
        "f1", "2026-12-29T00:00:00Z", charged=0.0, status="FAILED", counts={"widget-result": 1}
    ):
        ledger.append(line)
    assert ledger.week_to_date(WEEK_NOW) == pytest.approx(0.25)
    with pytest.raises(HarnessError) as e:
        _weekly_go(_quarter(plan), profile, lock, weekly, api, ledger)
    assert e.value.code == EXIT_COST and "weekly" in e.value.msg
    assert not stub_api.calls("POST", POST)


def test_weekly_confirmed_zero_failure_admits_a_retry(plan, profile, lock, weekly, api, ledger, stub_api):
    _wire(stub_api)
    for line in _spent("f0", "2026-12-29T00:00:00Z", charged=0.0, status="FAILED"):  # confirmed at $0
        ledger.append(line)
    assert ledger.week_to_date(WEEK_NOW) == pytest.approx(0.0)
    _weekly_go(_quarter(plan), profile, lock, weekly, api, ledger)
    assert len(stub_api.calls("POST", POST)) == 1


def test_weekly_check_counts_reserve_usd(plan, profile, lock, weekly, api, ledger, stub_api):
    # $0.20 cap + $0.10 reserved > $0.25 a week, though the month has room: refused before any request
    _wire(stub_api)
    p = dataclasses.replace(plan, cap_usd=0.2, projected_usd=0.1)
    with pytest.raises(HarnessError) as e:
        _weekly_go(p, profile, lock, weekly, api, ledger, reserve_usd=0.1)
    assert e.value.code == EXIT_COST and "weekly" in e.value.msg and "reserved" in e.value.msg
    assert not stub_api.calls("POST", POST)
