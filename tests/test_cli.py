"""The command line that users and scripts depend on."""

import contextlib
import io
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

import click

from mintweir import cli
from mintweir.cli import foundry, proxy
from mintweir.cli.options import FILE, flag_names

REQUIRED = object()

STATE = {"--state-dir": None}
ACCOUNT = {"--subscription": None, "--resource-group": None, "--name": None} | STATE
CLIENT = {"--port": None, "--existing-proxy-key": None} | STATE
TELEMETRY = {
    "--directory": None,
    "--last": None,
    "--by-deployment": False,
    "--compare-runs": False,
} | STATE

# Every flag with its default. A change here is a change for users.
FLAGS: dict[str, dict[str, Any]] = {
    "setup": ACCOUNT
    | {
        "--non-interactive": False,
        "--port": None,
        "--firewall": None,
        "--old-ip": None,
        "--endpoint": None,
        "--key-file": None,
        "--snapshot": None,
    },
    "login": STATE | {"--method": "device-code", "--tenant": "organizations"},
    "logout": STATE,
    "deploy": ACCOUNT
    | {
        "--location": "francecentral",
        "--model": (),
        "--capacity": None,
        "--max-quota": False,
        "--public-ip": None,
        "--allow-existing-account": False,
    },
    "target": ACCOUNT,
    "credentials": ACCOUNT | {"--slot": None},
    "rotate-key": ACCOUNT | {"--slot": REQUIRED, "--yes": False},
    "quotas": STATE
    | {
        "--subscription": None,
        "--region": (),
        "--model": (),
        "--deployment-type": (),
        "--include-zero": False,
        "--json": False,
    },
    "models": STATE | {"--subscription": None, "--region": (), "--json": False},
    "firewall": ACCOUNT
    | {"--public-ip": None, "--old-ip": None, "--keep-existing": False},
    "sync-deployments": ACCOUNT,
    "render-config": ACCOUNT,
    "stats": TELEMETRY,
    "watch": TELEMETRY | {"--last": 900, "--interval": 5},
    "report": TELEMETRY | {"--output": None, "-o": None},
    "replay": STATE
    | {
        "--directory": None,
        "--run": None,
        "--deployment": None,
        "--margin": 0.1,
        "--output-scale": 0.5,
    },
    "configure": CLIENT
    | {
        "--client": "copilot",
        "--providers-file": None,
        "--default-model": None,
        "--credentials": None,
    },
    "start": CLIENT | {"--credentials": None, "--runtime-dir": None},
    "check": CLIENT | {"--credentials": None},
    "status": CLIENT,
    # Its subcommands have none, because the app has one state directory.
    "service": {},
    "launch": STATE | {"--home": None, "--port": 0, "--credentials": None},
}


def declared_default(option: click.Parameter) -> Any:
    if option.required:
        return REQUIRED
    if option.multiple:
        return ()
    default = option.to_info_dict()["default"]
    return False if default is None and getattr(option, "is_flag", False) else default


def declared_flags() -> dict[str, dict[str, Any]]:
    """Read every command's flags."""
    return {
        name: {
            flag: declared_default(option)
            for option in command.params
            for flag in option.opts
        }
        for name, command in cli.commands.commands.items()
    }


def field_names(command: Any) -> set[str]:
    """Return the fields of a command's option class, and of those nested in it."""
    options_type = getattr(command, "options_type", None)
    return set() if options_type is None else set(flag_names(options_type))


class FlagTests(unittest.TestCase):
    def test_every_command_keeps_its_flags_and_defaults(self):
        declared = declared_flags()

        self.assertEqual(declared.keys(), FLAGS.keys())
        for command, flags in FLAGS.items():
            with self.subTest(command):
                self.assertEqual(declared[command], flags)

    def test_only_full_flag_names_are_accepted(self):
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(cli.main(["target", "--sub", "x"]), 2)
        self.assertIn("--sub", errors.getvalue())

    def test_both_help_flags_work_everywhere(self):
        calls: list[tuple[Any, list[str]]] = [
            (cli.main, []),
            (foundry.main, []),
            (proxy.main, []),
        ]
        calls += [(cli.main, [name]) for name in cli.commands.commands]
        for main, argv in calls:
            for flag in ("-h", "--help"):
                with (
                    self.subTest(main=main.__module__, argv=[*argv, flag]),
                    contextlib.redirect_stdout(io.StringIO()) as output,
                ):
                    self.assertEqual(main([*argv, flag]), 0)
                    self.assertIn("Usage:", output.getvalue())

    def test_an_unreadable_file_is_left_to_the_command(self):
        # Root may read any file, so the refusal is simulated.
        with (
            tempfile.NamedTemporaryFile() as file,
            patch("os.access", return_value=False),
        ):
            self.assertEqual(FILE.convert(file.name, None, None), Path(file.name))

    def test_flags_that_exclude_each_other_are_usage_errors(self):
        for argv in (
            ["deploy", "--model", "m", "--capacity", "10", "--max-quota"],
            ["firewall", "--old-ip", "203.0.113.4", "--keep-existing"],
        ):
            with (
                self.subTest(argv[0]),
                contextlib.redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(cli.main(argv), 2)
                self.assertIn("cannot be combined", errors.getvalue())

    def test_deploy_needs_models_together_with_their_size(self):
        cases = {
            ("--capacity", "10"): "Say which models",
            ("--max-quota",): "Say which models",
            ("--model", "gpt-a"): "needs --max-quota or --capacity",
            ("--max-quota", "--model", "a b"): "Expected [ALIAS=]NAME[@VERSION]",
            ("--max-quota", "--model", "=gpt-a"): "Expected [ALIAS=]NAME[@VERSION]",
            ("--max-quota", "--model", "gpt-a@"): "Expected [ALIAS=]NAME[@VERSION]",
            ("--max-quota", "--model", "x=gpt-a", "--model", "X=gpt-b"): "of its own",
        }
        for flags, message in cases.items():
            with (
                self.subTest(flags),
                contextlib.redirect_stderr(io.StringIO()) as errors,
            ):
                self.assertEqual(cli.main(["deploy", *flags]), 2)
                # Click wraps long messages.
                self.assertIn(message, " ".join(errors.getvalue().split()))

    def test_every_flag_reaches_its_field(self):
        for name, command in cli.commands.commands.items():
            callback = command.callback
            assert callback is not None
            names = {option.name for option in command.params if option.expose_value}
            if name == "launch":
                names.add("copilot_args")
            with self.subTest(name):
                self.assertEqual(names, field_names(callback))


if __name__ == "__main__":
    unittest.main()
