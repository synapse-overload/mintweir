"""The packages stay separate: which of them may import which."""

import ast
from collections.abc import Iterator
from pathlib import Path
import unittest

import mintweir

PACKAGE = Path(mintweir.__file__).resolve().parent

# What each package may import besides itself. The account commands and the proxy
# meet only in setup, which configures both, and on the command line.
ALLOWED = {
    "shared": set(),
    "foundry": {"shared"},
    "proxy": {"shared"},
    "setup": {"shared", "foundry", "proxy"},
    "cli": {"shared", "foundry", "proxy", "setup"},
}


def imported_modules(source: Path) -> Iterator[str]:
    """Yield the full name of everything that a module imports, also in functions."""
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # Relative imports would hide the package that they lead to.
            assert node.module and not node.level, f"{source}: {ast.unparse(node)}"
            yield from (f"{node.module}.{alias.name}" for alias in node.names)


class LayoutTests(unittest.TestCase):
    def test_every_package_has_a_rule(self):
        packages = {path.parent.name for path in PACKAGE.glob("*/__init__.py")}
        self.assertEqual(packages, ALLOWED.keys())

    def test_packages_import_only_what_they_may(self):
        for package, others in ALLOWED.items():
            for source in sorted((PACKAGE / package).rglob("*.py")):
                imported = {
                    name.split(".")[1]
                    for name in imported_modules(source)
                    if name.startswith("mintweir.")
                }
                with self.subTest(source.relative_to(PACKAGE)):
                    self.assertLessEqual(imported, others | {package})

    def test_only_the_command_line_parses_arguments(self):
        for source in sorted(PACKAGE.rglob("*.py")):
            if source.is_relative_to(PACKAGE / "cli"):
                continue
            parsers = {name.split(".")[0] for name in imported_modules(source)} & {
                "argparse",
                "click",
            }
            if source == PACKAGE / "proxy" / "server" / "main.py":
                parsers.discard("click")  # The type of LiteLLM's own command.
            with self.subTest(source.relative_to(PACKAGE)):
                self.assertEqual(parsers, set())


if __name__ == "__main__":
    unittest.main()
