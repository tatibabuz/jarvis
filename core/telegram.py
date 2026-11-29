"""Dedicated development-control Telegram bot.

Separate bot token from any other bot on this machine. Messages are in
Turkish, HTML-escaped, redacted, and deduplicated via the notifications
table so a crash/retry never sends the same event twice.

Phase B inbound: approval buttons (callback_query) are accepted only from allowlisted
user IDs in a private chat, and are passed to core.approvals.answer(), which enforces the
nonce, single use and expiry. Phase C5 (G4): text commands from the same allowlisted user in the
same chat are answered by a command handler (core/tg_commands.py); a command can inform, select a
project or hand control back to the human, but it can never approve anything (only buttons
carrying the single-use nonce can). Plain text from the owner goes to the same handler as a remote task
request or a clarification answer (core/remote.py); text is never an approval either. Every approval message carries a standard header: project,
operation, risk, reason, consequences and expiry, taken from the stored approval itself. The update offset is stored durably so an update is never
processed twice. The bot only polls outbound (getUpdates); no webhook and no listening port.

The bot token is part of every Bot API URL, so: httpx/httpcore request logging is silenced, and
transport errors are re-raised as TelegramError without the URL.
"""
from __future__ import annotations
import html
import json
import logging
import sqlite3
from datetime import datetime, timezone

import httpx

from .redact import redact

API = "https://api.telegram.org/bot{token}/{method}"
# In an approval's lines: what follows is the technical record (the plain-language part comes before it)
DETAILS = "— Ayrıntılar (teknik) —"

# httpx logs "HTTP Request: POST <url>" at INFO; the URL contains the bot token.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)


class TelegramError(RuntimeError):
    """Transport/API failure. The message never contains the request URL (it holds the token)."""


class TelegramNotifier:
    def __init__(self, token: str | None, chat_id: str | None, http: httpx.Client | None = None):
        self.token = token or ""
        self.chat_id = chat_id or ""
        # (conn, title, lines, approval) -> plain lines or None (core/humanize.py); None = messages as written
        self.humanize = None
        self.http = http or httpx.Client(timeout=40)

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def _call(self, method: str, data: dict, files: dict | None = None) -> dict:
        try:
            r = self.http.post(API.format(token=self.token, method=method), data=data,
                               **({"files": files} if files else {}))
            return r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise TelegramError(f"Telegram {method} failed: {type(e).__name__}") from None

    def check(self) -> dict:
        """getMe + getWebhookInfo. Polling-only: a configured webhook is reported as a problem."""
        me = self._call("getMe", {})
        hook = self._call("getWebhookInfo", {})
        return {"ok": bool(me.get("ok")), "error": me.get("description"),
                "bot_username": (me.get("result") or {}).get("username"),
                "bot_name": (me.get("result") or {}).get("first_name"),
                "webhook_url_set": bool((hook.get("result") or {}).get("url")),
                "pending_updates": (hook.get("result") or {}).get("pending_update_count")}

    def _compose(self, conn: sqlite3.Connection, title: str, lines: list[str], approval: bool = False,
                 tail: str = "") -> str:
        """The message the owner reads (owner requirement 2026-10-24): the plain part first, the technical record
        collapsed below it. A message written plain-first carries the DETAILS marker (last, when there is nothing
        under it); any other one is told in plain words by `humanize` when it is set, else sent as written."""
        plain, details = lines, None
        if DETAILS in lines:
            i = lines.index(DETAILS)
            plain, details = lines[:i], lines[i + 1:] or None
        elif self.humanize is not None and self.configured:
            try:
                told = self.humanize(conn, title, lines, approval)
            except Exception:  # noqa: BLE001 - the message as written
                told = None
            if told:
                plain, details = told, lines
        while plain and not plain[-1].strip():
            plain = plain[:-1]
        esc = lambda xs: "\n".join(html.escape(redact(x)) for x in xs)   # noqa: E731
        head = f"<b>{html.escape(title)}</b>\n" + esc(plain)
        if details is None:
            return head + tail
        room = 3900 - len(head) - len(tail) - 80
        rest = esc(details)
        if len(rest) > room:
            rest = rest[:max(room, 0)].rsplit("\n", 1)[0] + "\n…"
        return head + "\n\n<b>Ayrıntılar (teknik)</b>\n<blockquote expandable>" + rest + tail + "</blockquote>"

    def send(self, conn: sqlite3.Connection, dedupe_key: str, title: str, lines: list[str]) -> bool:
        """Send once per dedupe_key. Returns True if delivered now or previously."""
        row = conn.execute("SELECT delivered FROM notifications WHERE dedupe_key = ?", (dedupe_key,)).fetchone()
        if row and row["delivered"]:
            return True

        body = self._compose(conn, title, lines)
        delivered = False
        if self.configured:
            try:
                delivered = bool(self._call("sendMessage", {
                    "chat_id": self.chat_id, "text": body[:4000], "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                }).get("ok"))
            except TelegramError:
                delivered = False
        else:
            print(f"[Telegram yapılandırılmamış]\n{title}\n" + "\n".join(lines))

        conn.execute(
            "INSERT INTO notifications(dedupe_key, ts, channel, delivered) VALUES (?, ?, 'telegram', ?) "
            "ON CONFLICT(dedupe_key) DO UPDATE SET ts = excluded.ts, delivered = excluded.delivered",
            (dedupe_key, datetime.now(timezone.utc).isoformat(), int(delivered)),
        )
        return delivered

    def send_photos(self, conn: sqlite3.Connection, dedupe_key: str, photos: list) -> bool:
        """Up to ten images as one album, once per dedupe_key; `photos` = [(path, caption)]. A research report's
        screenshots (core/research.py)."""
        row = conn.execute("SELECT delivered FROM notifications WHERE dedupe_key = ?", (dedupe_key,)).fetchone()
        if row and row["delivered"]:
            return True
        photos = list(photos)[:10]
        delivered = False
        if self.configured and photos:
            media, files = [], {}
            for i, (path, caption) in enumerate(photos):
                media.append({"type": "photo", "media": f"attach://p{i}", "caption": redact(caption)[:1000]})
                files[f"p{i}"] = (path.name, path.read_bytes(), "image/png")
            try:
                delivered = bool(self._call("sendMediaGroup", {"chat_id": self.chat_id,
                                                               "media": json.dumps(media, ensure_ascii=False)},
                                            files).get("ok"))
            except TelegramError:
                delivered = False
        elif photos:
            print("[Telegram yapılandırılmamış] " + ", ".join(str(p) for p, _ in photos))
        conn.execute(
            "INSERT INTO notifications(dedupe_key, ts, channel, delivered) VALUES (?, ?, 'telegram', ?) "
            "ON CONFLICT(dedupe_key) DO UPDATE SET ts = excluded.ts, delivered = excluded.delivered",
            (dedupe_key, datetime.now(timezone.utc).isoformat(), int(delivered)),
        )
        return delivered

    def send_approval(self, conn: sqlite3.Connection, approval_id: str, nonce: str, title: str,
                      lines: list[str], phone_first: bool = True) -> bool:
        """Approval request with Accept/Decline buttons. The nonce travels only inside the buttons.
        Phase D phone-first: while telephony is configured the request is held for the owner's phone call
        and offered here (with a fresh nonce) only if the call does not settle it (core.phone)."""
        if phone_first:
            from .phone import defer_approval
            if defer_approval(conn, approval_id, title, lines):
                return True
        key = f"approval:{approval_id}"
        row = conn.execute("SELECT delivered FROM notifications WHERE dedupe_key = ?", (key,)).fetchone()
        if row and row["delivered"]:
            return True
        a = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if a is not None:  # G4: every approval names its project, operation, risk, reason, consequences, expiry
            local = datetime.fromisoformat(a["expires_at"]).astimezone().strftime("%H:%M")
            g4 = [f"Proje: {a['project']} · İşlem: {a['operation']} · Risk: {a['risk']}",
                  f"Neden: {a['reason_tr']}", f"Sonuç: {a['consequences_tr']}",
                  f"Son geçerlilik: {a['expires_at'][:16]} UTC (yerel saatle {local})"]
            # a message written for the owner first: the record lines open its technical details at the bottom
            i = lines.index(DETAILS) + 1 if DETAILS in lines else 0
            lines = [*lines[:i], *g4, *lines[i:]]
        body = self._compose(conn, title, lines, approval=True, tail=f"\nOnay kimliği: <code>{approval_id}</code>")
        markup = {"inline_keyboard": [[{"text": "Onayla", "callback_data": f"apr:{approval_id}:{nonce}:y"},
                                       {"text": "Reddet", "callback_data": f"apr:{approval_id}:{nonce}:n"}]]}
        delivered = False
        if self.configured:
            try:
                delivered = bool(self._call("sendMessage", {
                    "chat_id": self.chat_id, "text": body[:4000], "parse_mode": "HTML",
                    "reply_markup": json.dumps(markup)}).get("ok"))
            except TelegramError:
                delivered = False
        else:
            print(f"[Telegram yapılandırılmamış]\n{title}\n" + "\n".join(lines) +
                  f"\nOnay: python jarvis.py approve {approval_id} {nonce}")
        conn.execute(
            "INSERT INTO notifications(dedupe_key, ts, channel, delivered) VALUES (?, ?, 'telegram', ?) "
            "ON CONFLICT(dedupe_key) DO UPDATE SET ts = excluded.ts, delivered = excluded.delivered",
            (key, datetime.now(timezone.utc).isoformat(), int(delivered)),
        )
        return delivered

    def process_updates(self, conn: sqlite3.Connection, updates: list[dict], allowed_user_ids: set[int],
                        commands=None) -> list[str]:
        """Handle approval button presses and (if a handler is given) text commands. Returns a short
        log of what happened per update."""
        from .approvals import answer
        from .audit import log_event
        from .db import transaction
        done: list[str] = []
        last = int(_kv_get(conn, "telegram_offset") or 0)
        for upd in sorted(updates, key=lambda u: u.get("update_id", 0)):
            uid = int(upd.get("update_id", 0))
            if uid <= last:
                done.append(f"{uid}: duplicate, ignored")
                continue
            cq = upd.get("callback_query")
            if cq:
                sender = (cq.get("from") or {}).get("id")
                chat = ((cq.get("message") or {}).get("chat") or {})
                parts = str(cq.get("data", "")).split(":")
                wrong_chat = bool(self.chat_id) and str(chat.get("id")) != str(self.chat_id)
                if sender not in allowed_user_ids or chat.get("type") != "private" or wrong_chat:
                    with transaction(conn):
                        log_event(conn, "telegram_unauthorized", "jarvis", {"sender": sender, "update_id": uid})
                    msg = "Yetkisiz."
                elif len(parts) != 4 or parts[0] != "apr" or parts[3] not in ("y", "n"):
                    msg = "Geçersiz istek."
                else:
                    _, approval_id, nonce, yn = parts
                    _, msg = answer(conn, approval_id, nonce, "approve" if yn == "y" else "reject",
                                    actor=f"telegram:{sender}", channel="telegram")
                if self.configured:
                    try:
                        self._call("answerCallbackQuery", {"callback_query_id": cq.get("id", ""), "text": msg})
                    except TelegramError:
                        pass
                done.append(f"{uid}: {msg}")
            elif upd.get("message") and commands is not None:
                m = upd["message"]
                sender, chat = (m.get("from") or {}).get("id"), m.get("chat") or {}
                text = str(m.get("text") or "").strip()
                wrong_chat = bool(self.chat_id) and str(chat.get("id")) != str(self.chat_id)
                if sender not in allowed_user_ids or chat.get("type") != "private" or wrong_chat:
                    with transaction(conn):
                        log_event(conn, "telegram_unauthorized", "jarvis", {"sender": sender, "update_id": uid,
                                                                             "kind": "message"})
                    done.append(f"{uid}: unauthorized message ignored")   # no reply: reveal nothing
                elif text.startswith("/"):
                    title, lines, project = commands(conn, text, f"telegram:{sender}")
                    with transaction(conn):
                        log_event(conn, "telegram_command", project or "jarvis",
                                  {"command": text.split()[0][:32], "args": text.split()[1:3], "sender": sender})
                    self.send(conn, f"cmd:{uid}", title, lines)
                    done.append(f"{uid}: {text.split()[0][:32]}")
                elif text:  # remote task request or clarification (core/remote.py); never an approval
                    title, lines, project = commands(conn, text, f"telegram:{sender}")
                    with transaction(conn):
                        log_event(conn, "telegram_message", project or "jarvis",
                                  {"chars": len(text), "sender": sender, "handled": bool(title)})
                    if title:
                        self.send(conn, f"cmd:{uid}", title, lines)
                    done.append(f"{uid}: message " + ("handled" if title else "ignored"))
                else:
                    done.append(f"{uid}: message ignored")
            else:
                done.append(f"{uid}: ignored")
            last = uid
            _kv_set(conn, "telegram_offset", str(last))
        return done

    def poll_once(self, conn: sqlite3.Connection, allowed_user_ids: set[int], wait_s: int = 0,
                  commands=None) -> list[str]:
        offset = int(_kv_get(conn, "telegram_offset") or 0) + 1
        res = self._call("getUpdates", {"offset": offset, "timeout": wait_s,
                                        "allowed_updates": json.dumps(["callback_query", "message"])})
        return self.process_updates(conn, res.get("result", []), allowed_user_ids, commands)

    def discover_chats(self) -> list[dict]:
        """Used by setup: list (user_id, chat_id, username) from recent messages sent to the bot."""
        res = self._call("getUpdates", {"timeout": 0})
        seen, out = set(), []
        for upd in res.get("result", []):
            msg = upd.get("message") or {}
            frm, chat = msg.get("from") or {}, msg.get("chat") or {}
            key = (frm.get("id"), chat.get("id"))
            if frm.get("id") and key not in seen and chat.get("type") == "private":
                seen.add(key)
                out.append({"user_id": frm["id"], "chat_id": chat["id"], "username": frm.get("username", "")})
        return out


def _kv_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, value))
