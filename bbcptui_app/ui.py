"""Drawing, keys, and dialogs. Nothing here knows about files or transfers."""

import curses
import sys
import termios
import textwrap
import unicodedata
from contextlib import suppress

from .mouse import Mouse
from .panel import clamp  # noqa: F401 - for the modules that take it from here
from .themes import init_palette

ESC = "\x1b"
ENTER = ("\n", "\r", curses.KEY_ENTER)
UP = (curses.KEY_UP, "k")
DOWN = (curses.KEY_DOWN, "j")
BACKSPACE = (curses.KEY_BACKSPACE, "\b", "\x7f")
DELETE = (curses.KEY_DC,)
SMALLEST = (60, 16)


def char_width(char):
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("F", "W") else 1


def text_width(value):
    return sum(map(char_width, value))


def screen_text(value, width):
    """Cut text to a number of columns and replace what cannot be shown."""
    result = []
    for char in str(value):
        if not char.isprintable() and not unicodedata.combining(char):
            char = "?"
        size = char_width(char)
        if size > width:
            break
        width -= size
        result.append(char)
    return "".join(result)


def fit(value, width):
    """Cut text to a width with an ellipsis, and pad it."""
    text = screen_text(value, width)
    if len(text) < len(str(value)) and width > 1:
        text = screen_text(value, width - 1) + "…"
    return text + " " * (width - text_width(text))


def fit_path(value, width):
    """Cut a path at the front, because its end says the most."""
    value = screen_text(value, 10000)
    if text_width(value) <= width:
        return value
    while value and text_width(value) > width - 1:
        value = value[1:]
    return "…" + value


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


def first_row(index, offset, room, length):
    """Scroll as little as possible to keep the selected row in view."""
    offset = max(0, min(offset, length - room))
    return max(index - room + 1, min(offset, index), 0)


def disable_flow_control():
    # Ctrl+S would otherwise pause terminal output until Ctrl+Q. curses
    # restores the original terminal settings on exit.
    with suppress(termios.error, OSError, ValueError):
        fd = sys.stdin.fileno()
        attributes = termios.tcgetattr(fd)
        attributes[0] &= ~(termios.IXON | termios.IXOFF)
        termios.tcsetattr(fd, termios.TCSANOW, attributes)


class LineEdit:
    def __init__(self, value=""):
        self.value = value
        self.cursor = len(value)

    def key(self, key):
        """Apply a key. Returns whether it was one for editing."""
        before, after = self.value[:self.cursor], self.value[self.cursor:]
        if key in BACKSPACE:
            before = before[:-1]
        elif key in DELETE:
            after = after[1:]
        elif key == "\x15":
            before = after = ""
        elif key == "\x17":
            # Back to the start of the last part of a path or word.
            before = before.rstrip("/ ")
            before = before[:max(before.rfind("/"), before.rfind(" ")) + 1]
        elif key == curses.KEY_LEFT:
            self.cursor = max(0, self.cursor - 1)
            return True
        elif key == curses.KEY_RIGHT:
            self.cursor = min(len(self.value), self.cursor + 1)
            return True
        elif key in (curses.KEY_HOME, "\x01"):
            self.cursor = 0
            return True
        elif key in (curses.KEY_END, "\x05"):
            self.cursor = len(self.value)
            return True
        elif isinstance(key, str) and len(key) == 1 and key.isprintable():
            before += key
        else:
            return False
        self.value, self.cursor = before + after, len(before)
        return True

    def visible(self, width):
        """The part to show, and the column of the cursor in it."""
        start = 0
        while text_width(self.value[start:self.cursor]) >= width:
            start += 1
        return screen_text(self.value[start:], width), text_width(self.value[start:self.cursor])


class Screen:
    def __init__(self, window, theme, mouse_enabled=True):
        self.window = window
        self.mouse = Mouse()
        if mouse_enabled:
            self.mouse.enable()
        disable_flow_control()
        with suppress(AttributeError, curses.error):
            # The default of one second makes Esc feel broken.
            curses.set_escdelay(25)
        with suppress(curses.error):
            curses.curs_set(0)
        window.timeout(150)
        self.palette = {}
        self.set_theme(theme)
        # Draws what is behind a dialog, and keeps transfers going.
        self.background = lambda: None

    def set_theme(self, theme):
        self.palette = init_palette(theme)
        self.window.bkgd(" ", self.palette.get("panel", 0))

    @property
    def size(self):
        """Columns and rows."""
        rows, columns = self.window.getmaxyx()
        return columns, rows

    @property
    def too_small(self):
        columns, rows = self.size
        return columns < SMALLEST[0] or rows < SMALLEST[1]

    def draw(self, y, x, value, style="panel", width=None):
        columns, rows = self.size
        if not (0 <= y < rows and 0 <= x < columns):
            return
        # curses cannot write to the last cell of the screen.
        room = columns - x - (y == rows - 1)
        text = screen_text(value, room if width is None else min(width, room))
        if text:
            self.window.addstr(y, x, text, self.palette.get(style, 0))

    def fill(self, y, x, width, style):
        self.draw(y, x, " " * width, style)

    def frame(self, y, x, height, width, style="border", inside="panel"):
        self.draw(y, x, "┌" + "─" * (width - 2) + "┐", style)
        for row in range(y + 1, y + height - 1):
            self.draw(row, x, "│", style)
            self.fill(row, x + 1, width - 2, inside)
            self.draw(row, x + width - 1, "│", style)
        self.draw(y + height - 1, x, "└" + "─" * (width - 2) + "┘", style)

    def scrollbar(self, y, x, height, offset, length, style="border"):
        """Draw over the right border when there is more than fits."""
        if length <= height:
            return
        size = max(1, height * height // length)
        start = round(offset * (height - size) / (length - height))
        for row in range(size):
            self.draw(y + start + row, x, "┃", style)

    def buttons(self, y, x, buttons, key_style="key", label_style="label", limit=None, gap=1):
        """Draw `(key name, label, key)` hints that can be clicked."""
        limit = min(limit or self.size[0], self.size[0] - (y == self.size[1] - 1))
        for name, label, action in buttons:
            width = text_width(name) + text_width(label) + 1
            if x + width > limit:
                break
            self.draw(y, x, name, key_style)
            self.draw(y, x + text_width(name), f" {label}" if gap > 1 else f"{label} ", label_style)
            self.mouse.bind(y, x, width, action)
            x += width + gap - (gap == 1)
        return x

    def read_key(self):
        try:
            key = self.window.get_wch()
        except curses.error:
            return None
        return self.mouse.read() if key == curses.KEY_MOUSE else key

    def dialog(self, draw, handle):
        """Show something over the main screen until `handle` returns a value.

        `handle(key)` returns None to stay open, or a one-item tuple.
        """
        behind = self.background

        def both():
            behind()
            draw()

        while True:
            self.mouse.clear()
            behind()
            # Clicks behind the dialog must not do anything.
            self.mouse.clear()
            if self.too_small:
                self.draw(0, 0, "Enlarge the window, or press Esc.")
            else:
                draw()
            self.window.refresh()
            key = self.read_key()
            if key is None:
                continue
            # A question asked by this dialog appears on top of it.
            self.background = both
            try:
                result = handle(key)
            finally:
                self.background = behind
            if result is not None:
                return result[0]

    def popup(self, height, width, title):
        """Draw an empty dialog in the middle and return its inner corner."""
        columns, rows = self.size
        height, width = min(height, rows - 2), min(width, columns - 4)
        y, x = (rows - height) // 2, (columns - width) // 2
        self.frame(y, x, height, width, "popup border", "popup")
        self.draw(y, x + 2, f" {title} ", "popup heading", width - 4)
        return y + 1, x + 2, height - 2, width - 4

    def popup_buttons(self, y, x, buttons, width):
        self.buttons(y, x, buttons, "popup heading", "popup", x + width, gap=3)

    def field(self, y, x, width, edit, active):
        style = "field active" if active else "field"
        self.fill(y, x, width, style)
        text, cursor = edit.visible(width - 2) if active else (fit_path(edit.value, width - 2), 0)
        self.draw(y, x + 1, text, style)
        if active:
            under = text[len(screen_text(text, cursor)):][:1] or " "
            self.draw(y, x + 1 + cursor, under, "popup")

    def ask(self, title, label, value="", action="OK"):
        """Ask for one line of text. Returns None if cancelled."""
        edit = LineEdit(value)

        def draw():
            width = min(76, self.size[0] - 8)
            y, x, _, inner = self.popup(7, width, title)
            self.draw(y, x, label, "popup", inner)
            self.field(y + 1, x, inner, edit, True)
            self.popup_buttons(y + 4, x, (("Enter", action, "\n"), ("Esc", "Cancel", ESC)), inner)

        def handle(key):
            if key == ESC:
                return (None,)
            if key in ENTER:
                return (edit.value,)
            edit.key(key)
            return None

        return self.dialog(draw, handle)

    def confirm(self, title, message, action="Yes"):
        """Ask a yes or no question. Only an explicit yes counts."""
        def draw():
            width = min(66, self.size[0] - 8)
            lines = [part for line in message.splitlines() for part in (textwrap.wrap(line, width - 4) or [""])]
            y, x, height, inner = self.popup(len(lines) + 5, width, title)
            for row, line in enumerate(lines[:height - 2]):
                self.draw(y + row + (height > len(lines) + 2), x, line, "popup", inner)
            self.popup_buttons(y + height - 1, x, (("Y", action, "y"), ("N", "Cancel", "n")), inner)

        def handle(key):
            if key in ("y", "Y"):
                return (True,)
            return (False,) if key in ("n", "N", ESC, "q") or key in ENTER else None

        return self.dialog(draw, handle)

    def show_text(self, title, content):
        """Show text of any length. `content` can be a function for live text."""
        position = {"index": 0, "end": callable(content)}

        def lines(width):
            text = content() if callable(content) else content
            return [part for line in text.expandtabs(4).splitlines() or [""]
                    for part in (textwrap.wrap(line, width, subsequent_indent="  ", drop_whitespace=False) or [""])]

        def layout():
            columns, rows = self.size
            return lines(columns - 8), rows - 6

        def draw():
            columns, rows = self.size
            y, x, _, inner = self.popup(rows - 2, columns - 2, title)
            shown, room = layout()
            last = max(0, len(shown) - room)
            index = position["index"] = last if position["end"] else min(position["index"], last)
            for row, line in enumerate(shown[index:index + room]):
                self.draw(y + row, x, line, "popup heading" if line.isupper() else "popup", inner)
            self.scrollbar(y, x + inner + 1, room, index, len(shown), "popup heading")
            self.popup_buttons(y + room + 1, x, (
                ("Esc", "Close", ESC), ("↑↓", "Scroll", curses.KEY_DOWN), ("PgDn", "Next page", curses.KEY_NPAGE),
                ("End", "Go to the end", curses.KEY_END),
            ), inner)

        def handle(key):
            if key in (ESC, "q", curses.KEY_F10, curses.KEY_F3) or key in ENTER:
                return (None,)
            shown, room = layout()
            last = max(0, len(shown) - room)
            position["index"] = navigate(key, position["index"], last + 1, room)
            # Follow live text only while its end is in view.
            position["end"] = callable(content) and position["index"] == last
            return None

        return self.dialog(draw, handle)

    def choose(self, title, items, index=0, buttons=(), keys=(), empty="", width=78):
        """Pick from a list of `(text, detail)`. Returns `(key, index)`."""
        state = {"index": clamp(index, len(items)), "offset": 0}

        def draw():
            rows = self.size[1]
            y, x, height, inner = self.popup(min(max(len(items), 3) + 5, rows - 4), width, title)
            room = height - 2
            state["offset"] = first_row(state["index"], state["offset"], room, len(items))
            for row, (text, detail) in enumerate(items[state["offset"]:state["offset"] + room]):
                at = row + state["offset"]
                selected = at == state["index"]
                style = "popup selection" if selected else "popup"
                self.fill(y + row, x - 1, inner + 2, style)
                half = max(16, inner * 2 // 5) if detail else inner
                self.draw(y + row, x, fit(text, half - 1), style)
                self.draw(y + row, x + half, detail, style if selected else "popup dim", inner - half)
                self.mouse.bind(y + row, x - 1, inner + 2, ("choose", at), ("choose", at, "\n"))
            if not items:
                for row, line in enumerate(textwrap.wrap(empty, inner)):
                    self.draw(y + row, x, line, "popup dim")
            self.scrollbar(y, x + inner + 1, room, state["offset"], len(items), "popup heading")
            self.popup_buttons(y + height - 1, x, (*buttons, ("Esc", "Close", ESC)), inner)

        def handle(key):
            if isinstance(key, tuple):
                state["index"] = key[1]
                key = key[2] if len(key) > 2 else None
            if key == ESC:
                return ((ESC, state["index"]),)
            if key in ENTER or key in keys:
                return (("\n" if key in ENTER else key, state["index"]),)
            state["index"] = navigate(key, state["index"], len(items), max(1, self.size[1] - 11))
            return None

        return self.dialog(draw, handle)
