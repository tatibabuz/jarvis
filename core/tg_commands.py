"""Phase C5 / G4: project-aware Telegram commands (Turkish).

Only reached for the allowlisted owner in the configured private chat (core/telegram.py). Commands
inform, select the active project, or give control back to the human. None can authorize work:
approvals exist only as buttons carrying a single-use nonce.

Plain messages are a natural-language conversation (core/chat.py): Claude interprets them in the context of the
dialogue and Jarvis's records, and Jarvis runs only the matching non-privileged action. The commands below remain
as shortcuts; none is needed. Without an interpreter plain messages are handled deterministically as before; when
Claude is unavailable, a message that needs understanding is kept and answered later (core/chat.py).

  /yardim                 commands
  /projeler               registered projects: ownership, registration, Writer gate, selection
  /sec <proje>            select the active project (default for commands without a project)
  /durum [proje]          ownership, last task run, open approvals, waits, lock
  /onaylar [proje]        pending approvals (the buttons are in the original messages)
  /beklemeler             usage-limit waits (Phase C3)
  /geri [proje]           take control back now (Phase C4): Jarvis stops at the next safe point

Remote task delegation (core/remote.py). A request is a description of work, never an approval:
  /gorev [proje] <metin>  submit a development task (also: a plain message); fields as labelled lines
  /sonraki [proje]        continue the project's own plan (also: "kaldığımız yerden devam et", "what's next?"):
                          Jarvis finds the next canonical task read-only, asks open decisions, then offers it
  /yanit <istek> <metin>  answer a clarification question or a decision (a plain reply works when only one is open)
  /gorevler · /takip <istek>   remote requests and their progress
  /iptal <istek>          cancel a request that has not started
  /yenile <istek>         a fresh approval for a request whose approval expired (the old one stays dead)
  /commit <çalıştırma>    ask for the separate commit approval of an ACCEPTED task (never pushes)
  /devam <çalıştırma> [writer] [reviewer]   continue an unfinished task (continuation approval)
  /devral [proje]         acknowledge the handback: the project is the owner's again
"""
from __future__ import annotations
import sqlite3
from pathlib import Path
from typing import Callable, Optional

from . import projects as prj
from . import remote as rm
from .config import PROJECTS_DIR, list_project_ids
from .planning import is_continuation
from .state import ProjectState

HELP = ["Benimle doğal dille konuşabilirsiniz (Türkçe/English): durum, sıradaki iş, kararlar, yeni görevler, "
        "bilgisayarı sakin ya da odak moduna almak. "
        "Aşağıdaki komutlar yalnızca kısayoldur.",
        "/projeler — kayıtlı projeler", "/sec <proje> — etkin projeyi seç", "/durum [proje] — proje durumu",
        "/onaylar [proje] — bekleyen onaylar", "/beklemeler — limit beklemeleri",
        "/geri [proje] — kontrolü geri al (Jarvis güvenli noktada durur)",
        "/sonraki [proje] — kaldığımız yerden devam: sıradaki görevi bulur, kararları sorar, onaya sunar",
        "/gorev [proje] <ne yapılacak> — uzaktan görev isteği (düz mesaj da olur). İsteğe bağlı satırlar:",
        "  dosyalar: src/*, tests/*   ·   kabul: kriter 1; kriter 2   ·   test: python -m unittest",
        "  sozlesme: <görev_id> (kayıtlı sözleşme)   ·   writer: / reviewer: <profil>",
        "/yanit <istek> <metin> — soruya yanıt · /gorevler · /takip <istek> · /iptal <istek> · /yenile <istek>",
        "/commit <çalıştırma> — commit onayı iste · /devam <çalıştırma> — devam onayı iste",
        "/devral [proje] — görev bitti, kontrolü al",
        "Komutlar ve mesajlar hiçbir işlemi onaylamaz; onay yalnız mesajdaki düğmelerle verilir."]


def make_handler(projects_dir: Path = PROJECTS_DIR, notifier=None, remote=None) -> Callable[
        [sqlite3.Connection, str, str], tuple[Optional[str], list[str], Optional[str]]]:
    """`remote` (core.remote.RemoteContext) enables remote task delegation; without it plain text is ignored."""
    def handle(conn: sqlite3.Connection, text: str, actor: str) -> tuple[Optional[str], list[str], Optional[str]]:
        if not text.startswith("/"):
            return plain(conn, text, actor) if remote is not None else (None, [], None)
        parts = text.split()
        cmd, args = parts[0].split("@")[0].lower(), parts[1:]
        if remote is not None and cmd in REMOTE:
            try:
                return remote_command(conn, cmd, args, text, actor)
            except (prj.ProjectError, rm.RemoteError) as e:
                return "Jarvis", [f"Hata: {e}"], None
        try:
            if cmd in ("/yardim", "/start", "/help"):
                return "Jarvis · komutlar", HELP, None
            if cmd == "/projeler":
                rows = prj.list_projects(conn, projects_dir)
                if not rows:
                    return "Jarvis · projeler", ["Kayıtlı proje yok."], None
                return "Jarvis · projeler", [
                    f"{'▶ ' if p.selected else ''}{p.project_id} — {p.display_name} · {p.ownership} · {p.registration}"
                    f" · Writer: {'açık' if not p.writer_gate else 'kapalı'}" for p in rows], None
            if cmd == "/sec":
                if not args:
                    return "Jarvis · proje seçimi", ["Kullanım: /sec <proje>"], None
                prj.select(conn, args[0], projects_dir)
                return "Jarvis · proje seçimi", [f"Etkin proje: {args[0]}"], args[0]
            if cmd == "/durum":
                pid = prj.resolve(conn, args[0] if args else None, projects_dir)
                lines = status_lines(conn, pid, projects_dir)
                from .activity import current, describe
                now = describe(current(conn, pid)) if pid else None
                from .research import status_lines as research_lines
                lines = [*([f"Şu an: {now}"] if now else []), *lines, *research_lines(conn)]
                if remote is not None:         # the owner's manual Claude Code work, read-only (manual_work.py)
                    from .manual_work import status_lines as manual_lines
                    try:
                        lines += ["Depodaki çalışma:", *manual_lines(rm.observe_manual(conn, pid, remote))]
                    except Exception as e:  # noqa: BLE001 - the rest of the status still answers
                        lines.append(f"Depodaki çalışma okunamadı: {e}")
                return "Jarvis · durum", lines, pid
            if cmd == "/onaylar":
                pid = args[0] if args else None
                q = "SELECT * FROM approvals WHERE status = 'PENDING'" + (" AND project = ?" if pid else "") + \
                    " ORDER BY created_at"
                rows = conn.execute(q, (pid,) if pid else ()).fetchall()
                return "Jarvis · bekleyen onaylar", [
                    f"{r['approval_id']} · {r['project']} · {r['operation']} · {r['risk']} · son {r['expires_at'][:16]}"
                    for r in rows] or ["Bekleyen onay yok."], pid
            if cmd == "/beklemeler":
                from .limit_wait import scheduled
                rows = scheduled(conn)
                return "Jarvis · limit beklemeleri", [
                    f"{r['project']}:{r['task_id']} ({r['task_run_id']}) · devam {r['resume_at'][:16]} UTC"
                    for r in rows] or ["Planlı bekleme yok."], None
            if cmd == "/geri":
                from .presence import request_return
                pid = prj.resolve(conn, args[0] if args else None, projects_dir)
                acts = request_return(conn, pid, actor, notifier)
                return "Jarvis · kontrol", [f"{a['project']}: {a['from']} -> {a['to']} ({a['note']})" for a in acts] or \
                    [f"{pid}: Jarvis'in yürüttüğü veya beklettiği bir iş yok."], pid
            return "Jarvis", [f"Bilinmeyen komut: {cmd}", *HELP], None
        except prj.ProjectError as e:
            return "Jarvis", [f"Hata: {e}"], None

    def plain(conn, text, actor):
        if remote.interpret is not None:  # the conversation answers a proposed next task itself (core/chat.py)
            from .chat import handle as converse
            return converse(conn, text, actor, remote, fallback=deterministic)
        from datetime import datetime, timezone
        named = rm.mentioned_projects(text, projects_dir)
        # the owner's clear yes/no to the next task Jarvis proposed and asked about, received now
        return rm.answer_next_offer(conn, text, actor, remote, received_at=datetime.now(timezone.utc).isoformat(),
                                    project=named[0] if len(named) == 1 else None) or deterministic(conn, text, actor)

    def deterministic(conn, text, actor):
        pending = rm.needs_info_request(conn)
        if len(pending) == 1:
            return rm.answer_info(conn, pending[0], text, actor, remote)
        if len(pending) > 1:
            return "Jarvis", ["Birden fazla istek bilgi bekliyor; hangisine yanıt verdiğinizi belirtin:",
                              *[f"/yanit {r} <metin>" for r in pending]], None
        if is_continuation(text):
            return rm.submit(conn, text, actor, remote)
        if len(text.split()) < 3:
            return "Jarvis", ["Görev isteği için ne yapılacağını birkaç kelimeyle yazın (veya /yardim)."], None
        return rm.submit(conn, text, actor, remote)

    def remote_command(conn, cmd, args, text, actor):
        rest = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
        if cmd == "/gorev":
            if not rest.strip():
                return "Jarvis · görev isteği", ["Kullanım: /gorev [proje] <ne yapılacak>", *HELP[8:11]], None
            first = rest.split(None, 1)
            hint = first[0] if first[0] in list_project_ids(projects_dir) and len(first) > 1 else None
            return rm.submit(conn, first[1] if hint else rest, actor, remote, project_hint=hint)
        if cmd == "/sonraki":
            hint = args[0] if args and args[0] in list_project_ids(projects_dir) else None
            if args and hint is None:
                return "Jarvis", [f"Bilinmeyen proje: {args[0]}. Kayıtlı projeler: "
                                  f"{', '.join(list_project_ids(projects_dir)) or '-'}"], None
            return rm.submit(conn, "sıradaki görev", actor, remote, project_hint=hint, kind="next")
        if cmd == "/yanit":
            if len(args) < 2:
                return "Jarvis", ["Kullanım: /yanit <istek> <metin>"], None
            return rm.answer_info(conn, args[0], rest.split(None, 1)[1], actor, remote)
        if cmd == "/gorevler":
            return "Jarvis · uzaktan görevler", rm.list_lines(conn), None
        if not args and cmd != "/devral":
            return "Jarvis", [f"Kullanım: {cmd} <kimlik>"], None
        if cmd == "/takip":
            return "Jarvis · görev takibi", rm.status_lines(conn, args[0]), rm._row(conn, args[0])["project"]
        if cmd == "/iptal":
            return "Jarvis · iptal", rm.cancel(conn, args[0], actor), rm._row(conn, args[0])["project"]
        if cmd == "/yenile":
            return rm.repropose(conn, args[0], actor)
        if cmd == "/commit":
            from .commit_flow import CommitError, propose
            try:
                aid, _ = propose(conn, args[0], notifier, projects_dir, ttl_s=remote.approval_ttl_s)
            except (CommitError, ValueError, KeyError) as e:
                return "Jarvis · commit önerilemedi", [f"Neden: {e}"], None
            return "Jarvis · commit onayı istendi", [
                f"Onay {aid} gönderildi; Onayla düğmesine basınca Jarvis commit'i yapar ve doğrular. Push yapılmaz."], None
        if cmd == "/devam":
            return rm.continue_task(conn, args[0], actor, remote, *args[1:3])
        pid = prj.resolve(conn, args[0] if args else None, projects_dir)
        return "Jarvis · kontrol", rm.take_back(conn, pid, actor, notifier), pid
    handle.deterministic = deterministic          # the chat lane's no-understanding path (core/chat.work_one)
    return handle


REMOTE = ("/gorev", "/sonraki", "/yanit", "/gorevler", "/takip", "/iptal", "/yenile", "/commit", "/devam", "/devral")


def status_lines(conn: sqlite3.Connection, pid: str, projects_dir: Path = PROJECTS_DIR) -> list[str]:
    from .config import load_project_config
    cfg = load_project_config(pid, projects_dir)
    st = ProjectState.load(conn, pid)
    last = conn.execute("SELECT * FROM task_runs WHERE project = ? ORDER BY created_at DESC LIMIT 1", (pid,)).fetchone()
    pend = conn.execute("SELECT COUNT(*) FROM approvals WHERE project = ? AND status = 'PENDING'", (pid,)).fetchone()[0]
    gate = prj.writer_gate(conn, pid, projects_dir)
    from .planning import progress_line
    lines = [f"Proje: {pid} — {cfg.display_name}", progress_line(conn, cfg), f"Sahiplik: {st.ownership.value}",
             f"Bekleyen onay: {pend}",
             f"Writer: {'açık' if not gate else 'kapalı — ' + '; '.join(gate[:2])}"]
    if last:
        lines.append(f"Son görev: {last['task_id']} ({last['task_run_id']}) {last['status']}/{last['stage']}"
                     + (f" · devam {last['resume_at'][:16]} UTC" if last["resume_at"] else ""))
    return lines
