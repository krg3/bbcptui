import argparse
import curses
import os
import shutil
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import SubprocessError

from .transfers import Entry, Location, Transfer, TransferQueue

ROOT = Path(__file__).resolve().parent.parent
ERRORS = (OSError, ValueError, SubprocessError)
UP = (curses.KEY_UP, "k")
DOWN = (curses.KEY_DOWN, "j")
ENTER = ("\n", "\r", curses.KEY_ENTER)


def screen_text(value, width):
    result = []
    for char in str(value):
        if not char.isprintable() and not unicodedata.combining(char):
            char = "?"
        size = 0 if unicodedata.combining(char) else (
            2 if unicodedata.east_asian_width(char) in ("F", "W") else 1
        )
        if size > width:
            break
        width -= size
        result.append(char)
    return "".join(result)


def clamp(index, length):
    return max(0, min(index, length - 1))


@dataclass
class Panel:
    location: Location
    entries: list = field(default_factory=list)
    marked: set = field(default_factory=set)
    index: int = 0
    offset: int = 0
    hidden: bool = False

    @property
    def selected(self):
        return self.entries[self.index] if self.entries else None

    def load(self, location, preferred=None):
        entries = location.list_entries()
        visible = [entry for entry in entries if self.hidden or not entry.name.startswith(".")]
        visible.sort(key=lambda entry: (entry.kind != "d", entry.name.casefold(), entry.name))
        if location.path != "/":
            visible.insert(0, Entry("..", "d"))
        if self.location != location:
            self.marked.clear()
            self.index = self.offset = 0
        self.location = location
        self.entries = visible
        self.marked.intersection_update(entry.name for entry in visible)
        self.index = next(
            (i for i, entry in enumerate(visible) if entry.name == preferred),
            clamp(self.index, len(visible)),
        )

    def refresh(self):
        self.load(self.location, self.selected.name if self.selected else None)

    def enter(self):
        entry = self.selected
        if entry and entry.kind == "d":
            previous = Path(self.location.path).name if entry.name == ".." else None
            self.load(self.location.child(entry.name), previous)

    def mark(self):
        entry = self.selected
        if entry and entry.name != ".." and entry.kind in ("f", "d"):
            self.marked.symmetric_difference_update({entry.name})
            self.index = clamp(self.index + 1, len(self.entries))

    def sources(self):
        if self.marked:
            return [entry for entry in self.entries if entry.name in self.marked]
        entry = self.selected
        return [entry] if entry and entry.name != ".." and entry.kind in ("f", "d") else []


class Browser:
    def __init__(self, screen, left, right, queue):
        self.screen = screen
        self.panels = [Panel(left), Panel(right)]
        self.queue = queue
        self.focus = 0
        self.queue_view = False
        self.queue_index = 0
        self.status = ""
        self.palette = {}
        if curses.has_colors():
            for index, (name, foreground, background) in enumerate([
                ("panel", curses.COLOR_WHITE, curses.COLOR_BLUE),
                ("selection", curses.COLOR_BLACK, curses.COLOR_CYAN),
                ("marked", curses.COLOR_YELLOW, curses.COLOR_BLUE),
                ("bar", curses.COLOR_BLACK, curses.COLOR_CYAN),
                ("key", curses.COLOR_WHITE, curses.COLOR_BLACK),
            ], 1):
                curses.init_pair(index, foreground, background)
                self.palette[name] = curses.color_pair(index)
        for panel in self.panels:
            try:
                panel.refresh()
            except ERRORS as error:
                self.status = str(error)

    @property
    def panel(self):
        return self.panels[self.focus]

    def draw(self, y, x, value, style="panel", width=None, extra=0):
        rows, columns = self.screen.getmaxyx()
        if not (0 <= y < rows and 0 <= x < columns):
            return
        remaining = columns - x - (y == rows - 1)
        width = min(width, remaining) if width is not None else remaining
        if width > 0:
            attribute = self.palette.get(style, curses.A_REVERSE if style in ("bar", "selection") else 0)
            self.screen.addstr(y, x, screen_text(value, width), attribute | extra)

    def frame(self, top, x, height, width, title, active=True):
        self.draw(top, x, "┌" + "─" * (width - 2) + "┐")
        for row in range(top + 1, top + height - 1):
            self.draw(row, x, "│" + " " * (width - 2) + "│")
        self.draw(top + height - 1, x, "└" + "─" * (width - 2) + "┘")
        self.draw(top, x + 2, f" {title} ", "bar" if active else "panel", width - 4)

    def draw_panel(self, panel, x, width, height, active):
        self.frame(1, x, height, width, panel.location, active)
        self.draw(2, x + 2, "Name", "marked")
        self.draw(2, x + width - 11, "     Size", "marked")
        visible_rows = height - 4
        panel.offset = max(0, min(panel.offset, panel.index), panel.index - visible_rows + 1)
        for row, entry in enumerate(panel.entries[panel.offset:panel.offset + visible_rows], 3):
            selected = active and row - 3 + panel.offset == panel.index
            marked = entry.name in panel.marked
            style = "selection" if selected else "marked" if marked else "panel"
            self.draw(row, x + 1, " " * (width - 2), style)
            prefix = "*" if marked else {"d": "/", "l": "@"}.get(entry.kind, " ")
            self.draw(row, x + 1, f"{prefix} {entry.name}", style, width - 13)
            size = str(entry.size) if entry.kind == "f" else {"d": "<DIR>", "l": "<LINK>"}.get(entry.kind, "")
            self.draw(row, x + width - 11, f"{size:>10}", style, 10)
        if panel.marked:
            self.draw(height - 1, x + 2, f"{len(panel.marked)} marked", "marked", width - 4)

    def draw_queue(self, width, height):
        jobs = self.queue.jobs
        self.frame(1, 0, height, width, "Transfer queue")
        self.draw(2, 2, "State        Source  →  Destination", "marked")
        room = height - 5
        start = max(0, self.queue_index - room + 1)
        for row, job in enumerate(jobs[start:start + room], 3):
            style = "selection" if start + row - 3 == self.queue_index else "panel"
            self.draw(row, 1, " " * (width - 2), style)
            self.draw(row, 2, f"{job.state:<12} {job.source}  →  {job.target}", style, width - 4)
        if jobs:
            lines = jobs[self.queue_index].output.splitlines()
            if lines:
                self.draw(height - 1, 2, lines[-1], "marked", width - 4)
        else:
            self.draw(3, 2, "Use F5 in the browser to queue files and directories.")

    def render(self):
        self.screen.erase()
        rows, columns = self.screen.getmaxyx()
        if rows < 10 or columns < 54:
            self.draw(0, 0, "Resize terminal to at least 54 × 10. F10 quits.")
            self.screen.refresh()
            return
        self.draw(0, 0, " " * columns, "bar")
        self.draw(0, 1, "bbcp")
        pending = sum(job.state == "Pending" for job in self.queue.jobs)
        activity = "Running" if self.queue.active else "Idle"
        summary = f"{activity} · {pending} pending"
        self.draw(0, columns - len(summary) - 1, summary, "bar")
        if self.queue_view:
            self.draw_queue(columns, rows - 3)
            shortcuts = ("Enter Log", "S Start", "P Pause", "C Cancel", "R Retry", "Del Remove", "F4 Files")
        else:
            left_width = columns // 2
            self.draw_panel(self.panels[0], 0, left_width, rows - 3, self.focus == 0)
            self.draw_panel(self.panels[1], left_width, columns - left_width, rows - 3, self.focus == 1)
            shortcuts = ("1 Help", "2 Go to", "3 View", "4 Queue", "5 Copy", "6 Rename", "7 Mkdir",
                         "8 Hidden", "9 Refresh", "10 Quit")
        self.draw(rows - 2, 1, self.status)
        position = 0
        for shortcut in shortcuts:
            key, label = shortcut.split(" ", 1)
            self.draw(rows - 1, position, key, "key")
            self.draw(rows - 1, position + len(key), f"{label} ", "bar")
            position += len(shortcut)
        self.screen.refresh()

    def prompt(self, label, initial=""):
        value = initial
        while True:
            self.queue.tick()
            rows, columns = self.screen.getmaxyx()
            self.draw(rows - 2, 0, " " * columns, "bar")
            limit = max(1, columns - len(label) - 3)
            self.draw(rows - 2, 1, label + " " + value[-limit:] + "▏", "bar")
            self.screen.refresh()
            try:
                key = self.screen.get_wch()
            except curses.error:
                continue
            if key in ENTER:
                return value
            if key == "\x1b":
                return None
            if key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                value = value[:-1]
            elif key == "\x15":
                value = ""
            elif isinstance(key, str) and key.isprintable():
                value += key

    def show_text(self, title, content):
        lines = content.splitlines() or [""]
        index = 0
        while True:
            self.queue.tick()
            self.screen.erase()
            rows, columns = self.screen.getmaxyx()
            if rows >= 5 and columns >= 8:
                self.frame(0, 0, rows - 1, columns, title)
                for row, line in enumerate(lines[index:index + rows - 3], 1):
                    self.draw(row, 2, line, width=columns - 4)
                self.draw(rows - 1, 0, "Esc Close  ↑↓ Scroll", "bar")
            self.screen.refresh()
            try:
                key = self.screen.get_wch()
            except curses.error:
                continue
            if key in ("\x1b", "q", curses.KEY_F10) or key in ENTER:
                return
            index = self.navigate(key, index, len(lines), max(1, rows - 3))

    @staticmethod
    def navigate(key, index, length, page):
        if key in UP or key in DOWN:
            index += -1 if key in UP else 1
        elif key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
            index += -page if key == curses.KEY_PPAGE else page
        elif key == curses.KEY_HOME:
            index = 0
        elif key == curses.KEY_END:
            index = length - 1
        return clamp(index, length)

    def queue_key(self, key):
        job = self.queue.jobs[self.queue_index] if self.queue.jobs else None
        if key == "s":
            self.queue.enabled = True
            self.status = "Queue started"
        elif key == "p":
            self.queue.enabled = False
            self.status = "Queue paused. The current transfer can finish."
        elif key == "c" and self.queue.active:
            self.queue.enabled = False
            self.queue.cancel()
            self.status = "Current transfer cancelled. Queue paused."
        elif job and key in ENTER:
            self.show_text(str(job.source), job.output or job.state)
        elif job and key == "r" and job.state in ("Failed", "Cancelled"):
            job.state, job.output = "Pending", ""
        elif job and key in (curses.KEY_DC, "\x7f") and job is not self.queue.active:
            self.queue.jobs.pop(self.queue_index)
        rows, _ = self.screen.getmaxyx()
        self.queue_index = self.navigate(key, self.queue_index, len(self.queue.jobs), max(1, rows - 8))

    def local_action(self, key):
        panel = self.panel
        entry = panel.selected
        if panel.location.host:
            self.status = "Preview, rename and mkdir are available on local panels."
            return
        if key == curses.KEY_F3:
            if entry and entry.kind == "f":
                path = panel.location.child(entry.name).path
                descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                with os.fdopen(descriptor, "rb") as file:
                    if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                        raise OSError("File is no longer a regular file")
                    content = file.read(65537)
                preview = "Binary file" if b"\0" in content else content[:65536].decode("utf-8", "replace")
                if len(content) > 65536:
                    preview += "\n\nPreview limited to 64 KiB."
                self.show_text(entry.name, preview)
            return

        rename = key == curses.KEY_F6
        if rename and (not entry or entry.name == ".."):
            return
        name = self.prompt("Rename to" if rename else "New directory", entry.name if rename else "")
        if not name or (rename and name == entry.name):
            return
        if "/" in name or name in (".", ".."):
            raise ValueError("Enter a single name")
        target = panel.location.child(name).path
        if rename:
            if os.path.lexists(target):
                raise FileExistsError(f"Already exists: {target}")
            os.rename(panel.location.child(entry.name).path, target)
        else:
            os.mkdir(target)
        panel.load(panel.location, name)

    def browser_key(self, key):
        panel = self.panel
        if key == "\t":
            self.focus = 1 - self.focus
        elif key in ENTER or key == curses.KEY_RIGHT:
            panel.enter()
        elif key in (curses.KEY_LEFT, curses.KEY_BACKSPACE, "\x7f"):
            panel.load(panel.location.child(".."), Path(panel.location.path).name)
        elif key in (" ", curses.KEY_IC):
            panel.mark()
        elif key == curses.KEY_F2:
            value = self.prompt("Go to (Ctrl-U clears)", str(panel.location))
            if value:
                panel.load(Location.parse(value, panel.location))
        elif key == curses.KEY_F5:
            entries = panel.sources()
            destination = self.panels[1 - self.focus].location
            self.queue.jobs.extend(
                Transfer(panel.location.child(entry.name), destination, entry.kind == "d")
                for entry in entries
            )
            panel.marked.clear()
            self.status = f"Queued {len(entries)} item(s). F4 opens the queue." if entries else "Select a file or directory."
        elif key in (curses.KEY_F3, curses.KEY_F6, curses.KEY_F7):
            self.local_action(key)
        elif key == curses.KEY_F8:
            panel.hidden = not panel.hidden
            panel.refresh()
        elif key == curses.KEY_F9:
            for item in self.panels:
                item.refresh()
        else:
            rows, _ = self.screen.getmaxyx()
            panel.index = self.navigate(key, panel.index, len(panel.entries), max(1, rows - 7))

    def run(self):
        curses.curs_set(0)
        self.screen.timeout(150)
        while True:
            self.queue.tick()
            self.render()
            try:
                key = self.screen.get_wch()
            except curses.error:
                continue
            self.status = ""
            try:
                if key in (curses.KEY_F10, "q"):
                    if self.queue.active:
                        self.status = "A transfer is running. Use F4 and C to cancel it before quitting."
                    elif any(job.state == "Pending" for job in self.queue.jobs):
                        if self.prompt("Discard pending transfers and quit? [y/N]") == "y":
                            return
                    else:
                        return
                elif key == curses.KEY_F1:
                    self.show_text("Help", HELP)
                elif key == curses.KEY_F4 or key == "\x1b":
                    self.queue_view = not self.queue_view if key == curses.KEY_F4 else False
                elif self.queue_view:
                    self.queue_key(key)
                else:
                    self.browser_key(key)
            except ERRORS as error:
                self.status = str(error)


HELP = """Tab switches panels. Arrows or j/k move the cursor.
Enter opens a directory. Left arrow goes up one level.
Insert or Space marks files and directories.
F2 opens a path or an SSH endpoint (user@host:/path).
F3 previews a local file. F5 queues a copy to the other panel.
F6 renames locally. F7 creates a local directory.
F8 toggles hidden files. F9 refreshes both panels.

F4 opens the transfer queue. S starts pending jobs in order.
P pauses after the current job. C cancels the current job.
Enter shows transfer output. R retries a failed or cancelled job.
Delete removes the selected inactive job. Esc returns to the panels.
F10 or q quits."""


def main():
    parser = argparse.ArgumentParser(description="Browse and queue bbcp transfers in a dual-pane terminal.")
    parser.add_argument("left", nargs="?", default=".", help="left directory or user@host:/path")
    parser.add_argument("right", nargs="?", default=".", help="right directory or user@host:/path")
    parser.add_argument("--bbcp", help="path or command name for the bbcp executable")
    args = parser.parse_args()
    bundled = sorted(path for path in ROOT.glob("vendor/bbcp/bin/*/bbcp") if os.access(path, os.X_OK))
    binary = shutil.which(args.bbcp) if args.bbcp else str(bundled[0]) if bundled else shutil.which("bbcp")
    if not binary:
        parser.error("bbcp executable not found. Run make or provide --bbcp.")
    queue = TransferQueue(os.path.abspath(binary))
    try:
        curses.wrapper(
            lambda screen: Browser(screen, Location.parse(args.left), Location.parse(args.right), queue).run()
        )
    except KeyboardInterrupt:
        pass
    finally:
        queue.close()
