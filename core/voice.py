"""Jarvis voice: native-quality speech in Turkish and English, local speech recognition, fast turn-taking.

Everything runs locally on this PC; no new AI or speech provider is introduced.
  - Voices (TTS), one per language, the same Jarvis persona in both (config/voice.json `voices`):
      Turkish: Piper `tr_TR-fahrettin-medium` (owner-selected, natively Turkish-trained, CC0 voice data; engine piper-tts,
               GPL-3.0) with a spoken-form lexicon for English technical terms (commit -> "komit").
      English: Kokoro-82M `bm_george` (British male, Apache-2.0).
    Turkish is never produced by an English-trained voice: Kokoro is refused for Turkish.
  - Speech recognition (STT): faster-whisper. A small `base` model only decides the language (Turkish/English;
    an unclear decision keeps the conversation's language), then `small` transcribes in that language. Running
    the large model's own language detection would cost a second full encoder pass (2.7 s instead of 1.4 s).
    Recognition starts speculatively while the owner's end-of-turn silence is still being confirmed.
  - Voice activity detection: the Silero VAD model shipped with faster-whisper, run frame by frame.
  - Turn-taking: the answer is spoken sentence by sentence as it is produced (the next sentence is synthesised
    while the current one plays); the owner can talk over Jarvis at any moment (barge-in), including while it is
    still preparing the answer; the interrupting speech becomes the next turn.
Responses and authorization live in core/conversation.py (Claude-only responses, deterministic authorization).

Audio transports (provider-independent): LocalAudio (this PC's microphone/speaker), PhoneAudioBridge (8 kHz
mu-law frames from/to any telephony provider adapter, plus DTMF), and test transports. Models are stored under
%LOCALAPPDATA%\\Jarvis\\models (never in the repository); `jarvis.py voice-setup` reports what is missing.
"""
from __future__ import annotations
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional, Protocol, Union

import numpy as np
from pydantic import BaseModel, Field

from .config import CONFIG_DIR

VOICE_CONFIG = CONFIG_DIR / "voice.json"
MODELS_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "Jarvis" / "models"
SR = 16000                      # recognition / VAD sample rate
FRAME = 512                     # 32 ms VAD frame at 16 kHz
FRAME_S = FRAME / SR
LANGS = ("tr", "en")


class VoiceSpec(BaseModel):
    engine: str                                  # "piper" | "kokoro"
    model: str                                   # piper: model file stem; kokoro: voice id
    speed: float = 1.0                           # >1 faster (piper: length_scale = 1/speed)


def _default_voices() -> dict[str, VoiceSpec]:
    return {"tr": VoiceSpec(engine="piper", model="tr_TR-fahrettin-medium", speed=1.0),
            "en": VoiceSpec(engine="kokoro", model="bm_george", speed=0.95)}


class VoiceSettings(BaseModel):
    voices: dict[str, VoiceSpec] = Field(default_factory=_default_voices)
    stt_model: str = "small"                     # transcription
    lang_model: str = "base"                     # language decision only ("" = let stt_model decide: slower)
    default_language: str = "tr"
    models_dir: Optional[Path] = None            # None = %LOCALAPPDATA%\Jarvis\models
    vad_threshold: float = 0.5
    start_ms: int = 160                          # speech this long starts a turn
    end_silence_ms: int = 700                    # silence this long ends the owner's turn
    speculate_after_ms: int = 320                # silence this long starts recognition early
    barge_in_ms: int = 320                       # owner speech this long while Jarvis talks interrupts it
    barge_in_threshold: float = 0.7              # stricter while Jarvis talks (speaker echo)
    max_utterance_s: int = 30
    idle_timeout_s: int = 45                     # nobody speaks this long -> the conversation ends
    filler_after_s: float = 2.5                  # no answer audio by then -> one short "one moment" (never instead of it)
    min_avg_logprob: float = -0.9                # below: recognition too unsure to act on a decision
    claude_profiles: list[str] = Field(default_factory=lambda: ["primary", "secondary"])
    claude_model: str = "haiku"
    reply_timeout_s: int = 60

    @property
    def models(self) -> Path:
        return Path(self.models_dir) if self.models_dir else MODELS_DIR


def load_settings(path: Path = VOICE_CONFIG) -> VoiceSettings:
    return VoiceSettings.model_validate_json(path.read_text(encoding="utf-8")) if path.exists() else VoiceSettings()


class VoiceError(RuntimeError):
    pass


def kokoro_files(s: VoiceSettings) -> tuple[Path, Path]:
    return s.models / "kokoro" / "kokoro-v1.0.onnx", s.models / "kokoro" / "voices-v1.0.bin"


def piper_file(s: VoiceSettings, model: str) -> Path:
    return s.models / "piper" / f"{model}.onnx"


def whisper_dir(s: VoiceSettings) -> Path:
    return s.models / "whisper"


def missing_models(s: VoiceSettings) -> list[str]:
    out: list[str] = []
    for spec in s.voices.values():
        files = list(kokoro_files(s)) if spec.engine == "kokoro" else \
            [piper_file(s, spec.model), piper_file(s, spec.model).with_suffix(".onnx.json")]
        out += [str(p) for p in files if not p.is_file() and str(p) not in out]
    for m in sorted({s.stt_model, s.lang_model} - {""}):
        if not any(whisper_dir(s).glob(f"models--Systran--faster-whisper-{m}/snapshots/*/model.bin")):
            out.append(f"{whisper_dir(s)} (faster-whisper-{m})")
    return out


def resample(audio: np.ndarray, sr_from: int, sr_to: int) -> np.ndarray:
    """Up: linear interpolation. Down: band-limited (Hann-windowed sinc), so what the new rate cannot carry is
    removed instead of folding back: the voice's 4-11 kHz would otherwise land inside a call's 0-4 kHz."""
    if sr_from == sr_to or len(audio) == 0:
        return audio.astype(np.float32)
    n = int(round(len(audio) * sr_to / sr_from))
    t = np.linspace(0, len(audio) - 1, n)
    if sr_to > sr_from:
        return np.interp(t, np.arange(len(audio)), audio).astype(np.float32)
    fc = 0.95 * sr_to / sr_from                               # cutoff just below the new Nyquist (input samples)
    half = int(np.ceil(16 / fc))                              # 16 zero crossings each side
    k = np.arange(-half, half + 1)
    x = np.pad(audio.astype(np.float64), half)
    out = np.empty(n, np.float32)
    for s in range(0, n, 8192):                               # bounded memory for long audio
        ts = t[s:s + 8192]
        base = np.floor(ts).astype(np.int64)
        d = (ts - base)[:, None] - k[None, :]
        w = fc * np.sinc(fc * d) * (0.5 + 0.5 * np.cos(np.pi * d / (half + 1)))
        out[s:s + len(ts)] = np.sum(x[base[:, None] + k[None, :] + half] * w, axis=1)
    return out


# ---------------------------------------------------------------- text to speech

def sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?…])\s+", " ".join((text or "").split()))
    return [p for p in parts if p.strip()]


# Turkish speech: English product terms in their Turkish spoken form (speech only; text stays as written).
_SUFFIX = r"(?:['’](\w+))?"
TR_SPOKEN = [
    (r"\bShopFlow" + _SUFFIX, "Şop Flov", "'"), (r"\b[Cc]ommit" + _SUFFIX, "komit", ""),
    (r"\b[Pp]ush" + _SUFFIX, "puş", ""), (r"\b[Dd]eploy" + _SUFFIX, "diploy", ""),
    (r"\b[Bb]ranch" + _SUFFIX, "brenç", ""), (r"\b[Mm]erge" + _SUFFIX, "mörç", ""),
    (r"\b[Pp]ull request" + _SUFFIX, "pul rikuest", ""), (r"\bWriter" + _SUFFIX, "Rayter", ""),
    (r"\bReviewer" + _SUFFIX, "Rivyuvır", ""), (r"\b[Rr]eview" + _SUFFIX, "rivyu", ""),
    (r"\bClaude" + _SUFFIX, "Klod", ""), (r"\bGitHub" + _SUFFIX, "Git Hab", ""),
    (r"\bJarvis" + _SUFFIX, "Carvis", ""), (r"\bAPI" + _SUFFIX, "ey pi ay", " "), (r"\bID" + _SUFFIX, "ay di", " "),
]


def spoken_turkish(text: str) -> str:
    """Turkish suffixes follow the spoken form: "commit'i" -> "komiti", "ShopFlow'da" -> "Şop Flov'da"."""
    def sub(m: re.Match, sp: str, j: str) -> str:
        head = sp[0].upper() + sp[1:] if m.group(0)[0].isupper() else sp
        return head + (j + m.group(1) if m.group(1) else "")
    for pat, spoken, joint in TR_SPOKEN:
        text = re.sub(pat, lambda m, sp=spoken, j=joint: sub(m, sp, j), text)
    return text


class PiperVoice:
    """A natively trained Piper voice (ONNX, CPU)."""

    def __init__(self, s: VoiceSettings, spec: VoiceSpec, lang: str):
        from piper import PiperVoice as _PV
        from piper import SynthesisConfig
        path = piper_file(s, spec.model)
        if not path.is_file():
            raise VoiceError(f"Piper modeli eksik: {path}")
        self.lang, self.name = lang, f"piper:{spec.model}"
        self.v = _PV.load(str(path))
        self.cfg = SynthesisConfig(length_scale=1.0 / spec.speed)

    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        if self.lang == "tr":
            text = spoken_turkish(text)
        chunks = list(self.v.synthesize(text, syn_config=self.cfg))
        if not chunks:
            return np.zeros(0, np.float32), self.v.config.sample_rate
        return np.concatenate([c.audio_float_array for c in chunks]).astype(np.float32), chunks[0].sample_rate


class KokoroVoice:
    """Kokoro-82M (British/American English only: it has no Turkish training)."""

    def __init__(self, s: VoiceSettings, spec: VoiceSpec, lang: str):
        from kokoro_onnx import Kokoro
        if lang != "en":
            raise VoiceError("Kokoro Türkçe için eğitilmedi; Türkçe ses olarak kullanılamaz")
        model, voices = kokoro_files(s)
        if not model.is_file() or not voices.is_file():
            raise VoiceError(f"Kokoro modeli eksik: {model.parent}")
        self.k, self.voice, self.speed = Kokoro(str(model), str(voices)), spec.model, spec.speed
        self.name = f"kokoro:{spec.model}"
        if self.voice not in self.k.get_voices():
            raise VoiceError(f"bilinmeyen ses: {self.voice}")
        self.code = "en-gb" if self.voice.startswith("b") else "en-us"

    def synthesize(self, text: str) -> tuple[np.ndarray, int]:
        audio, sr = self.k.create(text, voice=self.voice, speed=self.speed, lang=self.code)
        return audio.astype(np.float32), sr


class VoiceSet:
    """The Jarvis voice for each language. Thread-safe (one synthesis at a time)."""

    def __init__(self, s: VoiceSettings, langs: Iterable[str] = LANGS):
        self.s, self.voices, self._lock = s, {}, threading.Lock()
        for lang in langs:
            spec = s.voices.get(lang)
            if spec is None:
                raise VoiceError(f"{lang} için ses tanımlı değil (config/voice.json)")
            self.voices[lang] = (PiperVoice if spec.engine == "piper" else KokoroVoice)(s, spec, lang)
        for lang, v in self.voices.items():                     # the first call pays one-off initialisation
            v.synthesize("Tamam." if lang == "tr" else "Okay.")

    def synthesize(self, text: str, lang: str) -> tuple[np.ndarray, int]:
        v = self.voices.get(lang) or self.voices[self.s.default_language]
        with self._lock:
            return v.synthesize(text)

    def name(self, lang: str) -> str:
        return self.voices[lang].name


# ---------------------------------------------------------------- speech recognition

@dataclass
class Transcript:
    text: str
    language: str
    avg_logprob: float = 0.0
    no_speech_prob: float = 0.0
    language_prob: float = 1.0
    seconds: float = 0.0                         # recognition time (diagnostics)

    def confident(self, s: VoiceSettings) -> bool:
        return bool(self.text) and self.avg_logprob >= s.min_avg_logprob and self.no_speech_prob < 0.5


class WhisperSTT:
    def __init__(self, s: VoiceSettings):
        from faster_whisper import WhisperModel
        self.s = s
        kw = dict(device="cpu", compute_type="int8", cpu_threads=os.cpu_count() or 4,
                  download_root=str(whisper_dir(s)), local_files_only=True)
        self.m = WhisperModel(s.stt_model, **kw)
        self.det = WhisperModel(s.lang_model, **kw) if s.lang_model and s.lang_model != s.stt_model else None
        self._lock = threading.Lock()
        self.transcribe(np.zeros(SR, np.float32), hint="tr")    # warm both encoders once

    def language(self, audio16: np.ndarray, hint: Optional[str]) -> tuple[str, float]:
        """Turkish or English. A clear winner decides; otherwise the conversation's language (`hint`) stays."""
        _, _, probs = (self.det or self.m).detect_language(audio16)
        p = dict(probs)
        best = max(LANGS, key=lambda c: p.get(c, 0.0))
        other = "en" if best == "tr" else "tr"
        if p.get(best, 0.0) >= 0.5 and p.get(best, 0.0) >= 3 * p.get(other, 0.0):
            return best, p.get(best, 0.0)
        lang = hint if hint in LANGS else best
        return lang, p.get(lang, 0.0)

    def transcribe(self, audio16: np.ndarray, hint: Optional[str] = None) -> Transcript:
        """Decision words are never used to bias recognition."""
        t0 = time.perf_counter()
        with self._lock:
            lang, prob = self.language(audio16, hint)
            segs = list(self.m.transcribe(audio16, language=lang, beam_size=5, vad_filter=False, without_timestamps=True,
                                          condition_on_previous_text=False)[0])
        text = " ".join(x.text.strip() for x in segs).strip()
        dt = time.perf_counter() - t0
        if not segs:
            return Transcript("", lang, -9.0, 1.0, prob, dt)
        return Transcript(text, lang, float(np.mean([x.avg_logprob for x in segs])),
                          float(max(x.no_speech_prob for x in segs)), prob, dt)


# ---------------------------------------------------------------- voice activity detection (streaming)

class SileroVad:
    """Silero VAD (shipped inside faster-whisper), one 32 ms frame at a time, recurrent state kept.
    The recurrent state drifts over long near-digital silence (a phone line while Jarvis talks): after 30 s of
    it a clear "Evet" scored 0.42 instead of 0.97. So the state is reset after RESET_AFTER frames (~3 s) of
    clear non-speech, where there is nothing to remember."""
    RESET_AFTER = 94
    QUIET_P = 0.1

    def __init__(self):
        import onnxruntime
        from faster_whisper.utils import get_assets_path
        o = onnxruntime.SessionOptions()
        o.inter_op_num_threads = o.intra_op_num_threads = 1
        o.log_severity_level = 4
        self.sess = onnxruntime.InferenceSession(os.path.join(get_assets_path(), "silero_vad_v6.onnx"),
                                                 providers=["CPUExecutionProvider"], sess_options=o)
        self.reset()

    def reset(self) -> None:
        self.h = np.zeros((1, 1, 128), np.float32)
        self.c = np.zeros((1, 1, 128), np.float32)
        self.ctx = np.zeros(64, np.float32)
        self.quiet = 0

    def __call__(self, frame: np.ndarray) -> float:
        x = np.concatenate([self.ctx, frame.astype(np.float32)])[None, :]
        out, self.h, self.c = self.sess.run(None, {"input": x, "h": self.h, "c": self.c})
        self.ctx = frame[-64:].astype(np.float32)
        p = float(np.asarray(out).reshape(-1)[0])
        self.quiet = self.quiet + 1 if p < self.QUIET_P else 0
        if self.quiet >= self.RESET_AFTER:
            ctx = self.ctx
            self.reset()
            self.ctx = ctx
        return p


# ---------------------------------------------------------------- audio transports

class AudioTransport(Protocol):
    supports_dtmf: bool

    def read(self) -> Optional[np.ndarray]:
        """Next FRAME samples of owner audio at 16 kHz float32 (blocks ~32 ms); None = the line closed."""
        ...

    def play(self, audio: np.ndarray, sr: int) -> None:
        """Queue Jarvis audio after whatever is already queued; returns immediately."""
        ...

    def playing(self) -> bool: ...

    def stop_playback(self) -> None:
        """Barge-in: drop everything still queued, at once."""
        ...

    def read_digits(self, max_digits: int, timeout_s: float) -> str:
        """Keypad digits (phone only); '' on timeout."""
        ...


class LocalAudio:
    """This PC's default microphone and speaker (PyAudio). Speech-only: no keypad, so no authorization."""
    supports_dtmf = False

    def __init__(self, input_device: Optional[int] = None, output_device: Optional[int] = None, out_sr: int = 24000):
        import pyaudio
        self.pa, self.out_sr = pyaudio.PyAudio(), out_sr
        self._buf = np.zeros(0, np.float32)
        self._lock = threading.Lock()
        self.inp = self.pa.open(format=pyaudio.paInt16, channels=1, rate=SR, input=True, frames_per_buffer=FRAME,
                                input_device_index=input_device)
        self.out = self.pa.open(format=pyaudio.paFloat32, channels=1, rate=out_sr, output=True,
                                output_device_index=output_device, frames_per_buffer=512,
                                stream_callback=self._fill)

    def _fill(self, _in, n, _t, _s):
        import pyaudio
        with self._lock:
            chunk, self._buf = self._buf[:n], self._buf[n:]
        if len(chunk) < n:
            chunk = np.concatenate([chunk, np.zeros(n - len(chunk), np.float32)])
        return chunk.tobytes(), pyaudio.paContinue

    def read(self) -> Optional[np.ndarray]:
        data = self.inp.read(FRAME, exception_on_overflow=False)
        return np.frombuffer(data, np.int16).astype(np.float32) / 32768.0

    def play(self, audio: np.ndarray, sr: int) -> None:
        with self._lock:
            self._buf = np.concatenate([self._buf, resample(audio, sr, self.out_sr)])

    def playing(self) -> bool:
        with self._lock:
            return len(self._buf) > 0

    def stop_playback(self) -> None:
        with self._lock:
            self._buf = np.zeros(0, np.float32)

    def read_digits(self, max_digits: int, timeout_s: float) -> str:
        return ""

    def close(self) -> None:
        for st in (self.inp, self.out):
            try:
                st.stop_stream()
                st.close()
            except Exception:  # noqa: BLE001
                pass
        self.pa.terminate()


# mu-law (G.711), the common telephony payload; numpy only.
def mulaw_decode(b: bytes) -> np.ndarray:
    u = ~np.frombuffer(b, np.uint8)
    sign, exp, mant = u & 0x80, (u >> 4) & 0x07, u & 0x0F
    mag = ((mant.astype(np.int32) << 3) + 0x84) << exp
    return (np.where(sign, 0x84 - mag, mag - 0x84) / 32768.0).astype(np.float32)


def mulaw_encode(x: np.ndarray) -> bytes:
    pcm = np.clip(x * 32768.0, -32635, 32635).astype(np.int32)
    sign = np.where(pcm < 0, 0x80, 0)
    mag = np.abs(pcm) + 0x84
    exp = np.clip(np.floor(np.log2(np.maximum(mag, 1))).astype(np.int32) - 7, 0, 7)
    mant = (mag >> (exp + 3)) & 0x0F
    return (~(sign | (exp << 4) | mant) & 0xFF).astype(np.uint8).tobytes()


class PhoneAudioBridge:
    """Provider-independent call audio. A provider adapter (D2) feeds the caller's 8 kHz mu-law media and keypad
    digits in, and sends `pull_outbound()` back to the call; the voice loop sees an ordinary AudioTransport."""
    supports_dtmf = True
    PHONE_SR = 8000

    def __init__(self):
        self._in: "queue.Queue[Optional[np.ndarray]]" = queue.Queue()
        self._pending = np.zeros(0, np.float32)
        self._out = np.zeros(0, np.float32)
        self._digits: "queue.Queue[str]" = queue.Queue()
        self._lock = threading.Lock()
        self.closed = False

    # -- provider side
    def feed_inbound(self, payload: bytes) -> None:
        self.feed_inbound_pcm(mulaw_decode(payload))

    def feed_inbound_pcm(self, pcm8k: np.ndarray) -> None:
        """Caller audio already decoded (core/sip.py decodes PCMU or PCMA)."""
        self._pending = np.concatenate([self._pending, resample(pcm8k, self.PHONE_SR, SR)])
        while len(self._pending) >= FRAME:
            self._in.put(self._pending[:FRAME])
            self._pending = self._pending[FRAME:]

    def feed_dtmf(self, digit: str) -> None:
        if re.fullmatch(r"[0-9*#]", digit or ""):
            self._digits.put(digit)

    def pull_outbound(self, n_bytes: int) -> bytes:
        """Next n mu-law bytes (n samples at 8 kHz) to play to the caller; silence when nothing is queued."""
        return mulaw_encode(self.pull_outbound_pcm(n_bytes))

    def pull_outbound_pcm(self, n: int) -> np.ndarray:
        """Next n samples at 8 kHz for the call; silence when nothing is queued."""
        with self._lock:
            chunk, self._out = self._out[:n], self._out[n:]
        return np.concatenate([chunk, np.zeros(n - len(chunk), np.float32)])

    def hangup(self) -> None:
        self.closed = True
        self._in.put(None)

    # -- voice loop side
    def read(self) -> Optional[np.ndarray]:
        return self._in.get()

    def play(self, audio: np.ndarray, sr: int) -> None:
        with self._lock:
            self._out = np.concatenate([self._out, resample(audio, sr, self.PHONE_SR)])

    def playing(self) -> bool:
        with self._lock:
            return len(self._out) > 0

    def stop_playback(self) -> None:
        with self._lock:
            self._out = np.zeros(0, np.float32)

    def read_digits(self, max_digits: int, timeout_s: float) -> str:
        got, end = "", time.monotonic() + timeout_s
        while len(got) < max_digits:
            try:
                d = self._digits.get(timeout=max(0.0, end - time.monotonic()))
            except queue.Empty:
                break
            if d == "#":
                break
            got += d
        return got


# ---------------------------------------------------------------- the conversation loop

@dataclass
class Reply:
    text: str
    language: str
    end: bool = False
    stream: Optional[Iterator[str]] = None       # sentences as they are produced (Claude); `text` then unused
    thinking: bool = False                       # produced by Claude: may take a moment


class Responder(Protocol):
    def opening(self) -> Optional[Reply]: ...

    def handle(self, t: Transcript) -> Reply: ...


@dataclass
class TurnTiming:
    end_of_speech_s: float = 0.0                 # owner stopped -> turn ended (silence confirmed, audio time)
    stt_wait_s: float = 0.0                      # turn ended -> transcript ready (speculation hides part of it)
    stt_s: float = 0.0                           # recognition compute
    first_audio_s: float = 0.0                   # transcript ready -> first answer audio queued for playback
    total_s: float = 0.0                         # owner stopped -> first answer audio queued
    speculative: bool = False


@dataclass
class LoopStats:
    turns: int = 0
    interruptions: int = 0
    spoken: list[tuple[str, str]] = field(default_factory=list)   # (language, text) Jarvis said
    heard: list[Transcript] = field(default_factory=list)
    timings: list[TurnTiming] = field(default_factory=list)
    fillers: int = 0


FILLERS = {"tr": ["Hemen bakıyorum, efendim.", "Bir saniye, efendim."], "en": ["One moment, sir.", "Let me check, sir."]}


class VoiceLoop:
    """Listen -> recognise -> respond -> speak, with speculative recognition, streamed speech and barge-in."""

    FILLERS = FILLERS

    def __init__(self, transport: AudioTransport, stt, tts, vad, s: VoiceSettings,
                 on_event: Optional[Callable[[str, str], None]] = None):
        self.t, self.stt, self.tts, self.vad, self.s = transport, stt, tts, vad, s
        self.on_event = on_event or (lambda kind, text: None)
        self.stats = LoopStats()
        self._carry: Optional[list[np.ndarray]] = None      # speech that interrupted Jarvis
        self._spec: Optional[dict] = None                   # speculative recognition of the last utterance
        self._silence_s = 0.0

    def _frames(self, ms: int) -> int:
        return max(1, int(ms / 1000 / FRAME_S))

    def _speculate(self, audio: np.ndarray, hint: Optional[str]) -> dict:
        spec: dict = {"result": None}

        def run():
            spec["result"] = self.stt.transcribe(audio, hint=hint)
        spec["thread"] = threading.Thread(target=run, daemon=True)
        spec["thread"].start()
        return spec

    def listen(self, hint: Optional[str] = None) -> Optional[np.ndarray]:
        """One owner utterance (16 kHz), None when the line closed or nobody spoke for idle_timeout_s.
        Recognition of the utterance-so-far starts after `speculate_after_ms` of silence; if the owner speaks
        again the guess is discarded."""
        s = self.s
        start_n, end_n = self._frames(s.start_ms), self._frames(s.end_silence_ms)
        spec_n = self._frames(s.speculate_after_ms)
        pre: list[np.ndarray] = []
        speech: list[np.ndarray] = list(self._carry or [])
        self._carry, self._spec = None, None
        voiced, silent, idle = (start_n if speech else 0), 0, 0
        while True:
            f = self.t.read()
            if f is None:
                self._silence_s = silent * FRAME_S
                return np.concatenate(speech) if speech and voiced >= start_n else None
            p = self.vad(f)
            if voiced < start_n:                                  # not started yet
                pre = (pre + [f])[-self._frames(300):]
                voiced = voiced + 1 if p >= s.vad_threshold else 0
                idle += 1
                if voiced >= start_n:
                    speech = pre[:]
                elif idle * FRAME_S > s.idle_timeout_s:
                    return None
                continue
            speech.append(f)
            if p < s.vad_threshold - 0.15:
                silent += 1
                if silent == spec_n and self._spec is None:
                    self._spec = self._speculate(np.concatenate(speech), hint)
            else:
                silent, self._spec = 0, None                      # owner went on: the guess is stale
            if silent >= end_n or len(speech) * FRAME_S > s.max_utterance_s:
                self._silence_s = silent * FRAME_S
                return np.concatenate(speech)

    def recognise(self, audio: np.ndarray, hint: Optional[str]) -> tuple[Transcript, bool]:
        spec, self._spec = self._spec, None
        if spec is not None:
            spec["thread"].join()
            if spec["result"] is not None:
                return spec["result"], True
        return self.stt.transcribe(audio, hint=hint), False

    def speak(self, reply: Union[Reply, str], lang: Optional[str] = None, timing: Optional[TurnTiming] = None,
              t_ready: Optional[float] = None) -> bool:
        """Speak a reply (plain text or a stream of sentences). Synthesis runs in a background thread one sentence
        ahead of playback. True if it finished, False if the owner interrupted (their speech is kept for the next
        turn). While a streamed answer is still being prepared the owner can already interrupt."""
        if isinstance(reply, str):
            reply = Reply(reply, lang or self.s.default_language)
        lang = reply.language
        chunks: Iterator[str] = reply.stream if reply.stream is not None else iter(sentences(reply.text))
        audio_q: "queue.Queue" = queue.Queue(maxsize=1)           # synthesis stays one sentence ahead
        cancel = threading.Event()
        said: list[str] = []

        def hand_over(item) -> None:
            while not cancel.is_set():
                try:
                    audio_q.put(item, timeout=0.05)
                    return
                except queue.Full:
                    continue

        def produce():
            try:
                for sentence in chunks:
                    sentence = sentence.strip()
                    if cancel.is_set() or not sentence:
                        continue                                  # interrupted: drain the source, say nothing more
                    said.append(sentence)
                    hand_over((sentence, *self.tts.synthesize(sentence, lang)))
            finally:
                hand_over(None)
        producer = threading.Thread(target=produce, daemon=True)
        producer.start()
        barge_n = self._frames(self.s.barge_in_ms)
        heard: list[np.ndarray] = []
        voiced, done, started, filler, finished = 0, False, False, False, True
        t0 = time.perf_counter()
        while True:
            if not done and not self.t.playing():                # next sentence once the current one ends
                try:
                    item = audio_q.get_nowait()
                    if item is None:
                        done = True
                    else:
                        if not started and timing is not None and t_ready is not None:
                            timing.first_audio_s = round(time.perf_counter() - t_ready, 3)
                        started = True
                        self.t.play(item[1], item[2])
                except queue.Empty:
                    pass
            if done and not self.t.playing():
                break
            if reply.thinking and not (started or filler or done) and time.perf_counter() - t0 > self.s.filler_after_s:
                filler = True                                     # never instead of the answer, only before it
                self.stats.fillers += 1
                note = FILLERS.get(lang, FILLERS["tr"])[self.stats.turns % 2]
                self.stats.spoken.append((lang, note))
                self.on_event("jarvis", note)
                a, sr = self.tts.synthesize(note, lang)
                self.t.play(a, sr)
            f = self.t.read()
            if f is None:
                cancel.set()
                break
            p = self.vad(f)
            heard = (heard + [f])[-self._frames(600):]
            voiced = voiced + 1 if p >= self.s.barge_in_threshold else 0
            if voiced >= barge_n:
                cancel.set()
                self.t.stop_playback()
                self.stats.interruptions += 1
                self.on_event("interrupted", said[-1] if said else "")
                self._carry, finished = heard, False
                break
        if finished:
            producer.join()                                       # an interrupted stream drains in the background
        text = " ".join(said) if reply.stream is not None else reply.text
        self.stats.spoken.append((lang, text))
        self.on_event("jarvis", text)
        return finished

    def run(self, responder: Responder, max_turns: Optional[int] = None) -> LoopStats:
        self.vad.reset()
        warm = responder.prepare() if hasattr(responder, "prepare") else None
        warm_th = threading.Thread(target=warm, daemon=True) if warm else None
        if warm_th:
            warm_th.start()                                       # Claude starts while Jarvis greets
        try:
            first = responder.opening()
            if first:
                self.speak(first)
                if first.end:
                    return self.stats
            while max_turns is None or self.stats.turns < max_turns:
                hint = getattr(responder, "lang", self.s.default_language)
                audio = self.listen(hint)
                if audio is None:
                    break
                t_end = time.perf_counter()
                tr, spec = self.recognise(audio, hint)
                t_ready = time.perf_counter()
                if not tr.text:
                    continue
                timing = TurnTiming(end_of_speech_s=round(self._silence_s, 3), stt_wait_s=round(t_ready - t_end, 3),
                                    stt_s=round(tr.seconds, 3), speculative=spec)
                self.stats.turns += 1
                self.stats.heard.append(tr)
                self.on_event("owner", f"[{tr.language}] {tr.text}")
                if warm_th:
                    warm_th.join()
                    warm_th = None
                reply = responder.handle(tr)
                self.speak(reply, timing=timing, t_ready=t_ready)
                timing.total_s = round(timing.end_of_speech_s + timing.stt_wait_s + timing.first_audio_s, 3)
                self.stats.timings.append(timing)
                if reply.end:
                    break
        finally:
            if warm_th:
                warm_th.join()
            if hasattr(responder, "close"):
                responder.close()
        return self.stats


def open_engines(s: VoiceSettings):
    """(stt, tts, vad) from local models, warmed; VoiceError names what is missing."""
    miss = missing_models(s)
    if miss:
        raise VoiceError("ses modelleri eksik: " + "; ".join(miss) + " (python jarvis.py voice-setup --download)")
    return WhisperSTT(s), VoiceSet(s), SileroVad()
