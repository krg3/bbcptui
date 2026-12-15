"""The Site Manager and the bookmark list."""

import curses
from dataclasses import replace

from .preferences import Bookmark, FieldError, Server
from .tasks import ERRORS
from .ui import DELETE, ENTER, ESC, LineEdit, first_row, fit, fit_path, navigate

FIELDS = (
    ("name", "Name", "How the site appears in the list. Blank uses the host."),
    ("host", "Host", "A hostname or IP address, such as storage.example.com."),
    ("port", "Port", "Blank uses your SSH configuration, or 22."),
    ("user", "User", "Blank uses your SSH configuration, or your own name."),
    ("remote", "Remote folder", "Opens on the right. Blank opens your home folder there."),
    ("local", "Local folder", "Opens on the left. Blank leaves the left pane alone."),
    ("comment", "Comment", "Anything you like."),
)
BLANK = {name: "" for name, _, _ in FIELDS}
LIST, FORM = range(2)


class SiteManager:
    """Saved sites on the left with their bookmarks, and details on the right."""

    def __init__(self, ui, config, bookmark_here):
        self.ui = ui
        self.config = config
        self.bookmark_here = bookmark_here
        self.focus = LIST
        self.index = self.offset = 0
        self.field = 0
        # The position of the site being edited, or None for a new one.
        self.editing = None
        self.edits = {}
        self.message, self.message_style = "", "popup dim"

    @property
    def rows(self):
        """Each site followed by its bookmarks, then local bookmarks."""
        preferences = self.config.preferences
        rows, used = [], set()
        for server in preferences.servers:
            rows.append(server)
            # Bookmarks belong to the first site with their login.
            if server.login not in used:
                rows.extend(mark for mark in preferences.bookmarks if mark.login == server.login)
            used.add(server.login)
        rows.extend(mark for mark in preferences.bookmarks if mark.login not in used)
        return rows

    @property
    def selected(self):
        rows = self.rows
        return rows[min(self.index, len(rows) - 1)] if rows else None

    def run(self):
        """Return the site or bookmark to open, or None."""
        if not self.config.preferences.servers:
            self.edit(None, BLANK)
        return self.ui.dialog(self.draw, self.handle)

    def edit(self, position, values):
        self.focus, self.editing, self.field = FORM, position, 0 if position is not None else 1
        self.edits = {name: LineEdit(values[name]) for name in BLANK}
        self.message = ""

    def draw(self):
        columns, rows = self.ui.size
        y, x, height, width = self.ui.popup(min(24, rows - 2), min(104, columns - 4), "Site Manager")
        left = max(20, width * 2 // 5) - 2
        self.draw_list(y + 1, x, height - 3, left)
        for row in range(y, y + height - 1):
            self.ui.draw(row, x + left + 1, "│", "popup border")
        self.draw_details(y + 1, x + left + 3, height - 3, width - left - 3)
        if self.focus == FORM:
            buttons = (("Enter", "Save", "\n"), ("Tab", "Next", "\t"), ("^U", "Clear", "\x15"), ("Esc", "Cancel", ESC))
        else:
            buttons = (("Enter", "Connect", "\n"), ("N", "New", "n"), ("E", "Edit", "e"), ("C", "Copy", "c"),
                       ("Del", "Delete", curses.KEY_DC), ("B", "Bookmark", "b"), ("Esc", "Close", ESC))
        self.ui.popup_buttons(y + height - 1, x, buttons, width)

    def draw_list(self, y, x, height, width):
        rows = self.rows
        self.index = min(self.index, max(0, len(rows) - 1))
        self.offset = first_row(self.index, self.offset, height, len(rows))
        sites = False
        for line, row in enumerate(rows[self.offset:self.offset + height]):
            at = line + self.offset
            sites = isinstance(row, Server)
            style = "popup selection" if at == self.index and self.focus == LIST else "popup"
            if at == self.index and self.focus == FORM and self.editing is not None:
                style = "popup heading"
            self.ui.draw(y + line, x, fit(row.name if sites else f"  ★ {row.name}", width), style)
            self.ui.mouse.bind(y + line, x, width, ("site", at), ("site", at, "\n"))
        if not rows:
            self.ui.draw(y, x, "No saved sites yet", "popup dim", width)

    def draw_details(self, y, x, height, width):
        ui, row = self.ui, self.selected
        if self.focus == LIST and not isinstance(row, Server):
            if row:
                for line, (label, value) in enumerate((("Bookmark", row.name), ("Site", row.login or "Local only"),
                                                       ("Remote folder", row.remote), ("Local folder", row.local))):
                    ui.draw(y + line, x, f"{label:<15}", "popup dim")
                    ui.draw(y + line, x + 15, fit(value, width - 15), "popup")
            return
        values = self.edits if self.focus == FORM else {name: LineEdit(text) for name, text in row.form.items()}
        # Leave a blank line between fields if there is room.
        step = 2 if height >= len(FIELDS) * 2 + 2 else 1
        for at, (name, label, _) in enumerate(FIELDS):
            active = self.focus == FORM and at == self.field
            line = y + at * step
            ui.draw(line, x, f"{label:<15}", "popup heading" if active else "popup")
            ui.field(line, x + 15, width - 15, values[name], active)
            ui.mouse.bind(line, x, width, ("field", at))
        hint = FIELDS[self.field][2] if self.focus == FORM else ""
        ui.draw(y + height - 1, x, self.message or hint, self.message_style if self.message else "popup dim", width)

    def handle(self, key):
        if isinstance(key, tuple):
            kind, at, *rest = key
            if kind == "field":
                if self.focus == LIST and isinstance(self.selected, Server):
                    self.edit(self.position(), self.selected.form)
                self.field = at
                return None
            if self.focus == FORM:
                return None
            self.index = at
            if not rest:
                return None
            key = rest[0]
        try:
            return self.form_key(key) if self.focus == FORM else self.list_key(key)
        except FieldError as error:
            self.field = next(at for at, (name, _, _) in enumerate(FIELDS) if name == error.field)
            self.message, self.message_style = str(error), "popup bad"
        except ERRORS as error:
            self.message, self.message_style = str(error), "popup bad"
        return None

    def position(self):
        return next(at for at, server in enumerate(self.config.preferences.servers) if server is self.selected)

    def list_key(self, key):
        row = self.selected
        servers, bookmarks = self.config.preferences.servers, self.config.preferences.bookmarks
        self.message = ""
        if key in (ESC, "q", curses.KEY_F2, curses.KEY_F10):
            return (None,)
        if key in ENTER and row:
            return (row,)
        if key in ("n", "a", curses.KEY_F7):
            self.edit(None, BLANK)
        elif key == "b":
            self.bookmark_here()
        elif key in ("e", "\t", curses.KEY_RIGHT, curses.KEY_F4) and isinstance(row, Server):
            self.edit(self.position(), row.form)
        elif key == "e" and row:
            name = self.ui.ask("Rename bookmark", "Name", row.name, "Rename")
            if name:
                new = replace(row, name=name.strip())
                self.config.update(bookmarks=tuple(new if mark is row else mark for mark in bookmarks))
        elif key == "c" and isinstance(row, Server):
            self.edit(None, {**row.form, "name": f"{row.name} copy"})
            self.field = 0
        elif key in (*DELETE, curses.KEY_F8) and row:
            if self.ui.confirm("Delete", f"Delete “{row.name}” from the list?", "Delete"):
                if isinstance(row, Server):
                    self.config.update(servers=tuple(server for server in servers if server is not row))
                else:
                    self.config.update(bookmarks=tuple(mark for mark in bookmarks if mark is not row))
        else:
            self.index = navigate(key, self.index, len(self.rows), 10)
        return None

    def form_key(self, key):
        self.message = ""
        if key == ESC:
            self.focus = LIST
            return None if self.config.preferences.servers else (None,)
        if key in ENTER or key == curses.KEY_F2:
            self.save()
        elif key in ("\t", curses.KEY_DOWN):
            self.field = (self.field + 1) % len(FIELDS)
        elif key in (curses.KEY_BTAB, curses.KEY_UP):
            self.field = (self.field - 1) % len(FIELDS)
        else:
            self.edits[FIELDS[self.field][0]].key(key)
        return None

    def save(self):
        server = Server.from_form({name: edit.value for name, edit in self.edits.items()})
        servers = list(self.config.preferences.servers)
        for at, other in enumerate(servers):
            # Transfers and bookmarks identify a site by its login alone.
            if at != self.editing and other.login == server.login and other.port != server.port:
                raise FieldError("port", f"“{other.name}” has the same login with another port.")
        if self.editing is None:
            servers.append(server)
        else:
            servers[self.editing] = server
        self.config.update(servers=tuple(servers))
        self.focus = LIST
        self.index = next(at for at, row in enumerate(self.rows) if row is server)
        self.message, self.message_style = "Saved. Enter connects.", "popup heading"


def choose_bookmark(ui, config, bookmark_here):
    """Show all bookmarks and return the chosen one, or None."""
    index = 0
    while True:
        bookmarks = config.preferences.bookmarks
        items = []
        for mark in bookmarks:
            remote = [fit_path(f"{mark.login}:{mark.remote}", 25)] if mark.login else []
            items.append((mark.name, " ⇄ ".join([fit_path(mark.local, 24 if remote else 50), *remote])))
        key, index = ui.choose(
            "Bookmarks", items, index,
            (("Enter", "Open", "\n"), ("A", "Add current folders", "a"), ("E", "Rename", "e"),
             ("Del", "Delete", curses.KEY_DC)),
            ("a", "e", *DELETE, curses.KEY_F8), "Press A to save the two folders that are open now.", 92,
        )
        if key == ESC:
            return None
        if key == "a":
            if bookmark_here():
                index = len(config.preferences.bookmarks) - 1
            continue
        if not bookmarks:
            continue
        mark = bookmarks[index]
        if key == "\n":
            return mark
        if key == "e":
            name = ui.ask("Rename bookmark", "Name", mark.name, "Rename")
            if name and name.strip():
                new = Bookmark(name.strip(), mark.local, mark.login, mark.remote)
                config.update(bookmarks=(*bookmarks[:index], new, *bookmarks[index + 1:]))
        elif ui.confirm("Delete bookmark", f"Delete “{mark.name}”?", "Delete"):
            config.update(bookmarks=(*bookmarks[:index], *bookmarks[index + 1:]))
