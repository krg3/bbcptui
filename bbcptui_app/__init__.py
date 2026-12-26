import argparse
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from . import debug, release, system
from .history import History
from .preferences import Config
from .remote import CONNECTIONS
from .transfers import Location, TransferQueue

ROOT = Path(__file__).resolve().parent.parent


def find_binary(name):
    if name:
        return shutil.which(name)
    candidates = [
        *([ROOT / "bbcp.exe"] if system.WINDOWS else []), ROOT / "bbcp", ROOT / "bin/bbcp", ROOT / "bbcp-rs/target/release/bbcp", *sorted(ROOT.glob("vendor/bbcp/bin/*/bbcp")),
    ]
    found = next((str(path) for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)
    return found or shutil.which("bbcp")


def main():
    parser = argparse.ArgumentParser(description="Copy files to and from servers with bbcp.")
    parser.add_argument("left", nargs="?", default=".", help="local folder")
    parser.add_argument("right", nargs="?", help="user@host:/folder to connect to, or a second local folder")
    parser.add_argument("--gui", action="store_true", help="open a window instead of using the terminal")
    parser.add_argument("--toolkit", choices=("qt", "gtk"), help="for --gui, instead of the one that suits the desktop")
    parser.add_argument("--no-mouse", action="store_true", help="leave the mouse to the terminal")
    parser.add_argument("--no-remote-install", action="store_true",
                        help="check for bbcp on servers without installing it")
    parser.add_argument("--bbcp", help="path or command name for the bbcp executable")
    parser.add_argument("--debug", action="store_true",
                        help="log logins, commands, and bbcp output to debug.log in the state folder")
    parser.add_argument("--version", action="store_true", help="show the version and stop")
    args = parser.parse_args()
    if args.version:
        print(f"bbcptui {release.version()}")
        return
    debug.setup(enabled=args.debug)
    if args.gui and args.left == "." and (os.getcwd() == "/" or system.WINDOWS):
        # Programs opened from a desktop start in a folder nobody chose.
        args.left = str(Path.home())
    left = Location.parse(args.left)
    if left.host:
        parser.error("The first argument is the local folder. Put the server second.")
    if not os.path.isdir(left.path):
        parser.error(f"Not a folder: {left.path}")
    right = Location.parse(args.right) if args.right else None
    if right and not right.host and not os.path.isdir(right.path):
        parser.error(f"Not a folder: {right.path}")
    toolkit = None
    if args.gui:
        from . import gui

        toolkit = gui.choose(args.toolkit)
    binary = find_binary(args.bbcp)
    if not binary:
        parser.error("bbcp executable not found. Run make or provide --bbcp.")
    settings = Path.home() / ".config" / "bbcptui"
    config = Config(settings / "bbcptui.conf")
    debug.set_enabled(config.preferences.debug_log)
    debug.LOG.debug("bbcptui %s, bbcp is %s", release.version(), binary)
    if not system.WINDOWS:
        from .watch import service

        try:
            service.update_unit()
        except (OSError, subprocess.SubprocessError) as error:
            debug.LOG.debug("Could not update the watcher's unit: %s", error)
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    history = History(state / "bbcptui" / "history.jsonl")
    queue = TransferQueue(os.path.abspath(binary), allow_remote_install=not args.no_remote_install)

    def stop(*_):
        if toolkit is None:
            sys.exit(1)
        # A window would go on after an exception, so clean up right here.
        queue.close()
        CONNECTIONS.close()
        os._exit(1)

    # Closing the terminal window must still stop transfers and connections.
    hang_up = [signal.SIGHUP] if hasattr(signal, "SIGHUP") else []
    for number in (*hang_up, signal.SIGTERM, *([signal.SIGINT] if toolkit else [])):
        signal.signal(number, stop)
    try:
        if toolkit:
            from .gui.common import ViewState

            toolkit.main(left, right, queue, config, history, ViewState(settings / "gui.json"))
            return
        import curses

        from .app import App

        curses.wrapper(
            lambda window: App(window, left, right, queue, config, history, mouse_enabled=not args.no_mouse).run()
        )
    except KeyboardInterrupt:
        pass
    finally:
        queue.close()
        CONNECTIONS.close()
