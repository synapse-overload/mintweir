"""The snapshot of an account's deployments: sync writes it, the proxy reads it.

It holds no key, so that every user of a shared proxy may read it."""

from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from mintweir.shared.models import Capabilities
from mintweir.shared.private_files import atomic_write, read_json
from mintweir.shared.upstream_credentials import responses_endpoint

# Azure rate-limit rule keys, mapped to LiteLLM's parameter names.
LIMITS = {"token": "tpm", "request": "rpm"}


SNAPSHOT_MAX_AGE = timedelta(hours=24)


SNAPSHOT_SCHEMA = 3  # Older snapshots cannot distinguish paused deployments.


MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")


# One deployment as stored in the snapshot.
Row = dict[str, Any]


def valid_limits(limits: Any) -> bool:
    """Whether ``limits`` holds only positive integer tpm/rpm values."""
    return (
        isinstance(limits, dict)
        and set(limits).issubset(LIMITS.values())
        and all(type(value) is int and value > 0 for value in limits.values())
    )


def normalize_deployments(response: Any) -> dict[str, Row]:
    """Reduce Azure's deployment list to snapshot rows keyed by casefolded name."""
    if not isinstance(response, list):
        raise ValueError("Azure did not return a deployment list.")

    deployments: dict[str, Row] = {}

    for item in response:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not MODEL_NAME.fullmatch(name):
            raise ValueError(
                "Azure returned an invalid deployment name; snapshot not updated."
            )

        key = name.casefold()
        properties = item.get("properties")
        if (
            key in deployments
            or not isinstance(properties, dict)
            or not _nonempty_string(properties.get("provisioningState"))
        ):
            raise ValueError(
                f"Azure returned duplicate or invalid metadata for {name}; "
                "snapshot not updated."
            )

        deployments[key] = _deployment_row(name, properties, item.get("sku"))

    return deployments


def _deployment_row(name: str, properties: dict[str, Any], sku: Any) -> Row:
    """Build the snapshot row for one deployment.

    Model details are only recorded for deployments that have succeeded.
    """
    state = properties["provisioningState"]
    row: Row = {"name": name, "state": state}

    deployment_state = properties.get("deploymentState")
    if isinstance(deployment_state, str):
        row["deployment_state"] = deployment_state

    if state != "Succeeded":
        return row

    model = properties.get("model")
    if (
        not isinstance(model, dict)
        or not _nonempty_string(model.get("name"))
        or not _nonempty_string(model.get("format"))
    ):
        raise ValueError(
            f"Azure returned no usable model metadata for {name}; snapshot not updated."
        )

    row.update(
        model=model["name"],
        format=model["format"],
        responses=capability_enabled(properties.get("capabilities"), "responses"),
        limits=azure_rate_limits(properties.get("rateLimits")),
    )

    if isinstance(model.get("version"), str):
        row["version"] = model["version"]

    if isinstance(sku, dict):
        if isinstance(sku.get("name"), str):
            row["sku"] = sku["name"]
        if type(sku.get("capacity")) is int:
            row["capacity"] = sku["capacity"]

    return row


def _nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def capability_enabled(capabilities: Any, key: str) -> bool:
    """Azure reports capabilities as strings such as "true"."""
    value = capabilities.get(key) if isinstance(capabilities, dict) else None

    if isinstance(value, str):
        return value.casefold() == "true"
    return value is True


def azure_rate_limits(rules: Any) -> dict[str, int]:
    """Return the deployment-wide per-minute limits, keeping the lowest of each."""
    limits: dict[str, int] = {}

    for rule in rules if isinstance(rules, list) else ():
        # Rules with match patterns only cover some requests.
        if not isinstance(rule, dict) or rule.get("matchPatterns") not in (None, []):
            continue

        key, count = rule.get("key"), rule.get("count")
        if (
            not isinstance(key, str)
            or key not in LIMITS
            or rule.get("renewalPeriod") != 60
            or isinstance(count, bool)
            or not isinstance(count, int | float)
            or count <= 0
            or count % 1 != 0
        ):
            continue

        unit, count = LIMITS[key], int(count)
        limits[unit] = min(limits.get(unit, count), count)

    return limits


def snapshot_path(root: Path, endpoint: str) -> Path:
    """Return the snapshot file for an endpoint."""
    canonical = responses_endpoint(endpoint)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return root / ".local" / "foundry-deployments" / f"{digest}.json"


def save_snapshot(
    root: Path, endpoint: str, account: object, deployments: dict[str, Row]
) -> None:
    """Write the key-free snapshot the proxy builds its routes from."""
    endpoint = responses_endpoint(endpoint)
    snapshot = {
        "schema": SNAPSHOT_SCHEMA,
        "endpoint": endpoint,
        "account": str(account),
        "synced_at": datetime.now(UTC).isoformat(),
        "deployments": deployments,
    }
    atomic_write(snapshot_path(root, endpoint), json.dumps(snapshot, indent=2) + "\n")


def load_snapshot(root: Path, endpoint: str) -> dict[str, Any] | None:
    """Return the validated snapshot for an endpoint, or None if never synced."""
    try:
        snapshot = read_json(snapshot_path(root, endpoint))
        if snapshot is not None:
            _check_snapshot(snapshot, endpoint)
    except KeyError, TypeError, AttributeError, ValueError:
        raise ValueError(
            "Invalid, outdated, or mismatched deployment snapshot; "
            "rerun 'mintweir sync-deployments'."
        ) from None

    return snapshot


def check_snapshot_text(text: str, endpoint: str) -> None:
    """Raise ValueError unless ``text`` is a usable snapshot for the endpoint."""
    try:
        _check_snapshot(json.loads(text), endpoint)
    except KeyError, TypeError, AttributeError, ValueError:
        raise ValueError(
            "the snapshot is invalid, outdated, or for another endpoint."
        ) from None


def _check_snapshot(snapshot: Any, endpoint: str) -> None:
    """Raise if the snapshot is malformed or belongs to another endpoint."""
    if (
        snapshot["schema"] != SNAPSHOT_SCHEMA
        or responses_endpoint(snapshot["endpoint"]) != responses_endpoint(endpoint)
        or not _nonempty_string(snapshot["account"])
    ):
        raise ValueError

    synced = datetime.fromisoformat(snapshot["synced_at"])
    if synced.utcoffset() is None:
        raise ValueError

    for key, row in snapshot["deployments"].items():
        _check_row(key, row)


def _check_row(key: str, row: Any) -> None:
    """Raise if a stored deployment row is malformed."""
    if (
        row["name"].casefold() != key
        or not MODEL_NAME.fullmatch(row["name"])
        or not _nonempty_string(row["state"])
        or not isinstance(row.get("deployment_state", ""), str)
    ):
        raise ValueError

    if row["state"] != "Succeeded":
        return

    if (
        not _nonempty_string(row["model"])
        or not _nonempty_string(row["format"])
        or type(row["responses"]) is not bool
        or not valid_limits(row["limits"])
    ):
        raise ValueError

    # Snapshots of earlier versions do not have them.
    Capabilities.read(row.get("capabilities", {}))


def unavailability(row: Row) -> str | None:
    """Explain why a deployment cannot be a route, or return None if it can."""
    if row["state"] != "Succeeded":
        return f"Azure state: {row['state']}"
    if row.get("deployment_state", "").casefold() == "paused":
        return "Azure deployment is paused"
    if row["format"].casefold() != "openai":
        return f"unsupported Azure model format: {row['format']}"
    if not MODEL_NAME.fullmatch(row["model"]):
        return "unsupported Azure model name"
    if not row["responses"]:
        return "Azure does not advertise Responses API support"
    return None
