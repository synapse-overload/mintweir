"""What tests of several modules need: the command line, processes, the registry."""

import contextlib
import io
import subprocess
import sys
import unittest
import uuid

from mintweir import cli


def run_cli(*arguments: str) -> tuple[int, str, str]:
    """Run a command; returns its exit status, output and errors."""
    output, errors = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
        status = cli.main(list(arguments))
    return status, output.getvalue(), errors.getvalue()


def end_afterwards(test: unittest.TestCase, process: subprocess.Popen[bytes]) -> None:
    """End a process, and close the pipe to it, however the test ends."""
    test.addCleanup(process.wait)
    test.addCleanup(process.kill)
    if process.stdin is not None:
        test.addCleanup(process.stdin.close)


if sys.platform == "win32":
    import winreg

    def scratch_registry_key(test: unittest.TestCase) -> str:
        """Create a key of the current user that is deleted after the test."""
        name = rf"Software\MintWeirTests-{uuid.uuid4().hex}"
        winreg.CreateKey(winreg.HKEY_CURRENT_USER, name).Close()
        test.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, name)
        return name
