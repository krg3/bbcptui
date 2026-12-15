"""Icons as SVG text, so that both toolkits show the same ones.

Run as a program, this prints one for the application menu:
python3 -m bbcptui_app.gui.icons app
"""

import sys

BLUE, GREEN, RED, AMBER, GRAY, LIGHT = "#3b82c4", "#3fa34d", "#d64541", "#e0a030", "#7a8793", "#eef3f7"


def shape(tag, **attributes):
    return f"<{tag} " + " ".join(f'{name.replace("_", "-")}="{value}"' for name, value in attributes.items()) + "/>"


def line(path, color, width=2):
    return shape("path", d=path, fill="none", stroke=color, stroke_width=width, stroke_linecap="round",
                 stroke_linejoin="round")


def solid(path, color):
    return shape("path", d=path, fill=color)


def box(x, y, width, height, color, radius=1.5):
    return shape("rect", x=x, y=y, width=width, height=height, rx=radius, fill=color)


def window(*inner):
    """An outline of the main window with some of its parts filled in."""
    return "".join((shape("rect", x=2.5, y=3.5, width=19, height=17, rx=2, fill=LIGHT, stroke=GRAY, stroke_width=1.4),
                    *inner))


SERVER = box(4, 3, 16, 5, BLUE) + box(4, 9.5, 16, 5, BLUE) + box(4, 16, 16, 5, BLUE) + "".join(
    shape("circle", cx=7, cy=y, r=1.1, fill="#b9f0c0") for y in (5.5, 12, 18.5))
UP, DOWN = "M12 20V6M6 12l6-6 6 6", "M12 4v14M6 12l6 6 6-6"
ICONS = {
    "app": box(1, 1, 22, 22, "#1f3b57", 5) + line("M8 17V7M4.5 10.5L8 7l3.500 3.500", "#7fd18b", 2.2)
           + line("M16 7v10M12.500 13.500L16 17l3.500-3.500", "#6fb7ee", 2.2),
    "sites": SERVER,
    "log": window(box(5, 6, 14, 1.6, BLUE, .8), box(5, 9, 10, 1.6, GRAY, .8)),
    "queue": window(box(5, 14, 14, 1.6, BLUE, .8), box(5, 17, 10, 1.6, GREEN, .8)),
    "local_tree": window(box(5, 7, 5.5, 10, BLUE)),
    "remote_tree": window(box(13.5, 7, 5.5, 10, GREEN)),
    "refresh": line("M19 12a7 7 0 1 1-2.200-5.100", BLUE, 2.4) + solid("M20.500 3v6.500H14z", BLUE),
    "process": solid("M7 4.500v15l12-7.500z", GREEN),
    "cancel": line("M6 6l12 12M18 6L6 18", RED, 3.2),
    "disconnect": SERVER + shape("circle", cx=17, cy=17, r=6, fill="#ffffff") + line("M14.500 14.500l5 5M19.500 14.500l-5 5", RED, 2.4),
    "reconnect": SERVER + shape("circle", cx=17, cy=17, r=6, fill="#ffffff") + line("M14 17l2.200 2.300 4-4.500", GREEN, 2.4),
    "filter": solid("M3 4h18l-7 8.500V20l-4-2v-5.500z", AMBER),
    "compare": box(3, 4, 8, 16, BLUE) + box(13, 4, 8, 16, GREEN) + line("M5 9h4M5 13h4M15 9h4", "#ffffff", 1.6),
    "sync": line("M5 9h13M14.500 5L18.500 9l-4 4", BLUE, 2.2) + line("M19 16H6M9.500 12.500L5.500 16l4 4", GREEN, 2.2),
    "upload": line(UP, GREEN, 3),
    "download": line(DOWN, BLUE, 3),
    "folder": solid("M2 6.500A1.500 1.500 0 0 1 3.500 5H9l2 2.500h9.500A1.500 1.500 0 0 1 22 9v9.500a1.500 1.500 0 0 1-1.500 1.500h-17A1.500 1.500 0 0 1 2 18.500z", AMBER),
    "file": solid("M5 2h9l5 5v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z", "#cfd8df") + solid("M14 2l5 5h-5z", GRAY),
    "link": solid("M5 2h9l5 5v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z", "#cfd8df") + line("M8 17l6-6M9.500 11H14v4.500", BLUE, 2),
    "bookmark": solid("M12 3l2.700 5.800 6.300.800-4.600 4.400 1.200 6.300L12 17.200 6.400 20.300l1.200-6.300L3 9.600l6.300-.800z", AMBER),
    "computer": box(3, 4, 18, 12, BLUE) + box(5, 6, 14, 8, LIGHT, .5) + box(8, 18, 8, 2, GRAY, 1),
}


def svg(name):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">{ICONS[name]}</svg>')


if __name__ == "__main__":
    print(svg(sys.argv[1]))
