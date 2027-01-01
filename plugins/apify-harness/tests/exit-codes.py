#!/usr/bin/env python3
"""Every exit code the plugin's docs cite agrees with ONE table. Stdlib only.

The core CLI owns its exit codes (its docs/cli.md). Inside this plugin they have one home, the
refresh skill's `## Exit codes` table, which mirrors that file. Before this check, drift and
add-actor restated codes by hand with nothing tying them to it (fleet audit iteration 2, d4-093).

It fails when a doc in the plugin cites `exit N` / `exits N` for a code the table lacks, or when
a code the skills lean on no longer means what they say: 2 usage, 3 cost, 4 pricing, 5 drift.
Weakest assumption: the table matches the consumer's core. Each consumer pins its own core, so
the check that the table equals the core's docs/cli.md belongs with that core, not here.

    exit-codes.py              check (exit 0 agree, 1 a finding)
    exit-codes.py --self-test  mutation proof on fixture text
"""
import re
import sys
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
TABLE = "skills/refresh/SKILL.md"
ROW = re.compile(r"^\| (\d+) \| ([^|]+) \|", re.M)
CITE = re.compile(r"\bexits? (\d+)\b", re.I)
MEANS = {"2": "usage", "3": "cost", "4": "pricing", "5": "drift"}


def table(text):
    part = text.split("## Exit codes", 1)
    return {c: m.strip().lower() for c, m in ROW.findall(part[1].split("\n## ", 1)[0])} if len(part) == 2 else {}


def findings(files):
    codes = table(files.get(TABLE, ""))
    out = [] if codes else [f"{TABLE}: no `## Exit codes` table"]
    for code, word in MEANS.items():
        if codes and word not in codes.get(code, ""):
            out.append(f"{TABLE}: exit {code} no longer means '{word}' ({codes.get(code)!r})")
    for rel, text in files.items():
        if rel == TABLE:
            continue
        for n, line in enumerate(text.split("\n"), 1):
            for c in CITE.findall(line):
                if codes and c not in codes:
                    out.append(f"{rel}:{n}: cites exit {c}, which the {TABLE} table lacks")
    return out


def plugin_files():
    return {str(p.relative_to(PLUGIN)): p.read_text(encoding="utf-8") for p in sorted(PLUGIN.rglob("*.md"))}


def self_test():
    good = "## Exit codes\n\n| Code | Meaning |\n|---|---|\n| 0 | ok |\n| 2 | usage |\n| 3 | cost refusal |\n| 4 | unsupported pricing |\n| 5 | drift |\n\n## Spend\n| 9 | not a code |\n"
    cases = [
        ("agreeing docs", {TABLE: good, "skills/drift/SKILL.md": "exit 5 on drift; exits 4"}, 0),
        ("a cited code the table lacks", {TABLE: good, "skills/drift/SKILL.md": "exit 8 on drift"}, 1),
        ("a row outside the section is not a code", {TABLE: good, "x.md": "exit 9"}, 1),
        ("drift moved off 5", {TABLE: good.replace("| 5 | drift |", "| 5 | other |"), "x.md": ""}, 1),
        ("no table at all", {"x.md": "exit 5"}, 1),
    ]
    bad = 0
    for label, files, want in cases:
        got = len(findings(files))
        ok = (got > 0) == bool(want)
        bad += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {label}: {got} finding(s)")
    print(f"exit-codes self-test: {len(cases) - bad}/{len(cases)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(self_test())
    f = findings(plugin_files())
    for x in f:
        print(x)
    print(f"exit-codes: {len(f)} finding(s)")
    sys.exit(1 if f else 0)
