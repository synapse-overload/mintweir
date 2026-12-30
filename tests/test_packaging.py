"""What the Windows build refuses to ship."""

import importlib.util
from pathlib import Path
import sys
import tempfile
from typing import override
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging" / "windows" / "build_installer.py"


def load_script():
    """Import it by its path: "packaging" is also the name of a library."""
    spec = importlib.util.spec_from_file_location("build_installer", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    before = list(sys.path)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = before
    return module


class PayloadTests(unittest.TestCase):
    @override
    def setUp(self):
        self.script = load_script()
        self.program = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.add("Lib/site-packages/litellm/proxy/proxy_server.py")

    def add(self, name):
        path = self.program / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def test_a_normal_program_is_accepted(self):
        self.script.check_payload(self.program)

    def test_proprietary_parts_are_refused(self):
        for name in (
            "litellm_enterprise/__init__.py",
            "litellm_enterprise-1.0.dist-info/METADATA",
            "litellm/enterprise/LICENSE",
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                self.program = Path(directory)
                self.add(f"Lib/site-packages/{name}")
                with self.assertRaisesRegex(SystemExit, "must not be distributed"):
                    self.script.check_payload(self.program)

    def test_a_path_that_windows_may_refuse_is_refused(self):
        self.add("Lib/" + "a" * 166)
        self.script.check_payload(self.program)

        self.add("Lib/" + "b" * 167)
        with self.assertRaisesRegex(SystemExit, "171 characters"):
            self.script.check_payload(self.program)
