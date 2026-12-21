"""`actor publish-check`: push-check plus the Store rules, offline."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from actor_runs import ok_run

from nix_apify import actor, cli

FIX = Path(__file__).parent / "fixtures" / "actor"
VOCAB = r"\b(forbiddenword)\b"
README = "\n".join(f"## {h}\n\ntext\n" for h in actor.README_HEADINGS)
PPE = {"actor-start": {"eventTitle": "Start", "eventDescription": "One run", "eventPriceUsd": 0.005}}
MANIFEST = """[actor]
name = "widget-extractor"

[contract]
name = "widget.v1"

[pricing]
enabled = true

[publish]
intent = "store"
generic = true
target_sites = []
"""


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture(autouse=True)
def vocab(monkeypatch):
    monkeypatch.setenv("NIX_APIFY_ADULT_VOCAB", VOCAB)


def seal(root):
    git(root, "init", "-q")
    git(root, "add", "-A")


@pytest.fixture
def root(tmp_path):
    shutil.copytree(FIX / "tree", tmp_path, dirs_exist_ok=True)
    shutil.copytree(FIX / "records", tmp_path / "records")
    (tmp_path / "actor.toml").write_text(MANIFEST, encoding="utf-8")
    (tmp_path / "README.md").write_text(README, encoding="utf-8")
    (tmp_path / ".actor" / "pay_per_event.json").write_text(json.dumps(PPE), encoding="utf-8")
    actor.gen_schemas(tmp_path, check=False)
    seal(tmp_path)
    return tmp_path


def check(root):
    return actor.publish_check(root, run=ok_run)


def edit_toml(root, old, new):
    p = root / "actor.toml"
    p.write_text(p.read_text().replace(old, new), encoding="utf-8")


def test_all_green(root):
    assert check(root) == []


@pytest.mark.parametrize(
    ("fields", "needle"),
    [
        ({"name": "python-start", "meta": {"templateId": "python-start"}}, "still the template's"),
        ({"meta": {"generatedBy": "<FILL-IN-MODEL>"}}, "generatedBy"),
    ],
)
def test_unrenamed_actor_refused(root, fields, needle):
    path = root / ".actor" / "actor.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    doc.update(fields)
    path.write_text(json.dumps(doc), encoding="utf-8")
    seal(root)
    assert any(needle in p for p in check(root))


def test_includes_push_check_problems(root):
    (root / ".actor" / "dataset_schema.json").write_text("{}\n", encoding="utf-8")
    assert any("schema drift" in p for p in check(root))


@pytest.mark.parametrize("heading", actor.README_HEADINGS)
def test_missing_readme_heading(root, heading):
    p = root / "README.md"
    p.write_text(p.read_text().replace(f"## {heading}", f"### {heading}"), encoding="utf-8")
    assert any(f"## {heading}" in x and "missing" in x for x in check(root))


def test_readme_heading_case_sensitive_and_unique(root):
    p = root / "README.md"
    p.write_text(p.read_text().replace("## Legal", "## legal") + "\n## Input\n", encoding="utf-8")
    problems = check(root)
    assert any("## Legal" in x and "missing" in x for x in problems)
    assert any("## Input" in x and "more than once" in x for x in problems)


def test_heading_inside_code_fence_does_not_count(root):
    (root / "README.md").write_text(README.replace("## Legal\n", "```\n## Legal\n```\n"), encoding="utf-8")
    assert any("## Legal" in x and "missing" in x for x in check(root))


def test_readme_missing(root):
    (root / "README.md").unlink()
    assert any(x.startswith("README.md:") for x in check(root))


def test_readme_path_from_actor_json(root):
    (root / "README.md").unlink()
    (root / "docs").mkdir()
    (root / "docs" / "STORE.md").write_text(README, encoding="utf-8")
    p = root / ".actor" / "actor.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), "readme": "../docs/STORE.md"}), encoding="utf-8")
    seal(root)
    assert check(root) == []


def test_readme_path_may_not_leave_root(root):
    p = root / ".actor" / "actor.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), "readme": "../../etc/passwd"}), encoding="utf-8")
    assert any("readme" in x and "outside" in x for x in check(root))


@pytest.mark.parametrize("intent", ["private", "client"])
def test_intent_not_store(root, intent):
    edit_toml(root, 'intent = "store"', f'intent = "{intent}"')
    assert "publish intent is not store" in check(root)


def test_intent_absent(root):
    edit_toml(root, 'intent = "store"\n', "")
    assert "publish intent is not store" in check(root)


def test_not_generic(root):
    edit_toml(root, "generic = true", "generic = false")
    assert any("generic" in x for x in check(root))


def test_generic_absent_defaults_false(root):
    edit_toml(root, "generic = true\n", "")
    assert any("generic" in x for x in check(root))


def test_target_sites_must_be_empty(root):
    edit_toml(root, "target_sites = []", 'target_sites = ["example.invalid"]')
    assert any("target_sites" in x for x in check(root))


def test_pricing_disabled(root):
    edit_toml(root, "enabled = true", "enabled = false")
    assert any("pricing" in x and "enabled" in x for x in check(root))


def test_pricing_file_missing(root):
    (root / ".actor" / "pay_per_event.json").unlink()
    assert any(x.startswith(".actor/pay_per_event.json:") for x in check(root))


def write_ppe(root, doc):
    (root / ".actor" / "pay_per_event.json").write_text(json.dumps(doc), encoding="utf-8")


@pytest.mark.parametrize("price", [0, -1, None, "0.01", True])
def test_event_price_must_be_positive_number(root, price):
    write_ppe(root, {**PPE, "extra": {"eventTitle": "x", "eventPriceUsd": price}})
    assert any("extra" in x and "eventPriceUsd" in x for x in check(root))


def test_event_price_missing(root):
    write_ppe(root, {"extra": {"eventTitle": "x"}})
    assert any("extra" in x and "eventPriceUsd" in x for x in check(root))


def test_list_form_accepted_and_checked(root):
    write_ppe(root, [{"eventName": "a", "eventPriceUsd": 0.01}])
    assert check(root) == []
    write_ppe(root, [{"eventName": "a", "eventPriceUsd": 0.01}, {"eventName": "b", "eventPriceUsd": 0}])
    assert any("event b" in x and "eventPriceUsd" in x for x in check(root))


@pytest.mark.parametrize("doc", [{}, [], "x", 3])
def test_no_events_or_wrong_shape(root, doc):
    write_ppe(root, doc)
    assert any(x.startswith(".actor/pay_per_event.json:") for x in check(root))


def test_pricing_disabled_is_one_problem_not_two(root):
    edit_toml(root, "enabled = true", "enabled = false")
    (root / ".actor" / "pay_per_event.json").unlink()
    assert sum("pricing" in x for x in check(root)) == 1


def set_props(root, props):
    p = root / "records" / "widget.v1.json"
    doc = json.loads(p.read_text())
    doc["properties"] = props
    p.write_text(json.dumps(doc), encoding="utf-8")
    actor.gen_schemas(root, check=False)
    seal(root)


@pytest.mark.parametrize(
    "name",
    ["email", "phone", "address", "birth", "first_name", "last_name", "full_name", "ssn", "passport",
     "contact_email", "email_address", "home_phone", "passport_no", "Email", "contactEmail",
     "emails", "phones", "addresses", "first-name", "contact-email", "e.mail", "email2", "SSNValue",
     "birthday", "e mail", "userEmail", "HTTPEmail"],
)  # fmt: skip
def test_personal_data_field_refused(root, name):
    set_props(root, {"id": {"type": "string"}, name: {"type": "string"}})
    assert any(f"/properties/{name}" in x and "personal-data" in x for x in check(root))


def set_input_props(root, props):
    p = root / ".actor" / "input_schema.json"
    doc = json.loads(p.read_text())
    doc["properties"] = props
    p.write_text(json.dumps(doc), encoding="utf-8")
    seal(root)


@pytest.mark.parametrize("name", ["dateOfBirth", "email2", "contact-email", "birthday", "phone"])
def test_personal_data_input_property_refused(root, name):
    set_input_props(root, {"startUrls": {"type": "array"}, name: {"type": "string"}})
    want = f".actor/input_schema.json:/properties/{name}: personal-data field name"
    assert want in check(root)


def test_personal_data_nested_input_property_pointer(root):
    set_input_props(
        root,
        {"filters": {"type": "object", "properties": {"contactEmail": {"type": "string"}}}},
    )
    want = ".actor/input_schema.json:/properties/filters/properties/contactEmail: personal-data field name"
    assert want in check(root)


def test_ordinary_input_passes(root):
    set_input_props(root, {"startUrls": {"type": "array"}, "maxPages": {"type": "integer"}})
    assert not any("personal-data" in x for x in check(root))


def test_input_property_values_are_never_echoed(root):
    set_input_props(root, {"x": {"type": "string", "default": "jane@example.invalid", "enum": ["email"]}})
    assert not any("personal-data" in x for x in check(root))


@pytest.mark.parametrize("state", ["missing", "unreadable"])
def test_unreadable_input_schema_is_reported_once_as_before(root, state):
    p = root / ".actor" / "input_schema.json"
    if state == "missing":
        p.unlink()
    else:
        p.write_text("{not json", encoding="utf-8")
    seal(root)
    problems = check(root)
    assert sum("input_schema.json" in x for x in problems) == 1
    assert not any("personal-data" in x for x in problems)


def test_personal_data_nested_names_pointer(root):
    set_props(
        root,
        {"owner": {"type": "object", "properties": {"contact": {"type": "array", "items": {
            "type": "object", "properties": {"phone": {"type": "string"}}}}}}},
    )  # fmt: skip
    assert any("/properties/owner/properties/contact/items/properties/phone" in x for x in check(root))


@pytest.mark.parametrize("name", ["emailing", "telephone_pole", "addressable", "title"])
def test_lookalike_names_pass(root, name):
    set_props(root, {"id": {"type": "string"}, name: {"type": "string"}})
    assert check(root) == []


def test_personal_data_in_enum_value_is_not_a_field(root):
    set_props(root, {"kind": {"type": "string", "enum": ["email", "phone"], "default": "email"}})
    assert check(root) == []


def test_denylist_is_one_constant():
    assert "email" in actor.PERSONAL_DATA_TERMS
    src = Path(actor.__file__).read_text()
    assert len(re.findall(r'"passport"', src)) == 1


def test_cli_exit_and_stderr(root, capsys, monkeypatch):
    monkeypatch.setattr(actor, "publish_check", lambda r: ["a problem"])
    assert cli.main(["actor", "publish-check", "--root", str(root)]) == 2
    assert "a problem" in capsys.readouterr().err


def test_cli_json_bounded(root, capsys, monkeypatch):
    many = [f"problem {i} " + "x" * 400 for i in range(200)]
    monkeypatch.setattr(actor, "publish_check", lambda r: many)
    assert cli.main(["actor", "publish-check", "--root", str(root), "--json"]) == 2
    raw = capsys.readouterr().out
    assert len(raw.encode()) <= 1024
    out = json.loads(raw)
    assert out["ok"] is False and out["count"] == 200
    assert out["problems"][0].startswith("problem 0") and 1 <= len(out["problems"]) < 200


def test_cli_json_ok(root, capsys, monkeypatch):
    monkeypatch.setattr(actor, "publish_check", lambda r: [])
    assert cli.main(["actor", "publish-check", "--root", str(root), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "count": 0, "problems": []}


def test_manifest_accepts_new_keys_and_old_fixture_defaults(root):
    m = actor.load_manifest(root)
    assert m.generic is True and m.target_sites == ()
    shutil.copy(FIX / "tree" / "actor.toml", root / "actor.toml")
    m = actor.load_manifest(root)
    assert m.generic is False and m.target_sites == ()


@pytest.mark.parametrize("price", ["NaN", "Infinity", "1e999"])
def test_event_price_must_be_finite(root, price):
    doc = '{"a": {"eventTitle": "x", "eventPriceUsd": ' + price + "}}"
    (root / ".actor" / "pay_per_event.json").write_text(doc, encoding="utf-8")
    assert any("event a" in x and "eventPriceUsd" in x for x in check(root))


def test_heading_with_indent_and_closing_hashes_counts(root):
    (root / "README.md").write_text(README.replace("## Legal\n", "   ## Legal ##\n"), encoding="utf-8")
    assert check(root) == []


def test_heading_with_four_space_indent_is_code(root):
    (root / "README.md").write_text(README.replace("## Legal\n", "    ## Legal\n"), encoding="utf-8")
    assert any("## Legal" in x and "missing" in x for x in check(root))


def test_fence_closes_only_with_same_char_and_enough_length(root):
    text = README.replace("## Legal\n", "````\n```\n## Legal\n```\n````\n")
    (root / "README.md").write_text(text, encoding="utf-8")
    assert any("## Legal" in x and "missing" in x for x in check(root))
    text = README.replace("## Legal\n", "```\n~~~\n```\n## Legal\n")
    (root / "README.md").write_text(text, encoding="utf-8")
    assert check(root) == []


def test_readme_candidate_outside_root_is_skipped_for_in_root_one(root):
    p = root / ".actor" / "actor.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), "readme": "README.md"}), encoding="utf-8")
    assert check(root) == []


# ---- actor push with [publish] intent = "store": the Store rules gate the push too (final review I2) ------
def pushable(root, intent="store"):
    edit_toml(root, 'intent = "store"', f'intent = "{intent}"')
    p = root / "actor.toml"
    p.write_text(p.read_text() + '\n[secrets]\napify_token_item = "apify:token"\n', encoding="utf-8")
    git(root, "add", "-A")


def push(root):
    calls = []

    def apify(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    return actor.push(root, run=apify, tests_run=ok_run), calls


def test_store_push_green_invokes_apify(root):
    pushable(root)
    code, calls = push(root)
    assert code == 0 and calls == [["secret", "exec", "APIFY_TOKEN=apify:token", "--", "apify", "push"]]


@pytest.mark.parametrize(
    ("breakage", "needle"),
    [
        (
            lambda r: (r / "README.md").write_text(README.replace("## Legal\n", ""), encoding="utf-8"),
            "## Legal",
        ),
        (lambda r: edit_toml(r, "enabled = true", "enabled = false"), "[pricing] enabled"),
        (lambda r: edit_toml(r, "generic = true", "generic = false"), "generic"),
        (
            lambda r: (r / ".actor" / "pay_per_event.json").write_text('{"a": {"eventPriceUsd": 0}}'),
            "event a",
        ),
    ],
)
def test_store_push_refuses_on_a_store_problem_and_never_starts_apify(root, breakage, needle, capsys):
    pushable(root)
    breakage(root)
    git(root, "add", "-A")
    code, calls = push(root)
    assert code == actor.EXIT_USAGE and calls == []
    assert needle in capsys.readouterr().err


def test_private_push_skips_the_store_rules(root):
    pushable(root, intent="private")
    (root / "README.md").write_text("# no Store sections\n", encoding="utf-8")
    edit_toml(root, "generic = true", "generic = false")
    git(root, "add", "-A")
    code, calls = push(root)
    assert code == 0 and len(calls) == 1
