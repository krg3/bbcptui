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
FOLDER = "M2 6.500A1.500 1.500 0 0 1 3.500 5H9l2 2.500h9.500A1.500 1.500 0 0 1 22 9v9.500a1.500 1.500 0 0 1-1.500 1.500h-17A1.500 1.500 0 0 1 2 18.500z"
STAR = "M12 3l2.700 5.800 6.300.800-4.600 4.400 1.200 6.300L12 17.200 6.400 20.300l1.200-6.300L3 9.600l6.300-.800z"
BIN = line("M4 6.500h16M9.500 6V4h5v2", RED) + solid("M5.500 8.500h13l-1 11.200a1.500 1.500 0 0 1-1.500 1.300H8a1.500 1.500 0 0 1-1.500-1.300z", RED)


def circle(x, y, radius, color):
    return shape("circle", cx=x, cy=y, r=radius, fill=color)


def badge(mark, color):
    """A small sign in the lower right corner."""
    return circle(17, 17, 6, color) + line(mark, "#ffffff", 2)


GAUGE = (solid("M2 15a10 10 0 0 1 20 0 10 10 0 0 1-1.300 5H3.300A10 10 0 0 1 2 15z", GRAY)
         + line("M5.500 15a6.500 6.500 0 0 1 3.200-5.600", "#8fe0a0", 2) + line("M18.500 15a6.500 6.500 0 0 0-2.400-5", "#ff9d94", 2)
         + line("M12 15.500l3.500-6", "#ffffff", 2) + circle(12, 15.5, 1.8, "#ffffff"))
PURPLE, ORANGE, BROWN, SLATE = "#8e5cc4", "#e07b39", "#a37a3b", "#2f3e4c"
PAGE = solid("M5 2h9l5 5v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z", "#e4eaef") + solid("M14 2l5 5h-5z", "#b4bec7")
LINES = "M7.500 10.500h8M7.500 13.500h8M7.500 16.500h8M7.500 19.500h5"


def page(*marks):
    """A sheet of paper with a sign of what is on it."""
    return PAGE + "".join(marks)


# One for each kind in bbcptui_app.panel.FILE_KINDS, as file_<kind>.
FILE_ICONS = {
    "text": page(line(LINES, GRAY, 1.4)),
    "document": page(line(LINES, BLUE, 1.6)),
    "pdf": page(line("M7.500 8.500h5M7.500 11.500h8", GRAY, 1.4), box(6, 14, 11, 6, RED, 1),
                line("M8.300 17h1.400M11 17h1.400M13.700 17h1.400", "#ffffff", 1.6)),
    "spreadsheet": page(box(6.5, 10, 10, 9.5, GREEN, 1) + line("M6.500 13.200h10M6.500 16.300h10M10 10v9.500M13.300 10v9.500",
                                                                  "#ffffff", 1)),
    "presentation": page(box(6.5, 10, 10, 6.5, ORANGE, 1) + line("M11.500 16.500v3M9.500 19.500h4", ORANGE, 1.4)),
    "image": page(box(6.5, 10, 10, 9.5, "#cfe6f7", 1) + solid("M6.500 19.500l3.500-5 2.500 3 1.800-2 2.200 4z", GREEN)
                  + circle(13.8, 12.6, 1.4, AMBER)),
    "audio": page(line("M10 18V11.500l5.500-1.500v6.500", PURPLE, 1.6) + circle(8.6, 18, 1.8, PURPLE)
                  + circle(14.1, 16.5, 1.8, PURPLE)),
    "video": page(box(6.5, 10.5, 10, 8.5, SLATE, 1) + solid("M10.300 12.500v4.500l3.900-2.250z", "#ffffff")),
    "archive": page(*(box(x, y, 1.6, 1.6, BROWN, .3) for x, y in ((10, 3), (11.6, 4.6), (10, 6.2), (11.6, 7.8), (10, 9.4))),
                    box(9.4, 11.5, 4.8, 6.5, BROWN, 1), box(10.6, 14, 2.4, 1.6, "#ffffff", .5)),
    "code": page(line("M9.500 11.500l-2.500 3 2.500 3M13.500 11.500l2.500 3-2.500 3", BLUE, 1.6)),
    "program": page(box(6.5, 10, 10, 9, SLATE, 1) + line("M8.500 12.700l2 1.700-2 1.700M12 16.500h3", "#ffffff", 1.3)),
}
PLUS = badge("M17 14v6M14 17h6", GREEN)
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
    "pause": box(6, 4.5, 4.2, 15, AMBER, 1) + box(13.8, 4.5, 4.2, 15, AMBER, 1),
    "cancel": line("M6 6l12 12M18 6L6 18", RED, 3.2),
    "disconnect": SERVER + shape("circle", cx=17, cy=17, r=6, fill="#ffffff") + line("M14.500 14.500l5 5M19.500 14.500l-5 5", RED, 2.4),
    "reconnect": SERVER + shape("circle", cx=17, cy=17, r=6, fill="#ffffff") + line("M14 17l2.200 2.300 4-4.500", GREEN, 2.4),
    "update_server": SERVER + shape("circle", cx=17, cy=17, r=6, fill="#ffffff") + line("M17 20.500v-7M14 16l3-3 3 3", BLUE, 2.4),
    "filter": solid("M3 4h18l-7 8.500V20l-4-2v-5.500z", AMBER),
    "compare": box(3, 4, 8, 16, BLUE) + box(13, 4, 8, 16, GREEN) + line("M5 9h4M5 13h4M15 9h4", "#ffffff", 1.6),
    "sync": line("M5 9h13M14.500 5L18.500 9l-4 4", BLUE, 2.2) + line("M19 16H6M9.500 12.500L5.500 16l4 4", GREEN, 2.2),
    "upload": line(UP, BLUE, 3),
    "download": line(DOWN, BLUE, 3),
    "enqueue_upload": line(UP, GREEN, 3),
    "enqueue_download": line(DOWN, GREEN, 3),
    "folder": solid(FOLDER, AMBER),
    "make_folder": solid(FOLDER, AMBER) + PLUS,
    "file": solid("M5 2h9l5 5v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z", "#cfd8df") + solid("M14 2l5 5h-5z", GRAY),
    "link": solid("M5 2h9l5 5v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z", "#cfd8df") + line("M8 17l6-6M9.500 11H14v4.500", BLUE, 2),
    "bookmark": solid(STAR, AMBER),
    "add_bookmark": solid(STAR, AMBER) + PLUS,
    "save_site": SERVER + PLUS,
    "open": solid("M5 2h9l5 5v14a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z", "#cfd8df") + solid("M14 2l5 5h-5z", GRAY)
            + line("M8 16l6-6M9.500 10H14v4.500", GREEN, 2.2),
    "view": shape("circle", cx=10, cy=10, r=6, fill=LIGHT, stroke=BLUE, stroke_width=2.4) + line("M14.800 14.800L20.500 20.500", BLUE, 3.2),
    "delete": BIN + line("M10 11.500v6.500M14 11.500v6.500", "#ffffff", 1.4),
    "remove": circle(12, 12, 9, RED) + line("M7.500 12h9", "#ffffff", 2.4),
    "rename": solid("M4 20l1.200-5L16 4.200a1.700 1.700 0 0 1 2.400 0l1.400 1.400a1.700 1.700 0 0 1 0 2.400L9 18.800z", AMBER)
              + solid("M4 20l1.200-5L9 18.800z", GRAY),
    "copy": box(4, 3, 12, 14, GRAY) + box(8, 7, 12, 14, BLUE) + line("M11 11.500h6M11 14.500h6M11 17.500h3.500", "#ffffff", 1.4),
    "permissions": line("M8 11V8a4 4 0 0 1 8 0v3", GRAY, 2.4) + box(5, 10.5, 14, 10.5, AMBER, 2) + circle(12, 15, 1.5, "#ffffff")
                   + line("M12 15.500v2", "#ffffff", 1.6),
    "settings": line("M4 7h16M4 12h16M4 17h16", GRAY, 2) + circle(9, 7, 2.6, BLUE) + circle(15.5, 12, 2.6, BLUE)
                + circle(7.5, 17, 2.6, BLUE),
    "watch": solid(FOLDER, AMBER) + solid("M8 16.500C10 13.500 12 12.500 15 12.500S20 13.500 22.500 16.500C20 19.500 18 20.500 15 20.500S10 19.500 8 16.500z", "#ffffff")
             + circle(15.2, 16.5, 2.6, BLUE),
    "keys": circle(7.5, 12, 4.8, AMBER) + circle(6.3, 12, 1.6, "#ffffff") + line("M12 12h9.500M18.500 12v4M21.500 12v3", AMBER, 2.6),
    "limit": GAUGE,
    "set_limit": GAUGE + badge("M14.500 17h5", BLUE),
    "quickconnect": window(box(5, 6, 14, 3, BLUE, .8)),
    "hidden": solid("M1.500 12C4 7.500 7.700 5.200 12 5.200S20 7.500 22.500 12C20 16.500 16.300 18.800 12 18.800S4 16.500 1.500 12z", GRAY)
              + circle(12, 12, 4.4, LIGHT) + circle(12, 12, 2.3, BLUE),
    "quit": line("M7 6.500a7.500 7.500 0 1 0 10 0M12 3v8", RED, 2.6),
    "info": circle(12, 12, 9.5, BLUE) + circle(12, 7.5, 1.4, "#ffffff") + line("M12 11.500v5.500", "#ffffff", 2.4),
    "priority": box(4, 14, 4, 6, GRAY, 1) + box(10, 9, 4, 11, AMBER, 1) + box(16, 4, 4, 16, GREEN, 1),
    "computer": box(3, 4, 18, 12, BLUE) + box(5, 6, 14, 8, LIGHT, .5) + box(8, 18, 8, 2, GRAY, 1),
}
ICONS.update({f"file_{kind}": picture for kind, picture in FILE_ICONS.items()})


def svg(name):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">{ICONS[name]}</svg>')


if __name__ == "__main__":
    print(svg(sys.argv[1]))
