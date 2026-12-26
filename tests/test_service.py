"""Tests for how the watcher is started in the background, without systemd."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bbcptui_app.watch import service  # noqa: E402

OLD_UNIT = """[Unit]
Description=Send new files of watched folders to servers with bbcp

[Service]
ExecStart="/usr/bin/python3" "{root}/bbcptui-watch" "run"
Environment=BBCPTUI_SERVICE=1
"""


@unittest.skipIf(sys.platform in ("win32", "darwin"), "systemd only")
class UpdateUnit(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "lib"
        self.root.mkdir()
        (self.root / "bbcp-watch").write_text("")
        self.unit = Path(folder.name) / "bbcptui-watch.service"
        for name, value in (("ROOT", self.root), ("UNIT", self.unit)):
            patch = mock.patch.object(service, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(service, "manager", return_value="")
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_unit_of_an_earlier_version_starts_bbcp_watch(self):
        self.unit.write_text(OLD_UNIT.format(root=self.root))
        self.assertTrue(service.update_unit())
        text = self.unit.read_text()
        self.assertIn(f'"{self.root}/bbcp-watch" "run"', text)
        self.assertNotIn("bbcptui-watch\"", text)
        self.assertIn("Environment=BBCPTUI_SERVICE=1", text)
        self.assertFalse(service.update_unit())

    def test_a_unit_of_another_installation_stays(self):
        self.unit.write_text(OLD_UNIT.format(root="/somewhere/else"))
        self.assertFalse(service.update_unit())
        self.assertIn("/somewhere/else/bbcptui-watch", self.unit.read_text())

    def test_no_unit_is_fine(self):
        self.assertFalse(service.update_unit())
        self.assertFalse(self.unit.exists())

    def test_the_command_is_bbcp_watch(self):
        with mock.patch.object(service, "has_watchdog", return_value=True):
            self.assertEqual(service.program()[1:], [str(self.root / "bbcp-watch"), "run"])


if __name__ == "__main__":
    unittest.main()
