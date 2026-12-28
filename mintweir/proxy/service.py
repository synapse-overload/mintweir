"""The systemd units of a system-wide installation, and the port they hold.

systemd opens the proxy's port, not the proxy. The port therefore stays taken
while the service starts, restarts or fails. Otherwise any user of the machine
could listen there in the meantime, and the clients would send that user their
key and prompts.

The units ship in the package, and only root can change them. The port that
``mintweir setup`` chose goes into a drop-in file next to them.
"""

import os
from pathlib import Path
import subprocess
import sys

from mintweir.shared import settings
from mintweir.shared.system_state import SERVICE, in_use

SOCKET = "mintweir.socket"
HOST = "127.0.0.1"

# systemd documents this directory as the way to tell that it is running.
SYSTEMD_RUNNING = Path("/run/systemd/system")

PORT_FILE = Path("/etc/systemd/system") / f"{SOCKET}.d" / "port.conf"


def available() -> bool:
    """Whether there is a service to manage.

    There is none for a private setup, or in a container without systemd.
    """
    return in_use() and SYSTEMD_RUNNING.is_dir()


def holds_port() -> bool:
    """Whether the installed proxy may be what is using its configured port."""
    return available() and (_is("active", SOCKET) or _is("active", SERVICE))


def restart(port: int) -> bool:
    """Enable the service and restart it with the new configuration.

    Returns False where there is no service to manage. Waits until the proxy
    accepts requests.
    """
    if not available():
        return False

    _hold(port)
    # The unit names the socket in "Also=", so this enables both.
    _systemctl("enable", SERVICE)
    _systemctl("restart", SERVICE)
    return True


def after_upgrade() -> None:
    """Give a service that an earlier version set up the units of this one.

    Earlier versions had no socket unit. A service that someone stopped or
    disabled stays that way.
    """
    if not available():
        return

    enabled, running = _is("enabled", SERVICE), _is("active", SERVICE)
    if not (enabled or running):
        return

    port = settings.saved_port()
    if running:
        _hold(port)
    elif not _is("active", SOCKET):
        _write_port(port)

    if enabled:
        _systemctl("enable", SERVICE)
    if running:
        _systemctl("restart", SERVICE)


def _hold(port: int) -> None:
    """Have systemd listen on the port, without letting go of it needlessly."""
    if _is("active", SOCKET) and _written_port() == _port_settings(port):
        return

    # Stopped before the file changes: after an interruption the socket is then
    # inactive, and running this again does not mistake the old port for the new.
    # The service goes first, because a version without the socket unit holds the
    # port itself.
    _systemctl("stop", SERVICE)
    _systemctl("stop", SOCKET)
    _write_port(port)
    _systemctl("start", SOCKET)


def _port_settings(port: int) -> str:
    # The empty assignment removes the packaged port.
    return (
        "# Written by 'mintweir setup'.\n"
        "[Socket]\nListenStream=\n"
        f"ListenStream={HOST}:{port}\n"
    )


def _written_port() -> str | None:
    try:
        return PORT_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _write_port(port: int) -> None:
    """Publish the drop-in file, readable by everyone like any unit."""
    PORT_FILE.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    # systemd only reads names that end in ".conf".
    draft = PORT_FILE.with_suffix(".new")
    draft.write_text(_port_settings(port), encoding="utf-8")
    draft.chmod(0o644)
    os.replace(draft, PORT_FILE)
    _systemctl("daemon-reload")


def _is(state: str, unit: str) -> bool:
    command = ["systemctl", f"is-{state}", "--quiet", unit]
    return subprocess.run(command, check=False).returncode == 0


def _systemctl(action: str, *units: str) -> None:
    result = subprocess.run(
        ["systemctl", action, *units],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    if result.returncode == 0:
        return

    unit = units[0] if units else "systemd"
    problem = f"Could not {action} {unit}; see 'journalctl -u {unit}'."
    if (action, unit) == ("start", SOCKET):
        problem += " Another program may be using the port."
    raise OSError(problem)


def main() -> int:
    """Run ``after_upgrade`` for the package's installation script."""
    try:
        after_upgrade()
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
