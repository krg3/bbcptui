"""Runs the watcher in the background, starting at every login."""

import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from importlib.util import find_spec
from pathlib import Path

from .. import debug, system
from ..remote import command_error

ROOT = Path(__file__).resolve().parent.parent.parent
LABEL = "io.github.krg3.bbcptui.watch"
AGENT = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
UNIT = Path.home() / ".config" / "systemd" / "user" / "bbcptui-watch.service"
# The task of Windows' Task Scheduler.
TASK = "bbcptui\\Watcher"
# In the Mac app, one program does everything and this picks the watcher.
SWITCH = "--watcher"


def settings_folder():
    return Path.home() / ".config" / "bbcptui"


def state_folder():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "bbcptui"


def log_path():
    return state_folder() / "watch.log"


def program():
    """The command that starts the watcher."""
    if getattr(sys, "frozen", False):
        if sys.executable.startswith("/Volumes/") or "/AppTranslocation/" in sys.executable:
            raise OSError("Move bbcp to the Applications folder and open it there first. "
                          "A disk image is gone after a restart.")
        return [sys.executable, SWITCH, "run"]
    if system.WINDOWS:
        # pythonw.exe, which opens no console window.
        python = Path(sys.executable)
        quiet = python.with_name("pythonw.exe")
        return [str(quiet if quiet.exists() else python), "-I", "-m", "bbcptui_app.watch", "run"]
    private = ROOT / ".venv" / "bin" / "python"
    python = sys.executable
    if not has_watchdog() and private.exists():
        python = str(private)
    return [python, str(ROOT / "bbcp-watch"), "run"]


def update_unit():
    """Point a unit that an earlier version wrote at bbcp-watch, which used to
    be called bbcptui-watch, and restart the watcher with it. Returns whether
    there was one to change."""
    if system.WINDOWS or sys.platform == "darwin":
        return False
    old, new = quote(str(ROOT / "bbcptui-watch")), quote(str(ROOT / "bbcp-watch"))
    try:
        text = UNIT.read_text()
    except OSError:
        return False
    if old not in text or not (ROOT / "bbcp-watch").exists():
        return False
    UNIT.write_text(text.replace(old, new))
    debug.LOG.debug("Pointed %s at %s", UNIT, new)
    if manager() == "systemd":
        call("systemctl", "--user", "daemon-reload")
        call("systemctl", "--user", "restart", UNIT.name)
    return True


def has_watchdog():
    return find_spec("watchdog") is not None


class Lock:
    """Held while the watcher runs, so that there is only one."""

    def __init__(self):
        folder = state_folder()
        folder.mkdir(parents=True, exist_ok=True)
        self.file = open(folder / "watch.lock", "a+")  # noqa: SIM115

    def take(self):
        if not system.lock(self.file):
            self.file.close()
            return False
        self.file.seek(0)
        self.file.truncate()
        self.file.write(str(os.getpid()))
        self.file.flush()
        return True

    def holder(self):
        """The process that runs, or None."""
        if self.take():
            self.file.seek(0)
            self.file.truncate()
            self.file.close()
            return None
        with suppress(OSError, ValueError):
            return int((state_folder() / "watch.lock").read_text())
        return None


def running():
    return Lock().holder()


def status():
    """What the watcher saved about itself, or None if it does not run."""
    pid = running()
    if not pid:
        return None
    with suppress(OSError, ValueError):
        state = json.loads((state_folder() / "watch.json").read_text(encoding="utf-8"))
        if state["pid"] == pid:
            return state
    return {"pid": pid, "watches": {}, "current": None, "problem": "", "notice_problem": "", "started": 0}


def manager():
    """What starts programs at login here, or an empty text."""
    if sys.platform == "darwin":
        return "launchd"
    if system.WINDOWS:
        return "Task Scheduler"
    if shutil.which("systemctl") and os.environ.get("XDG_RUNTIME_DIR"):
        with suppress(OSError, subprocess.SubprocessError):
            state = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True,
                                   timeout=10).stdout.strip()
            if state in ("running", "degraded", "starting", "initializing"):
                return "systemd"
    return ""


def call(*command):
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                            **({"creationflags": subprocess.CREATE_NO_WINDOW} if system.WINDOWS else {}))
    debug.command("here", " ".join(command), result)
    if result.returncode:
        raise OSError(f"{' '.join(command[:2])}: {command_error(result)}")


def quote(word):
    """Quote a word for a systemd unit."""
    return '"' + word.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


def xml(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def task(command):
    """A task that starts the watcher when this user logs in, and again after
    it failed. Users may make such tasks for themselves without being admins."""
    user = system.account()
    arguments = subprocess.list2cmdline(command[1:])
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Sends new files of watched folders to servers with bbcp</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{xml(user)}</UserId>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{xml(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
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
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>999</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{xml(command[0])}</Command>
      <Arguments>{xml(arguments)}</Arguments>
      <WorkingDirectory>{xml(str(Path.home()))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def has_task():
    return subprocess.run(["schtasks", "/Query", "/TN", TASK], stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=60, creationflags=subprocess.CREATE_NO_WINDOW).returncode == 0


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def start():
    """Start the watcher now and at every login. Returns how."""
    command, kind = program(), manager()
    state_folder().mkdir(parents=True, exist_ok=True)
    stop()
    if kind == "launchd":
        # The PATH of launchd lacks programs that people install, such as one
        # that prints the mail password.
        environment = {"PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"), "BBCPTUI_SERVICE": "1"}
        write(AGENT, plistlib.dumps({
            "Label": LABEL, "ProgramArguments": command, "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 15,
            "EnvironmentVariables": environment, "WorkingDirectory": "/",
            "StandardOutPath": "/dev/null", "StandardErrorPath": str(state_folder() / "watch-crash.log"),
        }))
        domain = f"gui/{os.getuid()}"
        call("launchctl", "enable", f"{domain}/{LABEL}")
        try:
            call("launchctl", "bootstrap", domain, str(AGENT))
        except OSError:
            # It can take a moment until the previous one is gone.
            time.sleep(2)
            call("launchctl", "bootstrap", domain, str(AGENT))
    elif kind == "Task Scheduler":
        definition = state_folder() / "watch-task.xml"
        write(definition, task(command).encode("utf-16"))
        call("schtasks", "/Create", "/TN", TASK, "/XML", str(definition), "/F")
        call("schtasks", "/Run", "/TN", TASK)
    elif kind == "systemd":
        write(UNIT, f"""[Unit]
Description=Send new files of watched folders to servers with bbcp

[Service]
ExecStart={" ".join(map(quote, command))}
Environment=BBCPTUI_SERVICE=1
Restart=always
RestartSec=15

[Install]
WantedBy=default.target
""".encode())
        call("systemctl", "--user", "daemon-reload")
        call("systemctl", "--user", "enable", "--now", UNIT.name)
    else:
        with open(state_folder() / "watch-crash.log", "wb") as errors:
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=errors, stderr=errors, cwd=os.path.expanduser("~"),
                             **system.POPEN)
    for _ in range(100):
        if running():
            return kind
        time.sleep(0.1)
    detail = ""
    with suppress(OSError):
        detail = (state_folder() / "watch-crash.log").read_text(errors="replace").strip().splitlines()[-1]
    raise OSError(f"The watcher did not start. {detail or f'See {log_path()}'}")


def stop():
    """Stop the watcher, also for the next logins. Returns whether it ran."""
    pid = running()
    if AGENT.exists() and sys.platform == "darwin":
        with suppress(OSError):
            call("launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}")
        AGENT.unlink(missing_ok=True)
    if system.WINDOWS:
        with suppress(OSError, subprocess.SubprocessError):
            if has_task():
                call("schtasks", "/Delete", "/TN", TASK, "/F")
        if pid and running() == pid:
            # Windows has no signals. The watcher looks for a file instead.
            system.send_request(state_folder(), "stop")
            for _ in range(100):
                if not running():
                    return True
                time.sleep(0.1)
            with suppress(OSError):
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=30,
                               creationflags=subprocess.CREATE_NO_WINDOW)
    if UNIT.exists() and manager() == "systemd":
        with suppress(OSError):
            call("systemctl", "--user", "disable", "--now", UNIT.name)
        UNIT.unlink(missing_ok=True)
        with suppress(OSError):
            call("systemctl", "--user", "daemon-reload")
    if pid and running() == pid and not system.WINDOWS:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    for _ in range(100):
        if not running():
            return pid is not None
        time.sleep(0.1)
    raise OSError(f"The watcher (process {pid}) does not stop")


def retry():
    """Let the watcher try everything again that it waits with."""
    pid = running()
    if not pid:
        raise OSError("The watcher does not run")
    if system.WINDOWS:
        system.send_request(state_folder(), "retry")
    else:
        os.kill(pid, signal.SIGHUP)
