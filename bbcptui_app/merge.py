"""Finds what a copy of a folder lacks, for completing it."""

import posixpath
from dataclasses import dataclass, field

from .panel import count
from .transfers import Location


@dataclass
class Difference:
    """What has to be copied so that `target` has everything in `source`."""

    source: Location
    target: Location
    # Paths of folders that are missing as a whole.
    folders: list = field(default_factory=list)
    # Folders that both sides have, with the names and sizes of files to copy.
    files: dict = field(default_factory=dict)
    missing: int = 0
    incomplete: int = 0
    same: int = 0
    # Left alone: files that are larger than here, links, and other types.
    different: int = 0

    @property
    def is_complete(self):
        return not self.folders and not self.files

    @property
    def summary(self):
        lacking = [count(self.missing, "file")] if self.missing else []
        if self.folders:
            lacking.append(count(len(self.folders), "folder"))
        parts = [f"{' and '.join(lacking)} missing"] if lacking else []
        if self.incomplete:
            parts.append(f"{count(self.incomplete, 'file')} smaller or unfinished")
        if self.same:
            parts.append(f"{count(self.same, 'file')} already there with the same size")
        if self.different:
            parts.append(f"{count(self.different, 'link or different file')} left alone")
        return ", ".join(parts) or "both are empty"


def is_unfinished(here, there):
    """Whether a file is what an interrupted copy leaves behind."""
    _, size, mode = here
    _, copied, copied_mode = there
    # While bbcp writes a file, only its owner can write to it and nobody can
    # read it, or it has the setuid bit. The last part can arrive before others.
    return copied < size or copied_mode != mode and (copied_mode == 0o200 or bool(copied_mode & ~mode & 0o4000))


def compare(source, target):
    """Compare two folders by the names and sizes of what is in them."""
    here, there = source.tree(), target.tree()
    result = Difference(source, target)
    absent = set()
    # Folders come before what is in them.
    for path in sorted(here, key=lambda path: path.split("/")):
        kind, size, _ = here[path]
        folder, name = posixpath.split(path)
        other = there.get(path)
        if folder in absent:
            # It is copied along with its folder.
            if kind == "d":
                absent.add(path)
        elif kind == "d":
            if other is None:
                absent.add(path)
                result.folders.append(path)
            elif other[0] != "d":
                absent.add(path)
                result.different += 1
        elif kind != "f" or other and other[0] != "f":
            # bbcp copies no links, so a missing one cannot be completed.
            result.different += other is None or other[0] != kind
        elif other is None or is_unfinished(here[path], other):
            result.files.setdefault(folder, []).append((name, size, other is not None))
            if other is None:
                result.missing += 1
            else:
                result.incomplete += 1
        elif other[1] == size:
            result.same += 1
        else:
            result.different += 1
    return result
