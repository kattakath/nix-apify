# nix-apify: run pay-per-event Apify Actors from TOML profiles under hard $ caps.
#
#   nix develop           → python 3.13 (+ jsonschema, pytest), ruff, gitleaks
#   nix run               → the nix-apify CLI (packages.default)
#   nix fmt               → treefmt (nixfmt + ruff format)
#   nix flake check       → package build (runs pytest), ruff, gitleaks, formatting,
#                           toolchain-complete, the generated-file drift checks (files:<path>)
#   nix run .#write-files → regenerate LICENSE, .editorconfig, .envrc, .devcontainer, dependabot.yml
#
# On the fleet's shared repo shape (github:ismailkattakath/repo-kit, a flake-parts module): the kit owns the
# dev shell (one devPackages list, read by `toolchain-complete` too), treefmt and the generated files; this
# file keeps the project's own outputs. checks.no-consumer-names is scrape-harness's lib.namesGate (one source).
{
  description = "nix-apify: run pay-per-event Apify Actors from TOML profiles under hard $ caps";

  inputs = {
    # The fleet's repo shape, and its ONE nixpkgs: this repo follows the kit's pin like the other fleet repos.
    repo-kit.url = "github:ismailkattakath/repo-kit";
    nixpkgs.follows = "repo-kit/nixpkgs";
    flake-parts.follows = "repo-kit/flake-parts";
    # The no-consumer-names gate is ONE source: scrape-harness `lib.namesGate`. Pinned by rev; its
    # repo-kit follows ours, so the fleet shares one kit (its nixpkgs and flake-parts already follow the kit's).
    scrape-harness = {
      url = "github:ismailkattakath/scrape-harness/c34d641dcbae143090c3773c45123d80285cc812";
      inputs.repo-kit.follows = "repo-kit";
    };
  };

  outputs =
    inputs@{
      self,
      nixpkgs,
      flake-parts,
      repo-kit,
      ...
    }:
    let
      inherit (nixpkgs) lib;

      # pyproject.toml is the ONE place the version and the CLI entry point live.
      pyproject = lib.importTOML ./pyproject.toml;

      src = lib.fileset.toSource {
        root = ./.;
        fileset = lib.fileset.unions [
          ./pyproject.toml
          ./src
          ./schemas
          ./tests
          ./examples
        ];
      };

      package =
        pkgs:
        pkgs.python313Packages.buildPythonApplication {
          pname = pyproject.project.name;
          inherit (pyproject.project) version;
          pyproject = true;
          inherit src;
          build-system = [ pkgs.python313Packages.hatchling ];
          dependencies = [ pkgs.python313Packages.jsonschema ];
          # pytest runs inside the build: the package cannot exist with a red test.
          nativeCheckInputs = [ pkgs.python313Packages.pytestCheckHook ];
          # later tasks run a 127.0.0.1 stub HTTP server in pytest; darwin's build sandbox blocks it otherwise
          __darwinAllowLocalNetworking = true;
          meta.mainProgram = "nix-apify";
        };
    in
    flake-parts.lib.mkFlake { inherit inputs; } {
      # systems: the kit's list (repo-kit lib/systems.nix).
      imports = [ repo-kit.flakeModules.default ];

      repoKit = {
        name = "nix-apify";
        license = {
          spdx = "MIT";
          year = "2026";
          holder = "Ismail Kattakath";
        };
      };

      perSystem =
        { pkgs, ... }:
        let
          system = pkgs.stdenv.hostPlatform.system;
        in
        {
          repoKit = {
            devPackages = [
              (pkgs.python313.withPackages (ps: [
                ps.jsonschema
                ps.pytest
              ]))
              pkgs.ruff
              pkgs.gitleaks
              pkgs.git
            ];
            requiredBins = [
              "python3"
              "pytest"
              "ruff"
              "gitleaks"
              "git"
            ];
            shellHook = ''
              export PRJ_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
              export PYTHONPATH="$PRJ_ROOT/src''${PYTHONPATH:+:$PYTHONPATH}"
            '';
          };

          # nixfmt + ruff format; `nix fmt` and checks.treefmt read the same file.
          treefmt = import ./treefmt.nix;

          packages.default = package pkgs;

          apps.default = {
            type = "app";
            program = lib.getExe self.packages.${system}.default;
            meta.description = "the nix-apify CLI";
          };

          checks = {
            # GOES RED WHEN: the package fails to build or its pytest suite (checkPhase) fails.
            package = self.packages.${system}.default;

            # GOES RED WHEN: ruff finds a lint error anywhere in the Python sources or tests.
            ruff = pkgs.runCommandLocal "ruff" { nativeBuildInputs = [ pkgs.ruff ]; } ''
              cd ${src} && ruff check --no-cache . && touch "$out"
            '';

            # GOES RED WHEN: gitleaks finds a secret in the tracked tree (`self`: what a push publishes).
            gitleaks = pkgs.runCommandLocal "gitleaks" { nativeBuildInputs = [ pkgs.gitleaks ]; } ''
              gitleaks dir --no-banner --redact --exit-code 1 ${self} && touch "$out"
            '';

            # GOES RED WHEN: the tracked tree carries adult-domain vocabulary (file:line only, never the line).
            # privateNames = null is deliberate: this public repo carries no private name, not even split fragments;
            # the gate's built-in planted-word proof still runs on every build.
            no-consumer-names = inputs.scrape-harness.lib.namesGate {
              inherit pkgs;
              src = self;
              privateNames = null;
            };
          };
        };
    };
}
