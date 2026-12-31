"""Where the package finds its own files, and where it keeps what it writes.

Every other module asks here, so that none of them assumes a source checkout.
"""

from collections.abc import Mapping
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

APPLICATION = "mintweir"

# Where the operator wants files kept. The command-line flags set the same
# variables, so that the proxy process, which gets no flags, inherits them.
STATE_VARIABLE = "MINTWEIR_STATE_DIR"
RUNTIME_VARIABLE = "MINTWEIR_RUNTIME_DIR"

# Where the Linux packages install Python with everything else, and where they keep
# the state of a setup that the whole machine shares.
PACKAGES = Path("/usr/lib/mintweir")
SHARED_STATE = Path("/var/lib/mintweir")

_PACKAGE = Path(__file__).resolve().parents[1]

# Read-only files that ship in the wheel. The template is compiled from main.bicep
# and foundry-models.json, because only the Bicep compiler can read those.
TEMPLATE = _PACKAGE / "data" / "main.json"
MODELS = _PACKAGE / "data" / "foundry-models.json"
POLICY = _PACKAGE / "data" / "litellm.policy.yaml"
# The systemd units of a user's own setup on Linux; see proxy/service.py.
USER_SERVICE = _PACKAGE / "data" / "user.service"
USER_SOCKET = _PACKAGE / "data" / "user.socket"

# The proxy process runs here. LiteLLM puts both the working directory and the
# directory two levels above it on sys.path, so a directory that the user
# happens to start from could otherwise supply modules to the proxy.
IMPORT_ROOT = _PACKAGE.parent


def _is_checkout(directory: Path) -> bool:
    """Tell this project's source tree from a site-packages directory.

    Some wheels wrongly install their pyproject.toml there, so check its name.
    """
    try:
        text = (directory / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        return False
    return f'name = "{APPLICATION}"' in text.splitlines()


def user_state_directory(
    environment: Mapping[str, str], home: Path, *, windows: bool
) -> Path:
    """Return the per-user directory for an installed copy's state."""
    if windows:
        configured = environment.get("LOCALAPPDATA", "")
        fallback = home / "AppData" / "Local"
    else:
        configured = environment.get("XDG_STATE_HOME", "")
        fallback = home / ".local" / "state"

    # The XDG specification says to ignore a relative path.
    base = Path(configured) if os.path.isabs(configured) else fallback

    # Private files refuse to pass through a link, but a linked home is common.
    return base.resolve() / APPLICATION


def _configured(variable: str) -> Path | None:
    """Return the directory that a variable names, or None if it is unset.

    A relative path would depend on where each command was started, so that
    "configure" and "start" could silently use different keys.
    """
    value = os.environ.get(variable)
    if not value:
        return None
    if not os.path.isabs(value):
        raise ValueError(f"{variable} must be an absolute path.")

    # Private files refuse to pass through a link; the operator may still use one.
    return Path(value).resolve()


def state_root(import_root: Path = IMPORT_ROOT) -> Path:
    """Return the directory that holds keys, snapshots, journals and telemetry.

    Without a setting, a checkout keeps them in its own ignored directories. An
    installed copy must not write next to its code, which an upgrade replaces.
    """
    if (configured := _configured(STATE_VARIABLE)) is not None:
        return configured
    if _is_checkout(import_root):
        return import_root
    if is_packaged(import_root):
        return _packaged_state()
    return own_state()


def is_packaged(import_root: Path | None = None) -> bool:
    """Whether this copy comes from the Linux packages."""
    return (import_root or IMPORT_ROOT).is_relative_to(PACKAGES)


def own_state() -> Path:
    """Return the directory for the state of a setup that only this user has."""
    return user_state_directory(os.environ, Path.home(), windows=os.name == "nt")


def is_set_up(state: Path) -> bool:
    return (state / ".secrets" / "foundry.json").exists()


def use(state: Path) -> None:
    """Work on this state from now on, also in child processes."""
    os.environ[STATE_VARIABLE] = str(state)


def _packaged_state() -> Path:
    """Tell the setup of the machine from that of a user, as Docker does.

    Root changes the shared one. Anyone else has their own, unless they have none
    and there is a shared one to use.
    """
    if sys.platform != "win32" and os.geteuid() == 0:
        return SHARED_STATE
    own = own_state()
    return SHARED_STATE if not is_set_up(own) and is_set_up(SHARED_STATE) else own


def secrets() -> Path:
    """Return the directory of the saved credentials and the proxy key."""
    return state_root() / ".secrets"


def user_models() -> Path:
    """Return the user's own list of models, which need not exist."""
    return state_root() / ".local" / MODELS.name


def telemetry() -> Path:
    """Return the directory of recorded telemetry and its reports."""
    return state_root() / ".local" / "telemetry"


def logs() -> Path:
    """Return the directory of the log that the Windows app writes."""
    return state_root() / ".local" / "logs"


def runtime_directory(prefix: str) -> TemporaryDirectory[str]:
    """Create a private directory for files that only matter to this process.

    It is in the system's temporary directory unless another one is configured,
    for example a container's only writable tmpfs.
    """
    parent = _configured(RUNTIME_VARIABLE)
    if parent is not None:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return TemporaryDirectory(prefix=prefix, dir=parent)


def check_configured() -> None:
    """Raise ValueError if a variable names a directory that cannot be used."""
    for variable in (STATE_VARIABLE, RUNTIME_VARIABLE):
        _configured(variable)
