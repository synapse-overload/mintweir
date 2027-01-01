"""The setup command: flags, terminal screens, and what both of them configure."""

import asyncio
import contextlib
from datetime import UTC, datetime
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
from typing import Any, override
import unittest
from unittest import mock

from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.styles import default_ui_style, merge_styles

from mintweir.cli import foundry as foundry_cli
from mintweir.cli import proxy as proxy_cli
from mintweir.foundry import account as foundry_account
from mintweir.foundry import azure, capabilities
from mintweir.foundry import firewall as foundry_firewall
from mintweir.foundry import login as foundry_login
from mintweir.foundry.azure import FoundryError
from mintweir.proxy import address
from mintweir.proxy import config as proxy_config
from mintweir.proxy import credentials as proxy_credentials
from mintweir.proxy import run as proxy_run
from mintweir.setup import apply as setup_apply
from mintweir.setup import command, screens
from mintweir.setup.plan import Plan
from mintweir.shared import paths, settings
from mintweir.shared import snapshot as deployment_snapshot
from mintweir.shared.upstream_credentials import responses_endpoint

SUB = "12345678-1234-1234-1234-123456789abc"
OTHER_SUB = "01234567-1234-1234-1234-123456789abc"
KEYS = {"key1": "test-secret-one", "key2": "test-secret-two"}
ENDPOINT = "https://my-foundry.openai.azure.com/openai/v1"
MY_IP = "8.8.8.8"

ACCOUNT = ("--subscription", SUB, "--resource-group", "rg", "--name", "my-foundry")

ENTER, TAB, DOWN, CANCEL = "\r", "\t", "\x1b[B", "\x1b[C\r"
# Take the highlighted entry of a list.
PICK = ENTER
# Leave the text field, then press the button.
ACCEPT = ENTER + ENTER


def free_port():
    with socket.socket() as server:
        server.bind((address.HOST, 0))
        return server.getsockname()[1]


class FakeAzure:
    """Two subscriptions; the first holds two accounts and another resource."""

    def __init__(self):
        self.subscriptions = [("Dev", SUB), ("Production", OTHER_SUB)]
        self.accounts = [("my-foundry", "AIServices"), ("other", "OpenAI")]
        self.rules = [{"value": "9.9.9.9"}]
        self.signed_in = True
        self.sent: list[tuple[str, str]] = []

    def __call__(self, method, path, api_version, *, body=None, **_):
        self.sent.append((method, path))
        if not self.signed_in:
            raise foundry_login.SignInRequired

        if path == "/subscriptions":
            return self.page(
                {"subscriptionId": value, "displayName": name, "state": "Enabled"}
                for name, value in self.subscriptions
            )

        match method, path.rpartition("/")[2]:
            case "GET", "accounts":
                entries = [*self.accounts, ("speech", "SpeechServices")]
                return self.page(
                    {"id": self.account_id(name), "name": name, "kind": kind}
                    for name, kind in entries
                )
            case "GET", "deployments":
                model = {"name": "test-model", "format": "OpenAI"}
                properties = {
                    "provisioningState": "Succeeded",
                    "model": model,
                    "capabilities": {"responses": "true"},
                }
                return self.page([{"name": "astra", "properties": properties}])
            case "POST", "listKeys":
                return KEYS
            case "GET", name:
                return self.account(name)
            case "PATCH", _:
                self.rules = body["properties"]["networkAcls"]["ipRules"]
                return None
        raise AssertionError((method, path))

    @staticmethod
    def page(rows):
        return {"value": list(rows)}

    @staticmethod
    def account_id(name):
        return (
            f"/subscriptions/{SUB}/resourceGroups/rg/providers/"
            f"Microsoft.CognitiveServices/accounts/{name}"
        )

    def account(self, name):
        acl = {"defaultAction": "Deny", "ipRules": list(self.rules)}
        return {
            "id": self.account_id(name),
            "properties": {
                "customSubDomainName": name,
                "networkAcls": acl,
                "provisioningState": "Succeeded",
            },
        }

    @property
    def writes(self):
        return [path for method, path in self.sent if method in ("PATCH", "PUT")]


class SetupTestCase(unittest.TestCase):
    @override
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.enterContext(
            mock.patch.object(paths, "state_root", return_value=self.state)
        )
        self.azure = FakeAzure()
        self.enterContext(mock.patch.object(azure, "request", side_effect=self.azure))
        self.enterContext(
            mock.patch.object(azure, "egress_ip", side_effect=lambda value=None: MY_IP)
        )
        # Detection has tests of its own; here it finds nothing.
        self.detect = self.enterContext(
            mock.patch.object(capabilities, "detect", return_value=[])
        )
        self.wait = self.enterContext(
            mock.patch.object(capabilities, "wait_until_admitted")
        )
        self.port = free_port()

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = foundry_cli.main(["setup", *args])
        for key in KEYS.values():
            self.assertNotIn(key, output.getvalue())
        return status, output.getvalue()

    def credentials(self) -> dict[str, Any]:
        text = foundry_account.credentials_path().read_text(encoding="utf-8")
        data: dict[str, Any] = json.loads(text)
        return data

    def assert_configured(self, name="my-foundry"):
        saved = self.credentials()
        self.assertEqual(saved["target"]["name"], name)
        self.assertEqual(saved["api_key"], KEYS["key1"])
        self.assertEqual(settings.saved_port(), self.port)
        self.assertTrue(
            proxy_credentials.proxy_key(
                proxy_credentials.default_key_path()
            ).startswith("sk-")
        )

        # Everything the proxy needs in order to start is there.
        config, _ = proxy_config.prepare_proxy(None)
        self.assertEqual([r["model_name"] for r in config["model_list"]], ["astra"])

    def assert_nothing_saved(self):
        self.assertFalse(foundry_account.credentials_path().exists())
        self.assertFalse(settings.settings_path().exists())
        self.assertFalse(proxy_credentials.default_key_path().exists())
        self.assertEqual(self.azure.writes, [])


class FlagTests(SetupTestCase):
    def flags(self, firewall="keep"):
        port = str(self.port)
        return "--non-interactive", *ACCOUNT, "--port", port, "--firewall", firewall

    def test_flags_configure_everything_and_can_be_repeated(self):
        for _ in range(2):
            status, output = self.cli(*self.flags())

            self.assertEqual(status, 0, output)
            self.assert_configured()
            self.assertIn(f"127.0.0.1:{self.port}/v1", output)
            self.assertIn(str(self.state), output)
            self.assertIn(".secrets/proxy.key", output)
            self.assertTrue((self.state / ".secrets/proxy.key").is_file())
            self.assertEqual(self.azure.writes, [])

    def test_every_missing_flag_is_named_at_once(self):
        status, output = self.cli("--non-interactive", "--name", "my-foundry")

        self.assertEqual(status, 1)
        self.assertIn("--subscription, --resource-group, --firewall, --port", output)
        self.assert_nothing_saved()

    def test_questions_need_a_terminal(self):
        status, output = self.cli()

        self.assertEqual(status, 1)
        self.assertIn("--non-interactive", output)
        self.assert_nothing_saved()

    def test_the_firewall_changes_only_on_request_and_keeps_other_rules(self):
        status, output = self.cli(*self.flags("update"))

        self.assertEqual(status, 0, output)
        self.assertEqual(self.azure.rules, [{"value": "9.9.9.9"}, {"value": MY_IP}])

    def test_models_are_asked_again_once_the_firewall_admits_this_machine(self):
        def detect(deployments, endpoint, key, previous):
            self.assertEqual(responses_endpoint(endpoint), ENDPOINT)
            self.assertEqual(key, KEYS["key1"])
            if {"value": MY_IP} not in self.azure.rules:
                return ["refused by the firewall"]
            deployments["astra"]["capabilities"] = {"reasoning_efforts": ["low", "max"]}
            return ["something else"]

        self.detect.side_effect = detect
        status, output = self.cli(*self.flags("update"))

        self.assertEqual(status, 0, output)
        self.assertEqual(self.detect.call_count, 2)
        self.wait.assert_called_once_with(mock.ANY, KEYS["key1"], "astra")
        self.assertIn("  astra: effort low/max\n", output)
        self.assertIn("Warning: something else", output)
        # The first refusal was expected, so it is not worth a warning.
        self.assertNotIn("refused by the firewall", output)

        snapshot = deployment_snapshot.load_snapshot(self.state, ENDPOINT)
        assert snapshot is not None
        self.assertEqual(
            snapshot["deployments"]["astra"]["capabilities"],
            {"reasoning_efforts": ["low", "max"]},
        )

    def test_an_earlier_address_can_be_replaced(self):
        status, output = self.cli(*self.flags("update"), "--old-ip", "9.9.9.9")

        self.assertEqual(status, 0, output)
        self.assertEqual(self.azure.rules, [{"value": MY_IP}])

        status, output = self.cli(*self.flags("keep"), "--old-ip", "9.9.9.9")
        self.assertEqual(status, 1)
        self.assertIn("--firewall update", output)

    def test_a_firewall_failure_keeps_the_rest_and_says_what_to_run(self):
        with mock.patch.object(
            foundry_firewall, "update", side_effect=FoundryError("refused")
        ):
            status, output = self.cli(*self.flags("update"))

        self.assertEqual(status, 1)
        self.assertIn("mintweir firewall --keep-existing", output)
        self.assertIn("refused", output)
        self.assert_configured()

    def test_a_busy_or_invalid_port_stops_before_anything_is_saved(self):
        with socket.socket() as other:
            other.bind((address.HOST, self.port))
            other.listen()
            status, output = self.cli(*self.flags())

        self.assertEqual(status, 1)
        self.assertIn("not available", output)
        self.assert_nothing_saved()

        for port in ("0", "65536", "http"):
            status, output = self.cli("--port", port)
            self.assertEqual(status, 2)
            self.assertIn("--port", output)

    def test_the_port_of_the_running_proxy_can_be_kept(self):
        settings.save(port=self.port)

        with socket.socket() as running:
            running.bind((address.HOST, self.port))
            running.listen()
            status, output = self.cli(*self.flags())

        self.assertEqual(status, 0, output)

    def test_the_commands_use_the_saved_port(self):
        settings.save(port=self.port)

        with mock.patch.object(proxy_run, "start", return_value=0) as start:
            self.assertEqual(proxy_cli.main([]), 0)
            self.assertEqual(start.call_args.args[0].port, self.port)
            self.assertEqual(proxy_cli.main(["start", "--port", "4999"]), 0)
            self.assertEqual(start.call_args.args[0].port, 4999)

            for text in ("not json", "[]", '{"port": "4000"}', '{"port": 0}'):
                settings.settings_path().write_text(text, encoding="utf-8")
                errors = io.StringIO()
                with self.subTest(text=text), contextlib.redirect_stderr(errors):
                    self.assertEqual(proxy_cli.main([]), 2)
                self.assertIn("mintweir setup", errors.getvalue())

        # Setup itself repairs the file.
        self.assertEqual(self.cli(*self.flags())[0], 0)
        self.assertEqual(settings.saved_port(), self.port)

    def test_a_damaged_proxy_key_is_reported(self):
        path = proxy_credentials.default_key_path()
        path.parent.mkdir(parents=True)
        path.write_text("broken", encoding="ascii")

        status, output = self.cli(*self.flags())

        self.assertEqual(status, 1)
        self.assertIn("Invalid local proxy key", output)


class OfflineTests(SetupTestCase):
    @override
    def setUp(self):
        super().setUp()
        self.key_file = self.root / "key"
        self.key_file.write_text(KEYS["key1"] + "\n", encoding="utf-8")
        self.snapshot = self.root / "snapshot.json"
        row = {
            "name": "astra",
            "state": "Succeeded",
            "model": "test-model",
            "format": "OpenAI",
            "responses": True,
            "limits": {"tpm": 1000},
        }
        document = {
            "schema": deployment_snapshot.SNAPSHOT_SCHEMA,
            "endpoint": ENDPOINT,
            "account": "elsewhere",
            "synced_at": datetime.now(UTC).isoformat(),
            "deployments": {"astra": row},
        }
        self.snapshot.write_text(json.dumps(document), encoding="utf-8")

    def flags(self, *, endpoint=ENDPOINT, key="", snapshot=None):
        return (
            *("--endpoint", endpoint),
            *("--key-file", key or str(self.key_file)),
            *("--snapshot", str(snapshot or self.snapshot)),
            *("--port", str(self.port)),
        )

    def assert_offline_configured(self):
        saved = self.credentials()
        self.assertEqual(saved, {"endpoint": ENDPOINT, "api_key": KEYS["key1"]})
        config, _ = proxy_config.prepare_proxy(None)
        self.assertEqual([r["model_name"] for r in config["model_list"]], ["astra"])
        self.assertEqual(self.azure.sent, [])

    def test_files_configure_the_proxy_without_contacting_azure(self):
        status, output = self.cli(*self.flags())

        self.assertEqual(status, 0, output)
        self.assert_offline_configured()

    def test_the_key_can_come_from_standard_input(self):
        with mock.patch.object(sys, "stdin", io.StringIO(KEYS["key1"] + "\n")):
            status, output = self.cli(*self.flags(key="-"))

        self.assertEqual(status, 0, output)
        self.assert_offline_configured()

    def test_unusable_files_leave_nothing_behind(self):
        self.root.joinpath("two").write_text("two words", encoding="utf-8")
        broken = self.root / "broken.json"
        broken.write_text("{}", encoding="utf-8")

        for flags in (
            self.flags(endpoint="https://other.openai.azure.com"),
            self.flags(endpoint="http://my-foundry.openai.azure.com"),
            self.flags(snapshot=broken),
            self.flags(snapshot=self.root / "absent"),
            self.flags(key=str(self.root / "two")),
            self.flags(key=str(self.root / "absent")),
        ):
            with self.subTest(flags=flags):
                self.assertEqual(self.cli(*flags)[0], 1)
                self.assert_nothing_saved()

    def test_flags_must_be_complete_and_not_mixed(self):
        status, output = self.cli("--endpoint", ENDPOINT)
        self.assertEqual(status, 1)
        self.assertIn("--key-file, --snapshot, --port", output)

        status, output = self.cli(*self.flags(), "--name", "my-foundry")
        self.assertEqual(status, 1)
        self.assertIn("--name cannot be combined", output)


class ScreenTests(SetupTestCase):
    """The real dialogs, driven by key presses."""

    def press(self, answers, *flags):
        """Run setup, giving each screen its keys as it appears.

        A screen without an answer fails instead of waiting, and so does an
        answer without a screen.
        """
        remaining = list(answers)
        run = Application.run

        def give_up(application):
            """Fail if a screen refuses its answer, such as a port just taken."""
            late = TimeoutError("the screen still waits for an answer")
            asyncio.get_running_loop().call_later(
                20, lambda: application.exit(exception=late)
            )

        def answer_and_run(application, *args, **options):
            self.assertTrue(remaining, "an unexpected screen appeared")
            pipe.send_text(remaining.pop(0))
            application.pre_run_callables.append(lambda: give_up(application))
            return run(application, *args, **options)

        terminal = mock.Mock(isatty=lambda: True)
        with (
            mock.patch.object(
                command, "sys", mock.Mock(stdin=terminal, stdout=terminal)
            ),
            mock.patch.object(Application, "run", answer_and_run),
            create_pipe_input() as pipe,
            create_app_session(input=pipe, output=DummyOutput()),
        ):
            result = self.cli(*flags)

        self.assertEqual(remaining, [])
        return result

    @property
    def type_port(self):
        """Clear the suggested port, type this test's, and go on."""
        return f"\x01\x0b{self.port}{ACCEPT}"

    def test_every_question_is_answered_by_keys(self):
        keys = PICK, DOWN + PICK, self.type_port, ENTER, ENTER

        status, output = self.press(keys)

        self.assertEqual(status, 0, output)
        self.assert_configured("other")
        self.assertEqual(self.azure.rules, [{"value": "9.9.9.9"}, {"value": MY_IP}])

    def test_a_single_choice_or_an_admitted_address_is_not_asked(self):
        self.azure.subscriptions.pop()
        self.azure.accounts.pop()
        self.azure.rules = [{"value": "8.8.8.0/24"}]

        status, output = self.press([self.type_port, ENTER])

        self.assertEqual(status, 0, output)
        self.assert_configured()
        self.assertEqual(self.azure.writes, [])

    def test_flags_answer_their_questions(self):
        flags = (*ACCOUNT, "--port", str(self.port), "--firewall", "keep")

        status, output = self.press([ENTER], *flags)

        self.assertEqual(status, 0, output)
        self.assert_configured()

        status, output = self.press([ENTER], *ACCOUNT[:2], *ACCOUNT[4:], *flags[6:])
        self.assertEqual(status, 0, output)

    def test_leaving_any_screen_changes_nothing(self):
        leave = TAB + TAB + ENTER
        for keys in (
            [leave],
            [PICK, leave],
            [PICK, PICK, leave],
            [PICK, PICK, self.type_port, ENTER, CANCEL],
        ):
            with self.subTest(keys=keys):
                status, output = self.press(keys)

                self.assertEqual(status, 0, output)
                self.assertIn("cancelled", output)
                self.assert_nothing_saved()

    def test_ctrl_c_leaves_any_screen_and_changes_nothing(self):
        ctrl_c = "\x03"
        for keys in (
            [ctrl_c],
            [PICK, ctrl_c],
            [PICK, PICK, ctrl_c],
            [PICK, PICK, self.type_port, ctrl_c],
            [PICK, PICK, self.type_port, ENTER, ctrl_c],
        ):
            with self.subTest(keys=keys):
                # A second key, so that a screen that ignores the first ends as well.
                status, output = self.press([*keys[:-1], keys[-1] + ENTER + ENTER])

                self.assertEqual(status, 0, output)
                self.assertIn("cancelled", output)
                self.assert_nothing_saved()

    def test_declining_the_firewall_question_still_configures_the_rest(self):
        keys = PICK, PICK, self.type_port, CANCEL, ENTER

        status, output = self.press(keys)

        self.assertEqual(status, 0, output)
        self.assert_configured()
        self.assertEqual(self.azure.writes, [])

    def test_a_missing_sign_in_is_offered_first(self):
        self.azure.signed_in = False
        self.azure.subscriptions.pop()
        self.azure.accounts.pop()

        def login(args):
            self.assertEqual(args.method, "browser")
            self.azure.signed_in = True

        with mock.patch.object(foundry_login, "login", side_effect=login):
            status, output = self.press([DOWN + PICK, self.type_port, ENTER, ENTER])

        self.assertEqual(status, 0, output)
        self.assert_configured()

    def test_an_empty_subscription_or_sign_in_says_what_to_do(self):
        self.azure.accounts = []
        status, output = self.press([PICK])
        self.assertEqual(status, 1)
        self.assertIn("mintweir deploy", output)

        self.azure.subscriptions = []
        status, output = self.press([])
        self.assertEqual(status, 1)
        self.assertIn("mintweir login --tenant", output)

    def test_an_unknown_public_address_skips_the_firewall(self):
        refused = FoundryError("offline")

        with mock.patch.object(azure, "egress_ip", side_effect=refused):
            status, output = self.press([PICK, PICK, self.type_port, ENTER])

        self.assertEqual(status, 0, output)
        self.assertIn("skipping the firewall", output)
        self.assertEqual(self.azure.writes, [])


class SharedSetupTests(SetupTestCase):
    """What the part that is still root does after the other one."""

    def set_up_as_root(self, outcome):
        def run_as(account, action):
            self.assertEqual(account, "mintweir-admin")
            return action()

        with (
            mock.patch.object(command.privileges, "to_give_up", return_value=True),
            mock.patch.object(command.privileges, "run_as", run_as),
            mock.patch.object(command, "_configure", side_effect=outcome),
            mock.patch.object(command.settings, "saved_port", return_value=4100),
            mock.patch.object(command, "report") as report,
        ):
            status, output = self.cli("--non-interactive")
        return status, output, report

    def test_the_service_starts_after_success_only(self):
        status, _, report = self.set_up_as_root([True])
        self.assertEqual(status, 0)
        report.assert_called_once_with(4100)

        for outcome, expected in ([False], 0), (FoundryError("no"), 1):
            status, _, report = self.set_up_as_root(outcome)
            self.assertEqual(status, expected)
            report.assert_not_called()

    def test_a_firewall_that_cannot_be_changed_does_not_stop_the_service(self):
        failure = setup_apply.FirewallNotChanged("Everything except the Azure firewall")
        status, output, report = self.set_up_as_root(failure)

        self.assertEqual(status, 1)
        self.assertIn("Everything except the Azure firewall", output)
        report.assert_called_once_with(4100)


class LookTests(unittest.TestCase):
    """What the user sees while answering."""

    OPTIONS = (("a", "First"), ("b", "The second, longer one"), ("c", "Third"))

    def show(self, keys, ask):
        """Run a screen; returns its answer and the lines of its last picture.

        A line is a list of (character, foreground, background). Each key waits for
        the picture before it, because keys that arrive together share one.
        """
        remaining = list(keys)
        pictures = []
        style = merge_styles([default_ui_style(), screens.STYLE])
        run = Application.run

        def draw(application):
            screen = application.renderer.last_rendered_screen
            if screen is None:
                return  # The screen was answered and is gone.

            lines = []
            size = application.output.get_size()
            for y in range(size.rows):
                cells = [screen.data_buffer[y][x] for x in range(size.columns)]
                looks = [style.get_attrs_for_style_str(cell.style) for cell in cells]
                lines.append(
                    [
                        (cell.char, look.color, look.bgcolor)
                        for cell, look in zip(cells, looks, strict=True)
                    ]
                )
            pictures.append(lines)
            if remaining:
                pipe.send_text(remaining.pop(0))

        def watch_and_run(application, *args, **options):
            application.after_render += draw
            return run(application, *args, **options)

        with (
            mock.patch.object(Application, "run", watch_and_run),
            create_pipe_input() as pipe,
            create_app_session(input=pipe, output=DummyOutput()),
        ):
            answer = ask()
        return answer, pictures[-1]

    def choose(self, keys):
        return self.show(keys, lambda: screens._choose("Which?", self.OPTIONS, "a"))

    @staticmethod
    def background(lines, text):
        """Return the colors behind a text."""
        for line in lines:
            characters = "".join(character for character, _, _ in line)
            if (start := characters.find(text)) >= 0:
                colors = [background for _, _, background in line]
                return set(colors[start : start + len(text)])
        raise AssertionError(f"{text} is not shown")

    def test_the_highlighted_entry_is_the_answer(self):
        for keys, answer in (
            ([ENTER], "a"),
            ([DOWN, ENTER], "b"),
            ([DOWN, DOWN, ENTER], "c"),
            ([DOWN, TAB, ENTER], "b"),
        ):
            with self.subTest(keys=keys):
                self.assertEqual(self.choose(keys)[0], answer)

    def test_the_highlighted_entry_is_a_bar_of_its_own_color(self):
        _, lines = self.choose([DOWN, ENTER])

        bar = self.background(lines, "(*) The second, longer one ")
        self.assertEqual(len(bar), 1)
        self.assertNotEqual(bar, self.background(lines, "( ) First"))
        self.assertNotEqual(bar, self.background(lines, "( ) Third"))

    def test_the_bar_moves_to_the_button_with_the_focus(self):
        _, listed = self.choose([DOWN, ENTER])
        _, pressed = self.choose([DOWN, TAB, ENTER])

        entry, focus = "(*) The second", self.background(listed, "(*) The second")
        self.assertEqual(self.background(pressed, "Next"), focus)
        self.assertNotEqual(self.background(pressed, entry), focus)
        # The choice can still be seen.
        self.assertNotEqual(
            self.background(pressed, entry), self.background(pressed, "( ) Third")
        )

    def test_buttons_are_blocks_without_brackets(self):
        def confirm():
            target = foundry_account.Target(SUB, "rg", "my-foundry")
            screens._confirm(Plan(target, 4100, update_firewall=False))

        for _, lines in (self.choose([TAB, ENTER]), self.show([ENTER], confirm)):
            brackets = [
                (foreground, background)
                for line in lines
                for character, foreground, background in line
                if character in "<>"
            ]
            self.assertEqual(len(brackets), 4)
            for foreground, background in brackets:
                self.assertEqual(foreground, background)


if __name__ == "__main__":
    unittest.main()
