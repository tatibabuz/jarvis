"""What Jarvis is doing right now (core/activity.py): recorded while a long step runs, read by every status answer;
a record whose process is gone is never reported."""
from __future__ import annotations
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core import activity  # noqa: E402
from core.db import connect  # noqa: E402
from core.evidence import run_required_tests  # noqa: E402
from core.task_contract import TaskContract  # noqa: E402


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-activity-"))
        self.conn = connect(self.tmp / "j.db")

    def test_a_step_is_recorded_while_it_runs_and_cleared_after(self):
        self.assertIsNone(activity.current(self.conn, "demo"))
        with activity.during(self.conn, "demo", "testleri çalıştırıyorum"):
            a = activity.current(self.conn, "demo")
            self.assertEqual((a["what"], a["pid"]), ("testleri çalıştırıyorum", os.getpid()))
            self.assertTrue(activity.describe(a).startswith("testleri çalıştırıyorum (0 dakikadır"))
        self.assertIsNone(activity.current(self.conn, "demo"))

    def test_the_tests_report_which_one_is_running(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        seen = []
        c = TaskContract(project_id="demo", task_id="DM-1", title="t", canonical_source="x", scope="s",
                         acceptance_criteria=["a"], allowed_paths=["src/*"], baseline_commit="0" * 40,
                         required_test_commands=[[sys.executable, "-c", "pass"], [sys.executable, "-c", "pass"]])
        with activity.during(self.conn, "demo", "testleri çalıştırıyorum"):
            from core.evidence import TEST_PROGRESS
            record = TEST_PROGRESS.get()

            def record_and_look(i, n, argv):                    # what a status answer would see at each test
                record(i, n, argv)
                seen.append(activity.current(self.conn, "demo"))
            TEST_PROGRESS.set(record_and_look)
            results = run_required_tests(repo, c, timeout_s=60)
        self.assertTrue(all(r.passed for r in results))
        self.assertEqual([(s["step"], s["total"]) for s in seen], [(1, 2), (2, 2)])
        self.assertIn("şu an 2/2", activity.describe(seen[-1]))

    def test_a_record_left_by_a_process_that_is_gone_is_not_reported(self):
        self.conn.execute("INSERT INTO kv(key, value) VALUES ('activity:demo', ?)",
                          (json.dumps({"what": "testleri çalıştırıyorum", "since": "2020-01-01T00:00:00+00:00",
                                       "pid": 999999}),))
        self.assertIsNone(activity.current(self.conn, "demo"))
        self.assertIsNotNone(activity.current(self.conn, "demo", alive_only=False))

    def test_reporting_never_fails_the_work(self):
        activity.begin(self.conn, "demo", "x")                    # a closed database: nothing breaks
        broken = connect(self.tmp / "other.db")
        broken.close()
        activity.begin(broken, "demo", "x")
        activity.end(broken, "demo")


class FlakyTestTests(unittest.TestCase):
    """Owner decision 2026-10-25: a failed test runs once more before it can stop the work."""

    def test_a_test_that_fails_once_passes_on_its_second_run_and_is_marked(self):
        repo = Path(tempfile.mkdtemp(prefix="jarvis-flaky-"))
        once = ("import pathlib, sys; p = pathlib.Path('flaky.marker'); "
                "sys.exit(0) if p.exists() else (p.write_text('x'), sys.exit(1))")
        c = TaskContract(project_id="demo", task_id="DM-1", title="t", canonical_source="x", scope="s",
                         acceptance_criteria=["a"], allowed_paths=["src/*"], baseline_commit="0" * 40,
                         required_test_commands=[[sys.executable, "-c", once]],
                         quick_test_commands=[[sys.executable, "-c", "pass"]])
        [r] = run_required_tests(repo, c, timeout_s=60)
        self.assertTrue(r.passed and r.retried)
        [q] = run_required_tests(repo, c, timeout_s=60, quick=True)               # the quick set when asked
        self.assertEqual((q.command[-1], q.retried), ("pass", False))


class TestOutputTests(unittest.TestCase):
    """Owner decision 2026-10-24: files Jarvis's own test run creates are removed when it ends."""

    def test_files_the_test_run_created_are_removed_and_nothing_else_is_touched(self):
        import subprocess
        repo = Path(tempfile.mkdtemp(prefix="jarvis-outputs-"))
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
        (repo / "owner-notes.md").write_text("the owner's untracked work\n", encoding="utf-8")
        (repo / ".gitignore").write_text("dist/\n", encoding="utf-8")
        writes = ("import pathlib; p = pathlib.Path('results/run-1'); p.mkdir(parents=True); "
                  "(p / 'shot.png').write_bytes(b'x'); pathlib.Path('results/run-1.json').write_text('{}'); "
                  "pathlib.Path('dist').mkdir(); pathlib.Path('dist/app.js').write_text('built')")
        c = TaskContract(project_id="demo", task_id="DM-1", title="t", canonical_source="x", scope="s",
                         acceptance_criteria=["a"], allowed_paths=["src/*"], baseline_commit="0" * 40,
                         required_test_commands=[[sys.executable, "-c", writes]])
        removed = []
        results = run_required_tests(repo, c, timeout_s=60, removed=removed)
        self.assertTrue(results[0].passed, results[0].output_tail)
        self.assertEqual(sorted(removed), ["results/run-1.json", "results/run-1/shot.png"])
        self.assertFalse((repo / "results").exists())                       # the folders it made, now empty
        self.assertTrue((repo / "owner-notes.md").exists())                  # existed before: never touched
        self.assertTrue((repo / "dist" / "app.js").exists())                 # ignored build output: left alone


if __name__ == "__main__":
    unittest.main()
