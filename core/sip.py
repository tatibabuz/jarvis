"""Phase D2 — a small SIP user agent and RTP media endpoint for Jarvis's own telephone line.

Standard library only; provider-independent (core/netgsm.py configures it for Netgsm). It is just enough
SIP for one owner on one line, kept strict on what it accepts:

  Signaling (RFC 3261, UDP): REGISTER with digest authentication (RFC 2617/7616: MD5, SHA-256, qop=auth) and
    refresh; the public address learned from Via `received`/`rport` (RFC 3581) is used in Contact and SDP;
    CRLF keep-alives hold the NAT binding open so the provider can reach a PC behind a home router without a
    forwarded port. Outbound INVITE (challenge answered once), 1xx/2xx/ACK, CANCEL on ring timeout, BYE in
    both directions, inbound INVITE/ACK/CANCEL/BYE/OPTIONS/INFO, in-dialog re-INVITE answered with the same
    session. Client transactions retransmit with T1 = 500 ms backoff; 2xx to an inbound INVITE is resent
    until the ACK arrives.
  Media (RFC 3550/3551): G.711 PCMU/PCMA at 8 kHz, 20 ms packets, symmetric RTP (we send from the port we
    receive on, and latch onto the source the provider's media actually comes from, on the IP its SDP named).
  Keypad (DTMF): RFC 4733 telephone-event when negotiated, else SIP INFO (application/dtmf-relay), else an
    in-band Goertzel detector. Only one method counts per call, so a digit is never counted twice.

Security: requests are taken only from `allowed_hosts` (the provider's signaling addresses); in registration
mode the Request-URI must carry this registration's random contact user; RTP is taken only from the IP the
remote SDP announced. Passwords never leave the digest computation; nothing secret is logged.
Plain SIP/RTP over UDP is not encrypted (the provider documents no TLS/SRTP).
"""
from __future__ import annotations
import hashlib
import logging
import random
import re
import secrets
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

log = logging.getLogger("jarvis.sip")

T1 = 0.5
CRLF = "\r\n"
COMPACT = {"v": "via", "f": "from", "t": "to", "i": "call-id", "m": "contact", "l": "content-length",
           "c": "content-type", "k": "supported"}
USER_AGENT = "Jarvis/1"


class SipError(RuntimeError):
    pass


# ---------------------------------------------------------------- messages

@dataclass
class SipMessage:
    first: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: str = ""

    @property
    def is_request(self) -> bool:
        return not self.first.startswith("SIP/2.0")

    @property
    def method(self) -> str:
        return self.first.split(" ", 1)[0] if self.is_request else self.cseq[1]

    @property
    def uri(self) -> str:
        return self.first.split(" ")[1]

    @property
    def status(self) -> int:
        return int(self.first.split(" ")[1]) if not self.is_request else 0

    def get(self, name: str, default: Optional[str] = None) -> Optional[str]:
        name = name.lower()
        return next((v for k, v in self.headers if k == name), default)

    def all(self, name: str) -> list[str]:
        name = name.lower()
        return [v for k, v in self.headers if k == name]

    def set(self, name: str, value: str) -> None:
        name = name.lower()
        self.headers = [(k, v) for k, v in self.headers if k != name] + [(name, value)]

    @property
    def cseq(self) -> tuple[int, str]:
        n, m = (self.get("cseq") or "0 X").split()
        return int(n), m.upper()

    @property
    def call_id(self) -> str:
        return self.get("call-id") or ""

    def encode(self) -> bytes:
        names = {"call-id": "Call-ID", "cseq": "CSeq", "www-authenticate": "WWW-Authenticate"}
        lines = [self.first] + [f"{names.get(k, '-'.join(p.capitalize() for p in k.split('-')))}: {v}"
                                for k, v in self.headers if k != "content-length"]
        body = self.body.encode()
        return (CRLF.join(lines + [f"Content-Length: {len(body)}", "", ""])).encode() + body


def parse(data: bytes) -> Optional[SipMessage]:
    try:
        text = data.decode("utf-8", errors="replace")
        head, _, body = text.partition("\r\n\r\n")
        lines = re.split(r"\r?\n", head)
        if not lines or not re.match(r"^(SIP/2\.0 \d{3} |[A-Z]+ \S+ SIP/2\.0$)", lines[0]):
            return None
        msg = SipMessage(lines[0])
        for line in lines[1:]:
            if line[:1] in (" ", "\t") and msg.headers:          # folded header
                k, v = msg.headers[-1]
                msg.headers[-1] = (k, v + " " + line.strip())
                continue
            k, sep, v = line.partition(":")
            if not sep:
                return None
            k = k.strip().lower()
            for part in (_split_commas(v) if k in ("via", "v", "route", "record-route") else [v]):
                msg.headers.append((COMPACT.get(k, k), part.strip()))
        n = int(msg.get("content-length") or len(body.encode()))
        msg.body = body.encode()[:n].decode("utf-8", errors="replace")
        return msg
    except (ValueError, IndexError):
        return None


def _split_commas(v: str) -> list[str]:
    out, cur, depth, quote = [], "", 0, False
    for ch in v:
        if ch == '"':
            quote = not quote
        elif ch == "<" and not quote:
            depth += 1
        elif ch == ">" and not quote:
            depth -= 1
        if ch == "," and depth == 0 and not quote:
            out.append(cur)
            cur = ""
        else:
            cur += ch
    return out + [cur]


def param(value: str, name: str) -> Optional[str]:
    m = re.search(rf";\s*{re.escape(name)}(?:=([^;,\s>]*))?", value or "", re.I)
    return (m.group(1) if m.group(1) is not None else "") if m else None


def uri_of(value: str) -> str:
    m = re.search(r"<([^>]*)>", value or "")
    return (m.group(1) if m else (value or "").split(";")[0]).strip()


def user_of(value: str) -> str:
    m = re.match(r"sips?:([^@;>]+)@", uri_of(value))
    return m.group(1) if m else ""


def host_port(uri: str, default_port: int = 5060) -> tuple[str, int]:
    m = re.match(r"sips?:(?:[^@]+@)?([^;:>]+)(?::(\d+))?", uri)
    if not m:
        raise SipError(f"bad SIP URI {uri!r}")
    return m.group(1), int(m.group(2) or default_port)


# ---------------------------------------------------------------- digest authentication

def _h(algorithm: str, s: str) -> str:
    return (hashlib.sha256 if algorithm.upper().startswith("SHA-256") else hashlib.md5)(s.encode()).hexdigest()


def parse_challenge(value: str) -> dict:
    scheme, _, rest = value.partition(" ")
    if scheme.lower() != "digest":
        raise SipError("only Digest authentication is supported")
    return {k.lower(): v.strip('"') for k, v in re.findall(r'(\w+)=("[^"]*"|[^,\s]+)', rest)}


def digest_authorization(ch: dict, method: str, uri: str, username: str, password: str,
                         nc: int = 1, cnonce: Optional[str] = None) -> str:
    """RFC 2617 / RFC 7616 digest response for one challenge (`qop=auth` or none)."""
    alg = ch.get("algorithm", "MD5")
    if alg.upper() not in ("MD5", "MD5-SESS", "SHA-256", "SHA-256-SESS"):
        raise SipError(f"unsupported digest algorithm {alg}")
    realm, nonce = ch.get("realm", ""), ch.get("nonce", "")
    cnonce = cnonce or secrets.token_hex(8)
    ha1 = _h(alg, f"{username}:{realm}:{password}")
    if alg.upper().endswith("-SESS"):
        ha1 = _h(alg, f"{ha1}:{nonce}:{cnonce}")
    ha2 = _h(alg, f"{method}:{uri}")
    qops = [q.strip() for q in ch.get("qop", "").split(",") if q.strip()]
    if qops and "auth" not in qops:
        raise SipError("only qop=auth is supported")
    parts = [f'username="{username}"', f'realm="{realm}"', f'nonce="{nonce}"', f'uri="{uri}"']
    if qops:
        ncs = f"{nc:08x}"
        resp = _h(alg, f"{ha1}:{nonce}:{ncs}:{cnonce}:auth:{ha2}")
        parts += [f'response="{resp}"', "qop=auth", f"nc={ncs}", f'cnonce="{cnonce}"']
    else:
        parts.append(f'response="{_h(alg, f"{ha1}:{nonce}:{ha2}")}"')
    parts.append(f"algorithm={alg}")
    if "opaque" in ch:
        parts.append(f'opaque="{ch["opaque"]}"')
    return "Digest " + ", ".join(parts)


# ---------------------------------------------------------------- SDP

PCMU, PCMA = 0, 8
CODECS = {PCMU: "PCMU", PCMA: "PCMA"}


@dataclass
class MediaOffer:
    ip: str
    port: int
    codecs: list[int]                       # G.711 payload types, in preference order
    dtmf_pt: Optional[int] = None           # telephone-event payload type, if any
    ptime: int = 20


def sdp_build(session_ip: str, rtp_port: int, codecs: list[int], dtmf_pt: Optional[int], sess_id: int,
              sess_ver: int = 1) -> str:
    fmts = [str(c) for c in codecs] + ([str(dtmf_pt)] if dtmf_pt is not None else [])
    lines = ["v=0", f"o=jarvis {sess_id} {sess_ver} IN IP4 {session_ip}", "s=Jarvis", f"c=IN IP4 {session_ip}",
             "t=0 0", f"m=audio {rtp_port} RTP/AVP {' '.join(fmts)}"]
    lines += [f"a=rtpmap:{c} {CODECS[c]}/8000" for c in codecs]
    if dtmf_pt is not None:
        lines += [f"a=rtpmap:{dtmf_pt} telephone-event/8000", f"a=fmtp:{dtmf_pt} 0-15"]
    lines += ["a=ptime:20", "a=sendrecv"]
    return CRLF.join(lines) + CRLF


def sdp_parse(body: str) -> MediaOffer:
    ip, port, fmts, names, ptime = None, None, [], {}, 20
    in_audio = False
    for line in re.split(r"\r?\n", body or ""):
        if line.startswith("c=") and (ip is None or in_audio):
            ip = line.split()[-1]
        elif line.startswith("m="):
            parts = line[2:].split()
            in_audio = parts[0] == "audio" and port is None
            if in_audio:
                port, fmts = int(parts[1]), [int(f) for f in parts[3:] if f.isdigit()]
        elif in_audio and line.startswith("a=rtpmap:"):
            pt, _, enc = line[9:].partition(" ")
            names[int(pt)] = enc.split("/")[0].lower()
        elif in_audio and line.startswith("a=ptime:"):
            ptime = int(line[8:].strip() or 20)
    if ip is None or port is None:
        raise SipError("SDP without audio")
    codecs = [f for f in fmts if names.get(f, {0: "pcmu", 8: "pcma"}.get(f)) in ("pcmu", "pcma")]
    dtmf = next((f for f in fmts if names.get(f) == "telephone-event"), None)
    return MediaOffer(ip, port, [PCMU if names.get(c, CODECS[c].lower()) == "pcmu" else PCMA for c in codecs]
                      if codecs else [], dtmf, ptime)


def sdp_answer_codecs(offer: MediaOffer, ours: list[int]) -> list[int]:
    return [c for c in offer.codecs if c in ours][:1]


# ---------------------------------------------------------------- G.711

def ulaw_decode(b: bytes) -> np.ndarray:
    u = ~np.frombuffer(b, np.uint8)
    sign, exp, mant = u & 0x80, (u >> 4) & 0x07, u & 0x0F
    mag = ((mant.astype(np.int32) << 3) + 0x84) << exp
    return (np.where(sign, 0x84 - mag, mag - 0x84) / 32768.0).astype(np.float32)


def ulaw_encode(x: np.ndarray) -> bytes:
    """ITU-T G.711 mu-law (the reference g711.c algorithm on the 14-bit value)."""
    pcm = np.clip(np.asarray(x) * 32768.0, -32768, 32767).astype(np.int32) >> 2
    mask = np.where(pcm < 0, 0x7F, 0xFF)
    mag = np.minimum(np.abs(pcm), 8159) + 0x21
    seg = np.searchsorted(np.array([0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF]), mag)
    uval = (np.minimum(seg, 7) << 4) | ((mag >> (np.minimum(seg, 7) + 1)) & 0x0F)
    uval = np.where(seg >= 8, 0x7F, uval)
    return (uval ^ mask).astype(np.uint8).tobytes()


def alaw_decode(b: bytes) -> np.ndarray:
    a = np.frombuffer(b, np.uint8) ^ 0x55
    sign, exp, mant = a & 0x80, (a >> 4) & 0x07, (a & 0x0F).astype(np.int32)
    mag = np.where(exp == 0, (mant << 4) + 8, ((mant << 4) + 0x108) << np.maximum(exp - 1, 0))
    return (np.where(sign, mag, -mag) / 32768.0).astype(np.float32)


def alaw_encode(x: np.ndarray) -> bytes:
    """ITU-T G.711 A-law (the reference g711.c algorithm on the 13-bit value)."""
    pcm = np.clip(np.asarray(x) * 32768.0, -32768, 32767).astype(np.int32) >> 3
    mask = np.where(pcm >= 0, 0xD5, 0x55)
    mag = np.where(pcm >= 0, pcm, -pcm - 1)
    seg = np.searchsorted(np.array([0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF]), mag)
    aval = (np.minimum(seg, 7) << 4) | (np.where(seg < 2, mag >> 1, mag >> np.maximum(seg, 1)) & 0x0F)
    aval = np.where(seg >= 8, 0x7F, aval)
    return (aval ^ mask).astype(np.uint8).tobytes()


DECODE = {PCMU: ulaw_decode, PCMA: alaw_decode}
ENCODE = {PCMU: ulaw_encode, PCMA: alaw_encode}


# ---------------------------------------------------------------- DTMF

EVENT_DIGITS = "0123456789*#ABCD"
_LOW, _HIGH = (697, 770, 852, 941), (1209, 1336, 1477, 1633)
_KEYS = ["123A", "456B", "789C", "*0#D"]


def dtmf_tone(digit: str, seconds: float = 0.12, sr: int = 8000, level: float = 0.25) -> np.ndarray:
    """A keypad tone (used by the offline fixtures and the self-test)."""
    r = next(i for i, row in enumerate(_KEYS) if digit in row)
    c = _KEYS[r].index(digit)
    t = np.arange(int(seconds * sr)) / sr
    return (level * (np.sin(2 * np.pi * _LOW[r] * t) + np.sin(2 * np.pi * _HIGH[c] * t)) / 2).astype(np.float32)


class InbandDtmf:
    """Goertzel detector over 8 kHz audio in 20 ms blocks: a digit needs both tones well above the rest of the
    spectrum for >= 40 ms, then a gap before the next one counts (speech does not pass the energy ratio)."""

    def __init__(self, sr: int = 8000):
        self.sr, self.n = sr, 160
        k = lambda f: 2 * np.cos(2 * np.pi * f / sr)
        self.coef = np.array([k(f) for f in _LOW + _HIGH])
        self.prev: Optional[str] = None
        self.run, self.gap, self.emitted = 0, 99, False
        self._buf = np.zeros(0, np.float32)

    def _power(self, x: np.ndarray) -> np.ndarray:
        s1 = np.zeros(len(self.coef))
        s2 = np.zeros(len(self.coef))
        for v in x:
            s0 = v + self.coef * s1 - s2
            s2, s1 = s1, s0
        return s1 * s1 + s2 * s2 - self.coef * s1 * s2

    def _block(self, x: np.ndarray) -> Optional[str]:
        energy = float(np.dot(x, x)) * len(x) / 2
        if energy < 1e-3:
            return None
        p = self._power(x.astype(np.float64))
        lo, hi = int(np.argmax(p[:4])), int(np.argmax(p[4:]))
        if p[lo] + p[4 + hi] < 0.5 * energy:                    # both tones carry most of the energy
            return None
        if sorted(p[:4])[-2] > 0.1 * p[lo] or sorted(p[4:])[-2] > 0.1 * p[4 + hi]:
            return None
        if not 0.25 < p[4 + hi] / max(p[lo], 1e-12) < 4:         # twist
            return None
        return _KEYS[lo][hi]

    def feed(self, x8k: np.ndarray) -> list[str]:
        out = []
        self._buf = np.concatenate([self._buf, x8k])
        while len(self._buf) >= self.n:
            blk, self._buf = self._buf[:self.n], self._buf[self.n:]
            d = self._block(blk)
            if d is not None and d == self.prev:
                self.run += 1
            else:
                self.run = 1 if d else 0
            if d is None:
                self.gap += 1
                if self.gap >= 2:
                    self.emitted = False
            else:
                self.gap = 0
            if d and self.run >= 2 and not self.emitted:
                out.append(d)
                self.emitted = True
            self.prev = d
        return out


# ---------------------------------------------------------------- RTP endpoint

class RtpEndpoint:
    """One call's media. `sink(pcm8k)` gets the caller's audio, `on_digit(d, method)` keypad digits, and
    `source(n)` is asked every 20 ms for n float samples at 8 kHz to send (silence keeps NAT pinholes open)."""

    def __init__(self, bind_ip: str, ports: tuple[int, int]):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        lo, hi = ports
        for p in random.sample(range(lo - lo % 2, hi + 1, 2), k=len(range(lo - lo % 2, hi + 1, 2))):
            try:
                self.sock.bind((bind_ip, p))
                break
            except OSError:
                continue
        else:
            self.sock.close()
            raise SipError("no free RTP port")
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self.remote: Optional[tuple[str, int]] = None
        self.allowed_ip: Optional[str] = None
        self.codec = PCMU
        self.dtmf_pt: Optional[int] = None
        self.sink: Callable[[np.ndarray], None] = lambda pcm: None
        self.source: Callable[[int], np.ndarray] = lambda n: np.zeros(n, np.float32)
        self.on_digit: Callable[[str, str], None] = lambda d, m: None
        self.inband = InbandDtmf()
        self.inband_enabled = False
        self.ssrc = random.getrandbits(32)
        self.seq, self.ts = random.getrandbits(16), random.getrandbits(32)
        self._last_event: Optional[int] = None
        self.received = self.sent = 0
        self.first_rx: Optional[float] = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self, remote_ip: str, remote_port: int, codec: int, dtmf_pt: Optional[int]) -> None:
        self.remote, self.allowed_ip, self.codec, self.dtmf_pt = (remote_ip, remote_port), remote_ip, codec, dtmf_pt
        self.inband_enabled = dtmf_pt is None
        if self._threads:
            return
        for target in (self._rx, self._tx):
            t = threading.Thread(target=target, daemon=True, name=f"rtp-{target.__name__}")
            t.start()
            self._threads.append(t)

    def _rx(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            if addr[0] != self.allowed_ip or len(data) < 12 or data[0] >> 6 != 2:
                continue                                          # not this call's media
            if self.remote != addr:
                self.remote = addr                                # symmetric RTP: latch onto the real source
            cc, pt = data[0] & 0x0F, data[1] & 0x7F
            off = 12 + 4 * cc
            if data[0] & 0x10 and len(data) >= off + 4:          # header extension
                off += 4 + 4 * struct.unpack("!H", data[off + 2:off + 4])[0]
            payload = data[off:]
            if data[0] & 0x20 and payload:                        # padding
                payload = payload[:-payload[-1]]
            self.received += 1
            self.first_rx = self.first_rx or time.monotonic()
            if self.dtmf_pt is not None and pt == self.dtmf_pt and len(payload) >= 4:
                ts = struct.unpack("!I", data[4:8])[0]
                event, end = payload[0], bool(payload[1] & 0x80)
                if end and ts != self._last_event and event < 16:  # the end packet is sent three times
                    self._last_event = ts
                    self.on_digit(EVENT_DIGITS[event], "rfc4733")
                continue
            if pt not in DECODE:
                continue
            pcm = DECODE[pt](payload)
            if self.inband_enabled:
                for d in self.inband.feed(pcm):
                    self.on_digit(d, "inband")
            self.sink(pcm)

    def _tx(self) -> None:
        n, nxt = 160, time.perf_counter()
        while not self._stop.is_set():
            nxt += 0.02
            frame = self.source(n)
            if self.remote:
                hdr = struct.pack("!BBHII", 0x80, self.codec, self.seq & 0xFFFF, self.ts & 0xFFFFFFFF, self.ssrc)
                try:
                    self.sock.sendto(hdr + ENCODE[self.codec](frame), self.remote)
                    self.sent += 1
                except OSError:
                    pass
                self.seq += 1
                self.ts += n
            delay = nxt - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            elif delay < -0.2:                                    # fell far behind (debugger, sleep): resync
                nxt = time.perf_counter()

    def close(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=1)
        self.sock.close()


# ---------------------------------------------------------------- the user agent

@dataclass
class Account:
    registrar: str                          # provider SIP server host (e.g. sip.netgsm.com.tr)
    port: int
    username: str
    password: str = field(repr=False)       # never printed or logged
    auth_username: Optional[str] = None
    domain: Optional[str] = None            # From/To domain; registrar host when None
    display: str = "Jarvis"


@dataclass
class Call:
    call_id: str
    direction: str                          # "outbound" / "inbound"
    local_tag: str
    remote_uri: str
    local_uri: str
    remote_tag: Optional[str] = None
    remote_target: Optional[str] = None     # Contact of the other side
    route: list[str] = field(default_factory=list)
    cseq: int = 1
    state: str = "calling"                 # calling, ringing, early, confirmed, ended
    rtp: Optional[RtpEndpoint] = None
    invite: Optional[SipMessage] = None     # our INVITE (outbound) or theirs (inbound)
    invite_dest: Optional[tuple[str, int]] = None
    peer: Optional[tuple[str, int]] = None
    caller: str = ""                        # inbound: the caller's number as signalled
    end_reason: str = ""
    sdp: str = ""
    dtmf_method: Optional[str] = None
    answered: Optional[threading.Event] = None   # set at 2xx (outbound) / ACK (inbound)
    ended: Optional[threading.Event] = None
    _ok200: Optional[dict] = None           # inbound: our 200 OK, resent until the ACK arrives


class UserAgent:
    """Event callbacks (all from the UA thread; keep them short):
      on_incoming(call) -> bool   accept (True: answer 200 OK) or refuse (486)
      on_answered(call)           2xx for our INVITE (outbound) / ACK for our 200 (inbound): media is live
      on_ended(call, reason)      reason: COMPLETED (BYE), BUSY, NO_ANSWER, FAILED, CANCELLED
      on_digit(call, digit, method)
    """

    def __init__(self, account: Account, bind_ip: str = "0.0.0.0", sip_port: int = 0,
                 rtp_ports: tuple[int, int] = (40000, 40200), codecs: Optional[list[int]] = None,
                 dtmf_pt: int = 101, allowed_hosts: Optional[list[str]] = None, register: bool = True,
                 register_expires: int = 300, keepalive_s: float = 25.0, public_ip: Optional[str] = None,
                 trusted_uri_user: bool = True):
        self.acct = account
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((bind_ip, sip_port))
        self.sock.settimeout(0.05)
        self.bind_ip, self.local_port = bind_ip, self.sock.getsockname()[1]
        self.rtp_ports, self.codecs, self.dtmf_pt = rtp_ports, codecs or [PCMU, PCMA], dtmf_pt
        self.registrar_addr = self._resolve(account.registrar, account.port)
        self.allowed = {self.registrar_addr[0]} | {self._resolve(h, 0)[0] for h in (allowed_hosts or [])}
        self.register_enabled, self.expires, self.keepalive_s = register, register_expires, keepalive_s
        self.contact_user = "jv" + secrets.token_hex(6)          # unguessable: inbound must target it
        self.public: tuple[str, int] = (public_ip or self._local_ip(), self.local_port)
        self.trusted_uri_user = trusted_uri_user
        self.registered = threading.Event()
        self.register_error: Optional[str] = None
        self.reg_until = 0.0
        self.calls: dict[str, Call] = {}
        self.on_incoming: Callable[[Call], bool] = lambda c: False
        self.on_answered: Callable[[Call], None] = lambda c: None
        self.on_ended: Callable[[Call, str], None] = lambda c, r: None
        self.on_digit: Callable[[Call, str, str], None] = lambda c, d, m: None
        self._pending: dict[tuple, dict] = {}                    # client transactions by (branch, method)
        self._answers: dict[tuple[str, str], tuple[bytes, tuple]] = {}   # server responses for retransmits
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._reg_cseq, self._reg_call_id, self._reg_tag = 0, secrets.token_hex(10), secrets.token_hex(4)
        self._next_reg = 0.0
        self._next_keepalive = 0.0
        self._reg_auth_tries = 0

    # -- plumbing
    @staticmethod
    def _resolve(host: str, port: int) -> tuple[str, int]:
        try:
            return socket.gethostbyname(host), port
        except OSError as e:
            raise SipError(f"cannot resolve {host}: {e}") from e

    def _local_ip(self) -> str:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(self.registrar_addr)
            ip = s.getsockname()[0]
            s.close()
            return ip
        except OSError:
            return "127.0.0.1"

    @property
    def domain(self) -> str:
        return self.acct.domain or self.acct.registrar

    @property
    def contact(self) -> str:
        return f"<sip:{self.contact_user}@{self.public[0]}:{self.public[1]};transport=udp>"

    def _via(self, branch: str) -> str:
        return f"SIP/2.0/UDP {self.public[0]}:{self.public[1]};rport;branch={branch}"

    def _send(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            self.sock.sendto(data, addr)
        except OSError as e:
            log.warning("sip send failed: %s", e)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="sip-ua")
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            for c in list(self.calls.values()):
                if c.state in ("confirmed",):
                    self.hangup(c)
            if self.register_enabled and self.registered.is_set():
                self._register(expires=0)
        time.sleep(0.05)
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        for c in list(self.calls.values()):
            if c.rtp:
                c.rtp.close()
        self.sock.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                data = None
            except OSError:
                if self._stop.is_set():
                    return
                data = None
            try:
                if data and data.strip():
                    msg = parse(data)
                    if msg is not None:
                        with self._lock:
                            self._dispatch(msg, addr)
                with self._lock:
                    self._timers()
            except Exception:  # noqa: BLE001 - one bad packet must never stop the line
                log.exception("sip loop error")

    def _timers(self) -> None:
        now = time.monotonic()
        if self.register_enabled and now >= self._next_reg:
            self._reg_auth_tries = 0                              # one fresh authentication attempt per cycle
            self._register()
            self._next_reg = now + max(30.0, self.expires * 0.8) if self.registered.is_set() else now + 30.0
        if self.register_enabled and self.keepalive_s and now >= self._next_keepalive:
            self._send(b"\r\n\r\n", self.registrar_addr)          # RFC 5626 CRLF keep-alive: NAT binding
            self._next_keepalive = now + self.keepalive_s
        for key, tx in list(self._pending.items()):
            if now >= tx["deadline"]:
                del self._pending[key]
                tx["on_timeout"]()
            elif now >= tx["next"]:
                self._send(tx["data"], tx["dest"])
                tx["interval"] = min(tx["interval"] * 2, 4.0)
                tx["next"] = now + tx["interval"]
        for c in list(self.calls.values()):
            ok = c._ok200
            if ok and now >= ok["next"]:
                if now > ok["deadline"]:
                    c._ok200 = None
                    self.hangup(c, reason="FAILED")
                else:
                    self._send(ok["data"], ok["dest"])
                    ok["interval"] = min(ok["interval"] * 2, 4.0)
                    ok["next"] = now + ok["interval"]

    def _client(self, msg: SipMessage, dest: tuple[str, int], on_response: Callable[[SipMessage], None],
                on_timeout: Callable[[], None], timeout: float = 32.0) -> None:
        branch = param(msg.get("via"), "branch")
        data = msg.encode()
        self._pending[(branch, msg.method)] = {             # a CANCEL shares its INVITE's branch
            "data": data, "dest": dest, "next": time.monotonic() + T1, "interval": T1,
            "deadline": time.monotonic() + timeout, "on_response": on_response, "on_timeout": on_timeout,
            "method": msg.method}
        self._send(data, dest)

    def _request(self, method: str, ruri: str, to: str, frm: str, call_id: str, cseq: int,
                 extra: Optional[list[tuple[str, str]]] = None, body: str = "", route: Optional[list[str]] = None,
                 branch: Optional[str] = None) -> SipMessage:
        m = SipMessage(f"{method} {ruri} SIP/2.0")
        m.headers = [("via", self._via(branch or "z9hG4bK" + secrets.token_hex(8))), ("max-forwards", "70")]
        m.headers += [("route", r) for r in (route or [])]
        m.headers += [("from", frm), ("to", to), ("call-id", call_id), ("cseq", f"{cseq} {method}"),
                      ("user-agent", USER_AGENT)]
        if method not in ("BYE", "CANCEL", "ACK"):
            m.headers.append(("contact", self.contact))
        m.headers += extra or []
        if body:
            m.headers.append(("content-type", "application/sdp"))
        m.body = body
        return m

    @staticmethod
    def _response(req: SipMessage, status: int, reason: str, to_tag: Optional[str] = None,
                  extra: Optional[list[tuple[str, str]]] = None, body: str = "", addr=None) -> SipMessage:
        r = SipMessage(f"SIP/2.0 {status} {reason}")
        for i, v in enumerate(req.all("via")):
            if i == 0 and addr is not None:                       # RFC 3581: tell the sender where it came from
                if param(v, "rport") is not None:
                    v = re.sub(r";rport(=[^;]*)?", f";rport={addr[1]}", v)
                if not re.search(r";received=", v):
                    v += f";received={addr[0]}"
            r.headers.append(("via", v))
        to = req.get("to") or ""
        if to_tag and param(to, "tag") is None:
            to += f";tag={to_tag}"
        r.headers += [("record-route", rr) for rr in req.all("record-route")]
        r.headers += [("from", req.get("from") or ""), ("to", to), ("call-id", req.call_id),
                      ("cseq", req.get("cseq") or ""), ("user-agent", USER_AGENT)]
        r.headers += extra or []
        if body:
            r.headers.append(("content-type", "application/sdp"))
        r.body = body
        return r

    # -- registration
    def _register(self, expires: Optional[int] = None, auth: Optional[str] = None) -> None:
        self._reg_cseq += 1
        aor = f"sip:{self.acct.username}@{self.domain}"
        extra = [("expires", str(self.expires if expires is None else expires)),
                 ("allow", "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO")]
        if auth:
            extra.append(("authorization", auth))
        m = self._request("REGISTER", f"sip:{self.domain}", f"<{aor}>", f"<{aor}>;tag={self._reg_tag}",
                          self._reg_call_id, self._reg_cseq, extra)
        self._client(m, self.registrar_addr, lambda r: self._on_register(r, m, expires), self._register_timeout,
                     timeout=8.0)

    def _register_timeout(self) -> None:
        self.registered.clear()
        self.register_error = "registrar did not answer"
        self._next_reg = time.monotonic() + 30.0

    def _on_register(self, r: SipMessage, req: SipMessage, expires: Optional[int]) -> None:
        if r.status < 200:
            return
        if r.status in (401, 407):
            ch = parse_challenge(r.get("www-authenticate") or r.get("proxy-authenticate") or "")
            self._reg_auth_tries += 1
            stale = ch.get("stale", "").lower() == "true"
            if self._reg_auth_tries > 2 or (req.get("authorization") and not stale):
                self.registered.clear()
                self.register_error = f"{r.status} authentication rejected"
                self._next_reg = time.monotonic() + 300.0             # do not hammer with a wrong password
                return
            auth = digest_authorization(ch, "REGISTER", f"sip:{self.domain}", self.acct.auth_username or
                                        self.acct.username, self.acct.password)
            self._register(expires, auth)
            return
        self._reg_auth_tries = 0
        if 200 <= r.status < 300:
            via = r.get("via") or ""
            rec, rport = param(via, "received"), param(via, "rport")
            seen = (rec or self.public[0], int(rport) if rport else self.public[1])
            if seen != self.public and expires != 0:              # behind NAT: re-register with the public address
                self.public = seen
                self._register(expires)
                return
            granted = param(next((c for c in r.all("contact") if self.contact_user in c), ""), "expires") or \
                r.get("expires")
            if granted and granted.isdigit() and int(granted) > 0:
                self.expires = min(self.expires, int(granted))
            self.register_error = None
            if expires == 0:
                self.registered.clear()
            else:
                self.registered.set()
        else:
            self.registered.clear()
            self.register_error = f"{r.status} {r.first.split(' ', 2)[-1]}"
            self._next_reg = time.monotonic() + (300.0 if r.status == 403 else 60.0)   # never hammer a refusal

    # -- outbound calls
    def invite(self, target_user: str) -> Call:
        call = Call(call_id=secrets.token_hex(12) + "@jarvis", direction="outbound", local_tag=secrets.token_hex(4),
                    remote_uri=f"sip:{target_user}@{self.domain}",
                    local_uri=f"sip:{self.acct.username}@{self.domain}")
        call.answered, call.ended = threading.Event(), threading.Event()
        call.rtp = RtpEndpoint(self.bind_ip, self.rtp_ports)
        call.sdp = sdp_build(self.public[0], call.rtp.port, self.codecs, self.dtmf_pt, random.getrandbits(31))
        with self._lock:
            self.calls[call.call_id] = call
            self._send_invite(call)
        return call

    def _send_invite(self, call: Call, auth: Optional[tuple[str, str]] = None) -> None:
        extra = [("allow", "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO"), ("supported", "replaces")]
        if auth:
            extra.append(auth)
        frm = f'"{self.acct.display}" <{call.local_uri}>;tag={call.local_tag}'
        m = self._request("INVITE", call.remote_uri, f"<{call.remote_uri}>", frm, call.call_id, call.cseq, extra,
                          body=call.sdp)
        call.invite, call.invite_dest = m, self.registrar_addr
        self._client(m, self.registrar_addr, lambda r: self._on_invite_response(call, r, m),
                     lambda: self._finish(call, "FAILED"), timeout=180.0)

    def _ack(self, call: Call, resp: SipMessage, invite: SipMessage) -> None:
        if 200 <= resp.status < 300:                               # ACK for 2xx: new transaction, to the Contact
            ack = self._request("ACK", call.remote_target or call.remote_uri, resp.get("to"), invite.get("from"),
                                call.call_id, invite.cseq[0], route=call.route)
            dest = self._route_dest(call)
        else:                                                      # ACK for an error: same branch, same hop
            ack = self._request("ACK", invite.uri, resp.get("to"), invite.get("from"), call.call_id, invite.cseq[0],
                                branch=param(invite.get("via"), "branch"))
            ack.headers = [(k, v) for k, v in ack.headers if k != "contact"]
            dest = call.invite_dest
        self._send(ack.encode(), dest)

    def _route_dest(self, call: Call) -> tuple[str, int]:
        uri = uri_of(call.route[0]) if call.route else (call.remote_target or call.remote_uri)
        if call.route and param(call.route[0], "lr") is None and ";lr" not in call.route[0]:
            uri = uri_of(call.route[0])
        host, port = host_port(uri)
        try:
            return socket.gethostbyname(host), port
        except OSError:
            return self.registrar_addr

    def _on_invite_response(self, call: Call, r: SipMessage, invite: SipMessage) -> None:
        if call.state == "ended" and r.status < 300:
            return
        if r.status < 200:
            if r.status in (180, 183) and call.state == "calling":
                call.state = "ringing"
            self._pending.get((param(invite.get("via"), "branch"), "INVITE"), {})["next"] = float("inf")  # stop retransmitting
            return
        self._pending.pop((param(invite.get("via"), "branch"), "INVITE"), None)
        if r.status in (401, 407):
            self._ack(call, r, invite)
            if invite.get("authorization") or invite.get("proxy-authorization"):
                return self._finish(call, "FAILED", "authentication rejected")
            ch = parse_challenge(r.get("www-authenticate") or r.get("proxy-authenticate") or "")
            hdr = "authorization" if r.status == 401 else "proxy-authorization"
            call.cseq += 1
            self._send_invite(call, (hdr, digest_authorization(ch, "INVITE", call.remote_uri, self.acct.auth_username
                                                               or self.acct.username, self.acct.password)))
            return
        if 200 <= r.status < 300:
            if call.state == "confirmed":                         # retransmitted 2xx: ACK again
                self._ack(call, r, invite)
                return
            call.remote_tag = param(r.get("to"), "tag")
            call.remote_target = uri_of(r.get("contact") or "") or call.remote_uri
            call.route = list(reversed(r.all("record-route")))
            self._ack(call, r, invite)
            if call.state == "cancelling":
                return self.hangup(call, reason="CANCELLED")
            try:
                offer = sdp_parse(r.body)
                codec = next(c for c in offer.codecs if c in self.codecs)
            except (SipError, StopIteration):
                return self.hangup(call, reason="FAILED")
            call.state = "confirmed"
            call.dtmf_method = "rfc4733" if offer.dtmf_pt is not None else None
            self._wire_media(call)
            call.rtp.start(offer.ip, offer.port, codec, offer.dtmf_pt)
            call.answered.set()
            self.on_answered(call)
            return
        self._ack(call, r, invite)
        reason = {486: "BUSY", 600: "BUSY", 603: "BUSY", 480: "NO_ANSWER", 408: "NO_ANSWER",
                  487: "NO_ANSWER" if call.end_reason in ("", "NO_ANSWER") else "CANCELLED"}.get(r.status, "FAILED")
        self._finish(call, reason, f"{r.status}")

    def cancel(self, call: Call, reason: str = "NO_ANSWER") -> None:
        """Stop ringing (ring timeout): CANCEL the INVITE; the 487 ends the call."""
        with self._lock:
            if call.state not in ("calling", "ringing"):
                return
            call.end_reason = reason
            call.state = "cancelling"
            inv = call.invite
            m = self._request("CANCEL", inv.uri, inv.get("to"), inv.get("from"), call.call_id, inv.cseq[0],
                              branch=param(inv.get("via"), "branch"))
            m.headers = [(k, v) for k, v in m.headers if k != "contact"]
            self._client(m, call.invite_dest, lambda r: None, lambda: self._finish(call, reason), timeout=8.0)

    # -- in-dialog
    def _dialog_request(self, call: Call, method: str, extra=None, body: str = "") -> SipMessage:
        call.cseq += 1
        local = f"<{call.local_uri}>;tag={call.local_tag}"
        if call.direction == "outbound":
            frm, to = f'"{self.acct.display}" ' + local, f"<{call.remote_uri}>;tag={call.remote_tag}"
        else:
            frm = local
            to = call.invite.get("from")
        return self._request(method, call.remote_target or call.remote_uri, to, frm, call.call_id, call.cseq,
                             extra, body, route=call.route)

    def hangup(self, call: Call, reason: str = "COMPLETED") -> None:
        with self._lock:
            if call.state == "ended":
                return
            if call.state in ("calling", "ringing"):
                return self.cancel(call, "CANCELLED")
            if call.state == "early" and call._ok200 is None:      # inbound, not answered yet: refuse
                self._send(self._response(call.invite, 486, "Busy Here", call.local_tag).encode(), call.peer)
                return self._finish(call, reason)
            call._ok200 = None                                     # answered (ACK may still be on its way): BYE
            m = self._dialog_request(call, "BYE")
            self._client(m, self._route_dest(call), lambda r: self._on_bye_response(call, r, m), lambda: None,
                         timeout=8.0)
            self._finish(call, reason)

    def _on_bye_response(self, call: Call, r: SipMessage, bye: SipMessage) -> None:
        """A challenged BYE is sent again with credentials once, so the operator really ends the call."""
        if r.status not in (401, 407) or bye.get("authorization") or bye.get("proxy-authorization"):
            return
        ch = parse_challenge(r.get("www-authenticate") or r.get("proxy-authenticate") or "")
        m = self._dialog_request(call, "BYE", [("authorization" if r.status == 401 else "proxy-authorization",
                                                digest_authorization(ch, "BYE", call.remote_target or call.remote_uri,
                                                                     self.acct.auth_username or self.acct.username,
                                                                     self.acct.password))])
        self._client(m, self._route_dest(call), lambda resp: None, lambda: None, timeout=8.0)

    def _finish(self, call: Call, reason: str, detail: str = "") -> None:
        if call.state == "ended":
            return
        call.state = "ended"
        call.end_reason = call.end_reason if call.end_reason in ("CANCELLED",) else reason
        call._ok200 = None
        if call.rtp:
            call.rtp.close()
        if call.ended:
            call.ended.set()
        self.calls.pop(call.call_id, None)
        log.info("call %s ended: %s %s", call.call_id[:8], call.end_reason, detail)
        self.on_ended(call, call.end_reason)

    # -- incoming requests
    def _trusted(self, msg: SipMessage, addr: tuple[str, int]) -> bool:
        return addr[0] in self.allowed

    def _reply(self, req: SipMessage, addr, status: int, reason: str, tag: Optional[str] = None, extra=None,
               body: str = "") -> bytes:
        data = self._response(req, status, reason, tag, extra, body, addr).encode()
        self._send(data, self._reply_dest(req, addr))
        return data

    @staticmethod
    def _reply_dest(req: SipMessage, addr) -> tuple[str, int]:
        return addr                                                # rport: answer where it came from

    def _dispatch(self, msg: SipMessage, addr: tuple[str, int]) -> None:
        if not msg.is_request:
            branch = param(msg.get("via"), "branch")
            tx = self._pending.get((branch, msg.cseq[1]))
            if tx and tx["method"] == msg.cseq[1]:
                if msg.status >= 200 and tx["method"] != "INVITE":
                    self._pending.pop((branch, msg.cseq[1]), None)
                tx["on_response"](msg)
            elif msg.cseq[1] == "INVITE" and 200 <= msg.status < 300 and msg.call_id in self.calls:
                c = self.calls[msg.call_id]                       # retransmitted 2xx after the transaction ended
                if c.invite is not None:
                    self._ack(c, msg, c.invite)
            return
        if not self._trusted(msg, addr):
            log.warning("sip request from untrusted %s refused", addr[0])
            if msg.method != "ACK":
                self._reply(msg, addr, 403, "Forbidden")
            return
        key = (param(msg.get("via"), "branch") or "", msg.method)
        if key in self._answers and msg.method not in ("ACK",):
            self._send(*self._answers[key])                       # retransmitted request: same answer
            return
        method = msg.method
        call = self.calls.get(msg.call_id)
        if method == "OPTIONS":
            self._reply(msg, addr, 200, "OK", extra=[("allow", "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO")])
        elif method == "INVITE" and call is None:
            self._incoming(msg, addr)
        elif method == "INVITE":                                   # re-INVITE: keep the same session
            data = self._reply(msg, addr, 200, "OK", call.local_tag, [("contact", self.contact)], call.sdp)
            self._answers[key] = (data, self._reply_dest(msg, addr))
            if msg.body:
                try:
                    o = sdp_parse(msg.body)
                    if call.rtp and o.ip != "0.0.0.0":
                        call.rtp.allowed_ip, call.rtp.remote = o.ip, (o.ip, o.port)
                except SipError:
                    pass
        elif method == "ACK":
            if call is not None and call._ok200:
                call._ok200 = None
                if call.state == "early":
                    call.state = "confirmed"
                    call.answered.set()
                    self.on_answered(call)
        elif method == "CANCEL":
            self._reply(msg, addr, 200, "OK")
            if call is not None and call.state == "early" and not call._ok200:
                self._send(self._response(call.invite, 487, "Request Terminated", call.local_tag, addr=addr).encode(),
                           call.peer)
                self._finish(call, "CANCELLED")
        elif method == "BYE":
            data = self._reply(msg, addr, 200 if call else 481, "OK" if call else "Call/Transaction Does Not Exist")
            self._answers[key] = (data, self._reply_dest(msg, addr))
            if call is not None:
                self._finish(call, "COMPLETED")
        elif method == "INFO":
            self._reply(msg, addr, 200 if call else 481, "OK" if call else "Call/Transaction Does Not Exist")
            m = re.search(r"Signal\s*=\s*([0-9*#A-D])", msg.body or "", re.I)
            if call is not None and m and (msg.get("content-type") or "").lower().startswith("application/dtmf"):
                self._digit(call, m.group(1).upper(), "info")
        elif method == "NOTIFY":
            self._reply(msg, addr, 200, "OK")
        else:
            self._reply(msg, addr, 501, "Not Implemented")

    def _incoming(self, msg: SipMessage, addr) -> None:
        if self.register_enabled and self.trusted_uri_user and user_of(msg.uri) != self.contact_user:
            self._reply(msg, addr, 404, "Not Found")              # not addressed to this registration
            return
        try:
            offer = sdp_parse(msg.body)
            codec = next(c for c in offer.codecs if c in self.codecs)
        except (SipError, StopIteration):
            self._reply(msg, addr, 488, "Not Acceptable Here")
            return
        call = Call(call_id=msg.call_id, direction="inbound", local_tag=secrets.token_hex(4),
                    remote_uri=uri_of(msg.get("from")), local_uri=uri_of(msg.get("to")),
                    remote_tag=param(msg.get("from"), "tag"), remote_target=uri_of(msg.get("contact") or "")
                    or uri_of(msg.get("from")), route=msg.all("record-route"), cseq=random.randint(1, 1000),
                    invite=msg, peer=addr, state="early")
        call.answered, call.ended = threading.Event(), threading.Event()
        call.caller = user_of(msg.get("p-asserted-identity") or "") or user_of(msg.get("from"))
        self._reply(msg, addr, 100, "Trying")
        try:
            call.rtp = RtpEndpoint(self.bind_ip, self.rtp_ports)
        except SipError:
            self._reply(msg, addr, 503, "Service Unavailable")
            return
        self.calls[call.call_id] = call
        if not self.on_incoming(call):
            self._send(self._response(msg, 486, "Busy Here", call.local_tag, addr=addr).encode(), addr)
            self._finish(call, "CANCELLED")
            return
        dtmf = offer.dtmf_pt if offer.dtmf_pt is not None else None
        call.sdp = sdp_build(self.public[0], call.rtp.port, [codec], dtmf, random.getrandbits(31))
        call.dtmf_method = "rfc4733" if dtmf is not None else None
        self._wire_media(call)
        call.rtp.start(offer.ip, offer.port, codec, dtmf)
        data = self._response(msg, 200, "OK", call.local_tag, [("contact", self.contact),
                                                               ("allow", "INVITE, ACK, CANCEL, BYE, OPTIONS, INFO")],
                              call.sdp, addr).encode()
        self._send(data, addr)
        call._ok200 = {"data": data, "dest": addr, "next": time.monotonic() + T1, "interval": T1,
                       "deadline": time.monotonic() + 32.0}

    # -- media wiring and DTMF policy
    def _wire_media(self, call: Call) -> None:
        call.rtp.on_digit = lambda d, m: self._digit(call, d, m)

    def _digit(self, call: Call, digit: str, method: str) -> None:
        if call.dtmf_method is None:
            call.dtmf_method = method                              # first method seen wins for this call
            if call.rtp and method != "inband":
                call.rtp.inband_enabled = False
        if method != call.dtmf_method:
            return
        self.on_digit(call, digit, method)


class CallAudio:
    """Glue between an RtpEndpoint and voice.PhoneAudioBridge (8 kHz float in both directions)."""

    def __init__(self, bridge, rtp: RtpEndpoint):
        self.bridge = bridge
        rtp.sink = bridge.feed_inbound_pcm
        rtp.source = bridge.pull_outbound_pcm


def wait_until(pred: Callable[[], bool], timeout: float, step: float = 0.01) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


__all__ = ["Account", "Call", "CallAudio", "InbandDtmf", "MediaOffer", "RtpEndpoint", "SipError", "SipMessage",
           "UserAgent", "digest_authorization", "dtmf_tone", "parse", "parse_challenge", "sdp_build", "sdp_parse",
           "ulaw_decode", "ulaw_encode", "alaw_decode", "alaw_encode"]
