"""The main window: local files, server files, and transfers."""

import curses
import textwrap
import time

from . import release, sites, watches
from .core import LOCAL, REMOTE, TEXT_OPTIONS, TRANSFER_OPTIONS, Core, format_speed, format_time, reason, time_left
from .help import HELP
from .history import Record
from .panel import count, format_date, format_size
from .preferences import THEMES
from .tasks import ERRORS
from .transfers import Location, Transfer
from .ui import BACKSPACE, DELETE, ENTER, ESC, LineEdit, Screen, clamp, first_row, fit, fit_path, navigate, text_width

TRANSFERS = 2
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
    ("start_at_once", (True, False), "New copies", {True: "Start at once", False: "Wait for F9"}, {}),
    *TRANSFER_OPTIONS,
    ("theme", THEMES, "Theme", {}, {}),
)
TYPED = {name: (hint, show, parse) for name, _, hint, show, parse in TEXT_OPTIONS}
OPTIONS += tuple((name, None, label, {}, {}) for name, label, *_ in TEXT_OPTIONS)


class App(Core):
    def __init__(self, window, left, right, queue, config, history, mouse_enabled=True):
        self.status, self.status_style = "", "panel"
        self.focus = self.last_pane = LOCAL
        self.tab = QUEUE
        self.positions = [0, 0, 0, 0]
        self.offsets = [0, 0, 0, 0]
        self.filtering = None
        self.page = 10
        # Title, text, label for yes, and what to do then. They are asked as
        # soon as no other dialog is open.
        self.questions = []
        super().__init__(queue, config, history)
        self.ui = Screen(window, config.preferences.theme, mouse_enabled)
        self.ui.background = self.background
        self.open_first(left, right)

    def say(self, text, style="panel"):
        super().say(text, style)
        if style == "command":
            # The log has it, and the line at the bottom is for results.
            return
        self.status, self.status_style = text, style

    def entered(self, side):
        self.focus = self.last_pane = side

    def ask_host_key(self, problem, trust):
        self.questions.append(("Host key", problem.question, "Replace it" if problem.changed else "Trust it", trust))

    def bookmark_here(self):
        """Ask for a name and save the open folders. Returns whether it was done."""
        name = self.ui.ask("New bookmark", "Name for the two open folders", self.bookmark_name, "Save")
        if not name or not name.strip():
            return False
        self.save_bookmark(name)
        return True

    def copy_marked(self):
        side, entries = self.focus, self.panels[self.focus].targets()
        panel, other = self.panels[side], self.panels[1 - side]
        if not other.location:
            self.say("Connect to a server first.", "bad")
            return
        panel.marked -= {entry.name for entry in entries}
        self.send(panel.location, other.location, entries, self.resolve, lambda added: added and self.show_queue())

    def resolve(self, difference, go_on):
        """Ask which files that the destination has in another size to overwrite."""
        self.questions.append(lambda: self.ask_overwrite(difference.conflicts) and go_on())

    def ask_overwrite(self, conflicts):
        """Let the user check the files to overwrite. False if cancelled."""
        index = 0
        while True:
            items = [(f"[{'x' if conflict.replace else ' '}] {conflict.path}",
                      f"{format_size(conflict.existing)} there, {format_size(conflict.size)} here, {conflict.note}")
                     for conflict in conflicts]
            key, index = self.ui.choose(
                f"Overwrite which of {count(len(conflicts), 'file')} in another size?", items, index,
                buttons=(("Space", "Overwrite or keep", " "), ("A", "Overwrite all", "a"), ("K", "Keep all", "k"),
                         ("Enter", "Copy", "\n")),
                keys=(" ", "a", "A", "k", "K"))
            if key == ESC:
                return False
            if key == " ":
                conflicts[index].replace = not conflicts[index].replace
                index = min(index + 1, len(conflicts) - 1)
                continue
            if key in ("a", "A", "k", "K"):
                for conflict in conflicts:
                    conflict.replace = key in ("a", "A")
            return True

    def show_queue(self):
        self.tab = QUEUE
        if not self.queue.enabled:
            self.status += " F9 starts the queue."

    def cancel(self):
        job = self.queue.active
        if not job:
            self.say("Nothing is being copied.")
        elif self.ui.confirm("Cancel copy", f"Cancel copying {self.describe_name(job)}?", "Cancel it"):
            # It may have ended while the question was open.
            if job is self.queue.active:
                self.queue.cancel()

    # File actions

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

    def ask_rename(self):
        entry = self.panels[self.focus].selected
        if not entry or entry.name == "..":
            self.say("Select something to rename.", "bad")
            return
        name = self.ui.ask("Rename", "New name", entry.name, "Rename")
        if name and name != entry.name:
            self.rename(self.focus, entry.name, name)

    def ask_folder(self):
        location = self.panels[self.focus].location
        where = location.host or "this computer"
        name = self.ui.ask("New folder", fit_path(f"Name, on {where} in {location.path}", 66), "", "Create")
        if name:
            self.make_folder(self.focus, name)

    def ask_delete(self):
        entries = self.panels[self.focus].targets()
        if not entries:
            self.say("Select something to delete.", "bad")
        elif self.ui.confirm("Delete", self.delete_question(self.focus, entries), "Delete"):
            self.delete(self.focus, entries)

    def options(self):
        index = 0
        while True:
            preferences = self.config.preferences
            items = []
            for name, _, label, shown, details in OPTIONS:
                if name in TYPED:
                    hint, show, _ = TYPED[name]
                    items.append((f"{label:<18}{show(preferences) or 'Not set'}", hint))
                    continue
                value = getattr(preferences, name)
                items.append((f"{label:<18}{shown.get(value, value)}", details.get(value, "")))
            key, index = self.ui.choose(
                "Options", items, index, (("←→", "Change", curses.KEY_RIGHT),),
                (" ", curses.KEY_LEFT, curses.KEY_RIGHT, curses.KEY_F11), width=104,
            )
            if key in (ESC, curses.KEY_F11):
                return
            name, choices, label, *_ = OPTIONS[index]
            if name in TYPED:
                hint, show, parse = TYPED[name]
                text = self.ui.ask(label, hint, show(preferences), "Save")
                try:
                    if text is not None:
                        self.apply_settings(parse(text))
                except ERRORS as error:
                    self.fail(error)
                    self.ui.show_text(label, str(error))
                continue
            step = -1 if key == curses.KEY_LEFT else 1
            value = choices[(choices.index(getattr(preferences, name)) + step) % len(choices)]
            try:
                self.apply_settings({name: value})
            except ERRORS as error:
                self.fail(error)
                return
            if name == "theme":
                self.ui.set_theme(value)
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
        if self.queue.jobs:
            parts.append(f"{self.queue_size} in total")
        if self.speed_limit:
            parts.append(f"limit {format_speed(self.speed_limit)}")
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
        lines = [(f"{moment}  {text}", "dim" if style == "command" else style) for moment, text, style in self.messages]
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
                     (".", "Hidden", "."), ("^R", "Refresh", "\x12"), ("B", "Bookmarks", "b"), ("W", "Watched folders", "w"),
                     ("O", "Options", "o"))
        ui.buttons(y, 1, hints, "heading", "dim", gap=3)

    # Keys

    def run(self):
        while True:
            self.ui.mouse.clear()
            self.background()
            self.ui.window.refresh()
            if self.questions:
                question = self.questions.pop(0)
                if callable(question):
                    question()
                    continue
                title, text, action, work = question
                if self.ui.confirm(title, text, action):
                    work()
                continue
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
            self.ui.show_text("Help", f"bbcptui {release.version()}\n\n{HELP}")
        elif key in (curses.KEY_F2, curses.KEY_F12, "s"):
            self.open_place(sites.SiteManager(self.ui, self.config, self.bookmark_here).run())
        elif key in ("b", "\x02"):
            self.open_place(sites.choose_bookmark(self.ui, self.config, self.bookmark_here))
        elif key in (curses.KEY_F11, "o"):
            self.options()
        elif key == "U":
            if not self.site or not self.panels[REMOTE].location:
                self.say("Connect to a server first.", "bad")
            elif self.queue.active or self.site.login in self.queue.remote.checking:
                self.say("Wait until nothing is being copied.", "bad")
            elif self.ui.confirm("Update bbcp on Server", self.update_question, "Update"):
                self.update_bbcp()
        elif key == "w":
            try:
                watches.show(self.ui, self.config.preferences.servers)
            except ERRORS as error:
                self.fail(error)
                self.ui.show_text("Watched folders", str(error))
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
                self.copy_marked()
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
            self.copy_marked()
        elif key == curses.KEY_F6:
            self.ask_rename()
        elif key == curses.KEY_F7:
            self.ask_folder()
        elif key in (curses.KEY_F8, *DELETE):
            self.ask_delete()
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
            self.tab = QUEUE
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

