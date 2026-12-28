"""The sync-deployments command."""

from collections.abc import Callable
from typing import Any

from mintweir.foundry import account as foundry_account
from mintweir.foundry.account import AccountSelection
from mintweir.foundry.azure import FoundryError
from mintweir.shared import paths, snapshot
from mintweir.shared.private_files import exclusive_lock


def sync_deployments(
    account: AccountSelection, *, report: Callable[[str], None] = print
) -> str:
    """Save a key-free snapshot of the account's deployments.

    Progress goes to ``report``. Returns the account's endpoint.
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

    if previous and previous["account"].casefold() == str(target).casefold():
        changed = _changed_names(previous["deployments"], deployments)
        report(f"Changed since last sync: {', '.join(changed) or 'none'}")

    report("Restart the proxy to apply the snapshot.")
    return endpoint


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

    return f"  {name}: {row['model']}{version}{sku}; {', '.join(limits)}"


def _changed_names(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Return the deployments that were added, removed or altered."""
    return sorted(
        name for name in old.keys() | new.keys() if old.get(name) != new.get(name)
    )
