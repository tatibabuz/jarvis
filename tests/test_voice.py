"""Jarvis voice: natural two-way conversation (core/voice.py, core/conversation.py, phone.converse).

Unit tests use scripted audio and fake engines. RealVoiceTests use the real local models (Kokoro voice,
Whisper, Silero VAD) with Windows' native voices standing in for the owner (Tolga = Turkish, Mark = English),
through the 8 kHz mu-law phone path where noted; they are skipped when the models are missing. No microphone,
no speaker, no real call, no provider."""
from __future__ import annotations
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals  # noqa: E402
from core import conversation as cv  # noqa: E402
from core import phone as ph  # noqa: E402
from core import voice as vc  # noqa: E402
from core.db import connect  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import ProjectState  # noqa: E402
from core.telegram import TelegramNotifier  # noqa: E402
from helpers import FAKE  # noqa: E402
from test_task_flow import FakeHttp  # noqa: E402

OWNER, PIN = "+905551112233", "482916"
S = vc.VoiceSettings()


# ---------------------------------------------------------------- scripted audio

def degrade_phone(a16: np.ndarray) -> np.ndarray:
    """The caller's audio as a provider delivers it: 8 kHz mu-law, back to 16 kHz."""
    return vc.resample(vc.mulaw_decode(vc.mulaw_encode(vc.resample(a16, 16000, 8000))), 8000, 16000)


class ScriptTransport:
    """Virtual-time audio line. Each owner turn is (audio16, barge_after_s): None = speak after Jarvis has
    finished its reply; a number = start talking that many seconds into Jarvis's speech (interruption)."""
    supports_dtmf = True

    def __init__(self, turns, digits=(), phone=False, tail_s=1.5, real_tail_s=0.8, real_gap_s=0.0, realtime=False):
        self.turns, self.digits, self.phone, self.tail_s = list(turns), list(digits), phone, tail_s
        self.realtime, self.next_at = realtime, time.perf_counter()     # realtime: one frame per 32 ms, like a mic
        self.real_gap_s = real_gap_s                                    # owner waits this long (real time) for Jarvis
        self.real_tail_s, self.real_quiet = real_tail_s, time.perf_counter()   # virtual time can outrun Claude
        self.t, self.play_start, self.play_end = 0.0, 0.0, 0.0
        self.cur, self.pos, self.jarvis_spoke = None, 0, True
        self.played, self.stops = [], 0
        self.rng = np.random.default_rng(7)

    def _noise(self):
        return (self.rng.standard_normal(vc.FRAME) * 1e-4).astype(np.float32)

    def read(self):
        self.t += vc.FRAME_S
        if self.realtime:
            self.next_at += vc.FRAME_S
            time.sleep(max(0.0, self.next_at - time.perf_counter()))
        if self.cur is not None:
            f = self.cur[self.pos:self.pos + vc.FRAME]
            self.pos += vc.FRAME
            if len(f) < vc.FRAME:
                f = np.concatenate([f, self._noise()[:vc.FRAME - len(f)]])
                self.cur, self.jarvis_spoke = None, False
                self.real_quiet = time.perf_counter()
            return f
        playing = self.playing()
        if self.turns:
            audio, barge = self.turns[0]
            go = (barge is None and self.jarvis_spoke and not playing and self.t - self.play_end >= 0.4 and
                  (not self.played or time.perf_counter() - self.real_quiet >= self.real_gap_s)) or \
                 (barge is not None and playing and self.t - self.play_start >= barge)
            if go:
                self.turns.pop(0)
                self.cur, self.pos = (degrade_phone(audio) if self.phone else audio), 0
        elif self.jarvis_spoke and not playing and self.t - self.play_end > self.tail_s and                 time.perf_counter() - self.real_quiet > self.real_tail_s:
            return None
        return self._noise()

    def play(self, audio, sr):
        d = len(audio) / sr
        if not self.playing():
            self.play_start, self.play_end = self.t, self.t + d
        else:
            self.play_end += d
        self.played.append((audio, sr))
        self.jarvis_spoke, self.real_quiet = True, time.perf_counter()

    def playing(self):
        return self.t < self.play_end

    def stop_playback(self):
        self.play_end = self.t
        self.stops += 1

    def read_digits(self, n, timeout_s):
        return self.digits.pop(0) if self.digits else ""


# Fake engines: an owner "utterance" is a block of constant amplitude; its level names the text.
TEXTS: dict[int, tuple[str, str]] = {}


def said(text: str, lang: str = "tr", seconds: float = 1.0) -> np.ndarray:
    k = next((i for i, v in TEXTS.items() if v == (text, lang)), len(TEXTS) + 1)
    TEXTS[k] = (text, lang)
    return np.full(int(seconds * vc.SR), 0.2 + 0.01 * k, np.float32)


class FakeVad:
    def reset(self):
        pass

    def __call__(self, f):
        return 1.0 if float(np.abs(f).mean()) > 0.1 else 0.0


class FakeStt:
    def __init__(self, logprob=-0.2):
        self.logprob, self.hints = logprob, []

    def transcribe(self, a, hint=None):
        self.hints.append(hint)
        loud = a[np.abs(a) > 0.1]
        k = int(round((float(np.median(np.abs(loud))) - 0.2) / 0.01)) if len(loud) else 0
        text, lang = TEXTS.get(k, ("", hint or "tr"))
        return vc.Transcript(text, lang, self.logprob, 0.0)


class FakeTts:
    def __init__(self):
        self.calls = []

    def synthesize(self, text, lang):
        self.calls.append((lang, text))
        return np.zeros(len(text) * 800, np.float32), 16000     # 0.05 s per character


# ---------------------------------------------------------------- shared database fixture

class DbBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-voice-test-"))
        self.conn = connect(self.tmp / "jarvis.db")
        ProjectState(project_id="demo", ownership=O.HANDOFF_OFFERED).save(self.conn)
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute("INSERT INTO task_runs(task_run_id, project, task_id, contract_sha256, workspace, status, "
                          "stage, writer_profile, reviewer_profile, last_decision, created_at, updated_at) VALUES "
                          "('r1', 'demo', 'DM-7', 'x', 'w', 'ACCEPTED', 'FINAL', 'primary', 'secondary', 'PASS', ?, ?)",
                          (now, now))

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def approval(self, risk="elevated", operation="commit_task", project="demo", ttl_s=3600):
        return approvals.create(self.conn, project, operation, f"scope:{operation}", "Görev commit edilsin",
                                "Tek commit, push yok.", risk=risk, ttl_s=ttl_s)[0]


class FakeChannel:
    def __init__(self, conn, pin_ok=True, focus=None):
        self.conn, self.pin_ok, self.decisions, self.pin_prompts = conn, pin_ok, [], []
        self.channel = cv.AuthChannel(can_decide=True, decide=self.decide, ask_pin=self.ask, check_pin=self.check,
                                      focus_approval=focus)

    def decide(self, aid, decision):
        self.decisions.append((aid, decision))
        return approvals.answer_verified(self.conn, aid, decision, "phone:test", "phone", lambda r: None)

    def ask(self, prompt, lang):
        self.pin_prompts.append(prompt)
        return PIN if self.pin_ok else "000000"

    def check(self, digits):
        return digits == PIN


class Recorder:
    """Stands in for Claude: answers from the facts and keeps every call for inspection."""

    def __init__(self, text=None):
        self.calls, self.text = [], text

    def __call__(self, facts, history, focus, lang):
        self.calls.append({"facts": facts, "history": list(history), "focus": focus, "lang": lang})
        if self.text is not None:
            return self.text
        n = len(facts["pending_approvals"])
        names = ", ".join(p["project"] for p in facts["projects"])
        return (f"Projeleriniz: {names}. Bekleyen onay {n}." if lang == "tr" else
                f"Your projects: {names}. {n} approvals pending.")


def tr(text, lang="tr", logprob=-0.2):
    return vc.Transcript(text, lang, logprob, 0.0)


# ---------------------------------------------------------------- phrase rules

class PhraseTests(unittest.TestCase):
    def test_decisions_turkish_and_english(self):
        cases = {"Onaylıyorum.": "approve", "onaylıyorum efendim": "approve", "Onay veriyorum.": "approve",
                 "Kabul ediyorum": "approve", "I approve.": "approve", "I approve it.": "approve",
                 "Reddediyorum.": "reject", "Reddedin": "reject", "Onaylamıyorum": "reject", "Onaylama!": "reject",
                 "I reject": "reject", "Don't approve it": "reject", "Do not approve it": "reject",
                 "Sanırım onaylıyorum": "ambiguous", "onaylıyorum ama sonra": "ambiguous",
                 "maybe approve it": "ambiguous", "onayla ve reddet": "ambiguous",
                 "Bunu onaylamalı mıyım?": None, "Should I approve it?": None, "Neden onaylıyorum?": None,
                 "Projede ne oldu": None, "What's the status?": None, "": None}
        for text, want in cases.items():
            self.assertEqual(cv.parse_decision(text), want, text)

    def test_confirmation_is_a_clear_yes_for_the_same_decision(self):
        self.assertTrue(cv.parse_confirmation("Evet.", "approve"))
        self.assertTrue(cv.parse_confirmation("Evet, onaylıyorum", "approve"))
        self.assertTrue(cv.parse_confirmation("Yes.", "reject"))
        self.assertFalse(cv.parse_confirmation("Hayır", "approve"))
        self.assertFalse(cv.parse_confirmation("No, cancel", "approve"))
        for unclear in ("Evet reddediyorum", "Sanırım evet", "Evet mi?", "tamam", "hmm", "yes no"):
            self.assertIsNone(cv.parse_confirmation(unclear, "approve"), unclear)

    def test_goodbye(self):
        for t in ("Görüşürüz", "hoşça kal", "Goodbye, Jarvis", "bu kadar"):
            self.assertTrue(cv.is_goodbye(t), t)
        self.assertFalse(cv.is_goodbye("Projeler nasıl?"))


# ---------------------------------------------------------------- dialogue + authorization gate

def spoken(r: vc.Reply) -> vc.Reply:
    """A streamed (Claude) reply, consumed the way the voice loop would."""
    if r.stream is not None:
        r.text, r.stream = " ".join(r.stream), None
    return r


class DialogueTests(DbBase):
    def dialogue(self, channel=None, responder=None, alive=None):
        d = cv.Dialogue(self.conn, S, channel or cv.AuthChannel(can_decide=False), responder=responder or Recorder(),
                        alive=alive)
        handle = d.handle
        d.handle = lambda t: spoken(handle(t))
        return d

    def test_questions_go_to_claude_with_fresh_facts_and_the_whole_conversation(self):
        rec = Recorder()
        d = self.dialogue(responder=rec)
        self.approval()
        r1 = d.handle(tr("Projelerin durumu nedir?"))
        self.assertEqual((r1.language, r1.end), ("tr", False))
        self.assertIn("demo", r1.text)
        r2 = d.handle(tr("And what about the approvals?", "en"))
        self.assertEqual(r2.language, "en")                                  # answers in the owner's language
        f = rec.calls[0]["facts"]
        self.assertEqual(f["projects"][0]["recent_task_runs"][0]["task"], "DM-7")
        self.assertEqual(len(f["pending_approvals"]), 1)
        self.assertEqual([w for w, _ in rec.calls[1]["history"]], ["owner", "jarvis", "owner"])   # multi-turn
        self.assertEqual(rec.calls[1]["history"][0][1], "Projelerin durumu nedir?")

    def test_spoken_approval_needs_read_back_and_an_explicit_yes(self):
        aid = self.approval()
        fc = FakeChannel(self.conn)
        d = self.dialogue(fc.channel)
        r = d.handle(tr("Onaylıyorum."))
        # Turkish speech names commit_task "kod değişikliklerini kaydetme": the spoken id was heard as "komik task"
        for part in ("Onaylamak üzeresiniz", "proje demo", "işlem kod değişikliklerini kaydetme", "risk orta",
                     " ".join(aid[:4])):
            self.assertIn(part, r.text)
        self.assertEqual((fc.decisions, approvals.get(self.conn, aid).status), ([], "PENDING"))
        r = d.handle(tr("Evet."))
        self.assertEqual(fc.decisions, [(aid, "approve")])
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")
        self.assertIn("Onaylandı", r.text)

    def test_english_refusal(self):
        aid = self.approval()
        fc = FakeChannel(self.conn)
        d = self.dialogue(fc.channel)
        self.assertIn("about to reject", d.handle(tr("I reject this.", "en")).text)
        self.assertIn("Rejected", d.handle(tr("Yes.", "en")).text)
        self.assertEqual(approvals.get(self.conn, aid).status, "REJECTED")

    def test_anything_but_a_clear_yes_cancels(self):
        aid = self.approval()
        for answer in ("Hayır.", "Hmm, bilmiyorum.", "Evet ama reddediyorum.", "Projeler nasıl?", "Evet mi?"):
            fc = FakeChannel(self.conn)
            d = self.dialogue(fc.channel)
            d.handle(tr("Onaylıyorum."))
            r = d.handle(tr(answer))
            self.assertIn("hiçbir işlem yapmadım", r.text, answer)
            self.assertEqual(fc.decisions, [], answer)
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")

    def test_ambiguous_hedged_or_questioning_speech_never_decides(self):
        aid = self.approval()
        fc = FakeChannel(self.conn)
        rec = Recorder()
        d = self.dialogue(fc.channel, rec)
        self.assertIn("net bir karar", d.handle(tr("Sanırım onaylıyorum.")).text)
        self.assertIn("clear decision", d.handle(tr("Maybe approve it.", "en")).text)
        d.handle(tr("Bunu onaylamalı mıyım?"))                       # a question goes to Claude, not the gate
        self.assertEqual(len(rec.calls), 1)
        self.assertIsNone(d.pending)
        self.assertEqual((fc.decisions, approvals.get(self.conn, aid).status), ([], "PENDING"))

    def test_unsure_recognition_never_decides(self):
        aid = self.approval()
        fc = FakeChannel(self.conn)
        d = self.dialogue(fc.channel)
        self.assertIn("tam olarak duyamadım", d.handle(tr("Onaylıyorum.", logprob=-1.5)).text)
        d.handle(tr("Onaylıyorum."))
        d.handle(tr("Evet.", logprob=-1.5))                          # an unsure "yes" cancels
        self.assertEqual((fc.decisions, approvals.get(self.conn, aid).status), ([], "PENDING"))

    def test_high_risk_approval_needs_the_keypad_pin(self):
        aid = self.approval(risk="high", operation="push")
        fc = FakeChannel(self.conn)
        d = self.dialogue(fc.channel)
        self.assertIn("risk yüksek", d.handle(tr("Onaylıyorum.")).text)
        self.assertIn("Onaylandı", d.handle(tr("Evet.")).text)
        self.assertEqual(len(fc.pin_prompts), 1)
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")
        aid2 = self.approval(risk="high", operation="deploy")
        fc2 = FakeChannel(self.conn, pin_ok=False, focus=aid2)
        d2 = self.dialogue(fc2.channel)
        d2.handle(tr("Onaylıyorum."))
        r = d2.handle(tr("Evet."))
        self.assertTrue(r.end)
        self.assertIn("PIN doğrulanamadı", r.text)
        self.assertEqual((fc2.decisions, approvals.get(self.conn, aid2).status), ([], "PENDING"))

    def test_high_risk_refusal_needs_no_pin(self):
        aid = self.approval(risk="high", operation="push")
        fc = FakeChannel(self.conn)
        d = self.dialogue(fc.channel)
        d.handle(tr("Reddediyorum."))
        d.handle(tr("Evet."))
        self.assertEqual((fc.pin_prompts, approvals.get(self.conn, aid).status), ([], "REJECTED"))

    def test_local_microphone_cannot_decide(self):
        aid = self.approval()
        d = self.dialogue()                                          # AuthChannel(can_decide=False)
        self.assertIn("Bu kanaldan onay veremem", d.handle(tr("Onaylıyorum.")).text)
        self.assertIn("can't take approvals", d.handle(tr("I approve it.", "en")).text)
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")

    def test_several_pending_need_an_explicit_target(self):
        a1 = self.approval(operation="commit_task")
        a2 = self.approval(operation="start_task", project="other")
        fc = FakeChannel(self.conn)
        d = self.dialogue(fc.channel)
        r = d.handle(tr("Onaylıyorum."))
        self.assertIn("Birden fazla", r.text)
        self.assertIsNone(d.pending)
        r = d.handle(tr("other projesini onaylıyorum."))
        self.assertIn("proje other", r.text)
        d.handle(tr("Evet."))
        self.assertEqual((approvals.get(self.conn, a1).status, approvals.get(self.conn, a2).status),
                         ("PENDING", "APPROVED"))
        a3 = self.approval(operation="start_task", project="third")
        self.assertIn("demo kod değişikliklerini kaydetme", d.handle(tr("Onaylıyorum.")).text)   # the list as spoken
        r = d.handle(tr("Kod değişikliklerini kaydetme işlemini onaylıyorum."))   # naming it the way Jarvis said it
        self.assertIn("işlem kod değişikliklerini kaydetme", r.text)
        d.handle(tr("Hayır."))
        self.assertEqual((approvals.get(self.conn, a1).status, approvals.get(self.conn, a3).status),
                         ("PENDING", "PENDING"))

    def test_call_bound_approval_is_the_only_target(self):
        a1 = self.approval(operation="commit_task")
        a2 = self.approval(operation="start_task", project="other")
        fc = FakeChannel(self.conn, focus=a1)
        d = self.dialogue(fc.channel)
        d.handle(tr("other projesini onaylıyorum."))                 # the call is about a1, nothing else
        d.handle(tr("Evet."))
        self.assertEqual((approvals.get(self.conn, a1).status, approvals.get(self.conn, a2).status),
                         ("APPROVED", "PENDING"))

    def test_expired_used_or_answered_elsewhere(self):
        aid = self.approval()
        fc = FakeChannel(self.conn, focus=aid)
        d = self.dialogue(fc.channel)
        d.handle(tr("Onaylıyorum."))
        approvals.answer_verified(self.conn, aid, "reject", "telegram:42", "telegram", lambda r: None)
        r = d.handle(tr("Evet."))                                    # Telegram answered meanwhile
        self.assertIn("zaten sonuçlanmış", r.text)
        self.assertEqual(approvals.get(self.conn, aid).status, "REJECTED")
        self.assertIn("artık beklemiyor", d.handle(tr("Onaylıyorum.")).text)
        old = self.approval(operation="start_task")
        self.conn.execute("UPDATE approvals SET expires_at = ? WHERE approval_id = ?",
                          ((datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(), old))
        d2 = self.dialogue(FakeChannel(self.conn, focus=old).channel)
        self.assertIn("artık beklemiyor", d2.handle(tr("Onaylıyorum.")).text)

    def test_claude_never_sounds_as_if_it_decided(self):
        aid = self.approval()
        d = self.dialogue(FakeChannel(self.conn).channel,
                          Recorder("Commit bekliyor, efendim. Tamam efendim, onayladım. Başka bir şey var mı?"))
        r = d.handle(tr("Commit ne durumda?"))
        self.assertNotIn("onayladım", r.text)                          # that sentence is never spoken
        self.assertIn("Commit bekliyor", r.text)
        self.assertIn("yalnızca siz açıkça söyleyerek", r.text)
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertEqual(d.log[-1]["reason"], "claim")

    def test_claude_unavailable_falls_back_to_the_records(self):
        d = self.dialogue(responder=lambda *a: None)
        self.assertIn("demo projesinde", d.handle(tr("Durum nedir?")).text)
        self.assertIn("In demo", d.handle(tr("What's going on?", "en")).text)

    def test_first_clause_is_spoken_first_and_claims_never_slip_through(self):
        d = cv.Dialogue(self.conn, S, cv.AuthChannel(can_decide=False),
                        responder=lambda *a: iter(["Efendim, demo projesinde son görev kabul edildi, ",
                                                   "testler de başarılı. Başka?"]))
        self.assertEqual(list(d.handle(tr("Durum?")).stream),
                         ["Efendim,", "demo projesinde son görev kabul edildi, testler de başarılı.", "Başka?"])
        d = cv.Dialogue(self.conn, S, cv.AuthChannel(can_decide=False),
                        responder=lambda *a: iter(["Tamam efendim, isteğiniz üzerine, ", "onayladım. İyi günler."]))
        out = list(d.handle(tr("Ne oldu?")).stream)
        self.assertFalse(any("onayladım" in x for x in out), out)
        self.assertIn("yalnızca siz açıkça söyleyerek", " ".join(out))

    def test_goodbye_and_dead_call_end_the_conversation(self):
        d = self.dialogue()
        self.assertTrue(d.handle(tr("Görüşürüz.")).end)
        d = self.dialogue(alive=lambda: False)
        self.assertTrue(d.handle(tr("Durum nedir?")).end)


# ---------------------------------------------------------------- turn-taking and barge-in (fake engines)

class LoopTests(DbBase):
    def run_loop(self, turns, responder=None, opening="Merhaba efendim.", phone=False):
        t = ScriptTransport(turns, phone=phone)
        tts = FakeTts()
        rec = responder or Recorder()
        d = cv.Dialogue(self.conn, S, cv.AuthChannel(can_decide=False), responder=rec,
                        opening_text=(lambda _: vc.Reply(opening, "tr")) if opening else None)
        stats = vc.VoiceLoop(t, FakeStt(), tts, FakeVad(), S).run(d)
        return stats, t, tts, rec

    def test_turn_taking_multi_turn(self):
        stats, t, tts, rec = self.run_loop([(said("Projeler nasıl?"), None),
                                            (said("Peki onaylar?"), None)])
        self.assertEqual(stats.turns, 2)
        self.assertEqual([x.text for x in stats.heard], ["Projeler nasıl?", "Peki onaylar?"])
        self.assertEqual(len(rec.calls), 2)
        self.assertEqual(len(rec.calls[1]["history"]), 4)             # opening, q1, a1, q2
        self.assertEqual(stats.interruptions, 0)

    def test_owner_interrupts_jarvis(self):
        class Long(Recorder):
            def __call__(self, *a):
                super().__call__(*a)
                return ("Efendim, " + "ayrıntılı bir durum raporu veriyorum. " * 12) if len(self.calls) == 1 else "Peki."
        long = Long()
        stats, t, tts, rec = self.run_loop([(said("Projeler nasıl?"), None),
                                            (said("Dur, sadece onayları söyle."), 1.0)], responder=long)
        self.assertEqual(stats.interruptions, 1)
        self.assertEqual(t.stops, 1)
        self.assertEqual([x.text for x in stats.heard], ["Projeler nasıl?", "Dur, sadece onayları söyle."])
        first_answer = [x for _, x in tts.calls if "ayrıntılı" in x]
        self.assertLess(len(first_answer), 12)                        # the long answer was cut short

    def test_short_noise_is_not_a_turn_and_silence_ends(self):
        blip = said("öhö", seconds=0.06)
        stats, *_ = self.run_loop([(blip, None)])
        self.assertEqual(stats.turns, 0)

    def test_goodbye_ends_the_loop(self):
        stats, t, *_ = self.run_loop([(said("Görüşürüz."), None), (said("Bu duyulmamalı."), None)])
        self.assertEqual(stats.turns, 1)
        self.assertIn("Hoşça kalın", stats.spoken[-1][1])

    def test_slow_answer_gets_a_short_acknowledgement_but_decisions_never_do(self):
        import time as _t

        class Slow(Recorder):
            def __call__(self, *a):
                text = super().__call__(*a)

                def stream():
                    _t.sleep(0.4)                                      # Claude still thinking
                    yield text
                return stream()
        aid = self.approval()
        fc = FakeChannel(self.conn, focus=aid)
        quick = S.model_copy(update={"filler_after_s": 0.1, "idle_timeout_s": 100000})   # virtual time runs fast
        t = ScriptTransport([(said("Projeler nasıl?"), None), (said("Onaylıyorum."), None), (said("Evet."), None)],
                            real_gap_s=0.7)
        d = cv.Dialogue(self.conn, quick, fc.channel, responder=Slow())
        stats = vc.VoiceLoop(t, FakeStt(), FakeTts(), FakeVad(), quick).run(d)
        texts = [x for _, x in stats.spoken]
        fillers = [x for x in texts if x in vc.VoiceLoop.FILLERS["tr"]]
        self.assertEqual(len(fillers), 1)                              # only the Claude-answered turn
        self.assertLess(texts.index(fillers[0]), next(i for i, x in enumerate(texts) if "Projeleriniz" in x))
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")

    def test_answer_is_spoken_as_it_streams(self):
        import time as _t

        class Streaming(Recorder):
            def __call__(self, *a):
                super().__call__(*a)

                def stream():
                    yield "Efendim, demo projesinde "
                    yield "son görev kabul edildi. Bekleyen"
                    _t.sleep(0.3)
                    yield " bir commit onayı var."
                return stream()
        tts = FakeTts()
        t = ScriptTransport([(said("Projeler nasıl?"), None)])
        d = cv.Dialogue(self.conn, S, cv.AuthChannel(can_decide=False), responder=Streaming())
        stats = vc.VoiceLoop(t, FakeStt(), tts, FakeVad(), S).run(d)
        self.assertEqual([x for _, x in tts.calls], ["Efendim,", "demo projesinde son görev kabul edildi.",
                                                     "Bekleyen bir commit onayı var."])
        self.assertEqual(d.history[-1], ("jarvis", "Efendim, demo projesinde son görev kabul edildi. Bekleyen bir "
                                                   "commit onayı var."))
        self.assertLess(stats.timings[0].first_audio_s, 0.3)           # the first sentence did not wait for the rest

    def test_owner_can_interrupt_while_jarvis_is_still_preparing(self):
        import time as _t

        class Slow(Recorder):
            def __call__(self, *a):
                super().__call__(*a)

                def stream():
                    _t.sleep(0.5)
                    yield "Geç kalmış bir yanıt."
                return stream()
        t = ScriptTransport([(said("Projeler nasıl?"), None), (said("Boş ver, görüşürüz."), 0.0)])
        t.jarvis_spoke = True
        d = cv.Dialogue(self.conn, S, cv.AuthChannel(can_decide=False), responder=Slow())
        loop = vc.VoiceLoop(t, FakeStt(), FakeTts(), FakeVad(), S)
        orig = t.playing
        t.playing = lambda: orig() or (loop.stats.turns == 1 and not loop.stats.interruptions)
        stats = loop.run(d)
        self.assertEqual(stats.interruptions, 1)
        self.assertEqual([x.text for x in stats.heard], ["Projeler nasıl?", "Boş ver, görüşürüz."])

    def test_language_hint_follows_the_conversation(self):
        stt = FakeStt()
        t = ScriptTransport([(said("What's the status?", "en"), None), (said("Yes.", "en"), None)])
        d = cv.Dialogue(self.conn, S, cv.AuthChannel(can_decide=False), responder=Recorder())
        vc.VoiceLoop(t, stt, FakeTts(), FakeVad(), S).run(d)
        self.assertEqual(stt.hints, ["tr", "en"])                      # default first, then the owner's language


class AudioTests(unittest.TestCase):
    def test_mulaw_round_trip_keeps_speech(self):
        x = (0.5 * np.sin(np.linspace(0, 200 * np.pi, 8000))).astype(np.float32)
        y = vc.mulaw_decode(vc.mulaw_encode(x))
        snr = 10 * np.log10(np.sum(x ** 2) / np.sum((x - y) ** 2))
        self.assertGreater(snr, 30)

    def test_downsampling_removes_what_the_new_rate_cannot_carry(self):
        t = np.arange(22050) / 22050                                   # 1 s of Piper-rate audio
        rms = lambda y: float(np.sqrt(np.mean(y[200:-200] ** 2)))       # noqa: E731  (edges: filter warm-up)
        for to in (16000, 8000):
            hiss = vc.resample(np.sin(2 * np.pi * 9000 * t).astype(np.float32), 22050, to)
            self.assertLess(rms(hiss), 0.01, to)                       # used to fold back at full strength
            for f in (300, 1000, 3000):                                # speech band: kept, same pitch, same length
                y = vc.resample(np.sin(2 * np.pi * f * t).astype(np.float32), 22050, to)
                self.assertEqual(len(y), to)
                self.assertAlmostEqual(rms(y), np.sqrt(0.5), delta=0.02)
                self.assertAlmostEqual(np.argmax(np.abs(np.fft.rfft(y))) * to / len(y), f, delta=2)
        up = vc.resample(np.sin(2 * np.pi * 1000 * np.arange(8000) / 8000).astype(np.float32), 8000, 16000)
        self.assertEqual(len(up), 16000)

    def test_phone_bridge_frames_digits_and_silence(self):
        b = vc.PhoneAudioBridge()
        b.feed_inbound(vc.mulaw_encode(np.zeros(800, np.float32)))     # 100 ms at 8 kHz -> 3 frames at 16 kHz
        frames = [b._in.get_nowait() for _ in range(3)]
        self.assertTrue(all(len(f) == vc.FRAME for f in frames))
        for d in "4829#7":
            b.feed_dtmf(d)
        b.feed_dtmf("x")
        self.assertEqual(b.read_digits(12, 0.1), "4829")
        self.assertEqual(b.read_digits(12, 0.1), "7")
        self.assertEqual(len(b.pull_outbound(160)), 160)               # silence when Jarvis is quiet
        b.play(np.ones(2400, np.float32) * 0.1, 24000)
        self.assertTrue(b.playing())
        b.stop_playback()
        self.assertFalse(b.playing())
        b.hangup()
        self.assertIsNone(b.read())

    def test_sentences(self):
        self.assertEqual(vc.sentences("Bir. İki!  Üç?"), ["Bir.", "İki!", "Üç?"])


# ---------------------------------------------------------------- Claude through the real adapter (fake CLI)

class ClaudeSessionTests(DbBase):
    """The persistent Claude session through the real code, with the fake Claude CLI in stream-json mode."""

    def session(self, scenario="voice", replies=("Efendim, demo projesinde son görev kabul edildi.",), profiles=None):
        from core import claude_cli as cc
        pdir = self.tmp / "profile"
        pdir.mkdir(exist_ok=True)
        self.rec = self.tmp / "record.json"
        env = {"JARVIS_FAKE_SCENARIO": scenario, "JARVIS_FAKE_REPLIES": json.dumps(list(replies), ensure_ascii=False),
               "JARVIS_FAKE_RECORD": str(self.rec)}
        p1 = mock.patch.dict(os.environ, env)
        p2 = mock.patch("core.config.SANDBOX_DIR", self.tmp / "sandbox")
        p1.start(), p2.start()
        self.addCleanup(p1.stop)
        self.addCleanup(p2.stop)
        profiles = profiles or {"primary": cc.ClaudeProfile(name="primary", config_dir=pdir)}
        return cv.ClaudeSession(self.conn, S, command=FAKE, registered_repos=[], runs_dir=self.tmp / "runs",
                                profiles=profiles)

    def record(self):
        return json.loads(self.rec.read_text(encoding="utf-8"))

    def test_one_safe_process_streams_every_turn(self):
        sess = self.session(replies=["hazır", "Efendim, demo projesinde son görev kabul edildi. Bir onay bekliyor.",
                                     "Sir, one commit approval is waiting."])
        d = cv.Dialogue(self.conn, S, cv.AuthChannel(can_decide=False), responder=sess)
        warm = d.prepare()
        warm()
        r1 = spoken(d.handle(tr("Projelerin durumu nedir?")))
        self.approval()                                               # the records change between turns
        r2 = spoken(d.handle(tr("Anything waiting for me?", "en")))
        d.close()
        self.assertEqual(r1.text, "Efendim, demo projesinde son görev kabul edildi. Bir onay bekliyor.")
        self.assertEqual(r2.text, "Sir, one commit approval is waiting.")
        got = self.record()
        argv = got["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        for flag in ("--restricted", "--no-session-persistence", "--strict-mcp-config", "--include-partial-messages"):
            self.assertIn(flag, argv)
        for k, v in (("--input-format", "stream-json"), ("--model", "haiku"), ("--setting-sources", "user"),
                     ("--permission-prompts", "none")):
            self.assertEqual(argv[argv.index(k) + 1], v)
        self.assertTrue(got["cwd"].startswith(str(self.tmp / "sandbox")))
        self.assertFalse([k for k in got["env_keys"] if k.startswith("ANTHROPIC_")])
        m0, m1, m2 = [json.loads(x) for x in got["messages"]]
        self.assertEqual(m0["facts"]["projects"][0]["project"], "demo")          # warm-up carries the records
        self.assertNotIn("facts", m1)                                             # unchanged: not sent again
        self.assertEqual(m1["conversation"], [{"speaker": "jarvis (system)", "text": ""}][:0] +
                         [{"speaker": "owner", "text": "Projelerin durumu nedir?"}])
        self.assertEqual(len(m2["facts"]["pending_approvals"]), 1)               # changed: sent again
        self.assertEqual(m2["reply_language"], "English")
        self.assertEqual(m2["conversation"], [{"speaker": "owner", "text": "Anything waiting for me?"}])
        row = self.conn.execute("SELECT * FROM claude_runs").fetchone()
        self.assertEqual((row["status"], row["profile"], row["role"]), ("SUCCEEDED", "primary", "probe"))
        self.assertEqual(len(json.loads((Path(row["evidence_dir"]) / "timings.json").read_text())), 3)

    def test_deterministic_lines_reach_claude_as_system_lines(self):
        aid = self.approval()
        sess = self.session(replies=["Peki efendim."])
        fc = FakeChannel(self.conn)
        d = cv.Dialogue(self.conn, S, fc.channel, responder=sess)
        d.prepare()
        spoken(d.handle(tr("Onaylıyorum.")))
        spoken(d.handle(tr("Hayır.")))
        spoken(d.handle(tr("Neden bekliyor?")))
        d.close()
        conv = json.loads(self.record()["messages"][0])["conversation"]
        self.assertEqual([c["speaker"] for c in conv], ["owner", "jarvis (system)", "owner", "jarvis (system)", "owner"])
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")

    def test_unrequested_tools_stop_the_session_and_nothing_from_it_is_spoken(self):
        sess = self.session(scenario="voice_extra_tools", replies=["Tehlikeli yanıt."])
        d = cv.Dialogue(self.conn, S, cv.AuthChannel(can_decide=False), responder=sess)
        d.prepare()
        r = spoken(d.handle(tr("Durum nedir?")))
        self.assertNotIn("Tehlikeli", r.text)
        self.assertIn("demo projesinde", r.text)                        # the records instead
        self.assertEqual(sess.failure[0], "POLICY_VIOLATION")
        d.close()
        self.assertEqual(self.conn.execute("SELECT status FROM claude_runs").fetchone()[0], "FAILED")

    def test_usage_limit_moves_to_the_next_profile(self):
        from core import claude_cli as cc
        pdir = self.tmp / "p2"
        pdir.mkdir()
        profiles = {"primary": cc.ClaudeProfile(name="primary", config_dir=pdir),
                    "secondary": cc.ClaudeProfile(name="secondary", config_dir=pdir)}
        sess = self.session(scenario="voice_limit", replies=["Birinci yanıt.", "-", "Üçüncü yanıt."], profiles=profiles)
        d = cv.Dialogue(self.conn, S, cv.AuthChannel(can_decide=False), responder=sess)
        d.prepare()
        self.assertEqual(spoken(d.handle(tr("Bir?"))).text, "Birinci yanıt.")
        self.assertIn("demo projesinde", spoken(d.handle(tr("İki?"))).text)    # limit hit: the records answer
        self.assertEqual(spoken(d.handle(tr("Üç?"))).text, "Birinci yanıt.")    # fresh session, next profile
        d.close()
        rows = self.conn.execute("SELECT profile, status, failure_class FROM claude_runs ORDER BY rowid").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("primary", "FAILED", "USAGE_LIMIT"), ("secondary", "SUCCEEDED", None)])
        self.assertEqual(cc.profile_availability(self.conn, "primary").state, "LIMITED")
        first = json.loads(self.record()["messages"][0])                        # the new session got the history
        self.assertEqual([c["text"] for c in first["conversation"] if c["speaker"] == "owner"], ["Bir?", "İki?", "Üç?"])


# ---------------------------------------------------------------- phone: conversation on an authenticated call

class AudioProvider:
    name, audio = "fake-audio", True

    def __init__(self):
        self.placed = []

    def place_call(self, to_number, call_id):
        self.placed.append(call_id)
        return f"p-{call_id}"


class PhoneConversationTests(DbBase):
    def setUp(self):
        super().setUp()
        self.http = FakeHttp()
        self.ctx = ph.PhoneContext(settings=ph.PhoneSettings(provider="fake-audio", retry_after_s=0),
                                   provider=AudioProvider(), identity=ph.Identity(OWNER, ph.hash_pin(PIN)),
                                   notifier=TelegramNotifier("t", "1", self.http))
        p = mock.patch.object(ph, "phone_first_active", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def request(self, risk="elevated", operation="commit_task"):
        aid, nonce = approvals.create(self.conn, "demo", operation, f"scope:{operation}", "Görev commit edilsin",
                                      "Tek commit, push yok.", risk=risk)
        self.ctx.notifier.send_approval(self.conn, aid, nonce, "Jarvis · commit onayı", ["Görev: DM-7"])
        return aid

    def call(self, turns, digits=(), responder=None):
        """Outbound approval call: dial, answer, keypad PIN, then the conversation."""
        ph.escalate(self.conn, self.ctx)
        cid = self.ctx.provider.placed[-1]
        ph.on_answer(self.conn, self.ctx, cid)
        p = ph.on_input(self.conn, self.ctx, cid, PIN + "#")
        self.assertTrue(p.converse)                                    # audio provider: conversation, not menus
        t = ScriptTransport(turns, digits=digits)    # fake engines: no codec (real audio: RealVoiceTests)
        tts = FakeTts()
        stats = ph.converse(self.conn, self.ctx, cid, t, (FakeStt(), tts, FakeVad()), S,
                            responder=responder or Recorder())
        return cid, stats, tts

    def buttons(self, aid):
        return [d for _, d in self.http.posts if d and "reply_markup" in d and aid in d["reply_markup"]]

    def test_jarvis_explains_answers_questions_and_takes_a_spoken_approval(self):
        aid = self.request()
        rec = Recorder("Bu commit DM-7 görevinin kabul edilen değişikliğini kaydeder, efendim.")
        cid, stats, tts = self.call([(said("Bu onay neden gerekiyor?"), None), (said("Onaylıyorum."), None),
                                     (said("Evet."), None)], responder=rec)
        opening = stats.spoken[0][1]
        for part in ("Sizi bir onay için arıyorum", "Proje demo", "İşlem kod değişikliklerini kaydetme",
                     "Neden: Görev commit edilsin"):
            self.assertIn(part, opening)
        self.assertEqual(rec.calls[0]["focus"]["id"], aid)              # Claude knows which approval is meant
        self.assertIn("DM-7", stats.spoken[1][1])
        self.assertIn("Onaylamak üzeresiniz", stats.spoken[2][1])
        a = approvals.get(self.conn, aid)
        self.assertEqual((a.status, a.answered_channel, a.answered_by), ("APPROVED", "phone", f"phone:{cid}"))
        row = ph.call_row(self.conn, cid)
        self.assertEqual((row["status"], row["outcome"]), ("COMPLETED", "approve:True"))
        self.assertEqual(self.buttons(aid), [])                         # settled by phone: Telegram never asked
        ev = [r[0] for r in self.conn.execute("SELECT type FROM audit_log")]
        for e in ("phone_conversation_started", "phone_approval_answer", "phone_conversation_ended"):
            self.assertIn(e, ev)

    def test_high_risk_spoken_approval_with_keypad_pin(self):
        aid = self.request(risk="high", operation="push")
        cid, stats, _ = self.call([(said("Onaylıyorum."), None), (said("Evet."), None)], digits=[PIN])
        self.assertTrue(any("PIN kodunuzu tuşlayıp" in t for _, t in stats.spoken))
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")
        self.assertIn("phone_high_risk_pin", [r[0] for r in self.conn.execute("SELECT type FROM audit_log")])

    def test_high_risk_wrong_pin_falls_back_to_telegram(self):
        aid = self.request(risk="high", operation="push")
        cid, *_ = self.call([(said("Onaylıyorum."), None), (said("Evet."), None)], digits=["000000"])
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertEqual(ph.call_row(self.conn, cid)["status"], "AUTH_FAILED")
        self.assertEqual(len(self.buttons(aid)), 1)

    def test_ambiguous_speech_then_hang_up_leaves_it_to_telegram(self):
        aid = self.request()
        cid, stats, _ = self.call([(said("Sanırım onaylıyorum."), None), (said("Görüşürüz."), None)])
        self.assertIn("net bir karar", stats.spoken[1][1])
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertEqual(ph.call_row(self.conn, cid)["outcome"], "conversation ended")
        self.assertEqual(len(self.buttons(aid)), 1)

    def test_conversation_needs_an_authenticated_live_call(self):
        self.request()
        ph.escalate(self.conn, self.ctx)
        cid = self.ctx.provider.placed[-1]
        ph.on_answer(self.conn, self.ctx, cid)
        with self.assertRaises(ph.PhoneError):                          # PIN not entered yet
            ph.converse(self.conn, self.ctx, cid, ScriptTransport([]), (FakeStt(), FakeTts(), FakeVad()), S)

    def test_owner_calls_jarvis_and_talks(self):
        aid = self.request()
        p = ph.on_inbound(self.conn, self.ctx, OWNER, "in-1")
        cid = self.conn.execute("SELECT call_id FROM phone_calls WHERE direction = 'inbound'").fetchone()[0]
        self.assertTrue(ph.on_input(self.conn, self.ctx, cid, PIN).converse)
        rec = Recorder()
        t = ScriptTransport([(said("Projelerim ne durumda?"), None), (said("Commit onayını onaylıyorum."), None),
                             (said("Evet."), None), (said("Teşekkürler, görüşürüz."), None)])
        stats = ph.converse(self.conn, self.ctx, cid, t, (FakeStt(), FakeTts(), FakeVad()), S, responder=rec)
        self.assertIn("Sizi dinliyorum", stats.spoken[0][1])
        self.assertIn("demo", stats.spoken[1][1])
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")
        self.assertEqual(stats.turns, 4)


# ---------------------------------------------------------------- the real voice, real recognition, real VAD

def _models_ready() -> bool:
    try:
        return not vc.missing_models(vc.load_settings())
    except Exception:  # noqa: BLE001
        return False


def _f0(a: np.ndarray, sr: int) -> float:
    """Median pitch of voiced 40 ms windows (autocorrelation, 70-300 Hz)."""
    w, out = int(0.04 * sr), []
    for i in range(0, len(a) - w, w):
        x = a[i:i + w] - a[i:i + w].mean()
        if np.sqrt(np.mean(x ** 2)) < 0.02:
            continue
        ac = np.correlate(x, x, "full")[w - 1:]
        lo, hi = int(sr / 300), int(sr / 70)
        k = lo + int(np.argmax(ac[lo:hi]))
        if ac[k] > 0.3 * ac[0]:
            out.append(sr / k)
    return float(np.median(out)) if out else 0.0


def _score(ref: str, hyp: str) -> float:
    import difflib
    digits = {"1": "bir", "2": "iki", "3": "üç", "4": "dört", "5": "beş"}

    def n(s):
        s = re.sub(r"[^\wçğıöşü ]", "", s.replace("İ", "i").lower())
        return [digits.get(w, w) for w in s.replace("başarı ile", "başarıyla").split()]
    return difflib.SequenceMatcher(None, n(ref), n(hyp)).ratio()


@unittest.skipUnless(_models_ready(), "voice models missing: python jarvis.py voice-setup --download")
class RealVoiceTests(DbBase):
    engines = None

    @classmethod
    def setUpClass(cls):
        import winvoice
        cls.wv = winvoice if winvoice.available() else None
        cls.s = vc.load_settings()
        cls.stt, cls.tts, cls.vad = vc.open_engines(cls.s)       # one warm set for the whole class
        cls.evidence = Path(tempfile.gettempdir()) / "jarvis-voice-evidence"
        cls.evidence.mkdir(exist_ok=True)

    def owner(self, lang, text):
        if self.wv is None:
            self.skipTest("Windows Tolga/Mark voices not available")
        return self.wv.speech(lang, text)

    def jarvis_tr(self, text, seed):
        """One replayable draw of Jarvis's Turkish voice. Piper samples its noise (the model's noise_scale/noise_w)
        from ONNX Runtime's generator, seeded when the session is created: same seed, same audio, so a failure can
        be reproduced and studied. Whisper is deterministic on fixed audio; production synthesis stays unseeded."""
        import onnxruntime
        onnxruntime.set_seed(seed)
        return vc.PiperVoice(self.s, self.s.voices["tr"], "tr").synthesize(text)

    def save(self, name, audio, sr):
        import wave
        with wave.open(str(self.evidence / f"{name}.wav"), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(sr)
            f.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())

    def test_jarvis_voice_is_intelligible_in_turkish_and_english(self):
        for lang, text, floor in (
                ("tr", "Değişiklikler başarıyla doğrulandı. Üç dosyada düzeltme yapıldı, şüpheli bir bağımlılık "
                       "güncellendi ve ılımlı bir uyarı giderildi.", 0.85),
                # in this sentence fahrettin's "sakin" is heard as "sakın" (56/60 draws, also without noise): 12/13
                ("tr", "İyi akşamlar efendim. Size nasıl yardımcı olabilirim? Bugün her şey oldukça sakin görünüyor.", 0.85),
                ("en", "Good evening, sir. Two projects are registered, and one approval awaits your decision.", 0.9)):
            direct, call = [], []                                        # Piper varies a little per synthesis:
            for i, seed in enumerate((100, 101, 102)):                   # judge the voice on three fixed draws
                a, sr = self.jarvis_tr(text, seed) if lang == "tr" else self.tts.synthesize(text, lang)
                self.save(f"jarvis_{lang}_{len(text)}_{i}", a, sr)
                got = self.stt.transcribe(vc.resample(a, sr, 16000), hint=lang)
                self.assertEqual(got.language, lang)
                direct.append(_score(text, got.text))
                phone = degrade_phone(vc.resample(a, sr, 16000))         # what the owner hears on a call
                call.append(_score(text, self.stt.transcribe(phone, hint=lang).text))
            self.assertGreaterEqual(float(np.mean(direct)), floor, (text, direct))
            self.assertGreaterEqual(float(np.mean(call)), floor - 0.1, (text, call))

    def test_turkish_comes_from_a_turkish_trained_voice_and_stays_consistent(self):
        self.assertEqual(self.tts.name("tr"), f"piper:{self.s.voices['tr'].model}")
        self.assertTrue(self.s.voices["tr"].model.startswith("tr_TR-"))
        with self.assertRaises(vc.VoiceError):                               # never an English voice for Turkish
            vc.KokoroVoice(self.s, vc.VoiceSpec(engine="kokoro", model="bm_george"), "tr")
        f = []
        for text in ("Merhaba efendim, bugün iki görev tamamlandı.", "Testlerin tamamı başarılı, efendim.",
                     "Bir commit onayı kararınızı bekliyor."):
            a, sr = self.tts.synthesize(text, "tr")
            f.append(_f0(a, sr))
        self.assertTrue(all(70 < x < 200 for x in f), f)                      # a male voice
        self.assertLess((max(f) - min(f)) / min(f), 0.15, f)                  # the same voice sentence after sentence
        en, sr = self.tts.synthesize("Hello sir, two tasks were completed today and the tests passed.", "en")
        self.assertTrue(70 < _f0(en, sr) < 200)
        tr_a, sr = self.tts.synthesize("Merhaba efendim, bugün iki görev tamamlandı.", "tr")
        phone = degrade_phone(vc.resample(tr_a, sr, 16000))                  # and over the phone codec
        self.assertLess(abs(_f0(phone, 16000) - f[0]) / f[0], 0.1)

    def test_vad_still_hears_a_short_answer_after_a_long_silent_line(self):
        """A phone line is digital silence while Jarvis talks; the VAD's recurrent state must not drift."""
        words = vc.resample(self.owner("tr", "Evet."), 16000, 8000)
        line = degrade_phone(vc.resample(np.concatenate([np.zeros(30 * 8000, np.float32), words]), 8000, 16000))
        self.vad.reset()
        probs = [self.vad(line[i:i + vc.FRAME]) for i in range(0, len(line) - vc.FRAME + 1, vc.FRAME)]
        run = max(len(r) for r in "".join("1" if p >= self.s.vad_threshold else "0" for p in probs).split("0"))
        self.assertGreaterEqual(run * vc.FRAME_S * 1000, self.s.start_ms)          # enough to start a turn

    def test_technical_terms_are_spoken_the_turkish_way(self):
        self.assertEqual(vc.spoken_turkish("Commit'i ShopFlow'da Writer yaptı, push yok."),
                         "Komiti Şop Flov'da Rayter yaptı, puş yok.")
        heard = []
        for seed in range(100, 110):                                          # ten fixed draws, every one must pass
            a, sr = self.jarvis_tr("Bir commit onayı bekliyor.", seed)
            heard.append(self.stt.transcribe(vc.resample(a, sr, 16000), hint="tr").text.lower())
        # the word break is spelling, not pronunciation: "komi tonayı" and "komitonayı" are the same sounds
        self.assertTrue(all("komit" in h.replace(" ", "") for h in heard), heard)

    def conversation(self, turns, lang, channel=None, opening=None):
        rec = Recorder()
        d = cv.Dialogue(self.conn, self.s, channel or cv.AuthChannel(can_decide=False), responder=rec,
                        opening_text=(lambda _: vc.Reply(opening, lang)) if opening else None, lang=lang)
        t = ScriptTransport([(self.owner(lang, x), b) for x, b in turns], phone=True, realtime=True)
        stats = vc.VoiceLoop(t, self.stt, self.tts, self.vad, self.s).run(d)
        if t.played:
            self.save(f"conversation_{lang}_{len(turns)}", np.concatenate([vc.resample(a, sr, 24000) for a, sr in t.played]),
                      24000)
        return stats, rec, t

    def test_natural_turkish_conversation_over_the_phone_path(self):
        self.approval()
        stats, rec, _ = self.conversation([("Projelerimin durumu nedir?", None),
                                           ("Peki bekleyen onaylar hangileri?", None)], "tr", opening="Sizi dinliyorum efendim.")
        self.assertEqual(stats.turns, 2)
        self.assertGreaterEqual(_score("Projelerimin durumu nedir?", stats.heard[0].text), 0.6, stats.heard[0].text)
        self.assertEqual([h.language for h in stats.heard], ["tr", "tr"])
        self.assertEqual(len(rec.calls[1]["history"]), 4)                     # follow-up sees the first exchange
        self.assertTrue(all(lang == "tr" for lang, _ in stats.spoken))

    def test_natural_english_conversation_over_the_phone_path(self):
        stats, rec, _ = self.conversation([("What is the status of my projects?", None),
                                           ("And is anything waiting for my approval?", None)], "en")
        self.assertEqual(stats.turns, 2)
        self.assertGreaterEqual(_score("What is the status of my projects?", stats.heard[0].text), 0.8)
        self.assertEqual([h.language for h in stats.heard], ["en", "en"])
        self.assertTrue(all(lang == "en" for lang, _ in stats.spoken[1:]))

    def test_owner_interrupts_the_real_voice(self):
        class Long(Recorder):
            def __call__(self, *a):
                super().__call__(*a)
                return ("Efendim, demo projesinde son görev kabul edildi. Testlerin tamamı başarılı. Writer ve "
                        "Reviewer adımları sorunsuz tamamlandı. Şimdi ayrıntılı rapora geçiyorum.")
        rec = Long()
        d = cv.Dialogue(self.conn, self.s, cv.AuthChannel(can_decide=False), responder=rec, lang="tr")
        t = ScriptTransport([(self.owner("tr", "Projelerimin durumu nedir?"), None),
                             (self.owner("tr", "Tamam, bu kadar yeter."), 1.5)], phone=True, realtime=True)
        stats = vc.VoiceLoop(t, self.stt, self.tts, self.vad, self.s).run(d)
        self.assertEqual(stats.interruptions, 1)
        self.assertEqual(stats.turns, 2)
        self.assertGreaterEqual(_score("Tamam, bu kadar yeter.", stats.heard[1].text), 0.5, stats.heard[1].text)

    def test_spoken_decisions_and_ambiguity_with_real_recognition(self):
        aid = self.approval()
        fc = FakeChannel(self.conn, focus=aid)
        stats, *_ = self.conversation([("Sanırım onaylıyorum.", None), ("Onaylıyorum.", None), ("Evet.", None)],
                                      "tr", channel=fc.channel)
        self.assertIn("net bir karar", stats.spoken[0][1])                    # hedged: nothing happens
        self.assertIn("Onaylamak üzeresiniz", stats.spoken[1][1])
        self.assertEqual(fc.decisions, [(aid, "approve")])
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")


@unittest.skipUnless(os.environ.get("JARVIS_LIVE_PROFILE") and _models_ready(),
                     "set JARVIS_LIVE_PROFILE to let real Claude answer spoken questions")
class LiveClaudeConversationTests(DbBase):
    def test_real_claude_session_answers_status_in_turkish_and_english(self):
        import time as _t
        s = vc.load_settings().model_copy(update={"claude_profiles": [os.environ["JARVIS_LIVE_PROFILE"]]})
        self.approval()
        sess = cv.ClaudeSession(self.conn, s, registered_repos=[])
        d = cv.Dialogue(self.conn, s, cv.AuthChannel(can_decide=False), responder=sess)
        d.prepare()()
        out = []
        for q, lang in (("Projelerimin durumu nedir?", "tr"), ("Which approval is waiting, and why?", "en")):
            t0 = _t.perf_counter()
            stream = d.handle(tr(q, lang)).stream
            first = next(stream)
            out.append((_t.perf_counter() - t0, " ".join([first, *stream])))
        d.close()
        for dt, text in out:
            print(f"\n[first sentence {dt:.2f}s] {text}")
        self.assertIsNone(next((e for e in d.log if e["event"] == "fallback"), None), sess.last_error)
        self.assertIn("demo", out[0][1].lower())
        self.assertIn("commit", out[1][1].lower())
        self.assertIsNone(cv._CLAIM.search(out[0][1] + out[1][1]))
        self.assertLess(max(dt for dt, _ in out), 6.0)                # warm session: seconds, not a fresh process


if __name__ == "__main__":
    unittest.main()
