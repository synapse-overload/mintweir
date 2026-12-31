# Per-User Setup on Linux Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `mintweir setup` sets up a proxy of the user in their own systemd, without `sudo`; `sudo mintweir setup` keeps the shared one, and no longer runs its Azure code as root.

**Architecture:** `shared/paths.py` decides which state a command uses. `proxy/service.py` talks to the system's or the user's systemd through one class. A new `shared/privileges.py` turns root into `mintweir-admin` or `mintweir`.

**Tech Stack:** Python 3.15.2, systemd 255 or newer, sysusers and tmpfiles, nfpm.

**Spec:** `docs/superpowers/specs/2026-12-31-linux-user-service-design.md`

## Global Constraints

- A shared setup from 0.4.0 keeps working after the upgrade without any action.
- `packaging/build.py` does not change, so that users do not download the runtime of 200 MB again.
- `proxy/` imports only `shared/`; only `cli/` imports Click.
- Windows does not change.
- Tests that need root, users or systemd run only in the disposable system `mintweir-test`.
- `AGENTS.md` applies. Branch: `feat/linux-user-service`, on top of `build/sources-only`.

## Review Focus

1. **A user of a 0.4.0 machine who forgets `sudo`** gets both ways explained, and nothing is written.
2. **Root's own shell variables or an existing own setup of root** never redirect `sudo mintweir` to another state.
3. **A home directory with spaces or `%`** works in the unit files.
4. **`--key-file` in a private home directory** still works with `sudo`.
5. **Upgrading while several users are signed in**, one with a broken service, still succeeds.

---

### Task 1: Which setup a command uses

**Files:** Modify `mintweir/shared/paths.py`, `mintweir/shared/system_state.py`, `mintweir/cli/foundry.py`, `mintweir/setup/command.py`, `packaging/mintweir.sh`. Test: `tests/shared/test_paths.py`, `tests/proxy/test_service.py`

**Produces:** `paths.SHARED_STATE`, `paths.is_packaged() -> bool`, `paths.own_state() -> Path`, `paths.use(state: Path) -> None` (sets the variable, for child processes too).

- [ ] Tests: root gets the shared state; a user gets their own if it has `foundry.json`; otherwise the shared one if that is set up; otherwise their own; the variable wins; a checkout and Windows do not change; `setup`, `login` and `logout` of a user always use their own; other account commands on a shared state print both ways and exit 1.
- [ ] Implement. The wrapper only starts Python.

### Task 2: Not as root

**Files:** Create `mintweir/shared/privileges.py`. Modify `system_state.py`, `cli/foundry.py`, `cli/proxy.py` (`start`), `setup/command.py`, `setup/plan.py`, `setup/apply.py`, `packaging/systemd/mintweir.sysusers`, `mintweir.tmpfiles`, `packaging/scripts/postinstall.sh`. Test: `tests/shared/test_privileges.py`, `tests/setup/test_setup.py`

**Produces:** `privileges.become(account: str) -> None` (for good), `privileges.run_as(account: str, action: Callable[[], int]) -> int` (in a child process). Both do nothing special unless root works on the shared state.

- [ ] Tests, as root in the test system: after `become`, user, groups and saved ids are the account's, and root cannot be regained; `run_as` returns the status and leaves the caller root; a failure to change fails closed.
- [ ] `OfflinePlan` holds the key and the snapshot's text, read before the rights are given up.
- [ ] `setup` runs in `run_as("mintweir-admin")`; then root restarts the service with the saved, checked port. The other account commands `become("mintweir-admin")`. `start` as root becomes `mintweir`.
- [ ] `share` changes only the group, which `mintweir-admin` may do as a member of both groups.
- [ ] The packages give files that belong to root to `mintweir-admin`, once.

### Task 3: The user's systemd

**Files:** Create `mintweir/data/user.service`, `user.socket`. Modify `mintweir/proxy/service.py`, `proxy/process.py` (message), `setup/apply.py`, `setup/screens.py` (free port), `cli/proxy.py`, `shared/paths.py`. Test: `tests/proxy/test_service.py`, `tests/test_cli.py`

**Produces:** `service.available()`, `holds_port()`, `restart(port)` as before, for whichever systemd applies; new `check_available()`, `start()`, `stop() -> bool`, `show_status() -> int`, the same as in `windows_app.py`.

- [ ] Tests with a fake `systemctl`: every call to the user's systemd has `--user`; the units go to `~/.config/systemd/user`, with port and state in them; `%` and spaces are escaped; without a reachable user systemd nothing is called; `mintweir service` works for both kinds, and changing the shared one without root says to use `sudo`.
- [ ] Setup of a user starts the service before it changes the firewall, as on Windows, with the same final text.

### Task 4: Changing from the shared proxy to one's own

**Files:** Modify `mintweir/proxy/clients/copilot.py`, `configure.py`. Test: `tests/proxy/test_proxy.py`

- [ ] `configure` replaces the address and key command of an entry whose key command reads the proxy key of the other setup, and refuses any other difference as today.

### Task 5: Packages

**Files:** Modify `packaging/scripts/*.sh`, `packaging/test-install.sh`, `CONTRIBUTING.md`

- [ ] After an upgrade: for every active `user@UID.service`, reload and `try-restart mintweir.service`; failures print one hint. On removal, stop and disable there.
- [ ] `test-install.sh`: a user's own setup beside the shared one, access checks for both accounts, crash, upgrade, removal; and an upgrade from the 0.4.0 packages given as a second argument.
- [ ] Run it in `mintweir-test`, and for RPM in a Fedora container with systemd there.

### Task 6: Documentation

- [ ] README: per-user first, without `sudo`; the shared setup as its own section; shorter Windows table; removal; `loginctl enable-linger`; `az login` no longer serves the shared setup. `CONTRIBUTING.md`, `AGENTS.md`.

### Task 7: Review and pull request

- [ ] Full suite in `mintweir-test` with coverage, linters, both type checks; one independent review; fix; push; add to the stack on top of #42.
