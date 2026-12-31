"""What the command lines share: flags, option objects and how commands fail.

A command here only declares its flags. ``takes`` turns their values into the
option class that the command's logic defines, so that the logic does not know
how it was called, and nothing outside this package imports Click.
"""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import fields, is_dataclass
import functools
import os
from pathlib import Path
import sys
from typing import Any, ClassVar, override

import click

from mintweir.foundry.account import name_value
from mintweir.shared import ownership, paths

type Decorator = Callable[[Callable[..., Any]], Callable[..., Any]]

# Whether a file can be read is for the command to find out: a user of a shared
# proxy may not read its credentials, and gets advice instead of a usage error.
FILE = click.Path(path_type=Path, readable=False)
PORT = click.IntRange(1, 65535)


# --- Commands -----------------------------------------------------------------


class Command(click.Command):
    """A command whose expected failures are one line instead of a traceback."""

    expected: ClassVar[tuple[type[Exception], ...]] = (OSError,)

    def explain(self, error: Exception) -> str:
        return str(error)

    def prepare(self, ctx: click.Context) -> None:
        """Do what must come before the command itself."""

    @override
    def invoke(self, ctx: click.Context) -> Any:
        try:
            paths.check_configured()
        except ValueError as error:
            raise click.UsageError(str(error), ctx) from None

        try:
            self.prepare(ctx)
            return super().invoke(ctx)
        except self.expected as error:
            raise click.ClickException(self.explain(error)) from None


class CommandGroup(click.Group):
    """Commands that --help lists in the order in which they were declared."""

    def sections(self) -> Mapping[str, Mapping[str, click.Command]]:
        """Return the commands under the titles that --help gives them."""
        return {"Commands": self.commands}

    @override
    def list_commands(self, ctx: click.Context) -> list[str]:
        return list(self.commands)

    @override
    def format_commands(
        self, ctx: click.Context, formatter: click.HelpFormatter
    ) -> None:
        for title, commands in self.sections().items():
            with formatter.section(title):
                # Long descriptions wrap; Click would cut them short.
                formatter.write_dl(
                    [
                        (name, command.get_short_help_str(limit=200))
                        for name, command in commands.items()
                    ]
                )


def run(group: click.Group, argv: list[str] | None, program: str) -> int:
    """Run one command and return the exit status."""
    ownership.own_new_files()
    # Given explicitly, because on Windows Click expands wildcards and variables
    # in arguments that it reads itself, also in those meant for Copilot.
    arguments = sys.argv[1:] if argv is None else argv
    try:
        status = group.main(
            arguments,
            prog_name=program,
            standalone_mode=False,
            help_option_names=["--help", "-h"],
        )
    except click.ClickException as error:
        error.show()
        return error.exit_code
    except click.Abort:  # Ctrl-C
        return 130
    return int(status or 0)


# --- Option objects -----------------------------------------------------------


def takes[Options](
    options_type: type[Options],
) -> Callable[[Callable[[Options], int | None]], Callable[..., int | None]]:
    """Pass a command its flags as one object of this type."""

    def decorate(command: Callable[[Options], int | None]) -> Callable[..., int | None]:
        @functools.wraps(command)
        def call(**flags: object) -> int | None:
            try:
                options = _build(options_type, flags)
            except ValueError as error:
                raise click.UsageError(str(error)) from None
            return command(options)

        call.options_type = options_type  # type: ignore[attr-defined]
        return call

    return decorate


def _nested(options_type: Any) -> Iterator[tuple[str, type | None]]:
    """Yield each field with its option class, or None if it is a flag."""
    for field in fields(options_type):
        nested = isinstance(field.type, type) and is_dataclass(field.type)
        yield field.name, field.type if nested else None  # type: ignore[misc]


def flag_names(options_type: type) -> Iterator[str]:
    """Yield the names of the flags that an option class needs."""
    for name, nested in _nested(options_type):
        if nested is None:
            yield name
        else:
            yield from flag_names(nested)


def _build[Options](
    options_type: type[Options], flags: Mapping[str, object]
) -> Options:
    values: dict[str, Any] = {
        name: flags[name] if nested is None else _build(nested, flags)
        for name, nested in _nested(options_type)
    }
    return options_type(**values)


# --- Flags --------------------------------------------------------------------


def together(*flags: Decorator) -> Decorator:
    """Combine flags that several commands share into one decorator."""

    def decorate(command: Callable[..., Any]) -> Callable[..., Any]:
        # The last decorator to be applied is the first in --help.
        for flag in reversed(flags):
            command = flag(command)
        return command

    return decorate


def checked[Value](
    check: Callable[[str], Value],
) -> Callable[[click.Context, click.Parameter, str | None], Value | None]:
    """Make a flag's callback from a function that raises ValueError.

    Click also accepts the function as a type, but then hides its message.
    """

    def callback(
        ctx: click.Context, parameter: click.Parameter, value: str | None
    ) -> Value | None:
        if value is None:
            return None
        try:
            return check(value)
        except ValueError as error:
            raise click.BadParameter(str(error)) from None

    return callback


def _directory_flag(name: str, variable: str, description: str) -> Decorator:
    """Declare a flag that sets a variable, which child processes inherit.

    It is eager because the defaults of other flags are read from the directory.
    """

    def use(ctx: click.Context, parameter: click.Parameter, value: str | None) -> None:
        if value is None:
            return
        if not value:
            raise click.BadParameter("must not be empty")
        # Relative to where the command was started.
        os.environ[variable] = str(Path(value).expanduser().absolute())

    return click.option(
        name,
        metavar="DIR",
        callback=use,
        is_eager=True,
        expose_value=False,
        help=description,
    )


state_flag = _directory_flag(
    "--state-dir",
    paths.STATE_VARIABLE,
    f"Keep keys and other lasting files here (default: ${paths.STATE_VARIABLE}).",
)
runtime_flag = _directory_flag(
    "--runtime-dir",
    paths.RUNTIME_VARIABLE,
    "Keep files that are deleted on exit here (default: "
    f"${paths.RUNTIME_VARIABLE}, or the system's temporary directory).",
)

account_flags = together(
    click.option("--subscription", help="Azure subscription ID or name."),
    click.option("--resource-group", help="Azure resource group."),
    click.option("--name", callback=checked(name_value), help="Foundry account name."),
    state_flag,
)
