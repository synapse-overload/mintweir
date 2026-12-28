"""Private, same-volume atomic UTF-8 file publication."""

from collections.abc import Iterator
from contextlib import contextmanager, suppress
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from mintweir.shared import system_state


def reject_links(path: Path) -> None:
    """Refuse a path that passes through a symbolic link or Windows junction."""
    for component in reversed((path, *path.parents)):
        if component.is_symlink() or os.path.isjunction(component):
            raise OSError(f"Refusing symbolic link or junction: {component}")


def read_json(path: Path) -> dict[str, Any] | None:
    """Read a JSON object that this project wrote, or return None without a file.

    Raises ValueError for anything else, also for ``null``: a damaged file must
    never pass for one that was not written yet.
    """
    reject_links(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None

    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path}.")
    return data


def atomic_write(path: Path, text: str, *, replace: bool = True) -> None:
    """Publish a private file; replace=False atomically fails if it already exists.

    The parent must not be controlled by an untrusted writer. Temporary contents
    are protected by a newly created private directory, not by the parent's ACL.
    """
    path = Path(os.path.abspath(path))
    # Without replace, an existing file or link makes the publication itself fail.
    checked = path if replace else path.parent

    # Check before and after creating the parent, in case it appeared as a link.
    reject_links(path.parent)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    reject_links(checked)

    with tempfile.TemporaryDirectory(prefix=".private-", dir=path.parent) as directory:
        source = Path(directory) / "content"
        _write_new_file(source, text)

        system_state.share(source, path)

        # Check once more immediately before publishing.
        reject_links(checked)
        if replace:
            os.replace(source, path)
        else:
            os.link(source, path)


def _write_new_file(path: Path, text: str) -> None:
    """Create a file only the owner can read, with LF line endings."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        stream = os.fdopen(descriptor, "w", encoding="utf-8", newline="\n")
    except BaseException:
        os.close(descriptor)
        raise

    with stream:
        stream.write(text)


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Serialize local writers; the OS releases the lock even if the process dies."""
    reject_links(path)

    if not path.exists():
        # FileExistsError: another writer created the lock file first.
        with suppress(FileExistsError):
            atomic_write(path, "0", replace=False)

    reject_links(path)

    with path.open("r+b") as stream:
        try:
            # sys.platform, not os.name, so that mypy can follow the branch.
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise BlockingIOError(f"Another operation holds {path.name}.") from error

        yield
