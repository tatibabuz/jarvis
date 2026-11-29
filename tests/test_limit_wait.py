"""Phase C3: usage-limit waiting and bounded safe retry (real child processes, disposable repos).

The Writer hits a usage limit that Claude Code reports with a structured reset time a few seconds
ahead; Jarvis plans the wait from that time only, and `run_due` continues the task after it in a
fresh session on the same profile, only while Jarvis still owns the task.
"""
from __future__ import annotations
import json
import os
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import limit_wait as lw  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import set_ownership  # noqa: E402
from helpers import SUBTRACT_CALC, SUBTRACT_TEST, git, verdict  # noqa: E402
from test_task_flow import REPORT, Base as FlowBase  # noqa: E402

FINISH = {"writes": {"tests/test_calc.py": SUBTRACT_TEST}, "report": REPORT}


class Base(FlowBase):
    def setUp(self):
        super().setUp()
        self.policy = lw.WaitPolicy(reset_margin_s=0, transient_backoff_s=[0], packages_dir=self.tmp / "pk")
        self.profiles = {"primary": self.writer, "secondary": self.reviewer}

    def limit_step(self, in_s: int = 10, writes=True):
        self.reset = int(time.time()) + in_s
        return {**({"writes": {"src/calc.py": SUBTRACT_CALC}} if writes else {}), "fail": "usage_limit",
                "resets_at": self.reset}

    def start(self, writer_steps, reviewer_steps=None):
        """Original approved task; the same fake plan continues across the retry."""
        self.env = self.plan_env(writer_steps, reviewer_steps or [{"verdict": verdict()}])
        p = self.propose_and_approve()
        with mock.patch.dict(os.environ, self.env):
            out = tf.run(self.conn, p.task_run_id, self.writer, self.reviewer, self.settings, wait_policy=self.policy)
        return p, out

    def tick(self):
        with mock.patch.dict(os.environ, self.env):
            return lw.run_due(self.conn, self.profiles, self.settings, self.policy)

    def wait_past_reset(self):
        time.sleep(max(0.0, self.reset - time.time()) + 0.5)

    def writer_calls(self):
        return [c for c in self.call_log() if c["role"] == "writer"]

    def row(self, task_run_id):
        return tf._row(self.conn, task_run_id)


class UsageLimitWaitTests(Base):
    def test_waits_for_reported_reset_then_continues_in_a_fresh_session_and_accepts(self):
        p, out = self.start([self.limit_step(), FINISH])
        self.assertEqual(out.status, "PAUSED_LIMIT")
        r = self.row(p.task_run_id)
        self.assertEqual(r["resume_at"], datetime.fromtimestamp(self.reset, timezone.utc).isoformat())  # Claude's time
        self.assertTrue(r["resume_basis"].startswith("rate_limit_event:primary@"))
        self.assertEqual(self.ownership(), O.PAUSED_RATE_LIMIT)
        self.assertEqual(out.handback["resume_at"], r["resume_at"])

        self.assertEqual(self.tick(), [])                     # not due: nothing starts early
        self.assertEqual(len(self.writer_calls()), 1)
        self.wait_past_reset()
        res = self.tick()
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["status"], "ACCEPTED", res)
        retry = self.row(res[0]["started"])
        self.assertEqual((retry["kind"], retry["retry_of"], retry["retry_index"]), ("retry", p.task_run_id, 1))
        self.assertIsNone(retry["approval_id"])               # authorized by the original, used approval

        w1, w2 = self.writer_calls()
        self.assertNotIn("--resume", w2["argv"])               # fresh session ...
        self.assertEqual(Path(w2["config_dir"]), self.pa_dir)  # ... on the same, now available profile
        sid = lambda c: c["argv"][c["argv"].index("--session-id") + 1]
        self.assertNotEqual(sid(w1), sid(w2))
        self.assertIn("## CONTINUATION", w2["stdin"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)   # no commit
        self.assertEqual(self.ownership(), O.HANDOFF_READY)
        self.assertEqual(self.tick(), [])                     # no duplicate execution
        self.assertEqual(len(self.writer_calls()), 2)
        types = [e[0] for e in self.conn.execute("SELECT type FROM audit_log WHERE type LIKE 'limit_%'")]
        self.assertEqual(types, ["limit_wait_scheduled", "limit_retry_prepared"])

    def test_limit_without_a_reported_reset_time_is_probed_never_guessed(self):
        # Owner requirement 2026-10-21: no reset time is never a reason to give up; it is never guessed either.
        # The task is probed on a growing schedule (first after 1 h); nothing runs before that.
        before = datetime.now(timezone.utc)
        p, out = self.start([{"fail": "usage_limit_text"}])
        self.assertEqual((out.status, out.failure), ("PAUSED_LIMIT", "USAGE_LIMIT"))
        r = self.row(p.task_run_id)
        self.assertTrue(r["resume_basis"].startswith("probe:no reported reset time:3600s"), r["resume_basis"])
        wait = (datetime.fromisoformat(r["resume_at"]) - before).total_seconds()
        self.assertTrue(3600 <= wait < 3700, wait)
        self.assertEqual([x["task_run_id"] for x in lw.scheduled(self.conn)], [p.task_run_id])
        self.assertEqual(self.tick(), [])                     # not due: nothing starts early
        self.assertEqual(len(self.writer_calls()), 1)
        self.assertEqual(self.ownership(), O.PAUSED_RATE_LIMIT)

    def test_owner_taking_control_back_cancels_the_wait(self):
        p, _ = self.start([self.limit_step(), FINISH])
        set_ownership(self.conn, "fixture", O.HUMAN_ACTIVE, "owner handback-ack")
        self.wait_past_reset()
        res = self.tick()
        self.assertIsNone(res[0]["started"])
        self.assertIn("no longer owns", res[0]["detail"])
        self.assertTrue(self.row(p.task_run_id)["resume_basis"].startswith("cancelled:"))
        self.assertEqual(len(self.writer_calls()), 1)
        self.assertEqual(self.ownership(), O.HUMAN_ACTIVE)

    def test_workspace_edit_during_the_wait_cancels_it(self):
        p, _ = self.start([self.limit_step(), FINISH])
        (self.repo / "src" / "calc.py").write_text(SUBTRACT_CALC + "# human edit\n", encoding="utf-8")
        self.wait_past_reset()
        res = self.tick()
        self.assertIsNone(res[0]["started"])
        self.assertIn("changed while", res[0]["detail"])
        self.assertEqual(len(self.writer_calls()), 1)

    def test_retry_limit_bounds_a_chain_of_limits(self):
        # A retry that only found the profile still limited (a probe) does not use up the bound; it waits for the
        # newly reported reset. A retry that did work and was limited again does.
        self.policy.max_retries = 1
        first = self.limit_step(in_s=10)
        later_reset = int(time.time()) + 3600
        p, _ = self.start([first, {"fail": "usage_limit", "resets_at": later_reset}])
        self.wait_past_reset()
        res = self.tick()
        self.assertEqual(res[0]["status"], "PAUSED_LIMIT")
        probe = self.row(res[0]["started"])
        self.assertEqual(probe["resume_at"], datetime.fromtimestamp(later_reset, timezone.utc).isoformat())
        self.assertEqual(lw.work_attempts(self.conn, lw.chain(self.conn, probe["task_run_id"])), 0)
        self.assertEqual(self.tick(), [])                     # waits for the new reset, nothing early
        self.assertEqual(len(self.writer_calls()), 2)

    def test_retry_limit_counts_retries_that_did_work(self):
        self.policy.max_retries = 1
        reviewer_limited = {"fail": "usage_limit", "resets_at": int(time.time()) + 3600}
        p, _ = self.start([self.limit_step(in_s=10), FINISH], [reviewer_limited])
        self.wait_past_reset()
        res = self.tick()
        self.assertEqual(res[0]["status"], "PAUSED_LIMIT")
        retry = self.row(res[0]["started"])                    # its Writer turn completed: a work attempt
        self.assertEqual(lw.work_attempts(self.conn, lw.chain(self.conn, retry["task_run_id"])), 1)
        self.assertIsNone(retry["resume_at"])
        self.assertIn("retry limit", retry["resume_basis"])
        self.assertEqual(self.tick(), [])
        self.assertEqual(len(self.writer_calls()), 2)
        self.assertEqual(self.ownership(), O.PAUSED_RATE_LIMIT)   # owner decides: handoff or handback

    def test_reset_time_beyond_the_maximum_wait_is_not_scheduled(self):
        self.policy.max_wait_s = 1
        p, _ = self.start([self.limit_step(in_s=30)])
        r = self.row(p.task_run_id)
        self.assertIsNone(r["resume_at"])
        self.assertIn("maximum wait", r["resume_basis"])

    def test_a_newer_reported_reset_time_reschedules_instead_of_running(self):
        p, _ = self.start([self.limit_step(), FINISH])
        later = datetime.fromtimestamp(time.time() + 3600, timezone.utc).isoformat()
        self.conn.execute("UPDATE profile_status SET resets_at = ? WHERE profile = 'primary'", (later,))
        self.wait_past_reset()
        res = self.tick()
        self.assertIsNone(res[0]["started"])
        self.assertIn("still limited", res[0]["detail"])
        self.assertEqual(self.row(p.task_run_id)["resume_at"], later)
        self.assertEqual(len(self.writer_calls()), 1)


class TransientRetryTests(Base):
    def test_transient_failures_back_off_and_are_bounded(self):
        p, out = self.start([{"fail": "provider_error"}, {"fail": "provider_error"}])
        self.assertEqual((out.status, out.failure), ("PAUSED_LIMIT", "PROVIDER_ERROR"))
        self.assertTrue(self.row(p.task_run_id)["resume_basis"].startswith("transient:PROVIDER_ERROR"))
        res = self.tick()
        self.assertEqual(res[0]["status"], "PAUSED_LIMIT")
        retry = self.row(res[0]["started"])
        self.assertIsNone(retry["resume_at"])
        self.assertIn("transient failure retried 1", retry["resume_basis"])
        self.assertEqual(self.tick(), [])
        self.assertEqual(len(self.writer_calls()), 2)

    def test_non_retryable_failures_are_not_scheduled(self):
        plan = lw.plan_wait  # auth/identity/etc.: owner decides
        p, _ = self.start([self.limit_step()])
        res = plan(self.conn, p.task_run_id, "AUTH_FAILURE", self.writer, self.reviewer, self.policy)
        self.assertIsNone(res.resume_at)
        self.assertIn("not retried automatically", res.reason)

    def test_a_turn_out_of_time_continues_by_itself_within_its_own_bound(self):
        # owner decision 2026-10-25: long work goes on by itself under the same approval, bounded
        p, _ = self.start([self.limit_step()])
        res = lw.plan_wait(self.conn, p.task_run_id, "TIMEOUT", self.writer, self.reviewer, self.policy)
        self.assertIsNotNone(res.resume_at)
        self.assertEqual(res.basis, f"timeout:auto continue 1/{self.policy.timeout_turns}")
        bounded = lw.plan_wait(self.conn, p.task_run_id, "TIMEOUT", self.writer, self.reviewer,
                               lw.WaitPolicy(timeout_turns=0))
        self.assertIsNone(bounded.resume_at)
        self.assertIn("bound reached", bounded.reason)


class SafetyTests(Base):
    def test_a_paused_run_is_retried_at_most_once(self):
        p, _ = self.start([self.limit_step(), FINISH])
        self.wait_past_reset()
        rid = lw.prepare_retry(self.conn, p.task_run_id, self.policy)
        with self.assertRaises(lw.RetryRefused):
            lw.prepare_retry(self.conn, p.task_run_id, self.policy)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_runs WHERE retry_of = ?",
                                           (p.task_run_id,)).fetchone()[0], 1)
        self.assertEqual(self.row(rid)["status"], lw.RETRY_STATUS)

    def test_prepared_retry_does_not_start_after_the_owner_returns(self):
        p, _ = self.start([self.limit_step(), FINISH])
        self.wait_past_reset()
        rid = lw.prepare_retry(self.conn, p.task_run_id, self.policy)
        set_ownership(self.conn, "fixture", O.HUMAN_ACTIVE, "owner returned")
        res = self.tick()                                    # picks up the prepared retry
        self.assertIsNone(res[0]["started"])
        self.assertEqual(self.row(rid)["status"], "CANCELLED")
        self.assertEqual(len(self.writer_calls()), 1)
        self.assertEqual(self.ownership(), O.HUMAN_ACTIVE)

    def test_a_retry_cannot_be_started_as_an_ordinary_task_or_twice(self):
        p, _ = self.start([self.limit_step(), FINISH])
        self.wait_past_reset()
        rid = lw.prepare_retry(self.conn, p.task_run_id, self.policy)
        with mock.patch.dict(os.environ, self.env):
            out = tf.run(self.conn, rid, self.writer, self.reviewer, self.settings, wait_policy=self.policy)
        self.assertEqual(out.status, "ACCEPTED", out.detail)
        with self.assertRaises(tf.TaskFlowError):
            tf.run(self.conn, rid, self.writer, self.reviewer, self.settings)

    def test_a_task_that_never_started_is_not_waited_on(self):
        # primary already recorded as limited: refused before the baseline; Jarvis never owned it
        self.conn.execute("INSERT INTO profile_status(profile, state, resets_at, limit_type, source_run_id, updated_at) "
                          "VALUES ('primary', 'LIMITED', ?, 'five_hour', 'x', 'now')",
                          (datetime.fromtimestamp(time.time() + 60, timezone.utc).isoformat(),))
        p, out = self.start([FINISH])
        self.assertEqual(out.status, "PAUSED_LIMIT")
        self.assertIsNone(self.row(p.task_run_id)["resume_at"])
        self.assertEqual(self.ownership(), O.HUMAN_ACTIVE)
        self.assertEqual(self.writer_calls(), [])


if __name__ == "__main__":
    unittest.main()
