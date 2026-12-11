"""Offline tests of the SDK-free extraction (run by `actor push-check` and `nix flake check`)."""

import json
from pathlib import Path

from my_actor.extract import extract

CONTRACT = json.loads((Path(__file__).parent.parent / "records" / "item.v1.json").read_text(encoding="utf-8"))

PAGE = """<!doctype html>
<html><head><title>Widgets</title></head><body>
<h1>Widget catalogue</h1>
<p>Synthetic page, as served from https://example.invalid/widgets</p>
<h2>Blue <em>widget</em></h2>
<h3>Specifications</h3>
</body></html>"""


def test_headings_in_document_order():
    assert extract(PAGE) == [
        {"level": "h1", "text": "Widget catalogue"},
        {"level": "h2", "text": "Blue widget"},
        {"level": "h3", "text": "Specifications"},
    ]


def test_no_headings():
    assert extract("<p>no headings here</p>") == []


def test_records_match_the_contract():
    props = CONTRACT["properties"]
    for item in extract(PAGE):
        assert set(item) == set(CONTRACT["required"]) <= set(props)
        assert item["level"] in props["level"]["enum"]
        assert isinstance(item["text"], str)
