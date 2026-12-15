"""Where the Mac app starts. PyInstaller packs everything that this needs."""

import sys

# Imported by name while running, so PyInstaller has to be told.
import bbcptui_app.gui.qt  # noqa: F401
from bbcptui_app import main

sys.argv.insert(1, "--gui")
main()
