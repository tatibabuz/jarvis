"""The owner says a stopped job is dropped, or the whole project is finished (core/closing.py). Live 2026-12-24: ShopFlow
was finished and in production, but a job stopped in October held every check and the owner was asked the same thing six times."""
from __future__ import annotations
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]

from core import closing  # noqa: E402
from core import remote as rm  # noqa: E402
from core import watch  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import ProjectState  # noqa: E402
from helpers import git  # noqa: E402
from test_chat import ChatBase  # noqa: E402


class ClosingTests(ChatBase):
    def stopped(self, status="BLOCKED", ownership=O.WAITING_APPROVAL):
        """A run of October that stopped and waits for a decision, as in the live records."""
        self.conn.execute(
            "INSERT INTO task_runs(task_run_id, project, task_id, contract_sha256, workspace, status, stage, attempt, "
            "writer_profile, reviewer_profile, detail, created_at, updated_at, kind) VALUES ('old1', 'demo', 'DM-002', "
            "'x', ?, ?, 'FINAL', 1, 'primary', 'secondary', 'protected file withheld', '2026-10-25T15:00:00+00:00', "
            "'2026-10-25T16:00:00+00:00', 'continuation')", (str(self.repo), status))
        s = ProjectState.load(self.conn, "demo")
        s.ownership = ownership
        s.save(self.conn)

    def ownership(self):
        return ProjectState.load(self.conn, "demo").ownership

    def run_status(self):
        return self.conn.execute("SELECT status FROM task_runs WHERE task_run_id = 'old1'").fetchone()[0]

    def test_a_stopped_job_does_not_hold_a_read_only_check(self):
        self.stopped()
        self.say("Dosyaları doğrula", "check_manual_work", project="demo")
        self.assertNotEqual(self.request()["status"], "HELD", self.request()["detail"])
        self.assertEqual((self.ownership(), self.run_status()), (O.WAITING_APPROVAL, "BLOCKED"))   # it decided nothing

    def test_the_owner_drops_the_stopped_job_in_words(self):
        self.stopped()
        self.say("demo için yeni bir iş", "new_task", project="demo", task_text="README'ye bir satır ekle\ndosyalar: src/*\ntestler: python -m unittest")
        self.assertEqual(self.request()["status"], "HELD")
        self.say("o eski iş iptal", "drop_stopped_work", project="demo")
        self.assertEqual(self.run_status(), "REJECTED")
        self.assertIn("DM-002", self.all_text())
        # what waited behind it goes on by itself, up to its own approval
        self.assertEqual((self.request()["status"], self.ownership(), self.started), ("PROPOSED", O.HANDOFF_OFFERED, []))
        self.say("o eski iş iptal", "drop_stopped_work", project="demo")
        self.assertIn("yarım kalan bir işim yok", self.texts()[-1])

    def test_a_finished_project_is_left_alone(self):
        self.stopped()
        self.say("demo için yeni bir iş", "new_task", project="demo", task_text="README'ye bir satır ekle\ndosyalar: src/*")
        before = git(self.repo, "status", "--porcelain")
        self.say("proje tamamlandı, kurcalama artık", "finish_project", project="demo", finished=True, reply="Onay gelecek.")
        told = self.texts()[-1]
        self.assertIn("tamamlandı", told)
        self.assertIn("test çalıştırmadım", told)                   # the owner's word, not a verification
        self.assertNotIn("Onay gelecek", told)
        self.assertEqual((self.ownership(), self.run_status(), self.request()["status"]),
                         (O.HUMAN_ACTIVE, "REJECTED", "CANCELLED"))
        self.assertEqual(git(self.repo, "status", "--porcelain"), before)
        self.assertEqual(self.started, [])
        # nothing is asked or offered about it any more: a new commit of the owner is only recorded
        n = len(self.texts())
        (self.repo / "note.txt").write_text("x", encoding="utf-8")
        git(self.repo, "add", "note.txt")
        git(self.repo, "commit", "-m", "fix: something without a task")
        watch.watch_project(self.conn, "demo", self.ctx)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.texts()[n:], [])
        self.assertTrue(self.conn.execute("SELECT 1 FROM owner_commits WHERE project = 'demo'").fetchone())
        # and a question about it gets one plain answer
        sent = self.say("demo ne durumda?", "project_progress", project="demo")
        item = next(p for p in sent["payload"]["records"]["projects"] if p["id"] == "demo")
        self.assertTrue(item["finished_by_owner"])
        self.assertNotIn("plan_preview", item)
        self.assertIn("tamamlandı", self.texts()[-1])
        self.assertLess(len(self.texts()[-1]), 400)

    def test_the_commit_question_still_comes_for_a_project_that_goes_on(self):
        git(self.repo, "commit", "--allow-empty", "-m", "fix: something without a task")
        with mock.patch.object(watch, "_tell_settled_decisions"):
            watch.watch_project(self.conn, "demo", self.ctx)
        self.assertIn("bağlayamadım", self.all_text())

    def test_new_work_or_the_owners_word_reopens_it(self):
        self.say("demo bitti", "finish_project", project="demo", finished=True)
        self.say("yok bitmemiş, geri aç", "finish_project", project="demo", finished=False)
        self.assertIsNone(closing.finished(self.conn, "demo"))
        self.say("demo bitti", "finish_project", project="demo", finished=True)
        self.say("demo'ya şunu ekle", "new_task", project="demo", task_text="README'ye bir satır ekle\ndosyalar: src/*")
        self.assertIsNone(closing.finished(self.conn, "demo"))
        self.assertIn("yeniden açtım", self.all_text())

    def test_running_work_is_not_dropped_behind_its_back(self):
        self.stopped("RUNNING", O.JARVIS_RUNNING)
        self.say("proje bitti", "finish_project", project="demo", finished=True)
        self.assertIsNone(closing.finished(self.conn, "demo"))
        self.assertEqual((self.ownership(), self.run_status()), (O.JARVIS_RUNNING, "RUNNING"))
        self.assertIn("şu an", self.texts()[-1])

    def test_an_unclear_message_finishes_nothing(self):
        self.say("proje bitti", "finish_project", project="demo")      # the model did not say which way
        self.assertIsNone(closing.finished(self.conn, "demo"))


if __name__ == "__main__":
    unittest.main()
