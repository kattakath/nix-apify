"""Run-context sources and deterministic re-normalize: `fetch` writes $DATA/raw/<slug>/<run-id>.run.json,
`normalize` reads it (never the network, never the wall clock)."""

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest

from nix_apify import cli
from nix_apify.errors import EXIT_USAGE

FIX = Path(__file__).parent / "fixtures"
EXAMPLE = Path(__file__).parent.parent / "examples" / "example_consumer"
RUN = "r1"
SIDECAR = {"id": RUN, "finished_at": "2026-12-11T12:01:00Z", "act_id": "wdgAct1", "build_number": "1.2.3"}
MAP = (
    '[map]\nid = "id"\nadded = "addedAgo|relative_ago"\n'
    'seen = "@run.observed_at"\nrun = "@run.id"\nby = "@actor.slug"\n'
    'when = "coalesce(madeIso|iso8601, addedAgo|relative_ago, @run.observed_at)"\n'
)
ROWS = [
    {"id": "w1", "addedAgo": "1 day ago"},
    {"id": "w2", "addedAgo": "3 hours ago", "madeIso": "2026-01-02T03:04:05Z"},
    {"id": "w3"},
    {"id": "w4", "addedAgo": "someday"},  # rejected: transform:added
]


@pytest.fixture
def consumer(tmp_path, monkeypatch):
    root = tmp_path / "c"
    (root / "actors").mkdir(parents=True)
    (root / "records").mkdir()
    base = (FIX / "profiles" / "widget-finder.toml").read_text().split("[map]")[0]
    (root / "actors" / "widget-finder.toml").write_text(base + MAP)
    shutil.copy(FIX / "profiles" / "widget-finder.lock.json", root / "actors" / "widget-finder.lock.json")
    (root / "records" / "widget.v1.json").write_text(json.dumps({"type": "object"}))
    shutil.copy(EXAMPLE / "harness.toml", root / "harness.toml")
    raw = tmp_path / "data" / "raw" / "widget-finder"
    raw.mkdir(parents=True)
    (raw / f"{RUN}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ROWS))
    (raw / f"{RUN}.run.json").write_text(json.dumps(SIDECAR))
    monkeypatch.setenv("EXAMPLE_DATA", str(tmp_path / "data"))
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    return root / "harness.toml"


def _normalize(consumer) -> int:
    return cli.main(["--harness", str(consumer), "normalize", RUN])


def _outputs(consumer) -> tuple[bytes, bytes]:
    data = consumer.parent.parent / "data"
    return (
        (data / "records" / "widget.v1" / "widget-finder" / f"{RUN}.jsonl").read_bytes(),
        (data / "rejects" / "widget.v1" / "widget-finder" / f"{RUN}.jsonl").read_bytes(),
    )


def _clock(monkeypatch, moment: datetime) -> None:
    """Every `datetime.now` the normalize path could reach returns `moment`."""

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment if tz is None else moment.astimezone(tz)

    import nix_apify.normalize
    import nix_apify.runner
    import nix_apify.transforms

    for mod in (nix_apify.transforms, nix_apify.normalize, nix_apify.runner):
        if hasattr(mod, "datetime"):
            monkeypatch.setattr(mod, "datetime", Fixed)


def test_renormalize_is_byte_identical_across_wall_clocks(consumer, monkeypatch):
    _clock(monkeypatch, datetime(2027, 3, 1, 9, 0, tzinfo=UTC))
    assert _normalize(consumer) == 0
    first = _outputs(consumer)
    _clock(monkeypatch, datetime(2031, 7, 15, 18, 30, tzinfo=UTC))
    assert _normalize(consumer) == 0
    assert _outputs(consumer) == first
    records = [json.loads(x) for x in first[0].decode().splitlines()]
    assert [r["id"] for r in records] == ["w1", "w2", "w3"]
    assert json.loads(first[1].decode()) == {"reason": "transform:added", "rules": [], "index": 3, "id": "w4"}


def test_run_context_sources_in_records(consumer):
    assert _normalize(consumer) == 0
    w1, w2, w3 = [json.loads(x) for x in _outputs(consumer)[0].decode().splitlines()]
    assert w1 == {
        "id": "w1",
        "added": "2026-12-10T12:01:00Z",  # 1 day before the run finished, not before "now"
        "seen": "2026-12-11T12:01:00Z",
        "run": RUN,
        "by": "widget-finder",
        "when": "2026-12-10T12:01:00Z",
    }
    assert w2["when"] == "2026-01-02T03:04:05Z" and w2["added"] == "2026-12-11T09:01:00Z"
    assert w3["added"] is None and w3["when"] == "2026-12-11T12:01:00Z"


def test_missing_sidecar_exit_2_says_refetch(consumer, capsys):
    (consumer.parent.parent / "data" / "raw" / "widget-finder" / f"{RUN}.run.json").unlink()
    assert _normalize(consumer) == EXIT_USAGE
    assert f"re-fetch {RUN}" in capsys.readouterr().err
    assert not (consumer.parent.parent / "data" / "records").exists()


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        json.dumps([1]),
        json.dumps({**SIDECAR, "id": "someOtherRun"}),
        json.dumps({**SIDECAR, "finished_at": "yesterday"}),
        json.dumps({**SIDECAR, "finished_at": "2026-12-11T12:01:00"}),  # no zone
        json.dumps({k: v for k, v in SIDECAR.items() if k != "finished_at"}),
    ],
)
def test_bad_sidecar_exit_2_says_refetch(consumer, capsys, body):
    (consumer.parent.parent / "data" / "raw" / "widget-finder" / f"{RUN}.run.json").write_text(body)
    assert _normalize(consumer) == EXIT_USAGE
    assert f"re-fetch {RUN}" in capsys.readouterr().err
