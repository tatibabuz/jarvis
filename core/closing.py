"""The owner closes work in their own words: a stopped job of Jarvis is dropped, or the whole project is finished.

Live 2026-12-24: ShopFlow was finished and in production, but a job of Jarvis that had stopped in October still "waited for
the owner's decision". The owner wrote six times that it was cancelled; no code could record that, so each message only
prepared the same check again and held it behind the same job.

Finished is the owner's word (kv `finished:<project>`), never a verification, and the reply says so. Jarvis then offers and
asks nothing about the project; commits are still recorded. New work or the owner's word opens it again. Nothing here
touches a file, a commit or a running job."""
from __future__ import annotations
import json
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from .audit import log_event
from .db import transaction
from .ownership import OwnershipState as O
from .state import ProjectState, set_ownership

STOPPED = ("BLOCKED", "FAILED", "STOPPED", "INTERRUPTED", "PAUSED_LIMIT", "RETURNED")
WAITING = (O.WAITING_APPROVAL, O.PAUSED_RATE_LIMIT, O.BLOCKED, O.HANDOFF_READY)
OPEN = ("NEW", "NEEDS_INFO", "NEEDS_DECISION", "HELD", "APPROVAL_EXPIRED", "READY", "VERIFIED", "ACCEPTANCE", "PROPOSED",
        "ARMED")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def finished(conn: sqlite3.Connection, project: str) -> Optional[dict]:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (f"finished:{project}",)).fetchone()
    return json.loads(row["value"]) if row else None


def working(conn: sqlite3.Connection, project: str) -> bool:
    return ProjectState.load(conn, project).ownership in (O.JARVIS_AUTHORIZED, O.JARVIS_RUNNING, O.RETURN_REQUESTED) or \
        conn.execute("SELECT 1 FROM task_runs WHERE project = ? AND status IN ('RUNNING', 'RETRY_READY') UNION "
                     "SELECT 1 FROM remote_requests WHERE project = ? AND status IN ('STARTING', 'RUNNING')",
                     (project, project)).fetchone() is not None


def drop_stopped(conn: sqlite3.Connection, project: str, actor: str) -> list[str]:
    """Close Jarvis's stopped runs of the project; the project is the owner's again. Returns their tasks."""
    marks = ",".join("?" * len(STOPPED))
    rows = conn.execute(f"SELECT task_run_id, task_id FROM task_runs WHERE project = ? AND status IN ({marks}) "
                        "ORDER BY created_at", (project, *STOPPED)).fetchall()
    with transaction(conn):
        conn.executemany("UPDATE task_runs SET status = 'REJECTED', resume_at = NULL, detail = ?, updated_at = ? "
                         "WHERE task_run_id = ?", [(f"dropped by the owner ({actor})", _now(), r["task_run_id"]) for r in rows])
        log_event(conn, "stopped_work_dropped", project, {"actor": actor, "runs": [r["task_run_id"] for r in rows]})
    if ProjectState.load(conn, project).ownership in WAITING:
        set_ownership(conn, project, O.HUMAN_ACTIVE, f"the owner dropped the stopped work ({actor})")
    return list(dict.fromkeys(r["task_id"] for r in rows))


def drop(conn: sqlite3.Connection, project: str, name: str, actor: str, en: bool) -> list[str]:
    if working(conn, project):
        return [_busy(name, en)]
    waiting = ProjectState.load(conn, project).ownership in WAITING
    tasks = drop_stopped(conn, project, actor)
    if not tasks and not waiting:
        return [f"I have no stopped work in {name}." if en else f"{name} projesinde yarım kalan bir işim yok Patron."]
    what = f" ({', '.join(tasks)})" if tasks else ""
    return [f"Done: my unfinished work in {name}{what} is dropped and I will not bring it up again. Your files were not touched."
            if en else f"Tamam Patron, {name} projesinde yarım kalan işimi{what} kapattım; bir daha sormayacağım. Dosyalarına "
                       "dokunmadım."]


def finish(conn: sqlite3.Connection, project: str, name: str, repo: str, words: str, actor: str, en: bool = False) -> list[str]:
    from .advance import halt_project
    from .remote import cancel
    if working(conn, project):
        return [_busy(name, en)]
    halt_project(conn, project, "the owner finished the project")
    for r in conn.execute(f"SELECT request_id FROM remote_requests WHERE project = ? AND status IN "
                          f"({','.join('?' * len(OPEN))})", (project, *OPEN)).fetchall():
        cancel(conn, r["request_id"], f"{actor} (proje tamamlandı)")
    tasks = drop_stopped(conn, project, actor)
    with transaction(conn):
        conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (f"finished:{project}", json.dumps({"at": _now(), "by": actor, "words": words[:300]}, ensure_ascii=False)))
        log_event(conn, "project_finished", project, {"actor": actor, "words": words[:300], "dropped": tasks})
    return [f"Done: {name} is finished, on your word. I will ask and offer nothing about it any more." if en else
            f"Tamam Patron, {name} projesini tamamlandı olarak kaydettim. Artık bu projeyle ilgili soru sormam, iş önermem.",
            *([f"I also closed my old unfinished work ({', '.join(tasks)})." if en else
               f"Yarım kalan eski işlerimi de kapattım ({', '.join(tasks)})."] if tasks else []),
            *_look(repo, en),
            "I ran no tests and changed no file. If you want new work there, just say so." if en else
            "Yeni test çalıştırmadım, hiçbir dosyaya dokunmadım. İleride yeni bir iş istersen yazman yeterli."]


def _look(repo: str, en: bool) -> list[str]:
    """What a read-only look at the repository shows."""
    from .evidence import git_ro
    try:
        last = git_ro(repo, "log", "-1", "--format=%cs").strip()
        n = len(git_ro(repo, "status", "--porcelain").splitlines())
    except Exception:  # noqa: BLE001 - the owner's word does not depend on it
        return []
    if en:
        return [f"I only looked at the files: the last saved change is from {last}" + (
            f"; {n} files or folders are not committed and stay as they are." if n else "; everything is committed.")]
    day = ".".join(reversed(last.split("-")))
    return [f"Dosyalara yalnızca baktım: son kayıt {day} tarihli" + (
        f"; kaydedilmemiş {n} dosya ya da klasör var, olduğu gibi duruyor." if n else "; kaydedilmemiş bir şey yok.")]


def reopen(conn: sqlite3.Connection, project: str, actor: str) -> bool:
    if finished(conn, project) is None:
        return False
    with transaction(conn):
        conn.execute("DELETE FROM kv WHERE key = ?", (f"finished:{project}",))
        log_event(conn, "project_reopened", project, {"actor": actor})
    return True


def answer(name: str, f: dict, en: bool) -> list[str]:
    day = f"{f['at'][8:10]}.{f['at'][5:7]}.{f['at'][:4]}"
    return [f"{name} is finished; you told me on {day}. Nothing is waiting there and I am doing nothing in it." if en else
            f"{name} tamamlandı Patron; {day} tarihinde sen söyledin. Orada bekleyen bir iş yok, ben de bir şey yapmıyorum."]


def _busy(name: str, en: bool) -> str:
    return (f"I am working in {name} right now, so I closed nothing. Tell me again when it is done." if en else
            f"Patron, {name} projesinde şu an çalışan bir işim var, o yüzden bir şey kapatmadım. Bitince yeniden yazman yeterli.")
