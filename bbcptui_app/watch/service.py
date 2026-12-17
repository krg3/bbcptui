"""Runs the watcher in the background, starting at every login."""

import fcntl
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

from ..remote import command_error

ROOT = Path(__file__).resolve().parent.parent.parent
LABEL = "io.github.krg3.bbcptui.watch"
AGENT = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
UNIT = Path.home() / ".config" / "systemd" / "user" / "bbcptui-watch.service"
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
    private = ROOT / ".venv" / "bin" / "python"
    python = sys.executable
    if not has_watchdog() and private.exists():
        python = str(private)
    return [python, str(ROOT / "bbcptui-watch"), "run"]


def has_watchdog():
    return find_spec("watchdog") is not None


class Lock:
    """Held while the watcher runs, so that there is only one."""

    def __init__(self):
        folder = state_folder()
        folder.mkdir(parents=True, exist_ok=True)
        self.file = open(folder / "watch.lock", "a+")  # noqa: SIM115

    def take(self):
        try:
            fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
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
    if shutil.which("systemctl") and os.environ.get("XDG_RUNTIME_DIR"):
        with suppress(OSError, subprocess.SubprocessError):
            state = subprocess.run(["systemctl", "--user", "is-system-running"], capture_output=True, text=True,
                                   timeout=10).stdout.strip()
            if state in ("running", "degraded", "starting", "initializing"):
                return "systemd"
    return ""


def call(*command):
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if result.returncode:
        raise OSError(f"{' '.join(command[:2])}: {command_error(result)}")


def quote(word):
    """Quote a word for a systemd unit."""
    return '"' + word.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$") + '"'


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
            subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=errors, stderr=errors, start_new_session=True, cwd="/")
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
    if UNIT.exists() and manager() == "systemd":
        with suppress(OSError):
            call("systemctl", "--user", "disable", "--now", UNIT.name)
        UNIT.unlink(missing_ok=True)
        with suppress(OSError):
            call("systemctl", "--user", "daemon-reload")
    if pid and running() == pid:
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
    os.kill(pid, signal.SIGHUP)
