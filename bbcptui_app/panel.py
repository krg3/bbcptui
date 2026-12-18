import fnmatch
import posixpath
import time
from dataclasses import dataclass, field

from .transfers import Entry, Location


def clamp(index, length):
    """An index within a list of this length. Here, since the window on Windows has no curses for ui.py."""
    return max(0, min(index, length - 1))


SORTS = ("name", "size", "date")
# More that the graphical versions have columns for.
TEXT_SORTS = {"type": lambda entry: file_type(entry).casefold(), "permissions": lambda entry: entry.permissions,
              "owner": lambda entry: entry.owner}


def format_size(size):
    if size < 1024:
        return f"{int(size)} B"
    for exponent, unit in enumerate(("KiB", "MiB", "GiB", "TiB", "PiB", "EiB"), 1):
        if size < 1024 ** (exponent + 1):
            break
    return f"{size / 1024 ** exponent:.1f} {unit}"


def format_date(moment):
    if not moment:
        return ""
    local = time.localtime(moment)
    # The time matters for recent files, and the year for old ones.
    recent = abs(time.time() - moment) < 180 * 86400
    return time.strftime("%b %d %H:%M" if recent else "%b %d  %Y", local)


def file_type(entry):
    if entry.is_directory:
        return "Folder"
    if entry.kind == "l":
        return "Link"
    extension = posixpath.splitext(entry.name)[1][1:]
    return f"{extension}-file" if extension else "File"


# What kind of file a name is, by its extension, for its icon.
FILE_KINDS = {kind: set(extensions.split()) for kind, extensions in {
    "text": "txt text md markdown rst log nfo conf cfg ini env readme",
    "document": "doc docx odt rtf pages tex epub",
    "pdf": "pdf",
    "spreadsheet": "xls xlsx xlsm ods csv tsv numbers",
    "presentation": "ppt pptx odp key",
    "image": "png jpg jpeg gif bmp webp svg tif tiff heic heif ico avif raw cr2 cr3 nef arw dng psd xcf",
    "audio": "mp3 flac wav ogg oga opus m4a aac wma aiff aif mka",
    "video": "mp4 mkv avi mov webm m4v wmv mpg mpeg ts m2ts flv 3gp vob",
    "archive": "zip tar gz tgz bz2 tbz2 xz txz zst tzst 7z rar lz4 lzma iso img dmg deb rpm apk jar cab",
    "code": "py c h cc cpp hpp rs go java kt js mjs ts tsx jsx sh bash zsh fish pl rb php lua swift cs "
            "json yaml yml toml xml html htm css scss sql mk cmake gradle ipynb",
    "program": "exe msi appimage bin run app so dll",
}.items()}
KIND_OF = {extension: kind for kind, extensions in FILE_KINDS.items() for extension in extensions}


def file_kind(name):
    """The kind of file this name is, or None if the extension says nothing."""
    return KIND_OF.get(posixpath.splitext(name)[1][1:].lower())


def count(number, noun):
    return f"{number} {noun}{'' if number == 1 else 's'}"


@dataclass
class Panel:
    """One file pane. `location` is None while there is no connection."""

    location: Location | None
    hidden: bool = False
    everything: list[Entry] = field(default_factory=list)
    entries: list[Entry] = field(default_factory=list)
    marked: set[str] = field(default_factory=set)
    index: int = 0
    offset: int = 0
    query: str = ""
    sort: str = "name"
    reverse: bool = False
    cached: bool = False
    # What is being waited for, or what went wrong.
    busy: str = ""
    problem: str = ""
    # Another folder is about to replace this one.
    leaving: bool = False
    # Changes whenever the entries do.
    revision: int = 0
    # Tells late answers for a folder that is no longer wanted from current ones.
    request: int = 0

    @property
    def selected(self):
        return self.entries[self.index] if self.entries else None

    def show(self, location, entries, preferred=None, cached=False):
        if self.location != location:
            self.marked.clear()
            self.query = ""
            self.index = self.offset = 0
        elif preferred is None and self.selected:
            preferred = self.selected.name
        self.location, self.everything, self.cached = location, entries, cached
        self.busy = self.problem = ""
        self.leaving = False
        self.marked.intersection_update(entry.name for entry in entries)
        self.arrange(preferred)

    def arrange(self, preferred=None):
        """Apply the filter, the hidden-file setting, and the order."""
        if preferred is None and self.selected:
            preferred = self.selected.name
        query = self.query.casefold()
        shown = [
            entry for entry in self.everything
            if (self.hidden or not entry.name.startswith(".")) and query in entry.name.casefold()
        ]
        # Names are always in order within the same size or date.
        shown.sort(key=lambda entry: (entry.name.casefold(), entry.name), reverse=self.reverse and self.sort == "name")
        if self.sort in TEXT_SORTS:
            shown.sort(key=TEXT_SORTS[self.sort], reverse=self.reverse)
        elif self.sort != "name":
            # The largest and latest are the interesting ones, so they come first.
            key = (lambda entry: entry.size) if self.sort == "size" else (lambda entry: entry.modified)
            shown.sort(key=key, reverse=not self.reverse)
        shown.sort(key=lambda entry: not entry.is_directory)
        if self.location and not self.location.is_top and not query:
            shown.insert(0, Entry("..", "d"))
        self.entries = shown
        self.revision += 1
        self.index = next((at for at, entry in enumerate(shown) if entry.name == preferred),
                          clamp(self.index, len(shown)))

    def sort_by(self, sort):
        self.reverse = not self.reverse if sort == self.sort else False
        self.sort = sort
        self.arrange()

    def next_sort(self):
        at = SORTS.index(self.sort) if self.sort in SORTS else -1
        self.sort_by(SORTS[(at + 1) % len(SORTS)])

    def filter_by(self, query):
        if query != self.query:
            self.query = query
            self.arrange()

    def can_mark(self, entry):
        return entry.name != ".." and entry.kind in ("f", "d")

    def mark(self, advance=True):
        entry = self.selected
        if entry and self.can_mark(entry):
            self.marked ^= {entry.name}
        if advance:
            self.index = clamp(self.index + 1, len(self.entries))

    def mark_matching(self, pattern, mark=True):
        names = {entry.name for entry in self.entries
                 if self.can_mark(entry) and fnmatch.fnmatchcase(entry.name, pattern)}
        self.marked = self.marked | names if mark else self.marked - names
        return len(names)

    def invert_marks(self):
        # Like Midnight Commander, this leaves folders alone.
        self.marked ^= {entry.name for entry in self.entries if entry.kind == "f"}

    def targets(self):
        """The marked items in view, or else the selected one."""
        marked = [entry for entry in self.entries if entry.name in self.marked]
        if marked:
            return marked
        entry = self.selected
        return [entry] if entry and entry.name != ".." else []

    @property
    def parent(self):
        """The folder above, and the name this one has in it."""
        path = self.location.path
        return self.location.child(".."), posixpath.basename(path)

    @property
    def summary(self):
        marked = [entry for entry in self.entries if entry.name in self.marked]
        chosen = marked or [entry for entry in self.entries if entry.name != ".."]
        files = [entry for entry in chosen if not entry.is_directory]
        folders = len(chosen) - len(files)
        parts = [count(len(files), "file")] if files or not folders else []
        if folders:
            parts.insert(0, count(folders, "folder"))
        text = ", ".join(parts)
        if files:
            text += f" · {format_size(sum(entry.size for entry in files))}"
        return f"Marked: {text}" if marked else text
