"""Tests for bbcp-cli that need no server.

Run with: python3 -m unittest discover tests
"""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bbcptui_app import cli
from bbcptui_app.preferences import Preferences, Server


def options(**changes):
    values = dict(streams=64, verbose=False, compress=True, verify=True, no_overwrite=False, recursive=False,
                  preserve=False, limit=0, ipv4=False, path=None)
    return SimpleNamespace(**{**values, **changes})


class Operands(unittest.TestCase):
    def test_a_colon_before_any_slash_means_a_server(self):
        self.assertEqual(cli.parse_operand("me@box:/srv/a"), cli.Operand("/srv/a", "me@box"))
        self.assertEqual(cli.parse_operand("box:"), cli.Operand("", "box"))
        self.assertEqual(cli.parse_operand("box:logs/x"), cli.Operand("logs/x", "box"))
        for path in ("./a:b", "/tmp/a:b", "plain", ":odd"):
            self.assertEqual(cli.parse_operand(path), cli.Operand(path))

    def test_strange_hosts_and_line_breaks_are_refused(self):
        for text in ("[::1]:x", "a b:x", "a\nb"):
            with self.assertRaises(ValueError):
                cli.parse_operand(text)

    def test_sites_are_found_by_name_and_login(self):
        servers = (Server("prod", "prod.example.com", "deploy", 2222, key="~/.ssh/prod"),)
        self.assertEqual(cli.find_site("prod", servers), cli.Site("deploy@prod.example.com", 2222, "~/.ssh/prod"))
        self.assertEqual(cli.find_site("deploy@prod.example.com", servers).port, 2222)
        # With a user, a site name is taken as a host.
        self.assertEqual(cli.find_site("other@prod", servers), cli.Site("other@prod"))

    def test_paths_on_servers(self):
        for typed, sent in (("", "."), ("~", "."), ("~/", "."), ("~/a/b", "a/b"), ("/abs", "/abs"), ("rel", "rel")):
            self.assertEqual(cli.on_server(typed), sent)
        # bbcp would keep the folders of these at the target.
        self.assertTrue(cli.needs_expanding("a/b"))
        self.assertTrue(cli.needs_expanding("/logs/*.gz"))
        for path in ("file", "dir/", "/abs/file"):
            self.assertFalse(cli.needs_expanding(path))

    def test_paths_on_servers_are_expanded_by_the_shell(self):
        with tempfile.TemporaryDirectory() as home:
            home = os.path.realpath(home)
            for name in ("a.gz", "b.gz", "c.txt", "with space.gz"):
                Path(home, name).touch()
            result = subprocess.run(["sh", "-c", cli.EXPAND], input=b"*.gz\nsub/none\n/etc/hosts\n",
                                    capture_output=True, env={**os.environ, "HOME": home}, check=True)
        self.assertEqual(result.stdout.decode().splitlines(),
                         [f"{home}/a.gz", f"{home}/b.gz", f"{home}/with space.gz", f"{home}/sub/none", "/etc/hosts"])


class Command(unittest.TestCase):
    def test_upload(self):
        command = cli.build("bbcp", ["/here/a"], "me@box:dir/", ("", "me@box"), {"me@box": "~/.bbcp"}, options(), True)
        self.assertEqual(command[:5], ["bbcp", "-s", "64", "-w", "4m"])
        for flag in ("-f", "-v"):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index("-a") + 1], ".bbcp-restart")
        self.assertTrue(command[command.index("-T") + 1].endswith("%H ~/.bbcp"))
        self.assertNotIn("-z", command)
        self.assertEqual(command[-3:], ["--", "/here/a", "me@box:dir/"])

    def test_download_lets_the_server_listen(self):
        command = cli.build("bbcp", ["me@box:/a"], "/here", ("me@box", ""), {"me@box": "bbcp"}, options(), False)
        self.assertIn("-z", command)
        self.assertIn("-S", command)
        # Without a terminal there is nothing to show.
        self.assertNotIn("-P", command)

    def test_options(self):
        command = cli.build("bbcp", ["/a"], "/b", ("", ""), {}, options(
            compress=False, verify=False, no_overwrite=True, recursive=True, preserve=True, limit=1 << 20, ipv4=True,
            path="punch", streams=8), False)
        for flag in ("-r", "-p", "-4"):
            self.assertIn(flag, command)
        for flag in ("-c", "-E", "-f", "-a"):
            self.assertNotIn(flag, command)
        self.assertEqual(command[command.index("-x") + 1], "1048576")
        self.assertEqual(command[command.index("--path") + 1], "punch")
        self.assertEqual(command[command.index("-s") + 1], "8")

    def test_defaults_come_from_the_app(self):
        def fail(message):
            raise ValueError(message)

        preferences = Preferences(streams=16, compression=False, verify="Off", limit_speed=True, speed_limit=5 << 20)
        arguments = SimpleNamespace(compress=None, verify=None, streams=None, port=None, limit=None)
        cli.options_from(arguments, preferences, fail)
        self.assertEqual((arguments.compress, arguments.verify, arguments.streams, arguments.limit),
                         (False, False, 16, 5 << 20))
        arguments = SimpleNamespace(compress=True, verify=True, streams=4, port=None, limit="500K")
        cli.options_from(arguments, preferences, fail)
        self.assertEqual((arguments.compress, arguments.streams, arguments.limit), (True, 4, 500 << 10))
        for wrong in (dict(streams=65), dict(port=0), dict(limit="fast")):
            with self.assertRaises(ValueError):
                cli.options_from(SimpleNamespace(**{**vars(arguments), **wrong}), preferences, fail)


class Progress(unittest.TestCase):
    def test_lines(self):
        display = cli.Display("big.bin", 1000 << 20, io.StringIO(), True)
        display.say("Connecting…")
        self.assertIn("Connecting…", display.stream.getvalue())
        self.assertIsNone(display.read("bbcp: 261223 16:14:40  25% done; 99.0 MB/s, avg 100.0 MB/s"))
        with mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((80, 24))):
            text = display.text()
        self.assertTrue(text.startswith("big.bin"))
        self.assertIn(" 25%", text)
        self.assertIn("250.0 MiB", text)
        self.assertIn("100.0 MiB/s", text)
        # 750 MiB at 100 MiB/s.
        self.assertIn("00:07 ETA", text)
        self.assertLessEqual(len(text), 79)

    def test_what_is_shown_and_what_is_not(self):
        display = cli.Display("tree", None, io.StringIO(), False)
        for line in ("bbcp: Indexing files to be copied...", "bbcp: Copying 2 files and 0 links in 1 directory.",
                     "File /x/a created; 2 bytes at 1.0 MB/s", "bbcp: Connected directly",
                     "2 files copied at effectively 1.0 MB/s", ""):
            self.assertIsNone(display.read(line))
        self.assertEqual((display.files, display.done), (2, 1))
        self.assertEqual(display.read("bbcp: No such file or directory processing /x/b"),
                         "bbcp: No such file or directory processing /x/b")

    def test_long_names_are_shortened_from_the_left(self):
        display = cli.Display("x" * 200 + "end.bin", None, io.StringIO(), True)
        with mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((60, 24))):
            text = display.text(finished=True)
        self.assertTrue(text.startswith("…"))
        self.assertIn("end.bin", text)
        self.assertLessEqual(len(text), 59)

    def test_clock(self):
        self.assertEqual([cli.clock(seconds) for seconds in (5, 65, 3725)], ["00:05", "01:05", "1:02:05"])


class Logins(unittest.TestCase):
    def test_the_shared_folder_is_private(self):
        if sys.platform == "win32":
            self.skipTest("Windows has no shared logins")
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary) / f"bbcp-cli-{os.getuid()}"
            with mock.patch.object(cli, "Path", lambda first: Path(temporary) if first == "/tmp" else Path(first)):
                self.assertEqual(cli.shared_folder(), folder)
                self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
                folder.chmod(0o755)
                self.assertIsNone(cli.shared_folder())


class ServerChecks(unittest.TestCase):
    def test_the_check_is_kept_while_logins_stay_open(self):
        display = cli.Display("x", None, io.StringIO(), False)
        remote = mock.Mock()
        remote.local_version.return_value = "17.12.00.00.0.3-3.1"
        remote.executable.return_value = "~/.bbcp"
        with tempfile.TemporaryDirectory() as folder:
            shared = Path(folder)
            self.assertEqual(cli.find_executable(remote, "me@box", shared, display), "~/.bbcp")
            self.assertEqual(cli.find_executable(remote, "me@box", shared, display), "~/.bbcp")
            self.assertEqual(remote.check.call_count, 1)
            note = cli.check_note(shared, "me@box")
            self.assertEqual(note.stat().st_mode & 0o777, 0o600)
            # Another bbcp here, an old note, or a strange one: look again.
            remote.local_version.return_value = "17.12.00.00.0.3-3.2"
            cli.find_executable(remote, "me@box", shared, display)
            self.assertEqual(remote.check.call_count, 2)
            note.write_text('{"version": "17.12.00.00.0.3-3.2", "executable": "rm -rf ~", "time": 9e99}')
            cli.find_executable(remote, "me@box", shared, display)
            self.assertEqual(remote.check.call_count, 3)
            # Without a shared folder, nothing is kept.
            cli.find_executable(remote, "me@box", None, display)
            self.assertEqual(remote.check.call_count, 4)
