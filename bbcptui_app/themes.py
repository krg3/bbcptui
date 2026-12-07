import curses

# The extended palettes use indexes from the xterm 256-color palette.
BLUE = ((7, 4), (0, 6), (3, 4), (0, 6), (7, 0))
DRACULA = ((255, 236), (236, 141), (228, 236), (236, 212), (255, 236))
SOLARIZED = ((109, 235), (235, 37), (136, 235), (235, 33), (109, 234))
PALETTES = {
    "Blue": (BLUE, BLUE),
    "Dracula": (DRACULA, ((7, 5), (0, 7), (3, 5), (0, 5), (7, 0))),
    "Solarized": (SOLARIZED, ((6, 0), (0, 6), (3, 0), (0, 2), (7, 0))),
}


def init_palette(theme):
    if not curses.has_colors() or curses.COLORS < 8 or curses.COLOR_PAIRS < 6:
        return {}
    colors = PALETTES[theme][0 if curses.COLORS >= 256 else 1]
    palette = {}
    styles = ("panel", "selection", "marked", "bar", "key")
    for index, (style, (foreground, background)) in enumerate(zip(styles, colors), 1):
        curses.init_pair(index, foreground, background)
        palette[style] = curses.color_pair(index)
    return palette
