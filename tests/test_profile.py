import dataclasses
import json
from pathlib import Path

import pytest

from nix_apify.errors import EXIT_DRIFT, EXIT_USAGE, HarnessError
from nix_apify.profile import load_lock, load_profile, validate_against_lock

FIX = Path(__file__).parent / "fixtures" / "profiles"
PROFILE = FIX / "widget-finder.toml"
LOCK = FIX / "widget-finder.lock.json"


def _profile_with(tmp_path, old, new):
    p = tmp_path / "p.toml"
    text = PROFILE.read_text()
    assert old in text
    p.write_text(text.replace(old, new))
    return p


def test_load_profile_valid():
    p = load_profile(PROFILE)
    assert p.slug == "widget-finder"
    assert (p.actor, p.build, p.record) == ("example/widget-finder", "1.2.3", "widget.v1")
    assert p.cap_usd_per_run == 0.5
    assert p.per_item_events == ["widget-result", "widget-detail"]
    assert p.input_defaults == {"withDetails": True}
    assert p.aliases == {"query": "searchQuery", "limit": "maxItems", "urls": "startUrls"}
    assert p.map["weight_g"] == "weightGrams|int"
    assert "drop" not in p.map
    assert p.drop == ["internalBlobUrl"]


@pytest.mark.parametrize("value", ["latest", "LATEST", "Latest"])
def test_profile_build_latest_refused(tmp_path, value):
    with pytest.raises(HarnessError) as e:
        load_profile(_profile_with(tmp_path, 'build  = "1.2.3"', f'build  = "{value}"'))
    assert e.value.code == EXIT_USAGE == 2


def test_profile_requires_limit_alias(tmp_path):
    with pytest.raises(HarnessError) as e:
        load_profile(_profile_with(tmp_path, 'limit = "maxItems"\n', ""))
    assert e.value.code == 2
    assert "limit" in e.value.msg


def test_profile_rejects_unknown_key(tmp_path):
    p = tmp_path / "p.toml"
    p.write_text(PROFILE.read_text() + "\nsurprise = 1\n")
    with pytest.raises(HarnessError) as e:
        load_profile(p)
    assert e.value.code == 2


def test_lock_round_trip():
    lock = load_lock(LOCK)
    raw = json.loads(LOCK.read_text())
    assert raw.pop("lock_version") == 2  # the file format, not a field of the loaded lock
    # a PPE lock carries no compute fields; they load as None
    compute_only = {"compute_unit_usd": None, "owner_user_id": None}
    assert dataclasses.asdict(lock) == {**raw, **compute_only}
    assert lock.events == {"widget-result": 0.002, "widget-detail": 0.004}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("start_fee_usd"),
        lambda d: d.pop("price_tier"),
        lambda d: d.update(input_schema_sha256="abc"),
        lambda d: d.update(locked_at="yesterday"),
        lambda d: d["events"].update(x=-1),
        lambda d: d.update(extra=1),
    ],
)
def test_lock_schema_rejects(tmp_path, mutate):
    d = json.loads(LOCK.read_text())
    mutate(d)
    p = tmp_path / "l.lock.json"
    p.write_text(json.dumps(d))
    with pytest.raises(HarnessError) as e:
        load_lock(p)
    assert e.value.code == 2


def test_profile_build_matches_lock():
    validate_against_lock(load_profile(PROFILE), load_lock(LOCK))


def test_profile_build_must_match_lock(tmp_path):
    p = load_profile(_profile_with(tmp_path, 'build  = "1.2.3"', 'build  = "1.2.4"'))
    with pytest.raises(HarnessError) as e:
        validate_against_lock(p, load_lock(LOCK))
    assert e.value.code == EXIT_DRIFT == 5


def test_profile_event_missing_from_lock(tmp_path):
    p = load_profile(_profile_with(tmp_path, '"widget-detail"', '"widget-bogus"'))
    with pytest.raises(HarnessError) as e:
        validate_against_lock(p, load_lock(LOCK))
    assert e.value.code == 2
    assert "widget-bogus" in e.value.msg


def test_profile_empty_events_refused(tmp_path):
    p = _profile_with(
        tmp_path, 'events = { result = "widget-result", detail = "widget-detail" }', "events = {}"
    )
    with pytest.raises(HarnessError) as e:
        load_profile(p)
    assert e.value.code == 2


def test_unknown_transform_names_field_and_transform(tmp_path):
    p = _profile_with(tmp_path, "weightGrams|int", "weightGrams|ini")
    with pytest.raises(HarnessError) as e:
        load_profile(p)
    assert e.value.code == EXIT_USAGE and "weight_g" in e.value.msg and "ini" in e.value.msg


def test_malformed_coalesce_refused(tmp_path):
    p = _profile_with(tmp_path, '"weightGrams|int"', '"coalesce(a|int"')
    with pytest.raises(HarnessError) as e:
        load_profile(p)
    assert e.value.code == EXIT_USAGE and "weight_g" in e.value.msg


@pytest.mark.parametrize(
    "spec", ["internalBlobUrl", "coalesce(x,internalBlobUrl)|lower", "internalBlobUrl.sub"]
)
def test_map_referencing_dropped_path_refused(tmp_path, spec):
    p = _profile_with(tmp_path, '"weightGrams|int"', f'"{spec}"')
    with pytest.raises(HarnessError) as e:
        load_profile(p)
    assert e.value.code == EXIT_USAGE and "weight_g" in e.value.msg and "internalBlobUrl" in e.value.msg


def test_whole_object_map_covering_dropped_path_refused(tmp_path):
    p = _profile_with(tmp_path, 'fields = ["internalBlobUrl"]', 'fields = ["media.videoFileUrl"]')
    p2 = _profile_with(tmp_path, '"weightGrams|int"', '"media"')
    p.write_text(p2.read_text().replace('fields = ["internalBlobUrl"]', 'fields = ["media.videoFileUrl"]'))
    with pytest.raises(HarnessError) as e:
        load_profile(p)
    assert e.value.code == EXIT_USAGE and "media.videoFileUrl" in e.value.msg


# --- I2 / R40: a build pin is a build NUMBER, never a moving tag ----------------------------
BAD_BUILDS = ["beta", "latest", "stable", " 1.2.3", "1.2.3 ", "1.2.3\n", "1", "1.2.3.4", "v1.2.3", "١.٢.٣"]


@pytest.mark.parametrize("value", BAD_BUILDS)
def test_profile_build_tag_refused(tmp_path, value):
    with pytest.raises(HarnessError) as e:
        load_profile(_profile_with(tmp_path, 'build  = "1.2.3"', f"build  = {json.dumps(value)}"))
    assert e.value.code == EXIT_USAGE and "build" in e.value.msg


@pytest.mark.parametrize("value", ["1.2.3", "0.0", "10.20.30"])
def test_profile_build_number_accepted(tmp_path, value):
    p = load_profile(_profile_with(tmp_path, 'build  = "1.2.3"', f'build  = "{value}"'))
    assert p.build == value


@pytest.mark.parametrize("value", BAD_BUILDS)
def test_lock_build_number_tag_refused(tmp_path, value):
    d = json.loads(LOCK.read_text())
    d["build_number"] = value
    p = tmp_path / "l.lock.json"
    p.write_text(json.dumps(d))
    with pytest.raises(HarnessError) as e:
        load_lock(p)
    assert e.value.code == EXIT_USAGE and "build" in e.value.msg


@pytest.mark.parametrize("value", ["1.2.3", "0.0"])
def test_lock_build_number_accepted(tmp_path, value):
    d = json.loads(LOCK.read_text())
    d["build_number"] = value
    p = tmp_path / "l.lock.json"
    p.write_text(json.dumps(d))
    assert load_lock(p).build_number == value


def test_build_pattern_one_source():
    from nix_apify.config import schema_path
    from nix_apify.profile import BUILD_RE

    profile = json.loads(schema_path("actor-profile.v1.json").read_text())["properties"]["build"]
    v1, v2 = (
        json.loads(schema_path(f"actor-lock.v{n}.json").read_text())["properties"]["build_number"]
        for n in (1, 2)
    )
    assert profile["pattern"] == v1["pattern"] == v2["pattern"] == "^" + BUILD_RE.pattern + "$"


def test_record_name_pattern_one_source():
    from nix_apify.config import schema_path
    from nix_apify.profile import RECORD_RE

    profile = json.loads(schema_path("actor-profile.v1.json").read_text())["properties"]["record"]
    manifest = json.loads(schema_path("actor-manifest.v1.json").read_text())
    contract = manifest["properties"]["contract"]["properties"]["name"]
    assert profile["pattern"] == contract["pattern"] == "^" + RECORD_RE.pattern + "$"


@pytest.mark.parametrize(
    "record",
    ["../widget.v1", "widget/../../x", "/abs", ".hidden", "a\\b", "widget.v1\n", "", "-dash", "a b", "wíd"],
)
def test_record_must_be_a_plain_file_name(tmp_path, record):
    # it becomes a path part: records/<record>.json and <data root>/records/<record>/<slug>/
    text = PROFILE.read_text().replace('record = "widget.v1"', f"record = {json.dumps(record)}")
    p = tmp_path / "widget-finder.toml"
    p.write_text(text)
    with pytest.raises(HarnessError) as e:
        load_profile(p)
    assert e.value.code == EXIT_USAGE


@pytest.mark.parametrize("record", ["widget.v1", "Widget_2.v10", "a", "item-v1"])
def test_record_plain_names_load(tmp_path, record):
    p = tmp_path / "widget-finder.toml"
    p.write_text(PROFILE.read_text().replace('record = "widget.v1"', f'record = "{record}"'))
    assert load_profile(p).record == record


def test_lock_minimal_max_charge_nullable():
    assert load_lock(LOCK).minimal_max_total_charge_usd is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("minimal_max_total_charge_usd"),
        lambda d: d.update(minimal_max_total_charge_usd=-1),
        lambda d: d.update(minimal_max_total_charge_usd="0.5"),
    ],
)
def test_lock_minimal_max_charge_schema(tmp_path, mutate):
    d = json.loads(LOCK.read_text())
    mutate(d)
    p = tmp_path / "l.lock.json"
    p.write_text(json.dumps(d))
    with pytest.raises(HarnessError) as e:
        load_lock(p)
    assert e.value.code == EXIT_USAGE


def _profile_with_map(tmp_path, map_lines: str, drop: str = ""):
    base = (
        (Path(__file__).parent / "fixtures" / "profiles" / "widget-finder.toml").read_text().split("[map]")[0]
    )
    p = tmp_path / "widget-finder.toml"
    p.write_text(base + "[map]\n" + map_lines + (f"\n[map.drop]\nfields = [{drop}]\n" if drop else ""))
    return p


def test_coalesce_arm_unknown_transform_refused_at_load(tmp_path):
    from nix_apify.errors import EXIT_USAGE, HarnessError
    from nix_apify.profile import load_profile

    with pytest.raises(HarnessError) as e:
        load_profile(_profile_with_map(tmp_path, 'id = "coalesce(a, b|nope)"\n'))
    assert e.value.code == EXIT_USAGE and "nope" in e.value.msg


def test_coalesce_arm_pipeline_reading_a_dropped_path_refused(tmp_path):
    from nix_apify.errors import EXIT_USAGE, HarnessError
    from nix_apify.profile import load_profile

    # the exact dropped path behind a pipe: only a per-arm parse sees `secret`, not `secret|first`
    path = _profile_with_map(tmp_path, 'id = "coalesce(a|lower, secret|first)"\n', '"secret"')
    with pytest.raises(HarnessError) as e:
        load_profile(path)
    assert e.value.code == EXIT_USAGE and "drop" in e.value.msg


@pytest.mark.parametrize("spec", ["@run.nope", "coalesce(a, @actor.name)", "@finishedAt"])
def test_unreserved_at_source_refused_at_load(tmp_path, spec):
    with pytest.raises(HarnessError) as e:
        load_profile(_profile_with_map(tmp_path, f'id = "id"\nseen = "{spec}"\n'))
    assert e.value.code == EXIT_USAGE and "seen" in e.value.msg


def test_run_context_sources_load(tmp_path):
    p = load_profile(
        _profile_with_map(
            tmp_path,
            'id = "id"\nseen = "@run.observed_at"\nrun = "coalesce(@run.id, x)"\nby = "@actor.slug"\n',
        )
    )
    assert p.map["seen"] == "@run.observed_at"
