"""Remembers what was sent, so that a restart changes nothing."""

import json
import os
import sqlite3
import time

# A file that was there before and stays, one that was sent, and one that was
# sent and compared, and now only has to be deleted here.
KNOWN, SENT, ARRIVED = "known", "sent", "arrived"
KEEP_EVENTS = 1000


class Store:
    def __init__(self, path, read_only=False):
        path = os.path.abspath(path)
        if read_only:
            self.base = sqlite3.connect(f"file:{path.replace('%', '%25').replace('?', '%3f').replace('#', '%23')}?mode=ro", uri=True, timeout=5)
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        # Names of files are nobody else's business.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self.base = sqlite3.connect(path, timeout=10, isolation_level=None)
        # After a power failure, this must not have forgotten a file.
        self.base.execute("PRAGMA synchronous = FULL")
        self.base.executescript("""
            CREATE TABLE IF NOT EXISTS watches (watch TEXT PRIMARY KEY, inode INTEGER);
            CREATE TABLE IF NOT EXISTS files (watch TEXT, path BLOB, size INTEGER, modified INTEGER, state TEXT,
                                              PRIMARY KEY (watch, path));
            CREATE TABLE IF NOT EXISTS problems (watch TEXT, path BLOB, message TEXT, PRIMARY KEY (watch, path));
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, time REAL, event TEXT, pending INTEGER);
            CREATE INDEX IF NOT EXISTS waiting ON events (id) WHERE pending;
        """)

    def close(self):
        self.base.close()

    # Folders

    def inode(self, watch):
        """Identifies the folder that was watched, or None for a new one."""
        row = self.base.execute("SELECT inode FROM watches WHERE watch = ?", (watch,)).fetchone()
        return row and row[0]

    def set_inode(self, watch, inode):
        self.base.execute("INSERT OR REPLACE INTO watches VALUES (?, ?)", (watch, inode))

    def forget(self, keep):
        """Drop what belongs to folders that are not watched any more."""
        known = {row[0] for row in self.base.execute("SELECT watch FROM watches UNION SELECT watch FROM files")}
        for watch in known - set(keep):
            for table in ("watches", "files", "problems"):
                self.base.execute(f"DELETE FROM {table} WHERE watch = ?", (watch,))

    # Files

    def files(self, watch):
        return {os.fsdecode(path): (size, modified, state) for path, size, modified, state in
                self.base.execute("SELECT path, size, modified, state FROM files WHERE watch = ?", (watch,))}

    def put(self, watch, files, state):
        """Save pairs of a path and its size and time of change."""
        self.base.execute("BEGIN")
        self.base.executemany("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)",
                              [(watch, os.fsencode(path), size, modified, state) for path, (size, modified) in files])
        self.base.execute("COMMIT")

    def drop(self, watch, paths):
        self.base.execute("BEGIN")
        self.base.executemany("DELETE FROM files WHERE watch = ? AND path = ?", [(watch, os.fsencode(path)) for path in paths])
        self.base.execute("COMMIT")

    # Problems. Each is reported once.

    def problem(self, watch, path, message):
        """Returns whether this is news."""
        key = watch, os.fsencode(path)
        row = self.base.execute("SELECT message FROM problems WHERE watch = ? AND path = ?", key).fetchone()
        if row and row[0] == message:
            return False
        self.base.execute("INSERT OR REPLACE INTO problems VALUES (?, ?, ?)", (*key, message))
        return True

    def solved(self, watch, paths):
        self.base.executemany("DELETE FROM problems WHERE watch = ? AND path = ?", [(watch, os.fsencode(path)) for path in paths])

    # Events, for the list of recent transfers and for notices. `pending` has a
    # bit for every channel that has not reported an event yet.

    def add(self, event, pending):
        # Names that are not text survive as escapes.
        self.base.execute("INSERT INTO events (time, event, pending) VALUES (?, ?, ?)",
                          (time.time(), json.dumps(event), pending))
        self.base.execute("DELETE FROM events WHERE pending = 0 AND id <= (SELECT max(id) FROM events) - ?", (KEEP_EVENTS,))

    def unsent(self, channel):
        """Events that a channel has to report, oldest first, with their numbers."""
        return [(number, moment, json.loads(event)) for number, moment, event in
                self.base.execute("SELECT id, time, event FROM events WHERE pending AND pending & ? ORDER BY id", (channel,))]

    def reported(self, channel, numbers):
        self.base.executemany("UPDATE events SET pending = pending & ~? WHERE id = ?", [(channel, number) for number in numbers])

    def recent(self, limit=100):
        return [json.loads(row[0]) for row in
                self.base.execute("SELECT event FROM events ORDER BY id DESC LIMIT ?", (limit,))]
