import os
import platform
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
from contextlib import suppress
from pathlib import Path

SSH_OPTIONS = [
    "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=10",
]
VERSION = re.compile(r"\d{2}\.\d{2}\.\d{2}\.\d{2}(?:\.\d+)*")
ARCHITECTURES = {"amd64": "x86_64", "arm64": "aarch64"}
# Static builds that run on any Linux server, from `make remote-bbcp`.
REMOTE_BUILDS = Path(__file__).resolve().parent.parent / "remote-bbcp"


def architecture(machine):
    return ARCHITECTURES.get(machine, machine)


class SharedConnections:
    """One ssh connection per host, shared by every command the app runs there.

    Logging in takes several round trips, which is most of the wait on a
    distant server. Commands that find no shared connection make their own.
    """

    def __init__(self):
        self.directory = None
        self.hosts = set()
        self.ports = {}
        self.lock = threading.Lock()

    def options(self, host):
        options = list(SSH_OPTIONS)
        if self.ports.get(host):
            options.append(f"-oPort={self.ports[host]}")
        if self.directory:
            options.append(f"-oControlPath={self.directory}/%C")
        return options

    def open(self, host):
        """Log in to a host, unless that has been done already.

        Raises OSError with the reason if it fails. Unused connections close
        after ten minutes, so this comes before any command a user waits for.
        """
        with self.lock:
            if self.directory is None:
                # Short, because socket paths are limited to about 100 bytes.
                self.directory = tempfile.mkdtemp(prefix="bbcptui-", dir="/tmp")
        # The connection stays in the background and would keep a pipe open.
        with tempfile.TemporaryFile() as errors:
            options = self.options(host)
            if subprocess.run(["ssh", *options, "-O", "check", host], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                return
            try:
                result = subprocess.run(
                    ["ssh", "-x", "-a", *options, "-oControlMaster=yes", "-oControlPersist=600",
                     "-oServerAliveInterval=15", "-f", "-N", host],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors, timeout=30,
                )
            except subprocess.TimeoutExpired as error:
                raise OSError(f"{host} did not answer within 30 seconds") from error
            if result.returncode:
                errors.seek(0)
                lines = os.fsdecode(errors.read()).strip().splitlines()
                raise OSError(lines[-1] if lines else f"ssh exited with code {result.returncode}")
        self.hosts.add(host)

    def close(self, host=None):
        for name in [host] if host else list(self.hosts):
            self.hosts.discard(name)
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["ssh", *self.options(name), "-O", "exit", name], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        if host is None and self.directory:
            shutil.rmtree(self.directory, ignore_errors=True)
            self.directory = None


CONNECTIONS = SharedConnections()


def ssh_command(host, script):
    return ["ssh", *CONNECTIONS.options(host), host, "sh -c " + shlex.quote(script)]


def bbcp_ssh(host, executable):
    login = ("-l", "%U") if "@" in host else ()
    return " ".join(("ssh", "-x", "-a", *CONNECTIONS.options(host), "%4", "%I", *login, "%H", executable))


def output_text(result):
    return os.fsdecode(result.stdout).strip()


def command_error(result):
    detail = os.fsdecode(result.stderr).strip() or output_text(result)
    return detail.splitlines()[-1] if detail else f"exit code {result.returncode}"


def run_ssh(host, script, timeout=10):
    try:
        result = subprocess.run(
            ssh_command(host, script), stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
        )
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
        if self.version is None:
            result = subprocess.run(
                [self.binary, "-#"], stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
            )
            version = output_text(result)
            if result.returncode or not VERSION.fullmatch(version):
                raise OSError("Could not read the local bbcp version")
            self.version = version[:11]
        return self.version

    def prepare(self, host):
        protocol = self.local_version()
        # Upstream compares the first 11 characters when checking its peer.
        probe = f"""
compatible() {{
    version=$("$1" '-#' </dev/null 2>/dev/null) || return 1
    case "$version" in {protocol}|{protocol}.*) return 0;; *) return 1;; esac
}}
if [ -f "$HOME/.bbcp" ] && [ -x "$HOME/.bbcp" ] && compatible "$HOME/.bbcp"; then
    printf '%s\\n' home
elif compatible bbcp; then
    printf '%s\\n' path
elif [ -e "$HOME/.bbcp" ] || [ -L "$HOME/.bbcp" ]; then
    printf '%s\\n' existing
else
    printf '%s\\n' missing
    uname -s
    uname -m
fi
"""
        response = run_ssh(host, probe).splitlines()
        if response == ["home"]:
            return "~/.bbcp", "Using ~/.bbcp"
        if response == ["path"]:
            return "bbcp", "Using bbcp on remote PATH"
        if response == ["existing"]:
            raise OSError("Existing ~/.bbcp is incompatible or cannot run")
        if len(response) != 3 or response[0] != "missing":
            raise OSError("Unexpected output from the remote bbcp check")
        if not self.allow_install:
            raise OSError("No compatible bbcp found; remote installation is disabled")
        _, system, machine = response
        self.install(host, protocol, self.build_for(system, machine))
        return "~/.bbcp", "Installed bbcp as ~/.bbcp"

    def build_for(self, system, machine):
        """Find an executable for a server, which can differ from this computer."""
        build = REMOTE_BUILDS / f"{system.lower()}-{architecture(machine)}"
        if build.is_file():
            return build
        if system == "Linux" == platform.system() and architecture(machine) == architecture(platform.machine()):
            return Path(self.binary)
        hint = " Run “make remote-bbcp” here to build one." if system == "Linux" else ""
        raise OSError(f"It has no bbcp, and there is no build here for {system} {machine}.{hint}")

    def install(self, host, protocol, build):
        stage = run_ssh(
            host, 'cd "$HOME" && dir=$(mktemp -d .bbcp-install.XXXXXXXXXX) && printf "%s/%s\\n" "$PWD" "$dir"',
        )
        if not stage.startswith("/") or not re.fullmatch(r"\.bbcp-install\.[A-Za-z0-9]{10}", Path(stage).name):
            raise OSError("Unexpected remote staging directory")
        candidate = f"{stage}/bbcp"
        quoted_stage = shlex.quote(stage)
        quoted_candidate = shlex.quote(candidate)
        try:
            with tempfile.TemporaryDirectory() as local_stage:
                upload = Path(local_stage) / "bbcp"
                upload.symlink_to(build)
                batch = f"put {sftp_quote(str(upload))} {sftp_quote(candidate)}\n"
                try:
                    result = subprocess.run(
                        ["sftp", *CONNECTIONS.options(host), "-b", "-", host], input=os.fsencode(batch),
                        capture_output=True, timeout=180,
                    )
                except subprocess.TimeoutExpired as error:
                    raise OSError("SFTP upload timed out") from error
                if result.returncode:
                    raise OSError(f"SFTP upload failed: {command_error(result)}")
            run_ssh(host, f"""
set -e
chmod 700 -- {quoted_candidate}
version=$({quoted_candidate} '-#' </dev/null)
case "$version" in
    {protocol}|{protocol}.*) ;;
    *) printf '%s\\n' 'Uploaded bbcp reported an incompatible version' >&2; exit 1;;
esac
ln -T -- {quoted_candidate} "$HOME/.bbcp"
""")
        finally:
            try:
                run_ssh(host, f"rm -f -- {quoted_candidate}; rmdir -- {quoted_stage}")
            except (OSError, subprocess.SubprocessError):
                # A lost SSH session can leave the private staging directory behind.
                pass
