"""Getting to this PC from afar (owner requirement 2026-12-23): on the owner's word on Telegram Jarvis wakes the screen,
opens the Claude app or TeamViewer, or starts Claude's own Remote Control so that chats can be started from the phone.

On 2026-12-23 the owner could not get in although the PC was awake: TeamViewer was not running and, after the restart,
most chats were not connected. So every step is checked and only what was seen to work is called ready. Nothing here
types passwords, answers a consent question or changes a setting; what needs the owner is told to the owner.
Remote Control runs as `claude remote-control`, one process per folder (kv `reach_chats`), with the normal permission
questions. It outlives a restart of Jarvis and ends when the owner says so, or with the PC."""
from __future__ import annotations
import ctypes
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from .audit import log_event
from .config import CONFIG_DIR, LOGS_DIR
from .db import transaction
from .procs import NO_WINDOW, owner_alive

log = logging.getLogger("jarvis.reach")
ACTIONS = ("screen", "claude", "teamviewer", "chats", "chats_off")
WAIT_S = 30                    # for one program to be up
FRESH = timedelta(minutes=30)  # an older message is not acted on: the owner may be sitting at the PC by now
T = {
    "title": ("Jarvis · uzaktan erişim", "Jarvis · remote access"),
    "old": ("Bu mesajı geç gördüm Patron, o yüzden bir şey açmadım. Hâlâ istiyorsan yeniden yaz.",
            "I saw this message late, so I opened nothing. Write again if you still want it."),
    "screen_ok": ("Ekran açık.", "The screen is on."),
    "screen_no": ("Ekranı uyandırmayı denedim ama açıldığını göremedim. Monitör düğmesinden kapalıysa açamam; uzaktan erişimi "
                  "etkilemez.", "I tried to wake the screen but could not see it come on. If it is off at its button I cannot "
                  "turn it on; remote access works anyway."),
    "locked": ("Bilgisayar kilit ekranında. Şifreyi TeamViewer'dan senin girmen gerekir.",
               "The PC is at the lock screen; you have to enter the password yourself through TeamViewer."),
    "claude_ok": ("Claude açık.", "Claude is open."),
    "claude_no": ("Claude'u açmayı denedim ama açılmadı.", "I tried to open Claude but it did not come up."),
    "teamviewer_ok": ("TeamViewer açık ve bağlantıya hazır.", "TeamViewer is open and ready for a connection."),
    "teamviewer_offline": ("TeamViewer açıldı ama internete bağlandığını göremedim; bir dakika sonra dene.",
                           "TeamViewer is open but I could not see it go online; try in a minute."),
    "teamviewer_no": ("TeamViewer'ı açmayı denedim ama açılmadı.", "I tried to open TeamViewer but it did not come up."),
    "chats_ok": ("Telefondan yeni sohbet açabilirsin: {0}. Claude uygulamasında Code bölümüne gir, bu bilgisayarı seç.",
                 "You can start new chats from your phone: {0}. Open Code in the Claude app and choose this computer."),
    "chats_no": ("{0} için uzaktan erişim açılmadı.", "Remote access did not start for {0}."),
    "consent": ("Claude, uzaktan erişim için bir kere bilgisayarda senin onayını istiyor; bunu senin yerine veremem.",
                "Claude wants your consent for remote access once, at the PC; I cannot give it for you."),
    "trust": ("{0} klasörüne Claude'da bir kere bilgisayarda güven onayı vermen gerekiyor.",
              "You have to confirm once at the PC that Claude may trust the folder {0}."),
    "login": ("Claude'daki oturum kapanmış; bilgisayarda yeniden giriş yapman gerekiyor.",
              "The Claude login has expired; you have to sign in again at the PC."),
    "old_chats": ("Eski sohbetler bununla gelmez; onlar için TeamViewer'ı açabilirim.",
                  "Older chats do not come with this; for those I can open TeamViewer."),
    "off_ok": ("Telefondan sohbet erişimini kapattım.", "I closed chat access from the phone."),
    "off_none": ("Açtığım bir sohbet erişimi yok.", "There is no chat access of mine to close."),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def settings() -> dict:
    return json.loads((CONFIG_DIR / "reach.json").read_text(encoding="utf-8"))


class Windows:
    """The few things asked of Windows; replaced in the tests."""

    def screen(self) -> Optional[bool]:
        """Is the display on? Windows tells the current state right after registering; None = it did not."""
        seen: list[int] = []
        kind = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p)

        @kind
        def told(_ctx, _type, setting):
            seen.append(ctypes.cast(setting + 20, ctypes.POINTER(ctypes.c_ulong))[0])   # after the GUID and the length
            return 0

        class Params(ctypes.Structure):
            _fields_ = [("callback", kind), ("context", ctypes.c_void_p)]
        guid = (ctypes.c_ubyte * 16).from_buffer_copy(_CONSOLE_DISPLAY)
        params, handle, lib = Params(told, None), ctypes.c_void_p(), ctypes.windll.powrprof
        if lib.PowerSettingRegisterNotification(ctypes.byref(guid), 2, ctypes.byref(params), ctypes.byref(handle)):
            return None
        end = time.monotonic() + 2
        while not seen and time.monotonic() < end:
            time.sleep(0.05)
        lib.PowerSettingUnregisterNotification(handle)
        return seen[-1] != 0 if seen else None              # 0 off, 1 on, 2 dimmed

    def wake_screen(self) -> None:
        ctypes.windll.kernel32.SetThreadExecutionState(0x00000003)       # SYSTEM_REQUIRED | DISPLAY_REQUIRED, once
        for step in (1, -1):                                             # a touch of the mouse, back where it was
            ctypes.windll.user32.mouse_event(0x0001, step, 0, 0, 0)

    def locked(self) -> bool:
        return "logonui.exe" in self.programs()

    def programs(self) -> dict[str, list[int]]:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, errors="replace", timeout=30,
                             creationflags=NO_WINDOW).stdout
        found: dict[str, list[int]] = {}
        for name, pid in re.findall(r'^"([^"]+)","(\d+)"', out, re.M):
            found.setdefault(name.lower(), []).append(int(pid))
        return found

    def app_open(self) -> bool:
        """The Claude app has a window (claude.exe alone may be Claude Code)."""
        from pcmodes import power
        win = power.Windows()
        return any("\\windowsapps\\claude_" in (win.path(p) or "").lower() for p in win.windows()
                   if p in self.programs().get("claude.exe", []))

    def online(self, pids: list[int]) -> bool:
        """One of the processes holds a connection to the internet."""
        out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, errors="replace", timeout=30,
                             creationflags=NO_WINDOW).stdout
        return any(int(pid) in pids and not far.startswith(("127.", "0.0.0.0")) and int(port) in (443, 80, 5938)
                   for far, port, pid in re.findall(r"^\s*TCP\s+\S+\s+([\d.]+):(\d+)\s+\S+\s+(\d+)\s*$", out, re.M))

    def start(self, target: str) -> None:
        os.startfile(target)


_CONSOLE_DISPLAY = uuid.UUID("6fe69556-704a-47a0-8f24-c28d936fda47").bytes_le


def _until(ready: Callable[[], bool], wait_s: Optional[float] = None) -> bool:
    end = time.monotonic() + (WAIT_S if wait_s is None else wait_s)
    while not ready():
        if time.monotonic() > end:
            return False
        time.sleep(1)
    return True


def run(conn: sqlite3.Connection, actions, folders, lang: str, actor: str, received_at: Optional[str] = None,
        win: Optional[Windows] = None) -> tuple[str, list[str], None]:
    say = lambda key, *a: T[key][lang == "en"].format(*a)   # noqa: E731
    if received_at and _now() - datetime.fromisoformat(received_at) > FRESH:
        return say("title"), [say("old")], None
    win, cfg, lines, asked = win or Windows(), settings(), [], [a for a in ACTIONS if a in (actions or [])]
    for action in asked:                                    # in the order of ACTIONS: the screen first
        try:
            lines += {"screen": _screen, "claude": _claude, "teamviewer": _teamviewer}[action](win, cfg, say) \
                if action in ("screen", "claude", "teamviewer") else \
                _chats_off(conn, say) if action == "chats_off" else _chats(conn, cfg, folders, say)
        except Exception:  # noqa: BLE001 - the other steps still run; the owner hears which one failed
            log.exception("reach: %s failed", action)
            lines.append(say(f"{action}_no", "Claude") if f"{action}_no" in T else say("chats_no", "Claude"))
    if set(asked) & {"screen", "claude", "teamviewer"} and win.locked():
        lines.append(say("locked"))
    with transaction(conn):
        log_event(conn, "remote_access", "jarvis", {"actor": actor, "actions": asked, "result": lines})
    return say("title"), lines, None


def _screen(win, cfg, say) -> list[str]:
    win.wake_screen()
    return [say("screen_ok" if _until(lambda: win.screen() is True, 5) else "screen_no")]


def _claude(win, cfg, say) -> list[str]:
    if not win.app_open():
        win.start(cfg["claude"])
    return [say("claude_ok" if _until(win.app_open) else "claude_no")]


def _teamviewer(win, cfg, say) -> list[str]:
    name = Path(cfg["teamviewer"]).name.lower()
    if name not in win.programs():
        win.start(cfg["teamviewer"])
        if not _until(lambda: name in win.programs()):
            return [say("teamviewer_no")]
    ready = _until(lambda: win.online([p for n, ps in win.programs().items() if n.startswith("teamviewer") for p in ps]))
    return [say("teamviewer_ok" if ready else "teamviewer_offline")]


# ---------------------------------------------------------------- chats from the phone

def _load(conn: sqlite3.Connection) -> dict:
    """The Remote Control processes that still run, by folder name."""
    row = conn.execute("SELECT value FROM kv WHERE key = 'reach_chats'").fetchone()
    return {n: c for n, c in (json.loads(row["value"]) if row else {}).items() if owner_alive(c["pid"], c["at"])}


def _save(conn: sqlite3.Connection, chats: dict) -> None:
    conn.execute("INSERT INTO kv(key, value) VALUES ('reach_chats', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (json.dumps(chats, ensure_ascii=False),))


def _start_chats(folder: str, name: str, out: Path) -> subprocess.Popen:
    from . import claude_cli as cc
    profile = cc.load_profiles()[settings()["profile"]]
    with open(out, "wb") as f:
        return subprocess.Popen([*cc.resolve_claude_command(), "remote-control", "--name", name, "--permission-mode", "default"],
                                cwd=folder, env=cc.child_env(profile), stdin=subprocess.DEVNULL, stdout=f,
                                stderr=subprocess.STDOUT, creationflags=NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)


def _chats(conn: sqlite3.Connection, cfg: dict, folders, say) -> list[str]:
    known = {n.lower(): n for n in cfg["folders"]}
    names = [known[f.lower()] for f in folders or [] if f.lower() in known] or list(cfg["folders"])
    running, fresh = _load(conn), {}
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    for i, name in enumerate(cfg["folders"]):
        if name in names and name not in running:
            out = LOGS_DIR / f"remote-control-{i}.log"
            fresh[name] = (_start_chats(cfg["folders"][name], name, out), out)
    text = lambda out: out.read_bytes().decode("utf-8", "replace")   # noqa: E731
    _until(lambda: all(p.poll() is not None or "claude.ai/code" in text(o) for p, o in fresh.values()))
    lines = []
    for name, (p, out) in fresh.items():
        said = text(out)
        if p.poll() is None and re.search(r"claude\.ai/code[/?]\S", said):     # its address: the server took it
            running[name] = {"pid": p.pid, "at": _now().isoformat()}
            continue
        if p.poll() is None:
            _stop(p.pid)
        why = "consent" if "Enable Remote Control?" in said else "trust" if re.search(r"trust", said, re.I) else \
            "login" if re.search(r"log(ged)? ?in|sign(ed)? ?in|session expired", said, re.I) else "chats_no"
        if say(why, name) not in lines:
            lines.append(say(why, name))
    _save(conn, running)
    ready = [n for n in names if n in running]
    return [*([say("chats_ok", ", ".join(ready)), say("old_chats")] if ready else []), *lines]


def _stop(pid: int) -> None:
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=30, creationflags=NO_WINDOW)


def _chats_off(conn: sqlite3.Connection, say) -> list[str]:
    running = _load(conn)
    for c in running.values():
        _stop(c["pid"])
    _save(conn, {})
    return [say("off_ok" if running else "off_none")]


def records(conn: sqlite3.Connection) -> dict:
    return {"folders_for_chats": list(settings()["folders"]), "chat_access_running_for": list(_load(conn))}
