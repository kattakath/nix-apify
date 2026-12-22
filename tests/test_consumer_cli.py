"""Consumer-facing offline commands: `profile validate`, `cli spec`, `claude-md` (ruling R35, Step 5b)."""

import json
import shutil
from pathlib import Path

import pytest

from nix_apify import cli
from nix_apify.errors import EXIT_CODES, EXIT_DRIFT, EXIT_OK, EXIT_USAGE

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "examples" / "example_consumer"
SLUGS = ("alpha", "beta", "gamma")


@pytest.fixture(autouse=True)
def _offline_env(monkeypatch, tmp_path):
    """Offline commands need no token and no data/state roots; a cwd without harness.toml."""
    for var in ("APIFY_TOKEN", "EXAMPLE_DATA", "EXAMPLE_STATE", "NIX_APIFY_API_BASE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def consumer(tmp_path) -> Path:
    dst = tmp_path / "consumer"
    shutil.copytree(EXAMPLE, dst)
    return dst


def run(*argv: str) -> int:
    return cli.main(list(argv))


# ── profile validate ─────────────────────────────────────────────────────────


def test_profile_validate_example_ok(capsys):
    assert run("--harness", str(EXAMPLE / "harness.toml"), "profile", "validate") == EXIT_OK
    out = capsys.readouterr().out
    for slug in SLUGS:
        assert f"{slug}: ok" in out


def test_profile_validate_named_slug_json(capsys):
    rc = run("--harness", str(EXAMPLE / "harness.toml"), "profile", "validate", "beta", "--json")
    assert rc == EXIT_OK
    summary = json.loads(capsys.readouterr().out)
    assert summary == {"validated": 1, "invalid": {}, "invalid_total": 0}


def test_profile_validate_missing_contract(consumer, capsys):
    (consumer / "records" / "widget.v1.json").unlink()
    assert run("--harness", str(consumer / "harness.toml"), "profile", "validate") == EXIT_USAGE
    out = capsys.readouterr().out
    assert "alpha:" in out and "widget.v1" in out and "alpha: ok" not in out


def test_profile_validate_unmapped_required_field(consumer, capsys):
    p = consumer / "actors" / "gamma.toml"
    p.write_text("\n".join(x for x in p.read_text().splitlines() if not x.startswith("hd ")) + "\n")
    assert run("--harness", str(consumer / "harness.toml"), "profile", "validate", "gamma") == EXIT_USAGE
    assert "gamma:" in capsys.readouterr().out


def test_profile_validate_field_outside_contract(consumer, capsys):
    p = consumer / "actors" / "alpha.toml"
    p.write_text(p.read_text().replace("[map]\n", '[map]\ncolour = "title"\n'))
    assert run("--harness", str(consumer / "harness.toml"), "profile", "validate", "alpha") == EXIT_USAGE
    assert "colour" in capsys.readouterr().out


def test_profile_validate_undeclared_knob(consumer, capsys):
    p = consumer / "actors" / "alpha.toml"
    p.write_text(p.read_text().replace("[input.aliases]\n", '[input.aliases]\nsort = "sortBy"\n'))
    assert run("--harness", str(consumer / "harness.toml"), "profile", "validate", "alpha") == EXIT_USAGE
    assert "sort" in capsys.readouterr().out


def test_profile_validate_limit_alias_needs_no_knob(consumer, capsys):
    """The schema requires a `limit` alias and plan reads it whether or not `limit` is a declared knob,
    so validate is never stricter than plan."""
    h = consumer / "harness.toml"
    h.write_text(h.read_text().replace('knobs = ["query", "limit", "urls"]', 'knobs = ["query", "urls"]'))
    assert run("--harness", str(h), "profile", "validate") == EXIT_OK, capsys.readouterr().out


def test_profile_validate_build_drift_is_exit_5(consumer, capsys):
    p = consumer / "actors" / "beta.lock.json"
    lock = json.loads(p.read_text())
    lock["build_number"] = "9.9.9"
    p.write_text(json.dumps(lock))
    assert run("--harness", str(consumer / "harness.toml"), "profile", "validate", "beta") == EXIT_DRIFT


def test_profile_validate_reports_every_slug(consumer, capsys):
    (consumer / "actors" / "alpha.lock.json").unlink()
    assert run("--harness", str(consumer / "harness.toml"), "profile", "validate") == EXIT_USAGE
    out = capsys.readouterr().out
    assert "beta: ok" in out and "gamma: ok" in out and "alpha: ok" not in out


def test_profile_validate_bad_slug(consumer):
    assert run("--harness", str(consumer / "harness.toml"), "profile", "validate", "../x") == EXIT_USAGE


# ── cli spec ─────────────────────────────────────────────────────────────────


def spec(*extra: str, capsys) -> str:
    assert run(*extra, "cli", "spec", "--format", "md") == EXIT_OK
    return capsys.readouterr().out


def test_cli_spec_md_is_deterministic_and_complete(capsys):
    a = spec(capsys=capsys)
    b = spec(capsys=capsys)
    assert a == b
    assert a.startswith("# `nix-apify` command reference")
    for cmd in ("plan", "run", "fetch", "normalize", "refresh", "ledger", "spend", "profile add",
                "profile check", "profile validate", "cli spec", "claude-md"):  # fmt: skip
        assert f"`{cmd}`" in a, cmd
    for code, meaning in EXIT_CODES.items():
        assert f"| {code} | {meaning} |" in a


def test_cli_spec_renames_to_the_consumer_cli(capsys):
    text = spec("--harness", str(EXAMPLE / "harness.toml"), capsys=capsys)
    assert text.startswith("# `widgets` command reference")
    assert "`widgets cli spec --format md`" in text


def test_cli_spec_jsonl_rows(capsys):
    assert run("cli", "spec") == EXIT_OK
    rows = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert {"kind": "command", "cmd": "profile validate"}.items() <= next(
        r for r in rows if r["cmd"] == "profile validate" and r["kind"] == "command"
    ).items()


def test_cli_spec_check(tmp_path, capsys):
    doc = tmp_path / "cli.md"
    doc.write_text(spec(capsys=capsys))
    assert run("cli", "spec", "--format", "md", "--check", str(doc)) == EXIT_OK
    doc.write_text(doc.read_text() + "drift\n")
    assert run("cli", "spec", "--format", "md", "--check", str(doc)) == 1
    assert "drift" in capsys.readouterr().out


def test_example_cli_md_is_current():
    harness = str(EXAMPLE / "harness.toml")
    doc = str(EXAMPLE / "docs" / "cli.md")
    assert run("--harness", harness, "cli", "spec", "--format", "md", "--check", doc) == EXIT_OK


# ── claude-md (AGENTS.md) ────────────────────────────────────────────────────


def test_agents_md_lists_profiles(consumer, capsys):
    (consumer / "AGENTS.md").unlink()
    harness = str(consumer / "harness.toml")
    assert run("--harness", harness, "claude-md") == EXIT_OK
    agents = (consumer / "AGENTS.md").read_text()
    claude = (consumer / "CLAUDE.md").read_text()
    assert claude.strip() in agents  # one source: CLAUDE.md is carried whole
    assert "GENERATED by `widgets claude-md`" in agents
    for slug, actor, build in (("alpha", "example/alpha", "1.0.4"), ("beta", "example/beta", "2.3.0"),
                               ("gamma", "example/gamma", "0.9.12")):  # fmt: skip
        row = next(x for x in agents.splitlines() if x.startswith(f"| `{slug}` |"))
        assert f"`{actor}`" in row and f"`{build}`" in row and "widget.v1" in row and "0.5" in row
    capsys.readouterr()
    assert run("--harness", harness, "claude-md", "--check") == EXIT_OK
    (consumer / "CLAUDE.md").write_text(claude + "\nA new rule.\n")
    assert run("--harness", harness, "claude-md", "--check") == 1
    assert "A new rule." in capsys.readouterr().out
    assert run("--harness", harness, "claude-md") == EXIT_OK
    assert run("--harness", harness, "claude-md", "--check") == EXIT_OK


def test_agents_md_follows_a_new_profile(consumer):
    harness = str(consumer / "harness.toml")
    for ext in (".toml", ".lock.json"):
        shutil.copy(consumer / "actors" / f"alpha{ext}", consumer / "actors" / f"delta{ext}")
    assert run("--harness", harness, "claude-md", "--check") == 1
    assert run("--harness", harness, "claude-md") == EXIT_OK
    assert "| `delta` |" in (consumer / "AGENTS.md").read_text()


def test_agents_md_needs_claude_md(consumer):
    (consumer / "CLAUDE.md").unlink()
    assert run("--harness", str(consumer / "harness.toml"), "claude-md") == EXIT_USAGE


def test_example_agents_md_is_current():
    assert run("--harness", str(EXAMPLE / "harness.toml"), "claude-md", "--check") == EXIT_OK


# ── [input] require_any ──────────────────────────────────────────────────────


def _require(consumer: Path, line: str) -> None:
    alpha = consumer / "actors" / "alpha.toml"
    text = alpha.read_text()
    alpha.write_text(text.replace("[input.aliases]", f"[input]\nrequire_any = {line}\n\n[input.aliases]"))


def test_plan_without_a_required_knob_exits_2_naming_them(consumer, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("EXAMPLE_STATE", str(tmp_path / "state"))
    _require(consumer, '["query", "urls"]')
    rc = run("--harness", str(consumer / "harness.toml"), "plan", "alpha", "--in", "limit=5")
    err = capsys.readouterr().err
    assert rc == EXIT_USAGE and "query" in err and "urls" in err
    assert not (tmp_path / "state" / "plans").exists() or not any((tmp_path / "state" / "plans").iterdir())
    assert run("--harness", str(consumer / "harness.toml"), "plan", "alpha", "--in", "limit=5",
               "--in", "query=gadgets") == EXIT_OK  # fmt: skip


def test_require_any_naming_a_knob_the_profile_does_not_alias_exits_2(consumer, capsys):
    _require(consumer, '["query", "keywords"]')
    rc = run("--harness", str(consumer / "harness.toml"), "profile", "validate", "alpha")
    out = capsys.readouterr()
    assert rc == EXIT_USAGE and "keywords" in out.out + out.err
