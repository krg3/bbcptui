"""Chooses between the Qt and GTK versions of the window."""

import importlib
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
TOOLKITS = ("qt", "gtk")
QT_DESKTOPS = {"kde", "plasma", "lxqt", "deepin", "dde", "ukui", "trinity", "tde"}
GTK_DESKTOPS = {"gnome", "unity", "ubuntu", "pop", "cinnamon", "mate", "xfce", "xfce4", "budgie", "pantheon", "lxde",
                "cosmic", "phosh"}
INSTALL = """Neither Qt nor GTK is available for this Python. Install one of them:

  Debian, Ubuntu   sudo apt install python3-gi gir1.2-gtk-4.0
                   sudo apt install python3-pyside6.qtwidgets python3-pyside6.qtsvg
  Fedora           sudo dnf install python3-gobject gtk4
                   sudo dnf install python3-pyside6
  Arch             sudo pacman -S python-gobject gtk4
                   sudo pacman -S pyside6
  macOS, others    make gui-env"""


def preference(environment, platform):
    """The toolkits in the order that suits the desktop."""
    if platform != "linux" and not platform.startswith("freebsd"):
        return TOOLKITS
    # This can hold several names, such as ubuntu:GNOME.
    names = set(re.split(r"[:;_ -]", " ".join(
        environment.get(name, "") for name in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION")
    ).lower()))
    if names & QT_DESKTOPS or environment.get("KDE_FULL_SESSION"):
        return TOOLKITS
    if names & GTK_DESKTOPS:
        return TOOLKITS[::-1]
    # Plain window managers have no toolkit, but people configure one.
    return TOOLKITS if environment.get("QT_QPA_PLATFORMTHEME") else TOOLKITS[::-1]


def load(order):
    """Return the module of the first toolkit that is installed, and problems."""
    problems = []
    for name in order:
        try:
            return importlib.import_module(f".{name}", __name__), problems
        # A missing GTK is a ValueError from gi.require_version.
        except (ImportError, ValueError) as error:
            problems.append(f"{name}: {error}")
    return None, problems


def choose(wanted=None):
    """Find a toolkit, or stop with an explanation."""
    if sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        sys.exit("bbcptui: there is no graphical display here. Start it without --gui for the terminal version.")
    module, problems = load([wanted] if wanted else preference(os.environ, sys.platform))
    if module:
        return module
    private = ROOT / ".venv" / "bin" / "python"
    # `make gui-env` puts Qt there. Compare folders, because the program in
    # a virtual environment is only a link.
    if private.exists() and Path(sys.prefix).resolve() != (ROOT / ".venv").resolve():
        os.execv(private, [str(private), str(ROOT / "bbcptui"), *sys.argv[1:]])
    sys.exit(f"bbcptui: {INSTALL}\n\nDetails: {'; '.join(problems)}")
