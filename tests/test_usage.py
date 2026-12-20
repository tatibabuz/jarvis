"""Which applications are in use (core/usage.py): several at once, some of them working under other windows.
Time, input and Windows are scripted; the last test reads the real PC without changing anything."""
from __future__ import annotations
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from unittest import mock  # noqa: E402

from core import power as pw  # noqa: E402
from core import usage as us  # noqa: E402
from core.db import connect  # noqa: E402
from test_power import FakeWindows  # noqa: E402

START = 1_800_000_000.0


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="jarvis-usage-"))
        self.conn = connect(self.tmp / "jarvis.db")
        self.win = FakeWindows({1: "chrome.exe", 3: "discord.exe", 4: "claude.exe", 7: "editor.exe", 8: "compiler.exe",
                                9: "windowsterminal.exe"}, {1, 3, 4, 7, 9})
        self.load = {}                               # pid -> (cpu seconds, bytes) added per second
        self.parents = {8: 7}
        self.total = {}
        self.win.activity = lambda: {p: (self.parents.get(p, 0), START - 99, *self.total.get(p, (0.0, 0)))
                                     for p in self.win.procs}
        self.now, self.idle = START, 0
        self.watch = us.Watcher(self.win, lambda: self.now, lambda: self.idle)
        p = mock.patch.object(pw, "_windows", lambda: self.win)
        p.start()
        self.addCleanup(p.stop)
        self.watch(self.conn)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def spend(self, minutes, front=None, idle=0):
        self.win.front, self.idle = front, idle
        for _ in range(int(minutes * 60 / us.SAMPLE_S)):
            self.now += us.SAMPLE_S
            for p, (cpu, io) in self.load.items():
                c, b = self.total.get(p, (0.0, 0))
                self.total[p] = (c + cpu * us.SAMPLE_S, b + io * us.SAMPLE_S)
            self.watch(self.conn)

    def reasons(self, claude=False):
        self.watch.saved = 0
        self.watch(self.conn)
        s = us.summary(self.conn, pw.load_apps(), self.win, self.now, lambda: claude)
        return {a["name"]: a["reasons"] for a in s["applications"] if a["reasons"]}

    def test_several_programs_used_in_turn_are_all_in_use(self):
        for front in (1, 7, 1, 9, 7):
            self.spend(2, front)
        self.assertEqual(self.reasons(), {"editor": ["front", "used"], "Chrome": ["used"], "Terminal": ["used"]})

    def test_a_glance_is_not_use(self):
        self.spend(10, 7)
        self.spend(0.5, 3)
        self.spend(2, 7)
        self.assertEqual(self.reasons(), {"editor": ["front", "used"]})

    def test_work_under_other_windows_counts_also_in_a_child_process(self):
        self.load = {8: (0.9, 0), 1: (0.01, 2_000_000), 3: (0.02, 1000)}
        self.spend(3, 4)
        r = self.reasons()
        self.assertEqual((r["editor"], r["Chrome"]), (["working"], ["working"]))
        self.assertNotIn("Discord", r)
        self.load = {}
        self.spend(6, 4)
        self.assertNotIn("editor", self.reasons())   # it finished

    def test_a_call_and_a_busy_claude_session_count(self):
        self.win.calls = {"discord.exe"}
        self.spend(2, 1)
        self.assertEqual(self.reasons(claude=True)["Discord"], ["call"])
        self.assertEqual(self.reasons(claude=True)["Claude"], ["working"])

    def test_asked_from_the_phone_later_it_still_means_the_work_that_was_left(self):
        self.spend(5, 7)
        self.spend(60, 7, idle=4000)
        self.assertIn("used", self.reasons()["editor"])

    def test_old_use_is_forgotten_and_a_sleeping_pc_adds_nothing(self):
        self.spend(5, 3)
        self.spend(40, 1)
        self.assertEqual(self.reasons(), {"Chrome": ["front", "used"]})
        self.now += 3 * 3600
        self.watch(self.conn)
        self.spend(1, 1)
        self.assertLess(us.load(self.conn)["apps"]["Chrome"][str(int(self.now // 60))][0], 61)
        self.assertNotIn("Discord", us.load(self.conn)["apps"])

    def test_history_survives_a_restart(self):
        self.spend(5, 7)
        self.reasons()
        self.watch = us.Watcher(self.win, lambda: self.now, lambda: self.idle)
        self.assertIn("used", self.reasons()["editor"])

    @unittest.skipUnless(os.name == "nt", "Windows only")
    def test_the_real_signals_are_readable(self):
        real = pw.Windows()
        mine = real.activity()[os.getpid()]
        self.assertEqual(mine[0], os.getppid())
        self.assertGreater(mine[2], 0)
        self.assertIsInstance(real.in_call(), set)


if __name__ == "__main__":
    unittest.main()
