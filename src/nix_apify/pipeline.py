"""pipelines/<name>.toml (pipeline.v1): a source profile feeds an enrich profile; load and plan.

Every load refusal is exit 2 and names the pipeline. The merge itself is enrich.py; the paid run is
pipeline_run.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import tomllib
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from nix_apify import canonical
from nix_apify.enrich import (
    ENCODING,
    ENRICH,
    GATE_ORDER,
    LABEL_FIELD,
    LABEL_VALUES,
    SOURCE,
    Rules,
    enrich_input,
)
from nix_apify.errors import EXIT_COST, EXIT_USAGE, HarnessError
from nix_apify.plan import (
    Plan,
    _resolve_limit,
    load_plan,
    make_plan,
    plan_from_input,
    plan_path,
    write_plan,
)
from nix_apify.profile import (
    RECORD_RE,
    Lock,
    Profile,
    _read,
    _validate,
    load_contract,
    load_lock,
    profile_slugs,
    validate_profile,
)
from nix_apify.schema_scrub import WIRE_EDITORS


@dataclass(frozen=True)
class Pipeline:
    name: str
    source: Profile
    enrich: Profile
    source_lock: Lock
    enrich_lock: Lock
    rules: Rules
    contract: dict[str, Any]


def pipeline_names(root: Path) -> list[str]:
    return sorted(p.stem for p in (Path(root) / "pipelines").glob("*.toml"))


def _url_item(name: str, profile: Profile, lock: Lock) -> str:
    alias = profile.aliases["urls"]
    prop = (lock.input_schema.get("properties") or {}).get(alias)
    prop = prop if isinstance(prop, dict) else {}
    editor = prop.get("editor")
    if isinstance(editor, str) and editor in WIRE_EDITORS:  # the editor fixes the wire shape: it wins
        return WIRE_EDITORS[editor]
    items = prop.get("items")
    kind = items.get("type") if isinstance(items, dict) else None
    if kind == "string":
        return "string"
    if kind == "object":
        return "request"
    raise HarnessError(
        EXIT_USAGE,
        f"pipeline {name}: {profile.slug}'s urls alias {alias!r} must take an array of strings or of objects "
        f"(items.type, or editor {sorted(WIRE_EDITORS)}); a lock written before the editor was kept may "
        f"have lost it: refresh it from its build with `profile repin {profile.slug} --build {lock.build_number}`",
    )


def _label_declared(name: str, contract: dict[str, Any]) -> None:
    prop = (contract.get("properties") or {}).get(LABEL_FIELD)
    enum = prop.get("enum") if isinstance(prop, dict) else None
    if not isinstance(enum, list) or not set(LABEL_VALUES) <= set(enum):
        raise HarnessError(
            EXIT_USAGE,
            f"pipeline {name}: the record contract must declare {LABEL_FIELD!r} with enum {list(LABEL_VALUES)}",
        )
    if LABEL_FIELD in (contract.get("required") or []):
        raise HarnessError(
            EXIT_USAGE,
            f"pipeline {name}: {LABEL_FIELD!r} must be optional in the record contract "
            "(each profile's own records do not carry it)",
        )


def load_pipeline(root: Path, name: str, knobs: list[str]) -> Pipeline:
    root = Path(root)
    if not RECORD_RE.fullmatch(name):
        raise HarnessError(EXIT_USAGE, "pipeline name must be a plain file name")
    if name in profile_slugs(root / "actors"):
        raise HarnessError(
            EXIT_USAGE, f"pipeline {name}: a profile has that name (their records share a tree)"
        )
    path = root / "pipelines" / f"{name}.toml"
    raw = _read(path, tomllib.loads, "TOML")
    _validate(raw, "pipeline.v1.json", path.name)
    if raw["source"] == raw["enrich"]:
        raise HarnessError(EXIT_USAGE, f"pipeline {name}: a profile cannot enrich itself")
    profiles: dict[str, Profile] = {}
    for side in (SOURCE, ENRICH):
        slug = raw[side]
        if not (root / "actors" / f"{slug}.toml").is_file():
            raise HarnessError(EXIT_USAGE, f"pipeline {name}: no profile {slug!r} ({side})")
        profiles[side] = validate_profile(root, slug, knobs)
    source, enrich = profiles[SOURCE], profiles[ENRICH]
    if "urls" not in enrich.aliases:
        raise HarnessError(EXIT_USAGE, f"pipeline {name}: enrich profile {enrich.slug} has no urls alias")
    if source.record != enrich.record:
        raise HarnessError(EXIT_USAGE, f"pipeline {name}: source and enrich use different record contracts")
    for p in (source, enrich):
        if LABEL_FIELD in p.map:
            raise HarnessError(
                EXIT_USAGE, f"pipeline {name}: {p.slug} maps {LABEL_FIELD!r}, the merge's label"
            )
    if raw["url_field"] not in source.map:
        raise HarnessError(
            EXIT_USAGE, f"pipeline {name}: url_field {raw['url_field']!r} is not mapped by {source.slug}"
        )
    if raw["join"] not in source.map or raw["join"] not in enrich.map:
        raise HarnessError(
            EXIT_USAGE, f"pipeline {name}: join {raw['join']!r} must be mapped by both profiles"
        )
    fields = dict(raw["precedence"].get("fields", {}))
    unknown = sorted(set(fields) - set(source.map) - set(enrich.map))
    if unknown:
        raise HarnessError(EXIT_USAGE, f"pipeline {name}: precedence names unmapped field(s) {unknown}")
    contract = load_contract(root, source.record)
    _label_declared(name, contract)
    actors = root / "actors"
    source_lock, enrich_lock = (load_lock(actors / f"{p.slug}.lock.json") for p in (source, enrich))
    rules = Rules(
        url_field=raw["url_field"],
        url_item=_url_item(name, enrich, enrich_lock),
        join=raw["join"],
        default=raw["precedence"]["default"],
        fields=fields,
    )
    return Pipeline(name, source, enrich, source_lock, enrich_lock, rules, contract)


def source_limit_default(p: Pipeline) -> int | None:
    """N when no `limit` knob is given: the source plan's limit as `plan` resolves it (profile default, then
    the locked schema default). None when neither exists, which `profiles export` refuses (exit 2)."""
    try:
        return _resolve_limit(p.source, p.source_lock, p.source.aliases["limit"], {})
    except HarnessError:
        return None


def gate_export(harness: Any) -> dict[str, Any]:
    """profiles.v1 `pipelines.<name>.gate`: where and in what order the merged line is gated, and the hold
    an interpreter must mirror. The filter hook itself is consumer code and is not exported. Not part of
    the pipeline hash: a hold change never invalidates a plan (the gate runs after both paid runs)."""
    return {
        "stage": "merged",
        "order": list(GATE_ORDER),
        "require_any": list(harness.require_any),
        "require_rule": harness.require_rule,
    }


def exported(p: Pipeline) -> dict[str, Any]:
    """The pipeline as profiles.v1 `pipelines.<name>`: what an external interpreter needs, beside the two
    profiles' own entries (the enrich input's defaults and aliases are profiles[enrich].input). N, the most
    urls the enrich run gets, is `source_limit_default` unless the run passes a `limit` knob."""
    return {
        "source": p.source.slug,
        "source_limit_default": source_limit_default(p),
        "enrich": p.enrich.slug,
        "url_field": p.rules.url_field,
        "url_item": p.rules.url_item,
        "join": p.rules.join,
        "precedence": {"default": p.rules.default, "fields": dict(p.rules.fields)},
        "label_field": LABEL_FIELD,
        "label_values": {label: label for label in LABEL_VALUES},
        "encoding": ENCODING,
    }


# ---- plan -------------------------------------------------------------------------------------------

PLACEHOLDER_URL = "https://placeholder.invalid/{}"  # the worst-case enrich input's url items, plan time only


@dataclass(frozen=True)
class PipelinePlan:
    name: str
    pipeline_hash: str
    source: Plan
    enrich_slug: str
    enrich_build: str
    n: int  # the most urls the source run can feed the enrich run: the source plan's limit
    enrich_projected_usd: float
    enrich_cap_usd: float
    total_projected_usd: float
    rules: dict[str, Any]


def pipeline_hash_of(p: Pipeline, source_plan_hash: str) -> str:
    """The ONE pipeline-hash formula (plan writes it, run re-derives it): the source plan, the enrich
    build and size, the enrich input template, and the exported rules."""
    body = canonical.dumps(
        {
            "source_plan": source_plan_hash,
            "enrich": [p.enrich.slug, p.enrich_lock.build_number],
            "enrich_size": [p.enrich.memory_mbytes, p.enrich.timeout_secs],
            "enrich_template": {"defaults": p.enrich.input_defaults, "aliases": p.enrich.aliases},
            "rules": exported(p),
        }
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def enrich_plan(p: Pipeline, urls: list[str]) -> Plan:
    """The enrich run's plan for the urls the source run produced (plan time: N placeholders)."""
    e = p.enrich
    inp = enrich_input(e.input_defaults, e.aliases, p.rules.url_item, urls)
    limit = len(urls) if "limit" in e.aliases else 0
    return plan_from_input(e, p.enrich_lock, inp, limit)


def make_pipeline_plan(p: Pipeline, knobs: dict[str, str], declared_knobs: list[str]) -> PipelinePlan:
    """Plan both runs: the source plan as `plan` makes it (knobs apply to it only), and the enrich plan at
    its worst case, N urls where N is the source plan's limit. Each run must fit its own cap."""
    source = make_plan(p.source, p.source_lock, knobs, declared_knobs)
    if source.limit < 1:
        raise HarnessError(
            EXIT_COST,
            f"pipeline {p.name}: compute source {p.source.slug} has no limit, so the enrich run's size is "
            "unbounded; set a limit (knob or profile default)",
        )
    worst = enrich_plan(p, [PLACEHOLDER_URL.format(i) for i in range(source.limit)])
    rules = exported(p)
    pipeline_hash = pipeline_hash_of(p, source.plan_hash)
    total = float(Decimal(str(source.projected_usd)) + Decimal(str(worst.projected_usd)))
    return PipelinePlan(
        name=p.name,
        pipeline_hash=pipeline_hash,
        source=source,
        enrich_slug=p.enrich.slug,
        enrich_build=p.enrich_lock.build_number,
        n=source.limit,
        enrich_projected_usd=worst.projected_usd,
        enrich_cap_usd=worst.cap_usd,
        total_projected_usd=total,
        rules=rules,
    )


def pipeline_plan_path(state_root: Path, pipeline_hash: str) -> Path:
    return plan_path(state_root, pipeline_hash).with_suffix(".pipeline.json")


def write_pipeline_plan(state_root: Path, pp: PipelinePlan) -> Path:
    """Write the source plan (plans/<hash>.json, as `plan` does) and the pipeline plan beside it."""
    write_plan(state_root, pp.source)
    doc = asdict(pp)
    doc["source"] = pp.source.plan_hash
    path = pipeline_plan_path(state_root, pp.pipeline_hash)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".pipeline-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, sort_keys=True, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return path


def load_pipeline_plan(state_root: Path, pipeline_hash: str) -> PipelinePlan:
    path = pipeline_plan_path(state_root, pipeline_hash)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["source"] = load_plan(state_root, raw["source"])
        pp = PipelinePlan(**raw)
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, f"no pipeline plan {pipeline_hash}") from None
    except (OSError, ValueError, TypeError, KeyError):
        raise HarnessError(EXIT_USAGE, f"pipeline plan {pipeline_hash} is unreadable or malformed") from None
    if pp.pipeline_hash != pipeline_hash:
        raise HarnessError(EXIT_USAGE, f"pipeline plan {pipeline_hash} is inconsistent")
    return pp
