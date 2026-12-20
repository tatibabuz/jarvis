"""What Jarvis remembers about the owner's programs (owner requirement 2026-12-20), in Jarvis's own database:

  rules     "never close Discord", "always close Epic": the owner's words, used by both power modes
  layouts   a named set of programs ("site işi"): opened together, everything else not at work closes
  offers    what Jarvis proposes by itself, at most now and then: closing idle programs when memory is nearly full, and
            a rule after the owner twice reopened something focus had closed

Jarvis only proposes here. Nothing closes and no rule appears without the owner saying so in the conversation; the
proposal is written into the dialogue, so a plain "evet" answers it.
"""
from __future__ import annotations
import json
import sqlite3
import time
from typing import Any, Optional

KV_KEY = "power_habits"
MEMORY_FULL = 85                  # per cent in use, for FULL_S, before anything is proposed
FULL_S, OFFER_EVERY_S = 180, 6 * 3600
IDLE_MIN, WORTH_MB = 60, 300      # only programs unused this long and at least this big are worth a message
REOPENED = 2


def load(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (KV_KEY,)).fetchone()
    return {"rules": {}, "layouts": {}, "reopened": {}, "seen": None, "offered_at": 0, "offers": True, "lang": "tr",
            **(json.loads(row["value"]) if row else {})}


def save(conn: sqlite3.Connection, **changed: Any) -> None:
    from .db import transaction
    with transaction(conn):                          # the conversation and the usage lane both write here
        d = {**load(conn), **changed}
        conn.execute("INSERT INTO kv(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (KV_KEY, json.dumps(d, ensure_ascii=False)))


def records(conn: sqlite3.Connection) -> dict:
    d = load(conn)
    return {"never_close": sorted(n for n, r in d["rules"].items() if r == "keep"),
            "always_close": sorted(n for n, r in d["rules"].items() if r == "close"),
            "layouts": {k: [p["name"] for p in v] for k, v in d["layouts"].items()},
            "jarvis_may_propose_closing": d["offers"]}


def set_rules(conn: sqlite3.Connection, keep: list[str], close: list[str], forget: list[str] = ()) -> None:
    d = load(conn)
    rules = {n: r for n, r in d["rules"].items() if n not in forget}
    rules.update({n: "keep" for n in keep} | {n: "close" for n in close})
    save(conn, rules=rules, reopened={n: c for n, c in d["reopened"].items() if n not in rules})


def find_layout(conn: sqlite3.Connection, name: str) -> Optional[str]:
    """The stored layout the owner means: the same name, or one that contains it, if only one does."""
    from .power import norm
    names, want = list(load(conn)["layouts"]), norm(name)
    same = [n for n in names if norm(n) == want]
    near = same or [n for n in names if want and (want in norm(n) or norm(n) in want)]
    return near[0] if len(near) == 1 else None


class Proposer:
    """Part of the `usage` lane: looks at every sample, writes to the owner rarely."""

    def __init__(self, clock=time.time):
        self.clock, self.full_since, self.checked = clock, None, 0.0

    def __call__(self, conn: sqlite3.Connection, notifier: Any, win: Any, apps: list[dict], front: Optional[str]
                 ) -> None:
        from . import power
        st = power.load_state(conn)
        if front and st.get("mode") == "focus" and not st.get("settling"):   # after standby it is just coming back
            self._reopened(conn, notifier, st, front)
        if st.get("mode") or front is None or win.memory()[0] < MEMORY_FULL:    # front None: nobody is at the PC
            self.full_since = None
            return
        now = self.clock()
        self.full_since = self.full_since or now
        if now - self.full_since >= FULL_S and now - self.checked >= 60:
            self.checked = now
            self._memory(conn, notifier, win, apps, now)

    def _reopened(self, conn, notifier, st: dict, front: str) -> None:
        if front not in [c["name"] for c in st["closed"]]:
            return
        d, seen = load(conn), f"{st['since']}:{front}"
        if d["seen"] == seen or front in d["rules"]:
            return
        times = d["reopened"].get(front, 0) + 1
        save(conn, seen=seen, reopened={**d["reopened"], front: times})
        if times == REOPENED:
            self._tell(conn, notifier, f"habit:{seen}", d["lang"], "offer_rule", front, times)

    def _memory(self, conn, notifier, win, apps: list[dict], now: float) -> None:
        from . import power
        from .usage import summary
        d = load(conn)
        if not d["offers"] or now - d["offered_at"] < OFFER_EVERY_S:
            return
        use = summary(conn, apps, win, now)
        if use["observed_minutes"] < IDLE_MIN:
            return
        procs, idle = win.processes(), {}
        running = {a["name"]: a for a in power.applications(apps, win)}
        for a in use["applications"]:
            ago = a["last_used_minutes_ago"]
            if a["name"] in running and not a["reasons"] and d["rules"].get(a["name"]) != "keep" \
                    and (ago is None or ago >= IDLE_MIN):
                mb = win.memory_of(power._pids(running[a["name"]], procs))
                if mb >= WORTH_MB:
                    idle[a["name"]] = mb
        if not idle:
            return
        save(conn, offered_at=now)
        names = ", ".join(sorted(idle, key=idle.get, reverse=True))
        self._tell(conn, notifier, f"memory:{int(now)}", d["lang"], "offer_close", win.memory()[0], names,
                   power.gb(sum(idle.values()) / 1024, d["lang"]))

    @staticmethod
    def _tell(conn, notifier, key: str, lang: str, text: str, *args) -> None:
        from . import chat, power
        line = power.say(lang, text, *args)
        chat.remember(conn, "jarvis", line, "power_offer")
        if notifier is not None:
            notifier.send(conn, f"power:{key}", power.say(lang, "title"), [line])
