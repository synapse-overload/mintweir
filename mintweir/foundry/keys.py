"""The target, credentials and rotate-key commands."""

from contextlib import AbstractContextManager
from dataclasses import dataclass
import json
from typing import Any

from mintweir.foundry import account as foundry_account
from mintweir.foundry import azure
from mintweir.foundry.account import AccountSelection
from mintweir.foundry.azure import FoundryError
from mintweir.shared import settings
from mintweir.shared.private_files import atomic_write, exclusive_lock
from mintweir.shared.upstream_credentials import (
    LEGACY_FILES,
    responses_endpoint,
    saved_credentials,
    valid_key,
)

# The two interchangeable keys every Azure account has.
SLOTS = ("key1", "key2")


def account_keys(target: foundry_account.Target) -> dict[str, str]:
    """Return both of the account's keys, keyed by slot."""
    keys = azure.request(
        "POST",
        f"{foundry_account.account_path(target)}/listKeys",
        azure.COGNITIVE_SERVICES_API,
        action="read the account keys",
        sensitive=True,
    )

    if (
        not isinstance(keys, dict)
        or any(not valid_key(keys.get(slot)) for slot in SLOTS)
        or keys["key1"] == keys["key2"]
    ):
        raise FoundryError("Azure did not return two distinct, nonempty account keys.")
    return keys


def credential_update() -> AbstractContextManager[None]:
    """Lock the credentials file while it is read and rewritten."""
    return exclusive_lock(foundry_account.credentials_path().with_name("foundry.lock"))


def legacy_credentials() -> dict[str, Any]:
    """Read credentials from the older script files, if either exists."""
    directory = foundry_account.credentials_path().parent
    try:
        return saved_credentials(directory, LEGACY_FILES) or {}
    except OSError, ValueError:
        raise FoundryError("Cannot read local legacy Foundry credentials.") from None


def local_slot(
    data: dict[str, Any] | None,
    target: foundry_account.Target,
    endpoint: str,
    keys: dict[str, str],
) -> str | None:
    """Return which of the account's key slots the local file currently holds.

    None means the file belongs to another account or holds neither key.
    """
    saved = foundry_account.selected_target(data)
    if saved and str(saved).casefold() != str(target).casefold():
        return None

    if data is None:
        data = legacy_credentials()

    try:
        saved_endpoint = responses_endpoint(data.get("endpoint"))
        if saved_endpoint != responses_endpoint(endpoint):
            return None
    except ValueError:
        return None

    return next((slot for slot in SLOTS if keys[slot] == data.get("api_key")), None)


def publish_credentials(
    target: foundry_account.Target | None, endpoint: str, key: str
) -> None:
    """Save the selected account, its endpoint and one key together.

    Without a target, the commands that manage an account have none selected.
    """
    data: dict[str, Any] = {"endpoint": endpoint, "api_key": key}
    if target is not None:
        data["target"] = {
            "subscription": target.subscription,
            "resource_group": target.resource_group,
            "name": target.name,
        }
    try:
        atomic_write(foundry_account.credentials_path(), json.dumps(data) + "\n")
        settings.save(endpoint=endpoint)
    except OSError:
        raise FoundryError("Could not publish local Foundry credentials.") from None


@dataclass(frozen=True)
class CredentialsOptions:
    account: AccountSelection
    slot: str | None = None


@dataclass(frozen=True)
class RotateKeyOptions:
    account: AccountSelection
    slot: str
    yes: bool


def target_command(account: AccountSelection) -> None:
    """Show the selected account, or select one when account flags are given."""
    if account != AccountSelection():
        credentials(CredentialsOptions(account))
        return

    target = foundry_account.selected_target(foundry_account.read_json_credentials())
    if target is None:
        raise FoundryError(
            "No Foundry account selected; supply the account flags to "
            "'mintweir target'."
        )
    print(target)


def credentials(options: CredentialsOptions) -> None:
    """Refresh the local upstream key without rotating it."""
    with credential_update():
        refresh_target(foundry_account.resolve_target(options.account), options.slot)


def refresh_target(target: foundry_account.Target, slot: str | None = None) -> None:
    """Save the account's current key, keeping the same slot when possible."""
    target, endpoint = foundry_account.account_details(target)
    keys = account_keys(target)

    if not slot:
        saved_data = foundry_account.read_json_credentials()
        slot = local_slot(saved_data, target, endpoint, keys) or "key1"

    publish_credentials(target, endpoint, keys[slot])
    print(f"Selected {target}; local upstream credentials saved using {slot}.")
    print(
        "Restart the proxy to load the file; environment overrides and other "
        "consumers are unchanged."
    )


def rotate_key(options: RotateKeyOptions) -> None:
    """Regenerate one Azure key, keeping the local file on a working key."""
    with credential_update():
        target, endpoint = foundry_account.account_details(
            foundry_account.resolve_target(options.account)
        )
        before = account_keys(target)

        active = local_slot(
            foundry_account.read_json_credentials(), target, endpoint, before
        )
        if active is None:
            raise FoundryError(
                "Cannot match the local upstream key to this account. "
                "Run 'mintweir credentials' for the account before rotating."
            )

        slot = options.slot
        standby = next(candidate for candidate in SLOTS if candidate != slot)

        impact = (
            f"Regenerating {slot} on {target} invalidates it for every consumer, "
            "including running proxies still using that slot. The other slot will "
            "not be rotated."
        )
        if not options.yes:
            raise FoundryError(
                f"{impact} Coordinate consumers first, then rerun with --yes."
            )
        print(impact, flush=True)

        # Move the local file off the key that is about to stop working.
        if active == slot:
            publish_credentials(target, endpoint, before[standby])
            print(f"Saved {standby} locally before regenerating {slot}.", flush=True)

        try:
            azure.request(
                "POST",
                f"{foundry_account.account_path(target)}/regenerateKey",
                azure.COGNITIVE_SERVICES_API,
                action="regenerate the key",
                body={"keyName": slot.capitalize()},
                sensitive=True,
            )

            after = account_keys(target)
            if after[slot] == before[slot] or after[standby] != before[standby]:
                raise FoundryError("Could not confirm the expected key slot changes.")

            publish_credentials(target, endpoint, after[slot])
        except FoundryError:
            raise FoundryError(
                f"Could not complete rotation of {slot}; Azure may have changed it. "
                "Run 'mintweir credentials' for the same account "
                f"(optionally with --slot {slot}) to refresh without regenerating "
                "again."
            ) from None

        print(
            f"Rotated {slot}; refreshed local upstream credentials. "
            "Restart the proxy to load them."
        )
