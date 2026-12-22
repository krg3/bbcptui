import configparser
import os
import re
import tempfile
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from . import system
from .transfers import Location

THEMES = ("Blue", "Dracula", "Solarized")
FOLDER_MODES = ("Stream", "Per file")
VERIFY_MODES = ("Off", "In transit", "Full")
# Most streams to use. bbcp finds the best number up to this by itself if both
# hosts have version 2 of its protocol.
STREAM_COUNTS = (4, 8, 16, 32, 64)
LARGE_FILE_MIB = (1, 4, 16, 64, 256)
# The limits that bbcp accepts.
SLOWEST, FASTEST = 1 << 10, 1 << 30
NAME_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
# Folders on a server that only it can expand.
HOME_PATH = re.compile(r"~[A-Za-z0-9_.-]*(/.*)?")


def parse_speed(text):
    """Read bytes per second, where a number alone means MiB. Blank is None."""
    text = text.strip()
    if not text:
        return None
    match = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s*(?:([kmg])(?:i?b)?)?(?:/s)?", text, re.IGNORECASE)
    if not match:
        raise ValueError("Enter a speed such as 10 for 10 MiB per second, 500K, or 1.5M")
    unit = {"k": 1 << 10, "m": 1 << 20, "g": 1 << 30}[(match[2] or "m").lower()]
    speed = int(float(match[1].replace(",", ".")) * unit)
    if not SLOWEST <= speed <= FASTEST:
        raise ValueError("The speed limit can be from 1 KiB to 1 GiB per second")
    return speed


class FieldError(ValueError):
    """A problem with one field of a form."""

    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class Server:
    name: str
    host: str
    user: str = ""
    port: int | None = None
    remote: str = ""
    local: str = ""
    comment: str = ""
    # A private key file. Blank leaves the choice to SSH.
    key: str = ""

    def __post_init__(self):
        for field in ("name", "host", "user", "remote", "local", "comment", "key"):
            value = getattr(self, field)
            if any(not char.isprintable() for char in value):
                raise FieldError(field, "Only printable characters can be used here.")
        if not self.host:
            raise FieldError("host", "Enter the server's hostname or IP address.")
        if "@" in self.host:
            raise FieldError("host", "Enter only the hostname here. The username has its own field.")
        if not NAME_PART.fullmatch(self.host):
            raise FieldError("host", "Use a hostname or IPv4 address.")
        if self.user and not NAME_PART.fullmatch(self.user):
            raise FieldError("user", "Use letters, digits, '.', '_' and '-'.")
        if self.port is not None and not 1 <= self.port <= 65535:
            raise FieldError("port", "Ports are 1 to 65535.")
        if self.remote and not self.remote.startswith("/") and not HOME_PATH.fullmatch(self.remote):
            raise FieldError("remote", "Start with / or ~, or leave this blank.")
        if self.local and not system.is_local_absolute(self.local):
            raise FieldError("local", f"Start with {system.LOCAL_START}, or leave this blank.")
        if self.key and not system.is_local_absolute(self.key):
            raise FieldError("key", f"Start with {system.LOCAL_START}, or leave this blank.")

    def check_against(self, others):
        """Refuse another way to reach a login that a site already has.

        Transfers and bookmarks identify a site by its login alone.
        """
        for other in others:
            for field, what in (("port", "port"), ("key", "private key")):
                if other.login == self.login and getattr(other, field) != getattr(self, field):
                    raise FieldError(field, f"“{other.name}” has the same login with another {what}.")

    @property
    def login(self):
        return f"{self.user}@{self.host}" if self.user else self.host

    @property
    def address(self):
        return f"{self.login}:{self.port}" if self.port else self.login

    @classmethod
    def from_form(cls, values):
        values = {key: value.strip() for key, value in values.items()}
        if not values["user"] and values["host"].count("@") == 1:
            # Accept user@host typed into the host field.
            values["user"], values["host"] = values["host"].split("@")
        port = values["port"]
        if port and not port.isdecimal():
            raise FieldError("port", "Enter a number, or leave this blank for SSH's default.")
        return cls(**{**values, "port": int(port) if port else None, "name": values["name"] or values["host"]})

    @property
    def form(self):
        return {field.name: str(getattr(self, field.name) or "") for field in fields(self)}

    @classmethod
    def from_section(cls, section):
        if "endpoint" in section:
            # Versions before 1.7 kept the login and folder in one value.
            location = Location.parse(section["endpoint"])
            if not location.host:
                raise ValueError(f"Invalid endpoint in [{section.name}]")
            user, _, host = location.host.rpartition("@")
            return cls(section["name"], host, user, remote=location.path)
        return cls.from_form({field.name: section.get(field.name, "") for field in fields(cls)})


@dataclass(frozen=True)
class Bookmark:
    """A pair of folders. `login` is blank if it only has a local one."""

    name: str
    local: str
    login: str = ""
    remote: str = ""

    def __post_init__(self):
        if not self.name.strip():
            raise ValueError("Enter a name for the bookmark")
        if any(not char.isprintable() for char in self.name + self.local + self.login + self.remote):
            raise ValueError("Bookmarks can only contain printable characters")

    @classmethod
    def from_section(cls, section):
        return cls(**{field.name: section.get(field.name, "") for field in fields(cls)})


@dataclass(frozen=True)
class Preferences:
    theme: str = "Blue"
    left_hidden: bool = False
    right_hidden: bool = False
    servers: tuple[Server, ...] = ()
    bookmarks: tuple[Bookmark, ...] = ()
    queue_visible: bool = True
    start_at_once: bool = True
    remote_cache: bool = True
    folder_mode: str = "Stream"
    compression: bool = True
    verify: str = "In transit"
    # The most. With protocol 2, bbcp finds the best number up to this.
    streams: int = 64
    large_file_mib: int = 16
    agent_socket: str = ""
    limit_speed: bool = False
    # Bytes per second, kept while the limit is off.
    speed_limit: int = 10 << 20
    # See debug.py.
    debug_log: bool = False

    def __post_init__(self):
        if self.agent_socket and (not self.agent_socket.startswith(("/", "~")) or not self.agent_socket.isprintable()):
            raise ValueError("The SSH agent socket has to be a path that starts with / or ~")
        if not SLOWEST <= self.speed_limit <= FASTEST:
            raise ValueError("The speed limit can be from 1 KiB to 1 GiB per second")


def choice(parser, key, choices, default):
    value = parser.get("preferences", key, fallback=default).strip()
    for option in choices:
        if value.casefold() == option.casefold():
            return option
    raise ValueError(f"Unknown {key} {value!r}; use one of {', '.join(choices)}")


def whole_number(parser, key, choices, default):
    value = parser.getint("preferences", key, fallback=default)
    if value not in choices:
        raise ValueError(f"Unknown {key} {value}; use one of {', '.join(map(str, choices))}")
    return value


def stream_count(parser):
    return whole_number(parser, "streams", STREAM_COUNTS, Preferences.streams)


class Config:
    def __init__(self, path):
        self.path = path
        self.preferences = Preferences()
        self.error = ""
        self.read_only = False
        parser = configparser.ConfigParser(interpolation=None)
        try:
            with path.open(encoding="utf-8") as stream:
                parser.read_file(stream)
        except FileNotFoundError:
            try:
                self.update()
            except OSError as error:
                self.error = f"Could not create {path}: {error}"
            return
        except (OSError, ValueError, configparser.Error) as error:
            self.load_error(error)
            return

        try:
            theme = parser.get("preferences", "theme", fallback="Blue").strip().title()
            if theme not in THEMES:
                raise ValueError(f"Unknown theme {theme!r}")
            servers = tuple(
                Server.from_section(parser[section])
                for section in parser.sections() if section.startswith("server ")
            )
            bookmarks = tuple(
                Bookmark.from_section(parser[section])
                for section in parser.sections() if section.startswith("bookmark ")
            )
            self.preferences = Preferences(
                theme,
                parser.getboolean("preferences", "left_hidden", fallback=False),
                parser.getboolean("preferences", "right_hidden", fallback=False),
                servers,
                bookmarks,
                queue_visible=parser.getboolean("preferences", "queue_visible", fallback=True),
                start_at_once=parser.getboolean("preferences", "start_at_once", fallback=True),
                remote_cache=parser.getboolean("preferences", "remote_cache", fallback=Preferences.remote_cache),
                folder_mode=choice(parser, "folder_mode", FOLDER_MODES, Preferences.folder_mode),
                compression=parser.getboolean("preferences", "compression", fallback=Preferences.compression),
                verify=choice(parser, "verify", VERIFY_MODES, Preferences.verify),
                streams=stream_count(parser),
                large_file_mib=whole_number(parser, "large_file_mib", LARGE_FILE_MIB, Preferences.large_file_mib),
                agent_socket=parser.get("preferences", "agent_socket", fallback="").strip(),
                limit_speed=parser.getboolean("preferences", "limit_speed", fallback=False),
                speed_limit=parser.getint("preferences", "speed_limit", fallback=Preferences.speed_limit),
                debug_log=parser.getboolean("preferences", "debug_log", fallback=False),
            )
        except (KeyError, ValueError, configparser.Error) as error:
            self.load_error(error)

    def load_error(self, error):
        self.read_only = True
        self.error = f"Could not load {self.path}: {error}"

    def update(self, **changes):
        if self.read_only:
            raise OSError(f"Fix {self.path} and restart before saving preferences")
        preferences = replace(self.preferences, **changes)
        parser = configparser.ConfigParser(interpolation=None)
        parser["preferences"] = {
            "theme": preferences.theme,
            "left_hidden": str(preferences.left_hidden).lower(),
            "right_hidden": str(preferences.right_hidden).lower(),
            "queue_visible": str(preferences.queue_visible).lower(),
            "start_at_once": str(preferences.start_at_once).lower(),
            "remote_cache": str(preferences.remote_cache).lower(),
            "folder_mode": preferences.folder_mode,
            "compression": str(preferences.compression).lower(),
            "verify": preferences.verify,
            "streams": str(preferences.streams),
            "large_file_mib": str(preferences.large_file_mib),
            "agent_socket": preferences.agent_socket,
            "limit_speed": str(preferences.limit_speed).lower(),
            "speed_limit": str(preferences.speed_limit),
            "debug_log": str(preferences.debug_log).lower(),
        }
        for index, server in enumerate(preferences.servers, 1):
            parser[f"server {index}"] = server.form
        for index, bookmark in enumerate(preferences.bookmarks, 1):
            parser[f"bookmark {index}"] = asdict(bookmark)

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.path.parent, delete=False,
        ) as stream:
            temporary = Path(stream.name)
            try:
                parser.write(stream)
                stream.close()
                os.replace(temporary, self.path)
            finally:
                temporary.unlink(missing_ok=True)
        self.preferences = preferences
