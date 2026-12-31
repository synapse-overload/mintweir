"""How ``mintweir service`` reaches the app that supervises the proxy.

A named pipe on Windows. Whoever sends a command proves that they can read the
app's token, a private file, and the app proves the same to them.
"""

from collections.abc import Callable
from dataclasses import asdict
import hashlib
import json
from multiprocessing import AuthenticationError
from multiprocessing.connection import (
    Client,
    Connection,
    Listener,
    answer_challenge,
    deliver_challenge,
)
import os
from pathlib import Path
import sys
import threading
from typing import Any, Literal

from mintweir.proxy.supervisor import State, Supervisor

type Command = Literal["status", "stop", "restart"]

# No command is longer.
MAX_COMMAND_BYTES = 16


def address_for(state: Path) -> str:
    """Return where the app of this state directory listens."""
    if sys.platform == "win32":
        name = os.path.normcase(state).encode("utf-8")
        return rf"\\.\pipe\mintweir-{hashlib.sha256(name).hexdigest()[:16]}"
    else:
        # There is no app here, but its tests run on every system.
        return str(state / "app.sock")


class Control:
    """The app's side. Raises OSError if another app has the address already."""

    def __init__(self, address: str) -> None:
        self._address = address
        self._listener = Listener(address)
        self._closed = False
        self._thread: threading.Thread | None = None

    def serve(self, supervisor: Supervisor, token: bytes) -> None:
        """Answer commands in the background until ``close``."""
        commands: dict[str, Callable[[], None]] = {
            "status": lambda: None,
            "stop": supervisor.stop,
            "restart": supervisor.restart,
        }

        def answer(connection: Connection[Any, Any]) -> None:
            with connection:
                try:
                    deliver_challenge(connection, token)
                    answer_challenge(connection, token)
                    command = connection.recv_bytes(MAX_COMMAND_BYTES).decode("ascii")
                    if command in commands:
                        commands[command]()
                        state = asdict(supervisor.state())
                        connection.send_bytes(json.dumps(state).encode())
                except AuthenticationError, EOFError, OSError, ValueError:
                    pass  # Not one of our commands, or it did not wait.

        def accept() -> None:
            while not self._closed:
                try:
                    connection = self._listener.accept()
                except OSError, EOFError:
                    continue
                # Each in its own thread: a silent client must not block others.
                threading.Thread(target=answer, args=[connection], daemon=True).start()

        self._thread = threading.Thread(target=accept, daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Give up the address."""
        if self._closed:
            return
        self._closed = True

        if self._thread is not None:
            # Closing a listener does not wake up who waits for a connection.
            Client(self._address).close()
            self._thread.join()
        self._listener.close()


def ask(address: str, token: bytes, command: Command) -> State | None:
    """Send a command and return the app's state, or None if no app runs."""
    try:
        with Client(address, authkey=token) as connection:
            connection.send_bytes(command.encode("ascii"))
            return State(**json.loads(connection.recv_bytes()))
    except FileNotFoundError, ConnectionError, EOFError:
        return None  # There is none, or it just ended.
    except AuthenticationError:
        raise OSError("The MintWeir app refused the command.") from None
