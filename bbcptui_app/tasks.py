import queue
import threading
from subprocess import SubprocessError

from .debug import LOG

ERRORS = (OSError, ValueError, SubprocessError)


class Tasks:
    """Runs slow work in threads and hands the results back to the interface."""

    def __init__(self):
        self.finished = queue.Queue()
        self.running = 0

    def start(self, work, done, failed):
        """Call `done(result)` or `failed(error)` from `poll`, never from a thread."""
        def run():
            try:
                result, callback = work(), done
            except ERRORS as error:
                LOG.debug("Task %s failed", getattr(work, "__qualname__", work), exc_info=True)
                result, callback = error, failed
            self.finished.put((callback, result))

        self.running += 1
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        while True:
            try:
                callback, result = self.finished.get_nowait()
            except queue.Empty:
                return
            self.running -= 1
            callback(result)
