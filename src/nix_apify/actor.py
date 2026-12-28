"""Producing Actors: `actor gen-schemas` writes .actor/dataset_schema.json from the record contract.

The record contract (records/<name>.json, a JSON Schema) is the ONE source of an Actor's output shape; the
dataset schema is derived from it, never hand-edited. Output is deterministic (fixed key order, no
clock), so `--check` is a byte comparison and the flake drift gate.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET  # pytest's own JUnit report, in a temp dir push-check made
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema

from nix_apify.config import schema_path
from nix_apify.errors import EXIT_FAILURE, EXIT_USAGE, HarnessError
from nix_apify.profile import RECORD_RE

DATASET_SCHEMA = Path(".actor") / "dataset_schema.json"
_ACTOR_NAME = re.compile(r"[a-z0-9-]{3,63}")
_DROPPED = ("$schema", "$id")  # identify the contract document, not the fields it describes


@dataclass(frozen=True)
class Manifest:
    """actor.toml (actor-manifest.v1). Only `contract_name` is required; the rest is None when absent."""

    contract_name: str
    actor_name: str | None = None
    pricing_enabled: bool | None = None
    publish_intent: str | None = None
    generic: bool = False
    target_sites: tuple[str, ...] = ()
    apify_token_item: str | None = None


def _control(name: str) -> bool:
    return any(ord(c) < 32 or ord(c) == 127 for c in name)


def load_manifest(root: Path) -> Manifest:
    """<root>/actor.toml validated against schemas/actor-manifest.v1.json; any fault is exit 2."""
    try:
        raw = tomllib.loads((root / "actor.toml").read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, "actor.toml not found in the Actor root") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise HarnessError(EXIT_USAGE, "actor.toml is unreadable or not valid TOML") from None
    schema = json.loads(schema_path("actor-manifest.v1.json").read_text(encoding="utf-8"))
    errors = sorted(
        jsonschema.Draft202012Validator(schema).iter_errors(raw), key=lambda e: list(e.absolute_path)
    )
    if errors:
        # path + keyword only: jsonschema's message echoes the offending value, which could be a pasted token
        found = "; ".join(
            f"{'.'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.validator}"
            + (f" {e.validator_value}" if e.validator == "required" else "")
            for e in errors[:3]
        )
        raise HarnessError(EXIT_USAGE, f"actor.toml: {found}")
    contract, actor_sec = raw["contract"]["name"], raw.get("actor", {})
    item = raw.get("secrets", {}).get("apify_token_item")
    if not RECORD_RE.fullmatch(contract):  # the profile's rule (one source): a plain file name
        raise HarnessError(EXIT_USAGE, "actor.toml: [contract] name must be a plain record contract name")
    if item is not None and _control(item):
        raise HarnessError(EXIT_USAGE, "actor.toml: [secrets] apify_token_item has a control character")
    if "name" in actor_sec and not _ACTOR_NAME.fullmatch(actor_sec["name"]):
        raise HarnessError(EXIT_USAGE, "actor.toml: [actor] name must match ^[a-z0-9-]{3,63}$")
    return Manifest(
        contract_name=contract,
        actor_name=actor_sec.get("name"),
        pricing_enabled=raw.get("pricing", {}).get("enabled"),
        publish_intent=raw.get("publish", {}).get("intent"),
        generic=raw.get("publish", {}).get("generic", False),
        target_sites=tuple(raw.get("publish", {}).get("target_sites", [])),
        apify_token_item=item,
    )


def _load_contract(root: Path, name: str) -> dict[str, Any]:
    rel = Path("records") / f"{name}.json"
    try:
        doc = json.loads((root / rel).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, f"record contract {rel} not found") from None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise HarnessError(EXIT_USAGE, f"record contract {rel} is unreadable or not valid JSON") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("properties"), dict):
        raise HarnessError(EXIT_USAGE, f"record contract {rel} must be an object schema with `properties`")
    return doc


def _column_format(prop: Any) -> str:
    """The Apify display format of one top-level property, from its JSON Schema type (nested values stay
    one `object` / `array` cell; only top-level properties become columns)."""
    if not isinstance(prop, dict):
        return "text"
    kind = prop.get("type")
    if isinstance(kind, list):  # a union such as ["string", "null"]: the first non-null member decides
        kind = next((k for k in kind if k != "null" and isinstance(k, str)), None)
    elif kind is None:  # anyOf / oneOf of typed members: the first non-null member decides
        for member in [*(prop.get("anyOf") or []), *(prop.get("oneOf") or [])]:
            if isinstance(member, dict) and member.get("type") != "null":
                return _column_format(member)
    if kind == "string":
        return {"uri": "link", "date-time": "date"}.get(prop.get("format"), "text")
    return {
        "integer": "number",
        "number": "number",
        "boolean": "boolean",
        "array": "array",
        "object": "object",
    }.get(kind, "text")


def render_dataset_schema(contract: dict[str, Any]) -> str:
    fields = {k: v for k, v in contract.items() if k not in _DROPPED}
    props = contract["properties"]
    doc = {
        "actorSpecification": 1,
        "fields": fields,
        "views": {
            "overview": {
                "title": "Overview",
                "transformation": {"fields": list(props)},
                "display": {
                    "component": "table",
                    "properties": {n: {"label": n, "format": _column_format(p)} for n, p in props.items()},
                },
            }
        },
    }
    return json.dumps(doc, indent=2, sort_keys=False) + "\n"


def _write_atomic(target: Path, data: bytes, rel: Path) -> None:
    """Temp file in the target's directory, then os.replace; a failure names the path only."""
    tmp = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".gen-schemas-")
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, target)
        tmp = None
    except OSError:
        raise HarnessError(EXIT_FAILURE, f"cannot write {rel}") from None
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def gen_schemas(root: Path, check: bool) -> list[Path]:
    """Write the generated schema files under `root`; returns the paths (relative to `root`) that were
    written, or with `check=True` the ones that differ (missing counts) and nothing is written."""
    want = render_dataset_schema(_load_contract(root, load_manifest(root).contract_name)).encode("utf-8")
    target = root / DATASET_SCHEMA
    current = target.read_bytes() if target.is_file() else None
    if current == want:
        return []
    if not check:
        _write_atomic(target, want, DATASET_SCHEMA)
    return [DATASET_SCHEMA]


# ---- push-check / push ------------------------------------------------------------------------------

VOCAB_ENV = "NIX_APIFY_ADULT_VOCAB"  # the flake wrapper exports scrape-harness lib.adultVocab here
# The interpreter the Actor's tests run with (default `python` from PATH). The CLI's own Python wrapper puts
# its bare interpreter first on PATH, so mkConsumer (actor = true) names the Actor's test Python here.
TEST_PYTHON_ENV = "NIX_APIFY_TEST_PYTHON"
_TOKEN = re.compile(r"apify_api_[A-Za-z0-9]{20,}")
_ACTOR_VERSION = re.compile(r"\d+\.\d+")
# Apify's dataset `fields` is JSON Schema draft-07: these 2019-09 / 2020-12 keywords are not understood.
# Derived from jsonschema's own keyword tables (every validator 2019-09 or 2020-12 has that draft-07
# lacks), plus the later keywords jsonschema reads without a validator of their own: identifiers and
# containers (`$defs`, the anchors), `contentSchema` (annotation only) and `minContains` / `maxContains`
# (read inside the `contains` validator). Only that second set is kept by hand.
_LATER_NON_VALIDATORS = frozenset(
    {"$defs", "$anchor", "$dynamicAnchor", "$recursiveAnchor", "contentSchema", "minContains", "maxContains"}
)
_NOT_DRAFT07 = (
    frozenset(jsonschema.Draft201909Validator.VALIDATORS)
    | frozenset(jsonschema.Draft202012Validator.VALIDATORS)
) - frozenset(jsonschema.Draft7Validator.VALIDATORS) | _LATER_NON_VALIDATORS
_DATA_VALUES = frozenset({"enum", "const", "default", "examples", "example"})  # values, not sub-schemas
_NAME_MAPS = frozenset({"properties", "patternProperties", "definitions", "dependencies"})  # keys are names
_RunFn = Callable[..., Any]  # subprocess.run-shaped: (argv, cwd=..., check=...) -> .returncode


def _pointer(parts: list[str]) -> str:
    return "".join("/" + p.replace("~", "~0").replace("/", "~1") for p in parts)


def _schema_keys(
    node: Any, parts: list[str], name_map: str | None = None
) -> Iterator[tuple[list[str], str, str | None]]:
    """Every key of a schema, depth first, as (pointer parts incl. the key, key, name_map): `name_map` is the
    keyword (`properties`, ...) when the key is a field name rather than a keyword, else None. Values of
    enum / const / default / examples are data, not schema, and are not entered."""
    if isinstance(node, dict):
        for key, child in node.items():
            if not name_map and key in _DATA_VALUES:
                continue
            yield [*parts, key], key, name_map
            yield from _schema_keys(child, [*parts, key], key if not name_map and key in _NAME_MAPS else None)
    elif isinstance(node, list):
        for i, child in enumerate(node):
            yield from _schema_keys(child, [*parts, str(i)])


def _non_draft07(node: Any, out: list[str]) -> None:
    """Keywords outside draft-07 anywhere in a schema; the keys of a name map (field names) are not keywords."""
    for parts, key, name_map in _schema_keys(node, []):
        if not name_map and key in _NOT_DRAFT07:
            out.append(f"`{key}` is not JSON Schema draft-07 (Apify dataset fields): {_pointer(parts)}")


def _read_json_object(root: Path, rel: str) -> tuple[dict[str, Any] | None, str | None]:
    try:
        doc = json.loads((root / rel).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"{rel}: not found"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, f"{rel}: unreadable or not valid JSON"
    if not isinstance(doc, dict):
        return None, f"{rel}: must be a JSON object"
    return doc, None


def _is_int(value: Any, want: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == want


def _actor_json_problems(root: Path) -> list[str]:
    rel = ".actor/actor.json"
    doc, err = _read_json_object(root, rel)
    if doc is None:
        return [err or rel]
    out = []
    if not _is_int(doc.get("actorSpecification"), 1):
        out.append(f"{rel}: actorSpecification must be 1")
    if not isinstance(doc.get("name"), str) or not _ACTOR_NAME.fullmatch(doc["name"]):
        out.append(f"{rel}: name must match ^[a-z0-9-]{{3,63}}$")
    if not isinstance(doc.get("version"), str) or not _ACTOR_VERSION.fullmatch(doc["version"]):
        out.append(rf"{rel}: version must match ^\d+\.\d+$")
    return out


def _input_schema_problems(root: Path) -> list[str]:
    rel = ".actor/input_schema.json"
    doc, err = _read_json_object(root, rel)
    if doc is None:
        return [err or rel]
    out = []
    if not isinstance(doc.get("title"), str) or not doc["title"]:
        out.append(f"{rel}: title is required")
    if doc.get("type") != "object":
        out.append(f"{rel}: type must be object")
    if not _is_int(doc.get("schemaVersion"), 1):
        out.append(f"{rel}: schemaVersion must be 1")
    if not isinstance(doc.get("properties"), dict):
        out.append(f"{rel}: properties must be an object")
    return out


def _git_files(root: Path, *args: str) -> list[str] | None:
    """`git ls-files -z` in root (tracked by default); None when root is not a git work tree."""
    try:
        done = subprocess.run(["git", "ls-files", "-z", *args], cwd=root, capture_output=True, check=False)
    except OSError:
        return None
    if done.returncode != 0:
        return None
    return [f for f in done.stdout.decode("utf-8", "surrogateescape").split("\0") if f]


def _scan(root: Path, files: list[str], vocab: re.Pattern[str] | None) -> list[str]:
    """`file:line: <kind>` for each hit; the matched text is never kept or printed. Binary files are skipped."""
    out = []
    for rel in files:
        try:
            data = (root / rel).read_bytes()
        except FileNotFoundError:
            continue  # tracked but deleted from the work tree: nothing to upload
        except OSError:
            out.append(f"{rel}:0: unreadable tracked file, so not scanned")
            continue
        if b"\0" in data[:8192]:
            continue  # binary
        text = data.decode("utf-8", errors="replace")  # a Latin-1 file is still scanned
        for n, line in enumerate(text.splitlines(), 1):
            if vocab is not None and vocab.search(line):
                out.append(f"{rel}:{n}: adult vocabulary")
            if _TOKEN.search(line):
                out.append(f"{rel}:{n}: token-shaped string")
    return out


def _passed(report: Path) -> int:
    """Tests that passed per pytest's JUnit report (tests - failures - errors - skipped); 0 when unreadable."""
    try:
        top = ET.parse(report).getroot()
    except (OSError, ET.ParseError):
        return 0
    suites = [top] if top.tag == "testsuite" else list(top.iter("testsuite"))
    try:
        return sum(
            int(s.get("tests", 0)) - sum(int(s.get(k, 0)) for k in ("failures", "errors", "skipped"))
            for s in suites
        )
    except ValueError:
        return 0


def _test_problems(root: Path, run: _RunFn) -> list[str]:
    """`<test python> -m pytest -q` in root: red, or green with no test passed (all skipped, none
    collected), is a problem. The JUnit report goes to a temp dir outside root, so it is never untracked."""
    python = os.environ.get(TEST_PYTHON_ENV) or "python"
    with tempfile.TemporaryDirectory(prefix="nix-apify-pytest-") as tmp:
        report = Path(tmp) / "junit.xml"
        try:
            argv = [python, "-m", "pytest", "-q", f"--junitxml={report}"]
            code = run(argv, cwd=root, check=False).returncode
        except OSError:
            return [
                f"tests could not run (`{python}` not found; run from the Actor's dev shell or `nix run`)"
            ]
        if code != 0:
            return [f"tests failed (pytest exit {code}; is pytest available? run from the Actor's dev shell)"]
        if _passed(report) < 1:
            return ["tests: no test passed (all skipped, none collected, or no pytest report)"]
    return []


def push_check(root: Path, run: _RunFn = subprocess.run) -> list[str]:
    """Every reason this Actor must not be pushed (empty = pass). Offline; never prints a matched text."""
    return _check(root, run)[0]


def _check(root: Path, run: _RunFn) -> tuple[list[str], Manifest | None]:
    problems: list[str] = []
    manifest = None
    try:
        manifest = load_manifest(root)
        if gen_schemas(root, check=True):
            problems.append(
                f"schema drift: {DATASET_SCHEMA.as_posix()} differs from the contract (actor gen-schemas)"
            )
        _non_draft07(_load_contract(root, manifest.contract_name), problems)
    except HarnessError as e:
        problems.append(e.msg)
    problems += _actor_json_problems(root) + _input_schema_problems(root)

    pattern = os.environ.get(VOCAB_ENV, "")
    vocab = None
    if not pattern:
        problems.append("adult-vocabulary denylist unavailable (run through the flake wrapper)")
    else:
        try:
            vocab = re.compile(pattern, re.IGNORECASE)
        except re.error:
            problems.append(f"adult-vocabulary denylist ({VOCAB_ENV}) is not a valid pattern")
    tracked = _git_files(root)
    if tracked is None:
        problems.append("not a git work tree")
    else:
        problems += _scan(root, tracked, vocab)

    if not (root / "tests").is_dir():
        problems.append("no tests")
    else:
        problems += _test_problems(root, run)

    if tracked is not None:
        # `apify push` uploads every file git does not ignore, so an untracked one would go out unscanned.
        # Listed AFTER the tests, which may create files.
        untracked = _git_files(root, "--others", "--exclude-standard")
        if untracked is None:
            problems.append("could not list untracked files (git failed), so none were checked")
        for rel in untracked or []:
            problems.append(f"{rel}: untracked and not ignored, so not scanned (git add it or ignore it)")
    return problems, manifest


TEMPLATE_NAMES = ("python-start",)  # Apify template names an Actor must not keep (templates.actor's upstream)


def _unrenamed_problems(root: Path) -> list[str]:
    """An Actor still carrying its template's identity: `.actor/actor.json` name equal to its
    `meta.templateId` (or a known template name), or `meta.generatedBy` still the `<FILL-IN...>` placeholder.
    Refused by push and publish-check only: push-check (the template's own flake check) stays green on a
    fresh `nix flake init`."""
    doc, _ = _read_json_object(root, ".actor/actor.json")
    if doc is None:
        return []  # push-check already reports a missing or invalid actor.json
    meta = doc.get("meta") if isinstance(doc.get("meta"), dict) else {}
    out = []
    name = doc.get("name")
    if isinstance(name, str) and (name == meta.get("templateId") or name in TEMPLATE_NAMES):
        out.append(f".actor/actor.json: name is still the template's ({name}); rename the Actor")
    generated = meta.get("generatedBy")
    if isinstance(generated, str) and generated.startswith("<FILL-IN"):
        out.append(".actor/actor.json: meta.generatedBy is still the template's <FILL-IN...> placeholder")
    return out


def push(root: Path, run: _RunFn = subprocess.run, *, tests_run: _RunFn = subprocess.run) -> int:
    """push-check, then `secret exec APIFY_TOKEN=<item> -- apify push`. Any problem prints and returns 2 with
    `apify` never started. `secret` reads the token from the Keychain by item NAME; it never reaches this
    process. Also refuses an Actor still named as its template (_unrenamed_problems), and, with `[publish]
    intent = "store"`, one that breaks publish-check's Store rules (README, generic, pricing, personal data)."""
    problems, manifest = _check(root, tests_run)
    problems += _unrenamed_problems(root)
    if manifest is not None and manifest.publish_intent == "store":
        # a push builds the tag Store users run once the Actor is listed: the Store rules gate it too
        problems += _readme_problems(root) + _store_problems(root, manifest)
    item = manifest.apify_token_item if manifest else None
    if not problems and not item:
        problems.append("actor.toml: [secrets] apify_token_item is required to push")
    if problems:
        for line in problems:
            print(line, file=sys.stderr)
        return EXIT_USAGE
    # `secret exec` refuses a bare service with no env binding, so the item name is bound to APIFY_TOKEN
    argv = ["secret", "exec", f"APIFY_TOKEN={item}", "--", "apify", "push"]
    try:
        return run(argv, cwd=root, check=False).returncode
    except OSError:
        print("`secret` could not be started (not on PATH)", file=sys.stderr)
        return EXIT_USAGE


# ---- publish-check ----------------------------------------------------------------------------------

README_HEADINGS = ("What it does", "Input", "Output", "Pricing", "Limits", "Legal")
# A STARTING set, not a complete privacy review: a contract field named like one of these (exactly, or as
# `<prefix>_term` / `term_<suffix>`; camelCase is read as snake_case) is refused for a Store listing.
PERSONAL_DATA_TERMS = (
    "email", "phone", "address", "birth", "first_name", "last_name", "full_name", "ssn", "passport",
)  # fmt: skip
PAY_PER_EVENT = ".actor/pay_per_event.json"
# The README scan reads only CommonMark's ATX `##` headings outside fenced code blocks (spec 0.31.2
# §4.2 and §4.5: up to 3 spaces of indent, a closing fence of the same character at least as long).
# Rejected: markdown-it-py's token stream (`heading_open` with tag h2). It is in nixpkgs, but it would add
# a second runtime dependency to the CLI closure, which is jsonschema only (stdlib-first, the design
# spec's tech stack). The cost of this choice: setext headings and headings inside lists or block quotes
# are not seen (a README that uses them for a required section is refused), and a `## ` line inside a raw
# HTML block is counted as a heading.
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_HEADING = re.compile(r" {0,3}## +(.*?)(?: +#+)? *$")


def _readme_problems(root: Path) -> list[str]:
    name = "README.md"
    actor_json, _ = _read_json_object(root, ".actor/actor.json")
    declared = actor_json.get("readme") if actor_json else None
    if isinstance(declared, str) and declared:
        name = declared
    # the declared path is relative to .actor/ or to the root; only candidates inside the root are considered
    real = root.resolve()
    candidates = [c for c in ((real / ".actor" / name).resolve(), (real / name).resolve())
                  if c.is_relative_to(real)]  # fmt: skip
    if not candidates:
        return [f"{name}: readme path is outside the Actor root"]
    path = next((c for c in candidates if c.is_file()), candidates[0])
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [f"{name}: not found"]
    except (OSError, UnicodeDecodeError):
        return [f"{name}: unreadable"]
    seen: list[str] = []
    fence: tuple[str, int] | None = None  # (character, length) of the open code fence
    for line in text.splitlines():
        opened = _FENCE.match(line)
        if fence is not None:
            if opened and opened[1][0] == fence[0] and len(opened[1]) >= fence[1] and not opened[2].strip():
                fence = None
        elif opened:
            fence = (opened[1][0], len(opened[1]))
        elif heading := _HEADING.fullmatch(line):
            seen.append(heading[1])
    out = []
    for heading in README_HEADINGS:
        count = seen.count(heading)
        if count == 0:
            out.append(f"{name}: section `## {heading}` is missing")
        elif count > 1:
            out.append(f"{name}: section `## {heading}` appears more than once")
    return out


def _event_problems(doc: Any) -> list[str]:
    """Apify's pay_per_event.json: a map {eventName: {eventTitle, eventDescription, eventPriceUsd}}; a list
    of the same objects each carrying `eventName` is accepted too. Every event needs eventPriceUsd > 0."""
    rel = PAY_PER_EVENT
    if isinstance(doc, dict):
        events = list(doc.items())
    elif isinstance(doc, list):
        events = [(e.get("eventName") if isinstance(e, dict) else None, e) for e in doc]
    else:
        return [f"{rel}: must be a map of events or a list of events"]
    if not events:
        return [f"{rel}: no events"]
    out = []
    for i, (name, event) in enumerate(events):
        label = name if isinstance(name, str) and name else f"#{i}"
        price = event.get("eventPriceUsd") if isinstance(event, dict) else None
        if (
            not isinstance(price, int | float)
            or isinstance(price, bool)
            or abs(price) == math.inf  # not isfinite(): that raises OverflowError on a huge int
            or not price > 0
        ):
            out.append(f"{rel}: event {label}: eventPriceUsd must be a number above 0")
    return out


def _pricing_problems(root: Path, manifest: Manifest) -> list[str]:
    if manifest.pricing_enabled is not True:
        return ["actor.toml: [pricing] enabled must be true"]
    doc, err = _read_json_object_any(root, PAY_PER_EVENT)
    return [err] if err else _event_problems(doc)


def _read_json_object_any(root: Path, rel: str) -> tuple[Any, str | None]:
    try:
        return json.loads((root / rel).read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, f"{rel}: not found (pricing is enabled)"
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, f"{rel}: unreadable or not valid JSON"


def _personal(name: str) -> str | None:
    """The denylist term a field name matches, or None. The name is normalised first: `-`, `.` and space
    become `_`, camelCase (acronym-aware: `SSNValue` -> ssn_value) is split, case folded, trailing digits
    dropped. Then the name, and the name with a plural `s` / `es` removed, match a term when equal to it
    (ignoring `_`, so `e.mail` is `email`), when it starts or ends at an `_` boundary with it, or, for
    `birth`, when it starts with it (`birthday` is a birth date)."""
    snake = _CAMEL.sub("_", re.sub(r"[-. ]", "_", name)).lower().rstrip("0123456789")
    forms = {snake, *(snake[: -len(s)] for s in ("s", "es") if snake.endswith(s))}
    for term in PERSONAL_DATA_TERMS:
        for form in forms:
            if (
                form.replace("_", "") == term.replace("_", "")
                or form.startswith(term + "_")
                or form.endswith("_" + term)
                or (term == "birth" and form.startswith("birth"))
            ):
                return term
    return None


def _personal_pointers(node: Any) -> Iterator[str]:
    """JSON pointers of the names under every `properties` map, at any depth, that match the denylist; a
    pointer carries schema-supplied field names only, never a value."""
    for parts, key, name_map in _schema_keys(node, []):
        if name_map == "properties" and _personal(key):
            yield _pointer(parts)


def _personal_fields(node: Any, out: list[str]) -> None:
    out += [f"personal-data field name at {p}" for p in _personal_pointers(node)]


def _input_personal_fields(root: Path, out: list[str]) -> None:
    """The same denylist on the Actor's input schema; an unreadable file is push-check's problem, not ours."""
    rel = ".actor/input_schema.json"
    doc, _ = _read_json_object(root, rel)
    out += [f"{rel}:{p}: personal-data field name" for p in _personal_pointers(doc)]


def publish_check(root: Path, run: _RunFn = subprocess.run) -> list[str]:
    """Every reason this Actor must not be published to the Store: push-check's, plus the Store rules.
    Offline; never prints a matched text."""
    problems, manifest = _check(root, run)
    problems += _unrenamed_problems(root) + _readme_problems(root)
    if manifest is None:
        return problems  # actor.toml itself is unusable; load_manifest's problem is already listed
    if manifest.publish_intent != "store":
        problems.append("publish intent is not store")
    return problems + _store_problems(root, manifest)


def _store_problems(root: Path, manifest: Manifest) -> list[str]:
    """The Store rules beyond push-check and the README: generic, no target sites, every event priced, no
    personal-data field names. publish-check and a `store`-intent push share them (one source)."""
    problems: list[str] = []
    if manifest.generic is not True:
        problems.append("actor.toml: [publish] generic must be true (no single named target site)")
    if manifest.target_sites:
        problems.append("actor.toml: [publish] target_sites must be empty for a Store listing")
    problems += _pricing_problems(root, manifest)
    with contextlib.suppress(HarnessError):  # an unreadable contract is already reported by push-check
        _personal_fields(_load_contract(root, manifest.contract_name), problems)
    _input_personal_fields(root, problems)
    return problems
