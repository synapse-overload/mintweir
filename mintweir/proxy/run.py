"""The start command: run the proxy in the foreground."""

from dataclasses import dataclass
from http.client import HTTPException
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

from mintweir.proxy import credentials
from mintweir.proxy.check import get_json
from mintweir.proxy.config import prepare_proxy, write_config
from mintweir.proxy.process import (
    clean_exit_on_sigterm,
    descriptors,
    listener_variable,
    own_port,
    server_arguments,
    set_proxy_runtime,
    stop_proxy,
)
from mintweir.proxy.server.main import STATUS_PATH
from mintweir.shared import paths


@dataclass(frozen=True)
class StartOptions:
    port: int
    credentials: Path | None = None
    existing_proxy_key: Path | None = None


def start(options: StartOptions) -> int:
    """Run LiteLLM in the foreground and return its exit status."""
    config, environment = prepare_proxy(options.credentials)

    key_path = options.existing_proxy_key or credentials.default_key_path()
    token = credentials.proxy_key(key_path, create=not options.existing_proxy_key)
    set_proxy_runtime(environment, token)
    port = options.port

    with (
        clean_exit_on_sigterm(),
        paths.runtime_directory("mintweir-") as directory,
    ):
        command = [
            sys.executable,
            "-m",
            "mintweir.proxy.server.main",
            *server_arguments(write_config(directory, config), port),
        ]
        with own_port(port) as listener:
            process = subprocess.Popen(
                command,
                env=environment | listener_variable(listener),
                cwd=paths.IMPORT_ROOT,
                pass_fds=descriptors(listener),
            )
        try:
            _report_readiness(process, port, token)
            return process.wait()
        finally:
            stop_proxy(process)


def _report_readiness(process: subprocess.Popen[bytes], port: int, token: str) -> None:
    """Tell systemd when the proxy answers requests, if systemd asked.

    A unit of the type "notify" is started only then, so that what depends on
    it, and the person who started it, do not meet a proxy that is still
    loading. An open port says nothing, because it is open from the beginning.
    """
    if sys.platform != "win32":
        address = os.environ.get("NOTIFY_SOCKET")
        if not address:
            return

        while process.poll() is None:
            try:
                get_json(port, token, STATUS_PATH, timeout=5)
                break
            except OSError, HTTPException, ValueError:
                time.sleep(0.2)
        else:
            return

        # A leading "@" stands for the null byte of an abstract socket.
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notification:
            notification.sendto(b"READY=1", address)
