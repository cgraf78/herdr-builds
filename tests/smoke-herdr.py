"""Smoke-test a packaged Herdr executable on an isolated Unix PTY."""

from __future__ import annotations

import argparse
import errno
import json
import os
import select
import signal
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import TypeVar

SESSION = "package-smoke"
WAIT_SECONDS = 10
T = TypeVar("T")


def wait(label: str, check: Callable[[], T], limit: float = WAIT_SECONDS) -> T:
    """Poll an observed runtime condition with a bounded deadline."""
    expiry = time.monotonic() + limit
    while time.monotonic() < expiry:
        if result := check():
            return result
        time.sleep(0.025)
    raise RuntimeError(f"timed out waiting for {label}")


def run_client(binary: Path, env: dict[str, str], root: Path) -> None:
    """Use real keyboard bytes to switch tabs and detach from the named server."""
    import fcntl
    import pty
    import termios

    pid, fd = pty.fork()
    if pid == 0:
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 120, 0, 0))
            os.chdir(root)
            os.execve(binary, [str(binary), "session", "attach", SESSION], env)
        except OSError as exc:
            os.write(2, f"cannot attach fixture: {exc}\n".encode())
            os._exit(127)

    frames = bytearray()

    def read() -> None:
        if select.select([fd], [], [], 0.04)[0]:
            try:
                frames.extend(os.read(fd, 65536))
            except OSError as exc:
                if exc.errno != errno.EIO:
                    raise

    def rendered(marker: bytes) -> bool:
        read()
        return marker in frames

    def exited() -> bool:
        nonlocal pid
        read()
        child, status = os.waitpid(pid, os.WNOHANG)
        if not child:
            return False
        pid = 0
        if status != 0:
            raise RuntimeError(f"Herdr client exited with {os.waitstatus_to_exitcode(status)}")
        return True

    try:
        wait("first pane output in the attached TUI", lambda: rendered(b"FIRST:one"))
        os.write(fd, b"\x02n")
        wait("the next tab's pane output", lambda: rendered(b"SECOND:two"))
        os.write(fd, b"\x02q")
        wait("a clean client detach", exited)
    except RuntimeError as exc:
        raise RuntimeError(f"{exc}. Last terminal frame: {bytes(frames[-1200:])!r}") from exc
    finally:
        os.close(fd)
        if pid:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            os.waitpid(pid, 0)


def smoke(binary: Path, expected: str, root: Path) -> None:
    """Verify the shipped artifact can launch, attach, control, and stop a server."""
    env = {"PATH": os.defpath, "SHELL": "/bin/sh", "TERM": "xterm-256color", "LANG": "C"}
    for name, leaf in (
        ("HOME", "home"),
        ("XDG_CONFIG_HOME", "config"),
        ("XDG_DATA_HOME", "data"),
        ("XDG_CACHE_HOME", "cache"),
        ("XDG_STATE_HOME", "state"),
        ("XDG_RUNTIME_DIR", "run"),
        ("TMPDIR", "tmp"),
    ):
        path = root / leaf
        path.mkdir(mode=0o700)
        env[name] = str(path)
    env["ZDOTDIR"] = env["HOME"]
    config = root / "config/herdr/config.toml"
    config.parent.mkdir(mode=0o700)
    config.write_text(
        "onboarding = false\n[update]\nversion_check = false\nmanifest_check = false\n"
        '[keys]\nnext_tab = "prefix+n"\ndetach = "prefix+q"\n',
        encoding="utf-8",
    )
    # Named clients and the server share only this scratch configuration.
    env["HERDR_CONFIG_PATH"] = str(config)
    command = [str(binary), "--session", SESSION]

    def run(
        *args: str, scoped: bool = True, check: bool = True, timeout: float = 5
    ) -> subprocess.CompletedProcess[bytes]:
        argv = command if scoped else [str(binary)]
        return subprocess.run(
            [*argv, *args],
            env=env,
            cwd=root,
            capture_output=True,
            check=check,
            timeout=timeout,
        )

    def api(*args: str):
        return json.loads(run(*args).stdout)["result"]

    base_version = expected.partition("+")[0]
    for flag in ("--version", "-V"):
        version = run(flag, scoped=False).stdout.decode().strip()
        if version != f"herdr {expected}":
            raise RuntimeError(f"{flag}: expected herdr {expected}, got {version!r}")
    run("config", "check")
    client = json.loads(run("status", "client", "--json").stdout)
    if client["version"] != base_version or client["channel"] != "stable":
        raise RuntimeError("display label changed the machine-readable client version or channel")
    log = root / "server.log"
    with log.open("wb") as output:
        server = subprocess.Popen(
            [*command, "server"],
            env=env,
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
        try:

            def status():
                result = run("status", "server", "--json", check=False)
                return json.loads(result.stdout) if result.returncode == 0 else {}

            def ready():
                if server.poll() is not None:
                    raise RuntimeError(f"Herdr server exited early with {server.returncode}")
                current = status()
                if current.get("running") and current.get("session") == SESSION:
                    return current
                return None

            endpoint = wait("private named Herdr server", ready)
            if endpoint["version"] != base_version:
                raise RuntimeError("display label changed the running server version")
            socket = Path(endpoint["socket"])
            if root not in socket.parents or not socket.is_socket():
                raise RuntimeError(f"server did not use the private socket root: {socket}")
            workspace = api(
                "workspace", "create", "--label", "Artifact smoke", "--cwd", str(root), "--focus"
            )
            workspace_id = workspace["workspace"]["workspace_id"]
            first = workspace["root_pane"]["pane_id"]
            tab = api(
                "tab", "create", "--workspace", workspace_id, "--label", "Second", "--no-focus"
            )
            second = tab["root_pane"]["pane_id"]
            # Make the two markers differ across all cells, so an incremental
            # repaint still emits the full new marker. The echo holds neither.
            run("pane", "run", first, "printf 'FIRST:%s\\n' one")
            run("pane", "run", second, "printf 'SECOND:%s\\n' two")
            run_client(binary, env, root)
            if not status().get("running"):
                raise RuntimeError("detaching the client also stopped its server")
            run("server", "stop")
            server.wait(timeout=5)
            if server.returncode != 0 or socket.exists():
                raise RuntimeError("the server did not stop cleanly and remove its socket")
        except (AssertionError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            print(log.read_text(encoding="utf-8", errors="replace")[-3000:], file=sys.stderr)
            raise
        finally:
            if server.poll() is None:
                try:
                    run("server", "stop", check=False, timeout=2)
                    server.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(server.pid, signal.SIGKILL)
                    server.wait(timeout=3)
    print(f"PASS {version}: named server, pane output, native tab switch, detach, and shutdown")


def main() -> int:
    """Run the artifact smoke test without inheriting live terminal state."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path, help="absolute path to the packaged executable")
    parser.add_argument("expected_version", help="version printed after 'herdr '")
    args = parser.parse_args()
    if not args.binary.is_absolute() or not args.binary.is_file():
        parser.error("binary must be an existing absolute path")
    if os.name != "posix":
        parser.error("this smoke test requires a Unix PTY")

    def interrupted(signum: int, _frame) -> None:
        # A canceled CI job must unwind the owned server and PTY cleanup.
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    try:
        # The default macOS temp directory can exceed the Unix socket path
        # limit once Herdr appends its session and client socket names.
        with tempfile.TemporaryDirectory(prefix="herdr-pkg-", dir="/tmp") as folder:
            smoke(args.binary, args.expected_version, Path(folder).resolve())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Herdr package smoke failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
