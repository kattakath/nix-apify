"""checks.actor-template-upstream-drift: templates/actor against the PINNED Apify python-start.

UPSTREAM (in the template) accounts for every file of the pinned upstream template, one per line:
  <path>    vendored: byte-equal to upstream's <path>
  +<path>   ours, beginning with upstream's bytes (the overlay appends after them; .gitignore only, and no
            `!` line in the appended part)
  -<path>   not vendored: ours replaces it (the comment above the line says why)
  @<path>   upstream's bytes, except every `FROM <image>` line carries `@sha256:<64 hex>` (a digest pin,
            Dependabot-bumped); Dockerfile only. Removing the digests must give upstream's bytes.
  # ...     a comment; blank lines are ignored
Fails when a vendored file differs or is missing, a `+` file does not start with upstream's bytes, an
upstream file is not accounted for (a bump added one), or a line names a path upstream does not have.
Usage: python3 -I upstream-check.py <pinned python-start dir> <templates/actor dir>
"""

import re
import sys
from pathlib import Path

APPEND_ONLY = (".gitignore",)  # one root ignore file per repo, so ours must extend upstream's in place
DIGEST_PINNED = ("Dockerfile",)  # a mutable base-image tag, pinned by digest in ours
DIGEST = re.compile(rb"^(FROM\s+\S+?)@sha256:[0-9a-f]{64}(?=\s|$)", re.MULTILINE)
FROM = re.compile(rb"^FROM\s+(\S+)", re.MULTILINE)

upstream, ours = Path(sys.argv[1]), Path(sys.argv[2])
problems: list[str] = []
listed: dict[str, str] = {}
for line in (ours / "UPSTREAM").read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    mode, path = (line[0], line[1:]) if line[0] in "+-@" else ("=", line)
    if path in listed:
        problems.append(f"{path}: listed twice")
    if mode == "+" and path not in APPEND_ONLY:
        problems.append(f"{path}: + (append) is allowed only for {', '.join(APPEND_ONLY)}")
    if mode == "@" and path not in DIGEST_PINNED:
        problems.append(f"{path}: @ (digest pin) is allowed only for {', '.join(DIGEST_PINNED)}")
    listed[path] = mode

have = {p.relative_to(upstream).as_posix() for p in upstream.rglob("*") if p.is_file()}
if not have:
    problems.append(f"the pinned upstream template at {upstream} has no files")
if not any(m == "=" for m in listed.values()):
    problems.append("UPSTREAM lists no vendored file")
for path in sorted(have - listed.keys()):
    problems.append(
        f"{path}: upstream file not accounted for in UPSTREAM (vendor it, or list it with + or -)"
    )
for path, mode in sorted(listed.items()):
    if path not in have:
        problems.append(f"{path}: listed in UPSTREAM but the pinned upstream has no such file")
        continue
    if mode == "-":
        continue
    mine = ours / path
    if not mine.is_file():
        problems.append(f"{path}: vendored file missing from the template")
        continue
    want, got = (upstream / path).read_bytes(), mine.read_bytes()
    if mode == "=" and got != want:
        problems.append(f"{path}: differs from the pinned upstream (vendored files are never edited)")
    if mode == "@":
        unpinned = [m.group(1).decode() for m in FROM.finditer(got) if b"@sha256:" not in m.group(1)]
        if unpinned:
            problems.append(f"{path}: FROM {', '.join(unpinned)} has no @sha256 digest")
        if DIGEST.sub(rb"\1", got) != want:
            problems.append(f"{path}: differs from the pinned upstream beyond the FROM digest")
    if mode == "+" and not got.startswith(want):
        problems.append(f"{path}: does not begin with the pinned upstream's bytes (append only)")
    elif mode == "+":
        appended = got[len(want) :].decode("utf-8", "replace").splitlines()
        if any(ln.lstrip().startswith("!") for ln in appended):
            problems.append(
                f"{path}: the appended part has a ! line, which would un-ignore an upstream ignore"
            )
for p in problems:
    print(f"actor-template-upstream-drift: {p}", file=sys.stderr)
sys.exit(1 if problems else 0)
