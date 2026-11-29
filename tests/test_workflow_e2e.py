"""One end-to-end project workflow (owner requirement 2026-10-22): Telegram intent -> project-state discovery ->
manual handoff -> Writer execution and error recovery -> Reviewer verification -> commit / formal acceptance ->
the next task, asked about and authorized (or not) in natural language.

Scenarios A-H of the requirement, each asserting state transitions and side effects (requests, approvals, task
runs, checkpoints, acceptances, ownership, repository content), never only text. Every project is a disposable
registered fixture (docs/PLAN.md with DM-001..DM-003; the registry says DM-001 accepted, DM-002 next). Manual Claude
Code sessions are session files in each profile's folder; Writer, Reviewer and conversation turns are
tests/fake_claude.py through the real adapter. Nothing real is started.
"""
from __future__ import annotations
import html
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals  # noqa: E402
from core import commit_flow as cf  # noqa: E402
from core import planning as pl  # noqa: E402
from core import recovery  # noqa: E402
from core import remote as rm  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.config import load_project_config  # noqa: E402
from core.db import connect  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import ProjectState  # noqa: E402
from core.tg_commands import make_handler  # noqa: E402
from helpers import CRITERIA, SUBTRACT_CALC, SUBTRACT_TEST, git  # noqa: E402
import test_manual_reconcile as tmr  # noqa: E402
import test_manual_work as tmw  # noqa: E402
from test_chat import ChatBase  # noqa: E402
from test_manual_work import SUB_TEST, work_hash  # noqa: E402
from test_planning import DECISION  # noqa: E402
from test_remote import OWNER  # noqa: E402
from test_task_flow import REPORT  # noqa: E402

PASS = {"verdict_from_contract": {}}
GOOD = {"writes": {"src/calc.py": SUBTRACT_CALC, "tests/test_calc.py": SUBTRACT_TEST}, "report": REPORT}
BUGGY = {"src/calc.py": SUBTRACT_CALC.replace("return a - b", "return (a + b)"), "tests/test_calc.py": SUBTRACT_TEST}
MULTIPLY = "\n\ndef multiply(a, b):\n    return a * b\n"
MUL_TEST = ("\n\nclass MultiplyTests(unittest.TestCase):\n    def test_multiply(self):\n"
            "        from calc import multiply\n        self.assertEqual(multiply(2, 3), 6)\n")


class Flow(tmr.External, tmw.Base):
    """The demo project without a Claude interpreter: plain messages go to the deterministic handler."""

    def script(self, writer, reviewer):
        """The Writer's and Reviewer's turns from now on (counters restart)."""
        (self.tmp / "fake_state.json").unlink(missing_ok=True)
        self.steps = (writer, reviewer)

    def run_row(self, r):
        return tf._row(self.conn, r["task_run_id"])

    def approval_of(self, r):
        return approvals.get(self.conn, self.run_row(r)["approval_id"])

    def runs_of(self, task):
        return self.conn.execute("SELECT * FROM task_runs WHERE task_id = ? AND kind != 'verify' ORDER BY created_at",
                                 (task,)).fetchall()

    def offers(self):
        return self.conn.execute("SELECT * FROM remote_requests WHERE kind = 'next' AND sender = 'jarvis' "
                                 "ORDER BY created_at").fetchall()

    def plain(self, text, sender=OWNER, chat="private"):
        self.msg(text, sender=sender, chat=chat)
        rm.sync(self.conn, self.ctx)

    def restart(self):
        """The service stops and starts again: a new connection, context and handler; restart recovery runs."""
        self.conn.close()
        self.conn = connect(self.tmp / "state" / "jarvis.db")
        old = self.ctx
        self.ctx = rm.RemoteContext(projects_dir=old.projects_dir, notifier=self.n, profiles=old.profiles,
                                    executor=self.run_inline, max_corrections=old.max_corrections,
                                    claude_processes=old.claude_processes, packages_dir=old.packages_dir,
                                    handoff_stable_s=old.handoff_stable_s)
        self.handler = make_handler(self.pdir, self.n, remote=self.ctx)
        recovery.reconcile(self.conn, sandbox_root=self.tmp / "sandbox", reviews_dir=self.tmp / "reviews",
                           recovery_dir=self.tmp / "recovery")

    def complete_dm002(self):
        """DM-002 planned, started with a plain yes, accepted by the Reviewer, committed through its approval."""
        r = self.cont()
        self.script([GOOD], [PASS])
        self.plain("Evet Jarvis, devam et.")
        self.assertEqual(self.run_row(r)["status"], "ACCEPTED", self.run_row(r)["detail"])
        [commit] = self.approvals_of("commit_task")
        caid, cnonce = self.last_nonce()
        self.assertEqual(caid, commit["approval_id"])
        self.press(caid, cnonce)
        cf.apply_approved(self.conn, self.n, self.pdir, self.settings.session_dirs)      # what `tick` runs
        rm.sync(self.conn, self.ctx)
        rm.sync(self.conn, self.ctx)
        return r


class ScenarioA(Flow):
    def test_a_no_manual_work_the_canonical_step_is_read_proposed_and_started_on_a_plain_yes(self):
        before = work_hash(self.repo)
        obs = self.observe()
        self.assertEqual((obs.sessions, obs.work, obs.commits_since_accepted), ([], [], []))
        r = self.cont()
        self.assertEqual((r["kind"], r["status"]), ("next", "PROPOSED"), r["detail"])
        c = self.proposed(r)
        self.assertEqual((c.task_id, c.canonical_source, c.baseline_commit), ("DM-002", "docs/PLAN.md#DM-002",
                                                                              self.dm001))
        for crit in [*CRITERIA, "Respected (task card, do not): `README.md` stays as written."]:
            self.assertIn(crit, c.acceptance_criteria)
        self.assertIn("README.md", c.protected_paths)
        body = html.unescape(self.texts()[-1])
        for s in ("DM-002 için geliştirme planını hazırladım", "Kabul kriterleri", "Başlamamı ister misin?"):
            self.assertIn(s, body)
        a = self.approval_of(r)
        self.assertEqual((a.status, a.operation, self.started, work_hash(self.repo)), ("PENDING", "start_task", [],
                                                                                       before))
        self.assertEqual(ProjectState.load(self.conn, "demo").ownership, O.HANDOFF_OFFERED)
        # the owner answers in words: exactly this approval is answered, by the authenticated owner chat
        self.script([GOOD], [PASS])
        self.msg("Evet Jarvis, devam et.")
        a = approvals.get(self.conn, a.approval_id)
        self.assertEqual((a.status, a.answered_by, a.answered_channel), ("APPROVED", f"telegram:{OWNER}", "telegram"))
        self.assertIn("DM-002 — Add subtraction için onayını aldım", html.unescape(self.texts()[-1]))
        [ev] = self.events_of("next_task_answered_in_words")
        self.assertEqual((ev["decision"], ev["accepted"], ev["task_id"], ev["approval_id"]),
                         ("approve", True, "DM-002", a.approval_id))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.started, [r["task_run_id"]])
        run = self.run_row(r)
        self.assertEqual((run["status"], run["task_id"], approvals.get(self.conn, a.approval_id).status),
                         ("ACCEPTED", "DM-002", "USED"))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.started, [r["task_run_id"]])                       # never started twice


class ScenarioB(Flow):
    def test_b_active_manual_work_is_waited_for_then_only_the_missing_requirement_is_completed(self):
        sid = self.partial_work("a", last="tool_running", age_s=60)          # src/calc.py done, the test is not
        manual_calc = (self.repo / "src" / "calc.py").read_text(encoding="utf-8")
        r = self.manual()                                                    # "take over and continue"
        self.assertEqual(r["status"], "PROPOSED", (r["detail"], self.texts()[-1]))
        self.assertEqual(self.run_row(r)["kind"], "handoff")
        self.approve_handoff()                                               # authorized in advance
        self.assertEqual((self.request()["status"], self.started, self.claude_calls()), ("ARMED", [], []))
        rm.sync(self.conn, self.ctx)
        self.assertEqual((self.request()["status"], self.started), ("ARMED", []))   # still working: it waits
        # the manual turn ends; Jarvis re-examines the repository and takes over only what is missing
        self.session("a", edits=["src/calc.py"], last="finished", age_s=1200, sid=sid)
        test_now = (self.repo / "tests" / "test_calc.py").read_text(encoding="utf-8")
        self.script([{"writes": {"tests/test_calc.py": test_now + SUB_TEST}, "report": REPORT}],
                    [{"verdict_from_contract": {"not_met": ["unit test"]}}, PASS])
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.started, [r["task_run_id"]])
        run = self.run_row(r)
        self.assertEqual(run["status"], "ACCEPTED", run["detail"])
        self.assertEqual(self.stages(run["task_run_id"]), ["APPROVED", "BASELINE", "WRITER_SKIPPED", "EVIDENCE",
                                                           "REVIEW", "WRITER_DONE", "EVIDENCE", "REVIEW", "FINAL"])
        [w] = self.claude_calls("writer")                                    # one Writer turn: the missing part
        self.assertIn("## CORRECTION", w["stdin"])
        self.assertIn("Complete the unmet criteria.", w["stdin"])
        self.assertEqual((self.repo / "src" / "calc.py").read_text(encoding="utf-8"), manual_calc)   # kept as is
        self.assertIn("class SubtractTests", (self.repo / "tests" / "test_calc.py").read_text(encoding="utf-8"))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.dm001)    # nothing committed by the handoff


class ScenarioC(Flow):
    def setUp(self):
        super().setUp()
        self.r = self.cont()
        self.aid, self.nonce = self.last_nonce()

    def test_c_a_writer_error_is_consumed_corrected_and_the_task_finished(self):
        self.script([{"writes": BUGGY, "fail": "max_turns"}, GOOD], [PASS])
        self.press(self.aid, self.nonce)
        rm.sync(self.conn, self.ctx)
        run = self.run_row(self.r)
        self.assertEqual((run["status"], run["attempt"]), ("ACCEPTED", 2), run["detail"])
        self.assertEqual(self.stages(run["task_run_id"]), ["APPROVED", "BASELINE", "WRITER_DONE", "EVIDENCE",
                                                           "WRITER_DONE", "EVIDENCE", "REVIEW", "FINAL"])
        cps = tf.checkpoints(self.conn, run["task_run_id"])
        self.assertEqual((cps[2]["ok"], cps[2]["failure"], cps[3]["writer_failure"], cps[3]["tests_passed"]),
                         (False, "MAX_TURNS", "MAX_TURNS", False))
        first, second = self.claude_calls("writer")
        for s in ("ended without its structured report (MAX_TURNS", "Jarvis's own run of the required tests",
                  "AssertionError: 8 != 2"):                                  # the actual failure, consumed
            self.assertIn(s, second["stdin"])
        self.assertIn("--resume", second["argv"])                           # the same conversation continues
        self.assertEqual(len(self.claude_calls("reviewer")), 1)
        self.assertEqual((self.repo / "src" / "calc.py").read_text(encoding="utf-8"), SUBTRACT_CALC)

    def test_c_a_reviewer_correction_carries_jarvis_s_failing_test_output(self):
        self.script([{"writes": BUGGY, "report": REPORT}, GOOD],
                    [{"verdict_from_contract": {"not_met": ["returning a - b"]}}, PASS])
        self.press(self.aid, self.nonce)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.run_row(self.r)["status"], "ACCEPTED", self.run_row(self.r)["detail"])
        _, second = self.claude_calls("writer")
        for s in ("Complete the unmet criteria.", "Jarvis's own run of the required tests", "AssertionError: 8 != 2"):
            self.assertIn(s, second["stdin"])

    def test_c_repeated_unresolved_failure_stops_safely_with_evidence_not_in_a_loop(self):
        self.script([{"writes": BUGGY, "fail": "max_turns"}], [PASS])          # every turn fails the same way
        self.press(self.aid, self.nonce)
        rm.sync(self.conn, self.ctx)
        run = self.run_row(self.r)
        self.assertEqual(run["status"], "BLOCKED")
        self.assertIn("correction limit (1) reached", run["detail"])
        self.assertEqual((len(self.claude_calls("writer")), len(self.claude_calls("reviewer"))),
                         (self.settings.max_corrections + 1, 0))
        self.assertEqual((self.repo / "src" / "calc.py").read_text(encoding="utf-8"), BUGGY["src/calc.py"])  # kept
        self.assertEqual((self.approvals_of("commit_task"), self.offers()), ([], []))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(len(self.claude_calls("writer")), self.settings.max_corrections + 1)   # nothing re-runs

    def test_c_a_writer_s_owner_decision_blocker_is_reported_not_worked_around(self):
        self.script([{"writes": BUGGY, "report": {**REPORT, "blocked_reasons": [
            "pricing for subtract is an owner decision the contract does not state"]}}], [PASS])
        self.press(self.aid, self.nonce)
        rm.sync(self.conn, self.ctx)
        run = self.run_row(self.r)
        self.assertEqual((run["status"], len(self.claude_calls("writer")), self.claude_calls("reviewer")),
                         ("BLOCKED", 1, []))
        self.assertIn("pricing for subtract is an owner decision", run["detail"])


class ScenarioD(Flow):
    def test_d_verified_task_is_committed_through_its_approval_and_progress_advances_once(self):
        registry = (self.pdir / "demo" / "config.json").read_bytes()
        r = self.complete_dm002()
        run = self.run_row(r)
        self.assertEqual(run["status"], "COMMITTED", run["detail"])
        self.assertEqual(git(self.repo, "rev-parse", "HEAD~1"), self.dm001)          # parent is the baseline
        self.assertEqual(run["commit_sha"], git(self.repo, "rev-parse", "HEAD"))
        self.assertIn(f"Jarvis-Task-Run: {run['task_run_id']}", git(self.repo, "log", "-1", "--format=%B"))
        cfg = load_project_config("demo", self.pdir)
        self.assertEqual(self.progress(), ("DM-002", run["commit_sha"]))
        self.assertEqual(pl.effective_config(self.conn, cfg).current_task, "DM-003")
        self.assertEqual((self.pdir / "demo" / "config.json").read_bytes(), registry)   # registry file untouched
        # Jarvis reports the completion and asks about the next canonical step; it starts nothing
        text = html.unescape(self.everything())
        for s in ("DM-002 — Add subtraction adımını tamamladım", "PASS", "commit edildi ve doğrulandı",
                  "Son kabul edilen görev: DM-002", "Bu yalnız DM-002'in tamamlanmasıdır; projenin bütünü değil",
                  "DM-003 için geliştirme planını hazırladım", "Başlamamı ister misin?"):
            self.assertIn(s, text)
        [offer] = self.offers()
        self.assertEqual((offer["status"], self.proposed(offer).task_id), ("PROPOSED", "DM-003"))
        self.assertEqual((self.runs_of("DM-003")[0]["status"], self.started), ("AWAITING_APPROVAL", [r["task_run_id"]]))
        # further passes and a restart neither repeat the offer nor advance progress again
        rm.sync(self.conn, self.ctx)
        self.restart()
        rm.sync(self.conn, self.ctx)
        self.assertEqual((len(self.offers()), len(self.runs_of("DM-003")), self.progress()[0]), (1, 1, "DM-002"))


class ScenarioE(ChatBase):
    """Natural language through the Claude interpreter; the code validates every interpretation."""

    def setUp(self):
        super().setUp()
        self.configure(pending_human_decisions=[])
        self.ctx.claude_processes = lambda: []
        self.offer = self.ask_next()

    def ask_next(self):
        """Jarvis finished DM-001's run and asks about the next canonical step (DM-002)."""
        rm.offer_next(self.conn, self.ctx, "demo", "finished-run", "DM-001", ["Patron, DM-001 tamamlandı."])
        rm.sync(self.conn, self.ctx)
        r = self.conn.execute("SELECT * FROM remote_requests WHERE kind = 'next' AND sender = 'jarvis' ORDER BY "
                              "created_at DESC LIMIT 1").fetchone()
        self.assertEqual(r["status"], "PROPOSED", r["detail"])
        self.assertIn("Başlamamı ister misin?", html.unescape(self.texts()[-1]))
        return r

    def run_of(self):
        return tf._row(self.conn, self.offer["task_run_id"])

    def approval(self):
        return approvals.get(self.conn, self.run_of()["approval_id"])

    def unchanged(self):
        self.assertEqual((self.approval().status, self.run_of()["status"], self.started),
                         ("PENDING", "AWAITING_APPROVAL", []))

    def test_e_a_plain_yes_authorizes_exactly_the_described_task(self):
        self.steps = ([GOOD], [PASS])
        sent = self.say("Evet Jarvis, devam et.", "start_next_task", project="demo", reply="Onayladım, başlıyorum!")
        offers = sent["payload"]["records"]["next_task_offers"]
        self.assertEqual([(o["project"], o["task"]) for o in offers], [("demo", "DM-002")])
        a = self.approval()
        self.assertEqual((a.status, a.answered_channel, a.answered_by), ("USED", "telegram", f"telegram:{OWNER}"))
        self.assertEqual(self.started, [self.offer["task_run_id"]])
        self.assertEqual(self.run_of()["status"], "ACCEPTED", self.run_of()["detail"])
        self.assertNotIn("Onayladım, başlıyorum!", self.all_text())          # the code says what it did
        self.assertIn("onayını aldım", html.unescape(self.all_text()))

    def test_e_other_affirmative_wording_is_understood(self):
        self.steps = ([GOOD], [PASS])
        self.say("Evet, sıradaki göreve geç.", "continue_plan", project="demo")   # Claude: "continue the plan"
        self.assertEqual((self.approval().status, self.started), ("USED", [self.offer["task_run_id"]]))
        self.assertEqual(len(self.requests()), 1)                            # no second plan was opened

    def test_e_a_plain_no_leaves_the_next_task_unstarted(self):
        self.say("Hayır, şimdilik bekle.", "decline_next_task", project="demo")
        self.assertEqual((self.approval().status, self.run_of()["status"], self.started),
                         ("REJECTED", "REJECTED", []))
        self.assertEqual(self.request(self.offer["request_id"])["status"], "REJECTED")
        self.assertEqual(ProjectState.load(self.conn, "demo").ownership, O.HUMAN_ACTIVE)
        self.assertIn("DM-002 başlamadı", html.unescape(self.all_text()))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.started, [])

    def test_e_ambiguous_or_unrelated_messages_never_start_anything(self):
        for text, intent in (("DM-002 tam olarak ne yapacak?", "talk"), ("Evet ama önce testleri anlat.",
                                                                          "start_next_task"),
                             ("Bugün hava çok güzel.", "talk"), ("Tamam.", "talk"), ("Belki yarın, bilmiyorum.",
                                                                                  "start_next_task")):
            self.say(text, intent, project="demo", reply="Anladım.")
            self.unchanged()
        self.assertIn("Başlamamı istiyorsan bunu açıkça söylemen yeterli", html.unescape(self.all_text()))
        self.assertNotIn("next_task_answered_in_words", self.events())

    def test_e_the_yes_is_bound_to_the_owner_chat_the_proposal_and_its_time(self):
        msg_before = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        self.assertIsNone(rm.answer_next_offer(self.conn, "Evet, başla.", f"telegram:{OWNER}", self.ctx,
                                               received_at=msg_before))       # written before Jarvis asked
        self.assertIsNone(rm.answer_next_offer(self.conn, "Evet, başla.", "cli", self.ctx,
                                               received_at=datetime.now(timezone.utc).isoformat()))
        self.assertIsNone(rm.answer_next_offer(self.conn, "Evet, başla.", f"telegram:{OWNER}", self.ctx,
                                               received_at=datetime.now(timezone.utc).isoformat(), project="other"))
        for sender, chat in ((7, "private"), (OWNER, "group")):               # not the owner / not the private chat
            self.msg("Evet, başla.", sender=sender, chat=chat)
        rm.sync(self.conn, self.ctx)
        self.unchanged()
        # a "yes" queued while Claude was unavailable, BEFORE Jarvis asked, is worked off later without Claude:
        # it is not an answer to this proposal (also not through the deterministic fallback)
        from core import chat
        qid = chat.enqueue(self.conn, "Evet, başla.", f"telegram:{OWNER}")
        self.conn.execute("UPDATE chat_pending SET created_at = ? WHERE id = ?", (msg_before, qid))
        self.ctx.interpret = lambda conn, payload: None
        fell_back = []
        chat.work_one(self.conn, self.ctx, fallback=lambda c, t, a: fell_back.append(t) or ("Jarvis", ["-"], None),
                      force=True)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(fell_back, ["Evet, başla."])
        self.unchanged()

    def test_e_while_claude_is_unavailable_a_clear_yes_still_works_and_nothing_else_is_guessed(self):
        self.ctx.interpret = lambda conn, payload: None
        self.msg("Belki, bilmiyorum.")                                      # unclear: kept for Claude, not guessed
        rm.sync(self.conn, self.ctx)
        self.unchanged()
        self.conn.execute("UPDATE chat_pending SET status = 'DONE' WHERE status = 'WAITING'")
        self.steps = ([GOOD], [PASS])
        self.msg("Başlayabilirsin.")
        rm.sync(self.conn, self.ctx)
        self.assertEqual((self.approval().status, self.started), ("USED", [self.offer["task_run_id"]]))

    def test_e_an_expired_proposal_is_prepared_again_not_started(self):
        self.conn.execute("UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
                          ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), self.approval().approval_id))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request(self.offer["request_id"])["status"], "APPROVAL_EXPIRED")
        old = self.approval().approval_id
        self.say("Evet, başla.", "start_next_task", project="demo")
        r = self.request(self.offer["request_id"])
        self.assertEqual((r["status"], self.started, approvals.get(self.conn, old).status),
                         ("PROPOSED", [], "EXPIRED"))
        self.assertNotEqual(tf._row(self.conn, r["task_run_id"])["approval_id"], old)   # a fresh approval

    def test_e_the_reply_classifier(self):
        for text in ("Evet Jarvis, devam et.", "Başlayabilirsin.", "Tamam, yap.", "Evet, sıradaki göreve geç.",
                     "Go ahead", "yes, start it"):
            self.assertEqual(rm.next_task_reply(text), "approve", text)
        for text in ("Hayır, şimdilik bekle.", "Şu anda başlama.", "Sonra yaparız.", "not now", "Vazgeç"):
            self.assertEqual(rm.next_task_reply(text), "decline", text)
        for text in ("DM-002 ne yapacak?", "Evet ama önce testleri anlat", "Tamam, şimdilik bekle", "Belki",
                     "Bugün hava güzel", "Evet " + "çok " * 12 + "güzel", "Sorun yok, başla"):
            self.assertIsNone(rm.next_task_reply(text), text)


class ScenarioF(Flow):
    def commit_dm003(self, message="feat: multiplication (DM-003)"):
        self.edit("src/calc.py", MULTIPLY)
        self.edit("tests/test_calc.py", MUL_TEST)
        git(self.repo, "add", "src", "tests")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def test_f_successive_external_tasks_are_verified_one_by_one_without_touching_active_work(self):
        c2 = self.commit_dm002()
        c3 = self.commit_dm003()
        self.edit("notes.txt", "the owner's next idea, uncommitted\n")          # newer unfinished work
        sid = self.session("a", edits=["notes.txt"], last="tool_running", age_s=60)
        session_file = next((self.pa_dir / "projects").rglob(f"{sid}.jsonl"))
        before, session_before = work_hash(self.repo), session_file.read_bytes()
        self.review(PASS)
        self.manual("check")
        [v2] = self.verify_runs()
        c = tf.load_contract(self.conn, v2["contract_sha256"])
        self.assertEqual((c.task_id, c.baseline_commit, c.verify_target_commit, v2["status"]),
                         ("DM-002", self.dm001, c2, "ACCEPTED"))
        base = next(x for x in tf.checkpoints(self.conn, v2["task_run_id"]) if x["stage"] == "BASELINE")
        self.assertEqual(base["reviewed_commits"], [c2])                        # DM-003 is not mixed in
        [rev] = self.claude_calls_of("reviewer")
        self.assertIn(f"{self.dm001}..{c2}", rev["stdin"])
        self.assertNotIn(c3, rev["stdin"])
        report = html.unescape(next(t for t in self.texts() if "manuel çalışmanın kontrolü" in t))
        self.assertIn(f"İncelenecek aralık: {self.dm001[:7]}..{c2[:7]}", report)
        self.assertIn("Sonraki görev(ler)i anan 1 commit", report)
        aid, nonce = self.last_nonce()
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.progress(), ("DM-002", c2))
        # asked about the next task: the owner already committed DM-003, which is progress (owner requirement
        # 2026-10-23), so nothing is left to develop on the roadmap and nothing is planned over it
        rm.sync(self.conn, self.ctx)
        [offer] = self.offers()
        self.assertEqual(offer["status"], "ANSWERED", offer["detail"])
        self.assertIn("DM-003 tamamlandı ve commit edildi; yol haritasında başka görev yok", offer["detail"])
        self.assertEqual((self.approvals_of("start_task"), self.claude_calls_of("writer")), ([], []))
        # the owner asks for the check: DM-003 alone, from the accepted DM-002 commit
        self.manual("check")
        v3 = self.verify_runs()[-1]
        c = tf.load_contract(self.conn, v3["contract_sha256"])
        self.assertEqual((c.task_id, c.baseline_commit, c.verify_target_commit, v3["status"]),
                         ("DM-003", c2, c3, "ACCEPTED"))
        aid, nonce = self.last_nonce()
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.progress(), ("DM-003", c3))
        self.assertEqual([(a["task_id"], a["commit_sha"]) for a in self.acceptances()], [("DM-002", c2),
                                                                                         ("DM-003", c3)])
        self.assertEqual((work_hash(self.repo), session_file.read_bytes(), git(self.repo, "rev-parse", "HEAD")),
                         (before, session_before, c3))                        # the active workspace untouched
        self.nothing_developed()

    def test_f_interleaved_task_commits_are_not_split_by_guessing(self):
        self.commit_dm002()
        self.commit_dm003()
        self.edit("src/calc.py", "\n# DM-002 follow-up\n")
        git(self.repo, "commit", "-qam", "fix: subtraction edge case (DM-002)")
        self.review(PASS)
        self.manual("check")
        self.assertIn("görevlerin commit'leri iç içe", self.body())
        self.assertEqual((self.verify_runs(), self.accept_approvals()), ([], []))

    def test_f_a_later_task_committed_while_the_check_waits_is_not_drift(self):
        executor, self.ctx.executor = self.ctx.executor, None
        c2 = self.commit_dm002()
        self.manual("check")
        self.assertEqual(self.verify_request()["status"], "READY")
        self.commit_dm003()                                     # the owner moves on to the next task meanwhile
        self.ctx.executor = executor
        self.review(PASS)
        rm.sync(self.conn, self.ctx)
        [run] = self.verify_runs()
        self.assertEqual((run["status"], tf.load_contract(self.conn, run["contract_sha256"]).verify_target_commit),
                         ("ACCEPTED", c2), run["detail"])


class ScenarioG(Flow):
    def test_g_long_running_manual_work_blocks_planning_and_a_yes_cannot_start_a_writer(self):
        self.session("b", last="processing", age_s=3 * 3600)                   # silent for three hours...
        self.procs = [self.proc(5 * 3600)]                                     # ...its process still running
        r = self.cont()
        self.assertEqual(r["status"], "ANSWERED", r["detail"])
        self.assertIn("çalışan bir manuel Claude Code oturumu var", r["detail"])
        self.plain("Evet, başla.")
        self.assertEqual((self.approvals_of("start_task"), self.started, self.claude_calls()), ([], [], []))

    def test_g_an_open_decision_is_never_answered_or_bypassed_by_a_plain_yes(self):
        self.configure(pending_human_decisions=[DECISION])
        r = self.cont()
        self.assertEqual(r["status"], "NEEDS_DECISION")
        self.plain("Evet, başla.")
        self.assertIn("“evet” tek başına bir karar değil", html.unescape(self.texts()[-1]))
        self.assertEqual((self.decisions(), self.approvals_of("start_task"), self.started), ([], [], []))
        self.assertEqual(self.request(r["request_id"])["status"], "NEEDS_DECISION")

    def test_g_commit_is_never_approved_in_words_and_protected_changes_never_reach_a_commit(self):
        r = self.cont()
        self.script([GOOD], [PASS])
        self.plain("Tamam, yap.")
        self.assertEqual(self.run_row(r)["status"], "ACCEPTED")
        [commit] = self.approvals_of("commit_task")
        self.plain("Evet, commit et.")
        self.assertEqual((approvals.get(self.conn, commit["approval_id"]).status, git(self.repo, "rev-parse", "HEAD")),
                         ("PENDING", self.dm001))
        self.assertEqual(self.offers(), [])                                   # no next task before the commit

    def test_g_protected_file_changed_by_the_writer_stops_the_task(self):
        r = self.cont()
        self.script([{"writes": {**GOOD["writes"], "README.md": "rewritten\n"}, "report": REPORT}], [PASS])
        self.plain("Başlayabilirsin.")
        run = self.run_row(r)
        self.assertEqual(run["status"], "STOPPED", run["detail"])
        self.assertEqual((self.approvals_of("commit_task"), self.offers()), ([], []))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.dm001)


class ScenarioH(Flow):
    def test_h_a_pending_conversational_authorization_survives_a_restart_and_starts_once(self):
        r = self.cont()
        self.restart()
        self.assertEqual(self.approval_of(r).status, "PENDING")
        self.script([GOOD], [PASS])
        self.plain("Evet Jarvis, devam et.")
        self.assertEqual(self.started, [r["task_run_id"]])
        self.restart()
        rm.sync(self.conn, self.ctx)
        self.plain("Evet Jarvis, devam et.")                                   # repeated after the restart
        self.assertEqual((self.started, len(self.runs_of("DM-002"))), ([r["task_run_id"]], 1))
        self.assertEqual(self.approval_of(r).status, "USED")

    def test_h_an_armed_handoff_survives_a_restart_and_starts_once(self):
        sid = self.partial_work("a", last="tool_running", age_s=60)
        r = self.manual()
        self.approve_handoff()
        self.assertEqual(self.request()["status"], "ARMED")
        self.restart()
        rm.sync(self.conn, self.ctx)
        self.assertEqual((self.request(r["request_id"])["status"], self.started), ("ARMED", []))
        self.session("a", edits=["src/calc.py", "tests/test_calc.py"], last="finished", age_s=1200, sid=sid)
        self.edit("tests/test_calc.py", SUB_TEST)
        self.script([GOOD], [PASS])
        rm.sync(self.conn, self.ctx)
        self.restart()
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.started, [r["task_run_id"]])
        self.assertEqual(self.run_row(r)["status"], "ACCEPTED", self.run_row(r)["detail"])

    def test_h_acceptance_and_the_next_offer_are_never_duplicated_by_a_restart(self):
        head = self.commit_dm002()
        self.review(PASS)
        self.manual("check")
        aid, nonce = self.last_nonce()
        self.press(aid, nonce)
        self.restart()
        rm.sync(self.conn, self.ctx)
        self.restart()
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        rm.sync(self.conn, self.ctx)
        self.assertEqual((len(self.acceptances()), self.progress(), len(self.offers())), (1, ("DM-002", head), 1))
        self.assertEqual(self.offers()[0]["status"], "PROPOSED")
        self.assertEqual(self.proposed(self.offers()[0]).task_id, "DM-003")


if __name__ == "__main__":
    unittest.main()
