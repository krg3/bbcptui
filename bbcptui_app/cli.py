"""bbcp-cli: copy with bbcp from the command line, the way scp does.

    bbcp-cli [options] source ... target

Sources and the target are local paths or [user@]host:path, where host can
also be the name of a site saved in bbcptui. What the options leave open comes
from the app's settings. bbcp-cli logs in once, lets bbcp use that login, and
puts bbcp on servers that do not have it.
"""

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from . import debug, release, system
from .panel import format_size
from .preferences import Config, Preferences, parse_speed
from .remote import CONNECTIONS, HostKeyProblem, RemoteBBCP, bbcp_ssh, command_error, run_script
from .transfers import CHECKSUM, COMPRESSION_LEVEL, DRIVE, HOST, RESTART_FOLDER, UNITS, WINDOW, local_restart_folder

PROGRAM = "bbcp-cli"
MOST_STREAMS = 64
# What was found about the bbcp of a server holds as long as the login stays
# open. See SharedConnections.log_in.
CHECK_LIFETIME = 600
EXECUTABLES = ("~/.bbcp", "bbcp")
GLOB = re.compile(r"[*?[]")
# Turns paths on a server into absolute ones, with wildcards expanded. bbcp
# keeps the folders of a relative path at the target, where scp keeps only the
# name. The paths come one per line, relative to the home folder.
EXPAND = r"""cd || exit 1
IFS=
while read -r pattern; do
    set -- $pattern
    for path; do
        case $path in /*) ;; *) path=$PWD/$path;; esac
        printf '%s\n' "$path"
    done
done"""
PROGRESS = re.compile(r"bbcp: \S+ \S+ +(?:(\d+)%|not) done; ([\d.]+) ([KMGT]?)B/s(?:, avg ([\d.]+) ([KMGT]?)B/s)?")
TOTAL = re.compile(r"bbcp: Copying (\d+) files?")
FILE_DONE = re.compile(r"File .+ (?:created; \d+ bytes at|copy appears to have completed)")
# What bbcp prints with -v that is not a problem.
CHATTER = re.compile(r"bbcp: (?:Indexing files|Copying \d+ files|Connected |.* streams of \d+)|\d+ files? copied at ")


@dataclass(frozen=True)
class Operand:
    path: str
    # As typed: a login or the name of a site. Blank here.
    host: str = ""


@dataclass(frozen=True)
class Site:
    login: str
    port: int | None = None
    key: str = ""


def parse_operand(text):
    """A colon before any slash puts a path on a server, as with scp."""
    if "\n" in text or "\r" in text:
        raise ValueError(f"bbcp cannot copy names with line breaks: {text!r}")
    host, colon, path = text.partition(":")
    if not colon or not host or "/" in host or (system.WINDOWS and DRIVE.fullmatch(host + colon)):
        return Operand(text)
    if not HOST.fullmatch(host):
        raise ValueError(f"Not a server: {host}. Use host, user@host, or the name of a site")
    return Operand(path, host)


def find_site(host, servers):
    """The saved site that `host` names, with its port and key."""
    user, at, name = host.rpartition("@")
    for server in servers:
        if server.login == host or (not at and server.name == host):
            return Site(server.login, server.port, server.key)
    return Site(host)


def on_server(path):
    """The path bbcp gets for a server, where it starts in the home folder,
    and where nothing expands ~."""
    if path in ("", "~", "~/"):
        return "."
    return path[2:] if path.startswith("~/") else path


def needs_expanding(path):
    """Whether a source on a server has to be made absolute first."""
    return bool(GLOB.search(path)) or not path.startswith("/") and "/" in path.rstrip("/")


def local(path, keep_slash=False):
    full = system.local_path(os.path.abspath(os.path.expanduser(path)))
    return full + "/" if keep_slash and path.endswith(("/", os.sep)) and not full.endswith("/") else full


def build(binary, sources, target, logins, executables, options, progress):
    """The bbcp command. `sources` and `target` are paths for bbcp, `logins`
    the login of each side or blank."""
    source_login, target_login = logins
    args = [binary, "-s", str(options.streams), "-w", WINDOW]
    if progress:
        args += ["-P", "1", "-v"]
    elif options.verbose:
        args += ["-P", "2", "-v"]
    if options.compress:
        args += ["-c", COMPRESSION_LEVEL]
    if options.verify:
        args += ["-E", CHECKSUM]
    if not options.no_overwrite:
        args.append("-f")
    if options.recursive:
        args.append("-r")
    if options.preserve:
        args.append("-p")
    if options.limit:
        args += ["-x", str(options.limit)]
    if options.ipv4:
        args.append("-4")
    if options.path:
        args += ["--path", options.path]
    if not options.no_overwrite:
        # Files that stopped halfway continue when the same copy runs again,
        # which adds to what is there.
        args += ["-a", RESTART_FOLDER if target_login else system.local_path(str(local_restart_folder()))]
    for option, login in (("-S", source_login), ("-T", target_login)):
        if login:
            args += [option, bbcp_ssh(login, executables[login])]
    if source_login and not target_login:
        # The server listens, so that nothing has to reach this computer.
        args.append("-z")
    return [*args, "--", *sources, target]


class Display:
    """One line that shows how far the copy is, as scp has."""

    def __init__(self, label, size, stream, show):
        self.label, self.size, self.stream, self.show = label, size, stream, show
        self.started = time.monotonic()
        self.status = ""
        self.percent = None
        self.speed = 0.0
        self.files = self.done = 0
        self.drawn = False

    def say(self, status):
        self.status = status
        self.draw()

    def read(self, line):
        """Note what a line of bbcp says. Returns it if it is for the user."""
        match = PROGRESS.match(line)
        if match:
            self.percent = int(match[1]) if match[1] else self.percent
            number, unit = (match[4], match[5]) if match[4] else (match[2], match[3])
            self.speed = float(number) * UNITS[unit.encode()]
            self.status = ""
            return None
        match = TOTAL.match(line)
        if match:
            self.files = int(match[1])
            return None
        if FILE_DONE.match(line):
            self.done += 1
            # Small files arrive before the first report of progress.
            self.status = ""
            return None
        if CHATTER.match(line) or not line.strip():
            return None
        return line

    def text(self, finished=False):
        width = shutil.get_terminal_size((80, 24)).columns - 1
        elapsed = time.monotonic() - self.started
        if self.status and not finished:
            fields = [self.status]
        else:
            percent = 100 if finished else self.percent or 0
            if finished:
                when = clock(elapsed)
            elif self.speed and self.size is not None:
                when = f"{clock(self.size * (100 - percent) / 100 / self.speed)} ETA"
            else:
                when = f"{clock(elapsed * (100 - percent) / percent)} ETA" if percent else ""
            # Fixed widths, so that nothing moves while the numbers change.
            fields = [f"{percent:3d}%", f"{format_size(self.size * percent / 100):>10}" if self.size is not None else "",
                      f"{format_size(self.speed) + '/s' if self.speed else '':>12}", f"{when:>9}"]
            fields = [field for field in fields if field]
        label = self.label
        if self.files > 1:
            label = f"{label} ({self.done}/{self.files} files)"
        right = "  ".join(fields)
        room = max(8, width - len(right) - 2)
        if len(label) > room:
            label = "…" + label[-(room - 1):]
        return f"{label:<{room}}  {right}"[:width]

    def draw(self, finished=False):
        if not self.show:
            return
        self.stream.write("\r" + self.text(finished) + "\x1b[K")
        self.stream.flush()
        self.drawn = True

    def clear(self):
        if self.drawn:
            self.stream.write("\r\x1b[K")
            self.stream.flush()
            self.drawn = False

    def print(self, text):
        """A message that stays, above the line."""
        self.clear()
        print(text, file=sys.stderr, flush=True)
        self.draw()

    def end(self, success):
        if self.show and success:
            self.draw(finished=True)
            self.stream.write("\n")
        else:
            self.clear()


def clock(seconds):
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    return f"{hours}:{rest // 60:02}:{rest % 60:02}" if hours else f"{rest // 60:02}:{rest % 60:02}"


def shared_folder():
    """A folder for logins that stay open for ten minutes after a copy, so
    that the next one to the same server starts at once. None if it is unsafe."""
    if system.WINDOWS:
        return None
    path = Path("/tmp") / f"{PROGRAM}-{os.getuid()}"
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    except OSError:
        return None
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        return None
    return path


def log_in(login, display, ask):
    display.say(f"Logging in to {login}…")
    while True:
        try:
            CONNECTIONS.open(login)
            return
        except HostKeyProblem as problem:
            if not ask:
                raise OSError(f"{problem}. Log in once with ssh {login} to check and save its key") from None
            display.clear()
            print(problem.question, file=sys.stderr)
            if input("[y/N] ").strip().lower() not in ("y", "yes"):
                raise OSError("The host key was not trusted") from None
            problem.trust()


def check_note(shared, login):
    return shared / f"checked-{hashlib.sha256(login.encode()).hexdigest()[:16]}" if shared else None


def find_executable(remote, login, shared, display):
    """The bbcp to run on a server. The answer is kept for the next copies,
    which then start a round trip sooner."""
    note, ours = check_note(shared, login), remote.local_version()
    if note:
        with suppress(OSError, ValueError, KeyError, TypeError):
            saved = json.loads(note.read_text())
            if (saved["version"] == ours and saved["executable"] in EXECUTABLES
                    and 0 <= time.time() - saved["time"] < CHECK_LIFETIME):
                return saved["executable"]
    display.say(f"Checking bbcp on {login}…")
    remote.check(login)
    executable = remote.executable(login)
    if note:
        with suppress(OSError):
            descriptor = os.open(note, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as file:
                json.dump({"version": ours, "executable": executable, "time": time.time()}, file)
    return executable


def expand(login, paths):
    """Absolute paths on a server for `paths`, with wildcards expanded."""
    script_input = "".join(f"{path}\n" for path in paths).encode()
    result = run_script(login, EXPAND, script_input)
    if result.returncode:
        raise OSError(f"{login}: {command_error(result)}")
    return os.fsdecode(result.stdout).splitlines()


def settings():
    path = Path.home() / ".config" / "bbcptui" / "bbcptui.conf"
    # Reading it creates it when it is missing, which is for the app to do.
    return Config(path).preferences if path.exists() else Preferences()


def parser(preferences):
    usage = "%(prog)s [options] source ... target"
    epilog = (
        "Sources and the target are local paths or [user@]host:path, where host can also be the name of a site saved "
        "in bbcptui. Paths on a server start in the home folder. Wildcards work there too: 'host:logs/*.gz'. "
        "Existing files are replaced, and a copy that stopped continues where it was when it runs again. "
        "Logins stay open for ten minutes, so the next copy to the same server starts at once. "
        f"Defaults come from the app's settings: up to {preferences.streams} streams, compression "
        f"{'on' if preferences.compression else 'off'}, checks {'off' if preferences.verify == 'Off' else 'on'}."
    )
    parser = argparse.ArgumentParser(prog=PROGRAM, usage=usage, epilog=epilog,
                                     description="Copy files to, from and between servers with bbcp, the way scp does.")
    parser.add_argument("operands", nargs="*", metavar="source ... target", help=argparse.SUPPRESS)
    parser.add_argument("-r", "--recursive", action="store_true", help="copy folders with all that is in them")
    parser.add_argument("-p", "--preserve", action="store_true", help="keep times and permissions")
    parser.add_argument("-n", "--no-overwrite", action="store_true", help="stop instead of replacing a file that is there; also turns off continuing where a copy stopped")
    parser.add_argument("-C", "--compress", action="store_true", default=None, help="compress what is sent")
    parser.add_argument("--no-compress", dest="compress", action="store_false", help="send as it is")
    parser.add_argument("-E", "--verify", action="store_true", default=None,
                        help="check every block with a checksum on the way")
    parser.add_argument("--no-verify", dest="verify", action="store_false", help="send without checksums")
    parser.add_argument("-s", "--streams", type=int, metavar="N",
                        help=f"use up to N connections, 1 to {MOST_STREAMS}; bbcp finds the best number up to this")
    parser.add_argument("-l", "--limit", metavar="RATE",
                        help="at most this speed: 10 for 10 MiB/s, 500K, or 1.5M (unlike scp, not Kbit/s)")
    parser.add_argument("-P", "--port", type=int, help="the server's ssh port")
    parser.add_argument("-i", "--identity", metavar="KEY", help="the private key to log in with")
    parser.add_argument("-4", dest="ipv4", action="store_true", help="use only IPv4")
    parser.add_argument("--path", choices=("any", "direct", "punch", "ssh"),
                        help="how bbcp connects when a firewall is in the way (default: any, trying all)")
    parser.add_argument("-q", "--quiet", action="store_true", help="show only problems")
    parser.add_argument("-v", "--verbose", action="store_true", help="show everything bbcp says")
    parser.add_argument("--no-remote-install", action="store_true", help="do not put bbcp on servers that lack it")
    parser.add_argument("--bbcp", help="path or command name of the bbcp to use here")
    parser.add_argument("--debug", action="store_true", help="log logins and commands to bbcp-cli.log in the state folder")
    parser.add_argument("--version", action="store_true", help="show the version and stop")
    return parser


def options_from(arguments, preferences, fail):
    if arguments.compress is None:
        arguments.compress = preferences.compression
    if arguments.verify is None:
        arguments.verify = preferences.verify != "Off"
    if arguments.streams is None:
        arguments.streams = min(preferences.streams, MOST_STREAMS)
    if not 1 <= arguments.streams <= MOST_STREAMS:
        fail(f"--streams is 1 to {MOST_STREAMS}")
    if arguments.port is not None and not 1 <= arguments.port <= 65535:
        fail("ports are 1 to 65535")
    try:
        arguments.limit = parse_speed(arguments.limit or "") or (preferences.speed_limit if preferences.limit_speed else 0)
    except ValueError as error:
        fail(str(error))
    return arguments


def main(argv=None):
    preferences = settings()
    commands = parser(preferences)
    arguments = commands.parse_intermixed_args(argv)
    if arguments.version:
        print(f"{PROGRAM} {release.version()}")
        return
    if len(arguments.operands) < 2:
        commands.print_usage(sys.stderr)
        sys.exit(1)
    options_from(arguments, preferences, commands.error)
    debug.setup(f"{PROGRAM}.log", enabled=arguments.debug, rotate=False)
    debug.set_enabled(preferences.debug_log)
    try:
        sys.exit(copy(arguments, preferences))
    except KeyboardInterrupt:
        print(file=sys.stderr)
        sys.exit(130)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"{PROGRAM}: {error}")


def copy(arguments, preferences):
    from . import find_binary

    binary = find_binary(arguments.bbcp)
    if not binary:
        raise OSError("bbcp not found. Run make, or name one with --bbcp")
    binary = os.path.abspath(binary)
    *sources, target = map(parse_operand, arguments.operands)
    source_hosts = {source.host for source in sources}
    if len(source_hosts) > 1:
        raise ValueError("All sources have to be on the same computer")
    source_host, target_host = source_hosts.pop(), target.host

    sites = {}
    for host in filter(None, (source_host, target_host)):
        site = find_site(host, preferences.servers)
        if arguments.port or arguments.identity:
            site = Site(site.login, arguments.port or site.port, arguments.identity or site.key)
        sites[host] = site
        CONNECTIONS.use(site)
    CONNECTIONS.agent = preferences.agent_socket
    shared = shared_folder()
    if shared:
        CONNECTIONS.directory = str(shared)

    interactive = sys.stderr.isatty() and not arguments.quiet and not arguments.verbose
    if len(sources) == 1:
        label = os.path.basename(sources[0].path.rstrip("/")) or sources[0].path
    else:
        label = f"{len(sources)} items"
    size = None
    if not source_host:
        paths = [Path(source.path).expanduser() for source in sources]
        if all(path.is_file() for path in paths):
            size = sum(path.stat().st_size for path in paths)
    display = Display(label, size, sys.stderr, interactive)
    try:
        remote = RemoteBBCP(binary, allow_install=not arguments.no_remote_install)
        executables = {}
        for site in sites.values():
            if site.login not in executables:
                log_in(site.login, display, sys.stdin.isatty())
                executables[site.login] = find_executable(remote, site.login, shared, display)

        if source_host:
            login = sites[source_host].login
            paths = [on_server(source.path) for source in sources]
            if any(needs_expanding(path) for path in paths):
                paths = expand(login, paths)
            source_paths = [f"{login}:{path}" for path in paths]
        else:
            source_paths = [local(source.path) for source in sources]
        if target_host:
            target_login = sites[target_host].login
            target_path = f"{target_login}:{on_server(target.path)}"
        else:
            target_login = ""
            target_path = local(target.path, keep_slash=True)
            if not arguments.no_overwrite:
                os.makedirs(local_restart_folder(), exist_ok=True)
        logins = (sites[source_host].login if source_host else "", target_login)
        command = build(binary, source_paths, target_path, logins, executables, arguments, interactive)
        debug.LOG.debug("%s %s: %s", PROGRAM, release.version(), command)
        display.say("Connecting…")
        code = run(command, display, arguments.verbose)
        if code:
            # The server's bbcp may be gone. Look again next time.
            for login in executables:
                with suppress(OSError, TypeError):
                    check_note(shared, login).unlink()
        return code
    finally:
        display.clear()
        if not shared:
            CONNECTIONS.close()


def run(command, display, verbose):
    """Run bbcp, show its progress, and return its exit code."""
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    lines = queue.Queue()

    def read():
        for raw in process.stdout:
            lines.put(os.fsdecode(raw).rstrip("\r\n"))
        lines.put(None)

    threading.Thread(target=read, daemon=True).start()
    ended_at = None
    try:
        while True:
            try:
                line = lines.get(timeout=0.25)
            except queue.Empty:
                # An ssh that bbcp started can keep the output open after it ended.
                if process.poll() is not None:
                    ended_at = ended_at or time.monotonic()
                    if time.monotonic() - ended_at > 1:
                        break
                display.draw()
                continue
            if line is None:
                break
            if verbose:
                print(line, file=sys.stderr, flush=True)
                continue
            message = display.read(line)
            if message:
                display.print(message)
            else:
                display.draw()
        code = process.wait()
    except KeyboardInterrupt:
        # The terminal sent the interrupt to bbcp as well.
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()
        raise
    display.end(code == 0)
    return code


if __name__ == "__main__":
    main()
