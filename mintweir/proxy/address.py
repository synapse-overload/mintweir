"""Where the proxy listens: always this machine, on a port of the user's choice."""

import socket
import sys

HOST = "127.0.0.1"


def base_url(port: int) -> str:
    return f"http://{HOST}:{port}/v1"


def open_listener(port: int) -> socket.socket:
    """Listen on the port so that no other program can, or raise ValueError."""
    listener = socket.socket()
    try:
        # sys.platform, not os.name, so that mypy can follow the branch.
        if sys.platform == "win32":
            # There, SO_REUSEADDR would let another program listen as well.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # A restart must not wait for the old connections to expire.
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((HOST, port))
        listener.listen()
    except OSError as error:
        listener.close()
        raise port_unavailable(port, error) from None
    return listener


def launch_port(port: int) -> int:
    """Check that the port is free; 0 picks one. Returns the port to use."""
    with open_listener(port) as listener:
        bound_port: int = listener.getsockname()[1]
        return bound_port


def port_unavailable(port: int, error: OSError) -> ValueError:
    return ValueError(f"Cannot bind the managed proxy to {HOST}:{port}: {error}")
