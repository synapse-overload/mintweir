"""Detection of what the models can do: the public catalog and the models' answers."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
from typing import Any, override
import unittest
from unittest import mock

from mintweir.foundry import capabilities
from mintweir.foundry.capabilities import Reply, Undetected

ENDPOINT = "https://my-foundry.openai.azure.com"
KEY = "test-secret"
VERSION = "2026-11-17"
FIREWALL = Reply(
    403,
    {"error": {"code": "403", "message": "Access denied due to Firewall rules."}},
)


def row(name, model="gpt-a", version=VERSION, **more):
    return {
        "name": name,
        "state": "Succeeded",
        "model": model,
        "format": "OpenAI",
        "responses": True,
        "limits": {},
        "version": version,
    } | more


def summary(name="gpt-a", version=VERSION, *, window=1050000, output=128000, **more):
    return {
        "name": name,
        "version": version,
        "registryName": "azure-openai",
        "modelLimits": {
            "textLimits": {"inputContextWindow": window, "maxOutputTokens": output},
            "supportedInputModalities": ["text", "image"],
        },
        "modelCapabilities": ["reasoning", "tool-calling", "streaming"],
    } | more


def refusal(levels, code="unsupported_value", param="reasoning.effort"):
    """Azure's answer to a level that the model lacks."""
    message = (
        "Unsupported value: 'minimal' is not supported with the 'gpt-a' model. "
        f"Supported values are: {levels}."
    )
    return Reply(400, {"error": {"message": message, "param": param, "code": code}})


LOW_TO_MAX = refusal("'low', 'medium', 'high', 'xhigh', and 'max'")


class DetectionTests(unittest.TestCase):
    """Runs detection against a made-up catalog and made-up models."""

    @override
    def setUp(self):
        self.summaries: Any = [summary()]
        # What a deployment answers to each level.
        self.answers: dict[str, Any] = {"minimal": LOW_TO_MAX}
        self.asked: list[tuple[str, str]] = []
        self.catalog_requests: list[Any] = []
        self.enterContext(
            mock.patch.object(capabilities, "_post", side_effect=self.post)
        )

    def post(self, url, body, key=None):
        if url == capabilities.CATALOG:
            self.assertIsNone(key)
            self.catalog_requests.append(body)
            if isinstance(self.summaries, Exception):
                raise self.summaries
            return Reply(200, {"summaries": self.summaries})

        self.assertEqual(url, f"{ENDPOINT}/openai/v1/responses")
        self.assertEqual(key, KEY)
        effort = body["reasoning"]["effort"]
        self.asked.append((body["model"], effort))
        answer = self.answers[effort]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def detect(self, *rows, key: str | None = KEY, previous=()):
        deployments = {entry["name"]: entry for entry in rows}
        earlier = {entry["name"]: entry for entry in previous}
        warnings = capabilities.detect(deployments, ENDPOINT, key, earlier)
        return [entry.get("capabilities") for entry in rows], warnings

    def test_limits_come_from_the_catalog_and_levels_from_the_model(self):
        (found,), warnings = self.detect(row("astra"))

        self.assertEqual(
            found,
            {
                "max_prompt_tokens": 922000,
                "max_output_tokens": 128000,
                "vision": True,
                "tool_calls": True,
                "reasoning": True,
                "reasoning_efforts": ["low", "medium", "high", "xhigh", "max"],
            },
        )
        self.assertEqual(warnings, [])
        # The deployment's name and the account stay out of the public request.
        (request,) = self.catalog_requests
        self.assertNotIn("astra", json.dumps(request))
        self.assertNotIn("my-foundry", json.dumps(request))

    def test_deployments_of_one_model_share_one_question(self):
        found, _ = self.detect(row("one"), row("two", "GPT-A"))

        self.assertEqual(found[0], found[1])
        self.assertEqual(len(self.asked), 1)

    def test_a_model_that_accepts_the_first_level_is_asked_for_another(self):
        self.answers = {"minimal": Reply(200, {}), "none": refusal("'minimal', 'low'")}

        (found,), _ = self.detect(row("astra"))

        self.assertEqual(found["reasoning_efforts"], ["minimal", "low"])
        self.assertEqual(self.asked, [("astra", "minimal"), ("astra", "none")])

    def test_a_single_level_and_none_at_all_are_answers(self):
        for answer, efforts in (
            (refusal("'medium'"), ["medium"]),
            (refusal("", code="unsupported_parameter"), []),
        ):
            self.answers = {"minimal": answer}
            with self.subTest(efforts):
                (found,), warnings = self.detect(row("astra"))
                self.assertEqual(found["reasoning_efforts"], efforts)
                self.assertEqual(warnings, [])

    def test_an_answer_that_is_not_about_this_model_is_never_trusted(self):
        for answer, reason in (
            # This code comes with a list of all levels that exist.
            (refusal("'none', 'low'", code="invalid_value"), "HTTP 400"),
            (refusal("'auto'", param="reasoning.summary"), "HTTP 400"),
            (refusal("whatever it likes"), "HTTP 400"),
            (refusal("'Low effort'"), "HTTP 400"),
            (Reply(400, None), "HTTP 400"),
            (Reply(401, {"error": {"code": "401"}}), "HTTP 401"),
            (Reply(429, {}), "HTTP 429"),
            (FIREWALL, "firewall --keep-existing"),
            (Undetected("there was no answer"), "no answer"),
        ):
            self.answers = {"minimal": answer}
            with self.subTest(answer):
                (found,), (warning,) = self.detect(row("astra"))
                self.assertNotIn("reasoning_efforts", found)
                self.assertIn(reason, warning)

        self.answers = {"minimal": Reply(200, {}), "none": Reply(200, {})}
        (found,), (warning,) = self.detect(row("astra"))
        self.assertNotIn("reasoning_efforts", found)
        self.assertIn("accepted every level", warning)

    def test_without_a_key_only_the_catalog_is_read(self):
        (found,), (warning,) = self.detect(row("astra"), key=None)

        self.assertEqual(found["max_prompt_tokens"], 922000)
        self.assertIn("no saved key", warning)
        self.assertEqual(self.asked, [])

    def test_an_ability_that_the_catalog_leaves_out_is_unknown(self):
        """The live entry of gpt-5-mini lacks tool calls, for example."""
        self.summaries = [summary(modelCapabilities=["streaming"])]

        (found,), _ = self.detect(row("astra"))

        self.assertNotIn("tool_calls", found)
        # The model knows better than the catalog.
        self.assertIs(found["reasoning"], True)

        self.answers = {"minimal": refusal("", code="unsupported_parameter")}
        (found,), warnings = self.detect(row("astra"))

        self.assertNotIn("reasoning", found)
        self.assertEqual((found["reasoning_efforts"], warnings), ([], []))

    def test_a_new_firewall_rule_gets_time_to_take_effect(self):
        # Each case lists the answers and how often it waits for the next one.
        refused = Undetected("there was no answer")
        for answers, waits in (
            ([LOW_TO_MAX], 0),
            ([FIREWALL, FIREWALL, LOW_TO_MAX], 2),
            ([FIREWALL, refused], 1),
            ([FIREWALL] * 99, 12),
        ):
            clock = [0.0]

            def sleep(seconds, clock=clock):
                clock[0] += seconds

            with (
                self.subTest(waits=waits),
                mock.patch.object(capabilities, "_post", side_effect=answers),
                mock.patch.object(capabilities.time, "sleep", side_effect=sleep) as sl,
                mock.patch.object(
                    capabilities.time, "monotonic", side_effect=lambda c=clock: c[0]
                ),
            ):
                capabilities.wait_until_admitted(ENDPOINT, KEY, "astra")
                self.assertEqual(sl.call_count, waits)

    def test_an_unusable_catalog_leaves_the_rest(self):
        unusable: tuple[Any, ...] = (Undetected("there was no answer"), None, {})
        for summaries in unusable:
            self.summaries = summaries
            with self.subTest(summaries):
                (found,), (warning,) = self.detect(row("astra"))
                self.assertEqual(found.keys(), EFFORTS)
                self.assertIn("public model catalog", warning)

    def test_only_the_exact_version_of_azures_own_model_counts(self):
        self.summaries = [
            summary(window=1),
            summary(version="2020-01-01"),
            summary(registryName="someone-else"),
            summary("gpt-b", modelLimits=None, modelCapabilities=[]),
            "unexpected",
            {},
        ]

        (first, second), warnings = self.detect(row("astra"), row("b", "gpt-b"))

        self.assertEqual(first.keys(), {"vision", "tool_calls"} | EFFORTS)
        self.assertEqual(second.keys(), EFFORTS)
        self.assertEqual(len(warnings), 2)

    def test_what_was_detected_before_survives_a_failure_for_the_same_version(self):
        known = {"max_prompt_tokens": 5, "reasoning_efforts": ["low"]}
        self.summaries = Undetected("there was no answer")
        self.answers = {"minimal": FIREWALL}

        found, warnings = self.detect(
            row("same"),
            row("newer", version="2027-01-01"),
            previous=[row("same", capabilities=known)],
        )

        self.assertEqual(found, [known, None])
        self.assertEqual(len(warnings), 2)

        # A new answer replaces it.
        self.answers = {"minimal": refusal("'high'")}
        (found,), _ = self.detect(
            row("same"), previous=[row("same", capabilities=known)]
        )
        self.assertEqual(
            found, known | {"reasoning_efforts": ["high"], "reasoning": True}
        )

    def test_deployments_that_cannot_be_served_are_left_alone(self):
        found, warnings = self.detect(row("embeddings", responses=False))

        self.assertEqual((found, warnings), ([None], []))
        self.assertEqual(self.catalog_requests, [])


EFFORTS = {"reasoning", "reasoning_efforts"}


class RequestTests(unittest.TestCase):
    """Sends real requests to a server on this machine."""

    @override
    def setUp(self):
        self.received: list[tuple[str, str | None]] = []
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                test.received.append((self.path, self.headers["api-key"]))
                self.rfile.read(int(self.headers["Content-Length"]))
                status, content = {
                    "/refused": (400, b'{"error": {"code": "x"}}'),
                    "/text": (200, b"<html>"),
                    "/moved": (302, b"{}"),
                }[self.path]
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            do_GET = do_POST

            @override
            def log_message(self, *_: Any) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        thread = threading.Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def test_errors_and_other_content_are_answers(self):
        refused = capabilities._post(f"{self.url}/refused", {}, KEY)
        self.assertEqual(refused, Reply(400, {"error": {"code": "x"}}))
        self.assertEqual(capabilities._post(f"{self.url}/text", {}), Reply(200, None))
        self.assertEqual(self.received, [("/refused", KEY), ("/text", None)])

    def test_the_key_does_not_follow_a_redirect(self):
        self.assertEqual(capabilities._post(f"{self.url}/moved", {}, KEY).status, 302)
        self.assertEqual(self.received, [("/moved", KEY)])

    def test_no_answer_is_reported_without_details(self):
        with (
            mock.patch("urllib.request.OpenerDirector.open", side_effect=TimeoutError),
            self.assertRaisesRegex(Undetected, "no answer"),
        ):
            capabilities._post(self.url, {}, KEY)


if __name__ == "__main__":
    unittest.main()
