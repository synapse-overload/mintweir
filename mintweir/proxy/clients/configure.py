"""The configure command: add the models to Copilot CLI or Codex CLI."""

import base64
from dataclasses import dataclass
import os
from pathlib import Path

from mintweir.proxy import credentials
from mintweir.proxy.address import base_url
from mintweir.proxy.clients.codex import configure_codex
from mintweir.proxy.clients.copilot import (
    key_command,
    merge_providers,
    provider_entries,
    providers_path,
    warn_about_unknown,
)
from mintweir.proxy.config import catalog
from mintweir.shared import paths

CLIENTS = ("copilot", "codex")


@dataclass(frozen=True)
class ConfigureOptions:
    """How a client reaches the proxy, and where that is written."""

    port: int
    client: str = CLIENTS[0]
    providers_file: Path | None = None
    default_model: str | None = None
    credentials: Path | None = None
    existing_proxy_key: Path | None = None


def configure(options: ConfigureOptions) -> None:
    """Add the proxy's models to a client, keeping its other settings."""
    if options.client == "codex":
        if options.providers_file is not None:
            raise ValueError("--providers-file is only for Copilot.")
    elif options.default_model is not None:
        raise ValueError("--default-model requires --client codex.")

    key = key_argv(_configured_key_path(options.existing_proxy_key))
    url, models = base_url(options.port), catalog(options.credentials)

    if options.client == "codex":
        configure_codex(url, key, models, options.default_model)
    else:
        path = options.providers_file or providers_path()
        merge_providers(path, *provider_entries(url, key, models), _known_commands())
        warn_about_unknown(models)


def _known_commands() -> set[str]:
    """Return the commands that read the key of a shared proxy or of the user's own.

    An entry with one of them is ours, so that a user can change from one to the
    other.
    """
    return {
        key_command(key_argv(state / ".secrets" / "proxy.key"))
        for state in (paths.SHARED_STATE, paths.own_state())
    }


def _configured_key_path(existing_key: Path | None) -> Path:
    """Point clients at the key file the proxy serves with.

    The default key may not exist until the first ``start``. A key file passed
    explicitly must already hold a valid key, so a typo fails here instead of
    on every request. Clients run the read command from any directory, so the
    path must be absolute.
    """
    if existing_key is None:
        return credentials.default_key_path()

    path = existing_key.expanduser().absolute()
    credentials.proxy_key(path)
    return path


def key_argv(path: Path) -> list[str]:
    """Codex takes an argument vector; only Copilot needs shell quoting."""
    if os.name != "nt":
        return ["/bin/cat", "--", str(path)]

    # EncodedCommand keeps arbitrary directory names out of cmd.exe expansion.
    literal = str(path).replace("'", "''")
    command = f"[Console]::Write([IO.File]::ReadAllText('{literal}').Trim())"
    encoded = base64.b64encode(command.encode("utf-16le")).decode("ascii")
    return [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-EncodedCommand",
        encoded,
    ]
