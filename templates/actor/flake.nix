# An Apify Actor, from `nix flake init -t github:kattakath/nix-apify#actor`: Apify's python-start template
# (UPSTREAM, NOTICE) plus the nix-apify overlay. The repo is also its own nix-apify consumer, so capped
# cloud test runs of the Actor go through `plan` / `run` and the ledger. No data.
#
#   nix run .#<cli> -- actor gen-schemas   → .actor/dataset_schema.json from records/ (the one source)
#   nix run .#<cli> -- actor push          → push-check, then `apify push` via `secret exec` (ask first)
#   nix develop                            → the CLI, the test Python (pytest) and apify-cli on PATH
#   nix flake check                        → the actor check (gen-schemas --check, push-check incl. pytest),
#                                            profiles valid, docs/cli.md and AGENTS.md current
{
  description = "an Apify Actor (nix-apify)";

  inputs = {
    nix-apify.url = "github:kattakath/nix-apify";
    # ONE nixpkgs: the core's pin (no second fetch, the CLI is built from the same set).
    nixpkgs.follows = "nix-apify/nixpkgs";
  };

  outputs =
    {
      nixpkgs,
      nix-apify,
      ...
    }:
    let
      inherit (nixpkgs) lib;
      systems = [
        "aarch64-darwin"
        "aarch64-linux"
        "x86_64-linux"
      ];
      forAll = f: lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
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
    {
      packages = forAll (pkgs: (tools pkgs).packages // { default = (tools pkgs).packages.${cli}; });
      apps = forAll (pkgs: (tools pkgs).apps // { default = (tools pkgs).apps.${cli}; });
      checks = forAll (pkgs: (tools pkgs).checks);
      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          packages = [
            (tools pkgs).packages.${cli}
            (tools pkgs).packages.test-python
            pkgs.apify-cli # `apify run` locally (no cost)
          ];
          shellHook = ''export PRJ_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"'';
        };
      });
    };
}
