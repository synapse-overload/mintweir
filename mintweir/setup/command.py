"""The setup command: configure the proxy on this machine.

The questions and the command-line flags both produce a Plan, and ``apply``
carries it out, so that an automated installation does exactly what the
interactive one does.
"""

import sys

from mintweir.foundry.azure import FoundryError
from mintweir.setup.apply import apply, apply_offline
from mintweir.setup.plan import OfflinePlan, SetupOptions, check_port, plan_from_flags
from mintweir.shared import system_state


def setup(options: SetupOptions) -> None:
    """Collect the choices, then configure this machine."""
    system_state.require_root()

    if options.non_interactive or options.is_offline:
        plan = plan_from_flags(options)
    else:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise FoundryError(
                "Setup asks questions and needs a terminal. "
                "Use --non-interactive with the flags instead."
            )
        # Imported here: an automated installation needs no terminal library.
        from mintweir.setup import screens

        chosen = screens.ask(options)
        if chosen is None:
            print("Setup cancelled; nothing was changed.")
            return
        plan = chosen

    check_port(plan.port)
    if isinstance(plan, OfflinePlan):
        apply_offline(plan)
    else:
        apply(plan)
