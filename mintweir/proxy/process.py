"""The server's process, for start and launch: its port, environment and end."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import sysconfig
from typing import Any

from mintweir.proxy.address import HOST, port_unavailable
from mintweir.proxy.server.main import LISTENER_VARIABLE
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
    """
    if sys.platform == "win32":
        activate = "import site, sys; site.addsitedir(sys.argv.pop(1)); "
        base: str = sys._base_executable  # type: ignore[attr-defined]
        return [base, "-c", activate + program, sysconfig.get_path("purelib")]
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
def own_port(port: int) -> Iterator[socket.socket | None]:
    """Listen on the port before the server exists, which then takes it over.

    LiteLLM loads for up to a minute before it opens a port. Another user of
    this machine could take it first and receive the clients' key and prompts.
    Only listening prevents that: a port that is merely bound can be taken.
    Clients that connect early wait until the server answers.

    Yields None on Windows, where a child cannot inherit the socket this way and
    the server opens the port itself.
    """
    if sys.platform != "win32":
        with _systemd_listener(port) or _open_listener(port) as listener:
            yield listener
    else:
        yield None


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


def _open_listener(port: int) -> socket.socket:
    listener = socket.socket()
    try:
        # A restart must not wait for the old connections to expire.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, port))
        listener.listen()
    except OSError as error:
        listener.close()
        raise port_unavailable(port, error) from None
    return listener


def descriptors(listener: socket.socket | None) -> tuple[int, ...]:
    return () if listener is None else (listener.fileno(),)


def listener_variable(listener: socket.socket | None) -> dict[str, str]:
    """Tell the server which descriptor to serve on; see LISTENER_VARIABLE."""
    return {} if listener is None else {LISTENER_VARIABLE: str(listener.fileno())}


def start_server(
    config: Path,
    port: int,
    environment: dict[str, str],
    *,
    command: Sequence[str] = (sys.executable, "-m", SERVER_MODULE),
    **options: Any,
) -> subprocess.Popen[bytes]:
    """Start LiteLLM on a port that it takes over from this process."""
    with own_port(port) as listener:
        return subprocess.Popen(
            [*command, *server_arguments(config, port)],
            env=environment | listener_variable(listener),
            cwd=paths.IMPORT_ROOT,
            pass_fds=descriptors(listener),
            **options,
        )


def stop_proxy(process: subprocess.Popen[bytes]) -> None:
    """Terminate the proxy, killing it if it has not exited after 5 seconds."""
    if process.poll() is not None:
        return

    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
