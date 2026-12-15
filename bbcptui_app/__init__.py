import argparse
import curses
import os
import shutil
import signal
import sys
from pathlib import Path

from .history import History
from .preferences import Config
from .remote import CONNECTIONS
from .transfers import Location, TransferQueue

ROOT = Path(__file__).resolve().parent.parent


def find_binary(name):
    if name:
        return shutil.which(name)
    candidates = [
        ROOT / "bbcp", ROOT / "bbcp-rs/target/release/bbcp", *sorted(ROOT.glob("vendor/bbcp/bin/*/bbcp")),
    ]
    found = next((str(path) for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)
    return found or shutil.which("bbcp")


def main():
    parser = argparse.ArgumentParser(description="Copy files to and from servers with bbcp.")
    parser.add_argument("left", nargs="?", default=".", help="local folder")
    parser.add_argument("right", nargs="?", help="user@host:/folder to connect to, or a second local folder")
    parser.add_argument("--no-mouse", action="store_true", help="leave the mouse to the terminal")
    parser.add_argument("--no-remote-install", action="store_true",
                        help="check for bbcp on servers without installing it")
    parser.add_argument("--bbcp", help="path or command name for the bbcp executable")
    args = parser.parse_args()
    left = Location.parse(args.left)
    if left.host:
        parser.error("The first argument is the local folder. Put the server second.")
    if not os.path.isdir(left.path):
        parser.error(f"Not a folder: {left.path}")
    right = Location.parse(args.right) if args.right else None
    if right and not right.host and not os.path.isdir(right.path):
        parser.error(f"Not a folder: {right.path}")
    binary = find_binary(args.bbcp)
    if not binary:
        parser.error("bbcp executable not found. Run make or provide --bbcp.")
    # Importing curses code later keeps --help working without a terminal.
    from .app import App

    config = Config(Path.home() / ".config" / "bbcptui" / "bbcptui.conf")
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    history = History(state / "bbcptui" / "history.jsonl")
    # Closing the terminal window must still stop transfers and connections.
    for number in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(number, lambda *_: sys.exit(1))
    queue = TransferQueue(os.path.abspath(binary), allow_remote_install=not args.no_remote_install)
    try:
        curses.wrapper(
            lambda window: App(window, left, right, queue, config, history, mouse_enabled=not args.no_mouse).run()
        )
    except KeyboardInterrupt:
        pass
    finally:
        queue.close()
        CONNECTIONS.close()
