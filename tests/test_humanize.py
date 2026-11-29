"""Every Telegram message told plain-first (core/telegram.TelegramNotifier._compose, core/humanize.py):
the plain part on top, the original record collapsed below; a failing rewrite sends the message as written."""
from __future__ import annotations
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.db import connect  # noqa: E402
from core.telegram import DETAILS, TelegramNotifier  # noqa: E402


class Http:
    def __init__(self):
        self.posts = []

    def post(self, url, data=None):
        self.posts.append(data)
        return SimpleNamespace(json=lambda: {"ok": True, "result": []})


class ComposeTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.conn = connect(Path(tempfile.mkdtemp(prefix="jarvis-humanize-")) / "j.db")
        self.http = Http()
        self.n = TelegramNotifier("t", "1", self.http)
        self.seen = []

    def text(self):
        return self.http.posts[-1]["text"]

    def test_a_technical_message_is_told_plain_first_with_the_original_collapsed_below(self):
        def humanize(conn, title, lines, approval):
            self.seen.append((title, lines, approval))
            return ["Patron, SHF-048'de iş durdu; sebebi yeni bir karar dosyası gerekmesi."]
        self.n.humanize = humanize
        self.n.send(self.conn, "k1", "Jarvis · görev sonucu", ["Görev: shopflow:SHF-048", "Ayrıntı: WRONG_IDENTITY"])
        body = self.text()
        plain, details = body.split("<b>Ayrıntılar (teknik)</b>")
        self.assertIn("iş durdu; sebebi yeni bir karar dosyası gerekmesi", plain)
        self.assertNotIn("WRONG_IDENTITY", plain)
        self.assertIn("<blockquote expandable>", details)
        self.assertIn("Ayrıntı: WRONG_IDENTITY", details)                     # nothing is lost
        self.assertEqual(self.seen[0][2], False)

    def test_a_failing_or_empty_rewrite_sends_the_message_as_written(self):
        for bad in (lambda *a: None, lambda *a: [], lambda *a: 1 / 0):
            self.n.humanize = bad
            self.n.send(self.conn, f"k-{len(self.http.posts)}", "Jarvis · durum", ["satır bir", "satır iki"])
            self.assertEqual(self.text(), "<b>Jarvis · durum</b>\nsatır bir\nsatır iki")

    def test_a_message_written_plain_first_is_not_rewritten(self):
        self.n.humanize = lambda *a: self.fail("already plain")
        self.n.send(self.conn, "k2", "Jarvis · limit doldu", ["Patron, A hesabı doldu.", "", DETAILS, "run: abc"])
        plain, details = self.text().split("<b>Ayrıntılar (teknik)</b>")
        self.assertEqual(plain.strip(), "<b>Jarvis · limit doldu</b>\nPatron, A hesabı doldu.")
        self.assertIn("run: abc", details)

    def test_an_approval_keeps_its_buttons_and_record_under_the_plain_part(self):
        from core import approvals
        aid, nonce = approvals.create(self.conn, "demo", "start_task", "x:y", reason_tr="r", consequences_tr="c",
                                      risk="elevated", ttl_s=600)
        self.n.humanize = lambda conn, title, lines, approval: ["Onaylarsan başlarım."] if approval else None
        self.n.send_approval(self.conn, aid, nonce, "Jarvis · görev onayı", ["Görev: demo:DM-002"], phone_first=False)
        post = self.http.posts[-1]
        plain, details = post["text"].split("<b>Ayrıntılar (teknik)</b>")
        self.assertIn("Onaylarsan başlarım.", plain)
        for x in ("İşlem: start_task", "Son geçerlilik:", "Görev: demo:DM-002", f"Onay kimliği: <code>{aid}</code>"):
            self.assertIn(x, details)
        self.assertIn(f"apr:{aid}:{nonce}:y", json.loads(post["reply_markup"])["inline_keyboard"][0][0]["callback_data"])

    def test_a_long_record_is_cut_to_fit_telegram(self):
        self.n.humanize = lambda *a: ["Kısaca: çok dosya değişti."]
        self.n.send(self.conn, "k3", "Jarvis · görev sonucu", [f"dosya-{i}.ts" for i in range(2000)])
        self.assertLessEqual(len(self.text()), 4000)
        self.assertTrue(self.text().endswith("…</blockquote>"))


if __name__ == "__main__":
    unittest.main()
