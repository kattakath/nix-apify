import json
import shutil
from pathlib import Path

import pytest

from nix_apify import cli
from nix_apify.errors import EXIT_FILTER, EXIT_USAGE, HarnessError
from nix_apify.filter import FilterDecision, load_filter
from nix_apify.normalize import normalize
from nix_apify.profile import Profile
from nix_apify.transforms import RunContext

FIX = Path(__file__).parent / "fixtures"
# the ONE widget contract: the example consumer's (the template's copy is cmp-checked in flake.nix)
CONTRACT_FILE = Path(__file__).parent.parent / "examples" / "example_consumer" / "records" / "widget.v1.json"
CONTRACT = json.loads(CONTRACT_FILE.read_text())


def make_profile(**kw):
    base = dict(
        slug="widget-finder", actor="example/widget-finder", build="1.2.3", record="widget.v1",
        cap_usd_per_run=0.5, events={"result": "widget-result"},
        map={
            "id": "id", "title": "title", "url": "url",
            "duration_s": "stats.length|int", "uploaded_at": "posted|iso8601",
            "hd": "isHd|bool", "tags": "tagList|list",
        },
        drop=["internalBlobUrl"],
    )  # fmt: skip
    base.update(kw)
    return Profile(**base)


class H:
    def __init__(self, tmp, entry=None, python_path=()):
        self.filter_entry = entry
        self.python_path = list(python_path)
        self.require_any = []
        self.require_rule = None
        self.tmp = tmp


def ctx(run_id="run1"):
    return RunContext(run_id=run_id, observed_at="2026-12-11T12:01:00Z", slug="widget-finder")


def run(tmp_path, entry=None, run_id="run1"):
    raw = tmp_path / "raw.jsonl"
    shutil.copy(FIX / "raw" / "widgets.jsonl", raw)
    out = tmp_path / "out"
    h = H(tmp_path, entry, [FIX])
    return normalize(raw, make_profile(), h, CONTRACT, out_dir=out, run_id=run_id, run=ctx(run_id)), out


def lines(p):
    return [json.loads(x) for x in Path(p).read_text(encoding="utf-8").split("\n") if x]


def test_error_rows_rejected(tmp_path):
    res, _ = run(tmp_path)
    rej = lines(res.rejects_path)
    assert {"reason": "upstream_error", "rules": [], "index": 2} in [
        {k: r[k] for k in ("reason", "rules", "index")} for r in rej
    ]
    assert res.rejected["upstream_error"] == 1


def test_mapping_reasons_and_kept(tmp_path):
    res, _ = run(tmp_path)
    assert res.rejected["transform:duration_s"] == 1
    assert res.rejected["schema:/uploaded_at"] == 1  # missing date -> None -> required
    assert res.kept == 2  # w1 and w2 (no filter)
    recs = lines(res.records_path)
    assert recs[0]["duration_s"] == 12 and recs[0]["hd"] is True and recs[0]["tags"] == ["alpha"]


def _norm_rows(tmp_path, rows_text, profile, contract=None, out="o"):
    raw = tmp_path / "rr.jsonl"
    raw.write_text(rows_text, encoding="utf-8")
    return normalize(raw, profile, H(tmp_path, None), contract or {"type": "object"},
                     out_dir=tmp_path / out, run_id="x", run=ctx("x"))  # fmt: skip


def test_each_failure_and_non_list_reject_the_row_as_transform_field(tmp_path):
    p = make_profile(map={"id": "id", "tags": "tags|each(int)"})
    rows = [
        {"id": "a", "tags": ["1", "x"]},  # one bad item rejects the whole row
        {"id": "b", "tags": "notalist"},
        {"id": "c", "tags": ["1", "2"]},
    ]
    res = _norm_rows(tmp_path, "".join(json.dumps(r) + "\n" for r in rows), p)
    assert res.rejected == {"transform:tags": 2}
    assert lines(res.records_path) == [{"id": "c", "tags": [1, 2]}]


def test_dropped_source_path_unreachable_by_whole_object_map(tmp_path):
    p = make_profile(map={"id": "id", "media": "media"}, drop=["media.videoFileUrl"])
    row = {"id": "a", "media": {"videoFileUrl": "https://example.invalid/v", "keep": 1}}
    res = _norm_rows(tmp_path, json.dumps(row) + "\n", p)
    rec = lines(res.records_path)[0]
    assert rec["media"] == {"keep": 1}
    assert "example.invalid/v" not in res.records_path.read_text()


def test_dropped_top_level_path_unreachable_by_coalesce(tmp_path):
    p = make_profile(map={"id": "id", "u": "coalesce(nothere,internalBlobUrl)"}, drop=["internalBlobUrl"])
    res = _norm_rows(tmp_path, json.dumps({"id": "a", "internalBlobUrl": "secret"}) + "\n", p)
    assert lines(res.records_path) == [{"id": "a", "u": None}]


def test_unicode_line_separators_do_not_split_rows(tmp_path):
    p = make_profile(map={"id": "id", "title": "title"})
    rows = [{"id": "a", "title": "x\u2028y\u0085z\x0bw"}, {"id": "b", "title": "ok"}]
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    res = _norm_rows(tmp_path, text, p)
    assert res.kept == 2 and res.rejected == {}
    assert lines(res.records_path)[0]["title"] == "x\u2028y\u0085z\x0bw"


def test_nan_in_raw_row_rejected_not_written(tmp_path):
    p = make_profile(map={"id": "id", "meta": "meta"})
    text = '{"id": "a", "meta": {"v": NaN}}\n{"id": "b", "meta": {}}\n'
    res = _norm_rows(tmp_path, text, p)
    assert res.kept == 1 and res.rejected == {"encode": 1}
    assert "NaN" not in res.records_path.read_text()


def test_transform_failure_of_any_kind_is_a_row_reject(tmp_path):
    p = make_profile(map={"id": "id", "x": "n|minutes_to_s", "y": "t|relative_ago"})
    text = '{"id": "a", "n": "nan", "t": "1 day ago"}\n{"id": "b", "n": 1, "t": "99999999999 years ago"}\n'
    res = _norm_rows(tmp_path, text, p)
    assert res.kept == 0 and res.rejected == {"transform:x": 1, "transform:y": 1}


def test_rejects_renamed_before_records(tmp_path, monkeypatch):
    import os

    order = []
    real = os.replace
    monkeypatch.setattr(
        "nix_apify.normalize.os.replace",
        lambda a, b: (order.append(Path(b).parent.parent.parent.name), real(a, b))[1],
    )
    run(tmp_path)
    assert order == ["rejects", "records"]


def test_failed_publish_leaves_no_records_and_no_tmp(tmp_path, monkeypatch):
    import os

    real = os.replace

    def flaky(a, b):
        if "rejects" in str(b):
            raise OSError("disk full")
        real(a, b)

    monkeypatch.setattr("nix_apify.normalize.os.replace", flaky)
    with pytest.raises(OSError):
        run(tmp_path)
    assert not list(tmp_path.rglob("*.tmp"))
    assert not list((tmp_path / "out" / "records").rglob("*.jsonl"))


def test_filter_rejects_with_rule_ids(tmp_path):
    res, _ = run(tmp_path, entry="stub_filter:decide")
    rej = lines(res.rejects_path)
    f = [r for r in rej if r["reason"] == "filter"]
    assert f == [{"reason": "filter", "rules": ["H-TEST"], "index": 1, "id": "w2"}]
    assert res.kept == 1
    assert res.rejected["filter"] == 1


def test_filter_tuple_normalised(tmp_path):
    res, _ = run(tmp_path, entry="stub_filter:decide_tuple")
    assert res.rejected["filter"] == 1


def test_rejects_carry_no_row_content(tmp_path):
    res, _ = run(tmp_path, entry="stub_filter:decide")
    text = res.rejects_path.read_text()
    assert "blocked widget" not in text and "example.invalid" not in text
    for r in lines(res.rejects_path):
        assert set(r) <= {"reason", "rules", "index", "id"}


def test_filter_import_failure_exit_7_writes_nothing(tmp_path):
    with pytest.raises(HarnessError) as e:
        run(tmp_path, entry="stub_filter:missing_fn")
    assert e.value.code == EXIT_FILTER and "stub_filter:missing_fn" in e.value.msg
    with pytest.raises(HarnessError) as e2:
        run(tmp_path, entry="no_such_module:decide")
    assert e2.value.code == EXIT_FILTER
    assert not (tmp_path / "out").exists()


def test_filter_exception_exit_7_publishes_nothing(tmp_path):
    with pytest.raises(HarnessError) as e:
        run(tmp_path, entry="stub_filter:explode")
    assert e.value.code == EXIT_FILTER
    out = tmp_path / "out"
    assert not out.exists() or not list(out.rglob("*.jsonl"))
    assert not list(tmp_path.rglob("*.tmp"))


def test_idempotent(tmp_path):
    res1, _ = run(tmp_path)
    first = res1.records_path.read_text()
    res2, _ = run(tmp_path)
    assert res2.records_path == res1.records_path
    assert res2.records_path.read_text() == first


def test_output_layout(tmp_path):
    res, out = run(tmp_path, run_id="abc")
    assert res.records_path == out / "records" / "widget.v1" / "widget-finder" / "abc.jsonl"
    assert res.rejects_path == out / "rejects" / "widget.v1" / "widget-finder" / "abc.jsonl"


def test_load_filter_decision_type(tmp_path):
    fn = load_filter("stub_filter:decide", [FIX])
    d = fn({"title": "blocked widget"})
    assert isinstance(d, FilterDecision) and d.keep is False and d.rules == ["H-TEST"]


def test_cli_normalize_stdout_has_no_rows(tmp_path, monkeypatch, capsys):
    consumer = tmp_path / "c"
    (consumer / "actors").mkdir(parents=True)
    (consumer / "records").mkdir()
    base = (FIX / "profiles" / "widget-finder.toml").read_text().split("[map]")[0]
    (consumer / "actors" / "widget-finder.toml").write_text(
        base + '[map]\nid = "id"\ntitle = "title"\nduration_s = "weightGrams|int"\n'
        'uploaded_at = "madeDate|iso8601"\nhd = "isInStock|bool"\n'
    )
    shutil.copy(FIX / "profiles" / "widget-finder.lock.json", consumer / "actors" / "widget-finder.lock.json")
    shutil.copy(CONTRACT_FILE, consumer / "records" / "widget.v1.json")
    shutil.copy(
        Path(__file__).parent.parent / "examples" / "example_consumer" / "harness.toml",
        consumer / "harness.toml",
    )
    data = tmp_path / "data"
    (data / "raw" / "widget-finder").mkdir(parents=True)
    rows = [
        {"id": "w1", "title": "SECRET-TITLE-XYZ", "madeDate": "2026-12-01T10:00:00Z",
         "weightGrams": "5", "isInStock": "yes"},
    ]  # fmt: skip
    (data / "raw" / "widget-finder" / "r1.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    (data / "raw" / "widget-finder" / "r1.run.json").write_text(
        json.dumps(
            {"id": "r1", "finished_at": "2026-12-11T12:01:00Z", "act_id": "a", "build_number": "1.2.3"}
        )
    )
    monkeypatch.setenv("EXAMPLE_DATA", str(data))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    rc = cli.main(["--harness", str(consumer / "harness.toml"), "normalize", "r1"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "SECRET-TITLE-XYZ" not in out
    assert "kept: 1" in out and "r1.jsonl" in out


def test_cli_normalize_unknown_run_exit_2(tmp_path, monkeypatch, capsys):
    consumer = tmp_path / "c"
    consumer.mkdir()
    shutil.copy(
        Path(__file__).parent.parent / "examples" / "example_consumer" / "harness.toml",
        consumer / "harness.toml",
    )
    monkeypatch.setenv("EXAMPLE_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    assert cli.main(["--harness", str(consumer / "harness.toml"), "normalize", "nope"]) == EXIT_USAGE
