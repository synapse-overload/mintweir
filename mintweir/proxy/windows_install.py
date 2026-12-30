"""What the Windows installer does besides copying files.

The installer calls ``python -I -m mintweir.proxy.windows_install STEP``. It leaves
these steps to Python because its own language cuts off long texts, which has
destroyed the PATH of users of other programs.
"""

from collections.abc import Callable
import os
from pathlib import Path
import shutil
import sys

from mintweir.proxy import windows_app
from mintweir.shared import ownership, paths
from mintweir.shared.private_files import reject_links

ENVIRONMENT_KEY = "Environment"
PATH_VALUE = "Path"

# Tells the installer to start the app again after an upgrade.
APP_RAN = 10


# --- Steps --------------------------------------------------------------------


def installed() -> int:
    # Only "bin", which has nothing but our command: the bundled Python must not
    # take the place of the user's own.
    add_to_path(windows_app.program() / "bin")
    return 0


def before_upgrade() -> int:
    """Stop the app, whose files Windows would not replace while it runs."""
    return APP_RAN if windows_app.stop() else 0


def after_upgrade() -> int:
    windows_app.launch()
    return 0


def before_uninstall() -> int:
    windows_app.stop()
    windows_app.unregister()
    remove_from_path(windows_app.program() / "bin")
    return 0


def delete_state_step() -> int:
    delete_state()
    return 0


STEPS: dict[str, Callable[[], int]] = {
    "installed": installed,
    "before-upgrade": before_upgrade,
    "after-upgrade": after_upgrade,
    "before-uninstall": before_uninstall,
    "delete-state": delete_state_step,
}


# --- The user's PATH ----------------------------------------------------------


def with_entry(value: str, entry: str) -> str:
    """Return a PATH that has the entry, changing nothing else."""
    if any(_same(part, entry) for part in value.split(";")):
        return value
    return f"{value};{entry}" if value else entry


def without_entry(value: str, entry: str) -> str:
    """Return a PATH without the entry, changing nothing else."""
    return ";".join(part for part in value.split(";") if not _same(part, entry))


def _same(part: str, entry: str) -> bool:
    return part.rstrip("\\").casefold() == entry.rstrip("\\").casefold()


def add_to_path(directory: Path) -> None:
    _change_path(lambda value: with_entry(value, str(directory)))


def remove_from_path(directory: Path) -> None:
    _change_path(lambda value: without_entry(value, str(directory)))


def _change_path(change: Callable[[str], str]) -> None:
    """Change the PATH of this user, which is not the one of the whole machine."""
    if sys.platform == "win32":
        import winreg

        access = winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, ENVIRONMENT_KEY, access=access
        ) as key:
            try:
                before, kind = winreg.QueryValueEx(key, PATH_VALUE)
            except FileNotFoundError:
                before, kind = "", winreg.REG_EXPAND_SZ
            if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                raise OSError("The PATH of this user is damaged; it was not changed.")

            after = change(before)
            if after == before:
                return
            # The type decides whether %VARIABLES% in it are replaced.
            if after:
                winreg.SetValueEx(key, PATH_VALUE, 0, kind, after)
            else:
                winreg.DeleteValue(key, PATH_VALUE)
        _announce()


def _announce() -> None:
    """Tell running programs, so that a new terminal has the new PATH."""
    if sys.platform == "win32":
        import ctypes

        broadcast, setting_changed, abort_if_hung = 0xFFFF, 0x001A, 0x0002
        ctypes.windll.user32.SendMessageTimeoutW(
            broadcast, setting_changed, 0, "Environment", abort_if_hung, 1000, None
        )


# --- Keys and settings --------------------------------------------------------


def delete_state() -> None:
    """Delete the app's keys and settings, and nothing else.

    Always the default directory: another one was the user's own choice and may
    hold other files.
    """
    state = paths.user_state_directory(os.environ, Path.home(), windows=True)
    reject_links(state)
    if state.exists():
        shutil.rmtree(state)


def main(arguments: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if arguments is None else arguments
    if len(arguments) != 1 or arguments[0] not in STEPS:
        print(f"Expected one of: {', '.join(STEPS)}.", file=sys.stderr)
        return 2

    windows_app.ignore_terminal()
    ownership.own_new_files()
    try:
        return STEPS[arguments[0]]()
    except (OSError, ValueError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
