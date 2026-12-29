"""Compute-capped runs of the operator's OWN Actors (Plan 2 Task 1, R-P2-1, R-P2-2)."""

import copy
import dataclasses
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from stub_api import fixture

from nix_apify import cli, compute
from nix_apify.api import ApifyApi
from nix_apify.config import load_harness
from nix_apify.errors import EXIT_COST, EXIT_DRIFT, EXIT_PRICING, EXIT_USAGE, HarnessError
from nix_apify.ledger import COMPUTE_FIELDS, Ledger, charge_unsettled
from nix_apify.plan import make_plan
from nix_apify.pricing import COMPUTE
from nix_apify.profile import load_lock, load_profile, validate_against_lock
from nix_apify.profile_add import add, check
from nix_apify.runner import revalidate_plan, run, settle_month

FIX = Path(__file__).parent / "fixtures" / "profiles"
EXAMPLE = Path(__file__).parent.parent / "examples" / "example_consumer"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
NAME = "example-owner/own-widget"
ACTOR_PATH = "/acts/example-owner~own-widget"
POST_PATH = "/acts/OwnWdgAct0000001/runs"
BUILD_PATH = "/actor-builds/OwnWdgBuild00001"
ME = "wdgUser00000001"
RUN_ID = "ownRun000000001"
KNOBS = ["query", "limit", "urls"]


def _harness_text(cu: float | None = 0.4) -> str:
    budget = "monthly_usd = 5.0\n" + ("" if cu is None else f"compute_unit_usd = {cu}\n")
    return (
        '[consumer]\ncli = "widgets"\nenv_prefix = "EXAMPLE"\ndata_env = "EXAMPLE_DATA"\n'
        f'state_env = "EXAMPLE_STATE"\n\n[budget]\n{budget}\n[input]\nknobs = ["query", "limit", "urls"]\n'
    )


def _harness(tmp_path, monkeypatch, cu: float | None = 0.4):
    monkeypatch.setenv("EXAMPLE_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    path = tmp_path / "harness.toml"
    path.write_text(_harness_text(cu))
    return load_harness(path)


def _live(user_id=ME, model=None, actor_id="OwnWdgAct0000001"):
    infos = [] if model is None else [{"pricingModel": model, "startedAt": "2026-01-01T00:00:00.000Z"}]
    return {
        "data": {
            "id": actor_id,
            "userId": user_id,
            "name": "own-widget",
            "username": "example-owner",
            "defaultRunOptions": {"build": "latest", "timeoutSecs": 3600, "memoryMbytes": 1024},
            "taggedBuilds": {"latest": {"buildId": "OwnWdgBuild00001", "buildNumber": "0.1.4"}},
            "pricingInfos": infos,
        }
    }


def _run_body(status="SUCCEEDED", usage=0.0):
    return {
        "data": {
            "id": RUN_ID,
            "actId": "OwnWdgAct0000001",
            "buildNumber": "0.1.4",
            "startedAt": "2026-12-11T12:00:01.000Z",
            "finishedAt": "2026-12-11T12:01:00.000Z" if status != "READY" else None,
            "status": status,
            "defaultDatasetId": "ownDataset00001",
            "usageTotalUsd": usage,
        }
    }


def _me(user_id=ME):
    body = fixture("users_me.json")  # the stub's synthetic token user
    body["data"]["id"] = user_id
    return body


def _wire(stub, me=ME, live=None, usage=0.0, post_status=201):
    stub.register("GET", ACTOR_PATH, live or _live())
    stub.register("GET", "/users/me", _me(me))
    stub.register("POST", POST_PATH, _run_body("READY", None), status=post_status)
    stub.register("GET", f"/actor-runs/{RUN_ID}", _run_body("SUCCEEDED", usage))


@pytest.fixture
def profile():
    return load_profile(FIX / "own-widget.toml")


@pytest.fixture
def lock():
    return load_lock(FIX / "own-widget.lock.json")


@pytest.fixture
def plan(profile, lock):
    return make_plan(profile, lock, {}, KNOBS)


@pytest.fixture
def api(stub_api):
    return ApifyApi("tok-test", stub_api.base, sleep=lambda s: None)


def _ledger(harness):
    harness.state_root().mkdir(parents=True, exist_ok=True)
    return Ledger(harness.state_root() / "ledger.jsonl")


def _run(plan, profile, lock, harness, api, ledger, **kw):
    return run(
        plan, profile, lock, harness, api, ledger, now=lambda: NOW, sleep=lambda s: None, settle_s=0, **kw
    )


# --- projection ------------------------------------------------------------------------------
def test_compute_projection():
    assert compute.projected_max(1024, 600, 0.4) == 0.06667
    assert compute.projected_max(128, 1, 0.4) == 0.00002  # 0.0000138.. rounds UP, never to 0
    assert compute.projected_max(4096, 3600, 0.25) == 1.0


def test_memory_sizes_have_one_source():
    from nix_apify.config import schema_path

    schema = json.loads(schema_path("actor-profile.v1.json").read_text())
    assert tuple(schema["properties"]["cost"]["properties"]["memory_mbytes"]["enum"]) == compute.MEMORY_MBYTES

    # every schema that declares memory_mbytes (not a $ref to one) pins the same enum (fleet d4-045)
    def declared(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "memory_mbytes" and isinstance(value, dict) and "$ref" not in value:
                    yield value
                yield from declared(value)
        elif isinstance(node, list):
            for item in node:
                yield from declared(item)

    for name in ("actor-profile.v1.json", "profiles.v1.json", "ledger-entry.v1.json"):
        found = list(declared(json.loads(schema_path(name).read_text())))
        assert found, name
        for decl in found:
            assert tuple(decl.get("enum", ())) == compute.MEMORY_MBYTES, name


def test_compute_profile_and_plan(profile, lock, plan):
    assert profile.mode == "compute" and profile.memory_mbytes == 1024 and profile.timeout_secs == 600
    assert profile.per_item_events == []
    assert lock.pricing_model == COMPUTE and lock.compute_unit_usd == 0.4 and lock.owner_user_id == ME
    assert plan.projected_usd == 0.06667 and plan.cap_usd == 0.10
    assert (plan.memory_mbytes, plan.timeout_secs) == (1024, 600)
    assert plan.input == {"startUrls": ["https://example.invalid/widgets"]}  # no limit is required


def test_compute_over_cap_exit_3(profile, lock):
    tight = dataclasses.replace(profile, cap_usd_per_run=0.05)
    with pytest.raises(HarnessError) as e:
        make_plan(tight, lock, {}, KNOBS)
    assert e.value.code == EXIT_COST


PPE_PLAN_KEYS = {"slug", "input", "canonical", "plan_hash", "limit", "projected_usd", "cap_usd"}


def test_ppe_plan_file_bytes_unchanged_and_compute_round_trips(plan, tmp_path):
    from nix_apify.plan import load_plan, write_plan

    ppe = make_plan(
        load_profile(FIX / "widget-finder.toml"),
        load_lock(FIX / "widget-finder.lock.json"),
        {"limit": "10"},
        KNOBS,
    )
    raw = json.loads(write_plan(tmp_path, ppe).read_text())
    assert set(raw) == PPE_PLAN_KEYS  # no null compute fields in a PPE plan file (M2)
    assert load_plan(tmp_path, ppe.plan_hash) == ppe
    raw = json.loads(write_plan(tmp_path, plan).read_text())
    assert (raw["memory_mbytes"], raw["timeout_secs"]) == (1024, 600)
    assert load_plan(tmp_path, plan.plan_hash) == plan


def test_unknown_pricing_model_message(lock):
    from nix_apify.profile import check_pricing_model

    with pytest.raises(HarnessError) as e:
        check_pricing_model("own-widget", dataclasses.replace(lock, pricing_model="FLAT_PRICE_PER_MONTH"))
    assert e.value.code == EXIT_PRICING and "is neither PAY_PER_EVENT nor COMPUTE" in e.value.msg


def test_plan_hash_binds_memory_and_timeout(profile, lock, plan):
    bigger = make_plan(dataclasses.replace(profile, memory_mbytes=2048, cap_usd_per_run=1.0), lock, {}, KNOBS)
    assert bigger.plan_hash != plan.plan_hash
    with pytest.raises(HarnessError) as e:  # a stored plan whose sizing the profile no longer has
        revalidate_plan(plan, dataclasses.replace(profile, timeout_secs=900, cap_usd_per_run=1.0), lock)
    assert e.value.code == EXIT_DRIFT


def test_mode_and_pricing_model_must_agree(profile, lock):
    ppe_lock = load_lock(FIX / "widget-finder.lock.json")
    with pytest.raises(HarnessError) as e:
        validate_against_lock(
            profile, dataclasses.replace(ppe_lock, actor=profile.actor, build_number="0.1.4")
        )
    assert e.value.code == EXIT_USAGE
    ppe = load_profile(FIX / "widget-finder.toml")
    with pytest.raises(HarnessError) as e:
        validate_against_lock(ppe, dataclasses.replace(lock, actor=ppe.actor, build_number=ppe.build))
    assert e.value.code == EXIT_USAGE


@pytest.mark.parametrize(
    "cost, ok",
    [
        ('mode = "compute"\nmemory_mbytes = 1024\ntimeout_secs = 600\ncap_usd_per_run = 0.1', True),
        ('mode = "compute"\ntimeout_secs = 600\ncap_usd_per_run = 0.1', False),  # no memory
        ('mode = "compute"\nmemory_mbytes = 1024\ncap_usd_per_run = 0.1', False),  # no timeout
        ('mode = "compute"\nmemory_mbytes = 1000\ntimeout_secs = 600\ncap_usd_per_run = 0.1', False),
        ('mode = "compute"\nmemory_mbytes = 1024\ntimeout_secs = 0\ncap_usd_per_run = 0.1', False),
        (
            'mode = "compute"\nmemory_mbytes = 1024\ntimeout_secs = 600\ncap_usd_per_run = 0.1\nevents = {a = "a"}',
            False,
        ),
        ('memory_mbytes = 1024\ntimeout_secs = 600\ncap_usd_per_run = 0.1\nevents = {a = "a"}', False),
        ("cap_usd_per_run = 0.1", False),  # ppe (the default) still needs events
    ],
)
def test_profile_schema_by_mode(tmp_path, cost, ok):
    path = tmp_path / "p.toml"
    path.write_text(
        f'actor = "a/b"\nbuild = "1.0"\nrecord = "r"\n\n[cost]\n{cost}\n\n[input.aliases]\n\n[map]\nid = "id"\n'
    )
    if ok:
        assert load_profile(path).mode == "compute"
    else:
        with pytest.raises(HarnessError) as e:
            load_profile(path)
        assert e.value.code == EXIT_USAGE


def test_ppe_profile_still_requires_a_limit_alias(tmp_path):
    path = tmp_path / "p.toml"
    path.write_text(
        'actor = "a/b"\nbuild = "1.0"\nrecord = "r"\n\n[cost]\ncap_usd_per_run = 0.1\nevents = {a = "a"}\n'
        '\n[input.aliases]\nquery = "q"\n\n[map]\nid = "id"\n'
    )
    with pytest.raises(HarnessError) as e:
        load_profile(path)
    assert e.value.code == EXIT_USAGE


def test_compute_lock_needs_cu_price_and_owner(tmp_path):
    raw = json.loads((FIX / "own-widget.lock.json").read_text())
    for field in ("compute_unit_usd", "owner_user_id"):
        bad = {k: v for k, v in raw.items() if k != field}
        path = tmp_path / f"{field}.lock.json"
        path.write_text(json.dumps(bad))
        with pytest.raises(HarnessError) as e:
            load_lock(path)
        assert e.value.code == EXIT_USAGE


# --- the start request -----------------------------------------------------------------------
def test_compute_run_sends_memory_and_timeout(plan, profile, lock, tmp_path, monkeypatch, api, stub_api):
    harness = _harness(tmp_path, monkeypatch)
    ledger = _ledger(harness)
    _wire(stub_api, usage=0.05)
    res = _run(plan, profile, lock, harness, api, ledger)
    assert res.status == "SUCCEEDED"
    (post,) = stub_api.calls("POST", POST_PATH)
    assert post.query == {"build": "0.1.4", "memory": "1024", "timeout": "600"}
    assert "maxTotalChargeUsd" not in post.query
    lines = [json.loads(x) for x in (harness.state_root() / "ledger.jsonl").read_text().splitlines()]
    for line in lines[:2]:
        assert line["event"] in ("starting", "started")
        assert {k: line[k] for k in COMPUTE_FIELDS} == {
            "pricing_model": "COMPUTE",
            "memory_mbytes": 1024,
            "timeout_secs": 600,
            "compute_unit_usd": 0.4,
        }
        assert "event_prices" not in line


def test_start_run_refuses_an_uncapped_request(api, stub_api):
    for kw in ({}, {"memory_mbytes": 1024}, {"timeout_secs": 600}):
        with pytest.raises(HarnessError) as e:
            api.start_run("a~b", {}, "1.0", **kw)
        assert e.value.code == EXIT_USAGE
    with pytest.raises(HarnessError):  # both caps at once is ambiguous too
        api.start_run("a~b", {}, "1.0", 0.5, memory_mbytes=1024, timeout_secs=600)
    assert stub_api.requests == []


def test_ppe_third_party_unchanged(api, stub_api):
    stub_api.register("POST", "/acts/a~b/runs", fixture("run.json"), status=201)
    api.start_run("a/b", {}, "1.2.3", 0.5)
    assert stub_api.requests[0].query == {"build": "1.2.3", "maxTotalChargeUsd": "0.5"}


# --- refusals before any POST ----------------------------------------------------------------
def _refused(plan, profile, lock, harness, api, stub_api, code):
    ledger = _ledger(harness)
    with pytest.raises(HarnessError) as e:
        _run(plan, profile, lock, harness, api, ledger)
    assert e.value.code == code
    assert stub_api.calls("POST", POST_PATH) == []
    assert ledger.entries() == []
    return e.value


def test_compute_owner_mismatch_exit_4_zero_posts(plan, profile, lock, tmp_path, monkeypatch, api, stub_api):
    _wire(stub_api, me="someoneElse00001")
    _refused(plan, profile, lock, _harness(tmp_path, monkeypatch), api, stub_api, EXIT_PRICING)


@pytest.mark.parametrize("actor_user, me", [(None, None), ("", ""), (ME, None), (None, ME), (7, 7)])
def test_owner_check_fails_closed(actor_user, me):
    with pytest.raises(HarnessError) as e:
        compute.check_owner({"userId": actor_user}, {"id": me})
    assert e.value.code == EXIT_PRICING
    compute.check_owner({"userId": ME}, {"id": ME})


def test_owner_check_on_the_stub_fixtures():
    # the stub's actor fixture is owned by the stub's token user
    compute.check_owner(fixture("actor.json")["data"], fixture("users_me.json")["data"])
    assert fixture("users_me.json")["data"]["id"] == ME


def test_cli_plan_then_stored_run_sends_memory_and_timeout(stub_api, tmp_path, monkeypatch, capsys):
    # the real entry point: plan file written, loaded, re-validated, then run
    monkeypatch.setattr("nix_apify.runner.SETTLE_S", 0.0)
    _harness(tmp_path, monkeypatch)
    (tmp_path / "actors").mkdir()
    for name in ("own-widget.toml", "own-widget.lock.json"):
        shutil.copy(FIX / name, tmp_path / "actors")
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    _wire(stub_api, usage=0.02)
    h = ["--harness", str(tmp_path / "harness.toml")]
    assert cli.main([*h, "plan", "own-widget", "--json"]) == 0
    planned = json.loads(capsys.readouterr().out)
    assert (planned["projected_usd"], planned["cap_usd"], planned["limit"]) == (0.06667, 0.1, 0)
    assert cli.main([*h, "run", "--plan-hash", planned["plan_hash"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["charged_usd"] == 0.02
    (post,) = stub_api.calls("POST", POST_PATH)
    assert post.query == {"build": "0.1.4", "memory": "1024", "timeout": "600"}


def test_compute_without_harness_cu_exit_2(plan, profile, lock, tmp_path, monkeypatch, api, stub_api):
    _wire(stub_api)
    _refused(plan, profile, lock, _harness(tmp_path, monkeypatch, cu=None), api, stub_api, EXIT_USAGE)
    assert stub_api.requests == []  # refused before any request at all


def test_compute_cu_rise_exit_5(plan, profile, lock, tmp_path, monkeypatch, api, stub_api):
    _wire(stub_api)
    _refused(plan, profile, lock, _harness(tmp_path, monkeypatch, cu=0.5), api, stub_api, EXIT_DRIFT)


def test_compute_cu_fall_runs(plan, profile, lock, tmp_path, monkeypatch, api, stub_api):
    _wire(stub_api, usage=0.01)
    harness = _harness(tmp_path, monkeypatch, cu=0.3)
    assert _run(plan, profile, lock, harness, api, _ledger(harness)).status == "SUCCEEDED"


def test_owned_actor_now_ppe_priced_still_runs_compute_capped(
    plan, profile, lock, tmp_path, monkeypatch, api, stub_api
):
    # operator ruling 2026-12-21: an Actor you own runs in compute mode ALWAYS, whatever its pricing model
    _wire(stub_api, live=_live(model="PAY_PER_EVENT"), usage=0.01)
    harness = _harness(tmp_path, monkeypatch)
    assert _run(plan, profile, lock, harness, api, _ledger(harness)).status == "SUCCEEDED"
    (post,) = stub_api.calls("POST", POST_PATH)
    assert post.query == {"build": "0.1.4", "memory": "1024", "timeout": "600"}


def test_compute_actor_identity_or_owner_changed_exit_5(
    plan, profile, lock, tmp_path, monkeypatch, api, stub_api
):
    _wire(stub_api, live=_live(actor_id="OtherAct00000001"))
    _refused(plan, profile, lock, _harness(tmp_path, monkeypatch), api, stub_api, EXIT_DRIFT)


def test_compute_owner_transferred_exit_5(plan, profile, lock, tmp_path, monkeypatch, api, stub_api):
    # the token's user owns the Actor now, but not the user the lock was made for
    _wire(stub_api, me="newOwner00000001", live=_live(user_id="newOwner00000001"))
    _refused(plan, profile, lock, _harness(tmp_path, monkeypatch), api, stub_api, EXIT_DRIFT)


# --- the settled rule ------------------------------------------------------------------------
def test_compute_settled_rule():
    assert charge_unsettled(None, None, COMPUTE)
    assert charge_unsettled(0, {}, COMPUTE)
    assert charge_unsettled(0.0, None, COMPUTE)
    assert not charge_unsettled(0.05, None, COMPUTE)  # counts are not needed for compute


def test_compute_unsettled_until_usage_positive(plan, profile, lock, tmp_path, monkeypatch, api, stub_api):
    harness = _harness(tmp_path, monkeypatch)
    ledger = _ledger(harness)
    _wire(stub_api, usage=0.0)
    res = _run(plan, profile, lock, harness, api, ledger)
    assert res.unsettled and res.charged_usd == 0.0
    assert ledger.month_to_date(NOW) == pytest.approx(0.10)  # counted at its cap
    stub_api._routes[("GET", f"/actor-runs/{RUN_ID}")] = []  # replace the run reply (test_runner idiom)
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", _run_body("SUCCEEDED", 0.05))
    report = settle_month(ledger, api, now=lambda: NOW, sleep=lambda s: None)
    assert (report.settled, report.unsettled) == (1, 0)
    # E1 (operator, 2026-12-11): a compute run counts at max(cap, highest settled), settled or not
    assert ledger.month_to_date(NOW) == pytest.approx(0.10)
    stub_api._routes[("GET", f"/actor-runs/{RUN_ID}")] = []
    stub_api.register("GET", f"/actor-runs/{RUN_ID}", _run_body("SUCCEEDED", 0.15))
    settle_month(ledger, api, now=lambda: NOW, sleep=lambda s: None)
    assert ledger.month_to_date(NOW) == pytest.approx(0.15)  # above the cap: the real figure counts
    assert ledger.charge_status(RUN_ID)[0] == pytest.approx(0.15)  # recorded as is, never clamped


def test_compute_low_preliminary_charge_still_counts_at_cap(
    plan, profile, lock, tmp_path, monkeypatch, api, stub_api
):
    harness = _harness(tmp_path, monkeypatch)
    ledger = _ledger(harness)
    _wire(stub_api, usage=0.002)  # settled under the >0 rule, but may be preliminary
    res = _run(plan, profile, lock, harness, api, ledger)
    assert not res.unsettled and res.charged_usd == 0.002
    assert ledger.month_to_date(NOW) == pytest.approx(0.10)


@pytest.mark.parametrize("confirmed", [False, None])  # None: a line from before `confirmed` existed
def test_compute_charge_above_its_cap_counts_confirmed_or_not(tmp_path, monkeypatch, confirmed):
    # E1: max(cap, charge), settled or not; an unconfirmed figure above the cap must never drop to the cap
    ledger = _ledger(_harness(tmp_path, monkeypatch))
    started = {"event": "started", "ts": "2026-12-11T11:00:00Z", "slug": "my-actor", "plan_hash": "0" * 16,
               "run_id": RUN_ID, "build": "0.1.4", "projected_usd": 0.06667, "cap_usd": 0.10,
               "pricing_model": "COMPUTE", "memory_mbytes": 1024, "timeout_secs": 600,
               "compute_unit_usd": 0.4}  # fmt: skip
    finished = {"event": "finished", "ts": "2026-12-11T11:11:00Z", "run_id": RUN_ID, "status": "SUCCEEDED",
                "charged_usd": 0.15, "dataset_id": "ds1"}  # fmt: skip
    if confirmed is not None:
        finished["confirmed"] = confirmed
    ledger.append(started)
    ledger.append(finished)
    assert ledger.month_to_date(NOW) == pytest.approx(0.15)


# --- I1: the size the run sends is re-checked against its cap -------------------------------------
@pytest.mark.parametrize(
    "change, code",
    [
        ({"timeout_secs": 86400}, EXIT_COST),  # 24 h at 1 GB: far above the $0.10 the month admitted
        ({"timeout_secs": 0}, EXIT_USAGE),
        ({"timeout_secs": -1}, EXIT_USAGE),
        ({"timeout_secs": True}, EXIT_USAGE),
        ({"timeout_secs": None}, EXIT_USAGE),
        ({"memory_mbytes": 1000}, EXIT_USAGE),
        ({"memory_mbytes": None}, EXIT_USAGE),
        ({"memory_mbytes": 65536}, EXIT_USAGE),
    ],
)
def test_tampered_compute_plan_is_refused_before_any_post(
    plan, profile, lock, tmp_path, monkeypatch, api, stub_api, change, code
):
    _wire(stub_api)
    tampered = dataclasses.replace(plan, **change)
    _refused(tampered, profile, lock, _harness(tmp_path, monkeypatch), api, stub_api, code)


@pytest.mark.parametrize(
    "memory, timeout", [(1024, 0), (1024, -1), (1024, True), (1000, 600), (True, 600), (1024, 1.5)]
)
def test_start_run_refuses_an_unbounded_size(api, stub_api, memory, timeout):
    with pytest.raises(HarnessError) as e:
        api.start_run("a~b", {}, "1.0", memory_mbytes=memory, timeout_secs=timeout)
    assert e.value.code == EXIT_USAGE and e.value.unprocessed
    assert stub_api.requests == []


def test_resolved_compute_intent_keeps_its_mode(plan, profile, lock, tmp_path, monkeypatch, api, stub_api):
    from nix_apify.runner import resolve_intent

    harness = _harness(tmp_path, monkeypatch)
    ledger = _ledger(harness)
    _wire(stub_api, post_status=500)  # a 5xx to a POST: the outcome is unknown, the intent stays open
    with pytest.raises(HarnessError):
        _run(plan, profile, lock, harness, api, ledger)
    (intent,) = ledger.open_intents()
    resolve_intent(ledger, api, intent["intent_id"], run_id=RUN_ID, lock_for=lambda s: lock, now=lambda: NOW)
    started = ledger.runs()[RUN_ID]["started"]
    assert started["pricing_model"] == "COMPUTE" and started["timeout_secs"] == 600
    ledger.close(
        {
            "event": "finished",
            "ts": "2026-12-11T12:02:00Z",
            "run_id": RUN_ID,
            "status": "SUCCEEDED",
            "charged_usd": 0.0,
            "dataset_id": "ownDataset00001",
        }
    )
    assert ledger.month_to_date(NOW) == pytest.approx(0.10)


# --- profile add / check ---------------------------------------------------------------------
def _build():
    body = copy.deepcopy(fixture("build.json"))
    body["data"]["id"] = "OwnWdgBuild00001"
    return body


def _wire_add(stub, me=ME, live=None):
    stub.register("GET", ACTOR_PATH, live or _live())
    stub.register("GET", "/users/me", _me(me))
    stub.register("GET", BUILD_PATH, _build())


def test_profile_add_compute(api, stub_api, tmp_path):
    _wire_add(stub_api)
    toml_path, lock_path = add(NAME, tmp_path, KNOBS, api, now=NOW, mode="compute", compute_unit_usd=0.4)
    raw = json.loads(lock_path.read_text())
    assert raw["pricing_model"] == "COMPUTE" and raw["compute_unit_usd"] == 0.4
    assert raw["owner_user_id"] == ME and raw["events"] == {} and raw["start_fee_usd"] == 0
    profile = load_profile(toml_path)
    assert (profile.mode, profile.memory_mbytes, profile.timeout_secs) == ("compute", 1024, 300)
    assert profile.cap_usd_per_run == 0.04  # 0.03334 rounded UP to the cent
    validate_against_lock(profile, load_lock(lock_path))


def test_profile_add_compute_not_owner_exit_4_writes_nothing(api, stub_api, tmp_path):
    _wire_add(stub_api, me="someoneElse00001")
    with pytest.raises(HarnessError) as e:
        add(NAME, tmp_path, KNOBS, api, now=NOW, mode="compute", compute_unit_usd=0.4)
    assert e.value.code == EXIT_PRICING
    assert list(tmp_path.iterdir()) == []


def test_profile_add_compute_accepts_an_owned_ppe_priced_actor(api, stub_api, tmp_path):
    _wire_add(stub_api, live=_live(model="PAY_PER_EVENT"))
    _, lock_path = add(NAME, tmp_path, KNOBS, api, now=NOW, mode="compute", compute_unit_usd=0.4)
    assert json.loads(lock_path.read_text())["pricing_model"] == "COMPUTE"


def test_profile_add_compute_without_cu_exit_2(api, stub_api, tmp_path):
    with pytest.raises(HarnessError) as e:
        add(NAME, tmp_path, KNOBS, api, now=NOW, mode="compute", compute_unit_usd=None)
    assert e.value.code == EXIT_USAGE
    assert stub_api.requests == []


def test_profile_check_reports_cu_drift(api, stub_api, tmp_path):
    shutil.copy(FIX / "own-widget.lock.json", tmp_path / "own-widget.lock.json")
    stub_api.register("GET", ACTOR_PATH, _live())
    stub_api.register(
        "GET",
        BUILD_PATH,
        {
            "data": {
                "id": "OwnWdgBuild00001",
                "actorDefinition": {
                    "input": json.loads((FIX / "own-widget.lock.json").read_text())["input_schema"]
                },
            }
        },
    )
    changed = check("own-widget", tmp_path, api, now=NOW, compute_unit_usd=0.5).changed
    assert "compute_unit_usd" in changed and "pricing_model" not in changed
    assert "compute_unit_usd" not in check("own-widget", tmp_path, api, now=NOW, compute_unit_usd=0.4).changed
    assert "compute_unit_usd" in check("own-widget", tmp_path, api, now=NOW, compute_unit_usd=None).changed
    stub_api._routes[("GET", ACTOR_PATH)] = []  # replace the actor reply (test_runner idiom)
    stub_api.register("GET", ACTOR_PATH, _live(model="PAY_PER_EVENT", user_id="someoneElse00001"))
    changed = check("own-widget", tmp_path, api, now=NOW, compute_unit_usd=0.4).changed
    # your own Actor turning PPE is no drift (owned = compute always); a new owner is
    assert "pricing_model" not in changed and "owner_user_id" in changed


def test_cli_profile_add_mode_compute(stub_api, tmp_path, monkeypatch, capsys):
    _harness(tmp_path, monkeypatch)
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    _wire_add(stub_api)
    harness = str(tmp_path / "harness.toml")
    assert cli.main(["--harness", harness, "profile", "add", "--mode", "compute", NAME, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["slug"] == "own-widget"
    lock = json.loads((tmp_path / "actors" / "own-widget.lock.json").read_text())
    assert lock["pricing_model"] == "COMPUTE"


def test_cli_profile_validate_accepts_compute(tmp_path, monkeypatch, capsys):
    _harness(tmp_path, monkeypatch)
    (tmp_path / "actors").mkdir()
    (tmp_path / "records").mkdir()
    shutil.copy(FIX / "own-widget.toml", tmp_path / "actors")
    shutil.copy(FIX / "own-widget.lock.json", tmp_path / "actors")
    (tmp_path / "records" / "widget.v1.json").write_text('{"type": "object", "required": ["id"]}')
    assert cli.main(["--harness", str(tmp_path / "harness.toml"), "profile", "validate"]) == 0
    assert "own-widget: ok" in capsys.readouterr().out
