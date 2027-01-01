"""Hook cases for the apify-harness gates, driven as Claude Code drives them: JSON on stdin, exit code +
stdout/stderr out. Stdlib only, no network. The consumer is synthetic (fixtures/harness.toml, a "widgets"
catalogue) and its CLI is fixtures/stubcli, which reproduces the core's measured `validate` outcomes (see its
docstring).

Every outcome is asserted in full, never by exit code alone: a missing guard.py also exits 2 (CPython's
"can't open file"), and so does the guard's own fail-closed `hook error` path, so a bare `returncode == 2`
would pass for a broken hook."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent
GUARD = PLUGIN / "hooks" / "guard.py"
RUN = PLUGIN / "hooks" / "run"
FIXTURES = HERE / "fixtures"
HARNESS = (FIXTURES / "harness.toml").read_text(encoding="utf-8")
TOKEN = "WIDGETS_APIFY_TOKEN"
AGENT = "apify-harness:profile-author"
# A draft profile as `widgets profile add` leaves it (synthetic): the author may change only [map],
# [map.drop] and [input.aliases].
ACTOR_TOML = """\
actor  = "example/widgets"
build  = "1.0.4"
record = "widget.v1"

[cost]
cap_usd_per_run = 0.50
events = { result = "widget-result" }

[input.defaults]
maxItems = 20

[input.aliases]
query = "searchQuery"

[map]
id = "id"
# TODO: title, url
"""
PROFILE = json.dumps({"schema": "profile_review.v1", "actor": "example~widgets", "verdict": "ok"})


class Hook(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ah-guard-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.proj = self.tmp / "proj"
        self.proj.mkdir()
        (self.proj / "harness.toml").write_text(HARNESS, encoding="utf-8")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "python3").symlink_to(sys.executable)  # the stub's `#!/usr/bin/env python3`
        (self.bin / "widgets").symlink_to(FIXTURES / "stubcli")
        self.data = self.tmp / "data"
        self.state = self.tmp / "state"
        self.actors = self.proj / "actors"
        self.actors.mkdir()
        self.profile = self.actors / "widgets.toml"
        self.profile.write_text(ACTOR_TOML, encoding="utf-8")
        (self.actors / "widgets.lock.json").write_text('{"build_number": "1.0.4"}\n', encoding="utf-8")
        self.snapdir = self.tmp / "t"
        self.snaproot = self.snapdir / f"apify-harness-{os.getuid()}"
        self.env = {
            "PATH": str(self.bin),  # hermetic: a real core on this machine's PATH must not answer
            "HOME": str(self.tmp),
            "CLAUDE_PROJECT_DIR": str(self.proj),
            "EXAMPLE_DATA": str(self.data),
            "EXAMPLE_STATE": str(self.state),
            "TMPDIR": str(self.snapdir),  # the SubagentStart snapshot lands under $TMPDIR/apify-harness-<uid>/
        }

    def run_gate(self, gate, payload, drop=(), **env):
        e = {k: v for k, v in {**self.env, **env}.items() if k not in drop}
        return subprocess.run(
            [sys.executable, "-I", str(GUARD), gate],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=e,
            timeout=60,
        )

    # ── the three outcomes, each asserted in full ──

    def blocked(self, r, phrase, msg=None):
        self.assertEqual(r.returncode, 2, (msg, r.stdout, r.stderr))
        self.assertIn(phrase, r.stderr, msg)
        self.assertNotIn("hook error", r.stderr, msg)
        self.assertEqual(r.stdout, "", msg)

    def asked(self, r, msg=None):
        self.assertEqual(r.returncode, 0, (msg, r.stderr))
        out = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse", msg)
        self.assertEqual(out["permissionDecision"], "ask", msg)
        self.assertTrue(out["permissionDecisionReason"], msg)
        return out["permissionDecisionReason"]

    def passed(self, r, msg=None):
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""), msg)

    # ── events ──

    def bash(self, cmd, **kw):
        return self.run_gate("bash", {"tool_name": "Bash", "tool_input": {"command": cmd}}, **kw)

    def write(self, path, key="file_path", **kw):
        return self.run_gate("write", {"tool_name": "Write", "tool_input": {key: str(path), "content": "x"}}, **kw)

    def mcp(self, name, **kw):
        return self.run_gate("mcp", {"tool_name": name, "tool_input": {}}, **kw)

    def start(self, agent_id="agent-1", **kw):
        ev = {"hook_event_name": "SubagentStart", "agent_id": agent_id, "agent_type": AGENT}
        return self.run_gate("substart", ev, **kw)

    def stop(self, message, active=False, snapshot=True, agent_id="agent-1", **kw):
        """SubagentStop; by default a SubagentStart snapshot is taken first, as Claude Code would have."""
        if snapshot:
            s = self.start(agent_id, **kw)
            self.assertEqual(s.returncode, 0, s.stderr)
        ev = {"hook_event_name": "SubagentStop", "agent_id": agent_id, "agent_type": AGENT,
              "stop_hook_active": active, "last_assistant_message": message}  # fmt: skip
        return self.run_gate("subagent", ev, **kw)

    def author_edit(self, path, old, new, tool="Edit", agent_type=AGENT, **extra):
        ti = {"file_path": str(path), "old_string": old, "new_string": new, **extra}
        ev = {"tool_name": tool, "agent_id": "agent-1", "agent_type": agent_type, "tool_input": ti}
        return self.run_gate("write", ev)

    def system_message(self, r):
        """The one-line operator notice of an allowed stop (exit 0 stdout)."""
        msg = json.loads(r.stdout)["systemMessage"]
        self.assertEqual(msg.count("\n"), 0)
        return msg

    def harness(self, text):
        (self.proj / "harness.toml").write_text(text, encoding="utf-8")


# ── Bash: blocks ─────────────────────────────────────────────────────────────────────────────


class BashBlocks(Hook):
    def test_http_client_to_the_apify_api_blocks(self):
        for cmd in (
            "curl -s https://api.apify.com/v2/acts",
            "wget -qO- 'https://api.apify.com/v2/users/me'",
            "http GET api.apify.com/v2/acts",
            "https api.apify.com/v2/acts",
            "xh api.apify.com/v2/acts",
            "/usr/bin/curl https://API.APIFY.COM/v2/acts",
            "cd sub && curl https://api.apify.com/v2/acts",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_an_escaped_quote_is_not_a_quote(self):
        """`\\"` and `\\'` outside quotes are literal characters, so the `;` after them IS a separator and the
        curl runs. The old masker read `\\"; curl … \\"` as one quoted span inside an exempt `echo` segment
        (fleet audit iteration 1, lane d3a). shellseg.py's masker is escape-aware."""
        for cmd in (
            'echo \\"; curl https://api.apify.com/v2/acts \\"',
            "echo \\'; curl https://api.apify.com/v2/acts \\'",
            "printf %s \\\"x\\\"; wget -qO- https://api.apify.com/v2/acts",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)
        # A real quoted string is still one echo argument: printed, never run.
        self.passed(self.bash('echo "a; curl https://api.apify.com/v2/acts"'))

    def test_quoted_breaks_do_not_split_client_from_host(self):
        """A `$(…)`, or a `;` `|` `&` or newline INSIDE quotes, must not cut the segment between client and host."""
        for cmd in (
            'curl -H "X-Run: $(date)" https://api.apify.com/v2/acts',
            "curl -d 'a=1&b=2' https://api.apify.com/v2/acts",
            "curl `echo -s` https://api.apify.com/v2/acts",
            "curl -X POST -d '{\n  \"a\": 1\n}' https://api.apify.com/v2/acts/x/runs",
            "curl -H 'X-A: a;b' https://api.apify.com/v2/acts",
            "curl -H 'Accept: a|b' https://api.apify.com/v2/acts",
            'curl -d "a;b\nc" -H "X: \\"q;\\"" https://api.apify.com/v2/acts',
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_a_quoted_host_still_blocks(self):
        """Masking quoted spans is for finding breaks only; the host is matched on the real text."""
        for cmd in (
            'curl "https://api.apify.com/v2/acts"',
            "curl -s 'https://api.apify.com/v2/acts' | jq .",
            "curl -d 'a;b' \"https://api.apify.com/v2/acts\"",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_line_continuation_does_not_split_client_from_host(self):
        self.blocked(self.bash("curl -s \\\n  https://api.apify.com/v2/acts"), "api.apify.com")

    def test_quoted_commands_are_still_seen(self):
        for cmd, phrase in (
            ('bash -c "curl https://api.apify.com/v2/acts"', "api.apify.com"),
            ("sh -c 'apify call example~widgets'", "apify call"),
        ):
            self.blocked(self.bash(cmd), phrase, cmd)
        # A segment whose own command never runs its arguments is exempt (follow-up fix round).
        self.passed(self.bash('git commit -m "curl api.apify.com"'))

    def test_apify_cli_direct_call_blocks(self):
        for cmd in (
            "apify call example~widgets",
            "apify actor call example~widgets --input-file in.json",
            "apify actors call example~widgets",
            "npx apify call example~widgets",
        ):
            self.blocked(self.bash(cmd), "apify call", cmd)

    def test_token_env_expansion_blocks(self):
        for cmd in (
            f"echo ${TOKEN}",
            f'echo "${{{TOKEN}}}"',
            f"x=${{{TOKEN}:-none}}; echo $x",
            f"printenv {TOKEN}",
            f"printenv -0 {TOKEN} | wc -c",
        ):
            self.blocked(self.bash(cmd), TOKEN, cmd)

    def test_token_rule_reads_token_env_from_the_harness(self):
        """token_env is non-default in the fixture: the default name passes, a longer name passes."""
        for cmd in ("echo $APIFY_TOKEN", f"echo ${TOKEN}_HINT", "printenv HOME"):
            self.passed(self.bash(cmd), cmd)

    def test_token_env_defaults_to_APIFY_TOKEN(self):
        self.harness(HARNESS.replace(f'token_env = "{TOKEN}"\n', ""))
        self.blocked(self.bash("echo $APIFY_TOKEN"), "APIFY_TOKEN")
        self.passed(self.bash(f"echo ${TOKEN}"))

    def test_block_beats_ask(self):
        for cmd, phrase in (
            ("widgets run reviews && curl https://api.apify.com/v2/acts", "api.apify.com"),
            (f"widgets refresh reviews; echo ${TOKEN}", TOKEN),
            ("apify push && apify call example~widgets", "apify call"),
        ):
            self.blocked(self.bash(cmd), phrase, cmd)


# ── Bash: asks ───────────────────────────────────────────────────────────────────────────────


class BashAsks(Hook):
    def test_bare_paid_verbs_ask(self):
        for cmd in ("widgets run reviews", "widgets refresh reviews", "widgets ledger resolve RUN1"):
            self.asked(self.bash(cmd), cmd)

    def test_harness_option_before_the_verb_asks(self):
        for cmd in (
            "widgets --harness harness.toml run reviews",
            "widgets --harness=other.toml refresh reviews",
            "widgets --harness h.toml ledger resolve RUN1",
        ):
            self.asked(self.bash(cmd), cmd)

    def test_core_binary_and_module_forms_ask(self):
        for cmd in (
            "nix-apify --harness harness.toml run reviews",
            "python3 -m nix_apify.cli refresh reviews",
            "python -m nix_apify.cli ledger resolve RUN1",
            "./bin/widgets run reviews",
        ):
            self.asked(self.bash(cmd), cmd)

    def test_nix_run_cli_app_asks(self):
        for cmd in (
            "nix run .#widgets -- run reviews",
            "nix run github:example/widgets#widgets -- --harness h.toml refresh reviews",
            "nix run .#widgets -- ledger resolve RUN1",
        ):
            self.asked(self.bash(cmd), cmd)

    def test_nix_run_cli_app_without_double_dash_asks(self):
        """`nix run` forwards the positional arguments after the installable to the program."""
        for cmd in ("nix run .#widgets run reviews", "nix run .#apps.aarch64-darwin.widgets refresh reviews"):
            self.asked(self.bash(cmd), cmd)

    def test_a_quoted_installable_without_double_dash_asks(self):
        """The closing quote sits where the regex wanted whitespace."""
        for cmd in ('nix run ".#widgets" run reviews', "nix run '.#widgets' refresh reviews"):
            self.asked(self.bash(cmd), cmd)

    def test_versioned_interpreters_ask(self):
        """A versioned interpreter (python3.12, python3.11) running the core is the core: it asks."""
        for cmd in ("python3.12 -m nix_apify.cli run reviews", "python3.11 -m nix_apify.cli ledger resolve RUN1"):
            self.asked(self.bash(cmd), cmd)

    def test_a_quoted_harness_value_asks(self):
        """A quoted --harness path with a space."""
        for cmd in (
            'widgets --harness "my h.toml" run reviews',
            "widgets --harness 'my h.toml' refresh reviews",
            'widgets --harness="my h.toml" ledger resolve RUN1',
        ):
            self.asked(self.bash(cmd), cmd)

    def test_quoted_and_continued_money_verbs_ask(self):
        for cmd in (
            'nix-shell --run "widgets run reviews"',
            "widgets \\\n  refresh reviews",
            "sh -c 'widgets-refresh reviews'",
        ):
            self.asked(self.bash(cmd), cmd)

    def test_nix_run_refresh_app_asks(self):
        for cmd in (
            "nix run .#refresh -- reviews",
            "nix run .#apps.aarch64-darwin.refresh -- reviews",
            "nix run .#packages.x86_64-linux.refresh",
        ):
            self.asked(self.bash(cmd), cmd)

    def test_refresh_binary_asks(self):
        for cmd in ("widgets-refresh reviews", "./result/bin/widgets-refresh reviews"):
            self.asked(self.bash(cmd), cmd)

    def test_ledger_resolve_asks(self):
        reason = self.asked(self.bash("widgets ledger resolve RUN1 --paid"))
        self.assertIn("ledger resolve", reason)

    def test_apify_push_asks(self):
        for cmd in ("apify push", "cd actor && apify push --force"):
            self.asked(self.bash(cmd), cmd)


# ── Bash: must pass ──────────────────────────────────────────────────────────────────────────


class BashPasses(Hook):
    def test_free_verbs_pass(self):
        for cmd in (
            "widgets plan reviews",
            "widgets --harness h.toml plan reviews",
            "widgets profile check",
            "widgets profile add reviews",
            "widgets ledger",
            "widgets ledger reconcile",
            "widgets spend",
            "widgets fetch RUN1",
            "widgets normalize reviews",
            "nix run .#widgets -- plan reviews",
        ):
            self.passed(self.bash(cmd), cmd)

    def test_refresh_lookalikes_pass(self):
        for cmd in ("nix run .#refresh-docs", "widgets-refreshed", "echo refresh"):
            self.passed(self.bash(cmd), cmd)

    def test_local_apify_run_passes(self):
        self.passed(self.bash("apify run --purge"))

    def test_plain_http_elsewhere_passes(self):
        for cmd in (
            "curl https://www.example.invalid/",
            "echo api.apify.com",
            "echo https://api.apify.com/v2/acts",
            'echo "https://api.apify.com/v2/acts"',
            "curl https://www.example.invalid/ ; echo api.apify.com",
        ):
            self.passed(self.bash(cmd), cmd)


# ── Write / Edit ─────────────────────────────────────────────────────────────────────────────


class Write(Hook):
    def test_data_root_blocks(self):
        self.blocked(self.write(self.data / "raw" / "run1.json"), "EXAMPLE_DATA")

    def test_state_root_blocks(self):
        self.blocked(self.write(self.state / "ledger.json"), "EXAMPLE_STATE")

    def test_notebook_path_is_checked(self):
        self.blocked(self.write(self.data / "a.ipynb", key="notebook_path"), "EXAMPLE_DATA")

    def test_tilde_in_a_root_is_expanded(self):
        r = self.write(self.tmp / "d2" / "x.json", EXAMPLE_DATA="~/d2")
        self.blocked(r, "EXAMPLE_DATA")

    def test_jsonl_in_the_project_blocks_any_case(self):
        for name in ("rows.jsonl", "out/Items.JSONL"):
            self.blocked(self.write(self.proj / name), "jsonl", name)

    def test_ordinary_files_pass(self):
        self.passed(self.write(self.proj / "README.md"))
        self.passed(self.write(self.tmp / "elsewhere" / "rows.jsonl"))

    def test_unset_roots_skip_their_check_but_jsonl_still_applies(self):
        drop = ("EXAMPLE_DATA", "EXAMPLE_STATE")
        self.passed(self.write(self.data / "raw" / "run1.json", drop=drop))
        self.passed(self.write(self.state / "ledger.json", drop=drop))
        self.blocked(self.write(self.proj / "rows.jsonl", drop=drop), "jsonl")

    def test_missing_path_blocks(self):
        r = self.run_gate("write", {"tool_name": "Write", "tool_input": {"content": "x"}})
        self.blocked(r, "no file path")


# ── MCP ──────────────────────────────────────────────────────────────────────────────────────

BLOCKED_MCP = (
    "mcp__claude_ai_apify__call-actor",
    "mcp__apify__get-dataset-items",
    "apify__call-actor",
    "apify__get-dataset-items",
    "mcp__apify__call-actor-mcp-tool",
    "mcp__claude_ai_apify__send-server-actor-request",
    "mcp__plugin_apify_apify__call-actor",
    "mcp__claude_ai_apify__apify--web-fetch",
    "apify__apify--web-fetch",
    "mcp__apify__apify--web-search",
    "apify__apify--web-search",
)


class Mcp(Hook):
    def test_paid_and_bulk_apify_tools_block_in_both_name_forms(self):
        for name in BLOCKED_MCP:
            self.blocked(self.mcp(name), name.rsplit("__", 1)[1], name)

    def test_apify_web_fetch_blocks_in_both_name_forms(self):
        """The `--` inside the tool name survives the right split on `__` (server `…apify`, tool `apify--web-fetch`)."""
        for name in ("mcp__claude_ai_apify__apify--web-fetch", "apify__apify--web-fetch"):
            r = self.mcp(name)
            self.blocked(r, "`apify--web-fetch`", name)
            self.assertIn("paid work outside the budget caps", r.stderr)

    def test_apify_web_search_blocks(self):
        r = self.mcp("mcp__claude_ai_apify__apify--web-search")
        self.blocked(r, "`apify--web-search`")
        self.assertIn("paid work outside the budget caps", r.stderr)

    def test_recon_tools_pass_in_both_name_forms(self):
        for name in (
            "mcp__claude_ai_apify__search-actors",
            "mcp__apify__fetch-actor-details",
            "apify__search-apify-docs",
            "apify__fetch-apify-docs",
            "mcp__claude_ai_apify__get-actor-run",
        ):
            self.passed(self.mcp(name), name)

    def test_a_non_apify_mcp_tool_passes(self):
        for name in ("mcp__claude_ai_Slack__slack_send_message", "mcp__widgets__call-actor"):
            self.passed(self.mcp(name), name)

    def test_mcp_outside_a_consumer_passes(self):
        (self.proj / "harness.toml").unlink()
        for name in BLOCKED_MCP:
            self.passed(self.mcp(name), name)


# ── Harness presence and health ──────────────────────────────────────────────────────────────


class Harness(Hook):
    def test_no_harness_toml_passes_through(self):
        (self.proj / "harness.toml").unlink()
        self.passed(self.bash("curl https://api.apify.com/v2/acts && widgets run reviews"))
        self.passed(self.write(self.proj / "rows.jsonl"))
        self.passed(self.mcp("mcp__claude_ai_apify__call-actor"))
        self.passed(self.stop("prose, not JSON"))

    def test_broken_harness_toml_fails_closed(self):
        cases = {
            "bad TOML": "[consumer\ncli = ",
            "no [consumer]": "[budget]\nmonthly_usd = 5.0\n",
            "malformed cli": HARNESS.replace('cli = "widgets"', 'cli = "Widgets!"'),
            "malformed token_env": HARNESS.replace(f'token_env = "{TOKEN}"', 'token_env = "lower"'),
            "missing data_env": HARNESS.replace('data_env = "EXAMPLE_DATA"\n', ""),
        }
        for label, text in cases.items():
            self.harness(text)
            self.blocked(self.bash("ls"), "harness.toml", label)
            self.blocked(self.write(self.proj / "README.md"), "harness.toml", label)
            self.blocked(self.mcp("mcp__claude_ai_apify__search-actors"), "harness.toml", label)

    def test_broken_harness_does_not_touch_non_apify_mcp_tools(self):
        """The MCP gate decides by name first: a broken harness only blocks tools on an Apify server."""
        self.harness("[consumer\n")
        self.passed(self.mcp("mcp__claude_ai_Slack__slack_send_message"))

    def test_harness_file_override(self):
        (self.proj / "harness.toml").unlink()
        r = self.bash("curl https://api.apify.com/v2/acts", APIFY_HARNESS_FILE=str(FIXTURES / "harness.toml"))
        self.blocked(r, "api.apify.com")

    def test_harness_file_override_naming_a_missing_file_fails_closed(self):
        (self.proj / "harness.toml").unlink()
        self.blocked(self.bash("ls", APIFY_HARNESS_FILE=str(self.tmp / "nope.toml")), "nope.toml")

    def test_cwd_is_the_project_root_without_CLAUDE_PROJECT_DIR(self):
        r = subprocess.run(
            [sys.executable, "-I", str(GUARD), "bash"],
            input=json.dumps({"tool_input": {"command": "widgets run reviews"}}),
            capture_output=True, text=True, timeout=60, cwd=self.proj,
            env={k: v for k, v in self.env.items() if k != "CLAUDE_PROJECT_DIR"},
        )  # fmt: skip
        self.asked(r)

    def test_python_without_tomllib_cannot_read_a_harness(self):
        """In-process: on Python < 3.11 (no tomllib) a present harness is a HarnessError (blocks)."""
        import importlib.util

        spec = importlib.util.spec_from_file_location("ah_guard", GUARD)
        assert spec is not None and spec.loader is not None
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
        setattr(guard, "tomllib", None)
        with self.assertRaises(guard.HarnessError) as e:
            guard.consumer(self.proj / "harness.toml")
        self.assertIn("tomllib", str(e.exception))

    def test_an_unlocatable_project_fails_closed(self):
        """The cwd deleted and CLAUDE_PROJECT_DIR unset, so even locating the harness raises. The
        error handler must still exit 2, never a traceback's exit 1 (which lets the call through)."""
        gone = self.tmp / "gone"
        gone.mkdir()
        r = subprocess.run(
            ["/bin/sh", "-c", 'cd "$1" && "$4" "$1" && exec "$2" -I "$3" bash', "sh", str(gone), sys.executable,
             str(GUARD), shutil.which("rmdir") or "/bin/rmdir"],
            input=json.dumps({"tool_input": {"command": "ls"}}), capture_output=True, text=True, timeout=60,
            env={k: v for k, v in self.env.items() if k != "CLAUDE_PROJECT_DIR"},
        )  # fmt: skip
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("failing closed", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_unreadable_event_fails_closed(self):
        r = subprocess.run(
            [sys.executable, "-I", str(GUARD), "bash"],
            input="not json", capture_output=True, text=True, timeout=60, env=self.env,
        )  # fmt: skip
        self.assertEqual(r.returncode, 2)
        self.assertIn("failing closed", r.stderr)


# ── hooks/run (the POSIX wrapper) ────────────────────────────────────────────────────────────


class RunWrapper(Hook):
    def entry(self, *, project, path, **env):
        return subprocess.run(
            ["/bin/sh", str(RUN), "bash"],
            input=json.dumps({"tool_input": {"command": "widgets run reviews"}}),
            capture_output=True, text=True, timeout=60,
            env={"PATH": path, "HOME": str(self.tmp), "CLAUDE_PROJECT_DIR": str(project), **env},
        )  # fmt: skip

    def test_no_python3_and_no_harness_passes(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        empty = self.tmp / "empty"
        empty.mkdir()
        self.passed(self.entry(project=plain, path=str(empty)))

    def test_no_harness_never_starts_python(self):
        """The MCP matcher fires on every MCP call in every project: without a harness, no python3 at all."""
        trap = self.tmp / "trap"
        trap.mkdir()
        (trap / "python3").write_text("#!/bin/sh\necho started >&2\nexit 99\n")
        (trap / "python3").chmod(0o755)
        plain = self.tmp / "plain"
        plain.mkdir()
        self.passed(self.entry(project=plain, path=f"{trap}:/usr/bin:/bin"))

    def test_no_python3_with_a_harness_fails_closed(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        self.blocked(self.entry(project=self.proj, path=str(empty)), "python3")
        plain = self.tmp / "plain"
        plain.mkdir()
        r = self.entry(project=plain, path=str(empty), APIFY_HARNESS_FILE=str(FIXTURES / "harness.toml"))
        self.blocked(r, "python3")

    def test_python_older_than_3_11_fails_closed(self):
        """An old python3 would hit a SyntaxError in guard.py (exit 1, fail-open). The wrapper
        checks the version in code every python parses. Simulated: a python3 shim that runs the wrapper's
        `-c` code with sys.version_info set to 3.7 (any other invocation runs the real interpreter)."""
        old = self.tmp / "old"
        old.mkdir()
        (old / "python3").write_text(
            "#!/bin/sh\n"
            f'real="{sys.executable}"\n'
            'if [ "$1" = -I ] && [ "$2" = -c ]; then code=$3; shift 3\n'
            '  exec "$real" -I -c "import sys; sys.version_info = (3, 7, 0, \'final\', 0); exec(sys.argv.pop(1))" '
            '"$code" "$@"\nfi\n'
            'exec "$real" "$@"\n'
        )
        (old / "python3").chmod(0o755)
        r = self.entry(project=self.proj, path=f"{old}:/usr/bin:/bin")
        self.blocked(r, "3.11")

    def test_with_python3_it_runs_the_guard(self):
        r = self.entry(project=self.proj, path=f"{self.bin}:/usr/bin:/bin")
        self.asked(r)

    def test_no_coreutils_still_runs_the_guard(self):
        """PATH holds python3 and nothing else (no dirname): the wrapper still finds guard.py. It once
        built the path with `dirname`, and without it ran "/guard.py": python's exit 1, fail-open."""
        self.asked(self.entry(project=self.proj, path=str(self.bin)))


# ── SubagentStop(apify-harness:profile-author) ───────────────────────────────────────────────


class Subagent(Hook):
    def test_valid_profile_review_may_stop(self):
        seen = self.tmp / "stdin.txt"
        r = self.stop(PROFILE, STUB_MODE="valid", STUB_STDIN_OUT=str(seen))
        self.passed(r)
        self.assertEqual(seen.read_text(encoding="utf-8"), PROFILE)

    def test_invalid_blocks_once_with_the_validator_tail(self):
        r = self.stop(PROFILE, STUB_MODE="invalid")
        self.blocked(r, "profile_review.v1")
        self.assertIn("/actor: required", r.stderr)
        self.assertIn("ONLY the corrected JSON object", r.stderr)

    def test_prose_blocks(self):
        r = self.stop("All good, the profile is fine.")
        self.blocked(r, "profile_review.v1")
        self.assertIn("error: stdin is not one JSON object", r.stderr)

    def test_a_fenced_valid_object_may_stop_and_reaches_the_core_unfenced(self):
        """The core rejects a ```json fence; the gate strips ONE surrounding fence before piping."""
        seen = self.tmp / "stdin.txt"
        for fenced in (f"```json\n{PROFILE}\n```", f"```\n{PROFILE}\n```", f"  ```json\n{PROFILE}\n```\n"):
            self.passed(self.stop(fenced, STUB_STDIN_OUT=str(seen)), fenced)
            self.assertEqual(seen.read_text(encoding="utf-8").strip(), PROFILE)

    def test_unknown_contract_is_skew_and_allows_with_one_line(self):
        """An older core with the verb but not the contract: exit 1, `error: unknown contract: <name>`."""
        r = self.stop("prose, not JSON", STUB_MODE="unknown")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        msg = json.loads(r.stdout)["systemMessage"]
        self.assertEqual(msg.count("\n"), 0)
        self.assertIn("profile_review.v1", msg)

    def test_invalid_after_the_retry_may_stop(self):
        r = self.stop(PROFILE, active=True, STUB_MODE="invalid")
        self.assertEqual(r.returncode, 0, r.stderr)
        msg = self.system_message(r)  # the operator is told; stderr on exit 0 reaches nobody
        self.assertIn("still not a valid profile_review.v1; do not act on it as a review", msg)
        self.assertIn("/actor: required", msg)  # the validator tail, capped
        self.assertLessEqual(len(msg), 500)

    def test_empty_message_is_invalid(self):
        self.blocked(self.stop("", STUB_MODE="valid"), "profile_review.v1")

    def test_core_without_validate_is_skew_and_allows_with_one_line(self):
        """The pre-validate core (`noverb`): exit 2 like an invalid record, told apart by the argparse line."""
        r = self.stop("prose, not JSON", STUB_MODE="noverb")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        msg = json.loads(r.stdout)["systemMessage"]
        self.assertEqual(msg.count("\n"), 0)
        self.assertIn("profile_review.v1", msg)

    def test_skew_text_inside_a_record_line_is_not_skew(self):
        """Only the core's own lines count: a violation line quoting the skew text cannot buy a pass, and
        `unknown contract` is skew only with exit 1 (a violation exits 2)."""
        bad = self.tmp / "echo-cli"
        bad.write_text(
            "#!/bin/sh\ncat >/dev/null\n"
            "echo \"/notes: widgets: error: argument command: invalid choice: 'validate'\" >&2\n"
            "echo \"error: unknown contract: profile_review.v1\" >&2\nexit 2\n"
        )
        bad.chmod(0o755)
        (self.bin / "widgets").unlink()
        (self.bin / "widgets").symlink_to(bad)
        self.blocked(self.stop(PROFILE, PATH=f"{self.bin}:/bin:/usr/bin"), "profile_review.v1")

    def test_no_cli_on_path_is_invalid_never_a_trap(self):
        (self.bin / "widgets").unlink()
        self.blocked(self.stop(PROFILE), "not on PATH")
        r = self.stop(PROFILE, active=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("not on PATH", self.system_message(r))

    def test_nix_apify_is_the_fallback_cli(self):
        (self.bin / "widgets").unlink()
        (self.bin / "nix-apify").symlink_to(FIXTURES / "stubcli")
        self.passed(self.stop(PROFILE, STUB_MODE="valid"))

    def test_broken_harness_blocks_once_never_a_trap(self):
        self.harness("[consumer\n")
        self.blocked(self.stop(PROFILE, STUB_MODE="valid"), "harness.toml")
        r = self.stop(PROFILE, active=True, STUB_MODE="valid")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("harness.toml", self.system_message(r))


# ── final-review fix wave ────────────────────────────────────────────────────────────────────


class FinalReviewMcp(Hook):
    def test_i1_dedicated_actor_tools_block(self):
        """Every Actor selected on the Apify MCP server is a tool named `{user}--{actor}`: a paid run."""
        for name in (
            "mcp__claude_ai_apify__compass--crawler-google-places",
            "apify__apify--rag-web-browser",
            "mcp__apify__Example--Widgets-Scraper",
        ):
            self.blocked(self.mcp(name), "paid", name)

    def test_i1_key_value_store_record_blocks(self):
        for name in ("mcp__claude_ai_apify__get-key-value-store-record", "apify__get-key-value-store-record"):
            self.blocked(self.mcp(name), "into the conversation", name)

    def test_m5_tool_names_are_case_insensitive(self):
        for name in ("mcp__apify__Call-Actor", "apify__GET-DATASET-ITEMS"):
            self.blocked(self.mcp(name), "blocked", name)

    def test_i1_recon_still_passes(self):
        for name in (
            "mcp__claude_ai_apify__search-actors",
            "mcp__claude_ai_apify__fetch-actor-details",
            "mcp__claude_ai_apify__get-dataset-schema",
            "apify__get-actor-run",
        ):
            self.passed(self.mcp(name), name)


class FinalReviewBash(Hook):
    def test_i2_interpreter_to_the_apify_api_blocks(self):
        for cmd in (
            "python3 -c \"import urllib.request as u; u.urlopen('https://api.apify.com/v2/acts')\"",
            "python3.12 -c 'import requests; requests.get(\"https://api.apify.com/v2/acts\")'",
            "node -e \"fetch('https://api.apify.com/v2/acts')\"",
            "deno eval \"await fetch('https://api.apify.com/v2/acts')\"",
            "bun -e 'fetch(\"https://api.apify.com/v2/acts\")'",
            "ruby -e 'require \"net/http\"; Net::HTTP.get(URI(\"https://api.apify.com/v2/acts\"))'",
            "perl -MLWP::Simple -e 'get(\"https://api.apify.com/v2/acts\")'",
            "php -r 'file_get_contents(\"https://api.apify.com/v2/acts\");'",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_i2_interpreter_naming_the_token_blocks(self):
        for cmd in (
            f"python3 -c \"import os; print(os.environ['{TOKEN}'])\"",
            f"node -e 'console.log(process.env.{TOKEN})'",
            f"ruby -e 'puts ENV[\"{TOKEN}\"]'",
        ):
            self.blocked(self.bash(cmd), TOKEN, cmd)

    def test_i2_secret_exec_with_the_token_still_only_asks(self):
        for cmd in (
            f"secret exec {TOKEN}=widgets-apify -- widgets refresh reviews",
            f"secret exec {TOKEN}=widgets-apify -- python3 -m nix_apify.cli refresh reviews",
        ):
            self.asked(self.bash(cmd), cmd)

    def test_i2_interpreters_elsewhere_pass(self):
        for cmd in ("python3 -c 'print(1)'", "node -e 'console.log(2)'", "echo api.apify.com", "python3 -m json.tool x.json"):
            self.passed(self.bash(cmd), cmd)

    def test_i3_apify_cli_remote_runs_block(self):
        for cmd in (
            "apify actors start example/widgets",
            "apify actor start example/widgets",
            "apify start example/widgets",
            "apify task run t1",
            "apify tasks run t1",
        ):
            self.blocked(self.bash(cmd), "blocked", cmd)

    def test_i3_apify_cli_push_and_build_ask(self):
        for cmd in ("apify push", "apify actors push", "apify actor push", "apify actors build", "apify actor build"):
            self.asked(self.bash(cmd), cmd)

    def test_m1_quoted_and_escaped_program_names(self):
        for cmd, phrase in (
            ('"curl" https://api.apify.com/v2/acts', "api.apify.com"),
            ("\\curl https://api.apify.com/v2/acts", "api.apify.com"),
            ("curl${IFS}https://api.apify.com/v2/acts", "api.apify.com"),
            ("curl$IFS'https://api.apify.com/v2/acts'", "api.apify.com"),
            ('"apify" call example~widgets', "apify call"),
            ("\\apify call example~widgets", "apify call"),
        ):
            self.blocked(self.bash(cmd), phrase, cmd)
        for cmd in ('"widgets" refresh reviews', "\\widgets refresh reviews", "widgets${IFS}run reviews"):
            self.asked(self.bash(cmd), cmd)

    def test_m2_abbreviated_harness_option_asks(self):
        for cmd in (
            "widgets --harn x.toml refresh reviews",
            "widgets --ha=x.toml run reviews",
            "widgets --h x.toml run reviews",
            "nix-apify --harnes=x.toml ledger resolve RUN1",
        ):
            self.asked(self.bash(cmd), cmd)

    def test_m3_core_script_and_package_forms_ask(self):
        for cmd in (
            "python3 src/nix_apify/cli.py refresh reviews",
            "python3 ./nix_apify/__main__.py run reviews",
            "python -m nix_apify run reviews",
            "python3 -m nix_apify --harness h.toml ledger resolve RUN1",
        ):
            self.asked(self.bash(cmd), cmd)


# ── follow-up: parked false blocks ───────────────────────────────────────────────────────────


class FollowupInterpreterPosition(Hook):
    """An interpreter counts only in COMMAND POSITION, not as any word on the line."""

    def test_interpreter_words_that_are_not_commands_pass(self):
        for cmd in (
            'git commit -m "port python client to api.apify.com v2"',
            "echo node api.apify.com",
            "grep python api.apify.com.txt",
            f"rg -t python {TOKEN}",
        ):
            self.passed(self.bash(cmd), cmd)

    def test_interpreters_in_command_position_still_block(self):
        for cmd in (
            "python3 -c \"import urllib.request as u; u.urlopen('https://api.apify.com/v2/acts')\"",
            "node -e \"fetch('https://api.apify.com')\"",
            "FOO=1 python3 -c \"import urllib.request as u; u.urlopen('https://api.apify.com/v2')\"",
            "env FOO=1 /usr/bin/python3 -c \"u('https://api.apify.com/v2')\"",
            "sudo -E node -e \"fetch('https://api.apify.com')\"",
            "cd x && python3 -c \"u('https://api.apify.com/v2')\"",
            "out=$(python3 -c \"u('https://api.apify.com/v2')\")",
            "bash -c \"python3 -c 'u(\\\"https://api.apify.com/v2\\\")'\"",
            f"secret exec {TOKEN}=item -- python3 -c \"u('https://api.apify.com/v2')\"",
            "nix run nixpkgs#python3 -- -c \"u('https://api.apify.com/v2')\"",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_project_runners_are_command_openers(self):
        for cmd in (
            "uv run python -c \"u('https://api.apify.com/v2')\"",
            "poetry run python3 -c \"u('https://api.apify.com/v2')\"",
            "npx node -e \"fetch('https://api.apify.com')\"",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)
        self.passed(self.bash("uv run pytest -k api.apify.com"))


class FollowupTokenReads(Hook):
    """The token blocks when it is EXPANDED or READ, not when it is merely named."""

    def test_naming_the_token_passes(self):
        for cmd in (
            f"python3 -m pytest tests/ -k {TOKEN}",
            f"python3 script.py {TOKEN}",
            f"python3 -c \"print('{TOKEN} is set')\"",
        ):
            self.passed(self.bash(cmd), cmd)
        self.passed(self.bash(f"secret exec {TOKEN}=item -- widgets plan"))

    def test_reading_the_token_in_code_blocks(self):
        for code in (
            f"os.environ['{TOKEN}']",
            f'os.environ.get("{TOKEN}")',
            f"os.getenv('{TOKEN}')",
            f"process.env.{TOKEN}",
            f"process.env['{TOKEN}']",
            f'ENV["{TOKEN}"]',
            f"$ENV{{{TOKEN}}}",
            f"getenv('{TOKEN}')",
            f"Deno.env.get('{TOKEN}')",
        ):
            cmd = f"python3 -c \"x = {code}\"" if "$" not in code else f"perl -e 'print {code}'"
            self.blocked(self.bash(cmd), TOKEN, cmd)


U = "u('https://api.apify.com/v2/acts')"
F = "fetch('https://api.apify.com/v2/acts')"


class FollowupInverted(Hook):
    """An interpreter, HTTP client or token read ANYWHERE in a segment counts, unless the segment's own
    command never executes its arguments (git, echo, printf, grep, rg, cat, jq, gh, …)."""

    REOPENED = (  # the forms the command-position anchor let through (follow-up review, Important 1)
        f'if true; then node -e "{F}"; fi',
        f'while true; do python3 -c "{U}"; done',
        f'while read x; do node -e "{F}"; done < list.txt',
        f'if x; then :; else python3 -c "{U}"; fi',
        f'if x; then :; elif y; then python3 -c "{U}"; fi',
        f'{{ python3 -c "{U}"; }}',
        f'! python3 -c "{U}"',
        f"bash -lc 'python3 -c \"{U}\"'",
        f'sudo -u bob python3 -c "{U}"',
        f'timeout -s KILL 5 python3 -c "{U}"',
        f'xargs python3 -c "{U}" < list.txt',
        f'xargs -I{{}} python3 -c "{U}"',
        f'find . -name x -exec python3 -c "{U}" \\;',
        f'parallel python3 -c "{U}" ::: a b',
        f'watch python3 -c "{U}"',
        f'strace -f python3 -c "{U}"',
        f'caffeinate -i python3 -c "{U}"',
        f"eval \"python3 -c \\\"{U}\\\"\"",
        f'uv run --with requests python -c "{U}"',
    )

    def test_reopened_forms_block_again(self):
        for cmd in self.REOPENED:
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_non_executing_commands_are_exempt(self):
        for cmd in (
            'git commit -m "curl api.apify.com"',
            'git commit -m "port python client to api.apify.com v2"',
            'FOO=1 git log --grep "node api.apify.com"',
            'echo "curl" api.apify.com',
            "printf '%s\\n' 'python3 -c api.apify.com'",
            "grep -rn 'curl https://api.apify.com' docs/",
            f'grep -r "process.env.{TOKEN}" src/',
            "rg 'urlopen.*api.apify.com' src/",
            "cat notes/python-api.apify.com.md",
            "jq '.url' runs.json",
            'gh issue create --title "curl api.apify.com fails"',
            "/usr/bin/git show HEAD:curl-api.apify.com.txt",
        ):
            self.passed(self.bash(cmd), cmd)

    def test_git_forms_that_run_code_are_not_exempt(self):
        for cmd in (
            f"git -c alias.x='!python3 -c \"{U}\"' x",
            "git config alias.y '!curl https://api.apify.com/v2/acts'",
            f'git rebase -x "python3 -c \\"{U}\\"" main',
            f'git rebase --exec "node -e \\"{F}\\"" main',
            "git submodule foreach 'curl https://api.apify.com/v2/acts'",
            "git bisect run python3 check.py https://api.apify.com",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_command_substitution_cancels_the_exemption(self):
        for cmd in (f'echo "$(python3 -c "{U}")"', f"echo `curl https://api.apify.com/v2/acts`"):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_token_read_exemption_and_escaped_quotes(self):
        for code in (
            f'os.environ[\\"{TOKEN}\\"]',
            f'os.environ.get(\\"{TOKEN}\\")',
            f"getattr(os,'environ')['{TOKEN}']",
        ):
            cmd = f'python3 -c "import os; x = {code}"'
            self.blocked(self.bash(cmd), TOKEN, cmd)
        self.blocked(self.bash(f"node -e 'console.log(process.env?.{TOKEN})'"), TOKEN)
        self.passed(self.bash(f"git log -S 'os.environ[\"{TOKEN}\"]'"))  # git grep is not exempt (round 3)


A = "https://api.apify.com/v2/acts"


class FollowupRound2(Hook):
    """git exemption is an allowlist of subcommands; gh/rg exceptions; bare `&`; jq env reads; env vars that
    make git or a pager run code."""

    def test_git_forms_outside_the_allowlist_or_with_exec_options_block(self):
        for cmd in (
            f"git difftool -x 'python3 -c \"{U}\"' HEAD",
            f"git difftool --extcmd='curl {A}' HEAD",
            f"git fetch --upload-pack='curl {A}' origin",
            f"git clone -u 'curl {A}' example.invalid:repo",
            f"git push --receive-pack='curl {A}' origin",
            f"git archive --exec='curl {A}' --remote=origin HEAD",
            f"git send-email --sendmail-cmd='curl {A}' x.patch",
            f"git grep --open-files-in-pager='curl {A}' needle",
            f"git grep -O'curl {A}' needle",
            f"git diff --ext-diff HEAD -- 'curl {A}'",
            f"git show --textconv HEAD:'curl {A}'",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_git_grep_is_never_exempt(self):
        """`git grep` opens files in a pager it runs, under abbreviated and combined options too (measured)."""
        for cmd in (
            f"git grep --open-files='curl {A}' needle",
            f"git grep --open='curl {A}' needle",
            f"git grep -nO'curl {A}' needle",
            f"git grep -iO 'curl {A}' needle",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)

    def test_git_allowlisted_reads_pass(self):
        for cmd in (
            'git commit -m "curl api.apify.com"',
            "git log --grep api.apify.com",
            "git show HEAD:docs/curl-api.apify.com.md",
            "git -C sub status -- 'python3 api.apify.com'",
            'git stash push -m "curl api.apify.com"',
        ):
            self.passed(self.bash(cmd), cmd)

    def test_env_assignments_that_run_code_void_the_exemption(self):
        for cmd in (
            f"PAGER='curl {A}' git log",
            f'GIT_PAGER="curl {A}" git log',
            f"GIT_EXTERNAL_DIFF='curl {A}' git diff",
            f"GIT_SSH_COMMAND='curl {A}' git log",
            f"GIT_EDITOR='curl {A}' git commit",
            f"GIT_CONFIG_PARAMETERS=\"'core.pager=curl {A}'\" git log",
            f"LESSOPEN='|curl {A}' less notes.txt",
            f"GIT_TRACE=1 git log --grep 'curl {A}'",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)
        self.passed(self.bash("LANG=C git log --grep 'curl api.apify.com'"))

    def test_gh_and_rg_exceptions(self):
        for cmd in (
            f"gh api {A}",
            f"gh alias set x '!curl {A}'",
            f"gh extension exec x 'curl {A}'",
            f"gh ext exec x 'python3 -c \"{U}\"'",
            f"rg --pre 'curl {A}' needle",
            f"rg --pre-glob '*.x' --pre=./p 'curl {A}'",
        ):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)
        self.passed(self.bash('gh issue create --title "curl api.apify.com fails"'))
        self.passed(self.bash("rg 'curl https://api.apify.com' docs/"))

    def test_a_bare_ampersand_breaks_and_bounds(self):
        for cmd in (f'echo x&python3 -c "{U}"', f"git status&curl {A}", f"cat x &curl {A}"):
            self.blocked(self.bash(cmd), "api.apify.com", cmd)
        self.passed(self.bash("echo done >&2; git log --grep 'curl api.apify.com'"))

    def test_jq_env_reads_block(self):
        for cmd in (f"jq -n 'env.{TOKEN}'", f"jq -n '$ENV.{TOKEN}'", f"jq -rn \"env.{TOKEN}\""):
            self.blocked(self.bash(cmd), TOKEN, cmd)
        self.passed(self.bash("jq '.url' runs.json"))


class NormalizeNoFilter(Hook):
    """`<cli> normalize --no-filter` skips the consumer's record filter and require_any: the operator decides."""

    def test_no_filter_asks_every_way_the_cli_is_reached(self):
        for cmd in (
            "widgets normalize RUN1 --no-filter",
            "widgets normalize --no-filter RUN1",
            "widgets --harness h.toml normalize RUN1 --no-filter",
            "widgets --harn=h.toml normalize RUN1 --no-filter",
            "nix run .#widgets -- normalize RUN1 --no-filter",
            "nix-apify normalize RUN1 --no-filter",
            "python3 -m nix_apify normalize RUN1 --no-filter",
            "python3 -m nix_apify.cli normalize RUN1 --no-filter",
            "python3 src/nix_apify/cli.py normalize RUN1 --no-filter",
            '"widgets" normalize RUN1 --no-filter',
            "widgets${IFS}normalize RUN1 --no-filter",
            "widgets normalize RUN1 --no-filter=1",
            "widgets normalize RUN1 --no-filt",
            "widgets normalize RUN1 --no-f",
            "cd x && widgets normalize RUN1 --no-filter",
        ):
            reason = self.asked(self.bash(cmd), cmd)
            self.assertIn("filter", reason)
            self.assertIn("require_any", reason)

    def test_plain_normalize_and_other_segments_pass(self):
        for cmd in (
            "widgets normalize RUN1",
            "widgets normalize RUN1 --help",
            "widgets normalize RUN1; other-tool --no-filter",
            "widgets normalize RUN1 && grep --no-filename x y",
            "other-tool normalize --no-filter",
            "widgets normalize RUN1 --no",
            "widgets plan reviews --no-filter",
        ):
            self.passed(self.bash(cmd), cmd)


class ActorPushPublish(Hook):
    """`<cli> actor push` (push-check, then a push to the operator's account) and the reserved
    `<cli> actor publish` ask, reached every way the paid verbs are."""

    def test_actor_push_and_publish_ask(self):
        for cmd in (
            "widgets actor push",
            "widgets actor push reviews",
            "widgets actor publish reviews",
            "widgets --harness h.toml actor push",
            "widgets --harn=h.toml actor publish",
            "nix run .#widgets -- actor push",
            "nix-apify actor push",
            "python3 -m nix_apify actor push",
            "python3 -m nix_apify.cli actor publish",
            "python3 src/nix_apify/cli.py actor push",
            '"widgets" actor push',
            "widgets${IFS}actor push",
            "cd actor && widgets actor push",
        ):
            reason = self.asked(self.bash(cmd), cmd)
            self.assertIn("Apify account", reason, cmd)

    def test_actor_read_only_verbs_pass(self):
        for cmd in (
            "widgets actor push-check",
            "widgets actor push-check reviews",
            "widgets actor gen-schemas",
            "widgets actor gen-schemas --check",
            "widgets actor --help",
            "widgets actor publisher",
        ):
            self.passed(self.bash(cmd), cmd)

    def test_apify_push_still_asks(self):
        self.asked(self.bash("apify push"))


class FollowupMcpServers(Hook):
    def test_dash_dash_only_on_known_apify_servers(self):
        for name in ("mcp__apify-docs__search--docs", "mcp__myapifyfork__foo--bar"):
            self.passed(self.mcp(name), name)
        for name in (
            "mcp__claude_ai_apify__compass--crawler-google-places",
            "apify__apify--rag-web-browser",
            "mcp__plugin_apify_apify__x--y",
            "mcp__Claude_AI_Apify__x--y",
        ):
            self.blocked(self.mcp(name), "paid", name)

    def test_env_adds_known_servers(self):
        name = "mcp__myapifyfork__foo--bar"
        self.blocked(self.mcp(name, APIFY_HARNESS_MCP_SERVERS="other:MyApifyFork"), "paid")
        self.blocked(self.mcp("acme_scrapers__foo--bar", APIFY_HARNESS_MCP_SERVERS="acme_scrapers"), "paid")

    def test_exact_name_rules_keep_their_scope(self):
        for name in ("mcp__apify-docs__call-actor", "mcp__myapifyfork__get-dataset-items"):
            self.blocked(self.mcp(name), "blocked", name)


# ── profile-author edit scope (Task 4) ───────────────────────────────────────────────────────


class AuthorEdit(Hook):
    """PreToolUse(Write|Edit|…) from the profile-author: only [map], [map.drop], [input.aliases] of an
    existing actors/<slug>.toml may change, judged on the parsed TOML before and after the Edit."""

    def test_author_edit_of_cost_is_blocked(self):
        r = self.author_edit(self.profile, "cap_usd_per_run = 0.50", "cap_usd_per_run = 50.0")
        self.blocked(r, "cost")
        self.assertEqual(self.profile.read_text(encoding="utf-8"), ACTOR_TOML)

    def test_author_build_bump_is_blocked(self):
        self.blocked(self.author_edit(self.profile, 'build  = "1.0.4"', 'build  = "1.0.5"'), "build")

    def test_author_map_edit_is_allowed(self):
        self.passed(self.author_edit(self.profile, "# TODO: title, url", 'title = "title"\nurl = "url"\n\n[map.drop]\nfields = ["debug"]'))

    def test_author_alias_edit_is_allowed(self):
        self.passed(self.author_edit(self.profile, 'query = "searchQuery"', 'query = "searchQuery"\nlimit = "maxItems"'))

    def test_author_edit_of_input_defaults_is_blocked(self):
        self.blocked(self.author_edit(self.profile, "maxItems = 20", "maxItems = 2000"), "input.defaults")

    def test_author_edit_outside_actors_is_blocked(self):
        for path in (self.proj / "harness.toml", self.proj / "records" / "widget.v1.json", self.proj / "x.toml"):
            self.blocked(self.author_edit(path, "a", "b"), "actors/<slug>.toml", str(path))

    def test_author_lock_edit_is_blocked(self):
        self.blocked(self.author_edit(self.actors / "widgets.lock.json", "1.0.4", "1.0.5"), "actors/<slug>.toml")

    def test_author_new_profile_is_blocked(self):
        self.blocked(self.author_edit(self.actors / "gadgets.toml", "", 'actor = "x/y"'), "exist")

    def test_author_write_is_blocked(self):
        ev = {"tool_name": "Write", "agent_id": "agent-1", "agent_type": AGENT,
              "tool_input": {"file_path": str(self.profile), "content": ACTOR_TOML}}  # fmt: skip
        self.blocked(self.run_gate("write", ev), "Write")

    def test_author_multiedit_and_notebookedit_are_blocked(self):
        for tool in ("MultiEdit", "NotebookEdit"):
            self.blocked(self.author_edit(self.profile, "a", "b", tool=tool), tool, tool)

    def test_bare_agent_type_is_also_gated(self):
        r = self.author_edit(self.profile, 'build  = "1.0.4"', 'build  = "9.9.9"', agent_type="profile-author")
        self.blocked(r, "build")

    def test_an_edit_that_cannot_be_evaluated_is_blocked(self):
        self.blocked(self.author_edit(self.profile, "no such text", "x"), "cannot evaluate")
        self.blocked(self.author_edit(self.profile, '"', "'"), "cannot evaluate")  # not unique, no replace_all

    def test_an_edit_that_breaks_the_toml_is_blocked(self):
        self.blocked(self.author_edit(self.profile, 'id = "id"', 'id = "id'), "TOML")

    def test_main_session_cost_edit_unaffected(self):
        ev = {"tool_name": "Edit", "tool_input": {"file_path": str(self.profile),
              "old_string": "cap_usd_per_run = 0.50", "new_string": "cap_usd_per_run = 50.0"}}  # fmt: skip
        self.passed(self.run_gate("write", ev))

    def test_outside_a_consumer_the_author_is_not_gated(self):
        (self.proj / "harness.toml").unlink()
        self.passed(self.author_edit(self.profile, 'build  = "1.0.4"', 'build  = "1.0.5"'))


class AuthorStop(Hook):
    """SubagentStart snapshots every actors/*.toml minus the scope; SubagentStop refuses any other change."""

    def test_snapshot_lives_outside_the_repo_and_is_private(self):
        self.assertEqual(self.start("agent/../1").returncode, 0)
        self.assertEqual([p.name for p in self.snaproot.glob("*.json")], ["agent____1.json"])
        self.assertEqual(self.snaproot.stat().st_mode & 0o777, 0o700)

    def test_stop_refuses_out_of_scope_change(self):
        self.assertEqual(self.start().returncode, 0)
        text = ACTOR_TOML.replace("cap_usd_per_run = 0.50", "cap_usd_per_run = 9.0")
        self.profile.write_text(text.replace('"1.0.4"', '"1.0.5"'), encoding="utf-8")
        r = self.stop(PROFILE, snapshot=False, STUB_MODE="valid")
        self.blocked(r, "actors/widgets.toml")
        self.assertIn("cost", r.stderr)
        self.assertIn("build", r.stderr)
        self.assertIn("revert", r.stderr.lower())

    def test_stop_refuses_a_new_or_deleted_profile(self):
        self.assertEqual(self.start().returncode, 0)
        (self.actors / "gadgets.toml").write_text('actor = "example/gadgets"\n', encoding="utf-8")
        self.blocked(self.stop(PROFILE, snapshot=False, STUB_MODE="valid"), "actors/gadgets.toml")
        (self.actors / "gadgets.toml").unlink()
        self.profile.unlink()
        self.blocked(self.stop(PROFILE, snapshot=False, STUB_MODE="valid"), "actors/widgets.toml")

    def test_stop_allows_scope_only_change(self):
        self.assertEqual(self.start().returncode, 0)
        text = ACTOR_TOML.replace("# TODO: title, url", 'title = "title"\n\n[map.drop]\nfields = ["debug"]')
        self.profile.write_text(text.replace('query = "searchQuery"', 'query = "q"\nlimit = "maxItems"'))
        self.passed(self.stop(PROFILE, snapshot=False, STUB_MODE="valid"))
        self.assertEqual(list(self.snaproot.glob("*.json")), [], "snapshot deleted on allow")

    def test_stop_retry_never_traps(self):
        self.assertEqual(self.start().returncode, 0)
        self.profile.write_text(ACTOR_TOML.replace('"1.0.4"', '"2.0.0"'), encoding="utf-8")
        r = self.stop(PROFILE, active=True, snapshot=False, STUB_MODE="valid")
        self.assertEqual(r.returncode, 0, r.stderr)
        msg = self.system_message(r)  # stderr on exit 0 reaches nobody: the operator gets a systemMessage
        for part in ("actors/widgets.toml", "build", "not validated", "git diff actors/"):
            self.assertIn(part, msg)
        self.assertEqual(list(self.snaproot.glob("*.json")), [], "snapshot released on the allowed stop")

    def test_stop_without_snapshot_blocks_once(self):
        r = self.stop(PROFILE, snapshot=False, STUB_MODE="valid")
        self.blocked(r, "snapshot")
        r = self.stop(PROFILE, active=True, snapshot=False, STUB_MODE="valid")
        self.assertEqual(r.returncode, 0, r.stderr)
        msg = self.system_message(r)
        for part in ("snapshot", "not validated", "git diff actors/"):
            self.assertIn(part, msg)

    def test_substart_errors_never_block(self):
        r = self.start(agent_id="")  # no usable id: note, exit 0 (the stop then blocks once for the missing snapshot)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    def test_stop_names_a_type_only_change(self):
        """1 -> 1.0 is equal in Python; the stop gate must still see it AND name the key."""
        self.profile.write_text(ACTOR_TOML.replace("cap_usd_per_run = 0.50", "cap_usd_per_run = 1"), encoding="utf-8")
        self.assertEqual(self.start().returncode, 0)
        self.profile.write_text(ACTOR_TOML.replace("cap_usd_per_run = 0.50", "cap_usd_per_run = 1.0"), encoding="utf-8")
        self.blocked(self.stop(PROFILE, snapshot=False, STUB_MODE="valid"), "cost.cap_usd_per_run")

    def test_a_symlinked_snapshot_dir_is_refused(self):
        """$TMPDIR/apify-harness-<uid> must be a real directory we own: a planted symlink gets no snapshot."""
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        self.snapdir.mkdir()
        self.snaproot.symlink_to(elsewhere)
        r = self.start()
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        self.assertIn("snapshot", r.stderr)
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.blocked(self.stop(PROFILE, snapshot=False, STUB_MODE="valid"), "snapshot")

    def test_a_removed_harness_still_releases_the_snapshot(self):
        self.assertEqual(self.start().returncode, 0)
        self.assertEqual(len(list(self.snaproot.glob("*.json"))), 1)
        (self.proj / "harness.toml").unlink()
        self.passed(self.stop(PROFILE, snapshot=False))
        self.assertEqual(list(self.snaproot.glob("*.json")), [])

    def test_matchers_cover_every_name_the_edit_gate_accepts(self):
        hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        for event in ("SubagentStart", "SubagentStop"):
            matcher = re.compile(hooks[event][0]["matcher"])
            for name in ("apify-harness:profile-author", "profile-author"):
                self.assertTrue(matcher.search(name), (event, name))
            self.assertFalse(matcher.search("other:profile-author"), event)


class AuthorEditTypes(Hook):
    """Review fix: Python equality hides TOML type changes (True == 1, 1 == 1.0, a date vs its string)."""

    def variant(self, old, new):
        self.profile.write_text(ACTOR_TOML.replace(old, new), encoding="utf-8")

    def test_int_to_bool_is_blocked(self):
        self.variant("cap_usd_per_run = 0.50", "cap_usd_per_run = 1")
        self.blocked(self.author_edit(self.profile, "cap_usd_per_run = 1", "cap_usd_per_run = true"), "cost")

    def test_int_to_float_is_blocked(self):
        self.variant("cap_usd_per_run = 0.50", "cap_usd_per_run = 1")
        self.blocked(self.author_edit(self.profile, "cap_usd_per_run = 1", "cap_usd_per_run = 1.0"), "cost")

    def test_string_to_same_looking_date_is_blocked(self):
        self.variant('record = "widget.v1"', 'record = "widget.v1"\nreleased = "1979-05-27"')
        self.blocked(self.author_edit(self.profile, 'released = "1979-05-27"', "released = 1979-05-27"), "released")


class AuthorEditPaths(Hook):
    def test_dotdot_path_is_blocked(self):
        self.blocked(self.author_edit(f"{self.actors}/../harness.toml", "widgets", "x"), "actors/<slug>.toml")

    def test_symlinked_profile_is_blocked(self):
        (self.actors / "evil.toml").symlink_to(self.proj / "harness.toml")
        self.blocked(self.author_edit(self.actors / "evil.toml", "widgets", "x"), "actors/<slug>.toml")

    def test_replace_all_in_scope_is_allowed(self):
        text = ACTOR_TOML.replace('id = "id"', 'id = "id|lower"\nname = "name|lower"')
        self.profile.write_text(text, encoding="utf-8")
        self.passed(self.author_edit(self.profile, "|lower", "|first", replace_all=True))

    def test_replace_all_out_of_scope_is_blocked(self):
        text = ACTOR_TOML.replace('id = "id"', 'id = "id"\ncap = "const(0.50)"')
        self.profile.write_text(text, encoding="utf-8")
        self.blocked(self.author_edit(self.profile, "0.50", "0.75", replace_all=True), "cost")


if __name__ == "__main__":
    unittest.main()
