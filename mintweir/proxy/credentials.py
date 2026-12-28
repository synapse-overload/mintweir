"""The upstream Azure key, and the key that clients of the proxy send."""

from contextlib import suppress
import os
from pathlib import Path
import re
import secrets
from typing import Any

from mintweir.shared import paths
from mintweir.shared.private_files import atomic_write
from mintweir.shared.upstream_credentials import (
    BASE_VAR,
    KEY_VAR,
    LEGACY_FILES,
    SAVED_FILE,
    read_credentials,
    responses_endpoint,
    saved_credentials,
    valid_key,
)


def default_key_path() -> Path:
    """Return the client key file that ``start`` creates and reuses."""
    return paths.secrets() / "proxy.key"


def azure_credentials(path: Path | None = None) -> tuple[str, str]:
    """Return the upstream (endpoint, key).

    An explicit file wins, then the environment variables, then the first file
    found in .secrets. Only an explicit file may be a link: naming it is a
    choice, whereas one found in .secrets was not put there by this project.
    """
    data: dict[str, Any] | None
    if path is not None:
        data = read_credentials(path)
    elif BASE_VAR in os.environ or KEY_VAR in os.environ:
        data = {"endpoint": os.getenv(BASE_VAR), "api_key": os.getenv(KEY_VAR)}
    else:
        data = saved_credentials(paths.secrets(), (SAVED_FILE, *LEGACY_FILES))
        if data is None:
            raise FileNotFoundError(
                "No Foundry credentials. Run the credentials helper or set "
                f"{BASE_VAR} and {KEY_VAR} for this process."
            )

    key = data.get("api_key")
    if not valid_key(key):
        raise ValueError(
            "A nonempty Foundry API key and its matching endpoint are required."
        )
    return responses_endpoint(data.get("endpoint")), str(key)


def proxy_key(path: Path, *, create: bool = False) -> str:
    """Read the local client key, generating one first when ``create`` is set."""
    if create and not path.exists():
        # FileExistsError: a concurrent start published its key first.
        with suppress(FileExistsError):
            atomic_write(path, f"sk-{secrets.token_hex(32)}\n", replace=False)

    key = path.read_text(encoding="ascii").strip()
    if not re.fullmatch("sk-(?:[0-9a-f]{48}|[0-9a-f]{64})", key):
        raise ValueError(f"Invalid local proxy key: {path}; refusing to replace it.")
    return key
