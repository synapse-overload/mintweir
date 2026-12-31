"""The systemd units that run the proxy on Linux, and the port they hold.

systemd opens the proxy's port, not the proxy. The port therefore stays taken
while the service starts, restarts or fails. Otherwise any user of the machine
could listen there in the meantime, and the clients would send that user their
key and prompts.

There are two kinds. The units of a shared setup ship in the package, belong to the
system's systemd, and only root can change them; the chosen port goes into a drop-in
file next to them. A user's own setup has units in their home directory, which their
own systemd runs while they are signed in. ``proxy/windows_app.py`` does the same on
Windows.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys

from mintweir.proxy.address import HOST
from mintweir.shared import paths, settings, system_state
from mintweir.shared.system_state import SERVICE, in_use

SOCKET = "mintweir.socket"

# systemd documents this directory as the way to tell that it is running.
SYSTEMD_RUNNING = Path("/run/systemd/system")

PORT_FILE = Path("/etc/systemd/system") / f"{SOCKET}.d" / "port.conf"


@dataclass(frozen=True)
class _Systemd:
    """One systemd, and the files that tell it about a port."""

    options: tuple[str, ...]
    environment: Mapping[str, str] | None
    files: Callable[[int], dict[Path, str]]

    def is_(self, state: str, unit: str) -> bool:
        command = ["systemctl", *self.options, f"is-{state}", "--quiet", unit]
        done = subprocess.run(command, env=self.environment, check=False)
        return done.returncode == 0

    def run(self, action: str, *units: str) -> None:
        done = subprocess.run(
            ["systemctl", *self.options, action, *units],
            env=self.environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        if done.returncode == 0:
            return

        unit = units[0] if units else "systemd"
        problem = f"Could not {action} {unit}; see '{self.log(unit)}'."
        if (action, unit) == ("start", SOCKET):
            problem += " Another program may be using the port."
        raise OSError(problem)

    def reads(self, directory: Path) -> bool:
        """Whether it looks for units in a directory, whose name may have spaces."""
        done = subprocess.run(
            ["systemctl", *self.options, "show", "-P", "UnitPath"],
            env=self.environment,
            stdout=subprocess.PIPE,
            text=True,
            check=False,
        )
        return f" {directory} " in f" {done.stdout.strip()} "

    def log(self, unit: str = SERVICE) -> str:
        return " ".join(["journalctl", *self.options, "-u", unit])

    def hold(self, port: int) -> None:
        """Have systemd listen on the port, without letting go of it needlessly."""
        files = self.files(port)
        if self.is_("active", SOCKET) and _written(files):
            return

        # Stopped before the files change: after an interruption the socket is then
        # inactive, and running this again does not mistake the old port for the
        # new. The service goes first, because a version without the socket unit
        # holds the port itself.
        if in_use() or all(path.exists() for path in files):
            # Before the first setup of a user, their systemd knows neither.
            self.run("stop", SERVICE)
            self.run("stop", SOCKET)
        self.write(files)
        self.run("start", SOCKET)

    def write(self, files: dict[Path, str]) -> None:
        """Publish the files, readable by everyone like any unit."""
        for path, text in files.items():
            path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            # systemd does not read a file with this name.
            draft = path.with_suffix(".new")
            draft.write_text(text, encoding="utf-8")
            draft.chmod(0o644)
            os.replace(draft, path)
        self.run("daemon-reload")


def _systemd() -> _Systemd | None:
    """Return the systemd that runs this setup's proxy.

    There is none in a container without systemd, or for a state directory that
    somebody chose; such a proxy runs in the foreground.
    """
    if in_use():
        if not SYSTEMD_RUNNING.is_dir():
            return None
        return _Systemd((), None, _shared_files)

    if not paths.is_packaged() or paths.state_root() != paths.own_state():
        return None
    runtime = _users_runtime()
    if runtime is None:
        return None
    environment = {**os.environ, "XDG_RUNTIME_DIR": str(runtime)}
    return _Systemd(("--user",), environment, _own_files)


def _users_runtime() -> Path | None:
    """Return the directory through which this user's systemd is reached, if it runs.

    A shell started with "su" does not name it.
    """
    if sys.platform != "win32":
        named = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        return Path(named) if (Path(named) / "systemd" / "private").exists() else None
    else:
        return None


# --- For setup ----------------------------------------------------------------


def available() -> bool:
    """Whether there is a service to manage."""
    return _systemd() is not None


def holds_port() -> bool:
    """Whether the installed proxy may be what is using its configured port."""
    systemd = _systemd()
    return systemd is not None and any(
        systemd.is_("active", unit) for unit in (SOCKET, SERVICE)
    )


def enable(port: int) -> bool:
    """Run the service from now on, with the new configuration.

    Returns False where there is no service to manage. Waits until the proxy
    accepts requests.
    """
    systemd = _systemd()
    if systemd is None:
        return False

    systemd.hold(port)
    # The unit names the socket in "Also=", so this enables both.
    systemd.run("enable", SERVICE)
    systemd.run("restart", SERVICE)
    return True


# --- Commands -----------------------------------------------------------------


def check_available() -> None:
    """Raise ValueError, with what to use instead, where there is no service."""
    if not available():
        raise ValueError(
            "There is no service here; run the proxy with 'mintweir start'."
        )


def start() -> None:
    systemd = _to_change()
    _require_setup()
    systemd.run("start", SOCKET)
    systemd.run("start", SERVICE)


def stop() -> bool:
    """Stop the service and let go of the port. Returns whether either was in use."""
    systemd = _to_change()
    used = holds_port()
    # The socket first: a request would start the service again.
    systemd.run("stop", SOCKET, SERVICE)
    return used


def restart(port: int) -> None:
    """Have the service use the current configuration, starting it if necessary."""
    systemd = _to_change()
    _require_setup()
    systemd.hold(port)
    systemd.run("restart", SERVICE)


def show_status() -> int:
    """Print the state of the service; returns 1 unless it runs."""
    systemd = _systemd()
    assert systemd is not None
    running = systemd.is_("active", SERVICE)
    held = systemd.is_("active", SOCKET)

    if running:
        state = "running"
    elif held:
        state = "starts with the next request"
    else:
        state = "stopped"
    shared = "shared by this machine" if in_use() else "your own"
    print(f"State:     {state}")
    print(f"Port:      {settings.saved_port()}")
    print(f"Setup:     {shared}, in {paths.state_root()}")
    print(f"Log:       {systemd.log()}")
    return 0 if running else 1


def _require_setup() -> None:
    """Refuse to start what systemd would skip without an error."""
    if not paths.is_set_up(paths.state_root()):
        raise OSError("Nothing is configured yet; run 'mintweir setup' first.")


def _to_change() -> _Systemd:
    """Return the systemd to change, which for a shared setup only root may."""
    systemd = _systemd()
    assert systemd is not None
    if sys.platform != "win32" and in_use() and os.geteuid() != 0:
        raise PermissionError(system_state.NEEDS_ROOT)
    return systemd


# --- After an upgrade ---------------------------------------------------------


def after_upgrade() -> None:
    """Give a service that an earlier version set up the units of this one.

    Only for a shared setup. Earlier versions had no socket unit. A service that
    someone stopped or disabled stays that way.
    """
    systemd = _systemd()
    if systemd is None or not in_use():
        return

    enabled, running = systemd.is_("enabled", SERVICE), systemd.is_("active", SERVICE)
    if not (enabled or running):
        return

    port = settings.saved_port()
    if running:
        systemd.hold(port)
    elif not systemd.is_("active", SOCKET):
        systemd.write(_shared_files(port))

    if enabled:
        systemd.run("enable", SERVICE)
    if running:
        systemd.run("restart", SERVICE)


# --- Files --------------------------------------------------------------------


def _shared_files(port: int) -> dict[Path, str]:
    # The empty assignment removes the packaged port.
    text = (
        "# Written by 'mintweir setup'.\n"
        "[Socket]\nListenStream=\n"
        f"ListenStream={HOST}:{port}\n"
    )
    return {PORT_FILE: text}


def _own_files(port: int) -> dict[Path, str]:
    """Return the units of a user's own setup.

    They name its directory, because the user's systemd does not see a variable that
    is only set in a shell.
    """
    state = str(paths.state_root())
    if not state.isprintable():
        raise OSError(f"systemd cannot use the directory {state!r}.")
    # systemd replaces "%" and, inside quotes, what follows a backslash.
    plain = state.replace("%", "%%")
    quoted = plain.replace("\\", r"\\").replace('"', r"\"")

    directory = _users_units()
    files = {}
    for name, template in ((SERVICE, paths.USER_SERVICE), (SOCKET, paths.USER_SOCKET)):
        text = template.read_text(encoding="utf-8")
        for placeholder, value in (
            ("@QUOTED_STATE@", quoted),
            ("@STATE@", plain),
            ("@PORT@", str(port)),
        ):
            text = text.replace(placeholder, value)
        files[directory / name] = text
    return files


def _users_units() -> Path:
    """Return where the user's systemd looks for units of the user.

    That is not where XDG_CONFIG_HOME says, if only a shell sets it.
    """
    usual = Path.home() / ".config" / "systemd" / "user"
    configured = os.environ.get("XDG_CONFIG_HOME", "")
    if not os.path.isabs(configured):
        return usual

    systemd = _systemd()
    assert systemd is not None
    chosen = Path(configured) / "systemd" / "user"
    return chosen if systemd.reads(chosen) else usual


def _written(files: dict[Path, str]) -> bool:
    """Whether every file has this content already."""
    try:
        return all(
            path.read_text(encoding="utf-8") == text for path, text in files.items()
        )
    except FileNotFoundError:
        return False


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
