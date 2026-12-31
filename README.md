# MintWeir

**Azure AI Foundry models in GitHub Copilot CLI and Codex CLI, with a queue in front of their rate
limits.**

```mermaid
%%{init: {"flowchart": {"rankSpacing": 28, "wrappingWidth": 260}}}%%
flowchart TB
    clients["Copilot CLI and Codex CLI"]
    subgraph mintweir["MintWeir"]
        direction LR
        queue["<b>Queue</b><br/>one per deployment"]
        admission["<b>Admission control</b><br/>fits the rate limit?"]
        queue --> admission
        admission -.->|not yet| queue
    end
    azure["Azure AI Foundry"]

    clients --> mintweir
    azure -.->|"429: wait, then retry"| mintweir
    mintweir -->|yes| azure

    classDef ours stroke:#2a9d8f,stroke-width:3px
    class queue,admission ours
    style mintweir fill:transparent,stroke:#2a9d8f
```

Use one Copilot login and one `/model` picker. GitHub-hosted models use your
Copilot plan; routes such as `litellm/astra` and `litellm/terra` use your Azure
deployments through an authenticated loopback proxy. A synced proxy only serves
routes whose deployments are available. Selecting a Foundry model does not
change your default model or subscription.

For Codex CLI, use a [separate Foundry profile](#use-a-foundry-profile-in-codex-cli)
with the same proxy and deployments. Plain `codex` keeps its usual provider.

To get started:

1. [Install](#install) the packages.
2. **No Azure account yet, or no models in it:** [bootstrap a fresh subscription](#bootstrap-a-fresh-subscription).
3. [Set up the proxy](#set-up-the-proxy).
4. Use the models [in Copilot CLI](#use-the-models-in-copilot-cli) or
   [in Codex CLI](#use-a-foundry-profile-in-codex-cli).

Later:

- **Requests wait or fail with 429:** [rate limits](#rate-limits).
- **Manage the Azure account:** [keys, firewall, quota and deployments](#optional-azure-operations).
- **How the proxy uses LiteLLM:** [LiteLLM primer](docs/litellm-primer.md).

To change the code instead, start with [CONTRIBUTING.md](CONTRIBUTING.md).

## Install

Packages exist for Debian 13, Ubuntu 24.04 and 26.04, Fedora 45 and openSUSE Leap 16.1, on x86-64
and arm64 (such as a Raspberry Pi with a 64-bit system). They contain everything, including Python.
For Windows 10 and 11 there is [an installer](#windows). On macOS and other systems,
[run the proxy from its source code](docs/run-from-source.md).

Download **both** files for your system. These links always lead to the
[latest release](https://github.com/synapse-overload/mintweir/releases/latest):

| System | x86-64 | arm64 |
| --- | --- | --- |
| Debian, Ubuntu | [mintweir_amd64.deb](https://github.com/synapse-overload/mintweir/releases/latest/download/mintweir_amd64.deb)<br>[mintweir-runtime_amd64.deb](https://github.com/synapse-overload/mintweir/releases/latest/download/mintweir-runtime_amd64.deb) | [mintweir_arm64.deb](https://github.com/synapse-overload/mintweir/releases/latest/download/mintweir_arm64.deb)<br>[mintweir-runtime_arm64.deb](https://github.com/synapse-overload/mintweir/releases/latest/download/mintweir-runtime_arm64.deb) |
| Fedora, openSUSE | [mintweir.x86_64.rpm](https://github.com/synapse-overload/mintweir/releases/latest/download/mintweir.x86_64.rpm)<br>[mintweir-runtime.x86_64.rpm](https://github.com/synapse-overload/mintweir/releases/latest/download/mintweir-runtime.x86_64.rpm) | [mintweir.aarch64.rpm](https://github.com/synapse-overload/mintweir/releases/latest/download/mintweir.aarch64.rpm)<br>[mintweir-runtime.aarch64.rpm](https://github.com/synapse-overload/mintweir/releases/latest/download/mintweir-runtime.aarch64.rpm) |

Then install them from the directory they are in:

```sh
sudo apt install ./mintweir*.deb                           # Debian, Ubuntu
sudo dnf install ./mintweir*.rpm                           # Fedora
sudo zypper install --allow-unsigned-rpm ./mintweir*.rpm   # openSUSE
```

**In a terminal,** this downloads the right files for the machine into the current directory. On Debian
and Ubuntu:

```sh
url=https://github.com/synapse-overload/mintweir/releases/latest/download arch=$(dpkg --print-architecture)
curl -fL --remote-name-all "$url/mintweir_$arch.deb" "$url/mintweir-runtime_$arch.deb"
```

On Fedora and openSUSE:

```sh
url=https://github.com/synapse-overload/mintweir/releases/latest/download arch=$(uname -m)
curl -fL --remote-name-all "$url/mintweir.$arch.rpm" "$url/mintweir-runtime.$arch.rpm"
```

The packages are not signed. To check a download, get
[SHA256SUMS](https://github.com/synapse-overload/mintweir/releases/latest/download/SHA256SUMS) too and run
`sha256sum --check --ignore-missing SHA256SUMS`.

This adds the `mintweir` command. Nothing runs until you [set it up](#set-up-the-proxy), which takes no
`sudo`.

- **Upgrade:** install the files of a newer release the same way. Settings, keys and the port stay,
  and a running proxy restarts, also those of other people who are signed in. If the release still needs
  the runtime you have, only the small `mintweir` file is needed.
- **Remove:** remove both packages with `apt`, `dnf` or `zypper`. Your keys and settings stay: delete
  `~/.local/state/mintweir` and the two `mintweir` files in `~/.config/systemd/user` yourself. Those of a
  [shared proxy](#share-one-proxy-on-a-linux-machine) stay in `/var/lib/mintweir`, unless you run `apt purge`.
  [The rest](#what-removing-mintweir-leaves) is the same on every system.

### Windows

Download [MintWeir-setup.exe](https://github.com/synapse-overload/mintweir/releases/latest/download/MintWeir-setup.exe)
and run it. It installs for your user only, needs no administrator rights and contains everything,
including Python. Then open a **new** terminal and [set up the proxy](#set-up-the-proxy).

- **"Windows protected your PC":** the installer is [not signed yet](#code-signing-policy), and Windows
  warns about new files that few people have downloaded. To check yours first, compare the output of
  `Get-FileHash MintWeir-setup.exe` in PowerShell with
  [SHA256SUMS](https://github.com/synapse-overload/mintweir/releases/latest/download/SHA256SUMS). Then
  choose **More info** and **Run anyway**. Smart App Control or your organization may still block it.
- **Upgrade:** run a newer installer. Settings, keys and the port stay, and a running proxy restarts. End
  `mintweir launch` and `mintweir start` in your terminals first: the installer stops if they still run.
  Running the installer once more also repairs a damaged installation.
- **Remove:** in the Windows settings, under **Apps**. It asks whether to delete your keys and settings
  too, and keeps them unless you say so. [The rest](#what-removing-mintweir-leaves) is up to you.
- **Arm:** the installer is for x64. Windows 11 on Arm can emulate that, but nobody has tested it.

The rest of this README applies to Windows as well, except for the shared proxy. Where it names
`/usr/lib/mintweir/lib/python3.15/site-packages`, look in
`%LOCALAPPDATA%\Programs\MintWeir\Lib\site-packages`.

### What removing MintWeir leaves

- The `litellm` entries in `~/.copilot/providers.json`, and the two `foundry` files in `~/.codex`.
- In the Azure portal, the firewall rule for this machine, under **Networking** of the account.
- The Azure key, which stays valid. To replace it, run `mintweir rotate-key --slot key1 --yes`
  [before you remove MintWeir](#operations), or regenerate it in the portal. Other clients that use it then
  need the new one.

## Bootstrap a fresh subscription

Skip this if you have a Foundry account with models.

Replace the placeholders below. The first command [signs in](#sign-in-to-azure). The first
deployment in a subscription also registers two resource providers, `Microsoft.CognitiveServices`
and `Microsoft.Network`. That takes subscription-level permission; without it, ask a subscription
owner to register them under **Resource providers** in the Azure portal.

```sh
mintweir login
mintweir deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral
```

The default deploys **no models**. It creates an `AIServices` account whose public
endpoint only allows one public IPv4 (`--public-ip IP`, or detected via ipify). The
separate VNet/NSG does not protect that endpoint. The account name must be globally
unique.

To include models, add one of these to `deploy`:

- `--max-quota` deploys the models of the [model list](#choose-which-models-to-deploy) as
  `GlobalStandard`, each at its largest possible capacity. Before any Azure write it checks the
  versions, unallocated subscription quota, regional capacity and SKU constraints. It skips a model
  that the region does not offer or that has no free quota or capacity, and says why. It stops if no
  model is left, if Azure's data is missing or inconsistent, or if an alias of the list already
  exists in the account.
- `--capacity N` deploys every model of the list at a fixed capacity.

Azure can still reject a deployment if availability changes after the check, and ARM
deployments are not atomic. An account-only deployment leaves existing models in place.

Once the account has a healthy Azure OpenAI deployment with Responses API support,
[set up the proxy](#set-up-the-proxy).

### Choose which models to deploy

`deploy` uses a [built-in list](mintweir/data/foundry-models.json) of models until you create your
own. To use other models:

1. See what can be deployed now. Without `--region`, this checks every region, which takes about a
   minute. Without a [selected account](#optional-azure-operations), also pass `--subscription SUB`.

   ```sh
   mintweir models --region francecentral
   ```

   It lists the `GlobalStandard` models that support the Responses API and have free quota and
   regional capacity. `FreeQuota` and `MaxCapacity` are in the units of `--capacity`. Versions of a
   model can share one quota.

2. Copy the built-in list, then edit the copy. You can add, change and remove models.

   ```sh
   mkdir -p ~/.local/state/mintweir/.local
   cp /usr/lib/mintweir/lib/python3*/site-packages/mintweir/data/foundry-models.json ~/.local/state/mintweir/.local/
   nano ~/.local/state/mintweir/.local/foundry-models.json
   ```

   For a shared proxy, use `/var/lib/mintweir/.local`, with `sudo`. On Windows, use
   `%LOCALAPPDATA%\mintweir\.local`.

3. [Deploy](#bootstrap-a-fresh-subscription) with `--max-quota` or `--capacity N`. The command
   prints which list it uses, and stops before it contacts Azure if the list has a mistake.

For example, this list deploys two models:

```json
[
  {
    "alias": "luna", "name": "gpt-6-luna", "version": "2026-09-22",
    "max_prompt_tokens": 922000, "max_output_tokens": 128000,
    "reasoning_efforts": ["none", "low", "medium", "high", "xhigh", "max"]
  },
  {"alias": "mini", "name": "gpt-5.4-mini", "version": "2026-03-17"}
]
```

| Field | Meaning |
| --- | --- |
| `alias` | Your name for the deployment, and the model's name in the clients: `litellm/luna`. Each must be unique. |
| `name`, `version` | The model, exactly as `mintweir models` shows it. |
| `max_prompt_tokens`, `max_output_tokens`, `reasoning_efforts` | Optional: what `configure` tells Copilot about the model. Give all three or none. Without them, `configure` uses the values of the built-in list, if the model is in it. |

- Your list replaces the built-in one, and an upgrade keeps it. Delete the file to return to the
  built-in list.
- The file holds no secrets. For a shared proxy, everyone must be able to read it, because
  `configure` does.
- Removing a model from the list does not delete its deployment.
- To add models to an existing account with `--max-quota`, list only the new ones, and pass
  `--allow-existing-account`. This also [replaces the account's firewall rules](#operations).

**You can also deploy in the Azure portal,** without a list. Then
[sync the deployments](#sync-deployments-from-azure). Any Azure OpenAI model with Responses API
support works.

## Set up the proxy

```sh
mintweir setup
```

It asks for what it cannot find out itself, usually only the port:

1. how to [sign in to Azure](#sign-in-to-azure), if you are not signed in;
2. the subscription and the account, if there is more than one;
3. the port on which the proxy listens;
4. whether to admit this machine in the account's firewall, if it is not admitted yet.

It shows a summary before it changes anything. Then it saves the account's key, its deployments
and limits, the port and a new local proxy key in the [state directory](#where-files-are-kept), and
starts the proxy. You can run it again at any time; an existing local proxy key is kept.

Check the model list, which runs no billable inference:

```sh
mintweir check
```

**The proxy is yours alone.** It runs in the background as your user and starts whenever you sign in:

| Command | What it does |
| --- | --- |
| `mintweir service status` | shows whether it runs, its port and where its log is |
| `mintweir service restart` | restarts it, for example after a sync |
| `mintweir service stop` | stops it and lets go of the port, until `start` or the next sign-in |
| `mintweir service start` | starts it |

- **On Linux** it is a service of your own systemd, so `systemctl --user` and `journalctl --user` work, too.
  To keep it running while you are signed out, run `loginctl enable-linger`. To prevent the start at sign-in,
  run `systemctl --user disable mintweir`.
- **On Windows** it is an app without a window. To prevent the start at sign-in, turn `MintWeir` off in Task
  Manager under **Startup apps**.
- **The port stays taken** while the proxy restarts or after a crash, so that no other user of the machine can
  listen there and receive your key and prompts. That ends when you sign out. Two people on one machine need
  different ports; `setup` suggests a free one.
- **Every program that you run can read the saved Azure key and sign-in.** If you do not want that on Linux,
  use a shared proxy instead.

### Share one proxy on a Linux machine

For a server, a machine with several users, or if your programs must not see the Azure key:

```sh
sudo mintweir setup
```

**Whoever runs `setup` decides**, as with Docker's system and rootless modes:

| | `mintweir setup` | `sudo mintweir setup` |
| --- | --- | --- |
| **For** | you | everyone in the group `mintweir-users` |
| **Runs as** | you, while you are signed in | the account `mintweir`, from boot |
| **State directory** | `~/.local/state/mintweir` | `/var/lib/mintweir` |
| **Who can read the Azure key** | your programs | the proxy and the account `mintweir-admin` |
| **Who can read the Azure sign-in** | your programs | only the account `mintweir-admin` |

Then admit each person who uses the proxy, including yourself, and have them sign in again:

```sh
sudo usermod -aG mintweir-users "$USER"
```

- **Members of the group** can use the proxy, but cannot read the Azure key or change the configuration. If they
  have no proxy of their own, `configure`, `check` and `status` use the shared one.
- **To manage it, put `sudo` in front** of every other command in this README: `sudo mintweir login`,
  `sudo mintweir service restart` and so on. Without it, you would manage your own.
- **Neither the proxy nor the Azure commands run as root.** The packages create both accounts, and nobody can sign
  in to them. `sudo` is needed to act for the whole machine, but the command continues as one of them at once. Root
  only starts the service, changes its own Copilot and Codex settings with `configure`, and reads or writes files
  that you name, for example with `--output`.
- **To sign in, use the code** that `sudo mintweir login` shows. `--method browser` cannot open a browser for the
  account.
- **systemd keeps the port** even while the service is stopped: a request then starts it again.
  `sudo mintweir service stop` stops both.
- **To change to a proxy of your own**, run `mintweir setup` and then `mintweir configure`. Both can run at once, on
  different ports.

### Without questions

For scripts, containers and images, after `login` or with a
[service principal](#sign-in-to-azure). Every flag is required, and all missing ones are listed at
once:

```sh
mintweir setup --non-interactive --subscription SUB --resource-group RG --name ACCOUNT --port 32767 --firewall update
```

`--firewall update` adds this machine's public address and leaves other rules alone; with
`--old-ip IP` it replaces that address. `--firewall keep` changes nothing in Azure.

**Without an Azure sign-in on that machine**, copy the snapshot from the `foundry-deployments`
directory of a machine that has synced the account, in `.local` of its
[state directory](#where-files-are-kept):

```sh
mintweir setup --endpoint https://ACCOUNT.openai.azure.com --key-file FILE --snapshot SNAPSHOT.json --port 32767
```

`--key-file -` reads the Azure key from standard input. There is no flag for the key itself,
because other users of the machine could see it. The account's firewall must already admit the
machine.

**In a container without systemd**, run the proxy in the foreground with `mintweir start`
after the setup. It only listens on `127.0.0.1`, so the clients must run in the same container. If root starts it,
it continues as the account `mintweir`, which must be able to read a file given with `--credentials` and to write to
`MINTWEIR_RUNTIME_DIR`, if you set it.

## Use the models in Copilot CLI

Install GitHub Copilot CLI with saved-provider support (tested with 1.0.125). Run these commands in
your usual signed-in terminal, without `sudo` and without old `COPILOT_HOME`, `COPILOT_OFFLINE` or
provider environment overrides:

```sh
mintweir configure
copilot
```

In `/model`, pick a Foundry model or any GitHub model your plan offers. Only Foundry models
need the proxy. To start one session on a specific deployment, use
`copilot --model litellm/terra`.

`configure` adds the available proxy models to your normal `~/.copilot/providers.json`,
without any keys. It does not sign in, deploy, change defaults or rewrite an active session.
It preserves existing entries, does nothing on a repeat run, and refuses conflicting
entries. In an entry of its own it updates only the port, and the command for the key when you change between a shared proxy and your own. It never prunes or replaces one
either: if a sync retires a model or changes its underlying model ID, remove just that
`litellm` model entry and rerun `configure`. Don't edit the provider list concurrently.

When a deployment changes in Azure, [sync the deployments](#sync-deployments-from-azure).

**Another port:** the commands use the port saved by `setup`, or else `32767`. To talk to another
proxy, add `--port` to `configure`, `check` and `status`. After changing the port with `setup`, run
`configure` again for each client.

**Upgrading without a saved port:** versions up to 0.3.0 used port 4000 by default. If you
never ran `setup`, the commands warn you that the port has changed; run `configure` again for each
client, which also saves the port.

**Reusing an existing local key:** `--existing-proxy-key FILE` makes `start` serve with the
key that an already-open session's provider reads, without creating or replacing it.
`check`, `status` and `configure` accept it too. While that session is open, do **not** rerun
`configure` without it, or replace the key.

## Use a Foundry profile in Codex CLI

Install Codex CLI (tested with 0.179.0) on `PATH`. Then, without `sudo`:

```sh
mintweir configure --client codex
codex --profile foundry
```

Codex may report that profiles use embedded mode rather than its shared background server; this
does not affect the proxy.

To start on a certain deployment, add `--default-model astra` to `configure`. Use `/model` to switch
deployments, or `codex --profile foundry --model terra` to pick one for a session. Use the
deployment alias, not `litellm/terra`. Without `--default-model`, configuration keeps the previous
profile default if still available, otherwise it picks the first alias alphabetically.

`configure` writes `foundry.config.toml` and `foundry.models.json` under `CODEX_HOME`
(default `~/.codex`) and leaves `config.toml` and sign-in alone:

- **Separate profile:** Codex loads a custom model catalog **instead of** its built-in
  list, so the change is opt-in.
- **Key:** the [provider's auth command](https://developers.openai.com/codex/config-advanced/#custom-model-providers)
  reads the [local proxy key](#credentials-and-configuration), or the file passed to
  `configure --existing-proxy-key`. Neither key is copied into the profile.
- **Links:** `CODEX_HOME` may be a symbolic link, but the two generated files may not.
- **Model metadata:** works offline, from `codex debug models --bundled` for matching base
  models. Unrecognized models get basic settings and a warning.
- **Web search:** a new profile turns it off (`web_search = "disabled"`). You can change that
  line in `foundry.config.toml`.

After a deployment sync, rerun `configure --client codex` and reopen Codex; this also removes
retired aliases. Rerun it after updating Codex, too. A refresh preserves your saved model choices
and other settings. If the generated provider or catalog was edited, or one file is missing, move
both files aside first.

## Rate limits

The proxy knows each deployment's TPM (tokens per minute) and RPM (requests per
minute) limits from the [deployment snapshot](#sync-deployments-from-azure). A
request that does not fit waits in a queue for up to three minutes instead of
failing, and a 429 from Azure is retried after the time Azure asks for. When that
is not enough, the client sees one of these:

| Situation | Response | What you can do |
| --- | --- | --- |
| No capacity within the wait limit, or the queue is full | HTTP 429 `queue_timeout` or `queue_full` | Wait for the time in `Retry-After`, run fewer sessions at once, or use another deployment |
| Azure asked for a pause longer than the wait limit | HTTP 429 `deployment_cooling_down` | The same |
| Azure refused the request and it cannot be retried in time | Azure's own 429 | The same |
| The text alone exceeds the deployment's whole TPM | HTTP 413 `request_exceeds_tpm_budget` | Shorten the conversation, or use a deployment with more capacity |
| The text alone exceeds the model's context window | HTTP 400 `context_length_exceeded` | Shorten the conversation; the proxy never does that itself |

While the proxy runs, `mintweir status` shows each deployment's limits, usage,
queue and counters. The wait limit, retries, queue size and more can be set in
[`litellm.policy.yaml`](mintweir/data/litellm.policy.yaml), which lists
the defaults. The packages install it in
`/usr/lib/mintweir/lib/python3.15/site-packages/mintweir/data`, where changing it takes `sudo`. Run
`mintweir service restart` after a change, and keep a copy, because an upgrade replaces the file.
[Rate limiting, diagnostics and telemetry](docs/rate-limiting.md)
explains the behavior, the counters, and how to record local performance data. If 429s start
right after a key change, check the key first: LiteLLM
[briefly blocks a deployment](docs/litellm-primer.md#4-router-choosing-a-deployment) that
rejected it.

## Credentials and configuration

**Upstream (Azure) key**

- The proxy uses the first of these that is set:
  1. the file given with `--credentials FILE`. Use the same one on `start`, `configure` and
     `check`, so they share a catalog;
  2. `AZURE_OPENAI_BASE_URL` and `AZURE_OPENAI_API_KEY`, **as a pair** if either is set;
  3. `foundry.json`, `foundry.env.ps1`, then `foundry.env.sh` in `.secrets`. The two old
     script files are read as data, never executed.
- [`setup` and the Azure commands](#optional-azure-operations) save the selected account, endpoint and key
  together in a private `foundry.json`; they never rewrite an explicit file or environment
  override. Older JSON files with just `endpoint` and `api_key` still work. Restart the proxy
  after switching accounts or refreshing a key.
- A symbolic link is followed only when named with `--credentials`; the proxy and the Azure
  commands refuse one in place of a saved credentials file.
- The key is sent only to the endpoint's own origin: when an HTTP redirect leads to another
  scheme, host or port, the proxy removes `api-key`, `Authorization`, `x-api-key` and
  `Ocp-Apim-Subscription-Key`. It does not follow a redirect of a WebSocket connection at all.

**Local proxy key**

- `setup`, or the first start, generates a **separate local** `.secrets/proxy.key`, reused on restart.
  Copilot's provider configuration contains a command that reads only this key, not the
  Azure key.
- Only you can read it; that of a shared proxy, only members of `mintweir-users`.
- It gives access to the models, not to the proxy's administration: the proxy answers only
  `POST /v1/responses`, `POST /v1/chat/completions`, `GET /v1/models` and its own status, and refuses
  every other route of LiteLLM with 404. Some of those would reveal the Azure key.

**Behavior**

- The proxy serves HTTP only and answers every WebSocket connection with 403, because
  admission control does not cover WebSockets. Do not turn them on in the generated Copilot
  and Codex profiles.
- [`litellm.policy.yaml`](mintweir/data/litellm.policy.yaml) holds router, retry and
  admission settings and optional local caps, not a model list. The proxy
  [generates its LiteLLM configuration](docs/litellm-primer.md#2-configuration-file) from this
  file and the [deployment snapshot](#sync-deployments-from-azure).
- Unsupported request parameters are not dropped: Responses API parameters such as reasoning
  effort go to Azure, which can reject the request if the deployment does not support one.
- For models whose token limits and reasoning effort levels are in your
  [model list](#choose-which-models-to-deploy) or the built-in one, the generated Copilot entries
  advertise these values, vision, tool calls and thinking. Other model IDs get Copilot's own
  defaults rather than guesses. Rerunning `configure` adds the values to entries that lack them.

**Optional per-launch provider file:** `configure --providers-file PATH` writes to another
file. Set `COPILOT_PROVIDERS_CONFIG` to its absolute path only for the Copilot process that
should use it. This selects another BYOK list, not another login or session store. Without the
flag, `configure` uses `COPILOT_PROVIDERS_CONFIG`, then `COPILOT_HOME`, then the normal home
directory. `copilot help providers` explains saved providers. `COPILOT_PROVIDER_BASE_URL`
alone is legacy routing, and `COPILOT_OFFLINE=true` disables GitHub features rather than
enabling this setup.

## Optional Azure operations

`mintweir` also manages the Azure account behind the proxy. It does not change VS Code,
Azure CLI's default subscription, or the proxy's local key. To switch to another existing account,
[sign in](#sign-in-to-azure) and run the first command below. This **reads** the account's keys; it
does not deploy, rename or regenerate anything.

```sh
mintweir target --subscription SUBSCRIPTION_ID --resource-group GROUP --name RESOURCE
mintweir target
```

The second command shows the saved subscription, group and account without contacting Azure
or revealing a key. To switch accounts in the same group, `--name NEW_RESOURCE` is enough;
otherwise pass the full target. Then [sync the deployments](#sync-deployments-from-azure) and restart
the service. With the same model aliases, clients need no reconfiguration.

For a [shared proxy](#share-one-proxy-on-a-linux-machine), put `sudo` in front of each of these commands.

### Sign in to Azure

The commands that contact Azure need a sign-in, and `setup` offers one. The proxy itself does not,
because it only uses the saved model key.

| Situation | Command |
| --- | --- |
| Any machine, also over SSH: enter a code in a browser on another device | `mintweir login` |
| This machine has a browser; also for security keys and single sign-on | `mintweir login --method browser` |
| An Azure virtual machine with a managed identity | `mintweir login --method managed-identity` |
| A guest account, or an account in several organizations | add `--tenant TENANT_ID` |
| Sign out | `mintweir logout` |

Your organization may block device codes; use the browser then. The sign-in is saved in the
private `.secrets/azure-login.json`. It can manage everything that your Azure account can, so
sign out on a machine that you do not keep.

Two others work without `login`: a service principal in `AZURE_CLIENT_ID`,
`AZURE_TENANT_ID` and `AZURE_CLIENT_SECRET` (or `AZURE_CLIENT_CERTIFICATE_PATH`), which takes
precedence, and an existing `az login`, which is used when nothing was saved. For a shared proxy, `sudo` has to
pass the variables on, `sudo --preserve-env=AZURE_CLIENT_ID,AZURE_TENANT_ID,AZURE_CLIENT_SECRET`, and `az login`
does not work.

### Operations

| Operation on the selected account | Command |
| --- | --- |
| Refresh the local upstream key **without rotating** | `mintweir credentials` |
| Switch the local credential to an existing slot | `mintweir credentials --slot key2` |
| **Regenerate** one Azure key and refresh the local copy | `mintweir rotate-key --slot key1 --yes` |
| Update the firewall to this machine's current public IPv4 | `mintweir firewall` |
| Adopt an existing firewall rule on first use | `mintweir firewall --old-ip PREVIOUS_PUBLIC_IPV4` |
| Allow this machine too, next to the rules of others | `mintweir firewall --keep-existing` |
| Read deployment models, versions, and rate limits into the local proxy snapshot | `mintweir sync-deployments` |
| Report unallocated quota (not remaining TPM this minute) | `mintweir quotas --region francecentral --deployment-type GlobalStandard --json` |
| List the models that can be [deployed now](#choose-which-models-to-deploy) | `mintweir models --region francecentral` |
| **Deploy an account without models** | `mintweir deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral` |
| **Deploy an account and the models of the [list](#choose-which-models-to-deploy) at their largest capacity** | `mintweir deploy --subscription SUB --resource-group RG --name ACCOUNT --location francecentral --max-quota` |
| Export key-free LiteLLM YAML from the current Azure deployments | `mintweir render-config` |

**Quotas:** omit `--region` for discovery, or repeat `--region` or `--model` to filter. Without
a selected account, pass `--subscription`.

**Key rotation affects every client using that Azure slot.** For a planned rotation of `key1`:

1. Run `credentials --slot key2`, restart the proxy, and move other clients off `key1`.
2. Run `rotate-key --slot key1 --yes`. It leaves `key2` valid and saves the new `key1` privately.
3. Restart the proxy when ready to use it.

After an interrupted or ambiguous rotation, run `mintweir credentials --slot key1` to
refresh from Azure; do **not** regenerate again just to recover. Without `--slot`,
`credentials` keeps a matching local key, otherwise it uses `key1`.

**Firewall:** `firewall` adds and verifies the new host rule before removing only the previous
managed one. Other IP ranges, VNet rules and network access settings are preserved.

- `--public-ip NEW_PUBLIC_IPV4` skips IP discovery. If an update is interrupted, repeat it with
  the same new IP.
- If other rules exist but there is no ownership record, identify the previous rule with
  `--old-ip`. Older records need the same confirmation before a rule is removed.
- If the new IP already has an exact host rule, it is used without taking ownership, so a later
  update leaves it alone. To adopt it when no IP is managed, pass the same IP to `--old-ip` and
  `--public-ip`.
- The command stops if public network access is disabled, because an IP rule cannot grant
  access in that state.
- Ownership is stored per account under `.local/foundry-firewall`. Avoid simultaneous firewall
  edits from other tools or checkouts.

**`deploy` also changes the firewall.** [`main.bicep`](mintweir/data/main.bicep)
replaces the account's allow-list with the supplied egress IP and enables public network
access and key authentication.

- **Target:** `deploy` never reuses the selected account implicitly; if one is selected, it
  requires `--name`. With none selected, pass `--subscription` and optionally
  `--resource-group` and `--name`; without `--name` it generates a new account name.
  Redeploying an existing account requires `--name ACCOUNT` and `--allow-existing-account`.
  `deploy` does not switch the local proxy.
- **Recovery:** `deploy` journals the ARM request before submitting it. After a failed or
  interrupted deployment, `firewall` checks ARM and the live ACL before replacing a rule. A
  successful account write is tracked even if a model failed.
  - ARM is still running: retry after it finishes.
  - There is no ARM record: retry the deployment with the same IP.
  - A completed deployment leaves ownership unclear: redeploy with that IP, or confirm the
    existing rule with `--old-ip`.

### Troubleshooting a failed deployment

When `deploy` or its `--max-quota` preflight fails for a cause Azure reports with a stable
service code, the command prints `Deployment failed: Azure reported CODE (reason).` and what
to do, instead of Azure's own text. The code comes from the structured error, including a
cause nested in a wrapper such as `DeploymentFailed`, never from a message's wording. Other
failures print a general message.

| Reason | Codes | What to do |
| --- | --- | --- |
| Quota exhausted | `InsufficientQuota`, `QuotaExceeded` | Free quota by lowering other deployments, or request an increase in the Azure AI Foundry portal under **Management center > Quota** for the subscription and region. `mintweir quotas --deployment-type GlobalStandard` shows what is unallocated. |
| Model or capacity not available here | `SkuNotAvailable`, `DeploymentModelNotSupported`; preflight: version not listed or retired, or no regional capacity | Deploy in another region with `--location`, or [list another model or version](#choose-which-models-to-deploy). |
| Capacity not allowed | `InvalidResourceProperties` when its message names a capacity; preflight: no valid size fits | Use a capacity within the model's minimum, maximum and step. `--max-quota` picks the largest valid one; with `--capacity N`, N must satisfy those limits. |
| Azure data missing or inconsistent | preflight only | Check that the [Azure sign-in](#sign-in-to-azure) has access to the subscription and that the region name is right, then rerun. |

Once the cause is fixed, rerun the same command. The output never includes keys, Azure's raw
messages or request details, and nothing about the failure is saved.

### Sync deployments from Azure

```sh
mintweir sync-deployments
mintweir service restart
```

The sync reads the selected account and changes neither Azure resources nor
local credentials. It reports what Azure returned and which routes changed since the previous
sync. With a legacy credentials file, pass `--subscription`, `--resource-group` and `--name`;
there is no need to switch credentials first. The key-free snapshot is saved under
`.local/foundry-deployments` and applied when the proxy restarts. Then rerun `configure`
to add new routes to Copilot CLI, or `configure --client codex` to refresh the Foundry
profile.

- **Snapshot:** startup never contacts Azure's management plane, but needs a snapshot for the
  effective upstream endpoint. An explicit HTTPS port `443` matches the default; different
  hosts or nondefault ports do not match. Rerun the sync after deployment or quota changes,
  and once when upgrading from a snapshot that did not record paused deployments. The proxy
  warns about a snapshot over 24 hours old but uses it. A failed sync leaves the last one intact.
- **Routes:** each unpaused Azure OpenAI deployment that has succeeded and advertises Responses
  API support becomes a [route](docs/litellm-primer.md#3-routes-and-adapters) under its deployment name, even when several use the same base
  model. Paused, deleted, unhealthy and unsupported ones are omitted. Startup fails if no route
  is left.
- **Limits:** routes use Azure's base model and reported per-deployment limits, from
  deployment-wide 60-second `token` and `request` rules only. A missing or unrecognized limit is
  reported, never inferred from SKU capacity, subscription quota or the other metric. These are
  not live remaining capacity and do not prevent all 429s.
- **Local caps:** to stay below Azure's allocation, set `foundry_sync.local_caps` in
  [`litellm.policy.yaml`](mintweir/data/litellm.policy.yaml), keyed by Azure deployment
  name with `tpm` and/or `rpm`. A cap never raises an Azure limit, and works even if Azure omits
  that limit. The proxy warns at startup about a name here, or under
  `foundry_admission.deployments`, that matches no synced deployment.

## Where files are kept

| What | Flag | Environment variable | Default |
| --- | --- | --- | --- |
| **State:** keys, the Azure sign-in, the selected account, the port, snapshots, firewall journals, telemetry | `--state-dir DIR` on every command | `MINTWEIR_STATE_DIR` | see below |
| **Runtime:** the generated LiteLLM configuration, deleted on exit | `--runtime-dir DIR` on `start` | `MINTWEIR_RUNTIME_DIR` | the system's temporary directory |
| **Copilot's provider list** | `configure --providers-file FILE` | `COPILOT_PROVIDERS_CONFIG`, `COPILOT_HOME` | `~/.copilot` |
| **Codex profile and catalog** | | `CODEX_HOME` | `~/.codex` |

A flag wins over its variable. The two `MINTWEIR_` variables must hold absolute paths. Every
command, including `configure`, must use the same state directory, which the variable makes
easy. Keep it on storage that survives a restart. The runtime directory can be a `tmpfs`.

By default, the state is kept in one of these directories. Keys are in `.secrets`; the model list, snapshots,
firewall journals, telemetry and the log on Windows are in `.local`.

| Your own proxy on Linux | A shared proxy on Linux | Windows |
| --- | --- | --- |
| `~/.local/state/mintweir`, or in `$XDG_STATE_HOME` | `/var/lib/mintweir` | `%LOCALAPPDATA%\mintweir` |

[Running from the source code](docs/run-from-source.md) uses the same two directories in the
checkout. A copy installed from the Python wheel uses the same as your own proxy.

Nothing is moved from one place to the other.

## Code signing policy

Releases are not signed yet. We plan to apply to [SignPath Foundation](https://signpath.org), which signs
open source projects for free. This policy applies once it has accepted the project:

- Free code signing provided by [SignPath.io](https://about.signpath.io), certificate by
  [SignPath Foundation](https://signpath.org).
- **What is signed:** `MintWeir-setup.exe`, its uninstaller and `mintweir.exe`, as built from this
  repository by the [Packages workflow](.github/workflows/packages.yml). The bundled Python and libraries
  come from their own projects and are not signed by us.
- **Committers, reviewers and approvers:** the
  [maintainers](https://github.com/synapse-overload/mintweir/graphs/contributors) of this repository.
  Each release is approved by hand.
- **Privacy:** this program will not transfer any information to other networked systems unless
  specifically requested by the user or the person installing or operating it. Your prompts go to the Azure
  account that you choose in `setup`, under [Microsoft's terms](https://www.microsoft.com/privacy/privacystatement).
