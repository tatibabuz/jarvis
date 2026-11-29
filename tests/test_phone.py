"""Phase D (core/phone.py): provider-independent telephone approval and spoken status, PHONE FIRST with
Telegram fallback. A fake provider drives the engine exactly as a provider's verified webhooks would
(answer, digits, end status). No real call, no provider account, no cost."""
from __future__ import annotations
import json
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals  # noqa: E402
from core import phone as ph  # noqa: E402
from core.db import connect  # noqa: E402
from core.telegram import TelegramNotifier  # noqa: E402
from test_task_flow import FakeHttp  # noqa: E402

OWNER = "+905551112233"
PIN = "482916"


class FakeProvider:
    name = "fake"

    def __init__(self, fail=False):
        self.placed, self.fail = [], fail

    def place_call(self, to_number, call_id):
        if self.fail:
            raise RuntimeError("provider down")
        self.placed.append((to_number, call_id))
        return f"p-{call_id}"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-phone-test-"))
        self.db = self.tmp / "jarvis.db"
        self.conn = connect(self.db)
        self.http = FakeHttp()
        self.provider = FakeProvider()
        self.notifier = TelegramNotifier("t", "1", self.http)
        self.ctx = ph.PhoneContext(settings=ph.PhoneSettings(provider="fake", retry_after_s=0),
                                   provider=self.provider, identity=ph.Identity(OWNER, ph.hash_pin(PIN)),
                                   notifier=self.notifier)
        patcher = mock.patch.object(ph, "phone_first_active", return_value=True)   # telephony "configured"
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def approval(self, risk="elevated", operation="start_task", project="demo", ttl_s=3600):
        """The production path: create, then ask via Telegram -> held for the phone."""
        aid, nonce = approvals.create(self.conn, project, operation, f"scope:{operation}", "Görevi devret",
                                      "Writer çalışır; commit yok.", risk=risk, ttl_s=ttl_s)
        self.assertTrue(self.notifier.send_approval(self.conn, aid, nonce, "Jarvis · görev onayı", ["Görev: DM-1"]))
        return aid, nonce

    def texts(self):
        return [d["text"] for _, d in self.http.posts if d and "text" in d]

    def buttons(self, aid):
        """Telegram approval messages for `aid`, as (text, nonce)."""
        out = []
        for _, d in self.http.posts:
            if d and "reply_markup" in d:
                data = json.loads(d["reply_markup"])["inline_keyboard"][0][0]["callback_data"].split(":")
                if data[1] == aid:
                    out.append((d["text"], data[2]))
        return out

    def ring(self):
        """One escalation pass; returns the call id Jarvis dialled."""
        out = ph.escalate(self.conn, self.ctx)
        self.assertTrue(out, "no call placed")
        return self.provider.placed[-1][1]

    def authenticate(self, cid):
        ph.on_answer(self.conn, self.ctx, cid)
        return ph.on_input(self.conn, self.ctx, cid, PIN + "#")

    def events(self):
        return [r[0] for r in self.conn.execute("SELECT type FROM audit_log ORDER BY id")]


class PhoneFirstTests(Base):
    def test_approval_is_held_for_the_phone_and_called_at_once(self):
        aid, _ = self.approval(risk="routine")
        self.assertEqual(self.buttons(aid), [])                         # nothing on Telegram yet
        self.assertIn("phone_first_hold", self.events())
        cid = self.ring()                                                # no waiting period, no presence rule
        self.assertEqual(ph.call_row(self.conn, cid)["approval_id"], aid)

    def test_without_telephony_telegram_works_exactly_as_before(self):
        with mock.patch.object(ph, "phone_first_active", return_value=False):
            aid, nonce = self.approval()
        self.assertEqual(len(self.buttons(aid)), 1)
        self.assertEqual(self.buttons(aid)[0][1], nonce)
        self.assertEqual(ph.escalate(self.conn, ph.PhoneContext(notifier=self.notifier)), [])
        self.assertTrue(approvals.answer(self.conn, aid, nonce, "approve", "telegram:42", "telegram")[0])

    def test_real_gate_needs_a_shipped_adapter_and_identity(self):
        mock.patch.stopall()
        with mock.patch.object(ph, "load_settings", return_value=ph.PhoneSettings(provider="twilio")), \
                mock.patch.object(ph, "load_identity", return_value=ph.Identity(OWNER, ph.hash_pin(PIN))):
            self.assertFalse(ph.phone_first_active())                    # no adapter shipped yet
            with mock.patch.dict(ph.ADAPTERS, {"twilio": FakeProvider}):
                self.assertTrue(ph.phone_first_active())
                with mock.patch.object(ph, "load_identity", return_value=ph.Identity(OWNER, None)):
                    self.assertFalse(ph.phone_first_active())

    def test_held_approvals_go_to_telegram_when_telephony_is_unavailable(self):
        aid, nonce = self.approval()
        out = ph.escalate(self.conn, ph.PhoneContext(notifier=self.notifier))   # provider gone
        self.assertIn("Telegram'a gönderildi", out[0])
        (text, tg_nonce), = self.buttons(aid)
        self.assertIn("telefon kullanılamıyor", text)
        self.assertFalse(approvals.answer(self.conn, aid, nonce, "approve", "telegram:42", "telegram")[0])
        self.assertTrue(approvals.answer(self.conn, aid, tg_nonce, "approve", "telegram:42", "telegram")[0])
        ph.escalate(self.conn, ph.PhoneContext(notifier=self.notifier))
        self.assertEqual(len(self.buttons(aid)), 1)                     # offered once


class OutboundApprovalTests(Base):
    def test_call_authenticates_reads_and_approves_exactly_once(self):
        aid, nonce = self.approval()
        cid = self.ring()
        self.assertEqual(self.provider.placed[0][0], OWNER)
        p = ph.on_answer(self.conn, self.ctx, cid)
        self.assertIn("PIN", " ".join(p.say))
        self.assertNotIn("demo", " ".join(p.say))                       # nothing revealed before the PIN
        p = ph.on_input(self.conn, self.ctx, cid, PIN + "#")
        spoken = " ".join(p.say)
        for s in ("Proje demo", "start task", "Risk orta", "Neden: Görevi devret", "Sonuç: Writer", "dakika",
                  "Onaylamak için 1"):
            self.assertIn(s, spoken)
        p = ph.on_input(self.conn, self.ctx, cid, "1")
        self.assertTrue(p.hangup)
        a = approvals.get(self.conn, aid)
        self.assertEqual((a.status, a.answered_channel, a.answered_by), ("APPROVED", "phone", f"phone:{cid}"))
        self.assertEqual(ph.on_input(self.conn, self.ctx, cid, "1").say, [])   # call over: nothing more
        ph.on_status(self.conn, self.ctx, cid, "COMPLETED")
        ph.escalate(self.conn, self.ctx)
        self.assertEqual(len(self.provider.placed), 1)                  # settled: no further call
        self.assertEqual(self.buttons(aid), [])                         # and never offered on Telegram
        self.assertFalse(approvals.answer(self.conn, aid, nonce, "approve", "telegram:42", "telegram")[0])
        self.assertIn("telefonla yanıtlanan onay", "\n".join(self.texts()))
        for e in ("phone_call_created", "phone_authenticated", "approval_answer", "phone_approval_answer"):
            self.assertIn(e, self.events())
        self.assertEqual(approvals.consume(self.conn, aid, "start_task", "scope:start_task").status, "USED")
        with self.assertRaises(approvals.ApprovalError):                # single use
            approvals.consume(self.conn, aid, "start_task", "scope:start_task")

    def test_refusal_by_phone(self):
        aid, _ = self.approval()
        cid = self.ring()
        self.authenticate(cid)
        ph.on_input(self.conn, self.ctx, cid, "2")
        self.assertEqual(approvals.get(self.conn, aid).status, "REJECTED")
        self.assertEqual(self.buttons(aid), [])

    def test_high_risk_is_approved_by_phone_after_the_pin_again(self):
        aid, _ = self.approval(risk="high", operation="enable_writer")
        cid = self.ring()
        p = self.authenticate(cid)
        self.assertIn("Risk yüksek", " ".join(p.say))
        self.assertIn("Onaylamak için 1", " ".join(p.say))
        p = ph.on_input(self.conn, self.ctx, cid, "1")
        self.assertIn("PIN", " ".join(p.say))
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")   # not before the second PIN
        p = ph.on_input(self.conn, self.ctx, cid, PIN + "#")
        self.assertTrue(p.hangup)
        a = approvals.get(self.conn, aid)
        self.assertEqual((a.status, a.answered_channel), ("APPROVED", "phone"))
        row = self.conn.execute("SELECT details FROM audit_log WHERE type = 'approval_answer'").fetchone()
        self.assertEqual((json.loads(row[0])["risk"], json.loads(row[0])["channel"]), ("high", "phone"))

    def test_high_risk_refusal_by_phone(self):
        aid, _ = self.approval(risk="high", operation="enable_writer")
        cid = self.ring()
        self.authenticate(cid)
        ph.on_input(self.conn, self.ctx, cid, "2")
        self.assertEqual(approvals.get(self.conn, aid).status, "REJECTED")

    def test_high_risk_wrong_confirmation_pin_approves_nothing(self):
        aid, _ = self.approval(risk="high", operation="enable_writer")
        cid = self.ring()
        self.authenticate(cid)
        ph.on_input(self.conn, self.ctx, cid, "1")
        p = ph.on_input(self.conn, self.ctx, cid, "1")                  # "1" again is not the PIN
        self.assertTrue(p.hangup)
        self.assertEqual(ph.call_row(self.conn, cid)["status"], "AUTH_FAILED")
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        (text, _), = self.buttons(aid)                                  # Telegram takes over
        self.assertIn("yüksek riskli onay doğrulanamadı", text)

    def test_wrong_pin_ends_call_falls_back_to_telegram_and_locks_out(self):
        aid, nonce = self.approval()
        cid = self.ring()
        ph.on_answer(self.conn, self.ctx, cid)
        for _ in range(self.ctx.settings.pin_attempts - 1):
            self.assertIn("PIN hatalı", " ".join(ph.on_input(self.conn, self.ctx, cid, "000000").say))
        p = ph.on_input(self.conn, self.ctx, cid, "000000")
        self.assertTrue(p.hangup)
        self.assertEqual(ph.call_row(self.conn, cid)["status"], "AUTH_FAILED")
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        (text, tg_nonce), = self.buttons(aid)                           # the same approval, on Telegram
        self.assertIn("PIN doğrulanamadı", text)
        self.assertIn("kimlik doğrulaması başarısız", "\n".join(self.texts()))
        ph.escalate(self.conn, self.ctx)
        self.assertEqual(len(self.provider.placed), 1)                  # never re-dialled after a PIN failure
        self.assertFalse(approvals.answer(self.conn, aid, nonce, "approve", "telegram:42", "telegram")[0])
        self.assertTrue(approvals.answer(self.conn, aid, tg_nonce, "approve", "telegram:42", "telegram")[0])
        self.ctx.settings.lockout_after = 4                             # 3 failures so far; one more locks
        aid2, _ = self.approval(operation="commit_task")
        cid2 = self.ring()
        ph.on_answer(self.conn, self.ctx, cid2)
        ph.on_input(self.conn, self.ctx, cid2, "111111")
        self.assertIsNotNone(ph.locked_until(self.conn))
        self.assertEqual(ph.call_row(self.conn, cid2)["status"], "AUTH_FAILED")
        self.assertEqual(len(self.buttons(aid2)), 1)
        aid3, _ = self.approval(operation="push")
        self.assertEqual(ph.escalate(self.conn, self.ctx), [])           # locked: no call, straight to Telegram
        self.assertIn("kilitli", self.buttons(aid3)[0][0])
        self.assertIn("kilitli", " ".join(ph.on_inbound(self.conn, self.ctx, OWNER, "x").say))
        p = ph.on_input(self.conn, self.ctx, ph.call_row(self.conn, cid2)["call_id"], PIN)
        self.assertEqual(p.say, [])                                     # an ended call stays ended

    def test_digits_before_pin_or_garbage_never_answer(self):
        aid, _ = self.approval()
        cid = self.ring()
        ph.on_answer(self.conn, self.ctx, cid)
        for junk in ("1", "", "abc", "1;DROP", "#"):
            ph.on_input(self.conn, self.ctx, cid, junk)
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")

    def test_answer_requires_the_call_bound_to_that_approval(self):
        aid, _ = self.approval()
        other, _ = self.approval(operation="commit_task")
        cid = self.ring()
        self.authenticate(cid)
        ok, msg = ph._decide(self.conn, self.ctx, ph.call_row(self.conn, cid), other, "approve")
        self.assertFalse(ok)
        self.assertIn("başka bir onay", msg)
        self.assertEqual(approvals.get(self.conn, other).status, "PENDING")

    def test_unauthenticated_or_ended_call_cannot_answer(self):
        aid, _ = self.approval()
        cid = self.ring()
        ph.on_answer(self.conn, self.ctx, cid)
        self.assertFalse(ph._decide(self.conn, self.ctx, ph.call_row(self.conn, cid), aid, "approve")[0])
        ph.on_input(self.conn, self.ctx, cid, PIN)
        ph.on_status(self.conn, self.ctx, cid, "COMPLETED")             # hung up before deciding
        self.assertFalse(ph._decide(self.conn, self.ctx, ph.call_row(self.conn, cid), aid, "approve")[0])
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertIn("arama yarıda kaldı", self.buttons(aid)[0][0])

    def test_expired_or_already_used_approval(self):
        aid, _ = self.approval()
        cid = self.ring()
        self.conn.execute("UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
                          ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), aid))
        p = self.authenticate(cid)
        self.assertIn("artık beklemiyor", " ".join(p.say))
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertFalse(ph.escalate(self.conn, self.ctx))               # expired: nothing to call about
        aid2, _ = self.approval(operation="commit_task")
        cid2 = self.ring()
        self.authenticate(cid2)
        self.conn.execute("UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
                          ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(), aid2))
        p = ph.on_input(self.conn, self.ctx, cid2, "1")                 # expired while listening
        self.assertIn("süresi dolmuş", " ".join(p.say))
        self.assertEqual(approvals.get(self.conn, aid2).status, "EXPIRED")
        self.assertEqual(self.buttons(aid2), [])                        # nothing left to offer


class CrossChannelTests(Base):
    def first_call_unanswered(self):
        aid, _ = self.approval()
        ph.on_status(self.conn, self.ctx, self.ring(), "NO_ANSWER")
        (_, tg_nonce), = self.buttons(aid)                              # Telegram fallback at once
        return aid, tg_nonce

    def test_telegram_decision_first_stops_the_phone(self):
        aid, tg_nonce = self.first_call_unanswered()
        cid = self.ring()                                               # bounded retry is ringing
        self.assertTrue(approvals.answer(self.conn, aid, tg_nonce, "approve", "telegram:42", "telegram")[0])
        p = self.authenticate(cid)
        self.assertIn("artık beklemiyor", " ".join(p.say))
        self.assertEqual(approvals.get(self.conn, aid).answered_channel, "telegram")

    def test_telegram_decision_while_the_owner_is_listening(self):
        aid, tg_nonce = self.first_call_unanswered()
        cid = self.ring()
        self.authenticate(cid)
        self.assertTrue(approvals.answer(self.conn, aid, tg_nonce, "reject", "telegram:42", "telegram")[0])
        p = ph.on_input(self.conn, self.ctx, cid, "1")
        self.assertIn("zaten sonuçlanmış", " ".join(p.say))
        self.assertEqual(approvals.get(self.conn, aid).status, "REJECTED")

    def test_phone_decision_first_invalidates_the_telegram_buttons(self):
        aid, tg_nonce = self.first_call_unanswered()
        cid = self.ring()
        self.authenticate(cid)
        ph.on_input(self.conn, self.ctx, cid, "2")
        ok, msg = approvals.answer(self.conn, aid, tg_nonce, "approve", "telegram:42", "telegram")
        self.assertFalse(ok)
        self.assertIn("zaten sonuçlanmış", msg)
        self.assertEqual(approvals.get(self.conn, aid).status, "REJECTED")
        tg = TelegramNotifier("t", "1", FakeHttp())                      # the real button path agrees
        upd = {"update_id": 5, "callback_query": {"id": "q", "from": {"id": 42}, "data": f"apr:{aid}:{tg_nonce}:y",
                                                  "message": {"chat": {"id": 1, "type": "private"}}}}
        self.assertIn("zaten sonuçlanmış", tg.process_updates(self.conn, [upd], {42})[0])

    def test_simultaneous_answers_exactly_one_wins(self):
        for _ in range(5):
            aid, tg_nonce = self.first_call_unanswered()
            cid = self.ring()
            self.authenticate(cid)
            results, gate = [], threading.Barrier(2)

            def by_phone():
                c = connect(self.db)
                row = ph.call_row(c, cid)
                gate.wait()
                results.append(ph._decide(c, self.ctx, row, aid, "approve")[0])
                c.close()

            def by_telegram():
                c = connect(self.db)
                gate.wait()
                results.append(approvals.answer(c, aid, tg_nonce, "reject", "telegram:42", "telegram")[0])
                c.close()

            ts = [threading.Thread(target=by_phone), threading.Thread(target=by_telegram)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertEqual(sorted(results), [False, True])
            self.assertIn(approvals.get(self.conn, aid).status, ("APPROVED", "REJECTED"))
            self.conn.execute("UPDATE phone_calls SET status = 'COMPLETED'")

    def test_leave_it_to_telegram(self):
        aid, _ = self.approval()
        cid = self.ring()
        self.authenticate(cid)
        ph.on_input(self.conn, self.ctx, cid, "3")
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertIn("sahibi Telegram", self.buttons(aid)[0][0])
        ph.escalate(self.conn, self.ctx)
        self.assertEqual(len(self.provider.placed), 1)


class EscalationPolicyTests(Base):
    def test_bounded_retries_and_a_single_telegram_offer(self):
        aid, _ = self.approval()
        for _ in range(self.ctx.settings.max_attempts):
            ph.on_status(self.conn, self.ctx, self.ring(), "NO_ANSWER")
        for _ in range(3):
            self.assertEqual(ph.escalate(self.conn, self.ctx), [])
        self.assertEqual(len(self.provider.placed), self.ctx.settings.max_attempts)
        self.assertEqual(len(self.buttons(aid)), 1)
        self.assertEqual(self.events().count("phone_fallback_telegram"), 1)

    def test_retry_spacing_one_call_at_a_time_and_ring_timeout(self):
        self.ctx.settings.retry_after_s = 3600
        a1, _ = self.approval()
        a2, _ = self.approval(operation="commit_task")
        cid = self.ring()
        self.assertEqual(ph.escalate(self.conn, self.ctx), [])           # a call is live: nobody else is dialled
        later = datetime.now(timezone.utc) + timedelta(seconds=self.ctx.settings.ring_timeout_s + 5)
        out = ph.escalate(self.conn, self.ctx, now=later)
        self.assertEqual(ph.call_row(self.conn, cid)["status"], "TIMEOUT")
        self.assertIn("zaman aşımı", self.buttons(a1)[0][0])
        self.assertEqual(len(out), 1)                                     # the second approval's first call
        ph.on_status(self.conn, self.ctx, self.provider.placed[-1][1], "BUSY")
        self.assertEqual(len(self.buttons(a2)), 1)
        self.assertEqual(ph.escalate(self.conn, self.ctx), [])           # spacing holds the retries back

    def test_nothing_is_called_without_provider_or_identity(self):
        self.approval()
        for ctx in (ph.PhoneContext(), ph.PhoneContext(provider=self.provider),
                    ph.PhoneContext(provider=self.provider, identity=ph.Identity(OWNER, None))):
            self.assertFalse(ctx.enabled)
            ph.escalate(self.conn, ctx)
        self.assertEqual(self.provider.placed, [])

    def test_every_risk_is_called_but_not_an_approval_about_to_expire(self):
        a, _ = self.approval(risk="routine")
        self.ring()
        self.conn.execute("UPDATE phone_calls SET status = 'COMPLETED', outcome = 'approve:True'")
        b, _ = self.approval(ttl_s=60)
        self.assertEqual(ph.escalate(self.conn, self.ctx), [])
        self.assertIn("dolmak üzere", self.buttons(b)[0][0])

    def test_provider_failure_goes_to_telegram_and_is_bounded(self):
        self.provider.fail = True
        aid, _ = self.approval()
        out = ph.escalate(self.conn, self.ctx)
        self.assertIn("başarısız", out[0])
        self.assertEqual(self.conn.execute("SELECT status FROM phone_calls").fetchone()[0], "FAILED")
        self.assertIn("arama başlatılamadı", self.buttons(aid)[0][0])
        for _ in range(4):
            ph.escalate(self.conn, self.ctx)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM phone_calls").fetchone()[0],
                         self.ctx.settings.max_attempts)
        self.assertEqual(len(self.buttons(aid)), 1)

    def test_telegram_down_keeps_the_approval_held_until_delivered(self):
        aid, _ = self.approval()
        real_post = self.http.post
        self.http.post = lambda url, data=None: mock.Mock(json=lambda: {"ok": False})   # Telegram refuses
        ph.on_status(self.conn, self.ctx, self.ring(), "NO_ANSWER")
        self.assertIn(aid, ph._deferred(self.conn))
        self.http.post = real_post
        ph.escalate(self.conn, self.ctx)
        self.assertEqual(len(self.buttons(aid)), 1)
        self.assertNotIn(aid, ph._deferred(self.conn))

    def test_decision_call_for_a_blocked_task(self):
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute("INSERT INTO task_runs(task_run_id, project, task_id, contract_sha256, workspace, status, "
                          "stage, writer_profile, reviewer_profile, created_at, updated_at) VALUES "
                          "('t1', 'demo', 'DM-1', 'x', 'w', 'BLOCKED', 'FINAL', 'primary', 'secondary', ?, ?)", (now, now))
        from core.ownership import OwnershipState as O
        from core.state import ProjectState
        ProjectState(project_id="demo", ownership=O.WAITING_APPROVAL).save(self.conn)
        cid = self.ring()
        self.assertEqual(ph.call_row(self.conn, cid)["purpose"], "decision")
        p = self.authenticate(cid)
        self.assertIn("görev DM-1", " ".join(p.say))
        self.assertIn("karar gerekiyor", " ".join(p.say))
        ph.on_input(self.conn, self.ctx, cid, "9")
        self.assertEqual(ph.escalate(self.conn, self.ctx), [])           # heard: not called again


class InboundStatusTests(Base):
    def test_owner_calls_hears_status_and_answers_pending_approvals(self):
        from core.ownership import OwnershipState as O
        from core.state import ProjectState
        ProjectState(project_id="demo", ownership=O.HANDOFF_OFFERED).save(self.conn)
        aid, _ = self.approval()
        high, _ = self.approval(risk="high", operation="enable_writer")
        p = ph.on_inbound(self.conn, self.ctx, "0090 555 111 22 33", "in-1")
        self.assertIn("PIN", " ".join(p.say))
        self.assertNotIn("demo", " ".join(p.say))
        cid = self.conn.execute("SELECT call_id FROM phone_calls").fetchone()[0]
        p = ph.on_input(self.conn, self.ctx, cid, PIN + "#")
        self.assertIn("Durum özeti için 1", " ".join(p.say))
        p = ph.on_input(self.conn, self.ctx, cid, "1")
        self.assertIn("Proje demo", " ".join(p.say))
        self.assertIn("Toplam bekleyen onay 2", " ".join(p.say))
        p = ph.on_input(self.conn, self.ctx, cid, "3")
        self.assertIn("uzaktan görev", " ".join(p.say))
        p = ph.on_input(self.conn, self.ctx, cid, "2")
        self.assertIn("2 bekleyen onay", " ".join(p.say))
        p = ph.on_input(self.conn, self.ctx, cid, "1")                  # approve the first (elevated)
        self.assertIn("Onaylandı", " ".join(p.say))
        self.assertIn("yüksek riskli", " ".join(p.say))                  # second one read next
        p = ph.on_input(self.conn, self.ctx, cid, "1")                  # high risk: the PIN again
        self.assertIn("PIN", " ".join(p.say))
        p = ph.on_input(self.conn, self.ctx, cid, PIN)
        self.assertIn("Onaylandı", " ".join(p.say))
        self.assertIn("Başka bekleyen onay yok", " ".join(p.say))
        self.assertTrue(ph.on_input(self.conn, self.ctx, cid, "9").hangup)
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")
        self.assertEqual(approvals.get(self.conn, high).status, "APPROVED")
        self.assertEqual(self.provider.placed, [])                       # inbound never dials out
        self.assertEqual(ph.escalate(self.conn, self.ctx), [])           # both settled: no outbound call

    def test_inbound_queue_skip_and_refuse(self):
        aid, _ = self.approval()
        ph.on_inbound(self.conn, self.ctx, OWNER, "in-5")
        cid = self.conn.execute("SELECT call_id FROM phone_calls").fetchone()[0]
        ph.on_input(self.conn, self.ctx, cid, PIN)
        ph.on_input(self.conn, self.ctx, cid, "2")
        p = ph.on_input(self.conn, self.ctx, cid, "3")                  # skip
        self.assertIn("Başka bekleyen onay yok", " ".join(p.say))
        ph.on_input(self.conn, self.ctx, cid, "2")
        ph.on_input(self.conn, self.ctx, cid, "2")                      # refuse
        self.assertEqual(approvals.get(self.conn, aid).status, "REJECTED")

    def test_unknown_caller_learns_nothing(self):
        self.approval()
        p = ph.on_inbound(self.conn, self.ctx, "+15550001111", "in-2")
        self.assertTrue(p.hangup)
        self.assertNotIn("demo", " ".join(p.say))
        row = self.conn.execute("SELECT * FROM phone_calls").fetchone()
        self.assertEqual(row["status"], "REJECTED_CALLER")
        self.assertNotIn("15550001111", row["number_masked"])
        self.assertIn("yetkisiz arama", self.texts()[-1])

    def test_spoofed_caller_id_still_needs_the_pin(self):
        aid, _ = self.approval()
        ph.on_inbound(self.conn, self.ctx, OWNER, "in-3")
        cid = self.conn.execute("SELECT call_id FROM phone_calls").fetchone()[0]
        for d in ("2", "1", "123456", "1"):
            ph.on_input(self.conn, self.ctx, cid, d)
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")

    def test_inbound_status_call_cannot_be_used_after_it_ends(self):
        aid, _ = self.approval()
        ph.on_inbound(self.conn, self.ctx, OWNER, "in-4")
        cid = self.conn.execute("SELECT call_id FROM phone_calls").fetchone()[0]
        ph.on_input(self.conn, self.ctx, cid, PIN)
        ph.on_status(self.conn, self.ctx, cid, "COMPLETED")
        self.assertEqual(ph.on_input(self.conn, self.ctx, cid, "2").say, [])
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")


class IdentityTests(unittest.TestCase):
    def test_pin_hash_and_number_rules(self):
        h = ph.hash_pin(PIN)
        self.assertNotIn(PIN, h)
        self.assertTrue(ph.check_pin(PIN, h))
        self.assertFalse(ph.check_pin("482917", h))
        self.assertFalse(ph.check_pin("", h))
        self.assertFalse(ph.check_pin(PIN, None))
        self.assertNotEqual(ph.hash_pin(PIN), h)                       # salted
        for bad in ("1234", "abcdef", "12345678901"):
            with self.assertRaises(ph.PhoneError):
                ph.hash_pin(bad)
        self.assertEqual(ph.normalize_number("0090 555-111 22 33"), OWNER)
        with self.assertRaises(ph.PhoneError):
            ph.normalize_number("5551112233")
        self.assertEqual(ph.mask(OWNER), "+90…33")

    def test_default_settings_never_call(self):
        self.assertIsNone(ph.PhoneSettings().provider)
        self.assertIsNone(ph.load_settings().provider)                  # the shipped config/phone.json
        self.assertFalse(ph.context().enabled)
        self.assertFalse(ph.phone_first_active())


if __name__ == "__main__":
    unittest.main()
