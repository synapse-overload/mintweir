# Agent instructions

Guidance for AI (artificial intelligence) coding agents and human contributors.
`CLAUDE.md` only imports this file, so edit this one.

## What this is

MintWeir: a local, authenticated LiteLLM proxy that makes Azure AI Foundry model
deployments selectable in GitHub Copilot CLI and Codex CLI, plus
commands that manage the Azure account behind it. See [README.md](README.md).

## Layout

| Path | Contents |
| --- | --- |
| `mintweir/cli/` | the command lines, and the only code that imports Click: `foundry.py` and `proxy.py` declare the commands, `options.py` the shared flags and how a command fails, `__init__.py` combines both into `mintweir`, the one command that the packages install |
| `mintweir/foundry/` | the Azure account; never imports the proxy |
| `mintweir/proxy/` | the local proxy and its clients; never imports the account commands |
| `mintweir/setup/` | the `setup` command, which uses both: `plan.py` what to configure, `screens.py` the terminal questions, `apply.py` carrying it out |
| `mintweir/shared/` | what both sides use; imports neither |
| `packaging/systemd/` | the service, its port, its account and its directories, for the deb and RPM packages |
| `packaging/build.py`, `packaging/scripts/` | builds the runtime and application packages; what they run when installed and removed |
| `packaging/test-install.sh` | installs, uses and removes the packages; for disposable systems only |
| `packaging/windows/` | the installer for Windows: its build and NSIS script, `mintweir.exe`, and a test like the one above |
| `mintweir/data/` | files shipped in the wheel: the systemd units of a user's own setup, `main.bicep` with its compiled `main.json`, and the LiteLLM policy |
| `README.md`, `docs/rate-limiting.md` | for users: setup and daily use; limits, counters, settings and telemetry |
| `docs/run-from-source.md` | for users without a package: running from a checkout with `uv` |
| `docs/litellm-primer.md` | for both: the LiteLLM concepts used here, and what the proxy overrides |
| `CONTRIBUTING.md` | for developers: where things are documented, the local checks, and how to upgrade LiteLLM |
| `docs/admission-control.md` | for developers: how admission control works, and why |
| `.agents/skills/` | skills shared by Copilot CLI, Codex and Claude Code; see its `README.md` |
| `.agents/vendor/` | the vendored Microsoft Foundry skill, which no agent loads on its own |

`tests/` has the same directories. `tests/test_layout.py` fails when a package imports
one that it should not know.

### `mintweir/foundry/`

| Module | Contents |
| --- | --- |
| `azure.py` | the only place that sends Azure management requests: retries, paging, errors |
| `login.py` | Azure sign-in: saved, service principal or Azure CLI; the `login` and `logout` commands |
| `account.py` | selected account and Azure identity, shared by the commands |
| `deploy.py`, `keys.py`, `quotas.py`, `sync.py` | one command group each |
| `catalog.py` | the `models` command: what can be deployed now, in each region |
| `capabilities.py` | what each deployed model can do, for `sync-deployments`: token limits from the public model catalog, effort levels from the model's refusal of one |
| `firewall.py` | the `firewall` command: IP rule replacement and the deployment journal |
| `capacity.py`, `diagnostics.py` | what a model can use of quota and capacity, for `deploy --max-quota` and `models`; reasons and recovery steps for deploy and preflight failures |

### `mintweir/proxy/`

| Module | Contents |
| --- | --- |
| `run.py`, `launch.py`, `check.py` | the `start` and `launch` commands; `check` and `status` |
| `process.py`, `address.py` | the server's process, its environment and its port |
| `credentials.py`, `config.py` | the upstream key and the clients' key; the LiteLLM configuration from the policy and the snapshot |
| `service.py` | the systemd units on Linux, of a user's own setup and of a shared one: the port that systemd holds, `mintweir service`, restarts and upgrades |
| `windows_app.py`, `control.py`, `supervisor.py` | the installed app on Windows, which does the same there: the app and its log, the pipe for `mintweir service`, restarts |
| `windows_install.py` | what the Windows installer calls: the user's `PATH`, upgrades and deleting the state |
| `clients/` | the `configure` command, Copilot's `providers.json`, and the opt-in Codex profile and deployment catalog |
| `server/main.py` | entry point of the LiteLLM process: one worker, the inherited port, status route, request wrapper |
| `server/client_routes.py` | the only routes that clients reach; LiteLLM's others would reveal the Azure key |
| `server/redirects.py` | keeps Azure credentials from following a redirect to another origin (wraps httpx; fails at startup if httpx changed) |
| `server/websockets.py` | refuses WebSocket clients, and WebSocket redirects on LiteLLM's own connections to Azure (fails at startup if websockets changed) |
| `server/backoff.py` | LiteLLM integration of admission: dispatch, retries, callbacks |
| `server/response.py` | typed decisions: retry actions, response outcomes and failure classes; what may be resent (429, a proven pre-stream 503) and what never is |
| `server/outcomes.py` | bounded outcome and failure labels, the once-per-request observation; no LiteLLM imports |
| `server/admission.py` | per-deployment queue, reservations, settings and diagnostics |
| `server/counting.py` | bounded worker threads that count large request bodies |
| `server/budget.py`, `server/estimate.py`, `server/ratelimit.py` | window accounting, token estimates, rate-limit headers; no LiteLLM imports |
| `telemetry/trace.py`, `telemetry/writer.py` | opt-in observations of requests, and the background writer of their private files |
| `telemetry/report.py`, `telemetry/replay.py` | the `stats`, `watch`, `report` and `replay` commands |

### `mintweir/shared/`

| Module | Contents |
| --- | --- |
| `paths.py` | where the bundled files are and where state is kept, and which of two setups a command uses; no other module builds these paths |
| `private_files.py` | atomic private writes, link checks and file locks, for keys and other state |
| `ownership.py` | on Windows, makes the user own what a window with administrator rights creates |
| `settings.py` | the port and endpoint that setup saves, readable by users of a shared proxy |
| `system_state.py` | who may read each file of a shared setup on Linux |
| `privileges.py` | turns root into one of the two accounts of a shared setup |
| `upstream_credentials.py` | which files hold the upstream credentials and what makes them usable |
| `snapshot.py` | the snapshot of an account's deployments, which `sync-deployments` writes and the proxy reads |
| `models.py` | what a model can do, as the snapshot stores it and the clients are told |

## Commands

```sh
uv sync --locked
uv run pytest --cov              # one module: uv run pytest tests/proxy/test_proxy.py
uv run ruff check                # add --fix to repair
uv run ruff format               # add --diff to check without rewriting
uv run mypy --platform linux
uv run mypy --platform win32
```

Run all of them before every commit. `pytest --cov` runs the whole suite and
enforces a branch-coverage floor (`fail_under` in `pyproject.toml`): cover new
code rather than lowering it, and raise it when coverage grows.

## Commits

Use [Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):
`type(scope): summary`.

- Types: `feat`, `fix`, `docs`, `refactor`, `test`, `build`, `ci`, `perf`,
  `style`, `chore`.
- The scope is optional, for example `foundry`, `proxy`, `firewall` or `bicep`.
- Write the summary in the imperative, without a trailing period, and keep the
  first line within 72 characters.
- Mark a breaking change with `!` before the colon and a `BREAKING CHANGE:` footer.
- Keep one logical change per commit, and explain why in the body.

## Code conventions

- Prefer readable over compact: blank lines between steps, named intermediate
  values, small functions, and docstrings that say why.
- A command's logic takes one frozen option class, defined next to it, and never sees
  Click. `mintweir/cli/` declares a flag for each field and builds the object. A check
  of a value raises `ValueError`.
- Tests never call Azure. Patch `mintweir.foundry.azure.request` and
  `mintweir.foundry.capabilities.detect`, and patch
  `mintweir.shared.paths.state_root` to redirect files to a temporary directory.
- Never print or log keys or tokens. Pass `sensitive=True` for an Azure request whose
  response holds keys or account details.

## Agent skills and prompts

Keep project-specific skills, agents and prompts in this repository, never
in the home directory. Write skills in `.agents/skills/`, which Copilot CLI and
Codex read; Claude Code finds each through an entry in `.claude/skills/` with
the same name and description. `tests/test_agent_skills.py` checks that they
agree. The one role, a read-only `failure-path-reviewer`, has a file for each
agent in `.claude/agents/`, `.github/agents/` and `.codex/agents/`. See
`.agents/skills/README.md`.

## Never commit

Keys, endpoints, subscription IDs, real account or resource group names, personal
IP addresses, user names or local paths. Use placeholders such as `my-foundry`
and the documentation address `203.0.113.4`. Local state belongs in `.secrets/`
and `.local/`, which Git ignores.
