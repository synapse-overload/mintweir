"""The setup command: configure the proxy on this machine.

The questions and the command-line flags both produce a Plan, and ``apply``
carries it out, so that an automated installation does exactly what the
interactive one does.
"""

from dataclasses import asdict, dataclass
from pathlib import Path
import sys

from . import (
    foundry_account,
    foundry_deployments,
    foundry_firewall,
    foundry_keys,
    foundry_sync,
    paths,
    proxy,
    settings,
    system_service,
    system_state,
)
from .foundry_account import AccountSelection, Target
from .foundry_azure import FoundryError
from .private_files import atomic_write
from .upstream_credentials import responses_endpoint, valid_key

MAX_KEY_LENGTH = 1024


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


def setup(options: SetupOptions) -> None:
    """Collect the choices, then configure this machine."""
    system_state.require_root()

    if options.non_interactive or _given(options.offline()):
        plan = plan_from_flags(options)
    else:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise FoundryError(
                "Setup asks questions and needs a terminal. "
                "Use --non-interactive with the flags instead."
            )
        # Imported here: an automated installation needs no terminal library.
        from . import foundry_setup_screens

        chosen = foundry_setup_screens.ask(options)
        if chosen is None:
            print("Setup cancelled; nothing was changed.")
            return
        plan = chosen

    check_port(plan.port)
    if isinstance(plan, OfflinePlan):
        apply_offline(plan)
    else:
        apply(plan)


# --- Choices from flags -------------------------------------------------------


def _given(flags: dict[str, object]) -> list[str]:
    """Return the names of the flags that were used."""
    return [name for name, value in flags.items() if value is not None]


def plan_from_flags(options: SetupOptions) -> Plan | OfflinePlan:
    """Build the plan from flags alone, naming every missing one at once."""
    offline = bool(_given(options.offline()))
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


def _flags(names: list[str]) -> str:
    return ", ".join(f"--{name.replace('_', '-')}" for name in names)


def port_value(value: str) -> int:
    """Check a port given by the user."""
    try:
        port = int(value)
    except ValueError:
        port = 0

    if not 1 <= port <= 65535:
        raise ValueError("must be a number between 1 and 65535")
    return port


def check_port(port: int) -> None:
    """Refuse a port that another program is using.

    The proxy that an earlier setup configured may be the one using it.
    """
    try:
        proxy.launch_port(port)
    except ValueError:
        if _own_proxy_may_use(port):
            return
        raise FoundryError(
            f"Port {port} is not available on this machine; choose another one."
        ) from None


def _own_proxy_may_use(port: int) -> bool:
    """Whether an earlier setup chose this port, and its proxy may be running.

    Only systemd can answer the second part. Without it, "mintweir start" finds
    out, because it refuses to run on a port that it cannot open.
    """
    try:
        if not settings.settings_path().exists() or settings.saved_port() != port:
            return False
    except ValueError:
        return False  # Setup is what repairs damaged settings.

    return system_service.holds_port() or not system_service.available()


# --- Configuration ------------------------------------------------------------


def apply(plan: Plan) -> None:
    """Configure the proxy for an account, changing Azure last and only if asked.

    Everything here can be repeated, so after a failure setup is simply rerun.
    """
    target = plan.target
    with foundry_keys.credential_update():
        foundry_keys.refresh_target(target)

    foundry_sync.sync_deployments(
        AccountSelection(target.subscription, target.resource_group, target.name)
    )
    _save_local(plan.port)

    if plan.update_firewall:
        try:
            address = foundry_firewall.update(
                paths.state_root(),
                target.subscription,
                target.resource_group,
                target.name,
                old_ip=plan.old_ip,
                keep_existing=plan.old_ip is None,
            )
        except (FoundryError, OSError) as error:
            raise FoundryError(
                "Everything except the Azure firewall is configured. Fix this "
                "problem, then run 'mintweir firewall --keep-existing': "
                f"{error}"
            ) from None
        print(f"The Azure firewall admits this machine's address, {address}.")

    _report(plan.port)


def apply_offline(plan: OfflinePlan) -> None:
    """Configure the proxy from files, without contacting Azure."""
    try:
        endpoint = responses_endpoint(plan.endpoint)
        text = plan.snapshot.read_text(encoding="utf-8")
        foundry_deployments.check_snapshot_text(text, endpoint)
    except (OSError, ValueError) as error:
        raise FoundryError(f"Cannot use the endpoint or snapshot: {error}") from None

    key = read_key(plan.key_file)

    with foundry_keys.credential_update():
        atomic_write(
            foundry_deployments.snapshot_path(paths.state_root(), endpoint), text
        )
        foundry_keys.publish_credentials(None, endpoint, key)
    _save_local(plan.port)
    _report(plan.port)


def read_key(source: str) -> str:
    """Read the Azure key from a file, or from standard input for "-".

    It is never a flag, because every user of the machine can list those.
    """
    try:
        if source == "-":
            text = sys.stdin.read(MAX_KEY_LENGTH)
        else:
            with Path(source).open(encoding="utf-8") as stream:
                text = stream.read(MAX_KEY_LENGTH)
    except OSError, ValueError:
        raise FoundryError("Cannot read the key file.") from None

    key = text.strip()
    if not valid_key(key):
        raise FoundryError("The key file must hold one key and nothing else.")
    return key


def _save_local(port: int) -> None:
    settings.save(port=port)
    try:
        proxy.proxy_key(proxy.default_key_path(), create=True)
    except ValueError as error:
        raise FoundryError(str(error)) from None


def _report(port: int) -> None:
    program = "mintweir"
    if system_state.in_use():
        print("\nStarting the service; this can take a minute...", flush=True)
        started = system_service.restart(port)
        print(
            f"Setup is complete. The proxy {'listens' if started else 'will listen'} "
            f"on {proxy.base_url(port)}."
        )
        if not started:
            print(f"systemd is not running here; start it with '{program} start'.")
        print(
            "Everyone who should use it needs to join the group "
            f"{system_state.CLIENT_GROUP} and sign in again, and then runs "
            f"'{program} configure' to add the models to Copilot CLI."
        )
        return

    print(
        f"\nSetup is complete. The proxy will listen on {proxy.base_url(port)}.\n"
        f"Its files are in {paths.state_root()}; clients authenticate with the "
        "key in .secrets/proxy.key there.\n"
        "Start it with 'mintweir start', then add the models to "
        "Copilot CLI with 'mintweir configure'."
    )
