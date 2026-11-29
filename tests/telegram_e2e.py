"""Live Telegram approval round-trip (manual; real bot, real button presses).

  .venv\\Scripts\\python.exe tests\\telegram_e2e.py

Credentials are read from Windows Credential Manager (python jarvis.py setup) and never printed.
Everything else is disposable: a fixture repository and a SQLite database under %TEMP%. The Claude
runner is replaced by a function that raises, so no Writer/Reviewer can start; no real development
task, registered project or the real Jarvis database is touched. Instructions arrive in Telegram.

Steps: (1) approve a disposable task proposal, (2) press the same button again (reuse),
(3) reject another request, (4) press while NOT on the allowlist, (5) press after expiry.
"""
from __future__ import annotations
import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from core import approvals, claude_cli, reviewer, writer  # noqa: E402
from core import credentials as cr  # noqa: E402
from core import task_flow as tf  # noqa: E402
from core.audit import tail_events  # noqa: E402
from core.db import connect  # noqa: E402
from core.task_contract import TaskContract  # noqa: E402
from core.telegram import TelegramNotifier, _kv_set  # noqa: E402
from helpers import contract_data, git, make_repo  # noqa: E402

STEP_TIMEOUT_S = 600


def _forbidden(*_a, **_k):
    raise AssertionError("Claude must not run during the Telegram test")


claude_cli.run = writer.run_claude = reviewer.run_claude = _forbidden


def out(msg: str) -> None:
    print(msg, flush=True)


def main() -> int:
    token, chat = cr.get_credential(cr.TELEGRAM_BOT_TOKEN), cr.get_credential(cr.TELEGRAM_CHAT_ID)
    allowed = {int(x) for x in (cr.get_credential(cr.TELEGRAM_ALLOWED_USER_IDS) or "").split(",") if x.strip()}
    if not (token and chat and len(allowed) == 1):
        out("NOT CONFIGURED: run `python jarvis.py setup` first (token, chat and exactly one allowed user).")
        return 2
    owner = next(iter(allowed))
    n = TelegramNotifier(token, chat)
    del token
    info = n.check()
    if not info["ok"] or info["webhook_url_set"]:
        out(f"PRECHECK FAILED: bot ok={info['ok']} webhook_set={info['webhook_url_set']}")
        return 2
    out(f"bot=@{info['bot_username']} ({info['bot_name']}) webhook=none allowlist_size=1")

    tmp = Path(tempfile.mkdtemp(prefix="jarvis-tg-e2e-"))
    results: dict[str, dict] = {}
    try:
        repo, base = make_repo(tmp)
        conn = connect(tmp / "state" / "jarvis.db")
        # Start after the newest pending update so old messages (e.g. /start) are not processed.
        latest = n._call("getUpdates", {"offset": -1, "timeout": 0}).get("result", [])
        _kv_set(conn, "telegram_offset", str(latest[-1]["update_id"] if latest else 0))

        def say(key: str, text: str) -> None:
            n.send(conn, f"e2e:{tmp.name}:{key}", "Jarvis · Telegram testi", [text])

        def wait_for(pred, allow: set[int], label: str) -> list[str]:
            seen: list[str] = []
            deadline = time.time() + STEP_TIMEOUT_S
            while time.time() < deadline:
                lines = n.poll_once(conn, allow, wait_s=25)
                for line in lines:
                    out(f"  [{label}] update {line}")
                seen += lines
                if pred(seen):
                    return seen
            raise TimeoutError(f"{label}: no button press within {STEP_TIMEOUT_S}s")

        def status(aid: str) -> str:
            return approvals.get(conn, aid).status

        def record(name: str, ok: bool, **detail) -> None:
            results[name] = {"pass": ok, **detail}
            out(f"{'PASS' if ok else 'FAIL'} {name}: {json.dumps(detail, ensure_ascii=False)}")

        # 1. Approve a disposable task proposal (fixture repo; never executed).
        contract = TaskContract(**contract_data(base))
        p = tf.propose(conn, contract, repo, "primary", "secondary", notifier=n, ttl_s=1800)
        say("s1", "TEST 1/5 — Yukarıdaki 'Jarvis · görev onayı' mesajında ONAYLA düğmesine bas. "
                  "(Tek kullanımlık deneme görevi; hiçbir şey çalıştırılmaz.)")
        out("step 1: waiting for Onayla on the task proposal")
        wait_for(lambda _s: status(p.approval_id) != "PENDING", allowed, "1")
        a = approvals.get(conn, p.approval_id)
        record("1_approve_button", a.status == "APPROVED" and a.answered_channel == "telegram"
               and a.answered_by == f"telegram:{owner}", status=a.status, channel=a.answered_channel,
               actor_is_owner=a.answered_by == f"telegram:{owner}")

        # 2. Reuse: the same button again, then a second consume.
        say("s2", "TEST 2/5 — AYNI mesajdaki ONAYLA düğmesine bir kez daha bas (tekrar kullanım reddedilmeli).")
        out("step 2: waiting for the reused button")
        seen = wait_for(lambda s: any("zaten" in l for l in s), allowed, "2")
        row = conn.execute("SELECT operation, scope FROM approvals WHERE approval_id = ?", (p.approval_id,)).fetchone()
        approvals.consume(conn, p.approval_id, row["operation"], row["scope"])
        try:
            approvals.consume(conn, p.approval_id, row["operation"], row["scope"])
            second_consume_refused = False
        except approvals.ApprovalError:
            second_consume_refused = True
        record("2_reuse_rejected", any("zaten" in l for l in seen) and second_consume_refused
               and status(p.approval_id) == "USED", telegram_reply=[l for l in seen if "zaten" in l][:1],
               second_consume_refused=second_consume_refused, final_status=status(p.approval_id))

        # 3. Reject.
        rid, rnonce = approvals.create(conn, "telegram-e2e", "e2e_test", "reject-step", "Test: reddet",
                                       "Hiçbir işlem yapılmaz.", ttl_s=1800)
        n.send_approval(conn, rid, rnonce, "Jarvis · TEST 3/5", ["Bu mesajda REDDET düğmesine bas."])
        out("step 3: waiting for Reddet")
        wait_for(lambda _s: status(rid) != "PENDING", allowed, "3")
        r = approvals.get(conn, rid)
        try:
            approvals.consume(conn, rid, "e2e_test", "reject-step")
            consumable = True
        except approvals.ApprovalError:
            consumable = False
        record("3_reject_button", r.status == "REJECTED" and not consumable, status=r.status,
               consumable_after_reject=consumable)

        # 4. Unauthorized: the owner is NOT on the allowlist used for this step.
        uid_, unonce = approvals.create(conn, "telegram-e2e", "e2e_test", "unauth-step", "Test: yetkisiz",
                                        "Hiçbir işlem yapılmaz.", ttl_s=1800)
        n.send_approval(conn, uid_, unonce, "Jarvis · TEST 4/5",
                        ["Bu adımda senin hesabın izin listesinden geçici olarak çıkarıldı.",
                         "ONAYLA düğmesine bas; 'Yetkisiz.' yanıtı gelmeli."])
        out("step 4: waiting for Onayla from a non-allowlisted identity")
        stranger_allowlist = {owner + 1}
        seen = wait_for(lambda s: any("Yetkisiz" in l for l in s), stranger_allowlist, "4")
        unauth_events = [e for e in tail_events(conn, n=50) if e["type"] == "telegram_unauthorized"]
        record("4_unauthorized_refused", status(uid_) == "PENDING" and bool(unauth_events),
               status=status(uid_), audit_events=len(unauth_events))

        # 5. Expired.
        eid, enonce = approvals.create(conn, "telegram-e2e", "e2e_test", "expiry-step", "Test: süre dolumu",
                                       "Hiçbir işlem yapılmaz.", ttl_s=20)
        n.send_approval(conn, eid, enonce, "Jarvis · TEST 5/5",
                        ["Bu onay 20 saniye geçerli. ŞİMDİ BASMA — bir sonraki talimatı bekle."])
        out("step 5: letting the approval expire")
        time.sleep(30)
        say("s5", "TEST 5/5 — Süre doldu. Şimdi 'TEST 5/5' mesajındaki ONAYLA düğmesine bas (reddedilmeli).")
        seen = wait_for(lambda _s: status(eid) != "PENDING", allowed, "5")
        record("5_expired_refused", status(eid) == "EXPIRED", status=status(eid),
               telegram_reply=[l for l in seen if "süresi" in l][:1])

        # Nothing ran.
        claude_runs = conn.execute("SELECT COUNT(*) FROM claude_runs").fetchone()[0]
        tr = conn.execute("SELECT status, stage FROM task_runs").fetchall()
        record("6_no_task_executed", claude_runs == 0 and all(t["stage"] == "PROPOSED" for t in tr)
               and git(repo, "rev-parse", "HEAD") == base and git(repo, "status", "--porcelain") == "?? PROJECT_STATUS.md",
               claude_runs=claude_runs, task_runs=[tuple(t) for t in tr])

        rows = [dict(r) for r in conn.execute(
            "SELECT approval_id, project, operation, risk, status, answered_by, answered_channel, "
            "answered_at IS NOT NULL AS answered, used_at IS NOT NULL AS used, expires_at FROM approvals")]
        events = [(e["type"], e.get("accepted"), e.get("channel")) for e in tail_events(conn, n=50)
                  if e["type"].startswith(("approval", "telegram"))]
        out("approvals table:\n" + "\n".join("  " + json.dumps(r, ensure_ascii=False) for r in rows))
        out(f"audit: {events}")
        passed = all(v["pass"] for v in results.values())
        say("done", f"Test bitti: {sum(v['pass'] for v in results.values())}/{len(results)} başarılı.")
        out(f"RESULT {'ALL PASS' if passed else 'FAILURES'} {sum(v['pass'] for v in results.values())}/{len(results)}")
        conn.close()
        return 0 if passed else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
