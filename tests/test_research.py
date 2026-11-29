"""Business research report (core/research.py, core/site_probe.py; owner requirement 2026-11-03).

Internet-free: the site checks run on pages served from this computer (allowed only through the tests' own switch),
redirects are simulated, and Claude's two steps are a scripted researcher or tests/fake_claude.py through the real
adapter. The live check (a real business, real search) is the owner's: they name one on Telegram.
"""
from __future__ import annotations
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import claude_cli as cc  # noqa: E402
from core import research  # noqa: E402
from core import site_probe as sp  # noqa: E402
from core.db import connect  # noqa: E402
from core.telegram import DETAILS  # noqa: E402
from helpers import FAKE  # noqa: E402

PAGE = """<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Deneme Kafe | Kadıköy</title><meta name="description" content="Kadıköy'de kahvaltı ve kahve.">
<link rel="icon" href="/favicon.ico"><script src="http://cdn.example.invalid/x.js"></script>
<script type="application/ld+json">{"@context": "https://schema.org", "@type": "CafeOrCoffeeShop"}</script>
</head><body><h1>Deneme Kafe</h1><img src="a.jpg"><img src="b.jpg" alt="Kahvaltı tabağı">
<a href="tel:+902160000000">Ara</a> <a href="https://wa.me/900000000000">WhatsApp</a>
<a href="https://maps.app.goo.gl/abc">Yol tarifi</a> <a href="https://www.instagram.com/denemekafe/">Instagram</a>
<p>Menü</p><p>Online rezervasyon için tıklayın</p><footer>© 2019 Deneme Kafe</footer></body></html>"""


class FactsTests(unittest.TestCase):
    def test_facts_a_visitor_and_google_see(self):
        f = sp.facts(PAGE, "https://denemekafe.example/")
        self.assertEqual(f["title"], "Deneme Kafe | Kadıköy")
        self.assertTrue(f["description"].startswith("Kadıköy'de"))
        self.assertTrue(f["mobile_viewport"])
        self.assertEqual(f["language"], "tr")
        self.assertTrue(f["phone_link"] and f["whatsapp"] and f["map"] and f["favicon"])
        self.assertEqual(f["social"], {"instagram": "https://www.instagram.com/denemekafe/"})
        self.assertEqual(f["words"], {"menu": True, "reservation": True, "order": False})
        self.assertEqual(f["copyright_year"], 2019)
        self.assertEqual(f["structured_data"], ["CafeOrCoffeeShop"])
        self.assertEqual((f["images"], f["images_without_alt"], f["h1_count"]), (2, 1, 1))
        self.assertEqual(f["insecure_resources"], 1)

    def test_an_empty_or_broken_page_gives_plain_facts(self):
        f = sp.facts("<html><body><p>Merhaba", "https://x.example/")
        self.assertIsNone(f["title"])
        self.assertFalse(f["mobile_viewport"])
        self.assertEqual(f["social"], {})


class AddressTests(unittest.TestCase):
    """The address comes from a web search: only public internet addresses are opened."""

    def test_this_computer_and_the_home_network_are_never_opened(self):
        for url in ("http://localhost/", "http://127.0.0.1/", "http://192.168.1.1/", "http://10.0.0.5/admin",
                    "http://[::1]/", "http://169.254.169.254/latest", "file:///C:/Windows/win.ini",
                    "https://kullanici:sifre@93.184.216.34/", "http://93.184.216.34:8080/"):
            with self.subTest(url=url), self.assertRaises(sp.ProbeError):
                sp.public_url(url)

    def test_a_public_address_is_allowed_and_completed(self):
        self.assertEqual(sp.public_url("https://93.184.216.34/menu"), "https://93.184.216.34/menu")
        self.assertEqual(sp.public_url("93.184.216.34"), "https://93.184.216.34")

    def test_a_redirect_to_this_computer_is_refused(self):
        def handler(request):
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
        client = httpx.Client(transport=httpx.MockTransport(handler))
        with self.assertRaises(sp.ProbeError) as e:
            sp.fetch("https://93.184.216.34/", http=client)
        self.assertIn("güvenlik", str(e.exception))

    def test_redirects_are_followed_and_recorded(self):
        def handler(request):
            if request.url.path == "/eski":
                return httpx.Response(301, headers={"location": "/yeni"})
            return httpx.Response(200, html="<title>Yeni</title>")
        client = httpx.Client(transport=httpx.MockTransport(handler))
        f = sp.fetch("https://93.184.216.34/eski", http=client)
        self.assertEqual((f.final_url, f.status, f.redirects), ("https://93.184.216.34/yeni", 200,
                                                                ["https://93.184.216.34/eski"]))


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@unittest.skipUnless(sp.find_browser(), "no Chrome or Edge on this computer")
class BrowserTests(unittest.TestCase):
    """The real headless browser on a page served from this computer (the tests' own switch allows it)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-probe-test-"))
        (self.tmp / "site").mkdir()
        (self.tmp / "site" / "index.html").write_text(PAGE, encoding="utf-8")
        handler = lambda *a, **k: _Quiet(*a, directory=str(self.tmp / "site"), **k)  # noqa: E731
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_screenshots_and_measurements_of_a_site(self):
        before = {p.name for p in Path(tempfile.gettempdir()).glob("jarvis-probe-*")}
        p = sp.probe(self.url, self.tmp / "out", allow_private=True)
        self.assertEqual(p.errors, [])
        self.assertEqual((p.status, p.https), (200, False))
        self.assertEqual(set(p.screenshots), {"telefon", "bilgisayar", "telefon-uzun"})
        for name in p.screenshots.values():
            self.assertGreater((self.tmp / "out" / name).stat().st_size, 1000)
        self.assertIsNotNone(p.load_s)
        self.assertTrue(p.facts["phone_link"])
        # the browser's empty profile is gone afterwards
        after = {p.name for p in Path(tempfile.gettempdir()).glob("jarvis-probe-*")}
        self.assertEqual(after - before, set())

    def test_without_the_switch_this_computer_is_not_opened(self):
        p = sp.probe(self.url, self.tmp / "out")
        self.assertIsNone(p.status)
        self.assertEqual(p.screenshots, {})
        self.assertTrue(p.errors)


# ---------------------------------------------------------------- the flow

FOUND = {"outcome": "found", "business": {"name": "Deneme Kafe", "place": "Kadıköy, İstanbul",
                                          "category": "kafe", "maps_rating": 4.6, "review_count": 2300,
                                          "maps_url": "https://maps.example/denemekafe"},
         "website": "https://denemekafe.example/",
         "channels": [{"kind": "instagram", "url": "https://instagram.com/denemekafe", "note": "aktif"}],
         "candidates": [], "question": None,
         "competitors": [{"name": "Rakip Kafe", "website": "https://rakip.example/", "note": "rezervasyon var"}],
         "notes": ["Instagram'da haftada üç paylaşım var."], "sources": ["https://maps.example/denemekafe"]}
REVIEW = {"headline": "sitesi var, ama telefonda zayıf",
          "summary": "Site bilgisayarda düzgün; telefonda menü açılmıyor.",
          "problems": [{"text": "rezervasyon yok", "importance": "medium"},
                       {"text": "telefonda menü açılmıyor", "importance": "high"}],
          "offers": [{"what": "telefona uygun yeni ana sayfa", "size": "small", "why": "müşteriler telefondan geliyor"},
                     {"what": "online rezervasyon", "size": "medium", "why": "rakipte var"}],
          "competitors_line": "Yakındaki rakibin sitesinde rezervasyon var.", "site_idea": None}


class FakeNotifier:
    def __init__(self):
        self.sent, self.photos = [], []

    def send(self, conn, key, title, lines):
        if key not in [k for k, _, _ in self.sent]:
            self.sent.append((key, title, lines))
        return True

    def send_photos(self, conn, key, photos):
        self.photos.append((key, [(Path(p).name, c) for p, c in photos]))
        return True


class FakeResearcher:
    account = "A hesabı"

    def __init__(self, found=FOUND, review=REVIEW):
        self.found, self.review_out = found, review
        self.calls = []
        self.fail: dict[str, Exception] = {}

    def find(self, conn, subject):
        self.calls.append(("find", subject))
        if "find" in self.fail:
            raise self.fail.pop("find")
        return json.loads(json.dumps(self.found))

    def probe(self, url, folder):
        self.calls.append(("probe", url))
        for name in ("telefon", "bilgisayar", "telefon-uzun"):
            (folder / f"{name}.png").write_bytes(b"\x89PNG fake")
        return sp.Probe(url=url, final_url=url, status=200, https=True, response_ms=120, html_kb=40, load_s=2.4,
                        screenshots={n: f"{n}.png" for n in ("telefon", "bilgisayar", "telefon-uzun")},
                        facts=sp.facts(PAGE, url))

    def review(self, conn, subject, found, probe, folder):
        self.calls.append(("review", subject, bool(probe)))
        if "review" in self.fail:
            raise self.fail.pop("review")
        return dict(self.review_out)

    answer_out = {"answer": "Patron, saat 14:30 itibarıyla 1 dolar 34,20 TL.\nGün içinde %0,3 yükseldi.",
                  "sources": ["https://www.tcmb.gov.tr/kurlar"]}

    def answer(self, conn, question):
        self.calls.append(("answer", question))
        if "answer" in self.fail:
            raise self.fail.pop("answer")
        return dict(self.answer_out)


class FlowBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-research-test-"))
        self.conn = connect(self.tmp / "jarvis.db")
        self.n = FakeNotifier()
        self.r = FakeResearcher()
        self.ctx = SimpleNamespace(notifier=self.n, lanes=None, research=self.r)
        for name, value in (("JARVIS_ROOT", self.tmp), ("RESEARCH_DIR", self.tmp / "raporlar" / "arastirma")):
            p = mock.patch.object(research, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def job(self, jid=1):
        return self.conn.execute("SELECT * FROM research_jobs WHERE id = ?", (jid,)).fetchone()

    def last(self):
        return self.n.sent[-1]


class FlowTests(FlowBase):
    def test_a_business_with_a_site_gets_a_plain_report_with_screenshots(self):
        lines = research.submit(self.conn, "Deneme Kafe, Kadıköy", "owner", self.ctx)
        self.assertIn("5–10 dakika", lines[0])
        self.assertTrue(research.work_one(self.conn, self.ctx))
        job = self.job()
        self.assertEqual(job["status"], "DONE")
        self.assertEqual([c[0] for c in self.r.calls], ["find", "probe", "review"])
        _, title, body = self.last()
        self.assertEqual(title, "Deneme Kafe: sitesi var, ama telefonda zayıf")
        plain = body[:body.index(DETAILS)]
        details = body[body.index(DETAILS) + 1:]
        self.assertEqual(plain[0], "Site bilgisayarda düzgün; telefonda menü açılmıyor.")
        self.assertIn("Google Haritalar'da 4.6 puan, 2.300 yorum.", plain)
        # the most important problem first; sizes in words, never a price
        i = plain.index("Öne çıkan sorunlar:")
        self.assertEqual(plain[i + 1:i + 3], ["- telefonda menü açılmıyor", "- rezervasyon yok"])
        self.assertIn("- online rezervasyon (orta iş): rakipte var", plain)
        self.assertIn("Rakipler: Yakındaki rakibin sitesinde rezervasyon var.", plain)
        self.assertFalse(any("TL" in l or "₺" in l for l in plain))
        self.assertIn("Açılma: yaklaşık 2.4 sn (bu bilgisayardan)", details)
        self.assertTrue(any(l.startswith("Rapor klasörü: raporlar/arastirma/") for l in details))
        self.assertIn("Hesap: A hesabı", details)
        # the phone and desktop screenshots follow as one album
        self.assertEqual(self.n.photos, [("research:1:photos", [("telefon.png", "Telefonda ilk ekran"),
                                                                ("bilgisayar.png", "Bilgisayarda ilk ekran")])])
        folder = self.tmp / job["report_dir"]
        for f in ("bulunan.json", "olcumler.json", "degerlendirme.json", "rapor.md", "telefon.png"):
            self.assertTrue((folder / f).is_file(), f)
        self.assertIn("# Deneme Kafe: sitesi var", (folder / "rapor.md").read_text(encoding="utf-8"))
        self.assertIn("Deneme Kafe (Kadıköy, İstanbul): sitesi var", job["summary"])
        self.assertIsNone(research.records(self.conn)["doing_now"])          # nothing is running any more

    def test_without_a_site_the_report_proposes_one_and_nothing_is_opened(self):
        self.r.found = {**FOUND, "website": None}
        self.r.review_out = {**REVIEW, "headline": "sitesi yok, Instagram'ı güçlü", "problems": [],
                             "site_idea": "Tek sayfalık bir site: menü, saatler, harita ve WhatsApp'tan rezervasyon."}
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        research.work_one(self.conn, self.ctx)
        self.assertEqual([c[0] for c in self.r.calls], ["find", "review"])
        _, _, body = self.last()
        self.assertIn("Önerilen site: Tek sayfalık bir site: menü, saatler, harita ve WhatsApp'tan rezervasyon.",
                      body)
        self.assertIn("Resmî bir web sitesi bulunamadı.", body)
        self.assertEqual(self.n.photos, [])

    def test_when_the_name_fits_several_businesses_jarvis_asks_instead_of_guessing(self):
        self.r.found = {**FOUND, "outcome": "ambiguous", "business": None, "website": None,
                        "candidates": [{"name": "Deneme Kafe", "place": "Kadıköy", "why": "aynı ad"},
                                       {"name": "Deneme Kafe", "place": "Ankara", "why": "aynı ad"}],
                        "question": "Kadıköy'deki mi, Ankara'daki mi?"}
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        research.work_one(self.conn, self.ctx)
        self.assertEqual(self.job()["status"], "ASKED")
        self.assertEqual([c[0] for c in self.r.calls], ["find"])
        body = self.last()[2]
        self.assertIn("- Deneme Kafe (Ankara): aynı ad", body)
        self.assertIn("Kadıköy'deki mi, Ankara'daki mi?", body)
        self.assertEqual(research.records(self.conn)["jobs"][0]["detail"], "Kadıköy'deki mi, Ankara'daki mi?")

    def test_a_business_that_cannot_be_found(self):
        self.r.found = {**FOUND, "outcome": "not_found", "business": None, "website": None,
                        "notes": ["Haritalar'da ve Instagram'da bu adla bir kayıt yok."]}
        research.submit(self.conn, "Olmayan Kafe", "owner", self.ctx)
        research.work_one(self.conn, self.ctx)
        self.assertEqual(self.job()["status"], "DONE")
        body = self.last()[2]
        self.assertIn("bulamadım", body[0])
        self.assertIn("Haritalar'da ve Instagram'da bu adla bir kayıt yok.", body)

    def test_the_same_business_is_not_queued_twice(self):
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        again = research.submit(self.conn, "deneme kafe", "owner", self.ctx)
        self.assertIn("zaten", again[0])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM research_jobs").fetchone()[0], 1)
        self.assertEqual(research.status_lines(self.conn), ["• işletme araştırması: Deneme Kafe — sırada"])

    def test_the_lane_is_kicked_when_a_job_is_queued(self):
        kicked = []
        self.ctx.lanes = SimpleNamespace(kick=lambda name, force=False: kicked.append(name))
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        self.assertEqual(kicked, ["research"])


class WaitAndFailureTests(FlowBase):
    def test_both_accounts_at_their_limit_the_job_waits_and_starts_by_itself(self):
        until = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        self.r.fail["find"] = research.Unavailable(until)
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        self.assertTrue(research.work_one(self.conn, self.ctx))
        job = self.job()
        self.assertEqual((job["status"], job["attempts"], job["next_try_at"]), ("QUEUED", 0, until))
        self.assertIn("limitte", self.last()[2][0])
        self.assertFalse(research.work_one(self.conn, self.ctx))           # not due yet: nothing runs
        self.conn.execute("UPDATE research_jobs SET next_try_at = ?", (datetime.now(timezone.utc).isoformat(),))
        self.assertTrue(research.work_one(self.conn, self.ctx))
        self.assertEqual(self.job()["status"], "DONE")
        self.assertEqual(sum(1 for k, _, _ in self.n.sent if k.endswith(":wait")), 1)   # told once

    def test_a_limit_during_the_review_does_not_search_again(self):
        self.r.fail["review"] = research.Unavailable(None)
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        research.work_one(self.conn, self.ctx)
        self.assertEqual(self.job()["status"], "QUEUED")
        self.assertGreater(self.job()["next_try_at"], datetime.now(timezone.utc).isoformat())   # 30 min default
        self.conn.execute("UPDATE research_jobs SET next_try_at = ?", (datetime.now(timezone.utc).isoformat(),))
        research.work_one(self.conn, self.ctx)
        self.assertEqual([c[0] for c in self.r.calls], ["find", "probe", "review", "probe", "review"])
        self.assertEqual(self.job()["status"], "DONE")

    def test_a_failure_is_told_in_plain_words(self):
        self.r.fail["find"] = research.ResearchFailed("Claude'un çalışma süresi doldu")
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        research.work_one(self.conn, self.ctx)
        self.assertEqual(self.job()["status"], "FAILED")
        self.assertEqual(self.last()[2][0], "Patron, Deneme Kafe araştırmasını tamamlayamadım: Claude'un çalışma "
                                            "süresi doldu.")

    def test_an_unexpected_error_does_not_stop_the_lane(self):
        self.r.fail["find"] = RuntimeError("boom")
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        research.submit(self.conn, "Başka Kafe", "owner", self.ctx)
        self.assertTrue(research.work_one(self.conn, self.ctx))
        self.assertEqual(self.job(1)["status"], "FAILED")
        self.assertIn("beklenmeyen", self.last()[2][0])
        self.assertTrue(research.work_one(self.conn, self.ctx))
        self.assertEqual(self.job(2)["status"], "DONE")

    def test_a_job_whose_worker_died_is_started_again(self):
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        self.conn.execute("UPDATE research_jobs SET status = 'RUNNING', worker_pid = 999999, attempts = 1, "
                          "worker_at = ?", (datetime.now(timezone.utc).isoformat(),))
        self.assertTrue(research.work_one(self.conn, self.ctx))
        self.assertEqual((self.job()["status"], self.job()["attempts"]), ("DONE", 2))

    def test_after_three_interrupted_attempts_it_is_dropped(self):
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        self.conn.execute("UPDATE research_jobs SET status = 'RUNNING', worker_pid = 999999, attempts = 3, "
                          "worker_at = ?", (datetime.now(timezone.utc).isoformat(),))
        self.assertFalse(research.work_one(self.conn, self.ctx))
        self.assertEqual(self.job()["status"], "FAILED")
        self.assertIn("üç denemede", self.last()[2][0])

    def test_without_a_researcher_the_owner_hears_why(self):
        self.ctx.research = None
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        research.work_one(self.conn, self.ctx)
        self.assertEqual(self.job()["status"], "FAILED")
        self.assertIn("açık değil", self.last()[2][0])


class PhotoTests(FlowBase):
    def test_the_screenshots_go_as_one_album_once(self):
        from core.telegram import TelegramNotifier
        posts = []

        class Http:
            def post(self, url, data=None, files=None):
                posts.append((url.rsplit("/", 1)[1], data, files))
                return SimpleNamespace(json=lambda: {"ok": True})
        n = TelegramNotifier("token", "42", http=Http())
        shot = self.tmp / "telefon.png"
        shot.write_bytes(b"fake-png")
        self.assertTrue(n.send_photos(self.conn, "k", [(shot, "Telefonda ilk ekran"), (shot, "Bilgisayarda")]))
        self.assertTrue(n.send_photos(self.conn, "k", [(shot, "tekrar")]))      # delivered: not sent again
        [(method, data, files)] = posts
        self.assertEqual(method, "sendMediaGroup")
        media = json.loads(data["media"])
        self.assertEqual([m["media"] for m in media], ["attach://p0", "attach://p1"])
        self.assertEqual(media[0]["caption"], "Telefonda ilk ekran")
        self.assertEqual(files["p0"], ("telefon.png", b"fake-png", "image/png"))


class ClaudeAdapterTests(FlowBase):
    """The real adapter (core/claude_cli.run) against tests/fake_claude.py: what Claude is allowed to do."""

    def setUp(self):
        super().setUp()
        for d in ("pa", "pb"):
            (self.tmp / d).mkdir()
        self.profiles = {"primary": cc.ClaudeProfile(name="primary", config_dir=self.tmp / "pa", label="A"),
                         "secondary": cc.ClaudeProfile(name="secondary", config_dir=self.tmp / "pb", label="B")}
        self.cr = research.claude_research(lambda: self.profiles, command=FAKE, registered_repos=[],
                                           runs_dir=self.tmp / "runs", work_root=self.tmp / "sandbox")

    def scripted(self, out):
        rec = self.tmp / "rec.json"
        return rec, {"JARVIS_FAKE_SCENARIO": "structured", "JARVIS_FAKE_VERDICT": json.dumps(out),
                     "JARVIS_FAKE_RECORD": str(rec)}

    def test_finding_may_only_search_and_read_the_web(self):
        rec, env = self.scripted(FOUND)
        with mock.patch.dict(os.environ, env):
            self.assertEqual(self.cr.find(self.conn, "Deneme Kafe, Kadıköy"), FOUND)
        r = json.loads(rec.read_text(encoding="utf-8"))
        argv = r["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "WebSearch,WebFetch")
        self.assertEqual(argv[argv.index("--allowed-tools") + 1], "WebSearch,WebFetch")
        self.assertIn("--restricted", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertEqual(json.loads(r["stdin"]), {"business_as_the_owner_named_it": "Deneme Kafe, Kadıköy"})
        self.assertTrue(Path(r["cwd"]).is_relative_to(self.tmp / "sandbox"))
        self.assertEqual(list((self.tmp / "sandbox").iterdir()), [])        # the run's folder is removed
        self.assertEqual(self.cr.account, "A hesabı")

    def test_the_review_reads_copies_of_the_screenshots_only(self):
        folder = self.tmp / "rapor"
        folder.mkdir()
        probe = self.r.probe("https://denemekafe.example/", folder).to_dict()
        rec, env = self.scripted(REVIEW)
        with mock.patch.dict(os.environ, env):
            self.assertEqual(self.cr.review(self.conn, "Deneme Kafe", FOUND, probe, folder), REVIEW)
        r = json.loads(rec.read_text(encoding="utf-8"))
        argv = r["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,WebFetch")
        self.assertIn("--restricted", argv)
        sent = json.loads(r["stdin"])
        self.assertEqual(sent["screenshots_in_working_folder"], ["telefon.png", "bilgisayar.png", "telefon-uzun.png"])
        self.assertNotEqual(Path(r["cwd"]), folder)                         # never the report folder itself
        self.assertTrue((folder / "telefon.png").is_file())                 # the originals stay

    def test_an_account_at_its_limit_is_skipped_and_both_at_limit_means_wait(self):
        future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        for name in ("primary", "secondary"):
            self.conn.execute("INSERT INTO profile_status(profile, state, resets_at, updated_at) VALUES "
                              "(?, 'LIMITED', ?, ?)", (name, future, future))
        with self.assertRaises(research.Unavailable) as e:
            self.cr.find(self.conn, "Deneme Kafe")
        self.assertEqual(e.exception.until, future)
        self.conn.execute("DELETE FROM profile_status WHERE profile = 'secondary'")
        rec, env = self.scripted(FOUND)
        with mock.patch.dict(os.environ, env):
            self.cr.find(self.conn, "Deneme Kafe")
        self.assertEqual(self.cr.account, "B hesabı")

    def test_a_failed_run_is_reported_without_codes(self):
        with mock.patch.dict(os.environ, {"JARVIS_FAKE_SCENARIO": "structured", "JARVIS_FAKE_VERDICT": "null"}):
            with self.assertRaises(research.ResearchFailed) as e:
                self.cr.find(self.conn, "Deneme Kafe")
        self.assertNotRegex(str(e.exception), r"[A-Z_]{6,}")

    def test_a_question_may_only_search_and_read_the_web_and_knows_the_date(self):
        rec, env = self.scripted(FakeResearcher.answer_out)
        with mock.patch.dict(os.environ, env):
            self.assertEqual(self.cr.answer(self.conn, "Dolar kaç TL?"), FakeResearcher.answer_out)
        r = json.loads(rec.read_text(encoding="utf-8"))
        argv = r["argv"]
        self.assertEqual(argv[argv.index("--tools") + 1], "WebSearch,WebFetch")
        self.assertIn("--restricted", argv)
        sent = json.loads(r["stdin"])
        self.assertEqual(sent["question"], "Dolar kaç TL?")
        self.assertTrue(sent["now"].startswith(datetime.now().strftime("%Y-%m-%d")))


class QuestionTests(FlowBase):
    """Questions that need current facts (owner requirement 2026-11-28): looked up, answered with sources."""

    def test_a_question_is_answered_in_plain_words_with_its_sources(self):
        kicked = []
        self.ctx.lanes = SimpleNamespace(kick=lambda name, force=False: kicked.append(name))
        lines = research.submit(self.conn, "Dolar kaç TL?", "owner", self.ctx, kind="question")
        self.assertEqual(lines, ["Tamam Patron, internete bakıp 1–2 dakika içinde buraya yazıyorum."])
        self.assertEqual(kicked, ["answers"])
        self.assertEqual(research.status_lines(self.conn), ["• internetten bakılan soru: Dolar kaç TL? — sırada"])
        self.assertTrue(research.work_one(self.conn, self.ctx, kind="question"))
        job = self.job()
        self.assertEqual((job["kind"], job["status"], job["report_dir"]), ("question", "DONE", None))
        self.assertEqual(self.r.calls, [("answer", "Dolar kaç TL?")])
        key, title, body = self.last()
        self.assertEqual(title, "Jarvis · cevap")
        self.assertEqual(body[:2], ["Patron, saat 14:30 itibarıyla 1 dolar 34,20 TL.", "Gün içinde %0,3 yükseldi."])
        details = body[body.index(DETAILS) + 1:]
        self.assertEqual(details[:2], ["Kaynaklar:", "- https://www.tcmb.gov.tr/kurlar"])
        self.assertTrue(details[2].startswith("Bakıldığı an: "))
        self.assertIn("Hesap: A hesabı", details)
        self.assertEqual(research.records(self.conn)["jobs"][0]["kind"], "question")

    def test_a_question_does_not_wait_behind_a_report(self):
        research.submit(self.conn, "Deneme Kafe", "owner", self.ctx)
        self.conn.execute("UPDATE research_jobs SET status = 'RUNNING', worker_pid = ?, worker_at = ?",
                          (os.getpid(), datetime.now(timezone.utc).isoformat()))     # a report is being written
        research.submit(self.conn, "Yarın İstanbul'da yağmur var mı?", "owner", self.ctx, kind="question")
        self.assertFalse(research.work_one(self.conn, self.ctx, kind="business"))  # its lane is busy
        self.assertTrue(research.work_one(self.conn, self.ctx, kind="question"))
        self.assertEqual(self.job(2)["status"], "DONE")
        self.assertEqual(self.job(1)["status"], "RUNNING")

    def test_no_answer_found_is_said_plainly(self):
        self.r.answer_out = {"answer": "", "sources": []}
        research.submit(self.conn, "Maç kaç kaç bitti?", "owner", self.ctx, kind="question")
        research.work_one(self.conn, self.ctx, kind="question")
        self.assertEqual(self.job()["status"], "FAILED")
        self.assertEqual(self.last()[2][0], "Patron, „Maç kaç kaç bitti?“ sorusunun cevabını bulamadım: internette "
                                            "güvenilir bir cevap bulamadım.")

    def test_at_the_limit_the_question_waits_and_says_so(self):
        self.r.fail["answer"] = research.Unavailable(None)
        research.submit(self.conn, "Dolar kaç TL?", "owner", self.ctx, kind="question")
        research.work_one(self.conn, self.ctx, kind="question")
        self.assertEqual(self.job()["status"], "QUEUED")
        _, title, body = self.last()
        self.assertEqual(title, "Jarvis · cevap")
        self.assertIn("„Dolar kaç TL?“ sorusu için iki Claude hesabı da şu an limitte", body[0])
        self.assertIn("cevabı gönderirim", body[0])

    def test_the_same_question_is_not_asked_twice_but_a_business_of_that_name_is_separate(self):
        research.submit(self.conn, "Dolar kaç TL?", "owner", self.ctx, kind="question")
        self.assertIn("zaten", research.submit(self.conn, "dolar kaç tl?", "owner", self.ctx, kind="question")[0])
        research.submit(self.conn, "Dolar kaç TL?", "owner", self.ctx)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM research_jobs").fetchone()[0], 2)


class PlainMessageTests(unittest.TestCase):
    def test_a_message_ending_with_the_marker_goes_out_as_written(self):
        from core.telegram import TelegramNotifier
        calls = []
        n = TelegramNotifier("token", "42", http=SimpleNamespace())
        n.humanize = lambda *a: calls.append(a) or ["yeniden yazıldı"]
        conn = connect(Path(tempfile.mkdtemp(prefix="jarvis-msg-test-")) / "j.db")
        lines = [f"{i}. adım: soğanı doğra" for i in range(1, 12)]
        body = n._compose(conn, "Jarvis", [*lines, DETAILS])
        self.assertEqual(calls, [])                                         # never cut to a 7-line summary
        self.assertIn("11. adım: soğanı doğra", body)
        self.assertNotIn("Ayrıntılar", body)
        n._compose(conn, "Jarvis", ["Görev durdu: TIMEOUT"])                # a record without it is still told plain
        self.assertEqual(len(calls), 1)
        conn.close()


if __name__ == "__main__":
    unittest.main()
