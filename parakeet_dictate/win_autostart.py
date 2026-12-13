"""Start with Windows: a value under HKCU\\...\\Run (per user, no admin rights, and it appears
in Task Manager's Startup tab), plus a scheduled task that relaunches the app within
KEEPALIVE_MINUTES if it stops for any reason other than the user quitting it.

On by default: the first launch turns it on. After that the user's choice (tray menu) is kept
in settings.json, and each launch rewrites the command so it follows the project if it moves.
"""

import logging
import os
import subprocess
import sys
import tempfile
import winreg
from pathlib import Path
from xml.sax.saxutils import escape

log = logging.getLogger("dictate")

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "ParakeetDictate"
TASK_NAME = "Parakeet Dictate keep-alive"
KEEPALIVE_MINUTES = 2

# The defaults would kill the app after 72 h, skip it on battery and run it at low priority.
TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Restarts Parakeet Dictate if it stops.</Description></RegistrationInfo>
  <Triggers><TimeTrigger>
    <Repetition><Interval>PT{minutes}M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>
    <StartBoundary>2026-01-01T00:00:00</StartBoundary>
    <Enabled>true</Enabled>
  </TimeTrigger></Triggers>
  <Principals><Principal id="Author">
    <UserId>{user}</UserId>
    <LogonType>InteractiveToken</LogonType>
    <RunLevel>LeastPrivilege</RunLevel>
  </Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>5</Priority>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{exe}</Command>
    <Arguments>{args}</Arguments>
  </Exec></Actions>
</Task>
"""


def _launch_parts() -> tuple[str, str]:
    """(program, arguments) that start this app with no console window."""
    exe = Path(sys.executable)
    if getattr(sys, "frozen", False):  # packaged build (PyInstaller etc.)
        return str(exe), ""
    pythonw = exe.with_name("pythonw.exe")  # same venv, windowed interpreter
    if not pythonw.exists():
        pythonw = exe
    return str(pythonw), "-m parakeet_dictate"


def launch_command() -> str:
    exe, args = _launch_parts()
    return f'"{exe}" {args}'.strip()


def _schtasks(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["schtasks", *args], capture_output=True, text=True, errors="replace",
        stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW, timeout=30,
    )


def _set_keepalive(on: bool):
    """Create or delete the scheduled task. Failing is logged only: the Run key still works."""
    try:
        current = _schtasks("/Query", "/TN", TASK_NAME, "/XML")
        exists = current.returncode == 0
        if not on:
            if exists:
                r = _schtasks("/Delete", "/TN", TASK_NAME, "/F")
                if r.returncode:
                    log.error("Could not delete the keep-alive task: %s", r.stderr.strip())
            return
        exe, args = _launch_parts()
        exe, args = escape(exe), escape(f"{args} --keepalive".strip())
        if exists and all(
            s in current.stdout
            for s in (f"<Command>{exe}</Command>", f"<Arguments>{args}</Arguments>", f"PT{KEEPALIVE_MINUTES}M")
        ):
            return
        user = escape(f"{os.environ['USERDOMAIN']}\\{os.environ['USERNAME']}")
        with tempfile.TemporaryDirectory() as tmp:
            xml = Path(tmp) / "task.xml"
            xml.write_text(
                TASK_XML.format(minutes=KEEPALIVE_MINUTES, user=user, exe=exe, args=args), encoding="utf-16"
            )
            r = _schtasks("/Create", "/TN", TASK_NAME, "/XML", str(xml), "/F")
        if r.returncode:
            log.error("Could not create the keep-alive task: %s", r.stderr.strip())
        else:
            log.info("Keep-alive task: on (checks every %d min)", KEEPALIVE_MINUTES)
    except (OSError, KeyError, subprocess.SubprocessError):
        log.exception("Could not update the keep-alive task")


def is_enabled() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, VALUE_NAME)
        return True
    except FileNotFoundError:
        return False


def set_enabled(on: bool):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            cmd = launch_command()
            winreg.SetValueEx(k, VALUE_NAME, 0, winreg.REG_SZ, cmd)
            log.info("Start with Windows: on (%s)", cmd)
        else:
            try:
                winreg.DeleteValue(k, VALUE_NAME)
            except FileNotFoundError:
                pass
            log.info("Start with Windows: off")
    _set_keepalive(on)
