"""Files that a window with administrator rights creates still belong to the user."""

import os
import subprocess
import sys
import tempfile
import unittest

from mintweir.shared import ownership

CREATE = """
import contextlib, sys
from pathlib import Path
import win32api, win32security
from mintweir.shared import ownership
from mintweir.shared.private_files import atomic_write

# What Windows does in a window with administrator rights. A process inherits the
# setting, and other tests may have changed it already. Refused without the rights.
administrators = win32security.CreateWellKnownSid(
    win32security.WinBuiltinAdministratorsSid, None
)
token = win32security.OpenProcessToken(
    win32api.GetCurrentProcess(),
    win32security.TOKEN_QUERY | win32security.TOKEN_ADJUST_DEFAULT,
)
with contextlib.suppress(win32security.error):
    win32security.SetTokenInformation(token, win32security.TokenOwner, administrators)

ownership.own_new_files()
key = Path(sys.argv[1]) / "private" / "key"
atomic_write(key, "secret")

user, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
for path in (key, key.parent):
    security = win32security.GetFileSecurity(
        str(path), win32security.OWNER_SECURITY_INFORMATION
    )
    print(path.name, security.GetSecurityDescriptorOwner() == user)
"""


class OwnershipTests(unittest.TestCase):
    def test_it_can_be_called_everywhere_and_again(self):
        ownership.own_new_files()
        ownership.own_new_files()

    @unittest.skipUnless(os.name == "nt", "elsewhere, sudo is another user")
    def test_new_files_belong_to_the_user(self):
        """Only tells the difference in a process with administrator rights."""
        directory = self.enterContext(tempfile.TemporaryDirectory())
        result = subprocess.run(
            [sys.executable, "-c", CREATE, directory],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["key True", "private True"])
