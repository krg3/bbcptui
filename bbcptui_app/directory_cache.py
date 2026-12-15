from collections import OrderedDict
from time import monotonic


class DirectoryCache:
    """Remote listings from this session."""

    max_entries = 128
    lifetime = 300

    def __init__(self, enabled):
        self.enabled = enabled
        self.listings = OrderedDict()

    def set_enabled(self, enabled):
        self.enabled = enabled
        if not enabled:
            self.listings.clear()

    def get(self, location):
        moment, entries = self.listings.get(location, (0, None))
        return entries if entries is not None and monotonic() - moment < self.lifetime else None

    def put(self, location, entries):
        if not self.enabled:
            return
        self.listings[location] = monotonic(), entries
        self.listings.move_to_end(location)
        if len(self.listings) > self.max_entries:
            self.listings.popitem(last=False)

    def invalidate(self, location, recursive=False):
        self.listings.pop(location, None)
        if recursive:
            prefix = location.path.rstrip("/") + "/"
            for cached in tuple(self.listings):
                if cached.host == location.host and cached.path.startswith(prefix):
                    del self.listings[cached]
