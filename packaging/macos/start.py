"""Where the Mac app starts. PyInstaller packs everything that this needs."""

import os
import sys

if sys.argv[1:2] == ["--cli"] or os.path.basename(sys.argv[0]) == "bbcp-cli":
    # Copies like scp, also through a link called bbcp-cli.
    from bbcptui_app.cli import main

    main(sys.argv[2:] if sys.argv[1:2] == ["--cli"] else sys.argv[1:])
elif sys.argv[1:2] == ["--watcher"]:
    # The same program also watches folders in the background.
    from bbcptui_app.watch import main

    main(sys.argv[2:])
else:
    # Imported by name while running, so PyInstaller has to be told.
    import bbcptui_app.gui.qt  # noqa: F401
    from bbcptui_app import main

    sys.argv.insert(1, "--gui")
    main()
