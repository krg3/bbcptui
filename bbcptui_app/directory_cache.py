from collections import OrderedDict
from time import monotonic

from .transfers import Entry, Location


class DirectoryCache:
    """Session cache for successful remote listings."""

    max_entries = 128
    lifetime = 300

    def __init__(self, enabled):
        self.enabled = enabled
        self.listings: OrderedDict[Location, tuple[float, list[Entry]]] = OrderedDict()

    def set_enabled(self, enabled):
        self.enabled = enabled
        if not enabled:
            self.listings.clear()

    def list_entries(self, location, refresh=False):
        if not self.enabled or not location.host:
            return location.list_entries(), False

        cached = self.listings.pop(location, None)
        if not refresh and cached and monotonic() - cached[0] < self.lifetime:
            self.listings[location] = cached
            return cached[1], True

        entries = location.list_entries()
        self.listings[location] = (monotonic(), entries)
        if len(self.listings) > self.max_entries:
            self.listings.popitem(last=False)
        return entries, False

    def invalidate(self, location, recursive=False):
        self.listings.pop(location, None)
        if recursive and location.host:
            prefix = location.path.rstrip("/") + "/"
            for cached in tuple(self.listings):
                if cached.host == location.host and cached.path.startswith(prefix):
                    del self.listings[cached]
