"""The state of a system-wide installation, and who may read each part of it.

The packages keep it in ``/var/lib/mintweir``. Root owns all of it, so
that the service cannot change its own configuration. The service account reads
the model key, and members of a group read the key of the local proxy. The Azure
sign-in, which can manage the whole account, stays with root.
"""

import os
from pathlib import Path
import sys

from mintweir.shared import paths

STATE = Path("/var/lib/mintweir")
SERVICE = "mintweir.service"
SERVICE_GROUP = "mintweir"
CLIENT_GROUP = "mintweir-users"


def in_use() -> bool:
    """Whether this command works on the system-wide installation."""
    return paths.state_root() == STATE


def share(source: Path, destination: Path) -> None:
    """Give a new file the access that its destination should have.

    Called before the file appears there, so that it is never readable by more
    accounts than intended, and never missing for the service. Any file that is
    not listed stays private to root.
    """
    if sys.platform != "win32":
        if os.geteuid() != 0 or not destination.is_relative_to(STATE):
            return

        access = _access(destination.relative_to(STATE))
        if access is None:
            return

        import grp

        group, mode = access
        os.chown(source, 0, grp.getgrnam(group).gr_gid)
        os.chmod(source, mode)


def _access(path: Path) -> tuple[str, int] | None:
    """Return the group and mode for a file, or None if only root may read it."""
    match path.parts:
        case (".secrets", "foundry.json"):
            return SERVICE_GROUP, 0o640
        case (".secrets", "proxy.key"):
            return CLIENT_GROUP, 0o640
        case (".local", "settings.json"):
            return CLIENT_GROUP, 0o640
        case (".local", "foundry-deployments", name) if name.endswith(".json"):
            return CLIENT_GROUP, 0o640
        case _:
            return None


NEEDS_ROOT = "This changes the system-wide configuration; run it with sudo."


def require_root() -> None:
    """Refuse to configure the system-wide proxy as another user.

    Asked first, so that nobody answers questions whose result cannot be saved.
    """
    if sys.platform != "win32" and in_use() and os.geteuid() != 0:
        raise PermissionError(NEEDS_ROOT)


def use_advice(command: str) -> str:
    """Say how a user gets access to the system-wide proxy."""
    if command in ("start", "launch"):
        return (
            "Only the service can read the system-wide proxy's Azure key. "
            f"Start it with 'sudo systemctl start {SERVICE}'."
        )
    return (
        f"Only members of the {CLIENT_GROUP} group can use the system-wide proxy. "
        f"Run 'sudo usermod -aG {CLIENT_GROUP} YOUR_USER', then sign in again."
    )
