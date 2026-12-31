"""The model list of the user, and how it combines with the built-in one."""

import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import override
import unittest
from unittest.mock import patch

from mintweir.shared import models, paths, system_state

ENTRY = {"alias": "mine", "name": "gpt-test", "version": "2026-01-01"}
LIMITS = {
    "max_prompt_tokens": 1000,
    "max_output_tokens": 100,
    "reasoning_efforts": ["low"],
}


class ModelListTests(unittest.TestCase):
    @override
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(paths, "state_root", return_value=root))
        self.path = paths.user_models()
        self.path.parent.mkdir()

    def write(self, *entries):
        self.path.write_text(json.dumps(entries), encoding="utf-8")

    def test_one_model_is_enough_and_deleting_the_file_returns_to_the_built_in(self):
        self.write(ENTRY)

        self.assertEqual(
            models.model_list(), models.ModelList(self.path, [ENTRY], is_users=True)
        )

        self.path.unlink()

        built_in = models.ModelList(paths.MODELS, models.pinned_models(), False)
        self.assertEqual(models.model_list(), built_in)

    def test_a_byte_order_mark_is_accepted(self):
        self.path.write_text(json.dumps([ENTRY]), encoding="utf-8-sig")

        self.assertEqual(models.model_list().models, [ENTRY])

    def test_a_file_that_holds_no_list_is_an_error(self):
        for content in (b"", b"[{", b"\xff", b"[]", b"{}", b"null"):
            self.path.write_bytes(content)
            with self.subTest(content), self.assertRaises(ValueError) as error:
                models.model_list()
            self.assertIn(str(self.path), str(error.exception))

    def test_an_error_names_the_file_the_entry_and_the_field(self):
        cases = (
            ({"name": "gpt-test", "version": "1"}, "model 2:", '"alias" is missing'),
            ({**ENTRY, "version": 5}, "model 2 (mine)", '"version" must be text'),
            ({**ENTRY, "name": " "}, "model 2 (mine)", '"name" must be text'),
            ({**ENTRY, "alias": "a b"}, "model 2 (a b)", '"alias" may only hold'),
            ({**ENTRY, "capacity": 5}, "model 2 (mine)", '"capacity" is not a known'),
            (
                {**ENTRY, "max_prompt_tokens": 5},
                "model 2 (mine)",
                '"max_output_tokens" is missing',
            ),
            (
                {**ENTRY, **LIMITS, "max_output_tokens": True},
                "model 2 (mine)",
                '"max_output_tokens" must be a whole number',
            ),
            (
                {**ENTRY, **LIMITS, "reasoning_efforts": "low"},
                "model 2 (mine)",
                '"reasoning_efforts" must be a list',
            ),
            ("gpt-test", "model 2:", "expected an object"),
        )

        for entry, label, problem in cases:
            self.write({**ENTRY, "alias": "first"}, entry)
            with self.subTest(problem), self.assertRaises(ValueError) as error:
                models.model_list()

            message = str(error.exception)
            self.assertIn(f"{self.path}, {label}", message)
            self.assertIn(problem, message)

    def test_aliases_that_differ_only_in_case_are_repeated(self):
        self.write(ENTRY, {**ENTRY, "alias": "MINE"})

        with self.assertRaisesRegex(ValueError, "must be unique.*mine"):
            models.model_list()

    def test_the_users_limits_win_and_the_built_in_ones_fill_gaps(self):
        built_in = models.pinned_models()[0]
        unlimited = {**ENTRY, "name": built_in["name"]}

        # A list without the model, and one that does not say what it can do.
        for entry in (ENTRY, unlimited):
            self.write(entry)
            with self.subTest(entry["name"]):
                self.assertEqual(models.model_limits(built_in["name"]), built_in)

        self.write(unlimited | LIMITS)

        self.assertEqual(
            models.model_limits(built_in["name"].upper()), unlimited | LIMITS
        )
        self.assertIsNone(models.model_limits("gpt-test"))

    def test_an_unreadable_file_is_an_error_that_says_how_to_fix_it(self):
        self.write(ENTRY)

        # Root may read any file, so the refusal is simulated.
        with (
            patch.object(Path, "read_bytes", side_effect=PermissionError),
            patch.object(system_state, "in_use", return_value=True),
            self.assertRaisesRegex(
                ValueError, re.escape(f"sudo chmod 644 {self.path}")
            ),
        ):
            models.model_limits("gpt-test")

        with (
            patch.object(Path, "read_bytes", side_effect=PermissionError),
            self.assertRaisesRegex(ValueError, "readable for your user"),
        ):
            models.model_list()

    @unittest.skipIf(os.name == "nt", "file modes do not apply on Windows")
    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0, "root may read any file"
    )
    def test_a_private_file_is_recognized_as_unreadable(self):
        self.write(ENTRY)
        self.path.chmod(0)

        with self.assertRaisesRegex(ValueError, "You may not read"):
            models.model_list()


if __name__ == "__main__":
    unittest.main()
