"""The few choices, none of them secret, that the commands share.

Users of a system-wide proxy cannot read the credentials, so the endpoint is
repeated here: it tells them which deployment snapshot belongs to the proxy.
"""

import json
from pathlib import Path
from typing import Any

from mintweir.shared import paths
from mintweir.shared.private_files import atomic_write, read_json

# The highest port that no system hands out by itself: Linux gives programs that
# ask for any port one from 32768 up, and Windows and macOS from 49152 up. One of
# those could be taken before the proxy starts.
DEFAULT_PORT = 32767


def settings_path() -> Path:
    return paths.state_root() / ".local" / "settings.json"


def _read() -> dict[str, Any]:
    """Return the saved settings, or none if nothing was saved.

    A damaged file is an error: silently serving on another port would leave
    the configured clients without a proxy.
    """
    try:
        return read_json(settings_path()) or {}
    except ValueError:
        raise _invalid() from None


def _invalid() -> ValueError:
    return ValueError(
        f"Invalid settings in {settings_path()}; run 'mintweir setup' again."
    )


def is_port(value: object) -> bool:
    """Whether a program can listen on this port, and clients can be given it."""
    return type(value) is int and 1 <= value <= 65535


def saved_port() -> int:
    """Return the port that setup saved, or the default."""
    port: int = _read().get("port", DEFAULT_PORT)
    if not is_port(port):
        raise _invalid()
    return port


def has_port() -> bool:
    """Whether a port was ever saved, rather than left to the default."""
    return "port" in _read()


def saved_endpoint() -> str:
    """Return the endpoint of the account that the proxy uses."""
    endpoint = _read().get("endpoint")
    if not isinstance(endpoint, str):
        raise _invalid()
    return endpoint


def save(**changes: int | str) -> None:
    """Change some settings and keep the others, replacing a damaged file."""
    try:
        current = _read()
    except ValueError:
        current = {}
    atomic_write(settings_path(), json.dumps(current | changes) + "\n")
