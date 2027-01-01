# nix-apify: run pay-per-event Apify Actors from TOML profiles under hard $ caps.
#
#   nix develop           → python 3.13 (+ jsonschema, pytest), ruff, gitleaks
#   nix run               → the nix-apify CLI (packages.default)
#   nix fmt               → treefmt (nixfmt + ruff format)
#   nix flake check       → package build (runs pytest), ruff, gitleaks, formatting,
#                           toolchain-complete, the generated-file drift checks (files:<path>),
#                           cli-spec-drift (docs/cli.md), filter-python-packages, and the example's and template's consumer
#                           checks (example-*, template-*: lib.mkConsumer, the same a consumer runs),
#                           apify-harness-cases and plugin-lib-parity (the plugin in plugins/)
#   packages.marketplace  → the Claude Code marketplace `nix-apify` (.claude-plugin + plugins/apify-harness)
#   lib.mkConsumer       → a consumer flake's apps/packages/checks (nix/consumer.nix)
#   templates.default     → `nix flake init -t github:kattakath/nix-apify` (templates/consumer)
#   templates.actor       → `nix flake init -t github:kattakath/nix-apify#actor` (templates/actor: Apify's
#                           python-start at the pinned apify-actor-templates input + the nix-apify overlay)
#   nix run .#write-files → regenerate LICENSE, .editorconfig, .envrc, .devcontainer, dependabot.yml
#
# On the fleet's shared repo shape (github:ismailkattakath/repo-kit, a flake-parts module): the kit owns the
# dev shell (one devPackages list, read by `toolchain-complete` too), treefmt and the generated files; this
# file keeps the project's own outputs. checks.no-consumer-names is the kit's (repoKit.namesGate, lib.namesGate).
{
  description = "nix-apify: run pay-per-event Apify Actors from TOML profiles under hard $ caps";

  inputs = {
    # The fleet's repo shape, and its ONE nixpkgs: this repo follows the kit's pin like the other fleet repos.
    repo-kit.url = "github:ismailkattakath/repo-kit";
    nixpkgs.follows = "repo-kit/nixpkgs";
    flake-parts.follows = "repo-kit/flake-parts";
    # Apify's official Python template, vendored into templates/actor/ (the files UPSTREAM lists) and held
    # byte-equal to this pin by checks.actor-template-upstream-drift. Pinned 2026-12-11: the default
    # branch's HEAD a54e608 (commit date 2026-12-11). Third-party pin: a bump is a reviewed PR that
    # re-vendors the files and passes the drift check, never an automatic update.
    apify-actor-templates = {
      url = "github:apify/actor-templates/a54e6087056a6b4cb058484d172b3d3fe60c58a4";
      flake = false;
    };
    # The fleet's shared plugin code (hooks/shellseg.py), which plugins/apify-harness carries as a
    # vendored copy: a plugin installs as its own subtree and cannot import a sibling. Unpinned, like
    # skills' copy of this input: checks.plugin-lib-parity holds the copy byte-identical to the locked rev.
    plugin-lib = {
      url = "github:kattakath/plugin-lib";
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
          ./golden # the [enrich] parity fixtures tests/test_enrich_core.py reads
        ];
      };

      # The ONE Python package set the CLI is built from (and a consumer's filterPythonPackages picks from).
      pythonPackages = pkgs: pkgs.python313Packages;

      package =
        pkgs:
        (pythonPackages pkgs).buildPythonApplication {
          pname = pyproject.project.name;
          inherit (pyproject.project) version;
          pyproject = true;
          inherit src;
          build-system = [ (pythonPackages pkgs).hatchling ];
          dependencies = [ (pythonPackages pkgs).jsonschema ];
          # pytest runs inside the build: the package cannot exist with a red test.
          nativeCheckInputs = [
            (pythonPackages pkgs).pytestCheckHook
            pkgs.git # the push-check tests make a throwaway git work tree
          ];
          # `actor push-check` reads the adult-vocabulary denylist from NIX_APIFY_ADULT_VOCAB and shells out to
          # git; `actor push` runs `apify` (and `secret`, from the host PATH). One source for the denylist:
          # repo-kit `lib.adultVocab`, the same value its names gate (checks.no-consumer-names) greps with.
          preFixup = ''
            makeWrapperArgs+=(
              --set NIX_APIFY_ADULT_VOCAB ${lib.escapeShellArg repo-kit.lib.adultVocab}
              --prefix PATH : ${
                lib.makeBinPath [
                  pkgs.git
                  pkgs.apify-cli
                ]
              }
            )
          '';
          # later tasks run a 127.0.0.1 stub HTTP server in pytest; darwin's build sandbox blocks it otherwise
          __darwinAllowLocalNetworking = true;
          meta.mainProgram = "nix-apify";
        };

      # The CLI with a consumer filter's extra Python packages in its environment (nixpkgs'
      # overridePythonAttrs: the wrapper's sys.path gains them). Empty -> the core package itself; else the
      # same tested source re-wrapped, so pytest is not run a second time.
      packageWith =
        pkgs: extra:
        let
          ps = extra (pythonPackages pkgs);
        in
        if ps == [ ] then
          package pkgs
        else
          (package pkgs).overridePythonAttrs (old: {
            dependencies = old.dependencies ++ ps;
            doCheck = false;
          });

      # args: { pkgs, harness ? ./harness.toml, secretItems ? { }, filterPythonPackages ? (ps: [ ]) }
      # (see nix/consumer.nix). Returns { apps, packages, checks } for a consumer flake to merge.
      mkConsumer = import ./nix/consumer.nix {
        inherit lib;
        kit = repo-kit.lib; # secretExec, cliSpecDrift: one home in repo-kit

        cliFor = packageWith;
      };

      # The lego's Claude Code marketplace (.claude-plugin + plugins/), as ONE store path a consumer
      # registers as a directory marketplace. Only those two trees: a change elsewhere does not move it.
      marketplaceSrc = lib.fileset.toSource {
        root = ./.;
        fileset = lib.fileset.unions [
          ./.claude-plugin
          ./plugins
        ];
      };
      apifyHarness = "${marketplaceSrc}/plugins/apify-harness";
      # The files plugins/apify-harness carries from kattakath/plugin-lib, at the same relative path.
      pluginLibVendored = [ "hooks/shellseg.py" ];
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
        # templates/actor ships a copy of the core ci.yml that actor-template-ci-drift holds byte-equal,
        # so the same grouped PR must bump both. A non-root directory is scanned as-is for *.yml
        # (dependabot-core github_actions file_fetcher.rb: `workflows_dir = "."`), hence the full path.
        dependabot.githubActions.directories = [ "/templates/actor/.github/workflows" ];
        # templates/actor/Dockerfile pins its base image by digest (UPSTREAM `@Dockerfile`); this entry
        # bumps the digest as a PR (7-day cooldown from the kit; a third-party pin, so a human merges it).
        dependabot.updates = [
          {
            package-ecosystem = "docker";
            directory = "/templates/actor";
            schedule.interval = "weekly";
          }
        ];
        # .claude/settings.json with the fleet's attribution block (kit-generated, drift-checked).
        claude.enable = true;
        # The repo-shape check: CLAUDE.md, the attribution block, LICENSE, the shared CI jobs and
        # kattakath/.github pins no more than one release behind (repo-kit modules/shape.nix).
        shape.enable = true;
        # checks.no-consumer-names (repo-kit lib.namesGate over `self`): GOES RED WHEN the tracked tree carries
        # adult-domain vocabulary (file:line only, never the line). privateNames stays null on purpose: this
        # public repo carries no private name, not even split fragments (ci-land's literal gate holds those);
        # the gate's built-in planted-word proof still runs on every build.
        namesGate.enable = true;
      };

      flake = {
        lib = { inherit mkConsumer; };

        # `nix flake init -t github:kattakath/nix-apify`: a consumer (harness.toml, one synthetic profile +
        # lock, its record contract, CLAUDE.md, generated AGENTS.md and docs/cli.md), wired to lib.mkConsumer.
        templates = rec {
          consumer = {
            path = ./templates/consumer;
            description = "a nix-apify consumer: rename [consumer] in harness.toml, then `nix run .#<cli> -- profile add <owner/name>`";
          };
          default = consumer;
          # `nix flake init -t github:kattakath/nix-apify#actor`: Apify's python-start at the pinned commit
          # (templates/actor/UPSTREAM) plus the nix-apify overlay: actor.toml, a record contract the dataset
          # schema is generated from, offline tests, the push gate, and its own consumer harness.
          actor = {
            path = ./templates/actor;
            description = "an Apify Actor (Python): edit records/, my_actor/, .actor/actor.json, then `nix flake check`";
          };
        };
      };

      perSystem =
        { pkgs, ... }:
        let
          system = pkgs.stdenv.hostPlatform.system;
          cli = lib.getExe (package pkgs);
          prefixed = prefix: lib.mapAttrs' (n: v: lib.nameValuePair "${prefix}-${n}" v);
          # The example consumer and the template run the SAME consumer checks a real consumer runs.
          example = mkConsumer {
            inherit pkgs;
            harness = ./examples/example_consumer/harness.toml;
          };
          template = mkConsumer {
            inherit pkgs;
            harness = ./templates/consumer/harness.toml;
          };
          actorTemplate = mkConsumer {
            inherit pkgs;
            harness = ./templates/actor/harness.toml;
            actor = true;
            testPythonPackages = ps: [ ps.httpx2 ]; # as templates/actor/flake.nix (the scratch init proves it)
          };

          # GOES RED WHEN: a template flake names a nix-apify lib function, a mkConsumer argument or a
          # mkConsumer output that does not exist (read from its text at eval time, as scrape-harness's
          # template-wiring). Its outputs themselves are evaluated by the <prefix>-* checks.
          wiring =
            name: templateText: built:
            let
              found =
                re: lib.unique (map lib.last (builtins.filter builtins.isList (builtins.split re templateText)));
              words = s: builtins.filter (w: w != "") (lib.splitString " " s);
              call = lib.head (
                lib.splitString "\n        };" (lib.last (lib.splitString "lib.mkConsumer {" templateText))
              );
              callFound =
                re: lib.unique (map lib.last (builtins.filter builtins.isList (builtins.split re call)));
              args = lib.unique (
                lib.concatMap words (callFound "inherit ([^;(]+);") ++ callFound "\n *(# )?([A-Za-z]+) = "
              );
              libFns = found "nix-apify\\.lib\\.([A-Za-z]+)";
              # `(tools pkgs).X` and `inherit (tools pkgs) X;` (one name: what the templates write)
              outputs = found "\\(tools pkgs\\)\\.([A-Za-z]+)" ++ found "inherit \\(tools pkgs\\) ([A-Za-z]+);";
              missing =
                map (n: "lib.${n}") (builtins.filter (n: !(self.lib ? ${n})) libFns)
                ++ map (n: "mkConsumer argument ${n}") (
                  builtins.filter (n: !(lib.functionArgs mkConsumer ? ${n})) args
                )
                ++ map (n: "mkConsumer output ${n}") (builtins.filter (n: !(built ? ${n})) outputs);
            in
            assert libFns != [ ] && args != [ ] && outputs != [ ];
            pkgs.runCommandLocal name { } ''
              ${lib.concatMapStrings (
                m: "echo ${lib.escapeShellArg "${name}: the template uses ${m}, which nix-apify lacks"} >&2\n"
              ) missing}
              ${if missing == [ ] then "touch $out" else "exit 1"}
            '';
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
              pkgs.apify-cli
            ];
            requiredBins = [
              "python3"
              "pytest"
              "ruff"
              "gitleaks"
              "git"
              "apify"
            ];
            shellHook = ''
              export PRJ_ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
              export NIX_APIFY_ADULT_VOCAB=${lib.escapeShellArg repo-kit.lib.adultVocab}
              export PYTHONPATH="$PRJ_ROOT/src''${PYTHONPATH:+:$PYTHONPATH}"
            '';
          };

          # nixfmt + ruff format; `nix fmt` and checks.treefmt read the same file.
          treefmt = import ./treefmt.nix;

          packages.default = package pkgs;
          # System-independent data, so it exists on every system.
          packages.marketplace = pkgs.runCommandLocal "nix-apify-marketplace" { } ''
            cp -R ${marketplaceSrc} "$out"
          '';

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

            # GOES RED WHEN: a fact with one home is restated: a probe string found in more (or fewer) than its
            # one tracked file. R-P2-1's reason lives in the actors spec's amendment row A1 (d4-022); the
            # superseded budget rule lives only in its amendment row (d4-033). Proves it can fail on a copy.
            one-home =
              let
                # probes are split strings, so this file never carries them (as repo-kit's adultVocab)
                cuWhy = "usage/" + "monthly";
                homes = {
                  ${cuWhy} = "docs/superpowers/specs/2026-12-11-nix-apify-actors-design.md";
                  # the same reason, reworded (README restated it so until fleet d4-059)
                  ${"monthly usage " + "endpoint"} = "docs/superpowers/specs/2026-12-11-nix-apify-actors-design.md";
                  ${"projected max " + "≤ monthly cap"} = "docs/superpowers/specs/2026-12-11-nix-apify-design.md";
                };
              in
              pkgs.runCommandLocal "one-home" { nativeBuildInputs = [ pkgs.gnugrep ]; } ''
                only() { # $1 probe, $2 tree, $3 the one file -> 0 when the probe is in that file alone
                  local -a hits=()
                  mapfile -t hits < <(grep -rlF -- "$1" "$2" || true)
                  [ "''${#hits[@]}" = 1 ] && [ "''${hits[0]}" = "$2/$3" ]
                }
                ${lib.concatStrings (
                  lib.mapAttrsToList (probe: home: ''
                    only ${lib.escapeShellArg probe} ${self} ${home} \
                      || { echo "one-home: ${lib.escapeShellArg probe} must appear only in ${home}" >&2; exit 1; }
                  '') homes
                )}
                cp -r ${self} t; chmod -R u+w t
                echo ${cuWhy} >> t/README.md
                if only ${cuWhy} t ${homes.${cuWhy}}; then
                  echo "one-home: a restated fact passed" >&2; exit 1
                fi
                touch "$out"
              '';

            # GOES RED WHEN: docs/cli.md differs from the built CLI's `cli spec --format md` (rendered from a
            # cwd with no harness.toml, so named nix-apify), or a drifted copy passes --check.
            cli-spec-drift = repo-kit.lib.cliSpecDrift {
              inherit pkgs cli;
              doc = ./docs/cli.md;
              regenerate = "nix-apify cli spec --format md > docs/cli.md";
            };

            # GOES RED WHEN: README.md lacks a row of the generated exit-code table (verbatim), a leaf
            # command of the generated command table, or a transform name of transforms.py (TRANSFORMS,
            # CALLS); or a README with one exit row removed, or with `concat(` renamed, passes.
            readme-current =
              let
                check =
                  readme:
                  "python3 -I ${./nix/readme-check.py} ${./docs/cli.md} ${readme} ${./src/nix_apify/transforms.py}";
              in
              pkgs.runCommandLocal "readme-current" { nativeBuildInputs = [ pkgs.python3 ]; } ''
                ${check "${./README.md}"}
                grep -v '^| 3 |' ${./README.md} > mutated
                if ${check "mutated"} 2>/dev/null; then
                  echo "readme-current: a README without exit row 3 passed" >&2; exit 1
                fi
                sed 's/`concat(/`kontat(/g' ${./README.md} > mutated-transform
                cmp -s ${./README.md} mutated-transform \
                  && { echo "readme-current: the concat mutation did not apply" >&2; exit 1; }
                if ${check "mutated-transform"} 2>/dev/null; then
                  echo "readme-current: a README without concat( passed" >&2; exit 1
                fi
                touch "$out"
              '';

            # GOES RED WHEN: a consumer's `[filter] entry` module that imports a package named in mkConsumer's
            # filterPythonPackages (pyyaml, outside the CLI's own closure) fails to load or filter through the
            # wrapped CLI; or the same filter loads through the DEFAULT mkConsumer (it must stay empty: exit 7).
            filter-python-packages =
              let
                withYaml = mkConsumer {
                  inherit pkgs;
                  harness = ./examples/example_consumer/harness.toml;
                  filterPythonPackages = ps: [ ps.pyyaml ];
                };
                cliYaml = lib.getExe withYaml.packages.widgets;
                cliDefault = lib.getExe example.packages.widgets;
              in
              pkgs.runCommandLocal "filter-python-packages" { nativeBuildInputs = [ pkgs.git ]; } ''
                export HOME="$TMPDIR"; cd "$TMPDIR"
                fail() { echo "filter-python-packages: $*" >&2; exit 1; }
                cp -r ${./examples/example_consumer} c; chmod -R u+w c
                mkdir c/filters
                cat > c/filters/yaml_rules.py <<'PY'
                import yaml

                RULES = yaml.safe_load("blocked: [wdg-002]\nrule: Y-1\n")


                def decide(row):
                    hit = row.get("id") in RULES["blocked"]
                    return (not hit, [RULES["rule"]] if hit else [])
                PY
                printf '\n[filter]\nentry = "yaml_rules:decide"\npython_path = ["filters"]\n' >> c/harness.toml
                git -C c init -q
                mkdir -p data/raw/alpha
                cp ${./tests/fixtures/example_raw/alpha.jsonl} data/raw/alpha/r1.jsonl
                echo '{"id": "r1", "finished_at": "2026-12-11T12:00:00Z", "act_id": "a", "build_number": "1.0"}' \
                  > data/raw/alpha/r1.run.json
                export EXAMPLE_DATA="$TMPDIR/data" EXAMPLE_STATE="$TMPDIR/state"
                cd c
                ${cliYaml} normalize r1 > ../with-yaml.txt || fail "the filter did not run with filterPythonPackages"
                grep -qx "rejected filter: 1" ../with-yaml.txt || fail "the filter did not reject wdg-002"
                rc=0; ${cliDefault} normalize r1 >/dev/null 2>&1 || rc=$?
                [ "$rc" = 7 ] || fail "the default mkConsumer gave exit $rc, not 7: its Python env is not empty"
                touch "$out"
              '';

            # GOES RED WHEN: the template's copy of the example's profile, lock or record contract differs
            # from the example's (the example is the one source; scrape-harness's template/example cmp).
            template-matches-example = pkgs.runCommandLocal "template-matches-example" { } ''
              for f in actors/alpha.toml actors/alpha.lock.json records/widget.v1.json; do
                cmp ${./examples/example_consumer}/$f ${./templates/consumer}/$f \
                  || { echo "template-matches-example: templates/consumer/$f differs from the example's" >&2; exit 1; }
              done
              touch "$out"
            '';

            # GOES RED WHEN: templates/actor/.github/workflows/ci.yml differs from the core's
            # .github/workflows/ci.yml outside its header comment block (the first contiguous run of `#`
            # lines; line 1, `name: ci`, precedes it), or a copy with one body line changed passes. The
            # core's file is the one source; Dependabot bumps it, and this check carries the bump over.
            # Also red when the template's arm-dependabot, status-labels or update-flake-lock caller
            # differs from the core's (heartbeat-slug masked), or a mutated status-labels copy passes.
            # The core's one `# core-only:begin` … `# core-only:end` block (promote-stable, lego-dispatch) is
            # dropped before the compare, with trailing blank lines: the template must never carry it, nor
            # any job it holds; a core with no block, or an unterminated one, is red.
            actor-template-ci-drift = pkgs.runCommandLocal "actor-template-ci-drift" { } ''
              strip() {
                awk 'h == 0 && /^#/ { h = 1 } h == 1 && /^#/ { next } h == 1 { h = 2 }
                     /^  # core-only:begin/ { c = 1 } c == 1 { if (/^  # core-only:end/) c = 0; next } { print }' "$1" \
                  | awk '{ l[NR] = $0 } END { n = NR; while (n > 0 && l[n] == "") n--; for (i = 1; i <= n; i++) print l[i] }'
              }
              core_ci=${./.github/workflows/ci.yml}
              template_ci=${./templates/actor/.github/workflows/ci.yml}
              [ "$(grep -c '^  # core-only:begin' "$core_ci")" = 1 ] && [ "$(grep -c '^  # core-only:end' "$core_ci")" = 1 ] \
                || { echo "actor-template-ci-drift: the core ci.yml needs exactly one core-only begin and end line" >&2; exit 1; }
              if grep -n -E 'core-only|promote-stable|lego-dispatch' "$template_ci" >&2; then
                echo "actor-template-ci-drift: templates/actor's ci.yml carries a core-only job" >&2; exit 1
              fi
              strip "$core_ci" > core
              strip "$template_ci" > template
              grep -q '^jobs:' core || { echo "actor-template-ci-drift: the stripped core ci.yml has no jobs" >&2; exit 1; }
              if grep -q -E 'promote-stable|lego-dispatch' core; then
                echo "actor-template-ci-drift: the core-only block was not stripped" >&2; exit 1
              fi
              cmp -s core template || {
                echo "actor-template-ci-drift: templates/actor/.github/workflows/ci.yml differs from the core's" >&2
                diff core template >&2 || true
                exit 1
              }
              sed 's/^name: ci$/name: ci-mutated/' ${./templates/actor/.github/workflows/ci.yml} > mutated
              strip mutated > mutated-stripped
              grep -qx 'name: ci-mutated' mutated-stripped \
                || { echo "actor-template-ci-drift: the self-test mutation did not apply" >&2; exit 1; }
              if cmp -s core mutated-stripped; then
                echo "actor-template-ci-drift: a mutated copy passed" >&2; exit 1
              fi
              # The repo-kit callers (copied from repo-kit's template): byte-equal to the core's, except
              # update-flake-lock's heartbeat-slug, which names the repository.
              slug() { sed 's/^\( *heartbeat-slug: \).*/\1SLUG/' "$1"; }
              for f in arm-dependabot status-labels update-flake-lock; do
                slug ${./.github/workflows}/$f.yml > "core-$f"
                slug ${./templates/actor/.github/workflows}/$f.yml > "template-$f"
                cmp -s "core-$f" "template-$f" || {
                  echo "actor-template-ci-drift: templates/actor/.github/workflows/$f.yml differs from the core's" >&2
                  diff "core-$f" "template-$f" >&2 || true
                  exit 1
                }
              done
              grep -q '^ *heartbeat-slug: SLUG$' core-update-flake-lock \
                || { echo "actor-template-ci-drift: the slug mask did not apply" >&2; exit 1; }
              sed 's/v1\./v9./' ${./templates/actor/.github/workflows}/status-labels.yml > mutated-sl
              slug mutated-sl > mutated-sl-masked
              grep -q 'v9\.' mutated-sl-masked \
                || { echo "actor-template-ci-drift: the status-labels mutation did not apply" >&2; exit 1; }
              if cmp -s core-status-labels mutated-sl-masked; then
                echo "actor-template-ci-drift: a mutated status-labels.yml passed" >&2; exit 1
              fi
              touch "$out"
            '';

            template-wiring =
              wiring "template-wiring" (builtins.readFile ./templates/consumer/flake.nix)
                template;
            actor-template-wiring =
              wiring "actor-template-wiring" (builtins.readFile ./templates/actor/flake.nix)
                actorTemplate;

            # GOES RED WHEN: a file templates/actor/UPSTREAM lists as vendored differs from the pinned
            # apify-actor-templates input's templates/python-start (or is missing), a `+` file does not
            # begin with upstream's bytes, an upstream file is not accounted for, or a copy of the
            # template with one vendored file edited passes (Review Focus 4).
            actor-template-upstream-drift =
              let
                upstream = "${inputs.apify-actor-templates}/templates/python-start";
                checker = ./nix/upstream-check.py;
              in
              pkgs.runCommandLocal "actor-template-upstream-drift" { nativeBuildInputs = [ pkgs.python3 ]; } ''
                python3 -I ${checker} ${upstream} ${./templates/actor}
                for f in NOTICE CLAUDE.md; do
                  grep -q ${inputs.apify-actor-templates.rev} ${./templates/actor}/$f \
                    || { echo "actor-template-upstream-drift: templates/actor/$f does not name the pinned rev" >&2; exit 1; }
                done
                # each mutation of a fresh copy must go red
                n=0
                red() {
                  n=$((n + 1)); cp -r ${./templates/actor} "t$n"; chmod -R u+w "t$n"; (cd "t$n" && eval "$2")
                  if python3 -I ${checker} ${upstream} "t$n" 2>/dev/null; then
                    echo "actor-template-upstream-drift: $1 passed" >&2; exit 1
                  fi
                }
                vendored="$(head -n 1 <<<"$(grep -v -e '^#' -e '^[+-]' -e '^$' ${./templates/actor}/UPSTREAM)")"
                red "a hand-edited $vendored" "echo '# edited by hand' >> '$vendored'"
                red "a .gitignore not starting with upstream's bytes" \
                  "{ printf x; cat .gitignore; } > g && mv g .gitignore"
                red "a .gitignore appending a ! (un-ignore) line" "echo '!storage' >> .gitignore"
                red "a Dockerfile FROM without its digest" \
                  "sed 's|@sha256:[0-9a-f]*||' Dockerfile > d && mv d Dockerfile"
                red "a digest-pinned Dockerfile edited beyond FROM" "echo '# edited by hand' >> Dockerfile"
                red "an @ line for a path other than Dockerfile" \
                  "sed 's|^\.dockerignore\$|@.dockerignore|' UPSTREAM > u && mv u UPSTREAM"
                red "an UPSTREAM missing $vendored" "grep -vx '$vendored' UPSTREAM > u && mv u UPSTREAM"
                red "a + line for a path other than .gitignore" \
                  "sed 's|^$vendored\$|+$vendored|' UPSTREAM > u && mv u UPSTREAM"
                touch "$out"
              '';

            # GOES RED WHEN: the files `nix flake init -t .#actor` writes (templates/actor, the template's
            # path) fail mkConsumer's actor check in a fresh git work tree: `actor gen-schemas --check` or
            # `actor push-check` (pytest runs for real in the sandbox), or either fails to go red on a copy.
            actor-template-check = actorTemplate.checks.actor;

            # GOES RED WHEN: a case in the apify-harness plugin's own suite fails (plugins/apify-harness/
            # tests/run.sh: the guard's unittest cases, above its floor of 138, and the exit-code table
            # check with its self-test). A writable copy, because run.sh marks its stub executable and
            # the Linux sandbox has no /usr/bin/env for the stub's shebang.
            apify-harness-cases =
              pkgs.runCommandLocal "apify-harness-cases"
                {
                  nativeBuildInputs = [
                    pkgs.python3
                    pkgs.bash
                    pkgs.coreutils
                    pkgs.gnugrep
                  ];
                }
                ''
                  export HOME="$TMPDIR"
                  cp -R ${apifyHarness} plugin
                  chmod -R u+w plugin
                  patchShebangs plugin/tests >/dev/null
                  PYTHON=python3 bash plugin/tests/run.sh | tee "$out"
                '';

            # GOES RED WHEN: a file plugins/apify-harness vendors from kattakath/plugin-lib differs from
            # plugin-lib's file at the locked rev (every drift is listed), or a copy with one byte
            # appended passes. To change one: land it in plugin-lib, `nix flake update plugin-lib`,
            # copy the file, and bump the plugin's patch version.
            plugin-lib-parity =
              let
                pluginLib = inputs.plugin-lib.packages.${system}.default;
              in
              pkgs.runCommandLocal "plugin-lib-parity" { } ''
                fail=0
                ${lib.concatMapStrings (f: ''
                  if ! cmp -s ${apifyHarness}/${f} ${pluginLib}/${f}; then
                    echo "plugin-lib drift: plugins/apify-harness/${f} differs from plugin-lib's" >&2
                    fail=1
                  fi
                  { cat ${apifyHarness}/${f}; echo '#'; } > mutated
                  if cmp -s mutated ${pluginLib}/${f}; then
                    echo "plugin-lib-parity: a mutated ${f} passed" >&2; exit 1
                  fi
                '') pluginLibVendored}
                [ "$fail" = 0 ] || exit 1
                echo "plugin-lib-parity: ${toString (builtins.length pluginLibVendored)} vendored file(s) equal" | tee "$out"
              '';
          }
          // prefixed "example" example.checks
          // prefixed "template" template.checks
          // prefixed "actor-template" (removeAttrs actorTemplate.checks [ "actor" ])
          # the wrapper apps themselves: building them runs shellcheck (writeShellApplication)
          // prefixed "example-app" example.packages
          // prefixed "template-app" template.packages
          // prefixed "actor-template-app" actorTemplate.packages;
        };
    };
}
