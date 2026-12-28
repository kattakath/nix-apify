#!/usr/bin/env bash
# template-init-check.sh TEMPLATE CORE_DIR: what a new user does with a nix-apify template, end to end.
#
# `nix flake init -t path:CORE#TEMPLATE` in a fresh scratch dir, fill the template's `throw`s, then
# `nix run .#write-files` and `nix flake check`, both against this checkout of the core
# (--override-input nix-apify path:CORE). It needs the network (the template locks its own inputs), so
# it is a CI job (.github/workflows/templates.yml), not a sandboxed flake check (spec A8).
# Proves: the template flake evaluates on repo-kit's flakeModule, the kit's generated files and the
# mkConsumer checks are green on a fresh repo, and the unfilled template refuses to evaluate.
set -euo pipefail
template="$1"
core="$(cd "$2" && pwd)"
override=(--override-input nix-apify "path:$core")
scratch="$(mktemp -d "${TMPDIR:-/tmp}/nix-apify-$template.XXXXXX")"
cd "$scratch"
nix flake init -t "path:$core#$template"
git init -q
git add -A

# Unfilled, the template must refuse to evaluate (no placeholder LICENSE can ever be generated).
unfilled="$(nix flake check "${override[@]}" --no-build 2>&1)" && {
  echo "template-init-check: the $template template evaluated with its throws unfilled" >&2
  exit 1
}
grep -q "nix-apify $template template: set repoKit" <<<"$unfilled" || {
  echo "template-init-check: the unfilled $template template failed, but not on its throw:" >&2
  echo "$unfilled" | tail -20 >&2
  exit 1
}

sed -i.bak \
  -e 's|name = throw "[^"]*";|name = "scratch-'"$template"'";|' \
  -e 's|year = throw "[^"]*";|year = "2026";|' \
  -e 's|holder = throw "[^"]*";|holder = "Scratch Holder";|' \
  flake.nix
rm flake.nix.bak
if grep -n '= throw' flake.nix; then
  echo "template-init-check: a throw is left in the $template flake.nix after filling" >&2
  exit 1
fi
git add -A
nix run "${override[@]}" .#write-files
git add -A
nix flake check "${override[@]}" -L
echo "template-init-check: $template ok ($scratch)"
