"""The system-wide installation: its unit, its permissions and its command."""

import configparser
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import ClassVar, override
import unittest
from unittest import mock

from mintweir import cli
from mintweir.cli import proxy as proxy_cli
from mintweir.foundry.azure import FoundryError
from mintweir.proxy import address
from mintweir.proxy import check as proxy_check
from mintweir.proxy import config as proxy_config
from mintweir.proxy import process as proxy_process
from mintweir.proxy import run as proxy_run
from mintweir.proxy import service as system_service
from mintweir.setup import apply as setup_apply
from mintweir.setup.plan import check_port
from mintweir.shared import (
    paths,
    private_files,
    privileges,
    settings,
    system_state,
)
from mintweir.shared import snapshot as deployment_snapshot
from tests.helpers import run_cli

PACKAGING = Path(__file__).resolve().parents[2] / "packaging" / "systemd"
ENDPOINT = "https://my-foundry.openai.azure.com/openai/v1"


class SystemStateTestCase(unittest.TestCase):
    """The system-wide state, kept in a temporary directory."""

    @override
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(temporary).resolve() / "state"
        self.enterContext(mock.patch.object(system_state, "STATE", self.state))
        self.enterContext(
            mock.patch.object(paths, "state_root", return_value=self.state)
        )


@unittest.skipIf(sys.platform == "win32", "POSIX permissions")
class SharingTests(SystemStateTestCase):
    def write(self, *names):
        """Write files as mintweir-admin does, recording who gets each one."""
        groups = {
            system_state.SERVICE_GROUP: SimpleNamespace(gr_gid=71),
            system_state.CLIENT_GROUP: SimpleNamespace(gr_gid=72),
        }
        owners = {}

        for name in names:
            with (
                mock.patch.object(os, "chown") as chown,
                mock.patch("grp.getgrnam", side_effect=groups.__getitem__),
            ):
                private_files.atomic_write(self.state / name, "content")
            mode = stat.S_IMODE((self.state / name).stat().st_mode)
            group = chown.call_args.args[1:] if chown.called else None
            owners[name] = (mode, group)
        return owners

    def test_each_file_is_readable_only_by_those_who_need_it(self):
        snapshot = ".local/foundry-deployments/account.json"
        # The owner stays the same, which only root could change.
        service, clients = (0o640, (-1, 71)), (0o640, (-1, 72))
        nobody = (0o600, None)

        expected = {
            ".secrets/foundry.json": service,
            ".secrets/proxy.key": clients,
            ".local/settings.json": clients,
            snapshot: clients,
            ".secrets/azure-login.json": nobody,
            ".secrets/foundry.lock": nobody,
            ".local/anything-else.json": nobody,
        }
        self.assertEqual(self.write(*expected), expected)

    def test_a_private_setup_shares_nothing(self):
        with mock.patch.object(os, "chown") as chown:
            private_files.atomic_write(self.state.parent / "proxy.key", "x")

        chown.assert_not_called()


class NoAccountsTestCase(SystemStateTestCase):
    """The shared state on a machine without the accounts of the packages."""

    @override
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(system_state, "share"))


class UserTests(NoAccountsTestCase):
    """A member of the client group, who may not read the Azure key."""

    def test_the_catalog_comes_from_the_shared_settings(self):
        settings.save(endpoint=ENDPOINT)
        refused = PermissionError("no")

        with (
            mock.patch.object(proxy_config, "azure_credentials", side_effect=refused),
            mock.patch.object(proxy_config, "effective_config") as effective,
        ):
            effective.return_value = ({"model_list": []}, [])
            self.assertEqual(proxy_config.catalog(), {})

        self.assertEqual(effective.call_args.args[2], ENDPOINT)

    def test_an_endpoint_that_was_never_saved_is_reported(self):
        with self.assertRaisesRegex(ValueError, "mintweir setup"):
            settings.saved_endpoint()

    def test_a_refusal_says_which_access_is_missing(self):
        refused = PermissionError("no")

        with mock.patch.object(proxy_check, "check", side_effect=refused):
            self.assertIn("usermod -aG mintweir-users", self.errors("check"))
        with mock.patch.object(settings, "saved_port", side_effect=refused):
            self.assertIn("usermod -aG mintweir-users", self.errors("check"))
        with mock.patch.object(proxy_run, "start", side_effect=refused):
            self.assertIn("sudo systemctl start", self.errors("start"))

    @unittest.skipIf(sys.platform == "win32", "POSIX accounts")
    def test_setup_needs_root_before_it_asks_anything(self):
        """Only with the shared state named; otherwise a user gets their own."""
        with (
            mock.patch.object(os, "geteuid", return_value=1000),
            mock.patch.dict(os.environ, {paths.STATE_VARIABLE: str(self.state)}),
        ):
            errors = self.errors("setup")
        self.assertIn("sudo", errors)
        self.assertIn("'mintweir setup'", errors)

    @unittest.skipIf(sys.platform == "win32", "POSIX accounts")
    def test_every_account_command_says_who_may_use_it(self):
        others = set(cli.foundry.commands.commands) - {"setup", "login", "logout"}
        arguments = {"rotate-key": ["--slot", "key1", "--yes"]}

        with mock.patch.object(os, "geteuid", return_value=1000):
            for name in sorted(others):
                with self.subTest(name):
                    errors = self.errors(name, *arguments.get(name, []))
                    self.assertIn("sudo", errors)
                    self.assertIn("'mintweir setup'", errors)
        self.assertFalse(self.state.exists())

    def errors(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stderr(output):
            self.assertNotEqual(cli.main(list(argv)), 0)
        return output.getvalue()


@unittest.skipIf(sys.platform == "win32", "POSIX accounts")
class AccountTests(NoAccountsTestCase):
    """As whom each command runs when root works on the shared setup."""

    ADMIN, SERVICE = system_state.ADMINISTRATOR, system_state.SERVICE_GROUP
    ROOT = "root"
    REFUSED = "refused"

    # A new command has to be added here, with a decision.
    ACCOUNTS: ClassVar[dict[str, str]] = {
        # It gives the rights up itself, except for starting the service.
        "setup": ROOT,
        **dict.fromkeys(
            (
                *("login", "logout", "deploy", "models", "target", "credentials"),
                *("rotate-key", "quotas", "firewall", "sync-deployments"),
                "render-config",
            ),
            ADMIN,
        ),
        **dict.fromkeys(
            ("start", "check", "status", "stats", "watch", "report", "replay"), SERVICE
        ),
        # These change root's own clients, and systemd.
        "configure": ROOT,
        "service": ROOT,
        "launch": REFUSED,
    }

    def account(self, name, *arguments):
        """Run a command as root up to its own code; returns whose rights it had."""
        accounts = [self.ROOT]
        group = cli.foundry if name in cli.foundry.commands.commands else cli.proxy
        command = group.commands.commands[name]
        with (
            mock.patch.object(privileges, "to_give_up", return_value=True),
            mock.patch.object(os, "geteuid", return_value=0),
            mock.patch.object(privileges, "become", side_effect=accounts.append),
            mock.patch.object(command, "callback", return_value=0) as called,
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            status = cli.main([name, *arguments])
        if not called.called:
            self.assertEqual(status, 1)
            return self.REFUSED, errors.getvalue()
        return accounts[-1], called.call_args.kwargs

    def test_every_command_runs_as_the_account_it_needs(self):
        self.assertEqual(self.ACCOUNTS.keys(), cli.commands.commands.keys())
        required = {"rotate-key": ["--slot", "key1", "--yes"]}
        for name, expected in self.ACCOUNTS.items():
            if name == "service":
                continue  # A group; its commands are tested with the service.
            with self.subTest(name):
                account, _ = self.account(name, *required.get(name, []))
                self.assertEqual(account, expected)

    def test_a_file_that_the_caller_names_is_used_with_the_callers_rights(self):
        for name, flag in (
            ("report", "--output"),
            ("stats", "--directory"),
            ("check", "--credentials"),
            ("status", "--existing-proxy-key"),
        ):
            with self.subTest(name):
                self.assertEqual(self.account(name, flag, "file")[0], self.ROOT)

    def test_the_proxy_never_runs_as_root_and_keeps_the_place_of_its_files(self):
        account, flags = self.account("start", "--credentials", "file")
        self.assertEqual(account, self.SERVICE)
        self.assertEqual(flags["credentials"], Path.cwd() / "file")

    def test_launch_names_the_alternatives(self):
        _, errors = self.account("launch")
        self.assertIn("mintweir configure", errors)
        self.assertIn("without sudo", errors)

    def test_a_named_file_that_the_account_may_not_read_is_named(self):
        refused = PermissionError(13, "Permission denied", "/root/credentials.json")
        with (
            mock.patch.object(proxy_run, "start", side_effect=refused),
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            self.assertEqual(cli.main(["start"]), 1)
        self.assertIn("/root/credentials.json", errors.getvalue())
        self.assertIn("account mintweir", errors.getvalue())
        self.assertNotIn("systemctl", errors.getvalue())


class FakeSystemd:
    """Answers systemctl for the two units, and records what changes them."""

    def __init__(self, *, active=(), enabled=(), user=False):
        self.user = user
        self.unit_paths: list[str] = []
        self.active = set(active)
        self.enabled = set(enabled)
        self.failing: set[tuple[str, ...]] = set()
        self.actions: list[tuple[str, ...]] = []

    def __call__(self, command, **_):
        program, *options = command
        assert program == "systemctl"
        if self.user:
            assert options.pop(0) == "--user"
            assert _["env"]["XDG_RUNTIME_DIR"]
        action, *units = options
        if action == "show":
            return SimpleNamespace(returncode=0, stdout=" ".join(self.unit_paths))
        if action in ("is-active", "is-enabled"):
            known = self.active if action == "is-active" else self.enabled
            return SimpleNamespace(returncode=0 if units[-1] in known else 3)

        self.actions.append((action, *units))
        if (action, *units) in self.failing:
            return SimpleNamespace(returncode=1)

        if action == "stop":
            self.active.difference_update(units)
        elif action in ("start", "restart"):
            self.active.update(units)
        elif action == "enable":
            self.enabled.update(units)
        return SimpleNamespace(returncode=0)


class ServiceTestCase(NoAccountsTestCase):
    SERVICE, SOCKET = system_state.SERVICE, system_service.SOCKET

    @override
    def setUp(self):
        super().setUp()
        running = self.state.parent / "systemd"
        running.mkdir()
        self.port_file = self.state.parent / "units" / "mintweir.socket.d" / "port.conf"
        self.enterContext(
            mock.patch.multiple(
                system_service, SYSTEMD_RUNNING=running, PORT_FILE=self.port_file
            )
        )
        self.use(FakeSystemd())

    def use(self, systemd):
        self.systemd = systemd
        self.enterContext(mock.patch.object(subprocess, "run", systemd))

    def no_systemd(self):
        missing = self.state / "missing"
        return mock.patch.object(system_service, "SYSTEMD_RUNNING", missing)

    def ports(self):
        """Return the ports of the drop-in file; the first entry clears the list."""
        unit = self.port_file.read_text(encoding="utf-8")
        cleared, *ports = re.findall(r"(?m)^ListenStream=(.*)$", unit)
        self.assertEqual(cleared, "")
        return ports


class ServiceTests(ServiceTestCase):
    def report(self, port=4000):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            setup_apply.report(port)
        return output.getvalue()

    def test_setup_has_systemd_hold_the_port_before_the_service_starts(self):
        output = self.report()

        self.assertEqual(self.ports(), ["127.0.0.1:4000"])
        self.assertEqual(
            self.systemd.actions,
            [
                ("stop", self.SERVICE),
                ("stop", self.SOCKET),
                ("daemon-reload",),
                ("start", self.SOCKET),
                ("enable", self.SERVICE),
                ("restart", self.SERVICE),
            ],
        )
        self.assertIn("The proxy listens on", output)
        self.assertIn("mintweir-users", output)

    def test_repeating_setup_never_lets_go_of_the_port(self):
        self.report()
        self.systemd.actions.clear()

        self.report()

        self.assertEqual(
            self.systemd.actions,
            [("enable", self.SERVICE), ("restart", self.SERVICE)],
        )

    def test_another_port_replaces_the_first(self):
        self.report()
        self.report(4001)

        self.assertEqual(self.ports(), ["127.0.0.1:4001"])

    @unittest.skipIf(sys.platform == "win32", "POSIX permissions")
    def test_everyone_can_read_the_port_like_any_unit(self):
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)
        self.report()
        self.assertEqual(stat.S_IMODE(self.port_file.stat().st_mode), 0o644)

    def test_a_port_that_cannot_be_opened_is_an_error_until_it_can(self):
        self.systemd.failing.add(("start", self.SOCKET))

        for _ in range(2):
            with self.assertRaisesRegex(OSError, "Another program may be using"):
                system_service.enable(4000)
        self.assertNotIn(("restart", self.SERVICE), self.systemd.actions)

        self.systemd.failing.clear()
        self.assertTrue(system_service.enable(4000))

    def test_a_container_without_systemd_starts_it_in_the_foreground(self):
        with self.no_systemd():
            output = self.report()

        self.assertEqual(self.systemd.actions, [])
        self.assertIn("mintweir start", output)

    def test_a_private_setup_leaves_the_service_alone(self):
        with mock.patch.object(paths, "state_root", return_value=self.state.parent):
            self.assertFalse(system_service.enable(4000))

        self.assertEqual(self.systemd.actions, [])

    def test_a_service_that_does_not_start_is_an_error(self):
        self.systemd.failing.add(("restart", self.SERVICE))

        with self.assertRaisesRegex(OSError, "journalctl -u mintweir.service"):
            system_service.enable(4000)

    def test_setup_accepts_a_busy_port_only_from_its_own_service(self):
        with socket.create_server(("127.0.0.1", 0)) as other:
            port = other.getsockname()[1]
            settings.save(port=port)

            with self.assertRaisesRegex(FoundryError, "not available"):
                check_port(port)

            for unit in (self.SOCKET, self.SERVICE):
                self.systemd.active = {unit}
                check_port(port)

            settings.save(port=port - 1)
            with self.assertRaisesRegex(FoundryError, "not available"):
                check_port(port)


@unittest.skipIf(sys.platform == "win32", "the systemd of a user")
class OwnServiceTests(unittest.TestCase):
    """A setup of a user's own, run by their own systemd."""

    SERVICE, SOCKET = system_state.SERVICE, system_service.SOCKET

    @override
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home, self.runtime = root / "home 100%", root / "runtime"
        (self.runtime / "systemd").mkdir(parents=True)
        (self.runtime / "systemd" / "private").touch()
        self.enterContext(mock.patch.dict(os.environ))
        for name in (paths.STATE_VARIABLE, "XDG_STATE_HOME", "XDG_CONFIG_HOME"):
            os.environ.pop(name, None)
        os.environ["XDG_RUNTIME_DIR"] = str(self.runtime)

        self.enterContext(mock.patch.object(Path, "home", return_value=self.home))
        packages = root / "packages"
        self.enterContext(
            mock.patch.multiple(
                paths,
                PACKAGES=packages,
                IMPORT_ROOT=packages / "site-packages",
                SHARED_STATE=root / "shared",
            )
        )
        # The default of state_root was read when it was defined.
        state_root = paths.state_root
        self.enterContext(
            mock.patch.object(
                paths, "state_root", lambda: state_root(packages / "site-packages")
            )
        )
        self.enterContext(mock.patch.object(system_state, "STATE", root / "shared"))
        self.enterContext(mock.patch.object(os, "geteuid", return_value=1000))
        self.systemd = FakeSystemd(user=True)
        self.enterContext(mock.patch.object(subprocess, "run", self.systemd))
        self.units = self.home / ".config" / "systemd" / "user"
        self.systemd.unit_paths = ["/etc/systemd/user", str(self.units)]

    def unit(self, name):
        unit = configparser.RawConfigParser(strict=False)
        unit.optionxform = str  # type: ignore[assignment, method-assign]
        unit.read_string((self.units / name).read_text(encoding="utf-8"))
        return unit

    def test_setup_starts_it_before_the_firewall_and_without_root(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            setup_apply._start_own_proxy(4000)
            setup_apply.report(4000)

        self.assertEqual(
            self.systemd.actions,
            [
                ("daemon-reload",),
                ("start", self.SOCKET),
                ("enable", self.SERVICE),
                ("restart", self.SERVICE),
            ],
        )
        self.assertIn("whenever you sign in", output.getvalue())
        self.assertNotIn("mintweir-users", output.getvalue())

    def test_the_units_name_the_port_and_the_state(self):
        system_service.enable(4000)

        state = f"{self.home}/.local/state/mintweir".replace("%", "%%")
        service = self.unit(self.SERVICE)
        self.assertIn(
            f'Environment="{paths.STATE_VARIABLE}={state}"',
            (self.units / self.SERVICE).read_text(encoding="utf-8"),
        )
        self.assertEqual(service["Service"]["ExecStart"], "/usr/bin/mintweir start")
        self.assertEqual(
            self.unit(self.SOCKET)["Socket"]["ListenStream"], "127.0.0.1:4000"
        )
        for name in (self.SERVICE, self.SOCKET):
            text = (self.units / name).read_text(encoding="utf-8")
            self.assertIn(f"ConditionPathExists={state}/.secrets/foundry.json", text)
            self.assertNotIn("@", text.replace("systemd.unit(5)", ""))

    def test_repeating_setup_never_lets_go_of_the_port(self):
        system_service.enable(4000)
        self.systemd.actions.clear()
        system_service.enable(4000)

        self.assertEqual(
            self.systemd.actions, [("enable", self.SERVICE), ("restart", self.SERVICE)]
        )

    def test_another_port_replaces_the_first(self):
        system_service.enable(4000)
        self.systemd.actions.clear()
        system_service.enable(4001)

        self.assertEqual(
            self.systemd.actions[:4],
            [
                ("stop", self.SERVICE),
                ("stop", self.SOCKET),
                ("daemon-reload",),
                ("start", self.SOCKET),
            ],
        )

    def test_an_unreachable_systemd_is_never_called(self):
        (self.runtime / "systemd" / "private").unlink()

        self.assertFalse(system_service.available())
        self.assertFalse(system_service.enable(4000))
        self.assertFalse(system_service.holds_port())
        self.assertEqual(self.systemd.actions, [])
        self.assertFalse(self.units.exists())

    def test_a_state_directory_that_somebody_chose_has_no_service(self):
        paths.use(self.home / "elsewhere")
        self.assertFalse(system_service.available())

    def test_a_directory_that_only_the_shell_knows_is_not_used(self):
        elsewhere = self.home / "elsewhere"
        os.environ["XDG_CONFIG_HOME"] = str(elsewhere)
        system_service.enable(4000)
        self.assertTrue((self.units / self.SERVICE).exists())
        self.assertFalse(elsewhere.exists())

        chosen = elsewhere / "systemd" / "user"
        self.systemd.unit_paths = [str(chosen)]
        system_service.enable(4001)
        self.assertTrue((chosen / self.SERVICE).exists())

    def test_restarting_before_setup_is_refused(self):
        settings.save(port=4000)
        with self.assertRaisesRegex(OSError, "mintweir setup"):
            system_service.restart(4000)
        self.assertEqual(self.systemd.actions, [])

    def test_a_saved_sign_in_is_the_beginning_of_ones_own_setup(self):
        """With a shared proxy here, deploy must not be refused after a login."""
        shared = paths.SHARED_STATE / ".secrets"
        shared.mkdir(parents=True)
        (shared / "foundry.json").touch()
        self.assertEqual(paths.state_root(), paths.SHARED_STATE)
        system_state.continue_own_setup()
        self.assertEqual(paths.state_root(), paths.SHARED_STATE)

        own = paths.own_state() / ".secrets"
        own.mkdir(parents=True)
        (own / "azure-login.json").touch()
        self.assertEqual(paths.state_root(), paths.SHARED_STATE)
        system_state.continue_own_setup()
        self.assertEqual(os.environ[paths.STATE_VARIABLE], str(paths.own_state()))

    def test_the_commands(self):
        settings.save(port=4000)
        self.assertEqual(run_cli("service", "start")[0], 1)
        (paths.secrets()).mkdir(exist_ok=True)
        (paths.secrets() / "foundry.json").touch()
        self.enterContext(mock.patch.object(proxy_cli, "background", system_service))

        system_service.enable(4000)
        self.systemd.actions.clear()
        status, output, _ = run_cli("service", "status")
        self.assertEqual(status, 0)
        for text in ("running", "4000", "your own", "journalctl --user"):
            self.assertIn(text, output)

        self.assertEqual(run_cli("service", "stop")[0], 0)
        self.assertEqual(self.systemd.actions, [("stop", self.SOCKET, self.SERVICE)])
        status, output, _ = run_cli("service", "status")
        self.assertEqual(status, 1)
        self.assertIn("stopped", output)

        self.assertEqual(run_cli("service", "start")[0], 0)
        self.assertEqual(run_cli("service", "restart")[0], 0)
        self.assertEqual(self.systemd.active, {self.SERVICE, self.SOCKET})

    def test_the_units_agree_with_those_of_a_shared_setup(self):
        system_service.enable(settings.DEFAULT_PORT)
        for name in (self.SERVICE, self.SOCKET):
            packaged = configparser.RawConfigParser(strict=False)
            packaged.optionxform = str  # type: ignore[assignment, method-assign]
            packaged.read_string((PACKAGING / name).read_text(encoding="utf-8"))
            own = self.unit(name)
            for section, key in (
                ("Service", "Type"),
                ("Service", "ExecStart"),
                ("Service", "Restart"),
                ("Service", "RestartSec"),
                ("Service", "TimeoutStartSec"),
                ("Service", "KillMode"),
                ("Unit", "Requires"),
                ("Unit", "StartLimitIntervalSec"),
                ("Socket", "ListenStream"),
            ):
                if packaged.has_option(section, key):
                    self.assertEqual(own[section][key], packaged[section][key], key)


class SharedCommandTests(ServiceTestCase):
    @override
    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(proxy_cli, "background", system_service))
        settings.save(port=4000)

    @unittest.skipIf(sys.platform == "win32", "POSIX accounts")
    def test_only_root_changes_the_shared_service_and_everyone_sees_it(self):
        self.systemd.active = {self.SERVICE, self.SOCKET}
        with mock.patch.object(os, "geteuid", return_value=1000):
            for name in ("start", "stop", "restart"):
                status, _, errors = run_cli("service", name)
                self.assertEqual(status, 1)
                self.assertIn("run it with sudo", errors)
                self.assertNotIn("usermod", errors)
            status, output, _ = run_cli("service", "status")

        self.assertEqual(self.systemd.actions, [])
        self.assertEqual(status, 0)
        self.assertIn("shared by this machine", output)

    def test_without_systemd_the_commands_say_what_to_use(self):
        with self.no_systemd():
            status, _, errors = run_cli("service", "status")
        self.assertEqual(status, 1)
        self.assertIn("mintweir start", errors)


class UpgradeTests(ServiceTestCase):
    """What the package's installation script runs."""

    def upgrade(self, *, active=(), enabled=()):
        settings.save(port=4000)
        self.use(FakeSystemd(active=active, enabled=enabled))
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            return system_service.main(), errors.getvalue()

    def test_a_running_service_of_an_earlier_version_keeps_its_port(self):
        status, _ = self.upgrade(active=[self.SERVICE], enabled=[self.SERVICE])

        self.assertEqual(status, 0)
        self.assertEqual(self.ports(), ["127.0.0.1:4000"])
        self.assertEqual(self.systemd.active, {self.SERVICE, self.SOCKET})
        self.assertIn(("enable", self.SERVICE), self.systemd.actions)

    def test_a_later_upgrade_never_lets_go_of_the_port(self):
        both = [self.SERVICE, self.SOCKET]
        self.upgrade(active=both, enabled=both)
        self.upgrade(active=both, enabled=both)

        self.assertEqual(
            self.systemd.actions,
            [("enable", self.SERVICE), ("restart", self.SERVICE)],
        )

    def test_a_stopped_service_is_prepared_but_not_started(self):
        self.upgrade(enabled=[self.SERVICE])

        self.assertEqual(self.ports(), ["127.0.0.1:4000"])
        self.assertEqual(
            self.systemd.actions, [("daemon-reload",), ("enable", self.SERVICE)]
        )

    def test_a_service_that_is_not_in_use_stays_that_way(self):
        self.upgrade()
        self.assertEqual(self.systemd.actions, [])

        with self.no_systemd():
            self.upgrade(active=[self.SERVICE])
        self.assertEqual(self.systemd.actions, [])

    def test_a_failure_is_reported_to_the_script(self):
        settings.save(port=4000)
        settings.settings_path().write_text("broken", encoding="utf-8")
        self.use(FakeSystemd(active=[self.SERVICE]))
        errors = io.StringIO()

        with contextlib.redirect_stderr(errors):
            self.assertEqual(system_service.main(), 1)

        self.assertIn("Invalid settings", errors.getvalue())
        self.assertEqual(self.systemd.actions, [])


if sys.platform != "win32":

    class ReadinessTests(unittest.TestCase):
        @override
        def setUp(self):
            directory = self.enterContext(tempfile.TemporaryDirectory())
            self.address = str(Path(directory) / "notify")
            self.systemd = self.enterContext(
                contextlib.closing(socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM))
            )
            self.systemd.bind(self.address)
            self.systemd.settimeout(5)
            self.enterContext(
                mock.patch.dict(os.environ, {"NOTIFY_SOCKET": self.address})
            )

        def test_ready_is_reported_once_the_proxy_answers(self):
            running = mock.Mock(poll=mock.Mock(return_value=None))
            # The port accepts connections long before anything answers there.
            attempts = [TimeoutError(), ValueError("HTTP 503"), {"deployments": {}}]

            with (
                mock.patch.object(proxy_run, "get_json", side_effect=attempts) as get,
                mock.patch.object(time, "sleep") as sleep,
            ):
                proxy_run._report_readiness(running, 4000, "sk-test")

            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(get.call_args.args[:2], (4000, "sk-test"))
            self.assertEqual(self.systemd.recv(64), b"READY=1")

        def test_a_proxy_that_ends_first_is_never_ready(self):
            ended = mock.Mock(poll=mock.Mock(return_value=1))

            proxy_run._report_readiness(ended, 4000, "sk-test")

            self.systemd.setblocking(False)
            with self.assertRaises(BlockingIOError):
                self.systemd.recv(64)

        def test_the_server_process_cannot_act_as_the_service(self):
            names = ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES")
            environment = dict(os.environ) | dict.fromkeys(names, "1")

            proxy_process.set_proxy_runtime(environment, "sk-test")

            self.assertFalse(environment.keys() & {"NOTIFY_SOCKET", *names})

    class SystemdPortTests(unittest.TestCase):
        """The port that systemd holds for the service."""

        def systemd_socket(self, **variables):
            """Pass a socket as systemd does; returns its port."""
            opened = self.enterContext(socket.create_server((address.HOST, 0)))
            descriptor = os.dup(opened.fileno())
            self.enterContext(
                mock.patch.object(proxy_process, "SYSTEMD_DESCRIPTOR", descriptor)
            )
            given = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"} | variables
            self.enterContext(mock.patch.dict(os.environ, given))
            return descriptor, opened.getsockname()[1]

        def test_the_socket_of_systemd_is_used(self):
            descriptor, port = self.systemd_socket()

            with proxy_process.own_port(port) as listener:
                self.assertEqual(listener.fileno(), descriptor)

        def test_a_socket_on_another_port_is_refused(self):
            _, port = self.systemd_socket()

            with (
                self.assertRaisesRegex(ValueError, "mintweir setup"),
                proxy_process.own_port(port + 1),
            ):
                self.fail("Clients would use the configured port.")

        def test_sockets_meant_for_others_are_not_used(self):
            descriptor, port = self.systemd_socket(LISTEN_PID="1")
            self.addCleanup(os.close, descriptor)
            self.assertIsNone(proxy_process._systemd_listener(port))

            with (
                mock.patch.dict(
                    os.environ, LISTEN_PID=str(os.getpid()), LISTEN_FDS="2"
                ),
                self.assertRaisesRegex(ValueError, "one socket"),
            ):
                proxy_process._systemd_listener(port)


class CommandTests(unittest.TestCase):
    def test_one_command_offers_every_subcommand(self):
        status, output, _ = run_cli("--help")

        self.assertEqual(status, 0)
        account, local = cli.foundry.commands.commands, cli.proxy.commands.commands
        self.assertFalse(account.keys() & local.keys())
        for name in (*account, *local):
            self.assertRegex(output, rf"(?m)^  {name} +\w")

    def test_a_missing_command_shows_the_list(self):
        status, output, errors = run_cli()

        self.assertEqual((status, output), (2, ""))
        self.assertIn("setup", errors)

    def test_the_packaged_command_can_run_the_package(self):
        command = [sys.executable, "-m", "mintweir.cli"]
        self.assertIn(" -m mintweir.cli ", self.packaged_command())

        done = subprocess.run([*command, "bogus"], capture_output=True, check=False)
        self.assertEqual(done.returncode, 2)
        self.assertIn(b"mintweir --help", done.stderr)

    @staticmethod
    def packaged_command():
        return (PACKAGING.parent / "mintweir.sh").read_text(encoding="utf-8")

    def test_an_unknown_command_is_refused(self):
        status, output, errors = run_cli("bogus")

        self.assertEqual((status, output), (2, ""))
        self.assertIn("bogus", errors)


class PackagedFileTests(unittest.TestCase):
    """The packaged files repeat names that the code uses."""

    def text(self, suffix):
        path = PACKAGING / f"mintweir.{suffix}"
        return path.read_text(encoding="utf-8")

    def test_the_unit_agrees_with_the_code(self):
        unit = configparser.RawConfigParser(strict=False)
        unit.optionxform = str  # type: ignore[assignment, method-assign]
        unit.read_string(self.text("service"))
        service = unit["Service"]

        self.assertEqual(system_state.SERVICE, "mintweir.service")
        self.assertEqual(service["User"], system_state.SERVICE_GROUP)
        self.assertEqual(service["SupplementaryGroups"], system_state.CLIENT_GROUP)
        self.assertEqual(service["ExecStart"], f"/usr/bin/{cli.PROGRAM} start")
        self.assertIn(
            f"{paths.STATE_VARIABLE}={system_state.STATE.as_posix()}\n",
            self.text("service"),
        )
        self.assertEqual(
            unit["Unit"]["ConditionPathExists"],
            f"{system_state.STATE.as_posix()}/.secrets/foundry.json",
        )

    def test_the_socket_unit_agrees_with_the_code(self):
        units = configparser.RawConfigParser(strict=False)
        units.optionxform = str  # type: ignore[assignment, method-assign]
        units.read_string(self.text("service"))
        service = {name: dict(units[name]) for name in units.sections()}
        units.clear()
        units.read_string(self.text("socket"))

        self.assertEqual(
            units["Socket"]["ListenStream"], f"{address.HOST}:{settings.DEFAULT_PORT}"
        )
        self.assertEqual(system_service.HOST, address.HOST)
        self.assertEqual(service["Unit"]["Requires"], system_service.SOCKET)
        self.assertEqual(service["Install"]["Also"], system_service.SOCKET)
        # Otherwise systemd would give up the port after a few failures.
        self.assertEqual(service["Unit"]["StartLimitIntervalSec"], "0")
        self.assertEqual(
            units["Unit"]["ConditionPathExists"],
            service["Unit"]["ConditionPathExists"],
        )

        for script in ("postinstall", "preremove", "postremove"):
            path = PACKAGING.parent / "scripts" / f"{script}.sh"
            expected = {
                "postinstall": "-m mintweir.proxy.service",
                "preremove": f"{system_state.SERVICE} {system_service.SOCKET}",
                "postremove": system_service.PORT_FILE.parent.as_posix(),
            }
            self.assertIn(expected[script], path.read_text(encoding="utf-8"))

    def test_the_proxy_can_change_nothing_but_its_telemetry(self):
        rows = re.findall(r"(?m)^d (\S+) +(\d+) (\S+) +(\S+)$", self.text("tmpfiles"))
        state = system_state.STATE.as_posix()
        admin, service = system_state.ADMINISTRATOR, system_state.SERVICE_GROUP

        self.assertEqual(
            {path: (mode, owner) for path, mode, owner, _ in rows},
            {
                state: ("0755", "root"),
                f"{state}/.secrets": ("0711", admin),
                f"{state}/.local": ("0771", "root"),
                f"{state}/.local/foundry-deployments": ("0750", admin),
                f"{state}/.local/telemetry": ("0750", service),
            },
        )
        groups = {path: group for path, _, _, group in rows}
        self.assertEqual(groups[f"{state}/.local"], admin)

    def test_both_accounts_exist_and_may_give_files_to_the_groups(self):
        accounts = self.text("sysusers")
        admin, service = system_state.ADMINISTRATOR, system_state.SERVICE_GROUP
        clients = system_state.CLIENT_GROUP

        for account in (admin, service):
            self.assertRegex(accounts, rf'(?m)^u {account} - "[^"]+" /nonexistent$')
        for line in (
            f"g {clients} -",
            f"m {admin} {service}",
            f"m {admin} {clients}",
            f"m {service} {clients}",
        ):
            self.assertIn(f"\n{line}\n", accounts)
        self.assertNotIn(f"m {service} {admin}", accounts)

    def test_the_packages_agree_with_the_code(self):
        build = (PACKAGING.parent / "build.py").read_text(encoding="utf-8")
        project = (PACKAGING.parents[1] / "pyproject.toml").read_text(encoding="utf-8")
        install = (PACKAGING.parent / "test-install.sh").read_text(encoding="utf-8")

        (python,) = re.findall(r'(?m)^PYTHON = "(.+)"$', build)
        self.assertIn(f'requires-python = ">={python},', project)
        self.assertIn('exclude-dependencies = ["litellm-enterprise"', project)
        self.assertIn(f'{{"schema": {deployment_snapshot.SNAPSHOT_SCHEMA},', install)

    def test_a_release_of_the_proxy_alone_keeps_the_runtime(self):
        path = PACKAGING.parent / "build.py"
        spec = importlib.util.spec_from_file_location("packaging_build", path)
        assert spec is not None and spec.loader is not None
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)

        def lock(proxy: str, httpx: str) -> str:
            versions = {build.NAME: proxy, "httpx": httpx}
            return "".join(
                f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
                for name, version in versions.items()
            )

        answers = {
            "release:uv.lock": lock("0.2.0", "2"),
            "release^:uv.lock": lock("0.1.0", "2"),
            "update:uv.lock": lock("0.1.0", "2"),
            "update^:uv.lock": lock("0.1.0", "1"),
        }

        def run(*command: str, environment: object = None) -> str:
            if command[1] == "log":
                return "release 202602010000\nupdate 202601010000"
            return answers.get(command[2], "the same build script")

        with mock.patch.object(build, "run", run):
            self.assertRegex(build.runtime_version(), r"^[\d.]+\.202601010000$")

    def test_the_command_leaves_the_choice_of_the_state_to_the_code(self):
        script = (PACKAGING.parent / "mintweir.sh").read_text(encoding="utf-8")

        self.assertNotIn(paths.STATE_VARIABLE, script)
        self.assertIn(f"{paths.PACKAGES.as_posix()}/bin/python3", script)


if __name__ == "__main__":
    unittest.main()
