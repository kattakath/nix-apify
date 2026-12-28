# `lib.mkConsumer`: a nix-apify CONSUMER's apps and checks, as a function of its harness.toml.
# Modelled on scrape-harness's nix/consumer.nix (`lib.consumerTools`): the core builds its own example
# consumer's and its template's checks with this same function, so there is one copy.
#
#   apps.<cli>     the nix-apify CLI renamed to harness [consumer].cli, run against the checkout's harness
#   apps.refresh   `<cli> refresh`, with the token read by Keychain item NAME through `secret exec`
#   checks         profiles-valid, cli-spec-drift, agents-md-drift (each proves it can go red); with
#                  `actor = true` also `actor`: gen-schemas --check + push-check (an Actor repo, templates.actor)
{
  lib,
  cliFor, # pkgs -> (ps -> [ python package ]) -> the nix-apify package (bin/nix-apify)
}:
{
  pkgs,
  # The consumer's harness.toml; the consumer ROOT is its directory (actors/, records/, docs/cli.md,
  # CLAUDE.md, AGENTS.md are read beside it). The default names a file in the CALLER's tree only when the
  # caller is that tree, so a consumer flake passes `harness = ./harness.toml;`.
  harness ? ./harness.toml,
  # The Keychain item NAME (never a value) each secret env var is read from by `apps.refresh`, e.g.
  # { APIFY_TOKEN = "apify:api.apify.com:token"; }. `<NAME>_ITEM` in the environment overrides one (as scrape-harness).
  secretItems ? { },
  # Python packages a `[filter] entry` module imports, picked from the CLI's own package set:
  # `ps: [ ps.pyyaml ]`. They join the CLI's Python environment (no wrapper of the consumer's own).
  # Empty by default: the CLI is then the core's package as built and tested.
  filterPythonPackages ? (_ps: [ ]),
  # An Actor repo (templates.actor): actor.toml beside harness.toml. Adds checks.actor; builds a Python with
  # pytest that push-check runs the tests with (NIX_APIFY_TEST_PYTHON, set by the CLI app and the check),
  # exposed as packages.test-python for the dev shell.
  actor ? false,
  # Python packages the Actor's offline tests import, beside pytest, e.g. `ps: [ ps.httpx ]` (actor only).
  testPythonPackages ? (_ps: [ ]),
}:
assert lib.assertMsg (builtins.pathExists harness)
  "mkConsumer: no harness.toml at ${toString harness}; pass `harness = ./harness.toml;` from the consumer flake";
let
  root = dirOf harness;
  inherit ((lib.importTOML harness)) consumer;
  inherit (consumer) cli;
  tokenEnv = consumer.token_env or "APIFY_TOKEN";
  exe = lib.getExe (cliFor pkgs filterPythonPackages);
  # the token always; any other name secretItems lists too
  secretNames = lib.unique ([ tokenEnv ] ++ lib.attrNames secretItems);

  # The checkout ROOT at run time (never the store): the git toplevel of the cwd, which must hold THIS
  # consumer's harness.toml ([consumer].cli matches). Exported as PRJ_ROOT, as the dev shell sets it.
  # Unlike scrape-harness's envLoader, no .env* file is loaded: nix-apify reads only the ambient env
  # (the direnv shell's), so there is no second loader to trust-gate. Every refusal is exit 2.
  rootResolver = ''
    refuse() { echo "${cli} (nix run): $*" >&2; exit 2; }
    root="$(git rev-parse --show-toplevel 2>/dev/null)" \
      || refuse "not inside a git checkout; run it from the ${cli} checkout"
    got="$(python3 -I -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb")).get("consumer", {}).get("cli", ""))' \
      "$root/harness.toml" 2>/dev/null || true)"
    [ "$got" = ${lib.escapeShellArg cli} ] \
      || refuse "not a ${cli} checkout (its harness.toml [consumer].cli differs or is absent)"
    export PRJ_ROOT="$root"
  '';
  # pytest + the Actor's test packages (actor = true)
  testPython = pkgs.python3.withPackages (ps: [ ps.pytest ] ++ testPythonPackages ps);
  runtimeInputs = [
    pkgs.git
    pkgs.python3
  ];
  # push-check runs the Actor's tests with this interpreter (the CLI's wrapper shadows `python` on PATH)
  testPythonEnv = lib.optionalString actor "export NIX_APIFY_TEST_PYTHON=${testPython}/bin/python\n";

  cliApp = pkgs.writeShellApplication {
    name = cli;
    inherit runtimeInputs;
    text =
      rootResolver
      + testPythonEnv
      + ''
        exec ${exe} --harness "$root/harness.toml" "$@"
      '';
  };

  # `nix run .#refresh -- <slug> [--in k=v ...]`: the paid refresh with the token read from the Keychain
  # by item NAME. A name already set in the environment is used as is (a CI, a parent `secret exec`).
  # `secret` comes from the host PATH (the operator's fleet tool), never from the store.
  # It wraps this consumer's own CLI (`<cli> refresh`), not the Apify CLI: `apify call` has no per-run
  # max-charge flag and no ledger, so a raw `apify call` would skip the caps this wrapper exists to keep.
  refreshApp = pkgs.writeShellApplication {
    name = "${cli}-refresh";
    inherit runtimeInputs;
    text = rootResolver + ''
      say() { echo "${cli} refresh (nix run .#refresh): $*" >&2; }
      declare -A items=(${
        lib.concatStrings (lib.mapAttrsToList (n: v: "[${n}]=${lib.escapeShellArg v} ") secretItems)
      })
      names=(${lib.escapeShellArgs secretNames})
      pairs=()
      for name in "''${names[@]}"; do
        [ -n "''${!name:-}" ] && continue
        over="''${name}_ITEM"
        item="''${!over:-''${items[$name]:-}}"
        [ -n "$item" ] || { say "$name is needed and has no Keychain item: set $over, or pass secretItems.$name to mkConsumer"; exit 2; }
        pairs+=("$name=$item")
      done
      run=("${exe}")
      if [ "''${#pairs[@]}" -gt 0 ]; then
        command -v secret >/dev/null || { say "\`secret\` is not on PATH, so ''${pairs[*]%%=*} cannot be read"; exit 2; }
        run=(secret exec "''${pairs[@]}" -- "${exe}")
      fi
      exec "''${run[@]}" --harness "$root/harness.toml" refresh "$@"
    '';
  };

  # Every check runs the built CLI against the consumer tree in the store, offline, with no token and
  # no data/state root, then proves it can fail on a mutated copy (scrape-harness's pattern).
  check = name: text: checkWith name [ ] text;
  checkWith =
    name: inputs: text:
    pkgs.runCommandLocal name { nativeBuildInputs = inputs; } ''
      export HOME="$TMPDIR"; cd "$TMPDIR"
      h=${root}/harness.toml
      fail() { echo "${name}: $*" >&2; exit 1; }
      copy() { cp -r ${root} c; chmod -R u+w c; }
      ${text}
      touch "$out"
    '';
in
{
  packages = {
    ${cli} = cliApp;
    refresh = refreshApp;
  }
  // lib.optionalAttrs actor { test-python = testPython; };

  apps = {
    ${cli} = {
      type = "app";
      program = lib.getExe cliApp;
      meta.description = "the ${cli} CLI (nix-apify), run against this checkout's harness.toml";
    };
    refresh = {
      type = "app";
      program = lib.getExe refreshApp;
      meta.description = "`${cli} refresh` (PAID): ${tokenEnv} read by Keychain item name via `secret exec`";
    };
  };

  checks = {
    # GOES RED WHEN: a profile fails `profile validate` (schema, lock agreement, declared knobs, record
    # contract present and covering the map), or a copy with a broken profile passes.
    profiles-valid = check "profiles-valid" ''
      ${exe} --harness "$h" profile validate || fail "fix the profile(s) above"
      copy
      for f in c/actors/*.toml; do
        [ -e "$f" ] || break
        { echo 'not_a_profile_key = 1'; cat "$f"; } > mutated; mv mutated "$f"
        if ${exe} --harness c/harness.toml profile validate >/dev/null 2>&1; then
          fail "a broken profile passed"
        fi
        break
      done
    '';

    # GOES RED WHEN: docs/cli.md differs from the built CLI's `cli spec --format md` (renamed to the
    # consumer's cli), or a drifted copy passes --check.
    cli-spec-drift = check "cli-spec-drift" ''
      [ -f ${root}/docs/cli.md ] || fail "no docs/cli.md: \`${cli} cli spec --format md > docs/cli.md\`"
      ${exe} --harness "$h" cli spec --format md --check ${root}/docs/cli.md \
        || fail "regenerate it: \`${cli} cli spec --format md > docs/cli.md\`"
      { cat ${root}/docs/cli.md; echo drift; } > mutated
      if ${exe} --harness "$h" cli spec --format md --check mutated >/dev/null 2>&1; then
        fail "a drifted copy passed --check"
      fi
    '';

    # GOES RED WHEN: AGENTS.md differs from `claude-md`'s render of CLAUDE.md + the profile list, or a
    # copy whose CLAUDE.md changed does not drift (exit 1).
    agents-md-drift = check "agents-md-drift" ''
      ${exe} --harness "$h" claude-md --check || fail "regenerate it: \`${cli} claude-md\`"
      copy
      echo drift >> c/CLAUDE.md
      rc=0; ${exe} --harness c/harness.toml claude-md --check >/dev/null 2>&1 || rc=$?
      [ "$rc" = 1 ] || fail "a drifted CLAUDE.md gave exit $rc, not 1"
    '';
  }
  // lib.optionalAttrs actor {
    # GOES RED WHEN: in a git work tree of the consumer's tracked files, `actor gen-schemas --check` finds
    # .actor/dataset_schema.json drifted from the record contract, or `actor push-check` refuses (schema
    # drift, actor.json / input schema, adult vocabulary or a token-shaped string, a draft-07 violation,
    # pytest red or no test passed, an untracked file); or a copy with a drifted schema, an untracked
    # file, or a failing test passes.
    actor = checkWith "actor" [ pkgs.git ] ''
      ${testPythonEnv}
      copy
      git -C c init -q && git -C c add -A
      ${exe} actor gen-schemas --check --root c || fail "regenerate it: \`${cli} actor gen-schemas\`"
      ${exe} actor push-check --root c || fail "fix the push-check problems above"
      echo stray > c/stray.txt
      rc=0; ${exe} actor push-check --root c >/dev/null 2>&1 || rc=$?
      [ "$rc" = 2 ] || fail "an untracked file gave push-check exit $rc, not 2"
      rm c/stray.txt
      printf 'def test_red():\n    assert False\n' > c/tests/test_red_proof.py
      git -C c add tests/test_red_proof.py
      rc=0; ${exe} actor push-check --root c >/dev/null 2>&1 || rc=$?
      [ "$rc" = 2 ] || fail "a failing test gave push-check exit $rc, not 2"
      git -C c rm -q --cached tests/test_red_proof.py && rm c/tests/test_red_proof.py
      echo >> c/.actor/dataset_schema.json
      rc=0; ${exe} actor gen-schemas --check --root c >/dev/null 2>&1 || rc=$?
      [ "$rc" = 1 ] || fail "a drifted dataset_schema.json gave gen-schemas --check exit $rc, not 1"
    '';
  };
}
