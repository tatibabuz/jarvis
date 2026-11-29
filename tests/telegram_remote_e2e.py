"""Live remote-delegation round trip (manual; real bot, the owner's real messages and button presses).

  .venv\\Scripts\\python.exe tests\\telegram_remote_e2e.py              (Writer/Reviewer: fake Claude)
  .venv\\Scripts\\python.exe tests\\telegram_remote_e2e.py --live-claude  (Writer/Reviewer: real Claude, profile
                                                                         `secondary`; uses its subscription quota)

Credentials come from Windows Credential Manager and are never printed. Everything else is disposable: a
fixture repository, a projects/ directory and a SQLite database under %TEMP%. The fixture project "demo" is
registered, its Writer enabled and the F-B1 gate recorded in THAT throwaway database by this script (setup
only); the real Jarvis database, registry and ShopFlow are never touched. Stop `jarvis.py serve` first: two
pollers would compete for the bot's updates.

The owner, from Telegram only: (1) sends a development request in plain words, (2) answers the clarification
question, (3) presses Onayla on the proposal, (4) follows progress and the result, (5) sends /commit and
presses Onayla, (6) sends /takip. The task runs in a separate process, exactly as `serve` starts it.
"""
from __future__ import annotations
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from core import approvals, commit_flow as cf, projects as prj, remote as rm  # noqa: E402
from core import credentials as cr  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.claude_cli import ClaudeProfile, load_profiles  # noqa: E402
from core.db import connect  # noqa: E402
from core.telegram import TelegramNotifier, _kv_set  # noqa: E402
from core.tg_commands import make_handler  # noqa: E402
from helpers import FAKE, SUBTRACT_CALC, SUBTRACT_TEST, git, make_repo  # noqa: E402

STEP_TIMEOUT_S = 900
EVIDENCE = ROOT / "state" / "acceptance"
RUNNER = '''import json, sys
from pathlib import Path
a = json.loads(sys.argv[2])
sys.path[:0] = a["path"]
from core import claude_cli as cc, credentials as cr, task_flow as tf
from core.db import connect
from core.telegram import TelegramNotifier
s = tf.FlowSettings(command=a["cmd"], runs_dir=Path(a["runs"]), reviews_dir=Path(a["reviews"]),
                    sandbox_root=Path(a["sandbox"]), session_dirs=[(n, Path(d)) for n, d in a["sessions"]],
                    max_corrections=1, projects_dir=Path(a["pdir"]))
n = None if a.get("quiet") else TelegramNotifier(cr.get_credential(cr.TELEGRAM_BOT_TOKEN),
                                                cr.get_credential(cr.TELEGRAM_CHAT_ID))
conn = connect(Path(a["db"]))
row = conn.execute("SELECT * FROM task_runs WHERE task_run_id = ?", (sys.argv[1],)).fetchone()
p = {k: cc.ClaudeProfile(name=k, config_dir=v) for k, v in a["profiles"].items()}
out = tf.run(conn, sys.argv[1], p[row["writer_profile"]], p[row["reviewer_profile"]], s, n)
print(out.status, out.detail)
'''
REPORT = {"summary": "added subtract", "changed_files": ["src/calc.py", "tests/test_calc.py"],
          "tests_run": [{"command": "python -m unittest", "outcome": "passed"}], "acceptance_status": [],
          "remaining_work": [], "risks": [], "blocked_reasons": []}


def out(msg: str) -> None:
    print(msg, flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live-claude", action="store_true")
    args = ap.parse_args()
    token, chat = cr.get_credential(cr.TELEGRAM_BOT_TOKEN), cr.get_credential(cr.TELEGRAM_CHAT_ID)
    allowed = {int(x) for x in (cr.get_credential(cr.TELEGRAM_ALLOWED_USER_IDS) or "").split(",") if x.strip()}
    if not (token and chat and len(allowed) == 1):
        out("NOT CONFIGURED: run `python jarvis.py setup` first.")
        return 2
    owner = next(iter(allowed))
    n = TelegramNotifier(token, chat)
    del token
    info = n.check()
    if not info["ok"] or info["webhook_url_set"]:
        out(f"PRECHECK FAILED: bot ok={info['ok']} webhook_set={info['webhook_url_set']}")
        return 2
    out(f"bot=@{info['bot_username']} webhook=none allowlist_size=1 mode={'live Claude' if args.live_claude else 'fake Claude'}")

    tmp = Path(tempfile.mkdtemp(prefix="jarvis-remote-e2e-"))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    results: dict[str, dict] = {}
    procs: list[subprocess.Popen] = []
    try:
        repo, base = make_repo(tmp, claude_md=None)
        git(repo, "config", "user.name", "Fixture Owner")
        git(repo, "config", "user.email", "owner@example.invalid")
        conn = connect(tmp / "state" / "jarvis.db")
        pdir = tmp / "projects"
        pdir.mkdir()
        # ---- setup in the THROWAWAY database: register the fixture, record the gate, enable its Writer
        for aid, nonce in (prj.propose_register(conn, "demo", repo, "Demo", ["PROJECT_STATUS.md"], projects_dir=pdir),
                           prj.propose_close_gate(conn, "F-B1", ["disposable e2e database"])):
            approvals.answer(conn, aid, nonce, "approve", "e2e-setup", "cli")
            prj.apply_approved(conn, None, pdir)
        aid, nonce = prj.propose_enable_writer(conn, "demo", projects_dir=pdir)
        approvals.answer(conn, aid, nonce, "approve", "e2e-setup", "cli")
        prj.apply_approved(conn, None, pdir)
        cfgf = pdir / "demo" / "config.json"
        cfg = json.loads(cfgf.read_text(encoding="utf-8"))
        cfg["default_test_commands"] = [[sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]]
        cfgf.write_text(json.dumps(cfg), encoding="utf-8")
        assert not prj.writer_gate(conn, "demo", pdir), prj.writer_gate(conn, "demo", pdir)

        if args.live_claude:
            real = load_profiles()
            profiles = {"secondary": real["secondary"]}
            cmd, plan_env = None, {}
        else:
            profiles = {"primary": None, "secondary": None}
            for name in profiles:
                d = tmp / f"profile-{name}"
                d.mkdir()
                profiles[name] = ClaudeProfile(name=name, config_dir=d)
            cmd = FAKE
            plan_env = {"JARVIS_FAKE_SCENARIO": "flow", "JARVIS_FAKE_STATE": str(tmp / "fake_state.json"),
                        "JARVIS_FAKE_CALLS": str(tmp / "calls.jsonl"), "JARVIS_FAKE_PLAN": json.dumps({
                            "writer": [{"writes": {"src/calc.py": SUBTRACT_CALC, "tests/test_calc.py": SUBTRACT_TEST},
                                        "report": REPORT}],
                            "reviewer": [{"verdict": {"decision": "PASS", "summary_tr": "tamam", "reason_en": "ok",
                                                      "acceptance_checks": "__AUTO__", "evidence_gaps": [],
                                                      "scope_concerns": [], "next_instruction": "",
                                                      "unresolved_human_decisions": [],
                                                      "injection_suspected": False}}]})}
        runner = tmp / "runner.py"
        runner.write_text(RUNNER, encoding="utf-8")
        run_args = {"path": [str(ROOT)], "cmd": cmd, "runs": str(tmp / "runs"), "reviews": str(tmp / "reviews"),
                    "sandbox": str(tmp / "sandbox"), "pdir": str(pdir), "db": str(tmp / "state" / "jarvis.db"),
                    "sessions": [(k, str(p.effective_config_dir / "projects")) for k, p in profiles.items()],
                    "profiles": {k: str(p.config_dir) if p.config_dir else None for k, p in profiles.items()},
                    "quiet": bool(os.environ.get("JARVIS_E2E_REHEARSAL"))}   # rehearsal: the runner never messages

        def spawn(task_run_id: str) -> int:
            env = {**os.environ, **plan_env}
            if plan_env:  # the fake Reviewer answers every criterion of the owner's own contract
                c = tf.load_contract(conn, tf._row(conn, task_run_id)["contract_sha256"])
                v = json.loads(env["JARVIS_FAKE_PLAN"])
                v["reviewer"][0]["verdict"]["acceptance_checks"] = [
                    {"criterion": a, "status": "met", "evidence": ["repo/src/calc.py: subtract"]}
                    for a in c.acceptance_criteria]
                env["JARVIS_FAKE_PLAN"] = json.dumps(v)
            log = open(tmp / f"runner-{task_run_id}.log", "wb")
            procs.append(subprocess.Popen([sys.executable, str(runner), task_run_id, json.dumps(run_args)], env=env,
                                          stdout=log, stderr=subprocess.STDOUT))
            return procs[-1].pid

        writer_pref = "secondary" if args.live_claude else "primary"
        cfg.update(default_writer=writer_pref, default_reviewer="secondary")
        cfgf.write_text(json.dumps(cfg), encoding="utf-8")
        ctx = rm.RemoteContext(projects_dir=pdir, notifier=n, profiles=lambda: profiles, executor=spawn,
                               approval_ttl_s=1800, max_corrections=1)
        handler = make_handler(pdir, n, remote=ctx)
        latest = n._call("getUpdates", {"offset": -1, "timeout": 0}).get("result", [])
        _kv_set(conn, "telegram_offset", str(latest[-1]["update_id"] if latest else 0))

        def say(key: str, lines: list[str]) -> None:
            n.send(conn, f"rem-e2e:{tmp.name}:{key}", "Jarvis · uzaktan görev testi", lines)

        def loop(pred, label: str):
            deadline = time.time() + STEP_TIMEOUT_S
            while time.time() < deadline:
                for line in n.poll_once(conn, allowed, wait_s=10, commands=handler):
                    out(f"  [{label}] update {line}")
                cf.apply_approved(conn, n, pdir, [(k, Path(d)) for k, d in run_args["sessions"]])  # as `tick`
                for line in rm.sync(conn, ctx):
                    out(f"  [{label}] {line}")
                v = pred()
                if v:
                    return v
            raise TimeoutError(f"{label}: nothing within {STEP_TIMEOUT_S}s")

        def req():
            return conn.execute("SELECT * FROM remote_requests ORDER BY created_at DESC LIMIT 1").fetchone()

        def record(name: str, ok: bool, **detail) -> None:
            results[name] = {"pass": bool(ok), **detail}
            out(f"{'PASS' if ok else 'FAIL'} {name}: {json.dumps(detail, ensure_ascii=False, default=str)}")

        say("intro", ["Uzaktan görev testi başladı (tek kullanımlık deney deposu 'demo'; gerçek projeler etkilenmez).",
                      "ADIM 1 — Bu sohbete şu mesajı (komutsuz, düz metin) gönderin:",
                      "demo projesinde çıkarma fonksiyonu ekle ve testini yaz"])
        out("step 1: waiting for the owner's plain-text request")
        r = loop(lambda: (lambda x: x if x and x["status"] in ("NEEDS_INFO", "PROPOSED", "REFUSED") else None)(req()), "1")
        record("1_request_acknowledged_and_clarification_asked", r["status"] == "NEEDS_INFO"
               and r["sender"] == f"telegram:{owner}", status=r["status"], missing=json.loads(r["missing"]))

        say("s2", ["ADIM 2 — Jarvis değiştirilebilecek yolları sordu. Yanıt olarak şunu gönderin:", "src/*, tests/*"])
        out("step 2: waiting for the clarification answer")
        r = loop(lambda: (lambda x: x if x["status"] in ("PROPOSED", "REFUSED", "FAILED") else None)(req()), "2")
        record("2_contract_proposed_with_buttons", r["status"] == "PROPOSED", status=r["status"], detail=r["detail"])
        run = tf._row(conn, r["task_run_id"])
        aid = run["approval_id"]

        say("s3", ["ADIM 3 — 'Jarvis · görev onayı' mesajını okuyun (amaç, kapsam, korunan dosyalar, testler, kısıtlar)",
                   "ve ONAYLA düğmesine basın. Görev ayrı bir süreçte çalışacak; ilerleme ve sonuç buraya gelecek."])
        out("step 3: waiting for Onayla, then for the task to finish")
        loop(lambda: approvals.get(conn, aid).status != "PENDING", "3a")
        a = approvals.get(conn, aid)
        record("3_owner_approved_via_button", a.status in ("APPROVED", "USED") and a.answered_by == f"telegram:{owner}",
               status=a.status, channel=a.answered_channel)
        r = loop(lambda: (lambda x: x if x["status"] in ("FINISHED", "FAILED") else None)(req()), "3b")
        run = tf._row(conn, r["task_run_id"])
        record("4_executed_writer_reviewer_and_reported", run["status"] == "ACCEPTED" and r["status"] == "FINISHED",
               task_status=run["status"], decision=run["last_decision"], attempts=run["attempt"],
               runner_pid=r["runner_pid"], head_unchanged=git(repo, "rev-parse", "HEAD") == base)

        say("s5", ["ADIM 5 — Commit'i uzaktan isteyin: şu komutu gönderin, sonra gelen commit onayında ONAYLA'ya basın:",
                   f"/commit {run['task_run_id']}"])
        out("step 5: waiting for /commit and its approval")
        loop(lambda: tf._row(conn, run["task_run_id"])["status"] in ("COMMITTED", "COMMIT_UNVERIFIED"), "5")
        run = tf._row(conn, run["task_run_id"])
        record("5_commit_with_separate_approval_verified", run["status"] == "COMMITTED"
               and git(repo, "rev-parse", "HEAD~1") == base and git(repo, "remote") == "",
               status=run["status"], commit=run["commit_sha"], pushed=False)

        say("s6", ["ADIM 6 — Son olarak durumu sorun:", f"/takip {r['request_id']}"])
        out("step 6: waiting for /takip")
        n_before = conn.execute("SELECT COUNT(*) FROM audit_log WHERE type = 'telegram_command'").fetchone()[0]
        loop(lambda: conn.execute("SELECT COUNT(*) FROM audit_log WHERE type = 'telegram_command'").fetchone()[0]
             > n_before, "6")
        record("6_status_query", True)
        events = [x[0] for x in conn.execute("SELECT type FROM audit_log ORDER BY id")]
        record("7_audit_trail", all(e in events for e in ("remote_task_submitted", "remote_task_needs_info",
                                                          "remote_task_info", "remote_task_proposed", "approval_answer",
                                                          "remote_task_starting", "task_finished",
                                                          "remote_task_finished", "commit_verified")),
               events=sorted(set(e for e in events if e.startswith(("remote_", "commit_", "task_", "approval_")))))
        say("done", [f"Test bitti: {sum(v['pass'] for v in results.values())}/{len(results)} başarılı. "
                     "Deney deposu ve veritabanı silinecek."])
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
        ev = EVIDENCE / f"remote-e2e-{stamp}"
        ev.mkdir(parents=True, exist_ok=True)
        (ev / "results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False, default=str),
                                         encoding="utf-8")
        try:
            shutil.copy(tmp / "state" / "jarvis.db", ev / "e2e.db")
            for f in tmp.glob("runner-*.log"):
                shutil.copy(f, ev / f.name)
        except OSError:
            pass
        out(f"evidence: {ev}")
        shutil.rmtree(tmp, ignore_errors=True)
    passed = sum(v["pass"] for v in results.values())
    out(f"RESULT {passed}/{len(results)}")
    return 0 if results and passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
