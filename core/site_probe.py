"""A look at a business's public website for the research report (core/research.py, owner requirement 2026-11-03).

Jarvis's own code, no model: it opens the site the way a visitor would and records what can be measured —
whether it answers, over https, how long it takes, the phone and desktop first screens (Chrome or Edge already on
this computer, headless, with a fresh empty profile that is deleted afterwards: the owner's browser, sign-ins and
cookies are never touched) and plain facts from the page (title and description, mobile viewport, phone, WhatsApp
and map links, social accounts, menu/reservation/order words, the copyright year).

Only public internet addresses are opened. The address comes from a web search, so a page could try to point
Jarvis at this computer or the home network (its local services, the router): every hop, redirects included, must
resolve to public addresses only. Nothing is submitted, clicked or signed into; only GET requests are made.
"""
from __future__ import annotations

import ipaddress
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlsplit

import httpx

from .procs import NO_WINDOW

MOBILE = (390, 844)
DESKTOP = (1440, 900)
MOBILE_FULL = (390, 2400)                 # for the review only: more of the page than the first screen
MOBILE_UA = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
             "Chrome/130.0.0.0 Mobile Safari/537.36")
DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/130.0.0.0 Safari/537.36")
MAX_HTML = 3_000_000
MAX_REDIRECTS = 5
BROWSER_TIMEOUT_S = 45


class ProbeError(Exception):
    """The address cannot or may not be opened; the message is plain Turkish for the report."""


def find_browser() -> Optional[Path]:
    """Chrome, else Edge, as installed on this computer; JARVIS_BROWSER overrides (tests, another install)."""
    env = os.environ.get("JARVIS_BROWSER")
    if env:
        return Path(env) if Path(env).is_file() else None
    roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    for rel in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe"):
        for root in filter(None, roots):
            p = Path(root) / rel
            if p.is_file():
                return p
    return None


def public_url(url: str, allow_private: bool = False) -> str:
    """The address, if it is an http(s) address whose host resolves to public internet addresses only.
    `allow_private` is for the tests' local sites; nothing on the research path sets it."""
    url = (url or "").strip()
    if not re.match(r"(?i)^https?://", url):
        url = "https://" + url if url and "://" not in url else url
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ProbeError(f"bu bir web adresi değil: {url[:120]}")
    if parts.username or parts.password:
        raise ProbeError("adres kullanıcı adı ya da şifre içeriyor; açmadım")
    if allow_private:
        return url
    if parts.port not in (None, 80, 443):
        raise ProbeError("adres alışılmadık bir kapı numarası kullanıyor; açmadım")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80),
                                   proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        raise ProbeError(f"{parts.hostname} adresi bulunamadı (alan adı çalışmıyor olabilir)") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise ProbeError(f"{parts.hostname} internete açık bir adrese gitmiyor; güvenlik için açmadım")
    return url


@dataclass
class Fetched:
    final_url: str
    status: int
    redirects: list[str]
    response_ms: int
    html: str
    html_kb: int


def fetch(url: str, allow_private: bool = False, http: Optional[httpx.Client] = None) -> Fetched:
    """GET the page like a visitor, following at most MAX_REDIRECTS redirects, each checked by public_url."""
    client = http or httpx.Client(timeout=20, headers={"User-Agent": DESKTOP_UA,
                                                       "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.6"})
    hops: list[str] = []
    started = time.monotonic()
    try:
        current = public_url(url, allow_private)
        for _ in range(MAX_REDIRECTS + 1):
            with client.stream("GET", current, follow_redirects=False) as r:
                if r.is_redirect and r.headers.get("location"):
                    hops.append(current)
                    current = public_url(urljoin(current, r.headers["location"]), allow_private)
                    continue
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > MAX_HTML:
                        break
                text = body.decode(r.encoding or "utf-8", errors="replace")
                return Fetched(current, r.status_code, hops, int((time.monotonic() - started) * 1000), text,
                               len(body) // 1024)
        raise ProbeError("site çok fazla yönlendirme yapıyor; sayfaya ulaşılamadı")
    except httpx.TimeoutException:
        raise ProbeError("site 20 saniyede yanıt vermedi") from None
    except httpx.HTTPError as e:
        raise ProbeError(f"siteye bağlanılamadı ({type(e).__name__})") from None
    finally:
        if http is None:
            client.close()


def _kill_tree(pid: int) -> None:
    from .claude_cli import kill_tree
    kill_tree(pid)


def _chrome(browser: Path, profile: Path, args: list[str], timeout_s: int = BROWSER_TIMEOUT_S
            ) -> tuple[Optional[str], float]:
    """One headless browser run with the empty profile; (stdout or None on failure/timeout, seconds)."""
    argv = [str(browser), "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions", "--disable-sync", "--mute-audio",
            "--disable-background-networking", f"--user-data-dir={profile}", *args]
    started = time.monotonic()
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                         creationflags=NO_WINDOW)
    try:
        out, _ = p.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_tree(p.pid)
        p.communicate()
        return None, time.monotonic() - started
    return (out.decode("utf-8", errors="replace") if p.returncode == 0 else None), time.monotonic() - started


def screenshot(browser: Path, profile: Path, url: str, path: Path, size: tuple[int, int], ua: str) -> bool:
    out, _ = _chrome(browser, profile, [f"--window-size={size[0]},{size[1]}", f"--user-agent={ua}",
                                        "--virtual-time-budget=4000", f"--screenshot={path}", url])
    return out is not None and path.is_file() and path.stat().st_size > 0


def rendered(browser: Path, profile: Path, url: str) -> tuple[Optional[str], float]:
    """The page after it loaded (scripts ran) and how long that took, including the browser's own start."""
    return _chrome(browser, profile, ["--window-size=1440,900", f"--user-agent={DESKTOP_UA}", "--dump-dom", url])


# ---------------------------------------------------------------- facts from the page

class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.meta, self.lang = "", {}, None
        self.links: list[str] = []
        self.frames: list[str] = []
        self.ldjson: list[str] = []
        self.text: list[str] = []
        self.h1 = self.images = self.images_no_alt = self.forms = 0
        self.icon = False
        self.insecure = 0
        self._in = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "html":
            self.lang = a.get("lang") or None
        elif tag == "title":
            self._in = "title"
        elif tag == "meta":
            key = (a.get("name") or a.get("property") or "").lower()
            if key:
                self.meta[key] = a.get("content", "")
        elif tag == "a" and a.get("href"):
            self.links.append(a["href"])
        elif tag == "iframe" and a.get("src"):
            self.frames.append(a["src"])
        elif tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self._in = "ld"
            self.ldjson.append("")
        elif tag in ("script", "style", "noscript"):
            self._in = "skip"
        elif tag == "h1":
            self.h1 += 1
        elif tag == "img":
            self.images += 1
            self.images_no_alt += not a.get("alt", "").strip()
        elif tag == "form":
            self.forms += 1
        elif tag == "link" and "icon" in a.get("rel", "").lower():
            self.icon = True
        for k in ("src", "href"):
            if tag in ("img", "script", "link", "iframe") and a.get(k, "").lower().startswith("http://"):
                self.insecure += 1

    def handle_endtag(self, tag):
        if tag in ("title", "script", "style", "noscript"):
            self._in = None

    def handle_data(self, data):
        if self._in == "title":
            self.title += data
        elif self._in == "ld":
            self.ldjson[-1] += data
        elif self._in is None:
            self.text.append(data)


_SOCIAL = {"instagram": r"instagram\.com/", "facebook": r"facebook\.com/", "tiktok": r"tiktok\.com/",
           "youtube": r"youtube\.com/|youtu\.be/", "x": r"(?:twitter|x)\.com/", "linkedin": r"linkedin\.com/"}
_WORDS = {"menu": r"\bmen[üu]\b|\bmenu\b", "reservation": r"rezervasyon|reservation|book a table|opentable",
          "order": r"sipari[şs]|order online|yemeksepeti|getir|trendyol ?yemek|migros ?yemek"}


def facts(html: str, base_url: str) -> dict:
    """What a visitor and Google see on the page, as plain facts (no judgement)."""
    p = _Page()
    try:
        p.feed(html or "")
    except Exception:  # noqa: BLE001 - a broken page still gives what was read
        pass
    links = [urljoin(base_url, h) for h in p.links]
    low = [h.lower() for h in links + p.frames]
    text = re.sub(r"\s+", " ", " ".join(p.text))
    years = [int(y) for y in re.findall(r"(?:©|&copy;|copyright)\s*(?:\d{4}\s*[-–]\s*)?((?:19|20)\d{2})", text,
                                       re.IGNORECASE)]
    types: list[str] = []
    for blob in p.ldjson:
        types += re.findall(r'"@type"\s*:\s*"([^"]{1,60})"', blob)
    return {
        "title": p.title.strip()[:200] or None,
        "description": (p.meta.get("description") or p.meta.get("og:description") or "").strip()[:300] or None,
        "mobile_viewport": "width=device-width" in p.meta.get("viewport", "").replace(" ", "").lower(),
        "language": p.lang,
        "h1_count": p.h1,
        "images": p.images, "images_without_alt": p.images_no_alt,
        "forms": p.forms,
        "favicon": p.icon,
        "phone_link": any(h.startswith("tel:") for h in low),
        "email_link": any(h.startswith("mailto:") for h in low),
        "whatsapp": any(re.search(r"wa\.me/|api\.whatsapp\.com|whatsapp://", h) for h in low),
        "map": any(re.search(r"google\.[a-z.]+/maps|maps\.google|maps\.app\.goo\.gl|goo\.gl/maps", h) for h in low),
        "social": {k: next((h for h in links if re.search(rx, h, re.IGNORECASE)), None) for k, rx in _SOCIAL.items()
                   if any(re.search(rx, h) for h in low)},
        "words": {k: bool(re.search(rx, text + " " + " ".join(low), re.IGNORECASE)) for k, rx in _WORDS.items()},
        "copyright_year": max(years) if years else None,
        "structured_data": sorted(set(types))[:10],
        "insecure_resources": p.insecure,
        "text_chars": len(text),
    }


# ---------------------------------------------------------------- the look

@dataclass
class Probe:
    url: str
    final_url: Optional[str] = None
    status: Optional[int] = None
    https: Optional[bool] = None
    redirects: list[str] = field(default_factory=list)
    response_ms: Optional[int] = None
    html_kb: Optional[int] = None
    load_s: Optional[float] = None        # approximate: the page's load in a fresh browser on this computer
    screenshots: dict[str, str] = field(default_factory=dict)
    facts: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def probe(url: str, out_dir: Path, browser: Optional[Path] = None, allow_private: bool = False,
          http: Optional[httpx.Client] = None) -> Probe:
    """Open the site once: the page, its facts, the load time and the phone/desktop screenshots in `out_dir`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    pr = Probe(url=url)
    try:
        f = fetch(url, allow_private, http)
    except ProbeError as e:
        pr.errors.append(str(e))
        return pr
    pr.final_url, pr.status, pr.redirects = f.final_url, f.status, f.redirects
    pr.response_ms, pr.html_kb = f.response_ms, f.html_kb
    pr.https = f.final_url.lower().startswith("https://")
    if f.status >= 400:
        pr.errors.append(f"site hata sayfası döndürdü (kod {f.status})")
    browser = browser or find_browser()
    dom = None
    if browser is None:
        pr.errors.append("bu bilgisayarda Chrome ya da Edge bulunamadı; ekran görüntüsü alınamadı")
    else:
        profile = Path(tempfile.mkdtemp(prefix="jarvis-probe-"))
        try:
            _, base = rendered(browser, profile, "about:blank")
            dom, secs = rendered(browser, profile, f.final_url)
            if dom is not None:
                pr.load_s = round(max(secs - base, 0.1), 1)
            else:
                pr.errors.append("sayfa tarayıcıda 45 saniyede açılmadı")
            for name, size, ua in (("telefon", MOBILE, MOBILE_UA), ("bilgisayar", DESKTOP, DESKTOP_UA),
                                   ("telefon-uzun", MOBILE_FULL, MOBILE_UA)):
                path = out_dir / f"{name}.png"
                if screenshot(browser, profile, f.final_url, path, size, ua):
                    pr.screenshots[name] = path.name
                else:
                    pr.errors.append(f"{name} ekran görüntüsü alınamadı")
        finally:
            shutil.rmtree(profile, ignore_errors=True)
    pr.facts = facts(dom if dom and len(dom) > len(f.html) // 2 else f.html, f.final_url)
    return pr
