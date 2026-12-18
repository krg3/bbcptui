"""A log for finding problems: debug.log in the state folder.

Uncaught errors and the problems that the window reports always go there,
since the window on Windows has no console that would show them. With debug
logging on, from the setting, --debug, or BBCPTUI_DEBUG=1, it also records SSH
logins, the commands run on servers with what they printed, and the bbcp
command lines and output. Programs that bbcp starts inherit BBCPTUI_DEBUG, so
bbcptui-ssh writes ssh.log next to it.
"""

import logging
import logging.handlers
import os
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

LOG = logging.getLogger("bbcptui")
ENVIRONMENT = "BBCPTUI_DEBUG"
FORMAT = "%(asctime)s.%(msecs)03d %(process)d %(threadName)s %(levelname)s %(name)s: %(message)s"
# Loggers of the libraries that are worth seeing.
LIBRARIES = ("paramiko",)
# Whether --debug or the environment turned it on, which the setting cannot undo.
forced = False


def folder():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "bbcptui"


def requested():
    """Whether the environment asks for debug logging."""
    return os.environ.get(ENVIRONMENT, "") not in ("", "0")


def setup(name="debug.log", enabled=False, handler=None, rotate=True):
    """Write the log to a file in the state folder, or to the handler given.

    Programs that run many times at once, such as bbcptui-ssh, pass rotate=False,
    since only one program can rename a log file.
    """
    global forced
    forced = forced or enabled or requested()
    if handler is None:
        path = folder() / name
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if rotate:
                handler = logging.handlers.RotatingFileHandler(path, maxBytes=4 << 20, backupCount=2, encoding="utf-8",
                                                               errors="backslashreplace", delay=True)
            else:
                if path.exists() and path.stat().st_size > 8 << 20:
                    with suppress(OSError):
                        os.replace(path, path.with_name(path.name + ".old"))
                handler = logging.FileHandler(path, encoding="utf-8", errors="backslashreplace", delay=True)
        except OSError:
            return
        handler.setFormatter(logging.Formatter(FORMAT, "%Y-%m-%d %H:%M:%S"))
    # A log that cannot be written must not disturb the program, or what bbcp
    # reads from bbcptui-ssh.
    logging.raiseExceptions = False
    for logger in (LOG, *map(logging.getLogger, LIBRARIES)):
        logger.addHandler(handler)
    catch_crashes()
    set_enabled(False)


def set_enabled(on):
    """Turn debug logging on or off. It stays on if it was asked for at the start."""
    on = on or forced
    was = enabled()
    LOG.setLevel(logging.DEBUG if on else logging.WARNING)
    for name in LIBRARIES:
        logging.getLogger(name).setLevel(logging.INFO if on else logging.WARNING)
    # For bbcp, and through it bbcptui-ssh.
    if on:
        os.environ[ENVIRONMENT] = "1"
    else:
        os.environ.pop(ENVIRONMENT, None)
    if on and not was:
        LOG.debug("Debug logging is on. Python %s on %s, %s", sys.version.split()[0], sys.platform,
                  " ".join(sys.argv))


def enabled():
    return LOG.isEnabledFor(logging.DEBUG)


def catch_crashes():
    """Log errors that nothing caught, in the main program and in threads."""
    before = sys.excepthook

    def main(kind, error, trace):
        LOG.critical("Uncaught error", exc_info=(kind, error, trace))
        before(kind, error, trace)

    def thread(arguments):
        if arguments.exc_type is not SystemExit:
            LOG.critical("Uncaught error in thread %s", arguments.thread.name if arguments.thread else "?",
                         exc_info=(arguments.exc_type, arguments.exc_value, arguments.exc_traceback))

    if getattr(sys.excepthook, "bbcptui", False):
        return
    main.bbcptui = True
    sys.excepthook = main
    threading.excepthook = thread


def short(data, limit=4000):
    """Text from a program's output for the log, with its end if it is long."""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
    text = text.strip()
    return text if len(text) <= limit else f"[…{len(text) - limit} more] {text[-limit:]}"


def command(where, script, result=None, started=None, error=None):
    """Log a command on a server or here, and how it ended."""
    if not enabled():
        return
    took = f" in {time.monotonic() - started:.2f}s" if started is not None else ""
    shown = short(script, 1500)
    if error is not None:
        LOG.debug("%s: %s\n  failed%s: %r", where, shown, took, error)
    elif result is None:
        LOG.debug("%s: started: %s", where, shown)
    else:
        LOG.debug("%s: %s\n  exit %s%s\n  stdout: %s\n  stderr: %s", where, shown, result.returncode, took,
                  short(result.stdout, 1500) or "-", short(result.stderr) or "-")
