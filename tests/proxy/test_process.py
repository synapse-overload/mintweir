"""The proxy's port, and how the server takes it over, on every system."""

import os
from pathlib import Path
import socket
import subprocess
import sys
import sysconfig
import tempfile
from typing import override
import unittest
import urllib.request

from mintweir.proxy import address
from mintweir.proxy import process as proxy_process

# Everything of the real server's start that concerns the port, without LiteLLM.
SERVER = """
import uvicorn
from mintweir.proxy.server import main

async def app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})

main.serve_inherited_listener()
uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning")).run()
"""
# It took the port over, but would load for longer than anyone waits.
LOADING_SERVER = """
import time
from mintweir.proxy.server import main

main.serve_inherited_listener()
print("loading", flush=True)
time.sleep(60)
"""


def ask(port: int) -> bytes:
    url = f"http://{address.HOST}:{port}/"
    with urllib.request.urlopen(url, timeout=20) as reply:
        return bytes(reply.read())


class PortCase(unittest.TestCase):
    def assert_taken(self, port):
        """No other program can listen there, however it asks."""
        for reuse in (False, True):
            with socket.socket() as thief, self.subTest(reuse=reuse):
                if reuse:
                    thief.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                with self.assertRaises(OSError):
                    thief.bind((address.HOST, port))
                    thief.listen()


class PortTests(PortCase):
    """Who receives a connection between the start and the first answer."""

    def test_the_port_is_taken_before_the_server_exists(self):
        port = address.launch_port(0)

        with proxy_process.own_port(port) as listener:
            self.assert_taken(port)
            self.assertEqual(listener.getsockname(), (address.HOST, port))

    def test_a_port_in_use_is_refused(self):
        with socket.create_server((address.HOST, 0)) as other:
            port = other.getsockname()[1]
            with (
                self.assertRaisesRegex(ValueError, "Cannot bind"),
                proxy_process.own_port(port),
            ):
                self.fail("The port belongs to another program.")

    def test_a_port_is_free_again_as_soon_as_its_program_stops(self):
        with socket.create_server((address.HOST, 0)) as stopped:
            port = stopped.getsockname()[1]
            client = socket.create_connection((address.HOST, port))
            served, _ = stopped.accept()
            # The side that closes first keeps the address for a minute.
            served.close()
            client.close()

        self.assertEqual(address.launch_port(port), port)
        with proxy_process.own_port(port):
            self.assert_taken(port)


@unittest.skipUnless(os.name == "nt", "elsewhere, systemd gives the server its own")
class IsolationTests(unittest.TestCase):
    """The server holds the Azure key, so it runs the locked dependencies only."""

    PROGRAM = "import httpx; print(httpx.__file__)"

    def test_the_users_own_packages_and_settings_are_not_used(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        version = f"Python{sys.version_info.major}{sys.version_info.minor}"
        user_site = folder / "Python" / version / "site-packages"
        user_site.mkdir(parents=True)
        for directory in (user_site, folder):
            (directory / "httpx.py").write_text("", encoding="utf-8")

        for name, value in (
            ("APPDATA", folder),
            ("PYTHONPATH", folder),
            ("PYTHONHOME", folder),
        ):
            with self.subTest(name):
                result = subprocess.run(
                    proxy_process.python_command(self.PROGRAM),
                    env=dict(os.environ) | {name: str(value)},
                    cwd=folder,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(
                    Path(result.stdout.strip()).is_relative_to(
                        sysconfig.get_path("purelib")
                    ),
                    result.stdout,
                )

    def test_the_environments_packages_come_first(self):
        result = subprocess.run(
            proxy_process.python_command("print(sys.path[0])"),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(result.stdout.strip(), sysconfig.get_path("purelib"))


class ServerTests(PortCase):
    """A real child process that serves on a port it did not open."""

    @override
    def setUp(self):
        self.port = address.launch_port(0)

    def spawn(self, listener, program=SERVER, **options):
        process = proxy_process.spawn_server(
            listener,
            Path("unused.json"),
            self.port,
            dict(os.environ),
            command=proxy_process.python_command(program),
            **options,
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        if process.stdin is not None:
            self.addCleanup(process.stdin.close)
        return process

    def test_a_second_server_answers_on_the_same_listener(self):
        with proxy_process.open_listener(self.port) as listener:
            first = self.spawn(listener)
            self.assertEqual(ask(self.port), b"ok")

            first.kill()
            first.wait()
            self.assert_taken(self.port)

            self.spawn(listener)
            self.assertEqual(ask(self.port), b"ok")

    def test_the_server_keeps_the_port_that_its_parent_gave_up(self):
        with proxy_process.open_listener(self.port) as listener:
            self.spawn(listener)

        self.assert_taken(self.port)
        self.assertEqual(ask(self.port), b"ok")

    def test_stopping_ends_the_server(self):
        with proxy_process.open_listener(self.port) as listener:
            process = self.spawn(listener)
            self.assertEqual(ask(self.port), b"ok")

            proxy_process.stop_proxy(process)

        if sys.platform == "win32":
            # A clean end: the server could still write its telemetry.
            self.assertEqual(process.returncode, 0)
        self.assertEqual(address.launch_port(self.port), self.port)

    @unittest.skipUnless(os.name == "nt", "elsewhere, signals end the server")
    def test_the_server_ends_with_its_parent(self):
        with proxy_process.open_listener(self.port) as listener:
            process = self.spawn(listener)
            self.assertEqual(ask(self.port), b"ok")

            # Windows closes it when the parent ends, however it ends.
            process.stdin.close()

            self.assertEqual(process.wait(timeout=5), 0)

    @unittest.skipUnless(os.name == "nt", "elsewhere, signals end the server")
    def test_a_server_that_still_loads_ends_at_once(self):
        with proxy_process.open_listener(self.port) as listener:
            process = self.spawn(listener, LOADING_SERVER, stdout=subprocess.PIPE)
            self.addCleanup(process.stdout.close)
            self.assertEqual(process.stdout.readline().strip(), b"loading")

            process.stdin.close()

            self.assertEqual(process.wait(timeout=2), 0)
