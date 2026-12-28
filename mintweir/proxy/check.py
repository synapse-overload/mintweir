"""The check and status commands: ask a running proxy."""

from collections.abc import Set
from dataclasses import dataclass
from http.client import HTTPConnection
import json
from pathlib import Path
from typing import Any

from mintweir.proxy import credentials
from mintweir.proxy.address import HOST
from mintweir.proxy.config import catalog
from mintweir.proxy.server.main import STATUS_PATH


@dataclass(frozen=True)
class CheckOptions:
    port: int
    credentials: Path | None = None
    existing_proxy_key: Path | None = None


@dataclass(frozen=True)
class StatusOptions:
    port: int
    existing_proxy_key: Path | None = None


def check(options: CheckOptions) -> None:
    """Read the running proxy's models, without running inference."""
    expected = catalog(options.credentials).keys()
    token = credentials.proxy_key(
        options.existing_proxy_key or credentials.default_key_path()
    )
    check_models(options.port, token, expected)
    print(f"Local proxy is ready: {', '.join(sorted(expected))}")


def status(options: StatusOptions) -> None:
    """Print the running proxy's per-deployment admission state as JSON."""
    token = credentials.proxy_key(
        options.existing_proxy_key or credentials.default_key_path()
    )
    document = get_json(options.port, token, STATUS_PATH, timeout=10)
    print(json.dumps(document, indent=2))


def check_models(
    port: int, token: str, expected: Set[str], *, timeout: float = 10
) -> None:
    """Require the proxy to list exactly the expected models."""
    available = _listed_models(port, token, timeout=timeout)

    if missing := expected - available:
        raise ValueError(f"Missing proxy models: {', '.join(sorted(missing))}")

    if extra := available - expected:
        raise ValueError(
            f"Unexpected proxy models: {', '.join(sorted(extra))}. "
            "Restart the proxy to apply changes."
        )


def _listed_models(port: int, token: str, *, timeout: float) -> set[str]:
    """Read the model IDs from the proxy's /v1/models endpoint."""
    document = get_json(port, token, "/v1/models", timeout=timeout)

    models = document.get("data") if isinstance(document, dict) else None
    if not isinstance(models, list) or not all(
        isinstance(model, dict) and isinstance(model.get("id"), str) for model in models
    ):
        raise ValueError("Local proxy returned an invalid /v1/models catalog.")

    return {model["id"] for model in models}


def get_json(port: int, token: str, path: str, *, timeout: float) -> Any:
    """GET a JSON document from the local proxy with the client key."""
    connection = HTTPConnection(HOST, port, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}"}
        connection.request("GET", path, headers=headers)

        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Local proxy returned HTTP {response.status} for {path}.")

        return json.load(response)
    finally:
        connection.close()
