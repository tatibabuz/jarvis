"""Every Telegram message told the way a colleague would tell it (owner requirement 2026-10-24: "seninle normal
konuşmamız gibi"). Before a message goes out, one short Claude turn rewrites it in plain Turkish: what happened,
why, what it means, what the owner can say or press. The original lines stay below it as technical details.

Facts only from the message itself; nothing is added. No database access (messages are sometimes sent inside a
transaction): Claude is called directly, without recording. Any failure, a timeout or no free account: the
message goes out as it was written."""
from __future__ import annotations

import json
import shutil
import subprocess
import uuid
from typing import Callable, Optional

SYSTEM = """Sen Jarvis'sin ve patronuna Telegram'da bir durumu anlatıyorsun. Patron yazılımcı değil; kayıtları
hatırlamadan okuyup anlayabilmeli. Sana verilen teknik mesajı, onunla karşılıklı sohbet eder gibi sade Türkçeyle
yeniden yaz:
- Ne oldu? Neden oldu? Mesajda bir sebep varsa onu mutlaka, anlaşılır sözlerle söyle ("durdu" deyip bırakma).
- Bunun anlamı ne (iş güvende mi, bir şey kayboldu mu, bir şey değişti mi)?
- Şimdi ne yapabilir? Komut değil, söyleyeceği sözle; ama yalnız Jarvis'in anladığı şu sözlerden ya da mesajda
  zaten yazan sözlerden seç: "devam et", "commit et", "vazgeç", "durum ne". Başka bir söz uydurma. Mesaj
  senden bir karar ya da izin istiyorsa ve bunun için bir söz yoksa, "bunu nasıl çözelim, bana yazman yeterli"
  de. Mesaj bir onay istiyorsa, Onayla'ya basınca ne olacağını ve Reddet'in ne demek olduğunu söyle.
Kurallar: yalnız mesajda yazan bilgileri kullan, tahmin etme ve yeni bilgi ekleme. İstek/çalıştırma/oturum
numarası, commit kodu, uzun dosya listesi, hata kodu (TIMEOUT, WRONG_IDENTITY gibi), komut (/devam gibi) ve
"primary/secondary" yazma: primary = "A hesabı", secondary = "B hesabı", Writer = "işi yapan taraf", Reviewer =
"kontrol eden taraf". İngilizce kısımları Türkçeye çevir. "Patron" diye hitap et ve hep "sen" de (asla "siz"). En fazla 7 kısa satır; liste
gerekirse satır başına "• ". Markdown kullanma."""

SCHEMA = {"type": "object", "properties": {"lines": {"type": "array", "items": {"type": "string"},
                                                     "minItems": 1, "maxItems": 9}},
          "required": ["lines"], "additionalProperties": False}


def claude_humanizer(profiles: Callable[[], dict], order: tuple[str, ...] = ("secondary", "primary"),
                     model: str = "sonnet", timeout_s: int = 60,
                     command: Optional[list[str]] = None) -> Callable[..., Optional[list[str]]]:
    """(conn, title, lines, approval) -> the plain lines, or None to send the message as written."""
    def humanize(conn, title: str, lines: list[str], approval: bool = False) -> Optional[list[str]]:
        from . import claude_cli as cc
        from .config import SANDBOX_DIR
        try:
            cmd = command or cc.resolve_claude_command()
            profs = profiles()
        except Exception:  # noqa: BLE001 - no Claude: the message as written
            return None
        prompt = json.dumps({"başlık": title, "onay_mesajı_mı": approval, "mesaj": lines}, ensure_ascii=False)
        for name in order:
            p = profs.get(name)
            try:
                if p is None or not cc.profile_availability(conn, name).available:
                    continue
            except Exception:  # noqa: BLE001 - an unreadable status: try the profile
                pass
            cwd = SANDBOX_DIR / "humanize" / uuid.uuid4().hex
            try:
                cwd.mkdir(parents=True)
                proc = subprocess.run(
                    cmd + ["-p", "--output-format", "json", "--model", model, "--tools", "", "--strict-mcp-config",
                           "--no-session-persistence", "--setting-sources", "user", "--append-system-prompt", SYSTEM,
                           "--json-schema", json.dumps(SCHEMA, separators=(",", ":"))],
                    input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=timeout_s, cwd=str(cwd), env=cc.child_env(p), stdin=None, creationflags=cc.NO_WINDOW)
                out = json.loads(proc.stdout or "{}")
                got = (out.get("structured_output") or {}).get("lines")
                if proc.returncode == 0 and isinstance(got, list) and all(isinstance(x, str) for x in got) and got:
                    return [x.strip() for x in got if x.strip()][:9]
            except Exception:  # noqa: BLE001 - timeout, bad output: the next profile, then the message as written
                continue
            finally:
                shutil.rmtree(cwd, ignore_errors=True)
        return None
    return humanize
