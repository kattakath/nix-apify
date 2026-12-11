"""checks.readme-current: README.md against the GENERATED docs/cli.md (the one source).

Fails when a row of the generated exit-code table is not in README.md verbatim, or a leaf command of
the generated command table is not named in README.md as `nix-apify <command>`.
Usage: python3 -I readme-check.py <docs/cli.md> <README.md>
"""

import re
import sys
from pathlib import Path

cli_md, readme = (Path(p).read_text(encoding="utf-8") for p in sys.argv[1:3])
exit_rows = [ln for ln in cli_md.splitlines() if re.fullmatch(r"\| \d+ \| .* \|", ln)]
commands = re.findall(r"^\| `([^`]+)` \| ", cli_md.split("## Exit codes")[0], re.M)
leaves = [c for c in commands if not any(o.startswith(c + " ") for o in commands)]
missing = [f"exit row: {r}" for r in exit_rows if r not in readme.splitlines()]
missing += [f"command: nix-apify {c}" for c in leaves if f"`nix-apify {c}" not in readme]
if not exit_rows or not leaves:
    missing.append("docs/cli.md has no exit or command table (the parser is stale)")
for m in missing:
    print(f"readme-current: README.md lacks the generated {m}", file=sys.stderr)
sys.exit(1 if missing else 0)
