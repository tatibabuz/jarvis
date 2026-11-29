"""Phase D — telephone approval and spoken status (brief §10, §14; owner directive 2026-10-19).

Provider-independent. A telephony provider (chosen and paid for by the owner; the Netgsm SIP adapter is
core/netgsm.py, active only with `provider: "netgsm"` and its credentials) only carries audio and keypad digits: it places calls, forwards an answered or inbound call, the digits
pressed and the call's end status to this engine, and renders its Prompts (Turkish speech plus "collect
N digits") in its own format. Every decision is made here, outside the model and outside the provider.

Workflows
  1. Inbound status: the owner calls Jarvis's number. The caller number must be the owner's registered
     number AND the owner's PIN must be entered (caller ID alone can be spoofed). Menu: 1 status of every
     project, 2 pending approvals (answer each), 3 remote requests, 9 hang up.
  2. Outbound authorization, PHONE FIRST (owner requirement 2026-10-19): every approval request is held
     for the phone while telephony is enabled (TelegramNotifier.send_approval -> defer_approval) and the
     next `tick` calls the registered number at once: no waiting period, no presence condition. PIN first;
     then the approval is read (project, operation, risk, reason, consequences, expiry) and answered with
     1 approve / 2 refuse / 3 send it to Telegram; approving a high-risk operation asks for the PIN again.
     A task that ended needing the owner's decision is called about as well.
     Telegram fallback: when a call is not answered, fails, fails authentication, is locked out, is left to
     Telegram or the approval is about to expire, the same approval is offered on Telegram with buttons
     carrying a fresh nonce (approvals.reissue_nonce). Phone retries stay bounded (`max_attempts`,
     `retry_after_s` apart, one call at a time). Telephony not enabled -> Telegram at once, as before.

Authentication and authorization
  - The approval answer goes through approvals.answer_verified(): the call must be authenticated (PIN),
    still live, and bound to that approval (outbound) or listing it (inbound); single use, expiry and
    status are checked in the same transaction as for Telegram, so the first valid answer on either
    channel is final and the other channel's answer is refused. Any risk level, high included.
  - PIN: scrypt hash with salt in Windows Credential Manager; constant-time check; `pin_attempts` per call;
    `lockout_after` failures within `lockout_s` lock phone authentication and alert Telegram.
  - The owner number lives only in Credential Manager; logs and audit carry a masked form.
  - Spoken text holds no secrets, diffs, logs, nonces or full paths.
No provider configured -> nothing is ever called and `serve`/Telegram work exactly as before.
"""
from __future__ import annotations
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Protocol

from pydantic import BaseModel

from . import approvals
from .audit import log_event
from .config import CONFIG_DIR
from .db import transaction
from .telegram import TelegramNotifier

PHONE_CONFIG = CONFIG_DIR / "phone.json"
LIVE = ("QUEUED", "RINGING", "IN_PROGRESS")
ENDED = ("COMPLETED", "NO_ANSWER", "BUSY", "FAILED", "AUTH_FAILED", "REJECTED_CALLER", "CANCELLED", "TIMEOUT")
LOCK_KEY = "phone_auth_lock"
RISK_TR = {"routine": "düşük", "elevated": "orta", "high": "yüksek"}
OPERATION_TR = {"commit_task": "kod değişikliklerini kaydetme"}     # spoken "commit task" is heard as "komik task"


class PhoneSettings(BaseModel):
    provider: Optional[str] = None             # None = telephony not configured: no call is ever placed
    decision_calls: bool = True                # also call when a task ended needing the owner's decision
    max_attempts: int = 2                      # calls per approval; Telegram is offered after the first failure
    retry_after_s: int = 120
    ring_timeout_s: int = 90                   # no provider status after this -> TIMEOUT
    max_call_s: int = 600
    min_remaining_s: int = 180                 # never call about an approval that is about to expire
    pin_attempts: int = 3
    lockout_after: int = 5
    lockout_s: int = 3600


def load_settings(path: Path = PHONE_CONFIG) -> PhoneSettings:
    return PhoneSettings.model_validate_json(path.read_text(encoding="utf-8")) if path.exists() else PhoneSettings()


class PhoneError(RuntimeError):
    pass


# ---------------------------------------------------------------- provider interface

class TelephonyProvider(Protocol):
    """Implemented per provider once the owner chooses one. Must verify the provider's webhook signature
    before calling on_answer/on_input/on_status, and must render Prompts (tr-TR speech, DTMF gather)."""
    name: str

    def place_call(self, to_number: str, call_id: str) -> str:
        """Start an outbound call; returns the provider's call id. Must not block until answered."""
        ...


@dataclass
class Prompt:
    say: list[str]
    gather_digits: int = 0                     # 0 = no input expected
    finish_on_hash: bool = False
    timeout_s: int = 10
    hangup: bool = False
    converse: bool = False                     # audio-capable provider: open the call's media stream and run
                                               # converse() (natural conversation) instead of keypad menus


# ---------------------------------------------------------------- owner identity (Credential Manager)

def _cred():
    from . import credentials as cr
    return cr


PHONE_OWNER_NUMBER = "phone_owner_number"
PHONE_PIN_HASH = "phone_pin_hash"


def normalize_number(n: str) -> str:
    digits = re.sub(r"[^\d+]", "", n or "")
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if not re.fullmatch(r"\+[1-9]\d{7,14}", digits):
        raise PhoneError("telefon numarası E.164 biçiminde olmalı (örn. +905551112233)")
    return digits


def mask(n: Optional[str]) -> str:
    return f"{n[:3]}…{n[-2:]}" if n and len(n) > 5 else "-"


def hash_pin(pin: str, salt: Optional[bytes] = None) -> str:
    if not re.fullmatch(r"\d{6,10}", pin or ""):
        raise PhoneError("PIN 6-10 haneli bir sayı olmalı")
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pin.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${h.hex()}"


def check_pin(pin: str, stored: Optional[str]) -> bool:
    if not stored or not re.fullmatch(r"\d{1,12}", pin or ""):
        return False
    try:
        _, n, r, p, salt, h = stored.split("$")
        got = hashlib.scrypt(pin.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), h)


@dataclass
class Identity:
    number: Optional[str]
    pin_hash: Optional[str]

    @property
    def configured(self) -> bool:
        return bool(self.number and self.pin_hash)


def load_identity() -> Identity:
    cr = _cred()
    return Identity(cr.get_credential(PHONE_OWNER_NUMBER), cr.get_credential(PHONE_PIN_HASH))


def store_identity(number: str, pin: str) -> None:
    cr = _cred()
    cr.set_credential(PHONE_OWNER_NUMBER, normalize_number(number))
    cr.set_credential(PHONE_PIN_HASH, hash_pin(pin))


# ---------------------------------------------------------------- context

@dataclass
class PhoneContext:
    settings: PhoneSettings = field(default_factory=PhoneSettings)
    provider: Optional[TelephonyProvider] = None
    identity: Identity = field(default_factory=lambda: Identity(None, None))
    notifier: Optional[TelegramNotifier] = None

    @property
    def enabled(self) -> bool:
        return self.provider is not None and self.identity.configured


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _audit(conn: sqlite3.Connection, event: str, project: Optional[str], details: dict) -> None:
    with transaction(conn):
        log_event(conn, event, project or "jarvis", details)


def _tg(ctx: PhoneContext, conn: sqlite3.Connection, key: str, title: str, lines: list[str]) -> None:
    if ctx.notifier:
        ctx.notifier.send(conn, key, title, lines)


def call_row(conn: sqlite3.Connection, call_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM phone_calls WHERE call_id = ?", (call_id,)).fetchone()
    if row is None:
        raise PhoneError(f"bilinmeyen çağrı {call_id}")
    return row


def _set(conn: sqlite3.Connection, call_id: str, **f: Any) -> None:
    f["updated_at"] = _now().isoformat()
    if "state" in f and not isinstance(f["state"], str):
        f["state"] = json.dumps(f["state"])
    with transaction(conn):
        conn.execute(f"UPDATE phone_calls SET {', '.join(f'{k} = ?' for k in f)} WHERE call_id = ?",
                     (*f.values(), call_id))


def _new_call(conn: sqlite3.Connection, direction: str, purpose: str, number: Optional[str], provider: str,
              approval_id: Optional[str] = None, task_run_id: Optional[str] = None, attempt: int = 1,
              status: str = "QUEUED") -> str:
    call_id, now = secrets.token_hex(8), _now().isoformat()
    with transaction(conn):
        conn.execute("INSERT INTO phone_calls(call_id, direction, purpose, approval_id, task_run_id, number_masked, "
                     "provider, attempt, status, authenticated, pin_failures, state, created_at, updated_at) VALUES "
                     "(?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, '{}', ?, ?)",
                     (call_id, direction, purpose, approval_id, task_run_id, mask(number), provider, attempt, status,
                      now, now))
        log_event(conn, "phone_call_created", "jarvis", {"call_id": call_id, "direction": direction,
                                                         "purpose": purpose, "approval_id": approval_id,
                                                         "task_run_id": task_run_id, "attempt": attempt,
                                                         "number": mask(number)})
    return call_id


# ---------------------------------------------------------------- lockout

def locked_until(conn: sqlite3.Connection, now: Optional[datetime] = None) -> Optional[str]:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (LOCK_KEY,)).fetchone()
    if not row:
        return None
    until = json.loads(row["value"]).get("until")
    return until if until and datetime.fromisoformat(until) > (now or _now()) else None


def _record_failure(conn: sqlite3.Connection, ctx: PhoneContext, call_id: str) -> None:
    now = _now()
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (LOCK_KEY,)).fetchone()
    st = json.loads(row["value"]) if row else {}
    window = [t for t in st.get("failures", []) if datetime.fromisoformat(t) > now - timedelta(
        seconds=ctx.settings.lockout_s)] + [now.isoformat()]
    st["failures"] = window
    if len(window) >= ctx.settings.lockout_after:
        st["until"] = (now + timedelta(seconds=ctx.settings.lockout_s)).isoformat()
    with transaction(conn):
        conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (LOCK_KEY, json.dumps(st)))
        log_event(conn, "phone_auth_failed", "jarvis", {"call_id": call_id, "recent_failures": len(window),
                                                        "locked_until": st.get("until")})
    _tg(ctx, conn, f"phone-authfail:{call_id}:{len(window)}", "Jarvis · telefon kimlik doğrulaması başarısız", [
        f"Çağrı {call_id}: yanlış PIN ({len(window)} son başarısızlık).",
        *([f"Telefonla doğrulama {st['until'][:16]} UTC'ye dek kilitlendi."] if st.get("until") else []),
        "Siz değilseniz numaranızı ve PIN'inizi değiştirin: python jarvis.py phone-setup"])


# ---------------------------------------------------------------- spoken content

def _approval_speech(a: sqlite3.Row) -> list[str]:
    left = max(0, int((datetime.fromisoformat(a["expires_at"]) - _now()).total_seconds() // 60))
    op = OPERATION_TR.get(a["operation"], a["operation"].replace("_", " "))
    return [f"Proje {a['project']}. İşlem {op}. Risk {RISK_TR.get(a['risk'], a['risk'])}.",
            f"Neden: {a['reason_tr'][:300]}", f"Sonuç: {a['consequences_tr'][:300]}",
            f"Onayın süresi yaklaşık {left} dakika içinde doluyor."]


def _approval_menu(a: sqlite3.Row, skip: bool = False) -> list[str]:
    third = "atlamak için 3" if skip else "Telegram'a göndermek için 3"
    warn = ["Bu işlem yüksek riskli; onaylarsanız PIN'iniz tekrar sorulur."] if a["risk"] == "high" else []
    return warn + [f"Onaylamak için 1, reddetmek için 2, {third}, tekrar dinlemek için 0'a basın."]


def status_speech(conn: sqlite3.Connection) -> list[str]:
    from .state import ProjectState
    lines = []
    ids = [r[0] for r in conn.execute("SELECT project_id FROM project_registry WHERE status = 'REGISTERED' "
                                      "ORDER BY project_id")] or ProjectState.all_ids(conn)
    for pid in ids:
        st = ProjectState.load(conn, pid)
        last = conn.execute("SELECT task_id, status FROM task_runs WHERE project = ? ORDER BY created_at DESC LIMIT 1",
                            (pid,)).fetchone()
        pend = conn.execute("SELECT COUNT(*) FROM approvals WHERE project = ? AND status = 'PENDING'", (pid,)).fetchone()[0]
        lines.append(f"Proje {pid}: sahiplik {OWNERSHIP_TR.get(st.ownership.value, st.ownership.value)}."
                     + (f" Son görev {last['task_id']}, durum {TASK_TR.get(last['status'], last['status'])}." if last else
                        " Henüz görev yok.") + (f" Bekleyen onay {pend}." if pend else ""))
    lines = lines or ["Kayıtlı proje yok."]
    pending = len(_pending_ids(conn))
    lines.append(f"Toplam bekleyen onay {pending}." if pending else "Bekleyen onay yok.")
    waits = conn.execute("SELECT COUNT(*) FROM task_runs WHERE status = 'PAUSED_LIMIT' AND resume_at IS NOT NULL").fetchone()[0]
    if waits:
        lines.append(f"Kullanım limiti nedeniyle bekleyen {waits} görev var.")
    return lines


def remote_speech(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute("SELECT * FROM remote_requests WHERE status IN ('NEW','NEEDS_INFO','HELD','PROPOSED','STARTING',"
                        "'RUNNING') ORDER BY created_at").fetchall()
    if not rows:
        return ["Açık uzaktan görev isteği yok."]
    return [f"İstek {' '.join(r['request_id'][:4])}, proje {r['project'] or 'belirsiz'}, durum "
            f"{REMOTE_TR.get(r['status'], r['status'])}." for r in rows]


OWNERSHIP_TR = {"HUMAN_ACTIVE": "sizde", "HANDOFF_OFFERED": "onay bekliyor", "JARVIS_AUTHORIZED": "Jarvis'e verildi",
                "JARVIS_RUNNING": "Jarvis çalışıyor", "WAITING_APPROVAL": "kararınızı bekliyor",
                "PAUSED_RATE_LIMIT": "kullanım limiti bekleniyor", "RETURN_REQUESTED": "size dönüyor",
                "BLOCKED": "durduruldu", "HANDOFF_READY": "iş bitti, devir bekliyor"}
TASK_TR = {"ACCEPTED": "kabul edildi", "BLOCKED": "karar gerekiyor", "STOPPED": "güvenlik durdurması",
           "PAUSED_LIMIT": "limit bekliyor", "FAILED": "başarısız", "RETURNED": "size döndü", "RUNNING": "çalışıyor",
           "AWAITING_APPROVAL": "onay bekliyor", "COMMITTED": "commit edildi", "REJECTED": "reddedildi",
           "INTERRUPTED": "kesintiye uğradı"}
REMOTE_TR = {"NEW": "hazırlanıyor", "NEEDS_INFO": "bilgi bekliyor", "HELD": "bekletiliyor", "PROPOSED": "onay bekliyor",
             "STARTING": "başlıyor", "RUNNING": "çalışıyor"}


# ---------------------------------------------------------------- the call engine

def _st(row: sqlite3.Row) -> dict:
    return json.loads(row["state"] or "{}")


def _ask_pin(prefix: list[str]) -> Prompt:
    return Prompt(prefix + ["Kimliğinizi doğrulamak için PIN kodunuzu girip kare tuşuna basın."],
                  gather_digits=12, finish_on_hash=True, timeout_s=15)


def _end(conn: sqlite3.Connection, call_id: str, status: str, outcome: str, say: list[str]) -> Prompt:
    _set(conn, call_id, status=status, outcome=outcome, ended_at=_now().isoformat(), state={"step": "done"})
    return Prompt(say, hangup=True)


def on_inbound(conn: sqlite3.Connection, ctx: PhoneContext, caller: str, provider_call_id: str) -> Prompt:
    """The provider forwards an inbound call (after verifying its own webhook signature)."""
    try:
        number = normalize_number(caller)
    except PhoneError:
        number = None
    call_id = _new_call(conn, "inbound", "status", number, ctx.provider.name if ctx.provider else "none",
                        status="IN_PROGRESS")
    _set(conn, call_id, provider_call_id=provider_call_id)
    if not ctx.identity.configured or number is None or not hmac.compare_digest(number, ctx.identity.number or ""):
        _audit(conn, "phone_caller_rejected", None, {"call_id": call_id, "number": mask(number)})
        _tg(ctx, conn, f"phone-caller:{call_id}", "Jarvis · yetkisiz arama reddedildi",
            [f"Çağrı {call_id}: kayıtlı olmayan numara ({mask(number)}). Hiçbir bilgi verilmedi."])
        return _end(conn, call_id, "REJECTED_CALLER", "caller not allowed", ["Bu numara yetkili değil. Hoşça kalın."])
    if locked_until(conn):
        return _end(conn, call_id, "AUTH_FAILED", "locked", ["Telefonla doğrulama geçici olarak kilitli. Hoşça kalın."])
    _set(conn, call_id, state={"step": "pin"})
    return _ask_pin(["Merhaba, ben Jarvis."])


def on_answer(conn: sqlite3.Connection, ctx: PhoneContext, call_id: str) -> Prompt:
    """An outbound call was answered."""
    row = call_row(conn, call_id)
    if row["status"] not in LIVE:
        return Prompt([], hangup=True)
    if locked_until(conn):
        return _end(conn, call_id, "AUTH_FAILED", "locked", ["Telefonla doğrulama geçici olarak kilitli. Hoşça kalın."])
    _set(conn, call_id, status="IN_PROGRESS", state={"step": "pin"})
    what = "Onayınız gereken bir işlem var." if row["purpose"] == "approval" else "Kararınız gereken bir görev var."
    return _ask_pin(["Merhaba, ben Jarvis.", what])


def _approval_row(conn: sqlite3.Connection, approval_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()


def _pending_ids(conn: sqlite3.Connection) -> list[str]:
    now = _now().isoformat()
    return [r[0] for r in conn.execute("SELECT approval_id FROM approvals WHERE status = 'PENDING' AND expires_at > ? "
                                       "ORDER BY created_at", (now,))]


MENU = ["Durum özeti için 1, bekleyen onaylar için 2, uzaktan görevler için 3, kapatmak için 9'a basın."]


def _after_auth(conn: sqlite3.Connection, ctx: PhoneContext, row: sqlite3.Row) -> Prompt:
    if getattr(ctx.provider, "audio", False):              # natural conversation (core/conversation.py)
        _set(conn, row["call_id"], state={"step": "conversation"})
        return Prompt(["Kimliğiniz doğrulandı."], converse=True)
    if row["purpose"] == "status":
        _set(conn, row["call_id"], state={"step": "menu"})
        return Prompt(["Kimliğiniz doğrulandı."] + MENU, gather_digits=1)
    if row["purpose"] == "decision":
        t = conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (row["task_run_id"],)).fetchone()
        _set(conn, row["call_id"], state={"step": "decision"})
        return Prompt(["Kimliğiniz doğrulandı.",
                       f"Proje {t['project']}, görev {t['task_id']}: {TASK_TR.get(t['status'], t['status'])}.",
                       "Ayrıntılar ve seçenekler Telegram'da. Devam etmek için /devam, kontrolü almak için /devral "
                       "komutunu kullanabilirsiniz.", "Tekrar dinlemek için 0, kapatmak için 9'a basın."], gather_digits=1)
    a = _approval_row(conn, row["approval_id"])
    if a is None or a["status"] != "PENDING" or datetime.fromisoformat(a["expires_at"]) <= _now():
        return _end(conn, row["call_id"], "COMPLETED", "approval no longer pending",
                    ["Kimliğiniz doğrulandı. Bu onay artık beklemiyor; başka işlem gerekmiyor. Hoşça kalın."])
    _set(conn, row["call_id"], state={"step": "approval", "approval_id": a["approval_id"]})
    return Prompt(["Kimliğiniz doğrulandı."] + _approval_speech(a) + _approval_menu(a), gather_digits=1)


def _decide(conn: sqlite3.Connection, ctx: PhoneContext, row: sqlite3.Row, approval_id: str,
            decision: str) -> tuple[bool, str]:
    call_id = row["call_id"]

    def verify(a: sqlite3.Row) -> Optional[str]:  # inside the approval transaction
        c = conn.execute("SELECT * FROM phone_calls WHERE call_id = ?", (call_id,)).fetchone()
        if c is None or not c["authenticated"] or c["status"] != "IN_PROGRESS":
            return "Çağrı doğrulanmamış."
        if (_now() - datetime.fromisoformat(c["created_at"])).total_seconds() > ctx.settings.max_call_s:
            return "Çağrı süresi doldu."
        if c["purpose"] == "approval" and c["approval_id"] != a["approval_id"]:
            return "Bu çağrı başka bir onay için."
        if c["purpose"] not in ("approval", "status"):
            return "Bu çağrı onay vermez."
        return None
    ok, msg = approvals.answer_verified(conn, approval_id, "approve" if decision == "approve" else "reject",
                                        f"phone:{call_id}", "phone", verify)
    _audit(conn, "phone_approval_answer", None, {"call_id": call_id, "approval_id": approval_id,
                                                 "decision": decision, "accepted": ok, "message": msg})
    _tg(ctx, conn, f"phone-answer:{call_id}:{approval_id}", "Jarvis · telefonla yanıtlanan onay",
        [f"Onay {approval_id}: {msg} (telefon, çağrı {call_id})"])
    return ok, msg


def on_input(conn: sqlite3.Connection, ctx: PhoneContext, call_id: str, digits: str) -> Prompt:
    """Digits pressed during the call ('' = gather timed out)."""
    row = call_row(conn, call_id)
    if row["status"] != "IN_PROGRESS":
        return Prompt([], hangup=True)
    if (_now() - datetime.fromisoformat(row["created_at"])).total_seconds() > ctx.settings.max_call_s:
        p = _end(conn, call_id, "COMPLETED", "max call duration", ["Çağrı süresi doldu. Hoşça kalın."])
        _unsettled(conn, ctx, call_row(conn, call_id), "çağrı süresi doldu")
        return p
    digits = (digits or "").strip().rstrip("#")
    if not re.fullmatch(r"[0-9*]{0,12}", digits):
        digits = ""
    st = _st(row)
    step = st.get("step")
    if step == "pin":
        if check_pin(digits, ctx.identity.pin_hash) and not locked_until(conn):
            _set(conn, call_id, authenticated=1)
            _audit(conn, "phone_authenticated", None, {"call_id": call_id, "direction": row["direction"]})
            return _after_auth(conn, ctx, call_row(conn, call_id))
        fails = row["pin_failures"] + 1
        _set(conn, call_id, pin_failures=fails)
        _record_failure(conn, ctx, call_id)
        if fails >= ctx.settings.pin_attempts or locked_until(conn):
            p = _end(conn, call_id, "AUTH_FAILED", "pin failed", ["Doğrulama başarısız. Hoşça kalın."])
            _unsettled(conn, ctx, call_row(conn, call_id), "PIN doğrulanamadı")
            return p
        return _ask_pin(["PIN hatalı."])
    if not row["authenticated"]:
        return _end(conn, call_id, "AUTH_FAILED", "input before authentication", ["Hoşça kalın."])
    if step == "conversation":                              # keypad digits belong to the media stream now
        return Prompt([])
    if step == "menu":
        if digits == "1":
            return Prompt(status_speech(conn) + MENU, gather_digits=1)
        if digits == "2":
            queue = _pending_ids(conn)
            if not queue:
                return Prompt(["Bekleyen onay yok."] + MENU, gather_digits=1)
            return _read_queue(conn, call_id, queue, 0, [f"{len(queue)} bekleyen onay var."])
        if digits == "3":
            return Prompt(remote_speech(conn) + MENU, gather_digits=1)
        if digits == "9":
            return _end(conn, call_id, "COMPLETED", "owner hung up", ["Hoşça kalın."])
        return Prompt(MENU, gather_digits=1)
    if step == "decision":
        if digits == "0":
            return _after_auth(conn, ctx, row)
        return _end(conn, call_id, "COMPLETED", "decision call heard", ["Hoşça kalın."])
    if step in ("approval", "queue"):
        aid = st.get("approval_id") if step == "approval" else st["queue"][st["idx"]]
        a = _approval_row(conn, aid)
        if st.get("confirm"):                       # high-risk approval: the PIN again, nothing else
            if st["confirm"] != aid or not check_pin(digits, ctx.identity.pin_hash) or locked_until(conn):
                _set(conn, call_id, pin_failures=row["pin_failures"] + 1)
                _record_failure(conn, ctx, call_id)
                p = _end(conn, call_id, "AUTH_FAILED", "high-risk confirmation failed",
                         ["Doğrulama başarısız; işlem onaylanmadı. Hoşça kalın."])
                _unsettled(conn, ctx, call_row(conn, call_id), "yüksek riskli onay doğrulanamadı")
                return p
            st.pop("confirm")
            _set(conn, call_id, state=st)
            digits = "1"
        elif digits == "1" and a is not None and a["risk"] == "high":
            _set(conn, call_id, state={**st, "confirm": aid})
            return _ask_pin(["Yüksek riskli işlemi onaylamak üzeresiniz."])
        if digits == "0":
            return Prompt(_approval_speech(a) + _approval_menu(a, step == "queue"), gather_digits=1)
        if digits in ("1", "2"):
            ok, msg = _decide(conn, ctx, row, aid, "approve" if digits == "1" else "reject")
            if step == "approval":
                return _end(conn, call_id, "COMPLETED", f"{'approve' if digits == '1' else 'reject'}:{ok}",
                            [msg, "Hoşça kalın."])
            if not ok and (a := _approval_row(conn, aid)) is not None and a["status"] == "PENDING":
                return Prompt([msg] + _approval_menu(a, skip=True), gather_digits=1)   # stay on this approval
            return _read_queue(conn, call_id, st["queue"], st["idx"] + 1, [msg])
        if digits == "3":
            if step == "approval":
                p = _end(conn, call_id, "COMPLETED", "left to Telegram",
                         ["Onay Telegram'a gönderiliyor. Hoşça kalın."])
                _unsettled(conn, ctx, call_row(conn, call_id), "sahibi Telegram'a gönderdi")
                return p
            return _read_queue(conn, call_id, st["queue"], st["idx"] + 1, [])
        return Prompt(_approval_menu(a, step == "queue"), gather_digits=1)
    return _end(conn, call_id, "COMPLETED", "unknown step", ["Hoşça kalın."])


def _read_queue(conn: sqlite3.Connection, call_id: str, queue: list[str], idx: int, prefix: list[str]) -> Prompt:
    while idx < len(queue):
        a = _approval_row(conn, queue[idx])
        if a is not None and a["status"] == "PENDING" and datetime.fromisoformat(a["expires_at"]) > _now():
            _set(conn, call_id, state={"step": "queue", "queue": queue, "idx": idx})
            return Prompt(prefix + [f"Onay {idx + 1}."] + _approval_speech(a) + _approval_menu(a, skip=True),
                          gather_digits=1)
        idx += 1
    _set(conn, call_id, state={"step": "menu"})
    return Prompt(prefix + ["Başka bekleyen onay yok."] + MENU, gather_digits=1)


def on_status(conn: sqlite3.Connection, ctx: PhoneContext, call_id: str, status: str) -> None:
    """Final call status from the provider: COMPLETED, NO_ANSWER, BUSY or FAILED."""
    row = call_row(conn, call_id)
    status = status if status in ENDED else "FAILED"
    if row["status"] in ENDED:
        return
    _set(conn, call_id, status=status, ended_at=_now().isoformat(),
         outcome=row["outcome"] or ("hung up before finishing" if status == "COMPLETED" else status.lower()))
    _audit(conn, "phone_call_ended", None, {"call_id": call_id, "status": status})
    _unsettled(conn, ctx, call_row(conn, call_id), "arama yanıtsız" if status != "COMPLETED" else "arama yarıda kaldı")


# ---------------------------------------------------------------- phone first, Telegram fallback

def _netgsm() -> Optional[TelephonyProvider]:
    from . import netgsm
    return netgsm.shared()


def _netgsm_ready() -> bool:
    from . import netgsm
    return netgsm.configured()


ADAPTERS: dict[str, Callable[[], TelephonyProvider]] = {"netgsm": _netgsm}   # provider name -> adapter factory
ADAPTER_READY: dict[str, Callable[[], bool]] = {"netgsm": _netgsm_ready}    # its credentials are stored
DEFER_PREFIX = "phone_first:"


def phone_first_active() -> bool:
    """Telephony is the first authorization channel only with a configured, shipped adapter whose credentials
    are stored, and a stored owner identity. Anything else (including an unreadable config) -> approvals go to
    Telegram at once."""
    try:
        s = load_settings()
        return bool(s.provider and s.provider in ADAPTERS and ADAPTER_READY.get(s.provider, lambda: True)()
                    and load_identity().configured)
    except Exception:  # noqa: BLE001 - never let telephony configuration block an approval request
        return False


def defer_approval(conn: sqlite3.Connection, approval_id: str, title: str, lines: list[str]) -> bool:
    """Called by TelegramNotifier.send_approval. True = held for the phone call (the next tick places it)."""
    if not phone_first_active():
        return False
    with transaction(conn):
        conn.execute("INSERT OR IGNORE INTO kv(key, value) VALUES (?, ?)",
                     (DEFER_PREFIX + approval_id, json.dumps({"title": title, "lines": lines, "released": False})))
        log_event(conn, "phone_first_hold", "jarvis", {"approval_id": approval_id})
    return True


def _deferred(conn: sqlite3.Connection) -> list[str]:
    return [r["key"][len(DEFER_PREFIX):] for r in conn.execute("SELECT key, value FROM kv WHERE key LIKE ?",
                                                                 (DEFER_PREFIX + "%",))
            if not json.loads(r["value"]).get("released")]


def release_to_telegram(conn: sqlite3.Connection, ctx: PhoneContext, approval_id: str, reason: str) -> bool:
    """Offer a held approval on Telegram: the original request with buttons and a fresh nonce. Once.
    True = it is now offered on Telegram."""
    key = DEFER_PREFIX + approval_id
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    rec = json.loads(row["value"]) if row else None
    if rec is None or rec.get("released") or ctx.notifier is None:
        return False
    nonce = approvals.reissue_nonce(conn, approval_id)     # None: answered or expired meanwhile
    if nonce is not None:
        delivered = ctx.notifier.send_approval(conn, approval_id, nonce, rec["title"],
                                               [f"Telefonla sonuçlanmadı ({reason}); onay burada:"] + rec["lines"],
                                               phone_first=False)
        if not delivered and ctx.notifier.configured:
            return False                                    # Telegram down: the next tick tries again
    rec["released"] = True
    with transaction(conn):
        conn.execute("UPDATE kv SET value = ? WHERE key = ?", (json.dumps(rec), key))
        log_event(conn, "phone_fallback_telegram", "jarvis", {"approval_id": approval_id, "reason": reason,
                                                              "offered": nonce is not None})
    return nonce is not None


def fallback(conn: sqlite3.Connection, ctx: PhoneContext, purpose: str, subject: str, reason: str,
             call_id: Optional[str] = None) -> None:
    """Telegram is the fallback for everything a call could not settle: a held approval is offered there
    with its buttons; otherwise (already on Telegram, or a task decision) one notice per subject."""
    if purpose == "approval":
        if release_to_telegram(conn, ctx, subject, reason):
            return
        if conn.execute("SELECT 1 FROM kv WHERE key = ?", (DEFER_PREFIX + subject,)).fetchone():
            return                                          # already offered on Telegram, or the next tick retries
        a = _approval_row(conn, subject)
        if a is None or a["status"] != "PENDING":
            return
    with transaction(conn):
        cur = conn.execute("INSERT OR IGNORE INTO kv(key, value) VALUES (?, ?)",
                           (f"phone_fallback:{subject}", _now().isoformat()))
    if cur.rowcount == 0:
        return
    if purpose == "approval":
        lines = [f"Telefonla sonuçlanmadı ({reason}).",
                 f"Onay {subject} · {a['project']} · {a['operation']} Telegram'da bekliyor: onay mesajındaki "
                 "düğmeleri kullanın (/onaylar)."]
    else:
        lines = [f"Telefonla ulaşılamadı ({reason}). Görev çalıştırması {subject} kararınızı bekliyor "
                 "(/takip, /devam, /devral)."]
    _audit(conn, "phone_fallback_telegram", None, {"call_id": call_id, "subject": subject, "reason": reason})
    _tg(ctx, conn, f"phone-fallback:{subject}", "Jarvis · telefon yerine Telegram", lines)


def _settled(c: sqlite3.Row) -> bool:
    return (c["outcome"] or "").startswith(("approve:True", "reject:True")) or c["outcome"] in (
        "decision call heard", "approval no longer pending") or (c["purpose"] == "decision" and bool(c["authenticated"]))


def _unsettled(conn: sqlite3.Connection, ctx: PhoneContext, row: sqlite3.Row, reason: str) -> None:
    """An outbound call ended without settling its subject: Telegram takes over (phone retries may follow)."""
    if row["direction"] != "outbound" or _settled(row):
        return
    if row["purpose"] == "approval":
        fallback(conn, ctx, "approval", row["approval_id"], reason, row["call_id"])
    elif row["purpose"] == "decision":
        fallback(conn, ctx, "decision", row["task_run_id"], reason, row["call_id"])


def _subjects(conn: sqlite3.Connection, ctx: PhoneContext, now: datetime) -> list[tuple[str, str, str]]:
    out = [("approval", a["approval_id"], a["project"]) for a in conn.execute(
        "SELECT * FROM approvals WHERE status = 'PENDING' AND expires_at > ? ORDER BY created_at",
        (now.isoformat(),)).fetchall()]
    if ctx.settings.decision_calls:
        from .ownership import OwnershipState as O
        from .state import ProjectState
        since = (now - timedelta(days=1)).isoformat()
        for t in conn.execute("SELECT * FROM task_runs WHERE status IN ('BLOCKED','STOPPED','FAILED','INTERRUPTED') "
                              "AND updated_at >= ? ORDER BY updated_at", (since,)).fetchall():
            latest = conn.execute("SELECT task_run_id FROM task_runs WHERE project = ? ORDER BY created_at DESC, "
                                  "rowid DESC LIMIT 1", (t["project"],)).fetchone()[0]
            if latest == t["task_run_id"] and ProjectState.load(conn, t["project"]).ownership in (
                    O.WAITING_APPROVAL, O.BLOCKED):
                out.append(("decision", t["task_run_id"], t["project"]))
    return out


def escalate(conn: sqlite3.Connection, ctx: PhoneContext, now: Optional[datetime] = None) -> list[str]:
    """One `tick` pass: call the owner about every pending approval (and decision) at once, one live call
    at a time, and hand Telegram whatever the phone cannot settle. Without telephony nothing is called and
    every held approval goes to Telegram immediately."""
    now = now or _now()
    s, out = ctx.settings, []
    if not ctx.enabled:
        for aid in _deferred(conn):
            if release_to_telegram(conn, ctx, aid, "telefon kullanılamıyor"):
                out.append(f"onay {aid}: Telegram'a gönderildi (telefon kullanılamıyor)")
        return out
    for c in conn.execute(f"SELECT * FROM phone_calls WHERE status IN ({','.join('?' * len(LIVE))})", LIVE).fetchall():
        age = (now - datetime.fromisoformat(c["updated_at"])).total_seconds()
        limit = s.ring_timeout_s if c["status"] in ("QUEUED", "RINGING") else s.max_call_s
        if age > limit:
            _set(conn, c["call_id"], status="TIMEOUT", ended_at=now.isoformat(), outcome="no provider status")
            _audit(conn, "phone_call_ended", None, {"call_id": c["call_id"], "status": "TIMEOUT"})
            _unsettled(conn, ctx, call_row(conn, c["call_id"]), "arama zaman aşımı")
    live = bool(conn.execute(f"SELECT 1 FROM phone_calls WHERE status IN ({','.join('?' * len(LIVE))})",
                             LIVE).fetchone())
    for purpose, subject, project in _subjects(conn, ctx, now):
        col = "approval_id" if purpose == "approval" else "task_run_id"
        calls = conn.execute(f"SELECT * FROM phone_calls WHERE direction = 'outbound' AND {col} = ? ORDER BY created_at",
                             (subject,)).fetchall()
        if any(_settled(c) or c["outcome"] == "left to Telegram" or c["status"] == "AUTH_FAILED" for c in calls):
            continue                                            # settled, sent to Telegram, or auth failed
        if any(c["status"] in LIVE for c in calls):
            continue
        if calls:                                               # an earlier call failed: Telegram has it too
            fallback(conn, ctx, purpose, subject, "arama yanıtsız", calls[-1]["call_id"])
        if len(calls) >= s.max_attempts or live:
            continue
        if calls and (now - datetime.fromisoformat(calls[-1]["updated_at"])).total_seconds() < s.retry_after_s:
            continue
        if locked_until(conn, now):
            fallback(conn, ctx, purpose, subject, "telefon doğrulaması kilitli")
            continue
        if purpose == "approval":
            a = _approval_row(conn, subject)
            if datetime.fromisoformat(a["expires_at"]) - now <= timedelta(seconds=s.min_remaining_s):
                fallback(conn, ctx, purpose, subject, "onay süresi dolmak üzere")
                continue
        call_id = _new_call(conn, "outbound", purpose, ctx.identity.number, ctx.provider.name,
                            approval_id=subject if purpose == "approval" else None,
                            task_run_id=subject if purpose == "decision" else None, attempt=len(calls) + 1)
        try:
            pcid = ctx.provider.place_call(ctx.identity.number, call_id)
            _set(conn, call_id, status="RINGING", provider_call_id=pcid)
            out.append(f"arama {call_id}: {purpose} {subject} (deneme {len(calls) + 1})")
            live = True
        except Exception as e:  # noqa: BLE001 - recorded; Telegram takes over
            _set(conn, call_id, status="FAILED", ended_at=now.isoformat(), outcome=f"provider error: {type(e).__name__}")
            _audit(conn, "phone_call_ended", project, {"call_id": call_id, "status": "FAILED",
                                                       "error": str(e)[:200]})
            fallback(conn, ctx, purpose, subject, "arama başlatılamadı", call_id)
            out.append(f"arama {call_id}: başarısız ({type(e).__name__})")
    return out


def context(notifier: Optional[TelegramNotifier] = None, providers: Optional[dict] = None) -> PhoneContext:
    """Runtime context: settings from config/phone.json, identity from Credential Manager. `providers` maps a
    configured name to an adapter (factory or instance); a factory may return None (adapter not usable in
    this process), which leaves telephony disabled. An adapter with `bind` gets the context it serves."""
    s = load_settings()
    ident = load_identity() if s.provider else Identity(None, None)
    factory = (ADAPTERS if providers is None else providers).get(s.provider) if s.provider else None
    provider = factory() if callable(factory) and not hasattr(factory, "place_call") else factory
    ctx = PhoneContext(settings=s, provider=provider, identity=ident, notifier=notifier)
    if provider is not None and hasattr(provider, "bind"):
        provider.bind(ctx)
    return ctx


# ---------------------------------------------------------------- natural conversation on a call

def _opening(conn: sqlite3.Connection, row: sqlite3.Row) -> list[str]:
    if row["purpose"] == "approval":
        a = _approval_row(conn, row["approval_id"])
        if a is None or a["status"] != "PENDING" or datetime.fromisoformat(a["expires_at"]) <= _now():
            return ["Kimliğiniz doğrulandı, efendim. Aradığım onay artık beklemiyor; yine de sorularınızı yanıtlayabilirim."]
        return (["Kimliğiniz doğrulandı, efendim. Sizi bir onay için arıyorum."] + _approval_speech(a) +
                ["Sorularınızı yanıtlayabilirim. Karar verdiğinizde açıkça onaylıyorum ya da reddediyorum deyin."])
    if row["purpose"] == "decision":
        t = conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (row["task_run_id"],)).fetchone()
        return [f"Kimliğiniz doğrulandı, efendim. {t['project']} projesindeki {t['task_id']} görevi kararınızı "
                f"bekliyor: {TASK_TR.get(t['status'], t['status'])}. Ne olduğunu sorabilirsiniz; devam ya da devralma "
                "kararını Telegram'dan verirsiniz."]
    return ["Kimliğiniz doğrulandı, efendim. Sizi dinliyorum."]


def converse(conn: sqlite3.Connection, ctx: PhoneContext, call_id: str, transport, engines, vs=None,
             responder=None):
    """Natural spoken conversation on a PIN-authenticated live call (after on_input returned converse=True).
    `transport` is the call's audio (voice.PhoneAudioBridge), `engines` = (stt, tts, vad). Decisions still go
    through _decide (approvals.answer_verified bound to this call); HIGH-risk approval asks for the PIN again on
    the keypad. Returns the loop statistics."""
    from . import conversation as cv
    from . import voice as vc
    vs = vs or vc.load_settings()
    row = call_row(conn, call_id)
    if not row["authenticated"] or row["status"] != "IN_PROGRESS":
        raise PhoneError("konuşma yalnız doğrulanmış, süren bir çağrıda başlar")
    stt, tts, vad = engines
    loop = vc.VoiceLoop(transport, stt, tts, vad, vs)

    def ask_pin(prompt: str, lang: str) -> str:
        loop.speak(prompt, lang)
        return transport.read_digits(12, 20)

    def check(digits: str) -> bool:
        if check_pin(digits, ctx.identity.pin_hash) and not locked_until(conn):
            _audit(conn, "phone_high_risk_pin", None, {"call_id": call_id, "ok": True})
            return True
        _set(conn, call_id, pin_failures=call_row(conn, call_id)["pin_failures"] + 1)
        _record_failure(conn, ctx, call_id)
        return False

    def decide(aid: str, decision: str) -> tuple[bool, str]:
        return _decide(conn, ctx, call_row(conn, call_id), aid, decision)

    def alive() -> bool:
        c = call_row(conn, call_id)
        return c["status"] == "IN_PROGRESS" and (_now() - datetime.fromisoformat(c["created_at"])).total_seconds() \
            <= ctx.settings.max_call_s

    channel = cv.AuthChannel(can_decide=True, decide=decide, ask_pin=ask_pin, check_pin=check,
                             focus_approval=row["approval_id"] if row["purpose"] == "approval" else None)
    dlg = cv.Dialogue(conn, vs, channel, responder=responder, alive=alive,
                      opening_text=lambda d: vc.Reply(" ".join(_opening(conn, row)), "tr"))
    _audit(conn, "phone_conversation_started", None, {"call_id": call_id, "purpose": row["purpose"]})
    stats = loop.run(dlg)
    decided = [e for e in dlg.log if e["event"] == "decided"]
    pin_failed = any(e["event"] == "pin_failed" for e in dlg.log)
    outcome = (f"{decided[-1]['decision']}:{decided[-1]['accepted']}" if decided else
               "high-risk confirmation failed" if pin_failed else "conversation ended")
    _audit(conn, "phone_conversation_ended", None, {
        "call_id": call_id, "turns": stats.turns, "interruptions": stats.interruptions, "outcome": outcome,
        "events": [{k: v for k, v in e.items() if k != "text"} for e in dlg.log]})
    if call_row(conn, call_id)["status"] == "IN_PROGRESS":
        _end(conn, call_id, "AUTH_FAILED" if pin_failed else "COMPLETED", outcome, [])
    _unsettled(conn, ctx, call_row(conn, call_id), "telefonda karar verilmedi")
    transport.hangup() if hasattr(transport, "hangup") else None
    return stats


# ---------------------------------------------------------------- local simulation (no provider, no cost)

class ConsoleProvider:
    """Stands in for a provider when the owner tries the dialogue locally (`jarvis.py phone-simulate`)."""
    name = "console"

    def __init__(self):
        self.placed: list[tuple[str, str]] = []

    def place_call(self, to_number: str, call_id: str) -> str:
        self.placed.append((mask(to_number), call_id))
        return f"console-{call_id}"
