"""Remote access (core/reach.py): what the owner asks for on Telegram is opened, checked and told as it is. Windows and
Claude's Remote Control are replaced."""
from __future__ import annotations
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).resolve().parent.parent), str(Path(__file__).resolve().parent)]

from core import reach  # noqa: E402
from test_chat import ChatBase  # noqa: E402


class FakeWindows:
    def __init__(self):
        self.on, self.app, self.procs, self.started, self.is_locked = False, False, {"teamviewer_service.exe": [1]}, [], False
        self.broken = self.offline = False

    def screen(self): return self.on
    def wake_screen(self): self.on = not self.broken
    def locked(self): return self.is_locked
    def programs(self): return self.procs
    def app_open(self): return self.app
    def online(self, pids): return 2 in pids and not self.offline

    def start(self, target):
        self.started.append(target)
        if self.broken:
            return
        if "TeamViewer" in target:
            self.procs["teamviewer.exe"] = [2]
        else:
            self.app = True


class FakeServer:
    def __init__(self, pid, ended): self.pid, self.ended = pid, ended
    def poll(self): return self.ended


class ReachTests(ChatBase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.win, self.said, self.servers, self.stopped = FakeWindows(), "https://claude.ai/code?environment=env_1", [], []
        self.alive = set()

        def start(folder, name, out):
            out.write_text(self.said, encoding="utf-8")
            pid = 100 + len(self.servers)
            self.servers.append(name)
            up = "claude.ai/code" in self.said
            self.alive |= {pid} if up else set()
            return FakeServer(pid, None if up else 1)

        def stop(pid):
            self.stopped.append(pid)
            self.alive.discard(pid)
        for name, new in (("Windows", lambda: self.win), ("WAIT_S", 0.1), ("LOGS_DIR", Path(tmp.name)), ("_start_chats", start),
                          ("_stop", stop), ("owner_alive", lambda pid, at: pid in self.alive)):
            p = mock.patch.object(reach, name, new)
            p.start()
            self.addCleanup(p.stop)

    def ask(self, *access, **kw):
        return self.say("aç", "remote_access", reply="Hepsini açtım!", access=list(access), **kw)

    def test_the_sentence_of_the_day_it_was_needed(self):
        self.ask("teamviewer", "screen")
        told = self.texts()[-1]
        self.assertLess(told.index("Ekran açık."), told.index("TeamViewer açık ve bağlantıya hazır."))
        self.assertNotIn("Hepsini açtım", told)                    # only what the code saw

    def test_nothing_is_started_twice(self):
        self.ask("claude", "teamviewer")
        self.ask("claude", "teamviewer")
        self.assertEqual(len(self.win.started), 2)

    def test_what_did_not_open_is_told(self):
        self.win.broken = True
        with mock.patch.object(reach, "_until", lambda ready, wait_s=None: ready()):
            self.ask("screen", "claude", "teamviewer")
        for part in ("göremedim", "Claude'u açmayı denedim", "TeamViewer'ı açmayı denedim"):
            self.assertIn(part, self.texts()[-1].replace("&#x27;", "'"))

    def test_offline_and_locked(self):
        self.win.offline = self.win.is_locked = True
        self.ask("teamviewer")
        self.assertIn("internete bağlandığını göremedim", self.texts()[-1])
        self.assertIn("kilit ekranında", self.texts()[-1])

    def test_a_failing_step_does_not_stop_the_others(self):
        with mock.patch.object(self.win, "app_open", side_effect=OSError("x")):
            self.ask("claude", "teamviewer")
        self.assertIn("bağlantıya hazır", self.texts()[-1])

    def test_chats_from_the_phone(self):
        self.ask("chats", folders=["shopflow"])
        self.assertEqual(self.servers, ["ShopFlow"])
        self.assertIn("yeni sohbet açabilirsin: ShopFlow", self.texts()[-1])
        self.ask("chats")                                          # all: the running one is kept
        self.assertEqual(self.servers, ["ShopFlow", "Jarvis", "Game"])
        self.assertEqual(len(reach.records(self.conn)["chat_access_running_for"]), 3)
        self.ask("chats_off")
        self.assertEqual(len(self.stopped), 3)
        self.assertEqual(reach.records(self.conn)["chat_access_running_for"], [])

    def test_what_only_the_owner_can_do(self):
        for said, told in (("Enable Remote Control? (y/n)", "senin onayını istiyor"),
                           ("Error: Workspace not trusted.", "güven onayı"), ("You must be logged in", "oturum kapanmış"),
                           ("boom", "erişim açılmadı")):
            self.said = said
            self.ask("chats", folders=["Jarvis"])
            self.assertIn(told, self.texts()[-1])
            self.assertEqual(reach.records(self.conn)["chat_access_running_for"], [])

    def test_a_late_message_opens_nothing(self):
        late = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        _, lines, _ = reach.run(self.conn, ["teamviewer"], None, "tr", "x", late)
        self.assertIn("geç gördüm", lines[0])
        self.assertEqual(self.win.started, [])

    def test_unknown_actions_open_nothing(self):
        self.say("aç", "remote_access", reply="", access=["shutdown"])
        self.assertIn("Neyi açayım", self.texts()[-1])
        self.assertEqual(self.win.started, [])


if __name__ == "__main__":
    unittest.main()
