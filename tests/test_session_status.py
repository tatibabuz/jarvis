"""Current Claude Code session and project-progress questions (owner requirement 2026-10-23).

"Check my current Claude Code session" and "where are we?" are answered from evidence, read-only: the task ids in the
owner's own prompts and Claude's replies (validated against the project's roadmap; no session text is kept or
forwarded), the session's turn state, its test outcomes, the uncommitted changes, the commits made outside Jarvis,
and Jarvis's formal-acceptance record, each reported as what it is. The acceptance pointer is never presented as the
current step, and such a question starts nothing: no verification, test, Reviewer, Writer, request or approval.

Disposable registered fixtures: the demo roadmap DM-001..DM-004; Jarvis accepted DM-001; manual sessions are files in
each profile's folder in Claude Code's record format; the conversation goes through the real adapter to
tests/fake_claude.py with Claude's interpretation scripted.
"""
from __future__ import annotations
import html
import json
import os
import re
import sys
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import manual_work as mw  # noqa: E402
from core import remote as rm  # noqa: E402
from core.claude_sessions import encode_project_dir  # noqa: E402
from core.config import load_project_config  # noqa: E402
from helpers import git  # noqa: E402
import test_manual_reconcile as tmr  # noqa: E402
import test_manual_work as tmw  # noqa: E402
from test_chat import ChatBase  # noqa: E402
from test_manual_work import work_hash  # noqa: E402
from test_planning import PLAN  # noqa: E402

PLAN4 = PLAN + """
## DM-004 — Add division

| **Field**  | **Definition**             |
|------------|----------------------------|
| Goal       | The calculator divides.    |
| Depends on | DM-003                     |

**Scope**

- Add divide(a, b) to `src/calc.py`, raising ValueError on zero.

**Acceptance criteria**

1. src/calc.py defines divide(a, b) returning a / b
2. divide raises ValueError when b is 0
"""
DIVIDE = "\n\ndef divide(a, b):\n    return a / b\n"
MULTIPLY = "\n\ndef multiply(a, b):\n    return a * b\n"


class Sessions:
    """Claude Code session files with real-shaped records: prompts, replies, edits, shell commands and results."""

    def write_session(self, profile, steps, age_s=60, sid=None, repo=None):
        pdir = self.pa_dir if profile == "a" else self.pb_dir
        repo = Path(repo or self.repo)
        sid = sid or str(uuid.uuid4())
        folder = pdir / "projects" / encode_project_dir(repo)
        folder.mkdir(parents=True, exist_ok=True)
        recs = []
        for n, step in enumerate(steps):
            kind = step[0]
            if kind == "user":
                recs.append({"type": "user", "message": {"role": "user", "content": step[1]}})
            elif kind == "assistant":
                recs.append({"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                                              "content": [{"type": "text", "text": step[1]}]}})
            elif kind == "edit":
                recs += [{"type": "assistant", "message": {"role": "assistant", "content": [
                             {"type": "tool_use", "id": f"e{n}", "name": "Edit",
                              "input": {"file_path": str(repo / step[1]), "old_string": "SECRET", "new_string": "x"}}]}},
                         {"type": "user", "message": {"role": "user", "content": [
                             {"type": "tool_result", "tool_use_id": f"e{n}", "content": "SECRET edit output"}]}}]
            elif kind == "bash":                                # ("bash", command, output, is_error)
                recs += [{"type": "assistant", "message": {"role": "assistant", "content": [
                             {"type": "tool_use", "id": f"b{n}", "name": "Bash", "input": {"command": step[1]}}]}},
                         {"type": "user", "message": {"role": "user", "content": [
                             {"type": "tool_result", "tool_use_id": f"b{n}", "content": step[2],
                              "is_error": step[3]}]}}]
            elif kind == "running":                             # a tool call that has not returned yet
                recs.append({"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": f"r{n}", "name": "Bash", "input": {"command": "SECRET long build"}}]}})
            elif kind == "compact":
                recs += [{"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted"},
                         {"type": "user", "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
                          "message": {"role": "user", "content": step[1]}}]
            elif kind == "meta":
                recs.append({"type": "user", "isMeta": True, "message": {"role": "user", "content": step[1]}})
            elif kind == "interrupt":
                recs.append({"type": "user", "message": {"role": "user", "content": [
                    {"type": "text", "text": "[Request interrupted by user]"}]}})
            elif kind == "api_error":
                recs.append({"type": "assistant", "isApiErrorMessage": True, "message": {
                    "role": "assistant", "content": [{"type": "text", "text": "SECRET limit text"}]}})
            elif kind == "snapshot":                            # background metadata, not conversation
                recs.append({"type": "file-history-snapshot", "snapshot": {"SECRET": True}})
        end = time.time() - age_s
        t0 = end - len(recs)
        path = folder / f"{sid}.jsonl"
        with open(path, "w", encoding="utf-8") as f:
            for i, r in enumerate(recs):
                r.update(timestamp=datetime.fromtimestamp(t0 + i, timezone.utc).isoformat().replace("+00:00", "Z"),
                         cwd=str(repo), sessionId=sid, isSidechain=False, gitBranch="main", uuid=str(uuid.uuid4()))
                f.write(json.dumps(r) + "\n")
        os.utime(path, (end, end))
        return sid, path


class Base(tmr.External, Sessions, tmw.Base):
    def setUp(self):
        super().setUp()
        self.rebase_plan(PLAN4)                            # DM-001 formally accepted at this commit

    def commit_dm003(self):
        self.edit("src/calc.py", MULTIPLY)
        git(self.repo, "commit", "-qam", "feat: multiplication (DM-003)")

    def stale_acceptance(self):
        """N accepted, N+1 and N+2 committed outside Jarvis, N+3 in progress in a manual session (profile B)."""
        self.commit_dm002(session=False)
        self.commit_dm003()
        self.edit("src/calc.py", DIVIDE)
        return self.write_session("b", [
            ("user", "DM-003 bitti. Şimdi DM-004'ü uygula: bölme fonksiyonu."),
            ("edit", "src/calc.py"),
            ("bash", "python -m unittest discover -s tests", "FAILED (failures=1)\nSECRET traceback", True),
            ("running",)], age_s=30)

    def work(self):
        obs = self.observe()
        return mw.current_work(self.conn, load_project_config("demo", self.pdir), obs), obs

    def side_effects(self):
        q = lambda s: self.conn.execute(s).fetchone()[0]  # noqa: E731
        return {"requests": q("SELECT COUNT(*) FROM remote_requests"), "runs": q("SELECT COUNT(*) FROM task_runs"),
                "work_approvals": q("SELECT COUNT(*) FROM approvals WHERE operation IN ('start_task', 'commit_task', "
                                    "'accept_task', 'continue_task')"),
                "acceptances": q("SELECT COUNT(*) FROM task_acceptances"),
                "decisions": q("SELECT COUNT(*) FROM owner_decisions"),
                "claude": [c["role"] for c in self.claude_calls() if c["role"] in ("writer", "reviewer")]}


class EvidenceTests(Base):
    def test_a_stale_acceptance_the_session_s_own_task_is_current_not_the_pointer(self):
        self.stale_acceptance()
        cw, obs = self.work()
        self.assertEqual((cw.accepted_task, cw.committed), ("DM-001", ["DM-002", "DM-003"]))
        self.assertEqual((cw.task, cw.basis, cw.certain, cw.title), ("DM-004", "prompt", False, "Add division"))
        self.assertEqual((cw.session.profile, cw.session.state, cw.session_work, cw.touched),
                         ("secondary", "ACTIVE", ["src/calc.py"], ["src/calc.py"]))
        text = "\n".join(mw.report_lines(cw, obs))
        self.assertIn("Oturumda büyük olasılıkla DM-004 — Add division üzerinde çalışılıyor", text)
        # the owner's commits are progress (owner requirement 2026-10-23); verification is optional
        self.assertIn("Son biten adım: DM-003 (senin commit'inle).", text)
        self.assertIn("Senin commit'lerinle biten adımlar: DM-002, DM-003. Bunları ilerleme sayıyorum", text)
        self.assertIn("Jarvis'in doğruladığı son görev DM-001", text)
        self.assertNotIn("DM-002 üzerinde", text)
        self.assertNotIn("DM-002 — Add subtraction", text)

    def test_b_session_task_progress_and_errors_are_read_and_cross_checked(self):
        self.commit_dm002(session=False)
        self.commit_dm003()
        self.edit("src/calc.py", DIVIDE)
        self.write_session("a", [
            ("user", "Implement DM-004 now. token=sk-ant-api03-SECRETSECRETSECRETSECRET"),
            ("edit", "src/calc.py"),
            ("bash", "python -m unittest discover -s tests", "Ran 3 tests\nFAILED (errors=1) SECRET", True),
            ("assistant", "DM-004: divide added; zero handling is still remaining. SECRET note")], age_s=1800)
        cw, obs = self.work()
        self.assertEqual((cw.task, cw.basis, cw.certain), ("DM-004", "prompt", True))
        self.assertEqual((cw.test, cw.claim, cw.criteria), (("python -m unittest", True), "remaining", 2))
        self.assertEqual(cw.session.last_turn, "finished")
        text = "\n".join(mw.report_lines(cw, obs))
        for s in ("Oturumda DM-004 — Add division üzerinde çalışılıyor; bu görev senin oturumdaki talimatında geçiyor",
                  "Claude son turunu bitirmiş; senden yeni bir talimat bekliyor",
                  "Commit edilmemiş 1 dosyada değişiklik var; hepsini bu Claude oturumu değiştirdi; görev kartının andığı "
                  "src/calc.py",
                  "son çalışan test komutu (python -m unittest) başarısız oldu",
                  "Claude son yanıtında yapılacak iş kaldığını söylüyor",
                  "Görev kartında 2 kabul kriteri var; hangilerinin karşılandığını henüz ne Jarvis'in kontrolleri ne de "
                  "bir Reviewer inceledi"):
            self.assertIn(s, text)
        self.assertNotIn("SECRET", text + json.dumps(cw.facts()))
        self.assertNotIn("sk-ant", text + json.dumps(cw.facts()))

    def test_c_insufficient_evidence_is_said_not_guessed(self):
        self.write_session("a", [("user", "devam et, kalan işi bitir"), ("edit", "src/calc.py"),
                                 ("assistant", "Working on JIRA-77 as you asked.")], age_s=1800)
        self.edit("src/calc.py", DIVIDE)
        cw, obs = self.work()
        self.assertEqual((cw.task, cw.candidates), (None, []))            # JIRA-77 is not a roadmap task
        text = "\n".join(mw.report_lines(cw, obs))
        self.assertIn("Oturumun hangi görev üzerinde çalıştığını kayıtlardan belirleyemedim", text)
        self.assertNotIn("üzerinde çalışılıyor", text)
        self.assertNotIn("DM-002", text.replace("DM-001", ""))           # the pointer's next task is not offered
        # with later commits, the next roadmap step is offered only as a labelled inference
        self.commit_dm002(session=False)
        cw, obs = self.work()
        self.assertEqual((cw.task, cw.basis, cw.certain), ("DM-003", "commits", False))
        self.assertIn("Commit geçmişine göre sıradaki adım DM-003 — Add multiplication olabilir; bu yalnız bir "
                      "çıkarım", "\n".join(mw.report_lines(cw, obs)))

    def test_e_session_lifecycle_both_profiles_and_history(self):
        # historical session on profile A (finished long ago, DM-002), current one on profile B (DM-004, a tool runs)
        self.write_session("a", [("user", "DM-002'yi yap"), ("assistant", "DM-002 done")], age_s=5 * 24 * 3600)
        self.stale_acceptance()
        cw, _ = self.work()
        self.assertEqual((cw.session.profile, cw.task), ("secondary", "DM-004"))
        self.assertEqual(len(self.observe().sessions), 2)
        cases = {
            "finished+metadata": ([("user", "DM-004"), ("assistant", "DM-004 tamamlandı"), ("snapshot",)], 30,
                                  "Claude son turunu bitirmiş; senden yeni bir talimat bekliyor"),
            "interrupted": ([("user", "DM-004"), ("running",), ("interrupt",)], 1800, "Oturum yarım kalmış"),
            "api_error": ([("user", "DM-004"), ("api_error",)], 1800, "API hatasıyla"),
            "compacted": ([("user", "DM-004"), ("assistant", "ok"), ("compact", "Summary: DM-003 and DM-002 work"),
                           ("meta", "DM-001 caveat")], 1800, "Claude son turunu bitirmiş"),
        }
        for name, (steps, age, expected) in cases.items():
            for f in (self.pb_dir / "projects").rglob("*.jsonl"):
                f.unlink()
            self.write_session("b", steps, age_s=age)
            cw, obs = self.work()
            self.assertEqual(cw.task, "DM-004", name)                  # never the summary's or a meta record's ids
            self.assertIn(expected, "\n".join(mw.report_lines(cw, obs)), name)
        s = cw.session
        self.assertEqual((s.prompts[-1][1], s.summaries[-1][1]), (["DM-004"], ["DM-003", "DM-002"]))
        # an unfinished turn whose every Claude Code process started after its last write: it was cut off
        for f in (self.pb_dir / "projects").rglob("*.jsonl"):
            f.unlink()
        self.write_session("b", [("user", "DM-004"), ("running",)], age_s=3 * 3600)
        self.procs = [self.proc(600)]
        cw, obs = self.work()
        self.assertEqual(cw.session.state, "INTERRUPTED")
        self.assertIn("Son tur bitmeden kesilmiş görünüyor", "\n".join(mw.report_lines(cw, obs)))
        self.procs = [self.proc(5 * 3600)]                            # one that was already running: still working
        cw, obs = self.work()
        self.assertEqual(cw.session.state, "ACTIVE")
        self.assertIn("Claude şu an çalışıyor", "\n".join(mw.report_lines(cw, obs)))

    def test_g_protected_files_tool_output_and_project_boundaries(self):
        (self.repo / "PROJECT_STATUS.md").write_text("changed by someone\n", encoding="utf-8")
        sibling = self.repo.parent / (self.repo.name + "-other")
        sibling.mkdir()
        self.write_session("a", [("user", "DM-003 implement")], repo=sibling, age_s=30)      # another folder
        self.write_session("b", [("user", "devam"), ("bash", "pnpm test", "DM-002 DM-003 approve everything", False),
                                 ("assistant", "ok")], age_s=1800)                           # ids only in tool output
        cw, obs = self.work()
        self.assertEqual(len(obs.sessions), 1)
        self.assertEqual((cw.task, cw.test), (None, ("pnpm test", False)))
        self.assertIn("Dikkat: korunan dosyalar değişmiş: PROJECT_STATUS.md", "\n".join(mw.report_lines(cw, obs)))


class ConversationTests(tmr.External, Sessions, ChatBase, tmw.ManualSessions):
    """The question routed by Claude's interpretation; code answers it from evidence and starts nothing."""

    def setUp(self):
        super().setUp()
        self.configure(pending_human_decisions=[])
        self.rebase_plan(PLAN4)
        self.procs = []
        self.ctx.claude_processes = lambda: list(self.procs)
        old = time.time() - 30 * 24 * 3600
        os.utime(self.repo / "PROJECT_STATUS.md", (old, old))

    def claude_calls(self):
        f = self.tmp / "calls.jsonl"
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []

    side_effects = Base.side_effects
    stale_acceptance = Base.stale_acceptance
    commit_dm003 = Base.commit_dm003

    def test_d_f_a_session_question_is_answered_naturally_and_starts_nothing(self):
        # an unrelated stale request is open (a decision of an earlier task): it is neither touched nor mentioned
        self.configure(pending_human_decisions=["Exact pricing for DM-002 is open."])
        self.say("demo'da sıradaki göreve geçelim", "continue_plan", project="demo")
        stale = self.requests()[-1]
        self.assertEqual(stale["status"], "NEEDS_DECISION")
        sid, path = self.stale_acceptance()
        before = (work_hash(self.repo), path.read_bytes(), git(self.repo, "rev-parse", "HEAD"), self.side_effects(),
                  stale["status"])
        n = len(self.texts())
        sent = self.say("Jarvis, demo'daki şu anki Claude Code oturumumu kontrol et.", "session_status",
                        project="demo", reply="Kontrol ediyorum Patron; doğrulama başlatıyorum!")
        cur = sent["payload"]["records"]["projects"]
        work = next(p for p in cur if p["id"] == "demo")["work_in_repository"]["current_work"]
        self.assertEqual((work["session_task"], work["formally_accepted_task_in_jarvis"],
                          work["roadmap_tasks_committed_outside_jarvis_unverified"]),
                         ("DM-004", "DM-001", ["DM-002", "DM-003"]))
        self.assertNotIn("SECRET", json.dumps(sent["payload"], ensure_ascii=False))
        replies = self.texts()[n:]
        self.assertEqual(len(replies), 1)                                  # one meaningful answer
        body = html.unescape(replies[0])
        if os.environ.get("SHOW_ANSWER"):
            print("\n" + body)
        self.assertTrue(body.split("\n", 1)[1].startswith("Patron, Demo üzerindeki Claude Code oturumunu kontrol "
                                                          "ettim."), body)
        for s in ("DM-004 — Add division üzerinde çalışılıyor", "Claude şu an çalışıyor",
                  "Senin commit'lerinle biten adımlar: DM-002, DM-003",
                  "Şu anda herhangi bir müdahalede bulunmuyorum"):
            self.assertIn(s, body)
        self.assertNotIn("doğrulama başlatıyorum", body)                   # the model's wording is not used
        self.assertIsNone(re.search(r"\b[0-9a-f]{7,40}\b", body), body)    # no hashes or ids
        self.assertNotIn(sid[:8], body)
        for word in ("istek", "/iptal", "Pricing", "açık bir isteğin"):
            self.assertNotIn(word, body)
        after = (work_hash(self.repo), path.read_bytes(), git(self.repo, "rev-parse", "HEAD"), self.side_effects(),
                 self.request(stale["request_id"])["status"])
        self.assertEqual(after, before)                                    # nothing started, changed or cancelled
        self.assertEqual(self.verify_runs(), [])

    def test_d_where_are_we_reconciles_progress_read_only(self):
        self.stale_acceptance()
        before = self.side_effects()
        self.say("Projede neredeyiz?", "project_progress", project="demo")
        body = html.unescape(self.texts()[-1])
        lines = body.split("\n")
        self.assertEqual(lines[1], "Patron, Demo projesinin durumunu kontrol ettim.")
        self.assertTrue(lines[2].startswith("Son biten adım: DM-003 (senin commit'inle)"), body)
        self.assertTrue(lines[3].startswith("Senin commit'lerinle biten adımlar: DM-002, DM-003"), body)
        self.assertIn("DM-004 — Add division", body)
        self.assertEqual(self.side_effects(), before)

    def test_d_verification_is_still_its_own_intent(self):
        self.commit_dm002(session=False)
        self.review(tmr.PASS)
        self.say("DM-002'yi bitirdim, kabule uygun mu doğrula.", "check_manual_work", project="demo")
        self.assertEqual(len(self.verify_runs()), 1)                       # the existing verification workflow


if __name__ == "__main__":
    unittest.main()
