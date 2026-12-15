"""Tests for everything that works without a terminal or a server.

Run with: python3 -m unittest discover tests
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bbcptui_app import remote
from bbcptui_app.history import History, Record
from bbcptui_app.panel import Panel, format_size
from bbcptui_app.preferences import Bookmark, Config, FieldError, Server
from bbcptui_app.transfers import DirectoryProgress, Entry, Location, Transfer
from bbcptui_app.ui import LineEdit, first_row, fit, fit_path

FORM = {"name": "", "host": "", "port": "", "user": "", "remote": "", "local": "", "comment": ""}


class Files(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)


class Settings(Files):
    def test_old_settings_are_read(self):
        path = self.folder / "bbcptui.conf"
        path.write_text("[preferences]\ntheme = Dracula\nlog_visible = true\n\n"
                        "[server 1]\nname = box\nendpoint = root@10.0.0.1:/data\n")
        config = Config(path)
        self.assertEqual(config.error, "")
        self.assertEqual(config.preferences.servers, (Server("box", "10.0.0.1", "root", remote="/data"),))

    def test_settings_survive_saving(self):
        path = self.folder / "bbcptui.conf"
        servers = (Server("a = b", "host", "me", 2222, "~/x y", "/local", "100% [mine]"), Server("other", "host2"))
        bookmarks = (Bookmark("pair", "/here", "me@host", "/there"), Bookmark("local", "/here"))
        Config(path).update(servers=servers, bookmarks=bookmarks, start_at_once=False)
        preferences = Config(path).preferences
        self.assertEqual((preferences.servers, preferences.bookmarks), (servers, bookmarks))
        self.assertFalse(preferences.start_at_once)

    def test_the_site_form(self):
        server = Server.from_form({**FORM, "host": "me@host", "port": "22"})
        self.assertEqual((server.name, server.login, server.address), ("host", "me@host", "me@host:22"))
        for field, value in (("host", ""), ("host", "a b"), ("host", "-oProxyCommand=x"), ("port", "x"), ("port", "0"),
                             ("user", "a;b"), ("remote", "data"), ("remote", "~a b"), ("local", "here")):
            with self.assertRaises(FieldError) as caught:
                Server.from_form({**FORM, "host": "host", field: value})
            self.assertEqual(caught.exception.field, field, value)


class Panes(unittest.TestCase):
    def setUp(self):
        self.panel = Panel(None)
        self.panel.show(Location("/x"), [
            Entry("b.iso", "f", 5, 30), Entry("A.txt", "f", 9, 10), Entry(".hidden", "f", 1, 1),
            Entry("folder", "d", 4096, 20), Entry("link", "l", 3, 5, True),
        ])

    def names(self):
        return [entry.name for entry in self.panel.entries]

    def test_order(self):
        self.assertEqual(self.names(), ["..", "folder", "link", "A.txt", "b.iso"])
        self.panel.sort_by("size")
        self.assertEqual(self.names()[-2:], ["A.txt", "b.iso"])
        self.panel.sort_by("size")
        self.assertEqual(self.names()[-2:], ["b.iso", "A.txt"])
        self.panel.sort_by("date")
        self.assertEqual(self.names()[-2:], ["b.iso", "A.txt"])

    def test_marks(self):
        self.assertEqual(self.panel.mark_matching("*.iso"), 1)
        self.panel.invert_marks()
        self.assertEqual(self.panel.marked, {"A.txt"})
        self.panel.filter_by("b.")
        # A marked file that is filtered out must not be copied or deleted.
        self.assertEqual([entry.name for entry in self.panel.targets()], ["b.iso"])

    def test_the_selection_stays_on_its_file(self):
        self.panel.index = self.names().index("b.iso")
        self.panel.show(Location("/x"), [Entry("0", "f"), Entry("1", "f"), Entry("b.iso", "f")])
        self.assertEqual(self.panel.selected.name, "b.iso")


class Transfers(Files):
    def test_several_files_are_one_transfer(self):
        (self.folder / "to").mkdir()
        for name in ("a b", "c"):
            (self.folder / name).write_text(name)
        job = Transfer(Location(str(self.folder)), Location(str(self.folder / "to")), False, names=("a b", "c"))
        job.write_large_file_list()
        self.addCleanup(job.remove_large_file_list)
        self.assertEqual(Path(job.list_path).read_text(), f"{self.folder}/a b\n{self.folder}/c\n")
        self.assertEqual(job.command("bbcp", None)[-3:], ["-I", job.list_path, f"{self.folder}/to/"])
        (self.folder / "to" / "c").write_text("old")
        with self.assertRaises(FileExistsError):
            job.check()

    def test_progress(self):
        progress = DirectoryProgress()
        for line in (b"bbcp: Copying 4 files and 0 links in 1 directory.",
                     b"bbcp: 261215 14:59:06  25% done; 10.0 MB/s, avg 2.0 MB/s compressed 1.0"):
            progress.count(line)
        self.assertEqual((progress.fraction, progress.speed), (0.25, 2 * 1024 * 1024))
        # Protocol 1 gives the percentage of one file, so files count instead.
        progress.count(b"bbcp: Creating /x/1")
        progress.count(b"File /x/1 created; 5 bytes at 1.0 MB/s")
        progress.count(b"File /x/2 created; 5 bytes at 1.0 MB/s")
        self.assertEqual(progress.fraction, 0.5)

    def test_history(self):
        path = self.folder / "state" / "history.jsonl"
        job = Transfer(Location("/a", "me@host"), Location("/b"), False, state="Done", size=5, names=("x", "y"), sizes=(2, 3))
        history = History(path)
        history.add(Record.of(job))
        history.add(Record.of(Transfer(Location("/c"), Location("/d"), True, state="Failed")))
        with path.open("a") as stream:
            stream.write("damaged\n")
        history = History(path)
        self.assertEqual([record.state for record in history.records], ["Failed", "Done"])
        again = history.view(True)[0].transfer()
        self.assertEqual((again.source, again.directory, again.names), (job.source, job.directory, job.names))
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)


class RemoteBuilds(Files):
    def test_the_build_matches_the_server(self):
        (self.folder / "linux-x86_64").touch()
        with mock.patch.object(remote, "REMOTE_BUILDS", self.folder), \
                mock.patch("platform.system", return_value="Darwin"), mock.patch("platform.machine", return_value="arm64"):
            finder = remote.RemoteBBCP("/local/bbcp")
            self.assertEqual(finder.build_for("Linux", "amd64"), self.folder / "linux-x86_64")
            # A Mac program must never be sent to a Linux server.
            for system in ("Linux", "FreeBSD"):
                with self.assertRaises(OSError):
                    finder.build_for(system, "arm64")
            with mock.patch("platform.system", return_value="Linux"):
                self.assertEqual(finder.build_for("Linux", "aarch64"), Path("/local/bbcp"))


class Text(unittest.TestCase):
    def test_fitting(self):
        self.assertEqual(fit("abcdef", 4), "abc…")
        self.assertEqual(fit("日本語", 5), "日本…")
        self.assertEqual(fit_path("/long/path/name", 6), "…/name")
        self.assertEqual(format_size(1536), "1.5 KiB")

    def test_editing(self):
        edit = LineEdit("/a/bc")
        for key in ("\x17", "d", "\x01", "x", "\x05", "\x7f"):
            edit.key(key)
        self.assertEqual(edit.value, "x/a/")

    def test_scrolling(self):
        self.assertEqual(first_row(index=9, offset=0, room=5, length=10), 5)
        self.assertEqual(first_row(index=6, offset=5, room=5, length=10), 5)
        self.assertEqual(first_row(index=0, offset=0, room=5, length=0), 0)


if __name__ == "__main__":
    unittest.main()
