# An Apify Actor, from `nix flake init -t github:kattakath/nix-apify#actor`: Apify's python-start template
# (UPSTREAM, NOTICE) plus the nix-apify overlay. The repo is also its own nix-apify consumer, so capped
# cloud test runs of the Actor go through `plan` / `run` and the ledger. No data.
#
# First, fill the `throw`s below (repoKit.name, the license year and holder) and this description, then
# `nix run .#write-files` writes LICENSE, .envrc, .editorconfig, .devcontainer, .github/dependabot.yml and
# .claude/settings.json (repo-kit, the fleet's repo shape; each is drift-checked from then on). Rename
# the heartbeat-slug in .github/workflows/update-flake-lock.yml to <your-repo>-update-flake-lock.
#
#   nix run .#<cli> -- actor gen-schemas   → .actor/dataset_schema.json from records/ (the one source)
#   nix run .#<cli> -- actor push          → push-check, then `apify push` via `secret exec` (ask first)
#   nix develop                            → the CLI, the test Python (pytest) and apify-cli on PATH
#   nix flake check                        → the actor check (gen-schemas --check, push-check incl. pytest),
#                                            profiles valid, docs/cli.md and AGENTS.md current, the
#                                            repo-kit drift checks and repo-shape
{
  description = "an Apify Actor (nix-apify)";

  inputs = {
    nix-apify.url = "github:kattakath/nix-apify";
    # ONE nixpkgs, one repo-kit, one flake-parts: the core's pins (the CLI is built from the same set).
    nixpkgs.follows = "nix-apify/nixpkgs";
    repo-kit.follows = "nix-apify/repo-kit";
    flake-parts.follows = "nix-apify/flake-parts";
  };

  outputs =
    inputs@{
      nixpkgs,
      nix-apify,
      flake-parts,
      repo-kit,
      ...
    }:
    let
      inherit (nixpkgs) lib;
      inherit ((lib.importTOML ./harness.toml).consumer) cli;
      tools =
        pkgs:
        nix-apify.lib.mkConsumer {
          inherit pkgs;
          harness = ./harness.toml;
          actor = true; # checks.actor: gen-schemas --check + push-check; packages.test-python
          testPythonPackages = ps: [ ps.httpx2 ]; # what tests/ import beside pytest (my_actor/fetch.py's client)
          # secretItems = { APIFY_TOKEN = "apify:api.apify.com:token"; };  # Keychain item NAME apps.refresh reads via `secret exec`
        };
    in
    flake-parts.lib.mkFlake { inherit inputs; } {
      # systems, the dev shell, treefmt and the generated files: repo-kit's flakeModule.
      imports = [ repo-kit.flakeModules.default ];

      repoKit = {
        name = throw "nix-apify actor template: set repoKit.name to the repository name (kebab-case)";
        # The overlay is MIT (NOTICE); the vendored python-start files keep upstream's ISC notice there.
        license = {
          spdx = "MIT";
          year = throw "nix-apify actor template: set repoKit.license.year (the copyright year)";
          holder = throw "nix-apify actor template: set repoKit.license.holder (the copyright holder)";
        };
        # .claude/settings.json with the fleet's attribution block.
        claude.enable = true;
        # The repo-shape check: CLAUDE.md, the attribution block, LICENSE, the shared CI jobs in
        # .github/workflows and kattakath/.github pins no more than one release behind.
        shape.enable = true;
        # .gitignore stays upstream's bytes plus the overlay's block (UPSTREAM `+.gitignore`), not the kit's.
        # The Dockerfile pins its base image by digest; Dependabot bumps it as a PR (a human merges it).
        dependabot.updates = [
          {
            package-ecosystem = "docker";
            directory = "/";
            schedule.interval = "weekly";
          }
        ];
      };

      perSystem =
        { pkgs, ... }:
        {
          repoKit = {
            devPackages = [
              (tools pkgs).packages.${cli}
              (tools pkgs).packages.test-python
              pkgs.apify-cli # `apify run` locally (no cost)
              pkgs.git
            ];
            requiredBins = [
              cli
              "apify"
              "git"
            ];
            shellHook = ''export PRJ_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"'';
          };
          packages = (tools pkgs).packages // {
            default = (tools pkgs).packages.${cli};
          };
          apps = (tools pkgs).apps // {
            default = (tools pkgs).apps.${cli};
          };
          inherit (tools pkgs) checks;
        };
    };
}
