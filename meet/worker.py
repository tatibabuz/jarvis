"""Jarvis in a Google Meet call: a separate process, started by core/meet.py for one meeting.

worker.py <meeting folder> <model folder>; the folder holds job.json {"url", "name"} and the spoken sentences (*.wav).
It opens its own Chrome with an empty profile, asks to join as a guest under the name Jarvis, says that it takes notes,
writes down what is said and leaves when the meeting ends, when it is alone, or when asked ("Jarvis, çık", or the file
`stop`). There is no time limit. Everything it knows goes to events.jsonl; sound is never written to disk.

Google decides who may join. Nothing here hides the automation or works around a refusal, a sign-in page or a
CAPTCHA: the run ends and Jarvis tells the owner. What is said in the meeting can only mark a passage or make it leave.
"""
from __future__ import annotations
import base64
import ctypes
import difflib
import json
import queue
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

SR = 16000
LOUD = 0.006                 # RMS of a 0.25 s block that counts as speech
PAUSE = int(0.7 * SR)        # this much silence ends a piece
LONGEST = 25 * SR            # a piece is written at the latest after this
DOOR_S = 15 * 60             # how long it waits to be let in
ALONE_S = 180                # nobody else there and nothing said for so long: the meeting is over
GONE_S = 20                  # the call's leave button is missing for so long: Jarvis is out

# Page side: gives the page Jarvis's voice as its microphone, and hands over what the others say.
HOOK = r"""(()=>{
 let C,D; const ctx=()=>{ if(!C){C=new AudioContext({sampleRate:48000});D=C.createMediaStreamDestination();} C.resume(); return C;};
 navigator.mediaDevices.getUserMedia=async c=>{ if(!c||!c.audio) throw new DOMException('no camera','NotFoundError'); ctx(); return D.stream.clone(); };
 window.__say=async b=>{ const x=ctx(),u=Uint8Array.from(atob(b),q=>q.charCodeAt(0)),s=x.createBufferSource();
   s.buffer=await x.decodeAudioData(u.buffer); s.connect(D); s.start(); return s.buffer.duration; };
 let L,mix; const listen=t=>{ if(!L){ L=new AudioContext({sampleRate:16000}); mix=L.createScriptProcessor(4096,1,1); mix.connect(L.destination);
   mix.onaudioprocess=e=>{ const f=e.inputBuffer.getChannelData(0),i=new Int16Array(f.length);
     for(let k=0;k<f.length;k++) i[k]=Math.max(-1,Math.min(1,f[k]))*32767;
     let s=''; new Uint8Array(i.buffer).forEach(q=>s+=String.fromCharCode(q)); window.__heard(btoa(s)); }; }
   L.resume(); const st=new MediaStream([t]),a=new Audio(); a.muted=true; a.srcObject=st; a.play().catch(()=>{});
   L.createMediaStreamSource(st).connect(mix); };
 const P=window.RTCPeerConnection; window.RTCPeerConnection=class extends P{ constructor(...a){ super(...a);
   this.addEventListener('track',e=>{ if(e.track.kind==='audio') listen(e.track); }); } };
})();"""
LEAVE = 'button[aria-label*="leave call" i]'
REFUSED = re.compile(r"you can.t join[^\n]*|[^\n]*denied your request[^\n]*|[^\n]*request to join was denied[^\n]*|"
                     r"no one responded[^\n]*|you.ve been removed[^\n]*|[^\n]*sign in to join[^\n]*|"
                     r"check your meeting code[^\n]*|[^\n]*(?:not a robot|unusual traffic)[^\n]*", re.I)
INVENTED = re.compile(r"^\W*(altyazı|izlediğiniz için teşekk|abone ol)", re.I)     # what the model writes for noise


def command(text: str) -> str | None:
    """'mark', 'leave' or None. The name must be said; it may be heard slightly wrong ("Carvis")."""
    words = re.findall(r"\w+", text.replace("I", "ı").replace("İ", "i").lower())
    for i, w in enumerate(words):
        if difflib.SequenceMatcher(None, w, "jarvis").ratio() < 0.8:
            continue
        after = words[i + 1:i + 9]
        if any(re.fullmatch(r"kayde(t|der|din|debilir|dersin|tsene|iver)\w*|not(u|unu)?|işaretle\w*", x) for x in after):
            return "mark"
        if any(x in ("çık", "çıkabilirsin", "ayrıl", "ayrılabilirsin") for x in after[:4]):
            return "leave"
    return None


class Pieces:
    """Cuts the sound into pieces at pauses."""

    def __init__(self):
        self.buf, self.quiet, self.talk, self.last_loud = [], 0, False, time.monotonic()

    def add(self, f: np.ndarray) -> np.ndarray | None:
        if float(np.sqrt((f ** 2).mean())) > LOUD:
            self.talk, self.quiet, self.last_loud = True, 0, time.monotonic()
        elif self.talk:
            self.quiet += len(f)
        self.buf = [*self.buf, f] if self.talk else [f]              # one quiet block is kept as the lead-in
        if self.talk and (self.quiet > PAUSE or sum(map(len, self.buf)) > LONGEST):
            return self.flush()
        return None

    def flush(self) -> np.ndarray | None:
        out = np.concatenate(self.buf) if self.talk else None
        self.buf, self.quiet, self.talk = [], 0, False
        return out


class Meeting:
    def __init__(self, folder: Path, model: Path):
        self.folder, self.model = folder, model
        self.job = json.loads((folder / "job.json").read_text(encoding="utf-8"))
        self.heard: queue.Queue = queue.Queue()
        self.todo: queue.Queue = queue.Queue()                       # what was asked aloud
        self.pieces, self.over, self.lock = Pieces(), threading.Event(), threading.Lock()

    def event(self, kind: str, value: str = "") -> None:
        line = json.dumps({"at": datetime.now(timezone.utc).isoformat(), "kind": kind, "value": value}, ensure_ascii=False)
        with self.lock, open(self.folder / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(line + "\n")

    # -- listening thread
    def listen(self) -> None:
        try:
            from turbo import Turbo
            stt = Turbo(str(self.model))
            stt.words("Jarvis, burayı kaydet.")
            stt(np.zeros(SR, np.float32))                            # the first run is slow: not on the owner's words
            self.event("ready")
            while not (self.over.is_set() and self.heard.empty()):
                try:
                    a = self.pieces.add(self.heard.get(timeout=0.5))
                except queue.Empty:
                    a = self.pieces.add(np.zeros(SR // 2, np.float32))
                if a is not None:
                    self.write(stt, a)
            if (a := self.pieces.flush()) is not None:
                self.write(stt, a)
        except Exception as e:  # noqa: BLE001 - told to the owner; the notes so far stay
            self.event("deaf", f"{type(e).__name__}: {e}"[:300])

    def write(self, stt, a: np.ndarray) -> None:
        text = stt(a)[0]
        if not text or INVENTED.match(text):
            return
        self.event("text", text)
        what = command(text)
        if what:
            self.todo.put(what)
            if what == "mark":
                self.event("mark")

    # -- browser
    def run(self) -> None:
        from playwright.sync_api import sync_playwright
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)   # the PC stays awake while this process lives
        ears = threading.Thread(target=self.listen)
        ears.start()
        try:
            with sync_playwright() as p:
                chrome = p.chromium.launch_persistent_context(
                    str(self.folder.parent / "chrome"), channel="chrome", headless=False, no_viewport=True,
                    args=["--mute-audio", "--start-minimized", "--window-size=1100,800"])
                try:
                    self.attend(chrome)
                finally:
                    chrome.close()
        except Exception as e:  # noqa: BLE001
            self.event("end", "error: " + f"{type(e).__name__}: {e}"[:300])
        finally:
            self.over.set()
            ears.join()
            self.event("closed")

    def say(self, page, name: str) -> float:
        return page.evaluate("b=>window.__say(b)", base64.b64encode((self.folder / f"{name}.wav").read_bytes()).decode())

    def stopped(self) -> bool:
        return (self.folder / "stop").exists()

    def attend(self, chrome) -> None:
        url = self.job["url"]
        page = chrome.pages[0]
        chrome.grant_permissions(["microphone"], origin="/".join(url.split("/")[:3]))
        chrome.expose_binding("__heard", lambda _s, b: self.heard.put(
            np.frombuffer(base64.b64decode(b), np.int16).astype(np.float32) / 32768))
        chrome.add_init_script(HOOK)
        page.goto(url + "?hl=en", wait_until="domcontentloaded")     # the wording below is Meet's English one
        why = self.door(page)
        if why:
            page.screenshot(path=str(self.folder / "door.png"))
            self.event("end", why)
            return
        self.event("inside")
        page.wait_for_timeout(1500)
        mic = page.locator('button[aria-label*="turn on microphone" i]')
        if mic.count():
            mic.first.click()
        self.say(page, "hello")
        self.event("end", self.stay(page))

    def door(self, page) -> str | None:
        """None = let in; otherwise why not."""
        box = page.get_by_role("textbox", name=re.compile("your name", re.I))
        ask = page.get_by_role("button", name=re.compile("^(ask to join|join now)$", re.I))
        # what Meet puts over the page first (seen 2026-12-23): Jarvis has a voice but no camera
        over = page.get_by_role("button", name=re.compile("^(got it|use microphone|continue without camera)$", re.I))
        asked, end = False, time.monotonic() + DOOR_S
        while time.monotonic() < end:
            if self.stopped():
                return "asked"
            if page.locator(LEAVE).count():
                return None
            if over.count():
                over.first.click()
                page.wait_for_timeout(500)
            m = REFUSED.search(page.locator("body").inner_text())
            if m:
                return "refused: " + m.group(0).strip()[:200]
            if not asked:
                if box.count() and box.first.is_visible() and box.first.input_value() != self.job["name"]:
                    box.first.fill(self.job["name"])
                if ask.count() and ask.first.is_enabled():
                    ask.first.click()
                    asked = True
                    self.event("asking")
            page.wait_for_timeout(700)
        return "waited" if asked else "refused: no join button"

    def stay(self, page) -> str:
        """In the call until it is over, however long that takes; returns why it ended."""
        gone = alone = None
        quiet_told = False
        while True:
            now = time.monotonic()
            if self.stopped():
                return self.leave(page, "asked")
            while not self.todo.empty():
                if self.todo.get() == "leave":
                    return self.leave(page, "asked aloud")
                self.say(page, "noted")
            if page.locator(LEAVE).count():
                gone = None
            else:
                gone = gone or now
                if now - gone > GONE_S:
                    return "over"
            people = page.evaluate("()=>new Set([...document.querySelectorAll('[data-participant-id]')]"
                                   ".map(e=>e.dataset.participantId)).size")
            quiet = now - self.pieces.last_loud
            alone = (alone or now) if people == 1 and quiet > 5 else None
            if alone and now - alone > ALONE_S:
                return self.leave(page, "alone")
            if quiet > 900 and not quiet_told:                       # it stays; the owner only hears about it
                quiet_told = True
                self.event("quiet")
            elif quiet < 60:
                quiet_told = False
            page.wait_for_timeout(300)

    def leave(self, page, why: str) -> str:
        if page.locator(LEAVE).count():
            page.wait_for_timeout(int(self.say(page, "bye") * 1000) + 700)
            page.locator(LEAVE).first.click()
            page.wait_for_timeout(800)
        return why


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from turbo import low_priority
    low_priority()
    Meeting(Path(sys.argv[1]), Path(sys.argv[2])).run()
