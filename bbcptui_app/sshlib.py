"""SSH through paramiko, for Windows.

Windows has no ssh that can share one login between commands, so the app keeps
its own connection to each server here. It reads the same files as OpenSSH:
~/.ssh/config, ~/.ssh/known_hosts, and the keys in ~/.ssh, and it uses an SSH
agent if one runs (Windows' OpenSSH agent service or Pageant).

bbcp starts its programs on servers with an ssh command. On Windows that is
bbcptui-ssh.exe, which is sshpipe.py with the same connection code.
"""

import base64
import os
import shlex
import socket
import subprocess
import threading
import time
from contextlib import suppress
from pathlib import Path

import paramiko

from . import debug
from .debug import LOG

SSH_FOLDER = Path.home() / ".ssh"
KNOWN_HOSTS = SSH_FOLDER / "known_hosts"
# The keys OpenSSH tries when none is chosen, in its order.
DEFAULT_KEYS = ("id_ed25519", "id_ecdsa", "id_rsa")
CONNECT_SECONDS = 10
LOGIN_SECONDS = 30


def split_login(login):
    """user@host into its parts. The user is None if not given."""
    user, _, host = login.rpartition("@")
    return user or None, host


def settings(login, port=None, key=None):
    """Where to connect and as whom, with ~/.ssh/config like ssh."""
    user, alias = split_login(login)
    found = {}
    config = SSH_FOLDER / "config"
    if config.is_file():
        with suppress(OSError, paramiko.SSHException):
            found = paramiko.SSHConfig.from_path(str(config)).lookup(alias)
    keys = [Path(key).expanduser()] if key else [Path(path).expanduser() for path in found.get("identityfile", [])]
    return {
        "hostname": found.get("hostname", alias),
        "port": int(port or found.get("port", 22)),
        "user": user or found.get("user") or os.environ.get("USERNAME") or os.environ.get("USER") or "root",
        "keys": keys,
        # Only the chosen key, like IdentitiesOnly=yes.
        "only": bool(key),
        "alias": alias,
    }


def known_name(hostname, port):
    """How known_hosts names a server."""
    return hostname if port == 22 else f"[{hostname}]:{port}"


def fingerprint(key):
    digest = base64.b64encode(__import__("hashlib").sha256(key.asbytes()).digest()).decode().rstrip("=")
    kind = key.get_name().replace("ssh-", "").split("-")[0].upper()
    return f"{kind} SHA256:{digest}"


def host_key_problem(login, name, key, changed):
    """The question to ask about a key, as remote.HostKeyProblem."""
    from .remote import HostKeyProblem
    line = f"{name} {key.get_name()} {key.get_base64()}\n".encode()
    message = (f"The host key of {login} has changed. Somebody could be intercepting the connection" if changed
               else f"{login} is not known to SSH yet")
    return HostKeyProblem(login, message, fingerprint(key), line, changed, name, KNOWN_HOSTS)


def load_key(path):
    """A private key from a file, or OSError that says what to do."""
    if not path.is_file():
        raise OSError(f"The private key {path} does not exist")
    try:
        return paramiko.PKey.from_path(str(path))
    except paramiko.PasswordRequiredException as error:
        raise OSError(f"The private key {path} has a passphrase. Load it into an SSH agent first, such as the "
                      "OpenSSH Authentication Agent service of Windows, or Pageant") from error
    except (paramiko.SSHException, ValueError) as error:
        raise OSError(f"{path} is not a private key that can be used: {error}") from error


# What a server may sign with, for each type of key in known_hosts.
SIGNATURES = {"ssh-rsa": ("rsa-sha2-512", "rsa-sha2-256", "ssh-rsa")}


def known_keys(name):
    """The keys known_hosts has for a server, by type."""
    keys = paramiko.HostKeys()
    with suppress(FileNotFoundError):
        keys.load(str(KNOWN_HOSTS))
    found = keys.lookup(name)
    return dict(found) if found else {}


def handshake(login, found, timeout):
    """Connect and check the server's key, before logging in."""
    name = known_name(found["hostname"], found["port"])
    try:
        sock = socket.create_connection((found["hostname"], found["port"]), timeout=timeout)
    except OSError as error:
        raise OSError(f"Could not reach {found['hostname']} on port {found['port']}: {error}") from error
    transport = paramiko.Transport(sock)
    transport.banner_timeout = LOGIN_SECONDS
    known = known_keys(name)
    if known:
        # Ask for a type of key that is known, as OpenSSH does.
        offered = transport.get_security_options().key_types
        wanted = [kind for name_of_type in known for kind in SIGNATURES.get(name_of_type, (name_of_type,))]
        transport.get_security_options().key_types = [kind for kind in wanted if kind in offered] or offered
    try:
        transport.start_client(timeout=timeout)
    except (paramiko.SSHException, OSError, EOFError) as error:
        transport.close()
        raise OSError(f"SSH to {login} failed: {error or type(error).__name__}") from error
    key = transport.get_remote_server_key()
    if not known:
        transport.close()
        raise host_key_problem(login, name, key, False)
    if known.get(key.get_name()) != key:
        transport.close()
        raise host_key_problem(login, name, key, True)
    return transport


def connect(login, port=None, key=None, timeout=CONNECT_SECONDS):
    """Log in to a server with keys, as ssh would, and return the transport.
    Raises HostKeyProblem for an unknown or changed key, and OSError for anything else."""
    found = settings(login, port, key)
    LOG.debug("Connecting to %s: %s", login, found)
    keys = [load_key(path) for path in found["keys"] if path.is_file() or found["only"]]
    if not found["only"]:
        for name_of_key in DEFAULT_KEYS:
            path = SSH_FOLDER / name_of_key
            if path.is_file() and path not in found["keys"]:
                with suppress(OSError):
                    keys.append(load_key(path))
        try:
            agent = list(paramiko.Agent().get_keys())
            keys = agent + keys
            LOG.debug("The SSH agent has %d key(s)", len(agent))
        except (paramiko.SSHException, OSError) as error:
            LOG.debug("No SSH agent: %r", error)
    started = time.monotonic()
    transport = handshake(login, found, timeout)
    LOG.debug("Connected to %s:%s in %.2fs, host key %s", found["hostname"], found["port"], time.monotonic() - started,
              fingerprint(transport.get_remote_server_key()))
    for offered in keys:
        try:
            transport.auth_publickey(found["user"], offered)
        except (paramiko.AuthenticationException, paramiko.SSHException) as error:
            LOG.debug("Key %s refused for %s: %r", fingerprint(offered), found["user"], error)
        if transport.is_authenticated():
            LOG.debug("Logged in as %s with key %s", found["user"], fingerprint(offered))
            break
    if not transport.is_authenticated():
        transport.close()
        chosen = f" with the private key {found['keys'][0]}" if found["only"] else ""
        if not keys:
            raise OSError(f"There is no SSH key to log in to {login} with. Make one with “SSH Keys…”")
        raise OSError(f"{found['user']}@{found['hostname']} does not accept the login{chosen}. Put your key on the "
                      "server with “SSH Keys…”, or check the user name")
    transport.set_keepalive(15)
    return transport


class Result(subprocess.CompletedProcess):
    pass


def collect(channel, stdin, stdout, stderr, deadline=None, stopped=None):
    """Feed a channel and copy its output until it ends. Returns its exit status."""
    if stdin:
        channel.sendall(stdin)
    channel.shutdown_write()
    while True:
        busy = False
        while channel.recv_ready():
            stdout.write(channel.recv(1 << 16))
            busy = True
        while channel.recv_stderr_ready():
            stderr.write(channel.recv_stderr(1 << 16))
            busy = True
        # The end of the output counts, not the exit status: a server can send
        # that before the last of a long output, which would be cut off.
        if channel.eof_received and not channel.recv_ready() and not channel.recv_stderr_ready():
            # It comes with the end, or the channel closes without one.
            return channel.recv_exit_status()
        if channel.closed and not busy:
            return channel.recv_exit_status() if channel.exit_status_ready() else 255
        if stopped is not None and stopped.is_set():
            channel.close()
            return -9
        if deadline is not None and time.monotonic() > deadline:
            channel.close()
            raise subprocess.TimeoutExpired("ssh", 0)
        if not busy:
            time.sleep(0.005)


class Sink:
    """Collects bytes, as the file objects that collect() writes to."""

    def __init__(self):
        self.parts = []

    def write(self, data):
        self.parts.append(data)

    def value(self):
        return b"".join(self.parts)


class RemoteProcess:
    """A command on a server that runs in the background, like a Popen."""

    pid = None

    def __init__(self, connections, host, script, stdin, stdout, stderr):
        self.returncode = None
        self.stopped = threading.Event()
        self.done = threading.Event()
        channel = connections.channel(host)
        channel.exec_command("sh -c " + shlex.quote(script))

        def work():
            try:
                self.returncode = collect(channel, stdin, stdout, stderr, stopped=self.stopped)
            except (OSError, EOFError, paramiko.SSHException) as error:
                with suppress(OSError, ValueError):
                    stderr.write(f"\n{error}\n".encode())
                self.returncode = 255
            finally:
                with suppress(OSError, ValueError):
                    stdout.flush()
                    stderr.flush()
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


class PythonConnections:
    """Shared logins, as remote.SharedConnections, through paramiko."""

    def __init__(self):
        self.hosts = {}
        self.ports = {}
        self.keys = {}
        self.clients = {}
        # Windows reaches its agent by itself, so this stays blank.
        self.agent = ""
        self.lock = threading.Lock()
        self.opening = {}

    def use(self, server):
        self.ports[server.login] = server.port
        self.keys[server.login] = server.key

    def key(self, host):
        chosen = self.keys.get(host)
        return Path(chosen).expanduser() if chosen else None

    @property
    def agent_socket(self):
        return None

    def options(self, host):
        """For bbcptui-ssh.exe, which takes these like ssh."""
        options = []
        if self.ports.get(host):
            options.append(f"-oPort={self.ports[host]}")
        if self.key(host):
            options += [f"-oIdentityFile={self.key(host)}", "-oIdentitiesOnly=yes"]
        return options

    def open(self, host):
        with self.lock:
            opening = self.opening.setdefault(host, threading.Lock())
        with opening:
            settings_now = self.ports.get(host), self.keys.get(host)
            client = self.clients.get(host)
            if client and self.hosts.get(host) == settings_now and client.is_active():
                return
            if client:
                LOG.debug("Connecting to %s again: %s", host, "settings changed" if client.is_active() else "connection lost")
                client.close()
            self.clients[host] = connect(host, *settings_now)
            self.hosts[host] = settings_now

    def channel(self, host):
        self.open(host)
        return self.clients[host].open_session(timeout=CONNECT_SECONDS)

    def run(self, host, script, stdin=b"", timeout=10):
        """Run a shell script on a server, as subprocess.run would."""
        started = time.monotonic()
        try:
            channel = self.channel(host)
            channel.exec_command("sh -c " + shlex.quote(script))
            stdout, stderr = Sink(), Sink()
            code = collect(channel, stdin, stdout, stderr, None if timeout is None else time.monotonic() + timeout)
        except (paramiko.SSHException, EOFError) as error:
            debug.command(f"ssh {host}", script, started=started, error=error)
            raise OSError(f"SSH to {host} failed: {error or type(error).__name__}") from error
        except (OSError, subprocess.SubprocessError) as error:
            debug.command(f"ssh {host}", script, started=started, error=error)
            raise
        result = Result(["ssh", host], code, stdout.value(), stderr.value())
        debug.command(f"ssh {host}", script, result, started)
        return result

    def start(self, host, script, stdin, stdout, stderr):
        debug.command(f"ssh {host}", script)
        return RemoteProcess(self, host, script, stdin, stdout, stderr)

    def put(self, host, local, remote, timeout=180):
        LOG.debug("sftp %s: %s to %s", host, local, remote)
        self.open(host)
        try:
            with paramiko.SFTPClient.from_transport(self.clients[host]) as sftp:
                sftp.get_channel().settimeout(timeout)
                sftp.put(str(local), remote)
        except (OSError, EOFError, paramiko.SSHException) as error:
            raise OSError(f"SFTP upload failed: {error or type(error).__name__}") from error

    def control(self, host, command):
        client = self.clients.pop(host, None)
        self.hosts.pop(host, None)
        if client:
            client.close()

    def close(self, host=None):
        for name in [host] if host else list(self.clients):
            self.control(name, "exit")


def forget_host(path, name):
    """Remove a server's keys from known_hosts, keeping the old file as .old."""
    if not path.exists():
        return
    lines = path.read_bytes().splitlines(keepends=True)
    keys = paramiko.HostKeys()
    kept = []
    for line in lines:
        fields = line.split()
        names = fields[0].decode(errors="replace").split(",") if fields else []
        hashed = names and names[0].startswith("|1|")
        matches = name in names or (hashed and keys.hash_host(name, names[0]) == names[0])
        if not matches:
            kept.append(line)
    old = path.with_name(path.name + ".old")
    with suppress(FileNotFoundError):
        old.unlink()
    path.rename(old)
    path.write_bytes(b"".join(kept))


def install_key(login, port, public_key, password):
    """Add a public key to a server's authorized_keys, logging in with a password once."""
    found = settings(login, port)
    LOG.debug("Putting a key on %s: %s", login, found)
    transport = handshake(login, found, CONNECT_SECONDS)
    try:
        try:
            transport.auth_password(found["user"], password)
        except paramiko.BadAuthenticationType:
            # Servers that ask questions instead take the password as the answer.
            transport.auth_interactive_dumb(found["user"], lambda title, text, prompts: [password] * len(prompts))
    except (paramiko.AuthenticationException, paramiko.SSHException) as error:
        transport.close()
        raise OSError(f"{found['user']}@{found['hostname']} did not accept the password") from error
    line = public_key.strip()
    script = ('umask 077 && mkdir -p "$HOME/.ssh" && touch "$HOME/.ssh/authorized_keys" && '
              f'(grep -qxF {shlex.quote(line)} "$HOME/.ssh/authorized_keys" || '
              f'printf "%s\\n" {shlex.quote(line)} >> "$HOME/.ssh/authorized_keys")')
    try:
        channel = transport.open_session(timeout=CONNECT_SECONDS)
        channel.exec_command("sh -c " + shlex.quote(script))
        errors = Sink()
        code = collect(channel, b"", Sink(), errors, time.monotonic() + 30)
    finally:
        transport.close()
    if code:
        raise OSError(f"Could not add the key on {login}: {errors.value().decode(errors='replace').strip()}")


def new_key(path, comment, passphrase=""):
    """Make an Ed25519 key pair at path and path.pub. Returns the public line."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    path = Path(path)
    if path.exists() or path.with_suffix(path.suffix + ".pub").exists():
        raise FileExistsError(f"{path} exists already")
    key = Ed25519PrivateKey.generate()
    encryption = (serialization.BestAvailableEncryption(passphrase.encode()) if passphrase
                  else serialization.NoEncryption())
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, encryption)
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    line = f"{public.decode()} {comment}".strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(path.parent, 0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as file:
        file.write(private)
    Path(str(path) + ".pub").write_text(line + "\n")
    return line


def public_line(path):
    """The public key that goes with a private key file."""
    pub = Path(str(path) + ".pub")
    if pub.is_file():
        return pub.read_text().strip()
    key = load_key(Path(path))
    return f"{key.get_name()} {key.get_base64()}"
