"""Reliability for unattended use (owner requirement 2026-10-21): Telegram stays responsive during long Claude
work, accepted requests are durable (no silent expiry), and usage limits on both Claude profiles are survived with
automatic continuation from verified state.

Claude is tests/fake_claude.py through the real adapter wherever a Claude run matters (Writer, Reviewer, limit
signals, the chat interpreter's availability check); time and availability are controlled through the recorded
structured signals (profile_status, resume_at), never by exhausting a real subscription. Background lanes are real
threads on their own SQLite connections.
"""
from __future__ import annotations
import html
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals  # noqa: E402
from core import chat  # noqa: E402
from core import claude_cli as cc  # noqa: E402
from core import limit_wait as lw  # noqa: E402
from core import remote as rm  # noqa: E402
from core import scoping  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.db import connect  # noqa: E402
from core.lanes import Lane, Lanes  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import ProjectState, set_ownership  # noqa: E402
from core.telegram import TelegramNotifier  # noqa: E402
from helpers import FAKE, SUBTRACT_CALC, SUBTRACT_TEST, git, verdict  # noqa: E402
from test_chat import ChatBase  # noqa: E402
from test_limit_wait import Base as LimitBase  # noqa: E402
from test_recovery import Base as RecoveryBase  # noqa: E402
from test_remote import REQUEST, TESTS, Base as RemoteBase  # noqa: E402
from test_task_flow import REPORT  # noqa: E402

FINISH = {"writes": {"tests/test_calc.py": SUBTRACT_TEST}, "report": REPORT}
BOTH = {"writes": {"src/calc.py": SUBTRACT_CALC, "tests/test_calc.py": SUBTRACT_TEST}, "report": REPORT}


def iso(dt: datetime) -> str:
    return dt.isoformat()


def ago(**kw) -> str:
    return iso(datetime.now(timezone.utc) - timedelta(**kw))


def ahead(**kw) -> str:
    return iso(datetime.now(timezone.utc) + timedelta(**kw))


def wait_until(cond, timeout=20.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


def dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class Interpreter:
    """A scripted interpreter: `script` maps owner messages to interpretations; `available` switches Claude
    off and on; `gate` (optional) holds an interpretation in progress. Records every payload."""

    def __init__(self, script=None):
        self.script, self.available, self.gate, self.entered = dict(script or {}), True, None, threading.Event()
        self.payloads = []

    def __call__(self, conn, payload):
        if not self.available:
            return None
        self.payloads.append(payload)
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(30)
        out = self.script.get(payload["owner_message"], {"intent": "talk", "reply": "Tamam Patron."})
        return {"language": "tr", **(out(payload) if callable(out) else out)}


class LaneMixin:
    def texts(self):                                   # Telegram HTML entities (apostrophes) decoded
        return [html.unescape(t) for t in super().texts()]

    def lanes_for(self, ctx_factory, **works):
        db = self.tmp / "state" / "jarvis.db"
        holder = {}
        lanes = Lanes({name: Lane(name, work, lambda: connect(db), lambda: ctx_factory(holder.get("lanes")),
                                  idle_s=0.2) for name, work in works.items()})
        holder["lanes"] = lanes
        self.addCleanup(lanes.stop)
        return lanes.start()


# ---------------------------------------------------------------- Requirement 1: responsiveness

class ResponsivenessTests(LaneMixin, ChatBase):
    def setUp(self):
        super().setUp()
        self.configure(pending_human_decisions=[])
        self.gate, self.entered = threading.Event(), threading.Event()
        self.addCleanup(self.gate.set)

    def slow_scoper(self, conn, cfg, brief):
        self.entered.set()
        self.gate.wait(30)                              # a repository review that takes "minutes"
        return scoping.Scope("proposed", understanding="çıkarma", title="Çıkarma", paths=["src/calc.py"],
                             why={"src/calc.py": "calculator"}, criteria=["subtract works"], tests=[TESTS],
                             test_basis="proje kaydı")

    def lane_ctx(self, lanes):
        return rm.RemoteContext(projects_dir=self.pdir, notifier=TelegramNotifier("t", "1", self.http),
                                profiles=self.ctx.profiles, executor=None, interpret=self.ctx.interpret,
                                scoper=self.slow_scoper, lanes=lanes)

    def test_long_repository_review_does_not_block_messages_status_cancel_or_buttons(self):
        self.ctx.scoper = self.slow_scoper
        lanes = self.lanes_for(self.lane_ctx, requests=rm.background)
        self.ctx.lanes = lanes
        self.msg("/gorev demo hesap makinesine çıkarma ekle")
        rid = self.request()["request_id"]
        rm.sync(self.conn, self.ctx)                       # the main pass only kicks the background lane
        self.assertTrue(self.entered.wait(10), "the review should be running in the background")
        aid, nonce = approvals.create(self.conn, "demo", "probe_op", "x", reason_tr="r", consequences_tr="c",
                                      risk="elevated", ttl_s=600)
        t0 = time.time()
        self.msg("/gorevler")
        self.assertIn(rid, self.texts()[-1])
        self.msg(f"/takip {rid}")
        self.assertIn("NEW", self.texts()[-1])
        log = self.press(aid, nonce)                       # a button press is answered too
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED", log)
        self.msg(f"/iptal {rid}")
        self.assertIn("iptal edildi", self.texts()[-1])
        self.assertLess(time.time() - t0, 5, "intake must not wait for the review")
        self.gate.set()
        self.assertTrue(wait_until(lambda: self.conn.execute(
            "SELECT 1 FROM audit_log WHERE type = 'remote_task_prepare_discarded'").fetchone()))
        self.assertEqual(self.request(rid)["status"], "CANCELLED")       # the late result never revives it
        self.assertEqual(self.start_approvals(), 0)
        self.assertFalse(any("görev onayı" in t for t in self.texts()))

    def test_natural_language_is_answered_in_the_background_in_order(self):
        it = Interpreter({"Selam, demo ne durumda?": {"intent": "talk", "reply": "Demo'da DM-002 sırada Patron."},
                          "Peki diğeri?": {"intent": "talk", "reply": "Other'da açık iş yok Patron."}})
        it.gate = threading.Event()
        self.addCleanup(it.gate.set)
        self.ctx.interpret = it

        def chat_work(conn, ctx, force):
            return chat.work_one(conn, ctx, fallback=self.handler.deterministic, force=force)
        lanes = self.lanes_for(lambda lanes: rm.RemoteContext(
            projects_dir=self.pdir, notifier=TelegramNotifier("t", "1", self.http), profiles=self.ctx.profiles,
            interpret=it, lanes=lanes), chat=chat_work)
        self.ctx.lanes = lanes
        t0 = time.time()
        self.msg("Selam, demo ne durumda?")
        self.msg("Peki diğeri?")                           # arrives while the first is still being interpreted
        self.msg("/gorevler")                              # a command is answered at once meanwhile
        self.assertLess(time.time() - t0, 5)
        self.assertIn("Jarvis · uzaktan görevler", self.texts()[-1])
        self.assertTrue(it.entered.wait(10))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM chat_pending WHERE status = 'WAITING'"
                                           ).fetchone()[0], 1)          # durably queued, in order
        it.gate.set()
        self.assertTrue(wait_until(lambda: "Other'da açık iş yok Patron." in self.all_text()))
        body = self.all_text()
        self.assertLess(body.index("DM-002 sırada"), body.index("Other'da açık iş yok"))
        second = it.payloads[1]["conversation"]            # context: the second sees the first reply
        self.assertEqual([c["text"] for c in second[-2:]], ["Selam, demo ne durumda?", "Demo'da DM-002 sırada Patron."])

    def test_queued_requests_keep_their_projects_and_context(self):
        it = Interpreter()
        self.ctx.interpret = it
        it.available = False                               # Claude unavailable: three messages pile up
        for text in ("demo'ya çıkarma ekleyelim", "other projesinde README'yi düzeltelim", "ilkinden vazgeçtim"):
            self.msg(text)
        self.assertEqual([r["status"] for r in self.conn.execute("SELECT status FROM chat_pending")],
                         ["WAITING"] * 3)
        self.assertEqual(sum("yorumlayamıyorum" in t for t in self.texts()), 3)   # each message acknowledged once
        rm.sync(self.conn, self.ctx)
        self.assertEqual(sum("yorumlayamıyorum" in t for t in self.texts()), 3)   # retries never repeat it
        self.assertEqual(self.requests(), [])

        def cancel_demo(payload):
            [r] = [r for r in payload["records"]["open_requests"] if r["project"] == "demo"]
            return {"intent": "cancel_request", "request_id": r["request_id"], "reply": "Vazgeçtim Patron."}
        it.script = {"demo'ya çıkarma ekleyelim": {"intent": "new_task", "project": "demo",
                                                   "task_text": "Hesap makinesine çıkarma ekle.", "reply": "Hazırlıyorum."},
                     "other projesinde README'yi düzeltelim": {"intent": "new_task", "project": "other",
                                                               "task_text": "README.md'yi düzelt.", "reply": "Bakıyorum."},
                     "ilkinden vazgeçtim": cancel_demo}
        it.available = True
        self.conn.execute("UPDATE chat_pending SET next_try_at = ?", (ago(seconds=1),))
        rm.sync(self.conn, self.ctx)
        self.assertEqual([p["owner_message"] for p in it.payloads],
                         ["demo'ya çıkarma ekleyelim", "other projesinde README'yi düzeltelim", "ilkinden vazgeçtim"])
        by_project = {r["project"]: r for r in self.requests()}
        self.assertEqual(set(by_project), {"demo", "other"})
        self.assertEqual(by_project["demo"]["status"], "CANCELLED")
        self.assertIn("README", by_project["other"]["text"])
        self.assertEqual({r["status"] for r in self.conn.execute("SELECT status FROM chat_pending")}, {"DONE"})

    def test_one_telegram_poller_only(self):
        import jarvis
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        self.conn.execute("INSERT INTO kv(key, value) VALUES ('serve_lease', ?)",
                          (json.dumps({"pid": holder.pid, "started_at": ahead(seconds=5)}),))
        self.assertTrue(jarvis._serve_running(self.conn))
        with mock.patch.object(jarvis, "connect", lambda *a, **k: self.conn), \
                mock.patch.object(jarvis, "_allowed_ids", lambda: {42}):
            for cmd in (jarvis.cmd_tick, jarvis.cmd_telegram_poll):
                with self.assertRaises(SystemExit) as e:
                    cmd(mock.Mock(wait=0))
                self.assertIn("serve çalışıyor", str(e.exception))
        self.conn.execute("UPDATE kv SET value = ? WHERE key = 'serve_lease'",
                          (json.dumps({"pid": dead_pid(), "started_at": ago(seconds=5)}),))
        self.assertFalse(jarvis._serve_running(self.conn))         # a dead holder never blocks a restart

    def start_approvals(self):
        return self.conn.execute("SELECT COUNT(*) FROM approvals WHERE operation = 'start_task'").fetchone()[0]


# ---------------------------------------------------------------- Requirement 2: durability

class DurabilityTests(LaneMixin, ChatBase):
    def setUp(self):
        super().setUp()
        self.configure(pending_human_decisions=[])

    def test_a_message_waiting_for_claude_survives_days_and_restarts_then_is_answered(self):
        it = Interpreter({"demo'ya çıkarma ekleyelim": {"intent": "new_task", "project": "demo",
                                                        "task_text": "Hesap makinesine çıkarma ekle.",
                                                        "reply": "Gecikmeli yanıt: hazırlıyorum."}})
        it.available = False
        self.ctx.interpret = it
        self.msg("demo'ya çıkarma ekleyelim")
        three_days = ago(days=3)
        self.conn.execute("UPDATE chat_pending SET created_at = ?, updated_at = ?, next_try_at = ?",
                          (three_days, three_days, three_days))
        for _ in range(3):
            rm.sync(self.conn, self.ctx)
        [row] = self.conn.execute("SELECT * FROM chat_pending").fetchall()
        self.assertEqual(row["status"], "WAITING")                    # never expired
        self.assertFalse(any("24 saat" in t for t in self.texts()))
        # a "restart": fresh connection and context; Claude is back
        self.conn.close()
        self.conn = connect(self.tmp / "state" / "jarvis.db")
        it.available = True
        ctx = rm.RemoteContext(projects_dir=self.pdir, notifier=self.n, profiles=self.ctx.profiles, interpret=it)
        self.conn.execute("UPDATE chat_pending SET next_try_at = ?", (ago(seconds=1),))
        rm.sync(self.conn, ctx)
        self.assertEqual(self.conn.execute("SELECT status FROM chat_pending").fetchone()[0], "DONE")
        self.assertEqual(it.payloads[-1]["deferred_from"], three_days[:16])
        self.assertEqual(self.request()["project"], "demo")
        self.assertIn("Gecikmeli yanıt", self.all_text())

    def test_requests_waiting_for_claude_or_the_owner_are_never_closed_by_time(self):
        scoper_calls = []

        def unavailable(conn, cfg, brief):
            scoper_calls.append(brief)
            return scoping.Scope("unavailable", blocker="primary limitte; secondary limitte")
        self.ctx.scoper = unavailable
        self.msg("/gorev demo hesap makinesine çıkarma ekle")
        rm.sync(self.conn, self.ctx)
        held = self.request()
        self.assertEqual(held["status"], "HELD")
        self.conn.execute("UPDATE remote_requests SET updated_at = ?", (ago(days=4),))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request(held["request_id"])["status"], "HELD")
        self.assertGreaterEqual(len(scoper_calls), 2)                 # re-checked, never dropped
        self.ctx.scoper = lambda conn, cfg, brief: scoping.Scope(
            "proposed", paths=["src/calc.py"], why={"src/calc.py": "x"}, criteria=["c"], tests=[TESTS], test_basis="b")
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request(held["request_id"])["status"], "PROPOSED")   # resumed by itself

    def test_expired_approval_is_never_revived_but_the_request_gets_a_fresh_one(self):
        self.ctx.scoper = lambda conn, cfg, brief: scoping.Scope(
            "proposed", paths=["src/calc.py"], why={"src/calc.py": "x"}, criteria=["c"], tests=[TESTS], test_basis="b")
        self.msg("/gorev demo hesap makinesine çıkarma ekle")
        rm.sync(self.conn, self.ctx)
        r = self.request()
        old_aid, old_nonce = self.last_nonce()
        self.conn.execute("UPDATE approvals SET expires_at = ? WHERE approval_id = ?", (ago(seconds=1), old_aid))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request(r["request_id"])["status"], "APPROVAL_EXPIRED")
        self.assertIn("yeniden öner", self.texts()[-1])
        self.assertIn("EXPIRED", self.press(old_aid, old_nonce)[0])          # a late press is refused
        self.say("Onun süresi dolmuş, yeniden önerir misin?", "repropose_request", request_id=r["request_id"])
        r2 = self.request(r["request_id"])
        self.assertEqual(r2["status"], "PROPOSED")
        new_aid, new_nonce = self.last_nonce()
        self.assertNotEqual(new_aid, old_aid)
        self.assertEqual(approvals.get(self.conn, old_aid).status, "EXPIRED")  # still dead
        self.assertIn("EXPIRED", self.press(old_aid, old_nonce)[0])
        self.assertEqual(self.started, [])                                   # nothing ran without the new button
        self.press(new_aid, new_nonce)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(len(self.started), 1)

    def test_restart_during_deferred_processing_neither_loses_nor_repeats(self):
        it = Interpreter({"demo'ya çıkarma ekleyelim": {"intent": "new_task", "project": "demo",
                                                        "task_text": "Çıkarma ekle.", "reply": "Hazırlıyorum."}})
        self.ctx.interpret = it
        now = ago(seconds=1)
        gone = dead_pid()
        self.conn.execute("INSERT INTO chat_pending(text, actor, status, attempts, next_try_at, created_at, updated_at, "
                          "worker_pid, worker_at) VALUES ('demo''ya çıkarma ekleyelim', 'telegram:42', 'WORKING', 0, "
                          "?, ?, ?, ?, ?)", (now, now, now, gone, now))
        self.conn.execute("INSERT INTO chat_pending(text, actor, status, attempts, next_try_at, created_at, updated_at, "
                          "worker_pid, worker_at) VALUES ('demo''yu iptal et', 'telegram:42', 'ACTING', 0, ?, ?, ?, ?, ?)",
                          (now, now, now, gone, now))
        rm.sync(self.conn, self.ctx)
        rows = {r["text"]: r for r in self.conn.execute("SELECT * FROM chat_pending")}
        self.assertEqual(rows["demo'yu iptal et"]["status"], "DONE")          # half-done action: not repeated
        self.assertIn("işlemi tekrarlamadım", self.all_text())
        self.assertEqual(rows["demo'ya çıkarma ekleyelim"]["status"], "DONE")  # interpretation: simply redone
        self.assertEqual([p["owner_message"] for p in it.payloads], ["demo'ya çıkarma ekleyelim"])
        self.assertEqual(len(self.requests()), 1)

    def test_a_live_worker_keeps_its_claim_and_order_is_kept(self):
        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (holder.kill(), holder.wait()))
        now = ahead(seconds=5)
        self.conn.execute("INSERT INTO chat_pending(text, actor, status, attempts, next_try_at, created_at, updated_at, "
                          "worker_pid, worker_at) VALUES ('first', 'telegram:42', 'WORKING', 0, ?, ?, ?, ?, ?)",
                          (ago(seconds=1), ago(seconds=1), now, holder.pid, now))
        it = Interpreter()
        self.ctx.interpret = it
        self.msg("second")
        self.assertEqual(it.payloads, [])                  # never overtakes an earlier message being handled
        self.assertEqual(self.conn.execute("SELECT status FROM chat_pending WHERE text = 'first'").fetchone()[0],
                         "WORKING")


# ---------------------------------------------------------------- Requirement 3: two-profile usage limits

class TwoProfileBase(RemoteBase):
    """A single remote task; the Writer (primary) hits its usage limit; the Reviewer is secondary."""

    def setUp(self):
        super().setUp()
        self.byname = {"primary": self.writer, "secondary": self.reviewer}
        self.ctx.executor = self.run_row

    def run_row(self, task_run_id):  # the `task-run` process, in this process, with the run's own profiles
        self.started.append(task_run_id)
        row = tf._row(self.conn, task_run_id)
        with mock.patch.dict(os.environ, self.plan_env(*self.steps)):
            tf.run(self.conn, task_run_id, self.byname[row["writer_profile"]], self.byname[row["reviewer_profile"]],
                   self.settings, self.n)
        return None

    def limited_start(self, reset_in_s=3600, reviewer_steps=None):
        self.reset = int(time.time()) + reset_in_s
        self.steps = ([{"writes": {"src/calc.py": SUBTRACT_CALC}, "fail": "usage_limit", "resets_at": self.reset},
                       FINISH], reviewer_steps or [{"verdict": verdict()}])
        r = self.submit_and_propose()
        self.press(*self.last_nonce())
        rm.sync(self.conn, self.ctx)
        run = tf._row(self.conn, r["task_run_id"])
        self.assertEqual(run["status"], "PAUSED_LIMIT", run["detail"])
        self.assertEqual(self.own(), O.PAUSED_RATE_LIMIT)
        self.assertFalse(cc.profile_availability(self.conn, "primary").available)
        return r, run

    def own(self):
        return ProjectState.load(self.conn, "demo").ownership

    def writer_calls(self):
        return [c for c in self.call_log() if c["role"] == "writer"]

class TwoProfileTests(TwoProfileBase):
    def test_primary_limited_secondary_available_switch_is_offered_and_continues_from_verified_state(self):
        r, paused = self.limited_start()
        rm.sync(self.conn, self.ctx)                         # the offer (background work in `serve`)
        offer = json.loads(self.request(r["request_id"])["fields"])["switch_offer"]
        self.assertEqual((offer["writer"], offer["reviewer"]), ("secondary", "secondary"))   # Reviewer unchanged
        cont = tf._row(self.conn, offer["task_run_id"])
        self.assertEqual((cont["kind"], cont["status"]), ("continuation", "AWAITING_APPROVAL"))
        self.assertEqual(self.own(), O.PAUSED_RATE_LIMIT)                  # the wait is still in place
        self.assertEqual([x["task_run_id"] for x in lw.scheduled(self.conn)], [paused["task_run_id"]])
        offered = html.unescape(self.texts()[-1])           # one message, in the owner's words, with its buttons
        for x in ("limit doldu: diğer hesapla devam edeyim mi?", "primary hesabında 5 saatlik limit doldu (açılma "
                  "saati:", "secondary hesabına geçip şimdi devam edeyim mi?", "işi de kontrolü de secondary "
                  "hesabıyla, ayrı oturumlarda", "Onaylamazsan da hiçbir şey kaybolmaz"):
            self.assertIn(x, offered)
        told = "\n".join(self.texts())
        for x in ("görev sonucu", "limit beklemesi", "görev limit bekliyor"):   # no duplicate technical notes
            self.assertNotIn(x, told)
        self.assertEqual(len(self.started), 1)                              # nothing runs without the button
        self.press(*self.last_nonce())
        rm.sync(self.conn, self.ctx)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.started[-1], offer["task_run_id"])
        done = tf._row(self.conn, offer["task_run_id"])
        self.assertEqual(done["status"], "ACCEPTED", done["detail"])
        w1, w2 = self.writer_calls()
        self.assertEqual(Path(w2["config_dir"]), self.pb_dir)              # secondary, a fresh session
        self.assertNotIn("--resume", w2["argv"])
        self.assertIn("## CONTINUATION", w2["stdin"])
        self.assertIn("src/calc.py", w2["stdin"])                          # the verified prior change is kept
        reviews = [c for c in self.call_log() if c["role"] == "reviewer"]
        self.assertTrue(all("--restricted" in c["argv"] for c in reviews))  # independent, read-only reviewer
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)    # no commit
        res = lw.run_due(self.conn, self.byname, self.settings,
                         now=datetime.fromtimestamp(self.reset + 300, timezone.utc))
        self.assertIsNone(res[0]["started"])                                # the old wait never runs it twice
        self.assertTrue(tf._row(self.conn, paused["task_run_id"])["resume_basis"].startswith("cancelled:"))
        self.assertEqual(len(self.writer_calls()), 2)

    def test_a_full_reviewer_account_moves_too_and_one_free_account_does_both(self):
        # owner decision 2026-10-24: whichever side is full moves; one free account works and checks, apart
        r, paused = self.limited_start()
        later = datetime.fromtimestamp(self.reset, timezone.utc).isoformat()
        self.conn.execute("DELETE FROM profile_status WHERE profile = 'primary'")
        self.conn.execute("INSERT INTO profile_status(profile, state, resets_at, limit_type, updated_at) "
                          "VALUES ('secondary', 'LIMITED', ?, 'seven_day', ?)", (later, later))
        rm.sync(self.conn, self.ctx)
        offer = json.loads(self.request(r["request_id"])["fields"])["switch_offer"]
        self.assertEqual((offer["writer"], offer["reviewer"]), ("primary", "primary"))
        offered = html.unescape(self.texts()[-1])
        for x in ("secondary hesabında haftalık limit doldu", "primary hesabına geçip şimdi devam edeyim mi?"):
            self.assertIn(x, offered)

    def test_a_turn_out_of_time_continues_by_itself_from_the_kept_work(self):
        # owner decision 2026-10-25: no button every half hour; long work goes on under the same approval
        self.settings.writer_timeout_s = 5
        self.steps = ([{"writes": {"src/calc.py": SUBTRACT_CALC}, "hang_s": 60}, FINISH], [{"verdict": verdict()}])
        r = self.submit_and_propose()
        self.press(*self.last_nonce())
        rm.sync(self.conn, self.ctx)
        paused = tf._row(self.conn, r["task_run_id"])
        self.assertEqual(paused["status"], "PAUSED_LIMIT", paused["detail"])
        self.assertTrue(paused["resume_basis"].startswith("timeout:auto continue 1/"), paused["resume_basis"])
        rm.sync(self.conn, self.ctx)
        self.assertNotIn("switch_offer", json.loads(self.request(r["request_id"])["fields"]))   # no button
        told = "\n".join(html.unescape(t) for t in self.texts())
        self.assertIn("uzun iş: kaldığım yerden devam ediyorum", told)
        self.assertIn("senin bir şey yapman gerekmiyor", told)
        for x in ("devam edeyim mi?", "kendiliğinden devam etmeyecek", "sonraki adım"):
            self.assertNotIn(x, told)
        with mock.patch.dict(os.environ, self.plan_env(*self.steps)):     # the `work` lane, in this process
            res = lw.run_due(self.conn, self.byname, self.settings,
                             now=datetime.fromisoformat(paused["resume_at"]) + timedelta(seconds=5))
        self.assertTrue(res and res[0]["started"], res)
        done = tf._row(self.conn, res[0]["started"])
        self.assertEqual((done["kind"], done["status"]), ("retry", "ACCEPTED"), done["detail"])
        last = self.writer_calls()[-1]
        self.assertTrue(tf.TIMEOUT_CONTINUE in last["stdin"] or "## CONTINUATION" in last["stdin"])
        self.assertIn("return a - b", (self.repo / "src" / "calc.py").read_text(encoding="utf-8"))   # kept

    def test_every_account_full_is_told_once_and_offers_nothing(self):
        r, paused = self.limited_start()
        later = datetime.fromtimestamp(self.reset, timezone.utc).isoformat()
        self.conn.execute("INSERT INTO profile_status(profile, state, resets_at, limit_type, updated_at) "
                          "VALUES ('secondary', 'LIMITED', ?, 'five_hour', ?)", (later, later))
        rm.sync(self.conn, self.ctx)
        rm.sync(self.conn, self.ctx)
        self.assertNotIn("task_run_id", json.loads(self.request(r["request_id"])["fields"]).get("switch_offer") or {})
        told = [html.unescape(t) for t in self.texts() if "limit doldu, bekliyorum" in t]
        self.assertEqual(len(told), 1)
        for x in ("primary hesabında 5 saatlik limit doldu", "secondary hesabında 5 saatlik limit doldu",
                  "kaldığım yerden devam ederim; hesap değiştirmek gerekirse önce sana sorarım"):
            self.assertIn(x, told[0])
        self.assertEqual(len(self.started), 1)

    def test_declined_switch_keeps_the_wait_and_the_task_resumes_by_itself(self):
        r, paused = self.limited_start()
        rm.sync(self.conn, self.ctx)
        aid, nonce = self.last_nonce()
        self.press(aid, nonce, yes=False)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.own(), O.PAUSED_RATE_LIMIT)
        self.assertIn("Tamam Patron, hesap değiştirmiyorum.", self.texts()[-1])
        # the reported reset passes: the task continues on its approved profile, no owner action
        self.conn.execute("UPDATE profile_status SET resets_at = ? WHERE profile = 'primary'", (ago(seconds=5),))
        self.conn.execute("UPDATE task_runs SET resume_at = ? WHERE task_run_id = ?", (ago(seconds=1),
                                                                                     paused["task_run_id"]))
        with mock.patch.dict(os.environ, self.plan_env(*self.steps)):
            res = lw.run_due(self.conn, self.byname, self.settings, notifier=self.n)
        self.assertEqual(res[0]["status"], "ACCEPTED", res)
        self.assertEqual(Path(self.writer_calls()[-1]["config_dir"]), self.pa_dir)

    def test_reviewer_is_never_substituted(self):
        r, paused = self.limited_start()
        self.conn.execute("INSERT INTO profile_status(profile, state, resets_at, limit_type, source_run_id, "
                          "updated_at) VALUES ('secondary', 'LIMITED', ?, 'seven_day', 'x', ?)",
                          (ahead(days=3), ago(seconds=1)))
        rm.sync(self.conn, self.ctx)
        self.assertNotIn("switch_offer", json.loads(self.request(r["request_id"])["fields"]))
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_runs WHERE kind = 'continuation'").fetchone()[0],
                         0)

    def test_both_profiles_exhausted_for_days_then_automatic_continuation(self):
        r, paused = self.limited_start(reset_in_s=3 * 24 * 3600)
        self.conn.execute("INSERT INTO profile_status(profile, state, resets_at, limit_type, source_run_id, "
                          "updated_at) VALUES ('secondary', 'LIMITED', ?, 'seven_day', 'x', ?)",
                          (ahead(days=3), ago(seconds=1)))
        before = len(self.call_log())
        for _ in range(5):                                   # many passes: no Claude launched, no loop
            rm.sync(self.conn, self.ctx)
            self.assertEqual(lw.run_due(self.conn, self.byname, self.settings), [])
        self.assertEqual(len(self.call_log()), before)
        self.assertNotIn("switch_offer", json.loads(self.request(r["request_id"])["fields"]))
        # the owner asks something meanwhile: no AI answer can be given; told once, with deterministic status
        self.ctx.interpret = chat.claude_interpreter(lambda: self.byname, command=FAKE, registered_repos=[],
                                                     runs_dir=self.tmp / "runs", work_root=self.tmp / "chat")
        self.msg("Jarvis, demo ne durumda?")
        body = self.texts()[-1]
        self.assertIn("ikisi de kullanım limitinde", body)
        self.assertIn(f"istek {r['request_id']}", body)
        self.assertIn("otomatik devam", body)
        self.assertEqual(len(self.call_log()), before)
        # three simulated days later the limits are over: it continues by itself, from the verified package
        for p in ("primary", "secondary"):
            self.conn.execute("UPDATE profile_status SET resets_at = ? WHERE profile = ?", (ago(seconds=5), p))
        self.conn.execute("UPDATE task_runs SET resume_at = ? WHERE task_run_id = ?", (ago(seconds=1),
                                                                                     paused["task_run_id"]))
        with mock.patch.dict(os.environ, self.plan_env(*self.steps)):
            res = lw.run_due(self.conn, self.byname, self.settings, notifier=self.n)
        self.assertEqual(res[0]["status"], "ACCEPTED", res)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request(r["request_id"])["status"], "FINISHED")

    def test_serve_starts_retries_in_a_runner_process_and_never_twice(self):
        r, paused = self.limited_start(reset_in_s=4)
        time.sleep(max(0.0, self.reset - time.time()) + 0.5)
        self.conn.execute("UPDATE task_runs SET resume_at = ? WHERE task_run_id = ?", (ago(seconds=1),
                                                                                     paused["task_run_id"]))
        spawned = []
        res = lw.run_due(self.conn, self.byname, self.settings, executor=lambda tid: spawned.append(tid) or dead_pid())
        self.assertEqual(res[0]["status"], "SPAWNED")
        rid = spawned[0]
        self.assertEqual(tf._row(self.conn, rid)["status"], "RETRY_READY")
        # the runner died before taking the run: replaced, but at most SPAWN_LIMIT times, then a visible failure
        for _ in range(tf.SPAWN_LIMIT + 1):
            lw.run_due(self.conn, self.byname, self.settings, executor=lambda tid: spawned.append(tid) or dead_pid())
        self.assertEqual(len(spawned), tf.SPAWN_LIMIT)
        self.assertEqual(tf._row(self.conn, rid)["status"], "FAILED")

    def test_two_runners_for_one_run_start_it_once(self):
        r, paused = self.limited_start(reset_in_s=4)
        time.sleep(max(0.0, self.reset - time.time()) + 0.5)
        self.conn.execute("UPDATE task_runs SET resume_at = ? WHERE task_run_id = ?", (ago(seconds=1),
                                                                                     paused["task_run_id"]))
        rid = lw.prepare_retry(self.conn, paused["task_run_id"], lw.WaitPolicy(packages_dir=self.tmp / "pk"))
        stale = tf._row(self.conn, rid)                      # what a second runner read before the first claimed
        self.conn.execute("UPDATE task_runs SET status = 'RUNNING', runner_pid = 4242 WHERE task_run_id = ?", (rid,))
        with mock.patch.object(tf, "_row", lambda conn, tid: stale), self.assertRaises(tf.TaskFlowError) as e:
            tf.run(self.conn, rid, self.writer, self.reviewer, self.settings)
        self.assertIn("never started twice", str(e.exception))
        row = self.conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (rid,)).fetchone()
        self.assertEqual((row["status"], row["runner_pid"]), ("RUNNING", 4242))   # the first runner is untouched

    def test_only_subscription_profiles_never_a_paid_api(self):
        rec = self.tmp / "rec.json"
        env = {"JARVIS_FAKE_SCENARIO": "structured", "JARVIS_FAKE_RECORD": str(rec),
               "JARVIS_FAKE_VERDICT": json.dumps({"status": "blocked", "language": "tr", "understanding": "",
                                                  "paths": [], "acceptance_criteria": [], "test_commands": [],
                                                  "inspected": [], "blocker": "x"}),
               "ANTHROPIC_API_KEY": "sk-ant-should-never-be-passed", "ANTHROPIC_AUTH_TOKEN": "tok"}
        scoper = scoping.claude_scoper(lambda: self.byname, command=FAKE, registered_repos=[],
                                       runs_dir=self.tmp / "runs", work_root=self.tmp / "scope")
        from core.config import load_project_config
        with mock.patch.dict(os.environ, env):
            scoper(self.conn, load_project_config("demo", self.pdir), {"request": "x"})
        keys = json.loads(rec.read_text(encoding="utf-8"))["env_keys"]
        self.assertFalse({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"} & set(keys))
        root = Path(__file__).resolve().parent.parent
        for f in [root / "jarvis.py", *(root / "core").glob("*.py")]:
            src = f.read_text(encoding="utf-8")
            self.assertNotRegex(src, r"(?m)^\s*(import anthropic|from anthropic)", f.name)
            self.assertNotIn("api.anthropic.com/v1", src, f.name)


class ProbeTests(RemoteBase):
    def test_limit_without_reset_time_is_probed_hourly_not_forever_and_not_guessed(self):
        self.conn.execute("INSERT INTO profile_status(profile, state, resets_at, limit_type, source_run_id, "
                          "updated_at) VALUES ('primary', 'LIMITED', NULL, NULL, 'x', ?)", (ago(minutes=10),))
        a = cc.profile_availability(self.conn, "primary")
        self.assertFalse(a.available)
        self.assertIsNone(a.resets_at)                       # nothing invented
        left = (datetime.fromisoformat(a.next_check) - datetime.now(timezone.utc)).total_seconds()
        self.assertTrue(49 * 60 <= left <= 50 * 60, left)
        self.conn.execute("UPDATE profile_status SET updated_at = ? WHERE profile = 'primary'", (ago(minutes=61),))
        self.assertTrue(cc.profile_availability(self.conn, "primary").available)   # one probe allowed


class ReviewerInterruptedTests(LimitBase):
    def test_reviewer_limited_retry_reviews_again_without_repeating_the_writer(self):
        reset = int(time.time()) + 10
        self.reset = reset
        p, out = self.start([BOTH, {"report": {"summary": "MUST NOT RUN"}}],
                            [{"fail": "usage_limit", "resets_at": reset}, {"verdict": verdict()}])
        self.assertEqual((out.status, out.failure), ("PAUSED_LIMIT", "USAGE_LIMIT"), out.detail)
        self.assertEqual(len(self.writer_calls()), 1)
        self.wait_past_reset()
        res = self.tick()
        self.assertEqual(res[0]["status"], "ACCEPTED", res)
        stages = [c["stage"] for c in tf.checkpoints(self.conn, res[0]["started"])]
        self.assertIn("WRITER_SKIPPED", stages)
        self.assertNotIn("WRITER_DONE", stages)
        self.assertEqual(len(self.writer_calls()), 1)                     # the Writer's edits are not redone
        self.assertEqual(len([c for c in self.call_log() if c["role"] == "reviewer"]), 2)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)


class RangeSwitchTests(LimitBase):
    def test_range_task_switches_within_its_approved_profiles_automatically(self):
        from core import advance as adv
        from test_advance import Base as AdvBase
        from helpers import contract_data
        self.settings.projects_dir = self.tmp / "projects"
        spec = AdvBase.spec(self, tasks=[contract_data(self.base)], writers=("primary", "secondary"))
        plan_id = AdvBase.activate(self, spec)
        reset = int(time.time()) + 3600
        env = self.plan_env([{"writes": {"src/calc.py": SUBTRACT_CALC}, "fail": "usage_limit", "resets_at": reset},
                             FINISH], [{"verdict": verdict()}])
        with mock.patch.dict(os.environ, env):
            adv.schedule(self.conn, self.profiles, self.settings)
        first = adv.current_run(self.conn, plan_id, 0)
        self.assertEqual((first["status"], first["writer_profile"]), ("PAUSED_LIMIT", "primary"))
        due = datetime.fromisoformat(first["resume_at"]) + timedelta(seconds=1)
        self.conn.execute("UPDATE profile_status SET resets_at = ? WHERE profile = 'primary'",
                          (iso(due + timedelta(hours=5)),))   # the limit moved: primary is still out at resume time
        rid = lw.prepare_retry(self.conn, first["task_run_id"], lw.WaitPolicy(packages_dir=self.tmp / "pk"), now=due)
        retry = tf._row(self.conn, rid)
        self.assertEqual((retry["writer_profile"], retry["reviewer_profile"]), ("secondary", "secondary"))
        with mock.patch.dict(os.environ, env):
            out = tf.run(self.conn, rid, self.reviewer, self.reviewer, self.settings)
        self.assertEqual(out.status, "ACCEPTED", out.detail)

    def test_single_task_retry_never_switches_profiles_by_itself(self):
        p, out = self.start([self.limit_step(in_s=3600), FINISH])
        row = self.row(p.task_run_id)
        due = datetime.fromisoformat(row["resume_at"]) + timedelta(seconds=1)
        self.conn.execute("UPDATE profile_status SET resets_at = ? WHERE profile = 'primary'",
                          (iso(due + timedelta(hours=5)),))
        with self.assertRaises(lw.RetryRefused):
            lw.prepare_retry(self.conn, p.task_run_id, self.policy, now=due)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM task_runs WHERE retry_of = ?",
                                           (p.task_run_id,)).fetchone()[0], 0)
        self.assertEqual(self.row(p.task_run_id)["resume_at"],
                         iso(due + timedelta(hours=5)))       # waits for primary's new reported reset


class EightDayBoundTests(TwoProfileBase):
    def test_beyond_eight_days_the_task_is_kept_visible_and_recoverable_not_lost(self):
        r, paused = self.limited_start(reset_in_s=9 * 24 * 3600)    # Claude reports a reset 9 days away
        row = tf._row(self.conn, paused["task_run_id"])
        self.assertIsNone(row["resume_at"])
        self.assertIn("maximum wait", row["resume_basis"])
        self.assertIn("kendiliğinden devam edemiyorum", "\n".join(self.texts()))
        rm.sync(self.conn, self.ctx)
        self.assertEqual(self.request(r["request_id"])["status"], "FINISHED")
        self.assertIn("devam etmemi istersen “devam et” yazman yeterli", self.texts()[-1])            # how to continue
        self.assertEqual(self.own(), O.PAUSED_RATE_LIMIT)                              # still Jarvis's, nothing lost
        self.assertEqual(lw.run_due(self.conn, self.byname, self.settings), [])        # no silent automatic start
        # recoverable: when a profile is back, "devam" offers the continuation from the verified state
        self.conn.execute("UPDATE profile_status SET resets_at = ? WHERE profile = 'primary'", (ago(seconds=5),))
        title, lines, _ = rm.continue_task(self.conn, paused["task_run_id"], "telegram:42", self.ctx)
        self.assertIn("devam önerildi", title, lines)
        self.press(*self.last_nonce())
        rm.sync(self.conn, self.ctx)
        self.assertEqual(tf._row(self.conn, self.started[-1])["status"], "ACCEPTED")

    def test_a_reset_moved_past_eight_days_is_not_waited_for_silently(self):
        r, paused = self.limited_start(reset_in_s=3600)
        self.conn.execute("UPDATE profile_status SET resets_at = ? WHERE profile = 'primary'", (ahead(days=9),))
        self.conn.execute("UPDATE task_runs SET resume_at = ? WHERE task_run_id = ?", (ago(seconds=1),
                                                                                     paused["task_run_id"]))
        res = lw.run_due(self.conn, self.byname, self.settings, notifier=self.n)
        self.assertIn("maximum wait", res[0]["detail"])
        row = tf._row(self.conn, paused["task_run_id"])
        self.assertIsNone(row["resume_at"])
        self.assertIn("otomatik devam yok", self.texts()[-1])
        self.assertIn("devam et", self.texts()[-1])


class InterruptedWriterTests(RecoveryBase):
    def flow(self, writer_steps, calls):
        env = {"JARVIS_FAKE_SCENARIO": "flow", "JARVIS_FAKE_STATE": str(calls) + ".state",
               "JARVIS_FAKE_CALLS": str(calls),
               "JARVIS_FAKE_PLAN": json.dumps({"writer": writer_steps, "reviewer": [{"verdict": verdict()}]})}
        settings = tf.FlowSettings(command=FAKE, registered_repos=[], runs_dir=self.tmp / "runs",
                                   reviews_dir=self.tmp / "reviews", sandbox_root=self.tmp / "sandbox",
                                   session_dirs=[], test_timeout_s=120, max_corrections=0)
        profiles = {"primary": cc.ClaudeProfile(name="primary", config_dir=self.tmp / "profile-a"),
                    "secondary": cc.ClaudeProfile(name="secondary", config_dir=self.tmp / "profile-b")}
        return env, settings, profiles

    def test_crash_or_reboot_continues_the_approved_task_by_itself_from_verified_state(self):
        p, orch = self.start_crashing_flow({"writes": {"src/calc.py": SUBTRACT_CALC}, "hang_s": 120})
        orch.kill()
        orch.wait(10)
        [tr] = self.reconcile().task_runs                                # what a restarted Jarvis does first
        row = tf._row(self.conn, p.task_run_id)
        self.assertEqual((row["status"], row["resume_basis"]), ("INTERRUPTED", "interrupted:restart"))
        self.assertEqual(self.ownership(), O.PAUSED_RATE_LIMIT)
        wait = (datetime.fromisoformat(row["resume_at"]) - datetime.now(timezone.utc)).total_seconds()
        self.assertTrue(250 < wait <= 300, wait)                          # not at once: 5 minutes to settle
        with self.assertRaises(tf.TaskFlowError):                          # the interrupted run is never re-run
            tf.run(self.conn, p.task_run_id, None, None)
        calls = self.tmp / "calls_resume.jsonl"
        env, settings, profiles = self.flow([FINISH], calls)
        policy = lw.WaitPolicy(packages_dir=self.tmp / "pk")
        self.assertEqual(lw.run_due(self.conn, profiles, settings, policy), [])   # nothing early
        with mock.patch.dict(os.environ, env):
            [res] = lw.run_due(self.conn, profiles, settings, policy,
                               now=datetime.fromisoformat(row["resume_at"]) + timedelta(seconds=1))
        self.assertEqual(res["status"], "ACCEPTED", res)
        retry = tf._row(self.conn, res["started"])
        self.assertEqual((retry["kind"], retry["retry_of"], retry["approval_id"]), ("retry", p.task_run_id, None))
        self.assertEqual(approvals.get(self.conn, tf._row(self.conn, p.task_run_id)["approval_id"]).status, "USED")
        log = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        [w] = [c for c in log if c["role"] == "writer"]                   # one fresh Writer turn
        self.assertNotIn("--resume", w["argv"])
        self.assertIn("## CONTINUATION", w["stdin"])
        self.assertIn('"src/calc.py"', w["stdin"])                         # told what is already done
        self.assertEqual((self.repo / "src" / "calc.py").read_text(encoding="utf-8"), SUBTRACT_CALC)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)     # no commit

    def test_a_returning_owner_or_an_edit_cancels_the_continuation(self):
        p, orch = self.start_crashing_flow({"writes": {"src/calc.py": SUBTRACT_CALC}, "hang_s": 120})
        orch.kill()
        orch.wait(10)
        self.reconcile()
        row = tf._row(self.conn, p.task_run_id)
        (self.repo / "src" / "calc.py").write_text(SUBTRACT_CALC + "\n# owner edit\n", encoding="utf-8")
        env, settings, profiles = self.flow([FINISH], self.tmp / "c.jsonl")
        with mock.patch.dict(os.environ, env):
            [res] = lw.run_due(self.conn, profiles, settings, lw.WaitPolicy(packages_dir=self.tmp / "pk"),
                               now=datetime.fromisoformat(row["resume_at"]) + timedelta(seconds=1))
        self.assertIsNone(res["started"])
        self.assertIn("workspace changed", res["detail"])
        self.assertFalse((self.tmp / "c.jsonl").exists())                  # no Claude run

    def test_a_second_interruption_goes_to_the_owner(self):
        p, orch = self.start_crashing_flow({"writes": {"src/calc.py": SUBTRACT_CALC}, "hang_s": 120})
        orch.kill()
        orch.wait(10)
        self.reconcile()
        row = tf._row(self.conn, p.task_run_id)
        rid = lw.prepare_retry(self.conn, p.task_run_id, lw.WaitPolicy(packages_dir=self.tmp / "pk"),
                               now=datetime.fromisoformat(row["resume_at"]) + timedelta(seconds=1))
        # the retry itself is interrupted mid-run (it had reached its baseline: the original one, as run() records it)
        base = next(c for c in tf.checkpoints(self.conn, p.task_run_id) if c["stage"] == "BASELINE")
        tf.checkpoint(self.conn, rid, "BASELINE", {k: v for k, v in base.items() if k not in ("stage", "ts")})
        tf._update(self.conn, rid, status="RUNNING", runner_pid=dead_pid(), runner_started_at=ago(seconds=30))
        set_ownership(self.conn, "fixture", O.JARVIS_RUNNING, "retry running")
        [tr] = self.reconcile().task_runs
        self.assertEqual(tr["rerun"], "never automatic")
        self.assertIn("already resumed once", tr["recommendation"])
        self.assertEqual(self.ownership(), O.WAITING_APPROVAL)

    def test_interrupted_writer_continues_from_verified_state_without_redoing_its_edits(self):
        from core import recovery
        from core.presence import takeover
        p, orch = self.start_crashing_flow({"writes": {"src/calc.py": SUBTRACT_CALC}, "hang_s": 120})
        orch.kill()
        orch.wait(10)
        self.reconcile()
        self.assertEqual(tf._row(self.conn, p.task_run_id)["status"], "INTERRUPTED")
        with self.assertRaises(tf.TaskFlowError):                      # never re-run blindly
            tf.run(self.conn, p.task_run_id, None, None)
        writer = cc.ClaudeProfile(name="primary", config_dir=self.tmp / "profile-a")
        reviewer = cc.ClaudeProfile(name="secondary", config_dir=self.tmp / "profile-b")
        hp = takeover(self.conn, p.task_run_id, writer, reviewer, packages_dir=self.tmp / "pk")
        self.assertTrue(approvals.answer(self.conn, hp.approval_id, hp.nonce, "approve", "telegram:42", "telegram")[0])
        calls = self.tmp / "calls2.jsonl"
        env = {"JARVIS_FAKE_SCENARIO": "flow", "JARVIS_FAKE_STATE": str(self.tmp / "state2.json"),
               "JARVIS_FAKE_CALLS": str(calls),
               "JARVIS_FAKE_PLAN": json.dumps({"writer": [FINISH], "reviewer": [{"verdict": verdict()}]})}
        settings = tf.FlowSettings(command=FAKE, registered_repos=[], runs_dir=self.tmp / "runs",
                                   reviews_dir=self.tmp / "reviews", sandbox_root=self.tmp / "sandbox",
                                   session_dirs=[], test_timeout_s=120, max_corrections=0)
        with mock.patch.dict(os.environ, env):
            out = tf.run(self.conn, hp.task_run_id, writer, reviewer, settings)
        self.assertEqual(out.status, "ACCEPTED", out.detail)
        log = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        [w] = [c for c in log if c["role"] == "writer"]                 # exactly one new Writer turn
        self.assertIn('"src/calc.py"', w["stdin"])                       # told what is already done
        self.assertEqual((self.repo / "src" / "calc.py").read_text(encoding="utf-8"), SUBTRACT_CALC)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), self.base)  # no commit
        self.assertFalse(recovery.reconcile(self.conn, sandbox_root=self.tmp / "sandbox",
                                            reviews_dir=self.tmp / "reviews", recovery_dir=self.tmp / "recovery",
                                            child_images=("python",)).task_runs)


class ServeWiringTests(RemoteBase):
    def test_serve_pass_stays_fast_and_the_lanes_do_the_slow_work(self):
        """jarvis._start_lanes + _tick(lanes=...) as `serve` runs them (temp DB, unconfigured notifier, fake
        Claude): the pass hands the slow repository review to the background and returns at once."""
        import jarvis
        from test_task_flow import FakeHttp
        db = self.tmp / "state" / "jarvis.db"
        gate, entered = threading.Event(), threading.Event()
        self.addCleanup(gate.set)

        def slow_scoper(conn, cfg, brief):
            entered.set()
            gate.wait(30)
            return scoping.Scope("proposed", paths=["src/calc.py"], why={"src/calc.py": "x"}, criteria=["c"],
                                 tests=[TESTS], test_basis="b")
        real_ctx = jarvis._remote_ctx

        def ctx_with_fakes(notifier, lanes=None):
            c = real_ctx(notifier, lanes)
            c.projects_dir, c.profiles, c.scoper, c.interpret = self.pdir, self.ctx.profiles, slow_scoper, None
            c.executor = lambda tid: self.started.append(tid)
            return c
        n = TelegramNotifier("", "", FakeHttp())
        with mock.patch.object(jarvis, "connect", lambda *a, **k: connect(db)), \
                mock.patch.object(jarvis, "_notifier", lambda: n), \
                mock.patch.object(jarvis, "_allowed_ids", lambda: set()), \
                mock.patch.object(jarvis, "_reconcile", lambda conn, quiet=True: None), \
                mock.patch.object(jarvis, "_remote_ctx", ctx_with_fakes), \
                mock.patch.object(jarvis, "_apply_phone", lambda conn, notifier: []), \
                mock.patch.object(jarvis, "_background_work", lambda conn, ctx, force: False):
            lanes = jarvis._start_lanes()
            self.addCleanup(lanes.stop)
            title, lines, _ = rm.submit(self.conn, "hesap makinesine çıkarma ekle", "telegram:42",
                                        ctx_with_fakes(n, lanes), project_hint="demo")
            t0 = time.time()
            jarvis._tick(self.conn, lanes=lanes)
            self.assertLess(time.time() - t0, 5)
            self.assertTrue(entered.wait(10), "the requests lane should be reviewing the repository")
            jarvis._tick(self.conn, lanes=lanes)                 # passes keep running meanwhile
            self.assertEqual(self.request()["status"], "NEW")
            gate.set()
            self.assertTrue(wait_until(lambda: self.request()["status"] == "PROPOSED"))
        self.assertEqual(self.started, [])                       # proposed only; nothing ran

    def test_a_failing_pass_does_not_stop_serve(self):
        """Task Scheduler does not relaunch a crashed action (measured), so `serve` must survive its own errors."""
        import jarvis
        from core import netgsm
        db = self.tmp / "state" / "serve.db"
        calls, sent = [], []

        def tick(conn, poll_wait_s=0, lanes=None):
            calls.append(1)
            if len(calls) == 2:
                raise sqlite3.OperationalError("database is locked")
            return True
        notifier = mock.Mock(send=lambda conn, key, title, lines: sent.append((key, title)))
        lanes = mock.Mock()
        with mock.patch.object(jarvis, "connect", lambda *a, **k: connect(db)), \
                mock.patch.object(jarvis, "_tick", tick), mock.patch.object(jarvis, "_start_lanes", lambda: lanes), \
                mock.patch.object(jarvis, "_notifier", lambda: notifier), \
                mock.patch.object(netgsm, "enable_in_process", lambda: None), \
                mock.patch.object(jarvis.time, "sleep", lambda s: None):
            jarvis.cmd_serve(mock.Mock(interval=5, max_ticks=4))
        self.assertEqual(len(calls), 4)                          # kept going after the failed pass
        self.assertEqual([t for _, t in sent], ["Jarvis · hata (çalışmaya devam)"])
        lanes.stop.assert_called_once()


if __name__ == "__main__":
    unittest.main()
