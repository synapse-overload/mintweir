"""What the Windows installer calls. The registry tests use a key of their own."""

import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
from typing import override
import unittest
from unittest.mock import patch
import uuid

from mintweir.proxy import windows_app, windows_install
from mintweir.shared import paths


class StepTests(unittest.TestCase):
    """Which step does what, in which order."""

    @override
    def setUp(self):
        self.done = []
        for module, name in (
            (windows_app, "stop"),
            (windows_app, "unregister"),
            (windows_app, "launch"),
            (windows_install, "add_to_path"),
            (windows_install, "remove_from_path"),
            (windows_install, "delete_state"),
        ):
            self.enterContext(patch.object(module, name, self.record(name)))
        self.enterContext(
            patch.object(windows_app, "program", return_value=Path("program"))
        )
        self.enterContext(patch.dict(os.environ))
        self.runs = True

    def record(self, name):
        def call(*arguments):
            self.done.append((name, *arguments))
            return self.runs if name == "stop" else None

        return call

    def test_the_steps_of_an_installation(self):
        self.assertEqual(windows_install.main(["installed"]), 0)
        self.assertEqual(self.done, [("add_to_path", Path("program", "bin"))])

    def test_an_upgrade_restarts_only_an_app_that_ran(self):
        self.assertEqual(windows_install.main(["before-upgrade"]), 10)
        self.runs = False
        self.assertEqual(windows_install.main(["before-upgrade"]), 0)
        self.assertEqual(self.done, [("stop",), ("stop",)])

        self.assertEqual(windows_install.main(["after-upgrade"]), 0)
        self.assertEqual(self.done[2:], [("launch",)])

    def test_the_steps_of_a_removal(self):
        self.assertEqual(windows_install.main(["before-uninstall"]), 0)
        self.assertEqual(
            self.done,
            [("stop",), ("unregister",), ("remove_from_path", Path("program", "bin"))],
        )

    def test_the_state_is_deleted_only_when_asked(self):
        self.assertEqual(windows_install.main(["delete-state"]), 0)
        self.assertEqual(self.done, [("delete_state",)])

    def test_a_failure_is_one_line_and_an_exit_status(self):
        with (
            patch.object(windows_app, "stop", side_effect=OSError("does not stop")),
            contextlib.redirect_stderr(io.StringIO()) as errors,
        ):
            self.assertEqual(windows_install.main(["before-uninstall"]), 1)
        self.assertEqual(errors.getvalue(), "Error: does not stop\n")
        self.assertEqual(self.done, [])

    def test_other_arguments_are_refused(self):
        for arguments in ([], ["unknown"], ["installed", "twice"]):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(windows_install.main(arguments), 2)
        self.assertEqual(self.done, [])


class PathTextTests(unittest.TestCase):
    """Editing the text of a PATH, on every system."""

    ENTRY = r"C:\Programs\MintWeir\bin"

    def test_every_other_entry_stays_as_it_is(self):
        for before in (
            r"C:\a;%USERPROFILE%\bin;;C:\a b;",
            "",
            ";",
            r'"C:\quoted;entry";C:\b',
            ";".join(rf"C:\tools\{number:04}\bin" for number in range(400)),
        ):
            with self.subTest(before[:30]):
                added = windows_install.with_entry(before, self.ENTRY)
                self.assertTrue(added.endswith(self.ENTRY))
                self.assertEqual(
                    windows_install.without_entry(added, self.ENTRY), before
                )

    def test_adding_twice_adds_once(self):
        for present in (self.ENTRY, self.ENTRY.upper(), self.ENTRY + "\\"):
            before = rf"C:\a;{present};C:\b"
            with self.subTest(present):
                self.assertEqual(windows_install.with_entry(before, self.ENTRY), before)
                self.assertEqual(
                    windows_install.without_entry(before, self.ENTRY), r"C:\a;C:\b"
                )

    def test_a_path_without_the_entry_is_left_alone(self):
        before = r"C:\a;C:\Programs\MintWeir\binaries"
        self.assertEqual(windows_install.without_entry(before, self.ENTRY), before)


if sys.platform == "win32":
    import _winapi
    import ctypes
    import winreg

    class RegistryTests(unittest.TestCase):
        DIRECTORY = Path(r"C:\Programs\MintWeir\bin")

        @override
        def setUp(self):
            self.key = rf"Software\MintWeirTests-{uuid.uuid4().hex}"
            self.enterContext(
                patch.object(windows_install, "ENVIRONMENT_KEY", self.key)
            )
            self.announce = windows_install._announce
            self.announced = self.enterContext(
                patch.object(windows_install, "_announce")
            )
            winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.key).Close()
            self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, self.key)

        def write(self, value, kind):
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, self.key, access=winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(key, "Path", 0, kind, value)

        def read(self):
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.key) as key:
                return winreg.QueryValueEx(key, "Path")

        def test_path_keeps_every_other_entry(self):
            before = r"%USERPROFILE%\bin;" + ";".join(
                rf"C:\tools\{number:04}\bin" for number in range(300)
            )
            self.assertGreater(len(before), 5000)
            for kind in (winreg.REG_EXPAND_SZ, winreg.REG_SZ):
                with self.subTest(kind):
                    self.write(before, kind)

                    windows_install.add_to_path(self.DIRECTORY)
                    self.assertEqual(self.read(), (f"{before};{self.DIRECTORY}", kind))
                    windows_install.remove_from_path(self.DIRECTORY)
                    self.assertEqual(self.read(), (before, kind))

        def test_a_missing_path_value_is_created_and_removed(self):
            windows_install.remove_from_path(self.DIRECTORY)
            self.announced.assert_not_called()

            windows_install.add_to_path(self.DIRECTORY)
            self.assertEqual(self.read()[0], str(self.DIRECTORY))
            self.announced.assert_called_once_with()

            windows_install.remove_from_path(self.DIRECTORY)
            with self.assertRaises(FileNotFoundError):
                self.read()

        def test_a_value_that_is_no_text_is_refused(self):
            self.write(b"\x01", winreg.REG_BINARY)
            with self.assertRaisesRegex(OSError, "PATH"):
                windows_install.add_to_path(self.DIRECTORY)
            self.assertEqual(self.read(), (b"\x01", winreg.REG_BINARY))

        def test_windows_is_told(self):
            with patch.object(
                ctypes.windll.user32,
                "SendMessageTimeoutW",
                wraps=ctypes.windll.user32.SendMessageTimeoutW,
            ) as send:
                self.announce()
            self.assertEqual(send.call_args.args[3], "Environment")

    class DeleteStateTests(unittest.TestCase):
        @override
        def setUp(self):
            root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            self.outside = root / "outside"
            self.outside.mkdir()
            (self.outside / "mine.txt").write_text("keep", encoding="utf-8")
            self.local = root / "local"
            self.state = self.local / "mintweir"
            self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.local)}))
            self.local.mkdir()

        def fill(self):
            (self.state / ".secrets").mkdir(parents=True)
            (self.state / ".secrets" / "proxy.key").touch()

        def assert_outside_is_unharmed(self):
            self.assertEqual(
                (self.outside / "mine.txt").read_text(encoding="utf-8"), "keep"
            )

        def test_the_state_directory_is_deleted(self):
            self.fill()
            windows_install.delete_state()
            self.assertFalse(self.state.exists())
            self.assertTrue(self.local.exists())

            windows_install.delete_state()

        def test_delete_state_refuses_a_junction(self):
            _winapi.CreateJunction(str(self.outside), str(self.state))

            with self.assertRaisesRegex(OSError, "junction"):
                windows_install.delete_state()

            self.assert_outside_is_unharmed()

        def test_a_junction_inside_is_not_followed(self):
            self.fill()
            _winapi.CreateJunction(str(self.outside), str(self.state / ".local"))

            windows_install.delete_state()

            self.assertFalse(self.state.exists())
            self.assert_outside_is_unharmed()

        def test_delete_state_ignores_the_environment(self):
            self.fill()
            os.environ[paths.STATE_VARIABLE] = str(self.outside)

            windows_install.delete_state()

            self.assertFalse(self.state.exists())
            self.assert_outside_is_unharmed()
