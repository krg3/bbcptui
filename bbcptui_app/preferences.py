import configparser
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

import re

from .transfers import Location

THEMES = ("Blue", "Dracula", "Solarized")
FOLDER_MODES = ("Stream", "Per file")
VERIFY_MODES = ("Off", "In transit", "Full")
STREAM_COUNTS = (4, 8, 16, 32, 64)
LARGE_FILE_MIB = (1, 4, 16, 64, 256)
NAME_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
# Indexes of the server form fields, in display order.
USER_FIELD, HOST_FIELD, PATH_FIELD, NAME_FIELD = range(4)


def home_directory(user):
    return "/root" if user == "root" else f"/home/{user}"


def expand_remote_path(user, path):
    """Expand ~, ~/dir and ~name/dir using the conventional Linux home layout."""
    if not path.startswith("~"):
        return path
    head, separator, rest = path[1:].partition("/")
    owner = head or user
    if not owner or not NAME_PART.fullmatch(owner):
        return path
    return home_directory(owner) + (separator + rest if rest else "")


class ServerFieldError(ValueError):
    def __init__(self, field, message):
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class Server:
    name: str
    endpoint: str

    def __post_init__(self):
        if not self.name.strip() or not Location.parse(self.endpoint).host:
            raise ValueError("Enter a name and an endpoint such as user@host:/path")
        if any(not char.isprintable() for char in self.name + self.endpoint):
            raise ValueError("Server names and endpoints must be printable")

    @property
    def location(self):
        return Location.parse(self.endpoint)

    @property
    def form_values(self):
        """Return the form fields: username, host, path, display name."""
        location = self.location
        user, _, host = location.host.rpartition("@")
        return [user, host, location.path, self.name]

    @classmethod
    def from_form(cls, values):
        user, host, path, name = (value.strip() for value in values)
        if "@" in host and not user:
            # Accept user@host typed into the host field.
            user, _, host = host.rpartition("@")
        if "@" in user:
            raise ServerFieldError(USER_FIELD, "Enter only the username here. The server goes in the next field.")
        if user and not NAME_PART.fullmatch(user):
            raise ServerFieldError(USER_FIELD, "Usernames can contain letters, digits, '.', '_' and '-'.")
        if not host:
            raise ServerFieldError(HOST_FIELD, "Enter the server's hostname or IP address.")
        if ":" in host:
            raise ServerFieldError(HOST_FIELD, "Enter only the hostname or IPv4 address. The path goes in the next field.")
        if not NAME_PART.fullmatch(host):
            raise ServerFieldError(HOST_FIELD, "Hostnames can contain letters, digits, '.', '_' and '-'.")
        if not path:
            raise ServerFieldError(PATH_FIELD, "Enter the remote folder to open, such as /data/incoming.")
        if path.startswith("~") and not user and path[1:2] in ("", "/"):
            raise ServerFieldError(USER_FIELD, "Enter a username so ~ can be expanded, or use a full remote path.")
        path = expand_remote_path(user, path)
        if not path.startswith("/"):
            raise ServerFieldError(PATH_FIELD, "Use a full path that starts with / or ~, such as /data or ~/data.")
        for field, value in ((PATH_FIELD, path), (NAME_FIELD, name)):
            if not value.isprintable():
                raise ServerFieldError(field, "Fields can only contain printable characters.")
        endpoint = f"{user}@{host}:{path}" if user else f"{host}:{path}"
        return cls(name or host, endpoint)


@dataclass(frozen=True)
class Preferences:
    theme: str = "Blue"
    left_hidden: bool = False
    right_hidden: bool = False
    servers: tuple[Server, ...] = ()
    queue_visible: bool = True
    log_visible: bool = True
    remote_cache: bool = True
    folder_mode: str = "Stream"
    compression: bool = True
    verify: str = "In transit"
    streams: int = 32
    large_file_mib: int = 16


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
                Server(parser[section]["name"], parser[section]["endpoint"])
                for section in parser.sections() if section.startswith("server ")
            )
            self.preferences = Preferences(
                theme,
                parser.getboolean("preferences", "left_hidden", fallback=False),
                parser.getboolean("preferences", "right_hidden", fallback=False),
                servers,
                queue_visible=parser.getboolean("preferences", "queue_visible", fallback=True),
                log_visible=parser.getboolean("preferences", "log_visible", fallback=True),
                remote_cache=parser.getboolean("preferences", "remote_cache", fallback=Preferences.remote_cache),
                folder_mode=choice(parser, "folder_mode", FOLDER_MODES, Preferences.folder_mode),
                compression=parser.getboolean("preferences", "compression", fallback=Preferences.compression),
                verify=choice(parser, "verify", VERIFY_MODES, Preferences.verify),
                streams=stream_count(parser),
                large_file_mib=whole_number(parser, "large_file_mib", LARGE_FILE_MIB, Preferences.large_file_mib),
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
            "log_visible": str(preferences.log_visible).lower(),
            "remote_cache": str(preferences.remote_cache).lower(),
            "folder_mode": preferences.folder_mode,
            "compression": str(preferences.compression).lower(),
            "verify": preferences.verify,
            "streams": str(preferences.streams),
            "large_file_mib": str(preferences.large_file_mib),
        }
        for index, server in enumerate(preferences.servers, 1):
            parser[f"server {index}"] = {"name": server.name, "endpoint": server.endpoint}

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
