"""Everything the interfaces have in common: connections, folders, and copies.

Nothing here draws or asks anything. An interface calls `tick` regularly, which
also delivers the results of background work.
"""

import os
import posixpath
import re
import shlex
import time
from collections import deque

from . import merge
from .directory_cache import DirectoryCache
from .history import Record
from .panel import Panel, count, format_size
from .preferences import FOLDER_MODES, LARGE_FILE_MIB, STREAM_COUNTS, VERIFY_MODES, Bookmark, Server, parse_speed
from .remote import CONNECTIONS, HostKeyProblem, describe
from .tasks import ERRORS, Tasks
from .transfers import Location, Transfer

LOCAL, REMOTE = range(2)
# Preference, choices, label, names of the choices, and what they mean.
TRANSFER_OPTIONS = (
    ("folder_mode", FOLDER_MODES, "Folders", {},
     {"Stream": "Small files as one tar archive, large ones by bbcp",
      "Per file": "bbcp sends every file, with progress for the whole folder"}),
    ("large_file_mib", LARGE_FILE_MIB, "Large files", {size: f"Over {size} MiB" for size in LARGE_FILE_MIB},
     {size: "In Stream mode, these are sent by bbcp" for size in LARGE_FILE_MIB}),
    ("compression", (True, False), "Compression", {True: "On", False: "Off"}, {}),
    ("verify", VERIFY_MODES, "Verify", {},
     {"Off": "No checks", "In transit": "Detect damage on the way",
      "Full": "Also compare SHA-256 on both hosts afterwards"}),
    ("streams", STREAM_COUNTS, "Streams", {size: f"Up to {size}" for size in STREAM_COUNTS}, {}),
    ("remote_cache", (True, False), "Folder cache", {True: "On", False: "Off"},
     {True: "Reuse server listings for five minutes", False: "Always ask the server"}),
)


def format_speed(speed):
    return f"{format_size(speed)}/s"


# Settings that are typed: name, label, hint, how to show the current one, and
# how to turn the text into changes. Wrong text raises ValueError.
TEXT_OPTIONS = (
    ("speed_limit", "Speed limit", "Such as 10 for 10 MiB/s, or 500K. Blank is unlimited.",
     lambda now: f"{now.speed_limit / (1 << 20):g}M" if now.limit_speed else "",
     lambda text: {"limit_speed": True, "speed_limit": parse_speed(text)} if text.strip() else {"limit_speed": False}),
    ("agent_socket", "SSH agent socket", "Such as ~/.bitwarden-ssh-agent.sock. Blank lets SSH choose.",
     lambda now: now.agent_socket, lambda text: {"agent_socket": text.strip()}),
)


def format_time(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02}m"


def time_left(job):
    if not job.fraction or job.fraction >= 1:
        return ""
    if job.size and job.speed:
        return format_time(job.size * (1 - job.fraction) / job.speed)
    elapsed = time.time() - job.started
    return format_time(elapsed * (1 - job.fraction) / job.fraction) if elapsed > 3 else ""


def reason(record):
    """The line of a failed transfer's output that says the most."""
    lines = [line.strip() for line in record.output.splitlines()[1:]
             if line.strip() and not line.startswith(("Directory progress", "Stream progress", "File "))
             and " done; " not in line]
    errors = [line for line in lines if not re.match(r"bbcp: (Copying|Indexing|Creating|Connected|Warning|.*Will try to complete)", line)]
    text = (errors or lines or [record.state])[0].removeprefix("bbcp: ")
    blocked = re.search(r"Accept timed out on port|unable to connect to port", text)
    return (f"{text}. A firewall probably blocks it. The bbcp that comes with this program gets around that, if the "
            "server has it too. Connect to the server and choose “Update bbcp on Server” there."
            if blocked else text)


class Core:
    def __init__(self, queue, config, history):
        self.config = config
        self.queue = queue
        self.queue.enabled = config.preferences.start_at_once
        self.queue.on_finish = self.job_finished
        self.queue.speed_limit = lambda: self.speed_limit
        CONNECTIONS.agent = config.preferences.agent_socket
        self.queue.on_command = lambda command: self.say(shlex.join(command), "command")
        self.history = history
        self.tasks = Tasks()
        self.cache = DirectoryCache(config.preferences.remote_cache)
        self.panels = [
            Panel(None, hidden=config.preferences.left_hidden),
            Panel(None, hidden=config.preferences.right_hidden),
        ]
        self.site = None
        self.messages = deque(maxlen=500)
        # Counts all messages, so that an interface can tell which are new.
        self.said = 0
        for problem in (config.error, history.error):
            if problem:
                self.say(problem, "bad")

    def open_first(self, left, right):
        """Show the folders named on the command line."""
        self.load(LOCAL, left)
        if right and right.host:
            self.connect(self.site_for(right.host), right.path)
        elif right:
            # A local folder on the right makes this a local file manager.
            self.load(REMOTE, right)

    def entered(self, side):
        """Called when the user's attention moves to a pane."""

    def ask_host_key(self, problem, trust):
        """Ask `problem.question`, and call `trust` if the answer is yes.

        This runs inside `tick`, so a question that waits has to come later.
        """

    @property
    def speed_limit(self):
        preferences = self.config.preferences
        return preferences.speed_limit if preferences.limit_speed else 0

    def apply_settings(self, changes):
        """Save settings and let them take effect."""
        limit = self.speed_limit
        self.config.update(**changes)
        preferences = self.config.preferences
        self.cache.set_enabled(preferences.remote_cache)
        CONNECTIONS.agent = preferences.agent_socket
        if self.speed_limit != limit:
            now = f"Speed limit: {format_speed(self.speed_limit)}." if self.speed_limit else "Speed limit off."
            self.say(now + (" The running transfer keeps its speed." if self.queue.active else ""))

    def connection_failed(self, error, again):
        """Offer to trust a server if that is all that is missing."""
        if not isinstance(error, HostKeyProblem):
            return

        def trust():
            try:
                error.trust()
            except ERRORS as problem:
                self.fail(problem)
                return
            self.say(f"Saved the host key of {error.host}.", "good")
            again()

        self.ask_host_key(error, trust)

    # Messages

    def say(self, text, style="panel"):
        """Report something. The style is "panel", "good", "bad", or "command"."""
        self.said += 1
        self.messages.append((time.strftime("%H:%M:%S"), text, style))

    def fail(self, error):
        self.say(str(error) or type(error).__name__, "bad")

    # Connections and listings

    def site_for(self, login):
        """The saved site with this login, or a temporary one."""
        for server in self.config.preferences.servers:
            if server.login == login:
                return server
        user, _, host = login.rpartition("@")
        return Server(host, host, user)

    def connect(self, server, folder=None):
        panel, login = self.panels[REMOTE], server.login
        folder = folder or server.remote or "~"
        CONNECTIONS.use(server)
        panel.request += 1
        request = panel.request
        panel.show(None, [])
        servers = self.config.preferences.servers
        if server in servers:
            # Stays selected in the list if the connection fails.
            panel.index = servers.index(server)
        panel.busy = f"Connecting to {server.address}"
        self.site = server
        self.entered(REMOTE)
        self.say(f"Connecting to {server.address}…")

        def work():
            CONNECTIONS.open(login)
            path = folder
            if path.startswith("~"):
                home, _, rest = path.partition("/")
                # Only the server knows where home folders are. The pattern for
                # folders allows no shell characters in the first part.
                script = f"cd {home} && pwd" if not rest else f"cd {home} && cd -- {shlex.quote('./' + rest)} && pwd"
                path = os.fsdecode(Location("/", login).run(script)).rstrip("\n")
            location = Location(posixpath.normpath(path), login)
            return location, location.list_entries()

        def done(result):
            if panel.request != request:
                return
            location, entries = result
            self.cache.put(location, entries)
            panel.show(location, entries)
            self.say(f"Connected to {server.name}.", "good")
            self.check_bbcp(login)

        def failed(error):
            if panel.request == request:
                panel.busy, panel.problem = "", str(error)
                self.fail(f"Could not connect to {server.address}: {error}")
                self.connection_failed(error, lambda: self.connect(server, folder))

        self.tasks.start(work, done, failed)

    def check_bbcp(self, login, refresh=False):
        """Find or install bbcp on a server. Copies wait until this is done."""
        remote = self.queue.remote
        if login in remote.checking or (login in remote.ready and not refresh):
            return
        remote.checking.add(login)

        def done(status):
            remote.checking.discard(login)
            self.say(f"{login}: {status}", "good")
            if login in remote.older:
                self.say(f"{login} has an older bbcp ({describe(remote.older[login])}). “Update bbcp on Server” replaces it "
                         f"with this program's ({describe(remote.version)}).")

        def failed(error):
            remote.checking.discard(login)
            self.say(f"Copying is not possible with {login}: {error}", "bad")
            # Without this, the queue would try again at every tick.
            remote.errors[login] = str(error)
            self.connection_failed(error, lambda: self.check_bbcp(login, refresh))

        def work():
            CONNECTIONS.open(login)
            return remote.check(login, refresh)

        self.tasks.start(work, done, failed)

    @property
    def update_question(self):
        """What to ask before bbcp on the connected server is replaced."""
        login = self.site.login
        remote = self.queue.remote
        version = remote.older.get(login)
        now = f"has an older bbcp ({describe(version)})" if version else "is up to date or has no bbcp"
        ours = f" ({describe(remote.version)})" if remote.version else ""
        return (f"{login} {now}. Put the one that comes with this program{ours} there, as ~/.bbcp?\n\n"
                "It encrypts copies, and gets around firewalls that block its port. "
                "An existing ~/.bbcp stays there as ~/.bbcp.old.")

    def update_bbcp(self):
        login, remote = self.site.login, self.queue.remote
        remote.checking.add(login)
        self.say(f"Updating bbcp on {login}…")

        def done(old):
            remote.checking.discard(login)
            self.say(f"Updated bbcp on {login}." + (f" The old one is {old}." if old else ""), "good")

        def failed(error):
            remote.checking.discard(login)
            self.fail(f"Could not update bbcp on {login}: {error}")

        def work():
            CONNECTIONS.open(login)
            return remote.update(login)

        self.tasks.start(work, done, failed)

    def disconnect(self):
        panel = self.panels[REMOTE]
        if not self.site:
            self.say("Not connected.")
            return
        login = self.site.login
        if any(login in (job.source.host, job.directory.host) for job in self.queue.jobs):
            self.say("This server still has copies in the queue.", "bad")
            return
        panel.request += 1
        panel.show(None, [])
        self.cache.set_enabled(False)
        self.cache.set_enabled(self.config.preferences.remote_cache)
        self.tasks.start(lambda: CONNECTIONS.close(login), lambda _: None, self.fail)
        self.queue.remote.ready.pop(login, None)
        self.say(f"Disconnected from {self.site.name}.")
        self.site = None

    def load(self, side, location, preferred=None, refresh=False):
        """Show a folder. Server folders arrive later, without blocking."""
        panel = self.panels[side]
        panel.request += 1
        request = panel.request
        if not location.host:
            entries = location.list_entries()
            panel.show(location, entries, preferred)
            return
        cached = None if refresh else self.cache.get(location)
        if cached is not None:
            panel.show(location, cached, preferred, cached=True)
            return
        panel.leaving = location != panel.location
        panel.busy = f"Opening {location.path}" if panel.leaving else "Refreshing"

        def done(entries):
            self.cache.put(location, entries)
            if panel.request == request:
                panel.show(location, entries, preferred)

        def failed(error):
            if panel.request == request:
                panel.busy, panel.leaving = "", False
                self.fail(error)
                self.connection_failed(error, lambda: self.load(side, location, preferred, refresh))

        def work():
            CONNECTIONS.open(location.host)
            return location.list_entries()

        self.tasks.start(work, done, failed)

    def subfolders(self, location, done):
        """Pass the names of the folders in a folder to `done`, for a tree."""
        def names(entries):
            return sorted((entry.name for entry in entries if entry.is_directory), key=str.casefold)

        def arrived(entries):
            self.cache.put(location, entries)
            done(names(entries))

        if not location.host:
            try:
                done(names(location.list_entries()))
            except ERRORS:
                # Many system folders cannot be read, and the tree shows that.
                done([])
            return
        cached = self.cache.get(location)
        if cached is not None:
            done(names(cached))
        else:
            self.tasks.start(location.list_entries, arrived, lambda error: done([]))

    def refresh(self, sides=(LOCAL, REMOTE)):
        for side in sides:
            panel = self.panels[side]
            if panel.location:
                try:
                    self.load(side, panel.location, refresh=True)
                except ERRORS as error:
                    self.fail(error)

    def go_to(self, side, value):
        panel = self.panels[side]
        location = Location.parse(value, panel.location)
        if location.host and (not self.site or location.host != self.site.login):
            self.connect(self.site_for(location.host), location.path)
        elif location.host:
            self.load(REMOTE, location)
            self.entered(REMOTE)
        else:
            self.load(LOCAL if self.site else side, location)

    def open_place(self, place):
        """Open a site or bookmark from a list."""
        if place is None:
            return
        login = place.login
        if place.local:
            try:
                self.load(LOCAL, Location.parse(place.local))
            except ERRORS as error:
                # The server is still worth opening without it.
                self.fail(error)
        if isinstance(place, Server):
            self.connect(place)
        elif login and self.site and login == self.site.login and self.panels[REMOTE].location:
            self.load(REMOTE, Location(place.remote, login))
        elif login:
            self.connect(self.site_for(login), place.remote)

    def save_bookmark(self, name):
        """Save the two open folders."""
        local, remote = (panel.location for panel in self.panels)
        remote = remote if remote and remote.host else None
        bookmark = Bookmark(name.strip(), local.path, remote.host if remote else "", remote.path if remote else "")
        self.config.update(bookmarks=(*self.config.preferences.bookmarks, bookmark))
        self.say(f"Saved the bookmark “{bookmark.name}”.", "good")

    @property
    def bookmark_name(self):
        local, remote = (panel.location for panel in self.panels)
        return posixpath.basename((remote if remote and remote.host else local).path) or "/"

    # Transfers

    def existing(self, side, entries):
        """Those of the entries that the other side already has."""
        present = {entry.name for entry in self.panels[1 - side].everything}
        return [entry for entry in entries if entry.name in present]

    def both_folders(self, side, entries):
        """Those of the entries that are folders on both sides."""
        there = {entry.name for entry in self.panels[1 - side].everything if entry.kind == "d"}
        return [entry for entry in entries if entry.kind == "d" and entry.name in there]

    def compare_folders(self, source, target, entries, done):
        """Find what the copies of folders lack, and call `done` with that."""
        def is_queued(folder):
            return any((job.directory if job.names else job.target).is_within(folder)
                       or job.recursive and folder.is_within(job.target) for job in self.queue.jobs)

        queued = [entry for entry in entries if is_queued(target.child(entry.name))]
        if queued:
            # What these copies will bring is not there yet.
            self.say(f"“{queued[0].name}” is being copied already, or waits in the queue. Try again after that.", "bad")
            return
        self.say(f"Comparing {f'“{entries[0].name}”' if len(entries) == 1 else count(len(entries), 'folder')} on both sides…")
        self.tasks.start(
            lambda: [merge.compare(source.child(entry.name), target.child(entry.name)) for entry in entries],
            done, self.fail)

    def complete(self, differences):
        """Queue what the copies of folders lack. Returns how many were added."""
        before = len(self.queue.jobs)
        for difference in differences:
            for path in difference.folders:
                parent, _ = posixpath.split(path)
                self.add(difference.source.child(path), difference.target.child(parent) if parent else difference.target, True)
            for folder, files in difference.files.items():
                source, target = ((place.child(folder) if folder else place) for place in (difference.source, difference.target))
                names, sizes, partial = zip(*files)
                if len(files) == 1:
                    self.add(source.child(names[0]), target, size=sizes[0], overwrite=partial[0])
                else:
                    self.add(source, target, size=sum(sizes), names=names, sizes=sizes, overwrite=any(partial))
        for difference in differences:
            name = posixpath.basename(difference.target.path)
            self.say(f"“{name}”: {difference.summary}.", "good" if difference.is_complete else "panel")
        return len(self.queue.jobs) - before

    def copy(self, side, entries, overwrite=False):
        """Queue entries of one pane for the folder in the other.

        Returns how many were added. Existing ones are left out, unless they
        are to be overwritten.
        """
        panel, other = self.panels[side], self.panels[1 - side]
        if not other.location:
            self.say("Connect to a server first.", "bad")
            return 0
        items = [entry for entry in entries if entry.kind in ("f", "d")]
        if not items:
            self.say("Select a file or folder to copy.", "bad")
            return 0
        skipped = [] if overwrite else self.existing(side, items)
        items = [entry for entry in items if entry not in skipped]
        files = [entry for entry in items if entry.kind == "f"]
        if len(files) > 1:
            # One run of bbcp copies them all, which saves a login for each.
            self.add(panel.location, other.location, size=sum(entry.size for entry in files),
                     names=tuple(entry.name for entry in files), sizes=tuple(entry.size for entry in files),
                     overwrite=overwrite)
        for entry in items:
            if entry.kind == "d" or len(files) == 1:
                self.add(panel.location.child(entry.name), other.location, entry.kind == "d",
                         size=entry.size if entry.kind == "f" else None, overwrite=overwrite)
        panel.marked -= {entry.name for entry in items}
        if skipped:
            names = f"“{skipped[0].name}”" if len(skipped) == 1 else count(len(skipped), "item")
            self.say(f"Not copied, because the other side already has it: {names}"
                     + (f". Added {len(items)} to the queue." if items else ""), "bad")
        else:
            self.say(f"Added {count(len(items), 'item')} to the queue.")
        return len(items)

    def add(self, source, directory, folder=False, **details):
        preferences = self.config.preferences
        job = Transfer(
            # The tar stream cannot merge into an existing folder.
            source, directory, folder,
            stream=folder and preferences.folder_mode == "Stream" and not details.get("overwrite"),
            compress=preferences.compression, verify=preferences.verify, streams=preferences.streams,
            large_file_bytes=preferences.large_file_mib * 1024 * 1024, **details,
        )
        self.queue.jobs.append(job)
        if folder:
            self.measure(job)

    def measure(self, job):
        """Find the size of a folder while it waits or is copied."""
        def done(result):
            job.size, job.file_sizes = result

        # The total says that it is incomplete if this fails.
        self.tasks.start(job.source.measure, done, lambda error: None)

    @property
    def queue_size(self):
        """The size of everything in the queue, with + while some is unknown."""
        jobs = self.queue.jobs
        known = sum(job.size for job in jobs if job.size is not None)
        return format_size(known) + (" +" if any(job.size is None for job in jobs) else "") if jobs else ""

    def set_running(self, running):
        self.queue.enabled = running
        if running:
            self.say("Queue started.", "good")
        elif self.queue.active:
            self.say("Queue stopped. The running copy finishes first.")
        else:
            self.say("Queue stopped.")

    def job_finished(self, job):
        self.queue.jobs = [other for other in self.queue.jobs if other is not job]
        record = Record.of(job)
        self.history.add(record)
        name = self.describe_name(job)
        if record.succeeded:
            checked = " and verified" if job.state == "Verified" else ""
            self.say(f"Copied{checked} {name} in {format_time(record.seconds)}.", "good")
        elif job.state in ("Cancelled", "Interrupted"):
            self.say(f"{job.state}: {name}.")
        else:
            self.say(f"Could not copy {name}: {reason(record)}", "bad")
        if self.history.error:
            self.say(self.history.error, "bad")
        self.cache.invalidate(job.directory)
        self.cache.invalidate(job.target, recursive=True)
        self.refresh([side for side in (LOCAL, REMOTE) if self.panels[side].location == job.directory])

    def tick(self):
        self.tasks.poll()
        job = self.queue.next_job() if not self.queue.active and self.queue.enabled else None
        if job:
            # Retried copies can need a server that is not connected yet.
            for login in {job.source.host, job.directory.host} - {""}:
                if login not in self.queue.remote.ready and login not in self.queue.remote.errors:
                    if login not in CONNECTIONS.ports:
                        CONNECTIONS.use(self.site_for(login))
                    self.check_bbcp(login)
        self.queue.tick()
        if not self.config.preferences.start_at_once and not self.queue.has_work:
            self.queue.enabled = False

    @staticmethod
    def describe_name(job):
        return f"{len(job.names)} files" if job.names else f"“{job.label}”"

    def again(self, record):
        job = record.transfer()
        # Leave out files that arrived before the rest failed.
        there = next((panel.everything for panel in self.panels if panel.location == job.directory), ())
        there = {(entry.name, entry.size) for entry in there}
        left = [(name, size) for name, size in zip(job.names, job.sizes) if (name, size) not in there]
        if job.names and left:
            job.names, job.sizes = zip(*left)
            job.size = sum(job.sizes)
        self.queue.jobs.append(job)
        if job.recursive and job.size is None:
            self.measure(job)
        for login in {Location.parse(record.source).host, Location.parse(record.directory).host} - {""}:
            # An earlier failure may have been fixed.
            self.queue.remote.errors.pop(login, None)

    # File actions

    def file_action(self, side, work, message):
        """Change files in a pane, in the background on a server."""
        panel = self.panels[side]
        location = panel.location

        def finish(preferred=None):
            self.cache.invalidate(location)
            if panel.location == location:
                self.load(side, location, preferred, refresh=True)

        def done(preferred):
            finish(preferred)
            self.say(message, "good")

        def failed(error):
            finish()
            self.fail(error)

        if location.host:
            panel.busy = "Working"
            self.tasks.start(work, done, failed)
            return
        try:
            result = work()
        except ERRORS as error:
            failed(error)
        else:
            done(result)

    def rename(self, side, old, new):
        location = self.panels[side].location
        self.file_action(side, lambda: location.rename(old, new) or new, f"Renamed to “{new}”.")

    def set_permissions(self, side, names, mode):
        location = self.panels[side].location
        self.file_action(side, lambda: location.set_permissions(names, mode),
                         f"Changed the permissions of {count(len(names), 'item')}.")

    def make_folder(self, side, name):
        location = self.panels[side].location
        self.file_action(side, lambda: location.make_directory(name) or name, f"Created “{name}”.")

    def delete(self, side, entries):
        location = self.panels[side].location
        for entry in entries:
            self.cache.invalidate(location.child(entry.name), recursive=True)
        self.file_action(side, lambda: location.delete_entries([entry.name for entry in entries]),
                         f"Deleted {count(len(entries), 'item')}.")

    def delete_question(self, side, entries):
        what = f"“{entries[0].name}”" if len(entries) == 1 else f"these {len(entries)} items"
        if any(entry.kind == "d" for entry in entries):
            what += " and everything inside"
        names = "" if len(entries) == 1 else "\n\n" + ", ".join(entry.name for entry in entries[:6]) + (
            f" and {len(entries) - 6} more" if len(entries) > 6 else "")
        where = self.panels[side].location.host or "this computer"
        return f"Permanently delete {what} from {where}?{names}"

    def describe(self, item):
        """Everything known about a queued or ended transfer."""
        record = item if isinstance(item, Record) else Record.of(item)
        lines = [f"From      {record.source}", f"To        {record.directory}", f"Status    {record.state}"]
        if record.started:
            lines.append(f"Started   {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(record.started))}")
        if record.ended:
            lines.append(f"Took      {format_time(record.seconds)}")
        if record.size is not None:
            lines.append(f"Size      {format_size(record.size)}")
        if record.files:
            lines.append(f"Files     {record.files}")
        return "\n".join([*lines, "", record.output or "No output yet."])
