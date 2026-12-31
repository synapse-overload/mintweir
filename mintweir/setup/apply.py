"""Carries out a plan. Everything here can be repeated."""

from pathlib import Path
import sys

from mintweir.foundry import firewall as foundry_firewall
from mintweir.foundry import keys, sync
from mintweir.foundry.account import AccountSelection
from mintweir.foundry.azure import FoundryError
from mintweir.proxy import credentials, service, windows_app
from mintweir.proxy.address import base_url
from mintweir.setup.plan import OfflinePlan, Plan
from mintweir.shared import paths, settings, system_state
from mintweir.shared.private_files import atomic_write
from mintweir.shared.snapshot import check_snapshot_text, snapshot_path
from mintweir.shared.upstream_credentials import responses_endpoint, valid_key

MAX_KEY_LENGTH = 1024


def apply(plan: Plan) -> None:
    """Configure the proxy for an account, changing Azure last and only if asked.

    Everything here can be repeated, so after a failure setup is simply rerun.
    """
    target = plan.target
    with keys.credential_update():
        keys.refresh_target(target)

    sync.sync_deployments(
        AccountSelection(target.subscription, target.resource_group, target.name)
    )
    _save_local(plan.port)
    _start_app(plan.port)

    if plan.update_firewall:
        try:
            address = foundry_firewall.update(
                paths.state_root(),
                target,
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
        check_snapshot_text(text, endpoint)
    except (OSError, ValueError) as error:
        raise FoundryError(f"Cannot use the endpoint or snapshot: {error}") from None

    key = read_key(plan.key_file)

    with keys.credential_update():
        atomic_write(snapshot_path(paths.state_root(), endpoint), text)
        keys.publish_credentials(None, endpoint, key)
    _save_local(plan.port)
    _start_app(plan.port)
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
        credentials.proxy_key(credentials.default_key_path(), create=True)
    except ValueError as error:
        raise FoundryError(str(error)) from None


def _start_app(port: int) -> None:
    """Start the installed app on Windows; elsewhere there is none.

    Before the firewall, whose failure must leave everything else configured.
    """
    if windows_app.available():
        print("\nStarting the proxy; this can take a minute...", flush=True)
        windows_app.register()
        windows_app.restart(port)


def _report(port: int) -> None:
    program = "mintweir"
    if windows_app.available():
        print(
            f"Setup is complete. The proxy listens on {base_url(port)}, and starts "
            "whenever you sign in.\n"
            f"Now run '{program} configure' to add the models to Copilot CLI."
        )
        return

    if system_state.in_use():
        print("\nStarting the service; this can take a minute...", flush=True)
        started = service.restart(port)
        print(
            f"Setup is complete. The proxy {'listens' if started else 'will listen'} "
            f"on {base_url(port)}."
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
        f"\nSetup is complete. The proxy will listen on {base_url(port)}.\n"
        f"Its files are in {paths.state_root()}; clients authenticate with the "
        "key in .secrets/proxy.key there.\n"
        "Start it with 'mintweir start', then add the models to "
        "Copilot CLI with 'mintweir configure'."
    )
