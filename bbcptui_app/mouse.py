import curses
from dataclasses import dataclass
from time import monotonic

# A press and release that arrive together, as they can over a slow connection,
# are reported as one click.
LEFT = curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED
RIGHT = curses.BUTTON3_PRESSED | curses.BUTTON3_CLICKED
# Two clicks that arrive together.
TWICE = curses.BUTTON1_DOUBLE_CLICKED


@dataclass(frozen=True)
class Hit:
    row: int
    start: int
    stop: int
    left: object
    double: object
    right: object


class Mouse:
    def __init__(self):
        self.hits = []
        self.last_click = None

    def enable(self):
        # Handle double-clicks here so rapid clicks on different controls stay separate.
        curses.mouseinterval(0)
        curses.mousemask(LEFT | TWICE | RIGHT | curses.BUTTON1_RELEASED | curses.BUTTON3_RELEASED)

    def clear(self):
        self.hits.clear()

    def bind(self, row, start, width, left, double=None, right=None):
        if width > 0:
            self.hits.append(Hit(row, start, start + width, left, double, right))

    def read(self):
        try:
            _, x, y, _, buttons = curses.getmouse()
        except curses.error:
            return None
        if not buttons & (LEFT | TWICE | RIGHT):
            return None
        previous = self.last_click
        self.last_click = None
        for hit in reversed(self.hits):
            if y == hit.row and hit.start <= x < hit.stop:
                if buttons & RIGHT:
                    return hit.right
                if buttons & TWICE and hit.double is not None:
                    return hit.double
                if buttons & (LEFT | TWICE):
                    if hit.double is not None:
                        now = monotonic()
                        identity = (x, y, hit.left)
                        if previous and previous[0] == identity and now - previous[1] <= 0.35:
                            return hit.double
                        self.last_click = (identity, now)
                    return hit.left
        return None
