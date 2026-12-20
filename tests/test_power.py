"""Power modes (core/power.py): no command words, polite closing, protection, restore after a restart.

Most tests use a scripted Windows; LiveWindowsTests closes real, disposable windows of its own uniquely named
program. No test changes the power plan, turns the display off or touches the owner's programs.
"""
from __future__ import annotations
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import power as pw  # noqa: E402
from core.db import connect  # noqa: E402
from test_chat import ChatBase  # noqa: E402

BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"


class FakeWindows:
    """procs: pid -> exe; shown: pids with a window. `stubborn` keeps its window; `tray` survives without one."""
    def __init__(self, procs, shown, stubborn=(), tray=(), quits=True):
        self.procs, self.shown = dict(procs), set(shown)
        self.stubborn, self.tray, self.quits = set(stubborn), set(tray), quits
        self.active, self.log, self.can_stay_awake, self.front = BALANCED, [], True, None
        self.calls, self.sound, self.opens = set(), set(), False
        self.used_percent, self.free, self.mb = 50, iter(()), {}
        self.prio = {2: 0x40}                        # a background tab the browser itself set to idle
        self.paths = {4: "c:\\program files\\windowsapps\\claude_1\\claude.exe",
                      10: "c:\\users\\x\\claude-code\\claude.exe"}

    def processes(self): return dict(self.procs)
    def windows(self): return {p: [p] for p in sorted(self.shown, key=lambda p: (p != self.front, p))}
    def path(self, pid):
        return self.paths.get(pid) or f"C:\\apps\\{self.procs[pid]}"

    start_path = path

    def close_window(self, hwnd):
        self.log.append(("close", self.procs[hwnd]))
        if hwnd not in self.stubborn:
            self.shown.discard(hwnd)
            if hwnd not in self.tray:
                self.procs = {p: e for p, e in self.procs.items() if e != self.procs.get(hwnd) or p == 10}
        return True

    def ask_quit(self, pids, timeout_s=0):
        self.log.append(("quit", sorted(pids)))
        if self.quits:
            for p in pids:
                self.procs.pop(p, None)

    def plan(self, new=None):
        self.active = new or self.active
        return self.active

    def awake(self, on):
        self.log.append(("awake", on))
        return self.can_stay_awake

    def activity(self):
        return {p: (0, 0.0, 0.0, 0) for p in self.procs}

    def in_call(self): return set(self.calls)

    def display_off(self): self.log.append(("display_off",))

    def priority(self, pid, new=None):
        if new:
            self.log.append(("priority", pid, new))
            self.prio[pid] = new
        return self.prio.get(pid, pw.NORMAL)

    def start(self, path, args=""):
        self.log.append(("start", path, args))
        if self.opens:
            pid = max(self.procs) + 1
            self.procs[pid] = Path(path).name
            self.shown.add(pid)

    def memory(self): return self.used_percent, next(self.free, 16.0)
    def memory_of(self, pids): return sum(self.mb.get(p, 0.0) for p in pids)
    def playing(self): return set(self.sound)


PROCS = {1: "chrome.exe", 2: "chrome.exe", 3: "discord.exe", 4: "claude.exe", 5: "pythonw.exe", 11: "explorer.exe",
         6: "docker desktop.exe", 7: "notepad.exe",
         10: "claude.exe"}                                # 10: Claude Code, which Jarvis itself uses


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-power-"))
        self.conn = connect(self.tmp / "jarvis.db")
        self.win = FakeWindows(PROCS, {1, 3, 4, 7}, tray={3, 4})
        p = mock.patch.object(pw, "_windows", lambda: self.win)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def do(self, action, program=None, lang="tr", received_at=None, use=None, only=True, close=None):
        """`use`: name -> reasons, as core/usage.summary would report; without it only named programs are in use."""
        names = [program] if isinstance(program, str) and program.strip() else program or None
        facts = {"observed_minutes": 60, "applications": [{"name": n, "reasons": r} for n, r in (use or {}).items()]}
        r = pw.run(self.conn, action, names, lang, "owner", received_at, only=only and use is None, close=close,
                   win=self.win, wait_s=0.3, use=facts)
        return "\n".join([r[0], *r[1]])

    def did(self, kind):
        return [e for e in self.win.log if e[0] == kind]


class ReplyTests(unittest.TestCase):
    def test_every_reply_exists_in_both_languages(self):
        for key, (tr, en) in pw._T.items():
            self.assertTrue(tr and en and tr != en, key)
            self.assertEqual(tr.count("{0}"), en.count("{0}"), key)


class ModeTests(Base):
    def test_watch_closes_the_list_and_nothing_else(self):
        out = self.do("standby")
        self.assertEqual({e[1] for e in self.did("close")}, {"chrome.exe", "discord.exe"})
        self.assertEqual(set(self.win.procs.values()), {"claude.exe", "pythonw.exe", "explorer.exe", "docker desktop.exe",
                                                        "notepad.exe"})
        self.assertIn("Kapattım: Chrome, Discord", out)
        self.assertIn("Dokunmadıklarım: Claude, Docker, notepad", out)
        self.assertEqual(self.win.active, pw.SAVER)
        self.assertLess(self.win.log.index(("awake", True)), self.win.log.index(("display_off",)))

    def test_wake_restores_everything_even_after_a_restart(self):
        self.do("standby")
        self.conn.close()
        self.conn = connect(self.tmp / "jarvis.db")
        self.win.log.clear()
        pw.keep_awake(self.conn, self.win)
        self.assertEqual(self.did("awake"), [("awake", True)])
        out = self.do("normal")
        self.assertEqual(self.win.active, BALANCED)
        self.assertEqual(self.did("start"), [("start", "C:\\apps\\chrome.exe", "--restore-last-session"),
                                             ("start", "C:\\apps\\discord.exe", "")])
        self.assertIn("Hazırım", out)
        self.assertEqual(self.win.log[-1], ("awake", False))
        self.assertIn("Zaten normal", self.do("normal"))

    def test_english_requests_get_english_replies(self):
        out = self.do("standby", lang="en")
        self.assertIn("Closed: Chrome, Discord", out)
        self.assertIn("Left open: Claude, Docker, notepad", out)
        self.assertIn("Standby mode.", self.do("status", lang="en"))
        out += self.do("normal", lang="en") + self.do("close", "pythonw", "en") + self.do("focus", "nothing", "en")
        self.assertIn("Reopened: Chrome, Discord", out)
        self.assertNotRegex(out, "[çğıöşüÇĞİÖŞÜ]")

    def test_a_message_read_late_closes_nothing_but_still_wakes(self):
        late = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        self.assertIn("Hâlâ istiyor musun", self.do("standby", received_at=late))
        self.assertEqual((self.did("close"), pw.load_state(self.conn)), ([], {}))
        self.do("standby")
        self.assertIn("Hazırım", self.do("normal", received_at=late))

    def test_the_main_thread_lets_the_pc_sleep_again_after_the_mode(self):
        self.do("standby")
        pw.keep_awake(self.conn, self.win)
        self.do("normal")
        self.win.log.clear()
        pw.keep_awake(self.conn, self.win)
        pw.keep_awake(self.conn, self.win)
        self.assertEqual(self.win.log, [("awake", False)])

    def test_windowless_browser_processes_are_left_alone(self):
        self.win.procs[8] = "msedge.exe"
        self.do("standby")
        self.do("normal")
        self.assertIn(8, self.win.procs)
        self.assertNotIn("msedge", json.dumps(self.did("start")))

    def test_a_program_of_several_executables_reopens_with_its_main_one(self):
        self.win.procs.update({8: "helper.exe", 9: "main.exe"})
        self.win.shown.add(8)
        apps = [{"name": "Suite", "exe": ["main.exe", "helper.exe"], "policy": "close"}]
        self.win.stubborn = set()
        pw.run(self.conn, "standby", None, "tr", "owner", only=True, win=self.win, apps=apps, wait_s=0.3)
        self.assertEqual(pw.load_state(self.conn)["closed"][0]["start"], "C:\\apps\\main.exe")

    def test_a_program_from_the_tray_goes_back_to_the_tray(self):
        self.win.shown.discard(3)
        self.do("standby")
        self.do("normal")
        self.assertIn(("start", "C:\\apps\\discord.exe", "--start-minimized"), self.win.log)

    def test_one_that_never_left_the_tray_is_not_started_again(self):
        self.win.shown.discard(3)
        self.win.quits = False
        self.do("standby")
        self.assertNotIn("Discord", self.do("normal"))

    def test_an_unsaved_document_stays_open_and_is_reported(self):
        self.win.stubborn = {1}
        out = self.do("standby")
        self.assertIn("Kapanmadı: Chrome", out)
        self.assertIn(1, self.win.procs)
        self.do("normal")
        self.assertNotIn("chrome", json.dumps(self.did("start")))

    def test_a_tray_program_that_refuses_is_only_reported(self):
        self.win.quits = False
        self.assertIn("Arka planda çalışmaya devam ediyor: Discord", self.do("standby"))
        self.assertIn(3, self.win.procs)

    def test_no_plan_change_when_sleep_cannot_be_prevented(self):
        self.win.can_stay_awake = False
        self.assertIn("uyumasını engelleyemedim", self.do("standby"))
        self.assertEqual(self.win.active, BALANCED)

    def test_focus_closes_every_other_application_the_claude_app_included(self):
        out = self.do("focus", "chrome")
        self.assertEqual({e[1] for e in self.did("close")}, {"discord.exe", "claude.exe", "notepad.exe"})
        self.assertIn("Açık bıraktım: Chrome (sen istedin)", out)
        self.assertIn("telefondan bağlanamazsın", out)
        self.assertIn(10, self.win.procs)                 # Claude Code: Jarvis still understands the owner
        self.assertIn(5, self.win.procs)
        self.assertIn(("priority", 6, pw.BELOW), self.win.log)  # Docker has no window: it stays, with less priority
        self.assertEqual(self.win.active, pw.HIGH)
        self.assertEqual(self.did("display_off"), [])
        self.do("normal")
        self.assertEqual({Path(e[1]).name for e in self.did("start")}, {"discord.exe", "claude.exe", "notepad.exe"})

    def test_the_claude_app_is_closed_like_any_other_when_asked_and_kept_in_standby(self):
        self.do("standby")
        self.assertIn(4, self.win.shown)
        self.assertIn("Kapattım: Claude", self.do("close", "claude"))
        self.assertIn(10, self.win.procs)

    def test_focus_keeps_all_programs_in_use_and_says_why(self):
        out = self.do("focus", use={"Chrome": ["front", "used"], "Claude": ["working"], "Discord": ["call"],
                                    "notepad": [], "Docker": []})
        self.assertEqual(self.did("close"), [("close", "notepad.exe")])
        self.assertIn("Chrome (önünde açık), Claude (arka planda çalışıyor), Discord (görüşme var)", out)
        self.assertIn("Odak modu (Chrome, Claude, Discord)", self.do("status"))
        self.assertIn(("priority", 4, pw.ABOVE), self.win.log)

    def test_the_owners_words_come_before_the_evidence(self):
        use = {"Chrome": ["used"], "Claude": ["working"], "Discord": ["used"]}
        self.do("focus", "notepad", use=use, close=["discord"])
        self.assertEqual(self.did("close"), [("close", "discord.exe")])
        self.do("focus", "chrome")                        # "only Chrome": also what is at work goes
        self.assertEqual({e[1] for e in self.did("close")}, {"discord.exe", "claude.exe", "notepad.exe"})

    def test_standby_lets_work_and_calls_finish_at_full_speed(self):
        out = self.do("standby", use={"Chrome": ["working"], "Discord": ["used"]})
        self.assertEqual(self.did("close"), [("close", "discord.exe")])
        self.assertIn("Chrome (arka planda çalışıyor)", out)
        self.assertIn("güç planını düşürmedim", out)
        self.assertEqual(self.win.active, BALANCED)

    def test_without_enough_observation_it_asks_instead_of_judging(self):
        r = pw.run(self.conn, "focus", None, "tr", "owner", win=self.win, wait_s=0.3,
                   use={"observed_minutes": 1, "applications": [{"name": "Chrome", "reasons": ["front"]}]})
        self.assertIn("Hangileriyle çalışıyorsun", r[1][0])
        self.assertEqual((self.did("close"), pw.load_state(self.conn)), ([], {}))

    def test_turning_to_a_program_pushed_back_gives_it_its_priority_again(self):
        self.do("focus", "chrome")
        self.assertEqual(self.win.prio[6], pw.BELOW)
        pw.follow(self.conn, "Docker", self.win, pw.load_apps())
        self.assertEqual(self.win.prio[6], pw.NORMAL)
        self.assertNotIn(6, [r["pid"] for r in pw.load_state(self.conn)["raised"]])

    def test_focus_leaves_a_terminal_open_and_says_so(self):
        self.win.procs[13] = "windowsterminal.exe"
        self.win.shown.add(13)
        self.assertIn("Terminal penceresini açık", self.do("focus", "chrome"))
        self.assertIn(13, self.win.shown)

    def test_priorities_a_browser_set_itself_are_not_touched(self):
        self.do("focus", "chrome")
        self.do("normal")
        self.assertEqual([e for e in self.did("priority") if e[1] == 2], [])
        self.assertEqual(self.win.prio[1], pw.NORMAL)

    def test_switching_modes_keeps_the_original_plan(self):
        self.do("focus", "chrome")
        self.do("standby")
        self.do("normal")
        self.assertEqual(self.win.active, BALANCED)
        self.assertEqual(len(self.did("start")), 4)

    def test_priority_is_dropped_when_focus_ends(self):
        self.do("focus", "Notepad")
        self.do("normal")
        self.assertEqual([e for e in self.did("priority") if e[1] == 7], [("priority", 7, pw.ABOVE), ("priority", 7, pw.NORMAL)])

    def test_focus_on_an_unknown_program_changes_nothing(self):
        self.assertIn("bulamadım", self.do("focus", "photoshop"))
        self.assertIn("Hangi programlarla", self.do("focus"))
        self.assertIn("Hangi programı", self.do("close", " "))
        self.assertEqual((self.win.log, pw.load_state(self.conn)), ([], {}))

    def test_protected_programs_cannot_be_closed(self):
        for name in ("pythonw.exe", "explorer"):
            self.assertIn("korunuyor", self.do("close", name))
        cfg = self.tmp / "power.json"
        cfg.write_text(json.dumps({"apps": [{"name": "X", "exe": ["PythonW.exe"], "policy": "close"}]}), encoding="utf-8")
        self.assertEqual(pw.load_apps(cfg), [])
        self.assertEqual(self.did("close"), [])

    def test_close_one_program_outside_a_mode_is_not_remembered(self):
        self.assertIn("Kapattım: notepad", self.do("close", "notepad"))
        self.assertEqual(pw.load_state(self.conn), {})

    def test_the_shipped_configuration_is_valid(self):
        for a in pw.load_apps():
            self.assertIn(a["policy"], ("close", "focus"))
            self.assertEqual(a["exe"], [e.lower() for e in a["exe"]])


class ConversationTests(ChatBase):
    """An owner message through Telegram, the conversation and the code; Claude's interpretation is scripted."""
    def setUp(self):
        super().setUp()
        self.win = FakeWindows(PROCS, {1, 3, 4, 7}, tray={3, 4})
        for p in (mock.patch.object(pw, "_windows", lambda: self.win), mock.patch.object(pw, "CLOSE_WAIT_S", 0.3),
                  mock.patch("core.usage._claude_busy", lambda: False)):
            p.start()
            self.addCleanup(p.stop)

    def test_an_ordinary_sentence_switches_the_mode_and_back(self):
        sent = self.say("Ben biraz yokum, bilgisayar boşuna yorulmasın", "power_mode", reply="", power_action="standby")
        self.assertEqual({a["name"] for a in sent["payload"]["records"]["computer"]["applications"]},
                         {"Chrome", "Claude", "Discord", "Docker", "notepad"})
        self.assertIn("Kapattım: Chrome, Discord", self.texts()[-1])
        sent = self.say("Döndüm, her şeyi geri aç", "power_mode", reply="", power_action="normal")
        self.assertEqual(sent["payload"]["records"]["computer"]["mode"], "standby")
        self.assertIn("Hazırım", self.texts()[-1])

    def test_an_unclear_message_is_asked_about_and_changes_nothing(self):
        self.say("Çıkıyorum ben", "talk", reply="Görüşürüz Patron. Bilgisayarı sakin moda alayım mı?")
        self.assertIn("sakin moda alayım mı", self.texts()[-1])
        self.say("Şunu bir ayarla", "power_mode", reply="", power_action="sleep")
        self.assertIn("çalıştığın programlara mı", self.texts()[-1])
        self.assertEqual((self.win.log, pw.load_state(self.conn)), ([], {}))

    def test_former_command_words_are_ordinary_messages(self):
        self.say("uyan", "talk", reply="Buradayım Patron.")
        self.assertIn("Buradayım", self.texts()[-1])
        self.msg("/nobet")
        self.assertIn("Bilinmeyen komut", self.texts()[-1])
        self.assertEqual(self.win.log, [])


WINDOW = """
import sys, tkinter as tk
mode = sys.argv[1]
r = tk.Tk(); r.title('Jarvis test ' + mode); r.geometry('220x60+40+40')
r.protocol('WM_DELETE_WINDOW', {'plain': r.destroy, 'stubborn': lambda: None, 'tray': r.withdraw, 'deaf': r.withdraw}[mode])
if mode == 'tray': r.protocol('WM_SAVE_YOURSELF', r.destroy)   # Tk's name for WM_QUERYENDSESSION
r.after(60000, r.destroy); r.mainloop()
"""


@unittest.skipUnless(os.name == "nt", "Windows only")
class LiveWindowsTests(Base):
    EXE = "jarvispowerfixture.exe"

    def setUp(self):
        super().setUp()
        base = Path(sys.base_prefix)
        for f in [base / "python.exe", *base.glob("python3*.dll"), *base.glob("vcruntime*.dll")]:
            shutil.copy(f, self.tmp / (self.EXE if f.name == "python.exe" else f.name))
        (self.tmp / "w.py").write_text(WINDOW, encoding="utf-8")
        self.real, self.children = pw.Windows(), []

    def tearDown(self):
        for p in self.children:                      # only this test's own children
            if p.poll() is None:
                p.kill()
            p.wait(10)
        super().tearDown()

    def open(self, mode):
        env = {**os.environ, "PYTHONHOME": sys.base_prefix}
        p = subprocess.Popen([str(self.tmp / self.EXE), str(self.tmp / "w.py"), mode], env=env,
                             creationflags=pw.NO_WINDOW)
        self.children.append(p)
        end = time.monotonic() + 15
        while p.pid not in self.real.windows():
            self.assertLess(time.monotonic(), end, "fixture window did not open")
            time.sleep(0.1)
        return p

    def close(self, **app):
        st = {"closed": []}
        return pw._close(self.conn, st, [{"name": "F", "exe": [self.EXE], "policy": "close", **app}], self.real, 3), st

    def test_a_plain_window_closes_and_its_path_is_recorded(self):
        p = self.open("plain")
        result, st = self.close()
        self.assertEqual(result, (["F"], [], []))
        self.assertEqual(p.wait(5), 0)
        self.assertEqual(Path(st["closed"][0]["start"]).name, self.EXE)

    def test_a_window_that_refuses_is_not_killed(self):
        p = self.open("stubborn")
        result, st = self.close(tray=True)
        self.assertEqual((result, st["closed"]), (([], [], ["F"]), []))
        self.assertIsNone(p.poll())

    def test_a_tray_program_is_asked_to_quit(self):
        p = self.open("tray")
        self.assertEqual(self.close(tray=True)[0], (["F"], [], []))
        self.assertEqual(p.wait(5), 0)

    def test_a_tray_program_that_ignores_the_request_is_not_killed(self):
        p = self.open("deaf")
        self.assertEqual(self.close(tray=True)[0], ([], ["F"], []))
        self.assertIsNone(p.poll())

    def test_reading_the_plan_and_priorities(self):
        self.assertRegex(self.real.plan(), r"^[0-9a-f-]{36}$")
        self.assertTrue(self.real.priority(self.open("plain").pid, pw.ABOVE))
        self.assertTrue(self.real.awake(True) and self.real.awake(False))


if __name__ == "__main__":
    unittest.main()
