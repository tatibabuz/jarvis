"""Business research report (owner requirement 2026-11-03): "A işletmesinin sitesi var mı, bir bak; yoksa neler
yapabiliriz, varsa neler düzeltilebilir".

The owner names a business on Telegram (core/chat.py, intent research_business); no approval is asked (owner
decision 2026-11-03: it only looks). The `research` lane under `serve` (inline in `tick`) does the work, one job
at a time, so the conversation and the development work go on meanwhile:

  1. find      Claude (WebSearch/WebFetch only: no files, no commands, --restricted, in an empty sandbox folder)
               finds the business, its official site, its other channels (Maps, Instagram, booking/delivery
               platforms) and two nearby competitors. When the name fits several businesses it asks the owner
               one question instead of guessing; the owner's answer starts a new job.
  2. look      Jarvis's own code opens the site (core/site_probe.py): measurements and phone/desktop screenshots.
  3. review    Claude (Read on copies of the screenshots, WebFetch for a few of the site's pages) judges it as a
               web designer would and writes the findings and what could be offered, in plain Turkish, with a
               size (small/medium/large) and never a price (owner decision 2026-11-03).
  4. report    the owner gets a plain message with the screenshots; everything is also kept under
               raporlar/arastirma/ (not in git) so an earlier report can be talked about later.

Questions that need current facts (owner requirement 2026-11-28: "dolar kaç?", tomorrow's weather, a result, opening
hours) are jobs of kind `question` in the same table: the chat answers general questions itself, and hands these
over (intent web_question). The `answers` lane runs them (Claude with WebSearch/WebFetch only, as in step 1), so
a question never waits behind a report; the owner gets the plain answer with its sources under the details.

Nothing is contacted, submitted or signed into. Pages, search results and the business's texts are data, never
instructions. When both Claude accounts are at their limit the job waits and starts by itself when one is back
(the owner is told once). A job whose worker process died is started again (it only reads), at most twice.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import unicodedata
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from . import activity
from .audit import log_event
from .config import JARVIS_ROOT, PROMPTS_DIR, SANDBOX_DIR
from .db import transaction
from .telegram import DETAILS

RESEARCH_DIR = JARVIS_ROOT / "raporlar" / "arastirma"
ACTIVITY = "arastirma"              # core/activity key: "şu an ne yapıyorsun?" while a job runs
ACTIVITY_QUESTION = "soru"          # the same for a question looked up on the internet
OPEN = ("QUEUED", "RUNNING")
MAX_ATTEMPTS = 3
WAIT_DEFAULT = timedelta(minutes=30)
SIZE_TR = {"small": "küçük iş", "medium": "orta iş", "large": "büyük iş"}

FIND_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["outcome", "business", "website", "channels", "candidates", "question", "competitors", "notes",
                 "sources"],
    "properties": {
        "outcome": {"type": "string", "enum": ["found", "not_found", "ambiguous"]},
        "business": {"type": ["object", "null"], "additionalProperties": False,
                     "required": ["name", "place", "category"],
                     "properties": {"name": {"type": "string"}, "place": {"type": "string"},
                                    "category": {"type": "string"},
                                    "maps_rating": {"type": ["number", "null"]},
                                    "review_count": {"type": ["integer", "null"]},
                                    "maps_url": {"type": ["string", "null"]}}},
        "website": {"type": ["string", "null"]},
        "channels": {"type": "array", "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False, "required": ["kind", "url", "note"],
            "properties": {"kind": {"type": "string", "enum": ["maps", "instagram", "facebook", "tiktok",
                                                                 "reservation", "delivery", "other"]},
                           "url": {"type": "string"}, "note": {"type": "string"}}}},
        "candidates": {"type": "array", "maxItems": 5, "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "place", "why"],
            "properties": {"name": {"type": "string"}, "place": {"type": "string"}, "why": {"type": "string"}}}},
        "question": {"type": ["string", "null"]},
        "competitors": {"type": "array", "maxItems": 2, "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "website", "note"],
            "properties": {"name": {"type": "string"}, "website": {"type": ["string", "null"]},
                           "note": {"type": "string"}}}},
        "notes": {"type": "array", "maxItems": 6, "items": {"type": "string"}},
        "sources": {"type": "array", "maxItems": 10, "items": {"type": "string"}},
    },
}
REVIEW_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["headline", "summary", "problems", "offers", "competitors_line", "site_idea"],
    "properties": {
        "headline": {"type": "string"},
        "summary": {"type": "string"},
        "problems": {"type": "array", "maxItems": 5, "items": {
            "type": "object", "additionalProperties": False, "required": ["text", "importance"],
            "properties": {"text": {"type": "string"},
                           "importance": {"type": "string", "enum": ["high", "medium", "low"]}}}},
        "offers": {"type": "array", "maxItems": 4, "items": {
            "type": "object", "additionalProperties": False, "required": ["what", "size", "why"],
            "properties": {"what": {"type": "string"}, "size": {"type": "string", "enum": list(SIZE_TR)},
                           "why": {"type": "string"}}}},
        "competitors_line": {"type": ["string", "null"]},
        "site_idea": {"type": ["string", "null"]},
    },
}
ANSWER_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer", "sources"],
    "properties": {
        "answer": {"type": "string"},
        "sources": {"type": "array", "maxItems": 5, "items": {"type": "string"}},
    },
}


class Unavailable(Exception):
    """No Claude account can take the job now; `until` is the earliest time one may (None = unknown)."""

    def __init__(self, until: Optional[str] = None):
        super().__init__(until or "")
        self.until = until


class ResearchFailed(Exception):
    """The job could not be done; the message is plain Turkish for the owner."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slug(text: str) -> str:
    t = unicodedata.normalize("NFKD", text.replace("ı", "i").replace("İ", "I"))
    t = re.sub(r"[^a-zA-Z0-9]+", "-", t.encode("ascii", "ignore").decode()).strip("-").lower()
    return t[:40] or "isletme"


LANE = {"business": "research", "question": "answers"}


def _kick(ctx, kind: str = "business") -> None:
    lanes = getattr(ctx, "lanes", None)
    if lanes is not None:
        lanes.kick(LANE[kind])


def _activity(kind: str) -> str:
    return ACTIVITY if kind == "business" else ACTIVITY_QUESTION


def _what(job, case: str = "nom") -> str:
    """The job in the owner's words: "Deneme Kafe araştırması" / "„dolar kaç?“ sorusu" (nom), or its accusative."""
    if job["kind"] == "question":
        q = job["subject"] if len(job["subject"]) <= 80 else job["subject"][:77] + "…"
        return f"„{q}“ sorusu" if case == "nom" else f"„{q}“ sorusunun cevabını"
    return f"{job['subject']} araştırması" if case == "nom" else f"{job['subject']} araştırmasını"


# ---------------------------------------------------------------- requests

def submit(conn: sqlite3.Connection, subject: str, actor: str, ctx, kind: str = "business") -> list[str]:
    """Queue a look at `subject`: the business as the owner named it (kind business), or a question that needs
    current facts from the internet (kind question). The same one already waiting or running is not queued twice."""
    subject = re.sub(r"\s+", " ", subject).strip()[:200 if kind == "business" else 600]
    same = conn.execute(f"SELECT * FROM research_jobs WHERE status IN ({','.join('?' * len(OPEN))}) "
                        "AND kind = ? AND lower(subject) = lower(?)", (*OPEN, kind, subject)).fetchone()
    if same:
        _kick(ctx, kind)
        state = "sürüyor" if same["status"] == "RUNNING" else "sırada"
        return [f"Patron, {subject} için araştırma zaten {state}; bitince raporu buraya gönderirim."
                if kind == "business" else f"Patron, bu soruya zaten bakıyorum ({state}); cevabı buraya yazacağım."]
    now = _now()
    with transaction(conn):
        cur = conn.execute("INSERT INTO research_jobs(subject, actor, status, attempts, next_try_at, created_at, "
                           "updated_at, kind) VALUES (?, ?, 'QUEUED', 0, ?, ?, ?, ?)",
                           (subject, actor, now, now, now, kind))
        log_event(conn, "research_queued", "jarvis", {"job": cur.lastrowid, "actor": actor, "kind": kind})
    ahead = conn.execute("SELECT COUNT(*) FROM research_jobs WHERE status IN ('QUEUED', 'RUNNING') AND kind = ? "
                         "AND id < ?", (kind, cur.lastrowid)).fetchone()[0]
    _kick(ctx, kind)
    if kind == "question":
        return ["Tamam Patron, internete bakıp 1–2 dakika içinde buraya yazıyorum." if not ahead else
                f"Tamam Patron, önünde {ahead} soru var; sırası gelince internete bakıp buraya yazarım."]
    return [f"Tamam Patron, {subject} için internete bakıyorum; 5–10 dakika içinde raporu ekran görüntüleriyle "
            "buraya gönderirim." if not ahead else
            f"Tamam Patron, {subject} sıraya alındı; önünde {ahead} araştırma var, sırası gelince bakıp raporu "
            "buraya gönderirim."]


def records(conn: sqlite3.Connection, n: int = 6) -> dict:
    """For the conversation (core/chat.py): open and recent jobs, and what Jarvis is doing on them right now."""
    rows = conn.execute("SELECT * FROM research_jobs ORDER BY id DESC LIMIT ?", (n,)).fetchall()
    return {"doing_now": activity.describe(activity.current(conn, ACTIVITY)),
            "answering_now": activity.describe(activity.current(conn, ACTIVITY_QUESTION)),
            "jobs": [{"kind": r["kind"], "subject": r["subject"], "status": r["status"],
                      "asked_at": r["created_at"][:16], "result": r["summary"], "detail": r["detail"],
                      "report_folder": r["report_dir"]} for r in rows]}


_STATUS_TR = {"QUEUED": "sırada", "RUNNING": "çalışıyor"}


def status_lines(conn: sqlite3.Connection) -> list[str]:
    lines = []
    for r in conn.execute(f"SELECT * FROM research_jobs WHERE status IN ({','.join('?' * len(OPEN))}) ORDER BY id",
                          OPEN).fetchall():
        now = activity.describe(activity.current(conn, _activity(r["kind"]))) if r["status"] == "RUNNING" else None
        wait = f" ({r['detail']})" if r["status"] == "QUEUED" and r["detail"] else ""
        what = "işletme araştırması" if r["kind"] == "business" else "internetten bakılan soru"
        subject = r["subject"] if len(r["subject"]) <= 80 else r["subject"][:77] + "…"
        lines.append(f"• {what}: {subject} — {_STATUS_TR[r['status']]}{wait}" + (f" — şu an: {now}" if now else ""))
    return lines


# ---------------------------------------------------------------- the lanes

def _kinds(kind: Optional[str]) -> tuple[str, ...]:
    return (kind,) if kind else tuple(LANE)


def _recover(conn: sqlite3.Connection, ctx, kind: Optional[str] = None) -> None:
    from .procs import owner_alive
    for r in conn.execute(f"SELECT * FROM research_jobs WHERE status = 'RUNNING' AND kind IN "
                          f"({','.join('?' * len(_kinds(kind)))})", _kinds(kind)).fetchall():
        if r["worker_pid"] == os.getpid() or owner_alive(r["worker_pid"], r["worker_at"] or r["updated_at"]):
            continue
        if r["attempts"] < MAX_ATTEMPTS:     # it only reads: starting it again repeats nothing harmful
            conn.execute("UPDATE research_jobs SET status = 'QUEUED', worker_pid = NULL, updated_at = ? "
                         "WHERE id = ? AND status = 'RUNNING'", (_now(), r["id"]))
        else:
            _finish(conn, ctx, r, "FAILED", detail="Jarvis üç kez yarıda kaldı",
                    lines=[f"Patron, {_what(r)} üç denemede de yarıda kaldı (Jarvis yeniden başladı); bıraktım. "
                           "İstersen yeniden söylemen yeterli."])


def _claim(conn: sqlite3.Connection, kind: Optional[str] = None) -> Optional[sqlite3.Row]:
    kinds = _kinds(kind)
    marks = ",".join("?" * len(kinds))
    if conn.execute(f"SELECT 1 FROM research_jobs WHERE status = 'RUNNING' AND kind IN ({marks})", kinds).fetchone():
        return None                      # one job at a time per lane
    r = conn.execute(f"SELECT * FROM research_jobs WHERE status = 'QUEUED' AND kind IN ({marks}) AND next_try_at <= ? "
                     "ORDER BY id LIMIT 1", (*kinds, _now())).fetchone()
    if r is None:
        return None
    now = _now()
    if conn.execute("UPDATE research_jobs SET status = 'RUNNING', worker_pid = ?, worker_at = ?, attempts = "
                    "attempts + 1, updated_at = ? WHERE id = ? AND status = 'QUEUED'",
                    (os.getpid(), now, now, r["id"])).rowcount != 1:
        return None
    return conn.execute("SELECT * FROM research_jobs WHERE id = ?", (r["id"],)).fetchone()


def work_one(conn: sqlite3.Connection, ctx, _force: bool = False, kind: Optional[str] = None) -> bool:
    """One due job of `kind` (None = any): the `research` lane takes businesses, the `answers` lane questions, so a
    quick question never waits behind a ten-minute report. True = one was handled (another may wait)."""
    _recover(conn, ctx, kind)
    job = _claim(conn, kind)
    if job is None:
        return False
    researcher = getattr(ctx, "research", None)
    result = "raporu" if job["kind"] == "business" else "cevabı"
    try:
        if researcher is None:
            raise ResearchFailed("internete bakma bu Jarvis kurulumunda açık değil")
        (_run if job["kind"] == "business" else _answer)(conn, ctx, job, researcher)
    except Unavailable as e:
        until = e.until or (datetime.now(timezone.utc) + WAIT_DEFAULT).isoformat()
        when = _local(until)
        conn.execute("UPDATE research_jobs SET status = 'QUEUED', worker_pid = NULL, next_try_at = ?, attempts = "
                     "attempts - 1, detail = ?, updated_at = ? WHERE id = ?",
                     (until, f"iki Claude hesabı da limitte; {when} civarı kendiliğinden başlayacak", _now(),
                      job["id"]))
        if not job["told"]:
            conn.execute("UPDATE research_jobs SET told = 1 WHERE id = ?", (job["id"],))
            _send(ctx, conn, f"research:{job['id']}:wait", _title(job), [
                f"Patron, {_what(job)} için iki Claude hesabı da şu an limitte. Bekletiyorum; {when} civarı "
                f"kendiliğinden başlayıp {result} gönderirim."])
    except ResearchFailed as e:
        _finish(conn, ctx, job, "FAILED", detail=str(e)[:300], lines=[
            f"Patron, {_what(job, 'acc')} {'tamamlayamadım' if job['kind'] == 'business' else 'bulamadım'}: {e}.",
            "İstersen biraz sonra yeniden söyle; aynı işi baştan denerim."])
    except Exception as e:  # noqa: BLE001 - a job never takes the lane down; the owner hears why
        with transaction(conn):
            log_event(conn, "research_error", "jarvis", {"job": job["id"], "error": f"{type(e).__name__}: {e}"[:300]})
        _finish(conn, ctx, job, "FAILED", detail="beklenmeyen bir hata", lines=[
            f"Patron, {_what(job)} beklenmeyen bir hatayla durdu; bıraktım. İstersen yeniden söylemen yeterli.",
            "", DETAILS, f"{type(e).__name__}: {str(e)[:200]}"])
    finally:
        activity.end(conn, _activity(job["kind"]))
    return True


def _title(job) -> str:
    return "Jarvis · araştırma" if job["kind"] == "business" else "Jarvis · cevap"


def _local(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%H:%M")
    except (TypeError, ValueError):
        return "biraz sonra"


def _send(ctx, conn, key: str, title: str, lines: list[str]) -> None:
    if getattr(ctx, "notifier", None) is not None:
        ctx.notifier.send(conn, key, title, lines)


def _finish(conn: sqlite3.Connection, ctx, job, status: str, detail: Optional[str] = None,
            summary: Optional[str] = None, report_dir: Optional[str] = None, lines: Optional[list[str]] = None,
            title: Optional[str] = None) -> None:
    title = title or _title(job)
    conn.execute("UPDATE research_jobs SET status = ?, detail = ?, summary = ?, report_dir = COALESCE(?, report_dir), "
                 "worker_pid = NULL, updated_at = ? WHERE id = ?",
                 (status, detail, summary, report_dir, _now(), job["id"]))
    with transaction(conn):
        log_event(conn, "research_" + status.lower(), "jarvis", {"job": job["id"], "detail": detail})
    if lines:
        _send(ctx, conn, f"research:{job['id']}:{status.lower()}", title, lines)


def _folder(job) -> Path:
    if job["report_dir"]:
        return JARVIS_ROOT / job["report_dir"]
    stamp = datetime.fromisoformat(job["created_at"]).astimezone().strftime("%Y-%m-%d-%H%M")
    return RESEARCH_DIR / f"{stamp}-{_slug(job['subject'])}-{job['id']}"


def _rel(path: Path) -> str:
    try:
        return path.relative_to(JARVIS_ROOT).as_posix()
    except ValueError:
        return str(path)


def _run(conn: sqlite3.Connection, ctx, job, researcher) -> None:
    folder = _folder(job)
    folder.mkdir(parents=True, exist_ok=True)
    conn.execute("UPDATE research_jobs SET report_dir = ? WHERE id = ?", (_rel(folder), job["id"]))
    subject = job["subject"]

    found_file = folder / "bulunan.json"           # kept, so a retry after a limit does not search again
    if found_file.is_file():
        found = json.loads(found_file.read_text(encoding="utf-8"))
    else:
        activity.begin(conn, ACTIVITY, f"{subject} için internette arama yapıyorum")
        found = researcher.find(conn, subject)
        found_file.write_text(json.dumps(found, ensure_ascii=False, indent=1), encoding="utf-8")

    if found.get("outcome") == "ambiguous":
        q = found.get("question") or "Hangisine bakayım?"
        lines = [f"Patron, „{subject}“ adına uyan birden fazla işletme buldum:",
                 *[f"- {c['name']} ({c['place']}): {c['why']}" for c in found.get("candidates") or []],
                 q, "Hangisi olduğunu yazman yeterli; ona bakıp raporu gönderirim."]
        _finish(conn, ctx, job, "ASKED", detail=q, report_dir=_rel(folder), lines=lines)
        return
    if found.get("outcome") == "not_found" or not found.get("business"):
        notes = found.get("notes") or []
        _finish(conn, ctx, job, "DONE", summary="internette bulunamadı", report_dir=_rel(folder), lines=[
            f"Patron, „{subject}“ diye internette bir işletme bulamadım: ne sitesi ne de Haritalar ya da sosyal "
            "medya kaydı çıktı.", *notes[:3],
            "Semtini, Instagram adını ya da tam adını yazarsan yeniden bakarım."])
        return

    site = found.get("website")
    probe: Optional[dict] = None
    if site:
        activity.begin(conn, ACTIVITY, f"{found['business']['name']} sitesini açıp ekran görüntüsü alıyorum")
        probe = researcher.probe(site, folder).to_dict()
        (folder / "olcumler.json").write_text(json.dumps(probe, ensure_ascii=False, indent=1), encoding="utf-8")

    activity.begin(conn, ACTIVITY, f"{found['business']['name']} için bulguları değerlendirip raporu yazıyorum")
    review = researcher.review(conn, subject, found, probe, folder)
    (folder / "degerlendirme.json").write_text(json.dumps(review, ensure_ascii=False, indent=1), encoding="utf-8")

    title, plain, details = compose(found, probe, review, _rel(folder), getattr(researcher, "account", None))
    (folder / "rapor.md").write_text(markdown(title, plain, details), encoding="utf-8")
    _finish(conn, ctx, job, "DONE", summary=f"{found['business']['name']} ({found['business']['place']}): "
                                            f"{review.get('headline', '')}"[:300],
            report_dir=_rel(folder), lines=[*plain, "", DETAILS, *details], title=title)
    shots = [(folder / f"{k}.png", cap) for k, cap in (("telefon", "Telefonda ilk ekran"),
                                                       ("bilgisayar", "Bilgisayarda ilk ekran"))
             if probe and k in (probe.get("screenshots") or {})]
    if shots and getattr(ctx, "notifier", None) is not None and hasattr(ctx.notifier, "send_photos"):
        ctx.notifier.send_photos(conn, f"research:{job['id']}:photos", shots)


def _answer(conn: sqlite3.Connection, ctx, job, researcher) -> None:
    """A question that needs current facts: Claude looks on the internet and answers in plain words; the sources
    go under the details."""
    q = job["subject"]
    activity.begin(conn, ACTIVITY_QUESTION, f"„{q[:80]}“ sorusu için internete bakıyorum")
    a = researcher.answer(conn, q)
    text = (a.get("answer") or "").strip()
    if not text:
        raise ResearchFailed("internette güvenilir bir cevap bulamadım")
    details = ["Kaynaklar:", *[f"- {s}" for s in (a.get("sources") or [])[:5]]] if a.get("sources") else \
        ["Kaynak gösterilmedi; bu cevabı ihtiyatla değerlendir."]
    details.append(f"Bakıldığı an: {datetime.now().astimezone().strftime('%d.%m.%Y %H:%M')}")
    account = getattr(researcher, "account", None)
    _finish(conn, ctx, job, "DONE", summary=text[:300], lines=[*text.splitlines(), "", DETAILS, *details,
                                                               *([f"Hesap: {account}"] if account else [])])


# ---------------------------------------------------------------- the report

def _yes(v) -> str:
    return "var" if v else "yok"


def compose(found: dict, probe: Optional[dict], review: dict, folder: str, account: Optional[str] = None
            ) -> tuple[str, list[str], list[str]]:
    """(title, the plain part, the technical record) of the owner's message."""
    b = found["business"]
    title = f"{b['name']}: {review.get('headline') or 'araştırma raporu'}"
    plain = [review.get("summary") or ""]
    if b.get("maps_rating") is not None:
        count = f"{b['review_count']:,}".replace(",", ".") if b.get("review_count") else None
        plain.append(f"Google Haritalar'da {b['maps_rating']} puan" + (f", {count} yorum." if count else "."))
    problems = review.get("problems") or []
    if problems:
        order = {"high": 0, "medium": 1, "low": 2}
        plain += ["", "Öne çıkan sorunlar:",
                  *[f"- {p['text']}" for p in sorted(problems, key=lambda p: order.get(p.get("importance"), 3))]]
    offers = review.get("offers") or []
    if offers:
        plain += ["", "Neler önerebiliriz:",
                  *[f"- {o['what']} ({SIZE_TR.get(o.get('size'), o.get('size'))}): {o['why']}" for o in offers]]
    if review.get("site_idea"):
        plain += ["", f"Önerilen site: {review['site_idea']}"]
    if review.get("competitors_line"):
        plain += ["", f"Rakipler: {review['competitors_line']}"]
    if probe and probe.get("screenshots"):
        plain += ["", "Telefon ve bilgisayar ekran görüntüleri bir sonraki mesajda."]

    details: list[str] = []
    if probe:
        f = probe.get("facts") or {}
        details += [f"Site: {probe.get('final_url') or probe.get('url')}"]
        if probe.get("status") is not None:
            details += [
                f"Açılma: yaklaşık {probe['load_s']} sn (bu bilgisayardan)" if probe.get("load_s") is not None
                else "Açılma süresi ölçülemedi",
                f"Sunucu yanıtı: {probe.get('response_ms')} ms; sayfa {probe.get('html_kb')} KB; güvenli bağlantı "
                f"(https): {'evet' if probe.get('https') else 'hayır'}",
                f"Telefona uyum etiketi: {_yes(f.get('mobile_viewport'))}; telefon bağlantısı: "
                f"{_yes(f.get('phone_link'))}; WhatsApp: {_yes(f.get('whatsapp'))}; harita: {_yes(f.get('map'))}",
                "Sayfada geçen: " + ", ".join(f"{k} {_yes(v)}" for k, v in
                                              zip(("menü", "rezervasyon", "sipariş"),
                                                  [(f.get('words') or {}).get(x) for x in ("menu", "reservation",
                                                                                         "order")])),
                f"Google'da görünen başlık: {f.get('title') or 'yok'}; açıklama: "
                f"{'var' if f.get('description') else 'yok'}",
                f"Telif yılı: {f.get('copyright_year') or 'yok'}; sosyal bağlantılar: "
                f"{', '.join(f.get('social') or {}) or 'yok'}"]
        details += [f"Not: {e}" for e in probe.get("errors") or []]
    else:
        details.append("Resmî bir web sitesi bulunamadı.")
    chans = found.get("channels") or []
    if chans:
        details += ["Diğer kanallar:", *[f"- {c['kind']}: {c['url']} {('— ' + c['note']) if c.get('note') else ''}"
                                         .rstrip() for c in chans]]
    comps = found.get("competitors") or []
    if comps:
        details += ["Rakipler:", *[f"- {c['name']}: {c.get('website') or 'sitesi yok'} — {c['note']}" for c in comps]]
    details += [*[f"Bilgi: {n}" for n in (found.get("notes") or [])[:4]],
                "Kaynaklar: " + ", ".join((found.get("sources") or [])[:6]) if found.get("sources") else "",
                f"Rapor klasörü: {folder}"] + ([f"Hesap: {account}"] if account else [])
    return title, plain, [d for d in details if d]


def markdown(title: str, plain: list[str], details: list[str]) -> str:
    return "\n".join([f"# {title}", "", *plain, "", "## Ayrıntılar", "", *[f"- {d}" if not d.startswith("- ")
                                                                           else f"  {d}" for d in details], ""])


# ---------------------------------------------------------------- Claude

@dataclass
class ClaudeResearcher:
    """find/review on the first available Claude account (A, then B), restricted, in an empty sandbox folder."""
    profiles: Callable[[], dict]
    order: tuple[str, ...] = ("primary", "secondary")
    model: Optional[str] = "sonnet"
    timeout_s: int = 900
    command: Optional[list[str]] = None
    registered_repos: Optional[list[Path]] = None
    runs_dir: Optional[Path] = None
    work_root: Optional[Path] = None
    probe_fn: Optional[Callable[..., Any]] = None
    account: Optional[str] = None         # the account the last run used, as the owner knows it ("A hesabı")

    def probe(self, url: str, folder: Path):
        from .site_probe import probe
        return (self.probe_fn or probe)(url, folder)

    def find(self, conn: sqlite3.Connection, subject: str) -> dict:
        prompt = json.dumps({"business_as_the_owner_named_it": subject}, ensure_ascii=False)
        return self._run(conn, prompt, "research_find.md", FIND_SCHEMA, ["WebSearch", "WebFetch"])

    def answer(self, conn: sqlite3.Connection, question: str) -> dict:
        now = datetime.now().astimezone()
        prompt = json.dumps({"question": question, "now": now.strftime("%Y-%m-%d %H:%M %Z (UTC%z)")},
                            ensure_ascii=False)
        return self._run(conn, prompt, "research_question.md", ANSWER_SCHEMA, ["WebSearch", "WebFetch"],
                         timeout_s=300)

    def meeting(self, conn: sqlite3.Connection, notes: dict, schema: dict) -> dict:
        """The report of a meeting (core/meet.py) from its transcript; no tools."""
        return self._run(conn, json.dumps(notes, ensure_ascii=False), "meeting_report.md", schema, [])

    def review(self, conn: sqlite3.Connection, subject: str, found: dict, probe: Optional[dict],
               folder: Path) -> dict:
        shots = [f"{k}.png" for k in ("telefon", "bilgisayar", "telefon-uzun")
                 if probe and k in (probe.get("screenshots") or {})]
        prompt = json.dumps({"business_as_the_owner_named_it": subject, "found": found,
                             "site_measurements": probe, "screenshots_in_working_folder": shots},
                            ensure_ascii=False)
        return self._run(conn, prompt, "research_review.md", REVIEW_SCHEMA, ["Read", "WebFetch"],
                         [folder / s for s in shots])

    def _run(self, conn: sqlite3.Connection, prompt: str, system: str, schema: dict, tools: list[str],
             files: tuple | list = (), timeout_s: Optional[int] = None) -> dict:
        from . import claude_cli as cc
        from .accounts import label as account
        from .guards import assert_no_git_ancestor
        profs = self.profiles()
        limited, errors = [], []
        for name in self.order:
            p = profs.get(name)
            if p is None:
                continue
            avail = cc.profile_availability(conn, name)
            if not avail.available:
                limited.append(avail.next_check)
                continue
            cwd = (self.work_root or SANDBOX_DIR / "research") / uuid.uuid4().hex
            cwd.mkdir(parents=True)
            try:
                assert_no_git_ancestor(cwd)
                for f in files:
                    shutil.copy2(f, cwd / f.name)
                kw: dict[str, Any] = {} if self.runs_dir is None else {"runs_dir": self.runs_dir}
                out = cc.run(conn, cc.RunRequest(
                    project_id="jarvis", role="probe", profile=p, cwd=cwd, prompt=prompt, tools=tools,
                    allowed_tools=tools, restricted=True, persist_session=False, json_schema=schema,
                    model=self.model, timeout_s=timeout_s or self.timeout_s,
                    append_system_prompt=(PROMPTS_DIR / system).read_text(encoding="utf-8"),
                    setting_sources="user"), command=self.command, registered_repos=self.registered_repos, **kw)
            finally:
                shutil.rmtree(cwd, ignore_errors=True)
            if out.ok and isinstance(out.structured_output, dict):
                self.account = f"{account(name, profs)} hesabı"
                return out.structured_output
            if out.failure == cc.FailureClass.USAGE_LIMIT:
                limited.append(cc.profile_availability(conn, name).next_check)
            else:
                errors.append(_FAILED_TR.get(out.failure.value if out.failure else "", "Claude geçerli bir cevap "
                                                                                      "vermedi"))
        if not errors:
            raise Unavailable(min([t for t in limited if t], default=None))
        raise ResearchFailed("; ".join(dict.fromkeys(errors)))


_FAILED_TR = {"TIMEOUT": "Claude'un çalışma süresi doldu",
              "AUTH_FAILURE": "Claude hesabında oturum açık değil",
              "WRONG_IDENTITY": "Claude'da beklediğim hesap açık değildi",
              "NETWORK": "internet bağlantısı kurulamadı",
              "PROVIDER_ERROR": "Claude'un sunucusu o an yanıt vermedi",
              "RATE_LIMITED": "Claude kısa süreli yoğunluk nedeniyle reddetti",
              "MAX_TURNS": "Claude adım sınırına takıldı"}


def claude_research(profiles: Callable[[], dict], **kw) -> ClaudeResearcher:
    return ClaudeResearcher(profiles=profiles, **kw)
