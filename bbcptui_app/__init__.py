import argparse
import curses
import os
import shutil
import stat
import sys
import termios
import textwrap
import unicodedata
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import SubprocessError

from .directory_cache import DirectoryCache
from .mouse import Mouse
from .preferences import FOLDER_MODES, LARGE_FILE_MIB, STREAM_COUNTS, THEMES, VERIFY_MODES, Config, Server, ServerFieldError, expand_remote_path
from .themes import init_palette
from .transfers import Entry, Location, Transfer, TransferQueue

ROOT = Path(__file__).resolve().parent.parent
ERRORS = (OSError, ValueError, SubprocessError)
UP = (curses.KEY_UP, "k")
DOWN = (curses.KEY_DOWN, "j")
ENTER = ("\n", "\r", curses.KEY_ENTER)
HELP_KEYS = ("?", curses.KEY_F1)
SERVER_FIELDS = (
    ("Username", "Your login on the server, such as alice. Blank uses your SSH config."),
    ("Server hostname or IP address", "Such as storage.example.com or 192.168.1.20"),
    ("Remote path", "Folder to open, such as /data/incoming or ~/ for your home folder"),
    ("Display name (optional)", "Shown in the server list. Defaults to the hostname."),
)
FILE_NAVIGATION_KEYS = (
    curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE,
    curses.KEY_HOME, curses.KEY_END,
)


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


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    for exponent, unit in enumerate(("KiB", "MiB", "GiB", "TiB", "PiB", "EiB"), 1):
        if size < 1024 ** (exponent + 1):
            break
    return f"{size / 1024 ** exponent:.1f} {unit}"


def disable_flow_control():
    # Ctrl+S would otherwise pause terminal output, so the next screen write
    # blocks and the app stops responding until Ctrl+Q. curses restores the
    # original terminal settings on exit.
    with suppress(termios.error, OSError, ValueError):
        fd = sys.stdin.fileno()
        attributes = termios.tcgetattr(fd)
        attributes[0] &= ~(termios.IXON | termios.IXOFF)
        termios.tcsetattr(fd, termios.TCSANOW, attributes)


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
    query: str = ""
    directory_entries: list[Entry] = field(default_factory=list)
    listing_cache: DirectoryCache | None = None
    cached_listing: bool = False

    @property
    def selected(self):
        return self.entries[self.index] if self.entries else None

    def load(self, location, preferred=None, refresh=False):
        if self.listing_cache is None:
            entries, cached = location.list_entries(), False
        else:
            entries, cached = self.listing_cache.list_entries(location, refresh=refresh)
        self.cached_listing = cached
        visible = [entry for entry in entries if self.hidden or not entry.name.startswith(".")]
        visible.sort(key=lambda entry: (entry.kind != "d", entry.name.casefold(), entry.name))
        if location.path != "/":
            visible.insert(0, Entry("..", "d"))
        if self.location != location:
            self.marked.clear()
            self.query = ""
            self.index = self.offset = 0
        self.location = location
        self.directory_entries = visible
        self.marked.intersection_update(entry.name for entry in visible)
        self.apply_filter(preferred, self.index)

    def apply_filter(self, preferred, fallback=0):
        query = self.query.casefold()
        self.entries = [
            entry for entry in self.directory_entries
            if not query or (entry.name != ".." and query in entry.name.casefold())
        ]
        self.index = next(
            (i for i, entry in enumerate(self.entries) if entry.name == preferred),
            clamp(fallback, len(self.entries)),
        )

    def filter_by(self, query):
        if query == self.query:
            return
        preferred = self.selected.name if self.selected else None
        self.query = query
        self.offset = 0
        self.apply_filter(preferred)

    def refresh(self, force=False):
        self.load(self.location, self.selected.name if self.selected else None, refresh=force)

    def enter(self):
        entry = self.selected
        if entry and entry.kind == "d":
            previous = Path(self.location.path).name if entry.name == ".." else None
            self.load(self.location.child(entry.name), previous)

    def mark(self, advance=True):
        entry = self.selected
        if entry and entry.name != ".." and entry.kind in ("f", "d"):
            self.marked.symmetric_difference_update({entry.name})
        if advance:
            self.index = clamp(self.index + 1, len(self.entries))

    def selected_items(self):
        marked = [entry for entry in self.entries if entry.name in self.marked]
        if marked:
            return marked
        entry = self.selected
        return [entry] if entry and entry.name != ".." else []

    def sources(self):
        return [entry for entry in self.selected_items() if entry.kind in ("f", "d")]


class Browser:
    def __init__(self, screen, left, right, queue, config, mouse_enabled=True):
        self.screen = screen
        disable_flow_control()
        self.mouse = Mouse()
        if mouse_enabled:
            self.mouse.enable()
        self.config = config
        self.remote_listings = DirectoryCache(config.preferences.remote_cache)
        self.panels = [
            Panel(left, hidden=config.preferences.left_hidden),
            Panel(right, hidden=config.preferences.right_hidden, listing_cache=self.remote_listings),
        ]
        self.queue = queue
        self.focus = 0
        self.queue_focused = False
        self.queue_index = 0
        self.status = config.error
        self.palette = init_palette(config.preferences.theme)
        for panel in self.panels:
            try:
                panel.refresh()
                if panel.location.host:
                    self.status = self.remote_status(panel.location.host)
            except ERRORS as error:
                self.status = f"{self.status}  {error}".strip()

    @property
    def panel(self):
        return self.panels[self.focus]

    def remote_status(self, host, refresh=False):
        try:
            return f"{host}: {self.queue.remote.check(host, refresh=refresh)}"
        except ERRORS as error:
            return f"bbcp unavailable on {host}: {error}"

    def connect_panel(self, location):
        side = 1 if location.host else self.focus
        self.panels[side].load(location)
        self.focus = side
        if location.host:
            self.status = f"Checking bbcp on {location.host}…"
            self.render()
            self.status = self.remote_status(location.host)

    def draw(self, y, x, value, style="panel", width=None, extra=0):
        rows, columns = self.screen.getmaxyx()
        if not (0 <= y < rows and 0 <= x < columns):
            return
        remaining = columns - x - (y == rows - 1)
        width = min(width, remaining) if width is not None else remaining
        if width > 0:
            attribute = self.palette.get(style, curses.A_REVERSE if style in ("bar", "selection") else 0)
            self.screen.addstr(y, x, screen_text(value, width), attribute | extra)

    def read_key(self):
        key = self.screen.get_wch()
        return self.mouse.read() if key == curses.KEY_MOUSE else key

    def buttons(self, row, column, buttons, gap=1):
        rows, columns = self.screen.getmaxyx()
        limit = columns - (row == rows - 1)
        for shortcut, action in buttons:
            if column >= limit:
                break
            key, _, label = shortcut.partition(" ")
            width = len(shortcut) if label else len(key) + 1
            self.draw(row, column, key, "key")
            self.draw(row, column + len(key), f"{label} ", "bar")
            self.mouse.bind(row, column, min(width, limit - column), action)
            column += width + gap - 1

    def frame(self, top, x, height, width, title, active=True):
        self.draw(top, x, "┌" + "─" * (width - 2) + "┐")
        for row in range(top + 1, top + height - 1):
            self.draw(row, x, "│" + " " * (width - 2) + "│")
        self.draw(top + height - 1, x, "└" + "─" * (width - 2) + "┘")
        self.draw(top, x + 2, f" {title} ", "bar" if active else "panel", width - 4)

    def draw_panel(self, side, x, width, height):
        panel = self.panels[side]
        active = not self.queue_focused and self.focus == side
        title = f"[cached] {panel.location}" if panel.cached_listing else panel.location
        self.frame(1, x, height, width, title, active)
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
            size = format_size(entry.size) if entry.kind == "f" else {"d": "<DIR>", "l": "<LINK>"}.get(entry.kind, "")
            self.draw(row, x + width - 11, f"{size:>10}", style, 10)
            index = panel.offset + row - 3
            self.mouse.bind(row, x + 1, width - 2, ("file", side, index),
                            ("open", side, index), ("mark", side, index))
        if panel.query and not panel.entries:
            self.draw(3, x + 2, "No matches", "marked", width - 4)
        visible_marks = sum(entry.name in panel.marked for entry in panel.entries) if panel.marked else 0
        details = []
        if panel.query:
            details.append(f"Filter {panel.query}")
        if visible_marks:
            details.append(f"{visible_marks} marked")
        if details:
            self.draw(height - 1, x + 2, " · ".join(details), "marked", width - 4)

    def transfer_panes(self):
        preferences = self.config.preferences
        queue_visible = preferences.queue_visible and (self.queue.has_work or self.queue_focused)
        log_visible = preferences.log_visible and (queue_visible or self.queue.has_work or
                                                    self.queue.latest_output is not None)
        return queue_visible, log_visible

    def transfer_area_height(self, rows):
        if rows < 12 or not any(self.transfer_panes()):
            return 0
        return min(9, max(4, rows // 3), rows - 8)

    def displayed_log(self):
        job = self.queue.active
        if self.queue_focused and self.queue.jobs:
            job = self.queue.jobs[self.queue_index]
        if job:
            return job.source, job.output.rstrip() or job.state
        if self.queue.latest_output is not None:
            last_job, output = self.queue.latest_output
            return last_job.source, output
        return None, "No transfer output."

    def displayed_job_index(self):
        if self.queue_focused:
            return self.queue_index
        job = self.queue.active
        if job is None and not self.queue.has_work and self.queue.latest_output is not None:
            job, _ = self.queue.latest_output
        return next((i for i, candidate in enumerate(self.queue.jobs) if candidate is job),
                    self.queue_index)

    def cycle_focus(self, backwards=False):
        queue_available = self.config.preferences.queue_visible and (
            bool(self.queue.jobs) or self.queue_focused
        )
        panes = (0, 1, 2) if queue_available else (0, 1)
        current = 2 if self.queue_focused else self.focus
        target = panes[(panes.index(current) + (-1 if backwards else 1)) % len(panes)]
        if target == 2:
            self.queue_index = self.displayed_job_index()
        else:
            self.focus = target
        self.queue_focused = target == 2

    def transfer_buttons(self, row, width):
        labels = ("Shift+S Start", "Shift+P Pause") if width >= 38 else ("⇧S Start", "⇧P Pause")
        self.buttons(row, 10 if width >= 38 else 9, tuple(zip(labels, ("S", "P"))), gap=2)

    def draw_queue(self, top, width, height, index, show_destination):
        jobs = self.queue.jobs
        self.frame(top, 0, height, width, "Queue", self.queue_focused)
        self.transfer_buttons(top, width)
        heading = "Pri State          File"
        if show_destination:
            heading += "  →  Destination"
        self.draw(top + 1, 2, heading, "marked", width - 4)
        room = height - 3
        start = max(0, index - room + 1)
        for row, job in enumerate(jobs[start:start + room], top + 2):
            index_for_row = start + row - top - 2
            selected = self.queue_focused and index_for_row == index
            style = "selection" if selected else "marked" if job is self.queue.active else "panel"
            self.draw(row, 1, " " * (width - 2), style)
            name = Path(job.source.path).name
            if show_destination:
                name += f"  →  {job.target}"
            self.draw(row, 2, f"{job.priority:<4}{job.state:<15}{name}", style, width - 4)
            self.mouse.bind(row, 1, width - 2, ("job", index_for_row), ("log", index_for_row))
        if not jobs:
            self.draw(top + 2, 2, "F5 queues a copy.", width=width - 4)
        elif self.queue.active and self.queue.active.progress:
            self.draw(top + height - 1, 2, self.queue.active.progress, "marked", width - 4)

    def draw_log(self, top, x, width, height):
        source, output = self.displayed_log()
        title = "Transfer log"
        name = Path(source.path).name if source else ""
        if x:
            self.frame(top, x, height, width, f"{title} · {name}" if name else title, True)
        else:
            self.frame(top, x, height, width, "Log", True)
            self.transfer_buttons(top, width)
            if name:
                self.draw(top + height - 1, 2, f" {name} ", "marked", width - 4)
        lines = [
            part
            for line in output.splitlines()
            for part in (textwrap.wrap(line, width - 4) or [""])
        ]
        for row, line in enumerate(lines[-(height - 2):], top + 1):
            self.draw(row, x + 2, line, width=width - 4)
        if source:
            for row in range(top + 1, top + height - 1):
                self.mouse.bind(row, x + 1, width - 2, None, ("open_log",))

    def toggle_transfer_pane(self, preference):
        visible = not getattr(self.config.preferences, preference)
        self.config.update(**{preference: visible})
        if preference == "queue_visible" and not visible:
            self.queue_focused = False

    def draw_shortcuts(self, row, width):
        if self.queue_focused:
            compact = width < 84
            self.draw(row, 0, "Pri" if compact else "Priority", "bar")
            labels = (
                ("↵ Log", "R Re", "C ×", "Del Rm", "F4 File", "F11 Opt", "F12 Srv")
                if compact else
                ("Enter Log", "R Retry", "C Cancel", "Del Remove", "F4 Files", "F11 Options", "F12 Servers")
            )
            actions = ("\n", "r", "c", curses.KEY_DC, curses.KEY_F4, curses.KEY_F11, curses.KEY_F12)
            priorities = tuple((digit, digit) for digit in "12345")
            self.buttons(row, 4 if compact else 9, priorities + tuple(zip(labels, actions)))
            return

        if width >= 94:
            labels = ("Help", "Go to", "View", "Queue", "Copy", "Rename", "Mkdir",
                      "Delete", "Refresh", "Quit", "Options", "Servers")
        elif width >= 80:
            labels = ("Help", "Go", "View", "Queue", "Copy", "Ren", "Dir",
                      "Del", "Rfr", "Quit", "Options", "Servers")
        else:
            labels = ("?", "Go", "Vw", "Q", "Cp", "Rn", "Md", "Del", "Rf", "X", "Opt", "Srv")
        self.buttons(row, 0, (
            (f"{number if number < 11 else f'F{number}'} {label}", getattr(curses, f"KEY_F{number}"))
            for number, label in enumerate(labels, 1)
        ))

    def render(self, refresh=True):
        self.mouse.clear()
        self.screen.erase()
        rows, columns = self.screen.getmaxyx()
        if rows < 12 or columns < 54:
            self.draw(0, 0, "Resize terminal to at least 54 × 12. F10 quits.")
            if refresh:
                self.screen.refresh()
            return
        self.draw(0, 0, " " * columns, "bar")
        self.draw(0, 1, "bbcp", "bar")
        pending = sum(job.state == "Pending" for job in self.queue.jobs)
        if self.queue.active:
            activity = "Running" if self.queue.enabled or self.queue.active.priority == 5 else "Finishing"
        else:
            activity = "Paused" if pending and not self.queue.enabled else "Idle"
        summary = f"{activity} · {pending} pending"
        self.draw(0, columns - len(summary) - 1, summary, "bar")
        bottom_height = self.transfer_area_height(rows)
        panel_height = rows - 3 - bottom_height
        left_width = columns // 2
        self.draw_panel(0, 0, left_width, panel_height)
        self.draw_panel(1, left_width, columns - left_width, panel_height)
        if bottom_height:
            queue_visible, log_visible = self.transfer_panes()
            queue_width = left_width if queue_visible and log_visible else columns
            if queue_visible:
                self.draw_queue(1 + panel_height, queue_width, bottom_height,
                                self.displayed_job_index(), show_destination=not log_visible)
            if log_visible:
                log_x = queue_width if queue_visible else 0
                self.draw_log(1 + panel_height, log_x, columns - log_x, bottom_height)
        self.draw_shortcuts(rows - 1, columns)
        self.draw(rows - 2, 1, self.status)
        if not self.status:
            if not self.queue_focused:
                self.buttons(rows - 2, 1, (("^F Filter", "\x06"), ("Ins Mark", curses.KEY_IC),
                                           ("H Hidden", "H"), ("^T Cache", "\x14")), gap=2)
            self.buttons(rows - 2, columns - 16, (("^K Queue", "\x0b"), ("^L Log", "\x0c")), gap=2)
        if refresh:
            self.screen.refresh()

    def prompt(self, label, initial="", filter_panel=None):
        value = initial
        while True:
            self.tick_transfers()
            if filter_panel is not None:
                # Draw the live list and its prompt before sending one frame to the terminal.
                self.render(refresh=False)
            self.mouse.clear()
            rows, columns = self.screen.getmaxyx()
            self.draw(rows - 2, 0, " " * columns, "bar")
            self.draw(rows - 1, 0, " " * columns, "bar")
            if filter_panel is None:
                buttons = (("Enter OK", "\n"), ("Esc Cancel", "\x1b"))
            else:
                buttons = (("↑ Up", curses.KEY_UP), ("↓ Down", curses.KEY_DOWN),
                           ("↵ Open/Keep", "\n"), ("Ins Mark", curses.KEY_IC),
                           ("F5 Copy", curses.KEY_F5), ("F8 Del", curses.KEY_F8),
                           ("Esc Clear", "\x1b"))
            self.buttons(rows - 1, 0, buttons)
            limit = max(1, columns - len(label) - 3)
            self.draw(rows - 2, 1, label + " " + value[-limit:] + "▏", "bar")
            self.screen.refresh()
            try:
                key = self.read_key()
            except curses.error:
                continue
            if key == "\x1b":
                return None
            if filter_panel is not None:
                if key in FILE_NAVIGATION_KEYS:
                    self.move_file_selection(key)
                    continue
                if key in ("\t", curses.KEY_BTAB):
                    self.cycle_focus(backwards=key == curses.KEY_BTAB)
                    return value
                if key == curses.KEY_IC:
                    filter_panel.mark()
                    continue
                if key in (curses.KEY_RIGHT, curses.KEY_F5, curses.KEY_F8):
                    self.browser_key(key)
                    return value
                selected = filter_panel.selected
                if key in ENTER and selected and selected.kind == "d" and selected.name != "..":
                    filter_panel.enter()
                    return value
            if key in ENTER:
                return value
            if key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                value = value[:-1]
            elif key == "\x15":
                value = ""
            elif isinstance(key, str) and key.isprintable():
                value += key
            if filter_panel is not None:
                filter_panel.filter_by(value)

    def show_help(self):
        self.show_text("Help", HELP, wrap=True)

    def show_text(self, title, content, wrap=False):
        source_lines = content.splitlines() or [""]
        lines = source_lines
        layout_width = 0
        index = 0
        while True:
            self.tick_transfers()
            self.mouse.clear()
            self.screen.erase()
            rows, columns = self.screen.getmaxyx()
            page = max(1, rows - 3)
            if rows >= 5 and columns >= 8:
                width = columns - 4
                if wrap and width != layout_width:
                    lines = [part for line in source_lines
                             for part in (textwrap.wrap(line, width, subsequent_indent="  ") or [""])]
                    layout_width = width
                index = min(index, max(0, len(lines) - page))
                self.frame(0, 0, rows - 1, columns, title)
                for row, line in enumerate(lines[index:index + page], 1):
                    self.draw(row, 2, line, width=columns - 4)
                self.buttons(rows - 1, 0, (
                    ("Esc Close", "\x1b"), ("↑ Up", curses.KEY_UP), ("↓ Down", curses.KEY_DOWN),
                    ("PgUp Page up", curses.KEY_PPAGE), ("PgDn Page down", curses.KEY_NPAGE),
                ))
            self.screen.refresh()
            try:
                key = self.read_key()
            except curses.error:
                continue
            if key in ("\x1b", "q", curses.KEY_F10) or key in ENTER:
                return
            index = self.navigate(key, index, max(1, len(lines) - page + 1), page)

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
        if key == "c" and self.queue.active:
            self.queue.enabled = False
            self.queue.cancel()
            self.status = "Current transfer cancelled. Queue paused."
        elif job and key in ("1", "2", "3", "4", "5"):
            if job.state == "Pending":
                self.queue.set_priority(job, int(key))
                self.status = "Priority 5 will run immediately." if key == "5" else f"Priority set to {key}."
            else:
                self.status = "Priority can only be changed for pending jobs."
        elif job and key in ENTER:
            self.show_text(str(job.source), job.output or job.state)
        elif job and key == "r" and job.state in ("Failed", "Cancelled", "Interrupted"):
            job.state, job.output, job.progress = "Pending", "", ""
        elif job and key in (curses.KEY_DC, curses.KEY_F8, "\x7f"):
            if job is self.queue.active:
                self.status = "Cancel the active transfer before removing it."
            else:
                self.queue.remove(self.queue_index)
                self.status = f"Removed {Path(job.source.path).name} from the queue."
        rows, _ = self.screen.getmaxyx()
        page = max(1, self.transfer_area_height(rows) - 3)
        self.queue_index = self.navigate(key, self.queue_index, len(self.queue.jobs), page)

    def menu(self, title, items, index, buttons, empty=""):
        self.tick_transfers()
        self.mouse.clear()
        self.screen.erase()
        rows, columns = self.screen.getmaxyx()
        page = max(1, rows - 4)
        if rows >= 6 and columns >= 12:
            self.frame(0, 0, rows - 2, columns, title)
            start = max(0, index - page + 1)
            for row, item in enumerate(items[start:start + page], 1):
                style = "selection" if start + row - 1 == index else "panel"
                self.draw(row, 1, " " * (columns - 2), style)
                self.draw(row, 2, item, style, columns - 4)
                item_index = start + row - 1
                self.mouse.bind(row, 1, columns - 2, (item_index, None), (item_index, "\n"))
            if not items:
                self.draw(1, 2, empty, width=columns - 4)
            self.draw(rows - 2, 1, self.status)
            self.buttons(rows - 1, 0, buttons, gap=2)
        else:
            self.draw(0, 0, "Resize terminal or press Esc.")
        self.screen.refresh()
        try:
            key = self.read_key()
        except curses.error:
            key = None
        if key in HELP_KEYS:
            self.show_help()
            return None, index
        if isinstance(key, tuple):
            index, key = key
        return key, self.navigate(key, index, len(items), page)

    def settings(self):
        # Each row cycles through its choices: (preference, choices, label, description).
        rows = (
            ("folder_mode", FOLDER_MODES, "Folder transfers",
             {"Stream": "small files in one tar stream, large files by bbcp",
              "Per file": "bbcp copies files one at a time, with a file count"}),
            ("large_file_mib", LARGE_FILE_MIB, "bbcp for files over",
             {size: "in Stream mode, larger files skip tar and go to bbcp" for size in LARGE_FILE_MIB}),
            ("compression", (True, False), "Compression",
             {True: "compress data in transit (bbcp -c 1)", False: "send data as is"}),
            ("verify", VERIFY_MODES, "Verify",
             {"Off": "no checksums",
              "In transit": "bbcp checks each block with c32c",
              "Full": "c32c in transit, then compare sha256 of every file on both hosts"}),
            ("streams", STREAM_COUNTS, "Network streams",
             {count: "parallel TCP connections; more help on lossy or long-distance links"
              for count in STREAM_COUNTS}),
            ("theme", THEMES, "Theme", {}),
        )
        index = 0
        while True:
            preferences = self.config.preferences
            items = []
            for name, choices, label, descriptions in rows:
                value = getattr(preferences, name)
                shown = ("On" if value else "Off") if isinstance(value, bool) else str(value)
                if name == "large_file_mib":
                    shown += " MiB"
                detail = descriptions.get(value, "")
                items.append(f"{label:<21}{shown:<12}{detail}")
            key, index = self.menu(
                "Options · new settings apply to jobs queued afterwards", items, index,
                (("Enter Change", "\n"), ("← → Change", curses.KEY_RIGHT), ("Esc Back", "\x1b")),
            )
            if key in ("\x1b", curses.KEY_F11):
                return
            if key in ENTER or key in (" ", curses.KEY_RIGHT, curses.KEY_LEFT):
                name, choices, label, _ = rows[index]
                step = -1 if key == curses.KEY_LEFT else 1
                value = choices[(choices.index(getattr(preferences, name)) + step) % len(choices)]
                try:
                    self.config.update(**{name: value})
                    if name == "theme":
                        self.palette = init_palette(value)
                    shown = ("On" if value else "Off") if isinstance(value, bool) else str(value)
                    self.status = f"{label}: {shown} (saved)."
                except ERRORS as error:
                    self.status = str(error)

    def edit_server(self, server=None):
        values = server.form_values if server else ["", "", "", ""]
        focus, error = 0, ""
        last = len(SERVER_FIELDS) - 1
        while True:
            self.tick_transfers()
            self.mouse.clear()
            self.screen.erase()
            rows, columns = self.screen.getmaxyx()
            hints = rows >= 4 * len(SERVER_FIELDS) + 9
            step = 3 if hints else 2
            height = step * len(SERVER_FIELDS) + 7
            width = min(columns - 2, 76)
            if rows < height + 1 or width < 30:
                self.draw(0, 0, "Resize terminal or press Esc.")
            else:
                top, x = max(0, (rows - 1 - height) // 2), (columns - width) // 2
                inner = width - 4
                self.frame(top, x, height, width, "Edit server" if server else "Add server")
                self.draw(top + 1, x + 2, "Fill in the fields to save an SSH server.", width=inner)
                for index, (label, hint) in enumerate(SERVER_FIELDS):
                    row = top + 3 + index * step
                    focused = index == focus
                    self.draw(row, x + 2, label, "marked" if focused else "panel", inner)
                    field_style = "selection" if focused else "bar"
                    shown = values[index][-(inner - 2):] if focused else values[index]
                    self.draw(row + 1, x + 2, " " * inner, field_style)
                    self.draw(row + 1, x + 3, shown + ("▏" if focused else ""), field_style, inner - 2)
                    if hints:
                        self.draw(row + 2, x + 4, hint, width=inner - 2)
                    self.mouse.bind(row, x + 1, width - 2, ("field", index))
                    self.mouse.bind(row + 1, x + 1, width - 2, ("field", index))
                footer = top + height - 3
                user, host, path, _ = (value.strip() for value in values)
                path = expand_remote_path(user, path)
                preview = f"{user + '@' if user else ''}{host or '<host>'}:{path or '<path>'}"
                self.draw(footer, x + 2, "Connects to  " + preview, width=inner)
                if error:
                    self.draw(footer + 1, x + 2, error, "marked", inner)
                enter = "Enter Save" if focus == last else "Enter Next"
                self.buttons(rows - 1, 0, (
                    (enter, "\n"), ("F2 Save", curses.KEY_F2), ("Tab Next field", "\t"),
                    ("S-Tab Previous", curses.KEY_BTAB), ("^U Clear", "\x15"), ("Esc Cancel", "\x1b"),
                ), gap=2)
            self.screen.refresh()
            try:
                key = self.read_key()
            except curses.error:
                continue
            if key is None:
                continue
            if key == "\x1b":
                return None
            if isinstance(key, tuple):
                focus = key[1]
                continue
            if key == curses.KEY_F2 or (key in ENTER and focus == last):
                try:
                    return Server.from_form(values)
                except ServerFieldError as field_error:
                    focus, error = field_error.field, str(field_error)
                except ValueError as value_error:
                    error = str(value_error)
                continue
            if key in ENTER or key in ("\t", curses.KEY_DOWN):
                focus = min(focus + 1, last)
            elif key in (curses.KEY_BTAB, curses.KEY_UP):
                focus = max(focus - 1, 0)
            elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                values[focus] = values[focus][:-1]
            elif key == "\x15":
                values[focus] = ""
            elif isinstance(key, str) and key.isprintable():
                values[focus] += key

    def servers(self):
        index = 0
        while True:
            servers = self.config.preferences.servers
            items = [f"{server.name}  ·  {server.endpoint}" for server in servers]
            key, index = self.menu(
                "Servers · Connect to right pane", items, index,
                (("Enter Connect", "\n"), ("A Add", "a"), ("E Edit", "e"),
                 ("Del Remove", curses.KEY_DC), ("Esc Back", "\x1b")),
                "Press A to add a server.",
            )
            if key in ("\x1b", curses.KEY_F12):
                return
            selected = servers[index] if servers else None
            try:
                if key in ENTER and selected:
                    self.status = f"Connecting to {selected.endpoint}…"
                    rows, _ = self.screen.getmaxyx()
                    self.draw(rows - 2, 0, self.status)
                    self.screen.refresh()
                    self.connect_panel(selected.location)
                    return
                if key == "a" or (key == "e" and selected):
                    server = self.edit_server(selected if key == "e" else None)
                    if server is None:
                        continue
                    if key == "a":
                        self.config.update(servers=(*servers, server))
                        index = len(servers)
                    else:
                        self.config.update(servers=(*servers[:index], server, *servers[index + 1:]))
                    self.status = f"Saved {server.name}"
                elif key in (curses.KEY_DC, "\x7f") and selected:
                    self.config.update(servers=servers[:index] + servers[index + 1:])
                    self.status = f"Removed {selected.name}"
                    index = clamp(index, len(servers) - 1)
            except ERRORS as error:
                self.status = str(error)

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

    def delete_selected(self):
        panel = self.panel
        entries = panel.selected_items()
        if not entries:
            self.status = "Select an item to delete."
            return

        subject = f"{len(entries)} items"
        if len(entries) == 1:
            subject = f"“{screen_text(entries[0].name, 20)}”"
        answer = self.prompt(f"Permanently delete {subject}? [y/N]")
        if not answer or answer.strip().casefold() != "y":
            return

        self.remote_listings.invalidate(panel.location)
        for entry in entries:
            self.remote_listings.invalidate(panel.location.child(entry.name), recursive=True)
        try:
            panel.location.delete_entries([entry.name for entry in entries])
        except ERRORS:
            with suppress(*ERRORS):
                panel.refresh()
            raise
        panel.refresh()
        self.status = f"Deleted {len(entries)} item{'s' if len(entries) != 1 else ''}."

    def browser_key(self, key):
        panel = self.panel
        if key == "\x06":
            value = self.prompt("Filter filenames", panel.query, filter_panel=panel)
            if value is None:
                panel.filter_by("")
        elif key in ENTER or key == curses.KEY_RIGHT:
            panel.enter()
        elif key in (curses.KEY_LEFT, curses.KEY_BACKSPACE, "\x7f"):
            panel.load(panel.location.child(".."), Path(panel.location.path).name)
        elif key in (" ", curses.KEY_IC):
            panel.mark()
        elif key == curses.KEY_F2:
            value = self.prompt("Go to (Ctrl-U clears)", str(panel.location))
            if value:
                self.connect_panel(Location.parse(value, panel.location))
        elif key == curses.KEY_F5:
            entries = panel.sources()
            destination = self.panels[1 - self.focus].location
            preferences = self.config.preferences
            self.queue.jobs.extend(
                Transfer(
                    panel.location.child(entry.name), destination, entry.kind == "d",
                    stream=entry.kind == "d" and preferences.folder_mode == "Stream",
                    compress=preferences.compression, verify=preferences.verify,
                    streams=preferences.streams,
                    large_file_bytes=preferences.large_file_mib * 1024 * 1024,
                )
                for entry in entries
            )
            panel.marked.difference_update(entry.name for entry in entries)
            self.status = f"Queued {len(entries)} item(s). F4 focuses the queue." if entries else "Select a file or directory."
        elif key in (curses.KEY_F3, curses.KEY_F6, curses.KEY_F7):
            self.local_action(key)
        elif key == curses.KEY_F8:
            self.delete_selected()
        elif key in ("h", "H"):
            preference = "left_hidden" if self.focus == 0 else "right_hidden"
            self.config.update(**{preference: not panel.hidden})
            panel.hidden = not panel.hidden
            panel.refresh()
        else:
            self.move_file_selection(key)

    def move_file_selection(self, key):
        panel = self.panel
        rows, _ = self.screen.getmaxyx()
        page = max(1, rows - 7 - self.transfer_area_height(rows))
        panel.index = self.navigate(key, panel.index, len(panel.entries), page)

    def select_row(self, selection):
        action, *position = selection
        if action in ("file", "open", "mark"):
            side, index = position
            self.focus = side
            self.panel.index = index
            self.queue_focused = False
            if action == "open":
                self.panel.enter()
            elif action == "mark":
                self.panel.mark(advance=False)
        elif action == "open_log":
            source, output = self.displayed_log()
            self.show_text(str(source) if source else "Transfer log", output)
        else:
            (self.queue_index,) = position
            self.queue_focused = True
            if action == "log":
                self.queue_key("\n")

    def tick_transfers(self):
        previous = self.queue.active
        self.queue.tick()
        current = self.queue.active
        if previous is current or not self.remote_listings.enabled:
            return
        for job in (previous, current):
            if job and job.directory.host:
                self.remote_listings.invalidate(job.directory)
                if job.recursive:
                    self.remote_listings.invalidate(job.target, recursive=True)

    def refresh_panels(self):
        for panel in self.panels:
            panel.refresh(force=True)
        hosts = dict.fromkeys(panel.location.host for panel in self.panels if panel.location.host)
        self.status = " | ".join(self.remote_status(host, refresh=True) for host in hosts)

    def toggle_remote_cache(self):
        enabled = not self.remote_listings.enabled
        self.config.update(remote_cache=enabled)
        self.remote_listings.set_enabled(enabled)
        self.status = f"Remote directory cache {'on' if enabled else 'off'}."
        right = self.panels[1]
        if right.location.host and (enabled or right.cached_listing):
            right.refresh(force=True)

    def run(self):
        curses.curs_set(0)
        self.screen.timeout(150)
        while True:
            self.tick_transfers()
            self.render()
            try:
                key = self.read_key()
            except curses.error:
                continue
            if key is None:
                continue
            self.status = ""
            try:
                if isinstance(key, tuple):
                    self.select_row(key)
                elif key in (curses.KEY_F10, "q"):
                    if self.queue.active:
                        self.status = "A transfer is running. Use F4 and C to cancel it before quitting."
                    elif any(job.state == "Pending" for job in self.queue.jobs):
                        if self.prompt("Discard pending transfers and quit? [y/N]") == "y":
                            return
                    else:
                        return
                elif key in ("\t", curses.KEY_BTAB):
                    self.cycle_focus(backwards=key == curses.KEY_BTAB)
                elif key in HELP_KEYS:
                    self.show_help()
                elif key == curses.KEY_F9:
                    self.refresh_panels()
                elif key == "\x14":
                    self.toggle_remote_cache()
                elif key == "\x0b":
                    self.toggle_transfer_pane("queue_visible")
                elif key == "\x0c":
                    self.toggle_transfer_pane("log_visible")
                elif key == curses.KEY_F4:
                    if self.config.preferences.queue_visible:
                        self.queue_index = self.displayed_job_index()
                        self.queue_focused = not self.queue_focused
                    else:
                        self.status = "Ctrl+K shows the queue pane."
                elif key == "\x1b":
                    if self.queue_focused:
                        self.queue_focused = False
                    else:
                        self.panel.filter_by("")
                elif key == "S" or (key == "s" and self.queue_focused):
                    self.queue.enabled = True
                    self.status = "Queue started."
                elif key in ("P", "p"):
                    self.queue.enabled = False
                    self.status = "Queue paused. The current transfer can finish."
                elif key == curses.KEY_F11 or (key == "o" and not self.queue_focused):
                    self.settings()
                elif key == curses.KEY_F12 or (key == "s" and not self.queue_focused):
                    self.servers()
                elif self.queue_focused:
                    self.queue_key(key)
                else:
                    self.browser_key(key)
            except ERRORS as error:
                self.status = str(error)


HELP = """GETTING STARTED

Use F12 to add a server with its username, hostname and path, or use F2 to open user@host:/absolute/path.
Example  kyle@storage.example:/data/incoming
From the shell  ./bbcptui ~/source user@host:/data/incoming
SSH connections always open in the right pane. Set up SSH authentication and known hosts first. The remote host needs GNU find for browsing. The app checks for bbcp and can install a compatible copy over SFTP. Transfers use bbcp's direct data connection.

Mark files or directories with Insert, press F5 to queue them to the opposite pane, then press Shift+S to start. If a transfer fails, the log stays visible. Use F4 and Enter to review an earlier job.

FUNCTION KEYS

F1 or ?     Open this help screen
F2          Open a local path or an SSH endpoint
F3          Preview the selected local file
F4          Switch focus between the file panes and the queue
F5          Queue the selected or visible marked items
F6          Rename the selected local item
F7          Create a local directory
F8          Delete selected or visible marked items after confirmation
F9          Fetch fresh listings and recheck remote bbcp
F10 or q    Quit from the main screen
F11 or o    Open options: folder transfers, compression, verify, theme
F12 or s    Open saved servers and connect in the right pane

FILE PANES AND NAVIGATION

Tab / Shift+Tab     Cycle forward or backward through the panes and queue
Up / Down or k / j  Move the selection or scroll a viewer
PgUp / PgDn         Move a page
Home / End          Jump to the first or last item or page
Enter / Right       Open a directory
Left / Backspace    Go to the parent directory
Insert / Space      Mark or unmark an item and move to the next row
H                   Toggle hidden files in the focused pane
Ctrl+F              Filter filenames as you type
Ctrl+T              Toggle the remote directory cache
Esc                 Clear the focused pane's filter, or leave the queue
Ctrl+U / Backspace  Clear a text field or erase its last character

Filtering uses a case-insensitive filename substring. Use Up or Down to select a match and Insert to mark it. Use F5 to queue a copy, F8 to delete, or Enter or Right to open a directory. Enter on a file keeps the filter. Tab keeps it and moves focus. Changing directories clears it.

Remote listings are cached in memory for up to five minutes when enabled. The right pane shows [cached] when reusing a listing. Use F9 to fetch a fresh listing.

QUEUE AND LIVE LOG

Shift+S / Shift+P   Start the queue / pause after the current transfer
s                   Also starts transfers when the queue has focus
1–4                 Set a pending job's priority, highest first
5                   Interrupt the active transfer and run the selected job immediately
C                   Cancel the active transfer and pause the queue
R                   Retry the selected failed, cancelled, or interrupted job
Enter               Open the selected job's captured output
Delete / F8         Remove the selected inactive job from the queue
Ctrl+K / Ctrl+L     Toggle the queue pane / live log pane

Jobs with the same priority run in arrival order. A priority-5 job can run while the queue is paused. An interrupted transfer may leave a partial destination file.

SERVERS AND THEMES

Servers             A adds, E edits, Delete removes, Enter connects
Server form         Tab / Shift+Tab move between fields, Enter on the last field or F2 saves
Options             Enter or Left/Right changes the selected setting

TRANSFER OPTIONS (F11)

Folder transfers    Stream sends each folder's small files as one tar stream, which is much faster for many small files on high-latency links. Files larger than the "bbcp for files over" size are then copied by bbcp. The queue shows Scanning while it lists them. Per file uses bbcp's own recursive copy and shows a file count against the total.
Compression         On compresses data in transit with bbcp -c 1. It helps on slow links with compressible data and costs CPU on both hosts.
bbcp for files over In Stream mode, files larger than this many MiB skip tar and are copied by bbcp after the stream, keeping their folders. The default is 16 MiB.
Network streams     Parallel TCP connections per transfer (bbcp -s), 4 to 64. More streams help on lossy or long-distance links. The default is 32.
Verify              Off uses no checksums. In transit has bbcp check every block with CRC32C (c32c). Full also hashes every file with sha256sum on both hosts after the copy and lists any file that differs or is missing. The queue shows Verifying, then Verified or Verify failed.
Settings apply to jobs queued after the change. Each job's log starts with the mode it used.
Esc                 Return to the main screen

MOUSE AND VIEWERS

Click to select a row or use a shortcut label. Right-click a file to mark it. Double-click a directory to open it or a queue job or log to view its output.
Use the arrows or page keys to scroll this help screen, previews, and transfer logs. Esc, Enter, q, or F10 closes the viewer.
"""


def main():
    parser = argparse.ArgumentParser(description="Browse and queue bbcp transfers in a dual-pane terminal.")
    parser.add_argument("left", nargs="?", default=".", help="left local directory")
    parser.add_argument("right", nargs="?", default=".", help="right directory or user@host:/path")
    parser.add_argument("--no-mouse", action="store_true", help="disable terminal mouse support")
    parser.add_argument("--no-remote-install", action="store_true",
                        help="check for remote bbcp without uploading it")
    parser.add_argument("--bbcp", help="path or command name for the bbcp executable")
    args = parser.parse_args()
    left = Location.parse(args.left)
    if left.host:
        parser.error("SSH endpoints belong in the right pane. Pass a local directory as the first argument.")
    right = Location.parse(args.right)
    if args.bbcp:
        binary = shutil.which(args.bbcp)
    else:
        candidates = [ROOT / "bbcp", *sorted(ROOT.glob("vendor/bbcp/bin/*/bbcp"))]
        binary = next((str(path) for path in candidates if path.is_file() and os.access(path, os.X_OK)),
                      None) or shutil.which("bbcp")
    if not binary:
        parser.error("bbcp executable not found. Run make or provide --bbcp.")
    config = Config(Path.home() / ".config" / "bbcptui" / "bbcptui.conf")
    queue = TransferQueue(os.path.abspath(binary), allow_remote_install=not args.no_remote_install)
    try:
        curses.wrapper(
            lambda screen: Browser(
                screen, left, right, queue, config,
                mouse_enabled=not args.no_mouse,
            ).run()
        )
    except KeyboardInterrupt:
        pass
    finally:
        queue.close()
