# A nix-apify CONSUMER, from `nix flake init -t github:kattakath/nix-apify`. The generic core (the CLI,
# caps, ledger, normalize) is the nix-apify input; this repo holds only harness.toml, actors/ (one TOML
# profile + its generated lock per Apify Actor) and records/ (the record contracts it owns). No data.
#
#   nix run .#<cli> -- …   → the CLI ([consumer].cli in harness.toml), against this checkout's harness
#   nix run .#refresh -- <slug>  → PAID: plan, run, fetch, normalize; APIFY_TOKEN read by Keychain item name
#   nix develop            → a shell with the CLI on PATH
#   nix flake check        → profiles valid, docs/cli.md and AGENTS.md current
{
  description = "a nix-apify consumer";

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
          # secretItems = { APIFY_TOKEN = "apify:api.apify.com:token"; };  # Keychain item NAME apps.refresh reads via `secret exec`
          # filterPythonPackages = ps: [ ps.pyyaml ];  # what a [filter] entry module imports (default: none)
        };
    in
    {
      packages = forAll (pkgs: (tools pkgs).packages // { default = (tools pkgs).packages.${cli}; });
      apps = forAll (pkgs: (tools pkgs).apps // { default = (tools pkgs).apps.${cli}; });
      checks = forAll (pkgs: (tools pkgs).checks);
      devShells = forAll (pkgs: {
        default = pkgs.mkShell {
          packages = [ (tools pkgs).packages.${cli} ];
          shellHook = ''export PRJ_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"'';
        };
      });
    };
}
