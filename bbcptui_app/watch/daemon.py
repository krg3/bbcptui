"""Sends new files of watched folders to servers.

The operating system reports changes, so this sleeps until something happens.
Reports can get lost, and network drives have none for changes by others, so
the folders are also read again now and then.
"""

import hashlib
import json
import logging
import os
import posixpath
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from types import SimpleNamespace

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .. import system
from ..core import reason
from ..panel import count, format_size
from ..preferences import Config, Preferences, Server
from ..remote import CONNECTIONS, HostKeyProblem, command_error
from ..tasks import ERRORS, Tasks
from ..transfers import Location, Transfer, TransferQueue
from . import mail, services
from .settings import Notices, WatchConfig
from .store import ARRIVED, KNOWN, SENT, Store

LOG = logging.getLogger("bbcptui-watch")
# Where files stay on the server until they are complete.
STAGE = ".bbcp-incoming"
# Files of this size are sent by themselves, and continue after a break.
ALONE = 64 << 20
MOST_FILES, MOST_BYTES = 200, 1 << 30
# Seconds between reading the folders again, with and without reports.
RESCAN, RESCAN_BLIND = 600, 10
# How often to see whether the folders themselves are still there.
CHECK = 30
WAITS = (30, 60, 120, 300, 600, 1800)
# Problems that may pass are reported from this try on.
REPORT_FROM = 3
# Reports wait until nothing more is being sent, but not longer than this.
QUIET, LATEST = 15, 900
NETWORK = {"nfs", "nfs4", "cifs", "smb3", "smbfs", "afpfs", "webdav", "davfs", "fuse.sshfs", "fuse.rclone", "macfuse", "osxfuse",
           "9p", "ceph", "glusterfs", "virtiofs", "vboxsf"}
CHANGES = {"created", "modified", "moved", "deleted", "closed"}
EXISTS = "The server already has a file with this name, with other contents"


class Stop(BaseException):
    """Raised by signals, so that it ends whatever is going on."""


def backoff(tries):
    return WAITS[min(tries, len(WAITS)) - 1]


def is_network(path):
    """Whether a folder is on a drive that others can change unnoticed."""
    if system.WINDOWS:
        with suppress(OSError):
            return system.is_network_drive(path)
        return False
    mounts = {}
    with suppress(OSError, subprocess.SubprocessError):
        if os.path.exists("/proc/mounts"):
            with open("/proc/mounts", encoding="utf-8", errors="surrogateescape") as file:
                for line in file:
                    _, place, kind, *_ = line.split(" ")
                    mounts[place.replace("\\040", " ")] = kind
        else:
            text = subprocess.run(["mount"], capture_output=True, text=True, timeout=10).stdout
            for line in text.splitlines():
                # //user@host/share on /Volumes/share (smbfs, nodev)
                _, _, rest = line.partition(" on ")
                place, _, options = rest.rpartition(" (")
                mounts[place] = options.split(",")[0].rstrip(")")
    inside = [place for place in mounts if path == place or path.startswith(place.rstrip("/") + "/")]
    return bool(inside) and mounts[max(inside, key=len)] in NETWORK


def being_written(paths):
    """The files that some program has open for writing, as far as we may know."""
    if system.WINDOWS:
        return system.being_written(paths)
    numbers = {}
    for path in paths:
        with suppress(OSError):
            details = os.stat(path)
            numbers[details.st_dev, details.st_ino] = path
    return written_linux(numbers) if os.path.isdir("/proc/self/fdinfo") else written_elsewhere(numbers)


def written_linux(numbers):
    found = set()
    for process in filter(str.isdecimal, os.listdir("/proc")):
        # Programs of others are closed to us, and some end meanwhile.
        with suppress(OSError):
            for number in os.listdir(f"/proc/{process}/fd"):
                with suppress(OSError, StopIteration, ValueError):
                    details = os.stat(f"/proc/{process}/fd/{number}")
                    path = numbers.get((details.st_dev, details.st_ino))
                    if path:
                        with open(f"/proc/{process}/fdinfo/{number}", encoding="ascii") as file:
                            flags = int(next(line for line in file if line.startswith("flags:")).split()[1], 8)
                        if flags & os.O_ACCMODE != os.O_RDONLY:
                            found.add(path)
    return found


def written_elsewhere(numbers):
    try:
        text = subprocess.run(["lsof", "-w", "-F", "ai", "--", *numbers.values()], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=30).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return set()
    by_inode = {str(inode): path for (_, inode), path in numbers.items()}
    found, mode = set(), ""
    for line in text.splitlines():
        if line[:1] == "f":
            mode = ""
        elif line[:1] == "a":
            mode = line[1:].strip()
        elif line[:1] == "i" and mode in ("w", "u") and line[1:] in by_inode:
            found.add(by_inode[line[1:]])
    return found


def versions():
    """Changes when the program is updated while it runs."""
    found = []
    for path in (sys.executable, __file__):
        with suppress(OSError):
            details = os.stat(path)
            found.append((details.st_ino, details.st_mtime_ns))
    return found


def signature(details):
    """What changes when someone writes to a file."""
    return details.st_size, details.st_mtime_ns, details.st_ino


@dataclass
class Candidate:
    """A file that has to be sent."""

    signature: tuple
    due: float
    tries: int = 0
    # Why it waits, if something is wrong.
    problem: str = ""

    @property
    def size(self):
        return self.signature[0]


@dataclass
class Batch:
    """Files from one folder that are sent together."""

    folder: "Folder"
    below: str
    files: dict
    move: bool
    target: str = ""
    stage: str = ""
    job: Transfer | None = None
    # Names that the server has from an earlier copy of ours.
    ours: set = field(default_factory=set)

    def path(self, name):
        return posixpath.join(self.below, name)


@dataclass
class Channel:
    """A way to tell the user what happened, which can fail by itself."""

    bit: int
    name: str
    send: Callable
    wanted: Callable
    tries: int = 0
    # When to send the next report, or 0.
    at: float = 0
    sending: bool = False
    problem: str = ""


class Handler(FileSystemEventHandler):
    def __init__(self, daemon, folder):
        self.daemon, self.folder = daemon, folder

    def on_any_event(self, event):
        # Reading a file is also an event, and happens whenever we send one.
        if event.event_type not in CHANGES:
            return
        for path in {event.src_path, event.dest_path or event.src_path}:
            path = system.local_path(os.fsdecode(path))
            if not event.is_directory:
                closed = event.event_type == "closed"
                self.folder.changes.add((os.path.dirname(path), False))
                if closed:
                    self.folder.closed.add(path)
            else:
                self.folder.changes.add((path, event.event_type in ("created", "moved")))
        self.daemon.wake.set()


class Folder:
    """A watched folder while the program runs."""

    def __init__(self, daemon, watch):
        self.daemon, self.watch = daemon, watch
        self.root = system.local_path(os.path.realpath(watch.path))
        # Added to by the threads that get the reports.
        self.changes, self.closed = set(), set()
        self.waiting = {}
        self.known = daemon.store.files(watch.key)
        self.problem = ""
        self.tries, self.retry_at = 0, 0
        self.subscription, self.subscribed = None, None
        self.network = False
        self.next_scan = 0

    # Finding files

    def fail(self, error, now):
        self.tries += 1
        self.retry_at = now + backoff(self.tries)
        self.problem = str(error)
        LOG.warning("%s: %s", self.watch.name, error)
        if self.tries >= REPORT_FROM or isinstance(error, HostKeyProblem):
            self.daemon.report(self, "", str(error))

    def works(self):
        if self.tries:
            LOG.info("%s: works again", self.watch.name)
        self.problem, self.tries, self.retry_at = "", 0, 0
        self.daemon.store.solved(self.watch.key, [""])

    def subscribe(self, details):
        """Ask for reports about the folder, also if it was replaced."""
        identity = details.st_dev, details.st_ino
        if self.subscribed == identity:
            return
        self.unsubscribe()
        self.network = is_network(self.root)
        self.subscribed = identity
        try:
            self.subscription = self.daemon.observer.schedule(Handler(self.daemon, self), self.root, recursive=True)
        except (OSError, RuntimeError) as error:
            # Linux has a limit for the number of folders.
            LOG.warning("%s: no reports about changes, so the folder is read every %s seconds: %s",
                        self.watch.name, RESCAN_BLIND, error)

    def unsubscribe(self):
        if self.subscription:
            with suppress(Exception):
                self.daemon.observer.unschedule(self.subscription)
        self.subscription = self.subscribed = None

    def look(self, now):
        """Read what changed, or everything if it is time for that."""
        if self.subscribed:
            try:
                details = os.stat(self.root)
                if (details.st_dev, details.st_ino) != self.subscribed:
                    self.next_scan = 0
            except OSError:
                self.next_scan = 0
        if now < self.next_scan:
            changes = set()
            while self.changes:
                changes.add(self.changes.pop())
            for path, deep in sorted(changes):
                # Reports can have another form of a name than the folder.
                try:
                    below = system.local_path(os.path.relpath(path, self.root))
                except ValueError:
                    # Windows: on another drive.
                    below = ".."
                if below == ".." or below.startswith("../"):
                    self.next_scan = 0
                    break
                below = "" if below == "." else below
                if not any(self.watch.ignores(part) for part in below.split("/") if part):
                    self.read(below, deep, now)
            if now < self.next_scan:
                return
        self.changes.clear()
        blind = self.network or self.subscription is None
        self.next_scan = now + (RESCAN_BLIND if blind else RESCAN)
        try:
            details = os.stat(self.root)
            if not stat.S_ISDIR(details.st_mode):
                raise NotADirectoryError(f"This is not a folder: {self.watch.folder}")
            # Raises an error if this is not allowed.
            empty = not any(True for _ in os.scandir(self.root))
        except OSError as error:
            self.unsubscribe()
            self.next_scan = now + RESCAN_BLIND
            if not isinstance(error, NotADirectoryError):
                error = OSError(f"The folder {self.watch.folder} cannot be read: {error.strerror}")
            if self.problem != str(error) or now >= self.retry_at:
                self.fail(error, now)
            return
        if self.problem.startswith(("The folder", "This is not")):
            self.works()
        self.subscribe(details)
        before = self.daemon.store.inode(self.watch.key)
        first = before is None and not self.watch.existing
        found = self.read("", True, now, KNOWN if first else None)
        # A folder where nothing is mounted looks as if every file was deleted.
        if found is not None and not (empty and before not in (None, details.st_ino)):
            gone = [path for path in self.known if path not in found]
            self.daemon.store.drop(self.watch.key, gone)
            for path in gone:
                del self.known[path]
            self.daemon.store.solved(self.watch.key, [path for path in self.waiting if path not in found])
            self.waiting = {path: file for path, file in self.waiting.items() if path in found}
            self.daemon.store.set_inode(self.watch.key, details.st_ino)
        if first and found:
            LOG.info("%s: %s already there stay as they are", self.watch.name, count(len(found), "file"))

    def read(self, below, deep, now, mark=None):
        """Note the files of a folder. Returns all paths, or None if some are unknown."""
        found, marked, complete = set(), [], True
        stack = [below]
        while stack:
            here = stack.pop()
            try:
                entries = list(os.scandir(posixpath.join(self.root, here)))
            except FileNotFoundError:
                continue
            except OSError as error:
                LOG.warning("%s: cannot read %s: %s", self.watch.name, here or ".", error.strerror)
                complete = False
                continue
            for entry in entries:
                path = posixpath.join(here, entry.name)
                if self.watch.ignores(entry.name):
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if deep:
                            stack.append(path)
                        continue
                    details = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(details.st_mode):
                    continue
                found.add(path)
                if mark:
                    marked.append((path, signature(details)[:2]))
                else:
                    self.consider(path, details, now)
        if mark:
            self.daemon.store.put(self.watch.key, marked, mark)
            self.known.update({path: (*values, mark) for path, values in marked})
        return found if complete else None

    def consider(self, path, details, now):
        now_is = signature(details)
        size, modified, state = self.known.get(path, (None, None, None))
        if (size, modified) == now_is[:2]:
            if state == ARRIVED and self.watch.move:
                # The program ended just before it deleted this.
                self.delete([path], {path: now_is})
            return
        closed = posixpath.join(self.root, path) in self.closed
        file = self.waiting.get(path)
        if file is None or file.signature != now_is:
            # The clock of a network drive can be ahead.
            changed = min(now, max(details.st_mtime, details.st_ctime))
            file = self.waiting[path] = Candidate(now_is, changed + self.watch.wait)
            self.daemon.store.solved(self.watch.key, [path])
        if closed:
            self.closed.discard(posixpath.join(self.root, path))
            # Some programs write a file in several goes.
            if not file.tries and not file.problem:
                file.due = min(file.due, now + 2)

    # Sending files

    @property
    def ready_at(self):
        """When there is something to send next."""
        if self.watch.paused or not self.waiting or self.problem.startswith(("The folder", "This is not")):
            return float("inf")
        return max(self.retry_at, min(file.due for file in self.waiting.values()))

    def next_batch(self, now):
        due = sorted((file.due, path) for path, file in self.waiting.items() if file.due <= now)
        chosen, total, below = {}, 0, None
        for _, path in due:
            file, (here, name) = self.waiting[path], posixpath.split(path)
            try:
                details = os.lstat(posixpath.join(self.root, path))
            except FileNotFoundError:
                del self.waiting[path]
                continue
            if signature(details) != file.signature or not stat.S_ISREG(details.st_mode):
                del self.waiting[path]
                if stat.S_ISREG(details.st_mode):
                    self.consider(path, details, now)
                continue
            # A file that failed twice must not hold up others.
            alone = file.size >= ALONE or file.tries >= 2
            if chosen and (here != below or alone or len(chosen) >= MOST_FILES or total + file.size > MOST_BYTES):
                continue
            below, chosen[name] = here, file
            total += file.size
            if alone:
                break
        if not chosen:
            return None
        paths = {name: posixpath.join(self.root, below, name) for name in chosen}
        busy = being_written(list(paths.values()))
        for name, path in paths.items():
            if path in busy:
                chosen.pop(name).due = now + self.watch.wait
        return Batch(self, below, chosen, self.watch.move) if chosen else None

    def delete(self, paths, signatures):
        """Delete files that arrived, if nobody changed them since."""
        gone = []
        for path in paths:
            full = posixpath.join(self.root, path)
            try:
                if signature(os.lstat(full)) == signatures[path]:
                    os.unlink(full)
                gone.append(path)
            except FileNotFoundError:
                gone.append(path)
            except OSError as error:
                # The store still has it as arrived, so it is not sent again.
                message = f"It was sent, but could not be deleted here: {error.strerror}"
                LOG.warning("%s: %s: %s", self.watch.name, path, message)
                self.daemon.report(self, path, message)
        self.daemon.store.drop(self.watch.key, gone)
        for path in gone:
            self.known.pop(path, None)
        for below in {posixpath.dirname(path) for path in gone}:
            # This stops at the first folder that has something in it.
            while below:
                try:
                    os.rmdir(posixpath.join(self.root, below))
                except OSError:
                    break
                below = posixpath.dirname(below)


def run(host, script, names=(), timeout=60):
    """Run a script on a server that reads names, one per line."""
    result = CONNECTIONS.run(host, script, b"".join(os.fsencode(name) + b"\n" for name in names), timeout)
    if result.returncode:
        raise OSError(command_error(result))
    return [os.fsdecode(line) for line in result.stdout.splitlines()]


def local_hash(path):
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else digest(file)


def digest(file):
    total = hashlib.sha256()
    while chunk := file.read(1 << 20):
        total.update(chunk)
    return total.hexdigest()


class Daemon:
    def __init__(self, binary, settings, state, observer=None):
        self.binary, self.settings, self.state = binary, settings, state
        self.store = Store(state / "watch.db")
        self.queue = TransferQueue(binary)
        self.queue.on_finish = self.finished
        self.queue.on_command = lambda command: LOG.debug("%s", shlex.join(command))
        self.queue.speed_limit = lambda: self.batch.folder.watch.speed_limit if self.batch else 0
        self.observer = observer or Observer()
        self.tasks = Tasks()
        self.wake = threading.Event()
        self.folders = {}
        self.config = SimpleNamespace(watches=(), notices=Notices())
        self.apps = Preferences()
        self.stamps = None
        self.problem = ""
        self.channels = (Channel(1, "Mail", mail.send, lambda settings: settings.enabled),
                         Channel(2, "Other services", services.send, lambda settings: settings.services))
        self.batch = self.outcome = None
        self.activity = time.time()
        self.shown, self.shown_at = None, 0
        self.started = time.time()
        # Set by a signal, to try again what waits.
        self.again = False
        self.versions = versions()

    # Settings

    @property
    def files(self):
        return self.settings / "watch.conf", self.settings / "bbcptui.conf"

    def reload(self, again=False):
        """Read the settings if they changed."""
        stamps = []
        for path in self.files:
            try:
                details = path.stat()
                stamps.append((details.st_mtime_ns, details.st_ino, details.st_size))
            except OSError:
                stamps.append(None)
        if stamps == self.stamps and not again:
            return
        self.stamps = stamps
        try:
            config = WatchConfig(self.files[0])
            # Reading must not create the file.
            if stamps[1]:
                apps = Config(self.files[1])
                if apps.error:
                    raise ValueError(apps.error)
                self.apps = apps.preferences
            else:
                self.apps = Preferences()
        except (OSError, ValueError) as error:
            # Go on with what worked before.
            self.problem = f"The settings were not read: {error}"
            LOG.error("%s", self.problem)
            return
        self.problem, self.config = "", config
        CONNECTIONS.agent = self.apps.agent_socket
        wanted = {watch.key: watch for watch in config.watches}
        for key in [key for key in self.folders if key not in wanted]:
            folder = self.folders.pop(key)
            self.abandon(folder)
            folder.unsubscribe()
        for key, watch in wanted.items():
            folder = self.folders.get(key)
            if folder is None:
                folder = self.folders[key] = Folder(self, watch)
                LOG.info("%s: %s %s to %s:%s%s", watch.name, "moves" if watch.move else "copies", watch.folder, watch.login,
                         watch.remote, " (paused)" if watch.paused else "")
            elif folder.watch != watch:
                if folder.watch.ignore != watch.ignore:
                    folder.waiting.clear()
                folder.watch, folder.next_scan = watch, 0
                LOG.info("%s: settings changed%s", watch.name, " (paused)" if watch.paused else "")
                if watch.paused:
                    self.abandon(folder)
            if again:
                folder.retry_at = folder.next_scan = 0
                for file in folder.waiting.values():
                    if file.tries or file.problem:
                        file.due, file.problem = 0, ""
        self.store.forget(wanted)

    def abandon(self, folder):
        if self.batch and self.batch.folder is folder:
            self.queue.cancel()

    # Work

    def step(self):
        """Do what can be done now. Returns the seconds to sleep after it."""
        now = time.time()
        again, self.again = self.again, False
        self.reload(again)
        for folder in self.folders.values():
            if not folder.watch.paused:
                folder.look(now)
        if self.queue.has_work:
            self.queue.tick()
        if self.outcome:
            self.complete()
        if not self.batch:
            self.begin(now)
        self.tasks.poll()
        for channel in self.channels:
            self.notify(channel, time.time())
        self.show()
        if self.batch or any(channel.sending for channel in self.channels):
            # Short at first, so that the times of small files are right.
            job = self.batch and self.batch.job
            return 0.1 if job and time.time() - job.started < 5 else 0.5
        if os.environ.get("BBCPTUI_SERVICE") and len(versions()) == len(self.versions) and versions() != self.versions:
            LOG.info("Starting again, because the program was updated")
            raise Stop
        now = time.time()
        times = [now + CHECK, *(channel.at for channel in self.channels if channel.at > now)]
        for folder in self.folders.values():
            if not folder.watch.paused:
                times += [folder.next_scan, folder.ready_at]
        return max(0.2, min(times) - now)

    def end_leftover(self):
        """Stop a copy that outlived its watcher, before it disturbs ours."""
        path = self.state / "watch.bbcp"
        with suppress(OSError, ValueError, subprocess.SubprocessError):
            number = int(path.read_text())
            if system.WINDOWS:
                # Windows does not show others the command lines, only the program.
                if system.program_of(number) == system.local_path(self.binary):
                    LOG.info("Stopped a copy that was left over")
                    system.kill(SimpleNamespace(pid=number, kill=lambda: None))
                path.unlink(missing_ok=True)
                return
            command = subprocess.run(["ps", "-o", "command=", "-p", str(number)], capture_output=True, text=True,
                                     timeout=10).stdout
            # Another program can have the number by now.
            if command.startswith(self.binary) and STAGE in command:
                LOG.info("Stopped a copy that was left over")
                os.killpg(number, signal.SIGKILL)
        path.unlink(missing_ok=True)

    def run(self):
        self.end_leftover()
        self.observer.start()
        self.settings.mkdir(parents=True, exist_ok=True)
        with suppress(OSError):
            self.observer.schedule(SettingsHandler(self), str(self.settings))
        try:
            while True:
                self.wake.wait(self.step())
                self.wake.clear()
        finally:
            self.close()

    def close(self):
        self.queue.close()
        CONNECTIONS.close()
        with suppress(Exception):
            self.observer.stop()
        self.store.close()
        with suppress(OSError):
            (self.state / "watch.json").unlink()

    def site(self, login):
        site = next((server for server in self.apps.servers if server.login == login), None)
        if site:
            return site
        user, _, host = login.rpartition("@")
        return Server(host, host, user)

    def begin(self, now):
        """Start to send the files that wait longest."""
        for folder in sorted(self.folders.values(), key=lambda folder: folder.ready_at):
            if folder.ready_at > now:
                return
            batch = folder.next_batch(now)
            if not batch:
                continue
            self.batch = batch
            try:
                self.prepare(batch)
            except ERRORS as error:
                if isinstance(error, subprocess.TimeoutExpired):
                    error = OSError(f"{folder.watch.login} did not answer in time")
                self.batch = None
                folder.fail(error, time.time())
                # The old connection may be dead without knowing.
                CONNECTIONS.close(folder.watch.login)
                continue
            folder.works()
            if self.batch:
                return

    def prepare(self, batch):
        watch = batch.folder.watch
        login = watch.login
        CONNECTIONS.use(self.site(login))
        self.show()
        CONNECTIONS.open(login)
        self.queue.remote.check(login)
        # Only the server knows where home folders are. The settings allow no
        # shell characters in the first part.
        home, _, rest = watch.remote.partition("/") if watch.remote.startswith("~") else ("/", "", watch.remote)
        inside = shlex.quote("./" + rest.lstrip("/"))
        stage = f"{STAGE}/{watch.key}-{hashlib.sha256(os.fsencode(chr(0).join([batch.below, *sorted(batch.files)]))).hexdigest()[:16]}"
        names = {name: file for name, file in batch.files.items() if not any(letter in name + batch.below for letter in "\t\n\r\v\f\x1a")}
        for name in batch.files.keys() - names.keys():
            self.hold(batch, name, "Names with tabs or line breaks cannot be sent")
        batch.files = names
        if not names:
            self.batch = None
            return
        answer = run(login, f"""cd {home} && cd -- {inside} 2>/dev/null || {{ echo {shlex.quote(f'The folder {watch.remote} does not exist there')} >&2; exit 1; }}
[ -w . ] || {{ echo {shlex.quote(f'No permission to write to {watch.remote}')} >&2; exit 1; }}
[ ! -d {STAGE} ] || find {STAGE} -mindepth 1 -maxdepth 1 -name '{watch.key}-*' -mtime +7 -exec rm -rf -- {{}} +
pwd
while IFS= read -r name; do
    path={shlex.quote('./' + batch.below)}/$name
    if [ -d "$path" ] && ! [ -L "$path" ]; then echo folder
    elif [ -e "$path" ] || [ -L "$path" ]; then
        echo "file $(($(wc -c < "$path"))) $(stat -c %Y -- "$path" 2>/dev/null || stat -f %m -- "$path" 2>/dev/null)"
    else echo free; fi
done""", names)
        if len(answer) != len(names) + 1 or not answer[0].startswith("/"):
            raise OSError("Unexpected answer from the server")
        batch.target, batch.stage = answer[0], posixpath.join(answer[0], stage)
        same = []
        for (name, file), there in zip(list(names.items()), answer[1:]):
            kind, size, changed = (there.split(" ") + ["", ""])[:3]
            if kind == "free" or kind == "file" and watch.overwrite:
                continue
            before = batch.folder.known.get(batch.path(name))
            if kind == "file" and before and before[2] == SENT and (size, changed) == (str(before[0]), str(before[1] // 10**9)):
                # The file changed here since we sent it, but not there.
                batch.ours.add(name)
                continue
            # An earlier try can have arrived without us knowing.
            if kind == "file" and size == str(file.size) and self.identical(batch, name):
                same.append(name)
            else:
                self.hold(batch, name, "The server has a folder with this name" if kind == "folder" else EXISTS)
        if same:
            LOG.info("%s: the server already has %s", watch.name, count(len(same), "identical file"))
            self.arrived(batch, same)
        if not batch.files:
            self.batch = None
            return
        alone = len(batch.files) == 1 and next(iter(batch.files.values())).size >= ALONE
        # What was sent of a large file stays useful.
        clean = "" if alone else f"rm -rf -- {shlex.quote(batch.stage)} && "
        run(login, f"umask 077; {clean}mkdir -p -- {shlex.quote(batch.stage)}")
        full = batch.move or self.apps.verify == "Full"
        job = batch.job = Transfer(
            Location(posixpath.join(batch.folder.root, batch.below).rstrip("/")), Location(batch.stage, login), False,
            names=tuple(batch.files), sizes=tuple(file.size for file in batch.files.values()),
            size=sum(file.size for file in batch.files.values()), compress=self.apps.compression,
            verify="Full" if full else "In transit", streams=self.apps.streams, overwrite=not alone, resume=batch.stage if alone else "",
        )
        LOG.info("%s: sending %s, %s", watch.name, posixpath.join(batch.below, job.names[0]) if len(job.names) == 1
                 else count(len(job.names), "file"), format_size(job.size))
        self.queue.jobs.append(job)
        self.queue.tick()
        if self.queue.process:
            with suppress(OSError):
                (self.state / "watch.bbcp").write_text(str(self.queue.process.pid))

    def identical(self, batch, name):
        """Whether the server has the same file already. Reads both completely."""
        there = run(batch.folder.watch.login, f"sha256sum < {shlex.quote(posixpath.join(batch.target, batch.path(name)))}",
                    timeout=86400)
        here = local_hash(posixpath.join(batch.folder.root, batch.path(name)))
        return bool(there) and there[0].split()[0] == here

    def hold(self, batch, name, message):
        """Leave a file where it is until something changes."""
        file = batch.files.pop(name)
        file.problem, file.due = message, time.time() + 3600
        LOG.warning("%s: %s: %s", batch.folder.watch.name, batch.path(name), message)
        self.report(batch.folder, batch.path(name), message)

    def arrived(self, batch, names):
        """Note that files are on the server, and delete them here if they move."""
        folder = batch.folder
        files = {batch.path(name): batch.files.pop(name) for name in names}
        state = ARRIVED if batch.move else SENT
        folder.waiting = {path: file for path, file in folder.waiting.items() if files.get(path) is not file}
        self.store.put(folder.watch.key, [(path, file.signature[:2]) for path, file in files.items()], state)
        folder.known.update({path: (*file.signature[:2], state) for path, file in files.items()})
        self.store.solved(folder.watch.key, list(files))
        if batch.move and folder.watch.move:
            folder.delete(list(files), {path: file.signature for path, file in files.items()})

    def finished(self, job):
        """Called by the queue in the middle of its work."""
        self.queue.jobs.remove(job)
        self.outcome = job

    def complete(self):
        batch, job = self.batch, self.outcome
        self.batch = self.outcome = None
        self.activity = time.time()
        folder = batch.folder
        if job.state == "Cancelled":
            for file in batch.files.values():
                file.due = time.time()
            return
        # Only a comparison of the contents allows to delete anything.
        if job.state != ("Verified" if batch.move or job.verify == "Full" else "Done"):
            self.failed(batch, reason(job))
            return
        try:
            names = self.put_in_place(batch)
        except ERRORS as error:
            self.failed(batch, str(error))
            return
        if not names:
            return
        # These belong to what is on the server now, also if the file changed here.
        files = [(batch.path(name), batch.files[name].size) for name in names]
        self.arrived(batch, names)
        size, seconds = sum(size for _, size in files), max(0.001, job.copied - job.started)
        # The other files of the job took their share of the time.
        share = size / job.size if job.size else 1
        # The time and size of the last try alone would give a wrong speed.
        resumed = job.resume and "Will try to complete" in job.output
        LOG.info("%s: %s %s, %s in %s%s", folder.watch.name, "moved" if batch.move else "copied",
                 files[0][0] if len(files) == 1 else count(len(files), "file"), format_size(size),
                 mail.duration(seconds), " after a break" if resumed else f" at {mail.speed(job.size, seconds)}")
        self.event({
            "kind": "sent", "watch": folder.watch.name, "move": batch.move, "login": folder.watch.login,
            "source": folder.watch.folder, "target": batch.target, "files": files, "size": size, "seconds": seconds * share,
            "started": job.started, "ended": job.copied, "verified": job.state == "Verified", "resumed": resumed,
        }, folder.watch)

    def failed(self, batch, message):
        now = time.time()
        LOG.warning("%s: failed: %s", batch.folder.watch.name, message)
        if batch.job:
            LOG.debug("%s", batch.job.output)
        for name, file in batch.files.items():
            file.tries += 1
            file.problem, file.due = message, now + backoff(file.tries)
            if file.tries >= REPORT_FROM:
                self.report(batch.folder, batch.path(name), message)

    def put_in_place(self, batch):
        """Give complete files their names on the server. Returns these names."""
        watch, login = batch.folder.watch, batch.folder.watch.login
        ready = []
        for name, file in list(batch.files.items()):
            path = posixpath.join(batch.folder.root, batch.path(name))
            try:
                unchanged = signature(os.lstat(path)) == file.signature
            except OSError:
                unchanged = False
            if unchanged:
                ready.append(name)
            else:
                # It may have been sent half old and half new.
                LOG.info("%s: %s changed while it was sent", watch.name, batch.path(name))
                del batch.files[name]
                batch.folder.next_scan = 0
        times = [time.strftime("%Y%m%d%H%M.%S", time.gmtime(max(0, batch.files[name].signature[1] // 10**9))) for name in ready]
        rules = ["replace" if watch.overwrite or name in batch.ours else "keep" for name in ready]
        answer = run(login, f"""cd -- {shlex.quote(batch.target)} || exit 1
folder={shlex.quote('./' + batch.below)}; stage={shlex.quote(batch.stage)}
mkdir -p -- "$folder" || exit 1
while read -r rule time && IFS= read -r name; do
    path=$folder/$name
    if [ -d "$path" ]; then echo exists; continue; fi
    if [ $rule = keep ] && {{ [ -e "$path" ] || [ -L "$path" ]; }}; then echo exists; continue; fi
    TZ=UTC0 touch -t "$time" -- "$stage/$name" 2>/dev/null
    if mv -f -- "$stage/$name" "$path"; then echo done; else echo failed; fi
done
rm -rf -- "$stage"; rmdir {STAGE} 2>/dev/null; :""", [text for rule, moment, name in zip(rules, times, ready) for text in (f"{rule} {moment}", name)], timeout=600)
        if len(answer) != len(ready):
            raise OSError("Unexpected answer from the server")
        done = []
        for name, result in zip(ready, answer):
            if result == "done":
                done.append(name)
            elif result == "exists":
                self.hold(batch, name, EXISTS)
        lost = [name for name in ready if name in batch.files and name not in done]
        if lost:
            self.failed(Batch(batch.folder, batch.below, {name: batch.files.pop(name) for name in lost}, batch.move),
                        "The server could not give the file its name")
        return done

    # Reports

    def report(self, folder, path, message):
        """Tell the user about a problem once."""
        if self.store.problem(folder.watch.key, path, message):
            self.event({"kind": "problem", "watch": folder.watch.name, "path": path, "message": message,
                        "time": time.time()}, folder.watch)

    def event(self, event, watch):
        settings = self.config.notices
        wanted = settings.when == "All" or event["kind"] == "problem"
        self.store.add(event, sum(channel.bit for channel in self.channels if wanted and channel.wanted(settings)))
        self.activity = time.time()

    def notify(self, channel, now):
        """Report the events of some time together, when nothing more is coming."""
        settings = self.config.notices
        if channel.sending or not channel.wanted(settings):
            return
        waiting = self.store.unsent(channel.bit)
        if not waiting:
            channel.at = 0
            return
        busy = self.batch or any(folder.ready_at < now + QUIET for folder in self.folders.values())
        latest = waiting[0][1] + LATEST
        if not channel.tries:
            channel.at = latest if busy else min(self.activity + QUIET, latest)
        if now < channel.at:
            return
        numbers = [number for number, _, _ in waiting]

        def done(_):
            channel.sending, channel.tries, channel.problem = False, 0, ""
            self.store.reported(channel.bit, numbers)
            LOG.info("%s: reported %s", channel.name, count(len(numbers), "event"))

        def failed(error):
            channel.sending = False
            channel.tries += 1
            channel.at = time.time() + backoff(channel.tries)
            channel.problem = str(error)
            LOG.warning("%s: %s", channel.name, error)

        channel.sending = True
        self.tasks.start(lambda: channel.send(settings, [event for _, _, event in waiting]), done, failed)

    def show(self):
        """Save what is going on, for the apps."""
        job = self.batch and self.batch.job
        state = {
            "pid": os.getpid(), "started": self.started, "problem": self.problem, "notice_problem": next((f"{one.name}: {one.problem}" for one in self.channels if one.problem), ""),
            "watches": {folder.watch.key: {
                "waiting": len(folder.waiting), "size": sum(file.size for file in folder.waiting.values()),
                "problem": folder.problem or next((f"{path}: {file.problem}" for path, file in folder.waiting.items() if file.problem), ""),
                "problems": sum(bool(file.problem) for file in folder.waiting.values()),
            } for folder in self.folders.values()},
            "current": self.batch and {
                "watch": self.batch.folder.watch.key, "state": job.state if job else "Connecting",
                "name": self.batch.path(next(iter(self.batch.files), "")) if len(self.batch.files) == 1 else count(len(self.batch.files), "file"), "size": job.size if job else 0, "fraction": job.fraction if job else None,
                "speed": job.speed if job else 0},
        }
        now = time.time()
        if state == self.shown or self.batch and job and self.shown and self.shown["current"] and now - self.shown_at < 1:
            return
        self.shown, self.shown_at = state, now
        temporary = self.state / "watch.json.new"
        with suppress(OSError):
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(state, stream)
            os.replace(temporary, self.state / "watch.json")


class SettingsHandler(FileSystemEventHandler):
    def __init__(self, daemon):
        self.daemon = daemon

    def on_any_event(self, event):
        if event.event_type in CHANGES:
            self.daemon.wake.set()
