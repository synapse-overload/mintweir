"""Reading back the JSON files that the commands write."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import override
import unittest

from mintweir.shared.private_files import atomic_write, read_json


class ReadJsonTests(unittest.TestCase):
    @override
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())).resolve() / "a.json"

    def test_a_written_object_is_read_and_a_missing_file_is_none(self):
        self.assertIsNone(read_json(self.path))

        atomic_write(self.path, '{"port": 4000}\n')

        self.assertEqual(read_json(self.path), {"port": 4000})

    def test_a_damaged_file_never_passes_for_a_missing_one(self):
        for content in (b"null", b"[]", b"0", b"", b"{", b"\xff"):
            self.path.write_bytes(content)
            with self.subTest(content), self.assertRaises(ValueError):
                read_json(self.path)

    @unittest.skipIf(os.name == "nt", "symbolic links need privileges on Windows")
    def test_a_link_is_refused_even_if_it_leads_nowhere(self):
        self.path.symlink_to(self.path.with_name("missing.json"))

        with self.assertRaisesRegex(OSError, "symbolic link"):
            read_json(self.path)


if __name__ == "__main__":
    unittest.main()
