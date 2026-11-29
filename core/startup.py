"""Phase C4: Windows startup through Task Scheduler (brief §12).

`jarvis.py serve` must run in the logged-in user's interactive session: that is where the Claude
profiles, the git checkouts, the Credential Manager entries and the presence signals live. A
Windows service could not see the user's input or desktop, so Jarvis registers a per-user
scheduled task instead:
- trigger: logon of this user only; principal: InteractiveToken, least privilege (no elevation);
- watchdog: a second trigger every 5 minutes while the user is logged on. Measured 2026-10-21 with a disposable
  task: RestartOnFailure does NOT relaunch an action that exits with an error code (a crashed `serve` stayed
  down), so the repetition is what brings a crashed or killed `serve` back; with IgnoreNew and the DB lease a
  running `serve` is never doubled. To stop Jarvis on purpose, disable or remove the task;
- one instance (IgnoreNew); restart on failure (3 times, 1 minute apart; covers a failed launch); no time limit;
- it never wakes the computer and changes no sleep/power policy; on battery it still runs;
- action: the venv's pythonw.exe (no console window) running `jarvis.py serve`.
`serve` itself also refuses to run twice (DB lease), so a manual start cannot double the work.
"""
from __future__ import annotations
import getpass
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

from .config import JARVIS_ROOT
from .procs import NO_WINDOW

TASK_NAME = r"\Jarvis\serve"


def current_user() -> str:
    dom = os.environ.get("USERDOMAIN")
    return f"{dom}\\{getpass.getuser()}" if dom else getpass.getuser()


def pythonw() -> Path:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return w if w.is_file() else exe


def task_xml(user: str, interpreter: Path, root: Path = JARVIS_ROOT, interval_s: int = 30,
             watchdog: str = "PT5M") -> str:
    u, exe, wd = escape(user), escape(str(interpreter)), escape(str(root))
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Jarvis orchestrator loop (jarvis.py serve): recovery, Telegram approvals, usage-limit waits, presence.</Description>
    <URI>{escape(TASK_NAME)}</URI>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{u}</UserId>
      <Delay>PT1M</Delay>
    </LogonTrigger>
    <TimeTrigger>
      <Enabled>true</Enabled>
      <StartBoundary>2026-01-01T00:00:00</StartBoundary>
      <Repetition>
        <Interval>{escape(watchdog)}</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{u}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{exe}</Command>
      <Arguments>jarvis.py serve --interval {int(interval_s)}</Arguments>
      <WorkingDirectory>{wd}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["schtasks", *args], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=60, creationflags=NO_WINDOW)


def install(task_name: str = TASK_NAME, interval_s: int = 30) -> str:
    xml = task_xml(current_user(), pythonw(), interval_s=interval_s).replace(escape(TASK_NAME), escape(task_name))
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / "task.xml"
        f.write_text(xml, encoding="utf-16")
        r = _schtasks("/Create", "/TN", task_name, "/XML", str(f), "/F")
    if r.returncode != 0:
        raise RuntimeError(f"schtasks /Create failed: {(r.stderr or r.stdout).strip()[:300]}")
    return (r.stdout or "").strip()


def remove(task_name: str = TASK_NAME) -> bool:
    r = _schtasks("/Delete", "/TN", task_name, "/F")
    return r.returncode == 0


def status(task_name: str = TASK_NAME) -> dict:
    r = _schtasks("/Query", "/TN", task_name, "/V", "/FO", "LIST")
    if r.returncode != 0:
        return {"installed": False}
    info = {}
    for line in r.stdout.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            info[k.strip()] = v.strip()
    return {"installed": True, "raw": info}
