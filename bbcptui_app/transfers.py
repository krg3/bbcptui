import base64
import logging
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
from contextlib import suppress
from dataclasses import dataclass, field

from . import debug, system
from .remote import RemoteBBCP, bbcp_ssh, command_error, run_script, start_script

HOST = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.-]*")
# Network tuning. bbcp's defaults (4 streams, 128 KiB window) cap throughput
# at roughly 4 MiB/s per 100 ms of round-trip time, and on lossy links each
# TCP stream slows sharply, so more parallel streams help.
WINDOW = "4m"
# Files below this size are copied before anyone looks at their progress.
LARGE_ENOUGH = 1 << 20
COMPRESSION_LEVEL = "1"
CHECKSUM = "c32c"
VERIFY_HASH = "sha256sum"


DRIVE = re.compile(r"[A-Za-z]:")


def normalize(path):
    """A path without . and .., which keeps the slash of a Windows drive."""
    path = posixpath.normpath(path)
    return path + "/" if DRIVE.fullmatch(path) else path


class LogFile:
    """A file that a program writes to and the app reads while it runs.

    The app reads through a handle of its own, since moving a shared one
    would move where the program writes.
    """

    def __init__(self):
        descriptor, path = tempfile.mkstemp(prefix="bbcptui-", suffix=".log")
        self.writer = os.fdopen(descriptor, "wb")
        self.reader = open(path, "rb")
        self.path = path
        if not system.WINDOWS:
            # Gone with the last handle. Windows cannot remove open files.
            os.unlink(path)
            self.path = None

    def size(self):
        return os.fstat(self.reader.fileno()).st_size

    def read_at(self, size, offset):
        self.reader.seek(offset)
        return self.reader.read(size)

    def close(self):
        self.writer.close()
        self.reader.close()
        if self.path:
            with suppress(OSError):
                os.unlink(self.path)


def shell_program(script):
    """Return a bbcp -N program that runs script with sh.

    bbcp splits pipe programs on spaces and has no quoting, so the script is
    passed base64-encoded inside a single space-free argument.
    """
    encoded = base64.b64encode(script.encode()).decode()
    return 'sh -c eval${IFS}"$(echo${IFS}%s|base64${IFS}-d)"' % encoded


@dataclass(frozen=True)
class Location:
    path: str
    host: str = ""

    @classmethod
    def parse(cls, value, current=None):
        host, separator, path = value.partition(":")
        # Match explicit SSH endpoints. Absolute local paths can contain colons.
        # A Windows drive such as C: is not a host.
        if separator and HOST.fullmatch(host) and path.startswith("/") and not (system.WINDOWS and len(host) == 1):
            return cls(posixpath.normpath(path), host)
        if current and current.host:
            return cls(posixpath.normpath(posixpath.join(current.path, value)), current.host)
        base = current.path if current else os.getcwd()
        return cls(normalize(system.local_path(os.path.abspath(os.path.join(base, os.path.expanduser(value))))))

    def child(self, name):
        return Location(normalize(posixpath.join(self.path, name)), self.host)

    @property
    def is_top(self):
        """Whether there is no folder above, as at / or a Windows drive."""
        return self.path == "/" or (not self.host and system.is_root(self.path))

    def is_within(self, other):
        """Whether this is the other location or inside it."""
        return self.host == other.host and f"{self.path.rstrip('/')}/".startswith(f"{other.path.rstrip('/')}/")

    def __str__(self):
        return f"{self.host}:{self.path}" if self.host else self.path

    def delete_entries(self, names):
        if not names or any(name in ("", ".", "..") or "/" in name for name in names):
            raise ValueError("Select entries in the current directory")
        paths = [self.child(name).path for name in names]
        if system.WINDOWS and not self.host:
            for path in paths:
                if os.path.isdir(path) and not os.path.islink(path) and not os.path.isjunction(path):
                    shutil.rmtree(path)
                elif os.path.isdir(path):
                    os.rmdir(path)
                else:
                    os.unlink(path)
            return
        result = run_script(self.host, shlex.join(["rm", "-r", "--", *paths]), timeout=None)
        if result.returncode:
            raise OSError(command_error(result))

    def rename(self, old, new):
        if not new or "/" in new or new in (".", ".."):
            raise ValueError("Enter a single name")
        source, target = self.child(old).path, self.child(new).path
        if not self.host:
            if os.path.lexists(target):
                raise FileExistsError(f"Already exists: {target}")
            os.rename(source, target)
            return
        source, target = shlex.quote(source), shlex.quote(target)
        self.run(f"if [ -e {target} ] || [ -L {target} ]; then echo 'Already exists' >&2; exit 1; fi; "
                 f"mv -- {source} {target}")

    def make_directory(self, name):
        if not name or "/" in name or name in (".", ".."):
            raise ValueError("Enter a single name")
        path = self.child(name).path
        if self.host:
            self.run(f"mkdir -- {shlex.quote(path)}")
        else:
            os.mkdir(path)

    def set_permissions(self, names, mode):
        """Set an octal mode such as 644 on entries of this folder."""
        if not re.fullmatch(r"[0-7]{3,4}", mode):
            raise ValueError("Enter permissions as three or four digits from 0 to 7, such as 644")
        paths = [self.child(name).path for name in names]
        if self.host:
            self.run(f"chmod {mode} -- {shlex.join(paths)}")
        else:
            for path in paths:
                os.chmod(path, int(mode, 8))

    def measure(self):
        """Return the size of the files in a folder, without links.

        This is the total, and a dictionary with the size of every file of
        1 MiB or more. Its paths start with the name of the folder.
        """
        parent, name = posixpath.split(self.path.rstrip("/"))
        if self.host:
            # Not every find can print sizes. awk needs the format, because it
            # would round large numbers.
            start = shlex.quote(f"./{name}/")
            script = (f"cd -- {shlex.quote(parent or '/')} && export LC_ALL=C && find {start} -type f -exec ls -ln {{}} + | "
                      f"awk '/^-/ {{ total += $5 }} $5 >= {LARGE_ENOUGH} && /^-/ {{ print }} "
                      "END { printf \"%.0f\\n\", total }'")
            *lines, total = os.fsdecode(self.run(script, timeout=600)).rstrip("\n").split("\n")
            # Mode, links, owner, group, size, and three parts of the date.
            rows = [line.split(None, 8) for line in lines]
            return int(total), {posixpath.normpath(row[8]): int(row[4]) for row in rows if len(row) == 9}
        total, sizes = 0, {}
        for folder, _, names in os.walk(self.path):
            for name in names:
                with suppress(OSError):
                    details = os.lstat(os.path.join(folder, name))
                    if stat.S_ISREG(details.st_mode):
                        total += details.st_size
                        if details.st_size >= LARGE_ENOUGH:
                            path = system.local_path(os.path.relpath(os.path.join(folder, name), self.path))
                            sizes[posixpath.join(posixpath.basename(self.path.rstrip("/")), path)] = details.st_size
        return total, sizes

    def tree(self):
        """Everything in a folder and those below, as {path: (kind, size, mode)}."""
        if self.host:
            output = self.run(f"find {shlex.quote(self.path.rstrip('/'))}/ -mindepth 1 -printf '%y\\0%s\\0%m\\0%P\\0'",
                              timeout=600)
            fields = output.split(b"\0")
            if fields[-1] or (len(fields) - 1) % 4:
                raise OSError("Unexpected output from remote find")
            return {os.fsdecode(fields[i + 3]): (os.fsdecode(fields[i]), int(fields[i + 1]), int(fields[i + 2], 8))
                    for i in range(0, len(fields) - 1, 4)}

        def fail(error):
            # Otherwise an unreadable folder would look like an empty one.
            raise error

        result = {}
        for folder, folders, names in os.walk(self.path, onerror=fail):
            for name in (*folders, *names):
                path = os.path.join(folder, name)
                details = os.lstat(path)
                kind = next((kind for kind, test in (("f", stat.S_ISREG), ("d", stat.S_ISDIR), ("l", stat.S_ISLNK))
                             if test(details.st_mode)), "?")
                result[system.local_path(os.path.relpath(path, self.path))] = kind, details.st_size, stat.S_IMODE(details.st_mode)
        return result

    def preview(self, name, limit=65536):
        """Return the start of a file as text."""
        path = self.child(name).path
        if self.host:
            # Only a regular file, because reading a pipe or device could block.
            content = self.run(f"[ -f {shlex.quote(path)} ] && head -c {limit + 1} -- {shlex.quote(path)}")
        else:
            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    raise OSError("Only regular files can be viewed")
                content = file.read(limit + 1)
        if b"\0" in content:
            return "Binary file"
        text = content[:limit].decode("utf-8", "replace")
        return text + (f"\n\nOnly the first {limit // 1024} KiB are shown." if len(content) > limit else "")

    def run(self, script, timeout=30):
        result = run_script(self.host, script, timeout=timeout)
        if result.returncode:
            raise OSError(command_error(result))
        return result.stdout

    def list_entries(self):
        if self.host:
            # %Y is the type that a link leads to.
            # Numbers for owners: find looks names up for every file, which
            # takes long on servers that ask a directory service.
            command = (
                f"find {shlex.quote(self.path)}/ -mindepth 1 -maxdepth 1 "
                r"-printf '%y\0%Y\0%s\0%T@\0%M\0%U\0%G\0%f\0'"
            )
            output = run_script(self.host, command, timeout=LISTING_TIMEOUT)
            if output.returncode:
                raise OSError(os.fsdecode(output.stderr).strip() or "SSH directory listing failed")
            fields = output.stdout.split(b"\0")
            if fields[-1] or (len(fields) - 1) % 8:
                raise OSError("Unexpected output from remote find")
            records = [fields[i:i + 8] for i in range(0, len(fields) - 1, 8)]
            users, groups = owner_names(self.host, {record[5] for record in records}, {record[6] for record in records})
            return [
                Entry(os.fsdecode(name), os.fsdecode(kind), int(size), float(modified), leads_to == b"d",
                      os.fsdecode(mode), f"{users.get(user, os.fsdecode(user))} {groups.get(group, os.fsdecode(group))}")
                for kind, leads_to, size, modified, mode, user, group, name in records
            ]

        entries = []
        with os.scandir(self.path) as directory:
            for item in directory:
                try:
                    kind = "l" if item.is_symlink() else (
                        "d" if item.is_dir() else "f" if item.is_file() else "?"
                    )
                    details = item.stat(follow_symlinks=False)
                    entries.append(Entry(item.name, kind, details.st_size, details.st_mtime, item.is_dir(),
                                         stat.filemode(details.st_mode)))
                except FileNotFoundError:
                    continue
        return entries


# A listing of a large folder on a slow disk can take a while.
LISTING_TIMEOUT = 120
# The names of user and group numbers on each server, as far as they are known.
OWNERS = {}


def owner_names(host, users, groups):
    """Names for the user and group numbers of a server, looked up once each."""
    known_users, known_groups = OWNERS.setdefault(host, ({}, {}))
    unknown = [(b"passwd", number) for number in users - known_users.keys()]
    unknown += [(b"group", number) for number in groups - known_groups.keys()]
    if unknown:
        for number in (number for _, number in unknown):
            if not number.isdigit():
                raise OSError("Unexpected output from remote find")
        script = "; ".join(f"getent {kind.decode()} {' '.join(n.decode() for k, n in unknown if k == kind)}"
                           for kind in (b"passwd", b"group") if any(k == kind for k, _ in unknown))
        try:
            # getent fails for numbers without a name, and is missing on macOS.
            lines = run_script(host, script + "; true", timeout=LISTING_TIMEOUT).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            lines = []
        names = {}
        for line in lines:
            parts = line.split(b":")
            if len(parts) >= 3 and parts[2].isdigit():
                names.setdefault((parts[2], len(parts) == 4), os.fsdecode(parts[0]))
        for kind, number in unknown:
            # A group line has 4 fields, a passwd line 7.
            is_group = kind == b"group"
            (known_groups if is_group else known_users)[number] = names.get((number, is_group), os.fsdecode(number))
    return known_users, known_groups


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str
    size: int = 0
    modified: float = 0
    leads_to_directory: bool = False
    # Such as drwxr-xr-x, and user with group.
    permissions: str = ""
    owner: str = ""

    @property
    def is_directory(self):
        """Whether it can be opened, which includes links to directories."""
        return self.kind == "d" or self.leads_to_directory


UNITS = {b"": 1, b"K": 1 << 10, b"M": 1 << 20, b"G": 1 << 30, b"T": 1 << 40}


class RateReader:
    """Reads the lines bbcp prints every few seconds with -P."""

    progress_line = re.compile(rb"^bbcp: \S+ \S+ +(?:(\d+)%|not) done; ([\d.]+) ([KMGT]?)B/s(?:, avg ([\d.]+) ([KMGT]?)B/s)?")
    percent = None
    speed = 0.0
    # Protocol 1 announces and measures every file separately.
    per_file = False

    def read_rate(self, line):
        if line.startswith(b"bbcp: Creating "):
            self.per_file = True
        match = self.progress_line.match(line)
        if match:
            self.percent = int(match[1]) if match[1] else None
            # The average is steadier, which makes the time left useful.
            number, unit = (match[4], match[5]) if match[4] else (match[2], match[3])
            self.speed = float(number) * UNITS[unit]


class DirectoryProgress(RateReader):
    # bbcp's verbose output also reports the indexed total and emits one
    # completion line per copied file.
    total_line = re.compile(rb"^bbcp: Copying (\d+) files?(?: and \d+ links?)? in ")
    completion_line = re.compile(rb"^File .+ created; (\d+) bytes at .*B/s")
    # A copy that continues finishes a file that arrived before it stopped.
    finalized_line = re.compile(rb"^File .+ copy appears to have completed; finalizing")

    def __init__(self):
        self.position = 0
        self.partial_line = b""
        self.total = None
        self.completed = 0
        self.completed_bytes = 0
        # With protocol 1, the file that is being copied now.
        self.current = None
        # The size of everything, and of at least the larger files by path.
        self.size = None
        self.sizes = {}

    def update(self, log, end, finished):
        # Read each record once, even if many small files finish between polls.
        while self.position < end:
            chunk = log.read_at(min(65536, end - self.position), self.position)
            if not chunk:
                break
            self.position += len(chunk)
            lines = (self.partial_line + chunk).split(b"\n")
            self.partial_line = lines.pop()
            for line in lines:
                self.count(line)
        if finished and self.partial_line:
            self.count(self.partial_line)
            self.partial_line = b""

    def count(self, line):
        self.read_rate(line)
        match = self.total_line.match(line)
        if match:
            self.total = int(match[1])
        elif line.startswith(b"bbcp: Creating "):
            self.current, self.percent = os.fsdecode(line[15:].strip()), None
        else:
            match = self.completion_line.match(line)
            if match:
                self.completed += 1
                self.completed_bytes += int(match[1])
                if self.per_file:
                    self.current = self.percent = None
            elif self.finalized_line.match(line):
                self.completed += 1

    @property
    def current_size(self):
        """The size of the file being copied, or 0 if it is small or unknown."""
        parts = (self.current or "").split("/")
        # The sizes have paths that start at the copied folder.
        return next((self.sizes[path] for path in ("/".join(parts[at:]) for at in range(len(parts)))
                     if path in self.sizes), 0)

    @property
    def fraction(self):
        if self.total and (self.per_file or self.percent is None) and self.total > 1:
            part = (self.percent or 0) / 100
            if self.per_file and self.size:
                return min(1.0, (self.completed_bytes + part * self.current_size) / self.size)
            # Without sizes, every file counts the same.
            return min(1.0, (self.completed + part) / self.total)
        return None if self.percent is None else min(1.0, self.percent / 100)

    def summary(self, running):
        if self.total is not None:
            return f"Directory progress: {self.completed}/{self.total} files copied"
        if self.completed:
            return f"Directory progress: {self.completed} files copied"
        return "Preparing directory transfer…" if running else ""


class StreamProgress(RateReader):
    # The size of a stream is not known in advance.
    fraction = None
    # A streamed folder has no bbcp file index. The receiving tar lists each
    # extracted name, one per line, and bbcp's progress lines carry the rate.
    rate_line = re.compile(rb"^bbcp: .*?([\d.]+ [KMGT]?B/s)")

    def __init__(self):
        self.position = 0
        self.partial_line = b""
        self.completed = 0
        self.rate = ""

    update = DirectoryProgress.update

    def count(self, line):
        self.read_rate(line)
        if line.startswith(b"bbcp:"):
            match = self.rate_line.match(line)
            if match:
                self.rate = match[1].decode()
        elif line.strip() and not line.startswith((b"tar:", b"bbcptui:")) and not line.endswith(b"/"):
            self.completed += 1

    def summary(self, running):
        if not self.completed:
            return "Starting folder stream…" if running else ""
        rate = f" · {self.rate}" if running and self.rate else ""
        return f"Stream progress: {self.completed} files received{rate}"


@dataclass
class Transfer:
    source: Location
    directory: Location
    recursive: bool
    state: str = "Pending"
    output: str = ""
    priority: int = 1
    progress: str = ""
    stream: bool = False
    compress: bool = False
    verify: str = "Off"
    streams: int = 32
    # Streamed folders send files larger than this with bbcp instead of tar.
    large_file_bytes: int = 16 * 1024 * 1024
    # "" for a plain bbcp copy; "tar" or "large" for the two parts of a stream.
    phase: str = ""
    large_files: tuple = ()
    list_path: str = ""
    earlier_output: str = ""
    output_body: str = ""
    # Folders are measured while they wait or are copied.
    size: int | None = None
    # The larger files in a folder. See Location.measure.
    file_sizes: dict = field(default_factory=dict)
    started: float = 0
    ended: float = 0
    fraction: float | None = None
    speed: float = 0
    files: int | None = None
    # Several files from one folder, copied together. `source` is the folder.
    names: tuple = ()
    sizes: tuple = ()
    # Replace files that are already there, and merge folders.
    overwrite: bool = False
    # Bytes per second, or 0. Taken from the queue when the transfer starts.
    speed_limit: int = 0
    # Continue files that an earlier try left incomplete, with notes about them
    # in this folder on the receiving side. bbcp's own choice is ~/.bbcp, which
    # is where the app installs the program.
    resume: str = ""
    # When bbcp was done. `ended` is later if the copy is compared afterwards.
    copied: float = 0
    # How often bbcp was started again to continue after a pause.
    restarts: int = 0

    @property
    def restart_folder(self):
        """Where the receiving bbcp notes what it has of each file, so that a
        copy that stopped can continue. Streams cannot. The watcher chooses its own."""
        if self.resume:
            return self.resume
        if self.phase == "tar":
            return ""
        # On a server, relative to the home folder, where bbcp starts.
        return RESTART_FOLDER if self.directory.host else system.local_path(str(local_restart_folder()))

    @property
    def expected(self):
        """The size of what bbcp copies in this phase, and of its files."""
        if self.names:
            return self.size, dict(zip(self.names, self.sizes))
        if self.phase == "large":
            sizes = [self.file_sizes.get(posixpath.normpath(path)) for path in self.large_files]
            return None if None in sizes else sum(sizes), self.file_sizes
        return self.size, self.file_sizes

    @property
    def mode(self):
        if self.stream:
            limit = self.large_file_bytes // (1024 * 1024)
            parts = [f"tar stream, files over {limit} MiB via bbcp"]
        else:
            parts = ["per file"]
        parts.append("compressed" if self.compress else "uncompressed")
        parts.append(f"verify {self.verify.lower()}")
        parts.append(f"{self.streams} streams")
        if self.speed_limit:
            parts.append(f"limited to {self.speed_limit / (1 << 20):.2f} MiB/s")
        return ", ".join(parts)

    @property
    def target(self):
        if self.names:
            return self.directory
        return self.directory.child(posixpath.basename(self.source.path))

    @property
    def label(self):
        if self.names:
            return f"{len(self.names)} files: {', '.join(self.names[:20])}"
        return posixpath.basename(self.source.path)

    @property
    def pairs(self):
        """The source and target of every item."""
        if self.names:
            return [(self.source.child(name), self.directory.child(name)) for name in self.names]
        return [(self.source, self.target)]

    @property
    def source_parts(self):
        parent, name = posixpath.split(self.source.path.rstrip("/"))
        # find would read a leading "-" as an option.
        return parent or "/", f"./{name}" if name.startswith("-") else name

    def check(self):
        if not self.target.host and not os.path.isdir(self.directory.path):
            raise NotADirectoryError(f"Destination directory is missing: {self.directory}")
        for source, target in self.pairs:
            self.check_pair(source, target)

    def check_pair(self, source_location, target_location):
        if any(character in str(location)
               for location in (source_location, target_location) for character in "\t\n\r\v\f\x1a"):
            raise ValueError("bbcp paths cannot contain tabs or line breaks")
        if source_location.host == target_location.host:
            source = source_location.path
            target = target_location.path
            if not source_location.host:
                source = system.local_path(os.path.realpath(source))
                target = system.local_path(os.path.realpath(target))
            if target == source or (self.recursive and target.startswith(source.rstrip("/") + "/")):
                raise ValueError("Destination is inside the source")
        # The large-file part writes into the folder the tar part created.
        if (not target_location.host and self.phase != "large" and not self.overwrite
                and os.path.lexists(target_location.path)):
            raise FileExistsError(f"Destination already exists: {target_location}")
        if not source_location.host:
            is_expected_type = os.path.isdir if self.recursive else os.path.isfile
            if os.path.islink(source_location.path) or not is_expected_type(source_location.path):
                raise OSError(f"Source changed: {source_location}")

    def command(self, binary, remote):
        self.check()
        args = [binary, "-P", "2", "-s", str(self.streams), "-w", WINDOW]
        if self.phase != "tar":
            args.append("-v")
        if self.compress:
            args.extend(["-c", COMPRESSION_LEVEL])
        if self.verify != "Off":
            args.extend(["-E", CHECKSUM])
        if self.overwrite:
            args.append("-f")
        if self.restart_folder:
            args.extend(["-a", self.restart_folder])
        if self.speed_limit:
            args.extend(["-x", str(self.speed_limit)])
        for option, host in (("-S", self.source.host), ("-T", self.target.host)):
            if host:
                args.extend([option, bbcp_ssh(host, remote.executable(host))])
        if self.source.host and not self.target.host:
            args.append("-z")
        if self.phase == "tar":
            return [*args, "-N", "io", *self.stream_programs()]
        if self.phase == "large":
            # -d makes the listed relative paths keep their folders at the target.
            parent, _ = self.source_parts
            base = f"{self.source.host}:{parent}" if self.source.host else parent
            return [*args, "-d", base.rstrip("/") + "/", "-I", self.list_path,
                    str(self.directory).rstrip("/") + "/"]
        if self.names:
            return [*args, "-I", self.list_path, str(self.directory).rstrip("/") + "/"]
        if self.recursive:
            args.append("-r")
            return [*args, str(self.source), str(self.directory).rstrip("/") + "/"]
        return [*args, str(self.source), str(self.target)]

    def large_file_test(self):
        return f"-type f -size +{self.large_file_bytes}c"

    def scan_script(self):
        """List the files a stream hands to bbcp, NUL-separated and relative to the parent."""
        parent, name = self.source_parts
        return f"cd -- {shlex.quote(parent)} && find {shlex.quote(name)} {self.large_file_test()} -print0"

    def stream_programs(self):
        parent, name = self.source_parts
        quoted_name = shlex.quote(name)
        # Build the list first so a find error fails the job; in a pipeline
        # only tar's exit status would count.
        send = (
            f"cd -- {shlex.quote(parent)} || exit 2\n"
            'list=$(mktemp) || exit 2\n'
            "trap 'rm -f \"$list\"' EXIT\n"
            f"find {quoted_name} \\( {self.large_file_test()} \\) -prune -o -print0 > \"$list\" || exit 2\n"
            # Keep macOS tar from adding ._ files with Mac-only metadata.
            'COPYFILE_DISABLE=1 tar --null --no-recursion -T "$list" -cf -'
        )
        # Refuse to merge into an existing destination, like per-file copies.
        receive = (
            f"cd -- {shlex.quote(self.directory.path)} || exit 2\n"
            f"if [ -e {quoted_name} ] || [ -L {quoted_name} ]; then\n"
            f"    echo {shlex.quote(f'bbcptui: Destination already exists: {self.target}')} >&2; exit 17\n"
            "fi\n"
            "exec tar --no-same-owner -xvf - >&2"
        )
        programs = []
        for location, script in ((self.source, send), (self.directory, receive)):
            program = shell_program(script)
            programs.append(f"{location.host}:{program}" if location.host else program)
        return programs

    def write_large_file_list(self):
        paths = [str(source) for source, _ in self.pairs] if self.names else self.large_files
        if any("\n" in path or "\r" in path for path in paths):
            raise ValueError("Files with line breaks in their names cannot be listed for bbcp")
        with tempfile.NamedTemporaryFile(
            # bbcp reads lines that end in \n alone, also on Windows.
            "w", encoding="utf-8", errors="surrogateescape", newline="\n", prefix="bbcptui-", suffix=".list", delete=False,
        ) as stream:
            stream.write("".join(f"{path}\n" for path in paths))
        self.list_path = stream.name

    def remove_large_file_list(self):
        if self.list_path:
            with suppress(OSError):
                os.unlink(self.list_path)
            self.list_path = ""

    def verify_process(self, location, output, errors):
        """Hash every file of this job's copy at location, keyed by relative path,
        in the background."""
        if system.WINDOWS and not location.host:
            return system.Task(lambda stopped: self.hash_here(location, stopped), output, errors)
        names = b"".join(os.fsencode(name) + b"\0" for name in self.names)
        return start_script(location.host, self.verify_script(location), names, output, errors)

    def hash_here(self, location, stopped):
        """What verify_script prints, in Python, for Windows."""
        if self.names:
            return system.hash_files(location.path, self.names, stopped)
        parent, name = posixpath.split(location.path.rstrip("/"))
        names = system.find_files(parent, name) if self.recursive else [name]
        return system.hash_files(parent, names, stopped)

    def verify_script(self, location):
        """The names of files copied together are read from standard input."""
        if self.names:
            return f"cd -- {shlex.quote(location.path)} && xargs -0 {VERIFY_HASH} --"
        parent, name = posixpath.split(location.path.rstrip("/"))
        quoted = shlex.quote(name)
        if self.recursive:
            listing = (
                'list=$(mktemp) || exit 2\n'
                "trap 'rm -f \"$list\"' EXIT\n"
                f'find {quoted} -type f -print0 > "$list" || exit 2\n'
                f'LC_ALL=C sort -z "$list" | xargs -0r {VERIFY_HASH} --'
            )
        else:
            listing = f"{VERIFY_HASH} -- {quoted}"
        return f"cd -- {shlex.quote(parent or '/')} || exit 2\n{listing}"


# A paused copy runs for a moment at this interval. Otherwise bbcp gives up after
# a minute without a sign of life, and firewalls forget idle connections.
PULSE_INTERVAL = 20
PULSE = 0.3
# A longer pause ends bbcp, which starts again on resume and continues where it
# stopped. So does a copy that failed while paused or soon after it went on,
# since its connections were probably lost meanwhile.
PAUSE_HOLD = 60
AFTER_PAUSE = 30
MOST_RESTARTS = 3
RESTART_FOLDER = ".bbcp-restart"


def local_restart_folder():
    return debug.folder() / "restart"


class Background:
    """Run a command without blocking the interface and collect its output."""

    def __init__(self, host, script):
        self.output, self.errors = tempfile.TemporaryFile(), tempfile.TemporaryFile()
        try:
            self.process = start_script(host, script, b"", self.output, self.errors)
        except OSError:
            self.close()
            raise

    def poll(self):
        """Return None while running, else (returncode, stdout bytes, last stderr line)."""
        if self.process.poll() is None:
            return None
        self.output.seek(0)
        self.errors.seek(0)
        output, errors = self.output.read(), os.fsdecode(self.errors.read()).strip()
        self.close()
        detail = errors.splitlines()[-1] if errors else f"exit code {self.process.returncode}"
        return self.process.returncode, output, detail

    def cancel(self):
        if self.process.poll() is None:
            with suppress(ProcessLookupError):
                system.kill(self.process)
            self.process.wait()
        self.close()

    def close(self):
        self.output.close()
        self.errors.close()


class Verification:
    """Hash the source and the copy on their own hosts and compare the results."""

    def __init__(self, job):
        self.job = job
        self.processes = []
        for location in (job.source, job.target):
            output, errors = tempfile.TemporaryFile(), tempfile.TemporaryFile()
            try:
                process = job.verify_process(location, output, errors)
            except OSError:
                output.close()
                errors.close()
                self.cancel()
                raise
            self.processes.append((process, output, errors))

    def poll(self):
        """Return None while hashing, else (passed, report)."""
        if any(process.poll() is None for process, _, _ in self.processes):
            return None
        results = []
        for (process, output, errors), side in zip(self.processes, ("source", "destination")):
            output.seek(0)
            errors.seek(0)
            text, problem = os.fsdecode(output.read()), os.fsdecode(errors.read()).strip()
            output.close()
            errors.close()
            if process.returncode:
                detail = problem.splitlines()[-1] if problem else f"exit code {process.returncode}"
                return False, f"Verify failed: could not hash the {side}: {detail}"
            results.append(parse_hashes(text))
        source, target = results
        if not source:
            return False, "Verify failed: no files found at the source"
        missing = sorted(set(source) - set(target))
        different = sorted(path for path in source if path in target and source[path] != target[path])
        if not missing and not different:
            return True, f"Verified {len(source)} file(s) with {VERIFY_HASH}"
        lines = [f"Verify failed: {len(different)} different, {len(missing)} missing of {len(source)} file(s)"]
        lines += [f"  different  {path}" for path in different[:50]]
        lines += [f"  missing    {path}" for path in missing[:50]]
        if len(different) > 50 or len(missing) > 50:
            lines.append("  (list truncated)")
        return False, "\n".join(lines)

    def cancel(self):
        for process, output, errors in self.processes:
            if process.poll() is None:
                with suppress(ProcessLookupError):
                    system.kill(process)
                process.wait()
            output.close()
            errors.close()
        self.processes = []


def parse_hashes(text):
    hashes = {}
    for line in text.splitlines():
        digest, separator, path = line.partition("  ")
        if separator:
            hashes[path] = digest
    return hashes


class TransferQueue:
    def __init__(self, binary, allow_remote_install=True):
        self.binary = binary
        self.remote = RemoteBBCP(binary, allow_remote_install)
        self.jobs = []
        # New jobs start at once until the queue is stopped.
        self.enabled = True
        # Called with each job that has ended, whatever the result.
        self.on_finish = lambda job: None
        # Called with each bbcp command line before it starts.
        self.on_command = lambda command: None
        # Returns the limit for a transfer that is about to start.
        self.speed_limit = lambda: 0
        self.active = None
        self.process = None
        self.log = None
        self.stop_state = None
        self.urgent = None
        self.latest_output = None
        self.receiving_binary = None
        self.directory_progress = None
        self.verification = None
        self.scan = None
        # When the transfers were paused, or None.
        self.paused = None
        # Whether the paused copy runs for a moment, and when that changes.
        self.pulsing, self.pulse = False, 0
        # bbcp was ended to continue after the pause, or is being ended for it.
        self.parked = self.parking = False
        # When the last pause ended, and the copy that was running then.
        self.resumed = (0, None)

    def pause(self):
        """Freeze the running copy where it is, and start no others."""
        if self.paused is None:
            self.paused = time.time()
            self.pulsing, self.pulse = False, time.monotonic() + PULSE_INTERVAL
            self.signal(system.stop)

    def resume(self):
        if self.paused is None:
            return
        if self.active:
            # The pause does not count for the duration and the average speed.
            self.active.started += time.time() - self.paused
        self.paused = None
        self.resumed = (time.monotonic(), self.active)
        if self.parked:
            self.parked = False
            self.restart(self.active)
            return
        self.signal(system.resume)

    def signal(self, action):
        """Pause, resume or end the running copy with a function of system.
        False if there is none."""
        if not self.process or self.process.poll() is not None:
            return False
        try:
            action(self.process)
        except ProcessLookupError:
            return False
        return True

    def keep_alive(self):
        """Let a paused copy run for a moment from time to time, and end it
        after a while. It continues on resume."""
        job = self.active
        if (not self.parking and job and job.restart_folder and time.time() - self.paused >= PAUSE_HOLD
                and self.signal(system.kill)):
            self.parking = True
            debug.LOG.debug("%s: ended for the long pause", job.label)
            return
        if time.monotonic() >= self.pulse:
            self.pulsing = not self.pulsing
            self.pulse = time.monotonic() + (PULSE if self.pulsing else PULSE_INTERVAL)
            self.signal(system.resume if self.pulsing else system.stop)

    @property
    def has_work(self):
        return self.active is not None or any(job.state == "Pending" for job in self.jobs)

    def next_job(self):
        """The next job to start, or None while its server is being checked."""
        job = max((job for job in self.jobs if job.state == "Pending"),
                  key=lambda job: job.priority, default=None)
        if job and {job.source.host, job.directory.host} & self.remote.checking:
            return None
        return job

    def set_priority(self, job, priority):
        if job.state != "Pending":
            return
        job.priority = priority
        if priority == 5:
            self.urgent = job
            self.cancel("Interrupted")

    def remove(self, index):
        job = self.jobs[index]
        if job is self.active:
            return
        if job is self.urgent:
            self.urgent = None
        self.jobs.pop(index)

    def publish(self, job, *parts):
        job.output = "\n".join(part for part in (f"Mode: {job.mode}", job.earlier_output, *parts) if part)
        self.latest_output = (job, job.output)

    def finish(self, job, state, message=""):
        level = logging.WARNING if state in ("Failed", "Verify failed") else logging.DEBUG
        debug.LOG.log(level, "%s: %s in %.1fs\n%s", job.label, state, time.time() - job.started,
                      debug.short("\n".join(part for part in (job.earlier_output, job.output_body, message) if part)))
        job.state = state
        if message:
            job.earlier_output = "\n".join(part for part in (job.earlier_output, job.output_body, message) if part)
            job.output_body = ""
            self.publish(job)
        job.remove_large_file_list()
        job.ended = time.time()
        self.active = None
        self.on_finish(job)

    def tick(self):
        if self.paused is not None:
            self.keep_alive()
            # What is done stays as it is, so that no next step begins. A copy
            # that failed or was cancelled ends now.
            if not self.process or not self.process.poll():
                return
        if self.verification:
            result = self.verification.poll()
            if result is None:
                return
            job, (passed, report) = self.active, result
            self.verification = None
            self.finish(job, "Verified" if passed else "Verify failed", report)
        if self.scan:
            result = self.scan.poll()
            if result is None:
                return
            job, self.scan = self.active, None
            returncode, output, detail = result
            if returncode:
                self.finish(job, "Failed", f"Could not list large files at the source: {detail}")
            else:
                job.large_files = tuple(os.fsdecode(path) for path in output.split(b"\0") if path)
                self.start(job, "tar")
            return
        if self.active:
            job = self.active
            finished = self.process.poll()
            end = self.log.size()
            output = os.fsdecode(self.log.read_at(8192, max(0, end - 8192)))
            if self.directory_progress is not None:
                self.directory_progress.size, self.directory_progress.sizes = job.expected
                self.directory_progress.update(self.log, end, finished is not None)
                job.fraction, job.speed = self.directory_progress.fraction, self.directory_progress.speed
                # A single file has no files to count.
                job.progress = self.directory_progress.summary(running=finished is None) if job.recursive or job.names else ""
                if (job.recursive or job.names) and job.phase != "large":
                    job.files = self.directory_progress.completed

            if finished and self.may_continue(job):
                self.park(job, output)
                return
            if finished is not None:
                job.copied = time.time()
                job.state = "Done" if finished == 0 else self.stop_state or "Failed"
                if job.state == "Failed" and not output.strip():
                    output = (
                        f"bbcp exited with status {finished}" if finished > 0
                        else f"bbcp terminated by signal {-finished}"
                    )
                if job.state == "Failed" and "Insufficient space" in output:
                    output = (
                        f"{output.rstrip()}\n"
                        f"Receiving directory: {job.directory}\n"
                        f"Receiving bbcp: {self.receiving_binary}"
                    )

            job.output_body = "\n".join(part for part in (output.rstrip(), job.progress) if part)
            if not output.strip() and not job.progress and finished is not None:
                job.output_body = job.state
            self.publish(job, job.output_body)
            if finished is None:
                return
            self.log.close()
            self.process = self.log = self.directory_progress = None
            if job.state == "Done" and job.phase == "tar" and job.large_files:
                job.earlier_output = "\n".join(
                    part for part in (job.earlier_output, job.output_body,
                                      f"Copying {len(job.large_files)} large file(s) with bbcp…") if part
                )
                job.output_body = ""
                self.start(job, "large")
                return
            if job.state == "Done" and job.verify == "Full":
                try:
                    self.verification = Verification(job)
                except OSError as error:
                    self.finish(job, "Verify failed", f"Verify failed: {error}")
                else:
                    job.state = "Verifying"
                    job.earlier_output = "\n".join(
                        part for part in (job.earlier_output, job.output_body,
                                          f"Verifying with {VERIFY_HASH} on both hosts…") if part
                    )
                    job.output_body = ""
                    self.publish(job)
                return
            self.finish(job, job.state)

        if self.paused is not None:
            return
        job = self.urgent
        self.urgent = None
        if job is None and self.enabled:
            job = self.next_job()
        if job is None:
            return
        if system.WINDOWS:
            # Streams need tar and sh on this side.
            job.stream = False
        job.started, job.fraction, job.speed = time.time(), None, 0
        job.output = job.progress = job.earlier_output = job.output_body = ""
        job.large_files = ()
        job.restarts = 0
        self.stop_state = None
        if not job.stream:
            self.start(job, "")
            return
        # A streamed folder first lists the files large enough to go to bbcp.
        job.phase = "scan"
        try:
            job.check()
            self.scan = Background(job.source.host, job.scan_script())
        except (OSError, ValueError) as error:
            self.active = job
            self.finish(job, "Failed", str(error))
            return
        self.active = job
        job.state = "Scanning"
        self.publish(job, "Listing files for the bbcp handoff…")

    def may_continue(self, job):
        """Whether a copy that ended with an error is to start again, since a
        pause is the likely reason."""
        if self.stop_state or not job.restart_folder or job.restarts >= MOST_RESTARTS:
            return False
        when, paused_job = self.resumed
        recently = paused_job is job and time.monotonic() - when < AFTER_PAUSE
        return self.parking or self.paused is not None or recently

    def park(self, job, output):
        """Note that bbcp ended, to continue it on resume, or at once if that was already."""
        debug.LOG.debug("%s: bbcp ended, continuing it %s\n%s", job.label,
                        "after the pause" if self.paused is not None else "now", debug.short(output))
        self.log.close()
        self.process = self.log = None
        self.parking = False
        job.restarts += 1
        note = ("Paused for a while, so bbcp stopped. It continues where it was when you resume."
                if self.paused is not None else "bbcp stopped during the pause, likely because its connection was lost. "
                   "Continuing where it was…")
        job.earlier_output = "\n".join(part for part in (job.earlier_output, note) if part)
        job.output_body = ""
        if self.paused is not None:
            self.parked = True
            self.publish(job)
            return
        self.restart(job)

    def restart(self, job):
        """Start bbcp again for the phase it was in, keeping the progress so far."""
        self.start(job, job.phase, again=True)

    def start(self, job, phase, again=False):
        job.phase = phase
        log = LogFile()
        try:
            if phase == "large" or job.names:
                job.write_large_file_list()
            job.speed_limit = self.speed_limit()
            command = job.command(self.binary, self.remote)
            debug.LOG.debug("Starting %s (%s): %s", job.label, phase or "copy", subprocess.list2cmdline(command)
                            if system.WINDOWS else shlex.join(command))
            self.on_command(command)
            receiver = self.remote.executable(job.directory.host) if job.directory.host else self.binary
            if job.restart_folder and not job.directory.host:
                os.makedirs(job.restart_folder, exist_ok=True)
            self.process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=log.writer, stderr=subprocess.STDOUT, **system.POPEN,
            )
        except (OSError, ValueError) as error:
            log.close()
            self.active = job
            self.finish(job, "Failed", str(error))
            return
        self.log, self.active = log, job
        self.receiving_binary = receiver
        if again and self.directory_progress is not None:
            # The new bbcp skips the files that are there, without a line for them.
            self.directory_progress.position, self.directory_progress.partial_line = 0, b""
        elif phase == "tar":
            self.directory_progress = StreamProgress()
        else:
            self.directory_progress = DirectoryProgress()
            if phase == "large" or job.names:
                self.directory_progress.total = len(job.names or job.large_files)
        job.state, job.progress = "Running", ""
        self.publish(job)

    def cancel(self, state="Cancelled"):
        if self.parked and self.active:
            self.parked = False
            self.finish(self.active, state)
            return
        for name in ("verification", "scan"):
            task = getattr(self, name)
            if task:
                task.cancel()
                setattr(self, name, None)
                self.finish(self.active, state)
                return
        if self.process:
            # Also if bbcp just ended for a pause, so that it does not continue.
            self.signal(system.kill)
            self.stop_state = state

    def close(self):
        self.cancel()
        if self.process:
            self.process.wait()
            self.log.close()
