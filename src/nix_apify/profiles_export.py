"""`<cli> profiles export`: every profile and its lock as ONE profiles.v1 JSON document.

An external consumer's interpreter reads it, so the schema (schemas/profiles.v1.json) is the contract and
the document is validated against it before anything is written. The cost block is computed exactly as
plan/cost use it: the cap from the profile; price tier, start fee and event prices from the lock. A compute
profile (pricing_model COMPUTE) has no per-event prices: tier COMPUTE, start 0, no events, plus its
memory_mbytes and timeout_secs (from the profile) and compute_unit_usd (from the lock).

Deterministic (sorted keys, indent 2, trailing newline), atomic (temp file + os.replace), and tied to the
consumer's git HEAD, so a dirty tree is refused unless asked for.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from nix_apify.config import Harness, schema_path
from nix_apify.errors import EXIT_USAGE, HarnessError
from nix_apify.pipeline import exported, gate_export, load_pipeline, pipeline_names
from nix_apify.pricing import COMPUTE
from nix_apify.profile import Lock, Profile, load_contract, load_lock, profile_slugs, validate_profile
from nix_apify.schema_errors import violations

VERSION = "profiles.v1"
MAX_REPORTED = 50


# What the export reads: the dirty check covers exactly these, relative to the consumer root.
READS = ("actors", "records", "pipelines", "harness.toml")


def _git(root: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
    except OSError:
        raise HarnessError(EXIT_USAGE, "git is not available") from None
    if done.returncode != 0:
        raise HarnessError(EXIT_USAGE, "the consumer root is not a git repository with a commit")
    return done.stdout


def source_commit(root: Path, allow_dirty: bool) -> str:
    """The full HEAD sha of the consumer root's repository. Unless allow_dirty, a change (tracked or
    untracked) under what the export reads (actors/, records/, pipelines/, harness.toml) exits 2; nothing else does."""
    sha = _git(root, "rev-parse", "HEAD").strip()
    dirty = _git(root, "status", "--porcelain", "--untracked-files=normal", "--", *READS)
    if not allow_dirty and dirty.strip():
        raise HarnessError(
            EXIT_USAGE,
            "actors/, records/, pipelines/ or harness.toml have uncommitted changes; commit or pass --allow-dirty",
        )
    return sha


def _cost(profile: Profile, lock: Lock) -> dict[str, Any]:
    if lock.pricing_model == COMPUTE:
        return {
            "cap_usd_per_run": profile.cap_usd_per_run,
            "price_tier": COMPUTE,
            "start_usd": 0.0,
            "events": {},
            # the size every run sends and the locked $/CU: an interpreter can reproduce the projection
            # (cost.projected_max) and send the only server-side bound
            "memory_mbytes": profile.memory_mbytes,
            "timeout_secs": profile.timeout_secs,
            "compute_unit_usd": lock.compute_unit_usd,
        }
    return {
        "cap_usd_per_run": profile.cap_usd_per_run,
        "price_tier": lock.price_tier,
        "start_usd": lock.start_fee_usd,
        "events": {
            label: {"title": name, "price_usd": lock.events[name]} for label, name in profile.events.items()
        },
    }


def _entry(profile: Profile, lock: Lock) -> dict[str, Any]:
    return {
        "actor": profile.actor,
        "build": profile.build,
        "record": profile.record,
        "cost": _cost(profile, lock),
        "input": {"defaults": profile.input_defaults, "aliases": profile.aliases},
        "map": profile.map,  # verbatim; load_profile already parsed every line
        "drop": profile.drop,
    }


def build(root: Path, harness: Harness, commit: str) -> dict[str, Any]:
    """The profiles.v1 document. Every profile is validated offline first (profile + lock + contract)."""
    actors = root / "actors"
    slugs = profile_slugs(actors)
    if not slugs:
        raise HarnessError(EXIT_USAGE, "no profiles found under actors/")
    entries: dict[str, Any] = {}
    for slug in slugs:
        profile = validate_profile(root, slug, harness.knobs)
        entries[slug] = _entry(profile, load_lock(actors / f"{slug}.lock.json"))
    by_record: dict[str, list[str]] = {}
    for slug, entry in entries.items():
        by_record.setdefault(entry["record"], []).append(slug)
    if len(by_record) > 1:
        groups = "; ".join(f"{rec} ({', '.join(s)})" for rec, s in sorted(by_record.items()))
        raise HarnessError(EXIT_USAGE, f"profiles use more than one record contract: {groups}")
    (record,) = by_record
    doc: dict[str, Any] = {
        "version": VERSION,
        "source_commit": commit,
        "record_schema": load_contract(root, record),
        "profiles": entries,
    }
    names = pipeline_names(root)
    if names:  # optional key: a consumer without pipelines/ exports exactly as before
        gate = gate_export(harness)
        doc["pipelines"] = {
            name: {**exported(load_pipeline(root, name, harness.knobs)), "gate": gate} for name in names
        }
        unbounded = sorted(
            name for name, entry in doc["pipelines"].items() if entry["source_limit_default"] is None
        )
        if unbounded:
            raise HarnessError(
                EXIT_USAGE,
                f"pipeline(s) {unbounded}: the source profile has no default limit (profile default or the "
                "lock's schema default), so an interpreter cannot know N; set [input.defaults] for its limit",
            )
    return doc


def check(doc: dict[str, Any]) -> None:
    """Exit 2 on a document that breaks schemas/profiles.v1.json: pointer and keyword only, no values."""
    schema = json.loads(schema_path("profiles.v1.json").read_text(encoding="utf-8"))
    found = violations(schema, doc)
    if found:
        shown = [f"{pointer}: {keyword}" for pointer, keyword in found[:MAX_REPORTED]]
        more = [f"... {len(found) - MAX_REPORTED} more"] if len(found) > MAX_REPORTED else []
        raise HarnessError(EXIT_USAGE, "export breaks profiles.v1\n" + "\n".join([*shown, *more]))


def render(doc: dict[str, Any]) -> str:
    return json.dumps(doc, sort_keys=True, indent=2) + "\n"


def write_atomic(path: Path, text: str) -> None:
    try:
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".export-", suffix=".tmp")
    except OSError:
        raise HarnessError(EXIT_USAGE, f"cannot write {path.name}") from None
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        umask = os.umask(0)
        os.umask(umask)
        os.chmod(tmp, 0o666 & ~umask)  # mkstemp makes it 0600; a plain write would honour the umask
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise HarnessError(EXIT_USAGE, f"cannot write {path.name}") from None
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def export(root: Path, harness: Harness, out: Path | None, allow_dirty: bool) -> str:
    """Build, validate and (with `out`) atomically write the document; returns its text."""
    doc = build(root, harness, source_commit(root, allow_dirty))
    check(doc)
    text = render(doc)
    if out is not None:
        write_atomic(out, text)
    return text
