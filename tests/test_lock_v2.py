"""actor-lock.v2: the lock keeps the validation core of the upstream input schema, never its prose."""

import copy
import json
import shutil
from pathlib import Path

import jsonschema
import pytest
from stub_api import fixture
from test_profile_add import ACTOR_PATH, BUILD_PATH, DATASET, KNOBS, NAME, NOW, _build

from nix_apify import cli
from nix_apify.api import ApifyApi
from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.profile import load_lock, rewrite_lock
from nix_apify.profile_add import _canonical_hash, add, check
from nix_apify.schema_scrub import LOCK_VERSION, scrub_schema

FIX = Path(__file__).parent / "fixtures" / "profiles"
NAMES = ("Jane", "John", "Roe")  # stand-ins for a real person's name in upstream prose

PROSE = {
    "title": "Jane Roe's widget finder",
    "description": "Maintained by John Doe",
    "schemaVersion": 1,
    "type": "object",
    "properties": {
        "query": {
            "title": "Query",
            "type": "string",
            "description": "e.g. Jane Roe",
            "prefill": "Jane Roe",
            "example": "Jane",
            "examples": ["John"],
            "editor": "textfield",
            "default": "Jane Roe",
            "minLength": 1,
        },
        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10, "sectionCaption": "Jane"},
        "flag": {"type": "boolean", "default": True, "description": "John"},
        "mode": {"type": "string", "enum": ["a", "b"], "enumTitles": ["Jane mode", "John mode"]},
        "title": {"type": "string", "description": "a field literally named title (Jane)"},
        "urls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"url": {"type": "string", "pattern": "^https://"}},
                "required": ["url"],
                "description": "Jane",
            },
            "prefill": [{"url": "https://jane.example"}],
            "default": [{"url": "https://jane.example"}],
        },
        "either": {"anyOf": [{"type": "string", "title": "Jane"}, {"type": "null", "description": "John"}]},
        "ref": {"$ref": "#/$defs/x"},
    },
    "required": ["query"],
    "$defs": {"x": {"type": "string", "maxLength": 3, "description": "Roe"}},
}

SCRUBBED = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
        "flag": {"type": "boolean", "default": True},
        "mode": {"type": "string", "enum": ["a", "b"]},
        "title": {"type": "string"},
        "urls": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"url": {"type": "string", "pattern": "^https://"}},
                "required": ["url"],
            },
        },
        "either": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "ref": {"$ref": "#/$defs/x"},
    },
    "required": ["query"],
    "$defs": {"x": {"type": "string", "maxLength": 3}},
}


def test_scrub_keeps_the_validation_core_only():
    assert scrub_schema(PROSE) == SCRUBBED
    assert not any(name in json.dumps(scrub_schema(PROSE)) for name in NAMES)


def test_scrub_is_idempotent():
    assert scrub_schema(SCRUBBED) == SCRUBBED


def test_scrub_keeps_numeric_and_boolean_defaults_only():
    for value, kept in ((10, True), (0.5, True), (False, True), ("x", False), ([1], False), ({}, False)):
        assert ("default" in scrub_schema({"default": value})) is kept


def test_scrub_draft07_shapes():
    full = {
        "items": [{"type": "string", "title": "Jane"}],
        "additionalItems": False,
        "dependencies": {"a": ["b"], "c": {"required": ["d"], "description": "John"}},
        "definitions": {"y": {"type": "integer", "examples": [1]}},
    }
    assert scrub_schema(full) == {
        "items": [{"type": "string"}],
        "additionalItems": False,
        "dependencies": {"a": ["b"], "c": {"required": ["d"]}},
        "definitions": {"y": {"type": "integer"}},
    }


def test_ref_into_defs_survives_the_scrub():
    full = {
        "type": "object",
        "properties": {"q": {"$ref": "#/$defs/short", "description": "Jane"}},
        "$defs": {"short": {"type": "string", "maxLength": 3, "title": "John"}},
    }
    kept = scrub_schema(full)
    assert kept["$defs"]["short"] == {"type": "string", "maxLength": 3}
    for inp in ({"q": "abc"}, {"q": "abcd"}, {"q": 1}):
        assert jsonschema.Draft202012Validator(full).is_valid(inp) == jsonschema.Draft202012Validator(
            kept
        ).is_valid(inp)


REF_ELSEWHERE = {
    "type": "object",
    "properties": {
        "q": {"$ref": "#/x-shared/short"},
        "r": {"$dynamicRef": "#/x-shared/chain"},
    },
    "x-shared": {
        "short": {"type": "string", "maxLength": 3, "description": "Jane", "x-note": "John"},
        "chain": {"$ref": "#/x-other/n"},
    },
    "x-other": {"n": {"type": "integer", "minimum": 1, "title": "Roe"}},
}


def test_ref_into_a_dropped_container_keeps_the_scrubbed_target():
    kept = scrub_schema(REF_ELSEWHERE)
    assert kept["x-shared"] == {"short": {"type": "string", "maxLength": 3}, "chain": {"$ref": "#/x-other/n"}}
    assert kept["x-other"] == {"n": {"type": "integer", "minimum": 1}}  # a chained ref is followed too
    assert not any(name in json.dumps(kept) for name in NAMES)
    assert scrub_schema(kept) == kept  # still idempotent
    for inp in ({"q": "abc"}, {"q": "abcd"}, {"r": 0}, {"r": 2}, {"r": "x"}):
        assert jsonschema.Draft202012Validator(REF_ELSEWHERE).is_valid(
            inp
        ) == jsonschema.Draft202012Validator(kept).is_valid(inp)


@pytest.mark.parametrize(
    "ref, where",
    [
        ("#/properties/a/examples/0", "/properties/b/$ref"),  # a value, not a schema
        ("#/nowhere/x", "/properties/b/$ref"),  # nothing there
    ],
)
def test_ref_to_no_schema_is_refused_exit_2_naming_the_ref(ref, where):
    full = {"properties": {"a": {"type": "string", "examples": ["Jane"]}, "b": {"$ref": ref}}}
    with pytest.raises(HarnessError) as e:
        scrub_schema(full)
    assert e.value.code == EXIT_USAGE and where in e.value.msg
    assert "Jane" not in e.value.msg


INPUTS = [
    {},
    {"query": "x"},
    {"query": ""},
    {"query": "x", "limit": 0},
    {"query": "x", "limit": 100},
    {"query": "x", "limit": 101},
    {"query": "x", "limit": "10"},
    {"query": "x", "flag": "yes"},
    {"query": "x", "mode": "a"},
    {"query": "x", "mode": "c"},
    {"query": "x", "title": 1},
    {"query": "x", "urls": [{"url": "https://a"}]},
    {"query": "x", "urls": [{"url": "http://a"}]},
    {"query": "x", "urls": [{}]},
    {"query": "x", "either": None},
    {"query": "x", "either": 1},
    {"query": "x", "ref": "abc"},
    {"query": "x", "ref": "abcd"},
    [],
]


@pytest.mark.parametrize("inp", INPUTS)
def test_scrubbed_schema_accepts_and_rejects_what_the_full_one_does(inp):
    full = jsonschema.Draft202012Validator(PROSE)
    kept = jsonschema.Draft202012Validator(scrub_schema(PROSE))
    assert full.is_valid(inp) == kept.is_valid(inp)


# --- the lock file --------------------------------------------------------------------------------
def _v1_lock(tmp_path, schema=PROSE):
    raw = json.loads((FIX / "widget-finder.lock.json").read_text())
    raw.pop("lock_version", None)
    raw["input_schema"] = copy.deepcopy(schema)
    path = tmp_path / "widget-finder.lock.json"
    path.write_text(json.dumps(raw, sort_keys=True, indent=2) + "\n")
    return path


def test_v1_lock_refused_exit_2_naming_the_migration(tmp_path):
    with pytest.raises(HarnessError) as e:
        load_lock(_v1_lock(tmp_path))
    assert e.value.code == EXIT_USAGE
    assert "profile check --rewrite-lock widget-finder" in e.value.msg


def test_v2_lock_carrying_prose_refused_exit_2(tmp_path):
    path = _v1_lock(tmp_path)
    raw = json.loads(path.read_text())
    raw["lock_version"] = LOCK_VERSION
    path.write_text(json.dumps(raw))
    with pytest.raises(HarnessError) as e:
        load_lock(path)
    assert e.value.code == EXIT_USAGE and "--rewrite-lock" in e.value.msg


def test_rewrite_lock_migrates_offline_and_keeps_everything_else(tmp_path):
    path = _v1_lock(tmp_path)
    before = json.loads(path.read_text())
    assert rewrite_lock(path) is True
    after = json.loads(path.read_text())
    assert after["lock_version"] == LOCK_VERSION
    assert after["input_schema"] == SCRUBBED
    assert {k: v for k, v in after.items() if k not in ("lock_version", "input_schema")} == {
        k: v for k, v in before.items() if k != "input_schema"
    }  # the drift hash (of the FULL upstream schema) and every other field are untouched
    assert not any(name in path.read_text() for name in NAMES)
    load_lock(path)
    text = path.read_text()
    assert rewrite_lock(path) is False and path.read_text() == text  # a second rewrite changes nothing
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_rewrite_lock_refuses_an_invalid_v1_lock(tmp_path):
    path = _v1_lock(tmp_path)
    raw = json.loads(path.read_text())
    del raw["build_id"]
    path.write_text(json.dumps(raw))
    with pytest.raises(HarnessError) as e:
        rewrite_lock(path)
    assert e.value.code == EXIT_USAGE
    assert "lock_version" not in path.read_text()


# --- profile add / profile check -------------------------------------------------------------------
@pytest.fixture
def api(stub_api):
    return ApifyApi("tok-test", stub_api.base, sleep=lambda s: None)


def _prose_build():
    build = _build(DATASET)
    build["data"]["actorDefinition"]["input"] = copy.deepcopy(PROSE)
    build["data"]["actorDefinition"]["input"]["properties"]["query"].pop("default")  # add's alias guess
    return build


def test_add_writes_a_v2_lock_hashing_the_full_upstream_schema(stub_api, api, tmp_path):
    build = _prose_build()
    stub_api.register("GET", ACTOR_PATH, fixture("actor.json"))
    stub_api.register("GET", BUILD_PATH, build)
    _, lock_path = add(NAME, tmp_path, KNOBS, api, now=NOW)
    lock = json.loads(lock_path.read_text())
    upstream = build["data"]["actorDefinition"]["input"]
    assert lock["lock_version"] == LOCK_VERSION
    assert lock["input_schema"] == scrub_schema(upstream)
    assert lock["input_schema_sha256"] == _canonical_hash(upstream)
    assert not any(name in lock_path.read_text() for name in NAMES)
    assert check("widget-finder", tmp_path, api, now=NOW).changed == []  # no drift from the scrub


EXAMPLE = Path(__file__).parents[1] / "examples" / "example_consumer"


def test_cli_rewrite_lock_runs_before_the_token_is_needed(tmp_path, monkeypatch, capsys):
    (tmp_path / "actors").mkdir()
    harness = tmp_path / "harness.toml"
    shutil.copy(EXAMPLE / "harness.toml", harness)
    path = _v1_lock(tmp_path / "actors")
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    code = cli.main(["--harness", str(harness), "profile", "check", "--rewrite-lock", "widget-finder"])
    assert code == EXIT_USAGE  # the live check needs the token; the offline rewrite already happened
    assert json.loads(path.read_text())["lock_version"] == LOCK_VERSION
    assert "rewrote widget-finder.lock.json" in capsys.readouterr().err


@pytest.mark.parametrize("editor", ["stringList", "requestListSources"])
def test_scrub_keeps_an_editor_that_fixes_the_wire_shape(editor):
    full = {"type": "object", "properties": {"u": {"type": "array", "editor": editor, "title": "Urls"}}}
    assert scrub_schema(full) == {"type": "object", "properties": {"u": {"type": "array", "editor": editor}}}


@pytest.mark.parametrize("editor", ["textfield", "json", "select", 7])
def test_scrub_drops_every_other_editor(editor):
    full = {"type": "object", "properties": {"u": {"type": "string", "editor": editor}}}
    assert scrub_schema(full) == {"type": "object", "properties": {"u": {"type": "string"}}}


def test_a_v1_lock_re_migrates_offline_keeping_the_wire_editor(tmp_path):
    schema = {
        "type": "object",
        "properties": {"startUrls": {"type": "array", "editor": "stringList", "description": "x"}},
    }
    path = _v1_lock(tmp_path, schema)
    assert rewrite_lock(path) is True
    kept = json.loads(path.read_text())["input_schema"]["properties"]["startUrls"]
    assert kept == {"type": "array", "editor": "stringList"}
    assert load_lock(path).input_schema["properties"]["startUrls"]["editor"] == "stringList"
