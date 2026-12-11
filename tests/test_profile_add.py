import copy
import hashlib
import json
import shutil
from datetime import UTC, datetime

import pytest
from stub_api import fixture

from nix_apify import cli
from nix_apify.api import ApifyApi
from nix_apify.errors import EXIT_DRIFT, EXIT_PRICING, EXIT_USAGE, HarnessError
from nix_apify.plan import make_plan
from nix_apify.profile import load_lock, load_profile, validate_against_lock
from nix_apify.profile_add import Drift, add, check

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
KNOBS = ["query", "limit", "urls"]
NAME = "example-owner/widget-finder"
ACTOR_PATH = "/acts/example-owner~widget-finder"
BUILD_PATH = "/actor-builds/wdgBuild00000001"
DATASET = {"type": "object", "fields": {"properties": {"id": {}, "weightGrams": {}}}}


def _actor(**changes):
    body = fixture("actor.json")
    body["data"].update(changes)
    return body


def _build(dataset=None, input_props=None):
    body = copy.deepcopy(fixture("build.json"))
    definition = body["data"]["actorDefinition"]
    if dataset is not None:
        definition["storages"] = {"dataset": dataset}
    if input_props is not None:
        definition["input"]["properties"] = input_props
    return body


def _events(actor_body, events):
    actor_body["data"]["pricingInfos"][0]["pricingPerEvent"]["actorChargeEvents"] = events
    return actor_body


def _flat(price):
    return {"eventTitle": "t", "eventDescription": "d", "eventPriceUsd": price}


@pytest.fixture
def api(stub_api):
    return ApifyApi("tok-test", stub_api.base, sleep=lambda s: None)


def _wire(stub_api, actor=None, build=None):
    stub_api.register("GET", ACTOR_PATH, actor or fixture("actor.json"))
    stub_api.register("GET", BUILD_PATH, build or _build(DATASET))


def _added(stub_api, api, tmp_path, **kw):
    _wire(stub_api, **kw)
    return add(NAME, tmp_path, KNOBS, api, now=NOW)


def test_add_writes_draft_and_lock(stub_api, api, tmp_path):
    toml_path, lock_path = _added(stub_api, api, tmp_path)
    assert toml_path.name == "widget-finder.toml" and lock_path.name == "widget-finder.lock.json"
    lock = json.loads(lock_path.read_text())
    assert lock["pricing_model"] == "PAY_PER_EVENT"
    assert lock["build_number"] == "1.2.3" and lock["build_id"] == "wdgBuild00000001"
    assert lock["events"] == {"widget-found": 0.001}  # the start event is not a per-item event
    assert lock["output_fields"] == ["id", "weightGrams"]
    assert lock["locked_at"] == "2026-12-11T12:00:00Z"
    assert lock_path.read_text().endswith("}\n")
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_draft_loads_cleanly(stub_api, api, tmp_path):
    toml_path, lock_path = _added(stub_api, api, tmp_path)
    profile, lock = load_profile(toml_path), load_lock(lock_path)
    validate_against_lock(profile, lock)
    assert profile.record == "widget-finder.v1" and profile.cap_usd_per_run == 0.50
    assert profile.per_item_events == ["widget-found"]
    assert profile.map == {"id": "id"}  # only a literal `id` is guessed
    text = toml_path.read_text()
    assert "# TODO" in text and "weightGrams" in text


def test_add_refuses_existing_slug(stub_api, api, tmp_path):
    (tmp_path / "widget-finder.toml").write_text("# mine\n")
    _wire(stub_api)
    with pytest.raises(HarnessError) as e:
        add(NAME, tmp_path, KNOBS, api, now=NOW)
    assert e.value.code == EXIT_USAGE
    assert (tmp_path / "widget-finder.toml").read_text() == "# mine\n"
    assert not (tmp_path / "widget-finder.lock.json").exists()


def test_add_refuses_non_ppe_and_writes_nothing(stub_api, api, tmp_path):
    actor = _actor(
        pricingInfos=[{"pricingModel": "FLAT_PRICE_PER_MONTH", "startedAt": "2026-01-01T00:00:00Z"}]
    )
    with pytest.raises(HarnessError) as e:
        _added(stub_api, api, tmp_path, actor=actor)
    assert e.value.code == EXIT_PRICING
    assert list(tmp_path.iterdir()) == []


ARRAY = [
    {"tier": "FREE", "priceUsd": 0.008},
    {"tier": "BRONZE", "priceUsd": 0.007},
    {"tier": "GOLD", "priceUsd": 0.005},
]
MAP = {
    "FREE": {"tieredEventPriceUsd": 0.008},
    "BRONZE": {"tieredEventPriceUsd": 0.007},
    "GOLD": {"tieredEventPriceUsd": 0.005},
}


def _tiered_actor(shape, user_tier=None):
    key, value = ("tieredPricing", ARRAY) if shape == "array" else ("eventTieredPricingUsd", MAP)
    actor = _events(
        fixture("actor.json"), {"widget-found": {"eventTitle": "t", "eventDescription": "d", key: value}}
    )
    if user_tier:
        actor["data"]["userTier"] = user_tier
    return actor


@pytest.mark.parametrize(
    ("shape", "user_tier", "price", "tier"),
    [
        ("array", "FREE", 0.008, "FREE"),
        ("array", None, 0.008, "MAX"),
        ("array", "PLATINUM", 0.008, "MAX"),  # a tier the event does not list falls back to the worst case
        ("map", "GOLD", 0.005, "GOLD"),
        ("map", None, 0.008, "MAX"),
    ],
)
def test_add_accepts_tiered_events(stub_api, api, tmp_path, shape, user_tier, price, tier):
    _, lock_path = _added(stub_api, api, tmp_path, actor=_tiered_actor(shape, user_tier))
    lock = json.loads(lock_path.read_text())
    assert lock["events"] == {"widget-found": price} and lock["price_tier"] == tier


def test_flat_pricing_records_flat_tier(stub_api, api, tmp_path):
    _, lock_path = _added(stub_api, api, tmp_path)
    assert json.loads(lock_path.read_text())["price_tier"] == "FLAT"


def test_plan_projects_with_the_resolved_tier_price(stub_api, api, tmp_path):
    toml_path, lock_path = _added(stub_api, api, tmp_path, actor=_tiered_actor("map", "GOLD"))
    plan = make_plan(load_profile(toml_path), load_lock(lock_path), {"limit": "10", "query": "w"}, KNOBS)
    assert plan.projected_usd == pytest.approx(10 * 0.005 + 0.00005)


def test_check_tier_change_and_price_change_are_distinct(stub_api, api, tmp_path):
    live = {"actor": _tiered_actor("map", "FREE")}
    stub_api.register("GET", ACTOR_PATH, lambda rec: live["actor"])
    stub_api.register("GET", BUILD_PATH, _build(DATASET))
    add(NAME, tmp_path, KNOBS, api, now=NOW)
    assert check("widget-finder", tmp_path, api, now=NOW).changed == []
    live["actor"] = _tiered_actor("map", "GOLD")  # the user upgraded: cheaper tier
    assert check("widget-finder", tmp_path, api, now=NOW).changed == ["events", "price_tier"]
    live["actor"] = _tiered_actor("map")  # tier unknown again: worst case equals the FREE price
    assert check("widget-finder", tmp_path, api, now=NOW).changed == ["price_tier"]


START = {"widget-found": _flat(0.001), "apify-actor-start": _flat(0.00005)}


@pytest.mark.parametrize(
    ("memory", "events", "fee"),
    [
        (1024, START, 0.00005),
        (2048, START, 0.0001),
        (1536, START, 0.0001),  # ceil(1.5 GB) = 2
        (128, START, 0.00005),  # at least one start event
        (4096, {"widget-found": _flat(0.001)}, 0.0002),  # documented default price
    ],
)
def test_start_fee_is_price_times_ceil_gb(stub_api, api, tmp_path, memory, events, fee):
    actor = _events(fixture("actor.json"), events)
    actor["data"]["defaultRunOptions"]["memoryMbytes"] = memory
    _, lock_path = _added(stub_api, api, tmp_path, actor=actor)
    assert json.loads(lock_path.read_text())["start_fee_usd"] == pytest.approx(fee, abs=1e-12)


def test_alias_guessing(stub_api, api, tmp_path):
    props = {"maxItems": {"type": "integer"}, "searchQuery": {"type": "string"}, "other": {}}
    toml_path, _ = _added(stub_api, api, tmp_path, build=_build(DATASET, props))
    profile = load_profile(toml_path)
    assert profile.aliases == {"limit": "maxItems", "query": "searchQuery"}
    assert '# "urls"' in toml_path.read_text()  # an unmatched knob stays a comment


def test_output_fields_from_views_when_no_fields(stub_api, api, tmp_path):
    dataset = {
        "views": {
            "a": {"transformation": {"fields": ["id", "name"]}},
            "b": {"transformation": {"fields": ["name", "x"]}},
        }
    }
    _, lock_path = _added(stub_api, api, tmp_path, build=_build(dataset))
    assert json.loads(lock_path.read_text())["output_fields"] == ["id", "name", "x"]


def test_no_dataset_schema_gives_no_fields_and_hashes_empty_object(stub_api, api, tmp_path):
    build = _build()
    build["data"]["actorDefinition"].pop("storages")
    _, lock_path = _added(stub_api, api, tmp_path, build=build)
    lock = json.loads(lock_path.read_text())
    assert lock["output_fields"] == []
    assert lock["output_schema_sha256"] == hashlib.sha256(b"{}").hexdigest()


def _checked(stub_api, api, tmp_path, actor=None, build=None):
    _wire(stub_api)  # served to `add`; the stub then moves on to the changed responses below
    stub_api.register("GET", ACTOR_PATH, actor or fixture("actor.json"))
    stub_api.register("GET", BUILD_PATH, build or _build(DATASET))
    add(NAME, tmp_path, KNOBS, api, now=NOW)
    return check("widget-finder", tmp_path, api, now=NOW)


def test_check_clean_exit_0(stub_api, api, tmp_path):
    assert _checked(stub_api, api, tmp_path) == Drift(changed=[])


def test_check_detects_input_schema_change(stub_api, api, tmp_path):
    drift = _checked(stub_api, api, tmp_path, build=_build(DATASET, {"query": {"type": "number"}}))
    assert drift.changed == ["input_schema"]


def test_check_detects_output_schema_change(stub_api, api, tmp_path):
    other = {"type": "object", "fields": {"properties": {"id": {}, "weightGrams": {}, "extra": {}}}}
    assert _checked(stub_api, api, tmp_path, build=_build(other)).changed == ["output_schema"]


def test_check_reports_newer_latest_build(stub_api, api, tmp_path):
    actor = _actor(taggedBuilds={"latest": {"buildId": "wdgBuild00000002", "buildNumber": "1.3.0"}})
    assert _checked(stub_api, api, tmp_path, actor=actor).changed == ["build"]
    assert stub_api.calls("GET", "/actor-builds/wdgBuild00000002") == []  # pinned build is what is hashed


@pytest.mark.parametrize("price", [0.002, 0.0005])  # a rise AND a fall are both drift
def test_check_reports_pricing_change(stub_api, api, tmp_path, price):
    actor = _events(
        fixture("actor.json"), {"widget-found": _flat(price), "apify-actor-start": _flat(0.00005)}
    )
    assert _checked(stub_api, api, tmp_path, actor=actor).changed == ["events"]


def test_check_reports_start_fee_change(stub_api, api, tmp_path):
    actor = _events(fixture("actor.json"), {"widget-found": _flat(0.001), "apify-actor-start": _flat(0.0001)})
    assert _checked(stub_api, api, tmp_path, actor=actor).changed == ["start_fee"]


def test_check_reports_pricing_model_change(stub_api, api, tmp_path):
    flat = _actor(
        pricingInfos=[{"pricingModel": "FLAT_PRICE_PER_MONTH", "startedAt": "2026-01-01T00:00:00Z"}]
    )
    assert _checked(stub_api, api, tmp_path, actor=flat).changed == ["pricing_model"]


def test_check_reports_new_tiered_event(stub_api, api, tmp_path):
    tiered = {"eventTitle": "t", "eventDescription": "d", "eventTieredPricingUsd": {}}
    actor = _events(fixture("actor.json"), {**START, "extra": tiered})
    assert _checked(stub_api, api, tmp_path, actor=actor).changed == ["events"]


def _consumer(tmp_path, example_harness):
    root = tmp_path / "consumer"
    (root / "actors").mkdir(parents=True)
    shutil.copy(example_harness, root / "harness.toml")
    return root / "harness.toml"


def test_cli_add_then_check(stub_api, tmp_path, example_harness, monkeypatch, capsys):
    harness = _consumer(tmp_path, example_harness)
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    live = {"build": _build(DATASET)}
    stub_api.register("GET", ACTOR_PATH, fixture("actor.json"))
    stub_api.register("GET", BUILD_PATH, lambda rec: live["build"])
    assert cli.main(["--harness", str(harness), "profile", "add", NAME]) == 0
    out = capsys.readouterr().out
    assert "widget-finder" in out and "widget-finder.lock.json" in out
    assert cli.main(["--harness", str(harness), "profile", "check", "--json"]) == 0
    assert len(capsys.readouterr().out.encode()) <= 1024
    assert cli.main(["--harness", str(harness), "profile", "add", NAME]) == EXIT_USAGE
    capsys.readouterr()
    live["build"] = _build(DATASET, {"query": {"type": "number"}})
    assert cli.main(["--harness", str(harness), "profile", "check"]) == EXIT_DRIFT
    assert "drift: input_schema" in capsys.readouterr().out
    assert cli.main(["--harness", str(harness), "profile", "check", "--json"]) == EXIT_DRIFT
    assert len(capsys.readouterr().out.encode()) <= 1024


def test_build_fixture_as_served_yields_output_fields_and_map_todos(stub_api, api, tmp_path):
    toml_path, lock_path = _added(stub_api, api, tmp_path, build=fixture("build.json"))
    assert json.loads(lock_path.read_text())["output_fields"] == ["id", "name"]
    text = toml_path.read_text()
    assert '"id" = "id"' in text and '# TODO "name"' in text
    assert load_profile(toml_path).map == {"id": "id"}


def test_pinned_build_gone_is_build_drift(stub_api, api, tmp_path):
    _wire(stub_api)  # served to `add`
    gone = {"error": {"type": "record-not-found", "message": "gone"}}
    stub_api.register("GET", BUILD_PATH, gone, status=404)  # served to `check`
    add(NAME, tmp_path, KNOBS, api, now=NOW)
    assert check("widget-finder", tmp_path, api, now=NOW).changed == ["build"]


def test_check_without_locks_needs_no_token(tmp_path, example_harness, monkeypatch, capsys):
    harness = _consumer(tmp_path, example_harness)
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    assert cli.main(["--harness", str(harness), "profile", "check"]) == 0
    assert "no locks found" in capsys.readouterr().out


HOSTILE = 'ev"il\n]\n[cost]'


def test_hostile_remote_text_round_trips_as_literal(stub_api, api, tmp_path):
    actor = _events(fixture("actor.json"), {HOSTILE: _flat(0.001)})
    dataset = {"properties": {HOSTILE: {}, "id": {}}}
    toml_path, _ = _added(stub_api, api, tmp_path, actor=actor, build=_build(dataset))
    profile = load_profile(toml_path)
    assert profile.per_item_events == [HOSTILE]
    assert list(profile.map) == ["id"] and profile.cap_usd_per_run == 0.50


def test_lone_surrogate_name_exits_2_and_writes_nothing(stub_api, api, tmp_path):
    actor = _events(fixture("actor.json"), {"\ud800": _flat(0.001)})
    with pytest.raises(HarnessError) as e:
        _added(stub_api, api, tmp_path, actor=actor)
    assert e.value.code == EXIT_USAGE
    assert list(tmp_path.iterdir()) == []
