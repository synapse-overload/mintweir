"""The sync-deployments command."""

from collections.abc import Callable
from typing import Any

from mintweir.foundry import account as foundry_account
from mintweir.foundry import capabilities, keys
from mintweir.foundry.account import AccountSelection
from mintweir.foundry.azure import FoundryError
from mintweir.shared import paths, snapshot
from mintweir.shared.models import Capabilities
from mintweir.shared.private_files import exclusive_lock
from mintweir.shared.upstream_credentials import responses_endpoint, valid_key


def sync_deployments(
    account: AccountSelection,
    *,
    report: Callable[[str], None] = print,
    warn: bool = True,
) -> str:
    """Save a key-free snapshot of the account's deployments.

    Progress goes to ``report``. ``warn`` is False if ``detect_again`` follows, whose
    warnings then count. Returns the account's endpoint.
    """
    target, endpoint = foundry_account.account_details(
        foundry_account.resolve_target(account), require_key_auth=False
    )
    path = snapshot.snapshot_path(paths.state_root(), endpoint)

    with exclusive_lock(path.with_suffix(".lock")):
        try:
            previous = snapshot.load_snapshot(paths.state_root(), endpoint)
        except ValueError:
            # A successful sync replaces an older or malformed snapshot.
            previous = None

        response = foundry_account.read_deployments(target)
        try:
            deployments = snapshot.normalize_deployments(response)
        except ValueError as error:
            raise FoundryError(str(error)) from None

        same_account = (
            previous and previous["account"].casefold() == str(target).casefold()
        )
        warnings = capabilities.detect(
            deployments,
            endpoint,
            _saved_key(endpoint),
            previous["deployments"] if previous and same_account else {},
        )
        snapshot.save_snapshot(paths.state_root(), endpoint, target, deployments)

    report(
        f"Synced deployments for {target}. "
        "Azure resources and local credentials were not changed."
    )
    for _, row in sorted(deployments.items()):
        report(_describe_deployment(row))

    if all(snapshot.unavailability(row) for row in deployments.values()):
        report(
            "No healthy Azure OpenAI Responses deployments found; "
            "the proxy will not start with this snapshot."
        )

    for warning in warnings if warn else ():
        report(f"Warning: {warning}")

    if previous and same_account:
        changed = _changed_names(previous["deployments"], deployments)
        report(f"Changed since last sync: {', '.join(changed) or 'none'}")

    report("Restart the proxy to apply the snapshot.")
    return endpoint


def detect_again(endpoint: str, *, report: Callable[[str], None] = print) -> None:
    """Detect what the models can do, for the deployments of the last sync.

    Setup syncs before it opens the account's firewall, which until then, and for a
    while after, keeps the models from answering.
    """
    root = paths.state_root()
    path = snapshot.snapshot_path(root, endpoint)
    key = _saved_key(endpoint)

    synced = snapshot.load_snapshot(root, endpoint) or {"deployments": {}}
    usable = [
        row["name"]
        for row in synced["deployments"].values()
        if not snapshot.unavailability(row)
    ]
    if not usable:
        return
    report("Asking the models what they can do; this can take two minutes...")
    capabilities.wait_until_admitted(endpoint, key, usable[0])

    with exclusive_lock(path.with_suffix(".lock")):
        saved = snapshot.load_snapshot(root, endpoint)
        if saved is None:
            return
        deployments = saved["deployments"]
        warnings = capabilities.detect(deployments, endpoint, key, deployments)
        snapshot.save_snapshot(root, endpoint, saved["account"], deployments)

    for _, row in sorted(deployments.items()):
        if efforts := _describe_efforts(row):
            report(f"  {row['name']}: {efforts}")
    for warning in warnings:
        report(f"Warning: {warning}")


def _saved_key(endpoint: str) -> str | None:
    """Return the saved key if it belongs to this endpoint."""
    try:
        saved = foundry_account.read_json_credentials()
        if saved is None:
            saved = keys.legacy_credentials()
        key = saved.get("api_key")
        if responses_endpoint(saved.get("endpoint")) == responses_endpoint(endpoint):
            return key if valid_key(key) else None
    except FoundryError, OSError, ValueError:
        pass
    return None


def _describe_deployment(row: dict[str, Any]) -> str:
    """Summarize one synced deployment on a single line."""
    name = row["name"]
    if reason := snapshot.unavailability(row):
        return f"  {name}: omitted ({reason})"

    version = f" version {row['version']}" if row.get("version") else ""
    sku = f" [{row['sku']}]" if row.get("sku") else ""

    limits = []
    for unit in snapshot.LIMITS.values():
        if unit in row["limits"]:
            limits.append(f"{row['limits'][unit]:,} {unit.upper()}")
        else:
            limits.append(f"{unit.upper()} not reported")

    found = Capabilities.read(row.get("capabilities", {}))
    if found.max_prompt_tokens and found.max_output_tokens:
        limits.append(
            f"prompt {found.max_prompt_tokens:,}, output {found.max_output_tokens:,}"
        )
    if efforts := _describe_efforts(row):
        limits.append(efforts)

    return f"  {name}: {row['model']}{version}{sku}; {', '.join(limits)}"


def _describe_efforts(row: dict[str, Any]) -> str | None:
    """Return the effort levels of a deployment, or None if it has none."""
    efforts = Capabilities.read(row.get("capabilities", {})).reasoning_efforts
    return f"effort {'/'.join(efforts)}" if efforts else None


def _changed_names(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Return the deployments that were added, removed or altered."""
    return sorted(
        name for name in old.keys() | new.keys() if old.get(name) != new.get(name)
    )
