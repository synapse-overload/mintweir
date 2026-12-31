"""Keeps one server running, as systemd does for an installation on Linux.

It knows nothing about how the server is started or who controls it, so that the
rules for restarting are the same, and tested, on every system.
"""

from collections.abc import Callable
from dataclasses import dataclass
import logging
import subprocess
import threading
import time

import yaml

from mintweir.proxy.process import stop_proxy

log = logging.getLogger(__name__)

# The packaged systemd unit waits as long.
RESTART_DELAY_SECONDS = 10

# How soon the end of a server is noticed.
POLL_SECONDS = 0.5

# Damaged settings, a missing key and the like: someone may repair them, and until
# then the port must stay taken.
REPAIRABLE = (OSError, ValueError, yaml.YAMLError)


@dataclass(frozen=True)
class State:
    """What ``mintweir service status`` reports."""

    port: int
    running: bool
    since: float | None
    restarts: int
    problem: str | None


class Supervisor:
    """Starts a server, and another one whenever it ends by itself.

    ``run`` belongs to one thread. The other methods may be called from any.
    """

    def __init__(
        self,
        port: int,
        spawn: Callable[[], subprocess.Popen[bytes]],
        *,
        delay: float = RESTART_DELAY_SECONDS,
    ) -> None:
        self._port = port
        self._spawn = spawn
        self._delay = delay

        self._changed = threading.Condition()
        self._stopping = False
        self._restarting = False
        self._since: float | None = None
        self._restarts = 0
        self._problem: str | None = None

    def run(self) -> None:
        """Keep a server running until ``stop`` is called."""
        while not self._stopping:
            process = self._start()
            if process is not None:
                try:
                    self._watch(process)
                finally:
                    stop_proxy(process)
                    self._ended(process)

            self._pause()

    def stop(self) -> None:
        """End the server and ``run``."""
        with self._changed:
            self._stopping = True
            self._changed.notify_all()

    def restart(self) -> None:
        """Replace the server at once, for example to use a new key."""
        with self._changed:
            self._restarting = True
            self._problem = None
            self._changed.notify_all()

    def state(self) -> State:
        with self._changed:
            return State(
                port=self._port,
                running=self._since is not None,
                since=self._since,
                restarts=self._restarts,
                problem=self._problem,
            )

    def _start(self) -> subprocess.Popen[bytes] | None:
        """Start a server, or record why that failed."""
        with self._changed:
            # Any change that asked for a restart is read from here on.
            self._restarting = False

        try:
            process = self._spawn()
        except REPAIRABLE as error:
            self._report(str(error))
            return None

        with self._changed:
            self._since = time.time()
            self._problem = None
        return process

    def _watch(self, process: subprocess.Popen[bytes]) -> None:
        """Wait until the server ends, or should."""
        with self._changed:
            while process.poll() is None and not self._interrupted():
                self._changed.wait(POLL_SECONDS)

    def _ended(self, process: subprocess.Popen[bytes]) -> None:
        """Record that no server runs, and whether that was wanted."""
        with self._changed:
            self._since = None
            if self._interrupted():
                return
            self._restarts += 1
        self._report(f"The server ended with status {process.returncode}.")

    def _pause(self) -> None:
        """Wait before the next attempt, unless someone asks for something."""
        with self._changed:
            self._changed.wait_for(self._interrupted, self._delay)

    def _interrupted(self) -> bool:
        return self._stopping or self._restarting

    def _report(self, problem: str) -> None:
        with self._changed:
            self._problem = problem
        log.error("%s Trying again in %g seconds.", problem, self._delay)
