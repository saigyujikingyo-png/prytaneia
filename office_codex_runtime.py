"""Pinned, per-turn Linux runtime. The child sees no checkout or host network."""

from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import platform
import selectors
import socket
import stat
import subprocess

from office_models import CODEX_VERSION


# Official static x86_64-unknown-linux-musl executable, not an npm launcher.
CODEX_SHA256 = "b76a027d6b210f9a8da7aaf321dd235c700f0ef7a794d4a5314b9af6c134f0f0"
BWRAP = "/usr/bin/bwrap"
RELAY = Path(__file__).resolve().with_name("office_codex_relay.py")


def _identity(file):
    info = os.fstat(file.fileno())
    if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
        raise ValueError("Expected an executable Codex binary")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _command(binary, channel=None):
    args = [
        "/usr/bin/prlimit",
        "--core=0",
        "--cpu=90",
        "--fsize=67108864",
        "--nofile=512",
        "--",
        BWRAP,
        "--unshare-all",
        "--unshare-user",
        "--disable-userns",
        "--new-session",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--setenv",
        "HOME",
        "/home/local",
        "--setenv",
        "CODEX_HOME",
        "/home/local/.codex",
        "--setenv",
        "PATH",
        "/bin",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--size",
        "67108864",
        "--tmpfs",
        "/tmp",
        "--size",
        "67108864",
        "--tmpfs",
        "/home",
        "--dir",
        "/home/local/.codex",
        "--dir",
        "/work",
        "--chdir",
        "/work",
        "--ro-bind-fd",
        str(binary.fileno()),
        "/bin/codex",
    ]

    def mount(src, dest=None):
        args.extend(["--ro-bind", str(Path(src).resolve(strict=True)), dest or src])

    # Only the distribution stdlib and its shared objects, never site-packages,
    # /etc, user startup files, an SSH agent, or project configuration.
    python = Path("/usr/bin/python3").resolve(strict=True)
    mount(str(python))
    mount("/usr/lib/" + python.name)
    mount("/lib64/ld-linux-x86-64.so.2")
    for lib in (
        "libm.so.6",
        "libz.so.1",
        "libexpat.so.1",
        "libc.so.6",
        "libbz2.so.1.0",
        "libcrypto.so.3",
        "liblzma.so.5",
        "libssl.so.3",
    ):
        mount("/lib/x86_64-linux-gnu/" + lib)
    mount(RELAY, "/relay.py")
    return args + [
        "--",
        str(python),
        "-ISB",
        "/relay.py",
        "--check" if channel is None else str(channel.fileno()),
    ]


class Runtime:
    def __init__(self, binary):
        if not Path(binary).is_absolute() or platform.machine() != "x86_64":
            raise ValueError("Use an absolute path to the reviewed Linux x86_64 CLI")
        try:
            self.path = Path(binary).resolve(strict=True)
            if not self.path.is_file():
                raise ValueError("Expected an executable Codex binary")
            with self.path.open("rb") as file:
                self.identity = _identity(file)
                h = sha256()
                while piece := file.read(1024 * 1024):
                    h.update(piece)
                if h.hexdigest() != CODEX_SHA256 or _identity(file) != self.identity:
                    raise ValueError("Unreviewed Codex binary")
                probe = subprocess.run(
                    _command(file),
                    pass_fds=(file.fileno(),),
                    env={},
                    timeout=8,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    check=True,
                )
                if probe.stdout.strip() != f"codex-cli {CODEX_VERSION}".encode():
                    raise ValueError("Unexpected Codex version")
        except (OSError, subprocess.SubprocessError) as exc:
            raise ValueError(
                "Pinned Codex or isolated Linux runtime unavailable"
            ) from exc

    @contextmanager
    def session(self):
        parent, child = socket.socketpair()
        with parent, child, self.path.open("rb") as file:
            if _identity(file) != self.identity:
                raise ValueError("Codex changed after startup")
            with subprocess.Popen(
                _command(file, child),
                pass_fds=(file.fileno(), child.fileno()),
                env={},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            ) as proc:
                child.close()
                try:
                    yield proc, parent
                    proc.stdin.close()
                    if proc.wait(timeout=4):
                        raise RuntimeError("Codex failed before commit")
                finally:
                    # PID namespace + die-with-parent also stop the relay and CLI.
                    if proc.poll() is None:
                        proc.kill()


def frames(proc, channel, check):
    """Bounded line framing over independent RPC and private provider pipes."""
    remaining = 512 * 1024
    buffers = {proc.stdout: b"", channel: b""}
    with selectors.DefaultSelector() as ready:
        for stream in buffers:
            ready.register(stream, selectors.EVENT_READ)
        while True:
            check()
            for key, _ in ready.select(0.1):
                stream = key.fileobj
                piece = os.read(key.fd, 65536)
                remaining -= len(piece)
                if not piece or remaining < 0:
                    raise ValueError("Incomplete or oversized Codex turn")
                data = buffers[stream] + piece
                *lines, buffers[stream] = data.split(b"\n")
                if len(buffers[stream]) > 65536:
                    raise ValueError("Oversized Codex frame")
                for line in lines:
                    check()
                    if not 0 < len(line) <= 65536:
                        raise ValueError("Invalid Codex frame")
                    yield stream is channel, line
