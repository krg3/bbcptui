"""Finds what a copy lacks at its destination, and what is there in another size."""

import posixpath
from dataclasses import dataclass, field

from .panel import count
from .transfers import Location


@dataclass
class Conflict:
    """A file that the destination has already, but in another size or unfinished."""

    # From the folder that holds what is copied.
    path: str
    size: int
    existing: int
    # It looks like what a stopped copy leaves.
    unfinished: bool
    # Whether the copy overwrites it. Unfinished ones are, unless the user says otherwise.
    replace: bool = False

    @property
    def note(self):
        if self.unfinished:
            return "unfinished"
        return "larger at destination" if self.existing > self.size else "smaller at destination"


@dataclass
class Difference:
    """What has to be copied so that `target` has the chosen things in `source`."""

    source: Location
    target: Location
    # Paths of folders that are missing as a whole.
    folders: list = field(default_factory=list)
    # Folders that both sides have, with the names and sizes of missing files.
    files: dict = field(default_factory=dict)
    conflicts: list = field(default_factory=list)
    same: int = 0
    # Left alone: links, and things that are of another type there.
    different: int = 0
    # Folders that both sides have.
    shared: int = 0

    @property
    def missing(self):
        return sum(len(files) for files in self.files.values())

    @property
    def found(self):
        """Whether the destination had any of it already."""
        return bool(self.same or self.different or self.shared or self.conflicts)

    @property
    def lacking(self):
        """Such as “2 files and 1 folder”, or "" if nothing is missing."""
        parts = [count(self.missing, "file")] if self.missing else []
        if self.folders:
            parts.append(count(len(self.folders), "folder"))
        return " and ".join(parts)

    @property
    def is_complete(self):
        return not self.folders and not self.files and not any(conflict.replace for conflict in self.conflicts)

    @property
    def summary(self):
        parts = [f"{self.lacking} to copy"] if self.lacking else []
        replaced = sum(conflict.replace for conflict in self.conflicts)
        if replaced:
            parts.append(f"{count(replaced, 'file')} to overwrite")
        if len(self.conflicts) > replaced:
            parts.append(f"{count(len(self.conflicts) - replaced, 'file')} of another size kept")
        if self.same:
            parts.append(f"{count(self.same, 'file')} already there with the same size")
        if self.different:
            parts.append(f"{count(self.different, 'link or other item')} left alone")
        return ", ".join(parts) or "nothing to copy"


def mode_of(permissions):
    """The mode of a text such as -rwsr-xr-x."""
    mode = 0
    for at, letter in enumerate(permissions[1:10]):
        if letter not in "-ST":
            mode |= 0o400 >> at
    for at, special in ((3, 0o4000), (6, 0o2000), (9, 0o1000)):
        if permissions[at:at + 1] in ("s", "S", "t", "T"):
            mode |= special
    return mode


def is_unfinished(here, there):
    """Whether a file is what an interrupted copy leaves behind."""
    _, size, mode = here
    _, copied, copied_mode = there
    # While bbcp writes a file, only its owner can write to it and nobody can
    # read it, or it has the setuid bit. The last part can arrive before others.
    return copied < size or copied_mode != mode and (copied_mode == 0o200 or bool(copied_mode & ~mode & 0o4000))


def compare(source, target, entries):
    """Compare entries of the folder `source`, and all that is in them, with
    what the folder `target` has, by names and sizes. This reads `target` anew."""
    names = {entry.name for entry in entries}
    here = {entry.name: (entry.kind, entry.size, mode_of(entry.permissions)) for entry in entries}
    there = {entry.name: (entry.kind, entry.size, mode_of(entry.permissions))
             for entry in target.list_entries() if entry.name in names}
    for name in sorted(names):
        if here[name][0] == "d":
            here.update((f"{name}/{path}", details) for path, details in source.child(name).tree().items())
            if there.get(name, ("",))[0] == "d":
                there.update((f"{name}/{path}", details) for path, details in target.child(name).tree().items())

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
            else:
                result.shared += 1
        elif kind != "f" or other and other[0] != "f":
            # bbcp copies no links, so a missing one cannot be completed.
            result.different += other is None or other[0] != kind
        elif other is None:
            result.files.setdefault(folder, []).append((name, size))
        elif other[1] == size and not is_unfinished(here[path], other):
            result.same += 1
        else:
            unfinished = is_unfinished(here[path], other)
            result.conflicts.append(Conflict(path, size, other[1], unfinished, replace=unfinished))
    return result
