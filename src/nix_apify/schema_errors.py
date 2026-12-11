"""Schema errors as `<pointer>: <keyword>` pairs, never a value from the document.

One source for `validate` and `profiles export`: a document may carry a secret, so a pointer shows a
string path element only when the schema declares it (any other key, inside an additionalProperties map,
is input and shows as `*`).
"""

from __future__ import annotations

from typing import Any

import jsonschema


def declared(node: Any, names: set[str] | None = None) -> set[str]:
    """Every property name the schema declares, anywhere (properties under $defs, items, allOf/anyOf/oneOf,
    then/else...): the allowlist of string path elements a pointer may show."""
    names = set() if names is None else names
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                names.update(value)
            declared(value, names)
    elif isinstance(node, list):
        for item in node:
            declared(item, names)
    return names


def error_pointers(e: jsonschema.ValidationError, allowed: set[str]) -> list[str]:
    """JSON pointers for one error. A string path element is shown only when the schema declares it, else
    `*` (a key inside an additionalProperties map is input, possibly a secret); array indices stay. A
    `required` error names each missing field from the SCHEMA's list (never from the input); an extra key
    is input too, so `additionalProperties` points at its parent object."""
    base = [x if isinstance(x, int) else (x if x in allowed else "*") for x in e.absolute_path]
    if e.validator == "required":
        return [
            "/" + "/".join(map(str, [*base, name])) for name in e.validator_value if name not in e.instance
        ]
    return ["/" + "/".join(map(str, base))]


def violations(schema: dict[str, Any], doc: Any) -> list[tuple[str, str]]:
    """Sorted unique (pointer, keyword) pairs for every way `doc` breaks `schema`."""
    allowed = declared(schema)
    return sorted(
        {
            (pointer, e.validator)
            for e in jsonschema.Draft202012Validator(schema).iter_errors(doc)
            for pointer in error_pointers(e, allowed)
        }
    )
