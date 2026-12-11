"""`<cli> validate <contract> -`: one JSON object on stdin against schemas/<contract>.json (offline)."""

import io
import json

import pytest

from nix_apify import cli

SECRET = "sk-live-" + "A1b2C3d4" * 12  # a long secret-looking value that must never be echoed


def valid() -> dict:
    return {
        "slug": "widget-scraper",
        "actor": "example/widget-scraper",
        "build": "1.2.3",
        "mapped_fields": ["title", "price"],
        "unmapped_output_fields": ["sku"],
        "dropped": [],
        "knobs_aliased": ["max_items"],
        "knobs_unsupported": [],
        "risks": ["rate limits"],
        "verdict": "ready",
    }


def run(monkeypatch, capsys, stdin: str, contract: str = "profile_review.v1"):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    code = cli.main(["validate", contract, "-"])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_valid_object_exits_0(monkeypatch, capsys):
    code, out, err = run(monkeypatch, capsys, json.dumps(valid()))
    assert code == 0
    assert out.strip() == "valid profile_review.v1"
    assert err == ""


def test_missing_field_exits_2_with_pointer(monkeypatch, capsys):
    doc = valid()
    del doc["verdict"]
    code, out, err = run(monkeypatch, capsys, json.dumps(doc))
    assert code == 2
    assert out == ""
    assert "/verdict: required" in err


def test_bad_verdict_exits_2(monkeypatch, capsys):
    doc = valid()
    doc["verdict"] = "maybe"
    code, _, err = run(monkeypatch, capsys, json.dumps(doc))
    assert code == 2
    assert "/verdict: enum" in err


def test_extra_key_exits_2(monkeypatch, capsys):
    doc = valid()
    doc["extra"] = 1
    code, _, err = run(monkeypatch, capsys, json.dumps(doc))
    assert code == 2
    assert "/: additionalProperties" in err


def test_unknown_contract_exits_1_naming_it(monkeypatch, capsys):
    code, _, err = run(monkeypatch, capsys, "{}", contract="nope.v9")
    assert code == 1
    assert "nope.v9" in err


@pytest.mark.parametrize("contract", ["../harness.v1", "a/b", ".hidden", ""])
def test_contract_name_cannot_escape_schemas(monkeypatch, capsys, contract):
    code, _, err = run(monkeypatch, capsys, "{}", contract=contract)
    assert code == 1
    assert "unknown contract" in err


@pytest.mark.parametrize("text", ["not json", "", "[1, 2]", '"str"', "null", "{} {}", '{"a": 1}\n{"b": 2}'])
def test_non_object_or_non_json_exits_2(monkeypatch, capsys, text):
    code, out, _ = run(monkeypatch, capsys, text)
    assert code == 2
    assert out == ""


def test_values_are_never_echoed(monkeypatch, capsys):
    doc = valid()
    doc["verdict"] = SECRET
    doc["build"] = SECRET
    doc["slug"] = SECRET
    doc["mapped_fields"] = [SECRET, 3]
    doc[SECRET] = SECRET
    code, out, err = run(monkeypatch, capsys, json.dumps(doc))
    assert code == 2
    assert "A1b2C3d4" not in out + err


def test_non_json_does_not_echo_input(monkeypatch, capsys):
    code, out, err = run(monkeypatch, capsys, SECRET)
    assert code == 2
    assert "A1b2C3d4" not in out + err


@pytest.mark.parametrize(
    ("field", "bad"),
    [("slug", "Bad Slug"), ("actor", "no-slash"), ("build", "1.x"), ("risks", "text"), ("dropped", [1])],
)
def test_field_constraints(monkeypatch, capsys, field, bad):
    doc = valid()
    doc[field] = bad
    code, _, err = run(monkeypatch, capsys, json.dumps(doc))
    assert code == 2
    assert f"/{field}" in err


def test_input_supplied_keys_are_never_echoed(monkeypatch, capsys):
    doc = {"events": {SECRET: "x"}}
    code, out, err = run(monkeypatch, capsys, json.dumps(doc), contract="actor-lock.v1")
    assert code == 2
    assert "A1b2C3d4" not in out + err
    assert "/events/*: type" in err


def test_declared_keys_stay_in_pointers(monkeypatch, capsys):
    doc = valid()
    doc["verdict"] = 5
    _, _, err = run(monkeypatch, capsys, json.dumps(doc))
    assert "/verdict: enum" in err


def test_array_indices_are_kept(monkeypatch, capsys):
    doc = valid()
    doc["risks"] = ["ok", 3]
    _, _, err = run(monkeypatch, capsys, json.dumps(doc))
    assert "/risks/1: type" in err


def test_oversize_stdin_exits_2(monkeypatch, capsys):
    big = json.dumps({"risks": ["x" * 1024] * 1100})
    code, out, err = run(monkeypatch, capsys, big)
    assert code == 2
    assert "input too large" in err
    assert out == ""
