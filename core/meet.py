"""Jarvis in the owner's Google Meet calls (owner requirement 2026-12-22): the owner sends the link on Telegram, Jarvis
asks to join as its own participant "Jarvis", whichever account the owner uses, writes down what is said, and sends a
report when the meeting is over.

The call itself runs in a separate process (meet/worker.py) with its own Python, because it needs the graphics card and
a browser; it survives a restart of Jarvis. The two share only the meeting's folder: job.json and `stop` in, events.jsonl
out. This module starts it, follows it in the `meet` lane, tells the owner and has Claude write the report. One meeting
at a time (kv `meeting`); the last reports stay readable for the conversation (kv `meetings`)."""
from __future__ import annotations
import json
import logging
import re
import sqlite3
import subprocess
import threading
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .audit import log_event
from .config import CONFIG_DIR, JARVIS_ROOT
from .db import transaction
from .procs import NO_WINDOW, owner_alive

log = logging.getLogger("jarvis.meet")
WATCH_S = 3
KEPT = 5                                             # reports the conversation can be asked about
LINK = re.compile(r"(?:https?://)?meet\.google\.com/(?:lookup/[\w-]+|[a-z]{3}-?[a-z]{4}-?[a-z]{3})(?:\?\S*)?", re.I)
SPOKEN = {"hello": "Merhaba, ben Jarvis. Bu toplantıda not tutuyorum. Bana Jarvis diye seslenebilirsiniz.",
          "noted": "Tamam, kaydettim.", "bye": "Görüşmek üzere."}
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "saved", "decisions", "todo", "unclear"],
    "properties": {
        "summary": {"type": "string"},
        "saved": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["time", "text"],
                                             "properties": {"time": {"type": "string"}, "text": {"type": "string"}}}},
        "decisions": {"type": "array", "items": {"type": "string"}},
        "todo": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["who", "what"],
                                            "properties": {"who": {"type": ["string", "null"]}, "what": {"type": "string"}}}},
        "unclear": {"type": "array", "items": {"type": "string"}}}}
in_call = threading.Event()                          # a meeting is running: the power modes leave Chrome alone

T = {
    "title": ("Jarvis · toplantı", "Jarvis · meeting"),
    "coming": ("Geliyorum Patron. Kapıya gelince yazarım, “Jarvis” adıyla içeri alın.",
               "On my way. I'll write when I'm at the door; let me in as “Jarvis”."),
    "same": ("Bu toplantıyla zaten ilgileniyorum Patron: {0}.", "I'm already on that meeting: {0}."),
    "other": ("Şu an başka bir toplantıdayım Patron. Oradan çıkmamı istersen söyle, sonra buna gireyim.",
              "I'm in another meeting. Tell me to leave it and I'll join this one."),
    "no_link": ("Hangi toplantı Patron? Meet linkini atman yeterli.", "Which meeting? Just send me the Meet link."),
    "leaving": ("Çıkıyorum Patron. Raporu birazdan yazarım.", "Leaving. The report follows shortly."),
    "none": ("Şu an bir toplantıda değilim Patron.", "I'm not in a meeting right now."),
    "asking": ("Kapıdayım Patron, “Jarvis” adıyla istek attım. İçeri alın.", "I'm at the door as “Jarvis”. Please let me in."),
    "inside": ("İçerideyim Patron, not tutuyorum. Toplantı bitene kadar kalırım. Bir yeri işaretlemek için “Jarvis, burayı "
               "kaydet” deyin.", "I'm in and taking notes. I stay until the meeting ends. Say “Jarvis, burayı kaydet” to mark a part."),
    "quiet": ("Toplantıda 15 dakikadır ses duymuyorum Patron. Hâlâ içerideyim; çıkmamı istersen söyle.",
              "I haven't heard anything for 15 minutes. I'm still in the meeting; tell me if I should leave."),
    "deaf": ("Toplantıdayım ama şu andan sonra konuşulanları yazamıyorum Patron, ses tanıma durdu. O ana kadarki notlar duruyor.",
             "I'm in the meeting but speech recognition stopped, so I can't take further notes. The notes so far are kept."),
    "over": ("Toplantı bitti Patron, raporu yazıyorum.", "The meeting is over; I'm writing the report."),
    "refused": ("Toplantıya giremedim Patron. Meet'in söylediği: “{0}”. Tekrar denemedim; istersen linki yeniden at.",
                "I couldn't join. Meet says: “{0}”. I did not try again; send the link again if you want me to."),
    "waited": ("15 dakika kapıda bekledim ama içeri alınmadım Patron. İstersen linki yeniden at.",
               "I waited 15 minutes but was not let in. Send the link again if you want me to retry."),
    "cancelled": ("Tamam Patron, girmeden vazgeçtim.", "All right, I did not join."),
    "failed": ("Toplantıya girerken bir sorun çıktı Patron, giremedim.", "Something went wrong and I couldn't join."),
    "silent": ("Toplantı bitti Patron ama yazacak bir konuşma duymadım.", "The meeting is over, but I heard nothing to write down."),
    "later": ("Toplantı bitti Patron, notlar duruyor. Raporu şu an yazamıyorum çünkü Claude kullanılamıyor; açılınca yazıp "
              "buradan göndereceğim.", "The meeting is over and the notes are safe. Claude is unavailable, so the report follows later."),
    "cut": ("Toplantıdan beklenmedik şekilde koptum; rapor o ana kadar duyduklarımı kapsıyor.",
            "I was cut off unexpectedly; the report covers what I heard until then."),
    "saved": ("Kaydettirdiklerin:", "What you had me save:"), "decisions": ("Kararlar:", "Decisions:"),
    "todo": ("Yapılacaklar:", "To do:"), "unclear": ("Net anlayamadıklarım:", "Not clear to me:"),
}
STATE = {"coming": ("yoldayım", "on my way"), "asking": ("kapıda bekliyorum", "waiting at the door"),
         "inside": ("içerideyim", "I'm in it"), "over": ("bitti, raporu yazıyorum", "it is over, I'm writing the report")}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _say(m: dict, key: str, *a) -> str:
    return T[key][m["lang"] == "en"].format(*a)


def _get(conn: sqlite3.Connection, key: str) -> Any:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(row["value"]) if row else None


def _put(conn: sqlite3.Connection, key: str, value: Any) -> None:
    if value is None:
        conn.execute("DELETE FROM kv WHERE key = ?", (key,))
    else:
        conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, json.dumps(value, ensure_ascii=False)))


def _audit(conn: sqlite3.Connection, event: str, details: dict) -> None:
    with transaction(conn):
        log_event(conn, event, "jarvis", details)


def settings() -> dict:
    return json.loads((CONFIG_DIR / "meet.json").read_text(encoding="utf-8"))


def link(text: str) -> Optional[str]:
    """The meeting's address, without the account and tracking parts a copied link may carry."""
    m = LINK.search(text or "")
    if not m:
        return None
    return "https://" + re.sub(r"^https?://", "", m.group(0), flags=re.I).split("?")[0].lower()


def only_link(text: str) -> bool:
    """Nothing but the link: it means "join", no interpretation needed."""
    return bool(link(text)) and not re.search(r"\w", LINK.sub("", text, count=1))


# ---------------------------------------------------------------- the conversation (chat lane)

def run(conn: sqlite3.Connection, action: str, text: str, lang: str, actor: str, ctx) -> tuple[str, list[str], None]:
    m, probe = _get(conn, "meeting"), {"lang": lang}
    title = _say(probe, "title")
    if action == "leave":
        if not m:
            return title, [_say(probe, "none")], None
        if m["state"] != "over":
            Path(m["folder"], "stop").touch()
            _audit(conn, "meeting_leave_asked", {"actor": actor, "id": m["id"]})
        return title, [_say(probe, "leaving")], None
    url = link(text) or _recent_link(conn)
    if not url:
        return title, [_say(probe, "no_link")], None
    if m:
        return title, [_say(probe, "same", STATE[m["state"]][lang == "en"]) if m["url"] == url else _say(probe, "other")], None
    mid = datetime.now().strftime("%Y-%m-%d-%H%M%S")
    folder = Path(settings()["home"]) / "meetings" / mid
    folder.mkdir(parents=True)
    (folder / "job.json").write_text(json.dumps({"url": url, "name": settings()["name"]}), encoding="utf-8")
    _put(conn, "meeting", {"id": mid, "url": url, "folder": str(folder), "lang": lang, "state": "coming", "pid": None,
                           "at": _now(), "read": 0})
    _audit(conn, "meeting_join_asked", {"actor": actor, "id": mid})
    if getattr(ctx, "lanes", None) is not None:
        ctx.lanes.kick("meet")
    return title, [_say(probe, "coming")], None


def _recent_link(conn: sqlite3.Connection) -> Optional[str]:
    """"Jarvis sen de gir" after the link: the last one the owner sent within two hours."""
    since = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    for r in conn.execute("SELECT text FROM chat_turns WHERE role = 'owner' AND created_at > ? ORDER BY id DESC LIMIT 10",
                          (since,)):
        if link(r["text"]):
            return link(r["text"])
    return None


def records(conn: sqlite3.Connection) -> dict:
    m = _get(conn, "meeting")
    return {"now": {"state": STATE[m["state"]][1], "since": m["at"][:16]} if m else None,
            "last_reports": _get(conn, "meetings") or []}


# ---------------------------------------------------------------- the meeting (meet lane)

def _voices(folder: Path) -> None:
    """Jarvis's own sentences, spoken by its usual voice; made once and kept beside the meetings."""
    from . import voice as v
    kept = folder.parent / "voice"
    kept.mkdir(exist_ok=True)
    if not all((kept / f"{n}.wav").exists() for n in SPOKEN):
        speak = v.VoiceSet(v.load_settings(), ["tr"])
        for name, text in SPOKEN.items():
            audio, sr = speak.synthesize(text, "tr")
            with wave.open(str(kept / f"{name}.wav"), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(sr)
                w.writeframes((audio.clip(-1, 1) * 32767).astype("int16").tobytes())
    for name in SPOKEN:
        (folder / f"{name}.wav").write_bytes((kept / f"{name}.wav").read_bytes())


def _start(folder: Path) -> int:
    home = Path(settings()["home"])
    with open(folder / "worker.log", "ab") as out:
        return subprocess.Popen(
            [str(home / "venv" / "Scripts" / "python.exe"), str(JARVIS_ROOT / "meet" / "worker.py"), str(folder),
             str(home / "model")], cwd=str(folder), stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
            creationflags=NO_WINDOW | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)).pid


def _events(m: dict) -> list[dict]:
    p = Path(m["folder"], "events.jsonl")
    lines = p.read_text(encoding="utf-8").split("\n")[:-1] if p.exists() else []     # the last one may be half written
    return [json.loads(x) for x in lines]


def _tell(conn: sqlite3.Connection, ctx, m: dict, key: str, lines: list[str]) -> None:
    from . import chat
    from .telegram import DETAILS
    chat.remember(conn, "jarvis", "\n".join(lines), "meeting")
    if getattr(ctx, "notifier", None) is not None:
        ctx.notifier.send(conn, f"meet:{m['id']}:{key}", _say(m, "title"), [*lines, DETAILS])


def _close(conn: sqlite3.Connection, m: dict, why: str) -> None:
    _put(conn, "meeting", None)
    in_call.clear()
    _audit(conn, "meeting_closed", {"id": m["id"], "why": why[:200]})


def work_one(conn: sqlite3.Connection, ctx, _force: bool = False) -> bool:
    m = _get(conn, "meeting")
    if m is None:
        in_call.clear()
        return False
    if m["state"] == "over":
        return _report(conn, ctx, m)
    in_call.set()
    folder = Path(m["folder"])
    if m["pid"] is None:
        try:
            _voices(folder)
            m.update(pid=_start(folder), started=_now())
        except Exception as e:  # noqa: BLE001 - the owner is told instead of waiting for nothing
            log.exception("the meeting worker did not start")
            _tell(conn, ctx, m, "failed", [_say(m, "failed")])
            _close(conn, m, str(e))
            return False
        _put(conn, "meeting", m)
        return False
    alive = owner_alive(m["pid"], m["started"])                  # before reading: nothing written last is missed
    events = _events(m)
    for i, e in enumerate(events[m["read"]:], m["read"]):
        if e["kind"] in ("asking", "inside"):
            m["state"] = e["kind"]
        if e["kind"] in ("asking", "inside", "quiet", "deaf"):
            _tell(conn, ctx, m, f"{e['kind']}:{i}", [_say(m, e["kind"])])
        m["read"] = i + 1
        _put(conn, "meeting", m)
    if alive and not any(e["kind"] == "closed" for e in events):
        return False
    end = next((e["value"] for e in events if e["kind"] == "end"), "error: the worker is gone")
    _audit(conn, "meeting_ended", {"id": m["id"], "why": end[:200], "pieces": sum(e["kind"] == "text" for e in events)})
    if m["state"] != "inside":
        kind = "waited" if end == "waited" else "cancelled" if end == "asked" else "refused" if end.startswith("refused") \
            else "failed"
        _tell(conn, ctx, m, "end", [_say(m, kind, end.partition(": ")[2])])
        _close(conn, m, end)
        return False
    m.update(state="over", cut=end.startswith("error"), next_try=None, tries=0)
    _put(conn, "meeting", m)
    in_call.clear()
    if any(e["kind"] == "text" for e in events):
        _tell(conn, ctx, m, "over", [_say(m, "over")])
    return True


def _clock(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%H:%M")


def _report(conn: sqlite3.Connection, ctx, m: dict) -> bool:
    if m["next_try"] and m["next_try"] > _now():
        return False
    events = _events(m)
    said = [f"[{_clock(e['at'])}] {e['value']}" for e in events if e["kind"] == "text"]
    marks = [_clock(e["at"]) for e in events if e["kind"] == "mark"]
    if not said:
        _tell(conn, ctx, m, "report", [_say(m, "silent")])
        _close(conn, m, "nothing said")
        return False
    Path(m["folder"], "transcript.txt").write_text("\n".join(said), encoding="utf-8")
    try:
        r = ctx.research.meeting(conn, {"language": m["lang"], "marks": marks, "transcript": said}, SCHEMA)
    except Exception as e:  # noqa: BLE001 - the notes stay; it is tried again
        log.warning("meeting report: %s", e)
        m["tries"] += 1
        m["next_try"] = (datetime.now(timezone.utc) + timedelta(minutes=min(60, 2 ** m["tries"]))).isoformat()
        _put(conn, "meeting", m)
        if m["tries"] == 1:
            _tell(conn, ctx, m, "later", [_say(m, "later")])
        return False
    lines = compose(m, r)
    Path(m["folder"], "report.md").write_text("\n".join(lines), encoding="utf-8")
    parts = _parts(lines)
    for i, part in enumerate(parts):
        _tell(conn, ctx, m, f"report:{i}", part)
    _put(conn, "meetings", [{"when": m["at"][:16], "report": "\n".join(lines)[:3000]}, *(_get(conn, "meetings") or [])][:KEPT])
    _close(conn, m, "reported")
    return False


def compose(m: dict, r: dict) -> list[str]:
    out = [r["summary"]]
    if m.get("cut"):
        out += ["", _say(m, "cut")]
    for key, items in (("saved", [f"{x['time']} — {x['text']}" for x in r["saved"]]), ("decisions", r["decisions"]),
                       ("todo", [f"{x['who']}: {x['what']}" if x["who"] else x["what"] for x in r["todo"]]),
                       ("unclear", r["unclear"])):
        if items:
            out += ["", _say(m, key), *[f"• {x}" for x in items]]
    return out


def _parts(lines: list[str], room: int = 3000) -> list[list[str]]:
    """Telegram takes 4000 characters a message: a long report becomes several."""
    parts: list[list[str]] = [[]]
    for line in (piece for x in lines for piece in ([x[i:i + room] for i in range(0, len(x), room)] or [""])):
        if parts[-1] and sum(len(x) + 1 for x in parts[-1]) + len(line) > room:
            parts.append([])
        parts[-1].append(line)
    return parts
