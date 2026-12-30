"""The app that the Windows installer sets up: a proxy that is always there.

It starts when the user signs in, without a window, and holds the proxy's port for
as long as it runs, also while the server loads, restarts or fails. Otherwise
another user of the machine could listen there in the meantime, and the clients
would send that user their key and prompts. ``proxy/service.py`` is its counterpart
for a system-wide installation on Linux.
"""

from collections.abc import Iterator
import contextlib
from datetime import datetime
from http.client import HTTPException
import io
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from typing import IO, override

from mintweir.proxy import address, control, credentials
from mintweir.proxy.check import get_json
from mintweir.proxy.config import prepare_proxy, write_config
from mintweir.proxy.process import open_listener, set_proxy_runtime, spawn_server
from mintweir.proxy.server.main import STATUS_PATH
from mintweir.proxy.supervisor import State, Supervisor
from mintweir.shared import ownership, paths, settings, system_state
from mintweir.shared.private_files import atomic_write
from mintweir.shared.upstream_credentials import BASE_VAR, KEY_VAR, SAVED_FILE

WINDOWS = sys.platform == "win32"

# The installer puts this file next to python.exe. A copy installed with pip keeps
# its state in the same place, but has no app.
MARKER = "mintweir-app"

# What Windows starts when this user signs in. Task Manager lists it.
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "MintWeir"

# As long as the packaged systemd unit allows; LiteLLM can take over a minute.
START_TIMEOUT_SECONDS = 300
# The server gets 5 seconds to end; see process.stop_proxy.
STOP_TIMEOUT_SECONDS = 15

LOG_BYTES = 5 * 1024 * 1024
OLDER_LOGS = 3

if sys.platform == "win32":
    NO_WINDOW = subprocess.CREATE_NO_WINDOW
    # On its own, so that it outlives the terminal that started it.
    DETACHED = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
else:
    NO_WINDOW = DETACHED = 0

# By its name: in the app itself, __name__ is "__main__", whose messages would not
# reach the log of this package.
log = logging.getLogger("mintweir.proxy.windows_app")


# --- The installation ---------------------------------------------------------


def program() -> Path:
    """Return the directory of the bundled Python."""
    return Path(sys.base_prefix)


def available() -> bool:
    """Whether this is the installed app, working on its own state directory."""
    return (
        WINDOWS
        and paths.STATE_VARIABLE not in os.environ
        and (program() / MARKER).is_file()
    )


def check_available() -> None:
    """Raise ValueError, with what to use instead, where there is no app."""
    if available():
        return
    if system_state.in_use():
        raise ValueError(
            "This proxy is a systemd service; use 'sudo systemctl' with "
            f"{system_state.SERVICE} instead."
        )
    raise ValueError(
        "There is no installed app here; run the proxy with 'mintweir start'."
    )


def register() -> None:
    """Start the app whenever this user signs in."""
    if sys.platform == "win32":
        import winreg

        command = f'"{program()}\\pythonw.exe" -I -m {__spec__.name} run'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, command)


def unregister() -> None:
    if sys.platform == "win32":
        import winreg

        with (
            contextlib.suppress(FileNotFoundError),
            winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, RUN_KEY, access=winreg.KEY_SET_VALUE
            ) as key,
        ):
            winreg.DeleteValue(key, RUN_VALUE)


# --- Commands for the running app ---------------------------------------------


def status() -> State | None:
    """Return the state of the running app, or None if it does not run."""
    return _ask("status")


def holds_port() -> bool:
    """Whether the app may be what is using its configured port."""
    return available() and status() is not None


def start() -> None:
    """Start the app unless it runs, and wait until the proxy answers.

    It then also starts at every sign-in: an app that was removed and installed
    again has its settings, but not this. Task Manager's switch stays as it is.
    """
    register()
    if status() is not None:
        _wait_for_answer()
        return

    if not _is_set_up():
        raise OSError("Nothing is configured yet; run 'mintweir setup' first.")
    try:
        address.launch_port(settings.saved_port())
    except ValueError as error:
        raise OSError(f"{error}. The app's log is {_log_file()}.") from None

    _wait_for_answer(launch())


def stop() -> bool:
    """Stop the app and wait until it ended. Returns whether it ran."""
    if _ask("stop") is None:
        return False

    deadline = time.monotonic() + STOP_TIMEOUT_SECONDS
    while status() is not None:
        if time.monotonic() > deadline:
            raise OSError(f"The app does not stop. Its log is {_log_file()}.")
        time.sleep(0.1)
    return True


def reload(port: int) -> None:
    """Have the app use the current configuration, starting it if necessary.

    Its port stays taken, unless that is what changed.
    """
    state = status()
    if state is None or state.port != port:
        stop()
        start()
        return

    _ask("restart")
    _wait_for_answer(replaced=state.since)


def restart(port: int) -> bool:
    """Start the app at every sign-in, and now with the new configuration.

    Returns False where there is no app. Waits until the proxy accepts requests.
    """
    if not available():
        return False

    register()
    reload(port)
    return True


def show_status() -> int:
    """Print the state of the app; returns 1 unless the server runs."""
    state = status()
    if state is None:
        print(f"State:     stopped\nPort:      {settings.saved_port()}")
    else:
        print(f"State:     {'running' if state.running else 'starting'}")
        print(f"Port:      {state.port}")
        if state.since is not None:
            since = datetime.fromtimestamp(state.since)
            print(f"Since:     {since:%Y-%m-%d %H:%M:%S}")
        print(f"Restarts:  {state.restarts}")
        if state.problem:
            print(f"Problem:   {state.problem}")
    print(f"Log:       {_log_file()}")
    return 0 if state is not None and state.running else 1


def _ask(command: control.Command) -> State | None:
    try:
        token = _token_file().read_text(encoding="ascii").encode("ascii")
    except FileNotFoundError:
        return None
    return control.ask(control.address_for(paths.state_root()), token, command)


def launch() -> subprocess.Popen[bytes]:
    """Run the app as Windows does when the user signs in."""
    return subprocess.Popen(
        [str(program() / "pythonw.exe"), "-I", "-m", __spec__.name, "run"],
        cwd=Path.home(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=DETACHED,
    )


def _wait_for_answer(
    process: subprocess.Popen[bytes] | None = None, *, replaced: float | None = None
) -> None:
    """Wait until the proxy answers requests, or raise OSError.

    ``process`` is an app that was just started, and may take a moment to appear.
    ``replaced`` is when the server started that should not answer any more.
    """
    deadline = time.monotonic() + START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        ended = process is None or process.poll() is not None
        state = None
        # A new app has another token, which it writes just after it appears.
        with contextlib.suppress(OSError):
            state = status()

        if state is None and ended:
            raise OSError(f"The app ended; its log is {_log_file()}.")
        if state is not None and state.problem:
            raise OSError(
                f"The proxy cannot start: {state.problem} The app keeps trying; its "
                f"log is {_log_file()}."
            )
        # Only the app's own port may receive the key.
        if state is not None and state.running and state.since != replaced:
            with contextlib.suppress(OSError, HTTPException, ValueError):
                token = credentials.proxy_key(credentials.default_key_path())
                get_json(state.port, token, STATUS_PATH, timeout=5)
                return
        time.sleep(0.2)

    raise OSError(
        f"The proxy did not answer within {START_TIMEOUT_SECONDS // 60} minutes; "
        f"its log is {_log_file()}."
    )


# --- The app itself -----------------------------------------------------------


def run_app() -> int:
    """Hold the port and keep a server running until ``stop``."""
    ignore_terminal()
    if not _is_set_up():
        return 0

    with _logging():
        try:
            _supervise()
        except (OSError, ValueError) as error:
            log.error("%s", error)
            return 1
        except Exception:
            # Without a window, the log is the only place where anyone can see it.
            log.exception("The app ended unexpectedly.")
            return 1
    return 0


def ignore_terminal() -> None:
    """Forget the settings of the terminal that started this, if one did.

    The app must do the same as after a sign-in, and use what setup saved.
    """
    for name in (paths.STATE_VARIABLE, paths.RUNTIME_VARIABLE, BASE_VAR, KEY_VAR):
        os.environ.pop(name, None)


def _supervise() -> None:
    port = settings.saved_port()
    try:
        commands = control.Control(control.address_for(paths.state_root()))
    except OSError as error:
        log.info("Not started, because the app seems to run already: %s", error)
        return

    with contextlib.closing(commands), open_listener(port) as listener:
        token = secrets.token_hex(32)
        atomic_write(_token_file(), token)

        supervisor = Supervisor(port, lambda: _start_server(listener, port))
        commands.serve(supervisor, token.encode("ascii"))

        log.info("Listening on port %d.", port)
        supervisor.run()
        log.info("Stopped.")


def _start_server(listener: socket.socket, port: int) -> subprocess.Popen[bytes]:
    """Start LiteLLM with what is configured now."""
    config, environment = prepare_proxy(None)
    set_proxy_runtime(
        environment, credentials.proxy_key(credentials.default_key_path())
    )

    # Always the same file, so that none stay behind when Windows ends the app.
    directory = paths.state_root() / ".local" / "run"
    directory.mkdir(mode=0o700, exist_ok=True)
    process = spawn_server(
        listener,
        write_config(directory, config),
        port,
        environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        creationflags=NO_WINDOW,
    )
    assert process.stdout is not None
    threading.Thread(target=_copy, args=[process.stdout], daemon=True).start()
    return process


def _is_set_up() -> bool:
    return (paths.secrets() / SAVED_FILE).exists()


def _token_file() -> Path:
    return paths.state_root() / ".local" / "app.token"


# --- Its log ------------------------------------------------------------------


def _log_file() -> Path:
    return paths.logs() / "proxy.log"


class LogFile(RotatingFileHandler):
    """A log that keeps its last few files, and that nothing can break."""

    def __init__(self, path: Path) -> None:
        super().__init__(
            path, maxBytes=LOG_BYTES, backupCount=OLDER_LOGS, encoding="utf-8"
        )
        self.setFormatter(logging.Formatter("%(asctime)s %(message)s"))

    @override
    def doRollover(self) -> None:
        """Move each file on by one, unless someone is reading the current one.

        Windows does not rename that. The older files must then stay as well:
        otherwise every new line would push one of them out.
        """
        if self.stream is not None:
            self.stream.close()

        current = Path(self.baseFilename)
        full = current.with_name(f"{current.name}.full")
        with contextlib.suppress(OSError):
            os.replace(current, full)
            for number in range(self.backupCount - 1, 0, -1):
                older = current.with_name(f"{current.name}.{number}")
                if older.exists():
                    os.replace(older, f"{current}.{number + 1}")
            os.replace(full, f"{current}.1")

        self.stream = self._open()

    @override
    def handleError(self, record: logging.LogRecord) -> None:
        """Say nothing: the only place to report it would be this log."""


class _LogStream(io.TextIOBase):
    """Takes what is printed; a process without a window has nowhere else."""

    @override
    def write(self, text: str) -> int:
        for line in text.splitlines():
            if line.strip():
                log.info("%s", line)
        return len(text)


@contextlib.contextmanager
def _logging() -> Iterator[None]:
    """Send this package's messages, and everything printed, to the log."""
    paths.logs().mkdir(mode=0o700, parents=True, exist_ok=True)
    handler = LogFile(_log_file())
    logger = logging.getLogger("mintweir")
    before = logger.level, logger.propagate
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    try:
        with contextlib.redirect_stderr(_LogStream()):
            yield
    finally:
        logger.removeHandler(handler)
        logger.setLevel(before[0])
        logger.propagate = before[1]
        handler.close()


def _copy(output: IO[bytes]) -> None:
    """Log what the server prints, until it ends."""
    with output:
        for line in output:
            log.info("%s", line.decode("utf-8", errors="replace").rstrip())


def main() -> int:
    if sys.argv[1:] != ["run"]:
        print("Use 'mintweir service' instead.", file=sys.stderr)
        return 2
    ownership.own_new_files()
    return run_app()


if __name__ == "__main__":
    sys.exit(main())
