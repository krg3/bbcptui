import os
import posixpath
import re
import shlex
import signal
import subprocess
import tempfile
from dataclasses import dataclass

from .remote import RemoteBBCP, SSH_OPTIONS, bbcp_ssh, command_error, ssh_command

HOST = re.compile(r"(?:[A-Za-z0-9_][A-Za-z0-9_.-]*@)?[A-Za-z0-9_][A-Za-z0-9_.-]*")


@dataclass(frozen=True)
class Location:
    path: str
    host: str = ""

    @classmethod
    def parse(cls, value, current=None):
        host, separator, path = value.partition(":")
        # Match explicit SSH endpoints. Absolute local paths can contain colons.
        if separator and HOST.fullmatch(host) and path.startswith("/"):
            return cls(posixpath.normpath(path), host)
        if current and current.host:
            return cls(posixpath.normpath(posixpath.join(current.path, value)), current.host)
        base = current.path if current else os.getcwd()
        return cls(os.path.abspath(os.path.join(base, os.path.expanduser(value))))

    def child(self, name):
        return Location(posixpath.normpath(posixpath.join(self.path, name)), self.host)

    def __str__(self):
        return f"{self.host}:{self.path}" if self.host else self.path

    def delete_entries(self, names):
        if not names or any(name in ("", ".", "..") or "/" in name for name in names):
            raise ValueError("Select entries in the current directory")
        command = ["rm", "-r", "--", *(self.child(name).path for name in names)]
        if self.host:
            command = ssh_command(self.host, shlex.join(command))
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True)
        if result.returncode:
            raise OSError(command_error(result))

    def list_entries(self):
        if self.host:
            command = (
                f"find {shlex.quote(self.path)}/ -mindepth 1 -maxdepth 1 "
                r"-printf '%y\0%s\0%f\0'"
            )
            output = subprocess.run(
                ["ssh", *SSH_OPTIONS, self.host, command],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=10,
            )
            if output.returncode:
                raise OSError(os.fsdecode(output.stderr).strip() or "SSH directory listing failed")
            fields = output.stdout.split(b"\0")
            if fields[-1] or (len(fields) - 1) % 3:
                raise OSError("Unexpected output from remote find")
            return [
                Entry(os.fsdecode(fields[i + 2]), os.fsdecode(fields[i]), int(fields[i + 1]))
                for i in range(0, len(fields) - 1, 3)
            ]

        entries = []
        with os.scandir(self.path) as directory:
            for item in directory:
                try:
                    kind = "l" if item.is_symlink() else (
                        "d" if item.is_dir() else "f" if item.is_file() else "?"
                    )
                    entries.append(Entry(item.name, kind, item.stat(follow_symlinks=False).st_size))
                except FileNotFoundError:
                    continue
        return entries


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str
    size: int = 0


class DirectoryProgress:
    # bbcp's percentage messages are for one file. Its verbose output also
    # reports the indexed total and emits one completion line per copied file.
    total_line = re.compile(rb"^bbcp: Copying (\d+) files?(?: and \d+ links?)? in ")
    completion_line = re.compile(rb"^File .+ created; \d+ bytes at .*B/s")

    def __init__(self):
        self.position = 0
        self.partial_line = b""
        self.total = None
        self.completed = 0

    def update(self, fd, end, finished):
        # Read each record once, even if many small files finish between polls.
        while self.position < end:
            chunk = os.pread(fd, min(65536, end - self.position), self.position)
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
        match = self.total_line.match(line)
        if match:
            self.total = int(match[1])
        elif self.completion_line.match(line):
            self.completed += 1

    def summary(self, running):
        if self.total is not None:
            return f"Directory progress: {self.completed}/{self.total} files copied"
        if self.completed:
            return f"Directory progress: {self.completed} files copied"
        return "Preparing directory transfer…" if running else ""


@dataclass
class Transfer:
    source: Location
    directory: Location
    recursive: bool
    state: str = "Pending"
    output: str = ""
    priority: int = 1
    progress: str = ""

    @property
    def target(self):
        return self.directory.child(posixpath.basename(self.source.path))

    def command(self, binary, remote):
        if any(character in str(location)
               for location in (self.source, self.target) for character in "\t\n\r\v\f\x1a"):
            raise ValueError("bbcp paths cannot contain tabs or line breaks")
        if self.source.host == self.target.host:
            source = self.source.path
            target = self.target.path
            if not self.source.host:
                source, target = os.path.realpath(source), os.path.realpath(target)
            if target == source or (self.recursive and target.startswith(source.rstrip("/") + "/")):
                raise ValueError("Destination is inside the source")
        if not self.target.host:
            if not os.path.isdir(self.directory.path):
                raise NotADirectoryError(f"Destination directory is missing: {self.directory}")
            if os.path.lexists(self.target.path):
                raise FileExistsError(f"Destination already exists: {self.target}")
        if not self.source.host:
            is_expected_type = os.path.isdir if self.recursive else os.path.isfile
            if os.path.islink(self.source.path) or not is_expected_type(self.source.path):
                raise OSError(f"Source changed: {self.source}")
        args = [binary, "-v", "-P", "2"]
        for option, host in (("-S", self.source.host), ("-T", self.target.host)):
            if host:
                args.extend([option, bbcp_ssh(host, remote.executable(host))])
        if self.source.host and not self.target.host:
            args.append("-z")
        if self.recursive:
            args.append("-r")
            return [*args, str(self.source), str(self.directory).rstrip("/") + "/"]
        return [*args, str(self.source), str(self.target)]


class TransferQueue:
    def __init__(self, binary, allow_remote_install=True):
        self.binary = binary
        self.remote = RemoteBBCP(binary, allow_remote_install)
        self.jobs = []
        self.enabled = False
        self.active = None
        self.process = None
        self.log = None
        self.stop_state = None
        self.urgent = None
        self.latest_output = None
        self.receiving_binary = None
        self.directory_progress = None

    @property
    def has_work(self):
        return self.active is not None or any(job.state == "Pending" for job in self.jobs)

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

    def tick(self):
        if self.active:
            job = self.active
            finished = self.process.poll()
            fd = self.log.fileno()
            end = os.fstat(fd).st_size
            output = os.fsdecode(os.pread(fd, 8192, max(0, end - 8192)))
            if self.directory_progress is not None:
                self.directory_progress.update(fd, end, finished is not None)
                job.progress = self.directory_progress.summary(running=finished is None)

            if finished is not None:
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

            job.output = "\n".join(part for part in (output.rstrip(), job.progress) if part)
            if not job.output and job.recursive and finished is not None:
                job.output = job.state
            if job.output.strip():
                self.latest_output = (job, job.output)
            if finished is None:
                return
            self.log.close()
            self.active = self.process = self.log = self.directory_progress = None

        job = self.urgent
        self.urgent = None
        if job is None and self.enabled:
            job = max(
                (job for job in self.jobs if job.state == "Pending"),
                key=lambda job: job.priority,
                default=None,
            )
        if job is None:
            self.enabled = False
            return

        log = tempfile.TemporaryFile()
        try:
            command = job.command(self.binary, self.remote)
            receiver = self.remote.executable(job.directory.host) if job.directory.host else self.binary
            self.process = subprocess.Popen(
                command, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        except (OSError, ValueError) as error:
            log.close()
            job.state, job.output = "Failed", str(error)
            self.latest_output = (job, job.output)
            return
        self.log, self.active = log, job
        self.receiving_binary = receiver
        self.directory_progress = DirectoryProgress() if job.recursive else None
        job.state, job.output, job.progress = "Running", "", ""
        self.stop_state = None

    def cancel(self, state="Cancelled"):
        if self.process and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            self.stop_state = state

    def close(self):
        self.cancel()
        if self.process:
            self.process.wait()
            self.log.close()
