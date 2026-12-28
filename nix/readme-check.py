"""checks.readme-current: README.md against its sources (the generated docs/cli.md and transforms.py).

Fails when a row of the generated exit-code table is not in README.md verbatim, a leaf command of
the generated command table is not named in README.md as `nix-apify <command>`, or a name in
transforms.py's TRANSFORMS registry or CALLS tuple is not named in README.md (`name` or `name(`).
Usage: python3 -I readme-check.py <docs/cli.md> <README.md> <transforms.py>
"""

import ast
import re
import sys
from pathlib import Path

cli_md, readme, transforms_py = (Path(p).read_text(encoding="utf-8") for p in sys.argv[1:4])
exit_rows = [ln for ln in cli_md.splitlines() if re.fullmatch(r"\| \d+ \| .* \|", ln)]
commands = re.findall(r"^\| `([^`]+)` \| ", cli_md.split("## Exit codes")[0], re.M)
leaves = [c for c in commands if not any(o.startswith(c + " ") for o in commands)]
missing = [f"exit row: {r}" for r in exit_rows if r not in readme.splitlines()]
missing += [f"command: nix-apify {c}" for c in leaves if f"`nix-apify {c}" not in readme]
if not exit_rows or not leaves:
    missing.append("docs/cli.md has no exit or command table (the parser is stale)")

# The transform names: the TRANSFORMS dict's keys and the CALLS tuple, read from the module's syntax tree.
names: list[str] = []
for node in ast.parse(transforms_py).body:
    target = (
        node.target
        if isinstance(node, ast.AnnAssign)
        else (node.targets[0] if isinstance(node, ast.Assign) else None)
    )
    if isinstance(target, ast.Name) and target.id == "TRANSFORMS" and isinstance(node.value, ast.Dict):
        names += [k.value for k in node.value.keys if isinstance(k, ast.Constant)]
    elif isinstance(target, ast.Name) and target.id == "CALLS" and isinstance(node.value, ast.Tuple):
        names += [e.value for e in node.value.elts if isinstance(e, ast.Constant)]
if not names:
    missing.append("transforms.py has no TRANSFORMS or CALLS (the parser is stale)")
missing += [f"transform: {n}" for n in names if f"`{n}`" not in readme and f"`{n}(" not in readme]

for m in missing:
    print(f"readme-current: README.md lacks the generated {m}", file=sys.stderr)
sys.exit(1 if missing else 0)
