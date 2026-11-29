"""Manual Claude Code -> Jarvis handoff (core/manual_work.py, remote kind "manual", task_flow kind "handoff",
core/chat.py).

The owner starts work in a terminal under profile A (primary) or B (secondary), asks Jarvis on Telegram to take it
over — possibly while it still runs — approves once, in advance, and leaves. Manual sessions are simulated by
session files in each profile's own folder, in Claude Code's record format (prompts and code inside them are
marked SECRET: they must never reach Jarvis's messages); Claude Code processes by (pid, creation time) pairs.
Every repository is disposable; Claude runs go to tests/fake_claude.py through the real adapter.
"""
from __future__ import annotations
import dataclasses
import hashlib
import html
import json
import os
import sys
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals  # noqa: E402
from core import instructions as ins  # noqa: E402
from core import manual_work as mw  # noqa: E402
from core import presence  # noqa: E402
from core import projects as prj  # noqa: E402
from core import remote as rm  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.claude_sessions import encode_project_dir  # noqa: E402
from core.db import connect  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.reviewer import is_instruction_file  # noqa: E402
from core.state import ProjectState, set_ownership  # noqa: E402
from helpers import git, make_repo  # noqa: E402
from test_chat import ChatBase  # noqa: E402
from test_planning import PlanBase  # noqa: E402
from test_projects import GOOD  # noqa: E402
from test_task_flow import verdict  # noqa: E402

SUBTRACT = "\n\ndef subtract(a, b):\n    return a - b\n"
SUB_TEST = ("\n\nclass SubtractTests(unittest.TestCase):\n    def test_subtract(self):\n"
            "        from calc import subtract\n        self.assertEqual(subtract(5, 3), 2)\n")


def work_hash(repo: Path) -> str:
    """Content of the working tree that matters (Jarvis's own test runs leave __pycache__ behind)."""
    h = hashlib.sha256()
    for p in sorted(repo.rglob("*")):
        if ".git" in p.parts or "__pycache__" in p.parts:
            continue
        h.update(p.relative_to(repo).as_posix().encode())
        if p.is_file():
            h.update(p.read_bytes())
    return h.hexdigest()


class ManualSessions:
    """Writes Claude Code session files as a manual terminal session would."""

    def session(self, profile="a", *, edits=(), last="finished", age_s=3600, cwd=None, sid=None, repo=None,
                compacted=False, prompt="SECRET PROMPT: implement DM-002"):
        pdir = self.pa_dir if profile == "a" else self.pb_dir
        repo = Path(repo or self.repo)
        cwd = Path(cwd or repo)
        sid = sid or str(uuid.uuid4())
        folder = pdir / "projects" / encode_project_dir(cwd)
        folder.mkdir(parents=True, exist_ok=True)
        end = time.time() - age_s
        t0 = end - 600
        recs = [{"type": "user", "message": {"role": "user", "content": prompt}}]
        for i, rel in enumerate(edits):
            recs += [{"type": "assistant", "message": {"role": "assistant", "content": [
                         {"type": "tool_use", "id": f"t{i}", "name": "Edit" if i % 2 == 0 else "Write",
                          "input": {"file_path": str(repo / rel), "content": "SECRET CODE"}}]}},
                     {"type": "user", "message": {"role": "user", "content": [
                         {"type": "tool_result", "tool_use_id": f"t{i}", "content": "SECRET TOOL OUTPUT"}]}}]
        recs += {"finished": [{"type": "assistant", "message": {"role": "assistant", "stop_reason": "end_turn",
                                                                "content": [{"type": "text", "text": "SECRET done"}]}}],
                 "tool_running": [{"type": "assistant", "message": {"role": "assistant", "content": [
                     {"type": "tool_use", "id": "tz", "name": "Bash", "input": {"command": "SECRET long build"}}]}}],
                 "processing": [],
                 "interrupted": [{"type": "user", "message": {"role": "user", "content": [
                     {"type": "text", "text": "[Request interrupted by user]"}]}}],
                 "api_error": [{"type": "assistant", "isApiErrorMessage": True, "message": {
                     "role": "assistant", "content": [{"type": "text", "text": "SECRET limit text"}]}}]}[last]
        if compacted:                                      # Claude Code compacted the context afterwards
            recs += [{"type": "system", "subtype": "compact_boundary", "isMeta": False,
                      "compactMetadata": {"trigger": "auto"}, "content": "Conversation compacted"},
                     {"type": "user", "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
                      "message": {"role": "user", "content": "SECRET summary of the conversation"}},
                     {"type": "attachment", "attachment": {"type": "SECRET"}},
                     {"type": "system", "subtype": "informational", "isMeta": False, "content": "SECRET notice"}]
        with open(folder / f"{sid}.jsonl", "w", encoding="utf-8") as f:
            for i, r in enumerate(recs):
                r.update(timestamp=datetime.fromtimestamp(t0 + i, timezone.utc).isoformat().replace("+00:00", "Z"),
                         cwd=str(cwd), sessionId=sid, isSidechain=False, gitBranch="main", uuid=str(uuid.uuid4()))
                f.write(json.dumps(r) + "\n")
        os.utime(folder / f"{sid}.jsonl", (end, end))
        return sid

    def edit(self, rel, text, append=True, repo=None):
        p = Path(repo or self.repo) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text((p.read_text(encoding="utf-8") if append and p.exists() else "") + text, encoding="utf-8")

    @staticmethod
    def proc(started_ago_s: float, pid: int = 4242) -> tuple[int, float]:
        """A Claude Code process (not Jarvis's) that has been running for `started_ago_s` seconds."""
        return pid, time.time() - started_ago_s


class Base(PlanBase, ManualSessions):
    def setUp(self):
        super().setUp()
        status = self.repo / "PROJECT_STATUS.md"           # the owner's old untracked notes: not manual work
        old = time.time() - 30 * 24 * 3600
        os.utime(status, (old, old))
        self.procs: list = []
        self.ctx.claude_processes = lambda: list(self.procs)
        self.ctx.packages_dir = self.tmp / "continuations"
        self.ctx.handoff_stable_s = 0

    def manual(self, mode="continue"):
        rm.submit(self.conn, "manuel çalışma", "owner", self.ctx, project_hint="demo", kind="manual", mode=mode)
        rm.sync(self.conn, self.ctx)
        return self.request()

    def approve_handoff(self):
        """The owner's one press on the advance approval; the request is then ARMED."""
        aid, nonce = self.last_nonce()
        self.press(aid, nonce)
        rm.sync(self.conn, self.ctx)
        return aid

    def complete_review(self, r):
        c = tf.load_contract(self.conn, tf._row(self.conn, r["task_run_id"])["contract_sha256"])
        return {"verdict": verdict(acceptance_checks=[{"criterion": a, "status": "met", "evidence": ["src/calc.py"]}
                                                      for a in c.acceptance_criteria])}

    def observe(self):
        return rm.observe_manual(self.conn, "demo", self.ctx)

    def approvals_of(self, op):
        return self.conn.execute("SELECT * FROM approvals WHERE operation = ?", (op,)).fetchall()

    def task_runs(self):
        return self.conn.execute("SELECT * FROM task_runs ORDER BY created_at").fetchall()

    def work_approvals(self):
        """Approvals that start, continue or commit work (registration fixtures create their own)."""
        return self.conn.execute("SELECT COUNT(*) FROM approvals WHERE operation IN ('start_task', 'continue_task', "
                                 "'commit_task')").fetchone()[0]

    def claude_calls(self, role=None):
        if not self.calls_file().exists():
            return []
        rows = [json.loads(l) for l in self.calls_file().read_text(encoding="utf-8").splitlines()]
        return [r for r in rows if role is None or r["role"] == role]

    def calls_file(self):
        return self.tmp / "calls.jsonl"

    def stages(self, task_run_id):
        return [c["stage"] for c in tf.checkpoints(self.conn, task_run_id)]

    def partial_work(self, profile="a", last="interrupted", **kw):
        self.edit("src/calc.py", SUBTRACT)
        return self.session(profile, edits=["src/calc.py"], last=last, **kw)

    def all_text(self):
        return "\n".join(self.texts())


class ObservationTests(Base):
    def test_sessions_of_both_profiles_are_found_by_working_directory_and_jarvis_sessions_excluded(self):
        self.edit("notes/old.txt", "the owner's older untracked notes\n")
        old = time.time() - 30 * 24 * 3600
        os.utime(self.repo / "notes" / "old.txt", (old, old))
        a = self.partial_work("a", last="finished", age_s=7200)
        b = self.session("b", age_s=5000, cwd=self.repo / "src")                 # started inside a sub-folder
        sibling = self.repo.parent / (self.repo.name + "-old")                    # shares the encoded prefix
        sibling.mkdir()
        self.session("a", cwd=sibling)
        mine = self.session("b", age_s=10)                                        # a run Jarvis made itself
        self.conn.execute("INSERT INTO claude_runs(run_id, project, role, profile, cwd, session_id, prompt_sha256, "
                          "evidence_dir, status, started_at) VALUES ('r1', 'demo', 'writer', 'secondary', ?, ?, 'x', "
                          "'x', 'FINISHED', '2026-01-01')", (str(self.repo), mine))
        obs = self.observe()
        self.assertEqual(sorted((s.profile, s.session_id) for s in obs.sessions),
                         sorted([("primary", a), ("secondary", b)]))
        sa = next(s for s in obs.sessions if s.session_id == a)
        self.assertEqual((sa.state, sa.last_turn, sa.edited, sa.cwd), ("IDLE", "finished", ["src/calc.py"], "."))
        self.assertEqual(next(s for s in obs.sessions if s.session_id == b).cwd, "src")
        self.assertEqual((obs.work, obs.origin), (["src/calc.py"], {"src/calc.py": [f"primary:{a[:8]}"]}))
        self.assertEqual(obs.preexisting, ["notes/old.txt"])                       # older than the sessions
        self.assertNotIn("SECRET", json.dumps(obs.summary(), ensure_ascii=False))  # no prompt, code or output
        self.assertEqual((obs.blockers(), obs.summary()["handoff_possible_now"]), ([], True))

    def test_an_unfinished_turn_is_running_while_a_process_from_before_its_last_write_exists_however_long(self):
        for last in ("tool_running", "processing"):
            for age, procs, want in (
                    (1800, [self.proc(7200)], "ACTIVE"),          # the process existed when the session last wrote
                    (10 * 3600, [self.proc(11 * 3600)], "ACTIVE"),  # ten silent hours prove nothing
                    (1800, [4242], "ACTIVE"),                     # creation time unknown: the cautious reading
                    (1800, [self.proc(600)], "INTERRUPTED"),      # every process started after it: none can run it
                    (10 * 3600, [], "INTERRUPTED")):              # no Claude Code process at all
                sid = self.session("a", last=last, age_s=age)
                self.procs = procs
                s = next(s for s in self.observe().sessions if s.session_id == sid)
                self.assertEqual(s.state, want, (last, age, procs))
                os.remove(next((self.pa_dir / "projects").rglob(f"{sid}.jsonl")))
        for last, want in (("finished", "IDLE"), ("interrupted", "INTERRUPTED"), ("api_error", "INTERRUPTED")):
            sid = self.session("a", last=last, age_s=1800)
            self.procs = [self.proc(7200)]
            self.assertEqual(next(s for s in self.observe().sessions if s.session_id == sid).state, want, last)
        self.session("a", last="finished", age_s=60)                              # wrote a minute ago
        self.assertEqual(self.observe().sessions[0].state, "ACTIVE")

    def test_a_compaction_summary_is_not_an_owner_prompt_and_keeps_the_turn_as_it_was(self):
        self.procs = [self.proc(7200)]                     # the owner's terminal, open since before the last write
        for last, want in (("finished", "IDLE"),           # compacted at the prompt after the turn ended
                           ("tool_running", "ACTIVE"),     # compacted mid-turn: still running, however silent
                           ("processing", "ACTIVE"),
                           ("interrupted", "INTERRUPTED")):
            sid = self.session("b", last=last, age_s=1800, compacted=True)
            s = next(s for s in self.observe().sessions if s.session_id == sid)
            self.assertEqual((s.last_turn, s.state), (last, want), last)
            os.remove(next((self.pb_dir / "projects").rglob(f"{sid}.jsonl")))
        sid = self.session("a", last="finished", age_s=60, compacted=True)   # wrote a minute ago
        self.assertEqual(next(s for s in self.observe().sessions if s.session_id == sid).state, "ACTIVE")
        # only the summary is in the part read: nothing shows the turn ended, so the cautious reading
        self.assertEqual(mw.last_turn([{"type": "user", "isCompactSummary": True,
                                        "message": {"role": "user", "content": "x"}}]), "processing")

    def test_a_running_jarvis_claude_process_is_not_counted_as_manual(self):
        self.conn.execute("INSERT INTO claude_runs(run_id, project, role, profile, cwd, session_id, prompt_sha256, "
                          "evidence_dir, status, pid, started_at) VALUES ('r2', 'other', 'writer', 'primary', 'x', "
                          "'s', 'x', 'x', 'RUNNING', 4242, '2026-01-01')")
        self.procs = [self.proc(7200)]
        self.session("a", last="tool_running", age_s=1800)
        obs = self.observe()
        self.assertEqual((obs.claude_processes, obs.sessions[0].state), (0, "INTERRUPTED"))

    def test_status_command_reports_manual_work_without_claiming_completion(self):
        self.partial_work("b", last="finished")
        self.msg("/durum demo")
        body = self.texts()[-1]
        for s in ("Depodaki çalışma:", "Manuel oturum secondary:", "boşta", "1 dosyayı düzenledi",
                  "commit edilmemiş değişiklik: 1 dosya", "tamamlanıp tamamlanmadığını bunlardan çıkarmıyorum"):
            self.assertIn(s, body)
        self.assertNotIn("SECRET", body)


class AdvanceHandoffTests(Base):
    def test_profile_a_active_session_approved_in_advance_then_continued_automatically_without_redoing_work(self):
        sid = self.partial_work("a", last="tool_running", age_s=120)
        r = self.manual()
        self.assertEqual(r["status"], "PROPOSED", (r["detail"], self.texts()[-1]))    # asked NOW, while it runs
        run = tf._row(self.conn, r["task_run_id"])
        self.assertEqual((run["kind"], run["status"]), ("handoff", "AWAITING_APPROVAL"))
        body = self.texts()[-1]
        for s in ("kaldığın yerden devralma: devam edeyim mi?",
                  "Patron, Demo projesinde kaldığın yerden devam etmemi istedin. Anladığım durum şu:",
                  "• Son biten adım: DM-001.", "• Şu an üzerinde çalıştığın adım: DM-002 — Add subtraction",
                  "Onaylarsan şöyle ilerlerim:", "2. Hepsi tamamsa hiçbir şeye dokunmam",
                  "turu bitince ikinci bir onay istemeden başlarım",
                  "bilgisayarı başka işler için kullanabilirsin", f"primary:{sid[:8]}", "İşlem: start_task"):
            self.assertIn(s, html.unescape(body))
        plain, details = html.unescape(body).split("<b>Ayrıntılar (teknik)</b>")   # the owner's part first
        self.assertNotIn("Kapsam:", plain)
        self.assertIn("Kapsam:", details)
        aid = self.approve_handoff()
        self.assertEqual(self.request()["status"], "ARMED")
        self.assertIn("devralma onaylandı", self.all_text())
        self.assertIn(f"primary:{sid[:8]} 2 dk önce yazdı", html.unescape(self.texts()[-1]))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(sum("devralma bekliyor" in t for t in self.texts()), 1)     # told once per reason
        self.assertEqual((self.started, self.claude_calls()), ([], []))
        # the session keeps working after the approval: its later work is part of what is handed over
        self.edit("tests/test_calc.py", SUB_TEST)
        self.session("a", edits=["src/calc.py", "tests/test_calc.py"], last="tool_running", age_s=30, sid=sid)
        rm.sync(self.conn, self.ctx)
        self.assertEqual((self.request()["status"], self.started), ("ARMED", []))
        # it finishes and stays quiet: Jarvis starts by itself — no second message, no second approval
        self.session("a", edits=["src/calc.py", "tests/test_calc.py"], last="finished", age_s=1200, sid=sid)
        manual = work_hash(self.repo)
        self.steps = ([GOOD], [self.complete_review(r)])
        rm.sync(self.conn, self.ctx)
        self.assertEqual(len(self.started), 1)
        out = tf._row(self.conn, r["task_run_id"])
        self.assertEqual(out["status"], "ACCEPTED", out["detail"])
        self.assertEqual(self.stages(out["task_run_id"]),                       # verified first, never redone
                         ["APPROVED", "BASELINE", "WRITER_SKIPPED", "EVIDENCE", "REVIEW", "FINAL"])
        self.assertEqual(self.claude_calls("writer"), [])
        # the start of the long checks is told once; the tests run for the package are not run a second time
        self.assertEqual(sum("başladım: önce testleri çalıştırıyorum" in t for t in self.texts()), 1)
        ev = next(c for c in tf.checkpoints(self.conn, out["task_run_id"]) if c["stage"] == "EVIDENCE")
        self.assertEqual(ev["tests_from_package"], out["continuation_package_id"])
        self.assertTrue(ev["tests_passed"])
        # the first look is told in plain words, once: how much of the card is done, what is left
        assess = [t for t in map(html.unescape, self.texts()) if "nerede olduğumuzu kontrol ettim" in t]
        self.assertEqual(len(assess), 1)
        n = len(tf.load_contract(self.conn, out["contract_sha256"]).acceptance_criteria)
        for s in ("DM-002: şu ana kadar yapılanı görev kartıyla karşılaştırdım", f"Tamam olan: {n}/{n} madde",
                  "yeniden yazılacak bir şey yok"):
            self.assertIn(s, assess[0])
        self.assertEqual(work_hash(self.repo), manual)                           # the owner's work, untouched
        pkg = json.loads(self.conn.execute("SELECT data FROM continuation_packages WHERE package_id = ?",
                                           (out["continuation_package_id"],)).fetchone()[0])
        self.assertEqual((pkg["source"]["kind"], pkg["git"]["changed_files"], pkg["tests"]["passed"]),
                         ("manual", ["src/calc.py", "tests/test_calc.py"], True))
        self.assertEqual((approvals.get(self.conn, aid).status, self.work_approvals()), ("USED", 2))
        [commit] = self.approvals_of("commit_task")             # the commit is offered, behind its own button
        self.assertEqual((commit["status"], len(self.approvals_of("start_task"))), ("PENDING", 1))
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.dm001)          # no commit
        rm.sync(self.conn, self.ctx)
        self.assertEqual(len(self.started), 1)                                    # never started twice
        # the next roadmap task is NOT started under this approval: it needs its own request and approval
        self.msg("demo'da sıradaki göreve geç")
        rm.sync(self.conn, self.ctx)
        self.assertEqual((len(self.approvals_of("start_task")), len(self.started)), (1, 1))

    def test_profile_b_long_silent_open_turn_never_starts_a_writer_until_its_process_is_gone(self):
        sid = self.partial_work("b", last="processing", age_s=3 * 3600)          # silent for three hours
        self.procs = [self.proc(5 * 3600)]                                         # running since before that
        r = self.manual()
        self.approve_handoff()
        for _ in range(3):
            rm.sync(self.conn, self.ctx)
        r = self.request()
        self.assertEqual(r["status"], "ARMED")
        self.assertIn("kanıtlanamıyor", r["detail"])
        self.assertIn(f"secondary:{sid[:8]}", r["detail"])
        self.assertEqual((self.started, self.claude_calls()), ([], []))
        # the process ends: nothing can be running that turn any more -> incomplete work is continued
        self.procs = []
        self.steps = ([GOOD], [{"verdict": verdict("REVISE", next_instruction="Add the unit test for subtract.")},
                               self.complete_review(r)])
        rm.sync(self.conn, self.ctx)
        out = tf._row(self.conn, r["task_run_id"])
        self.assertEqual(out["status"], "ACCEPTED", out["detail"])
        self.assertEqual(out["writer_profile"] != out["reviewer_profile"], True)
        self.assertEqual(self.stages(out["task_run_id"]), ["APPROVED", "BASELINE", "WRITER_SKIPPED", "EVIDENCE",
                                                           "REVIEW", "WRITER_DONE", "EVIDENCE", "REVIEW", "FINAL"])
        [w] = self.claude_calls("writer")
        self.assertIn("CONTINUATION", w["stdin"])
        self.assertIn("manual Claude Code session", w["stdin"])
        self.assertIn("Add the unit test for subtract.", w["stdin"])           # only what the review left open

    def test_several_sessions_on_both_profiles_with_old_unfinished_ones_do_not_block_a_scoped_handoff(self):
        self.partial_work("a", last="finished", age_s=5 * 86400)
        self.edit("tests/test_calc.py", SUB_TEST)
        self.session("b", edits=["tests/test_calc.py"], last="processing", age_s=3 * 86400)   # crashed long ago
        self.session("a", last="api_error", age_s=86400)
        current = self.session("b", edits=["src/calc.py"], last="tool_running", age_s=60)
        self.procs = [self.proc(1800)]                     # today's process: started after the old ones stopped
        r = self.manual()
        self.assertEqual(r["status"], "PROPOSED", r["detail"])
        self.approve_handoff()
        waiting = self.request()["detail"]
        self.assertIn(f"secondary:{current[:8]}", waiting)
        self.assertEqual(waiting.count("kanıtlanamıyor"), 0)                       # old sessions are not "active"
        self.session("b", edits=["src/calc.py"], last="finished", age_s=1200, sid=current)
        self.steps = ([GOOD], [self.complete_review(r)])
        rm.sync(self.conn, self.ctx)
        self.assertEqual(tf._row(self.conn, r["task_run_id"])["status"], "ACCEPTED")
        self.assertIn("src/calc.py", self.conn.execute("SELECT data FROM continuation_packages").fetchone()[0])

    def test_repository_must_stay_unchanged_but_the_owner_may_keep_using_the_computer(self):
        # owner requirement 2026-10-23: "devral, ben başka işle uğraşacağım" — the keyboard elsewhere holds nothing
        self.ctx.handoff_stable_s = 300
        self.partial_work("a", last="finished", age_s=3600)
        r = self.manual()
        self.approve_handoff()
        self.assertIn("değişmeden kalmasını bekliyorum", self.request()["detail"])
        fields = json.loads(self.request()["fields"])
        fields["handoff"]["stable_since"] = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        self.conn.execute("UPDATE remote_requests SET fields = ?", (json.dumps(fields),))
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES (?, ?)", (presence.KV_KEY, json.dumps(
            {"state": "ACTIVE", "since": now, "last_sample": now})))                 # the owner is at the PC
        self.steps = ([GOOD], [self.complete_review(r)])
        rm.sync(self.conn, self.ctx)
        self.assertEqual(len(self.started), 1)
        self.assertNotIn("bilgisayarın başındasın", self.all_text())

    def test_clean_tree_after_manual_commits_is_verified_from_head(self):
        self.edit("src/calc.py", SUBTRACT)
        git(self.repo, "commit", "-qam", "wip subtract (manual)")
        self.session("b", edits=["src/calc.py"], last="finished")
        r = self.manual()
        self.assertEqual(tf._row(self.conn, r["task_run_id"])["kind"], "handoff")
        self.steps = ([GOOD], [self.complete_review(r)])
        self.approve_handoff()
        out = tf._row(self.conn, r["task_run_id"])
        self.assertEqual(out["status"], "ACCEPTED", out["detail"])
        self.assertEqual(self.claude_calls("writer"), [])                                 # reviewed, not rewritten


class SafetyTests(Base):
    def test_approval_expiry_while_waiting_starts_nothing_and_keeps_the_request(self):
        self.partial_work("a", last="tool_running", age_s=60)
        r = self.manual()
        aid = self.approve_handoff()
        self.conn.execute("UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
                          ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), aid))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request()["status"], "APPROVAL_EXPIRED")
        self.assertEqual((approvals.get(self.conn, aid).status, tf._row(self.conn, r["task_run_id"])["status"]),
                         ("EXPIRED", "REJECTED"))
        self.assertEqual(ProjectState.load(self.conn, "demo").ownership, O.HUMAN_ACTIVE)
        self.assertIn("devralma onayının süresi doldu", self.all_text())
        self.session("a", edits=["src/calc.py"], last="finished", age_s=1200)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.started, [])
        rm.repropose(self.conn, r["request_id"], "owner")                         # a fresh approval, if wanted
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request()["status"], "PROPOSED")
        self.assertNotEqual(tf._row(self.conn, self.request()["task_run_id"])["approval_id"], aid)

    def test_approval_expired_by_restart_recovery_closes_the_handoff(self):
        self.partial_work("a", last="tool_running", age_s=60)
        self.manual()
        aid = self.approve_handoff()
        self.conn.execute("UPDATE approvals SET status = 'EXPIRED' WHERE approval_id = ?", (aid,))   # as recovery
        rm.sync(self.conn, self.ctx)
        self.assertEqual((self.request()["status"], self.started), ("APPROVAL_EXPIRED", []))

    def test_owner_cancels_while_armed(self):
        self.partial_work("b", last="tool_running", age_s=60)
        r = self.manual()
        aid = self.approve_handoff()
        lines = rm.cancel(self.conn, r["request_id"], "owner")
        self.assertIn("iptal edildi", lines[0])
        self.assertEqual((self.request()["status"], approvals.get(self.conn, aid).status,
                          tf._row(self.conn, r["task_run_id"])["status"]), ("CANCELLED", "CANCELLED", "REJECTED"))
        self.assertEqual(ProjectState.load(self.conn, "demo").ownership, O.HUMAN_ACTIVE)
        self.session("b", edits=["src/calc.py"], last="finished", age_s=1200)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.started, [])

    def test_armed_handoff_survives_a_jarvis_restart(self):
        sid = self.partial_work("a", last="tool_running", age_s=60)
        r = self.manual()
        self.approve_handoff()
        self.conn.close()                                                          # Jarvis stops ...
        self.conn = connect(self.tmp / "state" / "jarvis.db")                      # ... and starts again
        self.ctx = dataclasses.replace(self.ctx)
        self.session("a", edits=["src/calc.py"], last="finished", age_s=1200, sid=sid)
        self.steps = ([GOOD], [self.complete_review(r)])
        rm.sync(self.conn, self.ctx)
        self.assertEqual(tf._row(self.conn, r["task_run_id"])["status"], "ACCEPTED")
        self.assertEqual(len(self.started), 1)

    def test_out_of_scope_edit_or_another_tasks_commit_after_approval_closes_the_handoff_and_keeps_the_work(self):
        for case in ("scope", "other_task"):
            with self.subTest(case):
                sid = self.partial_work("a", last="tool_running", age_s=60)
                r = self.manual()
                aid = self.approve_handoff()
                if case == "scope":
                    self.edit("docs/notes.md", "unrelated manual change\n")
                else:                                                    # the owner moved on to the next task
                    git(self.repo, "commit", "-qam", "feat: multiplication (DM-003)")
                self.session("a", edits=["src/calc.py"], last="finished", age_s=1200, sid=sid)
                before = work_hash(self.repo)
                rm.sync(self.conn, self.ctx)
                self.assertEqual(self.request(r["request_id"])["status"], "ANSWERED")
                self.assertEqual(approvals.get(self.conn, aid).status, "CANCELLED")
                self.assertIn({"scope": "(docs/notes.md); bunların DM-002 adımına ait olduğunu bilemiyorum",
                               "other_task": "another task's work"}[case],
                              html.unescape(self.texts()[-1]))
                self.assertEqual((self.started, work_hash(self.repo)), ([], before))
                git(self.repo, "reset", "-q", "--hard", self.dm001)               # test cleanup only
                git(self.repo, "clean", "-qfd", "--", "docs")
                self.conn.execute("DELETE FROM owner_commits")
                self.conn.execute("DELETE FROM kv WHERE key LIKE 'watch-%'")
                for f in (self.pa_dir / "projects").rglob("*.jsonl"):
                    f.unlink()

    def test_owner_commits_the_task_while_the_handoff_waits_nothing_is_taken_over_and_the_next_is_offered(self):
        # owner requirement 2026-10-23: the owner's commit is the step's completion
        sid = self.partial_work("a", last="tool_running", age_s=60)
        r = self.manual()
        aid = self.approve_handoff()
        git(self.repo, "commit", "-qam", "manual commit")             # names no task: bound through the session
        self.session("a", edits=["src/calc.py"], last="finished", age_s=1200, sid=sid)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request(r["request_id"])["status"], "FINISHED")
        self.assertEqual(approvals.get(self.conn, aid).status, "CANCELLED")
        self.assertEqual(self.started, [])
        row = self.conn.execute("SELECT task_id, basis FROM owner_commits").fetchone()
        self.assertEqual((row["task_id"], row["basis"]), ("DM-002", "session"))
        self.assertIn("görevi sen bitirip commit ettin", self.all_text())

    def test_protected_instruction_and_out_of_scope_changes_are_refused_up_front(self):
        # AGENTS.md last: the existing Writer gate already refuses a changed instruction file and keeps requiring
        # the owner's review of it afterwards (that is the gate's own rule)
        for rel, why in (("README.md", "korunan dosyalar değişmiş (README.md); bunlara dokunmam yasak"),
                         ("AGENTS.md", "instruction files need owner review: ['AGENTS.md']")):
            with self.subTest(rel):
                self.edit(rel, "manual change\n")
                self.edit("src/calc.py", SUBTRACT)
                self.session("a", edits=["src/calc.py", rel], last="finished")
                before = work_hash(self.repo)
                r = self.manual()
                self.assertIn(r["status"], ("ANSWERED", "REFUSED"), r["detail"])
                self.assertIn(why, html.unescape(self.texts()[-1]))
                self.assertEqual(work_hash(self.repo), before)
                self.assertEqual(self.work_approvals(), 0)
                git(self.repo, "checkout", "-q", "--", ".")
                git(self.repo, "clean", "-qfd", "--", "docs")
                for f in (self.pa_dir / "projects").rglob("*.jsonl"):
                    f.unlink()

    def test_committed_instruction_files_hold_the_takeover_and_ask_for_their_review_once(self):
        # the owner brought AGENTS.md up to date in a commit: nothing to look at first, the review is asked at once
        self.edit("AGENTS.md", "updated rules\n")
        git(self.repo, "add", "AGENTS.md")
        git(self.repo, "commit", "-q", "-m", "docs: rules")
        self.partial_work("a", last="finished")
        before = work_hash(self.repo)
        r = self.manual()
        self.assertNotIn(r["status"], ("PROPOSED", "ARMED"), r["detail"])
        self.assertIn("projenin talimat dosyaları değişti", r["detail"])
        self.assertIn("talimat dosyası incelemesi", html.unescape(self.texts()[-1]))
        self.assertEqual(len(self.approvals_of("approve_instructions")), 1)
        self.assertEqual((work_hash(self.repo), self.work_approvals(), self.started), (before, 0, []))
        rm.submit(self.conn, "manuel çalışma", "owner", self.ctx, project_hint="demo", kind="manual")
        rm.sync(self.conn, self.ctx)
        self.assertEqual(len(self.approvals_of("approve_instructions")), 1)       # asked once while it waits

    def test_a_new_takeover_replaces_an_earlier_one_that_stopped_before_doing_anything(self):
        # live 2026-10-24: the first takeover stopped on the wrong Claude account; "devral" again was refused with a
        # "/devam <run id>" command instead of simply taking over again
        self.partial_work("a", last="finished")
        first = self.manual()
        self.assertEqual(first["status"], "PROPOSED", first["detail"])
        old = first["task_run_id"]
        self.conn.execute("UPDATE task_runs SET status = 'BLOCKED', stage = 'FINAL', detail = ? WHERE task_run_id = ?",
                          ("ClaudeCliError: WRONG_IDENTITY: profile primary: logged-in account does not match", old))
        self.conn.execute("UPDATE remote_requests SET status = 'FINISHED' WHERE request_id = ?", (first["request_id"],))
        self.conn.execute("UPDATE approvals SET status = 'EXPIRED' WHERE status = 'PENDING'")
        from core.ownership import OwnershipState
        from core.state import set_ownership
        set_ownership(self.conn, "demo", OwnershipState.HUMAN_ACTIVE, "task BLOCKED")   # as task_flow leaves it
        r = self.manual()
        self.assertEqual(r["status"], "PROPOSED", (r["detail"], self.texts()[-1]))
        self.assertNotEqual(r["task_run_id"], old)
        self.assertEqual(tf._row(self.conn, old)["status"], "REJECTED")
        body = html.unescape(self.texts()[-1])
        self.assertIn("daha önceki denemem şu sebeple durmuştu: Claude'da beklediğim hesap açık değildi", body)
        for x in ("/devam", "WRONG_IDENTITY", old):
            self.assertNotIn(x, body.split("<b>Ayrıntılar (teknik)</b>")[0])

    def test_a_new_takeover_also_replaces_a_stopped_continuation_of_the_step(self):
        # live 2026-10-24: SHF-048's last attempt was a continuation that stopped on a missing permission
        self.partial_work("a", last="finished")
        first = self.manual()
        old = first["task_run_id"]
        self.conn.execute("UPDATE task_runs SET kind = 'continuation', status = 'BLOCKED', stage = 'FINAL', detail = ? "
                          "WHERE task_run_id = ?", ("writer reported blocking issues: yeni bir karar dosyası gerekiyor", old))
        self.conn.execute("UPDATE remote_requests SET status = 'FINISHED' WHERE request_id = ?", (first["request_id"],))
        self.conn.execute("UPDATE approvals SET status = 'EXPIRED' WHERE status = 'PENDING'")
        from core.ownership import OwnershipState
        from core.state import set_ownership
        set_ownership(self.conn, "demo", OwnershipState.HUMAN_ACTIVE, "task BLOCKED")
        r = self.manual()
        self.assertEqual(r["status"], "PROPOSED", (r["detail"], self.texts()[-1]))
        self.assertEqual(tf._row(self.conn, old)["status"], "REJECTED")
        self.assertIn("şu sebeple durmuştu: yeni bir karar dosyası gerekiyor", html.unescape(self.texts()[-1]))

    def test_a_later_step_merely_named_in_the_session_does_not_skip_the_next_one(self):
        # live 2026-10-25: SHF-060 was proposed because it was discussed in the session, while SHF-049 was next
        self.edit("src/calc.py", SUBTRACT)
        self.session("a", edits=["src/calc.py"], last="finished", prompt="DM-003 hakkında konuşalım, sonra bakarız")
        r = self.manual()
        self.assertEqual(r["status"], "PROPOSED", (r["detail"], self.texts()[-1]))
        self.assertEqual(tf._row(self.conn, r["task_run_id"])["task_id"], "DM-002")
        self.assertIn("Oturumunda DM-003 de konuşulmuş; ama yol haritasında sıradaki adım DM-002",
                      html.unescape(self.texts()[-1]))

    def test_the_owners_work_outside_the_cards_areas_joins_the_scope_and_is_reviewed(self):
        # owner requirement 2026-10-23: a takeover continues the owner's work wherever it went
        self.edit("docs/notes.md", "manual change\n")
        self.edit("src/calc.py", SUBTRACT)
        self.session("a", edits=["src/calc.py", "docs/notes.md"], last="finished")
        r = self.manual()
        self.assertEqual(r["status"], "PROPOSED", (r["detail"], self.texts()[-1]))
        c = tf.load_contract(self.conn, tf._row(self.conn, r["task_run_id"])["contract_sha256"])
        self.assertIn("docs/notes.md", c.allowed_paths)
        self.assertTrue(any("The owner's changes outside the card's areas serve this task: docs/notes.md" in x
                            for x in c.acceptance_criteria))
        self.assertIn("Görev kartında yazmayan 1 dosyaya da dokunmuşsun (ör. notes.md)",
                      html.unescape(self.texts()[-1]))

    def test_jarvis_owning_the_project_while_a_manual_session_runs_is_ambiguous_and_held(self):
        self.partial_work("a", last="finished")
        b = self.session("b", last="tool_running", age_s=300)
        for to in (O.HANDOFF_OFFERED, O.JARVIS_AUTHORIZED, O.JARVIS_RUNNING):
            set_ownership(self.conn, "demo", to, "test: Jarvis owns a task")
        r = self.manual()
        self.assertEqual(r["status"], "HELD")
        body = self.texts()[-1]
        for s in (f"secondary:{b[:8]}", "sahiplik JARVIS_RUNNING", "sahiplik belirsiz", "sen karar vermelisin"):
            self.assertIn(s, body)
        self.assertEqual(self.work_approvals(), 0)

    def test_another_projects_manual_session_neither_blocks_nor_is_touched(self):
        other, _ = make_repo(self.tmp / "other")
        self.register("other", other)
        self.edit("src/calc.py", "# someone else's work\n", repo=other)
        self.session("a", edits=["src/calc.py"], last="tool_running", age_s=30, repo=other)
        self.procs = [self.proc(3600)]
        other_before = work_hash(other)
        sid = self.partial_work("b", last="finished", age_s=1200)
        r = self.manual()
        self.assertEqual([s.session_id for s in self.observe().sessions], [sid])
        self.steps = ([GOOD], [self.complete_review(r)])
        self.approve_handoff()
        self.assertEqual(tf._row(self.conn, r["task_run_id"])["status"], "ACCEPTED")
        self.assertEqual(work_hash(other), other_before)

    def test_completed_manual_work_is_checked_with_jarvis_tests_but_never_called_complete(self):
        self.edit("src/calc.py", SUBTRACT)
        self.edit("tests/test_calc.py", SUB_TEST)
        self.session("b", edits=["src/calc.py", "tests/test_calc.py"], last="finished")
        before = work_hash(self.repo)
        r = self.manual("check")
        self.assertEqual(r["status"], "ANSWERED", r["detail"])
        body = self.texts()[-1]
        for s in ("manuel çalışmanın kontrolü", "DM-002", "src/calc.py, tests/test_calc.py",
                  "python -m unittest discover -s tests -v: geçti", "kapsamında",
                  "henüz bir Reviewer tarafından kontrol edilmedi", "“tamamlandı” saymıyorum", "commit yapılmadı"):
            self.assertIn(s, body)
        self.assertNotIn("SECRET", self.all_text())
        self.assertEqual((work_hash(self.repo), self.task_runs(), self.work_approvals()), (before, [], 0))

    def test_check_while_running_tests_nothing(self):
        self.partial_work("a", last="tool_running", age_s=60)
        r = self.manual("check")
        self.assertEqual(r["status"], "ANSWERED")
        self.assertIn("çalışma sürüyor", self.texts()[-1])
        self.assertIn("şimdiden devralmayı onaylayabilirsin", self.texts()[-1])

    def runtime_lock(self):
        """Claude Code's own scheduled-task lock, git-ignored the way Claude Code itself does it (real format)."""
        with open(self.repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
            f.write("**/.claude/scheduled_tasks.lock\n")
        self.edit(".claude/scheduled_tasks.lock", json.dumps({
            "sessionId": str(uuid.uuid4()), "pid": 22476, "procStart": "134371290925599028",
            "acquiredAt": 1792662366179}), append=False)

    def test_claude_code_runtime_lock_does_not_block_a_check_and_the_check_starts_no_writer(self):
        # 2026-10-22, ShopFlow: a manual session's .claude/scheduled_tasks.lock refused the check as an instruction file
        self.runtime_lock()
        self.edit("src/calc.py", SUBTRACT)
        self.edit("tests/test_calc.py", SUB_TEST)
        self.session("b", edits=["src/calc.py", "tests/test_calc.py"], last="finished")
        self.assertEqual(prj.writer_gate(self.conn, "demo", self.ctx.projects_dir), [])
        obs = self.observe()
        self.assertEqual((obs.instruction_review, obs.instruction_changed, obs.safety()), ([], [], []))
        before = work_hash(self.repo)
        _, lines, _ = rm.submit(self.conn, "manuel çalışmanın kontrolü", "owner", self.ctx, project_hint="demo",
                                kind="manual", mode="check")
        self.assertIn("onay gerektirmez, hiçbir şey geliştirmem", "\n".join(lines))
        self.assertNotIn("Onayla", "\n".join(lines))
        rm.sync(self.conn, self.ctx)
        r = self.request()
        self.assertEqual(r["status"], "ANSWERED", r["detail"])
        self.assertIn("python -m unittest discover -s tests -v: geçti", self.texts()[-1])
        self.assertEqual((work_hash(self.repo), self.task_runs(), self.work_approvals(), self.started,
                          self.claude_calls("writer")), (before, [], 0, [], []))

    def test_changed_git_ignored_config_is_still_refused_and_reported_the_same_way_as_by_the_gate(self):
        # `.claude/` is ignored as a whole (as in ShopFlow): git status cannot see it, the gate and the observation must
        with open(self.repo / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
            f.write(".claude/\n")
        self.edit(".claude/settings.local.json", '{"permissions": {"allow": []}}\n', append=False)
        ins.record_review(self.conn, "demo", self.repo, ins.discover(self.repo), "test-approval", "owner")
        self.runtime_lock()
        self.assertEqual(self.observe().instruction_review, [])
        self.edit(".claude/settings.local.json", '{"hooks": {"Stop": [{"command": "x"}]}}\n', append=False)
        self.edit("src/calc.py", SUBTRACT)
        self.session("b", edits=["src/calc.py"], last="finished")
        obs = self.observe()
        self.assertEqual((obs.instruction_changed, obs.instruction_review), ([], [".claude/settings.local.json"]))
        self.assertIn(".claude/settings.local.json", " ".join(obs.safety()))
        self.assertEqual(obs.summary()["repository"]["instruction_files_needing_owner_review"],
                         [".claude/settings.local.json"])
        before = work_hash(self.repo)
        for mode in ("check", "continue"):
            with self.subTest(mode):
                r = self.manual(mode)
                self.assertEqual(r["status"], "REFUSED", r["detail"])
                self.assertIn("instruction files need owner review: ['.claude/settings.local.json']", r["detail"])
        self.assertEqual((work_hash(self.repo), self.task_runs(), self.work_approvals(), self.started),
                         (before, [], 0, []))

    def test_only_the_exact_runtime_lock_is_exempt(self):
        for rel in (".claude/scheduled_tasks.lock", ".claude\\scheduled_tasks.lock"):
            self.assertIsNone(ins.kind_of(rel), rel)
            self.assertFalse(is_instruction_file(rel), rel)
        for rel in (".claude/scheduled_tasks.json", ".claude/other.lock", ".claude/hooks/scheduled_tasks.lock",
                    ".claude/scheduled_tasks.lock/settings.json", ".claude/settings.json", ".claude/settings.local.json",
                    ".claude/SCHEDULED_TASKS.LOCK"):
            self.assertEqual(ins.kind_of(rel), "config", rel)
            self.assertTrue(is_instruction_file(rel), rel)
        for rel in ("CLAUDE.md", "docs/AGENTS.md", "CLAUDE.local.md"):
            self.assertEqual(ins.kind_of(rel), "guidance", rel)


class ConversationTests(ChatBase, ManualSessions):
    """Natural language only: status, still running?, take over in advance, cancel — and the button."""

    def setUp(self):
        super().setUp()
        old = time.time() - 30 * 24 * 3600
        os.utime(self.repo / "PROJECT_STATUS.md", (old, old))
        self.procs = []
        self.ctx.claude_processes = lambda: list(self.procs)
        self.ctx.packages_dir = self.tmp / "continuations"
        self.ctx.handoff_stable_s = 0

    def test_status_then_advance_takeover_then_cancel_in_plain_words(self):
        self.edit("src/calc.py", SUBTRACT)
        sid = self.session("b", edits=["src/calc.py"], last="tool_running", age_s=200)
        sent = self.say("Jarvis, demo'daki çalışma ne durumda?", project="demo",
                        reply="Patron, B profilindeki manuel oturum hâlâ çalışıyor.")
        w = next(x for x in sent["payload"]["records"]["projects"] if x["id"] == "demo")["work_in_repository"]
        self.assertEqual([(s["profile"], s["state"]) for s in w["manual_claude_sessions"]], [("secondary", "ACTIVE")])
        self.assertEqual((w["repository"]["uncommitted_count"],
                          w["repository"]["uncommitted_changes_first_40"][0]["file"]), (1, "src/calc.py"))
        self.assertIn("whether the manual work is complete", w["not_known"][0])
        self.assertNotIn("SECRET", json.dumps(sent["payload"], ensure_ascii=False))
        self.say("Claude hâlâ çalışıyor mu?", reply="Evet Patron, 3 dakika önce yazdı.")
        self.assertEqual(self.requests(), [])
        # "when it's done, you take over": the task's open decision first, then the advance approval
        self.say("Bitince sen devral ve devam et.", "take_over_manual_work", project="demo")
        r = self.requests()[-1]
        self.assertEqual(r["status"], "NEEDS_DECISION", r["detail"])
        self.say("Belgelerdeki varsayılanla git.", "answer_pending", request_id=r["request_id"], answer="1")
        self.assertEqual(self.request(r["request_id"])["status"], "PROPOSED")
        self.assertIn("kaldığın yerden devralma", self.all_text())
        self.say("Tamam.", reply="Tamam.")                       # an unclear word to the model approves nothing
        self.assertIn("açıkça söylemen yeterli", self.texts()[-1])
        aid, _ = self.last_nonce()
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        # owner requirement 2026-10-23: Jarvis showed what it understood; a clear yes in words takes it over
        self.say("Evet, doğru anlamışsın, devral.", "start_next_task", project="demo")
        self.assertIn("kaldığın yerden devralıyorum", self.all_text())
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request(r["request_id"])["status"], "ARMED")
        sent = self.say("Vazgeçtim, devralma.", "cancel_request", request_id=r["request_id"])
        armed = [x for x in sent["payload"]["records"]["open_requests"] if x["status"] == "ARMED"]
        self.assertIn(f"secondary:{sid[:8]}", armed[0]["waiting_for"])
        self.assertEqual(self.request(r["request_id"])["status"], "CANCELLED")
        self.assertEqual(approvals.get(self.conn, aid).status, "CANCELLED")
        self.assertEqual(self.started, [])

    def test_next_task_is_not_prepared_on_top_of_uncommitted_manual_work(self):
        self.edit("src/calc.py", SUBTRACT)
        self.session("a", edits=["src/calc.py"], last="finished")
        self.configure(pending_human_decisions=[])
        self.say("Tamamlandıysa sıradaki görevi hazırla.", "continue_plan", project="demo")
        r = self.requests()[-1]
        self.assertEqual(r["status"], "REFUSED", r["detail"])
        self.assertIn("kontrol etmemi ya da devralmamı", self.all_text())
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM approvals WHERE operation IN ('start_task', "
                                           "'continue_task')").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
