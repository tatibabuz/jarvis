"""Power modes (owner requirement 2026-12-19, docs/POWER_MODES.md): the PC stays on, but quiet or focused.

  standby  the owner leaves: the listed programs close, the power saver plan and the display off; the PC never sleeps.
           One that is at work or in a call stays, and the plan stays with it
  focus    the applications the owner is working with get the machine, usually several (core/usage.py: in front,
           used lately, in a call, or at work under other windows); every other one closes, Claude's too when it is
           not among them. The owner's own words come first: named ones stay, "only" means only
  normal   the previous plan comes back and what was closed is reopened

The owner says it in their own words, Turkish or English: Claude understands the message (core/chat.py, intent
power_mode) and names one of ACTIONS and a program; what happens is decided here. There are no command words.

Nothing is ever killed. A program is asked to close exactly as its X button does (WM_CLOSE); one whose window is
still there afterwards (an unsaved document) is left alone and reported. Programs that only hide in the tray are
also asked to end as Windows asks at the end of a session. Jarvis itself, Windows and terminals (closing one ends
whatever runs in it without asking) are protected in code; the configuration cannot lift that. Jarvis understands
the owner with Claude Code's own command-line program, which is not the Claude application (`path` in the
configuration tells them apart), so it keeps working when that application is closed.

The previous plan and the programs to reopen are stored (kv) before anything closes, so a restart loses nothing.
Sleep is prevented by an execution-state request, which belongs to a thread: the chat lane makes one when the mode
starts, serve's main thread holds its own for as long as the mode lasts (keep_awake).
"""
from __future__ import annotations
import ctypes
import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .audit import log_event
from .config import CONFIG_DIR
from .db import transaction
from .procs import NO_WINDOW, process_info

log = logging.getLogger("jarvis.power")
KV_KEY = "power_mode"
CONFIG_FILE = CONFIG_DIR / "power.json"
SAVER, HIGH = "a1841308-3541-4fab-bc81-f71556f20b4a", "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
CLOSE_WAIT_S, QUIT_WAIT_S = 8, 5
NORMAL, ABOVE, BELOW = 0x20, 0x8000, 0x4000          # Windows priority classes
LATE = timedelta(minutes=10)
TERMINALS = frozenset("windowsterminal.exe wt.exe powershell.exe pwsh.exe cmd.exe conhost.exe mintty.exe".split())
CHANNEL = frozenset(["telegram.exe"])        # where the owner talks to Jarvis: never closed by a mode
PROTECTED = TERMINALS | frozenset("""python.exe pythonw.exe py.exe node.exe git.exe powershell_ise.exe
    openconsole.exe bash.exe wsl.exe
    explorer.exe dwm.exe csrss.exe winlogon.exe wininit.exe services.exe lsass.exe svchost.exe sihost.exe
    taskhostw.exe ctfmon.exe taskmgr.exe applicationframehost.exe shellexperiencehost.exe searchhost.exe
    startmenuexperiencehost.exe textinputhost.exe lockapp.exe logonui.exe systemsettings.exe msedgewebview2.exe""".split())

_TR = str.maketrans("çğıöşüâî", "cgiosuai")
ACTIONS = ("standby", "focus", "normal", "close", "status", "remember", "forget", "save_layout", "open_layout",
           "delete_layout", "offers_on", "offers_off")
OPEN_WAIT_S = 20

# every reply in the language of the command: key -> (Turkish, English)
_T = {
    "closed": ("Kapattım: {0}.", "Closed: {0}."),
    "background": ("Arka planda çalışmaya devam ediyor: {0}.", "Still running in the background: {0}."),
    "still": ("Kapanmadı: {0}. Kaydedilmemiş bir iş olabilir, zorlamadım.",
              "Did not close: {0}. There may be unsaved work, so I did not force it."),
    "raised": ("{0} öncelikli çalışıyor.", "{0} now has priority."),
    "not_raised": ("{0} için öncelik ayarlanamadı.", "I could not raise the priority of {0}."),
    "ram": ("Boş RAM {0} GB'tan {1} GB'a çıktı.", "Free memory went from {0} GB to {1} GB."),
    "ram_now": ("RAM'in %{0}'i dolu, {1} GB boş.", "{0}% of the memory is in use, {1} GB is free."),
    "remember_keep": ("Aklımda: {0} artık hiçbir modda kapanmayacak.", "Noted: no mode will close {0} any more."),
    "remember_close": ("Aklımda: {0}, önünde açık değilse ya da görüşmede değilse modlarda hep kapanacak.",
                       "Noted: the modes will always close {0}, unless it is in front or in a call."),
    "sorry": ("Haklısın, {0} şimdi yeniden açılıyor.", "You are right, I am opening {0} again."),
    "forgot": ("{0} için verdiğin kuralı unuttum, yine kullanıma göre karar vereceğim.",
               "I dropped your rule for {0} and will judge by use again."),
    "no_rule": ("{0} için aklımda bir kural yoktu.", "I had no rule for {0}."),
    "which_rule": ("Hangi program için?", "For which program?"),
    "layout_saved": ("\"{0}\" düzenini kaydettim: {1}.", "Saved the layout \"{0}\": {1}."),
    "layout_opened": ("\"{0}\" düzenindeyiz.", "This is the layout \"{0}\"."),
    "layout_deleted": ("\"{0}\" düzenini sildim.", "Deleted the layout \"{0}\"."),
    "layout_unknown": ("\"{0}\" adında bir düzen bilmiyorum. O işin programları açıkken \"bunu {0} diye kaydet\" "
                       "dersen öğrenirim.", "I know no layout called \"{0}\". While its programs are open, tell me to "
                       "save them as \"{0}\" and I will learn it."),
    "layout_empty": ("Şu an kullandığın bir program göremedim. Düzene hangileri girsin?",
                     "I see no program in use right now. Which ones belong to the layout?"),
    "layout_name": ("Bu düzenin adı ne olsun?", "What should this layout be called?"),
    "layout_failed": ("Açamadım: {0}.", "Could not open: {0}."),
    "offers_on": ("Tamam, RAM dolunca boştaki programları kapatmayı önereceğim.",
                  "All right, I will propose closing idle programs when the memory is full."),
    "offers_off": ("Tamam, bir daha kendiliğimden önermeyeceğim.", "All right, I will not propose it any more."),
    "offer_close": ("Patron, RAM'in %{0}'i dolu. En az bir saattir kullanmadıkların: {1} (yaklaşık {2} GB). "
                    "Kapatayım mı?", "{0}% of the memory is in use. Not used for an hour or more: {1} (about {2} GB). "
                    "Shall I close them?"),
    "offer_rule": ("Patron, {0} programını ben kapattıktan sonra {1} kez yeniden açtın. Bundan sonra hep açık "
                   "bırakayım mı?", "You reopened {0} {1} times after I had closed it. Shall I always keep it open from "
                   "now on?"),
    "no_awake": ("PC'nin uyumasını engelleyemedim, bu yüzden güç planını değiştirmedim.",
                 "I could not keep the PC from sleeping, so I left the power plan as it was."),
    "no_plan": ("Güç planını değiştiremedim.", "I could not change the power plan."),
    "kept": ("Açık bıraktım: {0}.", "Kept open: {0}."),
    "why_front": ("önünde açık", "in front"),
    "why_used": ("az önce kullanıyordun", "you were using it"),
    "why_call": ("görüşme var", "in a call"),
    "why_audio": ("ses çalıyor", "playing sound"),
    "why_learned": ("kapatma demiştin", "you told me to keep it"),
    "why_layout": ("bu düzende", "part of this layout"),
    "why_working": ("arka planda çalışıyor", "working in the background"),
    "why_named": ("sen istedin", "you asked"),
    "busy_plan": ("İş yarım kalmasın diye güç planını düşürmedim. PC uyumayacak.",
                  "I kept the power plan so that work is not slowed down. The PC will not sleep."),
    "unsure": ("Seni henüz yeterince izleyemedim, yanlış bir şey kapatmak istemem. Hangileriyle çalışıyorsun? Açık "
               "olanlar: {0}.", "I have not watched long enough and do not want to close the wrong thing. Which ones are "
               "you working with? Open now: {0}."),
    "high": ("Yüksek performans planındayım.", "High performance plan is on."),
    "saver": ("Tasarruflu güç planındayım, PC uyumayacak.", "Power saver plan is on; the PC will not sleep."),
    "left": ("Dokunmadıklarım: {0}. Kapatmamı istediğin varsa söyle.",
             "Left open: {0}. Tell me if you want any of them closed."),
    "terminal": ("Terminal penceresini açık bıraktım; kapatsam içinde çalışan iş yarım kalırdı.",
                 "I left the terminal window open; closing it would cut off whatever runs in it."),
    "claude": ("Claude uygulaması kapalıyken ona telefondan bağlanamazsın. Bana buradan yazman yeterli.",
               "While the Claude app is closed you cannot reach it from your phone. Writing to me here still works."),
    "display": ("Ekranı kapattım. Döneceğin zaman yaz, her şeyi geri getiririm.",
                "The display is off. Tell me when you are coming back and I will restore everything."),
    "focus_end": ("İşin bitince haber ver, kapattıklarımı geri açarım.",
                  "Tell me when you are done and I will reopen what I closed."),
    "title_standby": ("Jarvis · nöbet modu", "Jarvis · standby mode"),
    "title_focus": ("Jarvis · odak modu", "Jarvis · focus mode"),
    "title_ready": ("Jarvis · hazırım", "Jarvis · ready"),
    "title": ("Jarvis · güç", "Jarvis · power"),
    "already": ("Zaten normal moddayım, Patron.", "Already in normal mode."),
    "ready": ("Hazırım, Patron. Normal moda döndüm.", "Ready. Back in normal mode."),
    "plan_lost": ("Eski güç planına dönemedim; Windows güç ayarlarından kontrol et.",
                  "I could not restore the previous power plan; check the Windows power settings."),
    "opened": ("Yeniden açtım: {0}.", "Reopened: {0}."),
    "failed": ("Açamadım: {0}.", "Could not reopen: {0}."),
    "mode_standby": ("Nöbet modu.", "Standby mode."),
    "mode_focus": ("Odak modu ({0}).", "Focus mode ({0})."),
    "mode_none": ("Normal mod.", "Normal mode."),
    "running": ("Açık programlar: {0}.", "Open programs: {0}."),
    "none": ("yok", "none"),
    "which_focus": ("Hangi programlarla çalışıyorsun? Onları açık bırakıp gerisini kapatayım.",
                    "Which programs are you working with? I will keep those and close the rest."),
    "which_close": ("Hangi programı kapatayım?", "Which program should I close?"),
    "late": ("Bu mesajını yeni okuyabildim, o yüzden hiçbir programı kapatmadım. Hâlâ istiyor musun?",
             "I could only read this message now, so I closed nothing. Do you still want it?"),
    "unknown": ("\"{0}\" adında çalışan bir program bulamadım, hiçbir şeyi değiştirmedim. Hangisini kastettin?",
                "I found no running program called \"{0}\", so nothing was changed. Which one do you mean?"),
    "protected": ("{0} korunuyor, kapatmıyorum.", "{0} is protected; I will not close it."),
}


def say(lang: str, key: str, *args) -> str:
    return _T[key][lang == "en"].format(*args)


def norm(text: str) -> str:
    t = text.replace("İ", "i").replace("I", "ı").lower().translate(_TR)
    return " ".join(re.sub(r"[.,!?’']+", " ", t).split())


def gb(value: float, lang: str) -> str:
    text = f"{value:.1f}"
    return text if lang == "en" else text.replace(".", ",")


class _Entry(ctypes.Structure):                     # PROCESSENTRY32W
    _fields_ = [("dwSize", ctypes.c_uint32), ("cntUsage", ctypes.c_uint32), ("pid", ctypes.c_uint32),
                ("heap", ctypes.c_size_t), ("module", ctypes.c_uint32), ("threads", ctypes.c_uint32),
                ("parent", ctypes.c_uint32), ("prio", ctypes.c_long), ("flags", ctypes.c_uint32),
                ("exe", ctypes.c_wchar * 260)]


class Windows:
    """The few Windows calls the modes need; the tests replace it."""

    def __init__(self):
        from ctypes import wintypes as w
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.u = ctypes.WinDLL("user32", use_last_error=True)
        k, u = self.k, self.u
        k.CreateToolhelp32Snapshot.restype = k.OpenProcess.restype = w.HANDLE
        k.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
        k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [w.HANDLE, ctypes.POINTER(_Entry)]
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.CloseHandle.argtypes = [w.HANDLE]
        k.SetPriorityClass.argtypes, k.GetPriorityClass.argtypes = [w.HANDLE, w.DWORD], [w.HANDLE]
        k.GetProcessTimes.argtypes = [w.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
        k.GetProcessIoCounters.argtypes = [w.HANDLE, ctypes.POINTER(ctypes.c_uint64 * 6)]
        k.SetThreadExecutionState.argtypes, k.SetThreadExecutionState.restype = [w.DWORD], w.DWORD
        u.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
        u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        u.IsWindowVisible.argtypes = [w.HWND]
        u.SendMessageTimeoutW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM, w.UINT, w.UINT,
                                          ctypes.POINTER(ctypes.c_size_t)]
        k.GetApplicationUserModelId.argtypes = [w.HANDLE, ctypes.POINTER(ctypes.c_uint32), w.LPWSTR]
        self._dwm = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
        self._enum = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        u.EnumWindows.argtypes = [self._enum, w.LPARAM]

    def processes(self) -> dict[int, str]:
        """pid -> executable name (lower case) of this user's session."""
        snap, e, out = self.k.CreateToolhelp32Snapshot(2, 0), _Entry(), {}
        e.dwSize = ctypes.sizeof(_Entry)
        mine, sid = ctypes.c_uint32(), ctypes.c_uint32()
        self.k.ProcessIdToSessionId(os.getpid(), ctypes.byref(mine))
        try:
            ok = self.k.Process32FirstW(snap, ctypes.byref(e))
            while ok:
                if self.k.ProcessIdToSessionId(e.pid, ctypes.byref(sid)) and sid.value == mine.value:
                    out[e.pid] = e.exe.lower()
                ok = self.k.Process32NextW(snap, ctypes.byref(e))
        finally:
            self.k.CloseHandle(snap)
        return out

    def windows(self) -> dict[int, list[int]]:
        """pid -> its visible, titled top-level windows; the window in front first."""
        out: dict[int, list[int]] = {}

        def each(hwnd, _):
            cloaked = ctypes.c_int()                 # suspended Store apps keep a "visible" window nobody sees
            self._dwm(ctypes.c_void_p(hwnd), 14, ctypes.byref(cloaked), 4)
            if self.u.IsWindowVisible(hwnd) and not cloaked.value and \
                    self.u.GetWindowTextLengthW(ctypes.c_void_p(hwnd)):
                pid = ctypes.c_ulong()
                self.u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                out.setdefault(pid.value, []).append(hwnd)
            return True
        self.u.EnumWindows(self._enum(each), 0)
        return out

    def activity(self) -> dict[int, tuple]:
        """pid -> (parent pid, created (epoch s), processor seconds, bytes read/written/sent) of every process."""
        snap, e, out = self.k.CreateToolhelp32Snapshot(2, 0), _Entry(), {}
        e.dwSize = ctypes.sizeof(_Entry)
        try:
            ok = self.k.Process32FirstW(snap, ctypes.byref(e))
            while ok:
                h = self.k.OpenProcess(0x1000, False, e.pid)
                if h:
                    c, x, kt, ut = (ctypes.c_uint64() for _ in range(4))
                    io = (ctypes.c_uint64 * 6)()
                    if self.k.GetProcessTimes(h, *map(ctypes.byref, (c, x, kt, ut))):
                        self.k.GetProcessIoCounters(h, ctypes.byref(io))
                        out[e.pid] = (e.parent, c.value / 1e7 - 11_644_473_600, (kt.value + ut.value) / 1e7,
                                      sum(io[3:]))
                    self.k.CloseHandle(h)
                ok = self.k.Process32NextW(snap, ctypes.byref(e))
        finally:
            self.k.CloseHandle(snap)
        return out

    def memory(self) -> tuple[int, float]:
        """(per cent of the memory in use, free GB)."""
        buf = (ctypes.c_uint64 * 8)()                # MEMORYSTATUSEX: length + load, total, available, ...
        ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint32))[0] = 64
        self.k.GlobalMemoryStatusEx(ctypes.byref(buf))
        return buf[0] >> 32, buf[2] / 2**30

    def memory_of(self, pids: list[int]) -> float:
        """MB that belong to these processes alone (shared memory is not counted once per process)."""
        total = 0
        for pid in pids:
            h = self.k.OpenProcess(0x1000, False, pid)
            if h:
                c = (ctypes.c_size_t * 10)()         # PROCESS_MEMORY_COUNTERS_EX on 64 bit: the last is PrivateUsage
                ctypes.cast(c, ctypes.POINTER(ctypes.c_uint32))[0] = ctypes.sizeof(c)
                if self.k.K32GetProcessMemoryInfo(ctypes.c_void_p(h), ctypes.byref(c), ctypes.sizeof(c)):
                    total += c[9]
                self.k.CloseHandle(h)
        return total / 2**20

    def playing(self) -> set[int]:
        from .audio import playing
        return playing()

    def in_call(self) -> set[str]:
        """Executables using the microphone or camera right now, as Windows's own privacy indicator records it."""
        import winreg as r
        out = set()
        base = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"
        for device in ("microphone", "webcam"):
            try:
                with r.OpenKey(r.HKEY_CURRENT_USER, rf"{base}\{device}\NonPackaged") as key:
                    for i in range(r.QueryInfoKey(key)[0]):
                        name = r.EnumKey(key, i)
                        with r.OpenKey(key, name) as app:
                            try:
                                on = r.QueryValueEx(app, "LastUsedTimeStart")[0] and \
                                    not r.QueryValueEx(app, "LastUsedTimeStop")[0]
                            except OSError:
                                continue
                            if on:
                                out.add(name.rsplit("#", 1)[-1].lower())
            except OSError:
                continue
        return out

    def path(self, pid: int) -> str:
        info = process_info(pid)
        return info.image if info else ""

    def start_path(self, pid: int) -> str:
        """What starts this program again: a Store app only starts by its application id."""
        h = self.k.OpenProcess(0x1000, False, pid)
        if h:
            try:
                n, buf = ctypes.c_uint32(300), ctypes.create_unicode_buffer(300)
                if self.k.GetApplicationUserModelId(h, ctypes.byref(n), buf) == 0:
                    return "shell:AppsFolder\\" + buf.value
            finally:
                self.k.CloseHandle(h)
        return self.path(pid)

    def close_window(self, hwnd: int) -> bool:
        return bool(self.u.PostMessageW(hwnd, 0x0010, 0, 0))            # WM_CLOSE

    def ask_quit(self, pids: list[int], timeout_s: float = QUIT_WAIT_S) -> None:
        """Ask programs to end the way Windows does at the end of a session; one that refuses stays. (Restart Manager
        sends the same two messages but was measured to hang on about every second call, 2026-12-19.)"""
        own: dict[int, list[int]] = {}

        def each(hwnd, _):                           # hidden windows too: that is where a tray program listens
            pid = ctypes.c_ulong()
            self.u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids:
                own.setdefault(pid.value, []).append(hwnd)
            return True
        self.u.EnumWindows(self._enum(each), 0)

        def send(hwnd, msg, wparam) -> Optional[int]:
            result = ctypes.c_size_t()               # 2 = SMTO_ABORTIFHUNG; lparam 1 = ENDSESSION_CLOSEAPP
            ok = self.u.SendMessageTimeoutW(hwnd, msg, wparam, 1, 2, 2000, ctypes.byref(result))
            return result.value if ok else None
        for hwnds in own.values():
            agreed = all([send(h, 0x0011, 0) != 0 for h in hwnds])          # WM_QUERYENDSESSION
            for h in hwnds:
                send(h, 0x0016, int(agreed))                                # WM_ENDSESSION
        end = time.monotonic() + timeout_s
        while any(p in self.processes() for p in pids) and time.monotonic() < end:
            time.sleep(0.25)

    def plan(self, new: Optional[str] = None) -> Optional[str]:
        """The active power plan, after switching to `new` if given; None when powercfg fails."""
        for args in ([["/setactive", new]] if new else []) + [["/getactivescheme"]]:
            r = subprocess.run(["powercfg", *args], capture_output=True, text=True, errors="replace", timeout=15,
                               creationflags=NO_WINDOW)
            if r.returncode:
                return None
        m = re.search(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", r.stdout.lower())
        return m[0] if m else None

    def awake(self, on: bool) -> bool:
        return bool(self.k.SetThreadExecutionState(0x80000001 if on else 0x80000000))   # CONTINUOUS | SYSTEM_REQUIRED

    def display_off(self) -> None:
        self.u.PostMessageW(0xFFFF, 0x0112, 0xF170, 2)                  # WM_SYSCOMMAND, SC_MONITORPOWER, off

    def priority(self, pid: int, new: Optional[int] = None) -> int:
        """The priority class of a process, after setting `new` if given; 0 when it is not accessible."""
        h = self.k.OpenProcess(0x1200 if new else 0x1000, False, pid)   # QUERY_LIMITED (| SET) _INFORMATION
        if not h:
            return 0
        try:
            if new and not self.k.SetPriorityClass(h, new):
                return 0
            return self.k.GetPriorityClass(h)
        finally:
            self.k.CloseHandle(h)

    def start(self, path: str, args: str = "") -> None:
        if path.startswith("shell:"):
            os.startfile(path)
        else:
            os.startfile(path, "open", args, str(Path(path).parent))


_win: Optional[Windows] = None


def _windows() -> Windows:
    global _win
    _win = _win or Windows()
    return _win


def load_apps(path: Path = CONFIG_FILE) -> list[dict]:
    """The configured programs; anything protected is dropped, whatever the file says."""
    apps = json.loads(path.read_text(encoding="utf-8"))["apps"]
    return [a for a in apps if not PROTECTED & {e.lower() for e in a["exe"]}]


def load_state(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (KV_KEY,)).fetchone()
    return json.loads(row["value"]) if row else {}


def _save(conn: sqlite3.Connection, st: dict) -> None:
    conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (KV_KEY, json.dumps(st, ensure_ascii=False)))


_held = False


def keep_awake(conn: sqlite3.Connection, win: Optional[Windows] = None) -> None:
    """serve's main thread, every pass: while a mode is on the PC must not sleep (also after a restart of serve)."""
    global _held
    on = bool(load_state(conn).get("mode"))
    if on or _held:
        (win or _windows()).awake(on)
        _held = on


def records(conn: sqlite3.Connection) -> dict:
    """What the conversation may know about this computer: the mode, the programs and which are in use. No titles."""
    from . import habits
    from .usage import summary
    st, win, apps = load_state(conn), _windows(), load_apps()
    return {"mode": st.get("mode") or "normal", "focus_programs": st.get("keep", []),
            "closed_programs_to_reopen": [c["name"] for c in st.get("closed", [])],
            "closed_by_standby": [a["name"] for a in apps if a["policy"] == "close"],
            "memory_in_use_percent": win.memory()[0], **habits.records(conn), **summary(conn, apps, win)}


def _find(name: str, apps: list[dict], procs: dict[int, str]) -> Optional[dict]:
    """A configured or running program by the name the owner used."""
    want = norm(name).removesuffix(" exe").replace(" ", "")
    if not want:
        return None
    known = [*apps, *({"name": e.removesuffix(".exe"), "exe": [e], "policy": "focus"} for e in sorted(set(procs.values())))]
    keys = [(norm(a["name"]).replace(" ", ""), *(norm(e).removesuffix(" exe").replace(" ", "")
                                                  for e in a["exe"])) for a in known]
    for test in (lambda k: want == k, lambda k: len(want) >= 3 and k.startswith(want)):
        for app, ks in zip(known, keys):
            if any(test(k) for k in ks):
                return app
    return None


def _pids(app: dict, procs: dict[int, str]) -> list[int]:
    exe, paths = {e.lower() for e in app["exe"]}, app.get("path")
    return [p for p, e in procs.items() if e in exe and (not paths or any(x in _windows().path(p) for x in paths))]


def applications(apps: list[dict], win: Windows, terminals: bool = False) -> list[dict]:
    """The running applications: configured ones and whatever else shows a window."""
    procs, known = win.processes(), {e for a in apps for e in a["exe"]}
    shown = {procs.get(p, "") for p in win.windows()}
    rest = shown - known - PROTECTED - CHANNEL - {""}
    return [*(a for a in apps if _pids(a, procs)),
            *({"name": e.removesuffix(".exe"), "exe": [e], "policy": "focus", "tray": True} for e in sorted(rest)),
            *([{"name": "Terminal", "exe": sorted(TERMINALS), "policy": "keep"}] if terminals and shown & TERMINALS else [])]


def in_front(apps: list[dict], win: Windows) -> Optional[str]:
    """The application in front on the PC, except the one the owner writes to Jarvis with."""
    procs = win.processes()
    running = applications(apps, win, terminals=True)
    for pid in win.windows():
        for a in running:
            if procs.get(pid) in a["exe"]:
                return a["name"]
    return None


def follow(conn: sqlite3.Connection, front: Optional[str], win: Windows, apps: list[dict]) -> None:
    """While focus is on, the owner may turn to something it had pushed back: that one gets its normal priority again.
    Nothing is ever closed here."""
    st = load_state(conn)
    if st.get("mode") != "focus" or st.get("settling") or not front or front in st.get("keep", []):
        return
    app = next((a for a in apps if a["name"] == front), None)
    mine = [r for r in st["raised"] if app and r["exe"] in app["exe"]]
    if not mine:
        return
    for r in mine:
        if win.processes().get(r["pid"]) == r["exe"]:
            win.priority(r["pid"], r["was"])
    with transaction(conn):
        st = load_state(conn)
        if st.get("mode") == "focus" and not st.get("settling"):
            st["raised"] = [r for r in st["raised"] if r not in mine]
            _save(conn, st)


def _close(conn, st: dict, apps: list[dict], win: Windows, wait_s: float) -> tuple[list[str], list[str], list[str]]:
    """Ask `apps` to close. Returns the names that closed, stayed in the background, and still show a window."""
    procs, shown = win.processes(), win.windows()
    # without a window, only a tray program is worth closing (Edge and Chrome keep idle background processes)
    todo = [a for a in apps if any(a.get("tray") or p in shown for p in _pids(a, procs))]
    for a in todo:                                   # recorded first: a crash in between still reopens it
        # the first configured executable is the one that starts the program
        pids = sorted(_pids(a, procs), key=lambda p: [e.lower() for e in a["exe"]].index(procs[p]))
        path = next((p for p in map(win.start_path, pids) if p), "")
        if path and all(c["name"] != a["name"] for c in st["closed"]):
            window = any(p in shown for p in pids)   # one that sat in the tray goes back there
            st["closed"].append({"name": a["name"], "exe": a["exe"], "start": path, "window": window, "path": a.get("path"),
                                 "args": a.get("reopen_args" if window else "tray_args", "")})
    _save(conn, st)
    for a in todo:
        for pid in _pids(a, procs):
            for hwnd in shown.get(pid, []):
                win.close_window(hwnd)

    def settled() -> bool:
        now, vis = win.processes(), win.windows()
        return not any(p in vis or not a.get("tray") for a in todo for p in _pids(a, now))
    end = time.monotonic() + wait_s
    while not settled() and time.monotonic() < end:
        time.sleep(0.25)
    now, vis = win.processes(), win.windows()
    quiet = [p for a in todo if a.get("tray") and not any(x in vis for x in _pids(a, now)) for p in _pids(a, now)]
    if quiet:
        win.ask_quit(quiet)
        now, vis = win.processes(), win.windows()
    closed, background, still = [], [], []
    for a in todo:
        pids = _pids(a, now)
        (still if any(p in vis for p in pids) else background if pids else closed).append(a["name"])
    st["closed"] = [c for c in st["closed"] if c["name"] not in still]
    _save(conn, st)
    return closed, background, still


def _report(lang: str, closed, background, still) -> list[str]:
    return [say(lang, key, ", ".join(names)) for key, names in
            (("closed", closed), ("background", background), ("still", still)) if names]


def _running(apps: list[dict], win: Windows) -> list[str]:
    """Configured programs that run and everything else with a window, each once."""
    return sorted({a["name"] for a in apps if _pids(a, win.processes())} | set(_left_open(apps, win)))


def _left_open(apps: list[dict], win: Windows) -> list[str]:
    """Programs with a window that standby does not close."""
    procs, shown = win.processes(), win.windows()
    auto = {e for a in apps if a["policy"] == "close" for e in a["exe"]}
    names = {}
    for pid in [*shown, *(p for a in apps if a["policy"] == "focus" and not a.get("path") for p in _pids(a, procs))]:
        exe = procs.get(pid, "")
        if exe and exe not in PROTECTED and exe not in auto:
            names[exe] = next((a["name"] for a in apps if exe in a["exe"]), exe.removesuffix(".exe"))
    return sorted(set(names.values()))


def _enter(conn, mode: str, keep: dict[str, str], actor: str, win: Windows, apps: list[dict], wait_s: float, lang: str,
           always: frozenset[str] = frozenset()):
    """`keep`: the applications that stay, each with the reason the owner is told. `always`: the ones a rule closes."""
    free = win.memory()[1]
    old = load_state(conn)
    st = {"mode": mode, "since": datetime.now(timezone.utc).isoformat(), "keep": sorted(keep) if mode == "focus" else [],
          "plan": old.get("plan") or win.plan(), "closed": old.get("closed", []), "raised": old.get("raised", []),
          "settling": True}
    running = applications(apps, win)
    closing = [a for a in running if a["name"] not in keep and
               (mode == "focus" or a["policy"] == "close" or a["name"] in always)]
    result = _close(conn, st, closing, win, wait_s)
    lines = _report(lang, *result)
    if result[0]:
        time.sleep(min(1.0, wait_s))                 # Windows gives the memory back a moment later
        now = win.memory()[1]
        if now - free >= 0.2:
            lines.append(say(lang, "ram", gb(free, lang), gb(now, lang)))
    if keep:
        lines.append(say(lang, "kept", ", ".join(f"{n} ({say(lang, 'why_' + why)})" for n, why in keep.items())))
    for r in st["raised"]:
        if win.processes().get(r["pid"]) == r["exe"]:
            win.priority(r["pid"], r["was"])
    st["raised"] = []
    if mode == "focus":
        procs = win.processes()
        for group, new in (([a for a in running if a["name"] in keep], ABOVE), (closing, BELOW)):
            for pid in {p for a in group for p in _pids(a, procs)}:
                was = win.priority(pid)              # only ordinary ones: browsers rank their own processes
                if was == NORMAL and win.priority(pid, new) == new:
                    st["raised"].append({"pid": pid, "exe": procs[pid], "was": was})
    busy = any(why in ("call", "working", "named") for why in keep.values())
    plan = HIGH if mode == "focus" else None if busy else SAVER
    if not win.awake(True):
        lines.append(say(lang, "no_awake"))
    elif plan is None:
        lines.append(say(lang, "busy_plan"))
    elif not st["plan"] or win.plan(plan) != plan:
        lines.append(say(lang, "no_plan"))
    else:
        lines.append(say(lang, "high" if mode == "focus" else "saver"))
    st["settling"] = False
    _save(conn, st)
    if mode == "focus" and "Terminal" not in keep and any(win.processes().get(p) in TERMINALS for p in win.windows()):
        lines.append(say(lang, "terminal"))
    if "Claude" in result[0]:
        lines.append(say(lang, "claude"))
    if mode == "standby":
        left = [n for n in _left_open(apps, win) if n not in keep]
        lines += [say(lang, "left", ", ".join(left))] if left else []
        win.display_off()
        lines.append(say(lang, "display"))
    else:
        lines.append(say(lang, "focus_end"))
    _audit(conn, f"power_{mode}", actor, closed=result[0], background=result[1], still_open=result[2], kept=keep)
    return say(lang, f"title_{mode}"), lines, None


def _wake(conn, actor: str, win: Windows, lang: str):
    st = load_state(conn)
    if not st.get("mode"):
        return say(lang, "title_ready"), [say(lang, "already")], None
    lines, opened, failed = [], [], []
    if st.get("plan") and win.plan(st["plan"]) != st["plan"]:
        lines.append(say(lang, "plan_lost"))
    procs = win.processes()
    for r in st.get("raised", []):
        if procs.get(r["pid"]) == r["exe"]:
            win.priority(r["pid"], r["was"])
    shown = win.windows()
    for c in st.get("closed", []):
        running = _pids(c, procs)
        if any(p in shown for p in running) or (running and not c["window"]):
            continue                                # opened meanwhile, or it never left the tray
        try:
            win.start(c["start"], c["args"])
            opened.append(c["name"])
        except OSError as e:
            log.warning("could not reopen %s: %s", c["name"], e)
            failed.append(c["name"])
    win.awake(False)
    conn.execute("DELETE FROM kv WHERE key = ?", (KV_KEY,))
    _audit(conn, "power_wake", actor, mode=st["mode"], reopened=opened, failed=failed)
    return say(lang, "title_ready"), [say(lang, "ready"), *([say(lang, "opened", ", ".join(opened))] if opened else []),
                                      *([say(lang, "failed", ", ".join(failed))] if failed else []), *lines], None


def _audit(conn, event: str, actor: str, **details) -> None:
    with transaction(conn):
        log_event(conn, event, "jarvis", {"actor": actor, **details})


def _starts(names: list[str], apps: list[dict], win: Windows) -> list[dict]:
    """What is needed to open these running applications again."""
    procs, shown, out = win.processes(), win.windows(), []
    for a in applications(apps, win):
        if a["name"] in names:
            pids = sorted(_pids(a, procs), key=lambda p: (p not in shown, p))
            out.append({"name": a["name"], "exe": a["exe"], "path": a.get("path"),
                        "start": next((p for p in map(win.start_path, pids) if p), ""),
                        "args": a.get("reopen_args", "")})
    return out


def _open_layout(conn, name: str, actor: str, win: Windows, apps: list[dict], wait_s: float, lang: str,
                 use: Optional[dict]) -> tuple[str, list[str], Optional[str]]:
    """Open what is missing, then focus on the layout. What is at work or in a call outside of it stays too."""
    from . import habits
    from .usage import summary
    known = habits.find_layout(conn, name)
    if known is None:
        return say(lang, "title"), [say(lang, "layout_unknown", name)], None
    programs, failed, waiting = habits.load(conn)["layouts"][known], [], []

    def open_now(p: dict) -> bool:
        return any(pid in win.windows() for pid in _pids(p, win.processes()))
    for p in programs:
        if not open_now(p):
            try:
                win.start(p["start"], p["args"])
                waiting.append(p)
            except OSError as e:
                log.warning("could not open %s: %s", p["name"], e)
                failed.append(p["name"])
    end = time.monotonic() + (OPEN_WAIT_S if wait_s >= 1 else wait_s)
    while (waiting := [p for p in waiting if not open_now(p)]) and time.monotonic() < end:
        time.sleep(0.25)
    failed += [p["name"] for p in waiting]
    use = use or summary(conn, apps, win)
    keep = {p["name"]: "layout" for p in programs if p["name"] not in failed}
    for a in use["applications"]:
        why = next((r for r in ("call", "working") if r in a["reasons"]), None)
        if why:
            keep.setdefault(a["name"], why)
    if not keep:
        return say(lang, "title"), [say(lang, "layout_failed", ", ".join(failed))], None
    title, lines, pid = _enter(conn, "focus", keep, actor, win, apps, wait_s, lang)
    return title, [say(lang, "layout_opened", known),
                   *([say(lang, "layout_failed", ", ".join(failed))] if failed else []), *lines], pid


def _learn(conn, action: str, programs: list[str], close: list[str], lang: str, actor: str, win: Windows,
           apps: list[dict]) -> tuple[str, list[str], Optional[str]]:
    """Rules in the owner's words. A program need not run for one; if a mode has just closed it, it opens again."""
    from . import habits
    st, lines = load_state(conn), []
    rules = habits.load(conn)["rules"]

    def real(name: str) -> str:
        known = {norm(n): n for n in [*rules, *(c["name"] for c in st.get("closed", []))]}
        app = _find(name, apps, win.processes())
        return known.get(norm(name)) or (app["name"] if app else name.strip())
    keep, drop = [real(n) for n in programs if n.strip()], [real(n) for n in close if n.strip()]
    if not keep and not drop:
        return say(lang, "title"), [say(lang, "which_rule")], None
    if action == "forget":
        had = [n for n in [*keep, *drop] if n in rules]
        habits.set_rules(conn, [], [], had)
        _audit(conn, "power_rule", actor, forgot=had)
        return say(lang, "title"), [say(lang, "forgot" if n in had else "no_rule", n) for n in [*keep, *drop]], None
    habits.set_rules(conn, keep, drop)
    _audit(conn, "power_rule", actor, keep=keep, close=drop)
    lines += [say(lang, "remember_keep", ", ".join(keep))] if keep else []
    lines += [say(lang, "remember_close", ", ".join(drop))] if drop else []
    back = [c for c in st.get("closed", []) if c["name"] in keep]
    for c in back:
        try:
            if not any(p in win.windows() for p in _pids(c, win.processes())):
                win.start(c["start"], c["args"])
                lines.append(say(lang, "sorry", c["name"]))
        except OSError as e:
            log.warning("could not reopen %s: %s", c["name"], e)
    if back:
        st["closed"] = [c for c in st["closed"] if c not in back]
        st["keep"] = sorted({*st["keep"], *(c["name"] for c in back)}) if st["mode"] == "focus" else []
        _save(conn, st)
    return say(lang, "title"), lines, None


def _choose(action: str, named: list[str], only: bool, drop: list[str], use: dict, rules: dict[str, str]
            ) -> dict[str, str]:
    """Which applications stay, with the reason. Focus: what the owner named, plus what they are working with unless
    they said "only". Standby: only what is at work or in a call. What the owner says now comes before their rules,
    their rules before what was observed; a rule does not interrupt a call or take away the window in front."""
    keep = {n: "named" for n in named}
    if not only:
        for a in use["applications"]:
            rule = rules.get(a["name"])
            why = [r for r in ("call", "audio", "working", "front", "used") if r in a["reasons"]
                   and (action == "focus" or r in ("call", "working"))
                   and (rule != "close" or r in ("call", "front"))] or (["learned"] if rule == "keep" else [])
            if why and a["name"] not in drop:
                keep.setdefault(a["name"], why[0])
    return {n: w for n, w in keep.items() if n not in drop}


def run(conn: sqlite3.Connection, action: str, programs: Optional[list[str]], lang: str, actor: str,
        received_at: Optional[str] = None, only: bool = False, close: Optional[list[str]] = None,
        layout: Optional[str] = None, win: Optional[Windows] = None, apps: Optional[list[dict]] = None, wait_s: Optional[float] = None,
        use: Optional[dict] = None) -> tuple[str, list[str], Optional[str]]:
    """Carry out one understood request. An unclear one changes nothing and asks.
    focus/standby: `programs` stay whatever happens (`only`: nothing else does), `close` go even if they are in use.
    close: `programs` are closed. remember: `programs` are never closed again, `close` always. `layout`: its name."""
    from . import habits
    from .usage import ENOUGH_MIN, summary
    win = win or _windows()
    apps = load_apps() if apps is None else apps
    wait_s = CLOSE_WAIT_S if wait_s is None else wait_s
    if habits.load(conn)["lang"] != lang:
        habits.save(conn, lang=lang)                 # Jarvis's own proposals come in the owner's language
    if action in ("offers_on", "offers_off"):
        habits.save(conn, offers=action == "offers_on")
        return say(lang, "title"), [say(lang, action)], None
    if action in ("save_layout", "open_layout", "delete_layout") and not (layout or "").strip():
        return say(lang, "title"), [say(lang, "layout_name")], None
    if action == "delete_layout":
        known = habits.find_layout(conn, layout)
        if known:
            habits.save(conn, layouts={k: v for k, v in habits.load(conn)["layouts"].items() if k != known})
        return say(lang, "title"), [say(lang, "layout_deleted" if known else "layout_unknown", known or layout)], None
    if action == "normal":
        return _wake(conn, actor, win, lang)
    if action == "status":
        st = load_state(conn)
        return say(lang, "title"), [say(lang, f"mode_{st.get('mode') or 'none'}", ", ".join(st.get("keep", []))),
                                    say(lang, "running", ", ".join(_running(apps, win)) or say(lang, "none")),
                                    say(lang, "ram_now", win.memory()[0], gb(win.memory()[1], lang))], None
    if action in ("remember", "forget"):
        return _learn(conn, action, programs or [], close or [], lang, actor, win, apps)
    if received_at and action != "save_layout" and datetime.now(timezone.utc) - datetime.fromisoformat(received_at) > LATE:
        return say(lang, "title"), [say(lang, "late")], None    # the owner may be back at the PC by now
    if action == "open_layout":
        return _open_layout(conn, layout, actor, win, apps, wait_s, lang, use)
    programs, close = ([n for n in names or [] if n.strip()] for names in (programs, close))
    found: dict[str, dict] = {}
    for name in [*programs, *close]:
        app = _find(name, apps, win.processes())
        if app is None or not _pids(app, win.processes()):
            return say(lang, "title"), [say(lang, "unknown", name)], None
        found[name] = app
    named, drop = ([found[n]["name"] for n in names] for names in (programs, close))
    if action == "close":
        if not named:
            return say(lang, "title"), [say(lang, "which_close")], None
        for app in found.values():
            if PROTECTED & set(app["exe"]):
                return say(lang, "title"), [say(lang, "protected", app["name"])], None
        st = load_state(conn)
        active = bool(st.get("mode"))
        result = _close(conn, st if active else {"closed": []}, list(found.values()), win, wait_s)
        if not active:
            conn.execute("DELETE FROM kv WHERE key = ?", (KV_KEY,))  # outside a mode nothing is reopened later
        _audit(conn, "power_close", actor, closed=result[0], background=result[1], still_open=result[2])
        return say(lang, "title"), [*(_report(lang, *result) or [say(lang, "background", ", ".join(named))]),
                                    *([say(lang, "claude")] if "Claude" in result[0] else [])], None
    use = use or summary(conn, apps, win)
    rules = habits.load(conn)["rules"]
    if action == "save_layout":
        chosen = [n for n in _choose("focus", named, only, drop, use, {}) if n != "Terminal"]
        if not chosen:
            return say(lang, "title"), [say(lang, "layout_empty")], None
        stored = habits.load(conn)["layouts"]
        key = next((k for k in stored if norm(k) == norm(layout)), layout.strip())
        habits.save(conn, layouts={**stored, key: _starts(chosen, apps, win)})
        return say(lang, "title"), [say(lang, "layout_saved", key, ", ".join(chosen))], None
    if action == "focus" and not named and use["observed_minutes"] < ENOUGH_MIN:
        return say(lang, "title"), [say(lang, "unsure", ", ".join(_running(apps, win)) or say(lang, "none"))], None
    keep = _choose(action, named, only, drop, use, rules)
    if action == "focus" and not keep:
        return say(lang, "title"), [say(lang, "which_focus")], None
    return _enter(conn, action, keep, actor, win, apps, wait_s, lang,
                  frozenset(n for n, r in rules.items() if r == "close"))
