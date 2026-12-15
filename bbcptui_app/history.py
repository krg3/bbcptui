import json
import os
from contextlib import suppress
from dataclasses import asdict, dataclass

from .transfers import Location, Transfer

SUCCESS = ("Done", "Verified")


@dataclass
class Record:
    """A transfer that has ended, with enough detail to run it again."""

    source: str
    directory: str
    recursive: bool
    state: str
    started: float
    ended: float
    size: int | None = None
    files: int | None = None
    output: str = ""
    stream: bool = False
    compress: bool = False
    verify: str = "Off"
    streams: int = 32
    large_file_bytes: int = 16 * 1024 * 1024
    names: tuple = ()
    sizes: tuple = ()
    overwrite: bool = False

    @classmethod
    def of(cls, job):
        return cls(
            str(job.source), str(job.directory), job.recursive, job.state, job.started, job.ended,
            job.size, job.files, job.output, job.stream, job.compress, job.verify, job.streams, job.large_file_bytes,
            job.names, job.sizes, job.overwrite,
        )

    @property
    def succeeded(self):
        return self.state in SUCCESS

    @property
    def seconds(self):
        return max(0.0, self.ended - self.started)

    @property
    def label(self):
        return self.transfer().label

    def transfer(self):
        return Transfer(
            Location.parse(self.source), Location.parse(self.directory), self.recursive, size=self.size,
            stream=self.stream, compress=self.compress, verify=self.verify, streams=self.streams,
            large_file_bytes=self.large_file_bytes, names=tuple(self.names), sizes=tuple(self.sizes),
            overwrite=self.overwrite,
        )


class History:
    """Ended transfers, newest first, kept between sessions."""

    limit = 500
    longest_output = 4000

    def __init__(self, path):
        self.path = path
        self.records = []
        self.error = ""
        try:
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    # One damaged line must not lose the rest.
                    with suppress(ValueError, TypeError):
                        self.records.append(Record(**json.loads(line)))
        except FileNotFoundError:
            pass
        except OSError as error:
            self.error = f"Could not read {path}: {error}"
        self.records = self.records[-self.limit:][::-1]

    def view(self, succeeded):
        return [record for record in self.records if record.succeeded == succeeded]

    def add(self, record):
        record.output = record.output[-self.longest_output:]
        self.records.insert(0, record)
        del self.records[self.limit:]
        self.save()

    def remove(self, records):
        gone = {id(record) for record in records}
        self.records = [record for record in self.records if id(record) not in gone]
        self.save()

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".new")
            # Paths of other people's files are nobody else's business.
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8", errors="surrogateescape") as stream:
                stream.writelines(json.dumps(asdict(record)) + "\n" for record in reversed(self.records))
            os.replace(temporary, self.path)
            self.error = ""
        except OSError as error:
            self.error = f"Could not save the history: {error}"
