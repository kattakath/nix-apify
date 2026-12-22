"""pipeline run against the stub API: source -> derive -> enrich -> merge, the ledger, the failure paths.
No paid run: every request goes to the loopback stub. The live price check is runner's own (tested in
test_runner.py) and is stubbed out here."""

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nix_apify.api import ApifyApi
from nix_apify.config import load_harness
from nix_apify.errors import EXIT_COST, EXIT_DRIFT, EXIT_UPSTREAM, EXIT_USAGE, HarnessError
from nix_apify.ledger import Ledger
from nix_apify.pipeline import load_pipeline, make_pipeline_plan
from nix_apify.pipeline_run import refresh_pipeline, run_pipeline
from nix_apify.runner import resolve_intent

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "example_consumer"
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
FINISHED = "2026-12-11T12:01:00.000Z"
BETA, GAMMA = "ExBetaActor00002", "ExGammaActor0003"
RUN_B, RUN_G = "betaRun00000001", "gammaRun0000001"
DS_B, DS_G = "betaDataset0001", "gammaDataset001"

BETA_ROWS = [
    {
        "widgetId": "w1",
        "widgetName": "one",
        "href": "https://w.example/1",
        "lengthMinutes": 2,
        "addedAgo": "3 days ago",
        "isHD": True,
        "widgetTags": ["b"],
    },
    {
        "widgetId": "w2",
        "widgetName": "two",
        "href": "https://w.example/2",
        "lengthMinutes": 1,
        "addedAgo": "1 day ago",
        "isHD": False,
        "widgetTags": [],
    },
]
GAMMA_ROWS = [
    {
        "sku": "w1",
        "headline": "ONE (page)",
        "permalink": "https://w.example/1",
        "metrics": {"runtimeSeconds": 125},
        "createdTs": 1765000000,
        "media": {"hd": 1},
        "labels": ["g1", "g2"],
    },
]


def _run(run_id, actor, ds, status="SUCCEEDED", usage=0.01):
    return {
        "data": {
            "id": run_id,
            "actId": actor,
            "status": status,
            "defaultDatasetId": ds,
            "startedAt": "2026-12-11T12:00:01.000Z",
            "finishedAt": FINISHED,
            "usageTotalUsd": usage,
            "chargedEventCounts": {},
        }
    }


RUN_G2 = "gammaRun0000002"


def _wire(
    stub, *, gamma_status="SUCCEEDED", beta_status="SUCCEEDED", beta_rows=BETA_ROWS, gamma_rows=GAMMA_ROWS
):
    """Stateful routes: flip `state` between attempts. Each enrich start gets the next run id."""
    state = {BETA: beta_status, GAMMA: gamma_status, "gamma_runs": [RUN_G, RUN_G2]}

    def start(actor, ds):
        def body(rec):
            run_id = RUN_B if actor == BETA else state["gamma_runs"].pop(0)
            return _run(run_id, actor, ds, "READY", None)

        return body

    def items(rows):
        return lambda rec: rows if int(rec.query.get("offset", 0)) == 0 else []

    for actor, run_ids, ds, rows in (
        (BETA, [RUN_B], DS_B, beta_rows),
        (GAMMA, [RUN_G, RUN_G2], DS_G, gamma_rows),
    ):
        stub.register("POST", f"/acts/{actor}/runs", start(actor, ds), status=201)
        for run_id in run_ids:
            stub.register(
                "GET",
                f"/actor-runs/{run_id}",
                lambda rec, run_id=run_id, actor=actor, ds=ds: _run(run_id, actor, ds, state[actor]),
            )
        stub.register("GET", f"/datasets/{ds}/items", items(rows))
    return state


@pytest.fixture
def env(tmp_path, monkeypatch, stub_api):
    root = tmp_path / "consumer"
    shutil.copytree(EXAMPLE, root)
    monkeypatch.setenv("EXAMPLE_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    monkeypatch.setattr("nix_apify.runner.check_live_prices", lambda *a: None)
    harness = load_harness(root / "harness.toml")
    harness.state_root().mkdir(parents=True)
    ledger = Ledger(harness.state_root() / "ledger.jsonl")
    api = ApifyApi("tok-test", stub_api.base, sleep=lambda s: None)
    p = load_pipeline(root, "beta-details", harness.knobs)
    return root, harness, ledger, api, p


KW = {"now": lambda: NOW, "sleep": lambda s: None, "settle_s": 0.0}


def _lines(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_pipeline_refresh_merges_and_ledgers_both_runs(env, stub_api):
    root, harness, ledger, api, p = env
    _wire(stub_api)
    out = refresh_pipeline(p, {"limit": "5"}, harness, root, api, ledger, **KW)
    # the enrich run got the source's urls, its limit set to their count
    posted = stub_api.calls("POST", f"/acts/{GAMMA}/runs")[0].body
    assert posted == {"count": 2, "startUrls": ["https://w.example/1", "https://w.example/2"]}
    assert out.records_path.name == f"{RUN_B}+{RUN_G}.jsonl"
    assert out.records_path.parent == harness.data_root() / "records" / "widget.v1" / "beta-details"
    rows = {r["id"]: r for r in _lines(out.records_path)}
    assert rows["w1"]["enrich"] == "merged" and rows["w2"]["enrich"] == "missing"
    assert rows["w1"]["title"] == "one"  # default source
    assert rows["w1"]["duration_s"] == 125 and rows["w1"]["tags"] == ["g1", "g2"]  # per-field enrich
    assert out.rejects_path.read_text() == ""
    started = [e for e in ledger.entries() if e["event"] in ("starting", "started")]
    assert {e["pipeline_id"] for e in started} == {out.plan.pipeline_hash}
    assert {e["slug"] for e in started} == {"beta", "gamma"}


def test_rerun_after_an_enrich_failure_reuses_the_source_run(env, stub_api):
    root, harness, ledger, api, p = env
    state = _wire(stub_api, gamma_status="FAILED")
    pp = make_pipeline_plan(p, {"limit": "5"}, harness.knobs)
    with pytest.raises(HarnessError) as e:
        run_pipeline(p, pp, harness, root, api, ledger, **KW)
    assert e.value.code == EXIT_UPSTREAM
    assert not (harness.data_root() / "records" / "widget.v1" / "beta-details").exists()
    state[GAMMA] = "SUCCEEDED"
    out = run_pipeline(p, pp, harness, root, api, ledger, **KW)
    assert len(stub_api.calls("POST", f"/acts/{BETA}/runs")) == 1  # the source run was reused
    assert len(stub_api.calls("POST", f"/acts/{GAMMA}/runs")) == 2
    assert out.source.reused and out.records_path.name == f"{RUN_B}+{RUN_G2}.jsonl"


def test_source_failure_never_starts_the_enrich_run(env, stub_api):
    root, harness, ledger, api, p = env
    _wire(stub_api, beta_status="FAILED")
    with pytest.raises(HarnessError) as e:
        refresh_pipeline(p, {}, harness, root, api, ledger, **KW)
    assert e.value.code == EXIT_UPSTREAM
    assert stub_api.calls("POST", f"/acts/{GAMMA}/runs") == []


def test_no_url_means_no_enrich_run(env, stub_api):
    root, harness, ledger, api, p = env
    _wire(stub_api, beta_rows=[{**r, "href": ""} for r in BETA_ROWS])  # valid records, no usable url
    out = refresh_pipeline(p, {}, harness, root, api, ledger, **KW)
    assert out.enrich is None and out.records_path.name == f"{RUN_B}+none.jsonl"
    assert stub_api.calls("POST", f"/acts/{GAMMA}/runs") == []
    assert {r["enrich"] for r in _lines(out.records_path)} == {"missing"}


def test_source_month_check_reserves_the_enrich_cap(env, stub_api, monkeypatch):
    root, harness, ledger, api, p = env
    _wire(stub_api)
    # room for one run at its cap (0.50) but not for the pair
    monkeypatch.setattr(type(ledger), "month_to_date", lambda self, now: harness.monthly_usd - 0.75)
    with pytest.raises(HarnessError) as e:
        refresh_pipeline(p, {}, harness, root, api, ledger, **KW)
    assert e.value.code == EXIT_COST and "reserved" in e.value.msg
    assert stub_api.calls("POST", f"/acts/{BETA}/runs") == []


def test_a_changed_pipeline_refuses_its_old_plan(env, stub_api):
    root, harness, ledger, api, p = env
    pp = make_pipeline_plan(p, {}, harness.knobs)
    path = root / "pipelines" / "beta-details.toml"
    path.write_text(path.read_text().replace('default = "source"', 'default = "enrich"'))
    p2 = load_pipeline(root, "beta-details", harness.knobs)
    with pytest.raises(HarnessError) as e:
        run_pipeline(p2, pp, harness, root, api, ledger, **KW)
    assert e.value.code == EXIT_DRIFT
    assert stub_api.requests == []


def test_resolving_a_pipeline_intent_keeps_its_pipeline_id(env, stub_api, monkeypatch):
    root, harness, ledger, api, p = env
    _wire(stub_api)
    monkeypatch.setattr("nix_apify.runner._check_run_belongs", lambda *a: None)
    ledger.append(
        {
            "event": "starting",
            "ts": "2026-12-11T12:00:00Z",
            "intent_id": "a" * 32,
            "slug": "beta",
            "plan_hash": "b" * 16,
            "pipeline_id": "c" * 16,
            "build": "2.3.0",
            "projected_usd": 0.1,
            "cap_usd": 0.5,
        }
    )
    resolve_intent(ledger, api, "a" * 32, run_id=RUN_B, lock_for=lambda s: p.source_lock, now=lambda: NOW)
    started = [e for e in ledger.entries() if e["event"] == "started"]
    assert started[0]["pipeline_id"] == "c" * 16


# ---- CLI ---------------------------------------------------------------------------------------------


def test_cli_pipeline_plan_is_offline_then_run_uses_it(env, stub_api, monkeypatch, capsys):
    from nix_apify import cli

    root, harness, ledger, api, p = env
    h = ["--harness", str(root / "harness.toml")]
    assert cli.main([*h, "pipeline", "plan", "beta-details", "--in", "limit=5", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["n"] == 5 and plan["source"] == "beta" and plan["enrich"] == "gamma"
    assert stub_api.requests == []  # offline
    _wire(stub_api)
    monkeypatch.setattr("nix_apify.runner.SETTLE_S", 0.0)
    monkeypatch.setenv("APIFY_TOKEN", "tok-test")
    monkeypatch.setenv("NIX_APIFY_API_BASE", stub_api.base)
    code = cli.main([*h, "pipeline", "run", "--plan-hash", plan["pipeline_hash"], "--json"])
    out = capsys.readouterr()
    assert code == 0, out.err
    summary = json.loads(out.out)
    assert summary["counts"] == {"merged": 1, "missing": 1, "extra": 0, "rejected": 0}
    assert (summary["source_run_id"], summary["enrich_run_id"]) == (RUN_B, RUN_G)
    assert "w.example" not in out.out  # no row content on stdout
    # a second refresh of the same plan reuses both runs: no new start
    assert cli.main([*h, "pipeline", "refresh", "beta-details", "--in", "limit=5"]) == 0
    assert "reused" in capsys.readouterr().out
    assert len(stub_api.calls("POST", f"/acts/{BETA}/runs")) == 1
    assert len(stub_api.calls("POST", f"/acts/{GAMMA}/runs")) == 1


def test_cli_pipeline_unknown_plan_hash_exit_2(env, capsys):
    from nix_apify import cli

    root, *_ = env
    assert (
        cli.main(["--harness", str(root / "harness.toml"), "pipeline", "run", "--plan-hash", "0" * 16]) == 2
    )


# --- gating (operator ruling 2026-12-21): source = hook, no hold; enrich = neither; every line = hook ->
# hold -> contract --------------------------------------------------------------------------------------

GATE_FILTER = """from nix_apify.filter import FilterDecision


def decide(row):
    if row.get("title") == "blocked":
        return FilterDecision(keep=False, rules=["H-BLOCK"])
    if "forbidden" in (row.get("tags") or []):
        return FilterDecision(keep=False, rules=["H-TERM"])
    return FilterDecision(keep=True, rules=[])
"""


def _beta(wid, name, tags):
    return {"widgetId": wid, "widgetName": name, "href": f"https://w.example/{wid[1:]}", "lengthMinutes": 1,
            "addedAgo": "1 day ago", "isHD": False, "widgetTags": tags}  # fmt: skip


def _gamma(wid, labels):
    return {"sku": wid, "headline": wid.upper(), "permalink": f"https://w.example/{wid[1:]}",
            "metrics": {"runtimeSeconds": 60}, "createdTs": 1765000000, "media": {"hd": 0}, "labels": labels}  # fmt: skip


@pytest.fixture
def gated(env, monkeypatch):
    root, _harness, ledger, api, p = env
    (root / "gate_filter_e2e.py").write_text(GATE_FILTER)
    with open(root / "harness.toml", "a") as f:
        f.write('\n[filter]\nentry = "gate_filter_e2e:decide"\npython_path = ["."]\n'
                'require_any = ["tags"]\nrequire_rule = "H-META"\n')  # fmt: skip
    harness = load_harness(root / "harness.toml")
    return root, harness, ledger, api, p


def test_the_gate_runs_on_every_emitted_line_not_on_the_sides(gated, stub_api):
    root, harness, ledger, api, p = gated
    beta = [
        _beta("w1", "one", []),  # thin at the source, filled by the enrich side: ships
        _beta("w2", "two", []),  # thin, no enrich partner: held as a missing line (side source)
        _beta("w3", "three", ["b"]),  # the hard-tier term arrives only with the enrich side's tags
        _beta("w4", "blocked", ["b"]),  # the source-side hook condemns it: no url, no paid enrich
    ]
    gamma = [_gamma("w1", ["g1"]), _gamma("w3", ["forbidden"]), _gamma("w9", [])]  # w9: a thin extra
    _wire(stub_api, beta_rows=beta, gamma_rows=gamma)
    out = refresh_pipeline(p, {"limit": "5"}, harness, root, api, ledger, **KW)
    posted = stub_api.calls("POST", f"/acts/{GAMMA}/runs")[0].body
    assert posted["startUrls"] == ["https://w.example/1", "https://w.example/2", "https://w.example/3"]
    assert [(r["id"], r["enrich"], r["tags"]) for r in _lines(out.records_path)] == [("w1", "merged", ["g1"])]
    assert _lines(out.rejects_path) == [
        {"reason": "require_any", "side": "source", "index": 1, "id": "w2", "rules": ["H-META"]},
        {"reason": "filter", "side": "merged", "index": 2, "id": "w3", "rules": ["H-TERM"]},
        {"reason": "require_any", "side": "enrich", "index": 2, "id": "w9", "rules": ["H-META"]},
    ]
    data = harness.data_root()  # side outputs never sit beside gated records
    assert sorted(x.parent.parent.parent.name for x in data.glob("records*/*/*/*.jsonl")) == [
        "records", "records-unfiltered", "records-unheld"]  # fmt: skip
    assert not (data / "records" / "widget.v1" / "beta").exists()


def test_a_hold_field_in_neither_map_refuses_before_any_request(gated, stub_api):
    root, _harness, ledger, api, p = gated
    text = (root / "harness.toml").read_text().replace('require_any = ["tags"]', 'require_any = ["colour"]')
    (root / "harness.toml").write_text(text)
    harness = load_harness(root / "harness.toml")
    with pytest.raises(HarnessError) as e:
        refresh_pipeline(p, {"limit": "5"}, harness, root, api, ledger, **KW)
    assert e.value.code == EXIT_USAGE and "colour" in e.value.msg
    assert stub_api.calls("POST", f"/acts/{BETA}/runs") == []


def test_source_starting_line_records_the_reserved_sum(env, stub_api):
    # the source run's month check admits its own cap + the enrich cap: the starting line shows that sum
    root, harness, ledger, api, p = env
    _wire(stub_api)
    out = refresh_pipeline(p, {"limit": "5"}, harness, root, api, ledger, **KW)
    starting = {e["slug"]: e for e in ledger.entries() if e["event"] == "starting"}
    assert starting["beta"]["reserved_usd"] == pytest.approx(
        starting["beta"]["cap_usd"] + out.plan.enrich_cap_usd
    )
    assert "reserved_usd" not in starting["gamma"]  # the enrich run reserves nothing beyond its cap
    assert all("reserved_usd" not in e for e in ledger.entries() if e["event"] != "starting")


def test_reserved_sum_is_display_only(env, stub_api):
    # month-to-date reads cap_usd and charges, never reserved_usd: the enrich cap is not counted twice
    root, harness, ledger, api, p = env
    _wire(stub_api)
    refresh_pipeline(p, {"limit": "5"}, harness, root, api, ledger, **KW)
    mtd = ledger.month_to_date(NOW)
    lines = ledger.path.read_text().splitlines()
    stripped = [json.dumps({k: v for k, v in json.loads(x).items() if k != "reserved_usd"}) for x in lines]
    ledger.path.write_text("\n".join(stripped) + "\n")
    assert ledger.month_to_date(NOW) == pytest.approx(mtd)
