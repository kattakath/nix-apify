# CLAUDE.md

Project instructions for Claude Code in this repository. Keep it short: what a new session
cannot learn from the code. README.md says what nix-apify is; `docs/cli.md` is the CLI reference.

## Layout

- `src/nix_apify/`: the stdlib-first Python CLI (one module per concern: `api`, `runner`, `ledger`,
  `profile`, `normalize`, `actor`, ...). `schemas/`: the JSON Schemas the CLI validates against.
- `nix/consumer.nix`: `lib.mkConsumer`, the apps, packages and checks a consumer flake gets.
- `templates/consumer` and `templates/actor`: what `nix flake init -t` writes. `templates/actor`
  vendors Apify's python-start at the pin in `flake.nix` (`templates/actor/UPSTREAM` lists the files).
- `examples/example_consumer`: the one source the consumer template copies its profile, lock and
  record contract from.
- `plugins/apify-harness` and `.claude-plugin/marketplace.json`: the Claude Code plugin (marketplace
  `nix-apify`). `hooks/shellseg.py` is vendored from `kattakath/plugin-lib` and never edited here
  (`checks.plugin-lib-parity`); bump the plugin's version with every change to it.
- `docs/superpowers/`: the design specs and implementation plans; each spec's amendments table
  records where the build diverged.

## Commands

- `nix develop` (or direnv): the dev shell (python with jsonschema and pytest, ruff, gitleaks, apify).
- `nix flake check`: every check. The package build runs pytest; the rest are drift checks
  (generated files, `docs/cli.md`, README tables, the templates against their sources and against
  upstream), ruff, gitleaks, the names gate and `repo-shape`.
- `pytest` and `ruff check .`: the fast inner loop inside the dev shell.
- `nix-apify cli spec --format md > docs/cli.md`: regenerate the CLI reference after a CLI change.
- `nix run .#write-files`: regenerate LICENSE, .envrc, .editorconfig, .devcontainer,
  .github/dependabot.yml and .claude/settings.json from the `repoKit` options in flake.nix. Edit
  the options, never those files.
- `nix fmt`: format (nixfmt and ruff format).

## Conventions

- No data in the repository: profiles, locks and fixtures are synthetic. Run data lives under the
  consumer's data and state roots, outside any git tree.
- Tests are offline: the Apify API is a loopback stub. No test makes a network call or a paid run.
- `templates/actor/.github/workflows/ci.yml` is held byte-equal to `.github/workflows/ci.yml`
  below its header comment and outside the core's one `# core-only:begin`/`end` block (promote-stable,
  lego-dispatch: this repo's own, never the template's); change both in the same commit.
- Commits and PRs carry no AI attribution (.claude/settings.json sets it; CI's no-ai-trailer
  step enforces it).
