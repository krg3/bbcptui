import curses
from dataclasses import dataclass
from time import monotonic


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
        curses.mousemask(
            curses.BUTTON1_PRESSED | curses.BUTTON1_RELEASED |
            curses.BUTTON3_PRESSED | curses.BUTTON3_RELEASED
        )

    def clear(self):
        self.hits.clear()

    def bind(self, row, start, width, left, double=None, right=None):
        if width > 0:
            self.hits.append(Hit(row, start, start + width, left, double, right))

    def read(self):
        _, x, y, _, buttons = curses.getmouse()
        if not buttons & (curses.BUTTON1_PRESSED | curses.BUTTON3_PRESSED):
            return None
        previous = self.last_click
        self.last_click = None
        for hit in reversed(self.hits):
            if y == hit.row and hit.start <= x < hit.stop:
                if buttons & curses.BUTTON3_PRESSED:
                    return hit.right
                if buttons & curses.BUTTON1_PRESSED:
                    if hit.double is not None:
                        now = monotonic()
                        identity = (x, y, hit.left)
                        if previous and previous[0] == identity and now - previous[1] <= 0.35:
                            return hit.double
                        self.last_click = (identity, now)
                    return hit.left
        return None
