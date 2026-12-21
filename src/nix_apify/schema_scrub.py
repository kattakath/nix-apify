"""What a lock keeps of an Actor's upstream input schema (actor-lock.v2): the validation core only.

An upstream input schema carries prose (titles, descriptions, examples, prefills, enum titles, editor
hints) that can name real people. The core uses only what validates a run's input and resolves its limit:
types, enums, bounds, patterns, required lists, field names and the subschemas holding them, and a
numeric or boolean `default` (plan.py reads the limit field's default). So the lock keeps an ALLOWLIST of
JSON Schema validation keywords and drops everything else; `jsonschema` ignores unknown keywords, so the
kept schema accepts and rejects exactly what the full one does (a local `$ref` into a dropped container
keeps its scrubbed target; one into a non-schema is refused, exit 2). A string, array or object `default` is
dropped: it can carry text and the core never reads one. Drift is still caught against the FULL upstream
schema: the lock's `input_schema_sha256` is the hash of the schema as fetched, before this scrub.

One editor hint is kept because it fixes the WIRE SHAPE of an array an upstream schema may leave without
`items`: `editor` when its value is in WIRE_EDITORS (`stringList`: an array of strings;
`requestListSources`: an array of `{"url": ...}` objects). Any other editor value is prose-adjacent UI and
dropped. `jsonschema` ignores `editor`, so validation is unchanged.
"""

from __future__ import annotations

import urllib.parse
from collections.abc import Iterator
from typing import Any

from nix_apify.errors import EXIT_USAGE, HarnessError

LOCK_VERSION = 2

# editor value -> the url item kind an array with it takes (pipeline.py `_url_item` reads this)
WIRE_EDITORS = {"stringList": "string", "requestListSources": "request"}

_SUBSCHEMA = frozenset(
    {
        "not", "if", "then", "else", "items", "additionalProperties", "additionalItems", "contains",
        "propertyNames", "unevaluatedProperties", "unevaluatedItems",
    }
)  # fmt: skip
_SUBSCHEMA_LIST = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SUBSCHEMA_MAP = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})
_KEPT = frozenset(
    {
        "type", "enum", "const", "required", "dependentRequired", "minimum", "maximum", "exclusiveMinimum",
        "exclusiveMaximum", "multipleOf", "minLength", "maxLength", "pattern", "format", "minItems",
        "maxItems", "uniqueItems", "minContains", "maxContains", "minProperties", "maxProperties", "$ref",
        "$schema", "$id", "$anchor", "$dynamicRef", "$dynamicAnchor",
    }
)  # fmt: skip


def _numeric_or_bool(value: Any) -> bool:
    return isinstance(value, bool | int | float)


_REFS = ("$ref", "$dynamicRef")
_DATA = frozenset({"enum", "const", "default", "required", "dependentRequired"})  # values: no refs inside


def _refuse(where: str) -> HarnessError:
    return HarnessError(EXIT_USAGE, f"input schema: the reference at {where} does not point at a schema")


def _pointer(parts: list[str]) -> str:
    return "".join("/" + p.replace("~", "~0").replace("/", "~1") for p in parts)


def _ref_parts(ref: str) -> list[str] | None:
    """A local JSON-pointer reference (`#`, `#/a/b`) as its tokens; None for anything else (an anchor, a
    relative or remote URI), which the scrub leaves as the full schema had it."""
    if ref == "#":
        return []
    if not ref.startswith("#/"):
        return None
    return [urllib.parse.unquote(t).replace("~1", "/").replace("~0", "~") for t in ref[2:].split("/")]


def _local_refs(node: Any, parts: list[str]) -> Iterator[tuple[str, list[str]]]:
    """(location of the reference keyword, target tokens) for every local reference in a scrubbed tree."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _REFS and isinstance(value, str):
                target = _ref_parts(value)
                if target is not None:
                    yield _pointer([*parts, key]), target
            elif key not in _DATA:
                yield from _local_refs(value, [*parts, key])
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _local_refs(value, [*parts, str(i)])


_MISSING = object()


def _at(node: Any, tokens: list[str]) -> Any:
    for token in tokens:
        if isinstance(node, dict) and token in node:
            node = node[token]
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            return _MISSING
    return node


def _place(root: dict[str, Any], tokens: list[str], value: Any, where: str) -> None:
    node: Any = root
    for token in tokens[:-1]:
        if isinstance(node, dict):
            node = node.setdefault(token, {})
        elif isinstance(node, list) and token.isdigit() and int(token) < len(node):
            node = node[int(token)]
        else:
            raise _refuse(where)
    if not isinstance(node, dict):
        raise _refuse(where)
    node[tokens[-1]] = value


def scrub_schema(full: Any) -> Any:
    """The validation core of an input schema. Idempotent: scrub(scrub(s)) == scrub(s).

    A local `$ref`/`$dynamicRef` (`#/...`) must still resolve after the scrub: a target the allowlist
    dropped (a custom container such as `#/x-shared/name`) is put back at the same pointer, itself
    scrubbed, and so are the targets it references in turn. A target that is not a schema (a value such as
    an example, or nothing at all) is refused, exit 2, naming the reference's location (never a value)."""
    out = _scrub(full)
    if not isinstance(out, dict):
        return out
    seen: set[tuple[str, ...]] = set()
    while True:
        pending = [(w, t) for w, t in _local_refs(out, []) if tuple(t) not in seen]
        if not pending:
            return out
        for where, tokens in pending:
            seen.add(tuple(tokens))
            kept = _at(out, tokens)
            if kept is not _MISSING:
                if not isinstance(kept, dict | bool):
                    raise _refuse(where)
                continue
            target = _at(full, tokens)
            if not isinstance(target, dict | bool):
                raise _refuse(where)
            _place(out, tokens, _scrub(target), where)


def _scrub(node: Any) -> Any:
    """The allowlist walk of one (sub)schema (references not yet followed)."""
    if isinstance(node, bool):
        return node
    if not isinstance(node, dict):
        return {}  # not a schema: nothing of it is kept
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key in _KEPT:
            out[key] = value
        elif key == "default":
            if _numeric_or_bool(value):
                out[key] = value
        elif key == "editor":
            if isinstance(value, str) and value in WIRE_EDITORS:
                out[key] = value
        elif key in _SUBSCHEMA:
            out[key] = [_scrub(v) for v in value] if isinstance(value, list) else _scrub(value)
        elif key in _SUBSCHEMA_LIST and isinstance(value, list):
            out[key] = [_scrub(v) for v in value]
        elif key in _SUBSCHEMA_MAP and isinstance(value, dict):
            out[key] = {name: _scrub(v) for name, v in value.items()}  # keys are field names: kept
        elif key == "dependencies" and isinstance(value, dict):  # draft-07: names, or a schema
            out[key] = {name: (v if isinstance(v, list) else _scrub(v)) for name, v in value.items()}
    return out
