"""The models command: list the models that can be deployed now."""

from dataclasses import dataclass
import json
import sys
from typing import Any

from mintweir.foundry import azure, capacity, quotas
from mintweir.foundry.azure import FoundryError
from mintweir.foundry.capacity import Offer
from mintweir.foundry.diagnostics import Problem

# What Azure returned for one request, or why it failed.
type Reply[Value] = Value | FoundryError


@dataclass(frozen=True)
class ModelsOptions:
    """Where to look; an empty tuple selects every region."""

    subscription: str | None
    region: tuple[str, ...]
    json: bool


def models(options: ModelsOptions) -> None:
    """Print the models that a new deployment could use."""
    subscription = quotas.requested_subscription(options.subscription)
    regions = list(options.region) or quotas.discover_regions(subscription)

    offers = _read_offers(subscription, regions)
    rows = _deployable(subscription, offers) if offers else []
    rows.sort(key=lambda row: (row["Region"], row["Name"], row["Version"]))

    if options.json:
        print(json.dumps(rows, indent=2))
    elif not rows:
        print("No model can be deployed there now. Try another --region.")
    else:
        quotas.print_table(rows)


def _read_offers(subscription: str, regions: list[str]) -> list[Offer]:
    """Return the models with free quota in each region, skipping failed regions."""

    def read(name: str) -> Reply[tuple[list[Offer], list[str]]]:
        # Reduced at once, because the full catalogs of all regions are large.
        try:
            return _region_offers(capacity.read_region(subscription, name))
        except FoundryError as error:
            return error

    names = sorted({region.casefold() for region in regions})
    offers: list[Offer] = []
    successes = 0

    for name, reply in zip(names, azure.in_parallel(read, names), strict=True):
        if isinstance(reply, FoundryError):
            _warn(f"could not read the models in {name}; skipping. {reply}")
            continue

        successes += 1
        found, warnings = reply
        offers.extend(found)
        for warning in warnings:
            _warn(warning)

    if not successes:
        raise FoundryError("Could not read the models in any requested region.")
    return offers


def _region_offers(region: capacity.Region) -> tuple[list[Offer], list[str]]:
    """Return what the region offers, and a warning for each unclear model."""
    offers = []
    warnings = []

    for model in capacity.offered_models(region):
        try:
            offers.append(capacity.offer(region, model))
        except Problem as problem:
            if not problem.is_shortage:
                warnings.append(_unclear(model, region.name, problem))

    return offers, warnings


def _deployable(subscription: str, offers: list[Offer]) -> list[dict[str, Any]]:
    """Return a row for each offer that Azure also has capacity for."""

    def read(model: dict[str, str]) -> Reply[list[dict[str, Any]]]:
        try:
            return capacity.model_capacities(subscription, model)
        except FoundryError as error:
            return error

    # One answer covers all regions, so ask once for each model.
    distinct = {_key(offer.model): offer.model for offer in offers}
    replies = azure.in_parallel(read, distinct.values())
    capacities = dict(zip(distinct, replies, strict=True))

    if all(isinstance(reply, FoundryError) for reply in replies):
        raise FoundryError(f"Could not read the capacity of any model. {replies[0]}")
    for model, reply in zip(distinct.values(), replies, strict=True):
        if isinstance(reply, FoundryError):
            _warn(f"skipping {model['name']} {model['version']}. {reply}")

    rows = []
    for offer in offers:
        reply = capacities[_key(offer.model)]
        if isinstance(reply, FoundryError):
            continue

        try:
            largest = capacity.largest_capacity(offer, reply)
        except Problem as problem:
            if not problem.is_shortage:
                _warn(_unclear(offer.model, offer.region, problem))
            continue

        rows.append(
            {
                "Region": offer.region,
                "Name": offer.model["name"],
                "Version": offer.model["version"],
                "FreeQuota": offer.free_quota,
                "MaxCapacity": largest,
            }
        )
    return rows


def _key(model: dict[str, str]) -> tuple[str, str]:
    """Identify a model, whose name regions may write in a different case."""
    return model["name"].casefold(), model["version"]


def _unclear(model: dict[str, str], region: str, problem: Problem) -> str:
    return f"skipping {model['name']} {model['version']} in {region}: {problem}."


def _warn(message: str) -> None:
    print(f"Warning: {message}", file=sys.stderr)
