"""The app that the Windows installer sets up, without installing anything."""

import contextlib
import io
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import override
import unittest
from unittest.mock import Mock, patch
import uuid

from mintweir import cli
from mintweir.foundry.account import Target
from mintweir.foundry.azure import FoundryError
from mintweir.proxy import address, credentials, windows_app
from mintweir.proxy import process as proxy_process
from mintweir.proxy.supervisor import State
from mintweir.setup import apply as setup_apply
from mintweir.setup.plan import Plan, check_port
from mintweir.shared import paths, settings, system_state
from mintweir.shared.upstream_credentials import BASE_VAR, KEY_VAR

KEY = "made-up-upstream-key"
STAND_IN = "import sys; print('serving', flush=True); sys.stdin.read()"


class AppTestCase(unittest.TestCase):
    """An installed app, with its program and its state in temporary directories."""

    @override
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state, self.program = root / "state", root / "program"
        self.program.mkdir()
        (self.program / windows_app.MARKER).touch()

        self.enterContext(patch.dict(os.environ))
        for name in (paths.STATE_VARIABLE, paths.RUNTIME_VARIABLE, BASE_VAR, KEY_VAR):
            os.environ.pop(name, None)
        self.enterContext(patch.object(paths, "state_root", return_value=self.state))
        self.enterContext(patch.object(windows_app, "WINDOWS", True))
        self.enterContext(
            patch.object(windows_app, "program", return_value=self.program)
        )
        self.registered = self.enterContext(patch.object(windows_app, "register"))
        self.port = address.launch_port(0)

    def set_up(self):
        """Save what "mintweir setup" saves."""
        secrets = self.state / ".secrets"
        secrets.mkdir(parents=True)
        document = {"endpoint": "https://my-foundry.openai.azure.com", "api_key": KEY}
        (secrets / "foundry.json").write_text(json.dumps(document), encoding="utf-8")
        credentials.proxy_key(credentials.default_key_path(), create=True)
        settings.save(port=self.port)

    def log(self):
        return (paths.logs() / "proxy.log").read_text(encoding="utf-8")


class AvailabilityTests(AppTestCase):
    def test_the_installed_app_is_available(self):
        self.assertTrue(windows_app.available())

    def test_available_needs_the_marker_and_the_default_state(self):
        with patch.dict(os.environ, {paths.STATE_VARIABLE: str(self.state)}):
            self.assertFalse(windows_app.available())
        with patch.object(windows_app, "WINDOWS", False):
            self.assertFalse(windows_app.available())

        (self.program / windows_app.MARKER).unlink()
        self.assertFalse(windows_app.available())


class RunningAppTests(AppTestCase):
    """``run_app`` in a thread, with a small process in place of LiteLLM."""

    @override
    def setUp(self):
        super().setUp()
        self.servers = []
        self.threads = []
        self.enterContext(patch.object(windows_app, "launch", self.launch))
        self.enterContext(patch.object(windows_app, "get_json", return_value={}))
        self.enterContext(patch.object(windows_app, "prepare_proxy", self.prepare))
        self.enterContext(patch.object(windows_app, "spawn_server", self.spawn))
        self.problem = None
        self.addCleanup(self.end)

    def end(self):
        windows_app.stop()
        for thread in self.threads:
            thread.join(10)

    def launch(self):
        thread = threading.Thread(target=windows_app.run_app)
        thread.start()
        self.threads.append(thread)
        return Mock(poll=lambda: None if thread.is_alive() else 1)

    def prepare(self, _):
        if self.problem:
            raise ValueError(self.problem)
        return {"model_list": []}, {**os.environ, "AZURE_API_KEY": KEY}

    def spawn(self, listener, config, port, environment, **options):
        self.assertTrue(config.is_file())
        self.assertEqual(listener.getsockname(), (address.HOST, port))
        process = subprocess.Popen(
            proxy_process.python_command(STAND_IN),
            env=environment,
            stdin=subprocess.PIPE,
            **options,
        )
        self.servers.append(process)
        return process

    def running(self) -> State:
        state = windows_app.status()
        assert state is not None
        return state

    def assert_taken(self, port):
        with self.assertRaises(ValueError):
            address.launch_port(port)

    def test_start_and_stop(self):
        self.set_up()

        windows_app.start()

        state = self.running()
        self.assertEqual((state.port, state.running), (self.port, True))
        self.assertTrue(windows_app.holds_port())
        self.assert_taken(self.port)

        self.assertTrue(windows_app.stop())
        self.assertIsNone(windows_app.status())
        self.assertFalse(windows_app.holds_port())
        self.assertFalse(windows_app.stop())
        self.assertEqual(address.launch_port(self.port), self.port)

    def test_starting_also_starts_it_at_the_next_sign_in(self):
        """An app that was removed and installed again has lost its entry."""
        self.set_up()

        windows_app.start()

        self.registered.assert_called_once_with()

    def test_an_unexpected_error_is_logged(self):
        self.set_up()
        with patch.object(
            windows_app, "open_listener", side_effect=RuntimeError("odd")
        ):
            self.assertEqual(windows_app.run_app(), 1)

        self.assertIn("RuntimeError: odd", self.log())

    def test_an_app_that_cannot_have_its_pipe_says_so(self):
        self.set_up()
        with patch.object(
            windows_app.control, "Control", side_effect=PermissionError("taken")
        ):
            self.assertEqual(windows_app.run_app(), 0)

        self.assertIn("taken", self.log())

    def test_starting_twice_keeps_the_first(self):
        self.set_up()
        windows_app.start()
        windows_app.start()

        self.assertEqual(len(self.threads), 1)

    def test_a_second_app_refuses_to_run(self):
        self.set_up()
        windows_app.start()

        self.assertEqual(windows_app.run_app(), 0)

        self.assertTrue(self.running().running)

    def test_the_app_exits_without_credentials(self):
        self.assertEqual(windows_app.run_app(), 0)

        self.assertEqual(self.servers, [])

    def test_starting_before_setup_is_refused(self):
        with self.assertRaisesRegex(OSError, "mintweir setup"):
            windows_app.start()

    def test_a_taken_port_is_logged_and_ends_the_app(self):
        self.set_up()
        with socket.create_server((address.HOST, self.port)):
            self.assertEqual(windows_app.run_app(), 1)
            with self.assertRaisesRegex(OSError, str(self.port)) as refused:
                windows_app.start()

        self.assertIn(str(self.port), self.log())
        self.assertIn("proxy.log", str(refused.exception))
        self.assertIsNone(windows_app.status())

    def test_damaged_settings_are_logged_and_end_the_app(self):
        self.set_up()
        settings.settings_path().write_text("{", encoding="utf-8")

        self.assertEqual(windows_app.run_app(), 1)

        self.assertIn("Invalid settings", self.log())

    def test_a_proxy_that_cannot_start_is_reported_and_keeps_the_port(self):
        self.set_up()
        self.problem = "Invalid Foundry credentials."

        with self.assertRaisesRegex(OSError, "Invalid Foundry credentials"):
            windows_app.start()

        self.assertFalse(self.running().running)
        self.assert_taken(self.port)

    def test_restart_with_the_same_port_keeps_the_listener(self):
        self.set_up()
        windows_app.start()

        self.assertTrue(windows_app.restart(self.port))

        self.assertEqual((len(self.threads), len(self.servers)), (1, 2))
        self.assertIsNotNone(self.servers[0].poll())
        self.registered.assert_called_with()

    def test_restart_with_another_port_moves_the_app(self):
        self.set_up()
        windows_app.start()
        old, new = self.port, address.launch_port(0)
        settings.save(port=new)

        self.assertTrue(windows_app.restart(new))

        self.assertEqual(self.running().port, new)
        self.assertEqual(address.launch_port(old), old)

    def test_restart_starts_an_app_that_does_not_run(self):
        self.set_up()

        self.assertTrue(windows_app.restart(self.port))

        self.assertTrue(self.running().running)

    def test_restart_does_nothing_without_the_app(self):
        with patch.object(windows_app, "available", return_value=False):
            self.assertFalse(windows_app.restart(self.port))
        self.registered.assert_not_called()

    def test_the_terminal_cannot_change_what_the_app_uses(self):
        self.set_up()
        os.environ.update({BASE_VAR: "https://other.example", KEY_VAR: "other"})

        windows_app.start()

        self.assertNotIn(BASE_VAR, os.environ)
        self.assertNotIn(KEY_VAR, os.environ)

    def test_the_log_has_the_output_of_the_server_and_no_key(self):
        self.set_up()
        windows_app.start()
        deadline = time.monotonic() + 10
        while "serving" not in self.log() and time.monotonic() < deadline:
            time.sleep(0.02)

        self.assertIn("serving", self.log())
        self.assertNotIn(KEY, self.log())
        token = credentials.proxy_key(credentials.default_key_path())
        self.assertNotIn(token, self.log())


class ProgramTests(AppTestCase):
    """The app in a process of its own, as Windows starts it."""

    PROGRAM = """
import runpy, sys
from pathlib import Path
from mintweir.shared import paths

state = Path(sys.argv[1])
paths.state_root = lambda: state
sys.argv[1:] = ["run"]
runpy.run_module("mintweir.proxy.windows_app", run_name="__main__")
"""

    def test_its_own_messages_reach_the_log(self):
        self.set_up()
        with socket.create_server((address.HOST, self.port)):
            result = subprocess.run(
                [*proxy_process.python_command(self.PROGRAM), str(self.state)],
                capture_output=True,
                text=True,
                check=False,
            )

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(
            f"Cannot bind the managed proxy to 127.0.0.1:{self.port}", self.log()
        )


class ReadinessTests(AppTestCase):
    """``start`` returns once the proxy answers, and only asks the app's own port."""

    @override
    def setUp(self):
        super().setUp()
        self.set_up()
        self.enterContext(patch.object(time, "sleep"))

    def states(self, *states):
        return patch.object(windows_app, "status", side_effect=states)

    def test_the_key_is_only_sent_while_the_app_has_the_port(self):
        loading = State(self.port, False, None, 0, None)
        ready = State(self.port, True, 1.0, 0, None)
        attempts = [TimeoutError(), ValueError("HTTP 503"), {"deployments": {}}]
        with (
            self.states(loading, ready, ready, ready),
            patch.object(windows_app, "get_json", side_effect=attempts) as get,
        ):
            windows_app._wait_for_answer()

        self.assertEqual(get.call_count, 3)

    def test_an_app_that_ends_is_reported_with_its_log(self):
        with (
            self.states(None),
            patch.object(windows_app, "get_json") as get,
            self.assertRaisesRegex(OSError, r"proxy\.log"),
        ):
            windows_app._wait_for_answer()
        get.assert_not_called()

    def test_waiting_ends_after_five_minutes(self):
        with (
            patch.object(
                windows_app,
                "status",
                return_value=State(self.port, True, 1.0, 0, None),
            ),
            patch.object(windows_app, "get_json", side_effect=TimeoutError),
            patch.object(time, "monotonic", side_effect=[0, 1, 301]),
            self.assertRaisesRegex(OSError, "5 minutes"),
        ):
            windows_app._wait_for_answer()


class LogTests(unittest.TestCase):
    @override
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "a.log"
        self.handler = windows_app.LogFile(self.path)
        self.addCleanup(self.handler.close)

    def write(self, text):
        self.handler.emit(logging.makeLogRecord({"msg": text}))

    def test_the_log_rotates(self):
        self.assertEqual(self.handler.maxBytes, 5 * 1024 * 1024)
        self.assertEqual(self.handler.backupCount, 3)
        self.handler.maxBytes = 100

        for _ in range(20):
            self.write("x" * 60)

        self.assertEqual(len(list(self.path.parent.iterdir())), 4)

    def test_someone_reading_the_log_does_not_stop_it(self):
        self.handler.maxBytes = 100
        self.write("x" * 90)

        # Windows cannot rename a file that another program has open.
        with self.path.open(encoding="utf-8"):
            self.write("still written")

        self.assertIn("still written", self.everything())

    def everything(self):
        return "".join(
            path.read_text(encoding="utf-8") for path in self.path.parent.iterdir()
        )

    @unittest.skipUnless(os.name == "nt", "elsewhere, an open file can be renamed")
    def test_someone_reading_the_log_loses_no_older_one(self):
        self.handler.maxBytes = 100
        for number in range(4):
            self.write(f"file {number} " + "x" * 90)

        with self.path.open(encoding="utf-8"):
            for number in range(10):
                self.write(f"line {number}")

        text = self.everything()
        for number in range(1, 4):
            self.assertIn(f"file {number} ", text)
        self.assertIn("line 9", text)


if sys.platform == "win32":
    import winreg

    class SignInTests(unittest.TestCase):
        @override
        def setUp(self):
            self.key = rf"Software\MintWeirTests-{uuid.uuid4().hex}"
            self.enterContext(patch.object(windows_app, "RUN_KEY", self.key))
            winreg.CreateKey(winreg.HKEY_CURRENT_USER, self.key).Close()
            self.addCleanup(winreg.DeleteKey, winreg.HKEY_CURRENT_USER, self.key)

        def value(self):
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.key) as key:
                return winreg.QueryValueEx(key, "MintWeir")[0]

        def test_the_app_starts_at_sign_in(self):
            program = Path(r"C:\Users\Some One\AppData\Local\Programs\MintWeir")
            with patch.object(windows_app, "program", return_value=program):
                windows_app.register()
                windows_app.register()

            self.assertEqual(
                self.value(),
                f'"{program}\\pythonw.exe" -I -m mintweir.proxy.windows_app run',
            )
            windows_app.unregister()
            with self.assertRaises(FileNotFoundError):
                self.value()

        def test_unregister_without_a_value_is_fine(self):
            windows_app.unregister()


class CommandTests(AppTestCase):
    def run_command(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            status = cli.main(list(arguments))
        return status, output.getvalue(), errors.getvalue()

    def test_status_of_a_running_app(self):
        state = State(4100, True, time.time(), 2, None)
        with patch.object(windows_app, "status", return_value=state):
            status, output, _ = self.run_command("service", "status")

        self.assertEqual(status, 0)
        for text in ("running", "4100", "2", str(paths.logs() / "proxy.log")):
            self.assertIn(text, output)

    def test_status_of_an_app_that_waits_to_try_again(self):
        state = State(4100, False, None, 7, "The server ended with status 3.")
        with patch.object(windows_app, "status", return_value=state):
            status, output, _ = self.run_command("service", "status")

        self.assertEqual(status, 1)
        self.assertIn("starting", output)
        self.assertIn("status 3", output)

    def test_status_of_a_stopped_app(self):
        with patch.object(windows_app, "status", return_value=None):
            status, output, _ = self.run_command("service", "status")

        self.assertEqual(status, 1)
        self.assertIn("stopped", output)

    def test_commands_call_the_app(self):
        settings.save(port=4100)
        with (
            patch.object(windows_app, "start") as start,
            patch.object(windows_app, "stop", return_value=True) as stop,
            patch.object(windows_app, "reload") as reload,
        ):
            for name in ("start", "stop", "restart"):
                self.assertEqual(self.run_command("service", name)[0], 0)

        start.assert_called_once_with()
        stop.assert_called_once_with()
        reload.assert_called_once_with(4100)

    def test_without_the_app_the_commands_say_what_to_use(self):
        for shared, advice in ((False, "mintweir start"), (True, "sudo systemctl")):
            for name in ("start", "stop", "restart", "status"):
                with (
                    self.subTest(name, shared=shared),
                    patch.object(windows_app, "available", return_value=False),
                    patch.object(system_state, "in_use", return_value=shared),
                ):
                    status, _, errors = self.run_command("service", name)
                    self.assertEqual(status, 1)
                    self.assertIn(advice, errors)
                    self.assertEqual(errors.count("\n"), 1)

    def test_start_in_the_foreground_names_the_running_app(self):
        self.set_up()
        with patch.object(windows_app, "holds_port", return_value=True):
            status, _, errors = self.run_command("start")

        self.assertEqual(status, 1)
        self.assertIn("mintweir service stop", errors)


class SetupTests(AppTestCase):
    def test_setup_starts_the_app(self):
        with (
            patch.object(windows_app, "restart", return_value=True) as restart,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            setup_apply._start_app(4100)
            setup_apply._report(4100)

        restart.assert_called_once_with(4100)
        self.assertIn("http://127.0.0.1:4100/v1", output.getvalue())
        self.assertIn("mintweir configure", output.getvalue())
        self.assertNotIn("systemd", output.getvalue())

    def test_a_firewall_that_cannot_be_changed_does_not_stop_the_app(self):
        """The message then says that everything else is configured."""
        plan = Plan(Target("sub", "group", "account"), self.port, update_firewall=True)
        with (
            patch.object(setup_apply.keys, "refresh_target"),
            patch.object(setup_apply.sync, "sync_deployments"),
            patch.object(
                setup_apply.foundry_firewall, "update", side_effect=OSError("denied")
            ),
            patch.object(windows_app, "restart", return_value=True) as restart,
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(FoundryError, "Everything except"),
        ):
            setup_apply.apply(plan)

        restart.assert_called_once_with(self.port)

    def test_setup_accepts_only_the_port_that_its_own_app_uses(self):
        settings.save(port=self.port)
        with socket.create_server((address.HOST, self.port)):
            with patch.object(windows_app, "holds_port", return_value=True):
                check_port(self.port)
            with (
                patch.object(windows_app, "holds_port", return_value=False),
                self.assertRaises(FoundryError),
            ):
                check_port(self.port)
