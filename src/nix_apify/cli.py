"""Command-line entry point. Maps HarnessError to its exit code; message to stderr."""

from __future__ import annotations

import argparse
import sys

from nix_apify import __version__
from nix_apify.errors import EXIT_OK, HarnessError


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nix-apify", description="Run pay-per-event Apify Actors under hard $ caps."
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def main(argv: list[str] | None = None) -> int:
    try:
        build_parser().parse_args(argv)
    except HarnessError as e:
        print(f"error: {e.msg}", file=sys.stderr)
        return e.code
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
