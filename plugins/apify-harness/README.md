# apify-harness

Hooks, runbooks and a reviewer agent for a project that runs Apify Store Actors through a
**nix-apify consumer CLI**. Every rule comes from the project's `harness.toml` (schema
`harness.v1`): the CLI's name, the data and state env vars, and the token env var. The plugin
hard-codes none of them.

```
/plugin marketplace add kattakath/nix-apify
/plugin install apify-harness@nix-apify
```

**The CLI is the real gate**: the per-run and monthly $ caps, pay-per-event only, the plan hash and
drift refusals all live there. These hooks keep the agent on the CLI's path, so nothing reaches the
Apify API around it.

## What it ships

| Part | What it does |
|---|---|
| `PreToolUse(Bash)` hook | **Blocks**, in the same shell segment as `api.apify.com`, an HTTP client (`curl`, `wget`, `http`, `https`, `xh`) or an interpreter (`python*`, `node`, `deno`, `bun`, `ruby`, `perl`, `php`, also as `#python3` or after `!`), **anywhere in the segment**, so behind any wrapper (`xargs`, `find -exec`, `sudo -u x`, `then`, `bash -lc`, `uv run --with …`). **Exempt** is a segment whose own command, the first word after env assignments, never executes its arguments: `git`, `echo`, `printf`, `grep`/`egrep`/`fgrep`, `rg`, `ag`, `cat`, `less`, `head`, `tail`, `jq` and `gh`. So `git commit -m "curl api.apify.com"` passes. The exemption is lost in these cases: (1) the segment holds a command substitution (`$(…)`, a backtick, `<(…)`); (2) a leading assignment can make a program run (a name in `EXEC_ENV` in `hooks/guard.py`, the one list, or any `GIT_*`; quoted values are parsed); (3) for `git`, a subcommand outside the allowlist (`commit`, `log`, `show`, `status`, `add`, `diff`, `branch`, `tag`, `blame`, `rev-parse`, `ls-files`, `restore`, `switch`, `checkout`, `stash`, `rm`, `mv`, `shortlog`, `describe`, `reflog`; not `grep`, whose `-O` runs a pager), a global `-c` / `--config-env` / `--exec-path`, or `--ext-diff` / `--textconv`; (4) `gh api` (itself an HTTP client), `gh alias` and `gh extension` / `gh ext`; (5) `rg --pre` / `--pre-glob`; (6) for the token rule, `jq` (`env.X` / `$ENV.X` read it). A bare `&` (backgrounding, as in `echo x&python3 …`) splits segments like `;`. It also blocks the Apify CLI's remote runs (`apify call`, `apify actor(s) call` / `start`, `apify task(s) run`). It blocks `$<token_env>` when it is **expanded or read**: `$X`, `${X…}`, `printenv … X`, or code that reads it, unless the segment is exempt as above (`os.environ['X']`, `getattr(os,'environ')['X']`, `os.environ.get('X')`, `os.getenv('X')`, `getenv('X')`, `process.env.X`, `process.env?.X`, `process.env['X']`, `ENV['X']`, jq `env.X` / `$ENV.X`, `$ENV{X}`, `Deno.env.get('X')`, `Bun.env.X`, quotes escaped or not). Merely naming it passes (`pytest -k X`, `secret exec X=<item> -- <cli> …`). Rules also run on a normalised copy: quoted or backslash-escaped command words are unquoted (`"curl"`, `\curl`), and `${IFS}` / `$IFS` count as spaces. **Asks** before the paid and money verbs `run`, `refresh` and `ledger resolve`, and before `normalize --no-filter` (it skips the consumer's record filter and `require_any` and writes unfiltered records; the flag counts anywhere after `normalize` in the same segment, `--no-f…` prefixes and `=value` included), however they are invoked: `<cli>`, `nix-apify`, `python3 -m nix_apify[.cli]`, `python3 …/nix_apify/cli.py`, `nix run …#<cli>`, the refresh app (`nix run …#refresh`, `<cli>-refresh`), with or without `--harness` (or any argparse prefix of it, `--h` … `--harnes`). Also asks before `<cli> actor push` (push-check, then a push to the operator's Apify account) and the reserved `<cli> actor publish`, reached the same ways (`actor push-check` and `actor gen-schemas` pass), and before `apify push` and `apify actor(s) push` / `build`. |
| `PreToolUse(Write\|Edit\|MultiEdit\|NotebookEdit)` hook | Blocks a write under `$<data_env>` or `$<state_env>` (only the CLI writes there), any `*.jsonl` inside the project, and a tool input with no path. **From the profile-author** (`agent_type`), it allows only an `Edit` of an existing `actors/<slug>.toml`, and only when its parsed TOML changes nothing but `[map]`, `[map.drop]` and `[input.aliases]`. It blocks a Write, MultiEdit or NotebookEdit, a lock or any other path, an edit it cannot apply, and one that breaks the TOML. Main-session edits keep the rules above only. |
| `SubagentStart(profile-author)` hook | Snapshots every `actors/*.toml` with that scope removed, as type-exact canonical JSON plus SHA-256, to `${TMPDIR:-/tmp}/apify-harness-<uid>/<agent_id>.json`. That is outside the repo, and only in a real directory owned by this user with mode 0700; a symlink or a foreign directory gets no snapshot. It never blocks. |
| `PreToolUse(mcp__.*\|.*__.*)` hook | On an MCP server whose name contains `apify`, it blocks `call-actor`, `call-actor-mcp-tool` and `send-server-actor-request`, which start paid Actor work outside the caps and the ledger. It also blocks `get-dataset-items` and `get-key-value-store-record`, which pull stored rows or records into context. On a **known Apify server**, it also blocks **every dedicated Actor tool**: any tool name with `--`, the server's `{username}--{actor}` form, `apify--web-fetch` and `apify--web-search` included. The known servers are `apify`, `claude_ai_apify` and `plugin_apify_apify`, plus any colon-separated names in env `APIFY_HARNESS_MCP_SERVERS`. They match in both name forms (`mcp__<server>__<tool>` and `<server>__<tool>`), and so `mcp__apify-docs__search--docs` passes. Names compare case-insensitively. Recon stays open: `search-actors`, `fetch-actor-details`, `get-dataset-schema`, `search-apify-docs`, `fetch-apify-docs`, `get-actor-run`. |
| `SubagentStop(profile-author)` hook | **First** compares `actors/*.toml` with the start snapshot. An out-of-scope key changed, a profile created or deleted, or a missing snapshot goes back to the agent **once**, naming the files and keys to revert. On the retry the agent may stop, and the operator gets a one-line notice naming them, which says the answer was **not** validated (review `git diff actors/`). **Then** it pipes the agent's final message through `<cli> validate profile_review.v1 -` (falling back to `nix-apify`). An invalid answer goes back to the agent **once**, with the validator's errors. |
| Agent | `profile-author` (Read, Grep, Glob, Edit; no Bash or Write) completes one draft profile from its lock's output fields and the record contract, using only the core's transforms. It edits only `actors/<slug>.toml` (`[map]`, `[map.drop]` and any missing `[input.aliases]`), never the lock, `records/` or `harness.toml`. It returns one `profile_review.v1` describing the map it wrote, with the verdict `ready` or `needs-operator`. |
| Skills | `add-actor` (`profile add` → set `record` and `[cost]` → profile-author writes `[map]` → `profile validate` → offline `plan`), `refresh` (plan offline, then `nix run .#refresh` or `<cli> refresh`; the exit codes 0–7; counts and paths, never rows), `drift` (`profile check`, reading the changed fields, re-locking to a build number). |

## When the gates fire, and when they fail closed

| State | Every gate |
|---|---|
| **No `harness.toml`** at the project root (`$CLAUDE_PROJECT_DIR`, else cwd) | **passes** silently. `hooks/run` exits 0 before it starts Python, so the plugin is free in every other project. |
| `harness.toml` present and valid | enforces the rules above |
| `harness.toml` present but unreadable, bad TOML, no `[consumer]`, `cli` / `env_prefix` / `data_env` / `state_env` missing or malformed, or `token_env` malformed (a missing one defaults to `APIFY_TOKEN`) | **blocks** (exit 2). On MCP, this covers every tool on an Apify server, the recon tools included. Other MCP servers pass. |
| harness present, `python3` missing or older than 3.11 | **blocks** (exit 2): a hook that merely errors would let the call through |
| a guard error inside a harness project | blocks (the SubagentStop gate instead lets the agent stop, with a note) |
| `$<data_env>` / `$<state_env>` unset in the hook's env | that root's write check is skipped; the `*.jsonl` rule still applies |
| `APIFY_HARNESS_FILE` set (a test override: the harness's full path) | that file is used; a missing one blocks, so a typo cannot disable the gates |

- **Blocks are checked before asks.** A command line holding both a blocked and an asked command
  blocks.
- **The SubagentStop gate never traps the agent.**
  - Exit 0 from the validator allows the stop.
  - **Version skew** allows the stop with a one-line notice that the answer was **not** checked.
    Skew means a core with `validate` but without the contract (exit 1, `error: unknown contract:
    profile_review.v1`), or a core older than the `validate` verb (argparse `invalid choice:
    'validate'`).
  - Anything else blocks once. The retry (`stop_hook_active`) lets the agent stop. The operator then
    gets a one-line systemMessage, since stderr on exit 0 reaches no one. It says the answer is still
    not valid and not to act on it, plus up to 300 characters of the validator's errors.
  - The same one-retry rule, with the same kind of operator notice, covers the edit-scope check, which
    runs first. When the gate lets the
    agent stop, it deletes that agent's snapshot.
- The gate strips one surrounding code fence before validating, because the core rejects one. The
  agent is told to reply with the bare object anyway.

## Requirements

- **Python 3.11+** on `PATH` as `python3` (`tomllib`). It is needed only in a project with a
  harness, where its absence fails closed.
- **A nix-apify consumer**: a `harness.toml` at the project root, `actors/` profiles, `records/`
  contracts, and the consumer CLI (`<cli>`) or `nix-apify` on `PATH` for the agent gate. Nix
  itself is not required. The hooks also recognise the consumer flake's `nix run .#<cli>` and
  `nix run .#refresh`.
- The core's `validate` verb with the `profile_review.v1` contract, for the agent gate to enforce
  anything (see Known gaps).

## Claude Code and Grok Build

| | Claude Code | Grok Build |
|---|---|---|
| MCP tool names | `mcp__<server>__<tool>` | `<server>__<tool>` |
| How the guard reads them | strip `mcp__`, then split once from the right on `__`, so the matcher `mcp__.*\|.*__.*` covers both | same |
| Hooks | plugin hooks run once the plugin is enabled | reads Claude-format hooks (exit 2 = deny); project hooks need `/hooks-trust` |

The Grok Build column comes from the **vendor's docs** (docs.grok.com/build, read 2026-12-11). It
has **not been run**. That includes whether it names this plugin's agent `apify-harness:profile-author`,
the name the SubagentStop matcher expects.

## Known gaps

- **MCP resource reads are not gated.** The Apify MCP server serves any `https://api.apify.com/v2/…`
  GET as a resource (`resources/read`), dataset items included. That is not a tool call, so no
  `PreToolUse` hook sees it.
- **The Bash gate reads text.** Measured by probe (1.0.1), these still **pass** (they slip):
  - a script file (`python3 fetch_runs.py` that calls the API), and aliases or functions;
  - a **heredoc** body (`python3 <<'EOF'` with the call on the next line): each line is its own
    segment;
  - a host in a variable (`B=https://api.apify.com; curl "$B/…"`), or one built from pieces
    (`'https://api.' + 'apify.com'` inside `python3 -c`);
  - a client and host split across a pipe (`echo api.apify.com | xargs curl`);
  - an interpreter it does not list (`lua -e …`);
  - code that reads the token indirectly: by a variable name (`os.environ.get(k)`), through
    `os.environ.__getitem__(…)`, by destructuring (`const { X } = process.env`), or by dumping the
    whole environment (`print(dict(os.environ))`). `${!X}` and `env | grep X` also pass;
  - a `nix run …#<cli>` line with a quoted `;` before the verb;
  - code run by configuration the hook cannot see: a pager or diff driver set in git config or the
    environment beforehand, or an alias defined earlier.
  - git hooks (`.git/hooks/*`, `core.hooksPath`) that an allowlisted `git commit` or `git checkout`
    runs. That needs a hook file written beforehand.
- **It still errs toward caution** (measured). These **block or ask** although they are harmless:
  - any command not on the exempt list that names a client or interpreter next to the host:
    `ls python api.apify.com`, `man curl # api.apify.com`, `xh --help api.apify.com`;
  - a git subcommand outside the allowlist, even a harmless one (`git config --get x # curl
    api.apify.com`, `git fetch origin # curl api.apify.com`, `git grep 'curl api.apify.com'`);
  - an exempt command with a command substitution (`git commit -m "$(cat msg) curl api.apify.com"`);
  - the Apify CLI rules match any word, so `git commit -m "apify call is blocked"` blocks;
  - `echo widgets run` asks.
- **Write checks paths, not content.** Rows pasted into a `.json` or `.md` in the repo pass. A
  shell write (`cat >`, `tee`, `mv`, `cp`) into the data root or a `.jsonl` is a Bash command, and
  the write rule does not see it.
- **An older core leaves the agent unchecked.** A consumer pinned to a core without
  `validate profile_review.v1` gets the one-line notice, and the profile-author's answer is not
  checked.

Tests: `bash plugins/apify-harness/tests/run.sh` (stdlib, a synthetic widgets consumer, a stub CLI,
no network).
