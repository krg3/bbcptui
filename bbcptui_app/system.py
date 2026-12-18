"""What differs on Windows, for the rest of the app.

Local paths are kept with forward slashes there, as C:/Users/kyle, so that the
code that splits and joins paths works the same as for servers. Windows takes
them as they are.
"""

import hashlib
import os
import re
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress

WINDOWS = os.name == "nt"

# How background programs start: in a group of their own, so that a copy and
# what it started can be paused or stopped together, and on Windows without a
# console window.
if WINDOWS:
    POPEN = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
else:
    POPEN = {"start_new_session": True}


def ssh_program():
    """bbcptui-ssh.exe, which bbcp runs as its ssh on Windows. It is next to
    the folder of the bundled Python."""
    return local_path(os.path.join(os.path.dirname(os.path.dirname(sys.executable)), "bbcptui-ssh.exe"))


def local_path(path):
    """A local path the way the app keeps it."""
    return path.replace("\\", "/") if WINDOWS else path


def is_root(path):
    """Whether a local path has no folder above it."""
    if WINDOWS:
        return len(path.rstrip("/")) <= 2 and path[1:2] == ":"
    return path == "/"


def drives():
    """The drives of a Windows computer, as C:/."""
    if not WINDOWS:
        return []
    import ctypes
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    return [f"{chr(65 + number)}:/" for number in range(26) if mask & (1 << number)]


def stop(process):
    """Pause a program and those it started. Raises ProcessLookupError if it has ended."""
    _note("Pausing", process)
    if WINDOWS:
        _each(process.pid, "NtSuspendProcess")
    else:
        os.killpg(process.pid, signal.SIGSTOP)


def _note(what, process):
    import logging
    logging.getLogger("bbcptui").debug("%s process %s", what, process.pid)


def resume(process):
    _note("Resuming", process)
    if WINDOWS:
        _each(process.pid, "NtResumeProcess")
    else:
        os.killpg(process.pid, signal.SIGCONT)


def kill(process):
    """End a program and those it started."""
    _note("Ending", process)
    if process.pid is None:
        # Not a program here, such as sshlib.RemoteProcess.
        process.kill()
    elif WINDOWS:
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, timeout=30,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        with suppress(OSError):
            process.kill()
    else:
        os.killpg(process.pid, signal.SIGKILL)


def _tree(root):
    """A process and all those below it, from a snapshot of the system."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    kernel = ctypes.windll.kernel32
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    children = {}
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            children.setdefault(entry.th32ParentProcessID, []).append(entry.th32ProcessID)
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    found, waiting = [], [root]
    while waiting:
        pid = waiting.pop()
        if pid not in found:
            found.append(pid)
            waiting.extend(children.get(pid, ()))
    return found


def _each(pid, call):
    """Suspend or resume every process of a tree."""
    import ctypes
    kernel, ntdll = ctypes.windll.kernel32, ctypes.windll.ntdll
    kernel.OpenProcess.restype = ctypes.c_void_p
    reached = False
    for number in _tree(pid):
        # PROCESS_SUSPEND_RESUME
        handle = kernel.OpenProcess(0x0800, False, number)
        if handle:
            getattr(ntdll, call)(ctypes.c_void_p(handle))
            kernel.CloseHandle(ctypes.c_void_p(handle))
            reached = True
    if not reached:
        raise ProcessLookupError(pid)


class Task:
    """Python work in a thread that looks like a Popen to the code that waits for it.

    The function gets an Event that is set when it should stop, and returns
    text for stdout. An exception goes to stderr and ends it with code 1.
    """

    pid = None

    def __init__(self, function, stdout, stderr):
        self.returncode = None
        self.stopped, self.done = threading.Event(), threading.Event()

        def work():
            try:
                text = function(self.stopped)
                if not self.stopped.is_set():
                    stdout.write(text.encode("utf-8", "surrogateescape"))
                    stdout.flush()
                self.returncode = -9 if self.stopped.is_set() else 0
            except Exception as error:  # noqa: BLE001 - reported like a failed program
                with suppress(OSError, ValueError):
                    stderr.write(f"{error}\n".encode("utf-8", "replace"))
                    stderr.flush()
                self.returncode = 1
            finally:
                self.done.set()

        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        return self.returncode if self.done.is_set() else None

    def wait(self, timeout=None):
        self.done.wait(timeout)
        return self.returncode

    def kill(self):
        self.stopped.set()
        self.done.wait(5)


def hash_files(folder, names, stopped=None):
    """Lines as sha256sum prints them, for files below a folder.

    The names are relative, with forward slashes, which is how the other side
    lists them too.
    """
    lines = []
    for name in names:
        digest = hashlib.sha256()
        with open(os.path.join(folder, name), "rb") as file:
            for block in iter(lambda: file.read(1 << 20), b""):
                if stopped is not None and stopped.is_set():
                    return ""
                digest.update(block)
        lines.append(f"{digest.hexdigest()}  {name}\n")
    return "".join(lines)


def find_files(folder, name):
    """The files in a folder and those below it, as `name/sub/file`, sorted
    like `LC_ALL=C sort`. Links are not followed, like find without -L."""
    found = []
    for parent, folders, files in os.walk(os.path.join(folder, name)):
        folders[:] = [entry for entry in folders if not os.path.islink(os.path.join(parent, entry))]
        relative = os.path.relpath(parent, folder).replace("\\", "/")
        found.extend(f"{relative}/{file}" for file in files if os.path.isfile(os.path.join(parent, file))
                     and not os.path.islink(os.path.join(parent, file)))
    return sorted(found, key=lambda path: path.encode("utf-8", "surrogateescape"))


DRIVE_PATH = re.compile(r"[A-Za-z]:/")


def is_local_absolute(path):
    """Whether a path typed for this computer is absolute, or starts at home."""
    path = local_path(path)
    return path.startswith(("/", "~")) or bool(WINDOWS and DRIVE_PATH.match(path))


# For messages about such paths.
LOCAL_START = "a drive such as C:/, or ~" if WINDOWS else "/ or ~"


def is_network_drive(path):
    """Windows: whether a folder is on a network share."""
    import ctypes
    path = local_path(path)
    if path.startswith("//"):
        return True
    # DRIVE_REMOTE
    return ctypes.windll.kernel32.GetDriveTypeW(path[:3]) == 4


def being_written(paths):
    """Windows: the files that some program has open for writing.

    Opening a file while allowing nobody else to write fails if somebody does.
    """
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.windll.kernel32
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                   wintypes.DWORD, wintypes.HANDLE]
    invalid = wintypes.HANDLE(-1).value
    found = set()
    for path in paths:
        # GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE, OPEN_EXISTING
        handle = kernel.CreateFileW(path, 0x80000000, 0x1 | 0x4, None, 3, 0, None)
        if handle == invalid:
            # ERROR_SHARING_VIOLATION
            if ctypes.GetLastError() == 32:
                found.add(path)
        else:
            kernel.CloseHandle(handle)
    return found


def program_of(pid):
    """Windows: the path of the program a process runs, or an empty text."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = wintypes.HANDLE
    # PROCESS_QUERY_LIMITED_INFORMATION
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(size.value)
        if not kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return ""
        return local_path(buffer.value)
    finally:
        kernel.CloseHandle(handle)


def send_request(folder, name):
    """Windows: ask the watcher to do something, by a file that it looks for.
    Signals do not exist there, and named events do not reach other sessions,
    such as one of SSH, or of another user switched to."""
    with open(os.path.join(folder, f"watch.{name}"), "w"):
        pass


def on_requests(folder, names, callback):
    """Windows: call callback(name) in a thread when send_request asks for it."""
    paths = {name: os.path.join(folder, f"watch.{name}") for name in names}
    for path in paths.values():
        # Left over from before this started.
        with suppress(FileNotFoundError):
            os.unlink(path)

    def look():
        while True:
            for name, path in paths.items():
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    continue
                except OSError:
                    # The file is still being written.
                    continue
                callback(name)
            time.sleep(0.5)

    threading.Thread(target=look, daemon=True).start()


def account():
    """Windows: the user, as COMPUTER\\user or DOMAIN\\user. Environment variables
    can be wrong, such as in SSH sessions."""
    import ctypes
    from ctypes import wintypes
    size = wintypes.ULONG(512)
    buffer = ctypes.create_unicode_buffer(size.value)
    # NameSamCompatible
    if ctypes.windll.secur32.GetUserNameExW(2, buffer, ctypes.byref(size)):
        return buffer.value
    return f"{os.environ.get('COMPUTERNAME', '')}\\{os.environ.get('USERNAME', '')}"


def lock(file):
    """Hold a lock on an open file while it stays open. False if another has it."""
    try:
        if WINDOWS:
            import msvcrt
            # Far past the content, which others still read. Windows locks
            # keep others from reading what they cover.
            file.seek(1 << 30)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            file.seek(0)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True
