"""The commands that configure clients, serve LiteLLM on loopback and check it."""

from http.client import HTTPException
from pathlib import Path
import re
import sys
from typing import Any, ClassVar, override

import click
from click.core import ParameterSource
import yaml

from mintweir.cli.options import (
    FILE,
    PORT,
    Command,
    CommandGroup,
    Decorator,
    checked,
    run,
    runtime_flag,
    state_flag,
    takes,
    together,
)
from mintweir.proxy import check as proxy_check
from mintweir.proxy import launch as proxy_launch
from mintweir.proxy import run as proxy_run
from mintweir.proxy import service, windows_app
from mintweir.proxy.clients import configure as clients
from mintweir.proxy.telemetry import replay as telemetry_replay
from mintweir.proxy.telemetry import report as telemetry_report
from mintweir.shared import privileges, settings, system_state


def _explain(error: Exception, command: str | None) -> str:
    """Describe an error, with the way to get access that a user lacks."""
    if isinstance(error, PermissionError) and system_state.in_use():
        if system_state.is_elsewhere(error.filename):
            return (
                f"{error}. The shared proxy runs as the account "
                f"{system_state.SERVICE_GROUP}, which needs access to it."
            )
        return system_state.use_advice(command or "")
    return str(error)


# These run as the account of the shared proxy, if root calls them. The others change
# what belongs to root: its own clients, and systemd.
AS_SERVICE = ("start", "check", "status", "stats", "watch", "report", "replay")
# What the caller names, and may be able to use only with their own rights.
NAMED_FILES = ("credentials", "existing_proxy_key", "directory", "output")


class ProxyCommand(Command):
    expected: ClassVar[tuple[type[Exception], ...]] = (
        OSError,
        ValueError,
        HTTPException,
        yaml.YAMLError,
    )

    @override
    def explain(self, error: Exception) -> str:
        return _explain(error, self.name)

    @override
    def prepare(self, ctx: click.Context) -> None:
        """Give up root's rights on the shared setup, also in a container.

        A file that the caller names is read or written with their own rights. The
        proxy itself never keeps them: it needs files that its account can read.
        """
        if not privileges.to_give_up():
            return
        if self.name == "launch":
            raise ValueError(
                "launch would run Copilot as root. Run it without sudo, after "
                "'mintweir setup' for a proxy of your own, or use the shared proxy "
                "with 'mintweir configure'."
            )

        named = [name for name in NAMED_FILES if ctx.params.get(name) is not None]
        for name in named:
            # The account starts from another directory.
            ctx.params[name] = Path(ctx.params[name]).absolute()
        if self.name == "start" or (self.name in AS_SERVICE and not named):
            privileges.become(system_state.SERVICE_GROUP)


class ProxyGroup(CommandGroup):
    command_class: type[click.Command] | None = ProxyCommand


commands = ProxyGroup(
    help="Configure clients, serve LiteLLM on loopback, and check it.",
    epilog="With no arguments, start the proxy on the default port.",
)


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    return run(commands, arguments or ["start"], "proxy")


# --- Flags --------------------------------------------------------------------


def _duration(text: str) -> int:
    """Read a duration in seconds."""
    match = re.fullmatch(r"([1-9][0-9]{0,8})([smhd]?)", text)
    if not match:
        raise ValueError("expected a duration like 30s, 15m, 2h or 1d")
    return int(match[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]


def _port_or_saved(
    ctx: click.Context, parameter: click.Parameter, port: int | None
) -> int:
    """Fill in the port that setup saved, or the default with a warning."""
    if port is not None:
        return port
    try:
        port, saved = settings.saved_port(), settings.has_port()
    except (OSError, ValueError) as error:
        raise click.UsageError(_explain(error, ctx.info_name)) from None

    if not saved:
        print(
            f"Warning: no port was saved, so this uses the default, {port}. Versions "
            "up to 0.3.0 used 4000. If you configured Copilot or Codex with one of "
            "them, run 'mintweir configure' again for each.",
            file=sys.stderr,
        )
    return port


credentials_flag = click.option(
    "--credentials", type=FILE, help="Use this file instead of auto-discovery."
)
connection_flags = together(
    click.option(
        "--existing-proxy-key",
        type=FILE,
        help="Reuse a session's local proxy key file; never create or replace it.",
    ),
    click.option(
        "--port",
        type=PORT,
        callback=_port_or_saved,
        help=(
            "Loopback port (default: the one saved by 'mintweir setup', or "
            f"{settings.DEFAULT_PORT})."
        ),
    ),
    state_flag,
)


def _view_flags(last: int | None = None) -> Decorator:
    return together(
        click.option("--directory", type=FILE, help="Read telemetry from here."),
        click.option(
            "--last",
            default=last,
            type=str,
            callback=checked(_duration),
            help="Look back from now (30s, 15m, 2h, 1d; watch defaults to 15m).",
        ),
        click.option(
            "--by-deployment",
            is_flag=True,
            help="Split request summaries by deployment.",
        ),
        click.option(
            "--compare-runs", is_flag=True, help="Split request summaries by run."
        ),
        state_flag,
    )


# --- Telemetry ----------------------------------------------------------------


@commands.command("stats")
@_view_flags()
@takes(telemetry_report.ViewOptions)
def stats(options: telemetry_report.ViewOptions) -> None:
    """Summarize local proxy telemetry."""
    telemetry_report.stats(options)


@commands.command("watch")
@_view_flags(last=900)
@click.option(
    "--interval",
    default=5,
    type=str,
    callback=checked(_duration),
    help="Refresh period (default 5s).",
)
@takes(telemetry_report.WatchOptions)
def watch(options: telemetry_report.WatchOptions) -> None:
    """Refresh local telemetry until interrupted."""
    telemetry_report.watch(options)


@commands.command("report")
@_view_flags()
@click.option("--output", "-o", type=FILE, help="Write the .html file here.")
@takes(telemetry_report.ReportOptions)
def report(options: telemetry_report.ReportOptions) -> None:
    """Write a standalone interactive telemetry report."""
    telemetry_report.report(options)


@commands.command("replay")
@click.option("--directory", type=FILE, help="Read telemetry from here.")
@click.option("--run", help="Only this run.")
@click.option("--deployment", help="Only this deployment.")
@click.option(
    "--margin",
    type=float,
    default=0.1,
    help="Alternative input margin (default 0.1).",
)
@click.option(
    "--output-scale",
    type=float,
    default=0.5,
    help="Multiply recorded output reserve (default 0.5).",
)
@state_flag
@takes(telemetry_replay.ReplayOptions)
def replay(options: telemetry_replay.ReplayOptions) -> None:
    """Compare token reservations offline."""
    telemetry_replay.replay(options)


# --- The proxy and its clients ------------------------------------------------


@commands.command("configure")
@click.option(
    "--client",
    type=click.Choice(clients.CLIENTS),
    default=clients.CLIENTS[0],
    show_default=True,
)
@click.option("--providers-file", type=FILE, help="Copilot providers.json path.")
@click.option("--default-model", help="Deployment alias for the Codex profile.")
@credentials_flag
@connection_flags
@takes(clients.ConfigureOptions)
def configure(options: clients.ConfigureOptions) -> None:
    """Add models without changing login or defaults."""
    source = click.get_current_context().get_parameter_source("port")
    unsaved = source is ParameterSource.DEFAULT and not settings.has_port()

    clients.configure(options)

    if unsaved and not system_state.in_use():
        # From now on a client depends on it, whatever the default is.
        settings.save(port=options.port)


@commands.command("start")
@credentials_flag
@connection_flags
@runtime_flag
@takes(proxy_run.StartOptions)
def start(options: proxy_run.StartOptions) -> int:
    """Run the authenticated proxy in the foreground."""
    return proxy_run.start(options)


@commands.command("check")
@credentials_flag
@connection_flags
@takes(proxy_check.CheckOptions)
def check(options: proxy_check.CheckOptions) -> None:
    """Read /v1/models without running inference."""
    proxy_check.check(options)


@commands.command("status")
@connection_flags
@takes(proxy_check.StatusOptions)
def status(options: proxy_check.StatusOptions) -> None:
    """Show each deployment's rate-limit budget and queue."""
    proxy_check.status(options)


# What runs the proxy in the background: an app on Windows, systemd elsewhere.
background = windows_app if windows_app.WINDOWS else service


class BackgroundCommand(ProxyCommand):
    """A command for a proxy that runs in the background."""

    @override
    def explain(self, error: Exception) -> str:
        # Its errors say what is missing; it is never membership in the group.
        return str(error)

    @override
    def invoke(self, ctx: click.Context) -> Any:
        try:
            background.check_available()
        except ValueError as error:
            raise click.ClickException(str(error)) from None
        return super().invoke(ctx)


class BackgroundGroup(ProxyGroup):
    command_class: type[click.Command] | None = BackgroundCommand


@commands.group("service", cls=BackgroundGroup)
def service_commands() -> None:
    """Control the proxy that runs in the background."""


@service_commands.command("start")
def service_start() -> None:
    """Start the proxy and wait until it answers."""
    background.start()
    print("The proxy is running.")


@service_commands.command("stop")
def service_stop() -> None:
    """Stop the proxy until the next sign-in or start."""
    print("Stopped." if background.stop() else "The proxy was not running.")


@service_commands.command("restart")
def service_restart() -> None:
    """Restart the proxy, for example after a sync."""
    background.restart(settings.saved_port())
    print("The proxy is running.")


@service_commands.command("status")
def service_status() -> int:
    """Show whether the proxy runs, and where its log is."""
    status: int = background.show_status()
    return status


class LaunchCommand(ProxyCommand):
    """Everything after "--" belongs to Copilot, and nothing before it does."""

    @override
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        split = args.index("--") if "--" in args else len(args)
        rest = super().parse_args(ctx, args[:split])
        ctx.params["copilot_args"] = tuple(args[split + 1 :])
        return rest


@commands.command(
    "launch",
    cls=LaunchCommand,
    options_metavar="[OPTIONS] [-- COPILOT_ARGS]",
    epilog="Pass Copilot arguments after --, e.g. -- --model litellm/astra.",
)
@click.option(
    "--home",
    type=FILE,
    help="Copilot state directory (default: .copilot-local in the state directory).",
)
@click.option(
    "--port",
    type=click.IntRange(0, 65535),
    default=0,
    help="Loopback port (default: automatically selected).",
)
@credentials_flag
@state_flag
@takes(proxy_launch.LaunchOptions)
def launch(options: proxy_launch.LaunchOptions) -> int:
    """Start a private proxy and launch Copilot in an isolated home."""
    return proxy_launch.launch(options)
