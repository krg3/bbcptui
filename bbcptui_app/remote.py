import hashlib
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from pathlib import Path

from . import debug, system

SSH_OPTIONS = [
    "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=10",
]
# The protocol version, which peers compare, and for builds of bbcp-rs the
# bbcptui release they come from: 17.12.00.00.0.3-2.6+1.
VERSION = re.compile(r"(\d{2}\.\d{2}\.\d{2}\.\d{2}(?:\.\d+)*)(?:-(\d+(?:\.\d+)*)(?:\+(\d+))?)?")
# The protocol version of bbcp-rs. Builds from before releases were tracked
# have only this.
RUST_ENGINE = "17.12.00.00.0.3"
# Next to ~/.bbcp, the SHA-256 of the copy this app put there, so that a copy
# that has changed since is noticed. `sha256sum -c` reads it too.
RECORD = ".bbcp.sha256"
# Prints the SHA-256 of a file on a server, or nothing without a tool for it.
# It reads the file from standard input, since sha256sum marks unusual names.
DIGEST = ("{ sha256sum || shasum -a 256 || openssl dgst -sha256 -r; } <\"$1\" 2>/dev/null "
          "| awk 'NR == 1 { print $1 }'")


def version_key(version):
    """Higher is newer. None for text that is not a version."""
    match = VERSION.fullmatch(version or "")
    if not match:
        return None
    numbers = lambda text: tuple(map(int, text.split("."))) if text else ()
    return numbers(match[1]), numbers(match[2]), int(match[3] or 0)


def describe(version):
    """A version as people would say it."""
    match = VERSION.fullmatch(version or "")
    if match and match[2]:
        return match[2] + (f"+{match[3]}" if match[3] else "")
    if match and match[1] == RUST_ENGINE:
        return "an early build without a release number"
    return version or "an unknown version"


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()
ARCHITECTURES = {"amd64": "x86_64", "arm64": "aarch64"}
# Static builds that run on any Linux server, from `make remote-bbcp`.
REMOTE_BUILDS = Path(__file__).resolve().parent.parent / "remote-bbcp"


def architecture(machine):
    return ARCHITECTURES.get(machine, machine)


# Paths that ssh and bbcp take as they are. Both split others at spaces.
PLAIN_PATH = re.compile(r"[A-Za-z0-9_./@+,=-]+")


def check_key(path):
    """Raise OSError if a private key cannot be used, and say what to do."""
    if not path.is_file():
        raise OSError(f"The private key {path} does not exist")
    try:
        with path.open("rb") as file:
            start = file.read(4096)
    except PermissionError as error:
        raise OSError(f"You have no permission to read the private key {path}") from error
    if start.startswith((b"ssh-", b"ecdsa-", b"sk-")):
        raise OSError(f"{path} is a public key. Choose the private one, which usually has the same name without .pub")
    if start.startswith(b"PuTTY-User-Key-File"):
        raise OSError(f"{path} is in PuTTY's format. Convert it with: "
                      f"puttygen {shlex.quote(str(path))} -O private-openssh -o {shlex.quote(str(path.with_suffix('')))}")
    if b"PRIVATE KEY" not in start:
        raise OSError(f"{path} is not a private key for SSH")
    if not system.WINDOWS and path.stat().st_mode & 0o077:
        # ssh ignores such keys and only reports that the login failed.
        raise OSError(f"Other users can read the private key {path}, so SSH refuses to use it. "
                      f"Protect it with: chmod 600 {shlex.quote(str(path))}")


class HostKeyProblem(OSError):
    """A server that SSH does not know, or that has another key than before."""

    def __init__(self, host, message, fingerprints="", lines=b"", changed=False, name="", path=None):
        super().__init__(message)
        self.host, self.fingerprints, self.lines, self.changed = host, fingerprints, lines, changed
        # Where the keys are kept, and the name of the server there.
        self.name, self.path = name, path

    @property
    def question(self):
        if self.changed:
            return (
                f"WARNING: {self.host} has a different host key than before.\n\n"
                "Somebody could be intercepting the connection. It is also normal after a server was reinstalled. "
                "If you did not expect this, cancel and ask whoever runs the server.\n\n"
                f"The key it has now:\n{self.fingerprints}\n\nReplace the saved key with this one?")
        return (f"{self.host} is not known to SSH yet, so there is no proof that this is the right server.\n\n"
                f"Its host key:\n{self.fingerprints}\n\n"
                "If you can, compare it with what the server's administrator says. Trust this server from now on?")

    def trust(self):
        """Save the key that was shown, for every program that uses SSH."""
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.changed and system.WINDOWS:
            from .sshlib import forget_host
            forget_host(self.path, self.name)
        elif self.changed:
            # This keeps a copy with .old at the end.
            result = subprocess.run(["ssh-keygen", "-R", self.name, "-f", str(self.path)], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=10)
            if result.returncode:
                raise OSError(command_error(result))
        before = self.path.read_bytes() if self.path.exists() else b""
        with open(self.path, "ab") as file:
            file.write((b"\n" if before and not before.endswith(b"\n") else b"") + self.lines)


def explain_refusal(path, agent_socket=None):
    """Why a server may have refused a login with this key."""
    environment = {**os.environ, **({"SSH_AUTH_SOCK": str(agent_socket)} if agent_socket else {})}

    def output(*command):
        with suppress(OSError, subprocess.SubprocessError):
            return subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10,
                                  env=environment)
        return None

    unlocked = output("ssh-keygen", "-y", "-P", "", "-f", str(path))
    if unlocked and unlocked.returncode and "passphrase" in unlocked.stderr.lower():
        fingerprint, agent = output("ssh-keygen", "-l", "-f", str(path)), output("ssh-add", "-l")
        known = fingerprint and agent and not fingerprint.returncode and fingerprint.stdout.split()[1] in agent.stdout
        if not known:
            return (f"The private key {path} has a passphrase. Unlock it in a terminal first with: "
                    f"ssh-add {shlex.quote(str(path))}")
    return f"The server does not accept the private key {path} for this user"


class SharedConnections:
    """One ssh connection per host, shared by every command the app runs there.

    Logging in takes several round trips, which is most of the wait on a
    distant server. Commands that find no shared connection make their own.
    """

    def __init__(self):
        self.directory = None
        # The settings and options that each host was opened with.
        self.hosts = {}
        self.ports = {}
        self.keys = {}
        # The socket of an SSH agent. Blank leaves the choice to ssh.
        self.agent = ""
        self.lock = threading.Lock()
        self.opening = {}

    def use(self, server):
        """Take the port and private key of a site for its login."""
        self.ports[server.login] = server.port
        self.keys[server.login] = server.key

    def make_directory(self):
        with self.lock:
            if self.directory is None:
                # Short, because socket paths are limited to about 100 bytes.
                self.directory = tempfile.mkdtemp(prefix="bbcptui-", dir="/tmp")
        return Path(self.directory)

    def key(self, host):
        """The private key chosen for a host, or None to leave it to ssh."""
        chosen = self.keys.get(host)
        return Path(chosen).expanduser() if chosen else None

    @property
    def agent_socket(self):
        return Path(self.agent).expanduser() if self.agent else None

    def key_path(self, path):
        """A path to a key or socket that is safe in options."""
        if PLAIN_PATH.fullmatch(str(path)):
            return path
        link = self.make_directory() / f"key-{hashlib.sha256(os.fsencode(path)).hexdigest()[:16]}"
        with suppress(FileExistsError):
            link.symlink_to(path)
        return link

    def options(self, host):
        options = list(SSH_OPTIONS)
        if self.ports.get(host):
            options.append(f"-oPort={self.ports[host]}")
        if self.key(host):
            # Without the second option, ssh offers the agent's keys first, and
            # servers hang up after a few wrong ones.
            options += [f"-oIdentityFile={self.key_path(self.key(host))}", "-oIdentitiesOnly=yes"]
        if self.agent_socket:
            options.append(f"-oIdentityAgent={self.key_path(self.agent_socket)}")
        if self.directory:
            options.append(f"-oControlPath={self.directory}/%C")
        return options

    def open(self, host):
        """Log in to a host, unless that has been done already.

        Raises OSError with the reason if it fails. Unused connections close
        after ten minutes, so this comes before any command a user waits for.
        """
        self.make_directory()
        with self.lock:
            opening = self.opening.setdefault(host, threading.Lock())
        # Two logins at once would leave one that nothing uses or closes.
        with opening:
            self.log_in(host)

    def log_in(self, host):
        settings = self.ports.get(host), self.keys.get(host), self.agent
        if host in self.hosts and self.hosts[host][0] != settings:
            # Keep it for what still runs, but let nothing new use it.
            self.control(host, "stop")
        # The connection stays in the background and would keep a pipe open.
        with tempfile.TemporaryFile() as errors:
            options = self.options(host)
            if subprocess.run(["ssh", *options, "-O", "check", host], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                return
            key = self.key(host)
            if key:
                check_key(key)
            try:
                result = subprocess.run(
                    ["ssh", "-x", "-a", *options, "-oControlMaster=yes", "-oControlPersist=600",
                     "-oServerAliveInterval=15", "-f", "-N", host],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors, timeout=30,
                )
            except subprocess.TimeoutExpired as error:
                raise OSError(f"{host} did not answer within 30 seconds") from error
            errors.seek(0)
            debug.LOG.debug("ssh login to %s with %s: exit %s: %s", host, " ".join(options), result.returncode,
                            debug.short(errors.read()) or "-")
            if result.returncode:
                errors.seek(0)
                text = os.fsdecode(errors.read()).strip()
                problem = text.splitlines()[-1] if text else f"ssh exited with code {result.returncode}"
                if "Host key verification failed" in problem:
                    raise self.examine_host(host, options, text)
                if "Permission denied" in problem:
                    problem = self.explain_login(key, problem)
                raise OSError(problem)
        self.hosts[host] = settings, options

    def explain_login(self, key, problem):
        socket = self.agent_socket
        if socket:
            try:
                found = stat.S_ISSOCK(socket.stat().st_mode)
            except OSError:
                found = False
            if not found:
                return (f"{problem.rstrip('.')}. There is no SSH agent at {socket}, which is set in the options. "
                        "Is the program that provides it running?")
        return explain_refusal(key, socket) if key else problem

    @staticmethod
    def examine_host(host, options, text):
        """Find out which host key a server has, for asking about it.

        This connects without logging in and has ssh save the key in an empty
        file, so it goes the same way as a real connection, with any jump hosts
        and other names in the user's configuration.
        """
        if "REVOKED" in text:
            return OSError(f"The host key of {host} is marked as revoked, so SSH refuses to connect")
        settings = {}
        with suppress(OSError, subprocess.SubprocessError):
            listing = subprocess.run(["ssh", *options, "-G", host], stdin=subprocess.DEVNULL, capture_output=True,
                                     text=True, timeout=10).stdout
            settings = dict(line.split(" ", 1) for line in listing.splitlines() if " " in line)
        path = Path(settings.get("userknownhostsfile", "~/.ssh/known_hosts").split()[0]).expanduser()
        name, port = settings.get("hostkeyalias") or settings.get("hostname", host), settings.get("port", "22")
        if port != "22" and not settings.get("hostkeyalias"):
            name = f"[{name}]:{port}"
        with tempfile.TemporaryDirectory(prefix="bbcptui-") as folder:
            found = Path(folder) / "known"
            with suppress(subprocess.SubprocessError):
                # ssh uses the first value of each option.
                subprocess.run(
                    ["ssh", "-x", "-a", "-oStrictHostKeyChecking=accept-new", f"-oUserKnownHostsFile={found}",
                     "-oGlobalKnownHostsFile=/dev/null", "-oPreferredAuthentications=none", "-oControlPath=none",
                     *(option for option in options if not option.startswith("-oControlPath")), host, "true"],
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=30,
                )
            lines = found.read_bytes() if found.exists() else b""
            if not lines.strip():
                return OSError(f"Host key verification failed, and {host} did not show its key")
            shown = subprocess.run(["ssh-keygen", "-l", "-f", str(found)], capture_output=True, text=True, timeout=10)
        # Size, fingerprint, names, and type in brackets.
        fingerprints = dict.fromkeys(
            f"{words[-1].strip('()')} {words[1]}" for words in map(str.split, shown.stdout.splitlines()) if len(words) > 2)
        changed = "IDENTIFICATION HAS CHANGED" in text
        message = (f"The host key of {host} has changed. Somebody could be intercepting the connection" if changed
                   else f"{host} is not known to SSH yet")
        return HostKeyProblem(host, message, "\n".join(fingerprints), lines, changed, name, path)

    def run(self, host, script, stdin=b"", timeout=10):
        """Run a shell script on a server, as subprocess.run would."""
        started = time.monotonic()
        try:
            result = subprocess.run(ssh_command(host, script), input=stdin, capture_output=True, timeout=timeout)
        except subprocess.SubprocessError as error:
            debug.command(f"ssh {host}", script, started=started, error=error)
            raise
        debug.command(f"ssh {host}", script, result, started)
        return result

    def start(self, host, script, stdin, stdout, stderr):
        """Start a shell script on a server, as a Popen that stdin is fed to."""
        debug.command(f"ssh {host}", script)
        with tempfile.TemporaryFile() as feed:
            feed.write(stdin)
            feed.seek(0)
            return subprocess.Popen(ssh_command(host, script), stdin=feed, stdout=stdout, stderr=stderr, **system.POPEN)

    def put(self, host, local, remote, timeout=180):
        """Copy a file to a server with SFTP."""
        debug.LOG.debug("sftp %s: %s to %s", host, local, remote)
        with tempfile.TemporaryDirectory() as stage:
            # The link gives the file a name that SFTP's batch syntax can take.
            upload = Path(stage) / "upload"
            upload.symlink_to(Path(local).resolve())
            batch = f"put {sftp_quote(str(upload))} {sftp_quote(remote)}\n"
            try:
                result = subprocess.run(["sftp", *self.options(host), "-b", "-", host], input=os.fsencode(batch),
                                        capture_output=True, timeout=timeout)
            except subprocess.TimeoutExpired as error:
                raise OSError("SFTP upload timed out") from error
            if result.returncode:
                raise OSError(f"SFTP upload failed: {command_error(result)}")

    def control(self, host, command):
        """Send a command to a shared connection, with the options it has."""
        _, options = self.hosts.pop(host)
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["ssh", *options, "-O", command, host], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)

    def close(self, host=None):
        for name in [host] if host else list(self.hosts):
            if name in self.hosts:
                self.control(name, "exit")
        if host is None and self.directory:
            shutil.rmtree(self.directory, ignore_errors=True)
            self.directory = None


if system.WINDOWS:
    from .sshlib import PythonConnections
    CONNECTIONS = PythonConnections()
else:
    CONNECTIONS = SharedConnections()


def ssh_command(host, script):
    return ["ssh", *CONNECTIONS.options(host), host, "sh -c " + shlex.quote(script)]


def bbcp_ssh(host, executable):
    login = ("-l", "%U") if "@" in host else ()
    if system.WINDOWS:
        # bbcp on Windows takes double quotes around words with spaces.
        words = [f'"{word}"' for word in (system.ssh_program(), *CONNECTIONS.options(host))]
        return " ".join((words[0], "-x", "-a", *words[1:], "%4", "%I", *login, "%H", executable))
    return " ".join(("ssh", "-x", "-a", *CONNECTIONS.options(host), "%4", "%I", *login, "%H", executable))


def run_script(host, script, stdin=b"", timeout=30):
    """Run a shell script on a server, or with sh here when host is blank."""
    if host:
        return CONNECTIONS.run(host, script, stdin, timeout)
    started = time.monotonic()
    result = subprocess.run(["sh", "-c", script], input=stdin, capture_output=True, timeout=timeout)
    debug.command("here", script, result, started)
    return result


def start_script(host, script, stdin, stdout, stderr):
    """Start a shell script on a server, or with sh here, in the background."""
    if host:
        return CONNECTIONS.start(host, script, stdin, stdout, stderr)
    debug.command("here", script)
    with tempfile.TemporaryFile() as feed:
        feed.write(stdin)
        feed.seek(0)
        return subprocess.Popen(["sh", "-c", script], stdin=feed, stdout=stdout, stderr=stderr, **system.POPEN)


def output_text(result):
    return os.fsdecode(result.stdout).strip()


def command_error(result):
    detail = os.fsdecode(result.stderr).strip() or output_text(result)
    return detail.splitlines()[-1] if detail else f"exit code {result.returncode}"


def run_ssh(host, script, timeout=10):
    try:
        result = CONNECTIONS.run(host, script, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise OSError("Remote bbcp check timed out over SSH") from error
    if result.returncode:
        raise OSError(command_error(result))
    return output_text(result)


def sftp_quote(path):
    if "\n" in path or "\r" in path:
        raise ValueError("SFTP paths cannot contain line breaks")
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


class RemoteBBCP:
    def __init__(self, binary, allow_install=True):
        self.binary = binary
        self.allow_install = allow_install
        self.ready = {}
        self.errors = {}
        # Versions on servers that are older than the one here.
        self.older = {}
        # Hosts being checked in the background. Their jobs wait.
        self.checking = set()
        self.version = None

    def executable(self, host):
        if host in self.ready:
            return self.ready[host][0]
        detail = self.errors.get(host, "Connect to the server first")
        raise OSError(f"{host} has no verified bbcp: {detail}")

    def check(self, host, refresh=False):
        if host in self.ready and not refresh:
            return self.ready[host][1]
        self.ready.pop(host, None)
        try:
            executable, status = self.prepare(host)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.errors[host] = str(error)
            raise
        self.errors.pop(host, None)
        self.ready[host] = executable, status
        return status

    def local_version(self):
        """The version of bbcp here, in full."""
        if self.version is None:
            result = subprocess.run(
                [self.binary, "-#"], stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
            )
            version = output_text(result)
            if result.returncode or not VERSION.fullmatch(version):
                raise OSError("Could not read the local bbcp version")
            self.version = version
        return self.version

    def protocol(self):
        # Upstream compares the first 11 characters when checking its peer.
        return self.local_version()[:11]

    def note_version(self, host, version):
        """Remember whether a server could have a better bbcp."""
        self.older.pop(host, None)
        theirs, ours = version_key(version), version_key(self.local_version())
        if theirs and ours and theirs < ours:
            self.older[host] = version

    def survey(self, host):
        """What a server has: its ~/.bbcp, a bbcp on its PATH, and the system."""
        protocol = self.protocol()
        lines = run_ssh(host, f"""
compatible() {{
    version=$("$1" '-#' </dev/null 2>/dev/null) || return 1
    case "$version" in {protocol}|{protocol}.*|{protocol}-*) return 0;; *) return 1;; esac
}}
digest() {{
    {DIGEST}
}}
if [ -e "$HOME/.bbcp" ] || [ -L "$HOME/.bbcp" ]; then
    if [ -f "$HOME/.bbcp" ] && [ -x "$HOME/.bbcp" ] && compatible "$HOME/.bbcp"; then
        printf 'home %s\\n' "$version"
    else
        printf 'home -\\n'
    fi
    sum=$(digest "$HOME/.bbcp"); printf 'sum %s\\n' "${{sum:--}}"
fi
if [ -f "$HOME/{RECORD}" ]; then
    printf 'record %s\\n' "$(awk 'NR == 1 {{ print $1 }}' "$HOME/{RECORD}")"
fi
if compatible bbcp; then
    printf 'path %s\\n' "$version"
fi
printf 'system %s %s\\n' "$(uname -s)" "$(uname -m)"
""").splitlines()
        found = {}
        for line in lines:
            key, _, value = line.partition(" ")
            if key in ("home", "sum", "record", "path", "system") and key not in found:
                found[key] = value
        if len(found.get("system", "").split()) != 2 or ("sum" in found) != ("home" in found):
            raise OSError("Unexpected output from the remote bbcp check")
        return found

    def prepare(self, host):
        ours = self.local_version()
        found = self.survey(host)
        home = found.get("home")
        system, machine = found["system"].split()
        unchecked = ""
        record, digest = found.get("record", ""), found.get("sum", "-")
        if not re.fullmatch(r"[0-9a-f]{64}", record):
            record = ""
        if home is not None and record:
            if digest == "-":
                unchecked = " (not checked: the server has no sha256sum)"
            elif digest != record:
                raise OSError(
                    "~/.bbcp has changed since bbcptui put it there, so it could be damaged or replaced by somebody. "
                    "“Update bbcp on Server” puts this program's there, and keeps the other as ~/.bbcp.old.")
        # A copy that this app put there can be replaced with a newer one.
        managed = home is not None and (
            (record and digest == record) or (not record and home == RUST_ENGINE))
        choices = [(version_key(version), place, version)
                   for place, version in (("home", home), ("path", found.get("path")))
                   if version and version != "-"]
        best = max(choices, key=lambda choice: choice[0], default=None)
        where = {"home": ("~/.bbcp", "Using ~/.bbcp"), "path": ("bbcp", "Using bbcp on remote PATH")}

        def use(choice):
            self.note_version(host, choice[2])
            executable, status = where[choice[1]]
            return executable, f"{status}, version {describe(choice[2])}{unchecked if choice[1] == 'home' else ''}"

        if best and best[0] >= version_key(ours):
            return use(best)
        if not self.allow_install:
            if best:
                return use(best)
            raise OSError("No compatible bbcp found; remote installation is disabled")
        if home is None:
            self.install(host, self.build_for(system, machine))
            self.older.pop(host, None)
            return "~/.bbcp", f"Installed bbcp {describe(ours)} as ~/.bbcp"
        if managed:
            try:
                self.replace(host, self.build_for(system, machine), keep_all=False)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                if not best:
                    raise
                executable, status = use(best)
                return executable, f"{status}. Updating it failed: {error}"
            self.older.pop(host, None)
            old = describe(home) if home != "-" else "one that could not run"
            return "~/.bbcp", f"Updated bbcp on the server from {old} to {describe(ours)}"
        if best:
            return use(best)
        raise OSError("Existing ~/.bbcp is incompatible or cannot run")

    def build_for(self, system, machine):
        """Find an executable for a server, which can differ from this computer."""
        build = REMOTE_BUILDS / f"{system.lower()}-{architecture(machine)}"
        if build.is_file():
            return build
        if system == "Linux" == platform.system() and architecture(machine) == architecture(platform.machine()):
            return Path(self.binary)
        hint = " Run “make remote-bbcp” here to build one." if system == "Linux" else ""
        raise OSError(f"It has no bbcp, and there is no build here for {system} {machine}.{hint}")

    def update(self, host):
        """Put the bbcp from here on a server. Returns where the old one is, if there was one."""
        ours = self.local_version()
        found = self.survey(host)
        home = found.get("home")
        if home and home != "-" and version_key(home) > version_key(ours):
            raise OSError(f"It has a newer bbcp ({describe(home)}) than this program ({describe(ours)}). "
                          "Update bbcptui here instead.")
        moved = self.replace(host, self.build_for(*found["system"].split()), keep_all=True)
        self.check(host, refresh=True)
        return f"~/{moved}" if moved else ""

    def replace(self, host, build, keep_all):
        """Install over ~/.bbcp, which becomes ~/.bbcp.old. With keep_all, an
        older ~/.bbcp.old stays too, as ~/.bbcp.old.1 and so on."""
        # Copies that are running keep the file they started with.
        moved = run_ssh(host, f"""
cd "$HOME" || exit 1
[ -e .bbcp ] || [ -L .bbcp ] || exit 0
old=.bbcp.old; number=1
while {'true' if keep_all else 'false'} && {{ [ -e "$old" ] || [ -L "$old" ]; }}; do old=.bbcp.old.$number; number=$((number + 1)); done
mv -f -- .bbcp "$old" && printf '%s\\n' "$old"
""")
        try:
            self.install(host, build)
        except (OSError, ValueError, subprocess.SubprocessError):
            if moved:
                run_ssh(host, f'cd "$HOME" && [ ! -e .bbcp ] && mv -- {shlex.quote(moved)} .bbcp')
            raise
        return moved

    def install(self, host, build):
        protocol, expected = self.protocol(), sha256(build)
        stage = run_ssh(
            host, 'cd "$HOME" && dir=$(mktemp -d .bbcp-install.XXXXXXXXXX) && printf "%s/%s\\n" "$PWD" "$dir"',
        )
        if not stage.startswith("/") or not re.fullmatch(r"\.bbcp-install\.[A-Za-z0-9]{10}", Path(stage).name):
            raise OSError("Unexpected remote staging directory")
        candidate = f"{stage}/bbcp"
        quoted_stage = shlex.quote(stage)
        quoted_candidate = shlex.quote(candidate)
        try:
            CONNECTIONS.put(host, build, candidate)
            run_ssh(host, f"""
set -e
chmod 700 -- {quoted_candidate}
digest() {{
    {DIGEST}
}}
sum=$(digest {quoted_candidate})
if [ -n "$sum" ] && [ "$sum" != {expected} ]; then
    printf '%s\\n' 'The uploaded bbcp is not the same as the one here' >&2; exit 1
fi
version=$({quoted_candidate} '-#' </dev/null)
case "$version" in
    {protocol}|{protocol}.*|{protocol}-*) ;;
    *) printf '%s\\n' 'Uploaded bbcp reported an incompatible version' >&2; exit 1;;
esac
ln -T -- {quoted_candidate} "$HOME/.bbcp"
# Without a tool for the SHA-256, the record is left empty, so it checks nothing.
if [ -n "$sum" ]; then printf '%s  .bbcp\\n' "$sum"; fi > "$HOME/{RECORD}.new" && mv -f -- "$HOME/{RECORD}.new" "$HOME/{RECORD}"
""")
        finally:
            try:
                run_ssh(host, f"rm -f -- {quoted_candidate}; rmdir -- {quoted_stage}")
            except (OSError, subprocess.SubprocessError):
                # A lost SSH session can leave the private staging directory behind.
                pass
