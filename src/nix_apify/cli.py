"""Command-line entry point. Maps HarnessError to its exit code; message to stderr."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from nix_apify import __version__
from nix_apify.config import load_harness
from nix_apify.errors import EXIT_OK, EXIT_USAGE, HarnessError
from nix_apify.normalize import normalize
from nix_apify.profile import load_profile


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
    return p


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
    except HarnessError as e:
        print(f"error: {e.msg}", file=sys.stderr)
        return e.code
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
