"""The launch command: Copilot CLI with a private proxy, in an isolated home."""

from collections.abc import Set
from dataclasses import dataclass
from http.client import HTTPException
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from tempfile import TemporaryDirectory
import time

from mintweir.proxy.address import HOST, base_url, launch_port
from mintweir.proxy.check import check_models
from mintweir.proxy.clients.configure import key_argv
from mintweir.proxy.clients.copilot import provider_entries
from mintweir.proxy.config import models_for, prepare_proxy, write_config
from mintweir.proxy.credentials import proxy_key
from mintweir.proxy.process import (
    clean_exit_on_sigterm,
    descriptors,
    listener_variable,
    own_port,
    server_arguments,
    set_proxy_runtime,
    stop_proxy,
)
from mintweir.shared import paths
from mintweir.shared.private_files import _reject_links, atomic_write
from mintweir.shared.upstream_credentials import BASE_VAR, KEY_VAR

STARTUP_TIMEOUT_SECONDS = 60


# Variables that must not leak from this shell into a managed Copilot session.
# Every COPILOT_PROVIDER_* variable is removed as well.
HIDDEN_FROM_COPILOT = {
    "COPILOT_OFFLINE",
    BASE_VAR,
    KEY_VAR,
    "AZURE_API_KEY",
    "FOUNDRY_BASE_URL",
    "LITELLM_MASTER_KEY",
}


@dataclass(frozen=True)
class LaunchOptions:
    """``port`` 0 selects a free one; ``copilot_args`` go to Copilot unread."""

    home: Path | None = None
    port: int = 0
    credentials: Path | None = None
    copilot_args: tuple[str, ...] = ()


def launch(options: LaunchOptions) -> int:
    """Run Copilot against a private proxy, using its own Copilot home.

    The proxy, its key and the provider file exist only for this session.
    Returns Copilot's exit status.
    """
    copilot = copilot_command()
    home = _isolated_home(options.home or paths.state_root() / ".copilot-local")

    # Fail on bad credentials or a busy port before creating anything.
    config, proxy_environment = prepare_proxy(options.credentials)
    models_by_alias = models_for(config)
    port = launch_port(options.port)

    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    _reject_links(home)

    with (
        clean_exit_on_sigterm(),
        TemporaryDirectory(prefix="foundry-session-", dir=home) as directory,
    ):
        runtime = Path(directory)
        key_path = runtime / "proxy.key"
        token = proxy_key(key_path, create=True)
        config_path = write_config(runtime, config)

        provider, models = provider_entries(
            base_url(port), key_argv(key_path), models_by_alias
        )
        providers_file = runtime / "providers.json"
        document = {"providers": [provider], "models": models}
        atomic_write(providers_file, json.dumps(document) + "\n")

        set_proxy_runtime(proxy_environment, token)
        process = _spawn_proxy(config_path, port, proxy_environment)

        try:
            wait_for_proxy(process, port, token, models_by_alias.keys())
            print(f"LiteLLM ready at {HOST}:{port}; Copilot home: {home}", flush=True)

            result = subprocess.run(
                [*copilot, *options.copilot_args],
                env=_copilot_environment(home, providers_file),
                check=False,
            )
            return result.returncode
        finally:
            stop_proxy(process)


def copilot_command() -> list[str]:
    """Find Copilot CLI, avoiding the npm batch shim on Windows."""
    name = "copilot.exe" if os.name == "nt" else "copilot"
    if executable := shutil.which(name):
        return [executable]

    if os.name == "nt" and (shim := shutil.which("copilot.cmd")):
        return _npm_command(Path(shim).parent)

    raise ValueError("GitHub Copilot CLI was not found. Install it before launching.")


def _npm_command(directory: Path) -> list[str]:
    """Run the npm entry point with Node.js directly.

    Going through the shim would let cmd.exe reinterpret Copilot's arguments.
    """
    loader = directory / "node_modules" / "@github" / "copilot" / "npm-loader.js"
    node = directory / "node.exe"
    executable = str(node) if node.is_file() else shutil.which("node.exe")

    if not executable or not loader.is_file():
        raise ValueError(
            "The Copilot npm shim was found, but Node.js or the Copilot npm "
            "loader is missing."
        )
    return [executable, str(loader)]


def _isolated_home(home: Path) -> Path:
    """Return the absolute session home, which must not be Copilot's default."""
    home = Path(os.path.abspath(home.expanduser()))

    if home.resolve() == (Path.home() / ".copilot").resolve():
        raise ValueError("Choose an isolated Copilot home, not the default ~/.copilot.")

    _reject_links(home)
    return home


def _copilot_environment(home: Path, providers_file: Path) -> dict[str, str]:
    """Point Copilot at the session's files and hide unrelated settings."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("COPILOT_PROVIDER_") and name not in HIDDEN_FROM_COPILOT
    }
    environment.update(
        COPILOT_HOME=str(home), COPILOT_PROVIDERS_CONFIG=str(providers_file)
    )
    return environment


def _spawn_proxy(
    config_path: Path, port: int, environment: dict[str, str]
) -> subprocess.Popen[bytes]:
    """Start a silent LiteLLM process in its own process group."""
    command = [sys.executable, "-m", "mintweir.proxy.server.main"]
    new_group = 0

    if sys.platform == "win32":
        new_group = subprocess.CREATE_NEW_PROCESS_GROUP
        # Bypass the venv redirector but still process its site-packages .pth
        # files (e.g. pywin32).
        bootstrap = (
            "import site, sys; site.addsitedir(sys.argv.pop(1)); "
            "from mintweir.proxy.server.main import main; main()"
        )
        command = [
            sys._base_executable,  # type: ignore[attr-defined]
            "-c",
            bootstrap,
            sysconfig.get_path("purelib"),
        ]

    with own_port(port) as listener:
        return subprocess.Popen(
            [*command, *server_arguments(config_path, port)],
            env=environment | listener_variable(listener),
            cwd=paths.IMPORT_ROOT,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            start_new_session=sys.platform != "win32",
            creationflags=new_group,
            pass_fds=descriptors(listener),
        )


def wait_for_proxy(
    process: subprocess.Popen[bytes], port: int, token: str, expected: Set[str]
) -> None:
    """Poll until the proxy lists its models, exits, or takes too long."""
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS

    while time.monotonic() < deadline:
        if (code := process.poll()) is not None:
            raise ValueError(
                f"The managed LiteLLM process exited with status {code} "
                "before it was ready."
            )

        try:
            check_models(port, token, expected, timeout=1)
            return
        except OSError, HTTPException:
            time.sleep(0.2)

    raise ValueError(
        "The managed LiteLLM process was not ready after "
        f"{STARTUP_TIMEOUT_SECONDS} seconds."
    )
