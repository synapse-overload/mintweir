"""What Global Standard capacity a new deployment of a model can use."""

from dataclasses import dataclass
from math import floor, isfinite
from typing import Any

from mintweir.foundry import azure
from mintweir.foundry.azure import AzureError, FoundryError
from mintweir.foundry.diagnostics import (
    Finding,
    Problem,
    Reason,
    describe,
    findings,
    recovery_steps,
)
from mintweir.shared.snapshot import capability_enabled

SKU = "GlobalStandard"
FORMAT = "OpenAI"

# The kinds of account in Azure's catalog that can hold these models, best first.
KINDS = ("aiservices", "openai")

# A version whose lifecycle status is "Deprecated" no longer answers requests, but
# Azure still reports quota and capacity for it. One that is only going to be
# retired is "Deprecating".
RETIRED = "deprecated"

FINE_TUNE_METER = "-finetune"

MODEL_CAPACITIES_API = "2024-10-01"


def regional_usage(subscription: str, region: str) -> list[dict[str, Any]]:
    """Return the region's quota meters, with their limits and allocations."""
    return azure.listing(
        f"{_provider(subscription)}/locations/{region}/usages",
        azure.COGNITIVE_SERVICES_API,
        action="read the quota",
    )


def _provider(subscription: str) -> str:
    return f"/subscriptions/{subscription}/providers/Microsoft.CognitiveServices"


@dataclass(frozen=True)
class Region:
    """What Azure reports about one region: its models and its quota meters."""

    name: str
    catalog: list[dict[str, Any]]
    usage: list[dict[str, Any]]


def regional_models(subscription: str, region: str) -> list[dict[str, Any]]:
    """Return Azure's catalog of the models in a region."""
    return azure.listing(
        f"{_provider(subscription)}/locations/{region}/models",
        azure.COGNITIVE_SERVICES_API,
        action="list the available models",
    )


def read_region(subscription: str, name: str) -> Region:
    """Read what is needed to check any number of models in a region."""
    catalog = regional_models(subscription, name)
    return Region(name, catalog, regional_usage(subscription, name))


def default_version(catalog: list[dict[str, Any]], name: str) -> str | None:
    """Return the version of a model that Azure deploys unless told otherwise."""
    for kind in KINDS:
        for row in catalog:
            model = row.get("model")
            version = field(model, "version")
            if (
                text(row.get("kind")) == kind
                and text(field(model, "format")) == FORMAT.casefold()
                and text(field(model, "name")) == name.casefold()
                and field(model, "isDefaultVersion") is True
                and isinstance(version, str)
            ):
                return version
    return None


# ``deploy --max-quota`` and ``models`` both take these steps for each model, so that
# they agree: ``offer``, then ``model_capacities``, then ``largest_capacity``. The
# first and the last raise Problem if the model cannot be deployed.


@dataclass(frozen=True)
class Offer:
    """A model that a region offers and that has unallocated quota there."""

    region: str
    model: dict[str, str]
    meter: str
    free_quota: int
    sizes: Any


def offer(region: Region, model: dict[str, str]) -> Offer:
    """Find the model in the region's catalog, and its unallocated quota."""
    sku = deployment_sku(region.catalog, model)

    default = f"{FORMAT}.{SKU}.{model['name']}".casefold()
    meter = text(sku.get("usageName")) or default

    free = _unallocated_quota(region.usage, meter)
    return Offer(region.name, model, meter, free, sku.get("capacity"))


def model_capacities(subscription: str, model: dict[str, str]) -> list[dict[str, Any]]:
    """Return the capacity that Azure has left for a model, in all regions."""
    return azure.listing(
        f"{_provider(subscription)}/modelCapacities",
        MODEL_CAPACITIES_API,
        action="read the regional capacity",
        query={
            "modelFormat": FORMAT,
            "modelName": model["name"],
            "modelVersion": model["version"],
        },
    )


def largest_capacity(offered: Offer, rows: list[dict[str, Any]]) -> int:
    """Return the largest capacity that quota, region and SKU allow together."""
    matching = _matching_capacities(rows, offered.region, offered.model)
    available = min(matching, default=0)
    if available <= 0:
        raise Problem("no Azure-reported regional capacity", Reason.NO_CAPACITY)

    return largest_allowed(min(offered.free_quota, available), offered.sizes)


@dataclass(frozen=True)
class Preflight:
    """The capacity per alias, and the reason for each model that has none."""

    capacities: dict[str, int]
    skipped: list[str]


def maximum_capacities(
    subscription: str, region: str, models: list[dict[str, Any]]
) -> Preflight:
    """Return the largest capacity that each of the models can use.

    A model that Azure cannot deploy now is skipped. Every model is checked
    before failing, so the error lists all problems.
    """
    regional = read_region(subscription, region)

    capacities: dict[str, int] = {}
    claimed: dict[str, str] = {}
    errors: list[str] = []
    skipped: list[str] = []
    found: list[Finding] = []

    for model in models:
        alias = model["alias"]
        label = f"{alias} ({model['name']} {model['version']})"
        try:
            offered = offer(regional, model)
            capacity = largest_capacity(offered, model_capacities(subscription, model))
            if other := claimed.get(offered.meter):
                raise ValueError(
                    f"shares its quota with {other}, so neither has a largest "
                    "capacity of its own; list only one of them, or use --capacity"
                )
        except (ValueError, TypeError, FoundryError) as error:
            shortage = isinstance(error, Problem) and error.is_shortage
            problems = skipped if shortage else errors
            problems.append(f"{label}: {_failure_text(error)}")
            found.extend(findings(error))
        else:
            claimed[offered.meter] = alias
            capacities[alias] = capacity

    if errors or not capacities:
        raise FoundryError(_preflight_failure(region, errors + skipped, found))
    return Preflight(capacities, skipped)


def offered_models(region: Region) -> list[dict[str, str]]:
    """Return the name and version of each model that the proxy could serve.

    They have a Global Standard SKU and support the Responses API.
    """
    offered: dict[tuple[str, str], dict[str, str]] = {}

    for row in region.catalog:
        model = row.get("model")
        name, version = field(model, "name"), field(model, "version")
        if (
            text(row.get("kind")) not in KINDS
            or text(field(model, "format")) != FORMAT.casefold()
            or not isinstance(name, str)
            or not isinstance(version, str)
            or not capability_enabled(field(model, "capabilities"), "responses")
            or not _base_skus(model)
        ):
            continue
        offered.setdefault(
            (name.casefold(), version), {"name": name, "version": version}
        )

    return list(offered.values())


def _failure_text(error: Exception) -> str:
    """The reason for one model's failure, without Azure's raw output."""
    if isinstance(error, AzureError) and (cause := describe(error)):
        return f"Azure reported {cause}"
    return str(error)


def _preflight_failure(region: str, errors: list[str], found: list[Finding]) -> str:
    """The failure message: every problem, then what to do about each reason."""
    message = (
        f"No resources were changed. Max-quota preflight failed in {region}:\n  "
        + "\n  ".join(errors)
    )

    if steps := recovery_steps(found, region):
        message += "\nWhat to do:\n  " + "\n  ".join(steps)
    return message


def field(data: Any, key: str) -> Any:
    """Read ``key`` if ``data`` is a dictionary, else return None."""
    return data.get(key) if isinstance(data, dict) else None


def text(value: Any) -> str:
    """Casefold a string for comparison; anything else becomes empty."""
    return value.casefold() if isinstance(value, str) else ""


def whole(value: Any) -> int:
    """Require a non-negative whole number; booleans and strings are rejected."""
    if type(value) is int or (type(value) is float and value.is_integer()):
        number = int(value)
        if number >= 0:
            return number

    raise Problem("invalid capacity or quota value", Reason.MISSING_DATA)


def model_matches(row: Any, model: dict[str, str]) -> bool:
    """Whether an Azure model record is exactly this name and version."""
    return (
        text(field(row, "format")) == FORMAT.casefold()
        and text(field(row, "name")) == model["name"].casefold()
        and field(row, "version") == model["version"]
    )


def _base_skus(model: Any) -> list[dict[str, Any]]:
    """Return a catalog model's Global Standard SKUs for the model itself.

    A model that can be fine-tuned has a second one with its own meter, which
    only applies to deployments of a fine-tuned copy.
    """
    return [
        sku
        for sku in field(model, "skus") or []
        if text(field(sku, "name")) == SKU.casefold()
        and not text(field(sku, "usageName")).endswith(FINE_TUNE_METER)
    ]


def deployment_sku(
    catalog: list[dict[str, Any]], model: dict[str, str]
) -> dict[str, Any]:
    """Find the model's Global Standard SKU, preferring AIServices entries."""
    by_kind: dict[str, list[dict[str, Any]]] = {kind: [] for kind in KINDS}

    for row in catalog:
        kind, entry = text(row.get("kind")), row.get("model")
        if kind not in by_kind or not model_matches(entry, model):
            continue
        if text(field(entry, "lifecycleStatus")) == RETIRED:
            raise Problem("Azure has retired this version", Reason.NO_CAPACITY)
        by_kind[kind].extend(_base_skus(entry))

    skus = next((found for found in by_kind.values() if found), [])
    if not skus:
        raise Problem(
            f"this version is not listed for {SKU} in this region", Reason.NO_CAPACITY
        )
    if any(sku != skus[0] for sku in skus[1:]):
        raise Problem(f"conflicting {SKU} catalog entries", Reason.MISSING_DATA)
    return skus[0]


def _unallocated_quota(usage: list[dict[str, Any]], meter: str) -> int:
    """Return the quota on ``meter`` that no deployment has claimed yet."""
    matches = [row for row in usage if text(field(row.get("name"), "value")) == meter]
    if len(matches) != 1 or text(matches[0].get("status")) == "blocked":
        raise Problem(
            f"quota meter {meter} is missing, ambiguous, or blocked",
            Reason.MISSING_DATA,
        )

    limit = whole(matches[0].get("limit"))
    allocated = whole(matches[0].get("currentValue"))
    if limit <= allocated:
        raise Problem("no unallocated quota", Reason.EXHAUSTED_QUOTA)
    return limit - allocated


def _matching_capacities(
    rows: list[dict[str, Any]], region: str, model: dict[str, str]
) -> list[int]:
    """Pick this region, SKU and model out of the capacity rows."""
    capacities = []

    for row in rows:
        properties = row.get("properties")
        if (
            text(row.get("location")) != region.casefold()
            or text(field(properties, "skuName")) != SKU.casefold()
            or not model_matches(field(properties, "model"), model)
        ):
            continue

        value = field(properties, "availableCapacity")
        if type(value) not in (int, float) or not isfinite(value) or value < 0:
            raise Problem("invalid Azure regional capacity", Reason.MISSING_DATA)
        capacities.append(floor(value))

    return capacities


def largest_allowed(ceiling: int, config: Any) -> int:
    """Return the largest capacity up to ``ceiling`` that the SKU accepts."""
    if not isinstance(config, dict):
        raise Problem(
            "Azure did not report SKU capacity constraints", Reason.MISSING_DATA
        )

    minimum = max(1, whole(config.get("minimum", 1)))
    ceiling = min(ceiling, whole(config.get("maximum", ceiling)))
    step = whole(config.get("step", 1)) or 1

    if allowed := config.get("allowedValues"):
        choices = [whole(raw) for raw in allowed]
        capacity = max(
            (value for value in choices if minimum <= value <= ceiling), default=0
        )
    elif ceiling >= minimum:
        capacity = minimum + (ceiling - minimum) // step * step
    else:
        capacity = 0

    if not capacity:
        # Below the minimum, quota or regional capacity is what runs short;
        # otherwise the allowed values or step leave no valid size.
        reasons = (
            (Reason.EXHAUSTED_QUOTA, Reason.NO_CAPACITY)
            if ceiling < minimum
            else (Reason.INVALID_SIZING,)
        )
        raise Problem(
            "no valid capacity fits the quota and regional limit "
            f"({ceiling} units available)",
            *reasons,
        )
    return capacity
