# Windows per-user app: design

Status: reviewed by the project owner on 2026-12-30, who chose NSIS as the installer. Final approval comes
with the implementation plan.

## Intent

MintWeir installs from packages on Linux, but on Windows it needs a source checkout, `uv` and an open
terminal. This gives Windows users the same experience: one download, one `mintweir setup`, and a proxy
that is simply there when Copilot CLI or Codex CLI needs it.

It is for people on their own PCs. The clients run in the user's own session, so the proxy does too.

## Goals

- Install, upgrade and uninstall without administrator rights and without Python, `uv` or Git.
- Start hidden when the user signs in, and restart after a crash.
- Hold the port for as long as the app runs, also while the server loads, restarts or fails.
- Keep keys and settings across upgrades, and on uninstall unless the user chooses to delete them.
- Run the test suite on Windows in CI (continuous integration).
- Be ready for free signing by SignPath Foundation, without depending on it.

## Non-goals

- A Windows service for several users of one machine. It would reuse the runtime, the port handling and
  the CI from here, but needs its own account, file permissions and an administrator installer.
- Native Arm builds: seven locked dependencies have no Windows Arm wheel.
- A tray icon, a graphical setup, automatic updates, or a winget package. Winget can follow later.
- Encrypting the key files. Programs running as the user could still decrypt them.

It has failed if a user must understand Python to install it, if an uninstall silently deletes keys, or
if the Linux packages change their behavior.

## Approaches considered

| Approach | Trade-off | Decision |
| --- | --- | --- |
| **A. Per-user app** | No administrator; programs running as the user can read the Azure key | **Chosen by the project owner, 2026-12-30** |
| B. Windows service | Keeps the Azure key from the proxy's users, but needs an administrator and much more work | Later, if shared machines matter |
| C. PowerShell script with `uv` | Little work, but downloads and resolves dependencies on every PC | Rejected |

For the installer, **NSIS** (Nullsoft Scriptable Install System), chosen by the project owner: it is under the
zlib/libpng license, makes one `.exe`, installs per user, can ask a question during uninstall, and has a
hook for signing the uninstaller. A trial confirmed all of this. Rejected:

- **Inno Setup:** equally capable, but its license is not OSI-approved (Open Source Initiative), and its
  authors ask commercial users to buy one.
- **MSIX:** Windows only installs signed packages, which would make signing a precondition.
- **MSI** (Windows Installer package): suited to managed, machine-wide installation, which is approach B.

## What the user sees

| Step | Behavior |
| --- | --- |
| Install | `MintWeir-setup.exe`, no administrator prompt. Adds `mintweir` to the user's `PATH`. Ends by saying to run `mintweir setup` in a new terminal |
| Set up | `mintweir setup`, with today's questions and flags. Then it starts the app and waits until it answers |
| Control | `mintweir service start`, `stop`, `restart`, `status` |
| Upgrade | Run the newer installer. A running proxy is stopped and started again; one that was stopped stays stopped |
| Uninstall | From Windows Settings. Asks whether to delete keys and settings too; the default, and a silent uninstall, keep them. It deletes only the default state directory, and never follows a link |

- `service stop` lasts until the next sign-in or `service start`.
- `service status` shows whether it runs, its port, since when, the number of restarts and the log's path.
  `mintweir status` keeps showing limits and queues.
- `mintweir start` still runs the proxy in the foreground, and says so if the app already has the port.
- Before `setup` there is nothing to serve: the app exits quietly at sign-in, as the systemd unit does.
- Uninstalling does not revoke the Azure key, remove the firewall rule or edit the Copilot and Codex
  files. The README says how to do each.

## Files

| Where | What |
| --- | --- |
| `%LOCALAPPDATA%\Programs\MintWeir` | Python, the dependencies, the proxy, `mintweir.exe`. Replaced by an upgrade |
| `%LOCALAPPDATA%\mintweir\.secrets` | `foundry.json` (Azure key), `azure-login.json` (Azure sign-in), `proxy.key`. Unchanged from today |
| `%LOCALAPPDATA%\mintweir\.local` | settings, snapshots, firewall journals, telemetry, and new: `logs` |

Files written by `private_files.atomic_write` were checked on Windows: only their owner, SYSTEM and
administrators can read them, even in a folder that is shared with other users. No change is needed.

The installer leaves a marker file beside Python. It tells the installed app from a copy installed with
`pip`, which has the same state directory but no app to manage.

## How it runs

```text
sign-in -> supervisor (pythonw.exe, no window)
             holds 127.0.0.1:PORT with SO_EXCLUSIVEADDRUSE
             starts, watches and restarts -> LiteLLM server (one worker)
             answers "mintweir service ..." on a named pipe
```

**Supervisor.** A small process that never imports LiteLLM. It restarts a failed server after 10 seconds
without giving up, as the systemd unit does, and keeps the port throughout. If the port is taken it
logs that and exits, because clients must not be sent elsewhere.

**Port handover.** The supervisor sends the server a copy of the listening socket (`socket.share`) over
the server's standard input. Two rules, both found by experiment:

- The server must use asyncio's `SelectorEventLoop`. The Windows default ties a listening socket to the
  first process that uses it, and every later server fails to accept (WinError 87). This loop handles
  at most 512 sockets, which is plenty for one person's clients.
- Standard input stays open. When it closes, the server shuts down cleanly. This replaces SIGTERM, which
  Windows lacks, and also ends the server if the supervisor dies. A server that has not stopped after 5
  seconds is terminated.

`serve_inherited_listener` already guards against changes in `uvicorn.Server.run`; the Windows path uses
the same guard. `start` and `launch` use the same handover, which closes the gap that `own_port`
documents today: on Windows the port is free while LiteLLM loads.

**Control.** A named pipe through `multiprocessing.connection`, byte messages only. Each start writes a new
random token to a private file in `.local`, and the pipe accepts only that. `proxy.key` is not used, so that
replacing it cannot lock the user out of `service stop`. Creating the pipe fails if it exists, which also
ensures a single instance.

**Leftovers.** Windows may end everything at sign-out without a cleanup. The next start removes the old
runtime directory, which holds the generated configuration but no key.

**Start at sign-in.** A value under the user's `Run` registry key. It needs no administrator and appears
in Task Manager's startup list, where users expect to turn such things off. `setup` writes it, not the
installer, so nothing starts before there is something to serve.

**Log.** `.local\logs\proxy.log`, 5 MB with three older files. It holds what the systemd journal gets on
Linux: no keys and no request contents.

## Where the code goes

| Part | Change |
| --- | --- |
| `proxy/process.py`, `proxy/server/main.py` | socket handover, selector loop and stop by closed input on Windows |
| `proxy/supervisor.py` (new) | runs, watches and restarts the server; works on every system, so that it is tested on all |
| `proxy/windows_app.py`, `proxy/control.py` (new) | the installed app, its sign-in entry, and the pipe that controls it |
| `proxy/windows_install.py` (new) | what the installer calls: `PATH`, stopping and starting around an upgrade, deleting the state |
| `proxy/service.py` | stays about systemd; `setup` picks one of the two |
| `cli/proxy.py` | the `service` commands. Outside the Windows app they fail and name what to use instead |
| `setup/apply.py`, `setup/plan.py` | start the app; recognize its port as the proxy's own |
| `proxy/clients/codex.py` | accept a profile saved with Windows line endings, which it refuses today |
| `packaging/windows/` (new) | build script, NSIS script, launcher, installation test |

The Windows build imports what it needs from `packaging/build.py`, which does not change. The version of the
Linux runtime package depends on that file, so Linux users have nothing to download again.

## Build and release

- Built on a Windows runner from `uv.lock`, with the same Python version, exclusions and
  forbidden packages as the Linux runtime. It has no compiled modules: the app may write next to its sources, so
  Python compiles what it needs. A `litellm/enterprise` directory also fails the build.
- One installer rather than two packages: Windows has no package manager to combine them. A trial
  payload was 494 MB installed and about 106 MB compressed.
- The longest installed path is 151 characters below the program directory, whose own path rarely takes
  more than 82. Windows allows 259 in all, so the build fails above 170.
- `bin\mintweir.exe` is a launcher of about 20 lines of C#, built from this repository with the compiler that
  is part of Windows. A `.cmd` file would let `cmd.exe` reinterpret arguments, which `launch` already
  avoids for Copilot. Only `bin` is on the `PATH`, so that the bundled Python never replaces the user's.
- NSIS cuts off strings after 1024 characters, which has destroyed long `PATH` values in other
  installers. The bundled Python therefore edits `PATH`, and the NSIS script never reads it.
- `MintWeir-setup.exe` joins the release under a name without a version, and `SHA256SUMS`.
- **Signing:** apply to SignPath Foundation. When accepted, the workflow has the installer, uninstaller
  and `mintweir.exe` signed, and the README gets the code signing policy that their terms require. Until
  then releases are unsigned, and the README explains the Windows warning.

## Testing

- **CI:** the test suite also runs on Windows, split into parallel jobs. The four tests that fail there
  today are fixed first: one is the line-ending problem above; three cannot delete an open log file.
- **Unit tests** cover the supervisor's restart, stop and port rules with a small fake server. A test with
  the real server kills it and checks that the next one answers on the same port.
- **Coverage:** Windows-only code stays thin. The floor is not lowered.
- **`packaging/windows/test-install.ps1`** mirrors `packaging/test-install.sh`, for a disposable machine
  without Python: install, set up with a made-up key, `check`, `configure`, crash the server, sign out and
  in, upgrade, uninstall both ways. A second user must fail to read the keys or take the port.
- **Live acceptance test,** once, before the first release, with the project owner's Azure account: in the
  test machine the owner runs `mintweir setup` and signs in, then `check`, and one short request each
  from Copilot CLI and Codex CLI. Only those requests are billed. Afterwards the owner runs `mintweir logout`
  and the machine goes back to its clean checkpoint. No key enters the repository, CI, a log or a chat.

## Known limits

- The port is only held while the user is signed in. With several users on one PC, another one could
  listen there at other times, and two people need different ports.
- Programs running as the user can read the Azure key and the Azure sign-in, as in a checkout today.
- Company policy or Smart App Control may block it. Signing the installer may not be enough, because the
  bundled Python and libraries are not signed.

## Left to the builder

Messages and their exact wording, and the pipe's message format.
