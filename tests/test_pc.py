"""Jarvis and the power modes package (core/pc.py): an owner message through Telegram, the conversation and pcmodes;
Claude's interpretation is scripted and Windows replaced. The modes themselves are tested in pcmodes."""
from __future__ import annotations
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import chat, pc  # noqa: E402
from pcmodes import habits, power, usage  # noqa: E402
from test_chat import ChatBase  # noqa: E402

PROCS = {1: "chrome.exe", 3: "discord.exe", 4: "claude.exe", 5: "pythonw.exe", 7: "notepad.exe"}


class FakeWindows:
    def __init__(self):
        self.procs, self.shown, self.log, self.active = dict(PROCS), {1, 3, 4, 7}, [], power.HIGH

    def processes(self): return dict(self.procs)
    def windows(self): return {p: [p] for p in sorted(self.shown)}
    def path(self, pid): return f"c:\\program files\\windowsapps\\claude_1\\{self.procs[pid]}"
    start_path = path

    def close_window(self, pid):
        self.log.append(("close", self.procs.pop(pid)))
        self.shown.discard(pid)

    def ask_quit(self, pids, timeout_s=0): pass

    def plan(self, new=None):
        self.active = new or self.active
        return self.active

    def awake(self, on): return True
    def activity(self): return {}
    def in_call(self): return set()
    def playing(self): return set()
    def display_off(self): pass
    def priority(self, pid, new=None): return new or power.NORMAL
    def start(self, path, args=""): self.log.append(("start", path.rsplit("\\", 1)[-1]))
    def memory(self): return 50, 16.0


class ConversationTests(ChatBase):
    def setUp(self):
        super().setUp()
        self.win = FakeWindows()
        for p in (mock.patch.object(power, "_windows", lambda: self.win), mock.patch.object(power, "CLOSE_WAIT_S", 0.3),
                  mock.patch.object(pc, "_claude_busy", lambda: False)):
            p.start()
            self.addCleanup(p.stop)

    def test_an_ordinary_sentence_switches_the_mode_and_back(self):
        sent = self.say("Ben biraz yokum, bilgisayar boşuna yorulmasın", "power_mode", reply="", power_action="standby")
        self.assertIn("Discord", {a["name"] for a in sent["payload"]["records"]["computer"]["applications"]})
        self.assertIn("Kapattım: Chrome, Discord", self.texts()[-1])
        self.assertIn("power_standby", {e for row in self.conn.execute("SELECT * FROM audit_log") for e in tuple(row)})
        sent = self.say("Döndüm, her şeyi geri aç", "power_mode", reply="", power_action="normal")
        self.assertEqual(sent["payload"]["records"]["computer"]["mode"], "standby")
        self.assertIn("Hazırım", self.texts()[-1])
        self.assertEqual(self.win.log[-2:], [("start", "chrome.exe"), ("start", "discord.exe")])

    def test_an_unclear_message_is_asked_about_and_changes_nothing(self):
        self.say("Şunu bir ayarla", "power_mode", reply="", power_action="sleep")
        self.assertIn("çalıştığın programlara mı", self.texts()[-1])
        self.assertEqual((self.win.log, power.load_state(self.conn)), ([], {}))

    def test_a_rule_and_a_layout_in_plain_words(self):
        self.say("Discord'u bir daha kapatma", "power_mode", reply="", power_action="remember", programs=["Discord"])
        self.assertIn("hiçbir modda kapanmayacak", self.texts()[-1])
        self.say("bunu site işi diye kaydet", "power_mode", reply="", power_action="save_layout", layout="site işi",
                 programs=["Chrome"], only=True)
        c = self.say("aklında ne var?", "talk", reply="Şunlar var Patron.")["payload"]["records"]["computer"]
        self.assertEqual((c["never_close"], c["layouts"]), (["Discord"], {"site işi": ["Chrome"]}))

    def test_a_follow_up_is_shown_with_the_topic_of_the_exchange_not_the_selected_project(self):
        """Live 2026-12-20: "durum nedir peki?" right after the memory question was answered with the project."""
        self.say("jarvis ram ne durumda?", "power_mode", reply="", power_action="status")
        p = self.say("durum nedir peki?", "power_mode", reply="", power_action="status")["payload"]
        self.assertEqual([t.get("about") for t in p["conversation"][-2:]], ["computer", "computer"])
        self.assertNotIn("focus_project", p)
        self.say("demo ne durumda?", "project_progress", project="demo")
        p = self.say("teşekkürler", "talk", reply="Rica ederim Patron.")["payload"]
        self.assertEqual([t.get("about") for t in p["conversation"][-2:]], ["demo", "demo"])
        p = self.say("peki?", "talk", reply="Buyur Patron.")["payload"]
        self.assertEqual([t.get("about") for t in p["conversation"][-2:]], [None, None])

    def test_a_proposal_reaches_telegram_and_the_dialogue(self):
        pc.Watcher(self.win, lambda: 1.0, lambda: 0)(self.conn, mock.Mock(notifier=(n := mock.Mock())))
        habits.tell(self.conn, "Discord'u kapatayım mı?")
        self.assertEqual(n.send.call_args.args[2:], ("Jarvis · güç", ["Discord'u kapatayım mı?"]))
        self.assertIn("kapatayım mı?", chat.history(self.conn)[-1]["text"])

    def test_a_busy_claude_session_counts_as_work(self):
        with mock.patch.object(pc, "_claude_busy", lambda: True):
            s = usage.summary(self.conn, power.load_apps(), self.win)
        self.assertEqual(next(a["reasons"] for a in s["applications"] if a["name"] == "Claude"), ["working"])


del ChatBase

if __name__ == "__main__":
    unittest.main()
