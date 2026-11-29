"""Phase B — Claude Code CLI adapter tests. A real subprocess (tests/fake_claude.py) stands in
for Claude Code, so timeout/kill, stdin, env and stream parsing are exercised for real
without spending any Claude usage.

Run: .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""
from __future__ import annotations
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import claude_cli as cc  # noqa: E402
from core.audit import tail_events  # noqa: E402
from core.db import connect  # noqa: E402
from core.guards import GuardViolation  # noqa: E402

FAKE = [sys.executable, str(ROOT / "tests" / "fake_claude.py")]
SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}
POISON_ENV = {"ANTHROPIC_API_KEY": "sk-ant-poisonpoisonpoison0001", "OPENAI_API_KEY": "sk-poisonpoisonpoison0002",
              "ANTHROPIC_BASE_URL": "http://127.0.0.1:9/omniroute", "CLAUDECODE": "1",
              "CLAUDE_CODE_MESSAGING_SOCKET": r"\\.\pipe\parent", "CLAUDE_CONFIG_DIR": r"C:\parent-profile",
              "CLAUDE_CODE_USE_BEDROCK": "1"}


def pid_alive(pid: int) -> bool:
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    return str(pid) in out


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-cc-test-"))
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.target_repo = self.tmp / "registered-target"
        self.target_repo.mkdir()
        self.profile_dir = self.tmp / "profile-b"
        self.profile_dir.mkdir()
        self.profile = cc.ClaudeProfile(name="secondary", config_dir=self.profile_dir)
        self.record = self.tmp / "record.json"
        self.runs = self.tmp / "runs"
        self.conn = connect(self.tmp / "state" / "jarvis.db")

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, **over) -> cc.RunRequest:
        data = dict(project_id="fixture", role="probe", profile=self.profile, cwd=self.work,
                    prompt="Say done.", tools=["Read"], timeout_s=20)
        data.update(over)
        return cc.RunRequest(**data)

    def run_fake(self, scenario: str, extra_env: dict | None = None, **req_over) -> cc.RunOutcome:
        env = {"JARVIS_FAKE_SCENARIO": scenario, "JARVIS_FAKE_RECORD": str(self.record), **(extra_env or {})}
        with mock.patch.dict(os.environ, env):
            return cc.run(self.conn, self.req(**req_over), command=FAKE,
                          registered_repos=[self.target_repo], runs_dir=self.runs)

    def recorded(self) -> dict:
        return json.loads(self.record.read_text(encoding="utf-8"))

    def row(self, run_id: str) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM claude_runs WHERE run_id = ?", (run_id,)).fetchone()


class InvocationTests(Base):
    def test_success_records_evidence_row_and_audit(self):
        out = self.run_fake("success")
        self.assertTrue(out.ok, out.detail)
        self.assertIsNone(out.failure)
        self.assertEqual(out.result_text, "done")
        self.assertEqual(out.init_tools, ["Read"])
        for name in ("request.json", "prompt.txt", "events.jsonl", "stderr_tail.txt", "result.json"):
            self.assertTrue((out.evidence_dir / name).is_file(), name)
        row = self.row(out.run_id)
        self.assertEqual((row["status"], row["exit_code"], row["session_id"], row["profile"]),
                         ("SUCCEEDED", 0, out.session_id, "secondary"))
        ev = [e for e in tail_events(self.conn, "fixture") if e["type"] == "claude_run"]
        self.assertEqual(ev[-1]["run_id"], out.run_id)

    def test_prompt_on_stdin_and_explicit_flags(self):
        out = self.run_fake("success", prompt="SECRET-TASK-TEXT do the thing")
        rec = self.recorded()
        self.assertEqual(rec["stdin"], "SECRET-TASK-TEXT do the thing")
        self.assertNotIn("SECRET-TASK-TEXT", " ".join(rec["argv"]))
        argv = rec["argv"]
        for flag in ("-p", "--strict-mcp-config", "--verbose"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertEqual(argv[argv.index("--permission-prompts") + 1], "none")
        self.assertEqual(argv[argv.index("--tools") + 1], "Read")
        self.assertEqual(argv[argv.index("--session-id") + 1], out.session_id)
        self.assertEqual(os.path.normcase(rec["cwd"]), os.path.normcase(str(self.work.resolve())))

    def test_no_api_key_or_parent_claude_env_inherited(self):
        self.run_fake("success", extra_env=POISON_ENV)
        rec = self.recorded()
        leaked = [k for k in rec["env_keys"] if k.upper().startswith(("ANTHROPIC_", "OPENAI_", "CLAUDE"))
                  and k.upper() != "CLAUDE_CONFIG_DIR"]
        self.assertEqual(leaked, [])
        self.assertEqual(rec["claude_config_dir"], str(self.profile_dir))
        self.assertIn("GIT_CEILING_DIRECTORIES", rec["env_keys"])

    def test_git_discovery_cannot_climb_above_working_dir(self):
        """A working dir nested inside another repository must not be treated as part of it."""
        outer = self.tmp / "outer"
        (outer / "nested").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(outer)], check=True)
        env = cc.run_env(self.req(cwd=outer / "nested"))
        r = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=outer / "nested", env=env,
                           capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)

    def test_default_profile_unsets_config_dir(self):
        self.run_fake("success", extra_env=POISON_ENV, profile=cc.ClaudeProfile(name="primary"))
        self.assertIsNone(self.recorded()["claude_config_dir"])

    def test_structured_output(self):
        out = self.run_fake("success_schema", json_schema=SCHEMA)
        self.assertTrue(out.ok)
        self.assertEqual(out.structured_output, {"ok": True})
        argv = self.recorded()["argv"]
        self.assertEqual(json.loads(argv[argv.index("--json-schema") + 1]), SCHEMA)

    def test_missing_structured_output_is_invalid(self):
        out = self.run_fake("schema_missing", json_schema=SCHEMA)
        self.assertEqual(out.failure, cc.FailureClass.INVALID_OUTPUT)
        self.assertFalse(out.ok)

    def test_permission_denial_is_reported(self):
        out = self.run_fake("denied_write")
        self.assertEqual(out.permission_denials[0]["tool_name"], "Write")


class GuardTests(Base):
    def test_registered_repo_and_subdir_refused_before_start(self):
        (self.target_repo / "sub").mkdir()
        for cwd in (self.target_repo, self.target_repo / "sub"):
            with self.assertRaises(GuardViolation):
                self.run_fake("success", cwd=cwd)
        self.assertFalse(self.record.exists())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM claude_runs").fetchone()[0], 0)

    def test_sibling_with_common_prefix_allowed(self):
        sibling = self.tmp / "registered-target-other"
        sibling.mkdir()
        self.assertTrue(self.run_fake("success", cwd=sibling).ok)

    def test_missing_profile_dir_refused(self):
        with self.assertRaises(GuardViolation):
            self.run_fake("success", profile=cc.ClaudeProfile(name="ghost", config_dir=self.tmp / "nope"))
        self.assertFalse((self.tmp / "nope").exists())

    def test_bypass_permission_mode_not_accepted(self):
        with self.assertRaises(ValueError):
            self.req(permission_mode="bypassPermissions")

    def test_policy_violations_abort_and_kill(self):
        for scenario, needle in (("api_key_source", "apiKeySource"), ("extra_tools", "mcp__claude_ai_Gmail__send"),
                                 ("bypass_mode", "bypassPermissions"), ("wrong_session", "session id")):
            with self.subTest(scenario):
                t0 = time.monotonic()
                out = self.run_fake(scenario)
                self.assertEqual(out.failure, cc.FailureClass.POLICY_VIOLATION)
                self.assertIn(needle, out.detail)
                self.assertFalse(out.recoverable)
                self.assertLess(time.monotonic() - t0, 30)  # fake sleeps 60s unless killed
                pid = self.row(out.run_id)["pid"]
                self.assertFalse(pid_alive(pid))


class FailureClassificationTests(Base):
    def test_timeout_kills_process_tree(self):
        out = self.run_fake("hang", timeout_s=5)
        self.assertEqual(out.failure, cc.FailureClass.TIMEOUT)
        self.assertTrue(out.recoverable)
        self.assertFalse(pid_alive(self.row(out.run_id)["pid"]))
        self.assertLess(out.duration_s, 30)

    def test_usage_limit_from_structured_event(self):
        out = self.run_fake("usage_limit")
        self.assertEqual(out.failure, cc.FailureClass.USAGE_LIMIT)
        self.assertTrue(out.recoverable)
        self.assertIn("five_hour", out.detail)
        self.assertIn("resetsAt=", out.detail)
        self.assertEqual(self.row(out.run_id)["status"], "FAILED")

    def test_usage_limit_from_text_has_no_invented_reset(self):
        out = self.run_fake("usage_limit_text")
        self.assertEqual(out.failure, cc.FailureClass.USAGE_LIMIT)
        self.assertNotIn("resetsAt=", out.detail)

    def test_other_classes(self):
        cases = {"auth_401": (cc.FailureClass.AUTH_FAILURE, False),
                 "oauth_expired": (cc.FailureClass.AUTH_FAILURE, False),
                 "rate_429": (cc.FailureClass.RATE_LIMITED, True),
                 "overloaded": (cc.FailureClass.PROVIDER_ERROR, True),
                 "max_turns": (cc.FailureClass.MAX_TURNS, False),
                 "network": (cc.FailureClass.NETWORK, True),
                 "crash": (cc.FailureClass.CLI_ERROR, False),
                 "garbage": (cc.FailureClass.INVALID_OUTPUT, False)}
        for scenario, (failure, recoverable) in cases.items():
            with self.subTest(scenario):
                out = self.run_fake(scenario)
                self.assertEqual(out.failure, failure, out.detail)
                self.assertEqual(out.recoverable, recoverable)
                self.assertFalse(out.ok)

    def test_cli_not_found(self):
        with self.assertRaises(cc.ClaudeCliError) as ctx:
            cc.resolve_claude_command(which=lambda _: None)
        self.assertEqual(ctx.exception.failure, cc.FailureClass.CLI_NOT_FOUND)

    def test_npm_shim_resolves_to_native_exe(self):
        npm = self.tmp / "npm"
        native = npm / "node_modules" / "@anthropic-ai" / "claude-code" / "bin"
        native.mkdir(parents=True)
        (native / "claude.exe").write_bytes(b"")
        (npm / "claude.cmd").write_text("@echo off\n")
        self.assertEqual(cc.resolve_claude_command(which=lambda _: str(npm / "claude.cmd")),
                         [str(native / "claude.exe")])


class EvidenceTests(Base):
    def test_secrets_redacted_in_evidence(self):
        out = self.run_fake("secret_output", prompt="use token=promptsecret999 here")
        blob = "".join(p.read_text(encoding="utf-8") for p in out.evidence_dir.iterdir())
        for secret in ("sk-ant-abcdefghijklmnop", "supersecretvalue123", "promptsecret999"):
            self.assertNotIn(secret, blob)
        audit = json.dumps(tail_events(self.conn, "fixture"))
        self.assertNotIn("supersecretvalue123", audit)

    def test_event_log_is_bounded(self):
        out = self.run_fake("flood", max_event_bytes=20_000)
        self.assertTrue(out.ok)  # result event is still parsed after the cap
        self.assertTrue(out.events_truncated)
        self.assertLessEqual((out.evidence_dir / "events.jsonl").stat().st_size, 20_000 + 400)

    def test_interrupted_run_stays_visible(self):
        """The run row is durable before the process starts, so a Jarvis crash leaves an unfinished row."""
        seen = {}
        real_popen = subprocess.Popen

        def popen_then_crash(*a, **kw):
            p = real_popen(*a, **kw)
            seen["pid"] = p.pid
            raise KeyboardInterrupt  # Jarvis killed right after the child started
        with mock.patch.object(cc.subprocess, "Popen", popen_then_crash):
            with self.assertRaises(KeyboardInterrupt):
                self.run_fake("hang")
        cc.kill_tree(seen["pid"])
        rows = self.conn.execute("SELECT status, finished_at FROM claude_runs").fetchall()
        self.assertEqual([(r["status"], r["finished_at"]) for r in rows], [("STARTING", None)])


class AuthCheckTests(Base):
    def check(self, scenario: str, profile: cc.ClaudeProfile | None = None) -> cc.AuthStatus:
        env = {"JARVIS_FAKE_SCENARIO": scenario, "JARVIS_FAKE_RECORD": str(self.record), **POISON_ENV}
        with mock.patch.dict(os.environ, env):
            return cc.check_auth(profile or self.profile, command=FAKE)

    def test_subscription_profile_ok_without_leaking_identity(self):
        st = self.check("auth_ok")
        self.assertTrue(st.ok, st.detail)
        self.assertEqual((st.auth_method, st.subscription_type), ("claude.ai", "pro"))
        self.assertEqual(st.account_fingerprint, cc.account_fingerprint("owner@example.invalid"))
        self.assertNotIn("owner@", repr(st))
        leaked = [k for k in self.recorded()["env_keys"] if k.upper().startswith(("ANTHROPIC_", "OPENAI_"))]
        self.assertEqual(leaked, [])

    def test_default_profile_ok(self):
        self.assertTrue(self.check("auth_ok", cc.ClaudeProfile(name="primary")).ok)

    def test_logged_out_and_api_key_and_wrong_dir(self):
        self.assertEqual(self.check("auth_logged_out").failure, cc.FailureClass.AUTH_FAILURE)
        self.assertEqual(self.check("auth_api_key").failure, cc.FailureClass.POLICY_VIOLATION)
        self.assertEqual(self.check("auth_other_dir").failure, cc.FailureClass.WRONG_IDENTITY)

    def test_account_pin(self):
        good = cc.ClaudeProfile(name="secondary", config_dir=self.profile_dir,
                                expected_account_sha256=cc.account_fingerprint("Owner@Example.invalid"))
        bad = cc.ClaudeProfile(name="secondary", config_dir=self.profile_dir, expected_account_sha256="0" * 64)
        self.assertTrue(self.check("auth_ok", good).ok)
        self.assertEqual(self.check("auth_ok", bad).failure, cc.FailureClass.WRONG_IDENTITY)

    def test_missing_profile_dir_not_created(self):
        ghost = self.tmp / "ghost-profile"
        st = self.check("auth_ok", cc.ClaudeProfile(name="ghost", config_dir=ghost))
        self.assertEqual(st.failure, cc.FailureClass.AUTH_FAILURE)
        self.assertFalse(self.record.exists())  # Claude was never started
        self.assertFalse(ghost.exists())

    def test_profiles_file(self):
        f = self.tmp / "profiles.json"
        f.write_text(json.dumps({"profiles": [{"name": "primary", "config_dir": None},
                                              {"name": "secondary", "config_dir": "~/.claude-account-b"}]}))
        profiles = cc.load_profiles(f)
        self.assertEqual(profiles["primary"].effective_config_dir, Path.home() / ".claude")
        self.assertEqual(profiles["secondary"].effective_config_dir, Path.home() / ".claude-account-b")
        with self.assertRaises(ValueError):
            cc.ClaudeProfile(name="Bad Name")

    def test_shipped_profiles_file_is_valid(self):
        self.assertEqual(sorted(cc.load_profiles()), ["primary", "secondary"])


if __name__ == "__main__":
    unittest.main()
