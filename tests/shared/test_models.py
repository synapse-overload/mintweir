"""What a model can do, as the snapshot stores it."""

from typing import Any
import unittest

from mintweir.shared.models import Capabilities


class CapabilitiesTests(unittest.TestCase):
    def test_only_known_values_are_stored_and_read_back(self):
        cases: tuple[tuple[Capabilities, dict[str, Any]], ...] = (
            (Capabilities(), {}),
            (Capabilities(vision=False), {"vision": False}),
            # No effort level at all is an answer, unlike None.
            (Capabilities(reasoning_efforts=()), {"reasoning_efforts": []}),
            (
                Capabilities(1000, 100, True, True, True, ("low", "xhigh")),
                {
                    "max_prompt_tokens": 1000,
                    "max_output_tokens": 100,
                    "vision": True,
                    "tool_calls": True,
                    "reasoning": True,
                    "reasoning_efforts": ["low", "xhigh"],
                },
            ),
        )
        for known, document in cases:
            with self.subTest(document):
                self.assertEqual(known.document(), document)
                self.assertEqual(Capabilities.read(document), known)

    def test_a_malformed_document_is_refused(self):
        malformed: tuple[Any, ...] = (
            None,
            [],
            {"unknown": 1},
            {"max_prompt_tokens": 0},
            {"max_output_tokens": True},
            {"vision": "true"},
            {"reasoning_efforts": "low"},
            {"reasoning_efforts": ["low", 5]},
            {"reasoning_efforts": ["Low effort"]},
        )
        for document in malformed:
            with self.subTest(document), self.assertRaises(ValueError):
                Capabilities.read(document)


if __name__ == "__main__":
    unittest.main()
