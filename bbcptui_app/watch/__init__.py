"""The program that sends new files of watched folders to servers."""

import _thread
import argparse
import getpass
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
from contextlib import suppress

from .. import debug, system
from ..panel import format_size
from ..preferences import Config, FieldError
from ..tasks import ERRORS
from . import mail, service, services
from .settings import BLANK_WATCH, IGNORE, PORTS, SECURITY, WHEN, Notices, Watch, WatchConfig

MISSING = """The watcher needs the Python package watchdog:

  Debian, Ubuntu   sudo apt install python3-watchdog
  Fedora           sudo dnf install python3-watchdog
  Arch             sudo pacman -S python-watchdog
  macOS, others    make watch-env"""


def config():
    return WatchConfig(service.settings_folder() / "watch.conf")


def run(arguments):
    """Watch until a signal arrives."""
    if not service.has_watchdog():
        private = service.ROOT / ".venv" / "bin" / "python"
        if private.exists() and os.path.realpath(sys.prefix) != os.path.realpath(service.ROOT / ".venv"):
            os.execv(private, [str(private), *sys.argv])
        sys.exit(f"bbcp-watch: {MISSING}")
    from .. import find_binary
    from .daemon import LOG, Daemon, Stop

    binary = find_binary(arguments.bbcp)
    if not binary:
        sys.exit("bbcp-watch: bbcp executable not found. Run make or provide --bbcp.")
    lock = service.Lock()
    if not lock.take():
        sys.exit("bbcp-watch: it runs already")
    # pythonw.exe has no stderr at all.
    in_background = bool(os.environ.get("BBCPTUI_SERVICE")) or not (sys.stderr and sys.stderr.isatty())
    handler = (logging.handlers.RotatingFileHandler(service.log_path(), maxBytes=1 << 20, backupCount=3, encoding="utf-8",
                                                    errors="backslashreplace")
               if in_background else logging.StreamHandler())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S"))
    LOG.addHandler(handler)
    LOG.setLevel(logging.DEBUG if arguments.verbose or debug.requested() else logging.INFO)
    # What the app's modules log goes to the same file.
    debug.setup(enabled=arguments.verbose, handler=handler)

    def stop(*_):
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, signal.SIG_IGN)
        raise Stop

    daemon = Daemon(os.path.abspath(binary), service.settings_folder(), service.state_folder())

    def again(*_):
        daemon.again = True
        daemon.wake.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if system.WINDOWS:
        def request(name):
            if name == "retry":
                again()
            else:
                # Runs stop() in the main thread, which wake lets go on.
                _thread.interrupt_main(signal.SIGTERM)
                daemon.wake.set()

        system.on_requests(service.state_folder(), ["stop", "retry"], request)
    else:
        signal.signal(signal.SIGHUP, again if in_background else stop)
    LOG.info("Started")
    try:
        daemon.run()
    except Stop:
        LOG.info("Stopped")
    except Exception:
        LOG.exception("Stopped by a mistake in the program")
        raise


def find(settings, name):
    for watch in settings.watches:
        if watch.name.casefold() == name.casefold():
            return watch
    raise ValueError(f"There is no watched folder called “{name}”. Run “bbcp-watch list”.")


def notice():
    if not service.running():
        print("The watcher does not run. Start it with: bbcp-watch start")


def add(arguments):
    settings = config()
    login, colon, remote = arguments.destination.partition(":")
    sites = Config(service.settings_folder() / "bbcptui.conf").preferences.servers
    site = next((site for site in sites if site.name.casefold() == login.casefold()), None)
    if not colon:
        raise ValueError("Enter the destination as user@host:/folder, or as the name of a site and :/folder")
    if not os.path.isdir(arguments.folder):
        raise ValueError(f"Not a folder: {arguments.folder}")
    yes = {True: "yes", False: "no"}
    watch = Watch.from_form({
        **BLANK_WATCH, "name": arguments.name or "", "folder": os.path.abspath(arguments.folder),
        "login": site.login if site else login, "remote": remote, "move": yes[arguments.move],
        "overwrite": yes[arguments.overwrite], "existing": yes[arguments.existing], "wait": str(arguments.wait),
        "speed_limit": arguments.limit or "", "ignore": ", ".join((*IGNORE, *arguments.ignore)),
    })
    settings.update(watches=(*settings.watches, watch))
    print(f"Added “{watch.name}”: {'moves' if watch.move else 'copies'} new files to {watch.login}:{watch.remote}")
    if not watch.existing:
        print("Files that are in the folder already stay as they are.")
    notice()


def remove(arguments):
    settings = config()
    watch = find(settings, arguments.name)
    settings.update(watches=[other for other in settings.watches if other is not watch])
    print(f"Removed “{watch.name}”. No files were deleted.")


def pause(arguments):
    settings = config()
    watch = find(settings, arguments.name)
    settings.set_paused(watch, arguments.command == "pause")
    print(f"{'Paused' if arguments.command == 'pause' else 'Resumed'} “{watch.name}”.")


def describe(watch):
    details = [f"{'moves' if watch.move else 'copies'} to {watch.login}:{watch.remote}"]
    if watch.paused:
        details.insert(0, "paused")
    if watch.overwrite:
        details.append("replaces files")
    if watch.speed_limit:
        details.append(f"limit {format_size(watch.speed_limit)}/s")
    return ", ".join(details)


def show(_=None):
    settings, state = config(), service.status()
    print(f"The watcher runs (process {state['pid']})." if state else "The watcher does not run.")
    for problem in (state or {}).get("problem"), (state or {}).get("notice_problem"):
        if problem:
            print(f"Problem: {problem}")
    for watch in settings.watches:
        print(f"\n{watch.name}\n  {watch.folder} {describe(watch)}")
        now = (state or {}).get("watches", {}).get(watch.key)
        if now:
            current = state["current"] if state["current"] and state["current"]["watch"] == watch.key else None
            if current:
                share = f" {current['fraction']:.0%}" if current["fraction"] is not None else ""
                print(f"  {current['state']}{share}: {current['name']} at {format_size(current['speed'])}/s")
            print(f"  {now['waiting']} waiting, {format_size(now['size'])}" if now["waiting"] else "  Nothing is waiting")
            if now["problem"]:
                print(f"  Problem: {now['problem']}")
    if not settings.watches:
        print("No folders are watched. Add one with: bbcp-watch add FOLDER user@host:/folder")


def change_mail(arguments):
    settings = config()
    form = settings.notices.form
    for name in ("sender", "to", "server", "port", "security", "user", "when", "password_command"):
        value = getattr(arguments, name)
        if value is not None:
            form[name] = value
    if arguments.password_command is not None:
        form["password"] = ""
    elif arguments.user is not None or arguments.password:
        form["password_command"] = ""
        # Not an argument, because others could see that in the list of processes.
        form["password"] = (getpass.getpass("Password for the mail server: ") if sys.stdin.isatty()
                            else sys.stdin.readline().rstrip("\n")) if form["user"] else ""
    form["enabled"] = "no" if arguments.off else "yes"
    settings.update(notices=Notices.from_form(form))
    now = settings.notices
    if not now.enabled:
        print("Mail is off.")
        return
    print(f"Mail goes from {now.sender} to {', '.join(now.to)} through {now.server}:{now.actual_port} ({now.security}).")
    print("Try it with: bbcp-watch test")


def change_services(arguments):
    settings = config()
    form = settings.notices.form
    if arguments.address or arguments.off:
        form["services"] = " ".join(arguments.address)
        notices = Notices.from_form(form)
        services.check(notices.services)
        settings.update(notices=notices)
    number = len(settings.notices.services)
    print(f"Reports also go to {number} other service{'' if number == 1 else 's'}." if number else "No other services are used.")


def test(_):
    settings = config().notices
    if not settings.enabled and not settings.services:
        raise ValueError("No notifications are set up. See: bbcp-watch email --help, and bbcp-watch services --help")
    if settings.enabled:
        mail.send(settings, mail.example())
        print(f"Sent a test mail to {', '.join(settings.to)}.")
    if settings.services:
        services.send(settings, mail.example())
        print(f"Sent a test through {len(settings.services)} other service(s).")


def start(_):
    if not service.has_watchdog() and not (service.ROOT / ".venv" / "bin" / "python").exists():
        raise OSError(MISSING)
    kind = service.start()
    print("The watcher runs" + (", and starts at every login." if kind else " until the next restart. "
                                "There is no systemd here that could start it at login."))
    if kind == "Task Scheduler":
        print(f"Task Scheduler has it as {service.TASK}.")
    if kind == "systemd":
        print("To keep it running while you are logged out: loginctl enable-linger")


def stop(_):
    print("Stopped." if service.stop() else "It was not running.")


def log(arguments):
    try:
        lines = service.log_path().read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        lines = []
    print("\n".join(lines[-arguments.lines:]) or "The log is empty.")


def retry(_):
    service.retry()
    print("Trying again.")


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="bbcp-watch", description="Send new files of watched folders to servers with bbcp.")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    def command(name, work, text, *names):
        one = commands.add_parser(name, help=text, description=text)
        one.set_defaults(work=work)
        for positional in names:
            one.add_argument(positional)
        return one

    command("start", start, "run in the background, now and after every login")
    command("stop", stop, "stop running in the background")
    command("status", show, "show the watched folders and what happens")
    command("list", show, "the same as status")
    one = command("add", add, "watch a folder", "folder")
    one.add_argument("destination", help="user@host:/folder, or the name of a site and :/folder")
    one.add_argument("--name", help="what to call it, instead of the name of the folder")
    one.add_argument("--move", action="store_true", help="delete files here after they arrived and were compared")
    one.add_argument("--overwrite", action="store_true", help="replace files that the server has already")
    one.add_argument("--existing", action="store_true", help="also send the files that are in the folder now")
    one.add_argument("--limit", metavar="SPEED", help="such as 10 for 10 MiB/s, or 500K")
    one.add_argument("--wait", type=int, default=10, metavar="SECONDS", help="how long a file must not change first (10)")
    one.add_argument("--ignore", action="append", default=[], metavar="PATTERN", help="names to leave alone, such as *.bak")
    command("remove", remove, "stop watching a folder", "name")
    command("pause", pause, "stop sending from a folder for now", "name")
    command("resume", pause, "go on after a pause", "name")
    command("retry", retry, "try everything again that waits because of a problem")
    one = command("email", change_mail, "set up mail about sent files")
    one.add_argument("--from", dest="sender", metavar="ADDRESS")
    one.add_argument("--to", metavar="ADDRESS", help="several with commas between them")
    one.add_argument("--server", metavar="HOST")
    one.add_argument("--port", help=f"usually {PORTS['STARTTLS']} for STARTTLS and {PORTS['TLS']} for TLS, which are the defaults")
    one.add_argument("--security", choices=SECURITY)
    one.add_argument("--user", help="asks for the password too")
    one.add_argument("--password", action="store_true", help="ask for another password")
    one.add_argument("--password-command", metavar="COMMAND", help="prints the password, so that it is not stored")
    one.add_argument("--when", choices=WHEN, help="mail about everything, or only about problems")
    one.add_argument("--off", action="store_true", help="send no mail")
    one = command("services", change_services, "set up Telegram, ntfy, Slack and others for short reports")
    one.add_argument("address", nargs="*", help="for Apprise, such as ntfy://my-topic. See https://github.com/caronc/apprise/wiki")
    one.add_argument("--off", action="store_true", help="use none")
    command("test", test, "send a test report now")
    one = command("log", log, "show what happened")
    one.add_argument("-n", "--lines", type=int, default=40)
    one = command("run", run, "run right here, for other ways to start it")
    one.add_argument("--bbcp", help="path or command name for the bbcp executable")
    one.add_argument("--verbose", action="store_true", help="log the commands as well")
    arguments = parser.parse_args(arguments)
    with suppress(OSError, subprocess.SubprocessError):
        service.update_unit()
    if not arguments.command:
        parser.print_help()
        return
    try:
        arguments.work(arguments)
    except FieldError as error:
        sys.exit(f"bbcp-watch: {error.field.replace('_', ' ')}: {error}")
    except ERRORS as error:
        sys.exit(f"bbcp-watch: {error}")
