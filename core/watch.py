"""Continuous observation of the owner's own work (owner requirement 2026-10-23: "ben bir iş yaparken beni
izlemeli, akışı takip etmeli, ben ona devrettiğimde devam edebilmeli").

`serve` runs watch_pass() in its own lane about once a minute (`tick` inline). For every configured project:

  observe       core/manual_work.observe: the owner's Claude Code sessions (Claude Code's live registry first,
                session files incrementally), uncommitted work, Jarvis's own work. Read-only.
  sync_commits  commits made outside Jarvis since the registry's accepted commit are bound to the roadmap task
                they complete: (1) the task id in the message, (2) else the task the owner's session was on when
                the commit was made (its prompts' task ids up to that moment; the session must have edited the
                commit's files, or have been the one working then), (3) else unbound — the owner is asked once.
                An owner commit is progress (core/progress.py). A commit that leaves the history is ORPHANED.
  journal       work_events: sessions starting/stopping, the task in progress changing, uncommitted work
                appearing/disappearing, commits — facts only, never session text.
  stop rule     while Jarvis works in a project, the owner working in THAT project again (one of their Claude
                Code sessions there busy, or writing after Jarvis took over) hands it back at the next safe point
                (presence.request_return). The keyboard elsewhere is not a reason (owner requirement).

Nothing here starts, approves or changes development work.
"""
from __future__ import annotations
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from .audit import log_event
from .db import transaction
from .evidence import git_ro
from .verification import is_ancestor

MAX_COMMITS = 500
SESSION_SLACK = timedelta(minutes=30)     # a session counts as working at a commit shortly after its last record
TRAILER = "Jarvis-Task-Run: "
TASK_ID = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ts(value) -> Optional[datetime]:
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _kv(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, value))


def event(conn: sqlite3.Connection, project: str, kind: str, session: Optional[str] = None,
          task_id: Optional[str] = None, at: Optional[str] = None, **detail) -> None:
    """`at`: when it happened, if not now (a commit: its commit time)."""
    conn.execute("INSERT INTO work_events(project, ts, kind, session, task_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
                 (project, at or _now(), kind, session, task_id, json.dumps(detail, ensure_ascii=False)))


# ---------------------------------------------------------------- commits -> tasks

def task_at(s, when: Optional[datetime], order: dict, done: set) -> tuple[Optional[str], Optional[str]]:
    """(task, evidence kind) a session was on at `when` (None: now): the newest of the owner's prompts up to then
    that names a roadmap task not yet done — else Claude's replies, else the compaction summary. A prompt naming
    several open tasks ("046 is finished, then 047") means the earliest of them: roadmap tasks are done in order."""
    for kind, seq in (("prompt", s.prompts), ("report", s.reports), ("summary", s.summaries)):
        for ts, cand in reversed(seq):
            t = _ts(ts)
            if t is None or (when is not None and t > when):
                continue
            open_ = [x for x in cand if x in order and x not in done]
            if open_:
                return min(open_, key=order.get), kind
    return None, None


def _working_at(s, when: datetime) -> bool:
    start, last = _ts(s.started_at), _ts(s.last_at)
    return bool(start and last and start - SESSION_SLACK <= when <= last + SESSION_SLACK)


def _is_doc(path: str) -> bool:
    p = path.replace("\\", "/").lower()
    return p.endswith((".md", ".mdx", ".txt", ".rst")) or p.startswith("docs/") or p.startswith("project-notes/")


def doc_steps(cfg) -> Callable[[str], bool]:
    """Whether a roadmap step's own work is documentation only: every affected area on its card is a document
    path. A card without that row is not (a documentation-only commit then completes no step)."""
    from .planning import _read, extract_task_section, parse_card
    text = _read(Path(cfg.repo_path) / cfg.context.build_plan) if cfg.context.build_plan else None
    cache: dict[str, bool] = {}

    def is_doc_step(task: str) -> bool:
        if task not in cache:
            sec = extract_task_section(text, task, cfg.context.task_heading_prefix,
                                       cfg.context.max_section_chars) if text else None
            areas = parse_card(task, "", sec).areas if sec else []
            cache[task] = bool(areas) and all(_is_doc(a) or _is_doc(a.rstrip("/") + "/") for a in areas)
        return cache[task]
    return is_doc_step


def bind(subject: str, body: str, files: list[str], when: datetime, sessions: list, ids: list[str],
         done: set = frozenset(), doc_step: Optional[Callable[[str], bool]] = None
         ) -> tuple[Optional[str], str, Optional[str]]:
    """(task, basis, session label) for one commit made outside Jarvis. `done`: the tasks already done before it.
    `doc_step`: whether a task's own work is documentation only (its card's affected areas)."""
    order = {t: i for i, t in enumerate(ids)}
    named = [t for t in dict.fromkeys(TASK_ID.findall(f"{subject}\n{body}")) if t in order]
    docs_only = bool(files) and all(_is_doc(f) for f in files)
    if named:
        task = max(named, key=order.get)
        if docs_only and not (doc_step and doc_step(task)):
            # records ABOUT a step (its card, its status) are not the step's work (live 2026-10-24: a card edit
            # naming SHF-048 marked it done); a step whose work is documentation still completes this way
            return None, "none", None
        return task, "message", None
    if not ids:
        return None, "free", None
    if docs_only:
        # instructions, plans and records only: it implements no step, whatever the session was working on
        return None, "none", None
    working = [s for s in sessions if _working_at(s, when)]       # only sessions at work when it was committed
    touched = [s for s in working if set(s.edited) & set(files)] or working
    found = {}
    for s in touched:
        task, _ = task_at(s, when, order, done)
        if task:
            found.setdefault(task, s.label)
    if len(found) == 1:
        task, label = found.popitem()
        return task, "session", label
    return None, "unbound", None


def _commits(repo: Path, rng: str) -> list[dict]:
    raw = git_ro(repo, "log", "--reverse", f"--max-count={MAX_COMMITS}", "--format=%H%x1f%cI%x1f%s%x1f%b%x1e", rng,
                 check=False)
    names = git_ro(repo, "log", f"--max-count={MAX_COMMITS}", "--name-only", "--format=@@%H", rng, check=False)
    files: dict[str, list[str]] = {}
    cur = None
    for line in names.splitlines():
        if line.startswith("@@"):
            cur = line[2:].strip()
            files[cur] = []
        elif line.strip() and cur:
            files[cur].append(line.strip())
    out = []
    for chunk in raw.split("\x1e"):
        parts = chunk.strip("\n").split("\x1f")
        if len(parts) >= 4 and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
            out.append({"sha": parts[0], "at": parts[1], "subject": " ".join(parts[2].split()), "body": parts[3],
                        "files": files.get(parts[0], [])})
    return out


def sync_commits(conn: sqlite3.Connection, cfg, sessions=None, session_dirs=None) -> list[dict]:
    """Bind the commits made outside Jarvis since the registry's accepted commit; returns the new ones. Cheap when
    HEAD did not move."""
    from .planning import roadmap_ids
    repo = Path(cfg.repo_path)
    head = git_ro(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        return []
    key = f"watch-head:{cfg.id}"
    unbound = sessions and conn.execute("SELECT 1 FROM owner_commits WHERE project = ? AND basis = 'unbound' AND "
                                        "state = 'LIVE' LIMIT 1", (cfg.id,)).fetchone()
    if _kv(conn, key) == head and not unbound:
        return []
    floor = cfg.last_accepted_commit
    if not (floor and _is_commit(repo, floor) and is_ancestor(repo, floor, head)):
        # no usable accepted commit: the history before Jarvis first looked is not the owner's new work
        seen = _kv(conn, f"watch-start:{cfg.id}")
        if not seen:
            with transaction(conn):
                _kv_set(conn, f"watch-start:{cfg.id}", head)
                _kv_set(conn, key, head)
            return []
        floor = seen if _is_commit(repo, seen) and is_ancestor(repo, seen, head) else head
    commits = _commits(repo, f"{floor}..{head}")
    if sessions is None and session_dirs is not None:
        from .manual_work import SessionIndex, find_sessions, jarvis_session_ids
        sessions = find_sessions(repo, session_dirs, jarvis_session_ids(conn), index=SessionIndex(conn))
    sessions = sessions or []
    ids = roadmap_ids(cfg)
    is_doc_step = doc_steps(cfg)
    known = {r["sha"]: r for r in conn.execute("SELECT * FROM owner_commits WHERE project = ?", (cfg.id,))}
    live = {c["sha"] for c in commits}
    done = set(ids[:ids.index(cfg.current_task)]) if cfg.current_task in ids else set()
    done |= {r["task_id"] for r in conn.execute("SELECT task_id FROM task_runs WHERE project = ? AND status = "
                                               "'COMMITTED'", (cfg.id,))}
    new = []
    with transaction(conn):
        for c in commits:                            # oldest first: what was done before each commit is known
            if TRAILER in c["body"]:
                continue
            k = known.get(c["sha"])
            if k is not None and k["basis"] == "unbound" and sessions:
                # bound earlier without session evidence (e.g. before the watcher saw the session): try again
                when = _ts(c["at"]) or datetime.now(timezone.utc)
                task, basis, session = bind(c["subject"], c["body"], c["files"], when, sessions, ids, done,
                                            is_doc_step)
                if task:
                    conn.execute("UPDATE owner_commits SET task_id = ?, basis = ?, session = ? WHERE project = ? AND "
                                 "sha = ?", (task, basis, session, cfg.id, c["sha"]))
                    event(conn, cfg.id, "commit", session, task, sha=c["sha"][:12], basis=basis,
                          subject=c["subject"][:120])
                    done.add(task)
                continue
            if k is not None:
                if k["task_id"] and k["state"] == "LIVE":
                    done.add(k["task_id"])
                continue
            when = _ts(c["at"]) or datetime.now(timezone.utc)
            task, basis, session = bind(c["subject"], c["body"], c["files"], when, sessions, ids, done,
                                            is_doc_step)
            if task:
                done.add(task)
            conn.execute("INSERT INTO owner_commits(project, sha, task_id, basis, session, subject, committed_at, "
                         "recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (cfg.id, c["sha"], task, basis, session, c["subject"][:200], when.isoformat(), _now()))
            event(conn, cfg.id, "commit", session, task, when.astimezone(timezone.utc).isoformat(),
                  sha=c["sha"][:12], basis=basis,
                  subject=c["subject"][:120])
            new.append({"sha": c["sha"], "task": task, "basis": basis})
        for sha, r in known.items():                 # history rewritten: a commit left (or came back)
            state = "LIVE" if sha in live or (_is_commit(repo, sha) and is_ancestor(repo, sha, head)) else "ORPHANED"
            if state != r["state"]:
                conn.execute("UPDATE owner_commits SET state = ? WHERE project = ? AND sha = ?", (state, cfg.id, sha))
        _kv_set(conn, key, head)
        if new:
            log_event(conn, "owner_commits_bound", cfg.id, {"commits": [{**n, "sha": n["sha"][:12]} for n in new]})
    return new


def _is_commit(repo: Path, sha: str) -> bool:
    return bool(git_ro(repo, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", check=False).strip())


def assign(conn: sqlite3.Connection, project: str, sha_prefix: str, task: Optional[str], actor: str) -> Optional[str]:
    """The owner says which task a commit belongs to (None: it is not a roadmap task). Returns the full sha."""
    rows = conn.execute("SELECT sha FROM owner_commits WHERE project = ? AND sha LIKE ?",
                        (project, sha_prefix.lower() + "%")).fetchall()
    if len(rows) != 1:
        return None
    sha = rows[0]["sha"]
    with transaction(conn):
        conn.execute("UPDATE owner_commits SET task_id = ?, basis = ? WHERE project = ? AND sha = ?",
                     (task, "owner" if task else "none", project, sha))
        event(conn, project, "commit", None, task, sha=sha[:12], basis="owner" if task else "none")
        log_event(conn, "owner_commit_assigned", project, {"sha": sha, "task_id": task, "actor": actor})
    return sha


# ---------------------------------------------------------------- the pass

def _journal(conn: sqlite3.Connection, project: str, obs, p) -> None:
    snap = {"sessions": {s.label: s.state for s in obs.sessions}, "busy_new": obs.live_unlisted,
            "task": p.current if p is not None else None, "work": bool(obs.work)}
    key = f"watch-snap:{project}"
    old = json.loads(_kv(conn, key) or "null")
    if old == snap:
        return
    with transaction(conn):
        if old is not None:
            for label, st in snap["sessions"].items():
                if old["sessions"].get(label) != st:
                    kind = {"ACTIVE": "session_busy", "IDLE": "session_idle"}.get(st, "session_stopped")
                    event(conn, project, kind, label, None, state=st)
            for label in snap["busy_new"]:
                if label not in old.get("busy_new", []):
                    event(conn, project, "session_busy", label, None, state="ACTIVE")
            if snap["task"] != old.get("task") and snap["task"]:
                event(conn, project, "task", p.session, snap["task"], basis=p.current_basis,
                      in_progress=p.in_progress)
            if snap["work"] != old.get("work"):
                event(conn, project, "work", None, snap["task"], files=len(obs.work))
        _kv_set(conn, key, json.dumps(snap))


def _ask_unbound(conn: sqlite3.Connection, project: str, ctx) -> None:
    rows = conn.execute("SELECT * FROM owner_commits WHERE project = ? AND state = 'LIVE' AND basis = 'unbound' AND "
                        "asked = 0 ORDER BY committed_at", (project,)).fetchall()
    if not rows or ctx.notifier is None:
        return
    ctx.notifier.send(conn, f"watch-unbound:{project}:{rows[-1]['sha'][:12]}", "Jarvis · commit'i göreve bağlayamadım", [
        f"{project}: şu commit'lerin hangi yol haritası görevine ait olduğunu kayıtlardan çıkaramadım:",
        *[f"• {r['sha'][:7]} {r['subject'][:90]}" for r in rows[:8]],
        "Hangi göreve ait olduklarını yazman yeterli, örneğin “f9b8dc6 SHF-046” ya da “149d43d görev değil”. "
        "Yazmazsan ilerlemeyi bunlar olmadan hesaplarım; hiçbir şey durmaz."])
    with transaction(conn):
        conn.executemany("UPDATE owner_commits SET asked = 1 WHERE project = ? AND sha = ?",
                         [(project, r["sha"]) for r in rows])


def _tell_settled_decisions(conn: sqlite3.Connection, cfg, ctx) -> None:
    """Once per decision: a registry decision that names only done tasks no longer blocks (planning.open_decisions)."""
    from .planning import decision_key, settled_by_progress
    if ctx.notifier is None:
        return
    for q, tasks in settled_by_progress(conn, cfg).items():
        key = f"watch-decision:{cfg.id}:{decision_key(q)}"
        if _kv(conn, key):
            continue
        ctx.notifier.send(conn, key, "Jarvis · açık karar kapandı sayıldı", [
            f"{cfg.id}: proje kaydındaki „{q[:300]}“ kararı {', '.join(tasks)} için gerekiyordu; bu görev(ler)i "
            "commit ettin, bu yüzden kararı o işte verilmiş sayıyorum ve artık sormuyorum.",
            "Kayıttaki metne dokunmadım. İtirazın varsa söylemen yeterli."])
        with transaction(conn):
            _kv_set(conn, key, _now())


def _since_jarvis(conn: sqlite3.Connection, project: str) -> Optional[float]:
    row = conn.execute("SELECT ts FROM audit_log WHERE project = ? AND type = 'ownership' ORDER BY id DESC LIMIT 1",
                       (project,)).fetchone()
    t = _ts(row["ts"]) if row else None
    return t.timestamp() if t else None


def project_return(conn: sqlite3.Connection, project: str, obs, notifier=None) -> list[dict]:
    """While Jarvis owns the project's work: the owner working in this project again hands it back."""
    from .ownership import OwnershipState as O
    from .presence import request_return
    from .state import ProjectState
    if ProjectState.load(conn, project).ownership not in (O.JARVIS_RUNNING, O.JARVIS_AUTHORIZED,
                                                          O.PAUSED_RATE_LIMIT):
        return []
    since = _since_jarvis(conn, project) or 0.0
    working = [s.label for s in obs.sessions if s.live == "busy" or
               (s.live is None and s.state == "ACTIVE" and s.mtime > since + 5)] + list(obs.live_unlisted)
    if not working:
        return []
    return request_return(conn, project, f"owner working in the project again ({', '.join(working)})", notifier)


def watch_project(conn: sqlite3.Connection, project: str, ctx) -> None:
    from .closing import finished
    from .config import load_project_config
    from .progress import state
    from .remote import observe_manual, session_dirs
    cfg = load_project_config(project, ctx.projects_dir)
    if not Path(cfg.repo_path).is_dir():
        return
    obs = observe_manual(conn, project, ctx)
    if obs.error:
        return
    sync_commits(conn, cfg, obs.sessions, session_dirs(ctx))
    p = state(conn, cfg, obs)
    _journal(conn, project, obs, p)
    if not finished(conn, project):          # commits of a finished project are recorded, nothing is asked about them
        _ask_unbound(conn, project, ctx)
        _tell_settled_decisions(conn, cfg, ctx)
    project_return(conn, project, obs, ctx.notifier)


def watch_pass(conn: sqlite3.Connection, ctx, _force: bool = False) -> bool:
    """One look at every configured project. Always idle afterwards (the lane sleeps until the next minute)."""
    import logging
    from .config import list_project_ids
    for project in list_project_ids(ctx.projects_dir):
        try:
            watch_project(conn, project, ctx)
        except Exception:  # noqa: BLE001 - one project's failure never stops the others
            logging.getLogger("jarvis.watch").exception("watch %s failed", project)
    return False


_FIX = re.compile(r"^(fix|chore|docs|refactor|test|style|build|ci)\b", re.IGNORECASE)


def timeline(conn: sqlite3.Connection, project: str, n: int = 6) -> list[str]:
    """What happened in the project that matters to the owner, in plain Turkish (local time), newest last: steps
    committed and steps moved to. A session's every start and stop is not listed (session_summary says it once)."""
    rows = conn.execute("SELECT * FROM work_events WHERE project = ? AND kind IN ('commit', 'task') "
                        "ORDER BY ts DESC, id DESC LIMIT ?", (project, n)).fetchall()
    out = []
    for r in reversed(rows):
        d = json.loads(r["detail"] or "{}")
        at = _ts(r["ts"])
        when = at.astimezone().strftime("%d.%m %H:%M") if at else "?"
        if r["kind"] == "commit":
            fix = bool(_FIX.match(d.get("subject") or ""))
            text = ((f"{r['task_id']} için düzeltme commit'i" if fix else f"{r['task_id']} commit edildi")
                    if r["task_id"] else f"bir göreve bağlanamayan commit ({d.get('sha', '')[:7]})")
        else:
            text = f"{r['task_id']} " + ("üzerinde çalışılmaya başlandı" if d.get("in_progress") else
                                         "sıradaki adım oldu")
        out.append(f"{when} {text}")
    return out


def session_summary(conn: sqlite3.Connection, project: str, s) -> Optional[str]:
    """One plain line about the owner's Claude session: its Claude Code name, what it is doing now, and how many
    times today it took an instruction from the owner and worked on it (from the journal)."""
    if s is None:
        return None
    now = {"ACTIVE": "şu an çalışıyor", "IDLE": "şu an senden yeni bir talimat bekliyor",
           "INTERRUPTED": "son işi yarım kalmış görünüyor"}.get(s.state, "şu anki durumu belirsiz")
    start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    rows = [r for r in conn.execute("SELECT ts FROM work_events WHERE project = ? AND kind = 'session_busy' AND "
                                    "session = ? ORDER BY ts", (project, s.label))
            if (_ts(r["ts"]) or start) >= start]
    if not rows:
        return f"{s.owner_name} {now}."
    first = _ts(rows[0]["ts"]).astimezone().strftime("%H:%M")
    return f"{s.owner_name} {now}; bugün {len(rows)} kez senden talimat alıp çalıştı (ilki saat {first})."


def away_offer_lines(conn: sqlite3.Connection, ctx=None, skip: frozenset = frozenset()) -> list[str]:
    """For the idle-time offer (core/presence.offer_on_away): every registered project where the owner's own work is
    in progress, with the step it is really on, and how to hand it over in words. Read-only."""
    from .closing import finished
    from .config import load_project_config
    from .progress import state
    from .remote import RemoteContext, observe_manual
    ctx = ctx or RemoteContext()
    out = []
    for r in conn.execute("SELECT project_id FROM project_registry WHERE status = 'REGISTERED' ORDER BY project_id"):
        pid = r["project_id"]
        if pid in skip or finished(conn, pid):
            continue
        try:
            cfg = load_project_config(pid, ctx.projects_dir)
        except (FileNotFoundError, ValueError):
            continue
        obs = observe_manual(conn, pid, ctx)
        if obs.error or obs.jarvis_busy:
            continue
        recent = [s for s in obs.sessions if s.age_s <= 24 * 3600]
        if not obs.work and not recent:
            continue                                   # nothing in progress there
        p = state(conn, cfg, obs)
        if not p.current:
            continue
        from .planning import card_of
        card = card_of(cfg, p.current)
        s = (obs.active or recent or [None])[0]
        doing = ("Claude oturumun şu an çalışıyor" if s is not None and s.state == "ACTIVE" else
                 "Claude oturumun boşta" if s is not None else "açık bir Claude oturumu yok")
        out.append(f"• {cfg.display_name}: {p.current}" + (f" — {card.title}" if card else "")
                   + f" ({doing}; commit edilmemiş {len(obs.work)} dosya). Devralmamı istersen "
                     f"“{cfg.display_name} devral” yazman yeterli; önce ne anladığımı yazıp onayını isterim.")
    return out
