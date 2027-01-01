"""Detects what each deployed model can do.

Azure's management API reports names, versions and rate limits, but for current
models neither token limits nor reasoning effort levels. They come from two other
places:

- Microsoft's public model catalog, the one behind the Foundry portal, has the token
  limits, the kinds of input and the abilities. It needs no sign-in, and only model
  names and versions are sent to it. It is not a documented interface, so anything
  unexpected in an answer counts as unknown.
- Only the model itself knows its effort levels: it names them when it refuses one.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from http.client import HTTPException
import json
import re
import time
from typing import Any, override
import urllib.error
import urllib.request

from mintweir.foundry import azure
from mintweir.foundry.capacity import field, text
from mintweir.shared.models import EFFORT, Capabilities
from mintweir.shared.snapshot import Row, unavailability
from mintweir.shared.upstream_credentials import responses_endpoint

CATALOG = "https://api.catalog.azureml.ms/asset-gallery/v1.0/models"
REGISTRY = "azure-openai"

# Real levels that many models lack. A made-up one could be refused before the model
# is considered, with a list of every level that exists. Current models refuse the
# first, and those that accept it refuse the second.
PROBES = ("minimal", "none")

# The least that Azure accepts, in case a model accepts the level and answers.
PROBE_OUTPUT_TOKENS = 16

TIMEOUT_SECONDS = 30
ADMISSION_SECONDS = 120
ADMISSION_POLL_SECONDS = 10
LARGEST_REPLY = 32 * 1024 * 1024

# A model's name, whose case may differ, and its version.
type Key = tuple[str, str]


class Undetected(Exception):
    """Says why something could not be detected."""


class NotAdmitted(Undetected):
    """The account's firewall refused this machine."""


@dataclass(frozen=True)
class Reply:
    status: int
    document: Any


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Treats a redirect as a failure: it would take the Azure key elsewhere."""

    @override
    def redirect_request(self, *_: Any) -> None:
        return None


def detect(
    deployments: dict[str, Row],
    endpoint: str,
    key: str | None,
    previous: dict[str, Row],
) -> list[str]:
    """Add to each usable deployment what its model can do.

    Returns a warning for everything that is unknown. What an earlier sync detected
    for the same version of a model is kept if it cannot be detected now.
    """
    rows = [row for row in deployments.values() if not unavailability(row)]
    if not rows:
        return []

    warnings = []
    known = _known(previous.values())
    try:
        listed = read_catalog({_key(row) for row in rows})
    except Undetected as error:
        listed = {}
        warnings.append(f"Could not read the public model catalog: {error}.")

    # Deployments of the same model share the answer.
    by_model = {_key(row): row for row in rows}
    found = {model: _merged(listed.get(model), known.get(model)) for model in by_model}

    def ask(row: Row) -> tuple[str, ...] | Undetected:
        try:
            return reasoning_efforts(endpoint, key, row["name"])
        except Undetected as error:
            return error

    answers = azure.in_parallel(ask, by_model.values())
    for model, answer in zip(by_model, answers, strict=True):
        if not isinstance(answer, Undetected):
            found[model] = replace(
                found[model],
                reasoning_efforts=answer,
                reasoning=True if answer else found[model].reasoning,
            )
        elif found[model].reasoning_efforts is None:
            name = by_model[model]["model"]
            warnings.append(f"Effort levels of {name} are unknown: {answer}.")

    for row in rows:
        capabilities = found[_key(row)]
        if document := capabilities.document():
            row["capabilities"] = document
    for model, row in by_model.items():
        if listed and found[model].max_prompt_tokens is None:
            warnings.append(f"Token limits of {row['model']} are not in the catalog.")
    return warnings


def _key(row: Row) -> Key:
    return row["model"].casefold(), row.get("version", "")


def _known(rows: Iterable[Row]) -> dict[Key, Capabilities]:
    """Return what an earlier snapshot says about each model."""
    return {
        _key(row): Capabilities.read(row["capabilities"])
        for row in rows
        if "capabilities" in row
    }


def _merged(new: Capabilities | None, old: Capabilities | None) -> Capabilities:
    """Return the new values, with the old ones in place of any that are unknown."""
    values = (old or Capabilities()).document() | (new or Capabilities()).document()
    return Capabilities.read(values)


# --- The public catalog -------------------------------------------------------


def read_catalog(models: set[Key]) -> dict[Key, Capabilities]:
    """Return what the public catalog says about these versions of models."""
    filters = [
        {"field": name, "operator": "eq", "values": sorted(values)}
        for name, values in (
            ("name", {name for name, _ in models}),
            ("version", {version for _, version in models if version}),
        )
        if values
    ]
    reply = _post(CATALOG, {"filters": filters, "pageSize": 100})
    summaries = field(reply.document, "summaries")
    if reply.status != 200 or not isinstance(summaries, list):
        raise Undetected(f"it answered with HTTP {reply.status}")

    found = {}
    for summary in summaries:
        name, version = field(summary, "name"), field(summary, "version")
        if field(summary, "registryName") != REGISTRY or not isinstance(version, str):
            continue
        found[text(name), version] = _from_catalog(summary)
    return {model: found[model] for model in models if model in found}


def _from_catalog(summary: dict[str, Any]) -> Capabilities:
    limits = field(summary, "modelLimits")
    window = field(field(limits, "textLimits"), "inputContextWindow")
    output = field(field(limits, "textLimits"), "maxOutputTokens")

    # The window holds the prompt and the output together. The entry of gpt-5-codex
    # gives the prompt alone, so its limit comes out too low, which is harmless.
    if type(window) is not int or type(output) is not int or not 0 < output < window:
        prompt = output = None
    else:
        prompt = window - output

    inputs = field(limits, "supportedInputModalities")
    listed = field(summary, "modelCapabilities")
    # Many entries leave out abilities that the model has, so only one that is
    # listed says anything.
    abilities = listed if isinstance(listed, list) else []

    return Capabilities(
        max_prompt_tokens=prompt,
        max_output_tokens=output,
        vision="image" in inputs if isinstance(inputs, list) and inputs else None,
        tool_calls="tool-calling" in abilities or None,
        reasoning="reasoning" in abilities or None,
    )


# --- The model itself ---------------------------------------------------------


def reasoning_efforts(
    endpoint: str, key: str | None, deployment: str
) -> tuple[str, ...]:
    """Return the effort levels that a deployment accepts, from its refusal of one.

    Azure does not charge for a refused request. Empty if the model takes no level.
    """
    if key is None:
        raise Undetected("there is no saved key for this account")

    for effort in PROBES:
        body = {
            "model": deployment,
            "input": "Hi",
            "max_output_tokens": PROBE_OUTPUT_TOKENS,
            "store": False,
            "reasoning": {"effort": effort},
        }
        reply = _post(f"{responses_endpoint(endpoint)}/responses", body, key)
        if reply.status == 200:
            continue
        return _named_efforts(reply)

    raise Undetected("the model accepted every level that was tried")


def wait_until_admitted(endpoint: str, key: str | None, deployment: str) -> None:
    """Give a new firewall rule time to take effect."""
    deadline = time.monotonic() + ADMISSION_SECONDS
    while True:
        try:
            reasoning_efforts(endpoint, key, deployment)
        except NotAdmitted:
            if time.monotonic() >= deadline:
                return
        except Undetected:
            return
        else:
            return
        time.sleep(ADMISSION_POLL_SECONDS)


def _named_efforts(reply: Reply) -> tuple[str, ...]:
    """Read the levels from a refusal such as: ... Supported values are: 'low'."""
    error = field(reply.document, "error")
    code, message = field(error, "code"), field(error, "message")

    if reply.status == 400 and field(error, "param") == "reasoning.effort":
        if code == "unsupported_parameter":
            return ()
        if code == "unsupported_value" and isinstance(message, str):
            _, _, values = message.partition("Supported values are:")
            efforts = tuple(re.findall(r"'([^']*)'", values))
            if efforts and all(EFFORT.fullmatch(effort) for effort in efforts):
                return efforts

    if reply.status == 403 and "firewall" in text(message):
        raise NotAdmitted(
            "the account's firewall does not admit this machine. If it has no rule "
            "yet, run 'mintweir firewall --keep-existing'. A new rule can take a few "
            "minutes; then run 'mintweir sync-deployments'"
        )
    raise Undetected(f"Azure answered with HTTP {reply.status}")


# --- Requests -----------------------------------------------------------------


def _post(url: str, body: dict[str, Any], key: str | None = None) -> Reply:
    """Send JSON and return the answer, also if it is an error."""
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["api-key"] = key
    request = urllib.request.Request(url, json.dumps(body).encode(), headers)
    opener = urllib.request.build_opener(_NoRedirects)

    try:
        try:
            response = opener.open(request, timeout=TIMEOUT_SECONDS)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            status, content = response.status, response.read(LARGEST_REPLY)
    except OSError, HTTPException:
        raise Undetected("there was no answer") from None

    try:
        return Reply(status, json.loads(content))
    except ValueError:
        return Reply(status, None)
