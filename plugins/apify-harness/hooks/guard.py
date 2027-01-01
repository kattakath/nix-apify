"""Deterministic Claude Code hook gates of the apify-harness PLUGIN, for any project that consumes the
Apify harness core (it declares a harness.toml at its root). Stdlib only; every name a rule uses comes
from that harness.toml. The plugin only gates; the core CLI enforces the caps. One file, one entry per event:

  guard.py bash      PreToolUse(Bash)                         no direct Apify API (HTTP client or interpreter),
                                                              no Apify CLI remote run, no token expansion;
                                                              ask before the paid / money verbs and a push/build
  guard.py write     PreToolUse(Write|Edit|MultiEdit|NotebookEdit)  no hand-written data/state, no .jsonl in the repo,
                                                              and, from the profile-author, only an in-scope Edit
                                                              ([map], [map.drop], [input.aliases]) of an existing
                                                              actors/<slug>.toml
  guard.py mcp       PreToolUse(mcp__.*|.*__.*)               block Apify MCP tools that start paid runs or pull
                                                              rows / records into the conversation
  guard.py substart  SubagentStart(apify-harness:profile-author)  snapshot actors/*.toml minus that scope (never blocks)
  guard.py subagent  SubagentStop(apify-harness:profile-author)  nothing outside that scope changed since the
                                                              snapshot, and the answer validates as profile_review.v1

No harness.toml at the project root: every gate exits 0 silently (nothing to guard). With one, every
policy gate FAILS CLOSED: an unreadable harness, unreadable input or an internal error blocks (exit 2) with
a reason, because a hook that throws and exits non-2 lets the call through. The subagent gate never traps
the agent: after its one retry (stop_hook_active) it lets it stop.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# The ONE segmenter, shellseg.py, ships byte-identical in both harness plugins, vendored from
# kattakath/plugin-lib (nix-apify's `plugin-lib-parity` check). Imported from this file's own directory; if it is missing the
# guard FAILS CLOSED (exit 2), because a guard that crashes with exit 1 lets the tool call through.
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import shellseg
except ImportError as _e:  # pragma: no cover - a broken install
    sys.stderr.write(f"{__name__}: hooks/shellseg.py missing ({_e}); failing closed\n")
    raise SystemExit(2)
from typing import NoReturn

try:
    import tomllib
except ImportError:  # Python < 3.11: block only where a harness exists (main)
    tomllib = None

NAME = r"[A-Z][A-Z0-9_]*"
CLI = r"[a-z][a-z0-9-]*"
CONSUMER_KEYS = ("cli", "env_prefix", "data_env", "state_env")  # required by harness.v1
DEFAULT_TOKEN_ENV = "APIFY_TOKEN"
CONTRACT = "profile_review.v1"
# Apify MCP tools (names compared lower-case). These start paid Actor work outside the caps and the ledger; so
# does EVERY tool named `{username}--{actor-name}`: each Actor selected on the Apify MCP server becomes a
# dedicated tool of that name (Apify docs, platform/agents/mcp), `apify--web-fetch` / `apify--web-search` included.
MCP_PAID = frozenset({"call-actor", "call-actor-mcp-tool", "send-server-actor-request"})
# These pull stored rows or records into the conversation (the CLI's `fetch` keeps them out of context).
MCP_ROWS = frozenset({"get-dataset-items", "get-key-value-store-record"})
# The `{username}--{actor}` rule applies only on these servers (lower-case): Apify's own MCP server under the
# names Claude Code and its plugin give it. More: env APIFY_HARNESS_MCP_SERVERS, colon-separated.
MCP_APIFY_SERVERS = frozenset({"apify", "claude_ai_apify", "plugin_apify_apify"})


def apify_servers() -> frozenset[str]:
    extra = os.environ.get("APIFY_HARNESS_MCP_SERVERS", "")
    return MCP_APIFY_SERVERS | {s.strip().lower() for s in extra.split(":") if s.strip()}


class HarnessError(Exception):
    """harness.toml exists but cannot be trusted: policy gates block on it."""


def block(reason: str) -> NoReturn:
    print(reason, file=sys.stderr)
    raise SystemExit(2)


def ask(reason: str) -> NoReturn:
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "ask",
            "permissionDecisionReason": reason,
        }
    }
    print(json.dumps(out))
    raise SystemExit(0)


def allow_with(message: str) -> NoReturn:
    """Exit 0 with one line for the operator (never traps the agent)."""
    print(json.dumps({"systemMessage": " ".join(message.split())}))
    raise SystemExit(0)


def project_dir() -> Path:
    """The consumer project (Claude Code sets CLAUDE_PROJECT_DIR for plugin hooks too); never the plugin."""
    return Path(os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()


def harness_file() -> Path | None:
    """The harness to obey, or None (no harness: pass through). APIFY_HARNESS_FILE, when set, is used even
    if it names a missing file (that then blocks: a typo must never silently disable the gates)."""
    if override := os.environ.get("APIFY_HARNESS_FILE"):
        return Path(override).expanduser()
    p = project_dir() / "harness.toml"
    return p if p.exists() else None


def consumer(p: Path) -> dict:
    """[consumer] of harness.toml, with exactly the keys the guard reads checked against harness.v1's patterns
    (token_env filled with its default). Anything unreadable, missing or malformed raises HarnessError."""
    if tomllib is None:
        raise HarnessError("python3 is older than 3.11 (no tomllib), so harness.toml cannot be read")
    try:
        doc = tomllib.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise HarnessError(f"cannot read {p} ({type(e).__name__}: {e})") from None
    c = doc.get("consumer")
    if not isinstance(c, dict):
        raise HarnessError(f"{p}: `[consumer]` is missing")
    c = {**c}
    c.setdefault("token_env", DEFAULT_TOKEN_ENV)
    for k in (*CONSUMER_KEYS, "token_env"):
        v = c.get(k)
        if not isinstance(v, str) or not re.fullmatch(CLI if k == "cli" else NAME, v):
            raise HarnessError(f"{p}: consumer.{k} is missing or malformed")
    return c


def harness_or_block() -> dict | None:
    """The consumer table for a policy gate: None without a harness, block on a broken one."""
    p = harness_file()
    if p is None:
        return None
    try:
        return consumer(p)
    except HarnessError as e:
        block(f"blocked: apify-harness cannot trust this project's harness.toml: {e}; failing closed")


# ── Bash ─────────────────────────────────────────────────────────────────────────────────────

# Segment breaks: list and pipe operators and newlines. A bare `&` (backgrounding) breaks too, wherever it
# sits (`echo x&python3 …`), but not inside a redirection (`>&2`, `&>`). Quoted spans are masked first
# (segment_span), so `-d 'a=1&b=2'` stays one segment. `$(`, `(` and backticks never break: a command
# substitution inside the curl call must not cut the client off from the host.
SEGMENT_BREAK = shellseg.COMMAND_BREAK  # list/pipeline operators; see shellseg.py for why not NESTED
# A client in command position (start, whitespace, a path, `(` or a backtick) and followed by whitespace, so
# the scheme in `echo https://api.apify.com` is not the httpie client `https`.
# A quote counts too, so `bash -c "curl …"` is seen.
# Also after `!` (a git alias `'!curl …'`) and `=`.
# A separator counts too: inside a quoted value (`LESSOPEN='|curl …'`) it does not break the segment.
HTTP_CLIENT = re.compile(r"(?:^|[\s/(`'\"!=|;&])(?:curl|wget|https?|xh)(?=\s|$)")
APIFY_API = re.compile(r"api\.apify\.com", re.I)
# An interpreter word (optionally with a path, or as a flake attribute `#python3`) ANYWHERE in a segment: code
# it runs (`-c`, `-e`, `eval`, `-r`) can call the API, behind any wrapper (`xargs`, `find -exec`, `sudo -u x`,
# `then`, `bash -lc`, `uv run --with …`). Enumerating command positions re-opens bypasses, so the rule is
# inverted: what is exempt is a segment whose OWN command never executes its arguments (exempt_segment).
INTERP_NAMES = r"(?:python[\d.]*|node(?:js)?|deno|bun|ruby|perl|php)"
# Also after `!` (a git alias `'!python3 …'`) and `=` (`X=python3`).
INTERPRETER = re.compile(rf"(?<![^\s;&|(`'\"#!=])(?:[^\s;&|(`'\"#!=]*/)?{INTERP_NAMES}(?=[\s'\")`]|$)")
# Commands that only print, search or record their arguments, never run them (with the exceptions below).
NON_EXECUTING = frozenset({"git", "echo", "printf", "grep", "egrep", "fgrep", "rg", "ag", "cat", "less", "head",
                           "tail", "jq", "gh"})  # fmt: skip
# git is exempt only for these subcommands, which read or record and never run code from their arguments.
# Not `grep`: it runs a pager from `-O` / `--open-files-in-pager`, also abbreviated (`--open=`) or combined (`-nO…`).
GIT_SAFE = frozenset({"commit", "log", "show", "status", "add", "diff", "branch", "tag", "blame", "rev-parse",
                      "ls-files", "restore", "switch", "checkout", "stash", "rm", "mv", "shortlog", "describe",
                      "reflog"})  # fmt: skip
# Even then, not with an option that runs a program: an external diff or a textconv filter.
GIT_EXEC_OPTION = re.compile(r"--ext-diff|--textconv")
# gh subcommands that run code or make arbitrary HTTP calls; `gh api` is an HTTP client (GH_API).
GH_UNSAFE = frozenset({"api", "alias", "extension", "ext"})
GH_API = re.compile(r"(?:^|[\s/(`'\"!=])gh\s+api(?=\s|$)")
# Env assignments that make git or a pager run a command.
EXEC_ENV = frozenset({"PAGER", "GIT_PAGER", "GIT_EXTERNAL_DIFF", "GIT_SSH_COMMAND", "GIT_EDITOR",
                      "GIT_CONFIG_PARAMETERS", "LESSOPEN", "LESSCLOSE", "EDITOR", "VISUAL"})  # fmt: skip
# One leading `NAME=value` assignment, the value quoted (spaces allowed) or bare.
LEADING_ASSIGNMENT = re.compile(r"""\s*([A-Za-z_]\w*)=(?:'[^']*'|"(?:\\.|[^"\\])*"|[^\s'"]*)+(?=\s|$)""")


def exempt_segment(seg: str, token_rule: bool = False) -> bool:
    """True when the segment's own command, the first word after its leading env assignments, never executes
    its arguments: one of NON_EXECUTING, with no command substitution anywhere, no assignment that makes git
    or a pager run code, and none of the per-command exceptions:
    - git: only a GIT_SAFE subcommand, with no global `-c` / `--config-env` / `--exec-path` and no
      GIT_EXEC_OPTION (`--ext-diff`, `--textconv`);
    - gh: not `api`, `alias` or `extension`;
    - rg: not `--pre` / `--pre-glob`;
    - jq: never for the token rule (`env.X` / `$ENV.X` reads the token)."""
    if re.search(r"\$\(|`|<\(|>\(", seg):
        return False
    pos = 0
    while m := LEADING_ASSIGNMENT.match(seg, pos):
        name = m.group(1)
        if name in EXEC_ENV or name.startswith("GIT_"):
            return False
        pos = m.end()
    words = seg[pos:].split()
    if not words:
        return False
    cmd = words[0].rsplit("/", 1)[-1]
    if cmd not in NON_EXECUTING:
        return False
    rest = words[1:]
    if cmd == "jq":
        return not token_rule
    if cmd == "rg":
        return not any(w.startswith("--pre") for w in rest)
    if cmd == "gh":
        sub = next((w for w in rest if not w.startswith("-")), None)
        return sub not in GH_UNSAFE
    if cmd != "git":
        return True
    sub = None
    while rest:
        w = rest.pop(0)
        if w == "-c" or w.startswith(("-c", "--config-env", "--exec-path")):
            return False
        if w in ("-C", "--git-dir", "--work-tree", "--namespace"):
            rest = rest[1:]
            continue
        if w.startswith("-"):
            continue
        sub = w
        break
    if sub not in GIT_SAFE:
        return False
    return not any(GIT_EXEC_OPTION.match(w) for w in rest)


def token_reads(token: str) -> re.Pattern:
    """Code that READS the env var by name: Python, Node, Ruby, Perl, PHP, Deno, Bun. Naming it (an argument,
    a log line) is not a read."""
    t = re.escape(token)
    q = r"""\s*\\?['"]?""" + t + r"""\\?['"]?\s*"""  # quoted, or escaped-quoted inside a "-c" string
    return re.compile(
        "|".join(
            (
                rf"\benviron\\?['\"]?\s*\)?\s*\[{q}\]",  # os.environ['X'], getattr(os,'environ')['X']
                rf"\benviron\.get\s*\({q}[,)]",          # os.environ.get('X')
                rf"\bgetenv\s*\({q}[,)]",                 # os.getenv('X'), getenv('X')
                rf"\bprocess\.env\??\.{t}(?!\w)",       # process.env.X, process.env?.X
                rf"\bprocess\.env\s*\[{q}\]",            # process.env['X']
                rf"\bENV\s*\[{q}\]",                      # ENV['X'] (Ruby)
                rf"\$ENV\s*\{{{q}\}}",                    # $ENV{X} (Perl)
                rf"\bDeno\.env\.get\s*\({q}\)",          # Deno.env.get('X')
                rf"\bBun\.env\.{t}(?!\w)",                # Bun.env.X
                rf"(?<![\w.])\$?(?:ENV|env)\.{t}(?!\w)",     # jq: env.X, $ENV.X
            )
        )
    )


def normalised(cmd: str) -> str:
    """A second view of `cmd` for matching: `${IFS}` / `$IFS` read as a space, a backslash before a letter
    dropped (`\\curl`), and a quoted single word unquoted (`"curl"`, `'apify'`). Rules run on BOTH views, so
    this can only make a check stricter."""
    s = re.sub(r"\$\{IFS\}|\$IFS(?![A-Za-z0-9_])", " ", cmd)
    s = re.sub(r"\\(?=[A-Za-z])", "", s)
    return re.sub(r"(['\"])([\w./-]+)\1", r"\2", s)
# The command position of a program name: start, a separator, a path, an opening paren / backtick, or a
# quote (`sh -c 'apify call …'`, `nix-shell --run "widgets run …"`).
AT = r"(?:^|(?<=[\s;&|(`/'\"]))"


def segment_span(cmd: str, at: int) -> tuple[int, int]:
    return shellseg.segment_span(cmd, at, SEGMENT_BREAK)


def segment(cmd: str, at: int) -> str:
    """The segment of `cmd` holding position `at` (shellseg.py: breaks found on the quote-masked text, escape-
    aware, the slice taken from the real one). Text-only otherwise: what a script, alias, function, variable or
    xargs runs is invisible here."""
    return shellseg.segment(cmd, at, SEGMENT_BREAK)


def cli_call(cli: str) -> str:
    """The CLI however it is reached: `<cli>` / `nix-apify` / `python3 -m nix_apify[.cli]` / its script /
    `nix run <flake>#<cli> --`, then an optional `--harness FILE` (or an argparse prefix of it)."""
    q = re.escape(cli)
    # Any interpreter name (python, python3, python3.12), running the core as a module or as its script.
    core = r"python[\d.]*\s+(?:-[A-Za-z]+\s+)*(?:-m\s+nix_apify(?:\.cli|\.__main__)?(?![\w.])|\S*nix_apify/(?:cli|__main__)\.py)"
    direct = rf"{AT}(?:{q}|nix-apify|{core})"
    # `--` is optional: `nix run` forwards the positional arguments after the installable to the program. The
    # installable may be quoted (`".#widgets"`), so a closing quote may follow the name.
    app = rf"\bnix\s+run\b[^;&|\n]*?#(?:(?:apps|packages)\.[\w-]+\.)?{q}(?![\w-])[\"']?(?:[^;&|\n]*?\s--)?"
    # --harness, or any prefix argparse accepts for it (`--h`, `--harn`, …), and a value that may be quoted.
    harness = r"""(?:\s+--h(?:a(?:r(?:n(?:e(?:ss?)?)?)?)?)?(?:=|\s+)(?:"[^"]*"|'[^']*'|\S+))?"""
    return rf"(?:{direct}|{app}){harness}"


def money_verb(cmd: str, cli: str) -> re.Match | None:
    """The CLI (cli_call), then `run`, `refresh` or `ledger resolve`."""
    return re.search(rf"{cli_call(cli)}\s+(run|refresh|ledger\s+resolve)(?![\w-])", cmd)


# `--no-filter` or an argparse prefix of it down to `--no-f`, bare or with `=value`.
NO_FILTER = re.compile(r"(?:^|\s)--no-f(?:i(?:l(?:t(?:e(?:r)?)?)?)?)?(?=[\s=]|$)")


def normalize_no_filter(cmd: str, cli: str) -> bool:
    """`<cli> normalize … --no-filter`: the flag anywhere after `normalize` in the SAME segment."""
    for m in re.finditer(rf"{cli_call(cli)}\s+normalize(?![\w-])", cmd):
        end = segment_span(cmd, m.end())[1] if m.end() < len(cmd) else len(cmd)
        if NO_FILTER.search(cmd[m.end() : end]):
            return True
    return False


def refresh_app(cmd: str, cli: str) -> re.Match | None:
    """`nix run <flake>#refresh` (also `#apps.<sys>.refresh`, `#packages.<sys>.refresh`; not `#refresh-x`),
    or the consumer's binary `<cli>-refresh` (also as a flake attribute)."""
    app = r"\bnix\s+run\b[^;&|\n]*?#(?:(?:apps|packages)\.[\w-]+\.)?refresh(?![\w-])"
    binary = rf"(?:^|(?<=[\s;&|(`/#'\"])){re.escape(cli)}-refresh(?![\w-])"
    return re.search(rf"{app}|{binary}", cmd)


def bash(event: dict) -> None:
    c = harness_or_block()
    if c is None:
        raise SystemExit(0)
    # A backslash-newline is one shell line: fold it first, so a continuation cannot split a rule's match.
    raw = re.sub(r"\\\r?\n", " ", event["tool_input"]["command"])
    views = [raw] + [v for v in (normalised(raw),) if v != raw]
    # Every block is checked (on every view) before any ask: a line holding both blocks.
    for cmd in views:
        bash_blocks(cmd, c["cli"], c["token_env"])
    for cmd in views:
        bash_asks(cmd, c["cli"])
    raise SystemExit(0)


def bash_blocks(cmd: str, cli: str, token: str) -> None:
    for m in APIFY_API.finditer(cmd):
        seg = segment(cmd, m.start())
        if (HTTP_CLIENT.search(seg) or INTERPRETER.search(seg) or GH_API.search(seg)) and not exempt_segment(seg):
            block(
                "blocked: direct HTTP to the Apify API (api.apify.com), by an HTTP client or an interpreter. Every "
                f"paid call goes through `{cli}`, which plans it, caps its spend and records it in the ledger."
            )
    if re.search(rf"{AT}apify\s+(?:(?:actors?\s+)?(?:call|start)|tasks?\s+run)(?![\w-])", cmd):
        block(
            "blocked: `apify call`, `apify actors start` and `apify task run` run an Actor remotely, outside the "
            f"budget caps and the ledger. Plan it with `{cli} plan`, then `{cli} run` (which asks the operator)."
        )
    # Expanded by the shell, printed by printenv, or READ by code. Merely naming it passes.
    reads = any(not exempt_segment(segment(cmd, r.start()), token_rule=True) for r in token_reads(token).finditer(cmd))
    if (
        reads
        or re.search(rf"\$\{{?{token}(?![A-Za-z0-9_])", cmd)
        or re.search(rf"\bprintenv\b[^;&|\n]*?(?<![\w$]){token}(?![A-Za-z0-9_])", cmd)
    ):
        block(
            f"blocked: the command expands or reads ${token}. Only `{cli}` reads it, from its environment; never "
            "echo, log, read it in a script or pass it on a command line."
        )


def bash_asks(cmd: str, cli: str) -> None:
    # `actor push` (push-check, then a push to the operator's account) and the reserved `actor publish`.
    # `(?![\w-])` keeps `push-check` (and `publisher`) out.
    if m := re.search(rf"{cli_call(cli)}\s+actor\s+(push|publish)(?![\w-])", cmd):
        ask(
            f"`{cli} actor {m.group(1)}` pushes an Actor build to the operator's Apify account (`push-check` runs "
            "first). Approve only if the operator asked for exactly this."
        )
    if normalize_no_filter(cmd, cli):
        ask(
            f"`{cli} normalize --no-filter` skips this consumer's record filter and require_any, and writes "
            "UNFILTERED records (records-unfiltered/). Approve only if the operator asked for exactly this."
        )
    if m := money_verb(cmd, cli):
        verb = " ".join(m.group(1).split())
        what = (
            "settles money in the ledger (`ledger resolve`)"
            if verb == "ledger resolve"
            else f"starts a PAID Apify run (`{verb}`) within this project's budget caps"
        )
        ask(f"This {what}. Approve only if the operator asked for exactly this.")
    if refresh_app(cmd, cli):
        ask(
            f"This runs the refresh app, which calls `{cli} refresh` itself: a PAID Apify run within this "
            "project's budget caps. Approve only if the operator asked for THIS refresh."
        )
    if re.search(rf"{AT}apify\s+(?:actors?\s+)?(?:push|build)(?![\w-])", cmd):
        ask(
            "`apify push` / `apify actors build` uploads or builds an Actor on the operator's Apify account (it "
            "can cost money and changes what runs). Approve only if the operator asked for it."
        )


# ── Write / Edit ─────────────────────────────────────────────────────────────────────────────


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def write(event: dict) -> None:
    c = harness_or_block()
    if c is None:
        raise SystemExit(0)
    ti = event["tool_input"]
    raw = ti.get("file_path") or ti.get("notebook_path")
    if not raw:
        block("blocked: no file path in the tool input; failing closed")
    path = Path(raw).expanduser()
    repo = project_dir()
    path = (path if path.is_absolute() else repo / path).resolve()
    if event.get("agent_type") in AUTHOR_TYPES:  # a main-session edit (no agent_type) keeps only the rules below
        author_scope(event, path, repo)
    cli = c["cli"]
    for key, what in (("data_env", "data root"), ("state_env", "state root")):
        env = c[key]
        root = os.environ.get(env)  # unset: this root is unknown here, so its check is skipped
        if root and _inside(path, Path(root).expanduser().resolve()):
            block(
                f"blocked: {path} is under the {what} (${env}). Only `{cli}` writes there: append-only, "
                "schema-validated, never by hand."
            )
    if _inside(path, repo) and path.name.lower().endswith(".jsonl"):
        block(
            f"blocked: {path.relative_to(repo)} is a .jsonl data file inside the repo. No data in this repo: "
            f"`{cli}` writes data under ${c['data_env']}."
        )
    raise SystemExit(0)


# ── profile-author edit scope ────────────────────────────────────────────────────────────────
# The agent may change only `map` (with `[map.drop]`) and `input.aliases` of one existing actors/<slug>.toml.
# Everything else must stay equal as PARSED TOML. Plugin subagents ignore frontmatter `hooks`, so this lives
# here: per tool call (PreToolUse carries agent_type), and as a whole-tree check from SubagentStart to Stop.

AUTHOR_TYPES = frozenset({"apify-harness:profile-author", "profile-author"})
PROFILE_NAME = re.compile(r"[a-z0-9-]+\.toml")
SCOPE = "[map], [map.drop] and [input.aliases]"


def out_of_scope(doc: dict) -> dict:
    """`doc` minus the author's scope. An `[input]` left empty by removing `aliases` is dropped too, so adding
    a first `[input.aliases]` is not read as a change to `input`."""
    d = {k: v for k, v in doc.items() if k != "map"}
    if isinstance(d.get("input"), dict):
        rest = {k: v for k, v in d["input"].items() if k != "aliases"}
        if rest:
            d["input"] = rest
        else:
            del d["input"]
    return d


def _tagged(v: object) -> dict:
    """A TOML date/time as a TAGGED value, so `1979-05-27` never equals the string "1979-05-27"."""
    iso = getattr(v, "isoformat", None)
    if iso is None:
        raise TypeError(f"unexpected TOML value type {type(v).__name__}")
    return {"__toml_dt__": iso(), "t": type(v).__name__}


def canonical(doc: dict) -> str:
    """The out-of-scope content as one string. Type-exact: JSON keeps true / 1 / 1.0 apart (Python's
    `True == 1 == 1.0` does not), and dates are tagged."""
    return json.dumps(out_of_scope(doc), sort_keys=True, default=_tagged, separators=(",", ":"))


def _same(a: object, b: object) -> bool:
    """Type-strict equality on JSON-loaded values: compare their canonical JSON, never `==`."""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def changed_keys(before: dict, after: dict) -> list[str]:
    """Dotted names of the out-of-scope keys that differ (type-strict): top level, or one table deep
    (`input.defaults`, `cost.cap_usd_per_run`). Never empty for two documents that differ."""
    out = []
    for k in sorted(set(before) | set(after)):
        a, b = before.get(k), after.get(k)
        if _same(a, b) and (k in before) == (k in after):
            continue
        if isinstance(a, dict) and isinstance(b, dict):
            sub = [f"{k}.{s}" for s in sorted(set(a) | set(b))
                   if not _same(a.get(s), b.get(s)) or (s in a) != (s in b)]  # fmt: skip
            out += sub or [k]
        else:
            out.append(k)
    return out or ["the file"]


def author_scope(event: dict, path: Path, repo: Path) -> None:
    """PreToolUse for the profile-author: block anything but an in-scope Edit of an existing profile."""
    assert tomllib is not None  # harness_or_block already refused a python without it
    tool = str(event.get("tool_name") or "")
    actors = repo / "actors"
    if path.parent != actors or not PROFILE_NAME.fullmatch(path.name):
        block(
            f"blocked: the profile-author may edit only an existing actors/<slug>.toml ({SCOPE}); {path} is not one."
        )
    if not path.is_file():
        block(f"blocked: actors/{path.name} does not exist; the profile-author edits a draft, it never creates one.")
    if tool != "Edit":
        block(
            f"blocked: the profile-author may not use {tool or 'this tool'} on a profile: only an Edit of {SCOPE} "
            "is in scope (a whole-file replace cannot be scoped)."
        )
    ti = event["tool_input"]
    old, new = ti.get("old_string"), ti.get("new_string")
    current = path.read_text(encoding="utf-8")
    if not isinstance(old, str) or not isinstance(new, str) or not old:
        block("blocked: cannot evaluate this Edit (old_string/new_string missing or empty); failing closed")
    n = current.count(old)
    if n == 0 or (n > 1 and not ti.get("replace_all")):
        block(
            f"blocked: cannot evaluate this Edit: old_string occurs {n} time(s) in actors/{path.name} "
            "(it must occur once, or set replace_all); failing closed"
        )
    after = current.replace(old, new) if ti.get("replace_all") else current.replace(old, new, 1)
    try:
        b, a = tomllib.loads(current), tomllib.loads(after)
    except tomllib.TOMLDecodeError as e:
        block(f"blocked: actors/{path.name} would not parse as TOML after this Edit ({e}); failing closed")
    before_c, after_c = canonical(b), canonical(a)
    if before_c != after_c:  # the decision is the string compare; changed_keys only names what moved
        keys = changed_keys(json.loads(before_c), json.loads(after_c))
        block(
            f"blocked: this Edit changes actors/{path.name} outside the profile-author's scope: "
            f"{', '.join(keys)}. Only {SCOPE} are yours; the caller and the operator own the rest."
        )


def snapshot_file(agent_id: object) -> Path:
    """The SubagentStart snapshot for one agent, OUTSIDE the repo: ${TMPDIR:-/tmp}/apify-harness-<uid>/<id>.json."""
    sid = re.sub(r"[^A-Za-z0-9_-]", "_", str(agent_id or ""))[:128]
    if not sid.strip("_"):
        raise ValueError("the event has no usable agent_id")
    return snapshot_root() / f"{sid}.json"


def snapshot_root() -> Path:
    return Path(os.environ.get("TMPDIR") or "/tmp") / f"apify-harness-{os.getuid()}"


def trusted_root(create: bool) -> Path:
    """The snapshot directory, only when it is a REAL directory (lstat: not a symlink) owned by this user, mode
    0700. Anything else raises: a planted symlink or another user's dir must never hold (or redirect) the
    snapshot."""
    import stat

    root = snapshot_root()
    if create:
        try:
            root.mkdir(mode=0o700, parents=False)
        except FileExistsError:
            pass
        except FileNotFoundError:
            root.parent.mkdir(parents=True, exist_ok=True)
            root.mkdir(mode=0o700)
    st = os.lstat(root)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError(f"{root} is not a directory owned by this user (a symlink?); refusing it")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(root, 0o700)
    return root


def profiles_now(repo: Path) -> dict:
    """{actors/<name>: {"sha256", "doc"}} for every actors/*.toml, scope removed. An unparseable file is
    recorded by its raw bytes, so any change to it still shows."""
    import hashlib

    assert tomllib is not None  # the callers catch this: a python without tomllib
    out = {}
    for p in sorted((repo / "actors").glob("*.toml")):
        raw = p.read_bytes()
        try:
            doc = json.loads(canonical(tomllib.loads(raw.decode("utf-8"))))
            text = json.dumps(doc, sort_keys=True, separators=(",", ":"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            doc, text = None, "raw:" + hashlib.sha256(raw).hexdigest()
        out[f"actors/{p.name}"] = {"sha256": hashlib.sha256(text.encode()).hexdigest(), "doc": doc}
    return out


def substart(event: dict) -> None:
    """SubagentStart(apify-harness:profile-author): snapshot the out-of-scope content. Never blocks."""
    if harness_file() is None:
        raise SystemExit(0)
    try:
        f = snapshot_file(event.get("agent_id"))
        trusted_root(create=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(profiles_now(project_dir()), sort_keys=True), encoding="utf-8")
        tmp.replace(f)
    except Exception as e:  # noqa: BLE001 - the stop gate then blocks once for the missing snapshot
        print(f"apify-harness: could not snapshot the profiles ({type(e).__name__}: {e})", file=sys.stderr)
    raise SystemExit(0)


NO_SNAPSHOT = "there is no SubagentStart snapshot for this profile-author run, so its edits cannot be checked"


def scope_violations(event: dict) -> str | None:
    """None when every actors/*.toml matches the SubagentStart snapshot outside the scope; else WHAT is wrong
    (the files and keys, or NO_SNAPSHOT). The caller words it for the agent (block) or the operator (retry)."""
    try:
        trusted_root(create=False)
        before = json.loads(snapshot_file(event.get("agent_id")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return NO_SNAPSHOT
    now = profiles_now(project_dir())
    problems = [f"{n} is new (the profile-author never creates a profile)" for n in sorted(set(now) - set(before))]
    problems += [f"{n} was deleted" for n in sorted(set(before) - set(now))]
    for n in sorted(set(before) & set(now)):
        if before[n]["sha256"] != now[n]["sha256"]:
            b, a = before[n].get("doc"), now[n].get("doc")
            keys = changed_keys(b, a) if isinstance(b, dict) and isinstance(a, dict) else ["the file"]
            problems.append(f"{n}: {', '.join(keys)}")
    return "the profile-author changed content outside its scope: " + "; ".join(problems) if problems else None


def release(event: dict) -> None:
    """The stop is allowed: drop this agent's snapshot."""
    try:
        trusted_root(create=False)  # never unlink through a planted symlink
        snapshot_file(event.get("agent_id")).unlink()
    except (OSError, ValueError):
        pass


# ── MCP ──────────────────────────────────────────────────────────────────────────────────────


def mcp(event: dict) -> None:
    """Decide by name first: only an Apify server's tools are this gate's business, so a broken harness never
    blocks an unrelated MCP tool. On an Apify server, everything not blocked below (search, details, docs, run
    status, dataset schema) passes."""
    name = str(event.get("tool_name") or "").removeprefix("mcp__")
    if "__" not in name:
        raise SystemExit(0)
    server, tool = name.rsplit("__", 1)
    known = server.lower() in apify_servers()
    if "apify" not in server.lower() and not known:
        raise SystemExit(0)
    c = harness_or_block()
    if c is None:
        raise SystemExit(0)
    low = tool.lower()
    if low in MCP_PAID or low in MCP_ROWS or (known and "--" in low):
        why = (
            "pulls stored rows or records into the conversation. "
            if low in MCP_ROWS
            else "starts paid work outside the budget caps and the ledger. "
            if low in MCP_PAID
            else "is a dedicated Actor tool ({username}--{actor}): it starts paid work outside the budget caps "
            "and the ledger. "
        )
        block(
            f"blocked: the Apify MCP tool `{tool}` {why}Use `{c['cli']}` (plan, then run / fetch) instead; "
            "recon tools (search, details, docs) stay open."
        )
    raise SystemExit(0)


# ── SubagentStop ─────────────────────────────────────────────────────────────────────────────

# Version skew (allow with a notice, never block), for both older cores, measured at nix-apify 5f8bdba:
#   exit 1 + `error: unknown contract: profile_review.v1`  a core with `validate` but not this contract
#   exit 2 + `<prog>: error: argument command: invalid choice: 'validate'`  the pre-validate core (argparse)
# Each is matched as the core's own whole line AND with its exit code: a violation line (exit 2, `/path: …`)
# that quotes the agent's text can never read as skew.
SKEW = (
    (1, re.compile(rf"^error: unknown contract: {re.escape(CONTRACT)}$", re.M)),
    (2, re.compile(r"^\S+: error: argument command: invalid choice: 'validate'", re.M)),
)
# ONE surrounding ```json … ``` (or ``` … ```) fence: the core rejects a fenced object.
FENCE = re.compile(r"\A\s*```(?:json)?[ \t]*\n(.*?)\n?```\s*\Z", re.S)


def _cli(c: dict) -> list[str]:
    for name in (c["cli"], "nix-apify"):
        if shutil.which(name):
            return [name]
    return []


def contract_check(event: dict) -> tuple[str, str]:
    """("ok" | "invalid" | "skew", why): the agent's final message against `<cli> validate profile_review.v1 -`."""
    msg = event.get("last_assistant_message")
    if not isinstance(msg, str) or not msg.strip():
        return "invalid", f"Your final message must be exactly one JSON object valid against {CONTRACT}."
    p = harness_file()
    if p is None:  # handled by the caller; kept so this function never runs without a harness
        return "ok", ""
    c = consumer(p)
    cli = _cli(c)
    if not cli:  # invalid, not skew: the one retry still applies, so it cannot trap the agent
        return "invalid", (
            f"blocked: cannot validate the answer against {CONTRACT}: `{c['cli']}` (or `nix-apify`) is not "
            "on PATH."
        )
    if fenced := FENCE.match(msg):
        msg = fenced.group(1)
    r = subprocess.run([*cli, "validate", CONTRACT, "-"], input=msg, capture_output=True, text=True, timeout=120)
    if r.returncode == 0:
        return "ok", ""
    if any(r.returncode == code and s.search(r.stderr) for code, s in SKEW):
        return "skew", (
            f"apify-harness: this project's core cannot check {CONTRACT} yet (no `validate` verb or contract), "
            "so the profile-author's answer was NOT validated; update the core."
        )
    return "invalid", (
        f"Your output is not a valid {CONTRACT}. Reply again with ONLY the corrected JSON object.\n"
        + (r.stderr or r.stdout)[-1500:]
    )


def subagent(event: dict) -> None:
    """SubagentStop(apify-harness:profile-author): block (exit 2, stderr = the next instruction) until the
    answer validates, once; after the retry (stop_hook_active) let it stop with a note. Skew: allow, say so."""
    if harness_file() is None:
        release(event)  # a snapshot taken while the harness existed must not be left behind
        raise SystemExit(0)
    # First the edit scope (against the SubagentStart snapshot), then the answer's contract.
    try:
        what = scope_violations(event)
    except Exception as e:  # noqa: BLE001 - cannot compare: blocks once like a violation, never traps
        what = f"the scope could not be checked ({type(e).__name__}: {e})"
    if what:
        if event.get("stop_hook_active"):
            # exit 0's stderr reaches nobody: the OPERATOR gets the facts, and the contract check is skipped
            release(event)
            allow_with(
                f"apify-harness: the profile-author stopped on its second try; {what}. Its answer was "
                f"not validated; review `git diff actors/` before acting on it (only {SCOPE} were its to change)."
            )
        block(
            f"blocked: {what}. "
            + (
                "Make sure you changed nothing else, then reply again."
                if what == NO_SNAPSHOT
                else f"Revert exactly those (only {SCOPE} are yours), then reply again with the profile_review.v1 object."
            )
        )
    try:
        verdict, why = contract_check(event)
    except Exception as e:  # noqa: BLE001 - a broken harness, a timeout, an unrunnable CLI: invalid,
        # so it gets its one retry and is never trapped
        verdict, why = "invalid", f"could not validate the answer against {CONTRACT} ({type(e).__name__}: {e})."
    if verdict == "skew":
        release(event)
        allow_with(why)
    if verdict == "invalid":
        if event.get("stop_hook_active"):
            # stderr on exit 0 reaches nobody: the operator gets a one-line notice with the validator's tail
            # (or, with no validator output, why it could not validate), capped at 300 chars
            tail = why.split("\n", 1)[1] if "\n" in why else why
            release(event)
            allow_with(
                f"apify-harness: the profile-author's answer is still not a valid {CONTRACT}; do not act on it as "
                f"a review. {' '.join(tail.split())[-300:]}"
            )
        block(why)
    release(event)
    raise SystemExit(0)


def main() -> None:
    gates = {"bash": bash, "write": write, "mcp": mcp, "subagent": subagent, "substart": substart}
    never_block = ("subagent", "substart")  # SubagentStop never traps; SubagentStart only snapshots
    gate_name = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        gate = gates[gate_name]
        raw = sys.stdin.read()
        try:
            event = json.loads(raw)
        except ValueError:
            if gate_name in never_block:  # never trap: we cannot see stop_hook_active, so let it go
                print(f"apify-harness: unreadable {gate_name} event; ignored", file=sys.stderr)
                raise SystemExit(0) from None
            raise
        if not isinstance(event, dict):
            raise ValueError("the event is not a JSON object")
        gate(event)
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        if gate_name in never_block:
            print(f"apify-harness hook error ({type(e).__name__}: {e}); ignored for {gate_name}", file=sys.stderr)
            raise SystemExit(0) from None
        try:
            unguarded = harness_file() is None  # nothing to guard: an error must not break other projects
        except Exception:  # noqa: BLE001 - cannot even tell whether a harness exists (e.g. cwd deleted):
            unguarded = False  # fail closed; this handler must never exit with anything but 0 or 2
        if unguarded:
            raise SystemExit(0) from None
        block(f"apify-harness hook error ({type(e).__name__}: {e}); failing closed")


if __name__ == "__main__":
    main()
