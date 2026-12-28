# A nix-apify CONSUMER, from `nix flake init -t github:kattakath/nix-apify`. The generic core (the CLI,
# caps, ledger, normalize) is the nix-apify input; this repo holds only harness.toml, actors/ (one TOML
# profile + its generated lock per Apify Actor) and records/ (the record contracts it owns). No data.
#
# First, fill the `throw`s below (repoKit.name, the license year and holder) and this description, then
# `nix run .#write-files` writes LICENSE, .envrc, .editorconfig, .devcontainer, .github/dependabot.yml and
# .claude/settings.json (repo-kit, the fleet's repo shape; each is drift-checked from then on).
#
#   nix run .#<cli> -- …   → the CLI ([consumer].cli in harness.toml), against this checkout's harness
#   nix run .#refresh -- <slug>  → PAID: plan, run, fetch, normalize; APIFY_TOKEN read by Keychain item name
#   nix develop            → a shell with the CLI on PATH
#   nix flake check        → profiles valid, docs/cli.md and AGENTS.md current, the repo-kit drift checks
{
  description = "a nix-apify consumer";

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
          # secretItems = { APIFY_TOKEN = "apify:api.apify.com:token"; };  # Keychain item NAME apps.refresh reads via `secret exec`
          # filterPythonPackages = ps: [ ps.pyyaml ];  # what a [filter] entry module imports (default: none)
        };
    in
    flake-parts.lib.mkFlake { inherit inputs; } {
      # systems, the dev shell, treefmt and the generated files: repo-kit's flakeModule.
      imports = [ repo-kit.flakeModules.default ];

      repoKit = {
        name = throw "nix-apify consumer template: set repoKit.name to the repository name (kebab-case)";
        license = {
          spdx = "MIT";
          year = throw "nix-apify consumer template: set repoKit.license.year (the copyright year)";
          holder = throw "nix-apify consumer template: set repoKit.license.holder (the copyright holder)";
        };
        # .claude/settings.json with the fleet's attribution block.
        claude.enable = true;
        # repo-shape stays off: this template ships no CI workflows. Copy repo-kit's
        # template/.github/workflows (or the actor template's) and then set shape.enable = true.
        # .gitignore stays this template's own (its data refusals), not the kit's.
      };

      perSystem =
        { pkgs, ... }:
        {
          repoKit = {
            devPackages = [
              (tools pkgs).packages.${cli}
              pkgs.git
            ];
            requiredBins = [
              cli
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
          checks = (tools pkgs).checks;
        };
    };
}
