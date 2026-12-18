"""What the Qt and GTK windows have in common, which is all but the widgets.

The menus, columns, and texts are data that each window turns into widgets.
`Presenter` decides what every action does. It calls the window through the
methods listed in `Window`.
"""

import json
import os
import posixpath
import time
import unicodedata
from dataclasses import dataclass, replace

from .. import system
from ..core import (
    LOCAL, REMOTE, TEXT_OPTIONS, TRANSFER_OPTIONS, Core, format_speed, format_time, reason, time_left,
)
from ..history import Record
from ..panel import count, file_kind, file_type, format_date, format_size
from ..preferences import FieldError, Server
from ..tasks import ERRORS
from ..transfers import Location, Transfer
from ..watch.control import COLUMNS as WATCH_COLUMNS
from ..watch.control import NOTICE_FIELDS, WATCH_FIELDS, Control

__all__ = ["NOTICE_FIELDS", "WATCH_COLUMNS", "WATCH_FIELDS", "LOCAL", "REMOTE", "TEXT_OPTIONS", "TRANSFER_OPTIONS"]
TITLE = "bbcp"
TICK = 100
QUEUED, FAILED, SUCCEEDED = range(3)


@dataclass(frozen=True)
class Action:
    """A menu entry. All have an icon, because menus align those that do apart."""

    label: str
    shortcut: str = ""
    icon: str = ""
    toggle: bool = False


# Shortcuts are FileZilla's where it has one. Ctrl is Command on a Mac.
ACTIONS = {
    "sites": Action("Site Manager…", "Ctrl+S", "sites"),
    "save_site": Action("Add Current Connection to Site Manager…", icon="save_site"),
    "quit": Action("Quit", "Ctrl+Q", "quit"),
    "settings": Action("Settings…", icon="settings"),
    "refresh": Action("Refresh", "F5", "refresh"),
    "show_quickconnect": Action("Quickconnect Bar", icon="quickconnect", toggle=True),
    "show_log": Action("Message Log", icon="log", toggle=True),
    "show_local_tree": Action("Local Directory Tree", icon="local_tree", toggle=True),
    "show_remote_tree": Action("Remote Directory Tree", icon="remote_tree", toggle=True),
    "show_queue": Action("Transfer Queue", icon="queue", toggle=True),
    "filter": Action("Filename Filter…", "Ctrl+I", "filter", toggle=True),
    "compare": Action("Directory Comparison", "Ctrl+O", "compare", toggle=True),
    "sync": Action("Synchronized Browsing", "Ctrl+Y", "sync", toggle=True),
    "hidden": Action("Show Hidden Files", "Ctrl+H", "hidden", toggle=True),
    "process": Action("Process Queue", "Ctrl+P", "process", toggle=True),
    "pause": Action("Pause Transfers", icon="pause", toggle=True),
    "cancel": Action("Cancel Current Transfer", "Ctrl+.", "cancel"),
    "limit": Action("Limit Speed", "Ctrl+L", "limit", toggle=True),
    "set_limit": Action("Set Speed Limit…", icon="set_limit"),
    "watch": Action("Watched Folders…", icon="watch"),
    "transfer": Action("Transfer Selected Files", "Ctrl+T", "upload"),
    "enqueue": Action("Add Files to Queue", "Ctrl+Shift+T", "enqueue_upload"),
    "disconnect": Action("Disconnect", "Ctrl+D", "disconnect"),
    "reconnect": Action("Reconnect", "Ctrl+R", "reconnect"),
    "update_server": Action("Update bbcp on Server…", icon="update_server"),
    "ssh_keys": Action("SSH Keys…", icon="keys"),
    "add_bookmark": Action("Add Bookmark…", "Ctrl+B", "add_bookmark"),
    "manage_bookmarks": Action("Manage Bookmarks…", icon="bookmark"),
    "open": Action("Open", icon="open"),
    "view": Action("View", icon="view"),
    "copy_address": Action("Copy Address", icon="copy"),
    "make_folder": Action("Create Directory…", icon="make_folder"),
    "delete": Action("Delete", "Del", "delete"),
    "rename": Action("Rename…", "F2", "rename"),
    "permissions": Action("File Permissions…", icon="permissions"),
    "about": Action("About bbcp", icon="info"),
}
# None is a separator. The window adds the bookmarks to their menu.
MENUS = (
    ("File", ("sites", "save_site", None, "quit")),
    ("Edit", ("make_folder", "rename", "permissions", "delete", None, "copy_address", None, "settings")),
    ("View", ("refresh", None, "show_quickconnect", "show_log", "show_local_tree", "show_remote_tree", "show_queue",
              None, "filter", "compare", "sync", "hidden")),
    ("Transfer", ("transfer", "enqueue", None, "process", "pause", "cancel", None, "limit", "set_limit", None, "watch")),
    # Windows has no ssh-keygen that people would know, so the app makes keys there.
    ("Server", ("disconnect", "reconnect", None, "update_server", *((None, "ssh_keys") if system.WINDOWS else ()))),
    ("Bookmarks", ("add_bookmark", "manage_bookmarks")),
    ("Help", ("about",)),
)
TOOLBAR = ("sites", None, "show_log", "show_local_tree", "show_remote_tree", "show_queue", None,
           "refresh", "process", "pause", "cancel", "limit", "disconnect", "reconnect", None, "filter", "compare", "sync")
FILE_MENU = ("open", None, "transfer", "enqueue", "view", None, "make_folder", "refresh", None, "delete", "rename",
             "copy_address", "permissions")
PRIORITIES = {1: "Normal", 2: "High", 3: "Higher", 4: "Highest", 5: "Now"}
# Sort key, heading, width, and whether it is aligned to the right.
COLUMNS = (
    (("name", "Filename", 240, False), ("size", "Filesize", 90, True), ("type", "Filetype", 90, False),
     ("date", "Last modified", 120, False)),
    (("name", "Filename", 220, False), ("size", "Filesize", 90, True), ("type", "Filetype", 90, False),
     ("date", "Last modified", 120, False), ("permissions", "Permissions", 100, False),
     ("owner", "Owner/Group", 100, False)),
)
# Where the queue shows the progress.
STATUS = 4
QUEUE_COLUMNS = (
    (("Server/Local file", 300), ("Direction", 80), ("Remote file", 300), ("Size", 90), ("Status", 330),
     ("Priority", 70)),
    (("Server/Local file", 300), ("Direction", 80), ("Remote file", 300), ("Size", 90), ("Time", 120),
     ("Reason", 330)),
    (("Server/Local file", 300), ("Direction", 80), ("Remote file", 300), ("Size", 90), ("Time", 120),
     ("Duration", 80), ("Speed", 110)),
)
# Log styles as label, color on a light background, and color on a dark one.
LOG_STYLES = {
    "panel": ("Status:", "#202020", "#d8d8d8"), "good": ("Status:", "#1d7a2c", "#7ddb8a"),
    "bad": ("Error:", "#c0261f", "#ff8a80"), "command": ("Command:", "#1f4fa8", "#8ab4f8"),
}
# Background colors of the directory comparison, light and dark.
COMPARISON = {"lonely": ("#ffd6d6", "#5c2b2b"), "different": ("#fff3b8", "#57501f")}
SITE_FIELDS = (
    ("General", (("host", "Host:"), ("port", "Port:"), ("user", "User:"), ("key", "Private key:"),
                 ("comment", "Comments:"))),
    ("Advanced", (("local", "Default local directory:"), ("remote", "Default remote directory:"))),
)
# Fields with a button for choosing a file.
FILE_FIELDS = ("key",)
SITE_HINTS = {
    "host": "A hostname or IP address", "port": "22, or as in your SSH configuration",
    "user": "As in your SSH configuration", "remote": "Your home folder there", "local": "Leave it as it is",
    "comment": "", "key": "Optional. SSH chooses if this is blank",
}
ABOUT = """bbcp copies files over several connections at once.

Log in with SSH keys. A site can have its own private key, and other keys come from your SSH setup. Unlock keys that \
have a passphrase with ssh-add first. Passwords are not supported, and a server must be known to SSH already, so connect to a new one \
from a terminal first. File contents are encrypted if both sides have protocol 2. The message log warns if a copy is not.

The terminal version has the same sites, bookmarks, history, and settings. Start it with “bbcptui”."""
if system.WINDOWS:
    ABOUT = """bbcp copies files over several connections at once.

Log in with an SSH key. If you have none, choose Server > SSH Keys… to create one, and to put it on a server with your \
password for it. A site can have a private key of its own. Otherwise the keys in .ssh in your user folder are used, and \
those of an SSH agent. If a server is new, or its host key has changed, you see its fingerprint and decide. File \
contents are encrypted if both sides have protocol 2. The message log warns if a copy is not."""


class Window:
    """What `Presenter` needs from a window. Questions call back when answered."""

    def show_files(self, side): ...
    def show_location(self, side): ...
    def show_summary(self, side): ...
    def show_messages(self, messages): ...
    def show_queue(self, tab, rows): ...
    def show_status(self, text): ...
    def show_bookmarks(self): ...
    def update_actions(self): ...
    def selected(self, side): ...
    def selected_transfers(self): ...
    def ask(self, title, label, value, action, done): ...
    def confirm(self, title, text, action, done): ...
    def choose(self, title, text, choices, done): ...
    def show_text(self, title, text): ...
    def open_sites(self, draft): ...
    def open_settings(self): ...
    def open_watch(self, control): ...
    def set_clipboard(self, text): ...
    def open_file(self, path): ...
    def close_window(self): ...

    def later(self, work):
        """Call something outside of `tick`, because questions stop that."""
        work()


class ViewState:
    """Which parts are shown, sizes, and recent servers. Losing it does no harm."""

    defaults = {"show_quickconnect": True, "show_log": True, "show_local_tree": True, "show_remote_tree": True,
                "show_queue": True, "recent": []}

    def __init__(self, path):
        self.path = path
        self.values = dict(self.defaults)
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                self.values.update(saved)
        except (OSError, ValueError):
            pass

    def save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.values, indent=1), encoding="utf-8")
        except OSError:
            pass


@dataclass
class QueueRow:
    item: object
    cells: tuple
    fraction: float | None = None


class SiteDraft:
    """The sites and bookmarks while the Site Manager is open."""

    def __init__(self, preferences):
        self.sites = [server.form for server in preferences.servers]
        self.bookmarks = list(preferences.bookmarks)

    def login(self, site):
        host, user = site["host"].strip(), site["user"].strip()
        return f"{user}@{host}" if user else host

    def rows(self):
        """Pairs of a site or bookmark and the site that it belongs to."""
        rows, used = [], set()
        for site in self.sites:
            rows.append((site, None))
            login = self.login(site)
            if login not in used:
                rows += [(mark, site) for mark in self.bookmarks if mark.login == login]
            used.add(login)
        return rows + [(mark, None) for mark in self.bookmarks if mark.login not in used]

    @staticmethod
    def title(row):
        return (row["name"] or row["host"] or "New site") if isinstance(row, dict) else row.name

    def new(self, source=None):
        site = dict(source or Server("x", "x").form)
        site["name"] = f"{source['name']} copy" if source else "New site"
        if not source:
            site["host"] = ""
        self.sites.append(site)
        return site

    def remove(self, row):
        if isinstance(row, dict):
            self.sites = [site for site in self.sites if site is not row]
        else:
            self.bookmarks = [mark for mark in self.bookmarks if mark is not row]

    def rename(self, row, name):
        if isinstance(row, dict):
            row["name"] = name
            return row
        new = replace(row, name=name)
        self.bookmarks = [new if mark is row else mark for mark in self.bookmarks]
        return new

    def check(self):
        """Return the sites. An error has the faulty one as `site`."""
        servers = []
        for site in self.sites:
            try:
                server = Server.from_form(site)
                server.check_against(servers)
            except FieldError as error:
                error.site = site
                raise
            servers.append(server)
        return servers


class Presenter(Core):
    def __init__(self, window, queue, config, history, state):
        self.window = window
        self.state = state
        self.side = LOCAL
        self.last_site = None
        self.comparing = self.syncing = False
        self.shown = {}
        super().__init__(queue, config, history)
        # As in FileZilla, the queue runs when it is asked to, until it is empty.
        self.queue.enabled = False

    # Keeping the window up to date

    def changed(self, what, value):
        """Whether something differs from what the window shows."""
        if self.shown.get(what) == value:
            return False
        self.shown[what] = value
        return True

    def tick(self):
        super().tick()
        if not self.queue.has_work:
            self.queue.enabled = False
            # Otherwise the next copy would wait for no apparent reason.
            self.queue.resume()
        window = self.window
        compared = self.comparing and tuple(panel.revision for panel in self.panels)
        for side, panel in enumerate(self.panels):
            if self.changed(("files", side), (panel.revision, panel.location, compared)):
                window.show_files(side)
            if self.changed(("place", side), (panel.location, self.site)):
                window.show_location(side)
            if self.changed(("summary", side), self.summary(side)):
                window.show_summary(side)
        if self.said != self.shown.get("said", 0):
            new = self.said - self.shown.get("said", 0)
            self.shown["said"] = self.said
            window.show_messages(list(self.messages)[-new:])
        records = self.history.records
        for tab in (QUEUED, FAILED, SUCCEEDED):
            # The history is long and changes rarely.
            if tab != QUEUED and not self.changed(("history", tab), (len(records), id(records[0]) if records else 0)):
                continue
            rows = self.queue_rows(tab)
            if self.changed(("queue", tab), [(id(row.item), row.cells, row.fraction) for row in rows]):
                window.show_queue(tab, rows)
        if self.changed("status", self.queue_summary):
            window.show_status(self.queue_summary)
        if self.changed("bookmarks", (self.config.preferences.bookmarks, self.config.preferences.servers)):
            window.show_bookmarks()
        if self.changed("actions", tuple((self.enabled(name), self.checked(name)) for name in ACTIONS)):
            window.update_actions()

    def entered(self, side):
        self.side = side

    def summary(self, side):
        panel = self.panels[side]
        if panel.busy:
            return f"{panel.busy}…"
        if not panel.location:
            return f"Could not connect: {panel.problem}" if panel.problem else "Not connected."
        chosen = self.window.selected(side)
        entries = chosen or [entry for entry in panel.entries if entry.name != ".."]
        files = [entry for entry in entries if not entry.is_directory]
        folders = len(entries) - len(files)
        parts = ([count(len(files), "file")] if files or not folders else []) + (
            [f"{folders} director{'y' if folders == 1 else 'ies'}"] if folders else [])
        text = f"{'Selected ' if chosen else ''}{' and '.join(parts)}."
        if files:
            text += f" Total size: {format_size(sum(entry.size for entry in files))}"
        return text + (f"   Filter: {panel.query}" if panel.query else "")

    @property
    def queue_summary(self):
        job = self.queue.active
        waiting = sum(other.state == "Pending" for other in self.queue.jobs)
        if job:
            paused = self.queue.paused is not None
            parts = ["Paused" if paused else "Transferring" if self.queue.enabled else "Finishing the last transfer"]
            if job.fraction is not None:
                parts.append(f"{job.fraction:.0%}")
            if job.speed and not paused:
                parts.append(f"{format_size(job.speed)}/s")
            if self.speed_limit:
                parts.append(f"limit {format_speed(self.speed_limit)}")
            parts.append(f"Queue: {count(waiting + 1, 'transfer')}, {self.queue_size}")
            return "  ·  ".join(parts)
        parts = ["Paused"] if self.queue.paused is not None else []
        if self.speed_limit:
            parts.append(f"Speed limit {format_speed(self.speed_limit)}")
        parts.append(f"Queue: {count(waiting, 'transfer')}, {self.queue_size}" if waiting else "Queue: empty")
        return "  ·  ".join(parts)

    def file_cells(self, side, entry):
        size = format_size(entry.size) if entry.kind == "f" else ""
        if entry.name == "..":
            return ("..",) + ("",) * (len(COLUMNS[side]) - 1)
        cells = (entry.name, size, file_type(entry), format_date(entry.modified), entry.permissions, entry.owner)
        return cells[:len(COLUMNS[side])]

    @staticmethod
    def file_icon(entry):
        if entry.is_directory:
            return "folder"
        if entry.kind == "l":
            return "link"
        kind = file_kind(entry.name)
        return f"file_{kind}" if kind else "file"

    def comparison(self, side):
        """Which entries differ from the other side, for coloring them.

        Times say nothing, because copies get the time they were made.
        """
        if not self.comparing or not all(panel.location for panel in self.panels):
            return {}
        other = {entry.name: entry for entry in self.panels[1 - side].everything}
        result = {}
        for entry in self.panels[side].entries:
            match = other.get(entry.name)
            if entry.name == "..":
                continue
            if match is None or match.is_directory != entry.is_directory:
                result[entry.name] = "lonely"
            elif entry.kind == "f" and match.size != entry.size:
                result[entry.name] = "different"
        return result

    def queue_rows(self, tab):
        items = self.queue.jobs if tab == QUEUED else self.history.view(tab == SUCCEEDED)
        return [self.queue_row(tab, item) for item in items]

    def queue_row(self, tab, item):
        job = item if isinstance(item, Transfer) else item.transfer()
        source, target = job.source, job.target
        if job.names:
            source, target = (f"{place.path.rstrip('/')}/ ({len(job.names)} files)" for place in (source, target))
            hosts = job.source.host, job.target.host
        else:
            hosts = source.host, target.host
            source, target = source.path, target.path
        down = hosts[0] and not hosts[1]
        local, remote = (target, source) if down else (source, target)
        size = format_size(job.size) if job.size is not None else count(item.files, "file") if item.files else ""
        host = hosts[0] or hosts[1]
        cells = (local, "<<--" if down else "-->>", f"{host}:{remote}" if host else remote, size)
        if tab == FAILED:
            why = reason(item) if item.state not in ("Cancelled", "Interrupted") else item.state
            return QueueRow(item, (*cells, format_date(item.ended), why))
        if tab == SUCCEEDED:
            speed = f"{format_size(item.size / item.seconds)}/s" if item.size and item.seconds else ""
            return QueueRow(item, (*cells, format_date(item.ended), format_time(item.seconds), speed))
        status, fraction = "", None
        if item is self.queue.active:
            fraction = item.fraction
            left = time_left(item)
            elapsed = format_time(max(0, (item.ended or time.time()) - item.started))
            parts = [f"{fraction:.0%}" if fraction is not None else item.state, f"{format_size(item.speed)}/s" if item.speed else "",
                     f"{elapsed} elapsed", f"{left} left" if left else ""]
            if self.queue.paused is not None:
                parts = [parts[0], "Paused"]
            status = "  ".join(part for part in parts if part)
        elif {item.source.host, item.directory.host} & self.queue.remote.checking:
            status = "Waiting for the server"
        return QueueRow(item, (*cells, status, PRIORITIES[item.priority]), fraction)

    # The state of the actions

    @property
    def selection(self):
        return [entry for entry in self.window.selected(self.side) or [] if entry.name != ".."]

    def enabled(self, name):
        panel = self.panels[self.side]
        if name in ("transfer", "enqueue"):
            return bool(self.selection) and all(panel.location for panel in self.panels)
        if name in ("delete", "permissions", "copy_address"):
            return bool(self.selection)
        if name in ("rename", "view"):
            return len(self.selection) == 1 and (name == "rename" or self.selection[0].kind == "f")
        if name == "open":
            # Files here, with the application the desktop chooses for them.
            return self.side == LOCAL and bool(self.selection) and all(
                entry.kind == "f" or entry.kind == "l" and not entry.leads_to_directory for entry in self.selection)
        if name == "make_folder":
            return bool(panel.location)
        if name == "cancel":
            return self.queue.active is not None
        if name == "process":
            return self.queue.has_work
        if name == "pause":
            return self.queue.has_work or self.queue.paused is not None
        if name == "disconnect":
            return self.site is not None
        if name == "update_server":
            return self.site is not None and self.panels[REMOTE].location is not None and not (
                self.site.login in self.queue.remote.checking or self.queue.active)
        if name == "reconnect":
            return self.last_site is not None
        if name == "save_site":
            return self.site is not None and self.site not in self.config.preferences.servers
        return True

    def checked(self, name):
        if name.startswith("show_"):
            return bool(self.state.values[name])
        return {
            "filter": any(panel.query for panel in self.panels), "compare": self.comparing, "sync": self.syncing,
            "limit": bool(self.speed_limit), "hidden": self.panels[REMOTE].hidden and self.panels[LOCAL].hidden, "process": self.queue.enabled,
            "pause": self.queue.paused is not None,
        }.get(name, False)

    def run(self, name):
        """Do what a menu entry or button says. Problems go to the log."""
        try:
            if name.startswith("show_"):
                self.state.values[name] = not self.state.values[name]
                self.state.save()
            else:
                getattr(self, f"do_{name}")()
        except ERRORS as error:
            self.fail(error)

    # Folders

    def open(self, side, entry):
        """Follow a double-click or Enter."""
        panel = self.panels[side]
        if panel.leaving or not panel.location:
            return
        if not entry.is_directory:
            self.transfer(True, side, [entry])
            return
        self.visit(side, entry.name)

    def visit(self, side, name):
        """Open a folder by name, or `..`, and follow on the other side."""
        panel, other = self.panels[side], self.panels[1 - side]
        if name == ".." and panel.location.is_top:
            return
        self.browse(side, panel.location.child(name), panel.parent[1] if name == ".." else None)
        if self.syncing and other.location:
            if name == ".." or any(entry.name == name and entry.is_directory for entry in other.everything):
                self.browse(1 - side, other.location.child(name))
            else:
                self.syncing = False
                self.say(f"Synchronized browsing stopped, because the other side has no “{name}”.", "bad")

    def browse(self, side, location, preferred=None):
        try:
            self.load(side, location, preferred)
        except ERRORS as error:
            self.fail(error)

    def type_path(self, side, text):
        """Follow a path that was typed above a list."""
        try:
            if not text.strip():
                return
            if side == REMOTE and not self.panels[REMOTE].location:
                raise ValueError("Connect to a server first.")
            self.go_to(side, text.strip())
        except ERRORS as error:
            self.fail(error)

    # Connections

    def quickconnect(self, host, user, port):
        host = host.strip()
        for prefix in ("sftp://", "ssh://"):
            host = host.removeprefix(prefix)
        host, colon, typed_port = host.rstrip("/").partition(":")
        form = {**Server("x", "x").form, "name": "", "host": host, "user": user, "port": port or (typed_port if colon else "")}
        try:
            server = Server.from_form(form)
        except FieldError as error:
            self.fail(error)
            return
        saved = self.site_for(server.login)
        self.connect(saved if saved.port == server.port or not server.port else server)
        recent = {"host": server.host, "user": server.user, "port": str(server.port or "")}
        others = [other for other in self.state.values["recent"] if other != recent]
        self.state.values["recent"] = [recent, *others][:10]
        self.state.save()

    def connect(self, server, folder=None):
        self.last_site = server
        super().connect(server, folder)

    def do_disconnect(self):
        self.disconnect()

    def do_reconnect(self):
        self.connect(self.last_site)

    def do_update_server(self):
        self.window.confirm("Update bbcp on Server", self.update_question, "Update", self.guard(self.update_bbcp))

    def do_sites(self):
        self.window.open_sites(SiteDraft(self.config.preferences))

    def do_manage_bookmarks(self):
        self.do_sites()

    def do_save_site(self):
        location = self.panels[REMOTE].location
        site = replace(self.site, remote=location.path if location else "")
        draft = SiteDraft(self.config.preferences)
        draft.sites.append(site.form)
        self.window.open_sites(draft)

    def save_sites(self, draft):
        """Save the draft. Raises FieldError with the site that is at fault."""
        servers = draft.check()
        self.config.update(servers=tuple(servers), bookmarks=tuple(draft.bookmarks))
        return servers

    def do_add_bookmark(self):
        def save(name):
            if name.strip():
                self.save_bookmark(name)

        self.window.ask("New bookmark", "Name for the two open folders:", self.bookmark_name, "Save", self.guard(save))

    def guard(self, work):
        """Send problems of an answered question to the log."""
        def run(*arguments):
            try:
                work(*arguments)
            except ERRORS as error:
                self.fail(error)
        return run

    # Transfers

    def do_transfer(self):
        self.transfer(True)

    def do_enqueue(self):
        self.transfer(False)

    def transfer(self, start, side=None, entries=None):
        """Queue the selection, after asking about files that exist already."""
        side = self.side if side is None else side
        entries = entries if entries is not None else [
            entry for entry in self.window.selected(side) if entry.name != ".."]
        if not self.panels[1 - side].location:
            self.say("Connect to a server first.", "bad")
            return

        source, target = self.panels[side].location, self.panels[1 - side].location

        def add(overwrite):
            if self.copy(side, entries, overwrite) and start:
                self.queue.enabled = True

        existing = self.existing(side, entries)
        if not existing:
            add(False)
            return
        folders = self.both_folders(side, existing)
        if folders:
            def compared(differences):
                if (self.panels[side].location, self.panels[1 - side].location) != (source, target):
                    self.say("Nothing was copied, because another folder was opened during the comparison.", "bad")
                    return
                self.ask_to_complete(side, entries, existing, differences, start, add)

            self.compare_folders(source, target, folders, compared)
            return
        names = "\n".join(entry.name for entry in existing[:8]) + (
            f"\nand {len(existing) - 8} more" if len(existing) > 8 else "")
        self.window.choose(
            "Target already exists",
            f"The target folder already has {count(len(existing), 'item')} with the same name:\n\n{names}\n\n"
            "Overwriting replaces files. It merges folders and replaces the files that both have.",
            (("overwrite", "Overwrite"), ("skip", "Skip")),
            self.guard(lambda choice: add(choice == "overwrite")),
        )

    @staticmethod
    def describe_differences(differences):
        lines = [f"“{posixpath.basename(difference.target.path)}”: {difference.summary}." for difference in differences[:8]]
        return lines + ([f"and {len(differences) - 8} more"] if len(differences) > 8 else [])

    def ask_to_complete(self, side, entries, existing, differences, start, add):
        """Ask what to do with folders that the other side has, at least in part."""
        def answered(choice):
            if choice != "complete":
                add(choice == "overwrite")
                return
            fresh = [entry for entry in entries if entry not in existing]
            added = self.copy(side, fresh) if fresh else 0
            if self.complete(differences) + added and start:
                self.queue.enabled = True

        lines = self.describe_differences(differences)
        files = len(existing) - len(differences)
        if files:
            lines.append(f"{count(files, 'other item')} with the same name.")
        lacking = not all(difference.is_complete for difference in differences)
        text = "The target folder already has:\n\n" + "\n".join(lines) + "\n\n"
        if lacking:
            text += "“Copy Missing” adds what is missing and replaces files that are smaller there or unfinished. "
        self.window.choose(
            "Target already exists", text + "“Overwrite” copies everything again.",
            ((("complete", "Copy Missing"),) if lacking else ()) + (("overwrite", "Overwrite"), ("skip", "Skip")),
            self.guard(answered),
        )

    def drop(self, side, paths):
        """Copy files that were dropped on a pane from another program."""
        target = self.panels[side].location
        if not target:
            self.say("Connect to a server first.", "bad")
            return
        by_folder = {}
        for path in paths:
            path = os.path.abspath(path)
            by_folder.setdefault(os.path.dirname(path), set()).add(os.path.basename(path))
        here = {entry.name: entry.kind for entry in self.panels[side].everything}

        def compared(differences):
            lacking = [difference for difference in differences if not difference.is_complete]
            if not lacking:
                self.complete(differences)
                return

            def add():
                self.queue.enabled = bool(self.complete(lacking)) or self.queue.enabled

            self.window.confirm(
                "Target already exists",
                "The target folder already has:\n\n" + "\n".join(self.describe_differences(lacking))
                + "\n\nCopy what is missing, and replace files that are smaller there or unfinished?",
                "Copy Missing", self.guard(add))

        for folder, names in by_folder.items():
            location = Location(folder)
            if location == target:
                continue
            entries = location.list_entries()
            folders = [entry for entry in entries if entry.name in names and entry.kind == here.get(entry.name) == "d"]
            if folders:
                self.compare_folders(location, target, folders, compared)
            for entry in entries:
                if entry.name not in names or entry.kind not in ("f", "d") or entry in folders:
                    continue
                if entry.name in here:
                    self.say(f"Not copied, because the other side already has it: “{entry.name}”", "bad")
                    continue
                self.add(location.child(entry.name), target, entry.kind == "d",
                         size=entry.size if entry.kind == "f" else None)
        self.queue.enabled = self.queue.has_work

    def do_process(self):
        self.set_running(not self.queue.enabled)

    def do_pause(self):
        if self.queue.paused is None:
            self.queue.pause()
            self.say("Transfers paused.")
        else:
            self.queue.resume()
            self.say("Transfers resumed.", "good")

    def do_cancel(self):
        self.queue.cancel()

    def retry(self, records):
        for record in records:
            if not record.succeeded:
                self.history.remove([record])
            self.again(record)

    def remove_transfers(self, items):
        self.history.remove([item for item in items if isinstance(item, Record)])
        for item in items:
            if item is self.queue.active:
                self.queue.cancel()
        self.queue.jobs = [job for job in self.queue.jobs if job is self.queue.active or not any(job is item for item in items)]

    def prioritize(self, items, priority):
        for item in items:
            if isinstance(item, Transfer) and item.state == "Pending":
                self.queue.set_priority(item, priority)

    # Files

    def do_refresh(self):
        self.refresh()
        if self.site and self.panels[REMOTE].location:
            self.check_bbcp(self.site.login, refresh=True)

    def do_view(self):
        entry, location = self.selection[0], self.panels[self.side].location
        self.say(f"Loading {entry.name}…")
        self.tasks.start(lambda: location.preview(entry.name),
                         lambda text: self.window.show_text(entry.name, text), self.fail)

    def do_open(self):
        location = self.panels[LOCAL].location
        for entry in self.selection:
            self.window.open_file(location.child(entry.name).path)

    def do_copy_address(self):
        location = self.panels[self.side].location
        self.window.set_clipboard("\n".join(str(location.child(entry.name)) for entry in self.selection))

    def do_make_folder(self):
        side = self.side

        def make(name):
            if name:
                self.make_folder(side, name)

        self.window.ask("Create directory", "Name of the new directory:", "", "Create", self.guard(make))

    def do_rename(self):
        side, entry = self.side, self.selection[0]

        def rename(name):
            if name and name != entry.name:
                self.rename(side, entry.name, name)

        self.window.ask("Rename", "New name:", entry.name, "Rename", self.guard(rename))

    def do_delete(self):
        side, entries = self.side, self.selection
        if entries:
            self.window.confirm("Delete", self.delete_question(side, entries), "Delete",
                                self.guard(lambda: self.delete(side, entries)))

    def do_permissions(self):
        side, entries = self.side, self.selection
        bits = entries[0].permissions[1:10]
        # The last letter of each group also shows special bits in lower case.
        value = "".join(str(sum(weight for letter, weight in zip(bits[at:at + 3], (4, 2, 1)) if letter in "rwxst"))
                        for at in (0, 3, 6)) if bits else "644"
        names = [entry.name for entry in entries]
        self.window.ask("Permissions", "Numeric value, such as 644 for files or 755 for folders:", value, "Change",
                        self.guard(lambda mode: self.set_permissions(side, names, mode.strip())))

    def do_filter(self):
        if any(panel.query for panel in self.panels):
            self.filter_by("")
            return
        self.window.ask("Filename filter", "Show only names that contain:", "", "Filter", self.filter_by)

    def filter_by(self, query):
        for panel in self.panels:
            panel.filter_by(query.strip())

    def do_hidden(self):
        hidden = not self.checked("hidden")
        for panel in self.panels:
            panel.hidden = hidden
            panel.arrange()
        self.config.update(left_hidden=hidden, right_hidden=hidden)

    def do_compare(self):
        self.comparing = not self.comparing

    def do_sync(self):
        if not all(panel.location for panel in self.panels):
            self.say("Synchronized browsing needs a connection.", "bad")
            return
        self.syncing = not self.syncing

    # The program

    def do_settings(self):
        self.window.open_settings()

    def do_ssh_keys(self):
        self.window.open_keys(self.config.preferences.servers)

    def do_watch(self):
        self.window.open_watch(Control(self.config.preferences.servers))

    def do_limit(self):
        self.apply_settings({"limit_speed": not self.speed_limit})

    def do_set_limit(self):
        _, label, hint, _, parse = next(option for option in TEXT_OPTIONS if option[0] == "speed_limit")
        now = f"{self.config.preferences.speed_limit / (1 << 20):g}M"
        self.window.ask(label, hint, now, "Set", self.guard(lambda text: self.apply_settings(parse(text))))

    def ask_host_key(self, problem, trust):
        label = "Replace Key" if problem.changed else "Trust Server"
        self.window.later(lambda: self.window.choose(
            "Host key has changed" if problem.changed else "Unknown host key", problem.question, (("yes", label),),
            lambda _: trust()))

    def settings_text(self, name):
        """The current text of a setting that is typed."""
        show = next(option[3] for option in TEXT_OPTIONS if option[0] == name)
        return show(self.config.preferences)

    def save_settings(self, choices, texts):
        """Save the settings dialog. Raises ValueError about wrong text."""
        changes = dict(choices)
        for name, *_, parse in TEXT_OPTIONS:
            if texts[name].strip() != self.settings_text(name):
                changes.update(parse(texts[name]))
        self.apply_settings(changes)

    def do_about(self):
        self.window.show_text("About bbcp", ABOUT)

    def do_quit(self):
        self.window.close_window()

    def closing_question(self):
        """What to ask before closing, or None."""
        if self.queue.active:
            return "A transfer is running. Cancel it and quit?"
        waiting = len(self.queue.jobs)
        return f"{count(waiting, 'transfer')} waiting in the queue. Discard and quit?" if waiting else None


def parents(path):
    """The folders from the root to a path, for opening a tree at it."""
    # Windows drives, such as C:/, are roots too.
    root = path[:3] if system.DRIVE_PATH.match(path) else "/"
    names = [name for name in path[len(root):].split("/") if name]
    return [root + "/".join(names[:at]) for at in range(len(names) + 1)]


class TypeAhead:
    """Finds names by their first letters while somebody types."""

    # Seconds after which the next letter starts a new search.
    pause = 1.0

    def __init__(self):
        self.typed, self.last = "", 0

    @property
    def typing(self):
        return bool(self.typed) and time.monotonic() - self.last < self.pause

    def find(self, letter, names, current):
        """The row to go to after a letter, or None. `current` can be -1."""
        fold = lambda text: unicodedata.normalize("NFC", text).casefold()
        self.typed = (self.typed if self.typing else "") + fold(letter)
        self.last = time.monotonic()
        # The same letter again goes to the next name that starts with it.
        again = len(set(self.typed)) == 1
        wanted = self.typed[0] if again else self.typed
        start = current + 1 if again else max(0, current)
        rows = [*range(start, len(names)), *range(min(start, len(names)))]
        return next((at for at in rows if fold(names[at]).startswith(wanted)), None)


def key_folder(path):
    """Where to start looking for a private key."""
    folder = os.path.dirname(os.path.expanduser(path))
    return next(name for name in (folder, os.path.expanduser("~/.ssh"), os.path.expanduser("~"), "/") if os.path.isdir(name))


def short_path(path):
    """Use ~ for the home folder, so that settings work on other computers."""
    home, path = system.local_path(os.path.expanduser("~")), system.local_path(path)
    return f"~{path[len(home):]}" if path.startswith(f"{home}/") else path
