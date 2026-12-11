"""`actor push-check` / `actor push`: the offline gate before any `apify push`, and the gated push."""

import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nix_apify import actor, cli
from nix_apify.errors import EXIT_USAGE, HarnessError

FIX = Path(__file__).parent / "fixtures" / "actor"
VOCAB = r"\b(forbiddenword)\b"  # synthetic: the real denylist arrives from the flake wrapper, never a fixture
TOKEN = "apify_api_" + "A1b2C3d4E5" * 3  # token-shaped, assembled so this file holds no literal one


def ok_run(argv, **kw):
    return SimpleNamespace(returncode=0)


class Recorder:
    """A `subprocess.run` stand-in that records argv and cwd."""

    def __init__(self, code=0):
        self.code, self.calls = code, []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw.get("cwd")))
        return SimpleNamespace(returncode=self.code)


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def track(root):
    git(root, "init", "-q")
    git(root, "add", "-A")


@pytest.fixture(autouse=True)
def vocab(monkeypatch):
    monkeypatch.setenv("NIX_APIFY_ADULT_VOCAB", VOCAB)


@pytest.fixture
def root(tmp_path):
    shutil.copytree(FIX / "tree", tmp_path, dirs_exist_ok=True)
    shutil.copytree(FIX / "records", tmp_path / "records")
    actor.gen_schemas(tmp_path, check=False)
    track(tmp_path)
    return tmp_path


def check(root, run=ok_run):
    return actor.push_check(root, run=run)


def test_green_tree_passes(root):
    assert check(root) == []


def test_no_git_work_tree(root):
    shutil.rmtree(root / ".git")
    assert check(root) == ["not a git work tree"]


def test_schema_drift(root):
    (root / ".actor" / "dataset_schema.json").write_text("{}\n", encoding="utf-8")
    problems = check(root)
    assert any("drift" in p and ".actor/dataset_schema.json" in p for p in problems)


def test_manifest_invalid_is_a_problem(root):
    (root / "actor.toml").write_text('[contract]\nname = "widget.v1"\n[bogus]\nx = 1\n', encoding="utf-8")
    assert any(p.startswith("actor.toml:") for p in check(root))


@pytest.mark.parametrize(
    ("patch", "needle"),
    [
        ({"actorSpecification": 2}, "actorSpecification"),
        ({"actorSpecification": True}, "actorSpecification"),
        ({"name": "Bad_Name"}, "name"),
        ({"name": "ab"}, "name"),
        ({"version": "1"}, "version"),
        ({"version": "1.0.0"}, "version"),
    ],
)
def test_actor_json_invalid(root, patch, needle):
    path = root / ".actor" / "actor.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), **patch}), encoding="utf-8")
    track(root)
    problems = check(root)
    assert any(p.startswith(".actor/actor.json:") and needle in p for p in problems)


def test_actor_json_missing(root):
    (root / ".actor" / "actor.json").unlink()
    track(root)
    assert any(p.startswith(".actor/actor.json:") for p in check(root))


@pytest.mark.parametrize(
    "patch",
    [{"title": None}, {"type": "array"}, {"schemaVersion": 2}, {"properties": None}],
)
def test_input_schema_invalid(root, patch):
    path = root / ".actor" / "input_schema.json"
    doc = {**json.loads(path.read_text()), **patch}
    path.write_text(json.dumps({k: v for k, v in doc.items() if v is not None}), encoding="utf-8")
    track(root)
    assert any(p.startswith(".actor/input_schema.json:") for p in check(root))


def test_adult_vocab_hit_prints_file_line_only(root):
    (root / "notes.md").write_text("fine\nfine\nthe ForbiddenWord here\n", encoding="utf-8")
    track(root)
    problems = check(root)
    assert any(p.startswith("notes.md:3") for p in problems)
    assert all("forbiddenword" not in p.lower() for p in problems)  # the matched text never prints


def test_hit_prints_file_line_not_text(root, capsys):
    (root / "src.py").write_text("x = 1\n" + f'y = "{TOKEN}"\n', encoding="utf-8")
    (root / "b.txt").write_text("a forbiddenword\n", encoding="utf-8")
    track(root)
    problems = check(root)
    assert any(p.startswith("src.py:2") for p in problems) and any(p.startswith("b.txt:1") for p in problems)
    assert all(TOKEN not in p and "forbiddenword" not in p for p in problems)
    assert cli.main(["actor", "push-check", "--root", str(root)]) == EXIT_USAGE
    seen = capsys.readouterr()
    assert "src.py:2" in seen.err + seen.out
    assert TOKEN not in seen.err + seen.out and "forbiddenword" not in seen.err + seen.out


def test_non_utf8_tracked_text_is_still_scanned(root):
    (root / "latin.txt").write_bytes("caf\xe9\nforbiddenword\n".encode("latin-1"))
    track(root)
    assert any(p.startswith("latin.txt:2") for p in check(root))


def test_unreadable_tracked_file_is_a_problem(root):
    (root / "sub.txt").write_text("x\n", encoding="utf-8")
    track(root)
    (root / "sub.txt").unlink()
    (root / "sub.txt").mkdir()  # tracked name now a directory: present, not readable as a file
    assert any(p.startswith("sub.txt:") and "unreadable" in p for p in check(root))


def test_untracked_listing_failure_is_a_problem(root, monkeypatch):
    real = actor._git_files
    monkeypatch.setattr(actor, "_git_files", lambda r, *a: None if a else real(r))
    assert any("untracked" in p and "git" in p for p in check(root))


def test_files_the_tests_create_are_listed_as_untracked(root):
    def run(argv, **kw):
        (root / "made-by-tests.txt").write_text("x\n", encoding="utf-8")
        return SimpleNamespace(returncode=0)

    assert any(p.startswith("made-by-tests.txt") and "untracked" in p for p in check(root, run=run))


def test_pytest_missing_hint(root):
    assert any("Actor's dev shell" in p for p in check(root, run=Recorder(code=1)))


def test_manifest_error_never_echoes_the_value(tmp_path):
    secret = "SECRET-VALUE-XYZ"
    (tmp_path / "actor.toml").write_text(
        f'[contract]\nname = "ok"\n[actor]\nname = "{secret}"\n', encoding="utf-8"
    )
    with pytest.raises(HarnessError) as e:
        actor.load_manifest(tmp_path)
    assert secret not in e.value.msg and "actor.name" in e.value.msg and "pattern" in e.value.msg


@pytest.mark.parametrize("item", ["-x", "a=b", "a,b", "--token=1"])
def test_push_argv_item_forms(root, item):
    (root / "actor.toml").write_text(
        f'[contract]\nname = "widget.v1"\n[secrets]\napify_token_item = "{item}"\n', encoding="utf-8"
    )
    track(root)
    rec = Recorder()
    assert actor.push(root, run=rec, tests_run=ok_run) == 0
    argv = rec.calls[0][0]
    assert argv[2] == "APIFY_TOKEN=" + item and len(argv) == 6


@pytest.mark.parametrize("item", [" ", "my item"])
def test_item_must_not_contain_whitespace(tmp_path, item):
    (tmp_path / "actor.toml").write_text(f'[contract]\nname = "ok"\n[secrets]\napify_token_item = "{item}"\n')
    with pytest.raises(HarnessError):
        actor.load_manifest(tmp_path)


def test_vocab_unset_fails_closed(root, monkeypatch):
    monkeypatch.delenv("NIX_APIFY_ADULT_VOCAB")
    assert "adult-vocabulary denylist unavailable (run through the flake wrapper)" in check(root)
    monkeypatch.setenv("NIX_APIFY_ADULT_VOCAB", "")
    assert "adult-vocabulary denylist unavailable (run through the flake wrapper)" in check(root)


def test_binary_and_untracked_files(root):
    (root / "blob.bin").write_bytes(b"\x00\x01forbiddenword\x00")
    (root / "later.md").write_text("forbiddenword\n", encoding="utf-8")  # untracked, not ignored
    git(root, "add", "blob.bin")
    problems = check(root)
    assert not any(p.startswith("blob.bin") for p in problems)  # binary: skipped
    assert any("later.md" in p and "untracked" in p for p in problems)  # what `apify push` would upload
    (root / ".gitignore").write_text("later.md\n", encoding="utf-8")
    git(root, "add", ".gitignore")
    assert check(root) == []


@pytest.mark.parametrize(
    ("keyword", "node", "pointer"),
    [
        ("prefixItems", {"type": "array", "prefixItems": [{"type": "string"}]}, "/properties/tags"),
        ("$dynamicRef", {"$dynamicRef": "#x"}, "/properties/tags"),
        ("$dynamicAnchor", {"$dynamicAnchor": "x"}, "/properties/tags"),
        ("dependentRequired", {"type": "object", "dependentRequired": {"a": ["b"]}}, "/properties/tags"),
        ("dependentSchemas", {"type": "object", "dependentSchemas": {"a": {}}}, "/properties/tags"),
        ("unevaluatedProperties", {"type": "object", "unevaluatedProperties": False}, "/properties/tags"),
        ("unevaluatedItems", {"type": "array", "unevaluatedItems": False}, "/properties/tags"),
        ("$anchor", {"$anchor": "x"}, "/properties/tags"),
        ("$recursiveRef", {"$recursiveRef": "#"}, "/properties/tags"),
        ("$recursiveAnchor", {"$recursiveAnchor": True}, "/properties/tags"),
        ("minContains", {"type": "array", "contains": {}, "minContains": 2}, "/properties/tags"),
        ("maxContains", {"type": "array", "contains": {}, "maxContains": 2}, "/properties/tags"),
        ("contentSchema", {"type": "string", "contentSchema": {}}, "/properties/tags"),
    ],
)
def test_draft07_only_keywords(root, keyword, node, pointer):
    path = root / "records" / "widget.v1.json"
    doc = json.loads(path.read_text())
    doc["properties"]["tags"] = node
    path.write_text(json.dumps(doc), encoding="utf-8")
    actor.gen_schemas(root, check=False)
    track(root)
    problems = check(root)
    assert any(keyword in p and pointer in p for p in problems), problems


def test_draft07_defs_anywhere_and_property_names_are_not_keywords(root):
    path = root / "records" / "widget.v1.json"
    doc = json.loads(path.read_text())
    doc["$defs"] = {"s": {"type": "string"}}
    doc["properties"]["prefixItems"] = {"type": "string"}  # a field NAMED like a keyword is fine
    path.write_text(json.dumps(doc), encoding="utf-8")
    actor.gen_schemas(root, check=False)
    track(root)
    problems = check(root)
    assert any("$defs" in p and p.rstrip().endswith("/$defs") for p in problems), problems
    assert not any("prefixItems" in p for p in problems)


def test_keyword_names_inside_data_values_are_not_keywords(root):
    path = root / "records" / "widget.v1.json"
    doc = json.loads(path.read_text())
    doc["properties"]["tags"] = {
        "type": "object",
        "default": {"prefixItems": 1},
        "examples": [{"$defs": 1}],
        "const": {"unevaluatedItems": 1},
        "enum": [{"$anchor": 1}],
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    actor.gen_schemas(root, check=False)
    track(root)
    assert check(root) == []


def test_tests_run_via_injected_runner(root):
    rec = Recorder()
    assert check(root, run=rec) == []
    assert len(rec.calls) == 1
    argv, cwd = rec.calls[0]
    assert argv[-3:] == ["-m", "pytest", "-q"] and Path(cwd) == root


def test_tests_run_with_plain_python_by_default(root, monkeypatch):
    monkeypatch.delenv("NIX_APIFY_TEST_PYTHON", raising=False)
    rec = Recorder()
    check(root, run=rec)
    assert rec.calls[0][0] == ["python", "-m", "pytest", "-q"]


def test_tests_run_with_the_interpreter_the_env_names(root, monkeypatch):
    # the CLI's Python wrapper puts its own bare interpreter first on PATH, so `python` there never has the
    # Actor's pytest; mkConsumer (actor = true) names the Actor's test Python here instead
    monkeypatch.setenv("NIX_APIFY_TEST_PYTHON", "/nix/store/x-test-python/bin/python")
    rec = Recorder()
    check(root, run=rec)
    assert rec.calls[0][0] == ["/nix/store/x-test-python/bin/python", "-m", "pytest", "-q"]


def test_tests_red_is_a_problem(root):
    assert any("tests failed" in p for p in check(root, run=Recorder(code=1)))


def test_no_tests_directory(root):
    shutil.rmtree(root / "tests")
    track(root)
    rec = Recorder()
    assert "no tests" in check(root, run=rec)
    assert rec.calls == []


def test_push_refuses_without_invoking_apify(root, capsys):
    (root / "x.md").write_text("forbiddenword\n", encoding="utf-8")
    track(root)
    rec = Recorder()
    assert actor.push(root, run=rec, tests_run=ok_run) == EXIT_USAGE
    assert rec.calls == []  # neither `secret` nor `apify` ran
    assert "x.md:1" in capsys.readouterr().err


def test_push_stub_apify_on_path_never_runs(root, tmp_path_factory, monkeypatch, capsys):
    """The real default runner: a failing check leaves a stub `apify` and `secret` on PATH uncalled."""
    bindir = tmp_path_factory.mktemp("bin")
    log = bindir / "calls.log"
    for name in ("apify", "secret"):
        stub = bindir / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\n', encoding="utf-8")
        stub.chmod(0o755)
    (bindir / "git").symlink_to(shutil.which("git"))  # the only real tool; PATH is bindir alone
    monkeypatch.setenv("PATH", str(bindir))
    (root / "x.md").write_text("forbiddenword\n", encoding="utf-8")
    track(root)
    assert cli.main(["actor", "push", "--root", str(root)]) == EXIT_USAGE
    assert not log.exists()
    assert "x.md:1" in capsys.readouterr().err  # the refusal came from the denylist hit


def test_push_invokes_secret_exec_with_item_name(root):
    rec = Recorder(code=0)
    assert actor.push(root, run=rec, tests_run=ok_run) == 0
    argv, cwd = rec.calls[-1]
    # the item NAME is bound to APIFY_TOKEN (`secret exec` refuses a bare service with no env binding)
    assert argv == ["secret", "exec", "APIFY_TOKEN=apify:token", "--", "apify", "push"]
    assert Path(cwd) == root and len(rec.calls) == 1


def test_push_returns_apify_exit_code(root):
    assert actor.push(root, run=Recorder(code=7), tests_run=ok_run) == 7


def test_push_needs_a_token_item(root):
    (root / "actor.toml").write_text('[contract]\nname = "widget.v1"\n', encoding="utf-8")
    track(root)
    rec = Recorder()
    assert actor.push(root, run=rec, tests_run=ok_run) == EXIT_USAGE
    assert rec.calls == []


def test_cli_push_check_json_and_exit(root, capsys):
    (root / "x.md").write_text("forbiddenword\n", encoding="utf-8")
    track(root)
    code = cli.main(["actor", "push-check", "--root", str(root), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == EXIT_USAGE and out["ok"] is False
    assert any(p.startswith("x.md:1") for p in out["problems"])


def test_load_manifest(tmp_path):
    (tmp_path / "actor.toml").write_text((FIX / "tree" / "actor.toml").read_text(), encoding="utf-8")
    m = actor.load_manifest(tmp_path)
    assert (m.contract_name, m.actor_name, m.pricing_enabled) == ("widget.v1", "widget-extractor", False)
    assert (m.publish_intent, m.apify_token_item) == ("private", "apify:token")


@pytest.mark.parametrize(
    "body",
    [
        "[contract]\nname = '../x'\n",
        "[contract]\nname = '.hidden'\n",
        '[contract]\nname = "a\\nb"\n',
        '[contract]\nname = "a\\\\b"\n',
        "[contract]\nname = 'ok'\n[publish]\nintent = 'nope'\n",
        "[contract]\nname = 'ok'\n[actor]\nname = 'Bad Name'\n",
        "[contract]\nname = 'ok'\n[pricing]\nenabled = 'yes'\n",
        "[contract]\nname = 'ok'\n[secrets]\napify_token_item = \"a\\nb\"\n",
        "[contract]\nname = 'ok'\nextra = 1\n",
        "[actor]\nname = 'fine-name'\n",
    ],
)
def test_load_manifest_refuses(tmp_path, body):
    (tmp_path / "actor.toml").write_text(body, encoding="utf-8")
    with pytest.raises(HarnessError) as e:
        actor.load_manifest(tmp_path)
    assert e.value.code == EXIT_USAGE
