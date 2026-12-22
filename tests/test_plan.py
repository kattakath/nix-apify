import dataclasses
import json
import shutil
from pathlib import Path

import pytest

from nix_apify import cli
from nix_apify.cost import projected_max
from nix_apify.errors import EXIT_COST, EXIT_PRICING, EXIT_USAGE, HarnessError
from nix_apify.plan import load_plan, make_plan, write_plan
from nix_apify.profile import load_lock, load_profile

FIX = Path(__file__).parent / "fixtures" / "profiles"
KNOBS = ["query", "limit", "urls"]


@pytest.fixture
def profile():
    return load_profile(FIX / "widget-finder.toml")


@pytest.fixture
def lock():
    return load_lock(FIX / "widget-finder.lock.json")


def test_projected_max_worst_case(profile, lock):
    lk = dataclasses.replace(lock, events={"Result": 0.008, "Detail record": 0.009231}, start_fee_usd=0.00005)
    pr = dataclasses.replace(profile, events={"result": "Result", "detail": "Detail record"})
    assert projected_max(pr, lk, 10) == 0.17236


def test_plan_hash_stable_across_knob_order(profile, lock):
    a = make_plan(profile, lock, {"query": "gadgets", "limit": "5"}, KNOBS)
    b = make_plan(profile, lock, {"limit": "5", "query": "gadgets"}, KNOBS)
    assert a.plan_hash == b.plan_hash and len(a.plan_hash) == 16
    assert a.canonical == b.canonical
    c = make_plan(profile, lock, {"query": "sprockets", "limit": "5"}, KNOBS)
    assert c.plan_hash != a.plan_hash
    assert a.input == {"withDetails": True, "searchQuery": "gadgets", "maxItems": 5}


def test_unknown_knob_exit_2_names_it(profile, lock):
    with pytest.raises(HarnessError) as e:
        make_plan(profile, lock, {"limit": "5", "bogus": "1"}, KNOBS)
    assert e.value.code == EXIT_USAGE and "bogus" in e.value.msg


def test_knob_declared_but_not_aliased_exit_2(profile, lock):
    p = dataclasses.replace(profile, aliases={"limit": "maxItems"})
    with pytest.raises(HarnessError) as e:
        make_plan(p, lock, {"limit": "5", "query": "x"}, KNOBS)
    assert e.value.code == EXIT_USAGE and "query" in e.value.msg


def test_over_cap_exit_3(profile, lock):
    # 0.006 * 100 + 0.00005 = 0.60005 > 0.50
    with pytest.raises(HarnessError) as e:
        make_plan(profile, lock, {"limit": "100"}, KNOBS)
    assert e.value.code == EXIT_COST
    assert "0.60005" in e.value.msg and "0.50000" in e.value.msg


def test_non_ppe_exit_4(profile, lock):
    lk = dataclasses.replace(lock, pricing_model="PRICE_PER_DATASET_ITEM")
    with pytest.raises(HarnessError) as e:
        make_plan(profile, lk, {"limit": "5"}, KNOBS)
    assert e.value.code == EXIT_PRICING


def test_input_validated_against_locked_schema(profile, lock):
    with pytest.raises(HarnessError) as e:
        make_plan(profile, lock, {"limit": "5", "urls": "5"}, KNOBS)  # array property, got int
    assert e.value.code == EXIT_USAGE and "/startUrls" in e.value.msg and "type" in e.value.msg


def test_string_property_keeps_raw_text(profile, lock):
    plan = make_plan(profile, lock, {"limit": "5", "query": "123"}, KNOBS)
    assert plan.input["searchQuery"] == "123"
    assert make_plan(profile, lock, {"limit": "5", "query": "null"}, KNOBS).input["searchQuery"] == "null"


def test_non_string_property_unparseable_exit_2_names_knob(profile, lock):
    with pytest.raises(HarnessError) as e:
        make_plan(profile, lock, {"limit": "5", "urls": "not json"}, KNOBS)
    assert e.value.code == EXIT_USAGE and "urls" in e.value.msg
    assert make_plan(profile, lock, {"limit": "5", "urls": '["https://example.invalid"]'}, KNOBS)


def test_validation_error_never_echoes_value(profile, lock):
    secret = "sk-secret-" + "z" * 400
    schema = json.loads(json.dumps(lock.input_schema))
    schema["properties"]["searchQuery"]["maxLength"] = 10
    lk = dataclasses.replace(lock, input_schema=schema)
    with pytest.raises(HarnessError) as e:
        make_plan(profile, lk, {"limit": "5", "query": secret}, KNOBS)
    assert e.value.code == EXIT_USAGE and "sk-secret" not in e.value.msg
    assert "/searchQuery" in e.value.msg and "maxLength" in e.value.msg


def test_projected_max_rounds_up(profile, lock):
    lk = dataclasses.replace(lock, events={"widget-result": 0.009281}, start_fee_usd=0)
    pr = dataclasses.replace(profile, events={"result": "widget-result"})
    assert projected_max(pr, lk, 1) == 0.00929
    lk = dataclasses.replace(lock, events={"widget-result": 0.000001}, start_fee_usd=0)
    assert projected_max(pr, lk, 1) == 0.00001


def test_true_over_cap_by_a_hair_exit_3(profile, lock):
    # true 0.500004 would round to 0.5 and slip under a 0.50 cap
    lk = dataclasses.replace(lock, events={"widget-result": 0.1000008}, start_fee_usd=0)
    pr = dataclasses.replace(profile, events={"result": "widget-result"}, cap_usd_per_run=0.5)
    with pytest.raises(HarnessError) as e:
        make_plan(pr, lk, {"limit": "5"}, KNOBS)
    assert e.value.code == EXIT_COST


def test_limit_must_be_positive_int(profile, lock):
    for bad in ("0", "-3", "2.5", '"x"'):
        with pytest.raises(HarnessError) as e:
            make_plan(profile, lock, {"limit": bad}, KNOBS)
        assert e.value.code == EXIT_USAGE, bad


def test_limit_resolution_order(profile, lock):
    # knob wins over profile default over schema default
    schema = json.loads(json.dumps(lock.input_schema))
    schema["properties"]["maxItems"]["default"] = 7
    lk = dataclasses.replace(lock, input_schema=schema)
    assert make_plan(profile, lk, {}, KNOBS).limit == 7  # schema default
    p = dataclasses.replace(profile, input_defaults={**profile.input_defaults, "maxItems": 3})
    assert make_plan(p, lk, {}, KNOBS).limit == 3  # profile default
    assert make_plan(p, lk, {"limit": "4"}, KNOBS).limit == 4  # knob


def test_no_limit_value_exit_3(profile, lock):
    with pytest.raises(HarnessError) as e:
        make_plan(profile, lock, {}, KNOBS)
    assert e.value.code == EXIT_COST and "limit" in e.value.msg


def test_plan_file_written_and_reloadable(profile, lock, tmp_path):
    plan = make_plan(profile, lock, {"limit": "5", "query": "gadgets"}, KNOBS)
    path = write_plan(tmp_path, plan)
    assert path == tmp_path / "plans" / f"{plan.plan_hash}.json"
    assert load_plan(tmp_path, plan.plan_hash) == plan
    assert not list((tmp_path / "plans").glob("*.tmp*"))
    with pytest.raises(HarnessError) as e:
        load_plan(tmp_path, "0" * 16)
    assert e.value.code == EXIT_USAGE


@pytest.fixture
def consumer(tmp_path, example_harness, monkeypatch):
    root = tmp_path / "consumer"
    (root / "actors").mkdir(parents=True)
    shutil.copy(example_harness, root / "harness.toml")
    shutil.copy(FIX / "widget-finder.toml", root / "actors" / "widget-finder.toml")
    shutil.copy(FIX / "widget-finder.lock.json", root / "actors" / "widget-finder.lock.json")
    state = tmp_path / "state"
    monkeypatch.setenv("EXAMPLE_STATE", str(state))
    return root, state


def test_cli_plan_json_small_and_file_written(consumer, capsys):
    root, state = consumer
    rc = cli.main(
        ["--harness", str(root / "harness.toml"), "plan", "widget-finder",
         "--in", "limit=5", "--in", "query=gadgets", "--json"]
    )  # fmt: skip
    out = capsys.readouterr().out
    assert rc == 0 and len(out.encode()) <= 1024
    d = json.loads(out)
    assert d["slug"] == "widget-finder" and d["limit"] == 5 and d["projected_usd"] == 0.03005
    assert (state / "plans" / f"{d['plan_hash']}.json").is_file()


def test_cli_plan_text_hides_long_input(consumer, capsys):
    root, _ = consumer
    long_q = "x" * 500
    rc = cli.main(
        ["--harness", str(root / "harness.toml"), "plan", "widget-finder",
         "--in", "limit=5", "--in", f"query={long_q}"]
    )  # fmt: skip
    out = capsys.readouterr().out
    assert rc == 0 and long_q not in out and "plan_hash" in out


def test_cli_plan_state_unset_exit_2(consumer, monkeypatch, capsys):
    root, _ = consumer
    monkeypatch.delenv("EXAMPLE_STATE")
    rc = cli.main(["--harness", str(root / "harness.toml"), "plan", "widget-finder", "--in", "limit=5"])
    assert rc == EXIT_USAGE and "EXAMPLE_STATE" in capsys.readouterr().err


def test_cli_plan_over_cap_exit_3(consumer, capsys):
    root, _ = consumer
    rc = cli.main(["--harness", str(root / "harness.toml"), "plan", "widget-finder", "--in", "limit=100"])
    assert rc == EXIT_COST


# --- I3 / R40: a cap below the Actor's minimalMaxTotalChargeUsd is refused at plan time ------
def test_cap_below_minimal_max_charge_exit_3(profile, lock):
    lk = dataclasses.replace(lock, minimal_max_total_charge_usd=0.75)
    with pytest.raises(HarnessError) as e:
        make_plan(profile, lk, {"limit": "5"}, KNOBS)
    assert e.value.code == EXIT_COST
    assert "0.75" in e.value.msg and "0.50" in e.value.msg


def test_cap_at_minimal_max_charge_passes(profile, lock):
    lk = dataclasses.replace(lock, minimal_max_total_charge_usd=0.5)
    assert make_plan(profile, lk, {"limit": "5"}, KNOBS).cap_usd == 0.5


def test_revalidate_refuses_cap_below_minimal(profile, lock):
    from nix_apify.runner import revalidate_plan

    plan = make_plan(profile, lock, {"limit": "5"}, KNOBS)
    with pytest.raises(HarnessError) as e:
        revalidate_plan(plan, profile, dataclasses.replace(lock, minimal_max_total_charge_usd=0.6))
    assert e.value.code == EXIT_COST


# --- [input] require_any: a plan must set at least one of the named knobs ----------------------
@pytest.mark.parametrize(
    "knobs",
    [
        {"limit": "5"},  # none of them
        {"limit": "5", "query": ""},  # an empty string is not set
        {"limit": "5", "query": "   "},  # nor is whitespace
        {"limit": "5", "urls": "[]"},  # nor an empty list
        {"limit": "5", "urls": "null"},  # nor null
    ],
)
def test_require_any_refuses_a_plan_with_none_of_the_knobs(profile, lock, knobs):
    p = dataclasses.replace(profile, require_any=["query", "urls"])
    with pytest.raises(HarnessError) as e:
        make_plan(p, lock, knobs, KNOBS)
    assert e.value.code == EXIT_USAGE
    assert "query" in e.value.msg and "urls" in e.value.msg


@pytest.mark.parametrize("knobs", [{"limit": "5", "query": "gadgets"}, {"limit": "5", "urls": '["u"]'}])
def test_require_any_accepts_any_one_knob(profile, lock, knobs):
    p = dataclasses.replace(profile, require_any=["query", "urls"])
    plan = make_plan(p, lock, knobs, KNOBS)
    assert plan.plan_hash == make_plan(profile, lock, knobs, KNOBS).plan_hash  # the hash does not move


def test_require_any_is_met_by_a_profile_default(profile, lock):
    p = dataclasses.replace(profile, require_any=["query"], input_defaults={"searchQuery": "gadgets"})
    assert make_plan(p, lock, {"limit": "5"}, KNOBS).input["searchQuery"] == "gadgets"


def test_require_any_refuses_before_the_limit_is_resolved(profile, lock):
    # exit 2 (fix the input) is not masked by exit 3 (no limit to project from)
    p = dataclasses.replace(profile, require_any=["query"])
    with pytest.raises(HarnessError) as e:
        make_plan(p, dataclasses.replace(lock, input_schema={}), {}, KNOBS)
    assert e.value.code == EXIT_USAGE and "query" in e.value.msg


def test_revalidate_refuses_a_stored_plan_without_the_required_knobs(profile, lock):
    from nix_apify.runner import revalidate_plan

    plan = make_plan(profile, lock, {"limit": "5"}, KNOBS)  # planned before the profile required it
    with pytest.raises(HarnessError) as e:
        revalidate_plan(plan, dataclasses.replace(profile, require_any=["query", "urls"]), lock)
    assert e.value.code == EXIT_USAGE and "query" in e.value.msg
