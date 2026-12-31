"""The state of a setup that the whole machine shares, and who may read each part.

The Linux packages keep it in ``/var/lib/mintweir``. The account ``mintweir-admin``
owns it, so that the service cannot change its own configuration. The service's
account reads the model key, and members of a group read the key of the local proxy.
The Azure sign-in, which can manage the whole account, stays with its owner.
"""

import os
from pathlib import Path
import sys

from mintweir.shared import paths

STATE = paths.SHARED_STATE
SERVICE = "mintweir.service"
# The account of the proxy has a group of the same name.
SERVICE_GROUP = "mintweir"
ADMINISTRATOR = "mintweir-admin"
CLIENT_GROUP = "mintweir-users"


def in_use() -> bool:
    """Whether this command works on the shared setup."""
    return paths.state_root() == STATE


def share(source: Path, destination: Path) -> None:
    """Give a new file the access that its destination should have.

    Called before the file appears there, so that it is never readable by more
    accounts than intended, and never missing for the service. Any file that is
    not listed stays private to its owner.
    """
    if sys.platform != "win32":
        if not destination.is_relative_to(STATE):
            return

        access = _access(destination.relative_to(STATE))
        if access is None:
            return

        import grp

        group, mode = access
        # The owner may do this as a member of the group; see the packaged sysusers.
        os.chown(source, -1, grp.getgrnam(group).gr_gid)
        os.chmod(source, mode)


def _access(path: Path) -> tuple[str, int] | None:
    """Return the group and mode for a file, or None if only the owner may read it."""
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


NEEDS_ROOT = (
    "This belongs to the setup that this machine shares; run it with sudo. For a "
    "setup of your own, run 'mintweir setup'."
)


def leave_shared_state() -> None:
    """Have a user of the packages work on a setup of their own.

    Setup and the sign-in begin one, so they must not find the shared one instead.
    Root, and whoever chose a directory, stay where they are.
    """
    if sys.platform != "win32":
        chosen = os.environ.get(paths.STATE_VARIABLE)
        if paths.is_packaged() and not chosen and os.geteuid() != 0:
            paths.use(paths.own_state())


def continue_own_setup() -> None:
    """Go on with a setup that a user began by signing in.

    Until it is complete, it does not count as one: whoever only uses the shared proxy
    must not lose it because of a sign-in.
    """
    if (paths.own_state() / ".secrets" / "azure-login.json").exists():
        leave_shared_state()


def is_elsewhere(filename: object) -> bool:
    """Whether a file is known and does not belong to the shared state."""
    return isinstance(filename, str) and not Path(filename).is_relative_to(STATE)


def require_root() -> None:
    """Refuse to configure the shared proxy as another user.

    Asked first, so that nobody answers questions whose result cannot be saved.
    """
    if sys.platform != "win32" and in_use() and os.geteuid() != 0:
        raise PermissionError(NEEDS_ROOT)


def use_advice(command: str) -> str:
    """Say how a user gets access to the shared proxy."""
    if command in ("start", "launch"):
        return (
            "Only the service can read the shared proxy's Azure key. "
            f"Start it with 'sudo systemctl start {SERVICE}'."
        )
    return (
        f"Only members of the {CLIENT_GROUP} group can use the shared proxy. "
        f"Run 'sudo usermod -aG {CLIENT_GROUP} YOUR_USER', then sign in again."
    )
