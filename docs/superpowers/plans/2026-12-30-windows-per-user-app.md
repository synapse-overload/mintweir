# Windows Per-User App Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `MintWeir-setup.exe` installs MintWeir for one Windows user, without administrator rights, as an app that starts at sign-in and always holds its port.

**Architecture:** A supervisor process listens on the port and hands each LiteLLM server a copy of the socket over standard input. The `mintweir service` commands and `setup` control it over a named pipe. NSIS (Nullsoft Scriptable Install System) only copies files and calls the bundled Python for everything else.

**Tech Stack:** Python 3.15.2, LiteLLM as locked, `multiprocessing.connection`, `winreg`, NSIS 3, a C# launcher built with the .NET Framework compiler of Windows, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-12-30-windows-per-user-app-design.md`

## Global Constraints

- No administrator rights at any point; x64 only.
- Program: `%LOCALAPPDATA%\Programs\MintWeir`. State: `%LOCALAPPDATA%\mintweir`. Only `bin` goes on `PATH`.
- Restart a failed server after 10 seconds, without limit. Terminate one that has not stopped after 5 seconds.
- Log: `.local\logs\proxy.log`, 5 MB, three older files.
- Uninstall keeps keys and settings by default, and always when silent.
- The systemd service and the Linux packages keep their behavior.
- Never print or log a key or token. Tests never call Azure.
- `AGENTS.md` applies: option classes, `mintweir/cli/` alone imports Click, `sys.platform == "win32"` branches with `else` for mypy, coverage floor of 92 never lowered, Conventional Commits. Run every command under "Commands" there before each commit.
- Work on the branch `feat/windows-app`.

## Review Focus

1. **The port is taken at sign-in** by another program: the app logs it and exits, and `service start` names the port and the log (Task 4).
2. **The user's `PATH` is long, or holds `%VARIABLES%`:** every other entry and the value's type survive install and uninstall (Task 5).
3. **`setup` runs again with another port** while the app runs: the app moves to the new port (Task 4).
4. **Credentials are damaged or missing after a restart:** the app keeps the port, logs one line per attempt and recovers when they are repaired (Task 3).
5. **The state directory is a junction** when the user chooses to delete keys: nothing outside it is deleted (Task 5).

---

### Task 1: The test suite passes on Windows, and CI proves it

**Files:** Modify `mintweir/proxy/clients/codex.py`, `tests/proxy/test_proxy.py`, `tests/proxy/server/test_client_routes.py`, `tests/proxy/server/test_websockets.py`, `.github/workflows/ci.yml`

- [ ] **Step 1: Write the failing test** `test_codex_accepts_a_profile_saved_with_windows_line_endings` in `ProxyTests`: configure, rewrite the profile's bytes with `\n` replaced by `\r\n`, configure with `--port 4555`.
  ```python
  self.assertEqual(proxy_cli.main([*args, "--port", "4555"]), 0)
  self.assertIn(b":4555/v1", profile.read_bytes())
  ```
- [ ] **Step 2:** Run it; expect `1 != 0`.
- [ ] **Step 3:** In `_load_profile`, remove a trailing `\r` from the header before comparing it. `test_codex_refuses_edits_to_either_file` must still pass.
- [ ] **Step 4:** Find why the three `ServerTests` cannot delete `log`. Suspect: `server.kill()` ends only the virtual environment's redirector, and the real Python still holds the file. Confirm it by listing the child processes, then start the tests' server as `launch._spawn_proxy` does, without the redirector. Do not ignore cleanup errors.
- [ ] **Step 5:** Add the job `Windows test (${{ matrix.part }})` on `windows-2025`, with two parallel parts: `tests/proxy/server`, and everything else. Pin `setup-uv` like the other jobs, with the checksum of its Windows build.
- [ ] **Step 6:** Run the full suite on Windows; expect no failures. Commit: `fix(proxy): accept a Codex profile with Windows line endings`, then `ci: run the tests on Windows`.

### Task 2: The port is held on Windows

**Files:** Modify `mintweir/proxy/process.py`, `mintweir/proxy/server/main.py`, `mintweir/proxy/launch.py`, `mintweir/proxy/address.py`. Test: `tests/proxy/test_process.py` (new)

**Interfaces — produces:**
- `process.open_listener(port: int) -> socket.socket` (replaces `_open_listener`; on Windows with `SO_EXCLUSIVEADDRUSE`)
- `process.spawn_server(listener: socket.socket, config: Path, port: int, environment: dict[str, str], *, command: Sequence[str] = ..., **options: Any) -> subprocess.Popen[bytes]`; the caller keeps the listener
- `process.stop_proxy(process) -> None`, unchanged signature
- `LISTENER_VARIABLE` is a descriptor number, or `"stdin"` on Windows

- [ ] **Step 1: Write the failing tests**, with a small `asyncio` child that calls `serve_inherited_listener`'s receiving part:
  - `test_a_second_server_answers_on_the_same_listener`: spawn, request, `kill()`, spawn, request; both replies are 200.
  - `test_nobody_else_can_take_the_port`: with the listener open and no server, binding with `SO_REUSEADDR` raises `OSError` (Windows only).
  - `test_stopping_ends_the_server_cleanly`: after `stop_proxy` the return code is 0 (Windows only).
  - `test_the_server_ends_with_its_parent`: closing the pipe without `stop_proxy` ends the child within 5 seconds (Windows only).
- [ ] **Step 2:** Run them on Windows; expect failures, because `own_port` yields `None`.
- [ ] **Step 3: Implement.** Parent on Windows: `stdin=PIPE`, write `base64(listener.share(process.pid))` and a newline, keep the pipe open. Child: `socket.fromshare`, then a daemon thread reads standard input to its end and sets `server.should_exit = True`; `config.loop = "asyncio:SelectorEventLoop"` before `Server.run`. The guard on `Server.run`'s signature covers both systems. `stop_proxy` closes standard input first on Windows.
- [ ] **Step 4:** `own_port` always yields a socket. Remove `launch`'s `stdin=DEVNULL` on Windows, and the skips named "Windows does not pass on the socket".
- [ ] **Step 5:** Add `test_the_real_server_survives_a_kill` to `test_websockets.py`: the real entry point, killed once, answers `/v1/models` again on the same port.
- [ ] **Step 6:** All tests pass on Windows and Linux. Run the `verify-proxy-contract` skill, because this touches the server's entry point. Commit: `fix(proxy): hold the port on Windows while the server loads`.

### Task 3: The supervisor

**Files:** Create `mintweir/proxy/supervisor.py`. Test: `tests/proxy/test_supervisor.py`

**Interfaces — produces:**
```python
@dataclass(frozen=True)
class State:
    port: int
    running: bool
    since: float | None  # time.time() of the current server's start
    restarts: int
    problem: str | None  # why the last start failed; never a key


class Supervisor:
    def __init__(
        self,
        port: int,
        spawn: Callable[[], subprocess.Popen[bytes]],
        *,
        delay: float = 10,
    ) -> None: ...
    def run(self) -> None: ...  # returns after stop()
    def stop(self) -> None: ...  # from any thread
    def restart(self) -> None: ...  # from any thread; at once, not counted
    def state(self) -> State: ...
```

- [ ] **Step 1: Write the failing tests**, with real short-lived child processes and `delay=0.05`:
  - `test_a_crashed_server_is_started_again`: `state().restarts` reaches 3.
  - `test_stop_ends_the_server_and_run`: `run` returns within 6 seconds, the child has exited, and nothing is spawned later.
  - `test_stop_does_not_wait_for_the_delay`: with `delay=60`, `run` returns within 1 second after a crash.
  - `test_restart_uses_a_new_process_and_does_not_count`.
  - `test_a_failed_spawn_is_retried_and_reported`: `spawn` raises `ValueError("Invalid settings")` twice, then works; `problem` holds the text and then `None`.
- [ ] **Step 2:** Run them; expect an import error.
- [ ] **Step 3:** Implement with one `threading.Condition`. `spawn` errors to retry: `OSError`, `ValueError`, `yaml.YAMLError`.
- [ ] **Step 4:** Tests pass on both systems. Commit: `feat(proxy): add a supervisor that restarts the server`.

### Task 4: The app and its commands

**Files:** Create `mintweir/proxy/windows_app.py`. Modify `mintweir/cli/proxy.py`, `mintweir/setup/apply.py`, `mintweir/setup/plan.py`, `mintweir/shared/paths.py`. Test: `tests/proxy/test_windows_app.py`, `tests/test_cli.py`, `tests/setup/test_setup.py`

**Interfaces:**
- Consumes: `open_listener`, `spawn_server`, `Supervisor`, `State`
- Produces, with the same meaning as in `proxy/service.py`: `available() -> bool`, `holds_port() -> bool`, `restart(port: int) -> bool`
- Also: `register() -> None` and `unregister() -> None` (the sign-in entry), `start() -> None`, `stop() -> bool` (whether it ran), `status() -> State | None`, `run_app() -> int` (what `pythonw.exe -I -m mintweir.proxy.windows_app run` executes), `paths.logs() -> Path`, `MARKER = "mintweir-app"` beside `python.exe`

- [ ] **Step 1: Write the failing tests:**
  - `test_available_needs_the_marker_and_the_default_state`: false for a checkout, a `pip` copy, or with `MINTWEIR_STATE_DIR` set.
  - `test_the_app_exits_without_credentials`: `run_app()` returns 0 and opens no port.
  - `test_a_taken_port_is_logged_and_ends_the_app`: returns 1; the log names the port.
  - `test_a_second_app_refuses_to_run`: returns 0 and leaves the first running.
  - `test_commands_need_the_token`: a pipe client with another key gets `AuthenticationError`, and the app still answers `status` afterwards.
  - `test_restart_with_another_port_moves_the_app`, `test_restart_with_the_same_port_keeps_the_listener`.
  - `test_the_log_rotates`: 5 MB, `backupCount` 3.
  - `test_unregister_without_a_value_is_fine`, against a temporary registry key as in Task 5.
  - `test_start_in_the_foreground_names_the_running_app`: `mintweir start` fails with one line that names `mintweir service stop`.
  - CLI: `service status` prints `running` or `stopped`, the port, the restarts and the log's path. Outside the app all four commands fail with one line that names `mintweir start`, or `sudo systemctl` on a system-wide installation.
  - Setup: `apply` calls `restart(port)` of the app when it is available, and of systemd as before.
- [ ] **Step 2:** Run them; expect import errors.
- [ ] **Step 3: Implement.**
  - The app: read port, open listener, open the pipe, supervise. `spawn` runs `prepare_proxy`, reads `proxy.key` and writes the configuration to `.local\run`, which each start empties.
  - Pipe name: `\\.\pipe\mintweir-` and the first 16 hexadecimal digits of the SHA-256 of the state directory. Token: 32 random bytes in `.local\app.token` through `atomic_write`. Commands: `b"status"`, `b"stop"`, `b"restart"`; replies are JSON.
  - A thread copies the server's output to a `RotatingFileHandler`; the app's own `sys.stderr` goes there too.
  - `start()` spawns `pythonw.exe` with `DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`. `start` and `restart` wait up to 5 minutes for `check.get_json(port, key, STATUS_PATH)`; a failure names the log and `State.problem`.
  - `restart(port)` also calls `register()`, so `setup` turns on the start at sign-in. The `Run` value is named `MintWeir`: `"<program>\pythonw.exe" -I -m mintweir.proxy.windows_app run`.
- [ ] **Step 4:** Tests pass; `tests/test_layout.py` passes unchanged. Commit: `feat(proxy): run as an app on Windows`, `feat(cli): add the service commands`.

### Task 5: What the installer calls

**Files:** Modify `mintweir/proxy/windows_app.py`. Test: `tests/proxy/test_windows_app.py`

**Interfaces — consumes** `stop`, `start`, `unregister` from Task 4; **produces** `add_to_path(directory: Path)`, `remove_from_path(directory: Path)`, `delete_state() -> None`, and the module's arguments:

| Argument | Does | Exit status |
| --- | --- | --- |
| `run` | `run_app()` | as above |
| `installed` | adds `bin` to `PATH` | 0 |
| `before-upgrade` | stops the app | 10 if it ran, else 0 |
| `after-upgrade` | starts the app again | 0 |
| `before-uninstall` | stops the app, `unregister`, `remove_from_path` | 0 |
| `delete-state` | `delete_state()` | 0 |

- [ ] **Step 1: Write the failing tests,** against a temporary key below `HKEY_CURRENT_USER\Software\MintWeirTests`:
  - `test_path_keeps_every_other_entry`: a 5000-character value of type `REG_EXPAND_SZ` that contains `%USERPROFILE%\bin`; after add and remove, value and type equal the original.
  - `test_adding_twice_adds_once`, compared without case and trailing backslash.
  - `test_a_missing_path_value_is_created_and_removed`.
  - `test_delete_state_refuses_a_junction`: raises `OSError`; the target's files remain. Create the junction with `_winapi.CreateJunction`.
  - `test_delete_state_ignores_the_environment`: with `MINTWEIR_STATE_DIR` set, that directory remains.
- [ ] **Step 2:** Run them; expect failures.
- [ ] **Step 3:** Implement with `winreg`; broadcast `WM_SETTINGCHANGE` after a change of `PATH`.
- [ ] **Step 4:** Tests pass. Commit: `feat(proxy): let an installer register the Windows app`.

### Task 6: The installer

**Files:** Create `packaging/common.py`, `packaging/windows/build.py`, `packaging/windows/installer.nsi`, `packaging/windows/launcher.cs`. Modify `packaging/build.py`. Test: `tests/test_packaging.py`

- [ ] **Step 1:** Move what both builds use from `packaging/build.py` to `packaging/common.py`: `run`, `application_version`, `PYTHON`, `NAME`, `FORBIDDEN`, `refuse_build_paths`. Add `packaging/common.py` to `runtime_inputs`, which must tolerate commits without that file. Build the Linux packages in CI; their file lists must equal those of the previous build.
- [ ] **Step 2: Write the failing tests** for `check_payload(directory: Path) -> None`: raises `SystemExit` for `litellm_enterprise*`, for `litellm/enterprise`, and for a relative path over 150 characters. Load the build script by its path: `packaging` is also the name of an installed library.
- [ ] **Step 3:** Write `build.py --nsis PATH --out DIRECTORY`: stage Python and the locked dependencies, add the wheel, remove what only development or a desktop needs, compile every module with `unchecked-hash`, build the launcher with `%WINDIR%\Microsoft.NET\Framework64\v4.0.30319\csc.exe`, write the marker, run `check_payload`, then `makensis`.
- [ ] **Step 4:** Write `launcher.cs`: run `..\python.exe -I -m mintweir.cli` with the rest of its command line unchanged, ignore Ctrl+C itself, return the exit status.
- [ ] **Step 5:** Write `installer.nsi`: `RequestExecutionLevel user`, solid LZMA, the license page, an entry under the user's `Uninstall` registry key.
  - Upgrade: `before-upgrade`, then delete the old program directory, copy, `installed`, and `after-upgrade` only after exit status 10. If a file cannot be deleted, stop with a message before anything is copied.
  - Uninstall: `before-uninstall`; ask about the keys with "No" as the default and as the silent answer; `delete-state` only after "Yes"; delete the program directory.
  - The script never reads `PATH`.
- [ ] **Step 6:** Build locally; expect `MintWeir-setup.exe` of roughly 100 to 130 MB. Commit: `build: add a Windows installer`.

### Task 7: Installation test and release

**Files:** Create `packaging/windows/test-install.ps1`. Modify `.github/workflows/packages.yml`

- [ ] **Step 1:** Write `test-install.ps1 -Installer PATH [-Previous PATH]`, for disposable machines. It mirrors `packaging/test-install.sh` with a made-up key, the same snapshot and port 4100, and fails on the first wrong result:
  - silent install; `python` still resolves as before; no app runs before setup
  - offline `setup`; `check`; `configure`; `providers.json` contains `astra`
  - `POST /cache/settings/test` with the proxy key gives 404
  - a second local user cannot read `proxy.key` or bind port 4100 (needs an administrator; otherwise reported as skipped)
  - kill the server: the port stays taken and `check` works again within 90 seconds
  - upgrade: `proxy.key` is unchanged and the app runs; repeat with a stopped app, which stays stopped
  - silent uninstall: no process, `Run` value, `PATH` entry or program directory; `foundry.json` remains
  - install again and run `delete-state`: the state directory is gone
- [ ] **Step 2:** In `packages.yml`, add a Windows build job: NSIS 3.13 from a pinned URL and SHA-256, the build, then `test-install.ps1` on the runner, which is disposable. Upload the installer.
- [ ] **Step 3:** In the release job, expect 9 files instead of 8. `SHA256SUMS` then covers the installer by itself.
- [ ] **Step 4:** Run the script in the Hyper-V machine `mintweir-test` from its clean checkpoint. Also by hand: sign out and in; the app runs without a window. Commit: `ci: build and test the Windows installer`.

### Task 8: Documentation and signing

**Files:** Modify `README.md`, `CONTRIBUTING.md`, `AGENTS.md`, `docs/run-from-source.md`

- [ ] **Step 1: README:** Windows under Install, with the download, the "Windows protected your PC" warning, upgrade and uninstall; the `service` commands beside the `systemctl` ones; the state and log directories; what uninstalling leaves in Azure, Copilot and Codex, and how to remove it; the known limits from the spec.
- [ ] **Step 2: README, code signing policy:** the text that <https://signpath.org/terms> requires, read on that day. Mark signing as planned until SignPath accepts.
- [ ] **Step 3: CONTRIBUTING:** building and testing the installer, and why the server uses the selector loop. **AGENTS.md:** the new files in the layout tables. **run-from-source:** Windows now has an installer.
- [ ] **Step 4:** Commit: `docs: describe the Windows app`.

### Task 9: Live acceptance test, with the project owner

- [ ] **Step 1:** From the clean checkpoint, install the release candidate. The owner runs `mintweir setup`, signs in and chooses the account. Nobody else sees a key.
- [ ] **Step 2:** `mintweir check` lists the deployments. One short request each from Copilot CLI and Codex CLI is answered, and `mintweir status` counts both.
- [ ] **Step 3:** The owner restarts the machine, signs in to Windows, and Copilot CLI works without any command.
- [ ] **Step 4:** `mintweir logout`, then restore the checkpoint. If setup added a firewall rule only for this test, the owner decides whether to remove it.

**After this plan:** the owner applies to SignPath Foundation. The signing step in `packages.yml`, with NSIS's `!uninstfinalize` for the uninstaller, is a separate change once the project is accepted.
