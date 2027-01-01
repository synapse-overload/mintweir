"""The LiteLLM configuration: the policy combined with the deployment snapshot."""

from collections.abc import Iterable
from datetime import UTC, datetime
import os
from pathlib import Path
import sys
from typing import Any

import yaml

from mintweir.proxy.credentials import azure_credentials
from mintweir.proxy.server.admission import deployment_overrides, settings_for
from mintweir.shared import paths, settings
from mintweir.shared.models import Capabilities, ServedModel
from mintweir.shared.snapshot import (
    LIMITS,
    MODEL_NAME,
    SNAPSHOT_MAX_AGE,
    Row,
    load_snapshot,
    unavailability,
    valid_limits,
)


def load_policy(
    path: Path,
) -> tuple[dict[str, Any], dict[str, dict[str, int]], dict[str, Any] | None]:
    """Read the proxy policy and split off the parts LiteLLM does not know.

    Returns the LiteLLM settings, the local caps keyed by casefolded deployment
    name, and the ``foundry_admission`` section (None when absent).
    """
    import yaml

    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        raise ValueError(f"Invalid YAML in {path}.") from None

    if not isinstance(config, dict) or "model_list" in config:
        raise ValueError(
            f"Expected proxy policy without model_list in {path}; "
            "routes come from Azure."
        )

    policy = config.pop("foundry_sync", {})
    if not isinstance(policy, dict) or set(policy) - {"local_caps"}:
        raise ValueError("Expected only local_caps under foundry_sync.")

    admission = config.pop("foundry_admission", None)
    _check_admission(admission)
    _check_retry_ownership(config)

    return config, _normalize_caps(policy.get("local_caps", {})), admission


def _check_admission(admission: Any) -> None:
    """Validate foundry_admission now, so a mistake stops startup."""
    if admission is None:
        return

    # Checking the defaults and each override validates every value.
    settings_for(admission, "")
    for name in deployment_overrides(admission):
        if not MODEL_NAME.fullmatch(name):
            raise ValueError(
                f"foundry_admission.deployments: {name!r} is not a deployment name."
            )
        settings_for(admission, name)


# LiteLLM settings with which the router could resend a request, or send it to
# another group, without the admission controller admitting that send.
_FALLBACK_SETTINGS = (
    "fallbacks",
    "context_window_fallbacks",
    "content_policy_fallbacks",
    "default_fallbacks",
)


def _check_retry_ownership(config: dict[str, Any]) -> None:
    """Reject settings that would give LiteLLM retries of its own.

    The admission controller is the only owner of retries. A second owner
    would send to Azure without an admission, so the policy may not enable one;
    a mistake stops startup instead of silently multiplying sends.
    """
    for section in ("router_settings", "litellm_settings"):
        settings = config.get(section)
        if not isinstance(settings, dict):
            continue

        def reject(key: str, section: str = section) -> None:
            raise ValueError(
                f"{section}.{key} would let LiteLLM resend requests that the "
                "admission controller never admitted; retries belong to "
                "foundry_admission.max_retries."
            )

        for key in _FALLBACK_SETTINGS:
            if settings.get(key):
                reject(key)
        if settings.get("num_retries") not in (None, 0):
            reject("num_retries")
        if section == "router_settings":
            if settings.get("model_group_retry_policy"):
                reject("model_group_retry_policy")
            if settings.get("enable_mid_stream_fallback_continuation"):
                reject("enable_mid_stream_fallback_continuation")
            retry_policy = settings.get("retry_policy")
            if isinstance(retry_policy, dict) and any(retry_policy.values()):
                reject("retry_policy")


def _normalize_caps(caps: Any) -> dict[str, dict[str, int]]:
    """Validate local_caps and casefold its deployment names."""
    valid = isinstance(caps, dict) and all(
        isinstance(name, str) and MODEL_NAME.fullmatch(name) and valid_limits(values)
        for name, values in caps.items()
    )
    if not valid:
        raise ValueError(
            "foundry_sync.local_caps must map Azure deployment names to positive "
            "integer tpm/rpm."
        )

    normalized = {name.casefold(): values for name, values in caps.items()}
    if len(normalized) != len(caps):
        raise ValueError("Duplicate deployment names under foundry_sync.local_caps.")
    return normalized


def effective_config(
    path: Path, root: Path, endpoint: str
) -> tuple[dict[str, Any], list[str]]:
    """Combine the policy at ``path`` with the endpoint's deployment snapshot.

    Returns the LiteLLM configuration and the warnings to show the user.
    """
    snapshot = load_snapshot(root, endpoint)
    if snapshot is None:
        raise ValueError(
            "No deployment snapshot for this endpoint. Run "
            "'mintweir sync-deployments' for the account used by the proxy."
        )

    config, caps, admission = load_policy(path)
    notes = [
        *_unmatched("foundry_sync.local_caps", caps, snapshot),
        *_unmatched(
            "foundry_admission.deployments",
            deployment_overrides(admission or {}),
            snapshot,
        ),
    ]
    routes = []

    age = datetime.now(UTC) - datetime.fromisoformat(snapshot["synced_at"])
    if age > SNAPSHOT_MAX_AGE:
        notes.append(
            "Deployment snapshot is older than 24 hours; "
            "rerun 'mintweir sync-deployments'."
        )

    for key, row in sorted(snapshot["deployments"].items()):
        if reason := unavailability(row):
            notes.append(f"Omitting {row['name']}: {reason} (per deployment snapshot).")
            continue

        route = _route(row, caps.get(key, {}), notes)
        if (settings := settings_for(admission, row["name"])) is not None:
            route["model_info"]["foundry_admission"] = settings.as_dict()
        routes.append(route)

    if not routes:
        raise ValueError(
            "No healthy Azure OpenAI Responses deployments in the snapshot; "
            "check the account and rerun 'mintweir sync-deployments'."
        )

    config["model_list"] = routes
    return config, notes


def _unmatched(
    section: str, names: Iterable[str], snapshot: dict[str, Any]
) -> list[str]:
    """Warn about policy entries that apply to no deployment.

    A misspelled name would otherwise drop the limit it was meant to set. It is
    no error, because one policy may serve several accounts.
    """
    return [
        f"{section}: no deployment is named {name!r}, so its settings have no "
        "effect; check the spelling or rerun 'mintweir sync-deployments'."
        for name in sorted(names)
        if name not in snapshot["deployments"]
    ]


def _route(row: Row, caps: dict[str, int], notes: list[str]) -> dict[str, Any]:
    """Build one LiteLLM model_list entry, adding a note for each missing limit."""
    name = row["name"]
    parameters = {
        "model": f"azure/{name}",
        "api_base": "os.environ/FOUNDRY_BASE_URL",
        "api_key": "os.environ/AZURE_API_KEY",
        # The admission controller owns retries, so the router must not resend
        # on its own, before or after a stream is returned. This is the route's
        # own budget; see the router policy and docs/admission-control.md.
        "num_retries": 0,
        **row["limits"],
    }

    for unit in LIMITS.values():
        cap = caps.get(unit)
        if cap is not None:
            # A local cap can only lower what Azure reported.
            parameters[unit] = min(parameters.get(unit, cap), cap)
        elif unit not in parameters:
            notes.append(
                f"{name}: no usable Azure {unit.upper()} limit in the snapshot; "
                "no local cap set."
            )

    return {
        "model_name": name,
        "litellm_params": parameters,
        "model_info": {"mode": "responses", "base_model": f"azure/{row['model']}"},
    }


def catalog(credentials: Path | None = None) -> dict[str, ServedModel]:
    """Return the routes the proxy would serve for these credentials."""
    try:
        endpoint, _ = azure_credentials(credentials)
    except PermissionError:
        # A user of the shared proxy, who may not read the Azure key.
        endpoint = settings.saved_endpoint()

    config, _ = effective_config(paths.POLICY, paths.state_root(), endpoint)
    return served_models(config, endpoint)


def served_models(config: dict[str, Any], endpoint: str) -> dict[str, ServedModel]:
    """Return the model behind each route, with what the last sync detected."""
    snapshot = load_snapshot(paths.state_root(), endpoint) or {"deployments": {}}

    models = {}
    for entry in config["model_list"]:
        name = entry["model_name"]
        row = snapshot["deployments"].get(name.casefold(), {})
        models[name] = ServedModel(
            entry["model_info"]["base_model"].removeprefix("azure/"),
            Capabilities.read(row.get("capabilities", {})),
        )
    return models


def prepare_proxy(
    credentials: Path | None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Return the LiteLLM configuration and the environment to run it with."""
    endpoint, upstream_key = azure_credentials(credentials)
    config, notes = effective_config(paths.POLICY, paths.state_root(), endpoint)

    for note in notes:
        print(f"Warning: {note}", file=sys.stderr)

    environment = dict(
        os.environ, FOUNDRY_BASE_URL=endpoint, AZURE_API_KEY=upstream_key
    )
    return config, environment


def write_config(directory: str | Path, config: dict[str, Any]) -> Path:
    path = Path(directory) / "litellm.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return path
