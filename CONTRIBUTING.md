# Developing the proxy

This is for changing the code. To use the proxy, read the [README](README.md); to start it from a
checkout, [docs/run-from-source.md](docs/run-from-source.md).

## Where things are documented

| Document | Contents |
| --- | --- |
| [AGENTS.md](AGENTS.md) | module layout, commit format, code conventions and what must never be committed, for people and coding agents alike |
| [docs/litellm-primer.md](docs/litellm-primer.md) | the LiteLLM concepts used here, and how the proxy uses or overrides each; start here |
| [docs/admission-control.md](docs/admission-control.md) | how admission control works, and why |
| [.agents/skills/README.md](.agents/skills/README.md) | the skills and the reviewer role shared by the coding agents |
| [SECURITY.md](SECURITY.md) | how to report a vulnerability privately |

The README and [docs/rate-limiting.md](docs/rate-limiting.md) are for users. Update them in the
same change that alters what a user sees or types; put reasons, evidence and internals in the
documents above.

## The two setups on Linux

**Whoever runs `setup` decides:** root sets up the proxy that the machine shares, anyone else one of their own.
`shared/paths.py` picks the state for every command: a chosen directory first, then for root the shared one, and
for a user their own, or the shared one if they have none.

| | A user's own | Shared |
| --- | --- | --- |
| State | `~/.local/state/mintweir` | `/var/lib/mintweir` |
| systemd | the user's; `setup` writes the units from `mintweir/data/user.*` to `~/.config/systemd/user` | the system's; the units are in `packaging/systemd` |
| Runs as | the user | the account `mintweir` |

`proxy/service.py` handles both. The user's units are not files of the packages, because `packaging/build.py`
decides the version of the runtime package: changing it makes everyone download 200 MB again.

**Neither the proxy nor anything that talks to Azure runs as root.** The packages create two accounts that nobody can sign in to:

| File in `/var/lib/mintweir` | Belongs to | Who else can read it |
| --- | --- | --- |
| `.secrets/foundry.json`, the Azure key | `mintweir-admin` | the proxy, as `mintweir` |
| `.secrets/proxy.key`, the port and endpoint, the deployment snapshot | `mintweir-admin` | the proxy and members of `mintweir-users` |
| `.secrets/azure-login.json`, the Azure sign-in, and everything else | `mintweir-admin` | nobody |

- **`sudo` commands give up root first** (`shared/privileges.py`). Those that manage the account continue as
  `mintweir-admin`; the proxy and the commands that only use it, as `mintweir`. `AccountTests` in
  `tests/proxy/test_service.py` lists the account of every command, so that a new one needs a decision.
- **What stays root:** the part of `setup` that restarts the service on the saved port, in a process of its own;
  `service`, which only calls `systemctl`; `configure`, which changes root's own clients; and a command that is
  given a file or directory, such as `report --output`, because the account could not use it. Without one, root must
  not write to a directory that the proxy's account owns. `launch` is refused.
- **The proxy cannot change its own configuration** or reach the Azure sign-in. It can write only its telemetry.
- **`private_files.atomic_write` sets the access** before a file appears, using the list in
  `shared/system_state.py`. A new shared file must be added there; anything else stays private to its owner.
- **The service never changes the firewall.** That needs the Azure sign-in, which it cannot read.
- **systemd holds the port** (`mintweir.socket`), and the service receives it. Clients send their key
  and prompts to whatever listens there, so the port must not be free while the service starts,
  restarts or fails. For a shared setup, `proxy/service.py` writes the port to a drop-in file, and
  gives the socket to a service that an earlier version set up. Without systemd, `start` opens the port
  itself before it starts LiteLLM.
- **`Type=notify`:** the proxy tells systemd when it answers requests. LiteLLM can take over half a
  minute to load on a small computer.
- **The proxy key is LiteLLM's master key**, so `client_routes.py` serves only the routes that
  clients need. LiteLLM's administration routes would give the Azure key to any member of the group.
- **Containers** without systemd run the same `setup`, then `mintweir start` in the
  foreground.

`systemd-analyze security --offline=true packaging/systemd/mintweir.service` rates the
unit's sandbox.

## The packages

`packaging/build.py` builds a deb and an RPM of each package, for the architecture it runs on. It
needs [nfpm](https://nfpm.goreleaser.com) and writes to `dist`:

```sh
uv run packaging/build.py --nfpm PATH_TO_NFPM
```

| Package | Contents | Changes |
| --- | --- | --- |
| `mintweir-runtime`, about 200 MB | Python and the locked dependencies, in `/usr/lib/mintweir` | when `uv.lock` or the build script changes |
| `mintweir`, under 1 MB | the proxy, its command and its service | with every release |

- **The proxy requires the exact runtime it was built with**, because it relies on internals of one
  LiteLLM version. The runtime's version is LiteLLM's, followed by the time of its last change.
- **Modules are compiled during the build**, because the service cannot write next to them.
- **An upgrade restarts running proxies**, the shared one and those of everyone who is signed in, through
  `systemctl --user --machine`. Others start the new version at their next sign-in.
- **`litellm-enterprise` is never included.** Its license forbids distributing it. `pyproject.toml`
  excludes it, and the build fails if it appears.
- **Supported:** Debian 13, Ubuntu 24.04 and 26.04, Fedora 45 and openSUSE Leap 16.1, on x86-64 and
  arm64.

The `Packages` workflow only builds them. Before a release, or after a change in `packaging`, test
the installation in containers, using the packages in `dist`:

```sh
for image in debian:13 ubuntu:24.04 ubuntu:26.04 fedora:45 opensuse/leap:16.1; do
    podman run --rm --volume "$PWD:/src:ro" "docker.io/$image" \
        /src/packaging/test-install.sh /src/dist || echo "$image failed"
done
```

A second argument names a directory with the packages of an earlier version, to test the upgrade from it.

Those containers have no systemd. To test the services too, start it in one, wait until it is up, and
run the script there. systemd needs `SYS_ADMIN` to switch to the service's account:

```sh
podman run --detach --name mintweir-test --systemd=always --cap-add SYS_ADMIN \
    --volume "$PWD:/src:ro" docker.io/debian:13 \
    sh -c 'apt-get update && apt-get install -y systemd dbus-user-session libpam-systemd procps; exec /usr/lib/systemd/systemd'
until podman exec mintweir-test test -d /run/systemd/system; do sleep 1; done
podman exec mintweir-test /src/packaging/test-install.sh /src/dist
podman rm --force mintweir-test
```

Run `packaging/test-install.sh` only on a system you can throw away: it adds users and removes the
proxy's state.

### The installer for Windows

`packaging/windows/build_installer.py` builds `MintWeir-setup.exe`. It runs on Windows and needs
[uv](https://docs.astral.sh/uv/) and [NSIS](https://nsis.sourceforge.io). Get NSIS once, in PowerShell from
the root of the checkout. It is a ZIP file, so nothing is installed:

```powershell
mkdir -Force .local\nsis
curl.exe -fL -o .local\nsis\nsis.zip "https://downloads.sourceforge.net/project/nsis/NSIS%203/3.13/nsis-3.13.zip"
(Get-FileHash .local\nsis\nsis.zip).Hash -eq "ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8"
Expand-Archive .local\nsis\nsis.zip .local\nsis
```

Go on only if the third command prints `True`. The version and checksum are those of
[`packages.yml`](.github/workflows/packages.yml); change them together. Then build what is checked out:

```powershell
uv run --locked packaging/windows/build_installer.py --nsis .local\nsis\nsis-3.13\makensis.exe
```

This takes a few minutes and writes `dist\MintWeir-setup.exe`, or to another directory with `--out`. Its
version is the one in `pyproject.toml`.

- **One file** holds Python, the locked dependencies and the proxy, about 100 MB. It installs to
  `%LOCALAPPDATA%\Programs\MintWeir` for the current user.
- **Only the sources are shipped.** Python compiles what the proxy uses at its first start, which therefore
  takes about 15 seconds longer. Shipping both means 30,000 files instead of 18,000. Shipping only
  compiled files would save as many, but error reports would lose their lines of code, the GPL would require a
  separate offer of the sources, and LiteLLM would silently miss its guardrails and prompt integrations, which
  this proxy does not use, because it looks for their `__init__.py` files.
- **`proxy/windows_app.py` replaces systemd.** The app holds the port, restarts the server and writes the log.
  `mintweir service` and `setup` reach it through a named pipe (`proxy/control.py`).
- **The app hands its listener to each server** through standard input, because Windows passes on no file
  descriptors. The server must use asyncio's selector loop: the default one ties a listener to the first
  process that uses it, and the next server could accept no connection. When standard input closes, the server
  ends, which replaces SIGTERM.
- **The NSIS script only copies files.** `proxy/windows_install.py` does everything else, above all editing
  `PATH`, because NSIS cuts off texts after 1024 characters.
- **An upgrade moves the old version aside first.** If a program has one of its files open or works in
  one of its directories, as each server does, that fails as a whole and the old version stays complete. A
  command that merely runs, such as `watch`, does not prevent the upgrade, but may fail afterwards. The next
  upgrade or the uninstaller deletes its files.
- **The marker file `mintweir-app` is copied last,** so that an interrupted installation can be told from a
  complete one, and repeated. Installing over a damaged one repairs it.

The `Packages` workflow builds it and runs `packaging/windows/test-install.ps1`. To run that yourself, use a
virtual machine with a clean checkpoint and a user without administrator rights: it installs and removes the
app and deletes its state. With `-Pause` and `-Stranger` it also checks that a second user can neither read
the keys nor take the port. What it cannot check is the start at sign-in: sign out and in again, and run
`mintweir service status`.

### Release

1. Raise `version` in `pyproject.toml`, run `uv lock`, and merge that.
2. Tag the merge commit `vVERSION` and push the tag. The `Packages` workflow builds everything again
   and attaches it, with checksums, to a **draft** release. A `v` tag cannot be moved or deleted.
3. Test the draft's packages: if the same code passed the tests above, one deb and one RPM system, and one
   Windows machine, are enough. Then publish the release on GitHub.

The release's files have no version in their names, because the README links to them through
`releases/latest/download/`. Do not rename them.

## Source control and local checks

Commit the Bicep template, Python package, LiteLLM configuration, and `uv.lock`.
Credentials, virtual environments, session histories, and quota exports stay local.

After changing `main.bicep`, also rebuild the template that the package ships, with the
[Bicep](https://github.com/Azure/bicep/releases) version pinned in [`ci.yml`](.github/workflows/ci.yml), which compares the two:

```sh
cd mintweir/data && bicep build main.bicep --stdout > main.json
```

```text
uv run pytest --cov
uv run ruff check
uv run ruff format --diff
uv run mypy --platform linux
uv run mypy --platform win32
```

- **[Coverage](https://coverage.readthedocs.io/):** `pytest --cov` runs the whole suite with
  branch coverage, child processes included, and fails below the `fail_under` floor in
  `pyproject.toml`. Python reports a broken call only when that line runs, so a dependency
  upgrade can break an untested path unnoticed. Raise the floor as tests are added. After a full
  run, `uv run coverage html` writes a line-by-line report to `htmlcov/index.html`; CI shows the
  table on the test job's summary page and keeps the report as the `coverage-html` artifact.
- **One module:** `uv run pytest tests/proxy/test_proxy.py`, without coverage.
- **[Ruff](https://docs.astral.sh/ruff/):** the two commands above change nothing.
  `uv run ruff check --fix` applies the safe fixes, and `uv run ruff format` reformats.
- **[mypy](https://mypy.readthedocs.io/)** runs once for Linux and once for Windows.

All are configured in [`pyproject.toml`](pyproject.toml), for the project's Python 3.15.

## Upgrading LiteLLM

The proxy wraps [private parts](docs/litellm-primer.md#where-this-project-hooks-in) of LiteLLM, httpx
and websockets, which can change in any release. Their versions are therefore pinned in `uv.lock`.
Before raising LiteLLM's:

1. In a checkout with the old lock file, record how LiteLLM behaves. In one with the new lock file,
   compare. Neither contacts Azure. Keep the reports out of Git:

   ```text
   uv run --offline --locked python -m tests.adapter_probe OLD.json
   uv run --offline --locked python -m tests.adapter_probe NEW.json --compare OLD.json
   ```

   Exit status 2 means that something changed. Review every difference. A second send under one
   admission, or a send to another deployment, means that LiteLLM retries by itself again; that has
   to be switched off first.
2. Run `uv run --offline --locked python -m tests.adapter_runtime` in both, and compare the settings,
   the admissions and the tasks left at shutdown.
3. Run all the checks above. `test_redirects.py`, `test_websockets.py` and `test_client_routes.py` in
   `tests/proxy/server/` cover the controls that protect the Azure key.
4. Check in the new source code what the tests cannot notice:
   - LiteLLM's `is_request_body_safe` still refuses a request body that names another server or a
     secret, also in parameters that are new in this release.
   - LiteLLM still opens its WebSocket connections to Azure with `websockets.connect`. Its Rust client
     (`rust_bridge/responses/websocket.py`) is not covered, and serves only a route that the proxy
     refuses.
   - httpx still builds every redirect with `BaseClient._redirect_headers`, and LiteLLM's aiohttp
     transport still sets `allow_redirects=False`.

Steps 3 and 4 also apply to an upgrade of httpx or websockets. The
[verify-proxy-contract](.agents/skills/verify-proxy-contract/SKILL.md) skill lists the other internals
that the proxy depends on.
