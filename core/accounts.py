"""The owner's words for Claude accounts and their usage limits (owner requirement 2026-10-24): "A hesabında
5 saatlik limit doldu, B hesabına geçip devam edeyim mi?" — never a profile name, a limit code or a UTC stamp.
Facts only from what Claude Code reported (core/claude_cli.profile_availability); nothing is estimated."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

MONTHS = ("Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran", "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım",
          "Aralık")


def label(name: str, profiles: Optional[dict] = None) -> str:
    """"A" for a profile the owner labelled A; its name otherwise."""
    if profiles is None:
        try:
            from .claude_cli import load_profiles
            profiles = load_profiles()
        except Exception:  # noqa: BLE001 - no registry: the profile's own name
            profiles = {}
    p = profiles.get(name)
    return (getattr(p, "label", None) or name) if p is not None else name


def account(name: str, profiles: Optional[dict] = None) -> str:
    return f"{label(name, profiles)} hesabı"


def limit_kind(limit_type: Optional[str]) -> str:
    """Claude Code's rateLimitType in words: "5 saatlik", "haftalık", or plain "kullanım" when not reported."""
    t = (limit_type or "").lower()
    if t.startswith("five_hour"):
        return "5 saatlik"
    if t.startswith("seven_day") or "week" in t:
        return "haftalık"
    return "kullanım"


def when(iso: Optional[str], now: Optional[datetime] = None) -> Optional[str]:
    """A reported time in the owner's local time: "17:40", "yarın 09:10", "26 Ekim 14:00"."""
    if not iso:
        return None
    t = datetime.fromisoformat(iso).astimezone()
    today = (now or datetime.now().astimezone()).date()
    if t.date() == today:
        return t.strftime("%H:%M")
    if t.date() == today + timedelta(days=1):
        return "yarın " + t.strftime("%H:%M")
    return f"{t.day} {MONTHS[t.month - 1]} {t.strftime('%H:%M')}"


def limit_line(a, profiles: Optional[dict] = None) -> str:
    """One account's limit, e.g. "A hesabında 5 saatlik limit doldu (açılma saati: 17:40)"."""
    opens = when(a.resets_at)
    return (f"{label(a.profile, profiles)} hesabında {limit_kind(a.limit_type)} limit doldu"
            + (f" (açılma saati: {opens})" if opens else " (ne zaman açılacağını Claude bildirmedi)"))
