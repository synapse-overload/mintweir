"""Serve only the routes that clients of this proxy need.

The local proxy key is LiteLLM's master key, so to LiteLLM everyone who holds it
is an administrator. Its administration routes accept settings that name an
environment variable and a server to send it to: the test of a Redis cache, for
example, sends ``os.environ/AZURE_API_KEY`` as the password. Without this
control, everyone who may use the proxy could read the Azure key.

LiteLLM has hundreds of routes, and an upgrade can add more, so the ones served
are listed instead of the ones refused. On the inference routes, LiteLLM itself
refuses a request body that names another server or a secret.
"""

import json
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import FastAPI
    from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("foundry.admission")

STATUS_PATH = "/foundry/admission"

CLIENT_ROUTES = frozenset(
    {
        ("POST", "/v1/responses"),
        ("POST", "/v1/chat/completions"),
        ("GET", "/v1/models"),
        ("GET", STATUS_PATH),
    }
)

_REFUSAL = json.dumps(
    {
        "error": {
            "message": "This proxy serves only "
            + ", ".join(sorted(f"{method} {path}" for method, path in CLIENT_ROUTES))
            + ".",
            "type": "invalid_request_error",
            "param": None,
            "code": "route_not_served",
        }
    }
).encode()


class ServeClientRoutes:
    """ASGI middleware that answers every other HTTP request with 404."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The path is compared as the router will see it: already decoded, and
        # not normalized by either.
        if scope["type"] != "http" or (scope["method"], scope["path"]) in CLIENT_ROUTES:
            await self.app(scope, receive, send)
            return

        # The path is left out: it is the client's text.
        logger.warning("refused a request for a route that this proxy does not serve")
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(_REFUSAL)).encode()),
        ]
        await send({"type": "http.response.start", "status": 404, "headers": headers})
        await send({"type": "http.response.body", "body": _REFUSAL})


def install(app: FastAPI) -> None:
    """Refuse the other routes before any of LiteLLM's code sees the request."""
    app.add_middleware(ServeClientRoutes)
