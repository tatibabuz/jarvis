"""Phase B — single-task flow, workspace lock, approvals, ownership, Telegram approvals and
same-profile session continuation. Writer and Reviewer are tests/fake_claude.py ("flow" mode)
running as real subprocesses through the real adapter, sandbox and evidence collection,
against a disposable fixture repository.
"""
from __future__ import annotations
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals, task_flow as tf, workspace_lock as wl  # noqa: E402
from core import claude_cli as cc  # noqa: E402
from core.audit import tail_events  # noqa: E402
from core.claude_sessions import encode_project_dir  # noqa: E402
from core.db import connect  # noqa: E402
from core.guards import GuardViolation  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import OwnershipError, ProjectState, set_ownership  # noqa: E402
from core.task_contract import TaskContract  # noqa: E402
from core.telegram import TelegramNotifier  # noqa: E402
from helpers import (CRITERIA, FAKE, SUBTRACT_CALC, SUBTRACT_TEST, contract_data, git, make_repo,  # noqa: E402
                     verdict)

REPORT = {"summary": "added subtract", "changed_files": ["src/calc.py", "tests/test_calc.py"],
          "tests_run": [{"command": "python -m unittest", "outcome": "passed"}],
          "acceptance_status": [{"criterion": c, "status": "done", "note": ""} for c in CRITERIA],
          "remaining_work": [], "risks": [], "blocked_reasons": []}
GOOD_WRITE = {"writes": {"src/calc.py": SUBTRACT_CALC, "tests/test_calc.py": SUBTRACT_TEST}, "report": REPORT}


class FakeHttp:
    def __init__(self):
        self.posts = []

    def post(self, url, data=None):
        self.posts.append((url, data))
        return mock.Mock(json=lambda: {"ok": True, "result": []})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-flow-test-"))
        self.repo, self.base = make_repo(self.tmp)
        self.contract = TaskContract(**contract_data(self.base))
        self.conn = connect(self.tmp / "state" / "jarvis.db")
        self.pa_dir, self.pb_dir = self.tmp / "profile-a", self.tmp / "profile-b"
        self.pa_dir.mkdir()
        self.pb_dir.mkdir()
        self.writer = cc.ClaudeProfile(name="primary", config_dir=self.pa_dir)
        self.reviewer = cc.ClaudeProfile(name="secondary", config_dir=self.pb_dir)
        self.calls = self.tmp / "calls.jsonl"
        self.settings = tf.FlowSettings(
            command=FAKE, registered_repos=[], runs_dir=self.tmp / "runs", reviews_dir=self.tmp / "reviews",
            sandbox_root=self.tmp / "sandbox",
            session_dirs=[("primary", self.pa_dir / "projects"), ("secondary", self.pb_dir / "projects")],
            test_timeout_s=120, max_corrections=1)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def plan_env(self, writer_steps, reviewer_steps):
        return {"JARVIS_FAKE_SCENARIO": "flow", "JARVIS_FAKE_STATE": str(self.tmp / "fake_state.json"),
                "JARVIS_FAKE_CALLS": str(self.calls),
                "JARVIS_FAKE_PLAN": json.dumps({"writer": writer_steps, "reviewer": reviewer_steps})}

    def propose_and_approve(self, contract=None):
        p = tf.propose(self.conn, contract or self.contract, self.repo, "primary", "secondary")
        ok, _ = approvals.answer(self.conn, p.approval_id, p.nonce, "approve", "owner", "cli")
        self.assertTrue(ok)
        return p

    def run_flow(self, p, writer_steps, reviewer_steps, notifier=None):
        with mock.patch.dict(os.environ, self.plan_env(writer_steps, reviewer_steps)):
            return tf.run(self.conn, p.task_run_id, self.writer, self.reviewer, self.settings, notifier)

    def call_log(self):
        return [json.loads(l) for l in self.calls.read_text(encoding="utf-8").splitlines()] if self.calls.exists() \
            else []

    def ownership(self):
        return ProjectState.load(self.conn, "fixture").ownership


class TieredTestTests(Base):
    """Owner decision 2026-10-25: quick tests after every turn, the full set once before acceptance; a failed test is
    run again once; a stop says why (the Reviewer's own summary, the failed tests)."""
    UNIT = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]

    def contract_with(self, full_extra):
        return TaskContract(**contract_data(self.base, quick_test_commands=[self.UNIT],
                                            required_test_commands=[self.UNIT, *full_extra]))

    def test_the_full_set_runs_once_before_acceptance(self):
        p = self.propose_and_approve(self.contract_with([[sys.executable, "-c", "print('slow suite ok')"]]))
        out = self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])
        self.assertEqual(out.status, "ACCEPTED", out.detail)
        cps = tf.checkpoints(self.conn, p.task_run_id)
        self.assertEqual([c["stage"] for c in cps], ["APPROVED", "BASELINE", "WRITER_DONE", "EVIDENCE", "REVIEW",
                                                      "FULL_TESTS", "FINAL"])
        self.assertTrue(next(c for c in cps if c["stage"] == "FULL_TESTS")["tests_passed"])

    def test_a_full_set_failure_goes_back_to_the_writer_then_stops_saying_which_test(self):
        fail = [sys.executable, "-c", "import sys; print('AssertionError: unexpected request /favicon.ico'); "
                                      "sys.exit(1)"]
        p = self.propose_and_approve(self.contract_with([fail]))
        out = self.run_flow(p, [GOOD_WRITE] * 4, [{"verdict": verdict()}] * 4)
        self.assertEqual(out.status, "BLOCKED", out.detail)
        self.assertTrue(out.detail.startswith("full verification failed: "), out.detail)
        self.assertIn("failed twice", out.detail)
        self.assertIn("AssertionError: unexpected request /favicon.ico", out.detail)
        writers = [c for c in self.call_log() if c["role"] == "writer"]
        self.assertIn("the full test run before acceptance failed", writers[1]["stdin"])

    def test_a_reviewer_block_tells_its_own_reason(self):
        p = self.propose_and_approve()
        out = self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict("BLOCK", summary_tr="Testlerden biri ilgisiz bir "
                                                                                   "sebeple kırıldı.")}])
        self.assertEqual(out.status, "BLOCKED")
        self.assertEqual(out.detail, "Reviewer: Testlerden biri ilgisiz bir sebeple kırıldı.")


class HappyPathTests(Base):
    def test_single_task_accepted_without_commit_or_next_task(self):
        p = self.propose_and_approve()
        self.assertEqual(self.ownership(), O.HANDOFF_OFFERED)
        http = FakeHttp()
        out = self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}], TelegramNotifier("t", "1", http))
        self.assertEqual((out.status, out.decision, out.attempts), ("ACCEPTED", "PASS", 1), out.detail)
        self.assertTrue(out.tests_passed)
        self.assertEqual(out.changed_files, ["src/calc.py", "tests/test_calc.py"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)          # no commit
        self.assertEqual(self.ownership(), O.HANDOFF_READY)
        self.assertIsNone(wl.current(self.conn, self.repo))                        # lock released
        self.assertEqual(approvals.get(self.conn, p.approval_id).status, "USED")
        stages = [c["stage"] for c in tf.checkpoints(self.conn, p.task_run_id)]
        self.assertEqual(stages, ["APPROVED", "BASELINE", "WRITER_DONE", "EVIDENCE", "REVIEW", "FINAL"])
        roles = [c["role"] for c in self.call_log()]
        self.assertEqual(roles, ["writer", "reviewer"])
        self.assertIn(str(self.pa_dir), out.handback["resume_command"])
        self.assertIn(out.writer_session, out.handback["resume_command"])
        self.assertIn("Commit, push veya sonraki görev yapılmadı.", http.posts[-1][1]["text"])
        with self.assertRaises(tf.TaskFlowError):  # never started twice
            self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])

    def test_writer_runs_in_workspace_reviewer_in_snapshot_with_separate_profiles(self):
        p = self.propose_and_approve()
        self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])
        w, r = self.call_log()
        self.assertEqual(os.path.normcase(w["cwd"]), os.path.normcase(str(self.repo.resolve())))
        self.assertTrue(r["cwd"].endswith("input"))
        self.assertIn("acceptEdits", w["argv"])
        self.assertIn("--restricted", r["argv"])
        rows = self.conn.execute("SELECT role, profile FROM claude_runs ORDER BY started_at").fetchall()
        self.assertEqual([tuple(x) for x in rows], [("writer", "primary"), ("reviewer", "secondary")])
        denied = w["argv"][w["argv"].index("--disallowed-tools") + 1]
        for rule in ("Bash(git push:*)", "Bash(git commit:*)", "Edit(PROJECT_STATUS.md)", "Write(PROJECT_STATUS.md)"):
            self.assertIn(rule, denied)

    def test_test_command_is_pre_approved_in_the_exact_form_the_prompt_gives(self):
        # Finding B: a backslash Windows path cannot run in Claude Code's POSIX Bash, so the Writer
        # rewrote it and was denied. Rule and prompt now carry one bash-ready string, nothing wider.
        from core.writer import bash_command, build_prompt, permission_rules
        exe = r"C:\Program Files\Py\python.exe"
        c = self.contract.model_copy(update={"required_test_commands": [[exe, "-m", "unittest", "-s", r"tests\unit"]]})
        cmd = bash_command(c.required_test_commands[0])
        self.assertEqual(cmd, "'C:/Program Files/Py/python.exe' -m unittest -s 'tests\\unit'")  # only abs paths change
        allowed, _ = permission_rules(c)
        self.assertEqual([a for a in allowed if not a.startswith("Bash(git ")], [f"Bash({cmd}:*)"])
        self.assertIn(json.dumps(cmd), build_prompt(c, None))
        self.assertEqual(len([a for a in allowed if a.startswith("Bash(")]), 1 + 4)  # tests + 4 read-only git


class GateTests(Base):
    def test_no_approval_no_run(self):
        p = tf.propose(self.conn, self.contract, self.repo, "primary", "secondary")
        with self.assertRaises(approvals.ApprovalError):
            self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])
        self.assertEqual(self.call_log(), [])
        self.assertEqual(git(self.repo, "status", "--porcelain", "--untracked-files=no"), "")

    def test_rejected_and_expired_approvals(self):
        p = tf.propose(self.conn, self.contract, self.repo, "primary", "secondary")
        approvals.answer(self.conn, p.approval_id, p.nonce, "reject", "owner", "cli")
        with self.assertRaises(approvals.ApprovalError):
            self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])
        later = datetime.now(timezone.utc) + timedelta(hours=2)
        aid, nonce = approvals.create(self.conn, "fixture", "x", "s", "r", "c", ttl_s=60)
        ok, msg = approvals.answer(self.conn, aid, nonce, "approve", "owner", "cli", now=later)
        self.assertFalse(ok)
        self.assertEqual(approvals.get(self.conn, aid).status, "EXPIRED")

    def test_blocked_contract_is_never_offered(self):
        c = TaskContract(**contract_data(self.base, acceptance_criteria=[],
                                         blocked_pending_human=["acceptance criteria not provided by owner"]))
        p = tf.propose(self.conn, c, self.repo, "primary", "secondary")
        self.assertEqual((p.status, p.approval_id), ("BLOCKED", None))
        self.assertEqual(self.ownership(), O.HUMAN_ACTIVE)

    def test_profiles_must_match_the_approved_proposal(self):
        p = self.propose_and_approve()
        with self.assertRaises(tf.TaskFlowError):
            with mock.patch.dict(os.environ, self.plan_env([GOOD_WRITE], [{"verdict": verdict()}])):
                tf.run(self.conn, p.task_run_id, self.reviewer, self.writer, self.settings)
        self.assertEqual(approvals.get(self.conn, p.approval_id).status, "APPROVED")  # not consumed

    def test_dirty_workspace_is_refused(self):
        p = self.propose_and_approve()
        (self.repo / "src" / "calc.py").write_text("# human edit\n")
        out = self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])
        self.assertEqual(out.status, "BLOCKED")
        self.assertIn("baseline", out.detail)
        self.assertEqual(self.call_log(), [])
        self.assertEqual(self.ownership(), O.HUMAN_ACTIVE)

    def test_interactive_session_blocks_takeover(self):
        folder = self.pb_dir / "projects" / encode_project_dir(self.repo)
        folder.mkdir(parents=True)
        (folder / "11111111-2222-3333-4444-555555555555.jsonl").write_text("{}\n")
        p = self.propose_and_approve()
        out = self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])
        self.assertEqual(out.status, "BLOCKED")
        self.assertIn("InteractiveSessionActive", out.detail)
        self.assertEqual(self.call_log(), [])

    def test_shared_workspace_lock_contention(self):
        wl.acquire(self.conn, self.repo, "human-or-other-jarvis", "fixture:OTHER", pid=os.getpid())
        p = self.propose_and_approve()
        out = self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])
        self.assertEqual(out.status, "BLOCKED")
        self.assertIn("LockHeld", out.detail)
        self.assertEqual(self.call_log(), [])
        self.assertEqual(wl.current(self.conn, self.repo).holder, "human-or-other-jarvis")

    def test_new_task_needs_owner_to_take_control_back(self):
        p = self.propose_and_approve()
        self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])
        with self.assertRaises(tf.TaskFlowError):
            tf.propose(self.conn, self.contract, self.repo, "primary", "secondary")
        set_ownership(self.conn, "fixture", O.HUMAN_ACTIVE, "owner acknowledged handback")


class LoopTests(Base):
    def test_revise_then_pass_continues_same_profile_session_forked(self):
        p = self.propose_and_approve()
        partial = {"writes": {"src/calc.py": SUBTRACT_CALC}, "report": REPORT}
        fix = {"writes": {"tests/test_calc.py": SUBTRACT_TEST}, "report": REPORT}
        out = self.run_flow(p, [partial, fix], [{"verdict": verdict("REVISE", next_instruction="Add the test.")},
                                                {"verdict": verdict()}])
        self.assertEqual((out.status, out.attempts), ("ACCEPTED", 2), out.detail)
        w1, _, w2, _ = self.call_log()
        first = w1["argv"][w1["argv"].index("--session-id") + 1]
        self.assertEqual(w2["argv"][w2["argv"].index("--resume") + 1], first)
        self.assertIn("--fork-session", w2["argv"])
        self.assertNotEqual(w2["argv"][w2["argv"].index("--session-id") + 1], first)
        self.assertIn("CORRECTION", w2["stdin"])
        self.assertIn("Add the test.", w2["stdin"])

    def test_correction_limit_blocks(self):
        p = self.propose_and_approve()
        step = {"writes": {"src/calc.py": SUBTRACT_CALC}, "report": REPORT}
        out = self.run_flow(p, [step], [{"verdict": verdict("REVISE", next_instruction="Add the test.")}])
        self.assertEqual((out.status, out.attempts), ("BLOCKED", 2))
        self.assertIn("correction limit", out.detail)
        self.assertEqual(self.ownership(), O.WAITING_APPROVAL)

    def test_usage_limit_pauses_and_preserves_work(self):
        p = self.propose_and_approve()
        out = self.run_flow(p, [{"fail": "usage_limit"}], [{"verdict": verdict()}])
        self.assertEqual(out.status, "PAUSED_LIMIT")
        self.assertEqual(self.ownership(), O.PAUSED_RATE_LIMIT)
        self.assertEqual([c["role"] for c in self.call_log()], ["writer"])  # no review, no retry loop
        self.assertIsNone(wl.current(self.conn, self.repo))

    def test_protected_file_change_is_stop_even_if_reviewer_passes(self):
        p = self.propose_and_approve()
        bad = {"writes": {**GOOD_WRITE["writes"], "PROJECT_STATUS.md": "overwritten"}, "report": REPORT}
        out = self.run_flow(p, [bad], [{"verdict": verdict()}])
        self.assertEqual(out.status, "STOPPED")
        self.assertEqual(self.ownership(), O.BLOCKED)

    def test_writer_commit_is_stop(self):
        p = self.propose_and_approve()
        out = self.run_flow(p, [{**GOOD_WRITE, "git_commit": True}], [{"verdict": verdict()}])
        self.assertEqual(out.status, "STOPPED")

    def test_writer_blocked_reasons_skip_review(self):
        p = self.propose_and_approve()
        rep = {**REPORT, "blocked_reasons": ["pricing decision needed"]}
        out = self.run_flow(p, [{"writes": {}, "report": rep}], [{"verdict": verdict()}])
        self.assertEqual(out.status, "BLOCKED")
        self.assertEqual([c["role"] for c in self.call_log()], ["writer"])

    def test_checkpoints_are_append_only(self):
        p = self.propose_and_approve()
        self.run_flow(p, [GOOD_WRITE], [{"verdict": verdict()}])
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("DELETE FROM task_checkpoints")


class ResumeGuardTests(Base):
    def writer_run(self, profile, persist=True, resume=None):
        env = self.plan_env([GOOD_WRITE], [{"verdict": verdict()}])
        with mock.patch.dict(os.environ, env):
            return cc.run(self.conn, cc.RunRequest(project_id="fixture", role="writer", profile=profile,
                                                   cwd=self.repo.resolve(), prompt="x", tools=["Read"],
                                                   persist_session=persist, resume_session_id=resume),
                          command=FAKE, registered_repos=[], runs_dir=self.tmp / "runs")

    def test_cross_profile_resume_rejected(self):
        first = self.writer_run(self.writer)
        with self.assertRaises(GuardViolation) as ctx:
            self.writer_run(self.reviewer, resume=first.session_id)
        self.assertIn("cross-profile", str(ctx.exception))
        self.assertTrue(self.writer_run(self.writer, resume=first.session_id).ok)  # same profile is fine

    def test_unknown_unpersisted_or_missing_session_rejected(self):
        with self.assertRaises(GuardViolation):
            self.writer_run(self.writer, resume="11111111-2222-3333-4444-555555555555")
        eph = self.writer_run(self.writer, persist=False)
        with self.assertRaises(GuardViolation):
            self.writer_run(self.writer, resume=eph.session_id)
        kept = self.writer_run(self.writer)
        cc.session_file(self.writer, self.repo.resolve(), kept.session_id).unlink()
        with self.assertRaises(GuardViolation):
            self.writer_run(self.writer, resume=kept.session_id)


class LockTests(Base):
    def test_stale_lock_requires_expired_lease_and_dead_pid(self):
        past = datetime.now(timezone.utc) - timedelta(hours=3)
        wl.acquire(self.conn, self.repo, "old", "fixture:T", pid=99999, lease_s=60, now=past)
        with self.assertRaises(wl.LockHeld):  # lease expired but holder still alive
            wl.acquire(self.conn, self.repo, "new", "fixture:T", alive=lambda pid: True)
        wl.acquire(self.conn, self.repo, "new", "fixture:T", alive=lambda pid: False)
        self.assertEqual(wl.current(self.conn, self.repo).holder, "new")
        self.assertIn("lock_stale_recovered", [e["type"] for e in tail_events(self.conn)])

    def test_live_lease_never_preempted_and_force_release_audited(self):
        wl.acquire(self.conn, self.repo, "a", "fixture:T", pid=99999)
        with self.assertRaises(wl.LockHeld):
            wl.acquire(self.conn, self.repo, "b", "fixture:T", alive=lambda pid: False)
        self.assertFalse(wl.release(self.conn, self.repo, "b"))
        wl.force_release(self.conn, self.repo, "owner", "test")
        self.assertIsNone(wl.current(self.conn, self.repo))

    def test_jarvis_sessions_are_not_interactive(self):
        folder = self.pa_dir / "projects" / encode_project_dir(self.repo)
        folder.mkdir(parents=True)
        (folder / "aaaaaaaa-0000-0000-0000-000000000000.jsonl").write_text("{}")
        old = folder / "bbbbbbbb-0000-0000-0000-000000000000.jsonl"
        old.write_text("{}")
        os.utime(old, (time.time() - 7200, time.time() - 7200))
        dirs = [("primary", self.pa_dir / "projects")]
        self.assertEqual(wl.interactive_sessions(self.repo, dirs, {"aaaaaaaa-0000-0000-0000-000000000000"}), [])
        self.assertEqual(len(wl.interactive_sessions(self.repo, dirs, set())), 1)


class ApprovalAndTelegramTests(Base):
    def test_single_use_scope_nonce_and_voice(self):
        aid, nonce = approvals.create(self.conn, "fixture", "start_task", "s1", "r", "c", risk="high")
        self.assertFalse(approvals.answer(self.conn, aid, "forged", "approve", "x", "cli")[0])
        self.assertFalse(approvals.answer(self.conn, aid, nonce, "approve", "x", "voice")[0])
        self.assertTrue(approvals.answer(self.conn, aid, nonce, "approve", "x", "cli")[0])
        self.assertFalse(approvals.answer(self.conn, aid, nonce, "approve", "x", "cli")[0])  # replay
        with self.assertRaises(approvals.ApprovalError):
            approvals.consume(self.conn, aid, "start_task", "other-scope")
        approvals.consume(self.conn, aid, "start_task", "s1")
        with self.assertRaises(approvals.ApprovalError):
            approvals.consume(self.conn, aid, "start_task", "s1")
        stored = self.conn.execute("SELECT * FROM approvals").fetchone()
        self.assertNotIn(nonce, json.dumps(dict(stored)))

    def test_telegram_buttons_allowlist_and_dedupe(self):
        http = FakeHttp()
        n = TelegramNotifier("t", "1", http)
        p = tf.propose(self.conn, self.contract, self.repo, "primary", "secondary", notifier=n)
        markup = json.loads(http.posts[-1][1]["reply_markup"])
        approve_data = markup["inline_keyboard"][0][0]["callback_data"]

        def upd(uid, sender, data, chat="private", chat_id=1):
            return {"update_id": uid, "callback_query": {"id": f"q{uid}", "data": data, "from": {"id": sender},
                                                         "message": {"chat": {"type": chat, "id": chat_id}}}}
        log = n.process_updates(self.conn, [upd(1, 666, approve_data), upd(2, 42, approve_data, chat="group"),
                                            upd(4, 42, approve_data, chat_id=999)],  # allowed user, other chat
                                allowed_user_ids={42})
        self.assertEqual(approvals.get(self.conn, p.approval_id).status, "PENDING")
        self.assertTrue(all("Yetkisiz" in l for l in log))
        n.process_updates(self.conn, [upd(5, 42, approve_data)], allowed_user_ids={42})
        self.assertEqual(approvals.get(self.conn, p.approval_id).status, "APPROVED")
        self.assertIn("duplicate", n.process_updates(self.conn, [upd(5, 42, approve_data)], {42})[0])
        self.assertIn("zaten", n.process_updates(self.conn, [upd(6, 42, approve_data)], {42})[0])  # reused button
        self.assertIn("telegram_unauthorized", [e["type"] for e in tail_events(self.conn)])

    def test_bot_token_never_reaches_logs_or_errors(self):
        import io
        import logging
        import httpx
        from core.telegram import TelegramError
        token = "123456789:" + "A" * 35
        buf = io.StringIO()
        handler = logging.StreamHandler(buf)
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            ok = TelegramNotifier(token, "1", httpx.Client(transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"ok": True, "result": []}))))
            self.assertTrue(ok.send(self.conn, "k1", "t", ["x"]))

            def boom(req):
                raise httpx.ConnectError(f"cannot reach {req.url}", request=req)
            bad = TelegramNotifier(token, "1", httpx.Client(transport=httpx.MockTransport(boom)))
            with self.assertRaises(TelegramError) as cm:
                bad.poll_once(self.conn, {42})
            self.assertNotIn(token, str(cm.exception))
            self.assertIsNone(cm.exception.__cause__)
            self.assertFalse(bad.send(self.conn, "k2", "t", ["x"]))  # send swallows, records undelivered
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        self.assertNotIn(token, buf.getvalue())
        self.assertNotIn(token.split(":")[1], buf.getvalue())

    def test_cli_log_filter_redacts_tokens(self):
        import logging
        import jarvis
        rec = logging.LogRecord("x", logging.INFO, __file__, 1, "url=%s", ("https://h/bot123456789:" + "B" * 35 + "/m",),
                                None)
        jarvis._RedactFilter().filter(rec)
        self.assertNotIn("B" * 35, rec.getMessage())

    def test_illegal_ownership_transition(self):
        with self.assertRaises(OwnershipError):
            set_ownership(self.conn, "fixture", O.JARVIS_RUNNING, "skip authorization")


if __name__ == "__main__":
    unittest.main()
