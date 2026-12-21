"""`profile repin <slug> [--build N.N.N | --latest]`: re-pin a profile's lock to another build, read-only
against the stub API. Only the lock and the profile's `build` line change; the diff is field-level."""

import copy
import json
from datetime import UTC, datetime

import pytest
from stub_api import fixture

from nix_apify import cli
from nix_apify.api import ApifyApi
from nix_apify.errors import EXIT_DRIFT, EXIT_PRICING, EXIT_USAGE, HarnessError
from nix_apify.profile import load_lock, load_profile
from nix_apify.profile_add import add, repin

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
LATER = datetime(2026, 12, 20, 9, 30, tzinfo=UTC)
KNOBS = ["query", "limit", "urls"]
NAME = "example-owner/widget-finder"
SLUG = "widget-finder"
ACTOR_PATH = "/acts/example-owner~widget-finder"
ACTOR_ID = "wdgAct0000000001"
OLD_BUILD, NEW_BUILD = "wdgBuild00000001", "wdgBuild00000002"
DATASET = {"type": "object", "fields": {"properties": {"id": {}, "weightGrams": {}}}}
HAND_EDIT = "# a hand edit the repin must keep\n"


def _build(props=None, dataset=DATASET):
    body = copy.deepcopy(fixture("build.json"))
    definition = body["data"]["actorDefinition"]
    definition["storages"] = {"dataset": dataset}
    if props is not None:
        definition["input"]["properties"] = props
    return body


def _actor(latest=("1.2.3", OLD_BUILD), price=0.001, model="PAY_PER_EVENT"):
    body = copy.deepcopy(fixture("actor.json"))
    data = body["data"]
    data["taggedBuilds"]["latest"].update(buildNumber=latest[0], buildId=latest[1])
    info = data["pricingInfos"][0]
    info["pricingModel"] = model
    info["pricingPerEvent"]["actorChargeEvents"]["widget-found"]["eventPriceUsd"] = price
    return body


@pytest.fixture
def api(stub_api):
    return ApifyApi("tok-test", stub_api.base, sleep=lambda s: None)


@pytest.fixture
def pinned(stub_api, api, tmp_path):
    """A profile added at build 1.2.3, then hand-edited (a comment line) as an operator would."""
    CURRENT["actor"] = _actor()
    stub_api.register("GET", ACTOR_PATH, lambda rec: CURRENT["actor"])
    stub_api.register("GET", f"/actor-builds/{OLD_BUILD}", _build())
    toml, lock = add(NAME, tmp_path / "actors", KNOBS, api, now=NOW)
    toml.write_text(HAND_EDIT + toml.read_text())
    return tmp_path / "actors", toml, lock


CURRENT: dict = {}  # the live Actor the stub serves now (the stub's queued bodies would serve the old one)


def _rewire(stub_api, actor, build=None):
    CURRENT["actor"] = actor
    stub_api.register("GET", f"/actor-builds/{NEW_BUILD}", build or _build())


def test_repin_latest_rewrites_the_lock_and_only_the_build_line(stub_api, api, pinned):
    actors, toml, lock_path = pinned
    before_toml = toml.read_text()
    new_props = {
        "maxItems": {"type": "integer", "minimum": 1, "default": 30},
        "searchQuery": {"type": "string"},
    }
    _rewire(stub_api, _actor(latest=("1.3.0", NEW_BUILD), price=0.0012), _build(props=new_props))
    out = repin(SLUG, actors, api, now=LATER)
    after = toml.read_text()
    assert after == before_toml.replace('build  = "1.2.3"', 'build  = "1.3.0"')  # map, aliases, defaults kept
    lock = load_lock(lock_path)
    assert (lock.build_number, lock.build_id) == ("1.3.0", NEW_BUILD)
    assert lock.events == {"widget-found": 0.0012}
    assert json.loads(lock_path.read_text())["locked_at"] == "2026-12-20T09:30:00Z"
    assert load_profile(toml).build == "1.3.0"
    changed = {c.field: (c.old, c.new) for c in out.changes}
    assert changed["build_number"] == ("1.2.3", "1.3.0")
    assert changed["build_id"] == (OLD_BUILD, NEW_BUILD)
    assert changed["events.widget-found"] == (0.001, 0.0012)
    assert "input_schema_sha256" in changed and "output_schema_sha256" not in changed
    assert "pricing_model" not in changed and "locked_at" not in changed  # locked_at always moves


def test_repin_to_a_named_build_reads_the_builds_list(stub_api, api, pinned):
    actors, _toml, _lock = pinned
    _rewire(stub_api, _actor(latest=("1.4.0", "wdgBuild00000009")))
    stub_api.register(
        "GET",
        f"/acts/{ACTOR_ID}/builds",
        {
            "data": {
                "total": 3,
                "offset": 0,
                "limit": 1000,
                "desc": True,
                "count": 3,
                "items": [
                    {"id": "wdgBuild00000009", "buildNumber": "1.4.0", "status": "SUCCEEDED"},
                    {"id": "wdgBuildFailed01", "buildNumber": "1.3.1", "status": "FAILED"},
                    {"id": NEW_BUILD, "buildNumber": "1.3.0", "status": "SUCCEEDED"},
                ],
            }
        },
    )
    out = repin(SLUG, actors, api, now=LATER, build="1.3.0")
    assert {c.field: c.new for c in out.changes}["build_id"] == NEW_BUILD
    assert stub_api.calls("GET", "/actor-builds/wdgBuild00000009") == []
    with pytest.raises(HarnessError) as e:  # a failed build is never pinned
        repin(SLUG, actors, api, now=LATER, build="1.3.1")
    assert e.value.code == EXIT_USAGE and "1.3.1" in e.value.msg
    with pytest.raises(HarnessError) as e:
        repin(SLUG, actors, api, now=LATER, build="9.9.9")
    assert e.value.code == EXIT_USAGE


def test_repin_refuses_a_tag_or_malformed_build(api, pinned):
    actors, *_ = pinned
    with pytest.raises(HarnessError) as e:
        repin(SLUG, actors, api, now=LATER, build="latest")
    assert e.value.code == EXIT_USAGE


def test_repin_with_nothing_changed_writes_nothing(stub_api, api, pinned):
    actors, toml, lock_path = pinned
    before = (toml.read_text(), lock_path.read_text())
    _rewire(stub_api, _actor())
    out = repin(SLUG, actors, api, now=LATER)
    assert out.changes == [] and out.written is False
    assert (toml.read_text(), lock_path.read_text()) == before


@pytest.mark.parametrize("model", ["FLAT_PRICE_PER_MONTH", "PRICE_PER_DATASET_ITEM"])
def test_repin_refuses_non_ppe_exit_4_and_writes_nothing(stub_api, api, pinned, model):
    actors, toml, lock_path = pinned
    before = (toml.read_text(), lock_path.read_text())
    _rewire(stub_api, _actor(latest=("1.3.0", NEW_BUILD), model=model))
    with pytest.raises(HarnessError) as e:
        repin(SLUG, actors, api, now=LATER)
    assert e.value.code == EXIT_PRICING
    assert (toml.read_text(), lock_path.read_text()) == before


def test_repin_refuses_an_actor_the_token_user_owns_exit_4(stub_api, api, pinned):
    actors, *_ = pinned
    _rewire(stub_api, _actor(latest=("1.3.0", NEW_BUILD)))
    stub_api.register("GET", "/users/me", {"data": {"id": "wdgUser00000001"}})  # actor.json's owner
    fresh = ApifyApi("tok-test", stub_api.base, sleep=lambda s: None)  # /users/me is read once per client
    with pytest.raises(HarnessError) as e:
        repin(SLUG, actors, fresh, now=LATER)
    assert e.value.code == EXIT_PRICING


def test_repin_refuses_when_the_name_resolves_to_another_actor_exit_5(stub_api, api, pinned):
    actors, *_ = pinned
    body = _actor(latest=("1.3.0", NEW_BUILD))
    body["data"]["id"] = "someOtherActor01"
    _rewire(stub_api, body)
    with pytest.raises(HarnessError) as e:
        repin(SLUG, actors, api, now=LATER)
    assert e.value.code == EXIT_DRIFT


def test_repin_refuses_when_a_profile_event_is_no_longer_priced(stub_api, api, pinned):
    actors, toml, lock_path = pinned
    before = (toml.read_text(), lock_path.read_text())
    body = _actor(latest=("1.3.0", NEW_BUILD))
    events = body["data"]["pricingInfos"][0]["pricingPerEvent"]["actorChargeEvents"]
    events["widget-located"] = events.pop("widget-found")
    _rewire(stub_api, body)
    with pytest.raises(HarnessError):
        repin(SLUG, actors, api, now=LATER)
    assert (toml.read_text(), lock_path.read_text()) == before


def test_cli_profile_repin_prints_the_field_diff(stub_api, pinned, monkeypatch, capsys, tmp_path):
    harness = tmp_path / "harness.toml"  # beside actors/
    harness.write_text(
        '[consumer]\ncli = "t"\nenv_prefix = "T"\ndata_env = "T_DATA"\nstate_env = "T_STATE"\n'
        '[budget]\nmonthly_usd = 5.0\n[input]\nknobs = ["query", "limit", "urls"]\n'
    )
    _rewire(stub_api, _actor(latest=("1.3.0", NEW_BUILD), price=0.0012))
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    assert cli.main(["--harness", str(harness), "profile", "repin", SLUG, "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    fields = {c["field"]: c for c in out["changes"]}
    assert fields["events.widget-found"] == {"field": "events.widget-found", "old": 0.001, "new": 0.0012}
    assert out["slug"] == SLUG and out["build"] == "1.3.0" and out["written"] is True


def test_after_a_repin_profile_check_reports_no_drift(stub_api, api, pinned):
    from nix_apify.profile_add import check

    actors, *_ = pinned
    _rewire(stub_api, _actor(latest=("1.3.0", NEW_BUILD), price=0.0012))
    repin(SLUG, actors, api, now=LATER)
    assert check(SLUG, actors, api).changed == []


def test_repin_fields_cover_every_drift_relevant_lock_key(pinned):
    """A lock key the diff does not cover would let a repin say 'nothing changed' while check drifts."""
    from nix_apify.profile_add import REPIN_FIELDS

    _actors, _toml, lock_path = pinned
    keys = set(json.loads(lock_path.read_text()))
    # input_schema derives from the build input_schema_sha256 hashes; actor_id/actor are refused on change
    not_diffed = {"lock_version", "actor_id", "actor", "input_schema", "locked_at"}
    assert keys - not_diffed <= set(REPIN_FIELDS)


def test_a_noop_repin_leaves_check_clean(stub_api, api, pinned):
    from nix_apify.profile_add import check

    actors, *_ = pinned
    _rewire(stub_api, _actor())
    assert repin(SLUG, actors, api, now=LATER).written is False
    assert check(SLUG, actors, api).changed == []


def test_repin_to_the_same_build_refreshes_a_lock_whose_core_lost_the_editor(stub_api, api, pinned):
    """A v2 lock written before the scrub kept wire editors: same build, same hashes, older core."""
    actors, toml, lock_path = pinned
    props = {"query": {"type": "string"}, "limit": {"type": "integer"},
             "startUrls": {"type": "array", "editor": "stringList", "title": "Start URLs"}}  # fmt: skip
    stub_api.register("GET", f"/actor-builds/{OLD_BUILD}", _build(props=props))
    api.build(OLD_BUILD)  # drain the stub's queued older body: the editor-bearing one now repeats
    CURRENT["actor"] = _actor()
    assert repin(SLUG, actors, api, now=LATER).written  # pin the editor-bearing build first
    raw = json.loads(lock_path.read_text())
    del raw["input_schema"]["properties"]["startUrls"]["editor"]  # what an older v2 scrub wrote
    lock_path.write_text(json.dumps(raw, sort_keys=True, indent=2) + "\n")
    before_toml = toml.read_text()
    out = repin(SLUG, actors, api, now=LATER, build=None)
    assert out.written is True
    assert [c.field for c in out.changes] == ["input_schema (core)"]
    assert (
        json.loads(lock_path.read_text())["input_schema"]["properties"]["startUrls"]["editor"] == "stringList"
    )
    assert toml.read_text() == before_toml  # same build: the profile is untouched
