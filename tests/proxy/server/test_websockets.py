"""No WebSocket client is served, and no WebSocket redirect receives Azure's key."""

import asyncio
import contextlib
import json
import os
from pathlib import Path
import socket
import subprocess
from tempfile import TemporaryDirectory
import time
from typing import override
import unittest
from unittest.mock import patch

from fastapi import FastAPI
import httpx
import websockets
from websockets.asyncio import client as websocket_client
from websockets.exceptions import InvalidStatus

from mintweir.proxy import process as proxy_process
from mintweir.proxy.address import launch_port
from mintweir.proxy.server import websockets as foundry_websockets

ROOT = Path(__file__).resolve().parents[3]
PROXY_KEY = "sk-synthetic-local-only"
AZURE_KEY = "synthetic-upstream-only"
FOLLOW_REDIRECT = websocket_client.connect.process_redirect

CONFIG = {
    "model_list": [
        {
            "model_name": "live-test",
            "litellm_params": {
                "model": "azure/live-test",
                "api_base": "placeholder",
                "api_key": AZURE_KEY,
                "api_version": "2025-04-01-preview",
            },
        }
    ],
    "general_settings": {"master_key": PROXY_KEY},
}


class Origin:
    """A loopback server: creates a session on POST, redirects a WebSocket."""

    def __init__(self, location: str | None = None) -> None:
        self.location = location
        self.requests: list[tuple[str, bool]] = []
        self.connections = 0

    async def start(self) -> None:
        self.server = await asyncio.start_server(self.answer, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def answer(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.connections += 1
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            method = head.partition(" ")[0]
            self.requests.append((method, AZURE_KEY in head))

            if method == "POST":
                body = json.dumps({"session": {"id": "sess_1"}, "sdp": "v=0"})
                status = "200 OK\r\nContent-Type: application/json"
            elif self.location is not None:
                body = ""
                status = f"307 Temporary Redirect\r\nLocation: {self.location}"
            else:
                body, status = "", "404 Not Found"

            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n{body}".encode()
            )
            await writer.drain()
        writer.close()


class OriginCase(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self):
        self.other = Origin()
        await self.other.start()
        self.addCleanup(self.other.server.close)
        self.azure = Origin(f"ws://127.0.0.1:{self.other.port}/elsewhere")
        await self.azure.start()
        self.addCleanup(self.azure.server.close)


class RedirectTests(OriginCase):
    @override
    def setUp(self):
        self.enterContext(
            patch.object(websocket_client.connect, "process_redirect", FOLLOW_REDIRECT)
        )

    async def connect(self) -> int:
        with self.assertRaises(InvalidStatus) as caught:
            await websockets.connect(
                f"ws://127.0.0.1:{self.azure.port}/realtime",
                additional_headers={"api-key": AZURE_KEY},
                proxy=None,
            )
        return caught.exception.response.status_code

    async def test_a_redirect_is_not_followed(self):
        foundry_websockets.refuse_redirects()

        self.assertEqual(await self.connect(), 307)
        self.assertEqual(self.azure.requests, [("GET", True)])
        self.assertEqual(self.other.requests, [])

    async def test_websockets_alone_would_leak_the_key(self):
        """The reason for the control; a failure here means websockets changed."""
        self.assertEqual(await self.connect(), 404)
        self.assertEqual(self.other.requests, [("GET", True)])

    def test_a_changed_library_is_refused(self):
        def changed(self, exc, uri):
            return exc

        for replacement in (changed, None):
            with (
                self.subTest(replacement),
                patch.object(websocket_client.connect, "process_redirect", replacement),
                self.assertRaisesRegex(RuntimeError, "process_redirect"),
            ):
                foundry_websockets.refuse_redirects()

        with (
            patch.object(websockets, "connect", object()),
            self.assertRaisesRegex(RuntimeError, "asyncio client"),
        ):
            foundry_websockets.refuse_redirects()


class MiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_http_reaches_the_application(self):
        self.enterContext(
            patch.object(websocket_client.connect, "process_redirect", FOLLOW_REDIRECT)
        )
        app = FastAPI()
        reached = []

        @app.get("/route")
        async def get():
            reached.append("http")

        @app.websocket("/route")
        async def connect(websocket: object):
            reached.append("websocket")

        foundry_websockets.install(app)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            self.assertEqual((await client.get("/route")).status_code, 200)

        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "websocket.connect"}

        with self.assertLogs("foundry.admission", "WARNING"):
            await app(
                {"type": "websocket", "path": "/route", "headers": []}, receive, send
            )

        self.assertEqual([message["type"] for message in sent], ["websocket.close"])
        self.assertEqual(reached, ["http"])


class ProxyServer:
    """The real entry point, in its own process, with a synthetic upstream."""

    SERVED_ROUTES = "from mintweir.proxy.server import main; main.main()"
    # Without the control in client_routes, to test the one behind it.
    EVERY_ROUTE = (
        "from mintweir.proxy.server import client_routes, main;"
        "client_routes.install = lambda app: None;"
        "main.main()"
    )

    def __init__(self, test: unittest.TestCase, azure_port: int) -> None:
        self.test = test
        self.azure_port = azure_port

    async def start(
        self, *, every_route: bool = False, held: socket.socket | None = None
    ) -> str:
        """Start it, on a listener that the test keeps or on a port of its own."""
        folder = self.test.enterContext(TemporaryDirectory())
        document = json.loads(json.dumps(CONFIG))
        document["model_list"][0]["litellm_params"]["api_base"] = (
            f"http://127.0.0.1:{self.azure_port}"
        )
        config = Path(folder, "config.json")
        config.write_text(json.dumps(document), encoding="utf-8")
        port = held.getsockname()[1] if held else launch_port(0)

        # Settings of the person running the tests must not reach the server.
        kept = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "LANG")
        environment = {name: os.environ[name] for name in kept if name in os.environ}
        environment |= {
            "HOME": folder,
            "USERPROFILE": folder,
            "PYTHONPATH": str(ROOT),
            "PYTHONUTF8": "1",
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            "NO_PROXY": "127.0.0.1,localhost",
            "AZURE_API_KEY": AZURE_KEY,
        }
        log = Path(folder, "log")
        self.log = self.test.enterContext(log.open("w+", encoding="utf-8"))
        program = self.EVERY_ROUTE if every_route else self.SERVED_ROUTES
        own = contextlib.nullcontext(held) if held else proxy_process.own_port(port)
        with own as listener:
            server = proxy_process.spawn_server(
                listener,
                config,
                port,
                environment,
                command=proxy_process.python_command(program),
                cwd=folder,
                stdout=self.log,
                stderr=subprocess.STDOUT,
            )
        if server.stdin is not None:
            self.test.addCleanup(server.stdin.close)
        self.process = server
        self.test.addCleanup(server.wait)
        self.test.addCleanup(server.kill)

        address = f"127.0.0.1:{port}"
        headers = {"Authorization": f"Bearer {PROXY_KEY}"}
        deadline = time.monotonic() + 120
        async with httpx.AsyncClient(trust_env=False) as client:
            while time.monotonic() < deadline and server.poll() is None:
                with contextlib.suppress(httpx.TransportError):
                    reply = await client.get(
                        f"http://{address}/v1/models", headers=headers
                    )
                    if reply.status_code == 200:
                        return address
                await asyncio.sleep(0.25)
        self.test.fail(f"The proxy did not start:\n{self.output()}")

    def output(self) -> str:
        self.log.seek(0)
        return self.log.read()[-3000:]


HEADERS = {"Authorization": f"Bearer {PROXY_KEY}"}


class ServerTests(OriginCase):
    async def create_session(self, address: str) -> httpx.Response:
        """Ask for a session over HTTP, for which LiteLLM opens a WebSocket."""
        async with httpx.AsyncClient(trust_env=False, timeout=60) as client:
            return await client.post(
                f"http://{address}/v1/live/sessions",
                headers=HEADERS,
                json={
                    "session": {"model": "live-test"},
                    "transport": {"type": "webrtc", "sdp": "v=0"},
                },
            )

    async def test_no_websocket_route_is_served(self):
        address = await ProxyServer(self, self.azure.port).start()

        for path in ("/v1/responses", "/v1/realtime?model=live-test", "/openai/v1/x"):
            with self.subTest(path), self.assertRaises(InvalidStatus) as caught:
                await websockets.connect(
                    f"ws://{address}{path}",
                    additional_headers=HEADERS,
                    proxy=None,
                )
            self.assertEqual(caught.exception.response.status_code, 403)

        # Nor is the HTTP route that would make LiteLLM open one to Azure.
        self.assertEqual((await self.create_session(address)).status_code, 404)
        self.assertEqual(self.azure.requests, [])

    async def test_another_server_takes_over_from_one_that_was_killed(self):
        server = ProxyServer(self, self.azure.port)
        with proxy_process.open_listener(launch_port(0)) as held:
            first = await server.start(held=held)
            server.process.kill()
            server.process.wait()

            self.assertEqual(await server.start(held=held), first)

    async def test_the_key_stays_with_azure_even_if_every_route_were_served(self):
        server = ProxyServer(self, self.azure.port)
        created = await self.create_session(await server.start(every_route=True))

        self.assertEqual(
            self.azure.requests,
            [("POST", True), ("GET", True)],
            f"{created.status_code} {created.text}\n{server.output()}",
        )
        self.assertEqual(self.other.requests, [])


if __name__ == "__main__":
    unittest.main()
