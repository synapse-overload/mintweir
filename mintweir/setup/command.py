"""The setup command: configure the proxy on this machine.

The questions and the command-line flags both produce a Plan, and ``apply``
carries it out, so that an automated installation does exactly what the
interactive one does.
"""

import sys

from mintweir.foundry.azure import FoundryError
from mintweir.setup.apply import (
    FirewallNotChanged,
    apply,
    apply_offline,
    report,
)
from mintweir.setup.plan import (
    OfflinePlan,
    Plan,
    SetupOptions,
    check_port,
    plan_from_flags,
)
from mintweir.shared import privileges, settings, system_state

# The status of the process that configures a shared setup, if the user left it, or if
# only the last step failed.
CANCELLED = 10
FIREWALL_NOT_CHANGED = 11


def setup(options: SetupOptions) -> int:
    """Collect the choices, then configure this machine.

    For a shared setup, only the last step runs as root: starting the service on the
    port that was saved.
    """
    system_state.require_root()

    # First, while the files that the caller named can be read.
    offline = plan_from_flags(options) if options.is_offline else None

    if privileges.to_give_up():
        status = privileges.run_as(
            system_state.ADMINISTRATOR, lambda: _configure_status(options, offline)
        )
    else:
        status = 0 if _configure(options, offline) else CANCELLED

    if status == CANCELLED:
        print("Setup cancelled; nothing was changed.")
        return 0
    if status in (0, FIREWALL_NOT_CHANGED):
        report(settings.saved_port())
    return 1 if status == FIREWALL_NOT_CHANGED else status


def _configure_status(options: SetupOptions, plan: Plan | OfflinePlan | None) -> int:
    """Configure in a process of its own, which has to report its errors itself."""
    try:
        return 0 if _configure(options, plan) else CANCELLED
    except (FoundryError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return FIREWALL_NOT_CHANGED if isinstance(error, FirewallNotChanged) else 1


def _configure(options: SetupOptions, plan: Plan | OfflinePlan | None) -> bool:
    """Save everything that the proxy needs. Returns False if the user cancels."""
    if plan is None and options.non_interactive:
        plan = plan_from_flags(options)
    if plan is None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise FoundryError(
                "Setup asks questions and needs a terminal. "
                "Use --non-interactive with the flags instead."
            )
        # Imported here: an automated installation needs no terminal library.
        from mintweir.setup import screens

        plan = screens.ask(options)
        if plan is None:
            return False

    check_port(plan.port)
    if isinstance(plan, OfflinePlan):
        apply_offline(plan)
    else:
        apply(plan)
    return True
