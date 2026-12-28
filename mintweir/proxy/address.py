"""Where the proxy listens: always this machine, on a port of the user's choice."""

import socket
import sys

HOST = "127.0.0.1"


def base_url(port: int) -> str:
    return f"http://{HOST}:{port}/v1"


def launch_port(port: int) -> int:
    """Check that the port is free; 0 picks one. Returns the port to use."""
    with socket.socket() as server:
        # sys.platform, not os.name, so that mypy can follow the branch.
        if sys.platform == "win32":
            server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # Connections of a proxy that just stopped do not make a port busy.
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind((HOST, port))
            server.listen()
        except OSError as error:
            raise port_unavailable(port, error) from None

        bound_port: int = server.getsockname()[1]
        return bound_port


def port_unavailable(port: int, error: OSError) -> ValueError:
    return ValueError(f"Cannot bind the managed proxy to {HOST}:{port}: {error}")
