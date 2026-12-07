import argparse
import curses
import os
import shutil
import stat
import textwrap
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from subprocess import SubprocessError

from .mouse import Mouse
from .preferences import THEMES, Config, Server
from .themes import init_palette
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
    query: str = ""
    directory_entries: list[Entry] = field(default_factory=list)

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

    def refresh(self):
        self.load(self.location, self.selected.name if self.selected else None)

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

    def sources(self):
        marked = [entry for entry in self.entries if entry.name in self.marked]
        if marked:
            return marked
        entry = self.selected
        return [entry] if entry and entry.name != ".." and entry.kind in ("f", "d") else []


class Browser:
    def __init__(self, screen, left, right, queue, config, mouse_enabled=True):
        self.screen = screen
        self.mouse = Mouse()
        if mouse_enabled:
            self.mouse.enable()
        self.config = config
        self.panels = [
            Panel(left, hidden=config.preferences.left_hidden),
            Panel(right, hidden=config.preferences.right_hidden),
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
        heading = "Pri State       File"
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
            self.draw(row, 2, f"{job.priority:<4}{job.state:<12}{name}", style, width - 4)
            self.mouse.bind(row, 1, width - 2, ("job", index_for_row), ("log", index_for_row))
        if not jobs:
            self.draw(top + 2, 2, "F5 queues a copy.", width=width - 4)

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

    def render(self):
        self.mouse.clear()
        self.screen.erase()
        rows, columns = self.screen.getmaxyx()
        if rows < 12 or columns < 54:
            self.draw(0, 0, "Resize terminal to at least 54 × 12. F10 quits.")
            self.screen.refresh()
            return
        self.draw(0, 0, " " * columns, "bar")
        self.draw(0, 1, "bbcp", "bar")
        self.buttons(0, 7, (("F11 Options", curses.KEY_F11), ("F12 Servers", curses.KEY_F12)), gap=2)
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
        if self.queue_focused:
            self.draw(rows - 1, 0, "Priority", "bar")
            shortcuts = tuple((digit, digit) for digit in "12345") + (
                ("Enter Log", "\n"), ("R Retry", "r"), ("C Cancel", "c"),
                ("Del Remove", curses.KEY_DC), ("F4 Files", curses.KEY_F4),
            )
            self.buttons(rows - 1, 9, shortcuts)
        else:
            labels = ("Help", "Go to", "View", "Queue", "Copy", "Rename", "Mkdir",
                      "Hidden", "Refresh", "Quit")
            self.buttons(rows - 1, 0, (
                (f"{number} {label}", getattr(curses, f"KEY_F{number}"))
                for number, label in enumerate(labels, 1)
            ))
        self.draw(rows - 2, 1, self.status)
        if not self.status:
            if not self.queue_focused:
                self.buttons(rows - 2, 1, (("^F Filter", "\x06"),))
            self.buttons(rows - 2, columns - 16, (("^K Queue", "\x0b"), ("^L Log", "\x0c")), gap=2)
        self.screen.refresh()

    def prompt(self, label, initial="", on_change=None):
        value = initial
        while True:
            self.queue.tick()
            if on_change is not None:
                self.render()
            self.mouse.clear()
            rows, columns = self.screen.getmaxyx()
            self.draw(rows - 2, 0, " " * columns, "bar")
            self.draw(rows - 1, 0, " " * columns, "bar")
            self.buttons(rows - 1, 0, (("Enter OK", "\n"), ("Esc Cancel", "\x1b")))
            limit = max(1, columns - len(label) - 3)
            self.draw(rows - 2, 1, label + " " + value[-limit:] + "▏", "bar")
            self.screen.refresh()
            try:
                key = self.read_key()
            except curses.error:
                continue
            if key in ENTER:
                return value
            if on_change is not None and key in ("\t", curses.KEY_BTAB):
                self.cycle_focus(backwards=key == curses.KEY_BTAB)
                return value
            if key == "\x1b":
                return None
            if key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
                value = value[:-1]
            elif key == "\x15":
                value = ""
            elif isinstance(key, str) and key.isprintable():
                value += key
            if on_change is not None:
                on_change(value)

    def show_text(self, title, content):
        lines = content.splitlines() or [""]
        index = 0
        while True:
            self.queue.tick()
            self.mouse.clear()
            self.screen.erase()
            rows, columns = self.screen.getmaxyx()
            if rows >= 5 and columns >= 8:
                self.frame(0, 0, rows - 1, columns, title)
                for row, line in enumerate(lines[index:index + rows - 3], 1):
                    self.draw(row, 2, line, width=columns - 4)
                self.buttons(rows - 1, 0, (
                    ("Esc Close", "\x1b"), ("↑ Up", curses.KEY_UP), ("↓ Down", curses.KEY_DOWN),
                ))
            self.screen.refresh()
            try:
                key = self.read_key()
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
            job.state, job.output = "Pending", ""
        elif job and key in (curses.KEY_DC, "\x7f"):
            if job is self.queue.active:
                self.status = "Cancel the active transfer before removing it."
            else:
                self.queue.remove(self.queue_index)
                self.status = f"Removed {Path(job.source.path).name} from the queue."
        rows, _ = self.screen.getmaxyx()
        page = max(1, self.transfer_area_height(rows) - 3)
        self.queue_index = self.navigate(key, self.queue_index, len(self.queue.jobs), page)

    def menu(self, title, items, index, buttons, empty=""):
        self.queue.tick()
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
        if isinstance(key, tuple):
            index, key = key
        return key, self.navigate(key, index, len(items), page)

    def settings(self):
        index = THEMES.index(self.config.preferences.theme)
        while True:
            current = self.config.preferences.theme
            items = [f"{'*' if theme == current else ' '} {theme}" for theme in THEMES]
            key, index = self.menu(
                "Theme options", items, index, (("Enter Apply", "\n"), ("Esc Back", "\x1b")),
            )
            if key in ("\x1b", curses.KEY_F11):
                return
            if key in ENTER and THEMES[index] != current:
                try:
                    self.config.update(theme=THEMES[index])
                    self.palette = init_palette(THEMES[index])
                    self.status = f"{THEMES[index]} theme saved."
                except ERRORS as error:
                    self.status = str(error)

    def edit_server(self, server=None):
        name = self.prompt("Server name (Ctrl-U clears)", server.name if server else "")
        if name is None:
            return None
        endpoint = self.prompt("user@host:/path (Ctrl-U clears)", server.endpoint if server else "")
        if endpoint is None:
            return None
        return Server(name.strip(), endpoint.strip())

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

    def browser_key(self, key):
        panel = self.panel
        if key == "\x06":
            value = self.prompt("Filter filenames", panel.query, on_change=panel.filter_by)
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
            self.queue.jobs.extend(
                Transfer(panel.location.child(entry.name), destination, entry.kind == "d")
                for entry in entries
            )
            panel.marked.difference_update(entry.name for entry in entries)
            self.status = f"Queued {len(entries)} item(s). F4 focuses the queue." if entries else "Select a file or directory."
        elif key in (curses.KEY_F3, curses.KEY_F6, curses.KEY_F7):
            self.local_action(key)
        elif key == curses.KEY_F8:
            preference = "left_hidden" if self.focus == 0 else "right_hidden"
            self.config.update(**{preference: not panel.hidden})
            panel.hidden = not panel.hidden
            panel.refresh()
        elif key == curses.KEY_F9:
            for item in self.panels:
                item.refresh()
            hosts = dict.fromkeys(item.location.host for item in self.panels if item.location.host)
            self.status = " | ".join(self.remote_status(host, refresh=True) for host in hosts)
        else:
            rows, _ = self.screen.getmaxyx()
            panel.index = self.navigate(key, panel.index, len(panel.entries), max(1, rows - 7 - self.transfer_area_height(rows)))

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

    def run(self):
        curses.curs_set(0)
        self.screen.timeout(150)
        while True:
            self.queue.tick()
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
                elif key == curses.KEY_F1:
                    self.show_text("Help", HELP)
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


HELP = """Tab cycles through the left pane, right pane, and queue.
Shift+Tab cycles backwards. Arrows or j/k move the cursor.
Enter opens a directory. Left arrow goes up one level.
Insert or Space marks files and directories.
Ctrl+F filters filenames in the focused file pane as you type.
Enter keeps the filter. Tab keeps it and moves focus. Esc clears it.
Changing directories also clears the filter.
Click to select, right-click to mark, double-click to open directories.
Click the shortcut labels to run their actions.
F2 opens a path. SSH endpoints (user@host:/path) open on the right.
F3 previews a local file. F5 queues a copy to the other panel.
F6 renames locally. F7 creates a local directory.
F8 toggles hidden files. F9 refreshes both panels.
F11 or O opens theme options. F12 or S opens saved servers on the right.

F4 switches focus between the files and the queue.
Ctrl+K toggles the queue pane. Ctrl+L toggles the live log pane.
The log follows the active or selected job and keeps the latest output after
the queue drains. Double-click the log to see the full captured output.
Shift+S starts the queue. Shift+P pauses after the current transfer.
With the queue focused, 1–4 set priority (highest first, ties by arrival).
5 interrupts the active transfer and immediately runs the selected job.
C cancels the current transfer. Enter shows the selected job's output.
R retries a failed, cancelled, or interrupted job.
Delete removes the selected inactive job. Esc returns to the panels.
F10 or q quits."""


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
    bundled = sorted(path for path in ROOT.glob("vendor/bbcp/bin/*/bbcp") if os.access(path, os.X_OK))
    binary = shutil.which(args.bbcp) if args.bbcp else str(bundled[0]) if bundled else shutil.which("bbcp")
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
