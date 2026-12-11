"""`actor gen-schemas`: .actor/dataset_schema.json generated from the record contract (the one source)."""

import json
import shutil
from pathlib import Path

import pytest

from nix_apify import actor, cli
from nix_apify.errors import EXIT_FAILURE, EXIT_USAGE, HarnessError

FIX = Path(__file__).parent / "fixtures" / "actor"
OUT = Path(".actor") / "dataset_schema.json"


@pytest.fixture
def root(tmp_path):
    shutil.copytree(FIX / "records", tmp_path / "records")
    (tmp_path / "actor.toml").write_text('[contract]\nname = "widget.v1"\n', encoding="utf-8")
    return tmp_path


def test_gen_matches_golden(root):
    assert actor.gen_schemas(root, check=False) == [OUT]
    assert (root / OUT).read_bytes() == (FIX / "golden" / "dataset_schema.json").read_bytes()
    doc = json.loads((root / OUT).read_text())
    assert doc["actorSpecification"] == 1
    assert list(doc["views"]) == ["overview"]
    assert doc["views"]["overview"]["display"]["component"] == "table"


def test_check_red_on_drift(root):
    assert actor.gen_schemas(root, check=True) == [OUT]  # a missing file counts as drift
    assert not (root / OUT).exists()  # --check writes nothing
    actor.gen_schemas(root, check=False)
    assert actor.gen_schemas(root, check=True) == []
    (root / OUT).write_text("{}\n", encoding="utf-8")
    assert actor.gen_schemas(root, check=True) == [OUT]
    assert (root / OUT).read_text() == "{}\n"


def test_check_cli_exit_1_lists_drifted_path(root, capsys):
    assert cli.main(["actor", "gen-schemas", "--root", str(root), "--check"]) == EXIT_FAILURE
    assert str(OUT) in capsys.readouterr().err
    assert not (root / OUT).exists()
    assert cli.main(["actor", "gen-schemas", "--root", str(root)]) == 0
    assert cli.main(["actor", "gen-schemas", "--root", str(root), "--check"]) == 0


def test_nested_fields_top_level_only(root):
    actor.gen_schemas(root, check=False)
    view = json.loads((root / OUT).read_text())["views"]["overview"]
    assert view["transformation"]["fields"] == [
        "id", "title", "url", "duration_s", "price", "uploaded_at", "hd", "tags", "owner",
    ]  # fmt: skip
    props = view["display"]["properties"]
    assert props["owner"]["format"] == "object" and props["tags"]["format"] == "array"
    assert "name" not in props and "verified" not in props  # nested keys never become columns


def test_deterministic(root):
    actor.gen_schemas(root, check=False)
    first = (root / OUT).read_bytes()
    actor.gen_schemas(root, check=False)
    assert (root / OUT).read_bytes() == first


def test_missing_manifest_or_contract_exit_2(root):
    (root / "records" / "widget.v1.json").unlink()
    with pytest.raises(HarnessError) as e:
        actor.gen_schemas(root, check=False)
    assert e.value.code == EXIT_USAGE and "widget.v1.json" in e.value.msg
    (root / "actor.toml").write_text("[other]\n", encoding="utf-8")
    with pytest.raises(HarnessError) as e:
        actor.gen_schemas(root, check=False)
    assert e.value.code == EXIT_USAGE and "contract" in e.value.msg
    (root / "actor.toml").unlink()
    with pytest.raises(HarnessError) as e:
        actor.gen_schemas(root, check=False)
    assert e.value.code == EXIT_USAGE and "actor.toml" in e.value.msg


@pytest.mark.parametrize("toml_name", ['"../x"', '"a/b"', '".hidden"', r'"x\\y"', r'"a\u0000b"', r'"a\nb"'])
def test_unsafe_contract_name_exit_2(root, toml_name):
    (root / "actor.toml").write_text(f"[contract]\nname = {toml_name}\n", encoding="utf-8")
    with pytest.raises(HarnessError) as e:
        actor.gen_schemas(root, check=False)
    assert e.value.code == EXIT_USAGE and "contract" in e.value.msg
    assert not (root / ".actor").exists()


def test_write_error_is_clean_exit_1_and_atomic(root):
    (root / ".actor").write_text("not a directory", encoding="utf-8")  # the write cannot succeed
    with pytest.raises(HarnessError) as e:
        actor.gen_schemas(root, check=False)
    assert e.value.code == EXIT_FAILURE and ".actor" in e.value.msg
    assert (root / ".actor").read_text() == "not a directory"


def test_write_leaves_no_temp_file(root):
    actor.gen_schemas(root, check=False)
    assert [p.name for p in (root / ".actor").iterdir()] == ["dataset_schema.json"]


@pytest.mark.parametrize(
    ("prop", "expected"),
    [
        ({"type": ["string", "null"]}, "text"),
        ({"type": ["integer", "null"]}, "number"),
        ({"type": ["string", "null"], "format": "uri"}, "link"),
        ({"type": ["null"]}, "text"),
        ({"anyOf": [{"type": "string", "format": "date-time"}, {"type": "null"}]}, "date"),
        ({"oneOf": [{"type": "null"}, {"type": "boolean"}]}, "boolean"),
    ],
)
def test_column_format_accepts_union_types(prop, expected):
    assert actor._column_format(prop) == expected
