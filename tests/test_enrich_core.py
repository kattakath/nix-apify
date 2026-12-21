"""The [enrich] pure core against the language-neutral golden set (golden/enrich/), plus canonical JSON."""

import json
from pathlib import Path

import pytest

from nix_apify.canonical import CanonicalError, dumps
from nix_apify.enrich import derive_urls, enrich_input, gate_of, merge, rules_of

GOLDEN = Path(__file__).resolve().parent.parent / "golden" / "enrich"
CASES = sorted(p.name for p in GOLDEN.iterdir() if p.is_dir())


def _jsonl(path: Path) -> list:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_the_golden_set_has_its_cases():
    assert CASES == [
        "basic",
        "encoding",
        "gate_enrich_term",
        "gate_order",
        "gate_thin_source",
        "join_edges",
        "key_order",
        "request_no_limit",
        "zero_urls",
    ]


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, list | dict):
        for x in value.values() if isinstance(value, dict) else value:
            yield from _strings(x)


def stub_hook(stub):
    """The golden stand-in for the consumer's filter hook (README: `filter_stub`)."""

    def hook(line):
        hit = any(t in s for s in _strings(line) for t in stub["deny_terms"])
        return (not hit, [stub["rule"]] if hit else [])

    return hook


@pytest.mark.parametrize("name", CASES)
def test_golden_case_byte_for_byte(name):
    case_dir = GOLDEN / name
    case = json.loads((case_dir / "case.json").read_text(encoding="utf-8"))
    source, enriched = _jsonl(case_dir / "source.jsonl"), _jsonl(case_dir / "enrich.jsonl")
    rules = rules_of(case["pipeline"])
    n = case["pipeline"]["source_limit_default"]  # N: no case passes a limit knob
    urls = derive_urls(source, rules.url_field, n)
    inp = (
        enrich_input(case["enrich_input"]["defaults"], case["enrich_input"]["aliases"], rules.url_item, urls)
        if urls
        else None
    )
    expected = case_dir / "expected"
    assert dumps(inp) + "\n" == (expected / "enrich_run_input.json").read_text(encoding="utf-8")
    if not urls:
        assert enriched == []  # no url: no enrich run, so no enrich records
    g, stub = case["pipeline"]["gate"], case["filter_stub"]
    gate = gate_of(stub_hook(stub) if stub else None, g["require_any"], g["require_rule"])
    out = merge(source, enriched, rules, case["contract"], gate)
    assert "".join(out.lines) == (expected / "merged.jsonl").read_text(encoding="utf-8")
    assert "".join(out.rejects) == (expected / "rejects.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "value, text",
    [
        (5.0, "5"),
        (0.00001, "0.00001"),
        (1.5e-7, "1.5e-7"),
        (1e21, "1e+21"),
        (1e20, "100000000000000000000"),
        (-0.0, "0"),
        (0.1, "0.1"),
        (123456789.125, "123456789.125"),
        ('a\u0001"\\\n é', '"a\\u0001\\"\\\\\\n é"'),
        ({"b": 1, "a": [True, None]}, '{"a":[true,null],"b":1}'),
        ({"\U0001f600": 1, "ｚ": 2}, '{"\U0001f600":1,"ｚ":2}'),  # UTF-16 order, not code points
    ],
)
def test_canonical_layout(value, text):
    assert dumps(value) == text


@pytest.mark.parametrize("value", [2**53, -(2**53), float("nan"), float("inf"), "\ud800", {1: 2}, object()])
def test_canonical_refuses(value):
    with pytest.raises(CanonicalError):
        dumps(value)


def test_derive_urls_skips_non_strings_dedupes_and_stops_at_n():
    rows = [{"u": "a"}, {"u": ""}, {"u": None}, {"u": 3}, {"u": "a"}, {}, {"u": "b"}, {"u": "c"}]
    assert derive_urls(rows, "u", 2) == ["a", "b"]
    assert derive_urls(rows, "u", 10) == ["a", "b", "c"]


def test_rules_of_refuses_an_unknown_side_or_url_item():
    base = json.loads((GOLDEN / "basic" / "case.json").read_text())["pipeline"]
    for bad in ({"precedence": {"default": "both", "fields": {}}}, {"url_item": "list"}):
        with pytest.raises(ValueError):
            rules_of({**base, **bad})
