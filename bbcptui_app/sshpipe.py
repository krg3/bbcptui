"""What bbcp runs instead of ssh on Windows, as bbcptui-ssh.exe.

It takes the parts of ssh's command line that bbcp and the app use:

    bbcptui-ssh [-x] [-a] [-4] [-p port] [-i key] [-l user] [-oOption=value]... host command...

and runs the command on the server with standard input and output connected,
like ssh. The server must be in known_hosts already: the app asks about it
when it connects.
"""

import os
import sys
import threading
import time

from . import debug, sshlib
from .debug import LOG

USAGE = "usage: bbcptui-ssh [-p port] [-i key] [-l user] [-oOption=value] host command..."


def parse(arguments):
    """The login, port, key, and command of an ssh command line."""
    port = key = user = None
    words = list(arguments)
    while words and words[0].startswith("-"):
        word = words.pop(0)
        if word in ("-x", "-a", "-4", "-6", "-T", "-q", "-n", "-C"):
            continue
        if word in ("-p", "-i", "-l", "-o") and not words:
            raise ValueError(USAGE)
        if word == "-p":
            port = words.pop(0)
        elif word == "-i":
            key = words.pop(0)
        elif word == "-l":
            user = words.pop(0)
        elif word.startswith("-o"):
            option, _, value = (word[2:] or words.pop(0)).partition("=")
            option = option.lower()
            if option == "port":
                port = value
            elif option == "identityfile":
                key = value
            elif option == "user":
                user = value
            # Others, such as BatchMode and ControlPath, need nothing here.
        else:
            raise ValueError(f"bbcptui-ssh does not know the option {word}")
    if not words:
        raise ValueError(USAGE)
    host = words.pop(0)
    if user and "@" not in host:
        host = f"{user}@{host}"
    return host, port, key, " ".join(words)


def main(arguments=None):
    if debug.requested():
        # Several run at once, so they share a file that is not rotated.
        debug.setup("ssh.log", rotate=False)
    arguments = sys.argv[1:] if arguments is None else arguments
    LOG.debug("bbcptui-ssh %s", " ".join(arguments))
    started = time.monotonic()
    try:
        host, port, key, command = parse(arguments)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 255
    try:
        transport = sshlib.connect(host, port, key)
        channel = transport.open_session(timeout=sshlib.CONNECT_SECONDS)
        if command:
            channel.exec_command(command)
        else:
            channel.invoke_shell()
    except OSError as error:
        LOG.warning("bbcptui-ssh to %s failed: %r", host, error)
        print(f"bbcptui-ssh: {error}", file=sys.stderr)
        return 255
    LOG.debug("Running on %s after %.2fs: %s", host, time.monotonic() - started, command)

    def feed():
        source = sys.stdin.buffer
        try:
            while True:
                data = source.read1(1 << 16) if hasattr(source, "read1") else source.read(1 << 16)
                if not data:
                    break
                channel.sendall(data)
        except OSError:
            pass
        finally:
            try:
                channel.shutdown_write()
            except (OSError, EOFError):
                pass

    threading.Thread(target=feed, daemon=True).start()
    out, err = sys.stdout.buffer, sys.stderr.buffer

    def errors():
        while True:
            data = channel.recv_stderr(1 << 16)
            if not data:
                break
            err.write(data)
            err.flush()

    reader = threading.Thread(target=errors, daemon=True)
    reader.start()
    try:
        while True:
            data = channel.recv(1 << 16)
            if not data:
                break
            out.write(data)
            out.flush()
    except OSError:
        pass
    reader.join(5)
    status = channel.recv_exit_status()
    LOG.debug("Exit %s after %.2fs: %s", status, time.monotonic() - started, command)
    transport.close()
    return status if 0 <= status < 256 else 255


if __name__ == "__main__":
    code = main()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    # Ending Python as usual would close standard input, which waits forever on
    # Windows while feed() still reads from it.
    os._exit(code)
