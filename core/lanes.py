"""Background lanes of the single `serve` process (owner requirement 2026-10-21: Telegram stays responsive).

`serve` reads Telegram in its main loop. Everything that may take minutes runs elsewhere, so a message, a button
press, a status command or a cancellation is read and answered while Claude works:

  chat       interprets queued owner messages, one at a time, in arrival order (core/chat.work_one);
  requests   prepares development requests: read-only planning and the repository review (core/remote.background);
  work       limit retries and task ranges (their Writer/Reviewer run in separate `jarvis.py task-run`
             processes), approved commits, profile-switch offers (core/remote.offer_switches);
  research   business research reports, one at a time (core/research.py): web search, the site's
             screenshots, a review; minutes each, so never in the chat or work lane;
  answers    questions that need current facts from the internet (core/research.py, kind question), so a
             quick question never waits behind a report;
  watch      about once a minute, the owner's own work in every project (core/watch.watch_pass): sessions, the
             step in progress, commits bound to tasks, and handing a project back when the owner works in it;
  meet       every few seconds while Jarvis is in a Google Meet call, what its worker reports (core/meet.py).
  usage      every few seconds, which applications are in use (core/pc.py), for the power modes.

Exactly one thread per lane, each with its own SQLite connection and notifier; a lane handles one item at a time,
so there is no unbounded concurrency. All state lives in the database, so a lane that dies, or a restart of
`serve`, loses nothing: the next lane picks the work up. Lanes never poll Telegram (only the main loop does)
and never start a Writer themselves. Without lanes (`tick`, tests) the same work runs inline.
"""
from __future__ import annotations
import logging
import sqlite3
import threading
from typing import Any, Callable, Optional

log = logging.getLogger("jarvis.lanes")


class Lane(threading.Thread):
    """`work(conn, ctx, force) -> bool`: True when it did something and more may be waiting (called again at once);
    False when idle (it sleeps until kicked or `idle_s` passes)."""

    def __init__(self, name: str, work: Callable[[sqlite3.Connection, Any, bool], bool],
                 make_conn: Callable[[], sqlite3.Connection], make_ctx: Callable[[], Any], idle_s: float = 30):
        super().__init__(name=f"jarvis-{name}", daemon=True)
        self.lane, self.work, self.make_conn, self.make_ctx, self.idle_s = name, work, make_conn, make_ctx, idle_s
        self._wake, self._halt = threading.Event(), threading.Event()
        self._force = False
        self.passes = 0

    def kick(self, force: bool = False) -> None:
        self._force = self._force or force
        self._wake.set()

    def stop(self) -> None:
        self._halt.set()
        self._wake.set()

    def run(self) -> None:
        conn, ctx = self.make_conn(), self.make_ctx()
        try:
            while not self._halt.is_set():
                self._wake.clear()                      # before reading the flag: a kick is never lost
                force, self._force = self._force, False
                try:
                    busy = self.work(conn, ctx, force)
                except Exception:  # noqa: BLE001 - a lane never dies on one bad item; the state is in the DB
                    log.exception("lane %s failed", self.lane)
                    busy = False
                self.passes += 1
                if not busy:
                    self._wake.wait(self.idle_s)
        finally:
            conn.close()


class Lanes:
    def __init__(self, lanes: dict[str, Lane]):
        self.lanes = lanes

    def start(self) -> "Lanes":
        for lane in self.lanes.values():
            lane.start()
        return self

    def kick(self, name: str, force: bool = False) -> None:
        lane: Optional[Lane] = self.lanes.get(name)
        if lane is not None:
            lane.kick(force)

    def stop(self, timeout: float = 5) -> None:
        for lane in self.lanes.values():
            lane.stop()
        for lane in self.lanes.values():
            lane.join(timeout)
