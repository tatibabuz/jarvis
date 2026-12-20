"""What Jarvis remembers about the owner's programs (core/habits.py): rules, layouts, proposals, and the memory a mode
frees. Windows, time and the notifier are scripted; nothing on the PC changes."""
from __future__ import annotations
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core import habits  # noqa: E402
from core import power as pw  # noqa: E402
from core import usage as us  # noqa: E402
from test_power import PROCS, Base, ChatBase, FakeWindows  # noqa: E402

NOW = 1_800_000_000.0
APP = "C:\\apps\\"


class Notes:
    def __init__(self):
        self.sent = []

    def send(self, conn, key, title, lines):
        self.sent.append("\n".join(lines))


class HabitsBase(Base):
    def ask(self, action, programs=None, close=None, layout=None, use=None, lang="tr", only=False):
        facts = {"observed_minutes": 60, "applications": [{"name": n, "reasons": r} for n, r in (use or {}).items()]}
        r = pw.run(self.conn, action, programs, lang, "owner", only=only, close=close, layout=layout, win=self.win,
                   wait_s=0.3, use=facts)
        return "\n".join(r[1])


class RuleTests(HabitsBase):
    def test_a_program_to_keep_survives_both_modes(self):
        self.assertIn("hiçbir modda kapanmayacak", self.ask("remember", ["discord"]))
        out = self.ask("focus", use={"Chrome": ["front"], "Discord": []})
        self.assertIn("Discord (kapatma demiştin)", out)
        self.ask("normal")
        self.win.log.clear()
        self.ask("standby", use={"Discord": [], "Chrome": []})
        self.assertNotIn(("close", "discord.exe"), self.win.log)
        self.assertEqual(self.win.active, pw.SAVER)        # kept, but not at work: the saver plan is fine

    def test_a_program_to_close_goes_even_if_used_lately_but_not_in_a_call(self):
        self.ask("remember", close=["notepad"])
        self.ask("standby", use={"notepad": ["used", "working"]})
        self.assertIn(("close", "notepad.exe"), self.win.log)
        self.ask("remember", close=["discord"])
        self.assertIn("Discord (görüşme var)", self.ask("focus", use={"Discord": ["call", "used"]}))

    def test_what_the_owner_says_now_comes_before_the_rule(self):
        self.ask("remember", ["discord"])
        self.ask("focus", ["chrome"], only=True)
        self.assertIn(("close", "discord.exe"), self.win.log)

    def test_you_should_not_have_closed_that(self):
        self.ask("focus", use={"Chrome": ["front"], "Discord": []})
        out = self.ask("remember", ["Discord"])
        self.assertIn("şimdi yeniden açılıyor", out)
        self.assertIn(("start", APP + "discord.exe", ""), self.win.log)
        st = pw.load_state(self.conn)
        self.assertNotIn("Discord", [c["name"] for c in st["closed"]])
        self.assertIn("Discord", st["keep"])

    def test_a_rule_can_be_forgotten(self):
        self.ask("remember", ["discord"])
        self.assertIn("unuttum", self.ask("forget", ["Discord"]))
        self.assertIn("kural yoktu", self.ask("forget", ["Discord"]))
        self.assertEqual(habits.records(self.conn)["never_close"], [])
        self.assertIn("Hangi program", self.ask("remember"))


class LayoutTests(HabitsBase):
    def test_saved_by_use_and_opened_again_later(self):
        out = self.ask("save_layout", layout="site işi", use={"Chrome": ["used"], "notepad": ["front"], "Discord": [],
                                                              "Terminal": ["used"]})
        self.assertIn('"site işi" düzenini kaydettim: Chrome, notepad', out)
        self.win.procs = {3: "discord.exe", 5: "pythonw.exe", 11: "explorer.exe"}
        self.win.shown = {3}
        self.win.opens = True
        out = self.ask("open_layout", layout="Site", use={"Discord": []})
        self.assertIn('"site işi" düzenindeyiz', out)
        self.assertIn(("start", APP + "notepad.exe", ""), self.win.log)
        self.assertIn("Kapattım: Discord", out)
        self.assertEqual({self.win.procs[p] for p in self.win.shown}, {"chrome.exe", "notepad.exe"})

    def test_work_outside_the_layout_is_not_interrupted(self):
        self.ask("save_layout", ["chrome"], layout="yazı", only=True)
        out = self.ask("open_layout", layout="yazı", use={"Claude": ["working"], "Chrome": [], "Discord": ["used"]})
        self.assertIn("Chrome (bu düzende), Claude (arka planda çalışıyor)", out)
        self.assertIn(("close", "discord.exe"), self.win.log)

    def test_one_that_does_not_open_is_told(self):
        self.ask("save_layout", ["chrome", "notepad"], layout="yazı", only=True)
        self.win.procs.pop(7)
        self.win.shown.discard(7)
        self.assertIn("Açamadım: notepad", self.ask("open_layout", layout="yazı"))

    def test_unknown_ambiguous_empty_and_deleted(self):
        self.assertIn("düzen bilmiyorum", self.ask("open_layout", layout="site"))
        self.assertIn("adı ne olsun", self.ask("save_layout"))
        self.assertIn("göremedim", self.ask("save_layout", layout="boş"))
        self.ask("save_layout", ["chrome"], layout="site işi", only=True)
        self.ask("save_layout", ["notepad"], layout="site yazısı", only=True)
        self.assertIsNone(habits.find_layout(self.conn, "site"))
        self.ask("save_layout", ["notepad"], layout="Site İşi", only=True)          # the same name replaces it
        self.assertEqual(habits.records(self.conn)["layouts"], {"site işi": ["notepad"], "site yazısı": ["notepad"]})
        self.assertIn("sildim", self.ask("delete_layout", layout="site işi"))
        self.assertEqual(list(habits.load(self.conn)["layouts"]), ["site yazısı"])
        self.assertEqual(self.did("close"), [])


class ProposalTests(HabitsBase):
    def setUp(self):
        super().setUp()
        self.now, self.notes = NOW, Notes()
        self.propose = habits.Proposer(lambda: self.now)
        self.win.used_percent = 91
        self.win.mb = {3: 1200.0, 4: 900.0, 7: 20.0}
        self.win.shown.discard(1)
        self.win.front = 4
        self.history(120)

    def history(self, minutes):
        m = int(NOW // 60)
        self.conn.execute("INSERT OR REPLACE INTO kv(key, value) VALUES ('app_usage', ?)", (
            '{"minutes": %s, "apps": {"Claude": {"%d": [60, 0, 0]}, "Discord": {"%d": [60, 0, 0]}}}'
            % (list(range(m - minutes + 1, m + 1)), m, m - 100),))

    def look(self, seconds=0, front="Claude"):
        for _ in range(max(1, seconds // 30)):
            self.now += 30
            with mock.patch.object(us, "_claude_busy", lambda: False):
                self.propose(self.conn, self.notes, self.win, pw.load_apps(), front)
        return self.notes.sent

    def test_full_memory_proposes_only_big_idle_programs_once(self):
        self.assertEqual(self.look(120), [])                         # a short peak is not worth a message
        sent = self.look(240)
        self.assertEqual(len(sent), 1)
        self.assertIn("RAM'in %91'i dolu", sent[0])
        self.assertIn("Discord (yaklaşık 1,2 GB)", sent[0])
        self.assertEqual(self.did("close"), [])
        self.assertEqual(len(self.look(3600)), 1)
        from core import chat
        self.assertIn("Kapatayım mı?", chat.history(self.conn)[-1]["text"])   # so that "evet" has something to answer

    def test_no_proposal_when_it_is_not_wanted_or_not_sure(self):
        self.win.used_percent = 60
        self.assertEqual(self.look(600), [])
        self.win.used_percent = 91
        self.assertEqual(self.look(600, front=None), [])             # nobody at the PC
        self.ask("remember", ["discord"])
        self.assertEqual(self.look(600), [])
        self.ask("forget", ["discord"])
        self.history(20)
        self.assertEqual(self.look(600), [])
        self.history(120)
        self.assertIn("önermeyeceğim", self.ask("offers_off"))
        self.assertEqual(self.look(600), [])
        self.ask("offers_on", lang="en")
        self.assertIn("Shall I close them?", self.look(600)[0])

    def test_reopening_a_program_twice_leads_to_one_question(self):
        for i in range(3):
            self.ask("focus", use={"Claude": ["front"], "Discord": []})
            st = pw.load_state(self.conn)
            pw._save(self.conn, {**st, "since": f"{st['since']}{i}"})
            self.look(90, front="Discord")                           # several looks at one reopening count once
            self.assertEqual(len(self.notes.sent), 0 if i == 0 else 1)
            self.win.procs, self.win.shown = dict(PROCS), {3, 4, 7}
        self.assertIn("Discord programını ben kapattıktan sonra 2 kez yeniden açtın", self.notes.sent[0])
        self.assertEqual(habits.records(self.conn)["never_close"], [])

    def test_opening_a_program_after_coming_back_is_not_a_correction(self):
        self.ask("standby", use={"Discord": []})
        self.look(90, front="Discord")
        self.assertEqual(habits.load(self.conn)["reopened"], {})


class MemoryAndSoundTests(HabitsBase):
    def test_the_memory_that_became_free_is_told_only_when_it_matters(self):
        self.win.free = iter([10.0, 12.34])
        self.assertIn("Boş RAM 10,0 GB'tan 12,3 GB'a çıktı", self.ask("standby"))
        self.ask("normal")
        self.win.procs, self.win.shown = dict(PROCS), {1, 3, 4, 7}
        self.win.free = iter([10.0, 10.1])
        self.assertNotIn("Boş RAM", self.ask("standby"))
        self.assertIn("RAM'in %50'i dolu", self.ask("status"))

    def test_music_counts_and_a_notification_sound_does_not(self):
        now = [NOW]
        watch = us.Watcher(self.win, lambda: now[0], lambda: 0)
        self.win.activity = lambda: {p: (0, 0.0, 0.0, 0) for p in self.win.procs}
        watch(self.conn)

        def spend(samples, *pids):
            self.win.sound = set(pids)
            for _ in range(samples):
                now[0] += us.SAMPLE_S
                watch(self.conn)
        spend(1, 3, 1)
        spend(3, 1)
        watch.saved = 0
        spend(1)
        s = us.summary(self.conn, pw.load_apps(), self.win, now[0], lambda: False)
        self.assertEqual({a["name"] for a in s["applications"] if "audio" in a["reasons"]}, {"Chrome"})

    def test_history_written_before_sound_was_observed_is_readable(self):
        m = int(NOW // 60)
        self.conn.execute("INSERT INTO kv(key, value) VALUES ('app_usage', ?)",
                          ('{"minutes": [%d], "apps": {"Chrome": {"%d": [60, 60]}}}' % (m, m),))
        s = us.summary(self.conn, pw.load_apps(), self.win, NOW, lambda: False)
        self.assertIn("working", next(a for a in s["applications"] if a["name"] == "Chrome")["reasons"])
        watch = us.Watcher(self.win, lambda: NOW + 5, lambda: 0)
        watch(self.conn)
        watch.last = NOW
        watch(self.conn, SimpleNamespace(notifier=None))

    def test_the_real_audio_interface_answers(self):
        self.assertIsInstance(pw.Windows().playing(), set)


class ConversationTests(ChatBase):
    def test_a_rule_and_a_layout_in_plain_words(self):
        win = FakeWindows(PROCS, {1, 3, 4, 7}, tray={3, 4})
        with mock.patch.object(pw, "_windows", lambda: win), mock.patch.object(pw, "CLOSE_WAIT_S", 0.3), \
                mock.patch.object(us, "_claude_busy", lambda: False):
            self.say("Discord'u bir daha kapatma", "power_mode", reply="", power_action="remember", programs=["Discord"])
            self.assertIn("hiçbir modda kapanmayacak", self.texts()[-1])
            self.say("bunu site işi diye kaydet", "power_mode", reply="", power_action="save_layout", layout="site işi",
                     programs=["Chrome"], only=True)
            sent = self.say("aklında ne var?", "talk", reply="Şunlar var Patron.")
        c = sent["payload"]["records"]["computer"]
        self.assertEqual((c["never_close"], c["layouts"]), (["Discord"], {"site işi": ["Chrome"]}))


del Base, ChatBase                                  # not test cases of this module

if __name__ == "__main__":
    unittest.main()
