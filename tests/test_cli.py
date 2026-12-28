"""The command line that users and scripts depend on."""

import argparse
from typing import Any
import unittest

from mintweir import foundry, proxy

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
        "--region": None,
        "--model": None,
        "--deployment-type": None,
        "--include-zero": False,
        "--json": False,
    },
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
    "launch": STATE | {"--home": None, "--port": 0, "--credentials": None},
}


def declared_flags() -> dict[str, dict[str, Any]]:
    """Read every command's flags from the parsers."""
    declared = {}
    for parser in (foundry.parser(), proxy._parser()):
        for action in parser._actions:
            if not isinstance(action, argparse._SubParsersAction):
                continue
            for name, command in action.choices.items():
                declared[name] = {
                    flag: REQUIRED if option.required else option.default
                    for option in command._actions
                    if option.dest != "help"
                    for flag in option.option_strings
                }
    return declared


class FlagTests(unittest.TestCase):
    def test_every_command_keeps_its_flags_and_defaults(self):
        declared = declared_flags()

        self.assertEqual(declared.keys(), FLAGS.keys())
        for command, flags in FLAGS.items():
            with self.subTest(command):
                self.assertEqual(declared[command], flags)


if __name__ == "__main__":
    unittest.main()
