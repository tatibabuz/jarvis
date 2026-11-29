"""Phase C4: Human Presence Detection — return detection hands control back; nothing resumes by itself.

Presence is fed by scripted samplers (idle seconds, lock state); task runs use real child
processes (fake Claude) against disposable repositories, as in the C1–C3 tests.
"""
from __future__ import annotations
import json
import os
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals  # noqa: E402
from core import limit_wait as lw  # noqa: E402
from core import presence as pr  # noqa: E402
from core import startup  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.db import connect  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import ProjectState, set_ownership  # noqa: E402
from helpers import SUBTRACT_CALC, SUBTRACT_TEST, git, verdict  # noqa: E402
from test_limit_wait import Base as WaitBase  # noqa: E402
from test_task_flow import REPORT  # noqa: E402

S = pr.PresenceSettings(away_after_s=900, confirm_s=20)
T0 = datetime(2026, 10, 19, 12, 0, tzinfo=timezone.utc)
FINISH = {"writes": {"tests/test_calc.py": SUBTRACT_TEST}, "report": REPORT}


class Notes:
    """Stand-in Telegram notifier: records what would be sent."""
    def __init__(self):
        self.sent = []

    def send(self, conn, key, title, lines):
        self.sent.append((title, lines))


def at(s):
    return T0 + timedelta(seconds=s)


class TrackerTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-presence-"))
        self.conn = connect(self.tmp / "jarvis.db")

    def tearDown(self):
        self.conn.close()

    def feed(self, t, idle, locked=False):
        return pr.update(self.conn, pr.PresenceSample(idle, locked), S, at(t))

    def test_a_human_who_never_left_never_returns(self):
        self.assertEqual([self.feed(t, 5) for t in range(0, 600, 30)], [None] * 20)
        self.assertEqual(pr.load_state(self.conn)["state"], pr.ACTIVE)

    def test_fifteen_minutes_idle_or_a_lock_is_away(self):
        self.assertIsNone(self.feed(0, 899))
        self.assertEqual(self.feed(30, 900), "away")
        self.assertEqual(pr.load_state(self.conn)["reason"], "idle")
        self.setUp()
        self.assertEqual(self.feed(0, 3, locked=True), "away")
        self.assertEqual(pr.load_state(self.conn)["reason"], "locked")

    def test_a_single_bump_is_not_a_return(self):
        self.feed(0, 1000)                    # away
        self.assertIsNone(self.feed(30, 2))   # mouse bumped: RETURNING
        self.assertIsNone(self.feed(60, 32))  # nothing since: back to AWAY, no event
        self.assertEqual(pr.load_state(self.conn)["state"], pr.AWAY)

    def test_confirmed_input_after_unlock_is_a_return(self):
        self.feed(0, 1, locked=True)          # away (locked)
        self.assertIsNone(self.feed(30, 1))   # unlocked, typing
        self.assertEqual(self.feed(60, 4), "returned")
        self.assertEqual(pr.load_state(self.conn)["state"], pr.ACTIVE)
        types = [r[0] for r in self.conn.execute("SELECT type FROM audit_log ORDER BY id")]
        self.assertEqual(types, ["human_away", "human_returned"])

    def test_locking_again_while_returning_stays_away(self):
        self.feed(0, 1000)
        self.feed(30, 2)
        self.assertIsNone(self.feed(60, 3, locked=True))
        self.assertEqual(pr.load_state(self.conn)["state"], pr.AWAY)

    def test_no_signal_changes_nothing(self):
        self.assertIsNone(pr.update(self.conn, pr.PresenceSample(None, None), S, at(0)))
        self.assertEqual(pr.load_state(self.conn)["state"], pr.ACTIVE)

    def test_the_real_windows_signals_are_readable(self):
        s = pr.sample()
        self.assertIsNotNone(s.idle_s)
        self.assertGreaterEqual(s.idle_s, 0)
        self.assertIn(s.locked, (False, True, None))


class ReturnDuringTaskTests(WaitBase):
    def setUp(self):
        super().setUp()
        self.marker = Path(str(self.tmp / "fake_state.json") + ".hanging")

    def sampler_away_until_writer_runs(self):
        return lambda: pr.PresenceSample(0.0 if self.marker.exists() else 5000.0, False)

    def run_task(self, writer_steps, sampler, reviewer_steps=None, notes=None):
        self.settings.presence_sampler = sampler
        self.settings.presence = pr.PresenceSettings(away_after_s=900, confirm_s=0.3, sample_s=0.1)
        self.env = self.plan_env(writer_steps, reviewer_steps or [{"verdict": verdict()}])
        p = self.propose_and_approve()
        with mock.patch.dict(os.environ, self.env):
            return p, tf.run(self.conn, p.task_run_id, self.writer, self.reviewer, self.settings, notes,
                             wait_policy=self.policy)

    def test_coming_back_to_the_keyboard_does_not_take_the_task_back(self):
        # owner requirement 2026-10-23: "devral, ben başka işle uğraşacağım" — using the computer for other work
        # never stops Jarvis; only working in the same project again or an explicit return does (core/watch.py)
        notes = Notes()
        p, out = self.run_task([{"writes": {"src/calc.py": SUBTRACT_CALC, "tests/test_calc.py": SUBTRACT_TEST},
                                 "hang_s": 2, "report": REPORT}], self.sampler_away_until_writer_runs(), notes=notes)
        self.assertEqual(out.status, "ACCEPTED", out.detail)
        self.assertEqual([c["role"] for c in self.call_log()], ["writer", "reviewer"])
        self.assertNotIn("Jarvis · kontrol sende", [t for t, _ in notes.sent])
        types = [r[0] for r in self.conn.execute("SELECT type FROM audit_log WHERE type LIKE 'human_%'")]
        self.assertNotIn("human_return_handled", types)

    def test_a_present_human_does_not_interrupt_the_task(self):
        p, out = self.run_task([{"writes": {"src/calc.py": SUBTRACT_CALC, "tests/test_calc.py": SUBTRACT_TEST},
                                 "report": REPORT}], lambda: pr.PresenceSample(1.0, False))
        self.assertEqual(out.status, "ACCEPTED", out.detail)

    def test_explicit_return_command_stops_the_task(self):
        db = self.tmp / "state" / "jarvis.db"

        def owner_says_return():
            while not self.marker.exists():
                time.sleep(0.05)
            c = connect(db)
            pr.request_return(c, "fixture", "cli:owner")
            c.close()
        t = threading.Thread(target=owner_says_return, daemon=True)
        t.start()
        p, out = self.run_task([{"writes": {"src/calc.py": SUBTRACT_CALC}, "hang_s": 2, "report": REPORT}], None)
        t.join(5)
        self.assertEqual(out.status, "RETURNED")
        self.assertEqual(self.ownership(), O.HANDOFF_READY)

    def test_after_a_return_nothing_resumes_when_idle_again_only_takeover_with_approval(self):
        db = self.tmp / "state" / "jarvis.db"

        def owner_says_return():
            while not self.marker.exists():
                time.sleep(0.05)
            c = connect(db)
            pr.request_return(c, "fixture", "cli:owner")
            c.close()
        t = threading.Thread(target=owner_says_return, daemon=True)
        t.start()
        p, out = self.run_task([{"writes": {"src/calc.py": SUBTRACT_CALC}, "hang_s": 2, "report": REPORT}, FINISH],
                               None)
        t.join(5)
        self.assertEqual(out.status, "RETURNED")
        notes = Notes()
        later = datetime.now(timezone.utc) + timedelta(hours=1)
        self.assertEqual(pr.observe(self.conn, pr.PresenceSample(5000, False), notes, S, later), "away")
        self.assertEqual(lw.due(self.conn, later), [])
        n_runs = self.conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0]
        self.assertEqual(len(self.call_log()), 1)
        # the idle offer lists the task, authorizes nothing
        self.assertEqual(notes.sent[0][0], "Jarvis · devralma teklifi (onay değildir)")
        offer = "\n".join(notes.sent[0][1])
        self.assertIn("Jarvis'in yarım kalan işi", offer)
        self.assertIn("devam et” yazman yeterli", offer)
        self.assertNotIn("python jarvis.py", offer)                # the owner answers in words, on the phone
        self.assertFalse(pr.offer_on_away(self.conn, notes))      # once per away period
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_runs").fetchone()[0], n_runs)

        hp = pr.takeover(self.conn, p.task_run_id, self.writer, self.reviewer, packages_dir=self.tmp / "pk2")
        self.assertEqual(self.ownership(), O.HANDOFF_OFFERED)
        self.assertEqual(len(self.call_log()), 1)                 # nothing ran without approval
        with self.assertRaises(approvals.ApprovalError):
            tf.run(self.conn, hp.task_run_id, self.writer, self.reviewer, self.settings)
        ok, _ = approvals.answer(self.conn, hp.approval_id, hp.nonce, "approve", "owner", "cli")
        self.assertTrue(ok)
        self.settings.presence_sampler = None
        with mock.patch.dict(os.environ, self.env):
            out2 = tf.run(self.conn, hp.task_run_id, self.writer, self.reviewer, self.settings)
        self.assertEqual(out2.status, "ACCEPTED", out2.detail)
        self.assertNotIn("--resume", self.writer_calls()[-1]["argv"])

    def test_return_while_waiting_on_a_limit_cancels_the_wait(self):
        p, out = self.start([self.limit_step(), FINISH])
        self.assertEqual(self.ownership(), O.PAUSED_RATE_LIMIT)
        notes = Notes()
        actions = pr.handle_return(self.conn, notes)
        self.assertEqual(actions[0]["to"], O.HUMAN_ACTIVE.value)
        self.assertIn(p.task_run_id, actions[0]["note"])
        self.wait_past_reset()
        self.assertEqual(self.tick(), [])
        self.assertEqual(len(self.writer_calls()), 1)
        self.assertTrue(self.row(p.task_run_id)["resume_basis"].startswith("cancelled:"))

    def test_human_active_and_waiting_projects_are_left_alone(self):
        self.assertEqual(pr.handle_return(self.conn), [])
        p = tf.propose(self.conn, self.contract, self.repo, "primary", "secondary")
        self.assertEqual(pr.handle_return(self.conn), [])          # HANDOFF_OFFERED: the human may still answer
        self.assertEqual(self.ownership(), O.HANDOFF_OFFERED)

    def test_recovery_hands_back_a_return_whose_runner_died(self):
        from core import recovery
        p = self.propose_and_approve()
        approvals.consume(self.conn, p.approval_id, tf.START_OPERATION, f"{p.task_run_id}:{self.contract.sha256()}")
        for s in (O.JARVIS_AUTHORIZED, O.JARVIS_RUNNING, O.RETURN_REQUESTED):
            set_ownership(self.conn, "fixture", s, "t")
        tf._update(self.conn, p.task_run_id, status="RUNNING", runner_pid=4999999,
                   runner_started_at="2000-01-01T00:00:00+00:00")
        recovery.reconcile(self.conn, sandbox_root=self.tmp / "sandbox", reviews_dir=self.tmp / "reviews",
                           recovery_dir=self.tmp / "recovery")
        self.assertEqual(self.ownership(), O.HANDOFF_READY)


class StartupTests(unittest.TestCase):
    def test_logon_task_runs_serve_as_the_user_without_elevation_or_power_changes(self):
        xml = startup.task_xml(r"PC\owner", Path(r"D:\Projeler\jarvis\.venv\Scripts\pythonw.exe"))
        root = ET.fromstring(xml.encode("utf-16"))
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        g = lambda path: root.find(path, ns).text  # noqa: E731
        self.assertEqual(g("t:Triggers/t:LogonTrigger/t:UserId"), r"PC\owner")
        self.assertEqual(g("t:Principals/t:Principal/t:LogonType"), "InteractiveToken")
        self.assertEqual(g("t:Principals/t:Principal/t:RunLevel"), "LeastPrivilege")
        self.assertEqual(g("t:Settings/t:MultipleInstancesPolicy"), "IgnoreNew")
        self.assertEqual(g("t:Settings/t:WakeToRun"), "false")
        self.assertEqual(g("t:Settings/t:RestartOnFailure/t:Count"), "3")
        self.assertEqual(g("t:Settings/t:ExecutionTimeLimit"), "PT0S")
        self.assertTrue(g("t:Actions/t:Exec/t:Command").endswith("pythonw.exe"))
        self.assertEqual(g("t:Actions/t:Exec/t:Arguments"), "jarvis.py serve --interval 30")
        self.assertNotIn("HighestAvailable", xml)
        self.assertNotIn("Password", xml)
        # watchdog: RestartOnFailure does not relaunch a crashed action, the repetition does (IgnoreNew + lease)
        self.assertEqual(g("t:Triggers/t:TimeTrigger/t:Repetition/t:Interval"), "PT5M")
        self.assertEqual(g("t:Triggers/t:TimeTrigger/t:Repetition/t:StopAtDurationEnd"), "false")
        self.assertIsNone(root.find("t:Triggers/t:TimeTrigger/t:Repetition/t:Duration", ns))   # indefinitely

    def test_serve_runs_once(self):
        import tempfile
        import jarvis
        conn = connect(Path(tempfile.mkdtemp(prefix="jarvis-serve-")) / "jarvis.db")
        self.assertTrue(jarvis._serve_lease(conn))
        parent = os.getppid()
        conn.execute("UPDATE kv SET value = ? WHERE key = ?",       # another live serve holds it
                     (json.dumps({"pid": parent, "started_at": datetime.now(timezone.utc).isoformat()}),
                      jarvis._SERVE_LEASE))
        self.assertFalse(jarvis._serve_lease(conn))
        conn.execute("UPDATE kv SET value = ? WHERE key = ?",       # a dead one does not
                     (json.dumps({"pid": 4999999, "started_at": "2000-01-01T00:00:00+00:00"}), jarvis._SERVE_LEASE))
        self.assertTrue(jarvis._serve_lease(conn))
        conn.close()


if __name__ == "__main__":
    unittest.main()
