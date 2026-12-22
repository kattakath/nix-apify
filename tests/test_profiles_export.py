"""`profiles export`: the profiles.v1 document an external map interpreter reads."""

import json
import os
import shutil
import subprocess
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

import jsonschema
import pytest

from nix_apify import cli
from nix_apify.config import schema_path
from nix_apify.cost import projected_max
from nix_apify.errors import EXIT_OK, EXIT_USAGE
from nix_apify.profile import load_lock, load_profile, profile_slugs, rewrite_lock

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


def _without_commit(text: str) -> str:
    doc = json.loads(text)
    doc.pop("source_commit")
    return json.dumps(doc, sort_keys=True, indent=2)


def test_export_is_byte_identical_across_the_lock_v2_migration(consumer, capsys):
    # actor-lock.v2 drops upstream prose from the lock's input_schema: profiles.v1 must not move
    export(consumer)
    migrated = capsys.readouterr().out
    for lock_path in sorted((consumer / "actors").glob("*.lock.json")):  # back to a v1 lock with prose
        raw = json.loads(lock_path.read_text())
        raw.pop("lock_version")
        schema = raw["input_schema"]
        schema.update(title="An upstream title", description="Upstream prose")
        for prop in schema.get("properties", {}).values():
            prop.update(title="t", description="d", prefill="p", examples=["e"], editor="textfield")
        lock_path.write_text(json.dumps(raw, sort_keys=True, indent=2) + "\n")
    git(consumer, "commit", "-qam", "v1 locks")
    for lock_path in sorted((consumer / "actors").glob("*.lock.json")):
        assert rewrite_lock(lock_path) is True
    git(consumer, "commit", "-qam", "rewritten")
    export(consumer)
    assert _without_commit(capsys.readouterr().out) == _without_commit(migrated)


def test_export_is_byte_identical_and_canonical(consumer, capsys):
    export(consumer)
    first = capsys.readouterr().out
    export(consumer)
    second = capsys.readouterr().out
    assert first == second and first.endswith("}\n")
    assert first == json.dumps(json.loads(first), sort_keys=True, indent=2) + "\n"


@pytest.mark.parametrize("limit", [10, 7])
def test_export_cost_matches_projected_max_for_every_ppe_profile(consumer, capsys, limit):
    doc = exported(consumer, capsys)
    priced = 0
    for slug in profile_slugs(consumer / "actors"):
        profile = load_profile(consumer / "actors" / f"{slug}.toml")
        lock = load_lock(consumer / "actors" / f"{slug}.lock.json")
        cost = doc["profiles"][slug]["cost"]
        per_item = sum((Decimal(str(e["price_usd"])) for e in cost["events"].values()), Decimal(0))
        priced += per_item > 0
        total = limit * per_item + Decimal(str(cost["start_usd"]))
        exact = float(total.quantize(Decimal("0.00001"), rounding=ROUND_CEILING))
        assert exact == projected_max(profile, lock, limit), slug
        assert cost["price_tier"] == lock.price_tier
    assert priced >= 1


def test_export_to_file_is_atomic_and_matches_stdout(consumer, capsys, tmp_path):
    out = tmp_path / "out" / "profiles.json"
    out.parent.mkdir()
    assert export(consumer, "--out", str(out)) == EXIT_OK
    assert capsys.readouterr().out == ""
    export(consumer)
    assert out.read_text() == capsys.readouterr().out
    assert [p.name for p in out.parent.iterdir()] == ["profiles.json"]  # no temp file left behind
    umask = os.umask(0)
    os.umask(umask)
    assert (out.stat().st_mode & 0o777) == (0o666 & ~umask)  # not mkstemp's private 0600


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
    assert cost == {
        "cap_usd_per_run": 0.1,
        "price_tier": "COMPUTE",
        "start_usd": 0.0,
        "events": {},
        "memory_mbytes": 1024,
        "timeout_secs": 600,
        "compute_unit_usd": 0.4,
    }
    # an interpreter reproduces the core's projection from the export alone: memory_GB x timeout_h x $/CU
    # (the core rounds UP at 5 dp)
    gb_h = Decimal(cost["memory_mbytes"]) / 1024 * Decimal(cost["timeout_secs"]) / 3600
    raw = gb_h * Decimal(str(cost["compute_unit_usd"]))
    profile = load_profile(consumer / "actors" / "own-widget.toml")
    core = projected_max(profile, load_lock(consumer / "actors" / "own-widget.lock.json"), 0)
    assert float(raw.quantize(Decimal("0.00001"), rounding=ROUND_CEILING)) == core == 0.06667


@pytest.mark.parametrize("drop", ["memory_mbytes", "timeout_secs", "compute_unit_usd"])
def test_schema_requires_the_compute_size_for_a_compute_tier(drop):
    cost = {"cap_usd_per_run": 0.1, "price_tier": "COMPUTE", "start_usd": 0.0, "events": {}}
    cost |= {"memory_mbytes": 1024, "timeout_secs": 600, "compute_unit_usd": 0.4}
    cost_schema = SCHEMA["properties"]["profiles"]["additionalProperties"]["properties"]["cost"]
    jsonschema.Draft202012Validator(cost_schema).validate(cost)
    del cost[drop]
    assert not jsonschema.Draft202012Validator(cost_schema).is_valid(cost)


def test_schema_refuses_the_compute_size_on_a_ppe_tier():
    cost = {"cap_usd_per_run": 0.5, "price_tier": "FLAT", "start_usd": 0.0, "events": {}}
    cost_schema = SCHEMA["properties"]["profiles"]["additionalProperties"]["properties"]["cost"]
    jsonschema.Draft202012Validator(cost_schema).validate(cost)
    for field, value in (("memory_mbytes", 1024), ("timeout_secs", 600), ("compute_unit_usd", 0.4)):
        assert not jsonschema.Draft202012Validator(cost_schema).is_valid({**cost, field: value})
    bad = {**cost, "price_tier": "COMPUTE", "memory_mbytes": 64, "timeout_secs": 0, "compute_unit_usd": -1}
    assert not jsonschema.Draft202012Validator(cost_schema).is_valid(bad)


def test_mixed_record_contracts_exit_2_naming_the_slugs(consumer, capsys):
    shutil.copy(consumer / "records" / "widget.v1.json", consumer / "records" / "widget.v2.json")
    beta = consumer / "actors" / "beta.toml"
    beta.write_text(beta.read_text().replace('record = "widget.v1"', 'record = "widget.v2"'))
    assert export(consumer, "--allow-dirty") == EXIT_USAGE
    err = capsys.readouterr().err
    assert "beta" in err and "alpha" in err and "gamma" in err


def test_dirty_tree_refused_unless_allowed(consumer, capsys):
    (consumer / "harness.toml").write_text((consumer / "harness.toml").read_text() + "# edit\n")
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


def test_dirty_check_covers_what_export_reads_in_a_subdirectory(tmp_path, capsys):
    repo = tmp_path / "mono"
    repo.mkdir()
    git(repo, "init", "-q")
    sub = repo / "apps" / "widgets"
    shutil.copytree(EXAMPLE, sub)
    (repo / "other.txt").write_text("x\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    head = git(repo, "rev-parse", "HEAD")
    assert exported(sub, capsys)["source_commit"] == head
    (repo / "other.txt").write_text("changed\n")  # outside what the export reads
    (sub / "profiles.json").write_text("{}\n")  # an untracked export file elsewhere
    assert export(sub) == EXIT_OK
    capsys.readouterr()
    (sub / "actors" / "new.toml").write_text("x = 1\n")  # untracked, inside actors/
    assert export(sub) == EXIT_USAGE
    assert "dirty" in capsys.readouterr().err


def test_untracked_export_output_in_the_consumer_does_not_make_it_dirty(consumer, capsys):
    out = consumer / "profiles.json"
    assert export(consumer, "--out", str(out)) == EXIT_OK
    assert export(consumer, "--out", str(out)) == EXIT_OK  # the file the first run left is untracked
    capsys.readouterr()


def test_token_never_appears(consumer, capsys, monkeypatch):
    monkeypatch.setenv("APIFY_TOKEN", "sentinel-token-value")
    export(consumer)
    captured = capsys.readouterr()
    assert "sentinel-token-value" not in captured.out + captured.err
    (consumer / "harness.toml").write_text((consumer / "harness.toml").read_text() + "# edit\n")
    export(consumer)
    assert "sentinel-token-value" not in capsys.readouterr().err


def _cost_schema():
    return SCHEMA["properties"]["profiles"]["additionalProperties"]["properties"]["cost"]


def _compute_cost(**over):
    cost = {"cap_usd_per_run": 0.1, "price_tier": "COMPUTE", "start_usd": 0.0, "events": {}}
    return cost | {"memory_mbytes": 1024, "timeout_secs": 600, "compute_unit_usd": 0.4} | over


def test_schema_accepts_a_valid_compute_cost():
    jsonschema.Draft202012Validator(_cost_schema()).validate(_compute_cost())


@pytest.mark.parametrize(
    "field, value",
    [("compute_unit_usd", 0), ("memory_mbytes", 1000), ("timeout_secs", 0)],
)
def test_schema_refuses_compute_values_the_lock_refuses(field, value):
    assert not jsonschema.Draft202012Validator(_cost_schema()).is_valid(_compute_cost(**{field: value}))


def test_schema_memory_enum_is_the_compute_constant():
    from nix_apify import compute

    enum = _cost_schema()["properties"]["memory_mbytes"]["enum"]
    assert tuple(enum) == compute.MEMORY_MBYTES


def test_export_carries_each_pipeline_self_contained(consumer, capsys):
    doc = exported(consumer, capsys)
    assert doc["pipelines"] == {
        "beta-details": {
            "source": "beta",
            "source_limit_default": 10,  # beta's lock schema default: profiles.v1 carries no input_schema
            "enrich": "gamma",
            "url_field": "url",
            "url_item": "string",
            "join": "id",
            "precedence": {"default": "source", "fields": {"duration_s": "enrich", "tags": "enrich"}},
            "label_field": "enrich",
            "label_values": {"merged": "merged", "missing": "missing", "extra": "extra"},
            "encoding": "canonical-json-v1",
            "gate": {  # the example harness sets no hold
                "stage": "merged",
                "order": ["filter", "require_any", "contract"],
                "require_any": [],
                "require_rule": None,
            },
        }
    }
    # the enrich input rules an interpreter needs live in the enrich profile's own entry
    assert doc["profiles"]["gamma"]["input"]["aliases"]["urls"] == "startUrls"


def test_export_without_pipelines_has_no_pipelines_key(consumer, capsys):
    git(consumer, "rm", "-rq", "pipelines")
    git(consumer, "commit", "-qm", "no pipelines")
    doc = exported(consumer, capsys)
    assert "pipelines" not in doc
    jsonschema.Draft202012Validator(SCHEMA).validate(doc)


def test_dirty_pipelines_refused_unless_allowed(consumer, capsys):
    path = consumer / "pipelines" / "beta-details.toml"
    path.write_text(path.read_text().replace('default = "source"', 'default = "enrich"'))
    assert export(consumer) == EXIT_USAGE
    assert "pipelines/" in capsys.readouterr().err
    doc = exported(consumer, capsys, "--allow-dirty")
    assert doc["pipelines"]["beta-details"]["precedence"]["default"] == "enrich"


def test_export_refuses_a_pipeline_whose_source_has_no_default_limit(consumer, capsys):
    lock = consumer / "actors" / "beta.lock.json"
    raw = json.loads(lock.read_text())
    del raw["input_schema"]["properties"]["maxResults"]["default"]
    lock.write_text(json.dumps(raw, sort_keys=True, indent=2) + "\n")
    git(consumer, "commit", "-qam", "no default limit")
    assert export(consumer) == EXIT_USAGE
    err = capsys.readouterr().err
    assert "beta-details" in err and "default limit" in err


def test_require_any_is_not_exported(consumer, capsys):
    # [input] require_any is a plan-time guard of this core: profiles.v1 does not carry it (byte-identical)
    export(consumer)
    before = capsys.readouterr().out
    alpha = consumer / "actors" / "alpha.toml"
    alpha.write_text(
        alpha.read_text().replace("[input.aliases]", '[input]\nrequire_any = ["query"]\n\n[input.aliases]')
    )
    git(consumer, "commit", "-qam", "require_any")
    export(consumer)
    assert _without_commit(capsys.readouterr().out) == _without_commit(before)
