"""Tests for everything that works without a terminal or a server.

Run with: python3 -m unittest discover tests
"""

import os
import posixpath
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bbcptui_app import gui, remote
from bbcptui_app.gui.common import TypeAhead, find_name, ACTIONS, FILE_MENU, MENUS, TOOLBAR, Presenter, SiteDraft, ViewState, Window
from bbcptui_app.gui.icons import ICONS
from bbcptui_app.history import History, Record
from bbcptui_app.panel import Panel, format_size
from bbcptui_app.core import TEXT_OPTIONS, Core
from bbcptui_app.preferences import Bookmark, Config, FieldError, Server, parse_speed
from bbcptui_app.transfers import DirectoryProgress, Entry, Location, Transfer, TransferQueue
from bbcptui_app.watch import mail
from bbcptui_app.watch.settings import BLANK_WATCH, Notices, Watch, WatchConfig
from bbcptui_app.watch.store import ARRIVED, KNOWN, Store
from bbcptui_app.ui import LineEdit, first_row, fit, fit_path

FORM = {"name": "", "host": "", "port": "", "user": "", "remote": "", "local": "", "comment": "", "key": ""}


class Files(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)


class Watching(Files):
    def watch(self, **changes):
        return Watch.from_form({**BLANK_WATCH, "folder": str(self.folder), "login": "me@box", "remote": "/in", **changes})

    def test_settings_survive_saving(self):
        path = self.folder / "watch.conf"
        watch = self.watch(name="100% [mine]", move="yes", speed_limit="1.5M", ignore="*.bak, a b", wait="30")
        notices = Notices(True, "a@b.example", ("c@d.example", "e@f.example"), "smtp.example", 0, "TLS", "me", ' p"a%ss# ',
                          services=("ntfy://x", "json://y/%20"))
        WatchConfig(path).update([watch], notices)
        again = WatchConfig(path)
        self.assertEqual((again.watches, again.notices), ((watch,), notices))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((again.notices.actual_port, watch.speed_limit, watch.name), (465, 3 << 19, "100% [mine]"))

    def test_wrong_settings(self):
        for field, changes in (("folder", {"folder": "~"}), ("folder", {"folder": "x"}), ("login", {"login": "a b"}),
                               ("login", {"login": "-oProxyCommand=x"}), ("remote", {"remote": "in"}), ("wait", {"wait": "0"}),
                               ("remote", {"remote": "~$(id)/x"}), ("speed_limit", {"speed_limit": "fast"})):
            with self.assertRaises(FieldError) as caught:
                self.watch(**changes)
            self.assertEqual(caught.exception.field, field)
        # A login must not go over an open connection.
        for field, changes in (("security", {"security": "None", "user": "me"}), ("to", {"to": ("x\ny@z",)}), ("to", {"to": ("x",)}),
                               ("server", {"enabled": True, "sender": "a@b.example", "to": ("a@b.example",)}),
                               ("user", {"password": "x"})):
            with self.assertRaises(FieldError) as caught:
                Notices(**changes)
            self.assertEqual(caught.exception.field, field)

    def test_folders_that_take_files_from_each_other(self):
        inner = self.folder / "inner"
        inner.mkdir()
        config = WatchConfig(self.folder / "watch.conf")
        copies = [self.watch(name="a"), self.watch(name="b", remote="/other"), self.watch(name="c", folder=str(inner))]
        config.update(copies)
        with self.assertRaisesRegex(FieldError, "overlaps"):
            config.update([copies[0], self.watch(name="c", folder=str(inner), move="yes")])

    def test_ignored_names(self):
        watch = self.watch()
        self.assertTrue(all(map(watch.ignores, (".DS_Store", "film.mkv.PART", "x.crdownload"))))
        self.assertFalse(any(map(watch.ignores, ("film.mkv", "part", "download"))))

    def test_store(self):
        store = Store(self.folder / "watch.db")
        self.addCleanup(store.close)
        odd = os.fsdecode(b"bad \xff name")
        store.put("w", [(odd, (5, 10**18 + 1))], ARRIVED)
        store.put("w", [("b", (1, 2))], KNOWN)
        self.assertEqual(store.files("w"), {odd: (5, 10**18 + 1, ARRIVED), "b": (1, 2, KNOWN)})
        self.assertTrue(store.problem("w", "b", "x"))
        self.assertFalse(store.problem("w", "b", "x"))
        store.add({"kind": "sent", "files": [[odd, 5]]}, 3)
        (number, _, event), = store.unsent(1)
        self.assertEqual(event["files"], [[odd, 5]])
        store.reported(1, [number])
        self.assertEqual((len(store.unsent(1)), len(store.unsent(2))), (0, 1))

    def test_older_bbcp_on_servers(self):
        from bbcptui_app.remote import RemoteBBCP
        here = RemoteBBCP("bbcp")
        here.version = "17.12.00.00.0.3-2.6+1"
        for version, older in (("17.12.00.00.0", True), ("17.12.00.00.0.3", True), ("17.12.00.00.0.3-2.6", True),
                               ("17.12.00.00.0.3-2.6+1", False), ("17.12.00.00.0.3-2.6.1", False),
                               ("17.12.00.00.0.3-2.10", False)):
            here.note_version("box", version)
            self.assertEqual("box" in here.older, older, version)

    def test_choosing_and_updating_bbcp_on_servers(self):
        from bbcptui_app.remote import RemoteBBCP
        ours, newer, old = "17.12.00.00.0.3-2.6", "17.12.00.00.0.3-2.7", "17.12.00.00.0.3-2.5"
        good, bad = "a" * 64, "b" * 64
        cases = (
            # What the server has; what happens.
            ({}, "install"),
            ({"home": ours, "sum": good, "record": good}, "~/.bbcp"),
            ({"home": newer, "sum": good, "record": good}, "~/.bbcp"),
            ({"home": old, "sum": good, "record": good}, "update"),
            ({"home": "17.12.00.00.0.3", "sum": good}, "update"),
            ({"home": old, "sum": good}, "~/.bbcp older"),
            ({"home": old, "sum": bad, "record": good}, "changed"),
            ({"home": ours, "sum": "-", "record": good}, "~/.bbcp"),
            ({"home": old, "sum": good, "path": newer}, "bbcp"),
            ({"home": newer, "sum": good, "path": newer}, "~/.bbcp"),
            ({"path": old}, "install"),
            ({"home": "-", "sum": good}, "incompatible"),
            ({"home": "-", "sum": good, "record": good}, "update"),
        )
        for server, expected in cases:
            here = RemoteBBCP("bbcp")
            here.version = ours
            done = []
            here.survey = lambda host: {**server, "system": "Linux x86_64"}
            here.build_for = lambda system, machine: "build"
            here.install = lambda host, build: done.append("install")
            here.replace = lambda host, build, keep_all: done.append("update")
            try:
                executable, status = here.prepare("box")
            except OSError as error:
                outcome = "changed" if "changed" in str(error) else "incompatible"
            else:
                outcome = done[0] if done else executable + (" older" if "box" in here.older else "")
            self.assertEqual(outcome, expected, server)

        here = RemoteBBCP("bbcp")
        here.version = ours
        here.survey = lambda host: {"home": newer, "sum": good, "system": "Linux x86_64"}
        with self.assertRaisesRegex(OSError, "newer bbcp"):
            here.update("box")

    def test_resuming_keeps_its_notes_with_the_file(self):
        (self.folder / "a").touch()
        job = Transfer(Location(str(self.folder / "a")), Location("/in/x y", "box"), False, resume="/in/x y")
        command = job.command("bbcp", mock.Mock(executable=lambda host: "bbcp"))
        self.assertEqual(command[command.index("-a") + 1], "/in/x y")
        self.assertNotIn("-f", command)

    def test_mail(self):
        notices = Notices(True, "a@b.example", ("c@d.example",), "smtp.example")
        event = {**mail.example()[0], "files": [["<b>&\r\nBcc: x@y.example " + os.fsdecode(b"\xff"), 1 << 30]]}
        message = mail.message(notices, [event])
        self.assertNotIn("Bcc", message)
        self.assertEqual([part.get_content_type() for part in message.walk()], ["multipart/alternative", "text/plain", "text/html"])
        self.assertIn("&lt;b&gt;&amp;", message.get_body(("html",)).get_content())
        self.assertNotIn("<b>", message.get_body(("html",)).get_content())
        bytes(message)

    def test_typing_to_find_a_name(self):
        names = ["..", "Alpha", "hat", "Hello", "house", "e\u0301t\u00e9"]
        ahead, at, seen = TypeAhead(), 0, []
        for letter in "hhhh":
            at = ahead.find(letter, names, at)
            seen.append(at)
        self.assertEqual(seen, [2, 3, 4, 2])
        ahead.typed = ""
        at = ahead.find("h", names, 0)
        at = ahead.find("o", names, at)
        self.assertEqual(at, 4)
        ahead.typed = ""
        self.assertEqual(ahead.find("\u00e9", names, 4), 5)
        self.assertIsNone(ahead.find("z", names, 4))
        self.assertIsNone(TypeAhead().find("z", [], -1))

    def test_finding_as_you_type(self):
        names = ["..", "Breaking Bad", "the wire", "The Office", "Bad Monkey", "Caf\u00e9"]
        self.assertEqual(find_name("bad", names, -1), 1)
        # Typing more stays on the name while it still has the text.
        self.assertEqual(find_name("bad", names, 1), 1)
        self.assertEqual(find_name("bad m", names, 1), 4)
        for step, wanted in ((1, 4), (-1, 4)):
            self.assertEqual(find_name("bad", names, 1, step), wanted)
        # Around the end, both ways.
        self.assertEqual(find_name("bad", names, 4, 1), 1)
        self.assertEqual(find_name("the", names, 2, -1), 3)
        self.assertEqual(find_name("THE", names, -1, -1), 3)
        self.assertEqual(find_name("cafe\u0301", names, 0), 5)
        for text, where in (("zebra", names), ("", names), ("a", [])):
            self.assertIsNone(find_name(text, where, 0))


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
        servers = (Server("a = b", "host", "me", 2222, "~/x y", "/local", "100% [mine]", "~/.ssh/my key"), Server("other", "host2"))
        bookmarks = (Bookmark("pair", "/here", "me@host", "/there"), Bookmark("local", "/here"))
        Config(path).update(servers=servers, bookmarks=bookmarks, start_at_once=False)
        preferences = Config(path).preferences
        self.assertEqual((preferences.servers, preferences.bookmarks), (servers, bookmarks))
        self.assertFalse(preferences.start_at_once)

    def test_private_keys(self):
        key = self.folder / "id test"
        key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
        key.chmod(0o600)
        remote.check_key(key)
        connections = remote.SharedConnections()
        self.addCleanup(connections.close)
        connections.use(Server("box", "box", key=str(key)))
        options = connections.options("box")
        self.assertIn("-oIdentitiesOnly=yes", options)
        path = next(option for option in options if "IdentityFile" in option).partition("=")[2]
        # bbcp splits its ssh command at spaces.
        self.assertNotIn(" ", path)
        self.assertEqual(Path(path).resolve(), key.resolve())
        connections.use(Server("box", "box"))
        self.assertFalse([option for option in connections.options("box") if "Identit" in option])

        key.chmod(0o644)
        with self.assertRaisesRegex(OSError, "chmod 600"):
            remote.check_key(key)
        for text, hint in (("ssh-ed25519 AAAA", "public key"), ("PuTTY-User-Key-File-3: x", "puttygen"), ("x", "not a")):
            key.write_text(text)
            with self.assertRaisesRegex(OSError, hint):
                remote.check_key(key)
        with self.assertRaisesRegex(OSError, "does not exist"):
            remote.check_key(self.folder / "none")

    def test_agent_socket(self):
        connections = remote.SharedConnections()
        self.addCleanup(connections.close)
        self.assertFalse([option for option in connections.options("box") if "IdentityAgent" in option])
        connections.agent = str(self.folder / "group containers" / "agent.sock")
        path = next(option for option in connections.options("box") if "IdentityAgent" in option).partition("=")[2]
        self.assertNotIn(" ", path)
        self.assertEqual(os.readlink(path), connections.agent)
        self.assertIn("no SSH agent at", connections.explain_login(None, "Permission denied."))
        config = Config(self.folder / "conf")
        with self.assertRaisesRegex(ValueError, "starts with"):
            config.update(agent_socket="agent.sock")

    def test_trusting_a_host_key(self):
        known = self.folder / "ssh" / "known_hosts"
        remote.HostKeyProblem("box", "", "ED25519 SHA256:x", b"box ssh-ed25519 AAAA\n", path=known).trust()
        self.assertEqual(known.read_bytes(), b"box ssh-ed25519 AAAA\n")
        known.write_bytes(b"other ssh-ed25519 BBBB")
        remote.HostKeyProblem("box", "", "ED25519 SHA256:x", b"box ssh-ed25519 AAAA\n", path=known).trust()
        self.assertEqual(known.read_bytes(), b"other ssh-ed25519 BBBB\nbox ssh-ed25519 AAAA\n")

    def test_speed_limit(self):
        for text, speed in (("10", 10 << 20), ("1.5M", 3 << 19), ("500 KiB/s", 500 << 10), ("1g", 1 << 30), (" ", None)):
            self.assertEqual(parse_speed(text), speed)
        for text in ("fast", "0", "-1", "2G", "10 20"):
            with self.assertRaises(ValueError):
                parse_speed(text)
        path = self.folder / "conf"
        queue = TransferQueue("/bin/true")
        core = Core(queue, Config(path), History(self.folder / "history"))
        parse = next(option[4] for option in TEXT_OPTIONS if option[0] == "speed_limit")
        self.assertEqual(queue.speed_limit(), 0)
        core.apply_settings(parse("4"))
        self.assertEqual(queue.speed_limit(), 4 << 20)
        core.apply_settings(parse(""))
        self.assertEqual(queue.speed_limit(), 0)
        # Turning it off keeps the number.
        self.assertEqual(Config(path).preferences.speed_limit, 4 << 20)

    def test_pausing_freezes_the_running_copy(self):
        count, queue = self.folder / "count", TransferQueue("/no/bbcp")
        command = ["sh", "-c", f"while [ ! -e {self.folder}/stop ]; do echo x >> {count}; sleep .01; done"]

        def wait(condition):
            end = time.time() + 10
            while not condition():
                self.assertLess(time.time(), end)
                queue.tick()
                time.sleep(.01)

        lines = lambda: count.read_text().count("x") if count.exists() else 0
        jobs = [Transfer(Location(f"/a/{name}"), Location("/b"), False) for name in ("one", "two")]
        queue.jobs = list(jobs)
        self.addCleanup(queue.close)
        with mock.patch.object(Transfer, "command", return_value=command):
            wait(lambda: lines() > 2)
            queue.pause()
            time.sleep(.1)
            before = lines()
            time.sleep(.2)
            self.assertEqual(lines(), before)
            # It runs for a moment, so that the other side does not give up.
            queue.pulse = 0
            wait(lambda: lines() > before)
            queue.resume()
            before = lines()
            wait(lambda: lines() > before + 2)
            self.assertEqual(jobs[0].state, "Running")
            queue.pause()
            queue.cancel()
            wait(lambda: jobs[0].state == "Cancelled")
            queue.tick()
            self.assertIsNone(queue.active)
            (self.folder / "stop").touch()
            queue.resume()
            wait(lambda: jobs[1].state == "Done")

    def test_queue_size_includes_folders(self):
        folder = self.folder / "photos"
        (folder / "inner").mkdir(parents=True)
        (folder / "a").write_bytes(b"x" * 1000)
        (folder / "inner" / "b").write_bytes(b"x" * 24)
        (folder / "link").symlink_to("a")
        self.assertEqual(Location(str(folder)).measure(), (1024, {}))
        (folder / "inner" / "film").write_bytes(b"x" * (2 << 20))
        self.assertEqual(Location(f"{folder}/").measure(), ((2 << 20) + 1024, {"photos/inner/film": 2 << 20}))
        queue = TransferQueue("/bin/true")
        core = Core(queue, Config(self.folder / "conf"), History(self.folder / "history"))
        self.assertEqual(core.queue_size, "")
        queue.jobs = [mock.Mock(size=1 << 20), mock.Mock(size=None)]
        self.assertTrue(core.queue_size.endswith(" +"))
        queue.jobs = [mock.Mock(size=1 << 20), mock.Mock(size=1 << 20)]
        self.assertEqual(core.queue_size, format_size(2 << 20))

    def test_one_login_cannot_have_two_keys(self):
        with self.assertRaises(FieldError) as caught:
            Server("b", "box", key="~/b").check_against([Server("a", "box", key="~/a")])
        self.assertEqual(caught.exception.field, "key")
        Server("b", "box", key="~/a").check_against([Server("a", "box", key="~/a"), Server("c", "other")])

    def test_the_site_form(self):
        server = Server.from_form({**FORM, "host": "me@host", "port": "22"})
        self.assertEqual((server.name, server.login, server.address), ("host", "me@host", "me@host:22"))
        for field, value in (("host", ""), ("host", "a b"), ("host", "-oProxyCommand=x"), ("port", "x"), ("port", "0"),
                             ("user", "a;b"), ("remote", "data"), ("remote", "~a b"), ("local", "here"), ("key", "id_rsa")):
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

    def test_overwriting_needs_to_be_asked_for(self):
        (self.folder / "to").mkdir()
        for path in (self.folder / "a", self.folder / "to" / "a"):
            path.write_text("x")
        job = Transfer(Location(str(self.folder / "a")), Location(str(self.folder / "to")), False)
        with self.assertRaises(FileExistsError):
            job.command("bbcp", None)
        job.overwrite = True
        self.assertIn("-f", job.command("bbcp", None))

    def test_permissions(self):
        (self.folder / "a").write_text("x")
        here = Location(str(self.folder))
        here.set_permissions(["a"], "640")
        self.assertEqual(here.list_entries()[0].permissions, "-rw-r-----")
        for mode in ("9", "u+x", "64", "-rf"):
            with self.assertRaises(ValueError):
                here.set_permissions(["a"], mode)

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

    def test_progress_of_one_large_file_in_a_folder(self):
        progress = DirectoryProgress()
        progress.count(b"bbcp: Copying 6 files in 2 directories.")
        progress.count(b"bbcp: Creating /video/show/small")
        progress.count(b"File /video/show/small created; 100 bytes at 1.0 MB/s")
        progress.count(b"bbcp: Creating /video/show/film.mkv")
        progress.count(b"bbcp: 261216 13:07:02  50% done; 21.9 MB/s, avg 21.5 MB/s")
        # The sizes can arrive late.
        self.assertAlmostEqual(progress.fraction, 1.5 / 6)
        progress.size, progress.sizes = 1000, {"show/film.mkv": 800}
        self.assertAlmostEqual(progress.fraction, 0.5)
        progress.count(b"File /video/show/film.mkv created; 800 bytes at 1.0 MB/s")
        self.assertAlmostEqual(progress.fraction, 0.9)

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


class FakeWindow(Window):
    """Records what it is told, and answers questions with `answer`."""

    def __init__(self):
        self.chosen, self.asked, self.answer, self.opened = {}, [], None, []

    def selected(self, side):
        return self.chosen.get(side, [])

    def open_file(self, path):
        self.opened.append(path)

    def choose(self, title, text, choices, done):
        self.asked.append(text)
        if self.answer:
            done(self.answer)

    def resolve(self, title, text, conflicts, done):
        """`answer` is "all", "none", "checked", or None to cancel."""
        self.asked.append(text)
        self.conflicts = conflicts
        if self.answer:
            for conflict in conflicts:
                conflict.replace = {"all": True, "none": False}.get(self.answer, conflict.replace)
            done()


class Graphical(Files):
    def setUp(self):
        super().setUp()
        self.sides = [Location(str(self.folder / name)) for name in ("a", "b")]
        for side in self.sides:
            Path(side.path, "sub").mkdir(parents=True)
        for name in ("one", "two"):
            Path(self.sides[0].path, name).write_text(name)
        Path(self.sides[1].path, "two").write_text("different")
        self.window = FakeWindow()
        self.config = Config(self.folder / "conf")
        self.main = Presenter(self.window, TransferQueue("/no/bbcp"), self.config, History(self.folder / "history"),
                              ViewState(self.folder / "gui.json"))
        self.main.open_first(*self.sides)

    def entries(self, *names):
        return [entry for entry in self.main.panels[0].entries if entry.name in names]

    def test_icons_for_kinds_of_files(self):
        from bbcptui_app.panel import FILE_KINDS
        for kind in FILE_KINDS:
            self.assertIn(f"file_{kind}", ICONS)
        for name, kind, icon in (("a.txt", "f", "file_text"), ("B.XLSX", "f", "file_spreadsheet"), ("x.tar.gz", "f", "file_archive"),
                                 ("notes", "f", "file"), ("film.mkv", "l", "link"), ("pics.jpg", "d", "folder")):
            self.assertEqual(self.main.file_icon(Entry(name, kind)), icon, name)

    def test_opening_local_files(self):
        self.main.side = 0
        for names, enabled in ((("one",), True), (("one", "two"), True), (("sub",), False), ((), False)):
            self.window.chosen[0] = self.entries(*names)
            self.assertEqual(self.main.enabled("open"), enabled, names)
        self.window.chosen[0] = self.entries("one", "two")
        self.main.run("open")
        self.assertEqual(self.window.opened, [str(Path(self.sides[0].path, name)) for name in ("one", "two")])
        # Files on the other side could be on a server.
        self.main.side = 1
        self.window.chosen[1] = [entry for entry in self.main.panels[1].entries if entry.name == "two"]
        self.assertFalse(self.main.enabled("open"))

    def compared(self):
        end = time.time() + 10
        while self.main.tasks.running:
            self.assertLess(time.time(), end)
            self.main.tasks.poll()
            time.sleep(.01)

    def send(self, *names, start=False):
        self.main.transfer(start, 0, self.entries(*names))
        self.compared()

    def test_files_of_another_size_are_asked_about(self):
        self.send("one")
        self.assertEqual((len(self.main.queue.jobs), self.window.asked), (1, []))
        # Cancelling must not copy anything.
        self.main.queue.jobs.clear()
        self.send("two")
        self.assertEqual((len(self.main.queue.jobs), len(self.window.asked)), (0, 1))
        self.assertEqual([(c.path, c.size, c.existing, c.note) for c in self.window.conflicts],
                         [("two", 3, 9, "larger at destination")])
        for answer, jobs in (("none", 0), ("checked", 0), ("all", 1)):
            self.window.answer = answer
            self.send("two")
            self.assertEqual(len(self.main.queue.jobs), jobs)
        self.assertEqual([job.overwrite for job in self.main.queue.jobs], [True])
        self.assertFalse(self.main.queue.enabled)

    def test_a_file_of_the_same_size_is_left_alone(self):
        Path(self.sides[1].path, "one").write_text("eno")
        self.send("one")
        self.assertEqual((self.main.queue.jobs, self.window.asked), ([], []))

    def test_the_destination_is_read_anew(self):
        # The pane does not know yet that the other side has the folder.
        Path(self.sides[1].path, "new", "in").mkdir(parents=True)
        Path(self.sides[0].path, "new", "in").mkdir(parents=True)
        for side, text in ((0, "12345"), (1, "12")):
            Path(self.sides[side].path, "new", "in", "part").write_text(text)
        Path(self.sides[0].path, "new", "in", "lost").write_text("1")
        self.main.panels[0].entries.append(Entry("new", "d", permissions="drwxr-xr-x"))
        self.window.answer = "checked"
        self.send("new", start=True)
        self.assertEqual([(c.path, c.unfinished, c.replace) for c in self.window.conflicts], [("new/in/part", True, True)])
        [job] = self.main.queue.jobs
        self.assertEqual((posixpath.relpath(job.directory.path, self.sides[1].path), job.names, job.overwrite, job.stream),
                         ("new/in", ("lost", "part"), True, False))
        self.assertTrue(self.main.queue.enabled)

    def test_completing_a_folder(self):
        here, there = (Path(side.path, "sub") for side in self.sides)
        for folder in (here, there):
            (folder / "both").mkdir()
            (folder / "same").write_text("same")
        for name, text in (("lost", "12"), ("both/lost", "1"), ("part", "12345"), ("hidden", "12"), ("larger", "1"), ("new/in/file", "1")):
            (here / name).parent.mkdir(parents=True, exist_ok=True)
            (here / name).write_text(text)
        (there / "part").write_text("123")
        (there / "larger").write_text("12")
        (there / "extra").write_text("only there")
        # What bbcp leaves if it is stopped just before the end.
        (there / "hidden").write_text("12")
        (there / "hidden").chmod(0o200)
        self.window.answer = "checked"
        self.send("sub", "one", start=True)
        self.assertEqual({(c.path, c.note, c.replace) for c in self.window.conflicts},
                         {("sub/hidden", "unfinished", True), ("sub/part", "unfinished", True),
                          ("sub/larger", "larger at destination", False)})
        self.assertIn("Also: 3 files and 1 folder to copy, 1 file with the same size, left alone.", self.window.asked[0])
        jobs = {(posixpath.relpath(job.target.path, self.sides[1].path), job.recursive): job for job in self.main.queue.jobs}
        self.assertEqual(set(jobs), {("one", False), ("sub/new", True), ("sub", False), ("sub/both/lost", False)})
        together = jobs["sub", False]
        self.assertEqual((together.names, together.sizes, together.overwrite), (("hidden", "lost", "part"), (2, 2, 5), True))
        self.assertFalse(jobs["sub/both/lost", False].overwrite)
        self.assertTrue(jobs["sub/new", True].stream)
        self.assertTrue(self.main.queue.enabled)
        for job in jobs.values():
            job.check()
        # Until these are done, another comparison would find the same again.
        self.main.transfer(True, 0, self.entries("sub"))
        self.assertEqual((len(self.main.queue.jobs), len(self.window.asked)), (4, 1))

    def test_a_complete_folder_needs_nothing(self):
        for side in self.sides:
            Path(side.path, "sub", "same").write_text("same")
        self.send("sub")
        self.assertEqual((self.main.queue.jobs, self.window.asked), ([], []))
        self.main.drop(1, [f"{self.sides[0].path}/sub"])
        self.compared()
        self.assertEqual((self.main.queue.jobs, self.window.asked), ([], []))

    def test_comparison_and_synchronized_browsing(self):
        self.main.run("compare")
        self.assertEqual(self.main.comparison(0), {"one": "lonely", "two": "different"})
        self.main.run("sync")
        self.main.visit(0, "sub")
        self.assertEqual([panel.location.path for panel in self.main.panels], [f"{side.path}/sub" for side in self.sides])

    def test_quickconnect(self):
        with mock.patch.object(Presenter, "connect") as connect:
            self.main.quickconnect("sftp://me@box:2222/", "", "")
            self.assertEqual(connect.call_args[0][0].address, "me@box:2222")
            self.main.quickconnect("bad host", "", "")
            self.assertEqual(connect.call_count, 1)
        self.assertEqual(self.main.messages[-1][2], "bad")

    def test_site_manager_keeps_mistakes_out(self):
        draft = SiteDraft(self.config.preferences)
        site = draft.new()
        with self.assertRaises(FieldError) as caught:
            self.main.save_sites(draft)
        self.assertIs(caught.exception.site, site)
        self.assertEqual(self.config.preferences.servers, ())
        site["host"], copy = "box", draft.new({**site, "host": "box"})
        copy["port"] = "99"
        with self.assertRaises(FieldError):
            self.main.save_sites(draft)
        draft.remove(copy)
        self.main.save_sites(draft)
        self.assertEqual([server.host for server in self.config.preferences.servers], ["box"])

    def test_every_action_exists(self):
        used = {name for _, names in MENUS for name in names} | set(TOOLBAR) | set(FILE_MENU)
        self.assertLessEqual(used - {None}, set(ACTIONS))
        for name, action in ACTIONS.items():
            self.assertTrue(name.startswith("show_") or hasattr(Presenter, f"do_{name}"), name)
            self.assertIn(action.icon, ICONS, name)
            self.main.enabled(name), self.main.checked(name)

    def test_the_toolkit_follows_the_desktop(self):
        for desktop, first in (("KDE", "qt"), ("LXQt", "qt"), ("ubuntu:GNOME", "gtk"), ("X-Cinnamon", "gtk"),
                               ("XFCE", "gtk"), ("sway", "gtk")):
            self.assertEqual(gui.preference({"XDG_CURRENT_DESKTOP": desktop}, "linux")[0], first, desktop)
        self.assertEqual(gui.preference({"XDG_CURRENT_DESKTOP": "sway", "QT_QPA_PLATFORMTHEME": "qt6ct"}, "linux")[0], "qt")
        self.assertEqual(gui.preference({}, "darwin")[0], "qt")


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
