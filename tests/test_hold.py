"""S1: `[filter] require_any` + `require_rule`, a safety-metadata hold after the filter hook (order:
hook -> hold -> contract, operator ruling 2026-12-21)."""

import json
import shutil
import sys
from pathlib import Path

import pytest

from nix_apify import cli
from nix_apify.config import Harness, load_harness
from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.normalize import normalize
from nix_apify.profile import Profile
from nix_apify.transforms import RunContext

FIX = Path(__file__).parent / "fixtures"
EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "example_consumer"
BASE = EXAMPLE / "harness.toml"


def _harness(**kw):
    base = dict(cli="widgets", env_prefix="EXAMPLE", data_env="EXAMPLE_DATA", state_env="EXAMPLE_STATE",
                monthly_usd=5.0, python_path=[FIX], require_any=["rating", "category"], require_rule="H-META")  # fmt: skip
    base.update(kw)
    return Harness(**base)


def _profile():
    return Profile(
        slug="widget-finder", actor="example/widget-finder", build="1.2.3", record="widget.v1",
        cap_usd_per_run=0.5, events={"result": "widget-result"},
        map={"id": "id", "title": "title", "rating": "rating", "category": "category"},
    )  # fmt: skip


ROWS = [
    {"id": "w0", "title": "no metadata"},  # both null -> held
    {"id": "w1", "title": "rated", "rating": 4},  # one present -> filter runs
    {"id": "w2", "title": "empties", "rating": "", "category": []},  # empty string and list -> held
    {"id": "w3", "title": "empty object", "category": {}},  # {} counts as empty -> held
    {"id": "w4", "title": "zero rating", "rating": 0},  # 0 is a value, not empty
    {"id": "w5", "title": "categorised", "category": ["gadget"]},
]


@pytest.fixture
def spy():
    import stub_filter  # noqa: F401  the module normalize's loader will find in sys.modules

    mod = sys.modules["stub_filter"]
    mod.SEEN.clear()
    return mod.SEEN


@pytest.fixture(autouse=True)
def _fixture_path(monkeypatch):
    monkeypatch.syspath_prepend(str(FIX))


def _normalize(tmp_path, harness, rows=ROWS):
    raw = tmp_path / "raw.jsonl"
    raw.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    run = RunContext(run_id="run1", observed_at="2026-12-11T12:01:00Z", slug="widget-finder")
    return normalize(
        raw, _profile(), harness, {"type": "object"}, run=run, out_dir=tmp_path / "o", run_id="run1"
    )


def _lines(p):
    return [json.loads(x) for x in Path(p).read_text(encoding="utf-8").splitlines() if x]


def test_hold_rejects_rows_with_no_safety_metadata_after_the_filter(tmp_path, spy):
    res = _normalize(tmp_path, _harness(filter_entry="stub_filter:spy"))
    rejects = _lines(res.rejects_path)
    held = [r for r in rejects if r["rules"] == ["H-META"]]
    assert [r["id"] for r in held] == ["w0", "w2", "w3"]
    assert held[0] == {"reason": "filter", "rules": ["H-META"], "index": 0, "id": "w0"}
    assert spy == [r["id"] for r in ROWS]  # the hook sees every mapped row, thin ones included
    assert [r["id"] for r in _lines(res.records_path)] == ["w1", "w4", "w5"]
    assert res.rejected == {"filter": 3}


def test_a_thin_row_the_hook_blocks_is_recorded_under_the_hook_rule(tmp_path, spy):
    rows = [{"id": "w7", "title": "blocked widget"}]  # thin AND hard-blocked
    res = _normalize(tmp_path, _harness(filter_entry="stub_filter:spy"), rows)
    assert _lines(res.rejects_path) == [{"reason": "filter", "rules": ["H-TEST"], "index": 0, "id": "w7"}]


def test_hold_works_without_a_filter_entry(tmp_path):
    res = _normalize(tmp_path, _harness(filter_entry=None))
    assert [r["id"] for r in _lines(res.rejects_path)] == ["w0", "w2", "w3"]
    assert res.kept == 3


def test_hold_and_filter_rejections_share_the_reason(tmp_path, spy):
    rows = [*ROWS, {"id": "w6", "title": "blocked widget", "rating": 1}]
    res = _normalize(tmp_path, _harness(filter_entry="stub_filter:spy"), rows)
    assert res.rejected == {"filter": 4}
    assert _lines(res.rejects_path)[-1] == {"reason": "filter", "rules": ["H-TEST"], "index": 6, "id": "w6"}


def test_no_hold_configured_is_unchanged(tmp_path, spy):
    res = _normalize(tmp_path, _harness(filter_entry="stub_filter:spy", require_any=[], require_rule=None))
    assert res.kept == len(ROWS) and spy == [r["id"] for r in ROWS]


def test_hold_field_not_in_the_map_exit_2_names_it(tmp_path):
    with pytest.raises(HarnessError) as e:
        _normalize(tmp_path, _harness(require_any=["rating", "colour"]))
    assert e.value.code == EXIT_USAGE and "colour" in e.value.msg
    assert not (tmp_path / "o").exists()


def test_transform_failure_precedes_the_hold(tmp_path):
    prof = _profile()
    prof.map["rating"] = "rating|int"
    raw = tmp_path / "raw.jsonl"
    raw.write_text(json.dumps({"id": "x", "rating": "many"}) + "\n", encoding="utf-8")
    run = RunContext(run_id="run1", observed_at="2026-12-11T12:01:00Z", slug="widget-finder")
    res = normalize(raw, prof, _harness(), {"type": "object"}, run=run, out_dir=tmp_path / "o", run_id="run1")
    assert res.rejected == {"transform:rating": 1}


# --- harness.toml -------------------------------------------------------------------------------
def _toml(tmp_path, block):
    p = tmp_path / "harness.toml"
    p.write_text(BASE.read_text() + "\n[filter]\n" + block)
    return p


def test_harness_loads_the_hold_without_an_entry(tmp_path):
    h = load_harness(_toml(tmp_path, 'require_any = ["title", "tags"]\nrequire_rule = "H-META"\n'))
    assert h.require_any == ["title", "tags"] and h.require_rule == "H-META" and h.filter_entry is None


@pytest.mark.parametrize(
    "block",
    [
        'require_any = ["title"]\n',  # rule missing
        'require_rule = "H-META"\n',  # fields missing
        'require_any = []\nrequire_rule = "H-META"\n',  # empty list
        'require_any = [""]\nrequire_rule = "H-META"\n',
        'require_any = ["title"]\nrequire_rule = ""\n',
        'python_path = ["hooks"]\n',  # a python_path with no entry to import
        "",  # an empty [filter] table
    ],
)
def test_harness_hold_misconfig_exit_2(tmp_path, block):
    with pytest.raises(HarnessError) as e:
        load_harness(_toml(tmp_path, block))
    assert e.value.code == EXIT_USAGE


@pytest.mark.parametrize("kw", [{"require_rule": None}, {"require_any": []}])
def test_harness_hold_misconfig_refused_in_code(kw):
    with pytest.raises(HarnessError) as e:
        _harness(**kw)
    assert e.value.code == EXIT_USAGE and "require_" in e.value.msg


def test_profile_validate_names_a_hold_field_outside_the_map(tmp_path, monkeypatch, capsys):
    dst = tmp_path / "consumer"
    shutil.copytree(EXAMPLE, dst)
    h = dst / "harness.toml"
    h.write_text(h.read_text() + '\n[filter]\nrequire_any = ["title", "colour"]\nrequire_rule = "H-META"\n')
    assert cli.main(["--harness", str(h), "profile", "validate", "alpha"]) == EXIT_USAGE
    out = capsys.readouterr().out
    assert "alpha:" in out and "colour" in out
    h.write_text(h.read_text().replace('"colour"', '"tags"'))
    assert cli.main(["--harness", str(h), "profile", "validate", "alpha"]) == 0
