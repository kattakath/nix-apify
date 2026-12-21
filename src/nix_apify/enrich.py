"""The `[enrich]` stage's pure core: derive the enrich run's input from the source's records, and merge
the two record sets. Offline and deterministic: the same records and pipeline give the same bytes
(canonical-json-v1), which an external interpreter reproduces from the exported pipeline
(profiles.v1 `pipelines`) and checks against the golden set under golden/enrich/.

Rules (the ONE statement of them; the export and docs/enrich.md point here):
- Derived input. From the source records in file order take `url_field` when it is a non-empty string,
  drop repeats (first one kept), keep the first N (N = the source plan's limit). The enrich input is the
  enrich profile's `input.defaults`, then `aliases["urls"]` := the urls (as strings, or `{"url": u}`
  objects when `url_item` is `request`), then, when the profile aliases `limit`, `aliases["limit"]` :=
  the url count. No url: no enrich run.
- Join. A record joins on `join`; values compare by type and value (1 is not "1"). A record whose join
  value is absent or null is rejected (`enrich:no_join`); a repeated join value on the same side keeps
  the first record and rejects the others (`enrich:duplicate_id`).
- Merge. A source record with an enrich partner becomes ONE record: for each field of either, the side
  `precedence.fields[field]` (else `precedence.default`) names wins when its value is present and not
  null, else the other side's value when present and not null, else null when either side has the
  field. The label field `enrich` is `merged`. A source record without a partner is kept as is, labelled
  `missing`; an enrich record without one, labelled `extra`. Nothing is invented.
- Order. Merged and missing records in source order, then extra records in enrich order.
- Gate. Every output line (merged, missing and extra alike) passes, in this order (the exported
  `gate.order`): the consumer's filter hook (a rejection: `filter`, with the hook's rule ids); the
  `require_any` hold, when the harness sets one (every listed field null, `""`, `[]` or `{}`; 0 and false
  are values: `require_any`, rules `[require_rule]`); the record contract (`schema:<ptr>`, where <ptr> is
  the JSON Pointer of the SMALLEST instance location among all the contract's errors, so any validator
  that reports every error agrees: compared segment by segment, a prefix first, an array index before a
  key, indices by number, keys by Unicode code point). The hook sees the line as it would ship, label included. The source
  side ran the hook already (a condemned source row derives no url), but not the hold; the enrich side
  ran neither. A line with no canonical-json-v1 form is rejected as `encode`.
- Rejects. One object per rejected record: `reason`, `side` (`source`, `enrich`, or `merged` for a merged
  record), `index` (its position in that side's records; a merged record uses its source index), `id`
  (the join value, when it is a string or a number), and `rules` (gate rejects only). Order: source join
  rejects, then enrich join rejects (each in file order), then the records rejected at output, in output
  order.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import jsonschema

from nix_apify.canonical import CanonicalError, dumps
from nix_apify.filter import _empty  # the hold's ONE emptiness rule

# a line -> None (keep) or (reason, rule ids) (reject); the hook and the hold, in gate order
Gate = Callable[[dict[str, Any]], tuple[str, list[str]] | None]
GATE_ORDER = ("filter", "require_any", "contract")

LABEL_FIELD = "enrich"
MERGED, MISSING, EXTRA = "merged", "missing", "extra"
LABEL_VALUES = (MERGED, MISSING, EXTRA)
NO_JOIN, DUPLICATE = "enrich:no_join", "enrich:duplicate_id"
SOURCE, ENRICH = "source", "enrich"
URL_ITEMS = ("string", "request")
ENCODING = "canonical-json-v1"


@dataclass(frozen=True)
class Rules:
    """What the merge and the derived input need: the exported pipeline, minus names."""

    url_field: str
    url_item: str  # "string" | "request"
    join: str
    default: str = SOURCE  # precedence.default
    fields: dict[str, str] = field(default_factory=dict)  # precedence.fields


@dataclass(frozen=True)
class Merged:
    lines: list[str]  # canonical-json-v1 records, each ending "\n"
    rejects: list[str]  # canonical-json-v1 reject objects, each ending "\n"
    counts: dict[str, int]  # merged / missing / extra / rejected


def rules_of(pipeline: dict[str, Any]) -> Rules:
    """Rules from an exported pipeline (profiles.v1 `pipelines.<name>`); ValueError on an unknown value."""
    precedence = pipeline["precedence"]
    sides = {precedence["default"], *precedence["fields"].values()}
    if not sides <= {SOURCE, ENRICH} or pipeline["url_item"] not in URL_ITEMS:
        raise ValueError("precedence sides are source or enrich; url_item is string or request")
    return Rules(
        url_field=pipeline["url_field"],
        url_item=pipeline["url_item"],
        join=pipeline["join"],
        default=precedence["default"],
        fields=dict(precedence["fields"]),
    )


def derive_urls(source: list[dict[str, Any]], url_field: str, n: int) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()
    for record in source:
        value = record.get(url_field)
        if isinstance(value, str) and value and value not in seen:
            seen.add(value)
            urls.append(value)
            if len(urls) == n:
                break
    return urls


def enrich_input(
    defaults: dict[str, Any], aliases: dict[str, str], url_item: str, urls: list[str]
) -> dict[str, Any]:
    """The enrich run's input: profile defaults, then the urls alias, then the limit alias (if any)."""
    inp = dict(defaults)
    inp[aliases["urls"]] = [u if url_item == "string" else {"url": u} for u in urls]
    if "limit" in aliases:
        inp[aliases["limit"]] = len(urls)
    return inp


def _key(value: Any) -> str:
    return dumps(value)  # type-sensitive: 1 and "1" differ


def _reject(
    reason: str, side: str, index: int, join_value: Any, rules: list[str] | None = None
) -> dict[str, Any]:
    entry: dict[str, Any] = {"reason": reason, "side": side, "index": index}
    if isinstance(join_value, str | int | float) and not isinstance(join_value, bool):
        entry["id"] = join_value
    if rules is not None:
        entry["rules"] = list(rules)
    return entry


def gate_of(
    hook: Callable[[dict[str, Any]], tuple[bool, list[str]]] | None,
    require_any: list[str],
    require_rule: str | None,
) -> Gate:
    """The merged-line gate: the hook ((keep, rules) of a copy of the line), then the hold."""

    def gate(line: dict[str, Any]) -> tuple[str, list[str]] | None:
        if hook is not None:
            keep, rules = hook(copy.deepcopy(line))
            if not keep:
                return "filter", list(rules)
        if require_any and all(_empty(line.get(f)) for f in require_any):
            return "require_any", [require_rule] if require_rule else []
        return None

    return gate


def _pointer(errors: list[jsonschema.ValidationError]) -> str:
    """The smallest instance location among the errors, as a JSON Pointer (RFC 6901)."""
    path = min((list(e.absolute_path) for e in errors), key=lambda p: [(isinstance(s, str), s) for s in p])
    return "".join("/" + str(s).replace("~", "~0").replace("/", "~1") for s in path)


def _index(records: list[dict[str, Any]], join: str, side: str, rejects: list[dict[str, Any]]):
    """join key -> (position, record) of the first record with it; the rest rejected."""
    by_key: dict[str, tuple[int, dict[str, Any]]] = {}
    order: list[str] = []
    for i, record in enumerate(records):
        value = record.get(join)
        if value is None:
            rejects.append(_reject(NO_JOIN, side, i, None))
            continue
        try:
            key = _key(value)
        except CanonicalError:
            rejects.append(_reject("encode", side, i, None))
            continue
        if key in by_key:
            rejects.append(_reject(DUPLICATE, side, i, value))
            continue
        by_key[key] = (i, record)
        order.append(key)
    return by_key, order


def _pick(name: str, src: dict[str, Any], enr: dict[str, Any], rules: Rules) -> tuple[bool, Any]:
    first, second = (src, enr) if rules.fields.get(name, rules.default) == SOURCE else (enr, src)
    for side in (first, second):
        if side.get(name) is not None:
            return True, side[name]
    return (name in src or name in enr), None


def merge(
    source: list[dict[str, Any]],
    enriched: list[dict[str, Any]],
    rules: Rules,
    contract: dict[str, Any],
    gate: Gate | None = None,
) -> Merged:
    validator = jsonschema.Draft202012Validator(contract)
    rejects: list[dict[str, Any]] = []
    src_by, src_order = _index(source, rules.join, SOURCE, rejects)
    enr_by, enr_order = _index(enriched, rules.join, ENRICH, rejects)
    lines: list[str] = []
    counts = {MERGED: 0, MISSING: 0, EXTRA: 0}

    def emit(record: dict[str, Any], label: str, side: str, index: int) -> None:
        out = {k: v for k, v in record.items() if k != LABEL_FIELD}
        out[LABEL_FIELD] = label
        join_value = out.get(rules.join)
        verdict = gate(out) if gate else None
        if verdict:
            rejects.append(_reject(verdict[0], side, index, join_value, verdict[1]))
            return
        errors = list(validator.iter_errors(out))
        if errors:
            rejects.append(_reject(f"schema:{_pointer(errors)}", side, index, join_value))
            return
        try:
            lines.append(dumps(out) + "\n")
        except CanonicalError:
            rejects.append(_reject("encode", side, index, join_value))
            return
        counts[label] += 1

    for key in src_order:
        i, src = src_by[key]
        if key in enr_by:
            _, enr = enr_by[key]
            record: dict[str, Any] = {}
            for name in sorted({*src, *enr} - {LABEL_FIELD}):
                present, value = _pick(name, src, enr, rules)
                if present:
                    record[name] = value
            emit(record, MERGED, "merged", i)
        else:
            emit(src, MISSING, SOURCE, i)
    for key in enr_order:
        if key not in src_by:
            j, enr = enr_by[key]
            emit(enr, EXTRA, ENRICH, j)
    reject_lines = [dumps(r) + "\n" for r in rejects]
    return Merged(lines, reject_lines, {**counts, "rejected": len(rejects)})
