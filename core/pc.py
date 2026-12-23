"""The power modes of this PC (owner requirement 2026-12-19) come from the separate package pcmodes, which other
assistants use too. Here Jarvis only connects it: its own database, configuration (config/power.json), audit log, wording
and Telegram, and the one thing pcmodes cannot see by itself, a Claude Code session that is busy waiting for the
network. Jarvis's `usage` lane takes the place of pcmodes' own watcher, which must not be installed beside it."""
from __future__ import annotations
import time
from typing import Any

from pcmodes import habits, power, store, usage

from . import meet
from .audit import log_event
from .config import CONFIG_DIR
from .db import transaction

ACTIONS, SAMPLE_S = power.ACTIONS, usage.SAMPLE_S
_notifier: Any = None                                # of the pass that is running in the `usage` lane


def _audit(conn, event: str, actor: str, details: dict) -> None:
    with transaction(conn):
        log_event(conn, event, "jarvis", {"actor": actor, **details})


def _claude_busy() -> bool:
    """A Claude Code session of any profile is working right now (core/live_sessions.py)."""
    from .claude_cli import load_profiles
    from .claude_sessions import CLAUDE_PROJECTS
    from .live_sessions import scan
    dirs = {("default", CLAUDE_PROJECTS)}
    for name, p in load_profiles().items():
        folder = getattr(p, "effective_config_dir", None)
        if folder:
            dirs.add((name, folder / "projects"))
    return any(s.busy and s.kind != "print" for s in scan(dirs))


def _tell(conn, text: str) -> None:
    """A proposal goes to Telegram and into the dialogue, so that a plain "evet" answers it."""
    from . import chat
    chat.remember(conn, "jarvis", text, "power_offer")
    if _notifier is not None:
        _notifier.send(conn, f"power:{int(time.time())}", power.say(habits.load(conn)["lang"], "title"), [text])


def _config(path=None, _read=store.config) -> dict:
    """While Jarvis is in a meeting, its Chrome window must not be closed by a mode (the owner's Chrome stays too)."""
    cfg = _read(path)
    if meet.in_call.is_set():
        cfg = {**cfg, "never_touch": [*cfg.get("never_touch", []), "chrome.exe"]}
    return cfg


store.config_path = CONFIG_DIR / "power.json"
store.config = _config
power.audit, habits.tell = _audit, _tell
usage.busy = lambda: {"Claude"} if _claude_busy() else set()
power.TEXTS.update(
    title_standby=("Jarvis · nöbet modu", "Jarvis · standby mode"), title_focus=("Jarvis · odak modu", "Jarvis · focus mode"),
    title_ready=("Jarvis · hazırım", "Jarvis · ready"), title=("Jarvis · güç", "Jarvis · power"),
    already=("Zaten normal moddayım, Patron.", "Already in normal mode."),
    ready=("Hazırım, Patron. Normal moda döndüm.", "Ready. Back in normal mode."))


def run(conn, action: str, programs, lang: str, actor: str, received_at=None, **more):
    return power.run(conn, action, programs, lang, actor, received_at, **more)


def records(conn) -> dict:
    return power.records(conn)


def keep_awake(conn) -> None:
    power.keep_awake(conn)


class Watcher(usage.Watcher):
    """The work of the `usage` lane: one look per call, always idle afterwards."""

    def __call__(self, conn, ctx: Any = None, _force: bool = False) -> bool:
        global _notifier
        _notifier = getattr(ctx, "notifier", None)
        return super().__call__(conn)
