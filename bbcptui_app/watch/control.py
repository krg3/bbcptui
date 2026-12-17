"""What the windows and the terminal version need to manage watched folders."""

import sqlite3
import time
from contextlib import suppress
from dataclasses import replace

from ..panel import format_size
from ..preferences import FieldError
from . import mail, service, services
from .settings import BLANK_WATCH, SECURITY, WHEN, Notices, Watch, WatchConfig
from .store import Store

# Name, label, hint, and the choices as pairs of a value and a text.
WATCH_FIELDS = (
    ("folder", "Local folder", "New files in here are sent", ()),
    ("login", "Server", "A saved site, or user@host", ()),
    ("remote", "Remote folder", "Such as ~/incoming. It has to exist", ()),
    ("name", "Name", "Blank uses the name of the folder", ()),
    ("move", "After sending", "Deletes a file only if the contents on both sides are the same",
     (("no", "Keep the file here (copy)"), ("yes", "Delete the file here (move)"))),
    ("overwrite", "If the server has the file", "Files with the same contents are never a problem",
     (("no", "Leave both and report it"), ("yes", "Replace the one on the server"))),
    ("existing", "Files that are there now", "Only matters for a folder that is new here",
     (("no", "Leave them alone"), ("yes", "Send them too"))),
    ("speed_limit", "Speed limit", "Such as 10 for 10 MiB/s, or 500K. Blank is unlimited", ()),
    ("wait", "Wait for changes", "Seconds that a file must stay the same before it is sent", ()),
    ("ignore", "Ignore", "Names with commas between them, such as *.part", ()),
)
NOTICE_FIELDS = (
    ("enabled", "Send email", "", (("no", "No"), ("yes", "Yes"))),
    ("sender", "From", "bbcp@example.com", ()),
    ("to", "To", "you@example.com, several with commas", ()),
    ("server", "Mail server", "smtp.example.com", ()),
    ("security", "Security", "Never falls back to an unprotected connection",
     tuple((value, {"None": "None, without login"}.get(value, value)) for value in SECURITY)),
    ("port", "Port", "Blank uses 587 for STARTTLS and 465 for TLS", ()),
    ("user", "Username", "Blank does not log in", ()),
    ("password", "Password", "Kept in a file that only you can read", ()),
    ("password_command", "Or command", "Prints the password, such as one for a password manager", ()),
    ("services", "Other services", "Addresses for Apprise, such as ntfy://my-topic", ()),
    ("when", "Report", "", tuple(zip(WHEN, ("Sent files and problems", "Only problems")))),
)
COLUMNS = (("Name", 130), ("Local folder", 190), ("Server", 230), ("Action", 70), ("Status", 260))


class Control:
    """The watched folders, as they are in the file and as the watcher says."""

    def __init__(self, servers=()):
        self.servers = servers
        self.reload()

    def reload(self):
        self.settings = WatchConfig(service.settings_folder() / "watch.conf")
        self.refresh()

    def refresh(self):
        self.state = service.status()

    @property
    def watches(self):
        return self.settings.watches

    @property
    def running(self):
        return self.state is not None

    @property
    def logins(self):
        """Saved sites, for choosing."""
        return list(dict.fromkeys(server.login for server in self.servers))

    @property
    def summary(self):
        if not self.running:
            return "The watcher is off. Nothing is sent until you start it."
        return next((self.state[name] for name in ("problem", "notice_problem") if self.state.get(name)),
                    "The watcher is on. It also works while this program is closed.")

    @property
    def bad(self):
        return self.running and bool(self.state.get("problem") or self.state.get("notice_problem"))

    def status(self, watch):
        if watch.paused:
            return "Paused"
        now = (self.state or {}).get("watches", {}).get(watch.key)
        if not now:
            return "Off" if not self.running else "Starting"
        current = self.state["current"]
        if current and current["watch"] == watch.key:
            parts = [current["state"] if current["fraction"] is None else f"{current['fraction']:.0%}", current["name"]]
            return "  ".join(part for part in parts if part)
        if now["problem"]:
            return f"Problem: {now['problem']}"
        return f"{now['waiting']} waiting, {format_size(now['size'])}" if now["waiting"] else "Watching"

    def cells(self, watch):
        return (watch.name, watch.folder, f"{watch.login}:{watch.remote}", "Move" if watch.move else "Copy", self.status(watch))

    def recent(self, limit=50):
        """What happened last, one line each, newest first."""
        path = service.state_folder() / "watch.db"
        events = []
        if path.exists():
            with suppress(sqlite3.Error):
                store = Store(path, read_only=True)
                try:
                    events = store.recent(limit)
                finally:
                    store.close()
        lines = []
        for event in events:
            if event["kind"] == "problem":
                lines.append(f"{clock(event['time'])}  Problem: {event['path'] or event['watch']}: {event['message']}")
            else:
                done = "Moved" if event["move"] else "Copied"
                lines.append(f"{clock(event['ended'])}  {done} {mail.title(event)}, {format_size(event['size'])} in "
                             f"{mail.duration(event['seconds'])}, to {event['login']}")
        return [mail.clean(line) for line in lines]

    # Changes

    def form(self, watch=None):
        if watch:
            return watch.form
        return {**BLANK_WATCH, "login": self.logins[0] if self.logins else ""}

    def save(self, watch, form):
        """Save a form, for a new folder if `watch` is None. Raises FieldError."""
        new = Watch.from_form({**form, "paused": "yes" if watch and watch.paused else "no"})
        if not new.path.is_dir():
            raise FieldError("folder", "This folder does not exist.")
        watches = [new if other is watch else other for other in self.watches]
        self.settings.update(watches=watches if watch else [*watches, new])
        return new

    def remove(self, watch):
        self.settings.update(watches=[other for other in self.watches if other is not watch])

    def toggle(self, watch):
        new = replace(watch, paused=not watch.paused)
        self.settings.update(watches=[new if other is watch else other for other in self.watches])
        return new

    def start(self):
        """Takes a moment. Raises OSError."""
        if not service.has_watchdog() and not (service.ROOT / ".venv" / "bin" / "python").exists():
            raise OSError("The watcher needs the Python package watchdog. Install it with your package manager, "
                          "such as python3-watchdog, or run “make watch-env”.")
        service.start()

    def stop(self):
        service.stop()

    def retry(self):
        service.retry()

    def notices(self):
        return self.settings.notices.form

    def check_notices(self, form):
        notices = Notices.from_form(form)
        try:
            services.check(notices.services)
        except ValueError as error:
            raise FieldError("services", str(error)) from error
        return notices

    def save_notices(self, form):
        self.settings.update(notices=self.check_notices(form))

    def test_notices(self, form):
        """Returns the work of sending a test, which takes a moment."""
        notices = self.check_notices(form)
        if not notices.enabled and not notices.services:
            raise ValueError("Turn on email or enter another service first.")

        def work():
            if notices.enabled:
                mail.send(notices, mail.example())
            if notices.services:
                services.send(notices, mail.example())
        return work


def clock(moment):
    return time.strftime("%b %d %H:%M", time.localtime(moment))
