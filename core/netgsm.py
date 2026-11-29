"""Phase D2 — Netgsm as Jarvis's telephone operator, with Jarvis's own voice and conversation engine.

What Netgsm documents (bilgibankasi.netgsm.com.tr, checked 2026-10-20) and this adapter relies on:
  - A Netgsm fixed number (coğrafi / 0850) has SIP credentials in the web portal (Ses Hizmeti > Ayarlar >
    SIP Bilgileri): SIP user name, SIP password, SIP server `sip.netgsm.com.tr` / 185.88.7.189.
  - Third-party SIP systems (their Vapi/Retell guides) send calls through that server with the user name and
    password (digest), and receive the number's calls either via the "SIP Trunk" setting (Netgsm forwards
    inbound calls to an IP and port, usually 5060) or as a registered SIP client (IP phones, softphones).
  - Prefix settings: caller as 0XXXXXXXXXX (Arayan Prefix "0"), called as +90XXXXXXXXXX.
Not documented, therefore configurable here and verified only in the live acceptance test: transport (UDP
assumed, port 5060), codecs (G.711 offered: PCMA first, PCMU), DTMF method (RFC 4733, SIP INFO and in-band are
all accepted), whether inbound calls reach a *registered* third-party client behind NAT, NAT handling of RTP
(symmetric RTP), the dialled-number format for outbound calls, and Netgsm's signaling/media source addresses.

Modes (config/phone.json "netgsm"):
  register (default): Jarvis registers like a softphone from behind the home router (no forwarded port, no
    public IP); calls arrive over the registration. Outbound calls go through the same server.
  trunk: Netgsm's "SIP Trunk" forwarding to `public address:sip_port`; needs a reachable public IP and open
    UDP ports (signaling + RTP range), i.e. port forwarding or a relay host. Only the owner can decide that.
An ordinary Cloudflare Tunnel cannot carry this: it proxies HTTP(S)/TCP to cloudflared, not arbitrary UDP
SIP/RTP from an operator.

Flow: escalate() -> place_call() INVITEs the owner's number; on answer the call runs the phone engine
(phone.on_answer / on_input: keypad PIN), then phone.converse(): the natural conversation in Jarvis's own voice
(Piper Fahrettin / Kokoro George, local STT, Claude) with spoken decisions, read-back, keypad PIN again for
high risk, Telegram fallback for anything the call does not settle. Inbound: the owner's caller ID + PIN.
Credentials: Windows Credential Manager only (netgsm_sip_username / netgsm_sip_password).
"""
from __future__ import annotations
import logging
import re
import threading
import time
from pathlib import Path
from typing import Callable, Literal, Optional

from pydantic import BaseModel, Field

from . import phone
from . import sip

log = logging.getLogger("jarvis.netgsm")

NETGSM_SIP_USERNAME = "netgsm_sip_username"
NETGSM_SIP_PASSWORD = "netgsm_sip_password"
CODEC_PT = {"PCMA": sip.PCMA, "PCMU": sip.PCMU}


class NetgsmSettings(BaseModel):
    server: str = "sip.netgsm.com.tr"
    port: int = 5060
    mode: Literal["register", "trunk"] = "register"
    allowed_hosts: list[str] = Field(default_factory=lambda: ["sip.netgsm.com.tr", "185.88.7.189"])
    bind_ip: str = "0.0.0.0"
    sip_port: int = 0                          # 0 = any free port (register mode); trunk mode needs a fixed one
    rtp_ports: tuple[int, int] = (40000, 40200)
    public_ip: Optional[str] = None            # trunk mode: the public address Netgsm forwards to
    codecs: list[str] = Field(default_factory=lambda: ["PCMA", "PCMU"])
    dtmf_payload_type: int = 101
    register_expires: int = 300
    keepalive_s: int = 25
    dial_format: Literal["national", "e164", "international"] = "national"   # 05XX..., +905XX..., 00905XX...
    ring_s: int = 45                           # CANCEL an unanswered call after this (phone ring_timeout_s is longer)
    register_wait_s: float = 8.0               # place_call waits this long for a registration before failing
    max_prompt_s: float = 30.0


def load_settings(path: Path = phone.PHONE_CONFIG) -> NetgsmSettings:
    import json
    if not path.exists():
        return NetgsmSettings()
    return NetgsmSettings.model_validate(json.loads(path.read_text(encoding="utf-8")).get("netgsm") or {})


def credentials() -> Optional[sip.Account]:
    from . import credentials as cr
    user, pw = cr.get_credential(NETGSM_SIP_USERNAME), cr.get_credential(NETGSM_SIP_PASSWORD)
    if not user or not pw:
        return None
    s = load_settings()
    return sip.Account(registrar=s.server, port=s.port, username=user, password=pw)


def configured() -> bool:
    """Credentials present: the adapter can be used (phone.phone_first_active)."""
    try:
        from . import credentials as cr
        return bool(cr.get_credential(NETGSM_SIP_USERNAME) and cr.get_credential(NETGSM_SIP_PASSWORD))
    except Exception:  # noqa: BLE001 - an unreadable vault means "not configured", never an exception
        return False


def store_credentials(username: str, password: str) -> None:
    from . import credentials as cr
    if not re.fullmatch(r"[A-Za-z0-9+._-]{3,64}", username or ""):
        raise phone.PhoneError("SIP kullanıcı adı geçersiz")
    if not password or len(password) > 256:
        raise phone.PhoneError("SIP şifresi geçersiz")
    cr.set_credential(NETGSM_SIP_USERNAME, username)
    cr.set_credential(NETGSM_SIP_PASSWORD, password)


def dial_string(number: str, fmt: str) -> str:
    """The owner's E.164 number as Netgsm should receive it in the Request-URI."""
    n = phone.normalize_number(number)
    if fmt == "e164":
        return n
    if fmt == "national" and n.startswith("+90"):
        return "0" + n[3:]
    return "00" + n[1:]


def caller_e164(user: str) -> Optional[str]:
    """Caller as Netgsm signals it (Arayan Prefix default "0": 05XXXXXXXXX; or 90..., +90..., 0090...)."""
    d = re.sub(r"[^\d+]", "", user or "")
    if re.fullmatch(r"0[1-9]\d{9}", d):
        d = "+90" + d[1:]
    elif re.fullmatch(r"90[1-9]\d{9}", d):
        d = "+" + d
    elif re.fullmatch(r"[1-9]\d{9}", d):
        d = "+90" + d
    try:
        return phone.normalize_number(d)
    except phone.PhoneError:
        return None


class NetgsmProvider:
    """phone.TelephonyProvider for Netgsm, carrying audio (`audio = True`: calls run phone.converse)."""
    name = "netgsm"
    audio = True

    def __init__(self, settings: Optional[NetgsmSettings] = None, account: Optional[sip.Account] = None,
                 db_file: Optional[Path] = None, engines=None, voice_settings=None,
                 responder_factory: Optional[Callable] = None):
        self.s = settings or load_settings()
        self.account = account
        self.db_file = db_file
        self._engines, self._engines_ready = engines, threading.Event()
        if engines is not None:
            self._engines_ready.set()
        self.engines_error: Optional[str] = None
        self.vs = voice_settings
        self.responder_factory = responder_factory
        self.ctx: Optional[phone.PhoneContext] = None
        self.ua: Optional[sip.UserAgent] = None
        self._lock = threading.Lock()
        self._jarvis_ids: dict[str, str] = {}          # SIP Call-ID -> phone_calls.call_id
        self._sessions: dict[str, threading.Thread] = {}
        self._bridges: dict[str, object] = {}
        self.busy = threading.Event()                  # one call at a time

    # -- lifecycle
    def bind(self, ctx: phone.PhoneContext) -> None:
        self.ctx = ctx

    def available(self) -> bool:
        return self.account is not None or configured()

    def start(self) -> None:
        with self._lock:
            if self.ua is not None:
                return
            acct = self.account or credentials()
            if acct is None:
                raise phone.PhoneError("Netgsm SIP bilgileri Credential Manager'da yok (python jarvis.py netgsm-setup)")
            self.account = acct
            s = self.s
            ua = sip.UserAgent(acct, bind_ip=s.bind_ip, sip_port=s.sip_port, rtp_ports=tuple(s.rtp_ports),
                               codecs=[CODEC_PT[c] for c in s.codecs if c in CODEC_PT],
                               dtmf_pt=s.dtmf_payload_type, allowed_hosts=s.allowed_hosts,
                               register=s.mode == "register", register_expires=s.register_expires,
                               keepalive_s=s.keepalive_s, public_ip=s.public_ip,
                               trusted_uri_user=s.mode == "register")
            ua.on_incoming, ua.on_answered = self._incoming, self._answered
            ua.on_ended, ua.on_digit = self._ended, self._digit
            ua.start()
            self.ua = ua
        if self._engines is None:
            threading.Thread(target=self._load_engines, daemon=True, name="netgsm-engines").start()

    def stop(self) -> None:
        with self._lock:
            ua, self.ua = self.ua, None
        if ua:
            ua.stop()

    def _load_engines(self) -> None:
        from . import voice as vc
        try:
            self.vs = self.vs or vc.load_settings()
            self._engines = vc.open_engines(self.vs)
        except Exception as e:  # noqa: BLE001 - reported; calls then fall back to Telegram
            self.engines_error = f"{type(e).__name__}: {e}"
            log.error("voice engines unavailable: %s", self.engines_error)
        finally:
            self._engines_ready.set()

    def status(self) -> dict:
        ua = self.ua
        return {"mode": self.s.mode, "started": ua is not None,
                "registered": bool(ua and ua.registered.is_set()), "register_error": ua.register_error if ua else None,
                "public": f"{ua.public[0]}:{ua.public[1]}" if ua else None, "busy": self.busy.is_set(),
                "voice": "ready" if self._engines is not None else (self.engines_error or "loading")}

    # -- phone.TelephonyProvider
    def place_call(self, to_number: str, call_id: str) -> str:
        self.start()
        if self.s.mode == "register" and not self.ua.registered.wait(self.s.register_wait_s):
            raise phone.PhoneError(f"Netgsm kaydı yok ({self.ua.register_error or 'yanıt yok'})")
        if self.busy.is_set():
            raise phone.PhoneError("hat meşgul")
        self.busy.set()
        call = self.ua.invite(dial_string(to_number, self.s.dial_format))
        self._jarvis_ids[call.call_id] = call_id
        threading.Timer(self.s.ring_s, self._ring_timeout, args=(call,)).start()
        return call.call_id

    def _ring_timeout(self, call: sip.Call) -> None:
        if call.state in ("calling", "ringing") and self.ua:
            self.ua.cancel(call, "NO_ANSWER")

    # -- UA events (UA thread: keep short)
    def _incoming(self, call: sip.Call) -> bool:
        if self.busy.is_set() or self.ctx is None:
            return False
        self.busy.set()
        return True

    def _answered(self, call: sip.Call) -> None:
        from . import voice as vc
        bridge = vc.PhoneAudioBridge()
        sip.CallAudio(bridge, call.rtp)
        self._bridges[call.call_id] = bridge
        t = threading.Thread(target=self._session, args=(call, bridge), daemon=True, name=f"call-{call.call_id[:8]}")
        self._sessions[call.call_id] = t
        t.start()

    def _digit(self, call: sip.Call, digit: str, method: str) -> None:
        b = self._bridges.get(call.call_id)
        if b is not None:
            b.feed_dtmf(digit)

    def _ended(self, call: sip.Call, reason: str) -> None:
        b = self._bridges.get(call.call_id)
        if b is not None:
            b.hangup()                                     # the session sees the line close and finishes
            return
        cid = self._jarvis_ids.pop(call.call_id, None)
        self.busy.clear()
        if cid is not None and self.ctx is not None:      # outbound, never answered: busy / no answer / failed
            threading.Thread(target=self._status, args=(cid, reason), daemon=True).start()

    def _status(self, cid: str, reason: str) -> None:
        conn = self._connect()
        try:
            phone.on_status(conn, self.ctx, cid, {"CANCELLED": "NO_ANSWER"}.get(reason, reason))
        finally:
            conn.close()

    def _connect(self):
        from .db import connect
        return connect(self.db_file)

    # -- one call
    def _session(self, call: sip.Call, bridge) -> None:
        conn = self._connect()
        cid = self._jarvis_ids.get(call.call_id)
        ctx = self.ctx
        watchdog = threading.Timer(ctx.settings.max_call_s + 30, lambda: self.ua and self.ua.hangup(call))
        watchdog.daemon = True
        watchdog.start()
        try:
            if call.direction == "inbound":
                p = phone.on_inbound(conn, ctx, caller_e164(call.caller) or call.caller, call.call_id)
                cid = conn.execute("SELECT call_id FROM phone_calls WHERE provider_call_id = ? ORDER BY created_at "
                                   "DESC LIMIT 1", (call.call_id,)).fetchone()[0]
                self._jarvis_ids[call.call_id] = cid
            else:
                p = phone.on_answer(conn, ctx, cid)
            while not bridge.closed:
                if p.converse:
                    self._converse(conn, ctx, cid, bridge)
                    break
                self._say(bridge, p.say, call)
                if p.hangup or bridge.closed:
                    break
                digits = bridge.read_digits(p.gather_digits, p.timeout_s) if p.gather_digits else ""
                if bridge.closed:
                    break
                p = phone.on_input(conn, ctx, cid, digits)
        except Exception:  # noqa: BLE001 - the call ends; Telegram takes over through on_status
            log.exception("call session failed")
        finally:
            watchdog.cancel()
            self._drain(bridge, call)
            if self.ua is not None and call.state != "ended":
                self.ua.hangup(call)
            if cid is not None:
                phone.on_status(conn, ctx, cid, "COMPLETED")   # no-op when the engine already ended the call
            conn.close()
            self._bridges.pop(call.call_id, None)
            self._jarvis_ids.pop(call.call_id, None)
            self.busy.clear()

    def _tts(self):
        self._engines_ready.wait(120)
        if self._engines is None:
            raise phone.PhoneError(f"ses motoru yok ({self.engines_error})")
        return self._engines

    def _say(self, bridge, lines: list[str], call: sip.Call) -> None:
        _, tts, _ = self._tts()
        for text in lines:
            if bridge.closed:
                return
            audio, sr = tts.synthesize(text, "tr")
            bridge.play(audio, sr)
        self._drain(bridge, call, self.s.max_prompt_s)

    @staticmethod
    def _drain(bridge, call: sip.Call, limit: float = 5.0) -> None:
        end = time.monotonic() + limit
        while bridge.playing() and call.state != "ended" and time.monotonic() < end:
            time.sleep(0.02)

    def _converse(self, conn, ctx, cid: str, bridge) -> None:
        from . import conversation as cv
        from . import voice as vc
        engines = self._tts()
        vs = self.vs or vc.load_settings()
        responder = self.responder_factory(conn) if self.responder_factory else cv.ClaudeSession(conn, vs)
        phone.converse(conn, ctx, cid, bridge, engines, vs, responder=responder)


_shared: Optional[NetgsmProvider] = None
_shared_lock = threading.Lock()
_process_enabled = False


def enable_in_process() -> None:
    """`serve` (the one long-running Jarvis process) owns the line: registration, calls, engines."""
    global _process_enabled
    _process_enabled = True


def shared() -> Optional[NetgsmProvider]:
    """The adapter for phone.ADAPTERS. Only the serve process runs the line; elsewhere (one-off CLI commands)
    there is no provider, so nothing is dialled from a process that would exit mid-call."""
    global _shared
    if not _process_enabled or not configured():
        return None
    with _shared_lock:
        if _shared is None:
            _shared = NetgsmProvider()
            _shared.start()
        return _shared
