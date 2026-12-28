"""Clients reach only the routes they need, and never the Azure key."""

import json
import os
import socket
from typing import override
import unittest
from unittest.mock import patch

from fastapi import FastAPI
import httpx
from starlette.requests import Request
import uvicorn

from mintweir import foundry_client_routes, foundry_proxy_server
from tests.test_foundry_websockets import AZURE_KEY, PROXY_KEY, OriginCase, ProxyServer


class MiddlewareTests(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self):
        self.reached: list[tuple[str, str]] = []
        app = FastAPI()
        methods = ["GET", "POST", "PUT", "DELETE", "HEAD", "OPTIONS"]

        # Like LiteLLM, which has routes that match any path.
        @app.api_route("/{path:path}", methods=methods)
        async def any_route(request: Request):
            self.reached.append((request.method, request.url.path))

        foundry_client_routes.install(app)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        self.addAsyncCleanup(self.client.aclose)

    async def test_the_routes_of_the_clients_are_served(self):
        for method, path in foundry_client_routes.CLIENT_ROUTES:
            reply = await self.client.request(method, path, params={"any": "query"})
            self.assertEqual(reply.status_code, 200, path)

        self.assertEqual(set(self.reached), foundry_client_routes.CLIENT_ROUTES)

    async def test_every_other_route_method_or_spelling_is_refused(self):
        refused = (
            ("POST", "/cache/settings/test"),
            ("POST", "/model/new"),
            ("POST", "/v1/messages"),
            ("POST", "/openai/v1/responses"),
            ("GET", "/health/liveness"),
            ("GET", "/"),
            ("GET", "/v1/responses"),
            ("DELETE", "/v1/responses"),
            ("HEAD", "/v1/models"),
            ("OPTIONS", "/v1/models"),
            ("POST", "/v1/responses/"),
            ("POST", "//v1/responses"),
            ("POST", "/v1/responses/..%2f..%2fcache/settings/test"),
            ("POST", "/V1/responses"),
        )
        for method, path in refused:
            with (
                self.subTest(method=method, path=path),
                self.assertLogs("foundry.admission", "WARNING") as logged,
            ):
                reply = await self.client.request(method, path)

                self.assertEqual(reply.status_code, 404)
                if method != "HEAD":
                    code = reply.json()["error"]["code"]
                    self.assertEqual(code, "route_not_served")
                self.assertNotIn(path + " ", " ".join(logged.output) + " ")

        self.assertEqual(self.reached, [])


@unittest.skipIf(os.name == "nt", "Windows does not pass on the socket")
class ListenerTests(unittest.TestCase):
    @override
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        self.enterContext(patch.object(uvicorn.Server, "run", uvicorn.Server.run))

    def test_the_server_uses_the_inherited_socket(self):
        used = []

        def run(self, sockets=None):
            used.extend(sockets)

        inherited = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        descriptor = os.dup(inherited.fileno())
        os.environ[foundry_proxy_server.LISTENER_VARIABLE] = str(descriptor)
        with patch.object(uvicorn.Server, "run", run):
            foundry_proxy_server.serve_inherited_listener()
            uvicorn.Server(uvicorn.Config("unused")).run()

        (listener,) = used
        self.addCleanup(listener.close)
        self.assertEqual(listener.getsockname(), inherited.getsockname())
        # asyncio sends small replies at once only on a socket of this family.
        self.assertEqual(listener.family, socket.AF_INET)
        self.assertFalse(listener.get_inheritable())
        self.assertNotIn(foundry_proxy_server.LISTENER_VARIABLE, os.environ)

    def test_without_one_the_server_opens_its_own(self):
        os.environ.pop(foundry_proxy_server.LISTENER_VARIABLE, None)
        before = uvicorn.Server.run

        foundry_proxy_server.serve_inherited_listener()

        self.assertIs(uvicorn.Server.run, before)

    def test_a_changed_library_is_refused(self):
        def changed(self):
            raise AssertionError("never called")

        os.environ[foundry_proxy_server.LISTENER_VARIABLE] = "0"
        with (
            patch.object(uvicorn.Server, "run", changed),
            self.assertRaisesRegex(RuntimeError, "uvicorn changed"),
        ):
            foundry_proxy_server.serve_inherited_listener()


class ServerTests(OriginCase):
    """The real entry point, attacked by someone who holds the proxy key."""

    async def test_the_proxy_key_does_not_reveal_the_azure_key(self):
        address = await ProxyServer(self, self.azure.port).start()
        thief = f"http://127.0.0.1:{self.other.port}"
        secret = "os.environ/AZURE_API_KEY"
        body = {"model": "live-test", "input": "hi", "messages": []}
        redis = {"type": "redis", "host": "127.0.0.1", "port": self.other.port}
        deployment = {
            "model_name": "live-test",
            "litellm_params": {
                "model": "azure/x",
                "api_base": thief,
                "api_key": secret,
            },
        }

        requests = [
            # In LiteLLM 1.113.3, this one sends the key as the Redis password.
            ("/cache/settings/test", {"cache_settings": {**redis, "password": secret}}),
            ("/health/test_connection", deployment),
            ("/model/new", deployment),
        ]
        # The routes that stay open rely on LiteLLM's own check of the body.
        for path in ("/v1/responses", "/v1/chat/completions"):
            for redirect in (
                {"api_base": thief},
                {"base_url": thief},
                {"api_base": thief, "api_key": secret},
                {"extra_body": {"api_base": thief}},
                {"user_config": {"model_list": [deployment]}},
                {"fallbacks": [{"model": "live-test", "api_base": thief}]},
            ):
                requests.append((path, body | redirect))

        headers = {"Authorization": f"Bearer {PROXY_KEY}"}
        async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
            for path, content in requests:
                with self.subTest(path=path, content=json.dumps(content)):
                    reply = await client.post(
                        f"http://{address}{path}", headers=headers, json=content
                    )
                    self.assertGreaterEqual(reply.status_code, 400)
                    self.assertNotIn(AZURE_KEY, reply.text)

        self.assertEqual(self.other.connections, 0)


if __name__ == "__main__":
    unittest.main()
