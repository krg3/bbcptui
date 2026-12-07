import configparser
import os
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from .transfers import Location

THEMES = ("Blue", "Dracula", "Solarized")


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


@dataclass(frozen=True)
class Preferences:
    theme: str = "Blue"
    left_hidden: bool = False
    right_hidden: bool = False
    servers: tuple[Server, ...] = ()
    queue_visible: bool = True
    log_visible: bool = True
    remote_cache: bool = True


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
