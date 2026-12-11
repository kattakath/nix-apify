"""`normalize --no-filter`: ungated records at a distinct path; the filter and the hold are skipped."""

import json
import shutil
from pathlib import Path

import pytest

from nix_apify import cli
from nix_apify.config import Harness
from nix_apify.normalize import normalize
from nix_apify.profile import Profile
from nix_apify.transforms import RunContext

FIX = Path(__file__).parent / "fixtures"
EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "example_consumer"
CONTRACT = {
    "type": "object",
    "properties": {"id": {"type": "string"}, "rating": {"type": ["integer", "null"]}},
}


def _harness(**kw):
    base = dict(cli="widgets", env_prefix="EXAMPLE", data_env="EXAMPLE_DATA", state_env="EXAMPLE_STATE",
                monthly_usd=5.0, python_path=[FIX], filter_entry="stub_filter:spy",
                require_any=["rating", "category"], require_rule="H-META")  # fmt: skip
    base.update(kw)
    return Harness(**base)


def _profile():
    return Profile(
        slug="widget-finder", actor="example/widget-finder", build="1.2.3", record="widget.v1",
        cap_usd_per_run=0.5, events={"result": "widget-result"},
        map={"id": "id", "title": "title", "rating": "rating|int", "category": "category"},
    )  # fmt: skip


ROWS = [
    {"id": "ok", "title": "fine", "rating": 4},
    {"id": "blocked", "title": "blocked widget", "rating": 3},  # the stub filter rejects it
    {"id": "held", "title": "no metadata"},  # require_any holds it
    {"id": "badint", "title": "x", "rating": "many"},  # transform:rating
    {"id": 7, "title": "y", "rating": 2},  # schema: id must be a string
    {"id": "up", "title": "z", "error": "boom"},  # upstream_error
]


@pytest.fixture(autouse=True)
def _fixture_path(monkeypatch):
    monkeypatch.syspath_prepend(str(FIX))


def _run(tmp_path, harness, **kw):
    raw = tmp_path / "raw.jsonl"
    raw.write_text("".join(json.dumps(r) + "\n" for r in ROWS), encoding="utf-8")
    run = RunContext(run_id="run1", observed_at="2026-12-11T12:01:00Z", slug="widget-finder")
    return normalize(raw, _profile(), harness, CONTRACT, run=run, out_dir=tmp_path / "o", run_id="run1", **kw)


def _lines(p):
    return [json.loads(x) for x in Path(p).read_text(encoding="utf-8").splitlines() if x]


def test_filtered_rows_land_in_records_unfiltered_not_records(tmp_path):
    res = _run(tmp_path, _harness(), filtered=False)
    o = tmp_path / "o"
    assert res.records_path == o / "records-unfiltered" / "widget.v1" / "widget-finder" / "run1.jsonl"
    assert res.rejects_path == o / "rejects-unfiltered" / "widget.v1" / "widget-finder" / "run1.jsonl"
    assert [r["id"] for r in _lines(res.records_path)] == ["ok", "blocked", "held"]
    assert not (o / "records").exists() and not (o / "rejects").exists()


def test_transform_schema_and_upstream_rejections_still_apply(tmp_path):
    res = _run(tmp_path, _harness(), filtered=False)
    assert res.rejected == {"transform:rating": 1, "schema:/id": 1, "upstream_error": 1}
    reasons = [r["reason"] for r in _lines(res.rejects_path)]
    assert reasons == ["transform:rating", "schema:/id", "upstream_error"]
    assert res.filtered is False


def test_filter_is_never_imported_or_called(tmp_path):
    import stub_filter

    stub_filter.SEEN.clear()
    _run(tmp_path, _harness(), filtered=False)
    assert stub_filter.SEEN == []


def test_broken_filter_entry_does_not_block(tmp_path):
    res = _run(tmp_path, _harness(filter_entry="no_such_module:f"), filtered=False)
    assert res.kept == 3
    assert not (tmp_path / "o" / "records").exists()


def test_hold_field_outside_the_map_does_not_block(tmp_path):
    assert _run(tmp_path, _harness(require_any=["colour"]), filtered=False).kept == 3


def test_default_is_the_gated_path(tmp_path):
    res = _run(tmp_path, _harness())
    assert res.filtered is True
    assert "records-unfiltered" not in str(res.records_path)
    assert [r["id"] for r in _lines(res.records_path)] == ["ok"]


# --- CLI -----------------------------------------------------------------------------------------
def _consumer(tmp_path, monkeypatch, filter_block=""):
    consumer = tmp_path / "c"
    (consumer / "actors").mkdir(parents=True)
    (consumer / "records").mkdir()
    base = (FIX / "profiles" / "widget-finder.toml").read_text().split("[map]")[0]
    (consumer / "actors" / "widget-finder.toml").write_text(base + '[map]\nid = "id"\ntitle = "title"\n')
    shutil.copy(FIX / "profiles" / "widget-finder.lock.json", consumer / "actors" / "widget-finder.lock.json")
    (consumer / "records" / "widget.v1.json").write_text(json.dumps({"type": "object"}))
    (consumer / "harness.toml").write_text((EXAMPLE / "harness.toml").read_text() + filter_block)
    data = tmp_path / "data"
    (data / "raw" / "widget-finder").mkdir(parents=True)
    rows = [{"id": "w1", "title": "blocked widget"}]
    (data / "raw" / "widget-finder" / "r1.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    (data / "raw" / "widget-finder" / "r1.run.json").write_text(
        json.dumps(
            {"id": "r1", "finished_at": "2026-12-11T12:01:00Z", "act_id": "a", "build_number": "1.2.3"}
        )
    )
    monkeypatch.setenv("EXAMPLE_DATA", str(data))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    return consumer, data


def test_cli_text_first_line_is_unfiltered(tmp_path, monkeypatch, capsys):
    block = f'\n[filter]\nentry = "stub_filter:decide"\npython_path = ["{FIX}"]\n'
    consumer, data = _consumer(tmp_path, monkeypatch, block)
    assert cli.main(["--harness", str(consumer / "harness.toml"), "normalize", "--no-filter", "r1"]) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "UNFILTERED"
    assert "kept: 1" in out and "records-unfiltered" in out
    assert (data / "records-unfiltered" / "widget.v1" / "widget-finder" / "r1.jsonl").exists()
    assert not (data / "records").exists() and not (data / "rejects").exists()


def test_cli_json_has_unfiltered_true(tmp_path, monkeypatch, capsys):
    consumer, _ = _consumer(tmp_path, monkeypatch)
    argv = ["--harness", str(consumer / "harness.toml"), "normalize", "--no-filter", "--json", "r1"]
    assert cli.main(argv) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["unfiltered"] is True and out["kept"] == 1


def test_cli_broken_filter_blocks_gated_but_not_no_filter(tmp_path, monkeypatch, capsys):
    consumer, _ = _consumer(tmp_path, monkeypatch, '\n[filter]\nentry = "no_such_module:f"\n')
    h = str(consumer / "harness.toml")
    assert cli.main(["--harness", h, "normalize", "r1"]) == 7
    capsys.readouterr()
    assert cli.main(["--harness", h, "normalize", "--no-filter", "r1"]) == 0


def test_gated_cli_output_has_no_unfiltered_marker(tmp_path, monkeypatch, capsys):
    consumer, _ = _consumer(tmp_path, monkeypatch)
    assert cli.main(["--harness", str(consumer / "harness.toml"), "normalize", "r1"]) == 0
    assert "UNFILTERED" not in capsys.readouterr().out


def test_refresh_has_no_no_filter_option(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["refresh", "widget-finder", "--no-filter"])
    assert e.value.code == 2
    assert "--no-filter" in capsys.readouterr().err
