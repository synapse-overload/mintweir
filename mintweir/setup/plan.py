"""What setup will configure, from the flags or from the answers to its questions."""

from dataclasses import asdict, dataclass
from pathlib import Path

from mintweir.foundry import account as foundry_account
from mintweir.foundry.account import AccountSelection, Target
from mintweir.foundry.azure import FoundryError
from mintweir.proxy import address, service, windows_app
from mintweir.shared import settings


@dataclass(frozen=True)
class SetupOptions:
    """What the flags answer; None leaves a choice open."""

    account: AccountSelection
    non_interactive: bool
    port: int | None
    firewall: str | None
    old_ip: str | None
    endpoint: str | None
    key_file: str | None
    snapshot: Path | None

    def for_account(self) -> dict[str, object]:
        """Return the flags that a setup with an Azure sign-in needs."""
        return {**asdict(self.account), "firewall": self.firewall}

    @property
    def is_offline(self) -> bool:
        return bool(_given(self.offline()))

    def offline(self) -> dict[str, object]:
        """Return the flags that a setup without an Azure sign-in needs."""
        return {
            "endpoint": self.endpoint,
            "key_file": self.key_file,
            "snapshot": self.snapshot,
        }


@dataclass(frozen=True)
class Plan:
    """What to configure from an account that this machine can read."""

    target: Target
    port: int
    update_firewall: bool
    old_ip: str | None = None


@dataclass(frozen=True)
class OfflinePlan:
    """What to configure without an Azure sign-in on this machine."""

    endpoint: str
    key_file: str
    snapshot: Path
    port: int


def plan_from_flags(options: SetupOptions) -> Plan | OfflinePlan:
    """Build the plan from flags alone, naming every missing one at once."""
    offline = options.is_offline
    required = options.offline() if offline else options.for_account()
    required["port"] = options.port

    if missing := [name for name, value in required.items() if value is None]:
        raise FoundryError(f"Missing required flags: {_flags(missing)}.")

    unused = _given({**options.for_account(), "old_ip": options.old_ip})
    if offline and unused:
        raise FoundryError(
            f"{_flags(unused)} cannot be combined with a setup without Azure sign-in."
        )

    # Checked above, but only by name.
    assert options.port is not None
    if offline:
        assert options.endpoint is not None
        assert options.key_file is not None
        assert options.snapshot is not None
        return OfflinePlan(
            options.endpoint, options.key_file, options.snapshot, options.port
        )

    update_firewall = options.firewall == "update"
    if options.old_ip is not None and not update_firewall:
        raise FoundryError("--old-ip needs --firewall update.")

    target = foundry_account.resolve_target(options.account)
    return Plan(target, options.port, update_firewall, options.old_ip)


def _given(flags: dict[str, object]) -> list[str]:
    """Return the names of the flags that were used."""
    return [name for name, value in flags.items() if value is not None]


def _flags(names: list[str]) -> str:
    return ", ".join(f"--{name.replace('_', '-')}" for name in names)


def port_value(value: str) -> int:
    """Check a port given by the user."""
    try:
        port = int(value)
    except ValueError:
        port = 0

    if not settings.is_port(port):
        raise ValueError("must be a number between 1 and 65535")
    return port


def check_port(port: int) -> None:
    """Refuse a port that another program is using.

    The proxy that an earlier setup configured may be the one using it.
    """
    try:
        address.launch_port(port)
    except ValueError:
        if _own_proxy_may_use(port):
            return
        raise FoundryError(
            f"Port {port} is not available on this machine; choose another one."
        ) from None


def _own_proxy_may_use(port: int) -> bool:
    """Whether an earlier setup chose this port, and its proxy may be running.

    Only systemd or the Windows app can answer the second part. Without them,
    "mintweir start" finds out, because it refuses to run on a port that it cannot
    open.
    """
    try:
        if not settings.settings_path().exists() or settings.saved_port() != port:
            return False
    except ValueError:
        return False  # Setup is what repairs damaged settings.

    if windows_app.available():
        return windows_app.holds_port(port)
    return service.holds_port() or not service.available()
