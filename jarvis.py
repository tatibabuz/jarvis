"""Jarvis — one central, project-agnostic orchestrator for Claude Code (Writer + read-only Reviewer).

<project> is a registered project id; where it is optional, the selected project is used.

Projects (G1/G5; every change is an owner approval, applied by `tick`/`telegram-poll`/`project-apply`)
  python jarvis.py projects                      registered projects, ownership, Writer gate, selection
  python jarvis.py project-register <id> --repo PATH --name NAME [--protected F ...]   register (approval)
  python jarvis.py project-create <id> --path NEWDIR --name NAME   create a NEW project (high-risk approval)
  python jarvis.py project-select <id>           make <id> the default project for commands and Telegram
  python jarvis.py project-instructions [<id>]   instruction files (CLAUDE.md, AGENTS.md, .claude/): state + re-review
  python jarvis.py project-writer-enable [<id>]  allow the Writer in the repository (high-risk approval, gated)
  python jarvis.py project-writer-disable [<id>] withdraw it (immediate, no approval needed)
  python jarvis.py project-deregister <id>       remove from Jarvis (approval); project files are never touched
  python jarvis.py project-apply                 apply answered project/security approvals now
  python jarvis.py security-gate status|close <gate>   owner decision on a security gate (e.g. F-B1; high risk)
  python jarvis.py task-template [<project>] <task_id> [-o FILE]   task contract skeleton (templates/)

Commits and task ranges (C6; never push or deploy)
  python jarvis.py commit-propose <task_run_id>  commit an ACCEPTED task (approval); Jarvis verifies the commit
  python jarvis.py plan-propose <range.json>     authorize an ordered task range (high-risk approval)
  python jarvis.py plans                         task ranges: progress, waits, halts
  python jarvis.py plan-halt <plan_id>           stop a range now (no approval needed)

General
  python jarvis.py setup             store the new Telegram bot in Windows Credential Manager
  python jarvis.py inspect [<project>]   read-only git / Claude session / context snapshot
  python jarvis.py review [<project>] [--profile P]   inspect + structured Claude status review (no tools)
  python jarvis.py status [id]       persisted state
  python jarvis.py audit [id] [-n N] recent audit entries
  python jarvis.py claude-check [profile]   subscription auth check per Claude profile
  python jarvis.py claude-pin [profile]     pin profile(s) to the logged-in account (local, git-ignored)
  python jarvis.py claude-probe <profile>   one harmless no-tool `claude -p` run in a temp directory
  python jarvis.py task-propose <contract.json> --workspace W --writer P --reviewer P   offer ONE task (approval)
  python jarvis.py approve <approval_id> <nonce> [--reject]     answer an approval locally
  python jarvis.py task-run <task_run_id>        Writer -> evidence -> read-only Reviewer (bounded), then stop
  python jarvis.py task-status [task_run_id]     task runs and recovery checkpoints
  python jarvis.py handback-ack <project>        owner takes control back (HUMAN_ACTIVE)
  python jarvis.py lock-release <workspace> --reason R   force-release a workspace lock (audited)
  python jarvis.py profiles                      Claude profiles: auth, identity pin, reported usage limit
  python jarvis.py continuation-build <task_run_id>   package an unfinished task (evidence, diff, tests, verdicts)
  python jarvis.py handoff <package_id> --writer P --reviewer P   offer the continuation on chosen profiles (approval)
  python jarvis.py recover                       reconcile interrupted runs (also automatic before acting)
  python jarvis.py telegram-check                bot identity, webhook off, allowlist (no secrets printed)
  python jarvis.py telegram-poll [--wait S]      process Telegram buttons and commands (/yardim) once
  python jarvis.py waits                         usage-limit waits: when each paused task may continue, and why
  python jarvis.py tick                          one pass: recover, presence, Telegram, approvals, retries, ranges
  python jarvis.py serve [--interval S]          repeat `tick` until stopped (Ctrl+C); one instance only
  python jarvis.py presence                      presence state (idle/lock) as Jarvis sees it
  python jarvis.py return [<project>]            take control back now: Jarvis stops at the next safe point
  python jarvis.py takeover <task_run_id> [--writer P --reviewer P]   delegate again (needs approval)
  python jarvis.py startup install|remove|status   Task Scheduler logon task running `serve`

Remote delegation (Telegram, owner only; `serve`/`tick` process it — no local command is needed)
  /gorev [proje] <ne yapılacak> in the bot, approve the proposal with its button; progress and the result
  arrive in Telegram (/yardim lists /takip /iptal /commit /devam /devral).
  python jarvis.py remote [request_id]          remote requests and their state (read-only)

Telephone (Phase D; provider in config/phone.json: null = none, "netgsm" = Netgsm SIP with Jarvis's own voice)
  python jarvis.py phone-setup                   owner number + PIN into Windows Credential Manager (PIN hashed)
  python jarvis.py netgsm-setup                  Netgsm SIP user name + password into Credential Manager
  python jarvis.py phone-status                  provider, identity, lockout, Netgsm line, recent calls (masked)
  python jarvis.py phone-simulate inbound|outbound [approval_id]   try the call dialogue on the console (no call)

Voice (natural conversation; local models under %LOCALAPPDATA%/Jarvis/models, config/voice.json)
  python jarvis.py voice-setup [--download]      check (or fetch) the local speech models
  python jarvis.py voice-preview [--play]        comparable Turkish + English samples of every voice candidate
  python jarvis.py voice-chat [--text]           talk to Jarvis with this PC's microphone and speaker
                                                 (status and questions; approvals only by phone or Telegram)
"""
from __future__ import annotations
import argparse
import getpass
import logging
import re
import sys
import time

from core import credentials as cr
from core.audit import tail_events
from core.config import LOGS_DIR, load_project_config
from core.db import connect
from core.guards import assert_storage_not_onedrive
from core.state import ProjectState
from core.redact import redact
from core.telegram import TelegramError, TelegramNotifier

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

log = logging.getLogger("jarvis")


class _RedactFilter(logging.Filter):
    """Defense in depth: nothing that looks like a secret reaches logs/jarvis.log."""
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg, record.args = redact(record.getMessage()), None
        return True


def _notifier() -> TelegramNotifier:
    from core.claude_cli import load_profiles
    from core.humanize import claude_humanizer
    n = TelegramNotifier(cr.get_credential(cr.TELEGRAM_BOT_TOKEN), cr.get_credential(cr.TELEGRAM_CHAT_ID))
    n.humanize = claude_humanizer(load_profiles)       # every message told in plain words first
    return n


def cmd_setup(_args) -> None:
    print(f"Kimlik deposu: {cr.backend_name()}")
    token = getpass.getpass("YENİ geliştirme botunun Telegram token'ı (gizli girilir; boş = değiştirme): ").strip()
    if token:
        try:
            info = TelegramNotifier(token, "x").check()
        except TelegramError as e:
            sys.exit(f"Token doğrulanamadı ({e}); kaydedilmedi.")
        if not info["ok"]:
            sys.exit(f"Telegram token'ı reddetti ({info['error']}); kaydedilmedi.")
        cr.set_credential(cr.TELEGRAM_BOT_TOKEN, token)
        del token
        print(f"Telegram token kaydedildi: bot @{info['bot_username']} ({info['bot_name']})")

    if cr.get_credential(cr.TELEGRAM_BOT_TOKEN):
        input("Telegram'da yeni bota /start yaz, sonra Enter'a bas...")
        chats = TelegramNotifier(cr.get_credential(cr.TELEGRAM_BOT_TOKEN), "x").discover_chats()
        if not chats:
            print("Bota gelen özel mesaj bulunamadı. /start gönderip setup'ı tekrar çalıştır.")
        else:
            for i, c in enumerate(chats):
                print(f"  [{i}] user_id={c['user_id']} @{c['username']}")
            if len(chats) > 1:
                print("UYARI: bota birden fazla kişi yazmış. Yalnızca KENDİ hesabını seç.")
            idx = int(input("Hangisi sensin? Numara: ").strip() or "0")
            chosen = chats[idx]
            cr.set_credential(cr.TELEGRAM_CHAT_ID, str(chosen["chat_id"]))
            cr.set_credential(cr.TELEGRAM_ALLOWED_USER_IDS, str(chosen["user_id"]))
            conn = connect()
            ok = _notifier().send(conn, f"setup-test:{chosen['chat_id']}:{getpass.getuser()}",
                                  "Jarvis · kurulum", ["Geliştirme köprüsü bu sohbete bağlandı."])
            print("Test mesajı gönderildi." if ok else "Test mesajı gönderilemedi.")
    print("Claude profilleri için: python jarvis.py claude-check")


def _project(conn, given) -> str:
    from core.projects import ProjectError, resolve
    try:
        return resolve(conn, given)
    except ProjectError as e:
        sys.exit(f"Proje seçilemedi: {e}")


def cmd_inspect(args) -> None:
    from core.bridge import inspect
    from core.planning import effective_config
    cfg = effective_config(connect(), load_project_config(_project(connect(), args.project)))
    rep = inspect(connect(), cfg, notifier=_notifier())
    g = rep.git
    print(f"\n[{cfg.display_name}] {cfg.repo_path}")
    print(f"  Dal / HEAD        : {g.branch} / {g.head_short}  {g.head_message}")
    print(f"  Kabul edilen ile  : {'eşleşiyor' if rep.head_matches_accepted else 'EŞLEŞMİYOR'} ({(cfg.last_accepted_commit or 'kayıtlı değil')[:12]})")
    print(f"  Çalışma ağacı     : {'temiz' if rep.clean_except_protected else 'değişiklik var'} (korumalı hariç)  untracked={g.untracked} modified={g.modified}")
    print(f"  Görev             : {cfg.current_task} (yetkili: {'evet' if cfg.current_task in cfg.authorized_tasks else 'hayır'})")
    for rel, p in rep.protected.items():
        print(f"  Korumalı          : {rel} sha256={str(p['sha256'])[:12]} değişti={p['changed_since_last_inspect']} git-takipli={p['tracked_by_git']}")
    print(f"  Claude oturumları : " + (", ".join(f"{s.session_id} ({s.modified_at[:16]})" for s in rep.sessions) or "yok"))
    print(f"  Claude süreçleri  : makinede {len(rep.running_claude_pids)} (repoya eşlenemez; Phase B'de kilitle çözülür)")
    print(f"  Bağlam kaynakları : {rep.context_sources}")
    if rep.context_missing:
        print(f"  Eksik bağlam      : {rep.context_missing}")


def cmd_review(args) -> None:
    from core.bridge import review
    from core.claude_cli import ensure_profile_ready, load_profiles, ClaudeCliError
    cfg = load_project_config(_project(connect(), args.project))
    profiles = load_profiles()
    name = args.profile or cfg.review.profile
    if name not in profiles:
        sys.exit(f"Bilinmeyen Claude profili: {name}")
    try:
        ensure_profile_ready(profiles[name])
    except ClaudeCliError as e:
        sys.exit(f"Claude profili kullanılamaz ({e.failure.value}): {e.detail}")
    out = review(connect(), cfg, profiles[name], notifier=_notifier())
    r = out.result
    print(f"\nKarar      : {r.decision}" + (f"  (model: {out.raw_decision})" if out.raw_decision != r.decision else ""))
    if out.policy_notes:
        print(f"Politika   : {out.policy_notes}")
    print(f"Özet       : {r.summary_tr}")
    print(f"Gerekçe    : {r.reason_en}")
    for e in r.evidence:
        print(f"  kanıt    : {e}")
    for e in r.evidence_gaps:
        print(f"  eksik    : {e}")
    for d in r.unresolved_human_decisions:
        print(f"  karar?   : [{d.topic}] {d.question_tr}")
    print(f"Enjeksiyon : {'şüpheli' if r.injection_suspected else 'yok'}")
    print(f"Sonraki    : {r.recommended_next_step_tr}")
    if out.failure:
        print(f"Claude     : {out.failure.value}" + (" (geçici)" if out.recoverable else ""))
    print(f"Token      : {out.tokens_in}+{out.tokens_out} (abonelik, profil {name})  review_id={out.review_id}"
          f"  run_id={out.run_id}")


def cmd_status(args) -> None:
    conn = connect()
    ids = [args.project] if args.project else ProjectState.all_ids(conn)
    if not ids:
        print("Henüz kayıtlı durum yok. Önce: python jarvis.py inspect <id>")
    for pid in ids:
        s = ProjectState.load(conn, pid)
        try:        # the task pointer as Jarvis's accepted progress advances it, not the last inspect's copy
            from core.planning import effective_config
            eff = effective_config(conn, load_project_config(pid))
            s.current_task, s.last_accepted_commit = eff.current_task, eff.last_accepted_commit
        except (FileNotFoundError, ValueError):
            pass
        print(f"\n== {pid} ==")
        for k in ("ownership", "workflow_stage", "current_task", "authorized_tasks", "last_accepted_commit",
                  "last_git_head", "head_matches_accepted", "last_git_clean", "latest_claude_session_id",
                  "claude_resume_command", "last_inspect_at", "last_review_decision", "last_review_summary_tr",
                  "last_review_at", "updated_at"):
            v = getattr(s, k)
            print(f"  {k:26}: {v.value if hasattr(v, 'value') else v}")


def cmd_audit(args) -> None:
    for e in tail_events(connect(), args.project, args.n):
        print(e)


def cmd_claude_check(args) -> None:
    from core.audit import log_event
    from core.claude_cli import check_auth, load_profiles
    from core.db import transaction
    profiles = load_profiles()
    names = [args.profile] if args.profile else sorted(profiles)
    conn = connect()
    failed = False
    for name in names:
        if name not in profiles:
            sys.exit(f"Bilinmeyen Claude profili: {name} (tanımlı: {', '.join(sorted(profiles))})")
        st = check_auth(profiles[name])
        failed |= not st.ok
        with transaction(conn):
            log_event(conn, "claude_auth_check", "jarvis", {
                "profile": name, "ok": st.ok, "failure": st.failure.value if st.failure else None,
                "detail": st.detail, "auth_method": st.auth_method, "subscription": st.subscription_type,
                "account_fingerprint": (st.account_fingerprint or "")[:8]})
        print(f"\n[{name}] {'TAMAM' if st.ok else 'SORUN: ' + st.failure.value}")
        print(f"  Ayrıntı         : {st.detail}")
        print(f"  Giriş / yöntem  : {st.logged_in} / {st.auth_method} ({st.api_provider})")
        print(f"  Abonelik        : {st.subscription_type}")
        print(f"  Config dizini   : {st.config_directory}")
        pin = profiles[name].expected_account_sha256
        print(f"  Hesap parmak izi: {(st.account_fingerprint or '-')[:8]}… "
              f"(sabitleme: {'var, eşleşiyor' if pin and st.ok else 'var, EŞLEŞMİYOR' if pin else 'yok'})")
        _print_availability(conn, name)
    if failed:
        sys.exit(1)


def _print_availability(conn, name: str) -> None:
    from core.claude_cli import profile_availability
    a = profile_availability(conn, name)
    if a.state == "UNKNOWN":
        print("  Kullanım limiti : kayıtlı sinyal yok (tahmin edilmez)")
    elif a.available:
        print("  Kullanım limiti : yok (son Claude çalıştırması başarılı veya sıfırlama zamanı geçti)")
    else:
        print(f"  Kullanım limiti : VAR ({a.limit_type}), Claude'un bildirdiği sıfırlama: {a.resets_at}")


def cmd_profiles(_args) -> None:
    cmd_claude_check(argparse.Namespace(profile=None))


def cmd_continuation_build(args) -> None:
    from core.continuation import ContinuationError, build_package
    conn = connect()
    _reconcile(conn)
    try:
        pkg = build_package(conn, args.task_run_id)
    except ContinuationError as e:
        sys.exit(f"Paket oluşturulamadı: {e}")
    d = pkg.data
    print(f"Devam paketi: {pkg.package_id}  sha256 {pkg.sha256[:16]}…  (sürüm {d['package_version']})")
    print(f"  Kaynak        : {d['source']['task_run_id']} ({d['source']['status']}), writer {d['source']['writer_profile']}")
    print(f"  Değişen       : {', '.join(d['git']['changed_files']) or '-'}")
    print(f"  Jarvis testi  : {'geçti' if d['tests']['passed'] else 'geçmedi'}")
    print(f"  Açık kriterler: {len(d['remaining_work']['open_criteria'])}")
    print(f"  Enjeksiyon    : {'ŞÜPHELİ — devam reddedilir' if d['injection']['suspected'] else 'yok'}")
    print(f"  Oturumlar     : {len(d['source_sessions'])} (aktarılamaz; devam yeni oturumla başlar)")
    print(f"Sonra: python jarvis.py handoff {pkg.package_id} --writer <profil> --reviewer <profil>")


def cmd_handoff(args) -> None:
    from core.claude_cli import ClaudeCliError, ensure_profile_ready, load_profiles
    from core.continuation import ContinuationError, propose_continuation
    profiles = load_profiles()
    for n in (args.writer, args.reviewer):
        if n not in profiles:
            sys.exit(f"Bilinmeyen Claude profili: {n}")
        try:
            ensure_profile_ready(profiles[n])
        except ClaudeCliError as e:
            sys.exit(f"Profil {n} kullanılamaz ({e.failure.value}): {e.detail}")
    conn = connect()
    _reconcile(conn)
    try:
        hp = propose_continuation(conn, args.package_id, profiles[args.writer], profiles[args.reviewer],
                                  notifier=_notifier(), ttl_s=args.ttl_min * 60)
    except ContinuationError as e:
        sys.exit(f"Devam önerilemedi: {e}")
    print(f"Devam çalıştırması: {hp.task_run_id}  (writer {args.writer}, reviewer {args.reviewer}; yeni oturum)")
    print(f"Onay (Telegram düğmesi veya): python jarvis.py approve {hp.approval_id} {hp.nonce}")
    print(f"Sonra: python jarvis.py task-run {hp.task_run_id}")


def cmd_claude_pin(args) -> None:
    """Pin each profile to the account it is logged in to now. The fingerprint is written to the
    git-ignored local file and never printed in full."""
    from core.claude_cli import PINS_FILE, check_auth, load_profiles, save_pin
    profiles = load_profiles()
    for name in ([args.profile] if args.profile else sorted(profiles)):
        prof = profiles[name]
        st = check_auth(prof.model_copy(update={"expected_account_sha256": None}))
        if not st.ok or not st.account_fingerprint:
            sys.exit(f"[{name}] sabitlenemedi: {st.failure.value if st.failure else 'hesap kimliği yok'} {st.detail}")
        if prof.expected_account_sha256 and prof.expected_account_sha256 != st.account_fingerprint and not args.replace:
            sys.exit(f"[{name}] mevcut sabitleme farklı bir hesaba ait; değiştirmek için --replace kullan.")
        save_pin(name, st.account_fingerprint)
        print(f"[{name}] sabitlendi: {st.account_fingerprint[:8]}… -> {PINS_FILE}")


def cmd_claude_probe(args) -> None:
    import shutil
    import tempfile
    from pathlib import Path
    from core.claude_cli import RunRequest, check_auth, load_profiles, run
    profiles = load_profiles()
    if args.profile not in profiles:
        sys.exit(f"Bilinmeyen Claude profili: {args.profile}")
    profile = profiles[args.profile]
    st = check_auth(profile)
    if not st.ok:
        sys.exit(f"Profil kullanılamaz ({st.failure.value}): {st.detail}")
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-probe-"))
    try:
        out = run(connect(), RunRequest(
            project_id="jarvis", role="probe", profile=profile, cwd=tmp, tools=[], model=args.model,
            prompt='Return {"ok": true, "word": "pong"} as structured output.', timeout_s=args.timeout,
            json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}, "word": {"type": "string"}},
                         "required": ["ok", "word"]},
            persist_session=False))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nSonuç       : {'TAMAM' if out.ok else 'SORUN: ' + out.failure.value} ({out.detail})")
    print(f"Run / oturum: {out.run_id} / {out.session_id}")
    print(f"Araçlar     : {out.init_tools}")
    print(f"Çıktı       : {out.structured_output}")
    print(f"Kullanım    : {out.usage}")
    print(f"Limit       : {out.rate_limit and {k: out.rate_limit.get(k) for k in ('status', 'rateLimitType')}}")
    print(f"Kanıt       : {out.evidence_dir}")
    if not out.ok:
        sys.exit(1)


def _flow_settings():
    from core.claude_cli import load_profiles
    from core.task_flow import FlowSettings
    from core.presence import sample
    return FlowSettings(session_dirs=[(n, pr.effective_config_dir / "projects") for n, pr in load_profiles().items()],
                        presence_sampler=sample)


def _reconcile(conn, quiet: bool = True):
    """Startup recovery (Phase C1). Never re-runs anything; prints only when something changed."""
    from core.recovery import reconcile
    rep = reconcile(conn, notifier=_notifier())
    if rep.changed or not quiet:
        for c in rep.claude_runs:
            print(f"[kurtarma] Claude çalıştırması {c['run_id'][:12]} ({c['role']}/{c['profile']}): {c['status']}"
                  + (f", yetim süreç sonlandırıldı (pid {c['killed_child_pid']})" if c["killed_child_pid"] else ""))
        for t in rep.task_runs:
            print(f"[kurtarma] Görev {t['task_key']} ({t['task_run_id']}): KESİNTİYE UĞRADI, son adım {t['last_stage']}, "
                  f"sahiplik {t['ownership'][0]} -> {t['ownership'][1]}")
            print(f"           {t['recommendation']}")
        if rep.sandbox_cleaned:
            print(f"[kurtarma] Temizlenen sandbox dizini: {len(rep.sandbox_cleaned)}")
        if rep.approvals_expired:
            print(f"[kurtarma] Süresi dolan onay: {rep.approvals_expired}")
    if not quiet:
        for a in rep.active:
            print(f"[etkin]   {a}")
        if not rep.changed:
            print("Kurtarılacak bir şey yok.")
    return rep


def cmd_recover(_args) -> None:
    _reconcile(connect(), quiet=False)


def cmd_task_propose(args) -> None:
    import json
    from pathlib import Path
    from core.task_contract import TaskContract
    from core.task_flow import propose
    contract = TaskContract.model_validate(json.loads(Path(args.contract).read_text(encoding="utf-8")))
    conn = connect()
    _reconcile(conn)
    p = propose(conn, contract, Path(args.workspace), args.writer, args.reviewer, notifier=_notifier(),
                ttl_s=args.ttl_min * 60)
    print(f"Görev çalıştırması: {p.task_run_id}  durum: {p.status}")
    if p.approval_id:
        print(f"Onay (Telegram düğmesi veya): python jarvis.py approve {p.approval_id} {p.nonce}")
        print(f"Sonra: python jarvis.py task-run {p.task_run_id}")


def cmd_approve(args) -> None:
    from core.approvals import answer
    ok, msg = answer(connect(), args.approval_id, args.nonce, "reject" if args.reject else "approve",
                     actor=f"cli:{getpass.getuser()}", channel="cli")
    print(msg)
    if not ok:
        sys.exit(1)


def cmd_task_run(args) -> None:
    from core.claude_cli import load_profiles
    from core.task_flow import run, _row
    conn = connect()
    _reconcile(conn)
    row = _row(conn, args.task_run_id)
    profiles = load_profiles()
    out = run(conn, args.task_run_id, profiles[row["writer_profile"]], profiles[row["reviewer_profile"]],
              _flow_settings(), notifier=_notifier())
    from core.task_flow import handback_lines_tr
    print("\n".join(handback_lines_tr(out.handback)))


def cmd_task_status(args) -> None:
    from core.task_flow import checkpoints
    conn = connect()
    if args.task_run_id:
        rows = conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (args.task_run_id,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM task_runs ORDER BY created_at DESC LIMIT 20").fetchall()
    for r in rows:
        kind = (" [devam " + str(r["continuation_package_id"]) + "]" if r["kind"] == "continuation" else
                f" [yeniden deneme {r['retry_index']} <- {r['retry_of']}]" if r["kind"] == "retry" else
                f" [aralık {r['plan_id']} #{r['plan_index'] + 1}]" if r["kind"] == "plan" else "")
        kind += f" [commit {r['commit_sha'][:12]}]" if r["commit_sha"] else ""
        print(f"{r['task_run_id']}{kind}  {r['project']}:{r['task_id']}  {r['status']}/{r['stage']}  deneme={r['attempt']}  "
              f"karar={r['last_decision']}  writer={r['writer_profile']} reviewer={r['reviewer_profile']}")
        if args.task_run_id:
            for c in checkpoints(conn, r["task_run_id"]):
                print(f"   {c['ts'][:19]}  {c['stage']}")


def cmd_handback_ack(args) -> None:
    from core.advance import halt_project
    from core.ownership import OwnershipState
    from core.state import set_ownership
    conn = connect()
    halt_project(conn, args.project, "the owner took control back (handback-ack)", _notifier())
    s = set_ownership(conn, args.project, OwnershipState.HUMAN_ACTIVE, f"owner acknowledged: {args.note}")
    print(f"{args.project}: sahiplik {s.ownership.value}")


def cmd_lock_release(args) -> None:
    from pathlib import Path
    from core.workspace_lock import force_release
    prev = force_release(connect(), Path(args.workspace), f"cli:{getpass.getuser()}", args.reason)
    print(f"Kilit bırakıldı (önceki: {prev.holder if prev else 'yok'})")


def _allowed_ids() -> set[int]:
    return {int(x) for x in (cr.get_credential(cr.TELEGRAM_ALLOWED_USER_IDS) or "").split(",") if x.strip()}


def cmd_telegram_check(_args) -> None:
    n, ids = _notifier(), _allowed_ids()
    print(f"Kimlik deposu      : {cr.backend_name()}")
    print(f"Bot token          : {'kayıtlı' if n.token else 'YOK'}")
    print(f"Sohbet kimliği     : {'kayıtlı' if n.chat_id else 'YOK'}")
    print(f"İzinli kullanıcı   : {len(ids)} adet")
    if not n.token:
        sys.exit(1)
    try:
        info = n.check()
    except TelegramError as e:
        sys.exit(f"Telegram'a ulaşılamadı: {e}")
    print(f"Bot                : {'@' + str(info['bot_username']) if info['ok'] else 'GEÇERSİZ: ' + str(info['error'])}"
          f" ({info['bot_name']})")
    print(f"Webhook            : {'AYARLI — polling ile çakışır, kapatılmalı' if info['webhook_url_set'] else 'yok (yalnız giden polling)'}")
    print(f"Bekleyen güncelleme: {info['pending_updates']}")
    ok = info["ok"] and not info["webhook_url_set"] and n.chat_id and len(ids) == 1
    print("Durum              : " + ("HAZIR" if ok else "EKSİK"))
    if not ok:
        sys.exit(1)


def _spawn_task_run(task_run_id: str) -> int:
    """Remote tasks run in their own `jarvis.py task-run` process so `serve` keeps answering Telegram
    (status, /geri) while the Writer works. The task run's own approval and checks apply unchanged."""
    import subprocess
    from pathlib import Path
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    with open(LOGS_DIR / f"task-run-{task_run_id}.log", "ab") as out:
        p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "task-run", task_run_id],
                             cwd=str(Path(__file__).resolve().parent), stdin=subprocess.DEVNULL, stdout=out,
                             stderr=subprocess.STDOUT, creationflags=flags)
    return p.pid


def _remote_ctx(notifier, lanes=None):
    from core.chat import claude_interpreter
    from core.claude_cli import load_profiles
    from core.remote import RemoteContext
    from core.research import claude_research
    from core.scoping import claude_scoper
    from core.session_digest import claude_summarizer
    return RemoteContext(notifier=notifier, executor=_spawn_task_run, interpret=claude_interpreter(load_profiles),
                         scoper=claude_scoper(load_profiles), summarizer=claude_summarizer(load_profiles), lanes=lanes,
                         research=claude_research(load_profiles))


def _background_work(conn, ctx, _force) -> bool:
    """The `work` lane under `serve` (inline in `tick`): limit retries and task ranges start their Writer/Reviewer
    in separate `task-run` processes; approved commits; profile-switch offers. Never polls Telegram."""
    from core.advance import schedule
    from core.claude_cli import load_profiles
    from core.limit_wait import run_due
    from core.remote import offer_switches
    notifier = ctx.notifier
    for r in run_due(conn, load_profiles(), _flow_settings(), notifier=notifier, executor=_spawn_task_run):
        print(f"[limit] {r['task_run_id']}: " + (f"yeniden deneme {r['started']} -> {r['status']}"
                                               if r["started"] else f"başlatılmadı ({r['detail']})"))
    for r in schedule(conn, load_profiles(), _flow_settings(), notifier, executor=_spawn_task_run):
        print(f"[aralık] {r['plan_id']} görev {r['index'] + 1} ({r['project']}, writer {r['writer']}) -> {r['status']}")
    for line in _apply_c6(conn, notifier):
        print(line)
    for line in offer_switches(conn, ctx):
        print(f"[uzak] {line}")
    return False


def _start_lanes():
    """`serve` only: the background lanes (core/lanes.py). The main loop keeps reading Telegram."""
    from core import chat
    from core.lanes import Lane, Lanes
    from core import research
    from core.remote import background
    from core.tg_commands import make_handler
    holder = {}

    def make_ctx():
        return _remote_ctx(_notifier(), holder.get("lanes"))

    def chat_work(conn, ctx, force):
        return chat.work_one(conn, ctx, fallback=make_handler(notifier=ctx.notifier, remote=ctx).deterministic,
                             force=force)
    from core.watch import watch_pass
    lanes = Lanes({"chat": Lane("chat", chat_work, connect, make_ctx, idle_s=30),
                   "requests": Lane("requests", background, connect, make_ctx, idle_s=30),
                   "work": Lane("work", _background_work, connect, make_ctx, idle_s=30),
                   "watch": Lane("watch", watch_pass, connect, make_ctx, idle_s=60),
                   "research": Lane("research", lambda c, x, f: research.work_one(c, x, f, kind="business"),
                                    connect, make_ctx, idle_s=60),
                   "answers": Lane("answers", lambda c, x, f: research.work_one(c, x, f, kind="question"),
                                   connect, make_ctx, idle_s=60)})
    from core import pc
    lanes.lanes["usage"] = Lane("usage", pc.Watcher(), connect, make_ctx, idle_s=pc.SAMPLE_S)
    from core import meet
    lanes.lanes["meet"] = Lane("meet", meet.work_one, connect, make_ctx, idle_s=meet.WATCH_S)
    holder["lanes"] = lanes
    return lanes.start()


def _apply_remote(conn, notifier, lanes=None) -> list[str]:
    from core.remote import sync
    return [f"[uzak] {l}" for l in sync(conn, _remote_ctx(notifier, lanes))]


def _serve_running(conn) -> bool:
    """Another live `serve` holds the lease: it alone polls Telegram and runs the background work."""
    import json
    import os
    from core.procs import owner_alive
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (_SERVE_LEASE,)).fetchone()
    if not row:
        return False
    held = json.loads(row["value"])
    return held["pid"] != os.getpid() and owner_alive(held["pid"], held["started_at"])


def cmd_telegram_poll(args) -> None:
    ids = _allowed_ids()
    if not ids:
        sys.exit("Telegram izinli kullanıcı yok. Önce: python jarvis.py setup")
    conn = connect()
    if _serve_running(conn):     # one Telegram poller only: two would compete for updates
        sys.exit("Jarvis serve çalışıyor; Telegram'ı o okuyor. Ayrı telegram-poll çalıştırılmaz.")
    _reconcile(conn)
    from core.projects import apply_approved
    from core.tg_commands import make_handler
    n = _notifier()
    for line in n.poll_once(conn, ids, wait_s=min(max(args.wait, 0), 30),
                            commands=make_handler(notifier=n, remote=_remote_ctx(n))):
        print(line)
    for line in apply_approved(conn, n):
        print(f"[proje] {line}")
    for line in _apply_c6(conn, n):
        print(line)
    for line in _apply_remote(conn, n):
        print(line)


def _apply_phone(conn, notifier) -> list[str]:
    """Phase D phone-first authorization calls. Without a configured provider and owner identity nothing is
    called, and any approval held for the phone is offered on Telegram."""
    from core import phone
    return [f"[telefon] {l}" for l in phone.escalate(conn, phone.context(notifier))]


def cmd_phone_setup(_args) -> None:
    from core import phone
    number = input("Telefon numaranız (E.164, örn. +905551112233): ").strip()
    pin = getpass.getpass("Telefon PIN'i (6-10 hane, gizli): ").strip()
    if pin != getpass.getpass("PIN tekrar: ").strip():
        sys.exit("PIN'ler eşleşmiyor; kaydedilmedi.")
    try:
        phone.store_identity(number, pin)
    except phone.PhoneError as e:
        sys.exit(f"Kaydedilmedi: {e}")
    del pin
    from core.audit import log_event
    from core.db import transaction
    conn = connect()
    with transaction(conn):
        log_event(conn, "phone_identity_set", "jarvis", {"number": phone.mask(phone.normalize_number(number)),
                                                         "actor": f"cli:{getpass.getuser()}"})
    print(f"Kaydedildi: {phone.mask(phone.normalize_number(number))} (PIN yalnızca özet olarak saklanır).")


def cmd_netgsm_setup(_args) -> None:
    """Netgsm SIP credentials (web portal: Ses Hizmeti > Ayarlar > SIP Bilgileri) into Credential Manager.
    Does not enable telephony: config/phone.json "provider" stays as it is. No network contact."""
    from core import netgsm, phone
    user = input("Netgsm SIP kullanıcı adı: ").strip()
    pw = getpass.getpass("Netgsm SIP şifresi (gizli): ")
    try:
        netgsm.store_credentials(user, pw)
    except phone.PhoneError as e:
        sys.exit(f"Kaydedilmedi: {e}")
    del pw
    from core.audit import log_event
    from core.db import transaction
    conn = connect()
    with transaction(conn):
        log_event(conn, "netgsm_credentials_set", "jarvis", {"username": phone.mask(user),
                                                             "actor": f"cli:{getpass.getuser()}"})
    print(f"Kaydedildi: {phone.mask(user)} (şifre yalnız Windows Credential Manager'da).")


def cmd_phone_status(_args) -> None:
    from core import phone
    conn = connect()
    s, ident = phone.load_settings(), phone.load_identity()
    print(f"Sağlayıcı      : {s.provider or 'YOK — telefon yapılandırılmamış; hiçbir arama yapılmaz'}")
    if s.provider == "netgsm":
        from core import netgsm
        n = netgsm.load_settings()
        print(f"Netgsm hattı   : {n.mode} · {n.server}:{n.port} · SIP bilgileri "
              f"{'kayıtlı' if netgsm.configured() else 'YOK (python jarvis.py netgsm-setup)'} · "
              f"arama biçimi {n.dial_format} · çağrılar yalnız serve sürecinde")
    print(f"Numara / PIN   : {phone.mask(ident.number)} / {'kayıtlı' if ident.pin_hash else 'YOK'}")
    print(f"Kilit          : {phone.locked_until(conn) or 'yok'}")
    print(f"Onay akışı     : {'önce telefon, sonra Telegram' if phone.phone_first_active() else 'yalnız Telegram'}; "
          f"onay başına en çok {s.max_attempts} arama, {s.retry_after_s} sn arayla")
    for r in conn.execute("SELECT * FROM phone_calls ORDER BY created_at DESC LIMIT 10"):
        print(f"  {r['created_at'][:16]} {r['call_id']} {r['direction']}/{r['purpose']} {r['status']} "
              f"{r['outcome'] or ''} {r['number_masked']}")


def cmd_phone_simulate(args) -> None:
    """The real dialogue engine on the console: typed digits instead of a keypad. No call is placed."""
    from core import phone
    conn = connect()
    ident = phone.load_identity()
    if not ident.configured:
        sys.exit("Önce: python jarvis.py phone-setup")
    prov = phone.ConsoleProvider()
    ctx = phone.PhoneContext(settings=phone.load_settings(), provider=prov, identity=ident, notifier=_notifier())
    if args.direction == "inbound":
        p = phone.on_inbound(conn, ctx, ident.number, "console")
        call_id = conn.execute("SELECT call_id FROM phone_calls ORDER BY created_at DESC LIMIT 1").fetchone()[0]
    else:
        if not args.approval_id:
            sys.exit("Giden simülasyon için bir onay kimliği verin.")
        call_id = phone._new_call(conn, "outbound", "approval", ident.number, prov.name, approval_id=args.approval_id)
        p = phone.on_answer(conn, ctx, call_id)
    while True:
        print("JARVIS: " + " ".join(p.say))
        if p.hangup:
            break
        p = phone.on_input(conn, ctx, call_id, getpass.getpass("tuşlar (gizli): ") if not p.gather_digits == 1
                           else input("tuş: "))


def cmd_voice_setup(args) -> None:
    from core import voice as vc
    s = vc.load_settings()
    miss = vc.missing_models(s)
    if miss and args.download:
        import httpx
        from faster_whisper import download_model

        def fetch(url: str, dest) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            print(f"indiriliyor: {dest.name}")
            with httpx.stream("GET", url, follow_redirects=True, timeout=600) as r:
                r.raise_for_status()
                with open(dest.with_suffix(dest.suffix + ".part"), "wb") as f:
                    for chunk in r.iter_bytes():
                        f.write(chunk)
            dest.with_suffix(dest.suffix + ".part").replace(dest)
        for spec in s.voices.values():
            if spec.engine == "kokoro":
                for p in vc.kokoro_files(s):
                    if not p.is_file():
                        fetch("https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/" + p.name, p)
            else:
                lang, region, name, quality = PIPER_PATHS[spec.model]
                base = (f"https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/{lang}/{region}/{name}/{quality}/"
                        f"{spec.model}")
                for ext in (".onnx", ".onnx.json"):
                    p = vc.piper_file(s, spec.model).with_suffix(ext)
                    if not p.is_file():
                        fetch(base + ext, p)
        for m in sorted({s.stt_model, s.lang_model} - {""}):
            print("indiriliyor: faster-whisper-" + m)
            download_model(m, cache_dir=str(vc.whisper_dir(s)))
        miss = vc.missing_models(s)
    for lang, spec in s.voices.items():
        print(f"Ses ({lang})       : {spec.engine}:{spec.model} · hız {spec.speed} · {VOICE_LICENSES.get(spec.model, '?')}")
    print(f"Tanıma         : faster-whisper {s.stt_model} (dil kararı: {s.lang_model or s.stt_model}) · "
          f"Claude {s.claude_profiles} · model {s.claude_model}")
    print(f"Modeller       : {s.models}")
    print("Eksik          : " + ("; ".join(miss) if miss else "yok"))
    try:
        import pyaudio
        pa = pyaudio.PyAudio()

        def name(d: dict) -> str:   # PortAudio (MME) reports UTF-8 names decoded as Latin-1
            try:
                return d["name"].encode("latin-1").decode("utf-8")
            except (UnicodeEncodeError, UnicodeDecodeError):
                return d["name"]
        print(f"Mikrofon       : {name(pa.get_default_input_device_info())}")
        print(f"Hoparlör       : {name(pa.get_default_output_device_info())}")
        pa.terminate()
    except Exception as e:  # noqa: BLE001
        print(f"Ses aygıtı     : yok ({type(e).__name__})")


PIPER_PATHS = {"tr_TR-fettah-medium": ("tr", "tr_TR", "fettah", "medium"),
               "tr_TR-fahrettin-medium": ("tr", "tr_TR", "fahrettin", "medium"),
               "tr_TR-dfki-medium": ("tr", "tr_TR", "dfki", "medium"),
               "en_GB-alan-medium": ("en", "en_GB", "alan", "medium"),
               "en_GB-northern_english_male-medium": ("en", "en_GB", "northern_english_male", "medium")}
VOICE_LICENSES = {"tr_TR-fettah-medium": "veri CC0, motor GPL-3.0", "tr_TR-fahrettin-medium": "veri CC0, motor GPL-3.0",
                  "tr_TR-dfki-medium": "veri CC BY-NC-SA (ticari değil)", "en_GB-alan-medium": "veri: kaynağa bakın",
                  "en_GB-northern_english_male-medium": "veri CC BY-SA 4.0", "bm_george": "Apache-2.0",
                  "bm_lewis": "Apache-2.0", "bm_daniel": "Apache-2.0", "bm_fable": "Apache-2.0"}
PREVIEW_TEXTS = {
    "tr": {"zor": "Değişiklikler başarıyla doğrulandı. Üç dosyada düzeltme yapıldı, şüpheli bir bağımlılık "
                  "güncellendi ve ılımlı bir uyarı giderildi.",
           "sohbet": "İyi akşamlar efendim. Size nasıl yardımcı olabilirim? Bugün her şey oldukça sakin görünüyor.",
           "teknik": "ShopFlow projesinde son görev kabul edildi. Writer değişiklikleri yaptı, Reviewer inceledi ve "
                     "testlerin tamamı başarılı. Bir commit onayı kararınızı bekliyor."},
    "en": {"technical": "Good evening, sir. The latest task in ShopFlow was accepted, and every test passed. One "
                        "commit approval awaits your decision.",
           "conversation": "Of course, sir. I'll keep an eye on it and let you know the moment anything changes."},
}
PREVIEW_CANDIDATES = {"tr": [("piper", "tr_TR-fettah-medium"), ("piper", "tr_TR-fahrettin-medium"),
                             ("piper", "tr_TR-dfki-medium")],
                      "en": [("kokoro", "bm_george"), ("kokoro", "bm_lewis"), ("kokoro", "bm_daniel"),
                             ("piper", "en_GB-northern_english_male-medium"), ("piper", "en_GB-alan-medium")]}


def cmd_voice_preview(args) -> None:
    """Comparable samples of every installed candidate (same sentences), the configured ones marked."""
    import wave
    import numpy as np
    from core import voice as vc
    from core.config import STATE_DIR
    s = vc.load_settings()
    out = STATE_DIR / "voice_previews"
    out.mkdir(parents=True, exist_ok=True)
    chosen = {lang: (spec.engine, spec.model) for lang, spec in s.voices.items()}
    for lang, cands in PREVIEW_CANDIDATES.items():
        if chosen.get(lang) and chosen[lang] not in cands:
            cands = [chosen[lang]] + cands
        for engine, model in cands:
            spec = s.voices[lang] if chosen.get(lang) == (engine, model) else vc.VoiceSpec(
                engine=engine, model=model, speed=0.95 if engine == "kokoro" else 1.0)
            try:
                v = (vc.PiperVoice if engine == "piper" else vc.KokoroVoice)(s, spec, lang)
            except vc.VoiceError as e:
                print(f"  {lang} {engine}:{model} atlandı ({e})")
                continue
            mark = "*" if chosen.get(lang) == (engine, model) else " "
            for key, text in PREVIEW_TEXTS[lang].items():
                audio, sr = v.synthesize(text)
                path = out / f"{lang}_{engine}_{model}_{key}.wav"
                with wave.open(str(path), "wb") as f:
                    f.setnchannels(1)
                    f.setsampwidth(2)
                    f.setframerate(sr)
                    f.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
                print(f"{mark} {path}  ({len(audio) / sr:.1f} sn · {VOICE_LICENSES.get(model, '?')})")
                if args.play and mark == "*":
                    la = vc.LocalAudio()
                    la.play(audio, sr)
                    while la.playing():
                        time.sleep(0.1)
                    time.sleep(0.3)
                    la.close()
    print("* = config/voice.json içindeki seçili ses (\"voices\" alanından dil başına değiştirilir).")


def cmd_voice_chat(args) -> None:
    """Local conversation: microphone + speaker (or typed text with --text). Read-only: this channel has no
    keypad and no PIN, so it never approves or refuses anything. Prints each turn's latency breakdown."""
    from datetime import datetime
    from core import conversation as cv
    from core import voice as vc
    s = vc.load_settings()
    conn = connect()
    session = cv.ClaudeSession(conn, s)
    h = datetime.now().hour
    greet = "Günaydın" if 5 <= h < 12 else "İyi günler" if h < 18 else "İyi akşamlar"
    dlg = cv.Dialogue(conn, s, cv.AuthChannel(can_decide=False), responder=session, lang=s.default_language,
                      opening_text=lambda d: vc.Reply(f"{greet} efendim. Sizi dinliyorum.", "tr"))
    if args.text:
        warm = dlg.prepare()
        if warm:
            warm()
        print(f"JARVIS: {dlg.opening().text}")
        try:
            while True:
                try:
                    line = input("SİZ: ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not line:
                    continue
                lang = "en" if re.search(r"\b(the|what|how|is|are|status|project|sir)\b", line.lower()) else "tr"
                t0 = time.perf_counter()
                r = dlg.handle(vc.Transcript(line, lang))
                if r.stream is not None:
                    first = None
                    for sent in r.stream:
                        first = first or time.perf_counter() - t0
                        print(f"JARVIS: {sent}", flush=True)
                    print(f"  [ilk cümle {first or 0:.2f} sn]")
                else:
                    print(f"JARVIS: {r.text}")
                if r.end:
                    break
        finally:
            dlg.close()
        return
    print("Modeller yükleniyor…", flush=True)
    stt, tts, vad = vc.open_engines(s)
    audio = vc.LocalAudio()
    show = {"owner": "SİZ   ", "jarvis": "JARVIS", "interrupted": "(sözü kesildi)"}
    loop = vc.VoiceLoop(audio, stt, tts, vad, s, on_event=lambda k, t: print(f"{show.get(k, k)}: {t}", flush=True))
    orig_speak = loop.speak

    def speak(reply, lang=None, timing=None, t_ready=None):
        ok = orig_speak(reply, lang, timing, t_ready)
        if timing is not None:
            print(f"  [sessizlik {timing.end_of_speech_s:.2f} + tanıma {timing.stt_wait_s:.2f}"
                  f"{' (erken başladı)' if timing.speculative else ''} + yanıtın ilk sesi {timing.first_audio_s:.2f} "
                  f"= {timing.end_of_speech_s + timing.stt_wait_s + timing.first_audio_s:.2f} sn]", flush=True)
        return ok
    loop.speak = speak
    print(f"Sesler: tr={tts.name('tr')} en={tts.name('en')}. Konuşabilirsiniz (Türkçe ya da İngilizce); Jarvis "
          "konuşurken araya girebilirsiniz. Bitirmek için \"görüşürüz\" deyin ya da Ctrl+C.", flush=True)
    try:
        stats = loop.run(dlg)
        if stats.timings:
            import statistics
            print(f"[{stats.turns} tur, {stats.interruptions} kesme; sizin susmanızdan Jarvis'in ilk sesine medyan "
                  f"{statistics.median(t.total_s for t in stats.timings):.2f} sn]")
    except KeyboardInterrupt:
        dlg.close()
    finally:
        audio.close()


def cmd_remote(args) -> None:
    from core.remote import RemoteError, list_lines, status_lines
    conn = connect()
    try:
        print("\n".join(status_lines(conn, args.request_id) if args.request_id else list_lines(conn, 20)))
    except RemoteError as e:
        sys.exit(str(e))


def cmd_waits(_args) -> None:
    from core.limit_wait import scheduled
    conn = connect()
    rows = scheduled(conn)
    if not rows:
        print("Planlı limit beklemesi yok.")
    for r in rows:
        print(f"{r['task_run_id']}  {r['project']}:{r['task_id']}  devam: {r['resume_at'][:16]} UTC  "
              f"deneme {r['retry_index'] + 1}  dayanak: {r['resume_basis']}")
    for r in conn.execute("SELECT * FROM task_runs WHERE status = 'PAUSED_LIMIT' AND resume_at IS NULL "
                          "AND resume_basis IS NOT NULL ORDER BY updated_at DESC LIMIT 10"):
        print(f"{r['task_run_id']}  {r['project']}:{r['task_id']}  otomatik devam yok: {r['resume_basis']}")


def _tick(conn, poll_wait_s: int = 0, lanes=None) -> bool:
    """One pass. With `lanes` (serve) it stays fast: Claude work and long steps run in the background lanes."""
    from core.presence import observe, sample
    _reconcile(conn)
    from core.pc import keep_awake
    keep_awake(conn)                         # nothing to do unless a power mode is on
    notifier, ids = _notifier(), _allowed_ids()
    ev = observe(conn, sample(), notifier)   # a return releases Jarvis-owned work before anything is due
    if ev:
        print(f"[varlık] {ev}")
    polled = False
    if ids and notifier.token:
        from core.tg_commands import make_handler
        try:
            for line in notifier.poll_once(conn, ids, wait_s=poll_wait_s,
                                           commands=make_handler(notifier=notifier,
                                                                 remote=_remote_ctx(notifier, lanes))):
                print(line)
            polled = True
        except TelegramError as e:
            log.warning("telegram poll failed: %s", e)
    from core.projects import apply_approved
    for line in apply_approved(conn, notifier):
        print(f"[proje] {line}")
    for line in _apply_remote(conn, notifier, lanes):   # remote requests: settle, start approved, report progress
        print(line)
    for line in _apply_phone(conn, notifier):    # Phase D: call the owner about waiting approvals (if configured)
        print(line)
    if lanes is None:                            # `tick`: the background work inline (Writers still run detached)
        from core.watch import watch_pass
        watch_pass(conn, _remote_ctx(notifier))
        _background_work(conn, _remote_ctx(notifier), False)
        from core.research import work_one as research_one
        while research_one(conn, _remote_ctx(notifier)):     # business research reports, one by one
            pass
    else:
        lanes.kick("work")
    return polled


def cmd_tick(_args) -> None:
    conn = connect()
    if _serve_running(conn):     # serve already does every step; a second pass would poll Telegram concurrently
        sys.exit("Jarvis serve çalışıyor; ayrı tick çalıştırılmaz.")
    _tick(conn)


_SERVE_LEASE = "serve_lease"


def _serve_lease(conn) -> bool:
    """One `serve` at a time (Task Scheduler and a manual start must not both act)."""
    import json
    import os
    from datetime import datetime, timezone
    from core.db import transaction
    from core.procs import owner_alive
    with transaction(conn):
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (_SERVE_LEASE,)).fetchone()
        if row:
            held = json.loads(row["value"])
            if held["pid"] != os.getpid() and owner_alive(held["pid"], held["started_at"]):
                return False
        conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (_SERVE_LEASE, json.dumps({"pid": os.getpid(),
                                                "started_at": datetime.now(timezone.utc).isoformat()})))
    return True


def cmd_serve(args) -> None:
    """Long-running loop. Telegram long-polling doubles as the sleep between passes."""
    conn = connect()
    if not _serve_lease(conn):
        sys.exit("Jarvis serve zaten çalışıyor (tek örnek).")
    interval = min(max(args.interval, 5), 30)
    from core import netgsm
    netgsm.enable_in_process()                    # with provider "netgsm": this process owns the telephone line
    print(f"Jarvis çalışıyor (her {interval} sn). Durdurmak için Ctrl+C.")
    lanes = _start_lanes()
    n = failures = 0
    try:
        while args.max_ticks is None or n < args.max_ticks:
            try:
                polled = _tick(conn, poll_wait_s=interval, lanes=lanes)
                failures = 0
            except Exception as e:  # noqa: BLE001 - one failed pass must not take the service down
                failures += 1
                polled = False
                log.exception("serve pass failed (%d in a row)", failures)
                _serve_error(conn, e)
                time.sleep(min(300, interval * failures))     # back off while the error persists
            if not polled:
                time.sleep(interval)  # no Telegram long-poll to wait on
            n += 1
    except KeyboardInterrupt:
        print("Durduruldu.")
    finally:
        lanes.stop()
        conn.execute("DELETE FROM kv WHERE key = ?", (_SERVE_LEASE,))


def _serve_error(conn, e: Exception) -> None:
    """Tell the owner once per distinct error; never let the report itself stop the loop."""
    try:
        _notifier().send(conn, f"serve-error:{type(e).__name__}:{str(e)[:60]}", "Jarvis · hata (çalışmaya devam)", [
            f"Bir döngü adımı başarısız oldu: {type(e).__name__}: {str(e)[:300]}",
            "Jarvis çalışmaya devam ediyor ve adımı yeniden deneyecek; ayrıntı logs/ altında."])
    except Exception:  # noqa: BLE001
        log.exception("could not report the serve error")


def cmd_presence(_args) -> None:
    from core.presence import load_state, sample
    s, st = sample(), load_state(connect())
    print(f"Boşta süre      : {s.idle_s if s.idle_s is None else round(s.idle_s)} sn (yalnız klavye/fare)")
    print(f"Oturum kilitli  : {s.locked}")
    print(f"Jarvis durumu   : {st.get('state')} (since {st.get('since')}, neden {st.get('reason')})")


def cmd_return(args) -> None:
    from core.presence import request_return
    conn = connect()
    args.project = _project(conn, args.project)
    acts = request_return(conn, args.project, f"cli:{getpass.getuser()}", _notifier())
    if not acts:
        print(f"{args.project}: Jarvis'in yürüttüğü veya beklettiği bir iş yok.")
    for a in acts:
        print(f"{a['project']}: {a['from']} -> {a['to']} ({a['note']})")


def cmd_takeover(args) -> None:
    from core.claude_cli import ClaudeCliError, ensure_profile_ready, load_profiles
    from core.continuation import ContinuationError
    from core.presence import takeover
    from core.task_flow import _row
    conn = connect()
    _reconcile(conn)
    row = _row(conn, args.task_run_id)
    profiles = load_profiles()
    names = (args.writer or row["writer_profile"], args.reviewer or row["reviewer_profile"])
    for n in names:
        if n not in profiles:
            sys.exit(f"Bilinmeyen Claude profili: {n}")
        try:
            ensure_profile_ready(profiles[n])
        except ClaudeCliError as e:
            sys.exit(f"Profil {n} kullanılamaz ({e.failure.value}): {e.detail}")
    try:
        hp = takeover(conn, args.task_run_id, profiles[names[0]], profiles[names[1]], _notifier(),
                      ttl_s=args.ttl_min * 60)
    except ContinuationError as e:
        sys.exit(f"Devralma önerilemedi: {e}")
    print(f"Devralma önerildi: {hp.task_run_id} (writer {names[0]}, reviewer {names[1]}; yeni oturum)")
    print("Telegram'da onaylayın, sonra: python jarvis.py task-run " + hp.task_run_id)


def cmd_startup(args) -> None:
    from core import startup
    if args.action == "install":
        print(startup.install(interval_s=args.interval) or "Kuruldu.")
        print(f"Görev: {startup.TASK_NAME} — oturum açılışında {startup.pythonw()} jarvis.py serve")
    elif args.action == "remove":
        print("Kaldırıldı." if startup.remove() else "Kayıtlı görev yok.")
    else:
        st = startup.status()
        if not st["installed"]:
            print("Başlangıç görevi kurulu değil. Kurmak için: python jarvis.py startup install")
        else:
            for k, v in st["raw"].items():
                print(f"{k}: {v}")


def _approval_printed(aid, nonce) -> None:
    print(f"Onay isteği gönderildi: {aid} (Telegram düğmesi; yerelde: python jarvis.py approve {aid} <nonce>)")


def cmd_projects(_args) -> None:
    from core.project_create import interrupted
    from core.projects import list_projects
    conn = connect()
    rows = list_projects(conn)
    for c in interrupted(conn):
        print(f"! Yarım kalmış proje oluşturma: {c['project']} -> {c['path']} (dizin {'var' if c['exists'] else 'yok'}); "
              "Jarvis dokunmaz, sahibi incelemeli.")
    if not rows:
        print("Kayıtlı proje yok. Kaydetmek için: python jarvis.py project-register <id> --repo PATH --name NAME")
    for p in rows:
        print(f"{'*' if p.selected else ' '} {p.project_id:16s} {p.display_name}  [{p.registration}]  {p.ownership}")
        print(f"    depo: {p.repo_path}")
        print("    Writer: " + ("AÇIK" if not p.writer_gate else "kapalı — " + "; ".join(p.writer_gate)))


def cmd_progress(args) -> None:
    """Where a project really stands (core/progress.py): the owner's commits, the session's current step. Reads the
    repository and Claude Code's session records only; updates Jarvis's own observation records."""
    from core import manual_work as mw
    from core.config import load_project_config
    from core.remote import RemoteContext, observe_manual
    from core.watch import session_summary, timeline, watch_project
    conn = connect()
    pid = _project(conn, args.project)
    ctx = RemoteContext()
    watch_project(conn, pid, ctx)
    cfg = load_project_config(pid)
    obs = observe_manual(conn, pid, ctx)
    cw = mw.current_work(conn, cfg, obs)
    for line in mw.report_lines(cw, obs, "progress", timeline(conn, pid, 10),
                                session_summary(conn, pid, cw.session))[:-1]:
        print(line)
    for r in conn.execute("SELECT sha, task_id, basis, session, subject FROM owner_commits WHERE project = ? AND "
                          "state = 'LIVE' ORDER BY committed_at DESC LIMIT 10", (pid,)):
        print(f"  {r['sha'][:7]} {r['task_id'] or '-':10s} ({r['basis']}{', ' + r['session'] if r['session'] else ''})"
              f" {r['subject'][:70]}")


def cmd_project_register(args) -> None:
    from pathlib import Path
    from core.projects import ProjectError, propose_register
    try:
        aid, nonce = propose_register(connect(), args.id, Path(args.repo), args.name, args.protected, _notifier())
    except ProjectError as e:
        sys.exit(f"Kayıt önerilemedi: {e}")
    _approval_printed(aid, nonce)


def cmd_project_create(args) -> None:
    from pathlib import Path
    from core.project_create import propose_create
    from core.projects import ProjectError
    try:
        aid, nonce = propose_create(connect(), args.id, Path(args.path), args.name, _notifier())
    except (ProjectError, ValueError) as e:
        sys.exit(f"Proje oluşturma önerilemedi: {e}")
    _approval_printed(aid, nonce)
    print("Onaydan sonra `tick` / `telegram-poll` / `project-apply` oluşturur. Writer kapalı kalır.")


def cmd_project_select(args) -> None:
    from core.projects import ProjectError, select
    try:
        select(connect(), args.id)
    except ProjectError as e:
        sys.exit(str(e))
    print(f"Etkin proje: {args.id}")


def cmd_project_instructions(args) -> None:
    from core import instructions as ins
    from core.projects import ProjectError, propose_instructions, registry_row
    conn = connect()
    pid = _project(conn, args.id)
    repo = load_project_config(pid).repo_path
    st = ins.evaluate(conn, pid, repo)
    print(f"{pid}: {len(st.files)} talimat dosyası; Writer'a yönerge olarak verilen: {st.usable_guidance or '-'}")
    for rel in st.files:
        tag = ("ONAYLI" if rel in st.usable_guidance else "İNCELEME GEREKİR" if rel in st.needs_review else
               "yapılandırma (yüklenmez)")
        print(f"  {rel}: {tag}" + (f"  bulgu: {st.findings[rel]}" if rel in st.findings else ""))
    row = registry_row(conn, pid)
    if row is None or row["status"] != "REGISTERED":
        print("Proje onaylı bir kayıtla eklenmemiş; önce: python jarvis.py project-register ...")
        return
    if args.request or st.needs_review:
        try:
            aid, nonce = propose_instructions(conn, pid, _notifier())
        except ProjectError as e:
            sys.exit(str(e))
        _approval_printed(aid, nonce)


def cmd_project_writer(args) -> None:
    from core.projects import ProjectError, disable_writer, propose_enable_writer
    conn = connect()
    pid = _project(conn, args.id)
    if args.cmd == "project-writer-disable":
        disable_writer(conn, pid, f"cli:{getpass.getuser()}")
        print(f"{pid}: Writer kapalı.")
        return
    try:
        aid, nonce = propose_enable_writer(conn, pid, _notifier())
    except ProjectError as e:
        sys.exit(f"Writer etkinleştirilemez: {e}")
    _approval_printed(aid, nonce)


def cmd_project_deregister(args) -> None:
    from core.projects import ProjectError, propose_deregister
    try:
        aid, nonce = propose_deregister(connect(), args.id, _notifier())
    except ProjectError as e:
        sys.exit(f"Kayıt kaldırma önerilemedi: {e}")
    _approval_printed(aid, nonce)


def cmd_project_apply(_args) -> None:
    from core.projects import apply_approved
    lines = apply_approved(connect(), _notifier())
    print("\n".join(lines) if lines else "Uygulanacak onaylı proje işlemi yok.")


def cmd_security_gate(args) -> None:
    from core.projects import ProjectError, SECURITY_GATES, gate_status, propose_close_gate
    conn = connect()
    if args.action == "status":
        for g in SECURITY_GATES:
            print(f"{g}: {gate_status(conn, g)}")
        return
    evidence = ["Kanıt: tests/test_injection.py ve tests/test_reviewer.py",
                "Kalan sınırlar: algılama eksiksiz değildir; bağımsız denetimler belgelenmiştir."]
    try:
        aid, nonce = propose_close_gate(conn, args.gate, evidence, _notifier())
    except ProjectError as e:
        sys.exit(str(e))
    _approval_printed(aid, nonce)


def cmd_task_template(args) -> None:
    import json
    from pathlib import Path
    from core.evidence import git_ro
    from core.projects import TEMPLATES_DIR
    conn = connect()
    pid = _project(conn, args.project)
    cfg = load_project_config(pid)
    text = (TEMPLATES_DIR / "task_contract.json").read_text(encoding="utf-8")
    head = git_ro(cfg.repo_path, "rev-parse", "HEAD").strip()
    data = json.loads(text.replace("{{PROJECT_ID}}", pid).replace("{{TASK_ID}}", args.task_id)
                      .replace("{{BASELINE_COMMIT}}", head))
    data["protected_paths"] = cfg.protected_files
    out = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    if args.o:
        Path(args.o).write_text(out, encoding="utf-8")
        print(f"Yazıldı: {args.o} — <TODO> alanlarını kanonik kaynaktan doldurun (doldurulmadan önerilemez).")
    else:
        print(out)


def _apply_c6(conn, notifier) -> list[str]:
    """Answered C6 approvals: task ranges become active; approved commits are executed and verified."""
    from core import advance, commit_flow
    out = [f"[aralık] {l}" for l in advance.apply_approved(conn, notifier)]
    out += [f"[commit] {l}" for l in commit_flow.apply_approved(conn, notifier,
                                                                session_dirs=_flow_settings().session_dirs)]
    return out


def cmd_commit_propose(args) -> None:
    from core.commit_flow import CommitError, propose
    try:
        aid, nonce = propose(connect(), args.task_run_id, _notifier())
    except CommitError as e:
        sys.exit(f"Commit önerilemedi: {e}")
    _approval_printed(aid, nonce)
    print("Onaydan sonra `tick` / `telegram-poll` commit'i yapar ve doğrular. Push yapılmaz.")


def cmd_plan_propose(args) -> None:
    import json
    from pathlib import Path
    from core.advance import PlanError, propose
    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    if "<TODO" in json.dumps(spec):
        sys.exit("Aralık dosyasında doldurulmamış <TODO> alanları var.")
    try:
        plan_id, aid, nonce = propose(connect(), spec, _notifier())
    except PlanError as e:
        sys.exit(f"Aralık önerilemedi: {e}")
    print(f"Görev aralığı: {plan_id}")
    _approval_printed(aid, nonce)


def cmd_plans(_args) -> None:
    import json
    rows = connect().execute("SELECT * FROM task_plans ORDER BY created_at DESC LIMIT 20").fetchall()
    if not rows:
        print("Görev aralığı yok.")
    for r in rows:
        d = json.loads(r["data"])
        print(f"{r['plan_id']}  {r['project']}  {r['status']}  görev {min(r['next_index'] + 1, len(d['tasks']))}/"
              f"{len(d['tasks'])}  commit={'Jarvis' if d['commit'] else 'onayla'}  baş={str(r['chain_head'])[:12]}")
        if r["detail"]:
            print(f"    {r['detail']}")


def cmd_plan_halt(args) -> None:
    from core.advance import PlanError, halt
    try:
        halt(connect(), args.plan_id, f"halted by cli:{getpass.getuser()}", _notifier())
    except PlanError as e:
        sys.exit(str(e))
    print(f"{args.plan_id}: durduruldu.")


def main() -> None:
    assert_storage_not_onedrive()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=LOGS_DIR / "jarvis.log", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for h in logging.getLogger().handlers:
        h.addFilter(_RedactFilter())

    p = argparse.ArgumentParser(description="Jarvis core — Claude-only orchestration")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("setup")
    sp = sub.add_parser("inspect")
    sp.add_argument("project", nargs="?")
    sp = sub.add_parser("review")
    sp.add_argument("project", nargs="?")
    sp.add_argument("--profile")
    sp = sub.add_parser("status")
    sp.add_argument("project", nargs="?")
    sp = sub.add_parser("progress")
    sp.add_argument("project", nargs="?")
    sp = sub.add_parser("audit")
    sp.add_argument("project", nargs="?")
    sp.add_argument("-n", type=int, default=20)
    sp = sub.add_parser("claude-check")
    sp.add_argument("profile", nargs="?")
    sp = sub.add_parser("claude-pin")
    sp.add_argument("profile", nargs="?")
    sp.add_argument("--replace", action="store_true")
    sp = sub.add_parser("claude-probe")
    sp.add_argument("profile")
    sp.add_argument("--model", default="haiku")
    sp.add_argument("--timeout", type=int, default=180)
    sp = sub.add_parser("task-propose")
    sp.add_argument("contract")
    sp.add_argument("--workspace", required=True)
    sp.add_argument("--writer", required=True)
    sp.add_argument("--reviewer", required=True)
    sp.add_argument("--ttl-min", type=int, default=60)
    sp = sub.add_parser("approve")
    sp.add_argument("approval_id")
    sp.add_argument("nonce")
    sp.add_argument("--reject", action="store_true")
    sp = sub.add_parser("task-run")
    sp.add_argument("task_run_id")
    sp = sub.add_parser("task-status")
    sp.add_argument("task_run_id", nargs="?")
    sp = sub.add_parser("handback-ack")
    sp.add_argument("project")
    sp.add_argument("--note", default="")
    sp = sub.add_parser("lock-release")
    sp.add_argument("workspace")
    sp.add_argument("--reason", required=True)
    sub.add_parser("recover")
    sub.add_parser("profiles")
    sp = sub.add_parser("continuation-build")
    sp.add_argument("task_run_id")
    sp = sub.add_parser("handoff")
    sp.add_argument("package_id")
    sp.add_argument("--writer", required=True)
    sp.add_argument("--reviewer", required=True)
    sp.add_argument("--ttl-min", type=int, default=60)
    sub.add_parser("telegram-check")
    sp = sub.add_parser("telegram-poll")
    sp.add_argument("--wait", type=int, default=0)
    sub.add_parser("waits")
    sub.add_parser("tick")
    sp = sub.add_parser("serve")
    sp.add_argument("--interval", type=int, default=30)
    sp.add_argument("--max-ticks", type=int, default=None)
    sub.add_parser("presence")
    sp = sub.add_parser("return")
    sp.add_argument("project", nargs="?")
    sp = sub.add_parser("takeover")
    sp.add_argument("task_run_id")
    sp.add_argument("--writer")
    sp.add_argument("--reviewer")
    sp.add_argument("--ttl-min", type=int, default=60)
    sp = sub.add_parser("startup")
    sp.add_argument("action", choices=["install", "remove", "status"])
    sp.add_argument("--interval", type=int, default=30)
    sub.add_parser("projects")
    sp = sub.add_parser("project-register")
    sp.add_argument("id")
    sp.add_argument("--repo", required=True)
    sp.add_argument("--name", required=True)
    sp.add_argument("--protected", nargs="*", default=None)
    sp = sub.add_parser("project-create")
    sp.add_argument("id")
    sp.add_argument("--path", required=True)
    sp.add_argument("--name", required=True)
    sp = sub.add_parser("project-select")
    sp.add_argument("id")
    sp = sub.add_parser("project-instructions")
    sp.add_argument("id", nargs="?")
    sp.add_argument("--request", action="store_true", help="ask for a re-review even if nothing changed")
    for name in ("project-writer-enable", "project-writer-disable"):
        sp = sub.add_parser(name)
        sp.add_argument("id", nargs="?")
    sp = sub.add_parser("project-deregister")
    sp.add_argument("id")
    sub.add_parser("project-apply")
    sp = sub.add_parser("security-gate")
    sp.add_argument("action", choices=["status", "close"])
    sp.add_argument("gate", nargs="?", default="F-B1")
    sp = sub.add_parser("commit-propose")
    sp.add_argument("task_run_id")
    sp = sub.add_parser("plan-propose")
    sp.add_argument("spec")
    sub.add_parser("plans")
    sp = sub.add_parser("plan-halt")
    sp.add_argument("plan_id")
    sub.add_parser("phone-setup")
    sub.add_parser("phone-status")
    sub.add_parser("netgsm-setup")
    sp = sub.add_parser("phone-simulate")
    sp.add_argument("direction", choices=["inbound", "outbound"])
    sp.add_argument("approval_id", nargs="?")
    sp = sub.add_parser("remote")
    sp.add_argument("request_id", nargs="?")
    sp = sub.add_parser("voice-setup")
    sp.add_argument("--download", action="store_true")
    sp = sub.add_parser("voice-preview")
    sp.add_argument("--play", action="store_true")
    sp = sub.add_parser("voice-chat")
    sp.add_argument("--text", action="store_true", help="type instead of speaking (no audio)")
    sp = sub.add_parser("task-template")
    sp.add_argument("project", nargs="?")
    sp.add_argument("task_id")
    sp.add_argument("-o")
    args = p.parse_args()

    log.info("command=%s project=%s", args.cmd, getattr(args, "project", None))
    {"setup": cmd_setup, "inspect": cmd_inspect, "review": cmd_review,
     "status": cmd_status, "progress": cmd_progress, "audit": cmd_audit,
     "claude-check": cmd_claude_check, "claude-pin": cmd_claude_pin, "claude-probe": cmd_claude_probe,
     "task-propose": cmd_task_propose, "approve": cmd_approve, "task-run": cmd_task_run,
     "task-status": cmd_task_status, "handback-ack": cmd_handback_ack, "lock-release": cmd_lock_release,
     "recover": cmd_recover, "profiles": cmd_profiles, "continuation-build": cmd_continuation_build,
     "handoff": cmd_handoff, "telegram-check": cmd_telegram_check, "telegram-poll": cmd_telegram_poll,
     "waits": cmd_waits, "tick": cmd_tick, "serve": cmd_serve, "presence": cmd_presence, "return": cmd_return,
     "takeover": cmd_takeover, "startup": cmd_startup, "projects": cmd_projects,
     "project-register": cmd_project_register, "project-create": cmd_project_create,
     "project-select": cmd_project_select,
     "project-instructions": cmd_project_instructions, "project-writer-enable": cmd_project_writer,
     "project-writer-disable": cmd_project_writer, "project-deregister": cmd_project_deregister,
     "project-apply": cmd_project_apply, "security-gate": cmd_security_gate,
     "task-template": cmd_task_template, "commit-propose": cmd_commit_propose, "plan-propose": cmd_plan_propose,
     "plans": cmd_plans, "plan-halt": cmd_plan_halt, "remote": cmd_remote,
     "phone-setup": cmd_phone_setup, "phone-status": cmd_phone_status, "phone-simulate": cmd_phone_simulate,
     "netgsm-setup": cmd_netgsm_setup,
     "voice-setup": cmd_voice_setup, "voice-preview": cmd_voice_preview, "voice-chat": cmd_voice_chat}[args.cmd](args)


if __name__ == "__main__":
    main()
