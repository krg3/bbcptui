"""Watched folders and notification settings.

They are kept apart from the other settings, because the program that watches
reads them while the apps change theirs, and because only the owner may read
the file that can hold passwords.
"""

import configparser
import fnmatch
import hashlib
import os
import re
import shlex
import subprocess
import tempfile
from dataclasses import dataclass, fields, replace
from pathlib import Path

from .. import system
from ..preferences import FASTEST, HOME_PATH, NAME_PART, SLOWEST, FieldError, parse_speed

# Names that programs use for files they have not finished.
IGNORE = ("*.part", "*.partial", "*.crdownload", "*.download", "*.opdownload", "*.filepart", "*.tmp", "*.!ut", "~$*")
SECURITY = ("STARTTLS", "TLS", "None")
PORTS = {"STARTTLS": 587, "TLS": 465, "None": 25}
WHEN = ("All", "Problems")
ADDRESS = re.compile(r"[^\s@<>(),;:\"\[\]\\]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")


def printable(values):
    for name, value in values.items():
        if not value.isprintable():
            raise FieldError(name, "Only printable characters can be used here.")


def whole(field, text, default, lowest, highest):
    text = text.strip()
    if not text:
        return default
    if not text.isdecimal() or not lowest <= int(text) <= highest:
        raise FieldError(field, f"Enter a number from {lowest} to {highest}.")
    return int(text)


def one_of(field, text, choices, default):
    text = text.strip() or default
    for choice in choices:
        if choice.casefold() == text.casefold():
            return choice
    raise FieldError(field, f"Use one of {', '.join(choices)}.")


@dataclass(frozen=True)
class Watch:
    """A local folder whose new files go to a server.

    `login` finds the site, as in bookmarks.
    """

    name: str
    folder: str
    login: str
    remote: str
    # Delete files here after they arrived and were compared.
    move: bool = False
    # Replace files that the server has already. Otherwise they wait.
    overwrite: bool = False
    # Also send what was in the folder when it was first watched.
    existing: bool = False
    paused: bool = False
    # How many seconds a file must not change before it is sent.
    wait: int = 10
    # Bytes per second, or 0.
    speed_limit: int = 0
    ignore: tuple[str, ...] = IGNORE

    def __post_init__(self):
        printable({"name": self.name, "folder": self.folder, "login": self.login, "remote": self.remote,
                   "ignore": "".join(self.ignore)})
        if not self.name:
            raise FieldError("name", "Enter a name.")
        if not system.is_local_absolute(self.folder):
            raise FieldError("folder", f"Choose a folder. Its path starts with {system.LOCAL_START}.")
        if self.path in (Path("/"), Path.home()) or self.path.parent == self.path:
            raise FieldError("folder", "Choose a folder of its own, not your whole home folder or disk.")
        user, at, host = self.login.rpartition("@")
        if not NAME_PART.fullmatch(host) or at and not NAME_PART.fullmatch(user):
            raise FieldError("login", "Choose a site, or enter user@host.")
        if not self.remote.startswith("/") and not HOME_PATH.fullmatch(self.remote):
            raise FieldError("remote", "Enter a folder on the server that starts with / or ~.")
        if self.speed_limit and not SLOWEST <= self.speed_limit <= FASTEST:
            raise FieldError("speed_limit", "The speed limit can be from 1 KiB to 1 GiB per second.")

    @property
    def path(self):
        return Path(os.path.normpath(os.path.expanduser(self.folder)))

    @property
    def key(self):
        """Identifies what was sent already, also after a change of name."""
        return hashlib.sha256("\0".join((str(self.path), self.login, self.remote)).encode()).hexdigest()[:12]

    def ignores(self, name):
        return name.startswith(".") or any(fnmatch.fnmatch(name.lower(), pattern.lower()) for pattern in self.ignore)

    @classmethod
    def from_form(cls, form):
        """Make one from text, as in a form or a file."""
        form = {name: value.strip() for name, value in form.items()}
        try:
            speed = parse_speed(form["speed_limit"]) or 0
        except ValueError as error:
            raise FieldError("speed_limit", str(error)) from error
        folder = form["folder"].rstrip("/") or form["folder"]
        return cls(
            form["name"] or os.path.basename(folder), folder, form["login"], form["remote"],
            *(form[name] == "yes" for name in ("move", "overwrite", "existing", "paused")),
            whole("wait", form["wait"], 10, 2, 86400), speed,
            tuple(part.strip() for part in form["ignore"].split(",") if part.strip()),
        )

    @property
    def form(self):
        values = {field.name: getattr(self, field.name) for field in fields(self)}
        speed = self.speed_limit
        # Whole bytes survive in a file only with the unit that fits.
        exact = f"{speed >> 20}M" if speed % (1 << 20) == 0 else f"{speed / (1 << 10):.10g}K"
        return {**{name: ("yes" if value else "no") if isinstance(value, bool) else str(value)
                   for name, value in values.items()},
                "speed_limit": exact if speed else "", "ignore": ", ".join(self.ignore)}


BLANK_WATCH = {"name": "", "folder": "", "login": "", "remote": "", "move": "no", "overwrite": "no", "existing": "no",
               "paused": "no", "wait": "10", "speed_limit": "", "ignore": ", ".join(IGNORE)}


@dataclass(frozen=True)
class Notices:
    """How to tell the user what was sent: by email, and through other services."""

    # Whether to send mail.
    enabled: bool = False
    sender: str = ""
    to: tuple[str, ...] = ()
    server: str = ""
    # 0 is the usual one for the kind of security.
    port: int = 0
    security: str = "STARTTLS"
    user: str = ""
    password: str = ""
    # Prints the password, for those who keep it in a password manager.
    password_command: str = ""
    when: str = "All"
    # Addresses for Apprise, such as ntfy://topic. They can contain secrets.
    services: tuple[str, ...] = ()

    def __post_init__(self):
        printable({"services": "".join(self.services), "sender": self.sender, "to": "".join(self.to), "server": self.server, "user": self.user,
                   "password": self.password, "password_command": self.password_command})
        for address in self.services:
            if "://" not in address:
                raise FieldError("services", f"“{address}” is not the address of a service, such as ntfy://my-topic.")
        if self.sender and not ADDRESS.fullmatch(self.sender):
            raise FieldError("sender", "Enter one address, such as bbcp@example.com.")
        for address in self.to:
            if not ADDRESS.fullmatch(address):
                raise FieldError("to", f"“{address}” is not an email address. Put commas between several.")
        if self.server and not NAME_PART.fullmatch(self.server):
            raise FieldError("server", "Enter a hostname or IPv4 address, such as smtp.example.com.")
        if self.security == "None" and self.user:
            raise FieldError("security", "Logging in needs STARTTLS or TLS. Otherwise anyone on the way could read the password.")
        if self.password and self.password_command:
            raise FieldError("password_command", "Use either a password or a command that prints it.")
        if (self.password or self.password_command) and not self.user:
            raise FieldError("user", "Enter the username that belongs to the password.")
        if self.password_command:
            try:
                shlex.split(self.password_command)
            except ValueError as error:
                raise FieldError("password_command", f"This command cannot be read: {error}.") from error
        if self.enabled:
            for name, what in (("sender", "the address that mail comes from"), ("to", "the address that mail goes to"),
                               ("server", "the mail server")):
                if not getattr(self, name):
                    raise FieldError(name, f"Enter {what}.")

    @property
    def actual_port(self):
        return self.port or PORTS[self.security]

    def secret(self):
        if not self.password_command:
            return self.password
        result = subprocess.run(shlex.split(self.password_command), stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=30)
        if result.returncode or not result.stdout.strip():
            raise OSError(f"The command for the mail password failed: {result.stderr.strip() or 'it printed nothing'}")
        return result.stdout.splitlines()[0]

    @classmethod
    def from_form(cls, form):
        # Passwords can start or end with a space.
        form = {name: value if name == "password" else value.strip() for name, value in form.items()}
        return cls(
            form["enabled"] == "yes", form["sender"],
            tuple(part.strip() for part in form["to"].split(",") if part.strip()), form["server"],
            whole("port", form["port"], 0, 1, 65535), one_of("security", form["security"], SECURITY, "STARTTLS"),
            form["user"], form["password"], form["password_command"], one_of("when", form["when"], WHEN, "All"),
            tuple(form["services"].split()),
        )

    @property
    def form(self):
        return {"enabled": "yes" if self.enabled else "no", "sender": self.sender, "to": ", ".join(self.to),
                "server": self.server, "port": str(self.port or ""), "security": self.security, "user": self.user,
                "password": self.password, "password_command": self.password_command, "when": self.when,
                "services": " ".join(self.services)}


def check_overlap(watches):
    """Refuse folders that would take files from each other."""
    for at, watch in enumerate(watches):
        for other in watches[:at]:
            if watch.key == other.key:
                raise FieldError("folder", f"“{other.name}” already sends this folder there.")
            if watch.name.casefold() == other.name.casefold():
                raise FieldError("name", f"There is another watched folder called “{other.name}”.")
            here, there = Path(os.path.realpath(watch.path)), Path(os.path.realpath(other.path))
            if (watch.move or other.move) and (here == there or here in there.parents or there in here.parents):
                raise FieldError("folder", f"This overlaps with “{other.name}”. That only works if both copy.")


class WatchConfig:
    """Reads and writes the file. Raises ValueError or OSError for a bad one."""

    def __init__(self, path):
        self.path = Path(path)
        self.watches, self.notices = (), Notices()
        self.load()

    def load(self):
        # Passwords may contain any character, and so may folders.
        parser = configparser.ConfigParser(interpolation=None)
        try:
            with self.path.open(encoding="utf-8", errors="surrogateescape") as stream:
                parser.read_file(stream)
        except FileNotFoundError:
            self.watches, self.notices = (), Notices()
            return
        except configparser.Error as error:
            raise ValueError(f"Could not read {self.path}: {error}") from error
        try:
            watches = tuple(Watch.from_form({name: section.get(name, default) for name, default in BLANK_WATCH.items()})
                            for title, section in parser.items() if title.startswith("watch "))
            check_overlap(watches)
            section = parser["notifications"] if "notifications" in parser else {}
            notices = Notices.from_form({name: self.unquote(section.get(name, default)) if name == "password" else section.get(name, default)
                                   for name, default in Notices().form.items()})
        except FieldError as error:
            raise ValueError(f"{self.path}: {error.field}: {error}") from error
        self.watches, self.notices = watches, notices

    @staticmethod
    def unquote(text):
        return text[1:-1] if len(text) > 1 and text[0] == text[-1] == '"' else text

    def update(self, watches=None, notices=None):
        watches = self.watches if watches is None else tuple(watches)
        notices = self.notices if notices is None else notices
        check_overlap(watches)
        parser = configparser.ConfigParser(interpolation=None)
        # The file drops spaces at the ends of values.
        parser["notifications"] = {**notices.form, "password": f'"{notices.password}"' if notices.password else ""}
        for at, watch in enumerate(watches, 1):
            parser[f"watch {at}"] = watch.form
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # This file starts as readable for its owner only.
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", errors="surrogateescape", dir=self.path.parent,
                                         delete=False) as stream:
            temporary = Path(stream.name)
            try:
                parser.write(stream)
                stream.close()
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)
        self.watches, self.notices = watches, notices

    def set_paused(self, watch, paused):
        self.update(replace(other, paused=paused) if other is watch else other for other in self.watches)
