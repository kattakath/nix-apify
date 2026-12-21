"""pipelines/<name>.toml (pipeline.v1): load-time rules, offline."""

import json
import shutil
from pathlib import Path

import pytest

from nix_apify.config import load_harness
from nix_apify.errors import EXIT_COST, EXIT_USAGE, HarnessError
from nix_apify.pipeline import (
    enrich_plan,
    exported,
    gate_export,
    load_pipeline,
    load_pipeline_plan,
    make_pipeline_plan,
    pipeline_names,
    write_pipeline_plan,
)

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "example_consumer"


@pytest.fixture
def consumer(tmp_path) -> Path:
    dst = tmp_path / "consumer"
    shutil.copytree(EXAMPLE, dst)
    return dst


def _load(root: Path, name: str = "beta-details"):
    return load_pipeline(root, name, load_harness(root / "harness.toml").knobs)


def _edit(path: Path, old: str, new: str) -> None:
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))


def test_example_pipeline_loads():
    p = _load(EXAMPLE)
    assert (p.name, p.source.slug, p.enrich.slug) == ("beta-details", "beta", "gamma")
    assert (p.rules.url_field, p.rules.join, p.rules.url_item) == ("url", "id", "string")
    assert p.rules.default == "source" and p.rules.fields == {"duration_s": "enrich", "tags": "enrich"}
    assert pipeline_names(EXAMPLE) == ["beta-details"]


def test_url_item_request_when_the_urls_property_takes_objects(consumer):
    lock = consumer / "actors" / "gamma.lock.json"
    raw = json.loads(lock.read_text())
    raw["input_schema"]["properties"]["startUrls"]["items"] = {"type": "object"}
    lock.write_text(json.dumps(raw))
    assert _load(consumer).rules.url_item == "request"


@pytest.mark.parametrize(
    "file, old, new, words",
    [
        ("pipelines/beta-details.toml", 'enrich    = "gamma"', 'enrich    = "delta"', "delta"),
        ("pipelines/beta-details.toml", 'enrich    = "gamma"', 'enrich    = "beta"', "itself"),
        ("pipelines/beta-details.toml", 'enrich    = "gamma"', 'enrich    = "alpha"\n#', None),  # ok
        ("actors/gamma.toml", 'urls  = "startUrls"\n', "", "urls"),
        ("pipelines/beta-details.toml", 'url_field = "url"', 'url_field = "nope"', "url_field"),
        ("pipelines/beta-details.toml", 'join      = "id"', 'join      = "nope"', "join"),
        ("pipelines/beta-details.toml", 'tags       = "enrich"', 'nope       = "enrich"', "nope"),
        ("pipelines/beta-details.toml", 'default = "source"', 'default = "both"', "default"),
        ("pipelines/beta-details.toml", "[precedence]", "surprise = 1\n[precedence]", "surprise"),
    ],
)
def test_load_refusals_exit_2(consumer, file, old, new, words):
    _edit(consumer / file, old, new)
    if words is None:
        assert _load(consumer).enrich.slug == "alpha"
        return
    with pytest.raises(HarnessError) as e:
        _load(consumer)
    assert e.value.code == EXIT_USAGE and words in e.value.msg


def test_pipeline_named_like_a_profile_refused(consumer):
    shutil.copy(consumer / "pipelines" / "beta-details.toml", consumer / "pipelines" / "alpha.toml")
    with pytest.raises(HarnessError) as e:
        _load(consumer, "alpha")
    assert e.value.code == EXIT_USAGE and "profile" in e.value.msg


def test_contract_must_declare_an_optional_enrich_label(consumer):
    contract = consumer / "records" / "widget.v1.json"
    raw = json.loads(contract.read_text())
    raw["required"].append("enrich")
    contract.write_text(json.dumps(raw))
    with pytest.raises(HarnessError) as e:
        _load(consumer)
    assert e.value.code == EXIT_USAGE and "enrich" in e.value.msg  # a required label: every profile breaks
    del raw["properties"]["enrich"]
    raw["required"].remove("enrich")
    contract.write_text(json.dumps(raw))
    with pytest.raises(HarnessError) as e:
        _load(consumer)
    assert e.value.code == EXIT_USAGE and "enrich" in e.value.msg


def test_a_profile_mapping_the_label_field_refused(consumer):
    _edit(
        consumer / "actors" / "gamma.toml",
        'tags        = "labels|list"',
        'tags        = "labels|list"\nenrich = "x"',
    )
    with pytest.raises(HarnessError) as e:
        _load(consumer)
    assert e.value.code == EXIT_USAGE and "enrich" in e.value.msg


def test_different_record_contracts_refused(consumer):
    shutil.copy(consumer / "records" / "widget.v1.json", consumer / "records" / "widget.v2.json")
    _edit(consumer / "actors" / "gamma.toml", 'record = "widget.v1"', 'record = "widget.v2"')
    with pytest.raises(HarnessError) as e:
        _load(consumer)
    assert e.value.code == EXIT_USAGE and "record contract" in e.value.msg


def test_urls_property_neither_strings_nor_objects_refused(consumer):
    lock = consumer / "actors" / "gamma.lock.json"
    raw = json.loads(lock.read_text())
    raw["input_schema"]["properties"]["startUrls"]["items"] = {"type": "integer"}
    lock.write_text(json.dumps(raw))
    with pytest.raises(HarnessError) as e:
        _load(consumer)
    assert e.value.code == EXIT_USAGE and "startUrls" in e.value.msg


def test_missing_pipeline_file_exit_2(consumer):
    with pytest.raises(HarnessError) as e:
        _load(consumer, "nope")
    assert e.value.code == EXIT_USAGE


def test_pipeline_plan_projects_both_runs_and_round_trips(tmp_path):
    p = _load(EXAMPLE)
    knobs = load_harness(EXAMPLE / "harness.toml").knobs
    pp = make_pipeline_plan(p, {}, knobs)
    assert pp.n == pp.source.limit == 10  # beta's schema default
    worst = enrich_plan(p, [f"u{i}" for i in range(10)])
    assert worst.input["count"] == 10 and worst.input["startUrls"][0] == "u0"
    assert pp.enrich_projected_usd == worst.projected_usd
    assert pp.total_projected_usd == pytest.approx(pp.source.projected_usd + worst.projected_usd)
    assert make_pipeline_plan(p, {}, knobs).pipeline_hash == pp.pipeline_hash  # deterministic
    assert make_pipeline_plan(p, {"limit": "3"}, knobs).pipeline_hash != pp.pipeline_hash
    path = write_pipeline_plan(tmp_path, pp)
    assert path.name == f"{pp.pipeline_hash}.pipeline.json"
    assert load_pipeline_plan(tmp_path, pp.pipeline_hash) == pp


def test_pipeline_hash_moves_with_the_rules(consumer):
    knobs = load_harness(consumer / "harness.toml").knobs
    before = make_pipeline_plan(_load(consumer), {}, knobs).pipeline_hash
    _edit(consumer / "pipelines" / "beta-details.toml", 'default = "source"', 'default = "enrich"')
    assert make_pipeline_plan(_load(consumer), {}, knobs).pipeline_hash != before


def test_enrich_worst_case_over_its_cap_exit_3(consumer):
    _edit(consumer / "actors" / "gamma.toml", "cap_usd_per_run = 0.50", "cap_usd_per_run = 0.00006")
    knobs = load_harness(consumer / "harness.toml").knobs
    with pytest.raises(HarnessError) as e:
        make_pipeline_plan(_load(consumer), {}, knobs)
    assert e.value.code == EXIT_COST and "gamma" in e.value.msg


def test_a_source_plan_with_no_limit_refused_exit_3(monkeypatch):
    # a compute source plans limit 0 (bounded by its timeout); then N, and so the enrich run, is unbounded
    import dataclasses

    from nix_apify import pipeline as mod

    real = mod.make_plan
    monkeypatch.setattr(mod, "make_plan", lambda *a: dataclasses.replace(real(*a), limit=0))
    with pytest.raises(HarnessError) as e:
        make_pipeline_plan(_load(EXAMPLE), {}, load_harness(EXAMPLE / "harness.toml").knobs)
    assert e.value.code == EXIT_COST and "no limit" in e.value.msg


def test_golden_cases_use_the_exported_pipeline_shape():
    # golden/enrich/*/case.json carries the pipeline exactly as `profiles export` writes it
    shape = {**exported(_load(EXAMPLE)), "gate": gate_export(load_harness(EXAMPLE / "harness.toml"))}
    fixed = ("label_field", "label_values", "encoding")
    for case in sorted((ROOT / "golden" / "enrich").glob("*/case.json")):
        pipeline = json.loads(case.read_text())["pipeline"]
        assert set(pipeline) == set(shape), case.parent.name
        assert {k: pipeline[k] for k in fixed} == {k: shape[k] for k in fixed}
        assert set(pipeline["gate"]) == set(shape["gate"])
        assert {k: pipeline["gate"][k] for k in ("stage", "order")} == {
            k: shape["gate"][k] for k in ("stage", "order")
        }


@pytest.mark.parametrize(
    "editor, kind",
    [("stringList", "string"), ("requestListSources", "request")],
)
def test_url_item_from_the_editor_when_the_array_has_no_items(consumer, editor, kind):
    lock = consumer / "actors" / "gamma.lock.json"
    raw = json.loads(lock.read_text())
    prop = raw["input_schema"]["properties"]["startUrls"]
    prop.pop("items", None)
    prop["editor"] = editor
    lock.write_text(json.dumps(raw))
    assert _load(consumer).rules.url_item == kind


def test_the_editor_wins_over_items_type(consumer):
    lock = consumer / "actors" / "gamma.lock.json"
    raw = json.loads(lock.read_text())
    prop = raw["input_schema"]["properties"]["startUrls"]
    prop["items"], prop["editor"] = {"type": "string"}, "requestListSources"
    lock.write_text(json.dumps(raw))
    assert _load(consumer).rules.url_item == "request"


def test_no_editor_and_no_items_names_the_repin_command(consumer):
    lock = consumer / "actors" / "gamma.lock.json"
    raw = json.loads(lock.read_text())
    raw["input_schema"]["properties"]["startUrls"] = {"type": "array"}
    lock.write_text(json.dumps(raw))
    with pytest.raises(HarnessError) as e:
        _load(consumer)
    assert e.value.code == EXIT_USAGE
    assert f"profile repin gamma --build {raw['build_number']}" in e.value.msg
