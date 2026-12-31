"""Giving up root's rights. The tests that need root run in a disposable system."""

import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, override
import unittest
from unittest.mock import patch

from mintweir.shared import paths, privileges, system_state

ACCOUNTS = ("mintweir-admin", "mintweir")


@unittest.skipIf(sys.platform == "win32", "accounts of Linux")
class ConditionTests(unittest.TestCase):
    """Only root, and only on the shared setup, has rights to give up."""

    def gives_up(self, *, user, state):
        with (
            patch.object(os, "geteuid", return_value=user),
            patch.object(paths, "state_root", return_value=state),
        ):
            return privileges.to_give_up()

    def test_only_root_on_the_shared_setup(self):
        shared, own = system_state.STATE, Path("/home/someone/.local/state/mintweir")

        self.assertTrue(self.gives_up(user=0, state=shared))
        self.assertFalse(self.gives_up(user=0, state=own))
        self.assertFalse(self.gives_up(user=1000, state=shared))

    def test_a_missing_account_is_an_error_and_not_root(self):
        with (
            patch.object(privileges, "to_give_up", return_value=True),
            patch.object(os, "setresuid") as setresuid,
            self.assertRaisesRegex(OSError, "no-such-account"),
        ):
            privileges.become("no-such-account")
        setresuid.assert_not_called()


@unittest.skipUnless(
    sys.platform != "win32" and os.geteuid() == 0, "needs root in a disposable system"
)
class RootTests(unittest.TestCase):
    PROGRAM = """
import os, sys
from mintweir.shared import paths, privileges, system_state

paths.state_root = lambda: system_state.STATE
def show():
    import grp
    groups = sorted(grp.getgrgid(g).gr_name for g in os.getgroups())
    ids = os.getresuid(), os.getresgid()
    print(*ids, groups, os.environ["HOME"], os.getcwd(), flush=True)
    for regain in (os.setuid, os.seteuid):
        try:
            regain(0)
            print("became root again", flush=True)
        except PermissionError:
            pass
    return 7

"""

    ids: dict[str, Any]

    @override
    def setUp(self):
        if sys.platform != "win32":
            import pwd

            try:
                self.ids = {name: pwd.getpwnam(name) for name in ACCOUNTS}
            except KeyError:
                self.skipTest("the accounts of the packages do not exist")

    def run_program(self, code):
        done = subprocess.run(
            [sys.executable, "-c", self.PROGRAM + code],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.stderr, "")
        return done.returncode, done.stdout.splitlines()

    def expected(self, name):
        user, group = self.ids[name].pw_uid, self.ids[name].pw_gid
        groups = {"mintweir-admin": ["mintweir", "mintweir-admin", "mintweir-users"]}
        return (
            f"{(user,) * 3} {(group,) * 3} "
            f"{groups.get(name, ['mintweir', 'mintweir-users'])} /nonexistent /"
        )

    def test_the_rights_are_gone_for_good(self):
        for name in ACCOUNTS:
            with self.subTest(name):
                _, lines = self.run_program(f"privileges.become({name!r}); show()")
                self.assertEqual(lines, [self.expected(name)])

    def test_a_child_gives_them_up_and_the_caller_keeps_them(self):
        code = "print(privileges.run_as('mintweir-admin', show), os.getuid())"
        _, lines = self.run_program(code)
        self.assertEqual(lines, [self.expected("mintweir-admin"), "7 0"])

    def test_an_error_in_the_child_is_a_failure(self):
        with contextlib.redirect_stderr(io.StringIO()):
            done = subprocess.run(
                [
                    *(sys.executable, "-c"),
                    self.PROGRAM
                    + "raise SystemExit(privileges.run_as('mintweir', lambda: 1 // 0))",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(done.returncode, 1)
        self.assertIn("ZeroDivisionError", done.stderr)
