"""Jarvis in Google Meet (core/meet.py, meet/worker.py): the link on Telegram, the lane that follows the worker, the
report. The worker process, the voice and Claude are replaced; the browser part is rehearsed against a page by hand."""
from __future__ import annotations
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests"), str(ROOT / "meet")]

import numpy as np  # noqa: E402
import worker  # noqa: E402
from core import meet, pc  # noqa: E402
from pcmodes import store  # noqa: E402
from test_chat import ChatBase  # noqa: E402

URL = "https://meet.google.com/abc-defg-hij"
REPORT = {"summary": "Fiyat konuşuldu.", "saved": [{"time": "14:05", "text": "Fiyat cuma belli olacak."}],
          "decisions": ["Fiyat cuma netleşecek."], "todo": [{"who": "Mehmet", "what": "rakiplere bakacak"},
                                                       {"who": None, "what": "tasarım hazırlanacak"}], "unclear": []}


class MeetTests(ChatBase):
    def setUp(self):
        super().setUp()
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home, self.alive, self.started = Path(home.name), True, []
        self.ctx.research = mock.Mock()
        self.ctx.research.meeting.return_value = REPORT
        for p in (mock.patch.object(meet, "settings", lambda: {"home": str(self.home), "name": "Jarvis"}),
                  mock.patch.object(meet, "_voices", lambda f: None),
                  mock.patch.object(meet, "_start", lambda f: self.started.append(f) or 4242),
                  mock.patch.object(meet, "owner_alive", lambda *a: self.alive)):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(meet.in_call.clear)

    def look(self):
        return meet.work_one(self.conn, self.ctx)

    def happened(self, *events):
        [folder] = self.started
        with open(folder / "events.jsonl", "a", encoding="utf-8") as f:
            for i, (kind, value) in enumerate(events):
                f.write(json.dumps({"at": f"2026-12-23T11:0{i}:00+00:00", "kind": kind, "value": value}) + "\n")

    def join(self):
        self.msg(URL)
        self.look()
        self.happened(("ready", ""), ("asking", ""), ("inside", ""))
        self.look()

    def test_a_bare_link_is_enough_and_needs_no_claude(self):
        self.ctx.interpret = mock.Mock(side_effect=AssertionError("Claude was asked"))
        self.msg(URL + "?authuser=2&hs=122")
        self.assertIn("Geliyorum", self.texts()[-1])
        self.look()
        self.assertEqual(json.loads((self.started[0] / "job.json").read_text(encoding="utf-8")), {"url": URL, "name": "Jarvis"})

    def test_the_whole_meeting_ends_in_a_report(self):
        self.join()
        self.assertIn("Kapıdayım", self.texts()[-2])
        self.assertIn("İçerideyim", self.texts()[-1])
        n = len(self.texts())
        for _ in range(5):
            self.look()                                             # hours may pass: nothing ends it, nothing is repeated
        self.assertEqual(len(self.texts()), n)
        self.happened(("text", "Fiyatı cuma netleştirelim."), ("text", "Jarvis, burayı kaydet."), ("mark", ""),
                      ("end", "over"), ("closed", ""))
        while self.look():
            pass
        told = self.texts()[-1]
        for part in ("Fiyat konuşuldu.", "14:05 — Fiyat cuma belli olacak.", "Mehmet: rakiplere bakacak", "• tasarım hazırlanacak"):
            self.assertIn(part, told)
        notes = self.ctx.research.meeting.call_args.args[1]
        self.assertEqual((len(notes["transcript"]), len(notes["marks"])), (2, 1))
        self.assertIsNone(meet.records(self.conn)["now"])
        self.assertIn("Fiyat konuşuldu.", meet.records(self.conn)["last_reports"][0]["report"])
        sent = self.say("Toplantıda ne konuşmuştuk?")
        self.assertIn("Fiyat konuşuldu.", json.dumps(sent["payload"]["records"]["meeting"], ensure_ascii=False))

    def test_a_sentence_with_or_after_the_link(self):
        self.say(f"Jarvis bu toplantıya sen de gel {URL}", "meeting", reply="", meeting_action="join")
        self.assertIn("Geliyorum", self.texts()[-1])
        self.say("toplantıdan çıkabilirsin", "meeting", reply="", meeting_action="leave")
        self.assertIn("Çıkıyorum", self.texts()[-1])
        self.assertTrue(list(self.home.glob("meetings/*/stop")))

    def test_the_link_was_sent_just_before(self):
        self.say(f"yarın 3'te toplantım var {URL}", reply="Başlayınca linki at Patron.")
        self.assertIsNone(meet.records(self.conn)["now"])               # Claude said talk: nothing is joined
        self.say("şimdi gir", "meeting", reply="", meeting_action="join")
        self.assertIsNotNone(meet.records(self.conn)["now"])

    def test_no_link_and_no_meeting(self):
        self.say("toplantıya gel", "meeting", reply="", meeting_action="join")
        self.assertIn("linkini atman", self.texts()[-1])
        self.say("çık", "meeting", reply="", meeting_action="leave")
        self.assertIn("toplantıda değilim", self.texts()[-1])

    def test_one_meeting_at_a_time(self):
        self.join()
        self.msg(URL)
        self.assertIn("zaten", self.texts()[-1])
        self.msg("meet.google.com/xyz-abcd-efg")
        self.assertIn("başka bir toplantıdayım", self.texts()[-1])
        self.assertEqual(len(self.started), 1)

    def test_a_refusal_is_told_and_not_repeated(self):
        self.msg(URL)
        self.look()
        self.happened(("asking", ""), ("end", "refused: You can't join this video call"), ("closed", ""))
        self.look()
        self.assertIn("You can&#x27;t join this video call", self.texts()[-1].replace("'", "&#x27;"))
        self.look()
        self.assertEqual(len(self.started), 1)
        self.assertIsNone(meet.records(self.conn)["now"])

    def test_a_worker_that_dies_leaves_its_notes(self):
        self.join()
        self.happened(("text", "Bir şey konuşuldu."))
        self.alive = False
        while self.look():
            pass
        self.assertIn("beklenmedik", self.texts()[-1])

    def test_the_report_waits_for_claude(self):
        self.join()
        self.happened(("text", "Bir şey konuşuldu."), ("end", "over"), ("closed", ""))
        self.ctx.research.meeting.side_effect = RuntimeError("limit")
        while self.look():
            pass
        self.look()
        self.assertEqual(self.ctx.research.meeting.call_count, 1)        # not again before its time
        self.assertIn("notlar duruyor", self.texts()[-1])
        self.ctx.research.meeting.side_effect = None
        m = meet._get(self.conn, "meeting")
        meet._put(self.conn, "meeting", {**m, "next_try": None})
        self.look()
        self.assertIn("Fiyat konuşuldu.", self.texts()[-1])

    def test_the_power_modes_leave_the_meeting_window_alone(self):
        self.assertNotIn("chrome.exe", store.config().get("never_touch", []))
        self.join()
        self.assertIn("chrome.exe", store.config()["never_touch"])

    def test_a_long_report_becomes_several_messages(self):
        parts = meet._parts(["a" * 2500, "b" * 2500, "c" * 7000])
        self.assertTrue(all(sum(len(x) + 1 for x in p) <= 3100 for p in parts))
        self.assertEqual(sum(x.count("c") for p in parts for x in p), 7000)


class WorkerTests(unittest.TestCase):
    def test_what_is_said_to_jarvis(self):
        for text, want in (("Jarvis, burayı kaydet.", "mark"), ("Carvis burayı kaydeder misin?", "mark"),
                           ("Tamam. JARVİS, BUNU KAYDET", "mark"), ("Jarvis bunu not al", "mark"), ("Jarvis, çık.", "leave"),
                           ("Jarvis artık çıkabilirsin", "leave"), ("Bunu kaydet", None), ("Jarvis iyi çalışıyor", None),
                           ("Jarvis'in yeni sürümü çıktı", None), ("Servis çıkışı saat beşte", None)):
            self.assertEqual(worker.command(text), want, text)

    def test_pieces_end_at_pauses(self):
        p, loud, quiet = worker.Pieces(), np.full(4096, 0.1, np.float32), np.zeros(4096, np.float32)
        self.assertTrue(all(p.add(quiet) is None for _ in range(50)))
        got = [p.add(x) for x in [loud] * 10 + [quiet] * 3]
        self.assertEqual([g is not None for g in got], [False] * 12 + [True])
        self.assertTrue(any(p.add(loud) is not None for _ in range(110)))      # endless speech is cut too

    def test_only_a_link(self):
        for text, want in ((URL, True), (f" {URL}?authuser=1 ", True), ("meet.google.com/abc-defg-hij", True),
                           (f"yarın 3'te {URL}", False), ("https://example.com/abc-defg-hij", False), ("merhaba", False)):
            self.assertEqual(meet.only_link(text), want, text)


if __name__ == "__main__":
    unittest.main()
