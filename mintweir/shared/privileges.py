"""Giving up root's rights, for the setup that a whole machine shares.

Changing it takes ``sudo``, but nothing that talks to Azure or to clients should run
as root. The packages create two accounts that nobody can sign in to: one owns the
configuration and the Azure sign-in, the other runs the proxy and can read only what
that needs.
"""

from collections.abc import Callable
import os
import sys
import traceback

from mintweir.shared import paths, system_state

# Neither account has a home directory; libraries must not look for one in root's.
NO_HOME = "/nonexistent"


def to_give_up() -> bool:
    """Whether this is root, working on the shared setup."""
    if sys.platform != "win32":
        return os.geteuid() == 0 and system_state.in_use()
    else:
        return False


def become(account: str) -> None:
    """Turn this process into the account for good, if it has rights to give up.

    Raises OSError if that is not possible: it never goes on as root.
    """
    if sys.platform != "win32":
        if not to_give_up():
            return

        import pwd

        try:
            entry = pwd.getpwnam(account)
        except KeyError:
            raise OSError(
                f"The account {account} is missing; install the packages again."
            ) from None

        # The account may not see root's settings, nor find the state by itself.
        paths.use(system_state.STATE)
        os.environ.update(HOME=NO_HOME, USER=account, LOGNAME=account)
        os.chdir("/")

        # The groups first: only root may change them.
        os.initgroups(account, entry.pw_gid)
        os.setresgid(entry.pw_gid, entry.pw_gid, entry.pw_gid)
        os.setresuid(entry.pw_uid, entry.pw_uid, entry.pw_uid)


def run_as(account: str, action: Callable[[], int]) -> int:
    """Run an action as the account, and return its status to root.

    In a child process, because the rights cannot be taken back. An action that
    fails unexpectedly returns 1, after its traceback.
    """
    if sys.platform != "win32":
        sys.stdout.flush()
        sys.stderr.flush()
        child = os.fork()
        if child == 0:
            status = 1
            try:
                become(account)
                status = action()
            except KeyboardInterrupt:
                status = 130
            except BaseException:
                traceback.print_exc()
            finally:
                try:
                    sys.stdout.flush()
                    sys.stderr.flush()
                finally:
                    # Not sys.exit: the rest of the program belongs to the caller.
                    os._exit(status)

        try:
            _, result = os.waitpid(child, 0)
        except KeyboardInterrupt:
            # The child received it as well, and may still have to clean up.
            os.waitpid(child, 0)
            raise
        return os.waitstatus_to_exitcode(result)
    else:
        raise NotImplementedError
