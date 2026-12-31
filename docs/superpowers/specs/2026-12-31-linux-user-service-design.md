# Per-user setup on Linux: design

Status: the approach was chosen by the project owner on 2026-12-31; this document waits for approval.

## Intent

MintWeir is a tool for people on their own computers. On Windows it runs as an app of the user, without
administrator rights. On Linux the packages only offer a service for the whole machine, so that setup, the
Azure sign-in and every Azure command need `sudo`. Linux should work like Windows by default, and offer the
shared service to those who want it.

## The rule

**Whoever runs `mintweir setup` decides**, as with Docker's rootless and system modes:

| | `mintweir setup` | `sudo mintweir setup` |
| --- | --- | --- |
| For | this user | everyone in the group `mintweir-users` |
| Runs as | the user, in their systemd | the account `mintweir`, in the system's systemd; never as root |
| Runs while | the user is signed in | the machine is on |
| State | `~/.local/state/mintweir` | `/var/lib/mintweir` |
| Azure key belongs to | the user | the account `mintweir-admin`; the service can read it |
| Azure sign-in belongs to | the user | the account `mintweir-admin`; the service cannot read it |
| Local proxy key readable by | the user's programs | the group `mintweir-users` |

The right column is what 0.4.0 does, except that files and commands there belong to root; see
[Nothing runs as root](#nothing-runs-as-root).

## Goals

- For a user's own setup, nothing but installing the package needs `sudo`.
- In the shared setup, no Azure, network or proxy code runs as root, and no key belongs to root.
- The user's systemd holds the port, starts the proxy at sign-in and restarts it after a crash.
- A 0.4.0 installation keeps working after the upgrade, without any action.
- One `mintweir service start|stop|restart|status` for Windows, the user's service and the shared one.

## Non-goals

- Giving the users of the shared setup the Azure key. They only ever get the proxy's own key.
- Moving a shared setup to a user or back.
- Installing without `sudo`, from a tarball for example.
- A per-user service on systems without systemd. There, `mintweir start` runs in the foreground, as today.

It has failed if someone manages the wrong setup without noticing, or if an upgrade stops a shared proxy.

## Approaches considered

| Approach | Trade-off | Decision |
| --- | --- | --- |
| **Both, chosen by who runs setup** | two modes to test; a clear rule must tell them apart | **chosen by the project owner** |
| Only per user | least code, but breaks 0.4.0, servers and shared machines | rejected |
| Only shared, as today | no work, but needs `sudo` and differs from Windows | rejected |

## Which setup a command uses

`--state-dir` and `MINTWEIR_STATE_DIR` still win. Otherwise, for the installed packages only:

1. **Root** always uses the shared setup.
2. **Another user** uses their own setup if they have one.
3. **Without one, commands that only use a proxy** (`configure`, `check`, `status`, `stats`, `watch`, `report`,
   `replay` and `service status`) use the shared setup if there is one.
4. **All other commands** use the user's own directory. If only a shared setup exists, commands that manage an
   account stop and say both ways: `sudo mintweir ...` for the shared proxy, `mintweir setup` for an own one.
   This keeps the hint that people with 0.4.0 get today when they forget `sudo`.

This moves from the shell wrapper into `shared/paths.py`, where it can be tested. `mintweir service status` and
`setup` name the setup that they work on.

## The user's service

- `setup` writes `mintweir.service` and `mintweir.socket` to `~/.config/systemd/user`, with the port and the state
  directory in them. They have the same `Type=notify`, the same restart rules and the same socket that holds the
  port as the system units.
- They are not files of the package. Changing `packaging/build.py` to add some would make everyone download the
  runtime of about 200 MB again, which has not changed since 0.4.0. They only start `/usr/bin/mintweir`, so a new
  version works with old ones, and do nothing once the package is removed.
- Protections that a user's systemd can always apply stay, such as `NoNewPrivileges` and `UMask`. Those that need
  a system service, such as a separate account and `ProtectSystem`, do not.
- It stops when the user signs out everywhere. The README names `loginctl enable-linger` for those who want it to
  keep running.
- Without a reachable user systemd (a container, or a shell started with `su`), `setup` saves everything and says
  how to start the proxy.

`proxy/service.py` gets an object that knows which systemd it talks to, instead of a second copy of the module.

## Nothing runs as root

In 0.4.0, `sudo mintweir ...` runs entirely as root, including the Azure libraries, and root owns the keys. The
packages will create two accounts instead of one. Neither has a password, a shell or a home directory:

| Account | Does | Can |
| --- | --- | --- |
| `mintweir` (exists) | runs the proxy | read the Azure key and the settings, write its telemetry, nothing else |
| `mintweir-admin` (new) | runs `setup`, the sign-in and the Azure commands | read and write the shared state |

Two accounts, because the proxy handles whatever clients send. If it were taken over, it could then neither
change its own configuration nor use the Azure sign-in, which can manage the whole Azure account.

- **`sudo` stays necessary** to act for the whole machine. The command starts as root, opens the files that the
  caller names (`--key-file`, `--snapshot`), and then continues in a process that has become `mintweir-admin` for
  good. Only the few calls to `systemctl`, and the drop-in file with the port, stay with the small part that is
  still root. They take a checked port number and nothing else.
- **Upgrade from 0.4.0:** the package gives the files in `/var/lib/mintweir` to `mintweir-admin`, with the same
  modes and groups. The running service only needs the group, so it is not affected.
- **Removal:** the accounts stay, as deb and RPM packages commonly leave them, because files could still belong to
  them. `apt purge` deletes the files.
- Root can of course still read everything on the machine.

## Both on one machine

- Each has its own port. `setup` refuses a port in use, as today, and suggests the next free one when the shared
  proxy has the default.
- `configure` may replace an entry in Copilot's or Codex's settings that is ours except for the port and the path
  of the key, so that a user can change from the shared proxy to their own. Today it refuses another path.

## Upgrade and removal of the packages

- **Shared service:** as today.
- **Users' services:** the package asks the systemd of every signed-in user to reload its units, and to restart
  `mintweir` only if it runs (`systemctl --user --machine=USER@`). A failure there prints a hint and never fails the
  upgrade. Users who are not signed in get the new version at their next sign-in.
- **Removal** stops the users' services in the same way. Their keys and settings stay, also after `apt purge`: a
  package must not delete files in home directories. The README says which directory to delete.

## Documentation

The README describes the per-user setup first, without `sudo`, which then fits Windows too: most of the Windows
translation table disappears. The shared setup becomes its own section.

## Testing

- Unit tests for the rule above, for both kinds of service with a fake `systemctl`, and for the changed `configure`.
- `packaging/test-install.sh` also sets up a user of their own next to the shared service: no `sudo`, start, port
  held, crash, upgrade, both proxies at once, removal. It needs a system with systemd and a real user session.
- An upgrade from the published 0.4.0 packages with a shared setup, which must keep running.
- In the shared setup: no file belongs to root, no process of ours but the short privileged part runs as root, the
  proxy's account cannot read the sign-in or write the settings, and neither account can sign in.
- By hand: sign out and in on a desktop or server.

## Known limits

- Every program of the user can read the Azure key and sign-in, as on Windows. Who does not want that uses the
  shared setup.
- The port is only held while the user is signed in.

## Left to the builder

Wording of messages.
