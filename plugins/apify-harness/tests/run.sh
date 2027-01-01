#!/usr/bin/env bash
# apify-harness hook cases: the Bash / Write / MCP gates, the profile-author contract gate and the POSIX
# entry wrapper. Stdlib python3 only, no network, a synthetic consumer (fixtures/).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
py=${PYTHON:-python3}
"$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else "need python >= 3.11 (tomllib)")'
chmod +x "$here/fixtures/stubcli"

# A floor, so a renamed test file or a lost class cannot turn this into a green no-op.
tests=$(grep -c '    def test_' "$here/test_guard.py")
echo "tests=$tests"
[ "$tests" -ge 138 ] || { echo "expected >= 138 cases, found $tests" >&2; exit 1; }

(cd "$here" && "$py" -m unittest -q test_guard)
# Every cited exit code agrees with the one table (skills/refresh/SKILL.md, mirroring the core).
"$py" -I "$here/exit-codes.py" --self-test
"$py" -I "$here/exit-codes.py"
echo "apify-harness: all hook cases passed"
