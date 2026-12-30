"""The server's process: its port, environment and end."""

import base64
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import sysconfig
from typing import Any

from mintweir.proxy.address import HOST, port_unavailable
from mintweir.proxy.server.main import LISTENER_VARIABLE, STANDARD_INPUT
from mintweir.shared import paths

SERVER_MODULE = "mintweir.proxy.server.main"

# The first descriptor that systemd passes to a service.
SYSTEMD_DESCRIPTOR = 3


def set_proxy_runtime(environment: dict[str, str], key: str) -> None:
    environment.update(LITELLM_MASTER_KEY=key, LITELLM_RUST_FIRST="false")
    environment.pop("_LITELLM_GATEWAY_SUPERVISED", None)
    # Only this process may report to systemd, and take a port from it.
    for name in ("NOTIFY_SOCKET", "LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        environment.pop(name, None)


def python_command(program: str) -> list[str]:
    """Return the command that runs a program in this environment's Python.

    In a virtual environment on Windows, python.exe only starts the real one.
    Ending it would leave the real one running for a moment, with its files and
    port, so that one is started directly. It still has to process the .pth files
    of the environment (e.g. pywin32).

    "-I" and the order of sys.path keep out what the user has installed or set for
    their own Python: the server holds the Azure key and needs the exact
    dependencies that it was tested with.
    """
    if sys.platform == "win32":
        activate = (
            "import site, sys; sys.path.insert(0, sys.argv.pop(1)); "
            "site.addsitedir(sys.path[0]); "
        )
        base: str = sys._base_executable  # type: ignore[attr-defined]
        return [base, "-I", "-c", activate + program, sysconfig.get_path("purelib")]
    else:
        return [sys.executable, "-c", program]


def server_arguments(config_path: Path, port: int) -> list[str]:
    return [
        "--num_workers",
        "1",
        "--config",
        str(config_path),
        "--host",
        HOST,
        "--port",
        str(port),
    ]


@contextmanager
def clean_exit_on_sigterm() -> Iterator[None]:
    """Turn SIGTERM into an exception, so that the cleanup still runs.

    That is how systemd and container runtimes stop a service. By default it
    ends this process at once: the worker would keep the port and the upstream
    key, and the runtime directory would stay behind.
    """

    def stop(signum: int, frame: object) -> None:
        # The cleanup is bounded; another request must not cut it short.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(0)

    previous = signal.signal(signal.SIGTERM, stop)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def own_port(port: int) -> Iterator[socket.socket]:
    """Listen on the port before the server exists, which then takes it over.

    LiteLLM loads for up to a minute before it opens a port. Another user of
    this machine could take it first and receive the clients' key and prompts.
    Only listening prevents that: a port that is merely bound can be taken.
    Clients that connect early wait until the server answers.
    """
    with _systemd_listener(port) or open_listener(port) as listener:
        yield listener


def _systemd_listener(port: int) -> socket.socket | None:
    """Return the socket that systemd opened for this process, if it did.

    See mintweir.socket among the packaged units, and sd_listen_fds(3).
    """
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    if os.environ.get("LISTEN_FDS") != "1":
        raise ValueError("Expected one socket from systemd.")

    listener = socket.socket(fileno=SYSTEMD_DESCRIPTOR)
    address = listener.getsockname()
    if address != (HOST, port):
        listener.close()
        raise ValueError(
            f"systemd listens on {address}, but the proxy is configured for port "
            f"{port}. Run 'sudo mintweir setup' again."
        )
    return listener


def open_listener(port: int) -> socket.socket:
    """Listen on the port so that no other program can, or raise ValueError."""
    listener = socket.socket()
    try:
        if sys.platform == "win32":
            # There, SO_REUSEADDR would let another program listen as well.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # A restart must not wait for the old connections to expire.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, port))
        listener.listen()
    except OSError as error:
        listener.close()
        raise port_unavailable(port, error) from None
    return listener


def start_server(
    config: Path,
    port: int,
    environment: dict[str, str],
    **options: Any,
) -> subprocess.Popen[bytes]:
    """Start LiteLLM on a port that it takes over from this process."""
    with own_port(port) as listener:
        return spawn_server(listener, config, port, environment, **options)


def spawn_server(
    listener: socket.socket,
    config: Path,
    port: int,
    environment: dict[str, str],
    *,
    command: Sequence[str] | None = None,
    **options: Any,
) -> subprocess.Popen[bytes]:
    """Start LiteLLM on a listener, of which the caller keeps its own copy.

    A caller that keeps it open can start one server after another, and the port
    is never free in between.
    """
    arguments = server_arguments(config, port)
    options = {"cwd": paths.IMPORT_ROOT} | options

    if sys.platform == "win32":
        command = command or python_command(f"from {SERVER_MODULE} import main; main()")
        process = subprocess.Popen(
            [*command, *arguments],
            env=environment | {LISTENER_VARIABLE: STANDARD_INPUT},
            stdin=subprocess.PIPE,
            **options,
        )
        _hand_over(listener, process)
        return process
    else:
        descriptor = listener.fileno()
        return subprocess.Popen(
            [*(command or (sys.executable, "-m", SERVER_MODULE)), *arguments],
            env=environment | {LISTENER_VARIABLE: str(descriptor)},
            pass_fds=(descriptor,),
            **options,
        )


if sys.platform == "win32":

    def _hand_over(listener: socket.socket, process: subprocess.Popen[bytes]) -> None:
        """Send the server a copy of the listener that only it can open.

        Its standard input stays open afterwards: the server ends when it closes.
        """
        assert process.stdin is not None
        try:
            process.stdin.write(base64.b64encode(listener.share(process.pid)) + b"\n")
            process.stdin.flush()
        except OSError:
            # It ended already; whoever waits for it reports that.
            process.kill()


def stop_proxy(process: subprocess.Popen[bytes]) -> None:
    """Ask the proxy to end, killing it if it has not exited after 5 seconds."""
    if sys.platform == "win32":
        # The request to end; see _end_with_parent in server/main.py. terminate()
        # would kill it at once here. A server that has ended breaks the pipe.
        if process.stdin is not None:
            with suppress(OSError):
                process.stdin.close()

    if process.poll() is not None:
        return
    if sys.platform != "win32":
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
