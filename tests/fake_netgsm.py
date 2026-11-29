"""An offline stand-in for Netgsm's SIP server and the owner's handset, on 127.0.0.1 only.

It plays the provider's documented role (registrar + outbound proxy with digest challenges, inbound calls to
the registered contact) and the other end of the call (a scripted caller with its own RTP stream, RFC 4733 or
SIP INFO or in-band keypad digits). Nothing here reaches a network outside this PC.
"""
from __future__ import annotations
import hashlib
import random
import re
import secrets
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from core import sip

REALM = "sip.netgsm.test"


@dataclass
class Leg:
    """The handset's side of one call."""
    call_id: str
    invite: sip.SipMessage
    jarvis_addr: tuple                     # where to send in-dialog requests (Jarvis's Contact)
    local_tag: str = ""
    remote_tag: str = ""
    cseq: int = 1
    rtp: Optional[socket.socket] = None
    jarvis_rtp: Optional[tuple] = None
    codec: int = sip.PCMA
    dtmf_pt: Optional[int] = 101
    heard: list = field(default_factory=list)          # (monotonic time, rms) of every Jarvis packet
    audio: list = field(default_factory=list)          # decoded Jarvis audio (8 kHz)
    ended: threading.Event = field(default_factory=threading.Event)
    answered: threading.Event = field(default_factory=threading.Event)
    bye_from_jarvis: bool = False
    seq: int = 0
    ts: int = 0


class FakeNetgsm:
    def __init__(self, username="8503000000", password="s3cret-pass", answer="answer", challenge_invite=True,
                 nat_ip: Optional[str] = None, comedia=False, dtmf="rfc4733", codec="PCMA", ring_s=0.2,
                 challenge_bye=False):
        self.username, self.password = username, password
        self.challenge_bye, self.byes = challenge_bye, []
        self.answer, self.challenge_invite, self.ring_s = answer, challenge_invite, ring_s
        self.nat_ip, self.comedia, self.dtmf = nat_ip, comedia, dtmf
        self.codec = {"PCMA": sip.PCMA, "PCMU": sip.PCMU}[codec]
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.05)
        self.port = self.sock.getsockname()[1]
        self.binding: Optional[tuple] = None             # (contact uri, source addr) of the registration
        self.registers: list[sip.SipMessage] = []
        self.invites: list[sip.SipMessage] = []
        self.requests: list[sip.SipMessage] = []
        self.auth_failures = 0
        self.nonces: set[str] = set()
        self.legs: dict[str, Leg] = {}
        self.leg_ready = threading.Event()
        self.last_leg: Optional[Leg] = None
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def close(self):
        self._stop.set()
        self._t.join(timeout=2)
        for leg in self.legs.values():
            if leg.rtp:
                leg.rtp.close()
        self.sock.close()

    # -- signaling
    def _send(self, msg: sip.SipMessage, addr):
        try:
            self.sock.sendto(msg.encode(), addr)
        except OSError:
            pass                                             # closed at the end of a test

    def _loop(self):
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            if not data.strip():
                continue                                    # CRLF keep-alive
            msg = sip.parse(data)
            if msg is None:
                continue
            if msg.is_request:
                self.requests.append(msg)
                self._request(msg, addr)
            else:
                self._response(msg, addr)

    def _reply(self, req, addr, status, reason, tag=None, extra=None, body=""):
        r = sip.UserAgent._response(req, status, reason, tag, extra, body,
                                    (self.nat_ip, addr[1]) if self.nat_ip else addr)
        self._send(r, addr)
        return r

    def _check_auth(self, req, header) -> bool:
        v = req.get(header)
        if not v:
            return False
        p = sip.parse_challenge(v)
        if p.get("nonce") not in self.nonces or p.get("username") != self.username:
            return False
        expected = sip.digest_authorization({"realm": REALM, "nonce": p["nonce"], "qop": "auth",
                                             "algorithm": p.get("algorithm", "MD5")}, req.method, p["uri"],
                                            self.username, self.password, int(p["nc"], 16), p["cnonce"])
        return sip.parse_challenge(expected)["response"] == p.get("response")

    def _challenge(self, req, addr, status=401):
        nonce = secrets.token_hex(8)
        self.nonces.add(nonce)
        hdr = "www-authenticate" if status == 401 else "proxy-authenticate"
        self._reply(req, addr, status, "Unauthorized" if status == 401 else "Proxy Authentication Required",
                    extra=[(hdr, f'Digest realm="{REALM}", nonce="{nonce}", qop="auth", algorithm=MD5')])

    def _request(self, req, addr):
        m = req.method
        if m == "REGISTER":
            self.registers.append(req)
            if not req.get("authorization"):
                return self._challenge(req, addr)
            if not self._check_auth(req, "authorization"):
                self.auth_failures += 1
                return self._reply(req, addr, 403, "Forbidden")
            exp = int(req.get("expires") or 300)
            self.binding = (sip.uri_of(req.get("contact")), addr) if exp else None
            return self._reply(req, addr, 200, "OK", tag=secrets.token_hex(3),
                               extra=[("contact", f"{req.get('contact')};expires={min(exp, 120)}")])
        if m == "INVITE":
            self.invites.append(req)
            if self.challenge_invite and not req.get("proxy-authorization"):
                return self._challenge(req, addr, 407)
            if self.challenge_invite and not self._check_auth(req, "proxy-authorization"):
                self.auth_failures += 1
                return self._reply(req, addr, 403, "Forbidden")
            self._reply(req, addr, 100, "Trying")
            threading.Thread(target=self._ring, args=(req, addr), daemon=True).start()
            return
        if m == "ACK":
            leg = self.legs.get(req.call_id)
            if leg:
                leg.answered.set()
            return
        if m == "CANCEL":
            self._reply(req, addr, 200, "OK")
            leg = self.legs.get(req.call_id)
            inv = next((i for i in reversed(self.invites) if i.call_id == req.call_id), None)
            if inv is not None and (leg is None or not leg.answered.is_set()):
                self.cancelled = True
                self._reply(inv, addr, 487, "Request Terminated", tag="cn")
            return
        if m == "BYE":
            self.byes.append(req)
            if self.challenge_bye and not req.get("proxy-authorization"):
                return self._challenge(req, addr, 407)
            if self.challenge_bye and not self._check_auth(req, "proxy-authorization"):
                return self._reply(req, addr, 403, "Forbidden")
            self._reply(req, addr, 200, "OK")
            leg = self.legs.get(req.call_id)
            if leg:
                leg.bye_from_jarvis = True
                leg.ended.set()
            return
        self._reply(req, addr, 200, "OK")

    def _ring(self, inv, addr):
        self._reply(inv, addr, 180, "Ringing", tag="rg")
        time.sleep(self.ring_s)
        if self.answer == "busy":
            return self._reply(inv, addr, 486, "Busy Here", tag="rg")
        if self.answer == "decline":
            return self._reply(inv, addr, 603, "Decline", tag="rg")
        if self.answer == "noanswer":
            return                                           # rings until Jarvis cancels
        offer = sip.sdp_parse(inv.body)
        leg = self._leg(inv.call_id, inv, sip.host_port(sip.uri_of(inv.get("contact")))
                        if not self.nat_ip else addr, offer)
        leg.local_tag = "rg"
        sdp = sip.sdp_build("127.0.0.1", leg.rtp.getsockname()[1], [leg.codec], leg.dtmf_pt, 1)
        self._reply(inv, addr, 200, "OK", tag="rg", extra=[("contact", f"<sip:handset@127.0.0.1:{self.port}>")],
                    body=sdp)

    def _leg(self, call_id, invite, jarvis_addr, offer) -> Leg:
        rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rtp.bind(("127.0.0.1", 0))
        rtp.settimeout(0.05)
        codec = self.codec if self.codec in offer.codecs else offer.codecs[0]
        leg = Leg(call_id, invite, jarvis_addr, rtp=rtp, codec=codec,
                  dtmf_pt=(offer.dtmf_pt if self.dtmf == "rfc4733" else None))
        leg.jarvis_rtp = None if self.comedia else (offer.ip, offer.port)
        self.legs[call_id] = leg
        self.last_leg = leg
        threading.Thread(target=self._media_rx, args=(leg,), daemon=True).start()
        self.leg_ready.set()
        return leg

    def _response(self, r, addr):
        leg = self.legs.get(r.call_id)
        if r.cseq[1] == "INVITE" and leg is not None:
            if 200 <= r.status < 300:
                leg.remote_tag = sip.param(r.get("to"), "tag")
                offer = sip.sdp_parse(r.body)
                if not self.comedia:
                    leg.jarvis_rtp = (offer.ip, offer.port)
                leg.codec = offer.codecs[0]
                leg.dtmf_pt = offer.dtmf_pt if self.dtmf == "rfc4733" else None
                leg.jarvis_addr = addr
                ack = sip.SipMessage(f"ACK {sip.uri_of(r.get('contact'))} SIP/2.0")
                ack.headers = [("via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch=z9hG4bK{secrets.token_hex(6)}"),
                               ("from", leg.invite.get("from")), ("to", r.get("to")), ("call-id", r.call_id),
                               ("cseq", f"{leg.cseq} ACK"), ("max-forwards", "70")]
                self._send(ack, addr)
                leg.answered.set()
            elif r.status >= 300:
                leg.ended.set()

    # -- the owner's handset calls Jarvis
    def call_jarvis(self, caller="05321234567", to_user=None, pai=None, codec=None, dtmf_offer=True,
                    source: Optional[socket.socket] = None) -> Leg:
        assert self.binding, "Jarvis is not registered"
        contact, addr = self.binding
        uri = contact if to_user is None else f"sip:{to_user}@127.0.0.1"
        call_id = secrets.token_hex(8) + "@netgsm.test"
        rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rtp.bind(("127.0.0.1", 0))
        rtp.settimeout(0.05)
        cdc = codec if codec is not None else self.codec
        sdp = sip.sdp_build("127.0.0.1", rtp.getsockname()[1], [cdc, sip.PCMU if cdc == sip.PCMA else sip.PCMA],
                            101 if dtmf_offer else None, 7)
        inv = sip.SipMessage(f"INVITE {uri} SIP/2.0")
        inv.headers = [("via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch=z9hG4bK{secrets.token_hex(6)}"),
                       ("max-forwards", "69"), ("from", f"<sip:{caller}@{REALM}>;tag=ng{secrets.token_hex(3)}"),
                       ("to", f"<sip:{self.username}@{REALM}>"), ("call-id", call_id), ("cseq", "1 INVITE"),
                       ("contact", f"<sip:netgsm@127.0.0.1:{self.port}>")]
        if pai:
            inv.headers.append(("p-asserted-identity", f"<sip:{pai}@{REALM}>"))
        inv.headers.append(("content-type", "application/sdp"))
        inv.body = sdp
        leg = Leg(call_id, inv, addr, rtp=rtp, codec=cdc, dtmf_pt=101 if dtmf_offer and self.dtmf == "rfc4733"
                  else None)
        leg.local_tag = sip.param(inv.get("from"), "tag")
        self.legs[call_id] = leg
        self.last_leg = leg
        threading.Thread(target=self._media_rx, args=(leg,), daemon=True).start()
        (source or self.sock).sendto(inv.encode(), addr)
        return leg

    def bye(self, leg: Leg):
        leg.cseq += 1
        m = sip.SipMessage(f"BYE sip:jarvis@{leg.jarvis_addr[0]}:{leg.jarvis_addr[1]} SIP/2.0")
        m.headers = [("via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch=z9hG4bK{secrets.token_hex(6)}"),
                     ("from", f"<sip:x@{REALM}>;tag={leg.local_tag}"), ("to", f"<sip:y@{REALM}>;tag={leg.remote_tag}"),
                     ("call-id", leg.call_id), ("cseq", f"{leg.cseq + 10} BYE"), ("max-forwards", "70")]
        self._send(m, leg.jarvis_addr)
        leg.ended.set()

    def info_digit(self, leg: Leg, d: str):
        leg.cseq += 1
        m = sip.SipMessage(f"INFO sip:jarvis@{leg.jarvis_addr[0]}:{leg.jarvis_addr[1]} SIP/2.0")
        m.headers = [("via", f"SIP/2.0/UDP 127.0.0.1:{self.port};branch=z9hG4bK{secrets.token_hex(6)}"),
                     ("from", f"<sip:x@{REALM}>;tag={leg.local_tag}"), ("to", f"<sip:y@{REALM}>;tag={leg.remote_tag}"),
                     ("call-id", leg.call_id), ("cseq", f"{leg.cseq + 10} INFO"),
                     ("content-type", "application/dtmf-relay")]
        m.body = f"Signal={d}\r\nDuration=160\r\n"
        self._send(m, leg.jarvis_addr)

    # -- media
    def _media_rx(self, leg: Leg):
        while not leg.ended.is_set() and not self._stop.is_set():
            try:
                data, addr = leg.rtp.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            if self.comedia and leg.jarvis_rtp != addr:
                leg.jarvis_rtp = addr                            # learn where Jarvis really is (NAT)
            pt = data[1] & 0x7F
            if pt in sip.DECODE:
                pcm = sip.DECODE[pt](data[12:])
                leg.audio.append(pcm)
                leg.heard.append((time.monotonic(), float(np.sqrt(np.mean(pcm ** 2)))))

    def _rtp(self, leg: Leg, pt: int, payload: bytes, ts: int, marker=False):
        if leg.jarvis_rtp is None:
            return
        leg.seq += 1
        hdr = struct.pack("!BBHII", 0x80, pt | (0x80 if marker else 0), leg.seq & 0xFFFF, ts & 0xFFFFFFFF, 0x1234)
        leg.rtp.sendto(hdr + payload, leg.jarvis_rtp)

    def send_audio(self, leg: Leg, pcm8k: np.ndarray, realtime=True):
        for i in range(0, len(pcm8k), 160):
            frame = pcm8k[i:i + 160]
            if len(frame) < 160:
                frame = np.concatenate([frame, np.zeros(160 - len(frame), np.float32)])
            self._rtp(leg, leg.codec, sip.ENCODE[leg.codec](frame), leg.ts)
            leg.ts += 160
            if realtime:
                time.sleep(0.02)

    def silence(self, leg: Leg, seconds: float):
        self.send_audio(leg, np.zeros(int(seconds * 8000), np.float32))

    def press(self, leg: Leg, digits: str, method: Optional[str] = None):
        method = method or self.dtmf
        for d in digits:
            if method == "info":
                self.info_digit(leg, d)
                time.sleep(0.1)
            elif method == "inband":
                self.send_audio(leg, sip.dtmf_tone(d, 0.1))
                self.silence(leg, 0.08)
            else:
                ev, ts = sip.EVENT_DIGITS.index(d), leg.ts
                for k in range(1, 5):
                    self._rtp(leg, leg.dtmf_pt, struct.pack("!BBH", ev, 10, 160 * k), ts, marker=k == 1)
                    time.sleep(0.02)
                for _ in range(3):                               # end packet, sent three times
                    self._rtp(leg, leg.dtmf_pt, struct.pack("!BBH", ev, 0x80 | 10, 160 * 5), ts)
                leg.ts += 160 * 6
                self.silence(leg, 0.06)

    # -- turn-taking helpers for the scripted caller
    def wait_jarvis_quiet(self, leg: Leg, quiet_s=0.5, timeout=20.0, need_speech=True) -> bool:
        """Wait until Jarvis has spoken (if need_speech) and then been silent for quiet_s."""
        end, start = time.monotonic() + timeout, time.monotonic()
        while time.monotonic() < end and not leg.ended.is_set():
            loud = [t for t, r in leg.heard if r > 0.02 and t >= start]
            if (loud or not need_speech) and time.monotonic() - (loud[-1] if loud else start) >= quiet_s:
                return True
            self.silence(leg, 0.1)                               # keep media flowing like a real handset
        return False

    def speech_after(self, leg: Leg, t0: float) -> Optional[float]:
        return next((t - t0 for t, r in leg.heard if t >= t0 and r > 0.02), None)
