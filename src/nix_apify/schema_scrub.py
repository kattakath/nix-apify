"""What a lock keeps of an Actor's upstream input schema (actor-lock.v2): the validation core only.

An upstream input schema carries prose (titles, descriptions, examples, prefills, enum titles, editor
hints) that can name real people. The core uses only what validates a run's input and resolves its limit:
types, enums, bounds, patterns, required lists, field names and the subschemas holding them, and a
numeric or boolean `default` (plan.py reads the limit field's default). So the lock keeps an ALLOWLIST of
JSON Schema validation keywords and drops everything else; `jsonschema` ignores unknown keywords, so the
kept schema accepts and rejects exactly what the full one does. A string, array or object `default` is
dropped: it can carry text and the core never reads one. Drift is still caught against the FULL upstream
schema: the lock's `input_schema_sha256` is the hash of the schema as fetched, before this scrub.
"""

from __future__ import annotations

from typing import Any

LOCK_VERSION = 2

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


def scrub_schema(node: Any) -> Any:
    """The validation core of one (sub)schema. Idempotent: scrub(scrub(s)) == scrub(s)."""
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
        elif key in _SUBSCHEMA:
            out[key] = [scrub_schema(v) for v in value] if isinstance(value, list) else scrub_schema(value)
        elif key in _SUBSCHEMA_LIST and isinstance(value, list):
            out[key] = [scrub_schema(v) for v in value]
        elif key in _SUBSCHEMA_MAP and isinstance(value, dict):
            out[key] = {name: scrub_schema(v) for name, v in value.items()}  # keys are field names: kept
        elif key == "dependencies" and isinstance(value, dict):  # draft-07: names, or a schema
            out[key] = {name: (v if isinstance(v, list) else scrub_schema(v)) for name, v in value.items()}
    return out
