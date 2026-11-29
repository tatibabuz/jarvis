"""Phase C7 / G3: new-project creation — explicit owner request + high-risk approval only, safe workspace
handling, registration through the C5 registry, rollback on failure. Disposable temp directories only.
"""
from __future__ import annotations
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals  # noqa: E402
from core import instructions as ins  # noqa: E402
from core import project_create as pc  # noqa: E402
from core import projects as prj  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.config import list_project_ids  # noqa: E402
from core.task_contract import TaskContract  # noqa: E402
from core.telegram import TelegramNotifier  # noqa: E402
from core.tg_commands import make_handler  # noqa: E402
from helpers import contract_data, git  # noqa: E402
from test_task_flow import Base as FlowBase, FakeHttp  # noqa: E402


class Base(FlowBase):
    def setUp(self):
        super().setUp()
        self.pdir = self.tmp / "projects"
        self.pdir.mkdir()
        self.target = self.tmp / "new-app"

    def request(self, pid="newapp", target=None, notifier=None):
        return pc.propose_create(self.conn, pid, target or self.target, "New App", notifier, self.pdir)

    def answer(self, req, decision="approve", channel="telegram"):
        return approvals.answer(self.conn, req[0], req[1], decision, "telegram:42", channel)

    def apply(self):
        return prj.apply_approved(self.conn, None, self.pdir)


class CreateTests(Base):
    def test_explicit_request_and_high_risk_approval_create_and_register_a_project(self):
        http = FakeHttp()
        req = self.request(notifier=TelegramNotifier("t", "1", http))
        a = approvals.get(self.conn, req[0])
        self.assertEqual((a.operation, a.risk), ("create_project", "high"))
        body = http.posts[-1][1]["text"]
        for s in ("Proje: newapp", "İşlem: create_project", "Risk: high", "Son geçerlilik:"):
            self.assertIn(s, body)
        self.assertFalse(self.target.exists())                                   # nothing before approval
        self.assertEqual(self.apply(), [])
        self.assertTrue(self.answer(req)[0])
        out = self.apply()
        self.assertIn("oluşturuldu", out[0])
        self.assertEqual(sorted(p.relative_to(self.target).as_posix() for p in self.target.rglob("*")
                                if p.is_file() and ".git" not in p.parts), [".gitignore", "README.md", "docs/PLAN.md"])
        self.assertEqual(git(self.target, "rev-list", "--count", "HEAD"), "1")
        self.assertIn(f"Jarvis-Create: {req[0]}", git(self.target, "log", "-1", "--format=%B"))
        self.assertEqual(git(self.target, "status", "--porcelain"), "")
        self.assertEqual(git(self.target, "remote"), "")                          # no remote, nothing pushed
        self.assertEqual(list_project_ids(self.pdir), ["newapp"])
        self.assertEqual(prj.registry_row(self.conn, "newapp")["status"], "REGISTERED")
        self.assertTrue((self.pdir / "newapp" / "context" / "HANDOFF_CONTRACT.md").is_file())
        self.assertEqual(ins.discover(self.target), {})                          # no instruction files planted
        gate = prj.writer_gate(self.conn, "newapp", self.pdir)
        self.assertTrue(any("not enabled" in g for g in gate))                   # Writer stays closed
        self.assertEqual(approvals.get(self.conn, req[0]).status, "USED")
        self.assertIn("project_created", [r[0] for r in self.conn.execute("SELECT type FROM audit_log")])

    def test_created_project_is_usable_through_the_normal_gates(self):
        req = self.request()
        self.answer(req)
        self.apply()
        for r in (prj.propose_close_gate(self.conn, "F-B1", ["test DB"]),):
            self.answer(r)
            self.apply()
        self.answer(prj.propose_enable_writer(self.conn, "newapp", projects_dir=self.pdir))
        self.apply()
        head = git(self.target, "rev-parse", "HEAD")
        c = TaskContract(**{**contract_data(head, project_id="newapp", task_id="NA-1"),
                            "protected_paths": [], "canonical_source": "docs/PLAN.md"})
        p = tf.propose(self.conn, c, self.target, "primary", "secondary", projects_dir=self.pdir)
        self.assertEqual(p.status, "AWAITING_APPROVAL")                          # each task still needs approval

    def test_unsafe_or_ambiguous_requests_are_refused_up_front(self):
        self.target.mkdir()
        (self.target / "keep.txt").write_text("owner file\n", encoding="utf-8")
        cases = {
            "existing directory": dict(target=self.target),
            "inside a git repository": dict(target=self.repo / "sub-app"),
            "inside Jarvis": dict(target=Path(__file__).resolve().parent.parent / "new-app"),
            "missing parent": dict(target=self.tmp / "no" / "such" / "app"),
            "bad id": dict(pid="Bad_ID", target=self.tmp / "x-app"),
        }
        for name, kw in cases.items():
            with self.subTest(name), self.assertRaises((prj.ProjectError, ValueError)):
                self.request(**kw)
        self.assertEqual((self.target / "keep.txt").read_text(encoding="utf-8"), "owner file\n")
        with mock.patch.object(pc, "owner_identity", lambda: None), self.assertRaises(prj.ProjectError):
            self.request(target=self.tmp / "y-app")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)

    def test_overlap_with_a_registered_project_and_duplicate_ids_are_refused(self):
        self.answer(prj.propose_register(self.conn, "fixture", self.repo, "Fixture", projects_dir=self.pdir))
        self.apply()
        with self.assertRaises(prj.ProjectError):
            self.request(pid="fixture", target=self.tmp / "z-app")                  # id taken
        with self.assertRaises(prj.ProjectError):
            self.request(target=self.repo / "nested-app")                           # inside a registered repo

    def test_no_approval_rejection_expiry_or_voice_creates_nothing(self):
        req = self.request()
        self.assertFalse(self.answer(req, channel="voice")[0])                    # high risk: never by voice
        self.answer(req, "reject")
        self.apply()
        req2 = self.request(target=self.tmp / "other-app")
        approvals.answer(self.conn, req2[0], req2[1], "approve", "telegram:42", "telegram",
                         now=datetime.now(timezone.utc) + timedelta(hours=2))     # answered after expiry
        self.apply()
        self.assertFalse(self.target.exists() or (self.tmp / "other-app").exists())
        self.assertEqual(list_project_ids(self.pdir), [])

    def test_directory_appearing_after_the_request_is_never_taken_over(self):
        req = self.request()
        self.answer(req)
        self.target.mkdir()
        (self.target / "theirs.txt").write_text("someone else's\n", encoding="utf-8")
        out = self.apply()
        self.assertIn("başarısız", out[0])
        self.assertEqual((self.target / "theirs.txt").read_text(encoding="utf-8"), "someone else's\n")
        self.assertFalse((self.target / ".git").exists())
        self.assertEqual(list_project_ids(self.pdir), [])
        self.assertEqual(approvals.get(self.conn, req[0]).status, "FAILED")

    def test_failure_mid_creation_rolls_back_only_what_jarvis_created(self):
        req = self.request()
        self.answer(req)
        real = pc._git

        def failing(cwd, *args):
            if args and args[0] == "commit":
                return mock.Mock(returncode=1, stdout="", stderr="simulated hook refusal")
            return real(cwd, *args)
        with mock.patch.object(pc, "_git", failing):
            out = self.apply()
        self.assertIn("rolled back", out[0])
        self.assertFalse(self.target.exists())
        self.assertFalse((self.pdir / "newapp").exists())
        self.assertEqual(prj.registry_row(self.conn, "newapp")["status"], "FAILED")
        self.assertIn("project_create_failed", [r[0] for r in self.conn.execute("SELECT type FROM audit_log")])

    def test_interrupted_creation_is_reported_not_reused(self):
        req = self.request()
        self.answer(req)
        approvals.consume(self.conn, req[0], "create_project",
                          approvals.get(self.conn, req[0]).scope)                 # Jarvis died right after this
        self.target.mkdir()
        self.assertEqual(pc.interrupted(self.conn), [{"project": "newapp", "path": str(self.target.resolve()),
                                                      "exists": True}])
        self.assertEqual(self.apply(), [])                                       # a used approval never re-applies
        self.assertEqual(list(self.target.iterdir()), [])

    def test_never_automatic_telegram_cannot_create(self):
        n = TelegramNotifier("t", "1", FakeHttp())
        upd = {"update_id": 1, "message": {"text": "/olustur newapp", "from": {"id": 42},
                                           "chat": {"type": "private", "id": 1}}}
        n.process_updates(self.conn, [upd], {42}, make_handler(self.pdir))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)
        self.assertFalse(self.target.exists())
        src = (Path(__file__).resolve().parent.parent / "core")
        callers = [p.name for p in src.glob("*.py") if "propose_create" in p.read_text(encoding="utf-8")]
        self.assertEqual(callers, ["project_create.py"])                         # only the explicit CLI path


if __name__ == "__main__":
    unittest.main()
