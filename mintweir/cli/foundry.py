"""The commands that set up this machine and manage the Azure account."""

import sys
from typing import ClassVar, override

import click
import yaml

from mintweir.cli.options import (
    FILE,
    PORT,
    Command,
    CommandGroup,
    account_flags,
    checked,
    run,
    state_flag,
    takes,
)
from mintweir.foundry import catalog, keys, sync
from mintweir.foundry import deploy as foundry_deploy
from mintweir.foundry import firewall as foundry_firewall
from mintweir.foundry import login as foundry_login
from mintweir.foundry import quotas as foundry_quotas
from mintweir.foundry.account import AccountSelection
from mintweir.foundry.azure import FoundryError
from mintweir.proxy.config import effective_config
from mintweir.setup import command
from mintweir.setup.plan import SetupOptions
from mintweir.shared import paths, privileges, system_state

# These begin or end a setup, so for a user it is their own.
OWN_SETUP = ("setup", "login", "logout")


class FoundryCommand(Command):
    expected: ClassVar[tuple[type[Exception], ...]] = (FoundryError, OSError)

    @override
    def explain(self, error: Exception) -> str:
        if isinstance(error, PermissionError) and system_state.in_use():
            return system_state.NEEDS_ROOT
        return str(error)

    @override
    def prepare(self, ctx: click.Context) -> None:
        """Talk to Azure as the account that owns the shared setup, not as root."""
        if self.name in OWN_SETUP:
            system_state.leave_shared_state()
        else:
            system_state.continue_own_setup()
            # Before anything reads a file and reports a less helpful problem.
            system_state.require_root()
        # Setup still needs root afterwards, to start the service.
        if self.name != "setup":
            privileges.become(system_state.ADMINISTRATOR)


class FoundryGroup(CommandGroup):
    command_class: type[click.Command] | None = FoundryCommand


commands = FoundryGroup(help="Set up this machine, and manage the Azure account.")


def main(argv: list[str] | None = None) -> int:
    return run(commands, argv, "foundry")


@commands.command("setup")
@account_flags
@click.option(
    "--non-interactive",
    is_flag=True,
    help="Ask nothing; requires the account flags, --port and --firewall.",
)
@click.option(
    "--port",
    type=PORT,
    help="Loopback port for the proxy to listen on.",
)
@click.option(
    "--firewall",
    type=click.Choice(("update", "keep")),
    help="Add this machine's public IPv4 to the account's firewall, or leave it.",
)
@click.option(
    "--old-ip", help="Replace this earlier address of the machine's firewall rule."
)
@click.option(
    "--endpoint", help="HTTPS address of the Foundry resource (without a sign-in)."
)
@click.option(
    "--key-file",
    metavar="FILE",
    help='File with the Azure key; "-" reads stdin (without a sign-in).',
)
@click.option(
    "--snapshot",
    type=FILE,
    help="Deployment snapshot synced on another machine (without a sign-in).",
)
@takes(SetupOptions)
def setup(options: SetupOptions) -> int:
    """Configure the proxy on this machine, step by step or by flags.

    To set up without an Azure sign-in, give --endpoint, --key-file, --snapshot
    and --port instead of the account flags.
    """
    return command.setup(options)


@commands.command("login")
@click.option(
    "--method",
    type=click.Choice(foundry_login.METHODS),
    default=foundry_login.METHODS[0],
    help=(
        "device-code: enter a code in a browser on any device (default); "
        "browser: open one on this machine, also for security keys and "
        "single sign-on; managed-identity: use this Azure machine's own."
    ),
)
@click.option(
    "--tenant",
    default=foundry_login.DEFAULT_TENANT,
    callback=checked(foundry_login.tenant_value),
    help="Tenant ID or domain (default: your own organization's).",
)
@state_flag
@takes(foundry_login.LoginOptions)
def login(options: foundry_login.LoginOptions) -> None:
    """Sign in to Azure."""
    foundry_login.login(options)


@commands.command("logout")
@state_flag
def logout() -> None:
    """Remove the Azure sign-in saved by login."""
    foundry_login.logout()


@commands.command("deploy")
@account_flags
@click.option("--location", default=foundry_deploy.DEFAULT_LOCATION, show_default=True)
@click.option(
    "--model",
    multiple=True,
    metavar="[ALIAS=]NAME[@VERSION]",
    help=(
        "Deploy this model, by default in Azure's default version and under its own "
        "name; repeat for more. 'models' lists them (default: no models)."
    ),
)
@click.option(
    "--capacity",
    type=click.IntRange(1, 1000),
    help="Deploy each model at this fixed capacity.",
)
@click.option(
    "--max-quota",
    is_flag=True,
    help=(
        "Deploy each model at its largest preflighted capacity, skipping any that "
        "is unavailable."
    ),
)
@click.option("--public-ip", help="Public IPv4 (otherwise discovered via ipify.org).")
@click.option(
    "--allow-existing-account",
    is_flag=True,
    help=(
        "Allow redeploying an explicitly named account and replacing its "
        "access settings."
    ),
)
@takes(foundry_deploy.DeployOptions)
def deploy(options: foundry_deploy.DeployOptions) -> None:
    """Create a resource group and deploy the account template."""
    foundry_deploy.deploy(options)


@commands.command("target")
@account_flags
@takes(AccountSelection)
def target(account: AccountSelection) -> None:
    """Show or select the Foundry account to use."""
    keys.target_command(account)


@commands.command("credentials")
@account_flags
@click.option(
    "--slot",
    type=click.Choice(keys.SLOTS),
    help="Key to save (default: keep matching local slot, otherwise key1).",
)
@takes(keys.CredentialsOptions)
def credentials(options: keys.CredentialsOptions) -> None:
    """Refresh local credentials without rotation."""
    keys.credentials(options)


@commands.command("rotate-key")
@account_flags
@click.option(
    "--slot",
    type=click.Choice(keys.SLOTS),
    required=True,
    help="Shared Azure key slot to invalidate for all consumers.",
)
@click.option(
    "--yes", is_flag=True, help="Acknowledge impact on all consumers of the slot."
)
@takes(keys.RotateKeyOptions)
def rotate_key(options: keys.RotateKeyOptions) -> None:
    """Regenerate one shared upstream Azure key."""
    keys.rotate_key(options)


@commands.command("quotas")
@click.option(
    "--subscription", help="Azure subscription (defaults to selected target)."
)
@click.option(
    "--region", multiple=True, help="Azure region; repeat to select multiple."
)
@click.option("--model", multiple=True, help="Model name; repeat to select multiple.")
@click.option(
    "--deployment-type",
    multiple=True,
    help="Meter type; repeat to select multiple.",
)
@click.option("--include-zero", is_flag=True, help="Also list meters without quota.")
@click.option("--json", is_flag=True, help="Emit machine-readable JSON.")
@state_flag
@takes(foundry_quotas.QuotaOptions)
def quotas(options: foundry_quotas.QuotaOptions) -> None:
    """List and filter regional quota meters."""
    foundry_quotas.quotas(options)


@commands.command("models")
@click.option(
    "--subscription", help="Azure subscription (defaults to selected target)."
)
@click.option(
    "--region", multiple=True, help="Azure region; repeat to select multiple."
)
@click.option("--json", is_flag=True, help="Emit machine-readable JSON.")
@state_flag
@takes(catalog.ModelsOptions)
def models(options: catalog.ModelsOptions) -> None:
    """List the models that can be deployed now.

    FreeQuota and MaxCapacity are in capacity units, as for deploy --capacity.
    Without --region, this checks every region, which takes about a minute.
    """
    catalog.models(options)


@commands.command("firewall")
@click.option("--public-ip", help="New public IPv4 (default: discover via ipify.org).")
@click.option(
    "--old-ip", help="Existing host rule to explicitly adopt if none is managed."
)
@click.option(
    "--keep-existing",
    is_flag=True,
    help="Add a rule for this machine next to those of other machines.",
)
@account_flags
@takes(foundry_firewall.FirewallOptions)
def firewall(options: foundry_firewall.FirewallOptions) -> None:
    """Replace only the managed public IP rule."""
    foundry_firewall.replace_rule(options)


@commands.command("sync-deployments")
@account_flags
@takes(AccountSelection)
def sync_deployments(account: AccountSelection) -> None:
    """Read Azure deployment metadata for the local proxy."""
    sync.sync_deployments(account)


@commands.command("render-config")
@account_flags
@takes(AccountSelection)
def render_config(account: AccountSelection) -> None:
    """Sync an Azure account and print key-free LiteLLM YAML."""

    def report(message: str) -> None:
        # Keep stdout clean for the YAML.
        print(message, file=sys.stderr)

    endpoint = sync.sync_deployments(account, report=report)
    try:
        config, notes = effective_config(paths.POLICY, paths.state_root(), endpoint)
    except ValueError as error:
        raise FoundryError(str(error)) from None

    for note in notes:
        report(f"Warning: {note}")
    print(yaml.safe_dump(config, sort_keys=False), end="")
