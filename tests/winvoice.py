"""Test helper: native-speaker stand-ins for the owner's voice, from Windows' own OneCore voices (Tolga for
Turkish, Mark/David for English), rendered to 16 kHz WAV through PowerShell + WinRT. Windows only."""
from __future__ import annotations
import hashlib
import json
import os
import subprocess
import tempfile
import wave
from pathlib import Path

import numpy as np

CACHE = Path(tempfile.gettempdir()) / "jarvis-test-winvoice"

PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
$null = [Windows.Storage.Streams.DataReader, Windows.Storage.Streams, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | ? { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $t) { $task = $asTask.MakeGenericMethod($t).Invoke($null, @($op)); $task.Wait(-1) | Out-Null; $task.Result }
$s = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
$jobs = Get-Content -Raw -Encoding UTF8 $args[0] | ConvertFrom-Json
foreach ($j in $jobs) {
  $s.Voice = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices | ? { $_.DisplayName -like "*$($j.voice)*" } | Select-Object -First 1
  $stream = Await ($s.SynthesizeTextToStreamAsync($j.text)) ([Windows.Media.SpeechSynthesis.SpeechSynthesisStream])
  $reader = New-Object Windows.Storage.Streams.DataReader($stream.GetInputStreamAt(0))
  $n = Await ($reader.LoadAsync([uint32]$stream.Size)) ([uint32])
  $bytes = New-Object byte[] $n; $reader.ReadBytes($bytes)
  [IO.File]::WriteAllBytes($j.path, $bytes)
}
"""

VOICES = {"tr": "Tolga", "en": "Mark"}


def available() -> bool:
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-ChildItem 'HKLM:\\SOFTWARE\\Microsoft\\Speech_OneCore\\Voices\\Tokens' | "
                              "% { (Get-ItemProperty $_.PSPath).'(default)' }"],
                             capture_output=True, text=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return all(v in out for v in VOICES.values())


def _path(lang: str, text: str) -> Path:
    return CACHE / f"{lang}-{hashlib.sha256(text.encode()).hexdigest()[:16]}.wav"


def render(items: list[tuple[str, str]]) -> None:
    """Render every (lang, text) not cached yet, in one PowerShell call."""
    CACHE.mkdir(parents=True, exist_ok=True)
    jobs = [{"voice": VOICES[l], "text": t, "path": str(_path(l, t))} for l, t in items if not _path(l, t).exists()]
    if not jobs:
        return
    jf = CACHE / "jobs.json"
    jf.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
    script = CACHE / "render.ps1"
    script.write_text(PS, encoding="utf-8-sig")
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script), str(jf)],
                   check=True, capture_output=True, timeout=300)


def speech(lang: str, text: str) -> np.ndarray:
    """16 kHz float32 of `text` spoken by the native Windows voice for `lang`."""
    p = _path(lang, text)
    if not p.exists():
        render([(lang, text)])
    with wave.open(str(p)) as w:
        sr, ch = w.getframerate(), w.getnchannels()
        a = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0
    a = a.reshape(-1, ch).mean(1)
    if sr != 16000:
        a = np.interp(np.linspace(0, len(a) - 1, int(len(a) * 16000 / sr)), np.arange(len(a)), a).astype(np.float32)
    return a
