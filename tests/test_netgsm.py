"""Phase D2: Netgsm telephony through Jarvis's own SIP/RTP stack (core/sip.py, core/netgsm.py).

Offline: an in-process stand-in for Netgsm's SIP server and the owner's handset (tests/fake_netgsm.py) on
127.0.0.1, real UDP signaling and RTP, G.711, keypad digits by RFC 4733 / SIP INFO / in-band tones, the real
phone engine and conversation loop. Owner speech is coded as tones (one frequency per sentence) so a fake
recogniser can read it back through the codec; Jarvis's voice is a tone the handset can hear. No network
outside this PC, no account, no call, no cost. Real voices over this path: NetgsmRealVoiceTests."""
from __future__ import annotations
import logging
import shutil
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import approvals  # noqa: E402
from core import netgsm as ng  # noqa: E402
from core import phone as ph  # noqa: E402
from core import sip  # noqa: E402
from core import voice as vc  # noqa: E402
from core.db import connect  # noqa: E402
from core.ownership import OwnershipState as O  # noqa: E402
from core.state import ProjectState  # noqa: E402
from core.telegram import TelegramNotifier  # noqa: E402
from fake_netgsm import FakeNetgsm  # noqa: E402
from test_task_flow import FakeHttp  # noqa: E402
from test_voice import Recorder, _models_ready  # noqa: E402

OWNER, PIN = "+905321234567", "482916"
SIP_USER, SIP_PASS = "8503000000", "s3cret-pass"
FAST = vc.VoiceSettings().model_copy(update={"end_silence_ms": 400, "speculate_after_ms": 200, "idle_timeout_s": 8,
                                             "filler_after_s": 30})


# ---------------------------------------------------------------- tone-coded owner speech, tone Jarvis voice

TONES: dict[int, tuple[str, str]] = {}


def tone_said(text: str, lang: str = "tr", seconds: float = 0.6) -> np.ndarray:
    """The owner saying `text`, at 8 kHz: a sine whose frequency names the sentence."""
    k = next((f for f, v in TONES.items() if v == (text, lang)), 600 + 100 * len(TONES))
    TONES[k] = (text, lang)
    t = np.arange(int(seconds * 8000)) / 8000
    return (0.4 * np.sin(2 * np.pi * k * t)).astype(np.float32)


class ToneStt:
    def __init__(self):
        self.heard = []

    def transcribe(self, a, hint=None):
        loud = a[np.abs(a) > 0.05]
        if len(loud) < 800:
            return vc.Transcript("", hint or "tr", -0.2, 0.0)
        spec = np.abs(np.fft.rfft(a * np.hanning(len(a))))
        f = float(np.argmax(spec)) * vc.SR / len(a)
        k = min(TONES, key=lambda x: abs(x - f)) if TONES else 0
        text, lang = TONES.get(k, ("", hint or "tr")) if abs(k - f) < 40 else ("", hint or "tr")
        self.heard.append(text)
        return vc.Transcript(text, lang, -0.2, 0.0)


class ToneTts:
    def __init__(self):
        self.said = []

    def synthesize(self, text, lang):
        self.said.append((lang, text))
        n = int(min(0.25 + 0.006 * len(text), 0.9) * 16000)
        return (0.3 * np.sin(2 * np.pi * 440 * np.arange(n) / 16000)).astype(np.float32), 16000


class EnergyVad:
    def reset(self):
        pass

    def __call__(self, f):
        return 1.0 if float(np.abs(f).mean()) > 0.05 else 0.0


# ---------------------------------------------------------------- protocol units

class SipUnitTests(unittest.TestCase):
    def test_digest_matches_rfc2617_example(self):
        ch = {"realm": "testrealm@host.com", "nonce": "dcd98b7102dd2f0e8b11d0f600bfb0c093", "qop": "auth,auth-int",
              "opaque": "5ccc069c403ebaf9f0171e9517f40e41"}
        h = sip.digest_authorization(ch, "GET", "/dir/index.html", "Mufasa", "Circle Of Life", 1, "0a4f113b")
        self.assertIn('response="6629fae49393a05397450978507c4ef1"', h)
        self.assertIn('opaque="5ccc069c403ebaf9f0171e9517f40e41"', h)

    def test_sha256_digest_and_unsupported_schemes(self):
        h = sip.digest_authorization({"realm": "r", "nonce": "n", "algorithm": "SHA-256"}, "REGISTER", "sip:x",
                                     "u", "p")
        self.assertRegex(h, r'response="[0-9a-f]{64}"')
        with self.assertRaises(sip.SipError):
            sip.parse_challenge('Basic realm="x"')
        with self.assertRaises(sip.SipError):
            sip.digest_authorization({"realm": "r", "nonce": "n", "qop": "auth-int"}, "INVITE", "sip:x", "u", "p")

    def test_parse_compact_folded_and_multi_value_headers(self):
        raw = (b"INVITE sip:jv1@1.2.3.4:5060 SIP/2.0\r\nv: SIP/2.0/UDP a:5060;branch=z9hG4bK1, SIP/2.0/UDP b;branch=z2\r\n"
               b"f: <sip:0532@x>;tag=1\r\nt: <sip:y@x>\r\ni: abc\r\nCSeq: 7 INVITE\r\nSubject: one\r\n two\r\n"
               b"l: 4\r\n\r\nv=0\r\nEXTRA")
        m = sip.parse(raw)
        self.assertEqual([v.split(";")[0] for v in m.all("via")], ["SIP/2.0/UDP a:5060", "SIP/2.0/UDP b"])
        self.assertEqual((m.method, m.call_id, m.cseq, m.get("subject")), ("INVITE", "abc", (7, "INVITE"), "one two"))
        self.assertEqual(m.body, "v=0\r")
        self.assertEqual(sip.user_of(m.get("from")), "0532")
        self.assertIsNone(sip.parse(b"GARBAGE\r\n\r\n"))
        self.assertEqual(sip.parse(m.encode()).get("subject"), "one two")       # encode -> parse round trip

    def test_sdp_offer_answer(self):
        body = sip.sdp_build("10.0.0.5", 40002, [sip.PCMA, sip.PCMU], 101, 42)
        o = sip.sdp_parse(body)
        self.assertEqual((o.ip, o.port, o.codecs, o.dtmf_pt), ("10.0.0.5", 40002, [sip.PCMA, sip.PCMU], 101))
        plain = "v=0\r\nc=IN IP4 9.9.9.9\r\nm=audio 7000 RTP/AVP 18 0\r\n"                # static PT, no rtpmap
        o = sip.sdp_parse(plain)
        self.assertEqual((o.codecs, o.dtmf_pt), ([sip.PCMU], None))
        with self.assertRaises(sip.SipError):
            sip.sdp_parse("v=0\r\n")

    def test_g711_matches_the_reference_codec(self):
        x = (0.5 * np.sin(np.linspace(0, 60, 8000))).astype(np.float32)
        for enc, dec in ((sip.ulaw_encode, sip.ulaw_decode), (sip.alaw_encode, sip.alaw_decode)):
            y = dec(enc(x))
            self.assertLess(float(np.max(np.abs(y - x))), 0.02)
        self.assertEqual(sip.alaw_encode(np.zeros(1)), b"\xd5")
        self.assertEqual(sip.ulaw_encode(np.zeros(1)), b"\xff")
        try:
            import audioop                                                        # stdlib through 3.12
        except ImportError:
            return
        x = np.linspace(-1, 0.99997, 65536).astype(np.float32)                   # every 16-bit level
        pcm = np.round(x * 32768).astype("<i2")
        xs = pcm / 32768.0
        for lin2, to_lin, enc, dec in ((audioop.lin2alaw, audioop.alaw2lin, sip.alaw_encode, sip.alaw_decode),
                                       (audioop.lin2ulaw, audioop.ulaw2lin, sip.ulaw_encode, sip.ulaw_decode)):
            ours = np.frombuffer(enc(xs), np.uint8).astype(int)
            ref = np.frombuffer(lin2(pcm.tobytes(), 2), np.uint8).astype(int)
            self.assertGreater(float(np.mean(ours == ref)), 0.999, enc.__name__)  # the reference codec's codes
            codes = bytes(range(256))
            back = np.frombuffer(to_lin(codes, 2), "<i2") / 32768
            self.assertLess(float(np.max(np.abs(back - dec(codes)))), 0.0005, dec.__name__)

    def test_inband_dtmf_detects_keys_but_not_speech(self):
        det = sip.InbandDtmf()
        got = []
        for d in "0123456789*#":
            got += det.feed(sip.dtmf_tone(d, 0.08))
            got += det.feed(np.zeros(640, np.float32))
        self.assertEqual("".join(got), "0123456789*#")
        t = np.arange(16000) / 8000
        voice = sum(0.3 / h * np.sin(2 * np.pi * 120 * h * t * (1 + 0.05 * np.sin(3 * t))) for h in range(1, 20))
        noise = np.random.default_rng(1).normal(0, 0.1, 16000)
        self.assertEqual(sip.InbandDtmf().feed(voice.astype(np.float32)) +
                         sip.InbandDtmf().feed(noise.astype(np.float32)), [])

    def test_numbers_in_netgsm_format(self):
        self.assertEqual(ng.dial_string(OWNER, "national"), "05321234567")
        self.assertEqual(ng.dial_string(OWNER, "e164"), "+905321234567")
        self.assertEqual(ng.dial_string(OWNER, "international"), "00905321234567")
        self.assertEqual(ng.dial_string("+447700900123", "national"), "00447700900123")
        for raw in ("05321234567", "905321234567", "+905321234567", "5321234567", "0090 532 123 45 67"):
            self.assertEqual(ng.caller_e164(raw), OWNER, raw)
        self.assertIsNone(ng.caller_e164("anonymous"))

    def test_password_never_printed(self):
        a = sip.Account("sip.netgsm.com.tr", 5060, SIP_USER, SIP_PASS)
        self.assertNotIn(SIP_PASS, repr(a))


class CredentialTests(unittest.TestCase):
    def setUp(self):
        self.vault = {}
        p = mock.patch("keyring.get_password", side_effect=lambda s, k: self.vault.get((s, k)))
        q = mock.patch("keyring.set_password", side_effect=lambda s, k, v: self.vault.__setitem__((s, k), v))
        p.start(), q.start()
        self.addCleanup(p.stop), self.addCleanup(q.stop)

    def test_credentials_only_in_credential_manager_and_gate_phone_first(self):
        cfg = mock.patch.object(ph, "load_settings", return_value=ph.PhoneSettings(provider="netgsm"))
        ident = mock.patch.object(ph, "load_identity", return_value=ph.Identity(OWNER, ph.hash_pin(PIN)))
        with cfg, ident:
            self.assertFalse(ng.configured())
            self.assertFalse(ph.phone_first_active())        # provider named, no SIP credentials: Telegram
            ng.store_credentials(SIP_USER, SIP_PASS)
            self.assertTrue(ng.configured())
            self.assertTrue(ph.phone_first_active())
        self.assertEqual({k for _, k in self.vault}, {ng.NETGSM_SIP_USERNAME, ng.NETGSM_SIP_PASSWORD})
        with self.assertRaises(ph.PhoneError):
            ng.store_credentials("bad user name", "x")

    def test_only_the_serve_process_runs_the_line(self):
        ng.store_credentials(SIP_USER, SIP_PASS)
        with mock.patch.object(ng, "_process_enabled", False):
            self.assertIsNone(ng.shared())                    # one-off CLI process: no provider, nothing dialled
            cfg = mock.patch.object(ph, "load_settings", return_value=ph.PhoneSettings(provider="netgsm"))
            with cfg, mock.patch.object(ph, "load_identity", return_value=ph.Identity(OWNER, ph.hash_pin(PIN))):
                self.assertIsNone(ph.context().provider)


# ---------------------------------------------------------------- the line, end to end over loopback

class LineBase(unittest.TestCase):
    fake_kwargs: dict = {}
    settings_update: dict = {}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-netgsm-test-"))
        self.db = self.tmp / "jarvis.db"
        self.conn = connect(self.db)
        ProjectState(project_id="demo", ownership=O.HANDOFF_OFFERED).save(self.conn)
        self.fake = FakeNetgsm(username=SIP_USER, password=SIP_PASS, **self.fake_kwargs)
        self.stt, self.tts = ToneStt(), ToneTts()
        self.make_provider()
        self.http = FakeHttp()
        self.ctx = ph.PhoneContext(settings=ph.PhoneSettings(provider="netgsm", retry_after_s=0, max_attempts=1),
                                   provider=self.prov, identity=ph.Identity(OWNER, ph.hash_pin(PIN)),
                                   notifier=TelegramNotifier("t", "1", self.http))
        self.prov.bind(self.ctx)
        p = mock.patch.object(ph, "phone_first_active", return_value=True)
        p.start()
        self.addCleanup(p.stop)
        self.logs = []
        h = logging.Handler()
        h.emit = lambda r: self.logs.append(r.getMessage())
        for name in ("jarvis.sip", "jarvis.netgsm"):
            logging.getLogger(name).addHandler(h)
            self.addCleanup(logging.getLogger(name).removeHandler, h)

    def make_provider(self, **over):
        s = ng.NetgsmSettings(**{"server": "127.0.0.1", "port": self.fake.port, "allowed_hosts": ["127.0.0.1"],
                                 "bind_ip": "127.0.0.1", "rtp_ports": (43000, 43400), "ring_s": 3,
                                 "register_wait_s": 5, **self.settings_update, **over})
        self.prov = ng.NetgsmProvider(settings=s, account=sip.Account("127.0.0.1", self.fake.port, SIP_USER, SIP_PASS),
                                      db_file=self.db, engines=(self.stt, self.tts, EnergyVad()),
                                      voice_settings=FAST, responder_factory=lambda conn: Recorder())

    def tearDown(self):
        self.prov.stop()
        self.fake.close()
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        for line in self.logs:                                # nothing secret in any log line
            self.assertNotIn(SIP_PASS, line)

    def secrets_absent(self):
        dump = "\n".join(str(tuple(r)) for t in ("audit_log", "phone_calls", "kv")
                         for r in self.conn.execute(f"SELECT * FROM {t}"))
        self.assertNotIn(SIP_PASS, dump)
        self.assertNotIn(PIN, dump)

    def request(self, risk="elevated", operation="commit_task"):
        aid, nonce = approvals.create(self.conn, "demo", operation, f"scope:{operation}", "Görev commit edilsin",
                                      "Tek commit, push yok.", risk=risk)
        self.ctx.notifier.send_approval(self.conn, aid, nonce, "Jarvis · commit onayı", ["Görev: DM-7"])
        return aid

    def buttons(self, aid):
        return [d for _, d in self.http.posts if d and "reply_markup" in d and aid in d["reply_markup"]]

    def dial(self) -> str:
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5), self.prov.ua.register_error)
        out = ph.escalate(self.conn, self.ctx)
        self.assertTrue(out and "arama" in out[0], out)
        self.assertTrue(self.fake.leg_ready.wait(5))
        leg = self.fake.last_leg
        self.assertTrue(leg.answered.wait(5))
        return leg

    def say(self, leg, text, lang="tr"):
        self.assertTrue(self.fake.wait_jarvis_quiet(leg), f"Jarvis kept talking before {text!r}")
        self.fake.send_audio(leg, tone_said(text, lang))
        self.fake.silence(leg, 0.2)

    def pin(self, leg, digits=PIN + "#", method=None):
        self.assertTrue(self.fake.wait_jarvis_quiet(leg), "no PIN prompt")
        self.fake.press(leg, digits, method)

    def wait_end(self, leg, timeout=20):
        end = time.monotonic() + timeout
        while not leg.ended.is_set() and time.monotonic() < end:
            self.fake.silence(leg, 0.1)
        self.assertTrue(leg.ended.is_set(), "call did not end")
        sess = list(self.prov._sessions.values())
        for t in sess:
            t.join(timeout=10)
        time.sleep(0.2)

    def call_row(self, direction="outbound"):
        return self.conn.execute("SELECT * FROM phone_calls WHERE direction = ? ORDER BY created_at DESC LIMIT 1",
                                 (direction,)).fetchone()

    def said(self) -> str:
        return " | ".join(t for _, t in self.tts.said)


class RegistrationTests(LineBase):
    def test_registers_with_digest_and_an_unguessable_contact(self):
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        first, second = self.fake.registers[:2]
        self.assertIsNone(first.get("authorization"))
        auth = sip.parse_challenge(second.get("authorization"))
        self.assertEqual((auth["username"], auth["qop"]), (SIP_USER, "auth"))
        self.assertNotIn(SIP_PASS, second.encode().decode())
        contact = self.fake.binding[0]
        self.assertRegex(sip.user_of(f"<{contact}>"), r"^jv[0-9a-f]{12}$")
        self.assertEqual(self.prov.ua.expires, 120)                 # the registrar's shorter grant is honoured
        self.assertEqual(self.prov.status()["registered"], True)

    def test_wrong_password_stops_without_hammering(self):
        self.prov.stop()
        self.prov = ng.NetgsmProvider(settings=self.prov.s, account=sip.Account("127.0.0.1", self.fake.port, SIP_USER,
                                                                               "wrong"),
                                      db_file=self.db, engines=(self.stt, self.tts, EnergyVad()), voice_settings=FAST)
        self.ctx.provider = self.prov
        self.prov.bind(self.ctx)
        self.prov.start()
        time.sleep(1.5)
        self.assertFalse(self.prov.ua.registered.is_set())
        self.assertIn("403", self.prov.ua.register_error)
        self.assertLessEqual(len(self.fake.registers), 2)
        self.request()
        out = ph.escalate(self.conn, self.ctx)                       # cannot call: Telegram has it at once
        self.assertIn("başarısız", out[0])
        aid = self.conn.execute("SELECT approval_id FROM approvals").fetchone()[0]
        self.assertEqual(len(self.buttons(aid)), 1)


class NatRegistrationTests(LineBase):
    fake_kwargs = {"nat_ip": "203.0.113.7", "comedia": True}

    def test_behind_nat_the_public_address_is_learned_and_media_still_flows(self):
        aid = self.request()
        leg = self.dial()
        contact_hosts = [sip.host_port(sip.uri_of(r.get("contact")))[0] for r in self.fake.registers]
        self.assertEqual(contact_hosts[-1], "203.0.113.7")          # re-registered with the public address
        self.assertEqual(self.fake.invites[-1].body.count("c=IN IP4 203.0.113.7"), 1)
        self.pin(leg)
        self.say(leg, "Onaylıyorum.")
        self.say(leg, "Evet.")
        self.wait_end(leg)
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")   # symmetric RTP carried it


class OutboundCallTests(LineBase):
    def test_approval_call_pin_then_spoken_approval(self):
        aid = self.request()
        leg = self.dial()
        inv = [i for i in self.fake.invites if i.get("proxy-authorization")]
        self.assertEqual(sip.user_of(f"<{inv[-1].uri}>"), "05321234567")    # national format, authenticated
        self.assertEqual(self.prov.ua is not None, True)
        self.pin(leg)
        self.say(leg, "Onaylıyorum.")
        self.say(leg, "Evet.")
        self.wait_end(leg)
        a = approvals.get(self.conn, aid)
        row = self.call_row()
        self.assertEqual((a.status, a.answered_channel, a.answered_by), ("APPROVED", "phone", f"phone:{row['call_id']}"))
        self.assertEqual((row["status"], row["outcome"], row["authenticated"]), ("COMPLETED", "approve:True", 1))
        self.assertTrue(leg.bye_from_jarvis)
        self.assertEqual(self.buttons(aid), [])                      # settled by phone: Telegram never asked
        said = self.said()
        for part in ("PIN kodunuzu", "Sizi bir onay için arıyorum", "Onaylamak üzeresiniz"):
            self.assertIn(part, said)
        self.assertEqual(said.count("Kimliğiniz doğrulandı"), 1)    # not twice (prompt + opening)
        self.assertGreater(len(leg.audio), 50)                       # Jarvis's voice reached the handset
        self.assertEqual(leg.codec, sip.PCMA)
        self.secrets_absent()

    def test_high_risk_needs_the_pin_again_on_the_keypad(self):
        aid = self.request(risk="high", operation="push")
        leg = self.dial()
        self.pin(leg)
        self.say(leg, "Onaylıyorum.")
        self.say(leg, "Evet.")
        self.pin(leg)                                                # the second PIN, after the read-back
        self.wait_end(leg)
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")
        self.assertIn("phone_high_risk_pin", [r[0] for r in self.conn.execute("SELECT type FROM audit_log")])

    def test_high_risk_wrong_second_pin_refuses_and_falls_back(self):
        aid = self.request(risk="high", operation="push")
        leg = self.dial()
        self.pin(leg)
        self.say(leg, "Onaylıyorum.")
        self.say(leg, "Evet.")
        self.pin(leg, "000000#")
        self.wait_end(leg)
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertEqual(self.call_row()["status"], "AUTH_FAILED")
        self.assertEqual(len(self.buttons(aid)), 1)                  # Telegram, fresh nonce

    def test_wrong_pin_three_times_ends_the_call_and_telegram_takes_over(self):
        aid = self.request()
        leg = self.dial()
        for _ in range(3):
            self.pin(leg, "111111#")
        self.wait_end(leg)
        row = self.call_row()
        self.assertEqual((row["status"], row["authenticated"]), ("AUTH_FAILED", 0))
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertEqual(len(self.buttons(aid)), 1)
        self.assertNotIn("Sizi bir onay için arıyorum", self.said())   # nothing disclosed before the PIN

    def test_ambiguous_speech_never_decides(self):
        aid = self.request()
        leg = self.dial()
        self.pin(leg)
        self.say(leg, "Sanırım onaylıyorum.")
        self.say(leg, "Görüşürüz.")
        self.wait_end(leg)
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertEqual(len(self.buttons(aid)), 1)

    def test_owner_hangs_up_mid_conversation(self):
        aid = self.request()
        leg = self.dial()
        self.pin(leg)
        self.assertTrue(self.fake.wait_jarvis_quiet(leg))
        self.fake.bye(leg)
        for t in list(self.prov._sessions.values()):
            t.join(timeout=15)
        time.sleep(0.2)
        self.assertEqual(self.call_row()["status"], "COMPLETED")
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")
        self.assertEqual(len(self.buttons(aid)), 1)
        self.assertFalse(self.prov.busy.is_set())                    # the line is free again


class DtmfInfoTests(LineBase):
    fake_kwargs = {"dtmf": "info", "codec": "PCMU"}

    def test_pin_by_sip_info_and_pcmu(self):
        aid = self.request()
        leg = self.dial()
        self.assertEqual(leg.codec, sip.PCMU)
        self.pin(leg)
        self.say(leg, "Reddediyorum.")
        self.say(leg, "Evet.")
        self.wait_end(leg)
        self.assertEqual(approvals.get(self.conn, aid).status, "REJECTED")


class DtmfInbandTests(LineBase):
    fake_kwargs = {"dtmf": "inband"}

    def test_pin_by_inband_tones_when_no_telephone_event(self):
        aid = self.request()
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        leg = self.fake.call_jarvis(caller="05321234567", dtmf_offer=False)
        self.pin(leg)
        self.say(leg, "Commit onayını onaylıyorum.")
        self.say(leg, "Evet.")
        self.say(leg, "Teşekkürler, görüşürüz.")
        self.wait_end(leg)
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")
        self.assertEqual(self.call_row("inbound")["authenticated"], 1)


class FailedCallTests(LineBase):
    fake_kwargs = {"answer": "busy"}

    def test_busy_goes_to_telegram(self):
        aid = self.request()
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        ph.escalate(self.conn, self.ctx)
        self.assertTrue(sip.wait_until(lambda: self.call_row()["status"] == "BUSY", 5))
        self.assertTrue(sip.wait_until(lambda: len(self.buttons(aid)) == 1, 3))
        self.assertFalse(self.prov.busy.is_set())


class NoAnswerTests(LineBase):
    fake_kwargs = {"answer": "noanswer"}
    settings_update = {}

    def test_unanswered_call_is_cancelled_and_goes_to_telegram(self):
        self.prov.stop()
        self.make_provider(ring_s=1)
        self.prov.bind(self.ctx)
        self.ctx.provider = self.prov
        aid = self.request()
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        ph.escalate(self.conn, self.ctx)
        self.assertTrue(sip.wait_until(lambda: self.call_row()["status"] == "NO_ANSWER", 6), self.call_row()["status"])
        self.assertTrue(any(r.method == "CANCEL" for r in self.fake.requests))
        self.assertTrue(sip.wait_until(lambda: len(self.buttons(aid)) == 1, 3))


class InboundCallTests(LineBase):
    def test_owner_calls_jarvis_and_approves_by_voice(self):
        aid = self.request()
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        leg = self.fake.call_jarvis(caller="05321234567")
        self.assertTrue(leg.answered.wait(5))
        self.pin(leg)
        self.say(leg, "Projelerim ne durumda?")
        self.say(leg, "Commit onayını onaylıyorum.")
        self.say(leg, "Evet.")
        self.say(leg, "Teşekkürler, görüşürüz.")
        self.wait_end(leg)
        row = self.call_row("inbound")
        self.assertEqual((row["purpose"], row["authenticated"], row["provider_call_id"]), ("status", 1, leg.call_id))
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")
        self.assertIn("Sizi dinliyorum", self.said())
        self.assertIn("Projelerim ne durumda?", self.stt.heard)
        self.secrets_absent()

    def test_unknown_caller_is_refused_without_disclosure(self):
        self.request()
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        leg = self.fake.call_jarvis(caller="05559998877")
        self.wait_end(leg)
        self.assertEqual(self.call_row("inbound")["status"], "REJECTED_CALLER")
        self.assertEqual(self.said(), "Bu numara yetkili değil. Hoşça kalın.")
        self.assertTrue(any("yetkisiz arama" in (d or {}).get("text", "") for _, d in self.http.posts))

    def test_spoofed_pai_does_not_bypass_the_pin(self):
        aid = self.request()
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        leg = self.fake.call_jarvis(caller="05559998877", pai="05321234567")   # caller ID matches the owner...
        for _ in range(3):
            self.pin(leg, "123456#")                                            # ...but the PIN does not
        self.wait_end(leg)
        self.assertEqual(self.call_row("inbound")["status"], "AUTH_FAILED")
        self.assertEqual(approvals.get(self.conn, aid).status, "PENDING")

    def test_request_to_a_guessed_address_is_not_answered(self):
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        leg = self.fake.call_jarvis(caller="05321234567", to_user="8503000000")   # a scanner guessing the number
        self.assertTrue(leg.ended.wait(3))                                         # 404, never answered
        self.assertFalse(leg.answered.is_set())
        self.assertIsNone(self.call_row("inbound"))

    def test_second_call_while_busy_is_refused(self):
        self.request()
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        leg = self.fake.call_jarvis(caller="05321234567")
        self.assertTrue(leg.answered.wait(5))
        other = self.fake.call_jarvis(caller="05321234567")
        self.assertTrue(sip.wait_until(lambda: other.ended.is_set(), 3))   # 486 Busy Here
        self.assertFalse(other.answered.is_set())
        self.fake.bye(leg)
        for t in list(self.prov._sessions.values()):
            t.join(timeout=10)

    def test_untrusted_source_is_forbidden(self):
        self.prov.start()
        sent = []
        self.prov.ua._send = lambda data, addr: sent.append((data, addr))
        inv = sip.parse(b"INVITE sip:x@127.0.0.1 SIP/2.0\r\nVia: SIP/2.0/UDP 198.51.100.9;branch=z9hG4bKx\r\n"
                        b"From: <sip:05321234567@evil>;tag=1\r\nTo: <sip:x@y>\r\nCall-ID: c1\r\nCSeq: 1 INVITE\r\n\r\n")
        with self.prov.ua._lock:
            self.prov.ua._dispatch(inv, ("198.51.100.9", 5060))
        self.assertTrue(sent[0][0].startswith(b"SIP/2.0 403"))
        self.assertIsNone(self.call_row("inbound"))


class ChallengedByeTests(LineBase):
    fake_kwargs = {"challenge_bye": True}

    def test_a_challenged_hangup_is_authenticated_so_the_operator_ends_the_call(self):
        self.prov.start()
        self.assertTrue(self.prov.ua.registered.wait(5))
        leg = self.fake.call_jarvis(caller="05559998877")                       # refused caller: Jarvis hangs up
        self.wait_end(leg)
        self.assertTrue(sip.wait_until(lambda: len(self.fake.byes) == 2, 3), len(self.fake.byes))
        self.assertIsNone(self.fake.byes[0].get("proxy-authorization"))
        auth = sip.parse_challenge(self.fake.byes[1].get("proxy-authorization"))
        self.assertEqual(auth["username"], SIP_USER)
        self.assertTrue(leg.bye_from_jarvis)


@unittest.skipUnless(_models_ready(), "voice models missing: python jarvis.py voice-setup --download")
class NetgsmRealVoiceTests(LineBase):
    """The owner's real voice choice over the SIP/RTP path: Piper Fahrettin speaks the prompts and the
    conversation, Whisper hears Windows Tolga through G.711 A-law."""

    def setUp(self):
        import winvoice
        if not winvoice.available():
            self.skipTest("Windows Tolga voice not available")
        self.wv = winvoice
        if not hasattr(NetgsmRealVoiceTests, "engines"):
            NetgsmRealVoiceTests.engines = vc.open_engines(vc.load_settings())
        super().setUp()

    def make_provider(self, **over):
        super().make_provider(**over)
        vs = vc.load_settings()
        self.prov._engines, self.prov.vs = NetgsmRealVoiceTests.engines, vs
        self.vs = vs

    def test_real_voice_approval_over_the_line(self):
        self.assertEqual(self.engines[1].name("tr"), "piper:tr_TR-fahrettin-medium")
        aid = self.request()
        leg = self.dial()
        self.pin(leg)
        for text in ("Onaylıyorum.", "Evet."):
            self.assertTrue(self.fake.wait_jarvis_quiet(leg, quiet_s=1.2, timeout=40))
            self.fake.send_audio(leg, vc.resample(self.wv.speech("tr", text), 16000, 8000))
            t0 = time.monotonic()
            self.fake.silence(leg, 0.3)
            first = self.fake.speech_after(leg, t0)
            while first is None and time.monotonic() - t0 < 15:
                self.fake.silence(leg, 0.1)
                first = self.fake.speech_after(leg, t0)
            print(f"\n[netgsm path] owner stopped -> Jarvis speaks: {first:.2f}s")
            self.assertLess(first, 4.0)
        self.assertTrue(self.fake.wait_jarvis_quiet(leg, quiet_s=1.2, timeout=20))    # "Onaylandı, efendim."
        self.assertEqual(approvals.get(self.conn, aid).status, "APPROVED")
        self.fake.bye(leg)                                    # the owner hangs up; the line may stay open for questions
        for t in list(self.prov._sessions.values()):
            t.join(timeout=15)
        self.assertEqual(self.call_row()["outcome"], "approve:True")


if __name__ == "__main__":
    unittest.main()
