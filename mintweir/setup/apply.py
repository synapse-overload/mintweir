"""Carries out a plan. Everything here can be repeated."""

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
from mintweir.shared.upstream_credentials import responses_endpoint


class FirewallNotChanged(FoundryError):
    """The proxy is configured, but Azure may not admit this machine yet."""


def apply(plan: Plan) -> None:
    """Configure the proxy for an account, changing Azure last and only if asked.

    Everything here can be repeated, so after a failure setup is simply rerun.
    """
    target = plan.target
    with keys.credential_update():
        keys.refresh_target(target)

    endpoint = sync.sync_deployments(
        AccountSelection(target.subscription, target.resource_group, target.name),
        warn=not plan.update_firewall,
    )
    _save_local(plan.port)
    _start_own_proxy(plan.port)

    if plan.update_firewall:
        try:
            address = foundry_firewall.update(
                paths.state_root(),
                target,
                old_ip=plan.old_ip,
                keep_existing=plan.old_ip is None,
            )
        except (FoundryError, OSError) as error:
            raise FirewallNotChanged(
                "Everything except the Azure firewall is configured. Fix this "
                "problem, then run 'mintweir firewall --keep-existing': "
                f"{error}"
            ) from None
        print(f"The Azure firewall admits this machine's address, {address}.")
        # Until now, the firewall may have kept the models from answering.
        sync.detect_again(endpoint)


def apply_offline(plan: OfflinePlan) -> None:
    """Configure the proxy from files, without contacting Azure."""
    try:
        endpoint = responses_endpoint(plan.endpoint)
        check_snapshot_text(plan.snapshot, endpoint)
    except ValueError as error:
        raise FoundryError(f"Cannot use the endpoint or snapshot: {error}") from None

    with keys.credential_update():
        atomic_write(snapshot_path(paths.state_root(), endpoint), plan.snapshot)
        keys.publish_credentials(None, endpoint, plan.key)
    _save_local(plan.port)
    _start_own_proxy(plan.port)


def _save_local(port: int) -> None:
    settings.save(port=port)
    try:
        credentials.proxy_key(credentials.default_key_path(), create=True)
    except ValueError as error:
        raise FoundryError(str(error)) from None


def _runs_for_this_user() -> bool:
    """Whether the proxy runs in the background for the user who set it up."""
    own_service = service.available() and not system_state.in_use()
    return own_service or windows_app.available()


def _start_own_proxy(port: int) -> None:
    """Start the background proxy of this user.

    Before the firewall, whose failure must leave everything else configured. A
    shared one is started later, by root.
    """
    if not _runs_for_this_user():
        return

    print("\nStarting the proxy; this can take a minute...", flush=True)
    if windows_app.available():
        windows_app.register()
        windows_app.restart(port)
    else:
        service.enable(port)


def report(port: int) -> None:
    """Start a shared proxy, and say what comes next."""
    program = "mintweir"
    if _runs_for_this_user():
        print(
            f"Setup is complete. The proxy listens on {base_url(port)}, and starts "
            "whenever you sign in.\n"
            f"Now run '{program} configure' to add the models to Copilot CLI."
        )
        return

    if system_state.in_use():
        print("\nStarting the service; this can take a minute...", flush=True)
        started = service.enable(port)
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
