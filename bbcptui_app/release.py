"""Which version of bbcptui this is."""

import subprocess
from pathlib import Path

from . import system

ROOT = Path(__file__).resolve().parent.parent


def version():
    """Such as 2.8 or 2.8+1, from the names of the commits in a checkout, or
    from the VERSION file of an installed copy. "unknown" if neither tells."""
    script = ROOT / "packaging" / "version.sh"
    # In a checkout, VERSION can be left from an older build.
    if (ROOT / ".git").exists() and script.is_file() and not system.WINDOWS:
        try:
            result = subprocess.run(["sh", str(script)], capture_output=True, text=True, timeout=5)
            changed = subprocess.run(["git", "-C", str(ROOT), "status", "--porcelain"],
                                     capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            result = None
        if result and not result.returncode and result.stdout.strip():
            return result.stdout.strip() + (" with uncommitted changes" if changed else "")
    file = ROOT / "VERSION"
    if file.is_file():
        return file.read_text(encoding="utf-8").strip() or "unknown"
    return "unknown"
