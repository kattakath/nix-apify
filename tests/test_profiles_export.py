"""`profiles export`: the profiles.v1 document an external map interpreter reads."""

import json
import shutil
import subprocess
from decimal import Decimal
from pathlib import Path

import jsonschema
import pytest

from nix_apify import cli
from nix_apify.config import schema_path
from nix_apify.cost import projected_max
from nix_apify.errors import EXIT_OK, EXIT_USAGE
from nix_apify.profile import load_lock, load_profile, profile_slugs

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "example_consumer"
FIXTURES = ROOT / "tests" / "fixtures" / "profiles"
SCHEMA = json.loads(schema_path("profiles.v1.json").read_text(encoding="utf-8"))


def git(root: Path, *args: str) -> str:
    cmd = ["git", "-c", "commit.gpgsign=false", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    done = subprocess.run([*cmd, *args], cwd=root, check=True, capture_output=True, text=True)
    return done.stdout.strip()


@pytest.fixture(autouse=True)
def _offline_env(monkeypatch, tmp_path):
    for var in ("APIFY_TOKEN", "EXAMPLE_DATA", "EXAMPLE_STATE", "NIX_APIFY_API_BASE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def consumer(tmp_path) -> Path:
    dst = tmp_path / "consumer"
    shutil.copytree(EXAMPLE, dst)
    git(dst, "init", "-q")
    git(dst, "add", "-A")
    git(dst, "commit", "-q", "-m", "init")
    return dst


def export(consumer: Path, *extra: str) -> int:
    return cli.main(["--harness", str(consumer / "harness.toml"), "profiles", "export", *extra])


def exported(consumer: Path, capsys, *extra: str) -> dict:
    assert export(consumer, *extra) == EXIT_OK
    return json.loads(capsys.readouterr().out)


def test_export_validates_and_carries_the_profiles(consumer, capsys):
    doc = exported(consumer, capsys)
    jsonschema.Draft202012Validator(SCHEMA).validate(doc)
    assert doc["version"] == "profiles.v1"
    assert doc["source_commit"] == git(consumer, "rev-parse", "HEAD")
    assert len(doc["source_commit"]) == 40
    assert doc["record_schema"] == json.loads((consumer / "records" / "widget.v1.json").read_text())
    assert sorted(doc["profiles"]) == ["alpha", "beta", "gamma"]
    alpha = doc["profiles"]["alpha"]
    profile = load_profile(consumer / "actors" / "alpha.toml")
    assert alpha["actor"] == "example/alpha" and alpha["build"] == "1.0.4" and alpha["record"] == "widget.v1"
    assert alpha["map"] == profile.map  # verbatim
    assert alpha["input"] == {"defaults": profile.input_defaults, "aliases": profile.aliases}
    assert alpha["cost"]["cap_usd_per_run"] == 0.5
    assert alpha["cost"]["price_tier"] == "FLAT"
    assert alpha["cost"]["events"] == {"result": {"title": "widget-result", "price_usd": 0.001}}


def test_export_is_byte_identical_and_canonical(consumer, capsys):
    export(consumer)
    first = capsys.readouterr().out
    export(consumer)
    second = capsys.readouterr().out
    assert first == second and first.endswith("}\n")
    assert first == json.dumps(json.loads(first), sort_keys=True, indent=2) + "\n"


def test_export_cost_matches_projected_max_for_every_ppe_profile(consumer, capsys):
    doc = exported(consumer, capsys)
    limit = 10
    for slug in profile_slugs(consumer / "actors"):
        profile = load_profile(consumer / "actors" / f"{slug}.toml")
        lock = load_lock(consumer / "actors" / f"{slug}.lock.json")
        cost = doc["profiles"][slug]["cost"]
        per_item = sum((Decimal(str(e["price_usd"])) for e in cost["events"].values()), Decimal(0))
        total = limit * per_item + Decimal(str(cost["start_usd"]))
        assert float(total) == pytest.approx(projected_max(profile, lock, limit), abs=1e-9), slug
        assert cost["price_tier"] == lock.price_tier


def test_export_to_file_is_atomic_and_matches_stdout(consumer, capsys, tmp_path):
    out = tmp_path / "out" / "profiles.json"
    out.parent.mkdir()
    assert export(consumer, "--out", str(out)) == EXIT_OK
    assert capsys.readouterr().out == ""
    export(consumer)
    assert out.read_text() == capsys.readouterr().out
    assert [p.name for p in out.parent.iterdir()] == ["profiles.json"]  # no temp file left behind


def test_export_compute_profile_has_a_compute_tier_and_no_events(consumer, capsys):
    actors = consumer / "actors"
    shutil.copy(FIXTURES / "own-widget.lock.json", actors / "own-widget.lock.json")
    body = (FIXTURES / "own-widget.toml").read_text()
    body += 'title = "title"\nduration_s = "duration|int"\nuploaded_at = "at|iso8601"\nhd = "hd|bool"\n'
    (actors / "own-widget.toml").write_text(body)
    git(consumer, "add", "-A")
    git(consumer, "commit", "-q", "-m", "compute")
    doc = exported(consumer, capsys)
    jsonschema.Draft202012Validator(SCHEMA).validate(doc)
    cost = doc["profiles"]["own-widget"]["cost"]
    assert cost == {"cap_usd_per_run": 0.1, "price_tier": "COMPUTE", "start_usd": 0, "events": {}}


def test_mixed_record_contracts_exit_2_naming_the_slugs(consumer, capsys):
    shutil.copy(consumer / "records" / "widget.v1.json", consumer / "records" / "widget.v2.json")
    beta = consumer / "actors" / "beta.toml"
    beta.write_text(beta.read_text().replace('record = "widget.v1"', 'record = "widget.v2"'))
    assert export(consumer, "--allow-dirty") == EXIT_USAGE
    err = capsys.readouterr().err
    assert "beta" in err and "alpha" in err and "gamma" in err


def test_dirty_tree_refused_unless_allowed(consumer, capsys):
    (consumer / "README.txt").write_text("scratch\n")
    assert export(consumer) == EXIT_USAGE
    assert "dirty" in capsys.readouterr().err
    assert export(consumer, "--allow-dirty") == EXIT_OK
    assert json.loads(capsys.readouterr().out)["version"] == "profiles.v1"


def test_not_a_git_repo_exit_2(tmp_path, capsys):
    plain = tmp_path / "plain"
    shutil.copytree(EXAMPLE, plain)
    assert export(plain, "--allow-dirty") == EXIT_USAGE
    assert "git" in capsys.readouterr().err


def test_invalid_map_line_exit_2_names_slug_and_field(consumer, capsys):
    alpha = consumer / "actors" / "alpha.toml"
    alpha.write_text(alpha.read_text().replace('"durationSec|int"', '"durationSec|no_such_transform"'))
    assert export(consumer, "--allow-dirty") == EXIT_USAGE
    err = capsys.readouterr().err
    assert "alpha" in err and "duration_s" in err


def test_schema_failure_exit_2_names_pointer_and_keyword_only(consumer, capsys, monkeypatch):
    from nix_apify import profiles_export

    real = profiles_export.build

    def bad(*a, **k):
        doc = real(*a, **k)
        doc["profiles"]["alpha"]["cost"]["price_tier"] = "SECRET-VALUE"
        del doc["profiles"]["alpha"]["cost"]["start_usd"]
        return doc

    monkeypatch.setattr(profiles_export, "build", bad)
    assert export(consumer) == EXIT_USAGE
    err = capsys.readouterr().err
    assert "/profiles/*/cost/start_usd: required" in err or "start_usd" in err
    assert "SECRET-VALUE" not in err
