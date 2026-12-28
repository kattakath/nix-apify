"""Command-line entry point. Maps HarnessError to its exit code; message to stderr."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from nix_apify import __version__, actor, agents_md, clispec, profiles_export
from nix_apify.api import ApifyApi, api_base_from_env
from nix_apify.config import Harness, load_harness, schema_path
from nix_apify.errors import EXIT_DRIFT, EXIT_FAILURE, EXIT_OK, EXIT_USAGE, HarnessError
from nix_apify.filter import check_hold, preflight, preflight_filter
from nix_apify.ledger import Ledger, Prices, prices_of_lock
from nix_apify.normalize import normalize_run
from nix_apify.pipeline import (
    PipelinePlan,
    load_pipeline,
    load_pipeline_plan,
    make_pipeline_plan,
    write_pipeline_plan,
)
from nix_apify.pipeline_run import PipelineResult, preflight_pipeline, refresh_pipeline, run_pipeline
from nix_apify.plan import load_plan, make_plan, write_plan
from nix_apify.profile import load_lock, load_profile, profile_slugs, rewrite_lock, validate_profile
from nix_apify.profile_add import add as profile_add
from nix_apify.profile_add import check as profile_check
from nix_apify.profile_add import repin as profile_repin
from nix_apify.runner import (
    auto_resolve_intents,
    fetch,
    reconcile,
    refresh,
    resolve_intent,
    revalidate_plan,
    run,
    settle_month,
    utc_now,
)
from nix_apify.schema_errors import violations
from nix_apify.schema_scrub import LOCK_VERSION
from nix_apify.transforms import month_key

DEFAULT_PROG = "nix-apify"
JSON_MONTHS = 12  # `ledger --json` shows the last 12 months; the text output shows all


def build_parser(prog: str = DEFAULT_PROG) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=prog, description="Run pay-per-event Apify Actors under hard $ caps.")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument(
        "--harness",
        type=Path,
        default=Path("harness.toml"),
        help="consumer harness.toml (default ./harness.toml)",
    )
    sub = p.add_subparsers(dest="command")
    n = sub.add_parser(
        "normalize",
        help="map, filter and validate a run's raw rows (offline; the run's fetched context, never the clock)",
    )
    n.add_argument("run_id")
    n.add_argument(
        "--no-filter",
        action="store_true",
        help="skip the [filter] hook and the require_any hold; write ungated records to "
        "$DATA/records-unfiltered/ (rejects-unfiltered/), never to records/. Map, drop, transforms and "
        "the contract still apply. Bypasses the consumer's safety hook by design",
    )
    n.add_argument("--json", action="store_true")
    pl = sub.add_parser("plan", help="resolve input, project worst-case cost, write a plan file (offline)")
    pl.add_argument("slug")
    pl.add_argument("--in", dest="knobs", action="append", default=[], metavar="K=V")
    pl.add_argument("--json", action="store_true", help="print a small JSON summary")
    r = sub.add_parser(
        "run",
        help="run a stored plan under the per-run, weekly (if set) and monthly caps (a filter that cannot load refuses "
        "even a free reuse, exit 7)",
    )
    r.add_argument("--plan-hash", required=True)
    r.add_argument("--fresh", action="store_true", help="ignore a prior successful run of this plan")
    r.add_argument("--json", action="store_true")
    f = sub.add_parser(
        "fetch",
        help="download a run's dataset to $DATA/raw/<slug>/<run-id>.jsonl, and its run context "
        "(finishedAt, read by normalize) to <run-id>.run.json",
    )
    f.add_argument("run_id")
    f.add_argument("--json", action="store_true")
    rf = sub.add_parser("refresh", help="plan, run, fetch and normalize in one step")
    rf.add_argument("slug")
    rf.add_argument("--in", dest="knobs", action="append", default=[], metavar="K=V")
    rf.add_argument("--fresh", action="store_true")
    rf.add_argument("--json", action="store_true")
    pi = sub.add_parser(
        "pipeline",
        help="pipelines/<name>.toml: a source profile's urls feed an enrich profile; the two record sets "
        "merge on a shared field into $DATA/records/<record>/<name>/",
    )
    pis = pi.add_subparsers(dest="pipeline_command", required=True)
    pip = pis.add_parser(
        "plan",
        help="plan both runs (offline): the source plan, and the enrich run at its worst case (N urls, N = "
        "the source's limit); each must fit its own cap (exit 3)",
    )
    pir = pis.add_parser(
        "run",
        help="run a stored pipeline plan: source run (its monthly check reserves the enrich cap), fetch, "
        "normalize, derive urls, enrich run, merge (exit 5 when the pipeline changed since its plan)",
    )
    pif = pis.add_parser("refresh", help="pipeline plan, then run, in one step")
    for cmd in (pip, pif):
        cmd.add_argument("name")
        cmd.add_argument(
            "--in", dest="knobs", action="append", default=[], metavar="K=V", help="source knobs only"
        )
    pir.add_argument("--plan-hash", required=True)
    for cmd in (pir, pif):
        cmd.add_argument("--fresh", action="store_true", help="ignore prior successful runs of these plans")
    for cmd in (pip, pir, pif):
        cmd.add_argument("--json", action="store_true")
    lg = sub.add_parser(
        "ledger",
        help="per-month totals and open runs; `reconcile` first resolves each open intent that exactly one "
        "API-started run of its Actor and build (started within 5 min of it) matches, then closes finished "
        "open runs and re-reads this month's closed runs, recording a changed or newly confirmed charge (an "
        "unsettled one counts at its cap)",
    )
    lg.add_argument("action", nargs="?", choices=["reconcile", "resolve"])
    lg.add_argument("intent_id", nargs="?", help="with `resolve`: the open intent to resolve")
    grp = lg.add_mutually_exclusive_group()
    grp.add_argument("--run-id", help="resolve: the run the console shows for this intent")
    grp.add_argument("--no-run", action="store_true", help="resolve: the console shows no such run")
    lg.add_argument("--json", action="store_true")
    sp = sub.add_parser("spend", help="$ per profile for a month")
    sp.add_argument("--month", metavar="YYYY-MM")
    sp.add_argument("--json", action="store_true")
    pf = sub.add_parser(
        "profile", help="add a profile from a live Actor, check it for drift, or validate it offline"
    )
    pfs = pf.add_subparsers(dest="profile_command", required=True)
    pa = pfs.add_parser("add", help="write a draft profile and its lock from <owner/name>")
    pa.add_argument("actor", metavar="owner/name")
    pa.add_argument(
        "--mode",
        choices=["ppe", "compute"],
        default="ppe",
        help="ppe (default): a pay-per-event Actor you do not own (your own: exit 4); compute: your OWN "
        "Actor, whatever its pricing (owner == the token's user, else exit 4), capped by memory x timeout x "
        "harness.toml [budget] compute_unit_usd (required, exit 2)",
    )
    pa.add_argument("--json", action="store_true")
    pc = pfs.add_parser("check", help="compare locks with the live Actors (exit 5 on drift)")
    pc.add_argument("slugs", nargs="*", metavar="slug")
    pc.add_argument(
        "--rewrite-lock",
        action="store_true",
        help="first migrate each lock to actor-lock.v2, offline: keep only the validation core of its input "
        "schema (no upstream titles, descriptions, examples or prefills) and keep every other field, the "
        "drift hash included; then check as usual",
    )
    pc.add_argument("--json", action="store_true")
    pr = pfs.add_parser(
        "repin",
        help="re-pin a pay-per-event profile to another build, reading the Actor live (read-only): rewrites "
        "the lock (build, prices and tier, scrubbed input schema, hashes, locked_at) and only the profile's "
        "`build` line, never its map, aliases or defaults; prints what changed, field by field (non-PPE or "
        "an Actor you own: exit 4; the name now another Actor: exit 5). `--build` with the lock's own build "
        "refreshes a lock scrubbed by an older nix-apify (reported as `input_schema (core)`)",
    )
    pr.add_argument("slug")
    which = pr.add_mutually_exclusive_group()
    which.add_argument("--build", metavar="N.N.N", help="a SUCCEEDED build of the Actor, by number")
    which.add_argument(
        "--latest", action="store_true", help="the Actor's `latest` tagged build (the default)"
    )
    pr.add_argument("--json", action="store_true")
    pv = pfs.add_parser(
        "validate",
        help="offline: profile + lock load and agree, aliases are declared knobs, the record contract "
        "exists and covers the map, [filter] require_any names mapped fields (exit 2, or 4/5, on the "
        "first invalid; every slug is reported)",
    )
    pv.add_argument("slugs", nargs="*", metavar="slug")
    pv.add_argument("--json", action="store_true")
    ps = sub.add_parser("profiles", help="every profile and lock together: export them as one document")
    pss = ps.add_subparsers(dest="profiles_command", required=True)
    pe = pss.add_parser(
        "export",
        help="offline: write every profile and its lock as one profiles.v1 JSON document, validated against "
        "schemas/profiles.v1.json, for an external consumer's interpreter (deterministic; exit 2 on "
        "uncommitted changes under actors/, records/, pipelines/ or harness.toml unless --allow-dirty, mixed record "
        "contracts, an invalid profile or map line; or 4/5 as profile validate)",
    )
    pe.add_argument(
        "--out", type=Path, metavar="PATH", help="write the document here, atomically (default stdout)"
    )
    pe.add_argument(
        "--allow-dirty",
        action="store_true",
        help="export although actors/, records/, pipelines/ or harness.toml have uncommitted changes",
    )
    va = sub.add_parser(
        "validate",
        help="offline: one JSON object on stdin against schemas/<contract>.json "
        "(exit 0 valid, 2 invalid, 1 unknown contract); errors are pointers, never values",
    )
    va.add_argument("contract", help="e.g. profile_review.v1")
    va.add_argument("file", choices=["-"], help="`-`: read the object from stdin")
    cl = sub.add_parser("cli", help="this CLI described: the command and flag tree (offline)")
    cls = cl.add_subparsers(dest="cli_command", required=True)
    cs = cls.add_parser("spec", help="every command, argument and exit code; md renders docs/cli.md")
    cs.add_argument("--format", choices=["jsonl", "md"], default="jsonl")
    cs.add_argument("--check", type=Path, metavar="FILE", help="exit 1 with a diff when FILE differs")
    ac = sub.add_parser(
        "actor", help="producing Actors: generate their schemas from the record contract (offline)"
    )
    acs = ac.add_subparsers(dest="actor_command", required=True)
    ag = acs.add_parser(
        "gen-schemas",
        help="write .actor/dataset_schema.json from the record contract named in actor.toml "
        "(deterministic; --check writes nothing and exits 1 listing drifted files)",
    )
    ag.add_argument("--root", type=Path, default=Path("."), help="the Actor's root directory (default .)")
    ag.add_argument("--check", action="store_true", help="exit 1 listing files that differ; write nothing")
    pc = acs.add_parser(
        "push-check",
        help="offline gate before any push: schema drift, actor.json and input schema, denylist and "
        "token-shaped strings (file:line only), draft-07 fields, tests green; exit 2 lists the problems",
    )
    pc.add_argument("--root", type=Path, default=Path("."), help="the Actor's root directory (default .)")
    pc.add_argument("--json", action="store_true", help="print {ok, problems} as JSON on stdout")
    pb = acs.add_parser(
        "publish-check",
        help="offline gate before any Store publish: everything push-check checks, plus README sections, "
        "intent store, generic with no target sites, every pay-per-event event priced, no personal-data "
        "field names (record contract and input schema); exit 2 lists the problems",
    )
    pb.add_argument("--root", type=Path, default=Path("."), help="the Actor's root directory (default .)")
    pb.add_argument(
        "--json", action="store_true", help="print {ok, count, problems} as JSON (at most 1 KB) on stdout"
    )
    pp = acs.add_parser(
        "push",
        help="push-check (plus publish-check's Store rules when [publish] intent = store), then `secret exec "
        "APIFY_TOKEN=<actor.toml [secrets] apify_token_item> -- apify push`; a failed check exits 2 and never "
        "starts apify",
    )
    pp.add_argument("--root", type=Path, default=Path("."), help="the Actor's root directory (default .)")
    cm = sub.add_parser(
        "claude-md", help="write AGENTS.md from CLAUDE.md and the profile list (offline, one source)"
    )
    cm.add_argument("--check", action="store_true", help="exit 1 with a diff when AGENTS.md differs")
    return p


def _knobs(items: list[str]) -> dict[str, str]:
    knobs: dict[str, str] = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key or key in knobs:
            raise HarnessError(EXIT_USAGE, "--in expects unique K=V pairs")
        knobs[key] = value
    return knobs


def _slug(slug: str) -> str:
    if slug != Path(slug).name or slug.startswith("."):
        raise HarnessError(EXIT_USAGE, "invalid profile slug")
    return slug


def _api(harness: Harness) -> ApifyApi:
    """Token is read only when a network command runs; it never leaves env, URL or messages."""
    token = os.environ.get(harness.token_env)
    if not token:
        raise HarnessError(EXIT_USAGE, f"environment variable {harness.token_env} is not set")
    return ApifyApi(token, api_base_from_env(os.environ))


def _ledger(args: argparse.Namespace, harness: Harness) -> Ledger:
    """The ledger, with today's locks as the price fallback for run lines written before the
    projection prices were recorded on them (an unreadable lock: none, so only $0 is unsettled)."""
    actors = args.harness.parent / "actors"
    cache: dict[str, Prices | None] = {}

    def lock_prices(slug: str) -> Prices | None:
        if slug not in cache:
            try:
                cache[slug] = prices_of_lock(load_lock(actors / f"{_slug(slug)}.lock.json"))
            except HarnessError:
                cache[slug] = None
        return cache[slug]

    return Ledger(harness.state_root() / "ledger.jsonl", lock_prices=lock_prices)


def _emit(args: argparse.Namespace, summary: dict, lines: list[str]) -> int:
    if args.json:
        print(json.dumps(summary, sort_keys=True))
    else:
        print("\n".join(lines))
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    preflight_filter(harness)  # an unloadable filter exits 7 before any request, lock or ledger line
    api = _api(harness)  # token check first: nothing else runs without it
    stored = load_plan(harness.state_root(), args.plan_hash)
    actors = args.harness.parent / "actors"
    profile = load_profile(actors / f"{_slug(stored.slug)}.toml")
    lock = load_lock(actors / f"{stored.slug}.lock.json")
    plan = revalidate_plan(stored, profile, lock)
    ledger = _ledger(args, harness)
    res = run(plan, profile, lock, harness, api, ledger, fresh=args.fresh)
    charged, unsettled, shown = _charge(ledger, res.run_id)
    summary = {
        "run_id": res.run_id,
        "status": res.status,
        "charged_usd": charged,
        "unsettled": unsettled,
        "dataset_id": res.dataset_id,
        "reused": res.reused,
    }
    lines = [f"{k}: {shown if k == 'charged_usd' else v}" for k, v in summary.items() if k != "unsettled"]
    return _emit(args, summary, lines)


def _charge(ledger: Ledger, run_id: str) -> tuple[float | None, bool, str]:
    """(charged_usd for --json, unsettled, the text shown). An unsettled charge is never shown as a
    figure: it is null in --json and counts at the per-run cap until `ledger reconcile` settles it."""
    charged, unsettled, cap = ledger.charge_status(run_id)
    if unsettled:
        return None, True, f"unsettled (counted at cap {cap:.5f})"
    return charged, False, str(charged)


def cmd_fetch(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    api = _api(harness)
    ledger = _ledger(args, harness)
    res = fetch(args.run_id, harness, api, ledger)
    charged, unsettled, shown = _charge(ledger, res.run_id)
    summary = {
        "run_id": res.run_id,
        "count": res.count,
        "path": str(res.path),
        "charged_usd": charged,
        "unsettled": unsettled,
    }
    return _emit(args, summary, [f"fetched: {res.count}", f"raw: {res.path}", f"charged_usd: {shown}"])


def cmd_refresh(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    knobs = _knobs(args.knobs)
    slug = _slug(args.slug)
    api = _api(harness)
    ledger = _ledger(args, harness)
    out = refresh(slug, knobs, harness, args.harness, api, ledger, fresh=args.fresh)
    n = out.normalized
    charged, unsettled, shown = _charge(ledger, out.run.run_id)
    summary = {
        "slug": slug,
        "run_id": out.run.run_id,
        "reused": out.run.reused,
        "charged_usd": charged,
        "unsettled": unsettled,
        "projected_usd": out.plan.projected_usd,
        "fetched": out.fetched.count,
        "kept": n.kept,
        "rejected": sum(n.rejected.values()),
        "raw": str(out.fetched.path),
        "records": str(n.records_path),
    }
    lines = [
        f"run: {out.run.run_id}" + (" (reused, no charge)" if out.run.reused else ""),
        f"charged: {shown} (projected ${out.plan.projected_usd:.5f})",
        f"fetched: {out.fetched.count}",
        f"kept: {n.kept}",
        *[f"rejected {reason}: {c}" for reason, c in sorted(n.rejected.items())],
        f"raw: {out.fetched.path}",
        f"records: {n.records_path}",
    ]
    return _emit(args, summary, lines)


def cmd_ledger(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    ledger = _ledger(args, harness)
    closed: list[str] = []
    if args.action != "resolve" and (args.intent_id or args.run_id or args.no_run):
        raise HarnessError(EXIT_USAGE, "an intent id, --run-id and --no-run belong to `ledger resolve`")
    if args.action == "resolve":
        if not args.intent_id or (args.run_id is None) == (not args.no_run):
            raise HarnessError(
                EXIT_USAGE, "resolve needs an intent id and exactly one of --run-id / --no-run"
            )
        api = _api(harness) if args.run_id else None
        actors = args.harness.parent / "actors"
        resolve_intent(
            ledger,
            api,
            args.intent_id,
            run_id=args.run_id,
            lock_for=lambda slug: load_lock(actors / f"{_slug(slug)}.lock.json"),
        )
    report = None
    auto = None
    if args.action == "reconcile":
        api = _api(harness)
        actors = args.harness.parent / "actors"
        # first: an intent with exactly one matching run becomes that run, which reconcile then closes
        auto = auto_resolve_intents(
            ledger,
            api,
            lambda slug: load_lock(actors / f"{_slug(slug)}.lock.json"),
            now=utc_now,
        )
        closed = reconcile(ledger, api, now=utc_now)
        report = settle_month(ledger, api, now=utc_now)
    months = {m: round(v, 5) for m, v in sorted(ledger.months().items())}
    open_runs = len(ledger.open_runs())
    intents = [i["intent_id"] for i in ledger.open_intents()]
    summary = {
        "months": dict(list(months.items())[-JSON_MONTHS:]),  # --json stays <= 1 KB (T6 M8)
        "months_total": len(months),
        "open_runs": open_runs,
        "open_intents": len(intents),
        "monthly_cap_usd": harness.monthly_usd,
    }
    lines = [f"{m}: ${v:.5f}" for m, v in months.items()] + [f"open runs: {open_runs}"]
    lines += [f"open intent (outcome unknown): {i}" for i in intents[:10]]
    if auto is not None:
        summary["auto_resolved"] = len(auto.resolved)
        lines += [f"auto-resolved intent {i} -> run {r}" for i, r in auto.resolved[:10]]
    if report is not None:
        summary.update(
            closed=len(closed), checked=report.checked, settled=report.settled, unsettled=report.unsettled
        )
        lines.append(f"closed: {len(closed)}")
        lines.append(
            f"checked: {report.checked}, settled: {report.settled}, still unsettled: {report.unsettled}"
        )
    return _emit(args, summary, lines)


def cmd_spend(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    month = args.month or month_key(utc_now())
    if len(month) != 7 or month[4] != "-" or not (month[:4] + month[5:]).isdigit():
        raise HarnessError(EXIT_USAGE, "--month expects YYYY-MM")
    slugs = {k: round(v, 5) for k, v in sorted(_ledger(args, harness).spend(month).items())}
    # --json: the dearest slugs that fit the 1 KB budget; the rest summed outside the map, since
    # `other` is itself a legal slug (T6 M8)
    shown = _small(dict(sorted(slugs.items(), key=lambda kv: (-kv[1], kv[0]))))
    other = round(sum(v for k, v in slugs.items() if k not in shown), 5)
    summary = {"month": month, "slugs": shown, "slugs_total": len(slugs), "other_usd": other}
    return _emit(args, summary, [f"{k}: ${v:.5f}" for k, v in slugs.items()] or [f"{month}: no spend"])


def cmd_plan(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    _slug(args.slug)
    knobs = _knobs(args.knobs)
    state = harness.state_root()
    actors = args.harness.parent / "actors"
    profile = load_profile(actors / f"{args.slug}.toml")
    preflight(harness, profile)  # a plan is a promise to run: not for a filter or hold that cannot work
    lock = load_lock(actors / f"{args.slug}.lock.json")
    plan = make_plan(profile, lock, knobs, harness.knobs)
    path = write_plan(state, plan)
    if args.json:
        print(
            json.dumps(
                {
                    "slug": plan.slug,
                    "plan_hash": plan.plan_hash,
                    "limit": plan.limit,
                    "projected_usd": plan.projected_usd,
                    "cap_usd": plan.cap_usd,
                    "plan_file": str(path),
                },
                sort_keys=True,
            )
        )
        return EXIT_OK
    digest = hashlib.sha256(plan.canonical.encode("utf-8")).hexdigest()[:12]
    print(f"slug: {plan.slug}")
    print(f"plan_hash: {plan.plan_hash}")
    print(f"limit: {plan.limit}")
    print(f"projected: ${plan.projected_usd:.5f}")
    print(f"cap: ${plan.cap_usd:.5f}")
    print(f"input: {len(plan.canonical)} chars, sha256 {digest}")
    print(f"plan file: {path}")
    return EXIT_OK


def cmd_normalize(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    res = normalize_run(harness, args.harness.parent, args.run_id, filtered=not args.no_filter)
    if args.json:
        summary: dict[str, Any] = {
            "kept": res.kept,
            "rejected": res.rejected,
            "records": str(res.records_path),
            "rejects": str(res.rejects_path),
        }
        if not res.filtered:
            summary["unfiltered"] = True
        print(json.dumps(summary, sort_keys=True))
        return EXIT_OK
    if not res.filtered:
        print("UNFILTERED")
    print(f"kept: {res.kept}")
    for reason, n in sorted(res.rejected.items()):
        print(f"rejected {reason}: {n}")
    print(f"records: {res.records_path}")
    print(f"rejects: {res.rejects_path}")
    return EXIT_OK


def _small(results: dict[str, Any]) -> dict[str, Any]:
    """A prefix of results whose JSON stays well under the 1 KB --json budget."""
    shown: dict[str, str] = {}
    for k, v in results.items():
        if len(json.dumps({**shown, k: v}, sort_keys=True)) > 800:
            break
        shown[k] = v
    return shown


def cmd_profile_validate(args: argparse.Namespace, harness: Harness) -> int:
    """Offline (no token, no data/state roots): every named slug, or all, reported; exit = first failure."""
    root = args.harness.parent
    slugs = [_slug(s) for s in args.slugs] or profile_slugs(root / "actors")
    invalid: dict[str, str] = {}
    first_code = EXIT_OK
    lines: list[str] = []
    for slug in slugs:
        try:
            check_hold(validate_profile(root, slug, harness.knobs), harness)
            lines.append(f"{slug}: ok")
        except HarnessError as e:
            msg = e.msg.removeprefix(f"{slug}: ")  # most messages already name the slug
            invalid[slug] = msg
            first_code = first_code or e.code
            lines.append(f"{slug}: {msg}")
    summary = {"validated": len(slugs), "invalid": _small(invalid), "invalid_total": len(invalid)}
    _emit(args, summary, lines or ["no profiles found"])
    return first_code


def cmd_profiles(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    text = profiles_export.export(args.harness.parent, harness, args.out, args.allow_dirty)
    if args.out is None:
        sys.stdout.write(text)
    return EXIT_OK


def cmd_profile(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    actors = args.harness.parent / "actors"
    if args.profile_command == "validate":
        return cmd_profile_validate(args, harness)
    if args.profile_command == "check":
        slugs = [_slug(s) for s in args.slugs] or sorted(
            p.name.removesuffix(".lock.json") for p in actors.glob("*.lock.json")
        )
        if not slugs:  # nothing to check: no network, so no token needed
            return _emit(args, {"checked": 0, "drift": {}, "drift_total": 0}, ["no locks found"])
        if args.rewrite_lock:  # offline, before the token is needed: a migration never waits on the network
            for slug in slugs:
                lock_path = actors / f"{slug}.lock.json"
                if rewrite_lock(lock_path):
                    print(f"rewrote {lock_path.name} (actor-lock.v{LOCK_VERSION})", file=sys.stderr)
    api = _api(harness)
    if args.profile_command == "repin":
        res = profile_repin(_slug(args.slug), actors, api, build=args.build)
        changes = [{"field": c.field, "old": c.old, "new": c.new} for c in res.changes]
        summary = {"slug": res.slug, "build": res.build, "written": res.written, "changes": changes}
        lines = [f"{res.slug}: build {res.build}: " + ("re-pinned" if res.written else "nothing changed")]
        lines += [f"  {c['field']}: {json.dumps(c['old'])} -> {json.dumps(c['new'])}" for c in changes]
        return _emit(args, summary, lines)
    if args.profile_command == "add":
        toml_path, lock_path = profile_add(
            args.actor, actors, harness.knobs, api, mode=args.mode, compute_unit_usd=harness.compute_unit_usd
        )
        slug = toml_path.stem
        summary = {"slug": slug, "profile": str(toml_path), "lock": str(lock_path)}
        return _emit(args, summary, [f"slug: {slug}", f"profile: {toml_path}", f"lock: {lock_path}"])
    cu = harness.compute_unit_usd
    drifted = {slug: profile_check(slug, actors, api, compute_unit_usd=cu).changed for slug in slugs}
    drifted = {k: v for k, v in drifted.items() if v}
    summary = {"checked": len(slugs), "drift": _small(drifted), "drift_total": len(drifted)}
    lines = [f"{s}: drift: {', '.join(drifted[s])}" if s in drifted else f"{s}: ok" for s in slugs]
    _emit(args, summary, lines)
    return EXIT_DRIFT if drifted else EXIT_OK


_CONTRACT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_VALIDATE_ERRORS = 50
MAX_VALIDATE_BYTES = 1 << 20  # 1 MiB of stdin (characters read)


def cmd_validate(args: argparse.Namespace) -> int:
    """Offline, no harness: stdin must be ONE JSON object. Errors print as `<pointer>: <keyword>`, never
    a value from the input (it may be a secret)."""
    path = schema_path(f"{args.contract}.json") if _CONTRACT_NAME.fullmatch(args.contract) else None
    if path is None or not path.is_file():
        raise HarnessError(EXIT_FAILURE, f"unknown contract: {args.contract}")
    schema = json.loads(path.read_text(encoding="utf-8"))
    try:
        text = sys.stdin.read(MAX_VALIDATE_BYTES + 1)
        if len(text) > MAX_VALIDATE_BYTES:
            raise HarnessError(EXIT_USAGE, "input too large")
        doc = json.loads(text)
    except (ValueError, RecursionError):  # JSONDecodeError and bad UTF-8 are ValueErrors
        raise HarnessError(EXIT_USAGE, "stdin is not one JSON object") from None
    if not isinstance(doc, dict):
        raise HarnessError(EXIT_USAGE, "stdin is not one JSON object")
    found = violations(schema, doc)
    if not found:
        print(f"valid {args.contract}")
        return EXIT_OK
    for pointer, keyword in found[:MAX_VALIDATE_ERRORS]:
        print(f"{pointer}: {keyword}", file=sys.stderr)
    if len(found) > MAX_VALIDATE_ERRORS:
        print(f"... {len(found) - MAX_VALIDATE_ERRORS} more", file=sys.stderr)
    return EXIT_USAGE


def _harness_path(argv: list[str] | None) -> Path:
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--harness", type=Path, default=Path("harness.toml"))
    return pre.parse_known_args(argv)[0].harness


def _prog(argv: list[str] | None) -> str:
    """The consumer's CLI name (harness.toml [consumer].cli) when its harness file exists, so help and
    `cli spec` speak the renamed CLI; else nix-apify. A broken harness falls back here and is refused by
    the command itself (`cli spec` loads it again)."""
    path = _harness_path(argv)
    if not path.is_file():
        return DEFAULT_PROG
    try:
        return load_harness(path).cli
    except HarnessError:
        return DEFAULT_PROG


def cmd_cli(args: argparse.Namespace) -> int:
    if args.harness.is_file():
        load_harness(args.harness)  # a present but broken harness is refused, never rendered around
    return clispec.check_or_print(clispec.render(args.parser, args.format), args.check)


_REPORT_BYTES = 1024
_REPORT_LINE = 120


def _bounded_report(problems: list[str]) -> dict[str, Any]:
    """{ok, count, problems}: the total count, then as many leading problems (each cut to 120 chars) as fit
    in 1 KB, so the output stays small however many problems there are."""
    report: dict[str, Any] = {"ok": not problems, "count": len(problems), "problems": []}
    for line in problems:
        report["problems"].append(line[:_REPORT_LINE])
        if len(json.dumps(report).encode()) > _REPORT_BYTES:
            report["problems"].pop()
            break
    return report


def cmd_actor(args: argparse.Namespace) -> int:
    if args.actor_command == "push":
        return actor.push(args.root)
    if args.actor_command == "push-check":
        problems = actor.push_check(args.root)
        if args.json:
            print(json.dumps({"ok": not problems, "problems": problems}))
        else:
            for line in problems:
                print(line, file=sys.stderr)
        return EXIT_USAGE if problems else EXIT_OK
    if args.actor_command == "publish-check":
        problems = actor.publish_check(args.root)
        if args.json:
            print(json.dumps(_bounded_report(problems)))
        else:
            for line in problems:
                print(line, file=sys.stderr)
        return EXIT_USAGE if problems else EXIT_OK
    drifted = actor.gen_schemas(args.root, args.check)
    for path in drifted:
        print(
            f"{'drift' if args.check else 'written'}: {path}", file=sys.stderr if args.check else sys.stdout
        )
    return EXIT_FAILURE if args.check and drifted else EXIT_OK


def _pipeline_plan_summary(pp: PipelinePlan, path: Path) -> tuple[dict[str, Any], list[str]]:
    summary = {
        "pipeline": pp.name,
        "pipeline_hash": pp.pipeline_hash,
        "source": pp.source.slug,
        "source_plan_hash": pp.source.plan_hash,
        "enrich": pp.enrich_slug,
        "n": pp.n,
        "source_projected_usd": pp.source.projected_usd,
        "enrich_projected_usd": pp.enrich_projected_usd,
        "total_projected_usd": pp.total_projected_usd,
        "plan_file": str(path),
    }
    lines = [
        f"pipeline: {pp.name}",
        f"pipeline_hash: {pp.pipeline_hash}",
        f"source: {pp.source.slug} (plan {pp.source.plan_hash}, limit {pp.n}) "
        f"projected ${pp.source.projected_usd:.5f}, cap ${pp.source.cap_usd:.5f}",
        f"enrich: {pp.enrich_slug} (at most {pp.n} urls) projected ${pp.enrich_projected_usd:.5f}, "
        f"cap ${pp.enrich_cap_usd:.5f}",
        f"total projected: ${pp.total_projected_usd:.5f}",
        f"plan file: {path}",
    ]
    return summary, lines


def _pipeline_run_summary(out: PipelineResult) -> tuple[dict[str, Any], list[str]]:
    rejected: dict[str, int] = {}
    for line in out.merged.rejects:
        reason = json.loads(line)["reason"]
        rejected[reason] = rejected.get(reason, 0) + 1
    summary = {
        "pipeline": out.plan.name,
        "pipeline_hash": out.plan.pipeline_hash,
        "source_run_id": out.source.run_id,
        "source_reused": out.source.reused,
        "enrich_run_id": out.enrich.run_id if out.enrich else None,
        "enrich_reused": out.enrich.reused if out.enrich else None,
        "urls": out.urls,
        "counts": out.merged.counts,
        "rejected": rejected,
        "records": str(out.records_path),
        "rejects": str(out.rejects_path),
    }
    enrich = (
        f"{out.enrich.run_id}" + (" (reused, no charge)" if out.enrich.reused else "")
        if out.enrich
        else "none (no url)"
    )
    lines = [
        f"source run: {out.source.run_id}" + (" (reused, no charge)" if out.source.reused else ""),
        f"urls: {out.urls}",
        f"enrich run: {enrich}",
        *[f"{label}: {n}" for label, n in sorted(out.merged.counts.items())],
        *[f"rejected {reason}: {n}" for reason, n in sorted(rejected.items())],
        f"records: {out.records_path}",
        "charges: `spend` or `ledger` (each run is ledgered under its own slug)",
    ]
    return summary, lines


def cmd_pipeline(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    root = args.harness.parent
    state = harness.state_root()
    if args.pipeline_command == "run":
        stored = load_pipeline_plan(state, args.plan_hash)
        name = stored.name
    else:
        name = args.name
    p = load_pipeline(root, name, harness.knobs)
    preflight_pipeline(harness, p)  # before the plan file, the ledger lock and every request
    if args.pipeline_command == "plan":
        pp = make_pipeline_plan(p, _knobs(args.knobs), harness.knobs)
        return _emit(args, *_pipeline_plan_summary(pp, write_pipeline_plan(state, pp)))
    api = _api(harness)
    ledger = _ledger(args, harness)
    if args.pipeline_command == "run":
        out = run_pipeline(p, stored, harness, root, api, ledger, fresh=args.fresh)
    else:
        out = refresh_pipeline(p, _knobs(args.knobs), harness, root, api, ledger, fresh=args.fresh)
    return _emit(args, *_pipeline_run_summary(out))


def cmd_claude_md(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    code, path, written = agents_md.write_or_check(args.harness.parent, harness.cli, args.check)
    if not args.check:
        print(f"agents: {path}")
        print(f"written: {str(written).lower()}")
    return code


def main(argv: list[str] | None = None) -> int:
    try:
        parser = build_parser(_prog(argv))
        args = parser.parse_args(argv)
        args.parser = parser
        command = getattr(args, "command", None)
        handler = {
            "normalize": cmd_normalize,
            "plan": cmd_plan,
            "run": cmd_run,
            "fetch": cmd_fetch,
            "refresh": cmd_refresh,
            "pipeline": cmd_pipeline,
            "ledger": cmd_ledger,
            "spend": cmd_spend,
            "profile": cmd_profile,
            "profiles": cmd_profiles,
            "validate": cmd_validate,
            "cli": cmd_cli,
            "actor": cmd_actor,
            "claude-md": cmd_claude_md,
        }.get(command or "")
        if handler:
            return handler(args)
    except HarnessError as e:
        print(f"error: {e.msg}", file=sys.stderr)
        return e.code
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
