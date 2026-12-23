"""harness.toml loader: tomllib + jsonschema against schemas/harness.v1.json."""

from __future__ import annotations

import json
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema

from nix_apify.errors import EXIT_USAGE, HarnessError

DEFAULT_TOKEN_ENV = "APIFY_TOKEN"


def schema_path(name: str) -> Path:
    """The packaged schema (wheel force-include), else the checkout's schemas/ directory."""
    packaged = Path(__file__).resolve().parent / "schemas" / name
    if packaged.is_file():
        return packaged
    return Path(__file__).resolve().parents[2] / "schemas" / name


def _env_root(var: str) -> Path:
    value = os.environ.get(var)
    if not value:
        raise HarnessError(EXIT_USAGE, f"environment variable {var} is not set")
    return Path(value)


@dataclass(frozen=True)
class Harness:
    cli: str
    env_prefix: str
    data_env: str
    state_env: str
    monthly_usd: float
    token_env: str = DEFAULT_TOKEN_ENV
    knobs: list[str] = field(default_factory=list)
    filter_entry: str | None = None
    python_path: list[Path] = field(default_factory=list)
    require_any: list[str] = field(default_factory=list)  # safety-metadata hold: record fields
    require_rule: str | None = None  # the hold's rule id; set iff require_any is
    compute_unit_usd: float | None = None  # $ per compute unit, for compute-mode profiles (R-P2-1)
    weekly_usd: float | None = None  # optional cap per ISO week (UTC); None: no weekly check

    def __post_init__(self) -> None:
        # the schema's dependentRequired, again for library callers that build a Harness directly
        if bool(self.require_any) != bool(self.require_rule):
            raise HarnessError(EXIT_USAGE, "[filter] require_any and require_rule must be set together")

    def data_root(self) -> Path:
        return _env_root(self.data_env)

    def state_root(self) -> Path:
        return _env_root(self.state_env)


def load_harness(path: Path) -> Harness:
    path = Path(path)
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise HarnessError(EXIT_USAGE, f"harness file not found: {path.name}") from None
    except (OSError, UnicodeDecodeError) as e:
        raise HarnessError(EXIT_USAGE, f"cannot read {path.name}: {type(e).__name__}") from None
    except tomllib.TOMLDecodeError as e:
        raise HarnessError(EXIT_USAGE, f"{path.name} is not valid TOML: {e}") from None

    schema = json.loads(schema_path("harness.v1.json").read_text(encoding="utf-8"))
    errors = sorted(
        jsonschema.Draft202012Validator(schema).iter_errors(raw),
        key=lambda e: list(e.absolute_path),
    )
    if errors:
        e = errors[0]
        where = ".".join(str(p) for p in e.absolute_path) or "<root>"
        raise HarnessError(EXIT_USAGE, f"{path.name}: {where}: {e.message}")

    c, flt = raw["consumer"], raw.get("filter", {})
    return Harness(
        cli=c["cli"],
        env_prefix=c["env_prefix"],
        data_env=c["data_env"],
        state_env=c["state_env"],
        token_env=c.get("token_env", DEFAULT_TOKEN_ENV),
        monthly_usd=float(raw["budget"]["monthly_usd"]),
        knobs=list(raw["input"]["knobs"]),
        filter_entry=flt.get("entry"),
        python_path=[path.parent / p for p in flt.get("python_path", [])],
        require_any=list(flt.get("require_any", [])),
        require_rule=flt.get("require_rule"),
        compute_unit_usd=(
            float(raw["budget"]["compute_unit_usd"]) if "compute_unit_usd" in raw["budget"] else None
        ),
        weekly_usd=float(raw["budget"]["weekly_usd"]) if "weekly_usd" in raw["budget"] else None,
    )
