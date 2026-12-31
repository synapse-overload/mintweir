"""The quotas command: list unallocated regional quota."""

from dataclasses import dataclass
import json
import sys
from typing import Any

from mintweir.foundry import account, azure, capacity
from mintweir.foundry.azure import FoundryError

# A meter's label names its unit; the first phrase found wins.
QUOTA_UNITS = (
    ("tokens per minute", "TPM"),
    ("requests per minute", "RPM"),
    ("throughput unit", "PTU"),
    ("deployments", "Deployments"),
)


@dataclass(frozen=True)
class QuotaOptions:
    """Which meters to list; an empty tuple selects all of them."""

    subscription: str | None
    region: tuple[str, ...]
    model: tuple[str, ...]
    deployment_type: tuple[str, ...]
    include_zero: bool
    json: bool


def quotas(options: QuotaOptions) -> None:
    """Print the unallocated quota in the requested regions."""
    subscription = requested_subscription(options.subscription)

    regions = list(options.region) or discover_regions(subscription)
    rows = _collect_quota_rows(options, subscription, regions)

    rows.sort(
        key=lambda row: (
            row["Unit"],
            -row["Free"],
            row["Model"],
            row["Region"],
            row["DeploymentType"],
        )
    )

    if options.json:
        print(json.dumps(rows, indent=2))
    elif not rows:
        print("No matching quota meters. Remove a filter or use --include-zero.")
    else:
        print_table(rows)


def requested_subscription(requested: str | None) -> str:
    """Return the ID of the requested subscription, or of the selected account's."""
    if requested is None:
        requested = _selected_subscription()
    return account.subscription_id(requested)


def _selected_subscription() -> str:
    target = account.selected_target(account.read_json_credentials())
    if target is None:
        raise FoundryError(
            "Specify --subscription or select a Foundry account with 'mintweir target'."
        )
    return target.subscription


def discover_regions(subscription: str) -> list[str]:
    """Return the physical regions that publish Cognitive Services quota."""
    provider = azure.request(
        "GET",
        f"/subscriptions/{subscription}/providers/Microsoft.CognitiveServices",
        azure.RESOURCES_API,
        action="read the Cognitive Services regions",
    )

    usage_locations = set()
    for resource_type in provider.get("resourceTypes", []):
        if resource_type.get("resourceType", "").casefold() != "locations/usages":
            continue
        for location in resource_type.get("locations", []):
            usage_locations.add(location.casefold())

    available = azure.listing(
        f"/subscriptions/{subscription}/locations",
        azure.SUBSCRIPTIONS_API,
        action="list the Azure regions",
    )
    # The provider may list a region under any of these spellings.
    name_fields = ("name", "displayName", "regionalDisplayName")

    regions = []
    for location in available:
        region_type = location.get("metadata", {}).get("regionType", "")
        if region_type.casefold() != "physical":
            continue

        if any(
            str(location.get(field, "")).casefold() in usage_locations
            for field in name_fields
        ):
            regions.append(location["name"])

    if not regions:
        raise FoundryError("No regional quota endpoints found; specify --region.")
    return regions


def _collect_quota_rows(
    options: QuotaOptions, subscription: str, regions: list[str]
) -> list[dict[str, Any]]:
    """Read each region, skipping the ones that fail, and apply the filters."""
    rows: list[dict[str, Any]] = []
    successes = 0

    for region in sorted(set(regions), key=str.casefold):
        try:
            usage = capacity.regional_usage(subscription, region)
        except FoundryError as error:
            print(
                f"Warning: could not read quota in {region}; skipping. {error}",
                file=sys.stderr,
            )
            continue

        successes += 1
        rows.extend(_matching_quota_rows(options, region, usage))

    if not successes:
        raise FoundryError("Could not read quota in any requested region.")
    return rows


def _matching_quota_rows(
    options: QuotaOptions, region: str, usage: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep the OpenAI meters that pass the command-line filters."""
    models = {value.casefold() for value in options.model}
    kinds = {value.casefold() for value in options.deployment_type}

    rows = []
    for quota in usage:
        meter = (quota.get("name") or {}).get("value", "")
        if not meter.casefold().startswith("openai."):
            continue
        if not options.include_zero and quota.get("limit", 0) == 0:
            continue

        row = quota_row(region, quota)
        if models and row["Model"].casefold() not in models:
            continue
        if kinds and row["DeploymentType"].casefold() not in kinds:
            continue
        rows.append(row)

    return rows


def quota_row(region: str, quota: dict[str, Any]) -> dict[str, Any]:
    """Turn one Azure usage meter into a row with plain units.

    Meter names look like "OpenAI.<deployment type>.<model>".
    """
    name = quota.get("name") or {}
    parts = name.get("value", "").split(".", 2)
    kind = parts[1] if len(parts) > 1 else ""

    model = "(shared)"
    if len(parts) == 3 and kind.casefold() != "finetuned":
        model = parts[2]

    label = name.get("localizedValue", "").casefold()
    scale = _quota_scale(label)
    limit = quota.get("limit", 0) * scale
    allocated = quota.get("currentValue", 0) * scale

    return {
        "Region": region,
        "Model": model,
        "DeploymentType": kind,
        "Unit": _quota_unit(label),
        "Limit": limit,
        "Allocated": allocated,
        "Free": limit - allocated,
    }


def _quota_unit(label: str) -> str:
    if label.startswith("enqueued"):
        return "Queued tokens"

    for phrase, unit in QUOTA_UNITS:
        if phrase in label:
            return unit
    return "Quota units"


def _quota_scale(label: str) -> int:
    """Some meters count in thousands or ten thousands."""
    if "ten thousand" in label or "10,000" in label:
        return 10000
    if "thousand" in label or "1,000" in label:
        return 1000
    return 1


def print_table(rows: list[dict[str, Any]]) -> None:
    """Print the rows under their field names, which are the same in each."""
    widths = {
        column: max(len(column), *(len(str(row[column])) for row in rows))
        for column in rows[0]
    }

    print("  ".join(column.ljust(width) for column, width in widths.items()))
    for row in rows:
        cells = (str(row[column]).ljust(width) for column, width in widths.items())
        print("  ".join(cells))
