"""The deploy command: preflight, then deploy the template built from main.bicep."""

from dataclasses import dataclass
import json
import time
from typing import Any

from mintweir.foundry import account as foundry_account
from mintweir.foundry import azure, diagnostics, firewall
from mintweir.foundry import capacity as foundry_capacity
from mintweir.foundry.account import AccountSelection
from mintweir.foundry.azure import FoundryError
from mintweir.shared import paths
from mintweir.shared.models import ModelList, model_list

DEFAULT_LOCATION = "francecentral"

# The name Bicep gives to the first file that a template loads.
MODELS_VARIABLE = "$fxv#0"

# The template creates resources of these providers.
RESOURCE_PROVIDERS = ("Microsoft.CognitiveServices", "Microsoft.Network")
REGISTRATION_POLLS = 120


@dataclass(frozen=True)
class DeployOptions:
    account: AccountSelection
    location: str
    capacity: int | None
    max_quota: bool
    public_ip: str | None
    allow_existing_account: bool

    def __post_init__(self) -> None:
        if self.capacity is not None and self.max_quota:
            raise ValueError("--capacity cannot be combined with --max-quota.")


def deploy(options: DeployOptions) -> None:
    """Create the resource group if needed and deploy the template."""
    # First, so that a mistake in the user's file stops the command before the
    # journal records a request, and before Azure receives one.
    try:
        listed = model_list()
    except ValueError as error:
        raise FoundryError(str(error)) from None

    if options.max_quota or options.capacity:
        kind = "your own" if listed.is_users else "built-in"
        print(f"Model list ({kind}): {listed.path}", flush=True)

    template = deployment_template(listed.models)
    target = foundry_account.resolve_target(options.account, allow_generate=True)
    public_ip = azure.egress_ip(options.public_ip)
    register_providers(target.subscription)

    journal = firewall.deployment(
        paths.state_root(),
        target,
        public_ip,
    )
    with journal as begin_deployment:
        group_exists, account_exists = deployment_target_exists(target)

        acknowledged = options.account.name and options.allow_existing_account
        if account_exists and not acknowledged:
            raise FoundryError(
                f"Foundry account {target} already exists. To redeploy it, specify "
                "--name and --allow-existing-account. This replaces its IP "
                "allow-list and enables public network access and key "
                "authentication. No Azure resources were changed."
            )

        parameters = {
            "foundryName": target.name,
            "allowedPublicIp": public_ip,
            "location": options.location,
            "modelCapacity": options.capacity or 0,
        }

        if options.max_quota:
            if account_exists:
                require_new_model_aliases(target, listed)

            preflight = foundry_capacity.maximum_capacities(
                target.subscription, options.location, listed.models
            )
            for reason in preflight.skipped:
                print(f"Skipping {reason}", flush=True)

            capacities = preflight.capacities
            summary = ", ".join(f"{alias}={n}" for alias, n in capacities.items())
            print(f"Preflight capacity units: {summary}", flush=True)

            parameters["modelCapacities"] = capacities

        if not group_exists:
            _create_resource_group(target, options.location)

        _submit_deployment(
            target, begin_deployment(), template, parameters, options.location
        )

    print(f"Deployed Foundry target: {target}\nPermitted public IP: {public_ip}")
    print("Use 'mintweir target' with the deployed account flags to select it.")


def register_providers(subscription: str) -> None:
    """Enable the resource providers the template needs, once per subscription.

    Someone who may only deploy to one resource group cannot read their state.
    Then the deployment itself shows whether anything is missing.
    """
    for provider in RESOURCE_PROVIDERS:
        path = f"/subscriptions/{subscription}/providers/{provider}"
        try:
            state = _registration_state(path)
        except azure.AzureError:
            continue
        if state == "Registered":
            continue

        print(f"Registering {provider} for the subscription...", flush=True)
        azure.request(
            "POST",
            f"{path}/register",
            azure.RESOURCES_API,
            action=f"register {provider}; ask a subscription owner to do it",
        )
        _wait_until_registered(path, provider)


def _registration_state(path: str) -> Any:
    response = azure.request(
        "GET",
        path,
        azure.RESOURCES_API,
        action="read the resource provider",
    )
    return response.get("registrationState") if isinstance(response, dict) else None


def _wait_until_registered(path: str, provider: str) -> None:
    for _ in range(REGISTRATION_POLLS):
        if _registration_state(path) == "Registered":
            return
        time.sleep(azure.POLL_SECONDS)
    raise FoundryError(f"Azure is still registering {provider}; try again later.")


def deployment_target_exists(target: foundry_account.Target) -> tuple[bool, bool]:
    """Return whether the resource group and the account already exist."""
    group_exists = azure.exists(
        foundry_account.group_path(target),
        azure.RESOURCES_API,
        action="check the resource group",
        method="HEAD",
    )
    if not group_exists:
        return False, False

    account_exists = azure.exists(
        foundry_account.account_path(target),
        azure.COGNITIVE_SERVICES_API,
        action="check the account",
    )
    return True, account_exists


def require_new_model_aliases(
    target: foundry_account.Target, listed: ModelList
) -> None:
    """Stop --max-quota from resizing deployments that already exist."""
    deployments = foundry_account.read_deployments(target)

    if any(not isinstance(row.get("name"), str) for row in deployments):
        raise FoundryError(
            "Could not confirm which Foundry deployment aliases already exist."
        )

    existing = {row["name"].casefold() for row in deployments}
    aliases = [model["alias"] for model in listed.models]
    if collisions := [alias for alias in aliases if alias.casefold() in existing]:
        raise FoundryError(
            "--max-quota is for new deployments and will not resize existing "
            f"aliases: {', '.join(collisions)}. To add other models, leave these "
            f"out of {paths.user_models()}. No Azure resources were changed."
        )


def deployment_template(models: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the compiled template with these models.

    Compiling main.bicep copied the built-in list into a variable. Replace it, so
    that choosing another model or version does not need the Bicep compiler.
    """
    template: dict[str, Any] = json.loads(paths.TEMPLATE.read_bytes())
    template["variables"][MODELS_VARIABLE] = models
    return template


def _create_resource_group(target: foundry_account.Target, location: str) -> None:
    azure.request(
        "PUT",
        foundry_account.group_path(target),
        azure.RESOURCES_API,
        action="create the resource group",
        body={"location": location},
    )


def _submit_deployment(
    target: foundry_account.Target,
    deployment_name: str,
    template: dict[str, Any],
    parameters: dict[str, Any],
    location: str,
) -> None:
    """Run the ARM deployment, explaining a failure whose cause is known.

    Anything not recognised propagates unchanged. The journal and firewall
    recovery see the same exception either way: it is raised from here and the
    journal's pending record is left for the next run to settle.
    """
    path = foundry_account.deployment_path(target, deployment_name)
    action = "deploy the template"
    properties = {
        # Incremental: resources that the template does not name are left alone.
        "mode": "Incremental",
        "template": template,
        "parameters": {name: {"value": value} for name, value in parameters.items()},
    }

    try:
        azure.request(
            "PUT",
            path,
            azure.RESOURCES_API,
            action=action,
            body={"properties": properties},
        )
        finished = azure.wait_until_finished(path, azure.RESOURCES_API, action=action)

        if finished["properties"]["provisioningState"] != "Succeeded":
            entries = azure.error_entries(finished["properties"])
            raise azure.failure(action, entries)
    except azure.AzureError as error:
        raise diagnostics.deployment_failure(error, location) from None
