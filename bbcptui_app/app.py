"""The main window: local files, server files, and transfers."""

import curses
import os
import posixpath
import re
import shlex
import textwrap
import time
from collections import deque

from . import sites
from .directory_cache import DirectoryCache
from .help import HELP
from .history import Record
from .panel import Panel, count, format_date, format_size
from .preferences import FOLDER_MODES, LARGE_FILE_MIB, STREAM_COUNTS, THEMES, VERIFY_MODES, Bookmark, Server
from .remote import CONNECTIONS
from .tasks import ERRORS, Tasks
from .transfers import Location, Transfer
from .ui import BACKSPACE, DELETE, ENTER, ESC, LineEdit, Screen, clamp, first_row, fit, fit_path, navigate, text_width

LOCAL, REMOTE, TRANSFERS = range(3)
QUEUE, FAILED, COMPLETED, LOG = range(4)
TABS = ("Queue", "Failed", "Completed", "Log")
SIZE_WIDTH, DATE_WIDTH = 10, 12
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
FUNCTION_KEYS = (
    ("Help", curses.KEY_F1), ("Sites", curses.KEY_F2), ("View", curses.KEY_F3), ("Go to", curses.KEY_F4),
    ("Copy", curses.KEY_F5), ("Rename", curses.KEY_F6), ("Mkdir", curses.KEY_F7), ("Delete", curses.KEY_F8),
    ("Start", curses.KEY_F9), ("Quit", curses.KEY_F10),
)
# Laptops often give the function keys another job, so digits work too.
DIGITS = {str(number % 10): key for number, (_, key) in enumerate(FUNCTION_KEYS, 1)}
OPTIONS = (
    ("start_at_once", (True, False), "New copies",
     {True: "Start at once", False: "Wait for F9"}, {}),
    ("folder_mode", FOLDER_MODES, "Folders", {},
     {"Stream": "Small files as one tar archive, large ones by bbcp",
      "Per file": "bbcp sends every file, with progress for the whole folder"}),
    ("large_file_mib", LARGE_FILE_MIB, "Large files", {size: f"Over {size} MiB" for size in LARGE_FILE_MIB},
     {size: "In Stream mode, these are sent by bbcp" for size in LARGE_FILE_MIB}),
    ("compression", (True, False), "Compression", {True: "On", False: "Off"}, {}),
    ("verify", VERIFY_MODES, "Verify", {},
     {"Off": "No checks", "In transit": "Detect damage on the way",
      "Full": "Also compare SHA-256 on both hosts afterwards"}),
    ("streams", STREAM_COUNTS, "Streams", {size: f"Up to {size}" for size in STREAM_COUNTS}, {}),
    ("remote_cache", (True, False), "Folder cache", {True: "On", False: "Off"},
     {True: "Reuse server listings for five minutes", False: "Always ask the server"}),
    ("theme", THEMES, "Theme", {}, {}),
)


def format_time(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02}m"


def time_left(job):
    if not job.fraction or job.fraction >= 1:
        return ""
    if job.size and job.speed:
        return format_time(job.size * (1 - job.fraction) / job.speed)
    elapsed = time.time() - job.started
    return format_time(elapsed * (1 - job.fraction) / job.fraction) if elapsed > 3 else ""


def reason(record):
    """The line of a failed transfer's output that says the most."""
    lines = [line.strip() for line in record.output.splitlines()[1:]
             if line.strip() and not line.startswith(("Directory progress", "Stream progress", "File "))
             and " done; " not in line]
    errors = [line for line in lines if not re.match(r"bbcp: (Copying|Indexing|Creating|Warning)", line)]
    return (errors or lines or [record.state])[0].removeprefix("bbcp: ")


class App:
    def __init__(self, window, left, right, queue, config, history, mouse_enabled=True):
        self.ui = Screen(window, config.preferences.theme, mouse_enabled)
        self.ui.background = self.background
        self.config = config
        self.queue = queue
        self.queue.enabled = config.preferences.start_at_once
        self.queue.on_finish = self.job_finished
        self.history = history
        self.tasks = Tasks()
        self.cache = DirectoryCache(config.preferences.remote_cache)
        self.panels = [
            Panel(None, hidden=config.preferences.left_hidden),
            Panel(None, hidden=config.preferences.right_hidden),
        ]
        self.site = None
        self.focus = LOCAL
        self.last_pane = LOCAL
        self.tab = QUEUE
        self.positions = [0, 0, 0, 0]
        self.offsets = [0, 0, 0, 0]
        self.filtering = None
        self.messages = deque(maxlen=300)
        self.status, self.status_style = "", "panel"
        self.page = 10
        for problem in (config.error, history.error):
            if problem:
                self.say(problem, "bad")
        self.load(LOCAL, left)
        if right and right.host:
            self.connect(self.site_for(right.host), right.path)
        elif right:
            # A local folder on the right makes this a local file manager.
            self.load(REMOTE, right)

    # Messages

    def say(self, text, style="panel"):
        self.status, self.status_style = text, style
        self.messages.append((time.strftime("%H:%M:%S"), text, style))

    def fail(self, error):
        self.say(str(error) or type(error).__name__, "bad")

    # Connections and listings

    def site_for(self, login):
        """The saved site with this login, or a temporary one."""
        for server in self.config.preferences.servers:
            if server.login == login:
                return server
        user, _, host = login.rpartition("@")
        return Server(host, host, user)

    def connect(self, server, folder=None):
        panel, login = self.panels[REMOTE], server.login
        folder = folder or server.remote or "~"
        CONNECTIONS.ports[login] = server.port
        panel.request += 1
        request = panel.request
        panel.show(None, [])
        servers = self.config.preferences.servers
        if server in servers:
            # Stays selected in the list if the connection fails.
            panel.index = servers.index(server)
        panel.busy = f"Connecting to {server.address}"
        self.site = server
        self.focus = self.last_pane = REMOTE
        self.say(f"Connecting to {server.address}…")

        def work():
            CONNECTIONS.open(login)
            path = folder
            if path.startswith("~"):
                home, _, rest = path.partition("/")
                # Only the server knows where home folders are. The pattern for
                # folders allows no shell characters in the first part.
                script = f"cd {home} && pwd" if not rest else f"cd {home} && cd -- {shlex.quote('./' + rest)} && pwd"
                path = os.fsdecode(Location("/", login).run(script)).rstrip("\n")
            location = Location(posixpath.normpath(path), login)
            return location, location.list_entries()

        def done(result):
            if panel.request != request:
                return
            location, entries = result
            self.cache.put(location, entries)
            panel.show(location, entries)
            self.say(f"Connected to {server.name}.", "good")
            self.check_bbcp(login)

        def failed(error):
            if panel.request == request:
                panel.busy, panel.problem = "", str(error)
                self.fail(f"Could not connect to {server.address}: {error}")

        self.tasks.start(work, done, failed)

    def check_bbcp(self, login, refresh=False):
        """Find or install bbcp on a server. Copies wait until this is done."""
        remote = self.queue.remote
        if login in remote.checking or (login in remote.ready and not refresh):
            return
        remote.checking.add(login)

        def done(status):
            remote.checking.discard(login)
            self.say(f"{login}: {status}", "good")

        def failed(error):
            remote.checking.discard(login)
            self.say(f"Copying is not possible with {login}: {error}", "bad")

        self.tasks.start(lambda: remote.check(login, refresh), done, failed)

    def disconnect(self):
        panel = self.panels[REMOTE]
        if not self.site:
            self.say("Not connected.")
            return
        login = self.site.login
        if any(login in (job.source.host, job.directory.host) for job in self.queue.jobs):
            self.say("This server still has copies in the queue.", "bad")
            return
        panel.request += 1
        panel.show(None, [])
        self.cache.set_enabled(False)
        self.cache.set_enabled(self.config.preferences.remote_cache)
        self.tasks.start(lambda: CONNECTIONS.close(login), lambda _: None, self.fail)
        self.queue.remote.ready.pop(login, None)
        self.say(f"Disconnected from {self.site.name}.")
        self.site = None

    def load(self, side, location, preferred=None, refresh=False):
        """Show a folder. Server folders arrive later, without blocking."""
        panel = self.panels[side]
        panel.request += 1
        request = panel.request
        if not location.host:
            entries = location.list_entries()
            panel.show(location, entries, preferred)
            return
        cached = None if refresh else self.cache.get(location)
        if cached is not None:
            panel.show(location, cached, preferred, cached=True)
            return
        panel.leaving = location != panel.location
        panel.busy = f"Opening {location.path}" if panel.leaving else "Refreshing"

        def done(entries):
            self.cache.put(location, entries)
            if panel.request == request:
                panel.show(location, entries, preferred)

        def failed(error):
            if panel.request == request:
                panel.busy, panel.leaving = "", False
                self.fail(error)

        def work():
            CONNECTIONS.open(location.host)
            return location.list_entries()

        self.tasks.start(work, done, failed)

    def refresh(self, sides=(LOCAL, REMOTE)):
        for side in sides:
            panel = self.panels[side]
            if panel.location:
                try:
                    self.load(side, panel.location, refresh=True)
                except ERRORS as error:
                    self.fail(error)

    def go_to(self, side, value):
        panel = self.panels[side]
        location = Location.parse(value, panel.location)
        if location.host and (not self.site or location.host != self.site.login):
            self.connect(self.site_for(location.host), location.path)
        elif location.host:
            self.load(REMOTE, location)
            self.focus = self.last_pane = REMOTE
        else:
            self.load(LOCAL if self.site else side, location)

    def open_place(self, place):
        """Open a site or bookmark from a list."""
        if place is None:
            return
        login = place.login
        if place.local:
            try:
                self.load(LOCAL, Location.parse(place.local))
            except ERRORS as error:
                # The server is still worth opening without it.
                self.fail(error)
        if isinstance(place, Server):
            self.connect(place)
        elif login and self.site and login == self.site.login and self.panels[REMOTE].location:
            self.load(REMOTE, Location(place.remote, login))
        elif login:
            self.connect(self.site_for(login), place.remote)

    def bookmark_here(self):
        """Save the two open folders. Returns whether that was done."""
        local, remote = (panel.location for panel in self.panels)
        remote = remote if remote and remote.host else None
        suggestion = posixpath.basename((remote or local).path) or "/"
        name = self.ui.ask("New bookmark", "Name for the two open folders", suggestion, "Save")
        if not name or not name.strip():
            return False
        bookmark = Bookmark(name.strip(), local.path, remote.host if remote else "", remote.path if remote else "")
        self.config.update(bookmarks=(*self.config.preferences.bookmarks, bookmark))
        self.say(f"Saved the bookmark “{bookmark.name}”.", "good")
        return True

    # Transfers

    def copy(self):
        panel, other = self.panels[self.focus], self.panels[1 - self.focus]
        if not other.location:
            self.say("Connect to a server first. F2 opens the Site Manager.", "bad")
            return
        items = [entry for entry in panel.targets() if entry.kind in ("f", "d")]
        if not items:
            self.say("Select a file or folder to copy.", "bad")
            return
        present = {entry.name for entry in other.everything}
        skipped = [entry.name for entry in items if entry.name in present]
        items = [entry for entry in items if entry.name not in present]
        files = [entry for entry in items if entry.kind == "f"]
        if len(files) > 1:
            # One run of bbcp copies them all, which saves a login for each.
            self.add(panel.location, other.location, size=sum(entry.size for entry in files),
                     names=tuple(entry.name for entry in files), sizes=tuple(entry.size for entry in files))
        for entry in items:
            if entry.kind == "d" or len(files) == 1:
                self.add(panel.location.child(entry.name), other.location, entry.kind == "d",
                         size=entry.size if entry.kind == "f" else None)
        panel.marked -= {entry.name for entry in items}
        if items:
            self.tab = QUEUE
        if skipped:
            names = f"“{skipped[0]}”" if len(skipped) == 1 else count(len(skipped), "item")
            self.say(f"Not copied, because the other side already has it: {names}"
                     + (f". Added {len(items)} to the queue." if items else ""), "bad")
        else:
            waiting = "" if self.queue.enabled else " F9 starts the queue."
            self.say(f"Added {count(len(items), 'item')} to the queue.{waiting}")

    def add(self, source, directory, folder=False, **details):
        preferences = self.config.preferences
        self.queue.jobs.append(Transfer(
            source, directory, folder, stream=folder and preferences.folder_mode == "Stream",
            compress=preferences.compression, verify=preferences.verify, streams=preferences.streams,
            large_file_bytes=preferences.large_file_mib * 1024 * 1024, **details,
        ))

    def set_running(self, running):
        self.queue.enabled = running
        if running:
            self.say("Queue started.", "good")
        elif self.queue.active:
            self.say("Queue stopped. The running copy finishes first. C cancels it.")
        else:
            self.say("Queue stopped.")

    def cancel(self):
        job = self.queue.active
        if not job:
            self.say("Nothing is being copied.")
        elif self.ui.confirm("Cancel copy", f"Cancel copying {self.describe_name(job)}?", "Cancel it"):
            # It may have ended while the question was open.
            if job is self.queue.active:
                self.queue.cancel()

    def job_finished(self, job):
        self.queue.jobs = [other for other in self.queue.jobs if other is not job]
        record = Record.of(job)
        self.history.add(record)
        name = self.describe_name(job)
        if record.succeeded:
            checked = " and verified" if job.state == "Verified" else ""
            self.say(f"Copied{checked} {name} in {format_time(record.seconds)}.", "good")
        elif job.state in ("Cancelled", "Interrupted"):
            self.say(f"{job.state}: {name}.")
        else:
            self.say(f"Could not copy {name}: {reason(record)}", "bad")
        if self.history.error:
            self.say(self.history.error, "bad")
        self.cache.invalidate(job.directory)
        self.cache.invalidate(job.target, recursive=True)
        self.refresh([side for side in (LOCAL, REMOTE) if self.panels[side].location == job.directory])

    def tick(self):
        self.tasks.poll()
        job = self.queue.next_job() if not self.queue.active and self.queue.enabled else None
        if job:
            # Retried copies can need a server that is not connected yet.
            for login in {job.source.host, job.directory.host} - {""}:
                if login not in self.queue.remote.ready and login not in self.queue.remote.errors:
                    CONNECTIONS.ports.setdefault(login, self.site_for(login).port)
                    self.check_bbcp(login)
        self.queue.tick()
        if not self.config.preferences.start_at_once and not self.queue.has_work:
            self.queue.enabled = False

    @staticmethod
    def describe_name(job):
        return f"{len(job.names)} files" if job.names else f"“{job.label}”"

    def again(self, record):
        job = record.transfer()
        # Leave out files that arrived before the rest failed.
        there = next((panel.everything for panel in self.panels if panel.location == job.directory), ())
        there = {(entry.name, entry.size) for entry in there}
        left = [(name, size) for name, size in zip(job.names, job.sizes) if (name, size) not in there]
        if job.names and left:
            job.names, job.sizes = zip(*left)
            job.size = sum(job.sizes)
        self.queue.jobs.append(job)
        for login in {Location.parse(record.source).host, Location.parse(record.directory).host} - {""}:
            # An earlier failure may have been fixed.
            self.queue.remote.errors.pop(login, None)
        self.tab = QUEUE

    # File actions

    def file_action(self, work, message):
        """Change files in the focused pane, in the background on a server."""
        side = self.focus
        panel = self.panels[side]
        location = panel.location

        def finish(preferred=None):
            self.cache.invalidate(location)
            if panel.location == location:
                self.load(side, location, preferred, refresh=True)

        def done(preferred):
            finish(preferred)
            self.say(message, "good")

        def failed(error):
            finish()
            self.fail(error)

        if location.host:
            panel.busy = "Working"
            self.tasks.start(work, done, failed)
            return
        try:
            result = work()
        except ERRORS as error:
            failed(error)
        else:
            done(result)

    def view(self):
        panel = self.panels[self.focus]
        entry, location = panel.selected, panel.location
        if not entry or entry.kind != "f":
            self.say("Select a file to view.", "bad")
            return
        if not location.host:
            self.ui.show_text(entry.name, location.preview(entry.name))
            return
        text = ["Loading…"]

        def failed(error):
            text[0] = str(error)

        self.tasks.start(lambda: location.preview(entry.name), lambda found: text.__setitem__(0, found), failed)
        # Read it again for every frame until it has arrived.
        while text[0] == "Loading…":
            self.ui.mouse.clear()
            self.background()
            y, x, _, width = self.ui.popup(5, 40, entry.name)
            self.ui.draw(y + 1, x, "Loading…  Esc cancels", "popup", width)
            self.ui.window.refresh()
            if self.ui.read_key() == ESC:
                return
        self.ui.show_text(entry.name, text[0])

    def rename(self):
        panel = self.panels[self.focus]
        entry = panel.selected
        if not entry or entry.name == "..":
            self.say("Select something to rename.", "bad")
            return
        location = panel.location
        name = self.ui.ask("Rename", "New name", entry.name, "Rename")
        if name and name != entry.name:
            self.file_action(lambda: location.rename(entry.name, name) or name, f"Renamed to “{name}”.")

    def make_folder(self):
        location = self.panels[self.focus].location
        where = location.host or "this computer"
        name = self.ui.ask("New folder", fit_path(f"Name, on {where} in {location.path}", 66), "", "Create")
        if name:
            self.file_action(lambda: location.make_directory(name) or name, f"Created “{name}”.")

    def delete(self):
        panel = self.panels[self.focus]
        entries, location = panel.targets(), panel.location
        if not entries:
            self.say("Select something to delete.", "bad")
            return
        what = f"“{entries[0].name}”" if len(entries) == 1 else f"these {len(entries)} items"
        if any(entry.kind == "d" for entry in entries):
            what += " and everything inside"
        names = "" if len(entries) == 1 else "\n\n" + ", ".join(entry.name for entry in entries[:6]) + (
            f" and {len(entries) - 6} more" if len(entries) > 6 else "")
        where = location.host or "this computer"
        if not self.ui.confirm("Delete", f"Permanently delete {what} from {where}?{names}", "Delete"):
            return
        for entry in entries:
            self.cache.invalidate(location.child(entry.name), recursive=True)
        self.file_action(lambda: location.delete_entries([entry.name for entry in entries]),
                         f"Deleted {count(len(entries), 'item')}.")

    def options(self):
        index = 0
        while True:
            preferences = self.config.preferences
            items = []
            for name, _, label, shown, details in OPTIONS:
                value = getattr(preferences, name)
                items.append((f"{label:<14}{shown.get(value, value)}", details.get(value, "")))
            key, index = self.ui.choose(
                "Options", items, index, (("←→", "Change", curses.KEY_RIGHT),),
                (" ", curses.KEY_LEFT, curses.KEY_RIGHT, curses.KEY_F11), width=96,
            )
            if key in (ESC, curses.KEY_F11):
                return
            name, choices, *_ = OPTIONS[index]
            step = -1 if key == curses.KEY_LEFT else 1
            value = choices[(choices.index(getattr(preferences, name)) + step) % len(choices)]
            try:
                self.config.update(**{name: value})
            except ERRORS as error:
                self.fail(error)
                return
            if name == "theme":
                self.ui.set_theme(value)
            elif name == "remote_cache":
                self.cache.set_enabled(value)
            elif name == "start_at_once":
                self.queue.enabled = value

    # Drawing

    def background(self):
        self.tick()
        self.ui.window.erase()
        self.draw()

    def draw(self):
        ui = self.ui
        columns, rows = ui.size
        if ui.too_small:
            ui.draw(0, 0, "Please enlarge the window. F10 quits.")
            return
        bottom = max(6, min(rows // 3, 18)) if self.config.preferences.queue_visible else 0
        top = rows - 3 - bottom
        left = columns // 2
        self.draw_title(columns)
        self.draw_panel(LOCAL, 1, 0, top, left)
        self.draw_panel(REMOTE, 1, left, top, columns - left)
        if bottom:
            self.draw_transfers(1 + top, bottom, columns)
        self.draw_status(rows - 2, columns)
        names = [(str(number), name, key) for number, (name, key) in enumerate(FUNCTION_KEYS, 1)]
        names[8] = ("9", "Stop" if self.queue.enabled else "Start", curses.KEY_F9)
        if columns >= 100:
            names.append(("11", "Options", curses.KEY_F11))
        # Spread the keys over the line, as Midnight Commander does.
        width = columns // len(names)
        for at, (number, name, key) in enumerate(names):
            start = at * width
            end = columns if at == len(names) - 1 else start + width
            ui.draw(rows - 1, start, f"{number:>2}", "key")
            ui.draw(rows - 1, start + 2, name + " " * (end - start), "label", end - start - 2)
            ui.mouse.bind(rows - 1, start, end - start, key)

    def draw_title(self, columns):
        ui = self.ui
        ui.fill(0, 0, columns, "bar")
        ui.draw(0, 1, "bbcp", "bar strong")
        waiting = sum(job.state == "Pending" for job in self.queue.jobs)
        job = self.queue.active
        parts = []
        if job:
            parts.append("▶ Copying" if self.queue.enabled else "▶ Finishing the last copy")
            if job.fraction is not None:
                parts.append(f"{job.fraction:.0%}")
            if job.speed:
                parts.append(f"{format_size(job.speed)}/s")
        else:
            parts.append("Ready" if self.queue.enabled else "■ Queue stopped")
        if waiting:
            parts.append(f"{waiting} waiting")
        text = " · ".join(parts)
        ui.draw(0, columns - text_width(text) - 1, text, "bar strong" if job else "bar")
        if self.site:
            state = self.panels[REMOTE]
            mark = "○" if not state.location else "●"
            ui.draw(0, 8, fit(f"{mark} {self.site.name}", max(0, columns - text_width(text) - 12)), "bar")

    def draw_panel(self, side, y, x, height, width):
        ui, panel = self.ui, self.panels[side]
        active = self.focus == side
        border = "active" if active else "border"
        ui.frame(y, x, height, width, border)
        inner, room = width - 2, height - 3
        if side == LOCAL or panel.location and not panel.location.host:
            owner = "Local"
        else:
            owner = self.site.login if self.site else "Server"
        ui.draw(y, x + 2, f" {owner} ", border)
        if panel.location:
            place = fit_path(panel.location.path, width - text_width(owner) - 8)
            ui.draw(y, x + 4 + text_width(owner), f"{place} ", border)
        if not panel.location:
            self.draw_not_connected(y + 1, x + 1, height - 2, inner, active)
            return
        dates = inner >= 50
        size_at = x + 1 + inner - SIZE_WIDTH - 1 - (DATE_WIDTH + 1 if dates else 0)
        name_width = size_at - x - 3
        arrow = "▲" if panel.reverse == (panel.sort != "name") else "▼"
        for sort, label, at, label_width in (
            ("name", "Name", x + 3, name_width), ("size", "Size", size_at, SIZE_WIDTH),
            ("date", "Modified", size_at + SIZE_WIDTH + 1, DATE_WIDTH),
        ):
            if sort == "date" and not dates:
                continue
            if sort == panel.sort:
                label += f" {arrow}"
            ui.draw(y + 1, at, label if sort != "size" else f"{label:>{SIZE_WIDTH}}", "heading")
            ui.mouse.bind(y + 1, at, label_width, ("sort", side, sort))
        if active:
            self.page = max(1, room - 1)
        panel.offset = first_row(panel.index, panel.offset, room, len(panel.entries))
        for row, entry in enumerate(panel.entries[panel.offset:panel.offset + room], y + 2):
            at = panel.offset + row - y - 2
            marked = entry.name in panel.marked
            if at == panel.index and active:
                style = "marked selection" if marked else "selection"
            elif marked:
                style = "marked"
            elif at == panel.index and self.last_pane == side:
                style = "idle"
            else:
                style = {"d": "dir", "l": "link"}.get(entry.kind, "panel")
            ui.fill(row, x + 1, inner, style)
            sign = "*" if marked else {"d": "/", "l": "~" if entry.is_directory else "@", "f": " "}.get(entry.kind, "?")
            ui.draw(row, x + 1, f"{sign} {fit(entry.name, name_width)}", style)
            size = format_size(entry.size) if entry.kind == "f" else "" if entry.name == ".." else (
                "folder" if entry.is_directory else "link")
            ui.draw(row, size_at, f"{size:>{SIZE_WIDTH}}", style)
            if dates:
                ui.draw(row, size_at + SIZE_WIDTH + 1, format_date(entry.modified), style)
            ui.mouse.bind(row, x + 1, inner, ("file", side, at), ("open", side, at), ("mark", side, at))
        if not panel.entries:
            ui.draw(y + 3, x + 3, "Nothing matches the filter." if panel.query else "Empty folder", "dim", inner - 4)
        ui.scrollbar(y + 2, x + width - 1, room, panel.offset, len(panel.entries), border)
        ui.draw(y + height - 1, x + 2, f" {panel.summary} ", "marked" if panel.marked else border, width - 4)
        note = f"{self.spinner} {panel.busy}" if panel.busy else (
            f"Filter: {panel.query}" if panel.query else "cached" if panel.cached else "")
        if note:
            note = f" {fit_path(note, inner // 2)} "
            ui.draw(y + height - 1, x + width - 2 - text_width(note), note, "heading")

    @property
    def spinner(self):
        return SPINNER[int(time.monotonic() * 8) % len(SPINNER)]

    def draw_not_connected(self, y, x, height, width, active):
        ui, panel = self.ui, self.panels[REMOTE]
        if panel.busy:
            ui.draw(y + 1, x + 2, f"{self.spinner} {panel.busy}…", "heading", width - 4)
            return
        line = y + 1
        if panel.problem:
            for text in textwrap.wrap(f"Could not connect: {panel.problem}", width - 4)[:4]:
                ui.draw(line, x + 2, text, "bad")
                line += 1
            line += 1
        servers = self.config.preferences.servers
        if not servers:
            ui.draw(line, x + 2, "Press F2 to add a server.", "dim", width - 4)
            return
        ui.draw(line, x + 2, "Choose a site, or press F2 for the Site Manager.", "dim", width - 4)
        room = y + height - line - 2
        panel.index = clamp(panel.index, len(servers))
        panel.offset = first_row(panel.index, panel.offset, room, len(servers))
        for row, server in enumerate(servers[panel.offset:panel.offset + room], line + 2):
            at = panel.offset + row - line - 2
            style = "selection" if active and at == panel.index else "panel"
            ui.fill(row, x, width, style)
            half = width * 2 // 5
            ui.draw(row, x + 2, fit(server.name, half - 2), style)
            ui.draw(row, x + 2 + half, fit(server.address, width - half - 3), style if style == "selection" else "dim")
            ui.mouse.bind(row, x, width, ("file", REMOTE, at), ("open", REMOTE, at))

    def lists(self, tab):
        if tab == QUEUE:
            return self.queue.jobs
        return [] if tab == LOG else self.history.view(tab == COMPLETED)

    def draw_transfers(self, y, height, columns):
        ui = self.ui
        active = self.focus == TRANSFERS
        border = "active" if active else "border"
        ui.frame(y, 0, height, columns, border)
        x = 2
        for tab, name in enumerate(TABS):
            items = len(self.lists(tab))
            label = f" {name} {items} " if items else f" {name} "
            style = "selection" if tab == self.tab and active else "idle" if tab == self.tab else (
                "bad" if tab == FAILED and items else border)
            ui.draw(y, x, label, style)
            ui.mouse.bind(y, x, len(label), ("tab", tab))
            x += len(label) + 1
        room, inner = height - 3, columns - 4
        if active:
            self.page = max(1, room - 1)
        if self.tab == LOG:
            self.draw_log(y + 1, height - 2, inner)
            return
        items = self.lists(self.tab)
        index = self.positions[self.tab] = clamp(self.positions[self.tab], len(items))
        offset = self.offsets[self.tab] = first_row(index, self.offsets[self.tab], room, len(items))
        # The last column needs a fixed width. The rest is for names.
        last = min(46, inner // 2) if self.tab != FAILED else inner * 2 // 5
        size_at = 2 + inner - last - SIZE_WIDTH - 1
        half = (size_at - 2) // 2
        headings = {QUEUE: "Progress", FAILED: "Reason", COMPLETED: f"{'Finished':<14}{'Time':<10}Speed"}
        ui.draw(y + 1, 2, "File", "heading")
        ui.draw(y + 1, 2 + half, "To", "heading")
        ui.draw(y + 1, size_at, f"{'Size':>{SIZE_WIDTH}}", "heading")
        ui.draw(y + 1, size_at + SIZE_WIDTH + 2, headings[self.tab], "heading", last - 2)
        for row, item in enumerate(items[offset:offset + room], y + 2):
            at = offset + row - y - 2
            style = "selection" if active and at == index else "panel"
            source = item.source if isinstance(item, Transfer) else Location.parse(item.source)
            directory = item.directory if isinstance(item, Transfer) else Location.parse(item.directory)
            way = "→" if directory.host and not source.host else "←" if source.host and not directory.host else "⇒"
            ui.fill(row, 1, columns - 2, style)
            ui.draw(row, 2, fit(item.label, half - 1), style)
            ui.draw(row, 2 + half, fit(f"{way} {fit_path(str(directory), half - 4)}", size_at - half - 3), style)
            size = format_size(item.size) if item.size is not None else (
                f"{item.files} files" if item.files else "folder")
            ui.draw(row, size_at, f"{size:>{SIZE_WIDTH}}", style)
            self.draw_result(row, size_at + SIZE_WIDTH + 2, last - 2, item, style)
            ui.mouse.bind(row, 1, columns - 2, ("job", at), ("job", at, "\n"))
        if not items:
            ui.draw(y + 2, 2, {
                QUEUE: "Nothing is waiting. F5 copies the marked files to the other pane.",
                FAILED: "Nothing has failed.", COMPLETED: "Nothing has been copied yet.",
            }[self.tab], "dim", inner)
        ui.scrollbar(y + 2, columns - 1, room, offset, len(items), border)

    def draw_result(self, y, x, width, item, style):
        ui = self.ui
        if isinstance(item, Record):
            if item.succeeded:
                speed = f"{format_size(item.size / item.seconds)}/s" if item.size and item.seconds else ""
                text = f"{format_date(item.ended):<14}{format_time(item.seconds):<10}{speed}"
                ui.draw(y, x, text, style, width)
            else:
                text = reason(item) if item.state not in ("Cancelled", "Interrupted") else item.state
                ui.draw(y, x, fit(text, width), style if style == "selection" else "bad")
            return
        if item is not self.queue.active:
            text = "Waiting" if self.queue.enabled else "Waiting for F9"
            if item.source.host in self.queue.remote.checking or item.directory.host in self.queue.remote.checking:
                text = "Waiting for the server"
            ui.draw(y, x, text + (f" · priority {item.priority}" if item.priority > 1 else ""), style, width)
            return
        speed = f"{format_size(item.speed)}/s" if item.speed else ""
        if item.fraction is None:
            detail = f"{item.state} {self.spinner}" if item.state != "Running" else f"Copying {self.spinner}"
            ui.draw(y, x, f"{detail}  {speed}", style, width)
            return
        bar = max(6, width - 32)
        done = round(bar * item.fraction)
        ui.draw(y, x, " " * done, "done")
        ui.draw(y, x + done, " " * (bar - done), "left")
        left = time_left(item)
        ui.draw(y, x + bar + 1, f"{item.fraction:>4.0%} {speed:>11}  {left}", style, width - bar - 1)

    def draw_log(self, y, height, width):
        lines = [(f"{moment}  {text}", style) for moment, text, style in self.messages]
        if self.queue.active:
            lines += [(f"          {line}", "dim") for line in self.queue.active.output.splitlines()[-height:]]
        for row, (text, style) in enumerate(lines[-height:]):
            self.ui.draw(y + row, 2, text, style, width)
            self.ui.mouse.bind(y + row, 1, width + 2, ("tab", LOG), ("job", 0, "\n"))

    def draw_status(self, y, columns):
        ui = self.ui
        ui.fill(y, 0, columns, "panel")
        if self.filtering:
            ui.draw(y, 1, "Filter", "heading")
            width = min(40, columns - 45)
            ui.field(y, 8, width, self.filtering, True)
            ui.buttons(y, 10 + width, (("Enter", "Keep", "\n"), ("Esc", "Clear", ESC)), "heading", "panel", gap=3)
            return
        if self.status:
            ui.draw(y, 1, fit(self.status, columns - 2), self.status_style)
            return
        if self.focus == TRANSFERS:
            hints = {
                QUEUE: (("Enter", "Details", "\n"), ("C", "Cancel", "c"), ("Del", "Remove", curses.KEY_DC),
                        ("1-4", "Priority", None), ("5", "Now", "5")),
                FAILED: (("Enter", "Details", "\n"), ("R", "Try again", "r"), ("Del", "Remove", curses.KEY_DC),
                         ("X", "Clear all", "x")),
                COMPLETED: (("Enter", "Details", "\n"), ("R", "Repeat", "r"), ("Del", "Remove", curses.KEY_DC),
                            ("X", "Clear all", "x")),
                LOG: (("Enter", "Full log", "\n"),),
            }[self.tab] + (("←→", "Tabs", curses.KEY_RIGHT),)
        else:
            hints = (("Ins", "Mark", curses.KEY_IC), ("+", "Pattern", "+"), ("/", "Filter", "/"), ("T", "Sort", "t"),
                     (".", "Hidden", "."), ("^R", "Refresh", "\x12"), ("B", "Bookmarks", "b"), ("O", "Options", "o"))
        ui.buttons(y, 1, hints, "heading", "dim", gap=3)

    # Keys

    def run(self):
        while True:
            self.ui.mouse.clear()
            self.background()
            self.ui.window.refresh()
            key = self.ui.read_key()
            if key is None:
                continue
            self.status = ""
            try:
                if self.handle(key) == "quit":
                    return
            except ERRORS as error:
                self.fail(error)

    def handle(self, key):
        if isinstance(key, tuple):
            return self.click(*key)
        if self.filtering and self.filter_key(key):
            return None
        if key == curses.KEY_RESIZE:
            return None
        if self.focus != TRANSFERS:
            key = DIGITS.get(key, key)
        if key in (curses.KEY_F10, "q"):
            return self.quit()
        if key in (curses.KEY_F1, "?"):
            self.ui.show_text("Help", HELP)
        elif key in (curses.KEY_F2, curses.KEY_F12, "s"):
            self.open_place(sites.SiteManager(self.ui, self.config, self.bookmark_here).run())
        elif key in ("b", "\x02"):
            self.open_place(sites.choose_bookmark(self.ui, self.config, self.bookmark_here))
        elif key in (curses.KEY_F11, "o"):
            self.options()
        elif key == curses.KEY_F9:
            self.set_running(not self.queue.enabled)
        elif key == "S":
            self.set_running(True)
        elif key == "P":
            self.set_running(False)
        elif key == "c":
            self.cancel()
        elif key == "\x12":
            self.refresh()
            if self.site and self.panels[REMOTE].location:
                self.check_bbcp(self.site.login, refresh=True)
        elif key == "\x04":
            self.disconnect()
        elif key == "\x0b":
            visible = not self.config.preferences.queue_visible
            self.config.update(queue_visible=visible)
            if not visible and self.focus == TRANSFERS:
                self.focus = self.last_pane
        elif key == "\x0c":
            self.config.update(queue_visible=True)
            self.tab, self.focus = LOG, TRANSFERS
        elif key in ("\t", curses.KEY_BTAB):
            panes = 3 if self.config.preferences.queue_visible else 2
            self.set_focus((self.focus + (1 if key == "\t" else -1)) % panes)
        elif self.focus == TRANSFERS:
            self.transfer_key(key)
        elif not self.panels[self.focus].location:
            self.site_key(key)
        else:
            self.file_key(key)
        return None

    def set_focus(self, focus):
        self.focus = focus
        if focus != TRANSFERS:
            self.last_pane = focus

    def click(self, action, *where):
        if action in ("file", "open", "mark"):
            side, index = where
            self.filtering = None
            self.set_focus(side)
            panel = self.panels[side]
            panel.index = index
            if action == "mark" and panel.location:
                panel.mark(advance=False)
            elif action == "open" and panel.location and panel.selected and not panel.selected.is_directory:
                self.copy()
            elif action == "open":
                return self.handle("\n")
        elif action == "sort":
            self.panels[where[0]].sort_by(where[1])
        elif action == "tab":
            self.tab = where[0]
            self.focus = TRANSFERS
        elif action == "job":
            self.focus = TRANSFERS
            self.positions[self.tab] = where[0]
            if len(where) > 1:
                return self.handle(where[1])
        return None

    def quit(self):
        waiting = sum(job.state == "Pending" for job in self.queue.jobs)
        if self.queue.active:
            question = "A copy is running. Cancel it and quit?"
        elif waiting:
            question = f"{count(waiting, 'copy').replace('copys', 'copies')} waiting in the queue. Discard and quit?"
        else:
            return "quit"
        return "quit" if self.ui.confirm("Quit", question, "Quit") else None

    def filter_key(self, key):
        """Handle a key while typing a filter. Returns whether it was used."""
        panel = self.panels[self.focus]
        if key == ESC:
            panel.filter_by("")
            self.filtering = None
        elif key in ENTER:
            self.filtering = None
            if panel.selected and panel.selected.is_directory:
                self.file_key(key)
        elif key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
            panel.index = navigate(key, panel.index, len(panel.entries), self.page)
        elif self.filtering.key(key):
            panel.filter_by(self.filtering.value)
        else:
            # Any other key ends typing, keeps the filter, and does its job.
            self.filtering = None
            return False
        return True

    def site_key(self, key):
        panel, servers = self.panels[REMOTE], self.config.preferences.servers
        if key in ENTER and servers and not panel.busy:
            self.open_place(servers[clamp(panel.index, len(servers))])
        elif key == ESC and panel.busy:
            panel.request += 1
            panel.busy, self.site = "", None
            self.say("Cancelled.")
        elif key in (curses.KEY_F4, "g"):
            self.ask_where()
        elif key in (curses.KEY_F3, curses.KEY_F5, curses.KEY_F6, curses.KEY_F7, curses.KEY_F8):
            self.say("Connect to a server first.", "bad")
        else:
            panel.index = navigate(key, panel.index, len(servers), self.page)

    def ask_where(self):
        location = self.panels[self.focus].location
        value = self.ui.ask("Go to", "A folder, or user@host:/folder", str(location or ""), "Go")
        if value and value.strip():
            self.go_to(self.focus, value.strip())

    def file_key(self, key):
        panel = self.panels[self.focus]
        entry = panel.selected
        if panel.leaving and key in (curses.KEY_F5, curses.KEY_F6, curses.KEY_F7, curses.KEY_F8, *DELETE):
            # The folder on the screen is about to be replaced by another.
            self.say(f"{panel.busy}… Try again in a moment.", "bad")
            return
        if key in ENTER or key == curses.KEY_RIGHT:
            if entry and entry.name == "..":
                self.load(self.focus, *panel.parent)
            elif entry and entry.is_directory:
                self.load(self.focus, panel.location.child(entry.name))
            elif entry and key in ENTER:
                self.say("F5 copies this file. F3 shows it.")
        elif key in BACKSPACE or key == curses.KEY_LEFT:
            if panel.location.path != "/":
                self.load(self.focus, *panel.parent)
        elif key in (" ", curses.KEY_IC, "\x14"):
            panel.mark()
        elif key in ("+", "-", "\\"):
            mark = key == "+"
            pattern = self.ui.ask("Mark" if mark else "Unmark", "Pattern, such as *.iso", "*", "OK")
            if pattern:
                self.say(f"{count(panel.mark_matching(pattern, mark), 'item')} matched.")
        elif key == "*":
            panel.invert_marks()
        elif key in ("/", "\x06"):
            self.filtering = LineEdit(panel.query)
        elif key == ESC:
            panel.filter_by("")
        elif key == "t":
            panel.next_sort()
            self.say(f"Sorted by {panel.sort}.")
        elif key in (".", "h", "H"):
            panel.hidden = not panel.hidden
            panel.arrange()
            self.config.update(**{"left_hidden" if self.focus == LOCAL else "right_hidden": panel.hidden})
        elif key == curses.KEY_F3:
            self.view()
        elif key in (curses.KEY_F4, "g"):
            self.ask_where()
        elif key == curses.KEY_F5:
            self.copy()
        elif key == curses.KEY_F6:
            self.rename()
        elif key == curses.KEY_F7:
            self.make_folder()
        elif key in (curses.KEY_F8, *DELETE):
            self.delete()
        else:
            panel.index = navigate(key, panel.index, len(panel.entries), self.page)

    def transfer_key(self, key):
        items = self.lists(self.tab)
        item = items[self.positions[self.tab]] if items else None
        if key == ESC:
            self.focus = self.last_pane
        elif key in (curses.KEY_LEFT, curses.KEY_RIGHT):
            self.tab = (self.tab + (1 if key == curses.KEY_RIGHT else -1)) % len(TABS)
        elif key in ENTER:
            if self.tab == LOG:
                self.ui.show_text("Log", self.full_log)
            elif item:
                # Only a running copy has output that is still growing.
                live = item is self.queue.active
                self.ui.show_text("Transfer", (lambda: self.describe(item)) if live else self.describe(item))
        elif key in (*DELETE, *BACKSPACE, curses.KEY_F8) and item:
            if self.tab != QUEUE:
                self.history.remove([item])
            elif item is self.queue.active:
                self.cancel()
            else:
                self.queue.remove(self.positions[QUEUE])
        elif key == "r" and item and self.tab in (FAILED, COMPLETED):
            if self.tab == FAILED:
                self.history.remove([item])
            self.again(item)
        elif key == "x" and items and self.tab in (FAILED, COMPLETED):
            name = TABS[self.tab].lower()
            if self.ui.confirm("Clear", f"Remove all {len(items)} {name} copies from the list?", "Clear"):
                self.history.remove(items)
        elif key in tuple("12345") and item and self.tab == QUEUE:
            if item.state != "Pending":
                self.say("This copy is already running.")
            else:
                self.queue.set_priority(item, int(key))
                self.say("Starting this copy now." if key == "5" else f"Priority {key}.")
        else:
            self.positions[self.tab] = navigate(key, self.positions[self.tab], len(items), self.page)

    def full_log(self):
        lines = [f"{moment}  {text}" for moment, text, _ in self.messages]
        if self.queue.active:
            lines += ["", self.queue.active.output]
        return "\n".join(lines)

    def describe(self, item):
        record = item if isinstance(item, Record) else Record.of(item)
        lines = [f"From      {record.source}", f"To        {record.directory}", f"Status    {record.state}"]
        if record.started:
            lines.append(f"Started   {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(record.started))}")
        if record.ended:
            lines.append(f"Took      {format_time(record.seconds)}")
        if record.size is not None:
            lines.append(f"Size      {format_size(record.size)}")
        if record.files:
            lines.append(f"Files     {record.files}")
        return "\n".join([*lines, "", record.output or "No output yet."])
