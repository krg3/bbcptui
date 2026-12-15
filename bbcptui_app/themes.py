import curses

# Each theme gives (foreground, background) as xterm 256-color indexes, then
# a version for terminals with 8 colors. A third value makes text bold.
BOLD = True
THEMES = {
    "Blue": (
        {
            "panel": (252, 18), "dir": (231, 18, BOLD), "link": (117, 18), "dim": (110, 18),
            "border": (67, 18), "active": (231, 18), "heading": (221, 18),
            "selection": (16, 44), "idle": (252, 24), "marked": (227, 18, BOLD), "marked selection": (227, 30, BOLD),
            "bar": (16, 44), "bar strong": (16, 44, BOLD), "key": (252, 16), "label": (16, 44),
            "popup": (16, 252), "popup border": (238, 252), "popup heading": (18, 252, BOLD),
            "popup selection": (231, 25), "popup dim": (240, 252), "field": (16, 231), "field active": (231, 25),
            "good": (120, 18), "bad": (210, 18, BOLD), "popup bad": (124, 252, BOLD),
            "done": (16, 78), "left": (252, 24),
        },
        {
            "panel": (7, 4), "dir": (7, 4, BOLD), "link": (6, 4), "dim": (6, 4),
            "border": (7, 4), "active": (7, 4), "heading": (3, 4, BOLD),
            "selection": (0, 6), "idle": (7, 4, BOLD), "marked": (3, 4, BOLD), "marked selection": (3, 6, BOLD),
            "bar": (0, 6), "bar strong": (0, 6), "key": (7, 0), "label": (0, 6),
            "popup": (0, 7), "popup border": (0, 7), "popup heading": (4, 7),
            "popup selection": (7, 4, BOLD), "popup dim": (0, 7), "field": (0, 6), "field active": (7, 4, BOLD),
            "good": (2, 4, BOLD), "bad": (1, 4, BOLD), "popup bad": (1, 7), "done": (0, 2), "left": (7, 0),
        },
    ),
    "Dracula": (
        {
            "panel": (253, 235), "dir": (141, 235, BOLD), "link": (117, 235), "dim": (103, 235),
            "border": (61, 235), "active": (212, 235), "heading": (228, 235),
            "selection": (232, 141), "idle": (253, 238), "marked": (228, 235, BOLD), "marked selection": (228, 61, BOLD),
            "bar": (253, 238), "bar strong": (212, 238, BOLD), "key": (212, 235), "label": (253, 238),
            "popup": (253, 237), "popup border": (141, 237), "popup heading": (212, 237, BOLD),
            "popup selection": (232, 212), "popup dim": (146, 237), "field": (253, 235), "field active": (231, 61),
            "good": (84, 235), "bad": (203, 235, BOLD), "popup bad": (210, 237, BOLD),
            "done": (232, 84), "left": (253, 238),
        },
        {
            "panel": (7, 0), "dir": (5, 0, BOLD), "link": (6, 0), "dim": (7, 0),
            "border": (4, 0, BOLD), "active": (5, 0), "heading": (3, 0),
            "selection": (0, 5), "idle": (7, 4), "marked": (3, 0, BOLD), "marked selection": (3, 5, BOLD),
            "bar": (7, 4), "bar strong": (7, 4, BOLD), "key": (5, 0, BOLD), "label": (7, 4),
            "popup": (7, 4), "popup border": (7, 4), "popup heading": (7, 4, BOLD),
            "popup selection": (0, 5), "popup dim": (7, 4), "field": (7, 0), "field active": (0, 6),
            "good": (2, 0), "bad": (1, 0, BOLD), "popup bad": (1, 4, BOLD), "done": (0, 2), "left": (7, 4),
        },
    ),
    "Solarized": (
        {
            "panel": (246, 234), "dir": (33, 234, BOLD), "link": (37, 234), "dim": (241, 234),
            "border": (240, 234), "active": (37, 234), "heading": (136, 234),
            "selection": (230, 33), "idle": (246, 235), "marked": (166, 234, BOLD), "marked selection": (230, 166, BOLD),
            "bar": (247, 235), "bar strong": (37, 235, BOLD), "key": (136, 234), "label": (247, 235),
            "popup": (247, 235), "popup border": (37, 235), "popup heading": (136, 235, BOLD),
            "popup selection": (230, 33), "popup dim": (243, 235), "field": (247, 234), "field active": (230, 33),
            "good": (64, 234), "bad": (160, 234, BOLD), "popup bad": (160, 235, BOLD),
            "done": (230, 64), "left": (246, 235),
        },
        {
            "panel": (7, 0), "dir": (4, 0, BOLD), "link": (6, 0), "dim": (7, 0),
            "border": (6, 0), "active": (6, 0), "heading": (3, 0),
            "selection": (7, 4, BOLD), "idle": (7, 0, BOLD), "marked": (3, 0, BOLD), "marked selection": (3, 4, BOLD),
            "bar": (0, 6), "bar strong": (0, 6), "key": (3, 0), "label": (0, 6),
            "popup": (0, 7), "popup border": (0, 7), "popup heading": (4, 7),
            "popup selection": (7, 4, BOLD), "popup dim": (0, 7), "field": (0, 6), "field active": (7, 4, BOLD),
            "good": (2, 0), "bad": (1, 0, BOLD), "popup bad": (1, 7), "done": (0, 2), "left": (7, 4),
        },
    ),
}
PLAIN = {
    "selection": curses.A_REVERSE, "marked selection": curses.A_REVERSE | curses.A_BOLD,
    "popup selection": curses.A_REVERSE, "field active": curses.A_REVERSE, "bar": curses.A_REVERSE,
    "bar strong": curses.A_REVERSE, "label": curses.A_REVERSE, "active": curses.A_BOLD, "marked": curses.A_BOLD,
    "bad": curses.A_BOLD, "popup bad": curses.A_BOLD, "dir": curses.A_BOLD, "done": curses.A_REVERSE,
    "field": curses.A_UNDERLINE, "popup heading": curses.A_BOLD,
}


def init_palette(theme):
    """Return the curses attribute for each style name."""
    if not curses.has_colors() or curses.COLORS < 8 or curses.COLOR_PAIRS < 32:
        return dict(PLAIN)
    palette = {}
    for index, (style, (foreground, background, *bold)) in enumerate(
        THEMES[theme][0 if curses.COLORS >= 256 else 1].items(), 1
    ):
        curses.init_pair(index, foreground, background)
        palette[style] = curses.color_pair(index) | (curses.A_BOLD if bold else 0)
    return palette
