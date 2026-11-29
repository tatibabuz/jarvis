"""Conversational request management, verification and formal acceptance of work done outside Jarvis.

Real failures (ShopFlow, 2026-10-22): an earlier read-only check of the owner's manual work was routed into the next
task's pre-implementation pricing decision and stayed open; the owner then said "I had SHF-044 done manually and
committed; re-scan and report, do not develop it again", and Jarvis refused because of that open request, without
looking at the external commit. Then the owner required the missing capability: "check whether it is complete, tell
me what is missing, and update our progress if I approve acceptance".

Here: a disposable demo repository whose registry still says DM-001 accepted / DM-002 next, the owner's commits of
DM-002 made outside Jarvis, both Claude profiles' session folders, and a second unrelated project. Claude's
interpretation of each message and the Reviewer's verdicts are scripted (tests/fake_claude.py through the real
adapter); nothing real is started.
"""
from __future__ import annotations
import html
import json
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals  # noqa: E402
from core import planning as pl  # noqa: E402
from core import recovery  # noqa: E402
from core import remote as rm  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core import verification as vf  # noqa: E402
from core.commit_flow import CommitError, prepare as commit_prepare  # noqa: E402
from core.config import load_project_config  # noqa: E402
from core.continuation import ContinuationError, build_package  # noqa: E402
from core.evidence import Evidence  # noqa: E402
from core.limit_wait import interrupted_resume_refusal  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.planning import decision_key  # noqa: E402
from core.reviewer import Verdict, apply_policy  # noqa: E402
from core.state import ProjectState  # noqa: E402
from core.task_contract import TaskContract  # noqa: E402
from helpers import contract_data, git, verdict  # noqa: E402
import test_manual_work as tmw  # noqa: E402
from test_manual_work import SUB_TEST, SUBTRACT, work_hash  # noqa: E402
from test_planning import DECISION, PLAN  # noqa: E402

RECHECK = ("jarvis, DM-002'yi ben manuel olarak çalışmasını yaptırdım ve commit bile ettirdim. Mevcut durumu tekrar "
           "kontrol et. DM-002'yi yeniden kendin geliştirmeni istemiyorum; sadece tara, eksik varsa söyle; onaylarsam "
           "ilerlemeyi güncelle.")
PASS = {"verdict_from_contract": {}}


def unmet(*parts, **kw):
    return {"verdict_from_contract": {"not_met": list(parts), **kw}}


class External:
    def run_inline(self, task_run_id):
        """As `jarvis.py task-run`: the profiles named on the run's own record."""
        row = tf._row(self.conn, task_run_id)
        profiles = {p.name: p for p in (self.writer, self.reviewer)}
        self.started.append(task_run_id)
        with mock.patch.dict(os.environ, self.plan_env(*self.steps)):
            tf.run(self.conn, task_run_id, profiles[row["writer_profile"]], profiles[row["reviewer_profile"]],
                   self.settings, self.n)

    def review(self, step):
        self.steps = ([{"report": {}}], [step])

    def commit_dm002(self, message="feat: subtraction (DM-002)", subtract=True, extra=None, session=True):
        """The owner's manual DM-002 work, committed outside Jarvis (no Jarvis-Task-Run trailer)."""
        if subtract:
            self.edit("src/calc.py", SUBTRACT)
        self.edit("tests/test_calc.py", SUB_TEST)
        for rel, text in (extra or {}).items():
            self.edit(rel, text)
        git(self.repo, "add", "src", "tests", *(extra or {}))
        git(self.repo, "commit", "-q", "-m", message)
        if session:
            self.session("b", edits=["src/calc.py", "tests/test_calc.py"], last="finished")
        return git(self.repo, "rev-parse", "HEAD")

    def rebase_plan(self, plan_text):
        """A changed canonical plan, committed and accepted as the project's baseline before the manual work."""
        (self.repo / "docs" / "PLAN.md").write_text(plan_text, encoding="utf-8")
        git(self.repo, "add", "docs")
        git(self.repo, "commit", "-q", "-m", "docs: plan")
        self.configure(last_accepted_commit=git(self.repo, "rev-parse", "HEAD"))
        return git(self.repo, "rev-parse", "HEAD")

    def events_of(self, kind):
        return [json.loads(r["details"]) for r in self.conn.execute("SELECT details FROM audit_log WHERE "
                                                                     "type = ? ORDER BY id", (kind,))]

    def body(self):
        return html.unescape(self.texts()[-1])

    def everything(self):
        return html.unescape("\n".join(self.texts()))

    def claude_calls_of(self, role):
        f = self.tmp / "calls.jsonl"
        rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []
        return [r for r in rows if r["role"] == role]

    def verify_runs(self):
        return self.conn.execute("SELECT * FROM task_runs WHERE kind = 'verify' ORDER BY created_at").fetchall()

    def verify_request(self):
        return self.conn.execute("SELECT * FROM remote_requests WHERE kind = 'verify' ORDER BY created_at DESC "
                                 "LIMIT 1").fetchone()

    def acceptances(self):
        return self.conn.execute("SELECT * FROM task_acceptances").fetchall()

    def accept_approvals(self):
        return self.conn.execute("SELECT * FROM approvals WHERE operation = 'accept_task' ORDER BY created_at"
                                 ).fetchall()

    def nothing_developed(self):
        """No Writer ran, no development or commit approval exists, the project was never taken from the owner."""
        count = lambda q: self.conn.execute(q).fetchone()[0]  # noqa: E731
        self.assertEqual(self.claude_calls_of("writer"), [])
        self.assertEqual((count("SELECT COUNT(*) FROM approvals WHERE operation IN ('start_task', 'continue_task', "
                                "'commit_task')"), count("SELECT COUNT(*) FROM task_runs WHERE kind != 'verify'"),
                          count("SELECT COUNT(*) FROM claude_runs WHERE role = 'writer'")), (0, 0, 0))
        self.assertEqual(ProjectState.load(self.conn, "demo").ownership, O.HUMAN_ACTIVE)

    def progress(self):
        return pl.accepted_progress(self.conn, load_project_config("demo", self.ctx.projects_dir))

    def next_task(self):
        return pl.discover(self.conn, load_project_config("demo", self.ctx.projects_dir)).task_id

    def snapshots_left(self):
        d = self.tmp / "sandbox" / "verify"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []


class VerificationTests(External, tmw.Base):
    """No open decision: the registry's accepted pointer is DM-001, the owner committed DM-002 outside Jarvis."""

    def test_complete_external_task_is_verified_then_accepted_only_by_the_button_then_the_next_task_follows(self):
        head = self.commit_dm002()
        before = work_hash(self.repo)
        self.review(PASS)
        self.manual("check")
        check = self.conn.execute("SELECT * FROM remote_requests WHERE kind = 'manual'").fetchone()
        self.assertEqual(check["status"], "ANSWERED", check["detail"])
        [run] = self.verify_runs()
        self.assertEqual((run["status"], run["last_decision"]), ("ACCEPTED", "PASS"), run["detail"])
        self.assertEqual(self.stages(run["task_run_id"]),
                         ["VERIFY_START", "BASELINE", "WRITER_SKIPPED", "EVIDENCE", "REVIEW", "FINAL"])
        c = tf.load_contract(self.conn, run["contract_sha256"])
        self.assertEqual((c.task_id, c.baseline_commit, c.verify_target_commit, c.blocked_pending_human),
                         ("DM-002", self.dm001, head, []))
        self.assertIn("Implemented (task card scope): Add subtract(a, b) to `src/calc.py`", " ".join(
            c.acceptance_criteria))
        [rev] = self.claude_calls_of("reviewer")
        self.assertIn('"verification_only"', rev["stdin"])
        self.assertIn(f"{self.dm001}..{head}", rev["stdin"])
        self.assertFalse(Path(rev["cwd"]).resolve().is_relative_to(self.repo.resolve()))
        ev = next(x for x in tf.checkpoints(self.conn, run["task_run_id"]) if x["stage"] == "EVIDENCE")
        self.assertEqual((ev["changed_files"], ev["tests_passed"]), (["src/calc.py", "tests/test_calc.py"], True))
        self.assertEqual(self.snapshots_left(), [])                        # the isolated clone is gone
        self.nothing_developed()
        self.assertEqual((work_hash(self.repo), git(self.repo, "rev-parse", "HEAD")), (before, head))
        report = html.unescape(next(t for t in self.texts() if "manuel çalışmanın kontrolü" in t))
        for s in (f"{head[:7]} feat: subtraction (DM-002) — andığı görev: DM-002", "2) Doğrulama: başladı.",
                  "3) Reviewer onaylı tamamlanma: henüz yok.", "4) Jarvis kaydında resmî kabul: hayır",
                  "Writer yok, geliştirme yok"):
            self.assertIn(s, report)
        # verified is not accepted: progress is unchanged until the owner's button
        self.assertEqual((self.verify_request()["status"], self.acceptances()), ("ACCEPTANCE", []))
        # the owner's commit is progress (owner requirement 2026-10-23): the verified pointer stays, the next task moves
        self.assertEqual((self.progress(), self.next_task()), (("DM-001", self.dm001), "DM-003"))
        body = self.body()
        for s in ("görev kabul onayı", f"Reviewer ({run['reviewer_profile']})", "PASS", "3) Resmî kabul: henüz yok",
                  "sıradaki görev DM-003 olur", "Kod değişmez, commit yapılmaz", "İşlem: accept_task"):
            self.assertIn(s, body)
        aid, nonce = self.last_nonce()
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        [acc] = self.acceptances()
        self.assertEqual((acc["task_id"], acc["commit_sha"], acc["base_commit"], acc["approval_id"],
                          acc["task_run_id"]), ("DM-002", head, self.dm001, aid, run["task_run_id"]))
        done = tf._row(self.conn, run["task_run_id"])
        self.assertEqual((done["status"], done["commit_sha"]), ("COMMITTED", head))
        self.assertEqual((self.verify_request()["status"], approvals.get(self.conn, aid).status), ("FINISHED", "USED"))
        self.assertEqual(self.events_of("task_accepted")[0]["commit_sha"], head)
        self.assertIn("resmen kabul edildi", self.body())
        self.assertIn("Sıradaki görev: DM-003", self.body())
        self.assertEqual((self.progress(), self.next_task()), (("DM-002", head), "DM-003"))
        self.assertEqual(self.observe().commits_since_accepted, [])         # counted from the new acceptance
        self.assertEqual(json.loads((self.pdir / "demo" / "config.json").read_text(encoding="utf-8"))["current_task"],
                         "DM-002")                                         # the approved registry file is untouched
        # a repeated press and further passes change nothing; no code commit was made
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        self.assertEqual((len(self.acceptances()), git(self.repo, "rev-parse", "HEAD")), (1, head))
        # acceptance does not start the next canonical task: Jarvis plans it and asks (its own approval)
        rm.sync(self.conn, self.ctx)
        r = self.request()
        self.assertEqual((r["kind"], r["sender"], r["status"]), ("next", "jarvis", "PROPOSED"), (r["detail"], self.body()))
        self.assertEqual(self.proposed(r).task_id, "DM-003")
        self.assertIn("Başlamamı ister misin?", self.body())
        self.assertEqual(self.claude_calls_of("writer"), [])

    def test_unmet_acceptance_criteria_change_nothing_and_are_reported_precisely(self):
        self.commit_dm002(subtract=False)                       # the test is committed, the function is not
        self.review(unmet(pl_crit := "subtract"))
        self.manual("check")
        [run] = self.verify_runs()
        self.assertEqual(run["status"], "BLOCKED", run["detail"])
        body = self.body()
        for s in ("doğrulama sonucu", "kabule uygun değil", "Karşılanmayan kabul kriterleri:", pl_crit,
                  "Resmî kabul kaydı ve sıradaki görev değişmedi", "Writer başlatılmadı"):
            self.assertIn(s, body)
        self.assertEqual((self.accept_approvals(), self.acceptances()), ([], []))
        # the owner's commit is progress (owner requirement 2026-10-23): the verified pointer stays, the next task moves
        self.assertEqual((self.progress(), self.next_task()), (("DM-001", self.dm001), "DM-003"))
        self.nothing_developed()
        # a failed verification is never continued, committed or retried by a Writer
        with self.assertRaises(ContinuationError):
            build_package(self.conn, run["task_run_id"])
        with self.assertRaises(CommitError):
            commit_prepare(self.conn, run["task_run_id"], self.pdir)
        self.assertIsNotNone(interrupted_resume_refusal(self.conn, run))

    def test_canonically_required_file_outside_the_filename_heuristic_is_reviewed_not_rejected(self):
        plan = PLAN.replace("  the existing calculator tests.\n",
                            "  the existing calculator tests.\n\n- Record the subtraction decision as an ADR in the "
                            "project's decision log.\n")
        self.rebase_plan(plan)
        head = self.commit_dm002(extra={"docs/decisions/ADR-002-subtraction.md": "# ADR-002 Subtraction\n"})
        self.review(PASS)
        self.manual("check")
        report = html.unescape(next(t for t in self.texts() if "manuel çalışmanın kontrolü" in t))
        self.assertIn("dosya adı çıkarımının dışında kalan", report)
        self.assertIn("ne reddediyorum ne muaf sayıyorum", report)
        [checked] = self.events_of("remote_manual_checked")
        self.assertIn("docs/decisions/ADR-002-subtraction.md", checked["beyond_heuristic"])
        self.assertEqual((checked["blockers"], checked["verification"]), ([], "started"))
        [run] = self.verify_runs()
        c = tf.load_contract(self.conn, run["contract_sha256"])
        self.assertIn("docs/decisions/ADR-002-subtraction.md", c.allowed_paths)        # the exact file, no glob
        self.assertTrue(any(x.startswith("Canonical scope:") and "ADR-002-subtraction.md" in x
                            for x in c.acceptance_criteria))
        self.assertIn("Implemented (task card scope): Record the subtraction decision as an ADR", " ".join(
            c.acceptance_criteria))
        self.assertEqual(run["status"], "ACCEPTED", run["detail"])
        aid, nonce = self.last_nonce()
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.progress(), ("DM-002", head))

    def test_a_change_the_canonical_task_does_not_require_is_not_accepted(self):
        self.commit_dm002(extra={"notes/unrelated.txt": "an unrelated experiment\n"})
        self.review(unmet("Canonical scope:", scope_concerns=["notes/unrelated.txt is not part of DM-002"]))
        self.manual("check")
        [run] = self.verify_runs()
        self.assertEqual(run["status"], "BLOCKED")
        body = self.body()
        self.assertIn("Canonical scope: each of these changed files is required by DM-002", body)
        self.assertIn("Kapsam: notes/unrelated.txt is not part of DM-002", body)
        self.assertEqual((self.accept_approvals(), self.progress()[0]), ([], "DM-001"))

    def test_protected_and_instruction_file_changes_are_refused_before_any_review(self):
        # README.md is protected by the card's "do not touch"; a changed AGENTS.md differs from the owner-approved
        # instruction file, which the registered project's own gate refuses before any check of it
        for rel, why in (("README.md", "korunan dosyalar commit'lerde değişmiş: README.md"),
                         ("AGENTS.md", "instruction files need owner review: ['AGENTS.md']")):
            with self.subTest(rel):
                head = self.commit_dm002(extra={rel: "\nchanged by the manual work\n"})
                self.manual("check")
                body = self.everything()
                self.assertIn(why, body)
                self.assertEqual((self.verify_runs(), self.claude_calls_of("reviewer"), self.acceptances()), ([], [], []))
                git(self.repo, "reset", "-q", "--hard", self.dm001)
                self.assertNotEqual(git(self.repo, "rev-parse", "HEAD"), head)

    def test_commits_naming_only_another_roadmap_task_are_not_guessed_into_the_current_one(self):
        self.commit_dm002(message="feat: multiplication groundwork (DM-003)")
        self.manual("check")
        self.assertIn("DM-003 görevini anıyor, DM-002 görevini değil", self.body())
        self.assertIn("hangisi olduğunu söylemen gerekir", self.body())
        self.assertEqual(self.verify_runs(), [])

    def test_repository_drift_before_the_run_and_rewritten_history_before_acceptance_record_nothing(self):
        executor, self.ctx.executor = self.ctx.executor, None
        self.commit_dm002()
        self.manual("check")
        self.assertEqual(self.verify_request()["status"], "READY")
        self.edit("src/calc.py", "\n# later manual change\n")
        git(self.repo, "commit", "-qam", "feat: more (DM-002)")              # the owner kept committing
        self.ctx.executor = executor
        self.review(PASS)
        rm.sync(self.conn, self.ctx)
        [run] = self.verify_runs()
        self.assertEqual(run["status"], "BLOCKED")
        self.assertIn("repository drift", run["detail"])
        self.assertEqual((self.claude_calls_of("reviewer"), self.accept_approvals()), ([], []))
        # a fresh check verifies the new HEAD; then the history is rewritten before the owner approves
        self.manual("check")
        self.assertEqual(self.verify_runs()[-1]["status"], "ACCEPTED")
        aid, nonce = self.last_nonce()
        git(self.repo, "reset", "-q", "--hard", self.dm001)
        self.edit("src/calc.py", SUBTRACT)
        git(self.repo, "commit", "-qam", "feat: subtraction rewritten (DM-002)")
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        self.assertIn("kabul kaydedilmedi", self.everything())
        self.assertIn("no longer in the project's history", self.everything())
        self.assertEqual((self.acceptances(), self.progress()[0]), ([], "DM-001"))
        self.assertEqual(approvals.get(self.conn, aid).status, "FAILED")

    def test_concurrent_manual_session_and_uncommitted_work_are_left_alone(self):
        head = self.commit_dm002()
        self.edit("notes.txt", "the owner's next idea, uncommitted\n")
        sid = self.session("a", edits=["notes.txt"], last="tool_running", age_s=60)      # working right now
        session_file = next((self.pa_dir / "projects").rglob(f"{sid}.jsonl"))
        session_before = session_file.read_bytes()
        before = work_hash(self.repo)
        self.review(PASS)
        self.manual("check")
        report = html.unescape(next(t for t in self.texts() if "manuel çalışmanın kontrolü" in t))
        self.assertNotIn("çalışma sürüyor", report)
        self.assertIn(f"Şu an çalışan manuel oturum var (primary:{sid[:8]})", report)
        self.assertIn("Commit edilmemiş 1 değişiklik doğrulamaya dahil değil ve dokunulmadı", report)
        [run] = self.verify_runs()
        self.assertEqual(run["status"], "ACCEPTED", run["detail"])
        ev = next(x for x in tf.checkpoints(self.conn, run["task_run_id"]) if x["stage"] == "EVIDENCE")
        self.assertNotIn("notes.txt", ev["changed_files"])
        self.assertEqual((work_hash(self.repo), session_file.read_bytes(), git(self.repo, "rev-parse", "HEAD")),
                         (before, session_before, head))

    def test_repeated_check_cancellation_expiry_and_a_restart_never_duplicate_or_lose_the_acceptance(self):
        head = self.commit_dm002()
        self.review(PASS)
        self.manual("check")
        first = self.verify_request()
        self.manual("check")                                    # repeated: the verified result is reused
        self.assertIn("zaten doğrulandı", self.body())
        self.assertEqual((len(self.verify_runs()), len(self.accept_approvals())), (1, 1))
        rm.cancel(self.conn, first["request_id"], "owner")      # the owner withdraws the acceptance request
        self.assertEqual(approvals.get(self.conn, self.accept_approvals()[0]["approval_id"]).status, "CANCELLED")
        self.assertEqual(self.verify_runs()[0]["status"], "ACCEPTED")          # still verified, never accepted
        self.manual("check")                                    # asked again: a fresh approval, no new review
        self.assertEqual((len(self.verify_runs()), len(self.accept_approvals()), len(self.claude_calls_of("reviewer"))),
                         (1, 2, 1))
        r = self.verify_request()
        self.conn.execute("UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
                          ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
                           self.accept_approvals()[-1]["approval_id"]))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request(r["request_id"])["status"], "APPROVAL_EXPIRED")
        self.assertEqual(self.acceptances(), [])
        rm.repropose(self.conn, r["request_id"], "owner")
        rm.sync(self.conn, self.ctx)
        self.assertEqual((self.request(r["request_id"])["status"], len(self.accept_approvals())), ("ACCEPTANCE", 3))
        aid, nonce = self.last_nonce()
        self.press(aid, nonce)
        # Jarvis stops right after recording the acceptance, before it updated the request or told the owner
        vf.accept(self.conn, self.verify_runs()[0]["task_run_id"], aid)
        rm.sync(self.conn, self.ctx)
        rm.sync(self.conn, self.ctx)
        self.assertEqual((len(self.acceptances()), self.request(r["request_id"])["status"]), (1, "FINISHED"))
        self.assertEqual(sum("resmen kabul edildi" in t for t in self.texts()), 1)
        self.assertEqual(len(self.events_of("task_accepted")), 1)
        self.assertEqual(self.progress(), ("DM-002", head))
        with self.assertRaises(vf.VerificationError):           # applying it again is refused, nothing changes
            vf.accept(self.conn, self.verify_runs()[0]["task_run_id"], aid)

    def test_an_interrupted_verification_is_closed_by_recovery_and_never_retried(self):
        executor, self.ctx.executor = self.ctx.executor, None
        self.commit_dm002()
        self.manual("check")
        r = self.verify_request()
        tid = r["task_run_id"]
        snap = vf.snapshot_root(self.tmp / "sandbox") / tid
        snap.mkdir(parents=True)
        (snap / "file.txt").write_text("x", encoding="utf-8")
        self.conn.execute("UPDATE task_runs SET status = 'RUNNING', runner_pid = 999999, runner_started_at = ? WHERE "
                          "task_run_id = ?", (datetime.now(timezone.utc).isoformat(), tid))
        self.conn.execute("UPDATE remote_requests SET status = 'RUNNING' WHERE request_id = ?", (r["request_id"],))
        tf.checkpoint(self.conn, tid, "BASELINE", {"snapshot": str(snap)})
        recovery.reconcile(self.conn, sandbox_root=self.tmp / "sandbox", reviews_dir=self.tmp / "reviews",
                           recovery_dir=self.tmp / "recovery")
        run = tf._row(self.conn, tid)
        self.assertEqual((run["status"], run["resume_at"], snap.exists()), ("INTERRUPTED", None, False))
        self.assertIsNotNone(interrupted_resume_refusal(self.conn, run))
        self.ctx.executor = executor
        rm.sync(self.conn, self.ctx)
        self.assertIn("doğrulama yarıda kesildi", self.body())
        self.assertEqual((self.started, self.acceptances(), self.request(r["request_id"])["status"]),
                         ([], [], "FINISHED"))
        self.nothing_developed()

    def test_repeated_check_while_one_is_prepared_creates_no_second_one(self):
        self.commit_dm002()
        for _ in range(2):
            title, lines, _ = rm.submit(self.conn, "manuel çalışmanın kontrolü", "owner", self.ctx,
                                        project_hint="demo", kind="manual", mode="check")
        self.assertIn("kontrol zaten sürüyor", title)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM remote_requests").fetchone()[0], 1)
        self.assertEqual(len(self.events_of("remote_task_duplicate")), 1)

    def test_an_approved_handoff_is_neither_superseded_by_a_check_nor_replaced_by_new_work(self):
        self.partial_work("a", last="tool_running", age_s=60)
        r = self.manual()
        aid = self.approve_handoff()
        self.assertEqual(self.request()["status"], "ARMED")
        c = self.manual("check")                                    # a status check while the takeover is armed
        self.assertEqual(c["status"], "ANSWERED", c["detail"])
        self.assertIn("çalışma sürüyor", self.body())
        rm.submit(self.conn, "sıradaki görev", "owner", self.ctx, project_hint="demo", kind="next")
        refused = self.request()
        self.assertEqual(refused["status"], "REFUSED")
        self.assertIn("manuel çalışmayı devralma (devralma onaylı", refused["detail"])
        self.assertEqual((self.request(r["request_id"])["status"], approvals.get(self.conn, aid).status),
                         ("ARMED", "APPROVED"))
        self.assertEqual(self.started, [])


class OrdinaryRunProtectionTests(unittest.TestCase):
    """Writer/Reviewer runs keep "no commit after the baseline"; only a pinned verification contract differs."""

    SHA = "a" * 40

    def evidence(self, head, commits):
        return Evidence("repo", self.SHA, head, "main", "", commits, ["src/calc.py"], [], "", False, [], [],
                        tests=[], tests_run=True)

    def test_head_rule(self):
        ordinary = TaskContract(**contract_data(self.SHA))
        pinned = TaskContract(**contract_data(self.SHA, verify_target_commit="b" * 40))
        v = Verdict.model_validate(verdict())
        for contract, head, stopped in ((ordinary, "b" * 40, True),          # a commit after the baseline
                                        (ordinary, self.SHA, False),
                                        (pinned, "c" * 40, True),            # drift from the verified commit
                                        (pinned, "b" * 40, False)):
            decision, _, notes = apply_policy(v, contract, self.evidence(head, [] if head == self.SHA else [head]))
            self.assertEqual(decision == "STOP" and any("HEAD" in n for n in notes), stopped, (contract, head, notes))
        self.assertNotIn("verify_target_commit", ordinary.canonical_json())     # existing contract hashes unchanged


class ConversationalTests(External, tmw.ConversationTests):
    """Plain Telegram messages, the registry's open DM-002 pricing decision, and an unrelated second project."""

    # the inherited dialogue tests run in test_manual_work; only the scenarios below run here
    test_status_then_advance_takeover_then_cancel_in_plain_words = None
    test_next_task_is_not_prepared_on_top_of_uncommitted_manual_work = None

    def legacy_check_waiting_on_the_decision(self):
        """The real state before the fix: a check stuck in NEEDS_DECISION on the next task's pricing decision."""
        q = {"task": "DM-002", "question": DECISION, "key": decision_key(DECISION),
             "options": [{"text": "x", "source": "docs/ARCHITECTURE.md", "topic": "pricing"}], "constraints": []}
        self.conn.execute("INSERT INTO remote_requests(request_id, project, kind, status, sender, text, fields, "
                          "missing, detail, created_at, updated_at) VALUES ('a700b9c0', 'demo', 'manual', "
                          "'NEEDS_DECISION', 'owner', 'manuel çalışmanın kontrolü', ?, ?, 'DM-002: pricing', "
                          "'2026-10-22T13:18:39+00:00', '2026-10-22T13:18:39+00:00')",
                          (json.dumps({"objective": "manuel çalışmanın kontrolü", "project": "demo", "mode": "check"}),
                           json.dumps([q])))

    def test_the_owners_sentence_verifies_reports_and_accepts_only_by_the_button(self):
        self.legacy_check_waiting_on_the_decision()
        other = rm.submit(self.conn, "hesap makinesine üs alma ekle", "owner", self.ctx, project_hint="other")
        rm.sync(self.conn, self.ctx)
        other_id = self.conn.execute("SELECT request_id FROM remote_requests WHERE project = 'other' ORDER BY "
                                     "created_at DESC").fetchone()[0]
        other_before = self.request(other_id)["status"]
        head = self.commit_dm002()
        before = work_hash(self.repo)
        self.review(PASS)            # the Reviewer finds the decision deferred by the documents and every item met
        self.say(RECHECK, "check_manual_work", project="demo",
                 reply="Anladım Patron; DM-002'yi yeniden geliştirmeyeceğim, depoyu tarayıp doğruluyorum.")
        old = self.request("a700b9c0")
        self.assertEqual(old["status"], "CANCELLED")
        self.assertIn("yerine yeni kontrol", old["detail"])
        text = self.everything()
        self.assertNotIn("açık bir istek var", text)
        self.assertNotIn("kararına ihtiyacım var", text)                     # no pre-implementation decision
        # the decision names only DM-002, which the owner committed: it no longer blocks or is repeated
        # (owner requirement 2026-10-23); nothing is recorded on the owner's behalf
        self.assertNotIn(f"açık bir karar var: „{DECISION}“", text)
        [run] = self.verify_runs()
        c = tf.load_contract(self.conn, run["contract_sha256"])
        self.assertFalse(any(DECISION in x for x in c.acceptance_criteria))
        self.assertEqual(run["status"], "ACCEPTED", run["detail"])
        self.assertNotIn(f"Açık kalan karar (Jarvis kaydı): „{DECISION}“", self.body())
        # words approve nothing
        self.say("Evet, kabul ediyorum.", reply="Tamam Patron.")
        self.assertIn("Onay yalnız onay mesajındaki Onayla düğmesiyle verilir", self.body())
        self.assertEqual(self.acceptances(), [])
        aid, nonce = self.last_nonce()
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        self.assertEqual((self.progress(), self.next_task()), (("DM-002", head), "DM-003"))
        self.assertNotIn(f"Açık kalan karar: „{DECISION}“", self.body())
        # the decision itself is still open and was never recorded on the owner's behalf
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM owner_decisions").fetchone()[0], 0)
        self.assertEqual(load_project_config("demo", self.ctx.projects_dir).pending_human_decisions, [DECISION])
        self.nothing_developed()
        self.assertEqual((work_hash(self.repo), self.request(other_id)["status"]), (before, other_before))

    def test_a_decision_the_task_needs_blocks_acceptance_and_stays_open(self):
        self.commit_dm002()
        self.review(unmet("Open owner decision", decision="BLOCK", unresolved=[
            {"topic": "pricing", "why_blocking": "the commits implement package limits",
             "question_tr": "Paket limitleri ve fiyatlandırma kararı verildi mi?"}]))
        self.say(RECHECK, "check_manual_work", project="demo")
        [run] = self.verify_runs()
        self.assertEqual(run["status"], "BLOCKED")
        self.assertIn("Karar gerekiyor: Paket limitleri ve fiyatlandırma kararı verildi mi?", self.body())
        self.assertEqual((self.accept_approvals(), self.acceptances()), ([], []))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM owner_decisions").fetchone()[0], 0)
        self.nothing_developed()

    def test_conflicting_canonical_requirements_are_not_resolved_by_jarvis(self):
        # the card asks for a README update while its own "do not touch" block protects README.md
        plan = PLAN.replace("  the existing calculator tests.\n",
                            "  the existing calculator tests.\n\n- Document subtract in `README.md`.\n")
        self.rebase_plan(plan)
        self.commit_dm002(extra={"README.md": "\nsubtract(a, b) returns a - b\n"})
        self.say(RECHECK, "check_manual_work", project="demo")
        body = html.unescape(next(t for t in reversed(self.texts()) if "manuel çalışmanın kontrolü" in t))
        self.assertIn("Doğrulamayı başlatmadım", body)
        self.assertIn("korunan dosyalar commit'lerde değişmiş: README.md — önce senin bakman gerekir", body)
        self.assertEqual((self.verify_runs(), self.acceptances()), ([], []))

    def test_check_leaves_an_open_plan_request_alone_and_mentions_it_in_words(self):
        self.say("demo'da kaldığımız yerden devam edelim", "continue_plan", project="demo")
        plan = self.requests()[-1]
        self.assertEqual(plan["status"], "NEEDS_DECISION")
        self.commit_dm002()
        self.review(PASS)
        self.say(RECHECK, "check_manual_work", project="demo")
        self.assertEqual(self.request(plan["request_id"])["status"], "NEEDS_DECISION")   # untouched
        report = html.unescape(next(t for t in self.texts() if "manuel çalışmanın kontrolü" in t))
        self.assertIn("ayrıca açık bir isteğin var: yol haritasındaki sıradaki görevin planı (DM-002 için kararını "
                      "bekliyor)", report)
        self.assertNotIn(plan["request_id"], report)
        self.nothing_developed()

    def test_cancellation_and_replacement_in_plain_words(self):
        self.say("demo'da kaldığımız yerden devam edelim", "continue_plan", project="demo")
        plan = self.requests()[-1]
        self.say("Onu boşver, bunun yerine hesap makinesine çarpma ekle.", "new_task", project="demo",
                 task_text="hesap makinesine çarpma ekle", replaces_request_id=plan["request_id"])
        self.assertEqual(self.request(plan["request_id"])["status"], "CANCELLED")
        self.assertEqual(len(self.events_of("remote_task_replaced")), 1)
        new = self.requests()[-1]
        self.assertNotEqual(new["status"], "REFUSED", new["detail"])
        self.assertIn("Önceki isteği bıraktım: yol haritasındaki sıradaki görevin planı", self.everything())
        self.say("Vazgeçtim.", "cancel_request")
        self.assertEqual(self.request(new["request_id"])["status"], "CANCELLED")
        rm.submit(self.conn, "hesap makinesine bölme ekle", "owner", self.ctx, project_hint="demo")
        rm.submit(self.conn, "hesap makinesine üs alma ekle", "owner", self.ctx, project_hint="other")
        rm.sync(self.conn, self.ctx)
        self.conn.execute("DELETE FROM kv WHERE key = 'selected_project'")
        open_ = [r["request_id"] for r in self.requests() if r["status"] in rm.OPEN]
        self.assertEqual(len(open_), 2)
        self.say("Şunu iptal et.", "cancel_request")
        body = self.body()
        self.assertIn("Hangisini bırakayım?", body)
        self.assertIn("- demo: „hesap makinesine bölme ekle“", body)
        self.assertFalse(any(rid in body for rid in open_))
        self.assertEqual([r["request_id"] for r in self.requests() if r["status"] in rm.OPEN], open_)

    def test_running_work_is_never_cancelled_or_replaced_from_the_conversation(self):
        self.conn.execute("INSERT INTO task_runs(task_run_id, project, task_id, contract_sha256, workspace, status, "
                          "stage, writer_profile, reviewer_profile, kind, created_at, updated_at) VALUES ('tr1', "
                          "'demo', 'DM-002', 'x', ?, 'RUNNING', 'BASELINE', 'primary', 'secondary', 'task', "
                          "'2026-10-22T10:00:00+00:00', '2026-10-22T10:00:00+00:00')", (str(self.repo),))
        self.conn.execute("INSERT INTO remote_requests(request_id, project, kind, status, sender, text, fields, "
                          "missing, task_run_id, created_at, updated_at) VALUES ('run00001', 'demo', 'new', "
                          "'RUNNING', 'owner', 'çıkarma ekle', '{}', '[]', 'tr1', '2026-10-22T10:00:00+00:00', "
                          "'2026-10-22T10:00:00+00:00')")
        self.say("durum ne?", reply="Patron, demo'da bir görev çalışıyor.")
        self.say("bunun yerine sıradaki göreve geç", "continue_plan", project="demo", replaces_request_id="run00001")
        self.say("iptal et", "cancel_request", request_id="run00001", project="demo")
        self.assertEqual(self.request("run00001")["status"], "RUNNING")
        self.assertEqual(self.events_of("remote_task_replaced"), [])
        self.assertIn("İptal edilecek açık bir istek bulamadım", self.body())


if __name__ == "__main__":
    unittest.main()
