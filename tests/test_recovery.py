"""Phase C1: interrupted-run recovery and reconciliation.

The central test is a real crash: the orchestrator runs in its own process, the fake Claude Writer
writes files and then hangs, and the test kills only the orchestrator (not its tree). That leaves
a genuinely orphaned writer process and a RUNNING task run with a held workspace lock, which
reconcile() must make safe without re-running anything.
"""
from __future__ import annotations
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals, procs, recovery, sandbox  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core import workspace_lock as wl  # noqa: E402
from core.db import connect, transaction  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import ProjectState  # noqa: E402
from core.task_contract import TaskContract  # noqa: E402
from helpers import SUBTRACT_CALC, contract_data, git, make_repo  # noqa: E402

HARNESS = Path(__file__).resolve().parent / "crash_harness.py"
PY = ("python",)  # the fake Claude is a Python process


def _iso(dt: datetime) -> str:
    return dt.isoformat()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-rec-test-"))
        self.repo, self.base = make_repo(self.tmp)
        self.contract = TaskContract(**contract_data(self.base))
        self.db = self.tmp / "state" / "jarvis.db"
        self.conn = connect(self.db)
        for d in ("profile-a", "profile-b", "sandbox", "reviews", "runs", "recovery"):
            (self.tmp / d).mkdir()
        self.procs: list[subprocess.Popen] = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def reconcile(self, **kw):
        kw.setdefault("child_images", PY)
        return recovery.reconcile(self.conn, sandbox_root=self.tmp / "sandbox", reviews_dir=self.tmp / "reviews",
                                  recovery_dir=self.tmp / "recovery", **kw)

    def ownership(self):
        return ProjectState.load(self.conn, "fixture").ownership

    def propose_and_approve(self):
        p = tf.propose(self.conn, self.contract, self.repo, "primary", "secondary")
        approvals.answer(self.conn, p.approval_id, p.nonce, "approve", "owner", "cli")
        return p

    def start_crashing_flow(self, writer_step):
        p = self.propose_and_approve()
        cfg = self.tmp / "harness.json"
        cfg.write_text(json.dumps({
            "db": str(self.db), "task_run_id": p.task_run_id, "runs_dir": str(self.tmp / "runs"),
            "reviews_dir": str(self.tmp / "reviews"), "sandbox_root": str(self.tmp / "sandbox"),
            "writer_dir": str(self.tmp / "profile-a"), "reviewer_dir": str(self.tmp / "profile-b")}), encoding="utf-8")
        state = self.tmp / "fake_state.json"
        env = {**os.environ, "JARVIS_FAKE_SCENARIO": "flow", "JARVIS_FAKE_STATE": str(state),
               "JARVIS_FAKE_CALLS": str(self.tmp / "calls.jsonl"),
               "JARVIS_FAKE_PLAN": json.dumps({"writer": [writer_step], "reviewer": [{"verdict": {}}]})}
        # The venv python.exe is a launcher that runs the real interpreter as a child inside a job
        # object; killing it would take the whole tree down. Run the base interpreter directly, with
        # the venv's packages on the path, so the test kills exactly the orchestrator.
        import site
        env["PYTHONPATH"] = os.pathsep.join(site.getsitepackages())
        orch = subprocess.Popen([getattr(sys, "_base_executable", sys.executable), str(HARNESS), str(cfg)], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.procs.append(orch)
        hanging = Path(str(state) + ".hanging")
        deadline = time.time() + 60
        while not hanging.exists():
            self.assertIsNone(orch.poll(), "orchestrator exited before the writer started")
            self.assertLess(time.time(), deadline, "writer never started")
            time.sleep(0.2)
        return p, orch


class CrashRecoveryTests(Base):
    def test_orchestrator_crash_mid_writer_is_reconciled_safely(self):
        p, orch = self.start_crashing_flow({"writes": {"src/calc.py": SUBTRACT_CALC}, "hang_s": 120})
        run = self.conn.execute("SELECT * FROM claude_runs WHERE role = 'writer'").fetchone()
        self.assertEqual(run["status"], "RUNNING")
        self.assertEqual(run["owner_pid"], orch.pid)
        child_pid = run["pid"]
        self.assertIsNotNone(procs.child_alive(child_pid, run["started_at"], PY))

        # While the orchestrator lives, recovery must not touch anything.
        rep = self.reconcile()
        self.assertEqual((rep.claude_runs, rep.task_runs), ([], []))
        self.assertTrue(any(p.task_run_id in a for a in rep.active))

        orch.kill()  # TerminateProcess on the orchestrator only: the writer becomes an orphan
        orch.wait(10)
        self.assertIsNotNone(procs.child_alive(child_pid, run["started_at"], PY), "writer should be orphaned")

        rep = self.reconcile()
        time.sleep(0.5)
        self.assertIsNone(procs.process_info(child_pid), "orphaned writer must be killed")
        [cr] = rep.claude_runs
        self.assertEqual((cr["status"], cr["killed_child_pid"]), ("INTERRUPTED", child_pid))
        [tr] = rep.task_runs
        self.assertEqual(tr["last_stage"], "BASELINE")
        self.assertEqual(tr["facts"]["changed_files"], ["src/calc.py"])
        self.assertEqual(tr["facts"]["protected_changed"], [])
        self.assertTrue(Path(tr["facts"]["diff_file"]).read_text(encoding="utf-8").count("def subtract"))
        self.assertTrue(tr.get("lock_released"))

        row = tf._row(self.conn, p.task_run_id)
        self.assertEqual(row["status"], "INTERRUPTED")
        # an approved, safely interrupted task continues later under its original authorization (C3 retry rules,
        # owner requirement 2026-10-21); the interrupted run itself is never re-run (below)
        self.assertEqual(self.ownership(), O.PAUSED_RATE_LIMIT)
        self.assertEqual((row["resume_basis"], tr["rerun"]), ("interrupted:restart", "automatic continuation (C3 retry)"))
        self.assertIsNone(wl.current(self.conn, self.repo))
        self.assertEqual([c["stage"] for c in tf.checkpoints(self.conn, p.task_run_id)][-1], "RECONCILED")
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        self.assertEqual((self.repo / "src" / "calc.py").read_text(encoding="utf-8"), SUBTRACT_CALC)  # preserved
        events = [r["type"] for r in self.conn.execute("SELECT type FROM audit_log")]
        for e in ("claude_run_reconciled", "task_reconciled", "lock_force_released", "recovery_run"):
            self.assertIn(e, events)

        # Never re-run, and a second reconcile is a no-op.
        with self.assertRaises(tf.TaskFlowError):
            tf.run(self.conn, p.task_run_id, None, None)
        self.assertFalse(self.reconcile().changed)

    def test_protected_file_changed_before_crash_is_a_safety_block(self):
        p, orch = self.start_crashing_flow({"writes": {"PROJECT_STATUS.md": "tampered\n"}, "hang_s": 120})
        orch.kill()
        orch.wait(10)
        rep = self.reconcile()
        [tr] = rep.task_runs
        self.assertEqual(tr["facts"]["protected_changed"], ["PROJECT_STATUS.md"])
        self.assertEqual(tr["ownership"][1], "BLOCKED")
        self.assertIn("SAFETY", tr["recommendation"])


class UnitReconcileTests(Base):
    def insert_claude_run(self, run_id, *, owner_pid, started_at, status="RUNNING", pid=None, evidence=None):
        ev = evidence or (self.tmp / "runs" / run_id)
        ev.mkdir(parents=True, exist_ok=True)
        with transaction(self.conn):
            self.conn.execute(
                "INSERT INTO claude_runs(run_id, project, role, profile, cwd, session_id, prompt_sha256, evidence_dir, "
                "status, pid, started_at, owner_pid) VALUES (?, 'fixture', 'writer', 'primary', ?, 's', 'x', ?, ?, ?, ?, ?)",
                (run_id, str(self.repo), str(ev), status, pid, started_at, owner_pid))
        return ev

    def status(self, run_id):
        return self.conn.execute("SELECT status FROM claude_runs WHERE run_id = ?", (run_id,)).fetchone()[0]

    def test_live_owner_is_left_alone(self):
        self.insert_claude_run("live", owner_pid=os.getpid(), started_at=_iso(datetime.now(timezone.utc)))
        rep = self.reconcile()
        self.assertEqual(self.status("live"), "RUNNING")
        self.assertTrue(rep.active)

    def test_reused_pid_is_not_mistaken_for_the_owner(self):
        # Our own PID, but the record predates this process: the original owner is gone.
        self.insert_claude_run("old", owner_pid=os.getpid(), started_at="2000-01-01T00:00:00+00:00")
        self.reconcile()
        self.assertEqual(self.status("old"), "INTERRUPTED")

    def test_finished_but_unrecorded_run_is_recorded_from_evidence(self):
        ev = self.insert_claude_run("done", owner_pid=4999999, started_at="2000-01-01T00:00:00+00:00")
        (ev / "result.json").write_text(json.dumps({"ok": True, "failure": None, "recoverable": False,
                                                    "detail": "ok"}), encoding="utf-8")
        self.reconcile()
        self.assertEqual(self.status("done"), "SUCCEEDED")

    def test_unattributable_live_child_is_never_killed(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.procs.append(child)
        time.sleep(0.5)
        killed = []
        self.insert_claude_run("legacy", owner_pid=None, pid=child.pid,
                               started_at=_iso(datetime.now(timezone.utc) - timedelta(seconds=1)))
        self.reconcile(killer=killed.append)
        self.assertEqual(killed, [])
        self.assertEqual(self.status("legacy"), "RUNNING")
        self.assertIsNone(child.poll())

    def test_crash_before_any_change_returns_control_to_the_human(self):
        p = self.propose_and_approve()
        approvals.consume(self.conn, p.approval_id, tf.START_OPERATION,
                          f"{p.task_run_id}:{self.contract.sha256()}")
        from core.state import set_ownership
        set_ownership(self.conn, "fixture", O.JARVIS_AUTHORIZED, "test")
        tf._update(self.conn, p.task_run_id, status="RUNNING", runner_pid=4999999,
                   runner_started_at="2000-01-01T00:00:00+00:00")
        [tr] = self.reconcile().task_runs
        self.assertFalse(tr["facts"]["writer_started"])
        self.assertEqual(tr["ownership"], ("JARVIS_AUTHORIZED", "HUMAN_ACTIVE"))

    def test_orphaned_locked_review_snapshot_is_unlocked_and_cleaned(self):
        d = self.tmp / "sandbox" / "reviews" / "abc123"
        inp = d / "input"
        (inp / "repo").mkdir(parents=True)
        (inp / "evidence").mkdir()
        (inp / "evidence" / "git.json").write_text("{}", encoding="utf-8")
        (self.tmp / "reviews" / "abc123").mkdir()
        sandbox.lock_readonly(inp)
        self.assertEqual(sandbox.verify_readonly(inp), [])
        rep = self.reconcile(sandbox_min_age_s=0)
        self.assertFalse(d.exists())
        self.assertTrue((self.tmp / "reviews" / "abc123" / "input" / "evidence" / "git.json").is_file())
        self.assertIn(str(d), rep.sandbox_cleaned)

    def test_young_sandbox_dirs_are_left_alone(self):
        d = self.tmp / "sandbox" / "status" / "fresh"
        d.mkdir(parents=True)
        self.reconcile()  # default minimum age
        self.assertTrue(d.exists())

    def test_expired_approvals_are_closed(self):
        past = datetime.now(timezone.utc) - timedelta(hours=2)
        aid, _ = approvals.create(self.conn, "fixture", "op", "s", "r", "c", ttl_s=60, now=past)
        self.assertEqual(self.reconcile().approvals_expired, 1)
        self.assertEqual(approvals.get(self.conn, aid).status, "EXPIRED")

    def test_migration_adds_columns_to_an_existing_database(self):
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(task_runs)")}
        self.assertTrue({"runner_pid", "runner_host", "runner_started_at"} <= cols)
        connect(self.db).close()  # idempotent on an already migrated database


if __name__ == "__main__":
    unittest.main()
