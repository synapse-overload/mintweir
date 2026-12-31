"""Bundled files, and the directory that keys and other state are kept in."""

import contextlib
from io import StringIO
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory, gettempdir
from typing import override
import unittest
from unittest.mock import patch

from mintweir.cli import foundry as foundry_cli
from mintweir.cli import proxy as proxy_cli
from mintweir.proxy import run
from mintweir.shared import paths, system_state


class BundledFileTests(unittest.TestCase):
    def test_files_ship_inside_the_package(self):
        package = Path(paths.__file__).resolve().parents[1]

        for path in (paths.TEMPLATE, paths.MODELS, paths.POLICY):
            with self.subTest(path.name):
                self.assertTrue(path.is_file())
                self.assertTrue(path.is_relative_to(package))

    def test_bicep_finds_the_models_in_its_own_directory(self):
        source = paths.MODELS.with_name("main.bicep")
        self.assertIn(
            f"loadJsonContent('{paths.MODELS.name}')",
            source.read_text(encoding="utf-8"),
        )
        self.assertTrue(json.loads(paths.MODELS.read_text(encoding="utf-8")))


class InstalledCopyTests(unittest.TestCase):
    def test_no_message_tells_the_user_to_run_uv(self):
        """An installed copy has its commands on PATH, but no uv project."""
        package = Path(paths.__file__).resolve().parents[1]

        for module in sorted(package.rglob("*.py")):
            with self.subTest(module.name):
                self.assertNotIn("uv run", module.read_text(encoding="utf-8"))


class StateRootTests(unittest.TestCase):
    @override
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.home = self.root / "home"
        self.home.mkdir()

    def state(self, *, windows=False, **environment):
        return paths.user_state_directory(environment, self.home, windows=windows)

    def test_checkout_keeps_its_state_in_its_own_directories(self):
        checkout = Path(__file__).resolve().parents[2]

        self.assertEqual(paths.state_root(checkout), checkout)

    def test_installed_copy_never_writes_next_to_its_code(self):
        packages = self.root / "site-packages"
        packages.mkdir()
        environment = {
            "XDG_STATE_HOME": str(self.root / "state"),
            "LOCALAPPDATA": str(self.root / "state"),
        }

        with patch.dict(os.environ, environment):
            expected = self.root / "state" / "mintweir"
            self.assertEqual(paths.state_root(packages), expected)

            # Another project's file must not make site-packages a checkout.
            stray = packages / "pyproject.toml"
            stray.write_text('[project]\nname = "another"\n', encoding="utf-8")
            self.assertEqual(paths.state_root(packages), expected)

    def test_defaults_follow_the_platform(self):
        self.assertEqual(self.state(), self.home / ".local" / "state" / "mintweir")
        self.assertEqual(
            self.state(windows=True),
            self.home / "AppData" / "Local" / "mintweir",
        )

    def test_environment_overrides_need_an_absolute_path(self):
        chosen = self.root / "chosen"

        self.assertEqual(self.state(XDG_STATE_HOME=str(chosen)), chosen / "mintweir")
        self.assertEqual(
            self.state(windows=True, LOCALAPPDATA=str(chosen)),
            chosen / "mintweir",
        )
        self.assertEqual(self.state(XDG_STATE_HOME="relative"), self.state())

    @unittest.skipIf(os.name == "nt", "creating links needs a privilege on Windows")
    def test_linked_state_directory_is_resolved(self):
        # Private files refuse links, so an unresolved path could never be used.
        real = self.root / "real"
        real.mkdir()
        link = self.root / "link"
        link.symlink_to(real, target_is_directory=True)

        self.assertEqual(self.state(XDG_STATE_HOME=str(link)), real / "mintweir")


@unittest.skipIf(os.name == "nt", "the Linux packages")
class PackagedStateTests(unittest.TestCase):
    """Which of two setups on one machine a command of the packages uses."""

    @override
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.shared = root / "shared"
        self.own = root / "home" / ".local" / "state" / "mintweir"
        self.packages = root / "packages"
        self.enterContext(patch.dict(os.environ))
        for name in (paths.STATE_VARIABLE, "XDG_STATE_HOME"):
            os.environ.pop(name, None)
        self.enterContext(
            patch.multiple(paths, SHARED_STATE=self.shared, PACKAGES=self.packages)
        )
        self.enterContext(patch.object(Path, "home", return_value=root / "home"))

    def set_up(self, state):
        (state / ".secrets").mkdir(parents=True)
        (state / ".secrets" / "foundry.json").touch()

    def state(self, user=1000):
        with patch.object(os, "geteuid", return_value=user):
            return paths.state_root(self.packages / "site-packages")

    def test_root_always_works_on_the_shared_setup(self):
        self.assertEqual(self.state(user=0), self.shared)
        self.set_up(self.own)
        self.assertEqual(self.state(user=0), self.shared)

    def test_a_user_has_a_setup_of_their_own_by_default(self):
        self.assertEqual(self.state(), self.own)

    def test_a_user_without_one_uses_the_shared_setup(self):
        self.set_up(self.shared)
        self.assertEqual(self.state(), self.shared)

    def test_a_setup_of_ones_own_comes_first(self):
        self.set_up(self.shared)
        self.set_up(self.own)
        self.assertEqual(self.state(), self.own)

    def test_the_variable_wins(self):
        self.set_up(self.shared)
        chosen = self.shared.parent / "chosen"
        paths.use(chosen)
        self.assertEqual(self.state(), chosen)
        self.assertEqual(self.state(user=0), chosen)

    def test_other_copies_never_use_the_shared_setup(self):
        self.set_up(self.shared)
        with patch.object(os, "geteuid", return_value=0):
            root = paths.state_root(self.shared.parent / "site-packages")
        self.assertEqual(root, self.own)

    def test_only_setup_and_the_sign_in_leave_the_shared_setup(self):
        self.set_up(self.shared)
        with (
            patch.object(paths, "IMPORT_ROOT", self.packages / "site-packages"),
            patch.object(os, "geteuid", return_value=1000),
        ):
            system_state.leave_shared_state()
        self.assertEqual(os.environ[paths.STATE_VARIABLE], str(self.own))

    def test_root_and_a_chosen_directory_stay_where_they_are(self):
        with patch.object(paths, "IMPORT_ROOT", self.packages / "site-packages"):
            with patch.object(os, "geteuid", return_value=0):
                system_state.leave_shared_state()
            self.assertNotIn(paths.STATE_VARIABLE, os.environ)

            paths.use(self.shared.parent / "chosen")
            with patch.object(os, "geteuid", return_value=1000):
                system_state.leave_shared_state()
        self.assertEqual(
            os.environ[paths.STATE_VARIABLE], str(self.shared.parent / "chosen")
        )


class SettingsTests(unittest.TestCase):
    """The flags win over the variables, and the variables over the defaults."""

    @override
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(paths.STATE_VARIABLE, None)
        os.environ.pop(paths.RUNTIME_VARIABLE, None)

    def test_state_variable_replaces_the_default(self):
        default = paths.state_root()
        os.environ[paths.STATE_VARIABLE] = str(self.root)

        self.assertNotEqual(default, self.root)
        self.assertEqual(paths.state_root(), self.root)
        self.assertEqual(paths.secrets(), self.root / ".secrets")
        self.assertEqual(paths.telemetry(), self.root / ".local" / "telemetry")

    def test_state_variable_needs_no_home_directory(self):
        # A container may run as a user ID that has no home at all.
        os.environ[paths.STATE_VARIABLE] = str(self.root)

        with patch.object(Path, "home", side_effect=RuntimeError("no home")):
            self.assertEqual(paths.state_root(self.root), self.root)

    def test_empty_variable_counts_as_unset(self):
        default = paths.state_root()
        os.environ[paths.STATE_VARIABLE] = ""

        self.assertEqual(paths.state_root(), default)

    @unittest.skipIf(os.name == "nt", "creating links needs a privilege on Windows")
    def test_configured_link_is_resolved(self):
        real = self.root / "real"
        real.mkdir()
        link = self.root / "link"
        link.symlink_to(real, target_is_directory=True)
        os.environ[paths.STATE_VARIABLE] = str(link)

        self.assertEqual(paths.state_root(), real)

    def test_flags_override_the_variables_for_child_processes_too(self):
        os.environ[paths.STATE_VARIABLE] = str(self.root / "variable")
        chosen = self.root / "flag"

        with patch.object(run, "start", return_value=0):
            status = proxy_cli.main(
                ["start", "--port", "4000", "--state-dir", f"{chosen}"]
            )

        self.assertEqual(status, 0)
        self.assertEqual(paths.state_root(), chosen)
        self.assertEqual(os.environ[paths.STATE_VARIABLE], str(chosen))

    def test_unusable_directories_are_usage_errors(self):
        for program, command in (
            (foundry_cli.main, "target"),
            (proxy_cli.main, "check"),
        ):
            for variable in (paths.STATE_VARIABLE, paths.RUNTIME_VARIABLE):
                with (
                    self.subTest(command=command, variable=variable),
                    patch.dict(os.environ, {variable: "relative"}),
                ):
                    message = self.usage_error(program, [command])
                    self.assertIn(f"{variable} must be an absolute path", message)

            with self.subTest(command=command, flag="empty"):
                message = self.usage_error(program, [command, "--state-dir", ""])
                self.assertIn("must not be empty", message)

    def usage_error(self, program, argv):
        with contextlib.redirect_stderr(StringIO()) as output:
            self.assertEqual(program(argv), 2)

        return output.getvalue()

    def test_runtime_directory_is_private_and_removed(self):
        parent = self.root / "run" / "proxy"
        os.environ[paths.RUNTIME_VARIABLE] = str(parent)

        with paths.runtime_directory("test-") as name:
            directory = Path(name)
            self.assertEqual(directory.parent, parent)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

        self.assertFalse(directory.exists())
        self.assertTrue(parent.is_dir())

    def test_runtime_files_default_to_the_system_temporary_directory(self):
        with paths.runtime_directory("test-") as name:
            self.assertEqual(Path(name).parent, Path(gettempdir()))
