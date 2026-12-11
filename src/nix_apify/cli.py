"""Command-line entry point. Maps HarnessError to its exit code; message to stderr."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from nix_apify import __version__
from nix_apify.config import load_harness
from nix_apify.errors import EXIT_OK, EXIT_USAGE, HarnessError
from nix_apify.normalize import normalize
from nix_apify.plan import make_plan, write_plan
from nix_apify.profile import load_lock, load_profile


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nix-apify", description="Run pay-per-event Apify Actors under hard $ caps."
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument(
        "--harness",
        type=Path,
        default=Path("harness.toml"),
        help="consumer harness.toml (default ./harness.toml)",
    )
    sub = p.add_subparsers(dest="command")
    n = sub.add_parser("normalize", help="map, filter and validate a run's raw rows (offline)")
    n.add_argument("run_id")
    pl = sub.add_parser("plan", help="resolve input, project worst-case cost, write a plan file (offline)")
    pl.add_argument("slug")
    pl.add_argument("--in", dest="knobs", action="append", default=[], metavar="K=V")
    pl.add_argument("--json", action="store_true", help="print a small JSON summary")
    return p


def cmd_plan(args: argparse.Namespace) -> int:
    harness = load_harness(args.harness)
    if args.slug != Path(args.slug).name or args.slug.startswith("."):
        raise HarnessError(EXIT_USAGE, "invalid profile slug")
    knobs: dict[str, str] = {}
    for item in args.knobs:
        key, sep, value = item.partition("=")
        if not sep or not key or key in knobs:
            raise HarnessError(EXIT_USAGE, "--in expects unique K=V pairs")
        knobs[key] = value
    state = harness.state_root()
    actors = args.harness.parent / "actors"
    profile = load_profile(actors / f"{args.slug}.toml")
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
    harness_path = args.harness
    harness = load_harness(harness_path)
    root = harness_path.parent
    matches = sorted(harness.data_root().glob(f"raw/*/{args.run_id}.jsonl"))
    if len(matches) != 1:
        raise HarnessError(
            EXIT_USAGE, f"run {args.run_id!r}: expected exactly one raw file, found {len(matches)}"
        )
    raw = matches[0]
    profile = load_profile(root / "actors" / f"{raw.parent.name}.toml")
    contract_file = root / "records" / f"{profile.record}.json"
    try:
        contract = json.loads(contract_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise HarnessError(EXIT_USAGE, f"cannot read record contract {contract_file.name}") from None
    res = normalize(raw, profile, harness, contract, run_id=args.run_id)
    print(f"kept: {res.kept}")
    for reason, n in sorted(res.rejected.items()):
        print(f"rejected {reason}: {n}")
    print(f"records: {res.records_path}")
    print(f"rejects: {res.rejects_path}")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
        if getattr(args, "command", None) == "normalize":
            return cmd_normalize(args)
        if getattr(args, "command", None) == "plan":
            return cmd_plan(args)
    except HarnessError as e:
        print(f"error: {e.msg}", file=sys.stderr)
        return e.code
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
