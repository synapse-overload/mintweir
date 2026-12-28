"""The single command that the packages install.

``foundry`` and ``proxy`` are too general for a system-wide command. This one
offers the subcommands of both; a checkout has all three.
"""

from collections.abc import Mapping
from typing import override

import click

from mintweir.cli import foundry, proxy
from mintweir.cli.options import CommandGroup, run

PROGRAM = "mintweir"


class MintWeirGroup(CommandGroup):
    @override
    def sections(self) -> Mapping[str, Mapping[str, click.Command]]:
        return {
            "Set up, and manage the Azure account": foundry.commands.commands,
            "Run and use the proxy": proxy.commands.commands,
        }


commands = MintWeirGroup(
    commands={**foundry.commands.commands, **proxy.commands.commands},
    help="Use Azure AI Foundry models in GitHub Copilot CLI and Codex CLI.",
    epilog=f"'{PROGRAM} COMMAND --help' lists the options.",
)


def main(argv: list[str] | None = None) -> int:
    return run(commands, argv, PROGRAM)
