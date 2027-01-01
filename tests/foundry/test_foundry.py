import contextlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import types
from typing import Any, override
import unittest
from unittest import mock

import yaml

from mintweir.cli import foundry as foundry_cli
from mintweir.foundry import account as foundry_account
from mintweir.foundry import azure as transport
from mintweir.foundry import capabilities, capacity, keys, quotas
from mintweir.foundry import deploy as foundry_deploy
from mintweir.foundry.azure import FoundryError
from mintweir.shared import paths, private_files
from mintweir.shared.snapshot import snapshot_path

SUB = "12345678-1234-1234-1234-123456789abc"
OTHER_SUB = "01234567-1234-1234-1234-123456789abc"
ACCOUNT = ["--subscription", SUB, "--resource-group", "rg", "--name", "my-foundry"]
KEYS = {"key1": "test-secret-one", "key2": "test-secret-two"}


def account(name="my-foundry", subscription=SUB, group="rg", subdomain=None):
    return {
        "id": f"/subscriptions/{subscription}/resourceGroups/{group}/providers/"
        f"Microsoft.CognitiveServices/accounts/{name}",
        "properties": {"customSubDomainName": subdomain or name},
    }


def meter(value, label=None, *, limit=0, used=0):
    """One quota meter, as Azure lists them for a region."""
    name = {"value": value}
    if label:
        name["localizedValue"] = label
    return {"name": name, "limit": limit, "currentValue": used}


def page(*values):
    """One page of an Azure collection."""
    return {"value": list(values)}


MODELS = [
    {"alias": "luna", "name": "gpt-6-luna", "version": "2026-09-22"},
    {"alias": "astra", "name": "gpt-6.2-astra", "version": "2026-11-17"},
    {"alias": "sol", "name": "gpt-6.2-sol", "version": "2026-11-17"},
    {"alias": "terra", "name": "gpt-6.1-terra", "version": "2026-10-26"},
]

# Replies to the requests that a deploy makes.
FOUND = None
MISSING = transport.AzureError("missing", status=404)
ACCEPTED = {"properties": {"provisioningState": "Accepted"}}
SUCCEEDED = {"properties": {"provisioningState": "Succeeded"}}


def sent(azure):
    """The method and the end of the path of each request, in order."""
    return [
        (call.args[0], call.args[1].rpartition("/")[2]) for call in azure.call_args_list
    ]


def submitted(azure):
    """The template deployment that was submitted."""
    (properties,) = (
        call.kwargs["body"]["properties"]
        for call in azure.call_args_list
        if call.args[0] == "PUT" and "/deployments/" in call.args[1]
    )
    return properties


def parameters(azure):
    return {
        name: item["value"] for name, item in submitted(azure)["parameters"].items()
    }


class MaxQuotaAzure:
    """Azure for a --max-quota deploy: catalog, quota, capacity and ARM calls.

    Every model starts with 78 unallocated units and its own quota meter.
    """

    # One SKU constraint and one regional capacity per model, in manifest order.
    SKU_CONSTRAINTS = (
        {"minimum": 10, "maximum": 1000, "step": 5},
        {"minimum": 1, "maximum": 500, "allowedValues": [25, 50, 100]},
        {"minimum": 1, "maximum": 60, "step": 1},
        {"minimum": 1, "maximum": 500, "step": 1},
    )
    REGIONAL_CAPACITY = (73, 100, 200, 200)

    def __init__(self, models):
        self.catalog = []
        self.meters = []
        self.submitted_capacities = None
        self._regional = {}

        rows = zip(models, self.SKU_CONSTRAINTS, self.REGIONAL_CAPACITY, strict=True)
        for index, (model, constraint, available) in enumerate(rows):
            self._add_model(index, model, constraint, available)

    def _add_model(self, index, model, constraint, available):
        usage_name = f"OpenAI.GlobalStandard.tier-{index}"
        identity = {
            "format": "OpenAI",
            "name": model["name"],
            "version": model["version"],
        }
        sku = {
            "name": "GlobalStandard",
            "usageName": usage_name,
            "capacity": constraint,
        }

        self.catalog.append(
            {
                "kind": "AIServices",
                "model": {
                    **identity,
                    "capabilities": {"responses": "true"},
                    "lifecycleStatus": "GenerallyAvailable",
                    "skus": [sku],
                },
            }
        )
        self.meters.append(
            meter(usage_name, "Tokens per minute (thousands)", limit=150, used=72)
        )
        self._regional[model["name"]] = identity, available

    def __call__(self, method, path, api_version, *, query=None, body=None, **_):
        assert path.startswith(f"/subscriptions/{SUB}/")

        match method, path.rpartition("/")[2]:
            case "GET", "models":
                return page(*self.catalog)
            case "GET", "usages":
                return page(*self.meters)
            case "GET", "modelCapacities":
                return self._capacity_page(query["modelName"])
            case "HEAD", "rg":
                raise MISSING
            case "PUT", "rg":
                return None
            case "PUT", name if name.startswith("foundry-"):
                models = body["properties"]["parameters"]["models"]["value"]
                self.submitted_capacities = {
                    model["alias"]: model["capacity"] for model in models
                }
                return ACCEPTED
            case "GET", name if name.startswith("foundry-"):
                return SUCCEEDED
            case _:
                raise AssertionError(f"Unexpected request: {method} {path}")

    def regional_capacity(self, index, available):
        """Change what Azure has left of one model."""
        name = list(self._regional)[index]
        self._regional[name] = self._regional[name][0], available

    def _capacity_page(self, model_name):
        identity, available = self._regional[model_name]
        properties = {
            "model": identity,
            "skuName": "GlobalStandard",
            "availableCapacity": available,
        }
        return page({"location": "FRANCECENTRAL", "properties": properties})


class FoundryTests(unittest.TestCase):
    @override
    def setUp(self):
        directory = self.enterContext(
            tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="tmp-foundry-")
        )
        self.root = Path(directory)
        self.enterContext(
            mock.patch.object(paths, "state_root", return_value=self.root)
        )
        self.path = foundry_account.credentials_path()
        self.path.parent.mkdir()
        # Detection has tests of its own; here it finds nothing.
        self.detect = self.enterContext(
            mock.patch.object(capabilities, "detect", return_value=[])
        )
        self.register = self.enterContext(
            mock.patch.object(foundry_deploy, "register_providers")
        )

    def cli(self, *args):
        output = io.StringIO()

        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = foundry_cli.main(list(args))

        return status, output.getvalue()

    def saved(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def seed(self, *, slot="key1"):
        self.path.write_text(
            json.dumps(
                {
                    "target": {
                        "subscription": SUB,
                        "resource_group": "rg",
                        "name": "my-foundry",
                    },
                    "endpoint": "https://my-foundry.openai.azure.com",
                    "api_key": KEYS[slot],
                }
            ),
            encoding="utf-8",
        )

    def test_deploy_targets_subscription_and_passes_template_parameters(self):
        with (
            mock.patch.object(
                transport,
                "request",
                side_effect=[MISSING, None, ACCEPTED, ACCEPTED, SUCCEEDED],
            ) as az,
            mock.patch.object(transport.time, "sleep") as sleep,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = foundry_cli.main(
                [
                    "deploy",
                    "--subscription",
                    SUB,
                    "--name",
                    "my-foundry",
                    "--public-ip",
                    "8.8.8.8",
                    "--capacity",
                    "12",
                    "--model",
                    "luna=gpt-6-luna@2026-09-22",
                ]
            )

        self.assertEqual(result, 0)
        self.assertTrue(
            all(
                call.args[1].startswith(f"/subscriptions/{SUB}/resourceGroups/")
                for call in az.call_args_list
            )
        )
        self.assertEqual([method for method, _ in sent(az)][:3], ["HEAD", "PUT", "PUT"])
        self.assertEqual(
            az.call_args_list[1].kwargs["body"], {"location": "francecentral"}
        )
        self.assertEqual(
            parameters(az),
            {
                "foundryName": "my-foundry",
                "allowedPublicIp": "8.8.8.8",
                "location": "francecentral",
                "models": [
                    {
                        "alias": "luna",
                        "name": "gpt-6-luna",
                        "version": "2026-09-22",
                        "capacity": 12,
                    }
                ],
            },
        )

        # It waits for Azure to finish instead of reporting success at once.
        sleep.assert_called_once_with(transport.POLL_SECONDS)

    def test_account_only_is_default_and_uses_incremental_mode(self):
        with mock.patch.object(
            transport, "request", side_effect=[FOUND, MISSING, ACCEPTED, SUCCEEDED]
        ) as az:
            status, output = self.cli("deploy", *ACCOUNT, "--public-ip", "8.8.8.8")

        self.assertEqual(status, 0, output)
        self.assertEqual(sent(az)[:2], [("HEAD", "rg"), ("GET", "my-foundry")])
        self.assertEqual(parameters(az)["models"], [])
        self.assertEqual(submitted(az)["mode"], "Incremental")
        self.assertIn("resources", submitted(az)["template"])

    def test_the_compiled_template_matches_its_sources(self):
        """Catch an edit to the Bicep file without a new build.

        CI also compiles the template; this needs no compiler.
        """
        template = json.loads(paths.TEMPLATE.read_bytes())
        source = paths.TEMPLATE.with_name("main.bicep").read_text(encoding="utf-8")

        declared = re.findall(r"^param (\w+) ", source, re.M)
        self.assertEqual(list(template["parameters"]), declared)

    def deploy(self, *flags, replies=(MISSING, None, ACCEPTED, SUCCEEDED)):
        flags = ("deploy", *ACCOUNT, "--public-ip", "8.8.8.8", *flags)

        with mock.patch.object(transport, "request", side_effect=replies) as azure:
            status, output = self.cli(*flags)
        return status, output, azure

    def test_models_get_azures_default_version_unless_another_is_given(self):
        def entry(name, version, **more):
            model = {"format": "OpenAI", "name": name, "version": version}
            return {"kind": "AIServices", "model": model | more}

        catalog = page(
            entry("gpt-test", "1"),
            entry("GPT-Test", "2", isDefaultVersion=True),
        )
        flags = ("--capacity", "5", "--model", "mine=gpt-test", "--model", "gpt-b@7")
        replies = (catalog, MISSING, None, ACCEPTED, SUCCEEDED)

        status, output, azure = self.deploy(*flags, replies=replies)

        self.assertEqual(status, 0, output)
        self.assertEqual(
            parameters(azure)["models"],
            [
                {"alias": "mine", "name": "gpt-test", "version": "2", "capacity": 5},
                {"alias": "gpt-b", "name": "gpt-b", "version": "7", "capacity": 5},
            ],
        )
        self.assertIn("Model mine: gpt-test 2", output)

    def test_an_unknown_model_stops_before_anything_is_recorded(self):
        flags = ("--max-quota", "--model", "gpt-nope")

        status, output, azure = self.deploy(*flags, replies=[page()])

        self.assertEqual(status, 1)
        self.assertIn("lists no such model in francecentral: gpt-nope", output)
        self.assertEqual(azure.call_count, 1)
        self.assertFalse((self.root / ".local" / "foundry-firewall").exists())

    def test_max_quota_skips_a_model_that_the_region_does_not_know(self):
        azure = MaxQuotaAzure(MODELS)
        flags = ("--max-quota", "--model", "gpt-nope", "--model", "luna=gpt-6-luna")
        azure.catalog[0]["model"]["isDefaultVersion"] = True

        status, output, _ = self.deploy(*flags, replies=azure)

        self.assertEqual(status, 0, output)
        self.assertIn("Skipping gpt-nope: Azure lists no such model", output)
        self.assertEqual(azure.submitted_capacities, {"luna": 70})

        # A fixed capacity is a promise for each model, so it stops.
        fixed = ("--capacity", "5", *flags[1:])
        status, output, az = self.deploy(*fixed, replies=azure)

        self.assertEqual(status, 1)
        self.assertIn("lists no such model in francecentral: gpt-nope", output)
        self.assertEqual(az.call_count, 1)

    def test_detection_uses_the_key_of_the_same_endpoint_also_from_a_script(self):
        script = self.path.with_name("foundry.env.sh")
        host = "https://my-foundry.openai.azure.com"
        for saved, expected in ((host, "legacy"), ("https://x.example", None)):
            script.write_text(
                f"export AZURE_OPENAI_BASE_URL={saved}\n"
                "export AZURE_OPENAI_API_KEY=legacy\n"
            )
            with (
                self.subTest(saved),
                mock.patch.object(
                    transport, "request", side_effect=[account(), page()]
                ),
            ):
                status, output = self.cli("sync-deployments", *ACCOUNT)
                self.assertEqual(status, 0, output)
                self.assertEqual(self.detect.call_args.args[2], expected)

    def test_a_subscription_name_must_match_exactly_one(self):
        named = {"displayName": "Dev", "subscriptionId": SUB}

        with mock.patch.object(transport, "request", return_value=page(named)):
            self.assertEqual(foundry_account.subscription_id("dev"), SUB)

        for found in ([], [named, named], [{"displayName": "dev"}]):
            with (
                self.subTest(found=len(found)),
                mock.patch.object(transport, "request", return_value=page(*found)),
                self.assertRaises(FoundryError),
            ):
                foundry_account.subscription_id("dev")

    def test_an_operation_that_fails_after_acceptance_is_explained(self):
        failed = {
            "properties": {
                "provisioningState": "Failed",
                "error": {
                    "code": "DeploymentFailed",
                    "message": "wrapper",
                    "details": [{"code": "InsufficientQuota", "message": "SECRET"}],
                },
            }
        }

        with mock.patch.object(
            transport, "request", side_effect=[MISSING, None, ACCEPTED, failed]
        ):
            status, output = self.cli("deploy", *ACCOUNT, "--public-ip", "8.8.8.8")

        self.assertEqual(status, 1)
        self.assertIn("InsufficientQuota (quota exhausted)", output)
        self.assertNotIn("SECRET", output)

    def test_max_quota_preflights_all_models_and_passes_individual_capacities(self):
        azure = MaxQuotaAzure(MODELS)
        flags = [*ACCOUNT, "--public-ip", "8.8.8.8", "--max-quota"]
        for model in MODELS:
            flags += ["--model", "{alias}={name}@{version}".format(**model)]

        with mock.patch.object(transport, "request", side_effect=azure) as az:
            status, output = self.cli("deploy", *flags)

            self.assertEqual(status, 0, output)
            self.assertEqual(
                azure.submitted_capacities,
                {"luna": 70, "astra": 50, "sol": 60, "terra": 78},
            )

            self.assertNotIn("Skipping", output)

            # Remove one model from the catalog and exhaust another's quota.
            azure.catalog.pop()
            azure.meters[1]["currentValue"] = 150

            status, output = self.cli("deploy", *flags)

            self.assertEqual(status, 0, output)
            self.assertEqual(azure.submitted_capacities, {"luna": 70, "sol": 60})
            self.assertRegex(output, r"Skipping astra \(.*\): no unallocated quota")
            self.assertRegex(output, r"Skipping terra \(.*\): this version is not")

            # Without any model left, nothing is written to Azure.
            azure.catalog.clear()
            az.reset_mock()

            status, output = self.cli("deploy", *flags)

            self.assertEqual(status, 1, output)
            self.assertIn("No resources were changed", output)
            self.assertNotIn("PUT", [method for method, _ in sent(az)])

    def test_max_quota_does_not_resize_existing_aliases(self):
        # Azure treats names that differ only in case as the same.
        status, output, az = self.deploy(
            "--max-quota",
            "--model",
            "Astra=gpt-x@1",
            "--allow-existing-account",
            replies=[FOUND, account(), page({"name": "ASTRA"})],
        )

        self.assertEqual(status, 1, output)
        self.assertIn("will not resize existing aliases: Astra", output)
        self.assertIn("--model ALIAS=NAME", output)
        self.assertEqual(az.call_count, 3)

    def test_render_config_exports_yaml_from_explicit_account_without_keys(self):
        deployments = [
            {
                "name": "new-route",
                "properties": {
                    "provisioningState": "Succeeded",
                    "model": {"name": "test-model", "format": "OpenAI"},
                    "capabilities": {"responses": True},
                },
            }
        ]
        details = account()
        details["properties"]["disableLocalAuth"] = True
        stdout, stderr = io.StringIO(), io.StringIO()

        with (
            mock.patch.object(
                transport, "request", side_effect=[details, page(*deployments)]
            ) as az,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            status = foundry_cli.main(["render-config", *ACCOUNT])

        self.assertEqual(status, 0, stderr.getvalue())
        self.assertEqual(az.call_count, 2)
        self.assertFalse(self.path.exists())

        (route,) = yaml.safe_load(stdout.getvalue())["model_list"]

        self.assertEqual(route["model_name"], "new-route")
        self.assertEqual(route["litellm_params"]["api_key"], "os.environ/AZURE_API_KEY")
        self.assertIn("Synced deployments", stderr.getvalue())

    def test_sync_reads_deployments_only_preserves_last_good_snapshot_and_reports_drift(
        self,
    ):
        self.seed()
        credentials = self.path.read_bytes()
        endpoint = "https://different-subdomain.openai.azure.com/openai/v1"
        details = account(subdomain="different-subdomain")
        deployment: dict[str, Any] = {
            "name": "astra",
            "properties": {
                "provisioningState": "Succeeded",
                "model": {
                    "name": "test-model",
                    "version": "2026-01-01",
                    "format": "OpenAI",
                },
                "capabilities": {"responses": "true"},
                "rateLimits": [
                    {"key": "token", "count": 123000.0, "renewalPeriod": 60.0}
                ],
            },
        }
        extra = {**deployment, "name": "extra"}

        with mock.patch.object(
            transport, "request", side_effect=[details, page(deployment, extra)]
        ) as az:
            status, output = self.cli("sync-deployments")

        self.assertEqual(status, 0, output)
        self.assertEqual(
            sent(az),
            [("GET", "my-foundry"), ("GET", "deployments")],
        )
        self.assertIn("123,000 TPM", output)
        self.assertIn("RPM not reported", output)
        self.assertIn("extra: test-model", output)
        self.assertNotIn(KEYS["key1"], output)
        # The saved key belongs to another endpoint, so it is not used for this one.
        self.assertIsNone(self.detect.call_args.args[2])

        path = snapshot_path(self.root, endpoint)
        snapshot = path.read_bytes()
        rows = json.loads(snapshot)["deployments"]

        self.assertEqual(set(rows), {"astra", "extra"})
        self.assertEqual(rows["astra"]["limits"], {"tpm": 123000})
        self.assertEqual(self.path.read_bytes(), credentials)

        # A failed sync leaves the last good snapshot in place.
        for failure in (
            FoundryError("permission denied"),
            {"unexpected": "shape"},
            page(deployment, deployment),
        ):
            with (
                self.subTest(failure=failure),
                mock.patch.object(transport, "request", side_effect=[details, failure]),
            ):
                self.assertEqual(self.cli("sync-deployments")[0], 1)
                self.assertEqual(path.read_bytes(), snapshot)

        # Pausing one deployment and deleting another is reported as drift.
        deployment["properties"]["deploymentState"] = "Paused"

        with mock.patch.object(
            transport, "request", side_effect=[details, page(deployment)]
        ):
            status, output = self.cli("sync-deployments")

        self.assertEqual(status, 0, output)
        self.assertIn("astra: omitted (Azure deployment is paused)", output)
        self.assertIn("Changed since last sync: astra, extra", output)
        self.assertNotIn("extra", json.loads(path.read_bytes())["deployments"])

        # Resuming brings the route back.
        deployment["properties"]["deploymentState"] = "Running"

        with mock.patch.object(
            transport, "request", side_effect=[details, page(deployment)]
        ):
            status, output = self.cli("sync-deployments")

        self.assertEqual(status, 0, output)
        self.assertIn("astra: test-model", output)
        self.assertIn("Changed since last sync: astra", output)

    def test_an_address_azure_cannot_see_does_not_run_azure(self):
        with (
            mock.patch.object(transport, "request") as az,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            for address in ("::1", "10.0.0.5", "192.168.1.4", "100.64.0.1"):
                with self.subTest(address):
                    result = foundry_cli.main(
                        ["deploy", "--subscription", SUB, "--public-ip", address]
                    )
                    self.assertEqual(result, 1)

        az.assert_not_called()

    def test_target_switch_and_credential_refresh_atomically_publish_matching_pair(
        self,
    ):
        self.seed()
        flags = [
            "--subscription",
            OTHER_SUB,
            "--resource-group",
            "other-rg",
            "--name",
            "second-account",
        ]
        details = account("second-account", OTHER_SUB, "other-rg", "custom-endpoint")
        alternate_keys = {"key1": "other-test-key-one", "key2": "other-test-key-two"}

        with mock.patch.object(
            transport, "request", side_effect=[details, alternate_keys]
        ) as az:
            status, output = self.cli("target", *flags)

        self.assertEqual(status, 0, output)
        self.assertEqual(
            self.saved(),
            {
                "target": {
                    "subscription": OTHER_SUB,
                    "resource_group": "other-rg",
                    "name": "second-account",
                },
                "endpoint": "https://custom-endpoint.openai.azure.com",
                "api_key": alternate_keys["key1"],
            },
        )
        self.assertTrue(
            all(
                call.args[1].startswith(f"/subscriptions/{OTHER_SUB}/")
                for call in az.call_args_list
            )
        )
        self.assertEqual(
            self.cli("target"), (0, f"{OTHER_SUB}/other-rg/second-account\n")
        )

        with mock.patch.object(
            transport, "request", side_effect=[details, alternate_keys]
        ) as az:
            status, output = self.cli("credentials", "--slot", "key2")

        self.assertEqual(status, 0, output)
        self.assertEqual(self.saved()["api_key"], alternate_keys["key2"])
        self.assertEqual(
            sent(az),
            [("GET", "second-account"), ("POST", "listKeys")],
        )
        self.assertNotIn(alternate_keys["key2"], output)

    def test_failed_target_switch_keeps_selection_and_key(self):
        self.seed()
        old = self.path.read_bytes()

        with (
            mock.patch.object(
                transport, "request", side_effect=[account("other-account"), KEYS]
            ),
            mock.patch.object(
                keys, "atomic_write", side_effect=OSError("test-private-error")
            ),
        ):
            self.path.with_name("foundry.lock").write_text("\n", encoding="utf-8")
            status, output = self.cli("target", "--name", "other-account")

        self.assertEqual(status, 1)
        self.assertNotIn("test-private-error", output)
        self.assertEqual(self.path.read_bytes(), old)

    def test_deploy_refuses_implicit_saved_target_or_cross_scope(self):
        self.seed()

        with mock.patch.object(transport, "request") as az:
            for flags in (
                [],
                ["--allow-existing-account"],
                ["--resource-group", "elsewhere"],
                ["--subscription", OTHER_SUB, "--name", "other-account"],
            ):
                status, output = self.cli("deploy", *flags, "--public-ip", "8.8.8.8")

                self.assertEqual(status, 1)
                self.assertIn("--name", output)
                az.assert_not_called()

        self.assertEqual(self.saved()["api_key"], KEYS["key1"])

    def test_explicit_existing_account_requires_acknowledgement_before_writes(self):
        flags = (*ACCOUNT, "--public-ip", "8.8.8.8")

        with mock.patch.object(
            transport, "request", side_effect=[FOUND, account()]
        ) as az:
            status, output = self.cli("deploy", *flags)

            self.assertEqual(status, 1)
            self.assertIn("--allow-existing-account", output)
            self.assertIn("replaces its IP allow-list", output)
            self.assertEqual(
                sent(az),
                [("HEAD", "rg"), ("GET", "my-foundry")],
            )

        with mock.patch.object(
            transport, "request", side_effect=[FOUND, account(), ACCEPTED, SUCCEEDED]
        ) as az:
            status, output = self.cli("deploy", *flags, "--allow-existing-account")

            self.assertEqual(status, 0, output)
            self.assertEqual(parameters(az)["foundryName"], "my-foundry")

    def test_key_slot_matching_accepts_equivalent_https_endpoint(self):
        target = foundry_account.Target(SUB, "rg", "my-foundry")
        endpoint = "https://my-foundry.openai.azure.com"
        data = {
            "endpoint": "https://MY-FOUNDRY.openai.azure.com:443/openai/v1/",
            "api_key": KEYS["key2"],
        }

        self.assertEqual(keys.local_slot(data, target, endpoint, KEYS), "key2")

        data["endpoint"] = endpoint + ":8443"

        self.assertIsNone(keys.local_slot(data, target, endpoint, KEYS))

    def test_rotation_changes_one_slot_and_stages_alternate_only_when_needed(self):
        for active in KEYS:
            with self.subTest(active=active):
                self.seed(slot=active)
                updated = dict(KEYS, key1="test-replacement")

                def fake_azure(
                    method, path, api_version, *, body=None, updated=updated, **_
                ):
                    if method == "GET":
                        return account()

                    if path.endswith("/regenerateKey"):
                        self.assertEqual(body, {"keyName": "Key1"})
                        self.assertEqual(self.saved()["api_key"], KEYS["key2"])

                        # Azure answers with both keys; they must not be used.
                        return {"key1": "unconfirmed", "key2": "unconfirmed"}

                    return updated if az.call_count == 4 else KEYS

                with mock.patch.object(
                    transport, "request", side_effect=fake_azure
                ) as az:
                    status, output = self.cli("rotate-key", "--slot", "key1", "--yes")

                self.assertEqual(status, 0, output)
                self.assertEqual(self.saved()["api_key"], updated["key1"])
                self.assertEqual(az.call_count, 4)
                self.assertEqual("Saved key2 locally" in output, active == "key1")

                for key in (*KEYS.values(), updated["key1"]):
                    self.assertNotIn(key, output + repr(az.call_args_list))

    def test_rotation_acknowledgment_and_preflight_write_failure_prevent_regeneration(
        self,
    ):
        self.seed()
        self.path.with_name("foundry.lock").write_text("\n", encoding="utf-8")

        for flags in ([], ["--yes"]):
            with (
                mock.patch.object(
                    transport, "request", side_effect=[account(), KEYS]
                ) as az,
                mock.patch.object(
                    keys, "atomic_write", side_effect=OSError("private error")
                ) as save,
            ):
                status, output = self.cli("rotate-key", "--slot", "key1", *flags)

            self.assertEqual(status, 1)
            self.assertEqual(az.call_count, 2)
            self.assertEqual(save.call_count, bool(flags))
            self.assertNotIn("private error", output)
            self.assertEqual(self.saved()["api_key"], KEYS["key1"])

    def test_rotation_final_write_failure_leaves_other_key_and_refresh_recovers(self):
        self.seed()
        self.path.with_name("foundry.lock").write_text("\n", encoding="utf-8")
        updated = dict(KEYS, key1="test-replacement")
        write = keys.atomic_write

        def fail_final(path, text, updated=updated):
            if json.loads(text)["api_key"] == updated["key1"]:
                raise OSError("test-secret-write-error")

            write(path, text)

        with (
            mock.patch.object(
                transport, "request", side_effect=[account(), KEYS, None, updated]
            ),
            mock.patch.object(keys, "atomic_write", side_effect=fail_final),
        ):
            status, output = self.cli("rotate-key", "--slot", "key1", "--yes")

        self.assertEqual(status, 1)
        self.assertIn("mintweir credentials", output)
        self.assertNotIn("test-secret-write-error", output)
        self.assertEqual(self.saved()["api_key"], updated["key2"])

        with mock.patch.object(transport, "request", side_effect=[account(), updated]):
            status, output = self.cli("credentials", "--slot", "key1")

        self.assertEqual(status, 0, output)
        self.assertEqual(self.saved()["api_key"], updated["key1"])

    def test_ambiguous_regeneration_failure_does_not_retry_or_discard_standby(self):
        self.seed(slot="key2")

        with mock.patch.object(
            transport,
            "request",
            side_effect=[account(), KEYS, FoundryError("test-private-error")],
        ) as az:
            status, output = self.cli("rotate-key", "--slot", "key2", "--yes")

        self.assertEqual(status, 1)
        self.assertEqual(az.call_count, 3)
        self.assertEqual(az.call_args.kwargs["body"], {"keyName": "Key2"})
        self.assertIn("Azure may have changed it", output)
        self.assertNotIn("test-private-error", output)
        self.assertEqual(self.saved()["api_key"], KEYS["key1"])

    def test_concurrent_credential_command_cannot_enter_rotation(self):
        self.seed()

        with (
            keys.credential_update(),
            mock.patch.object(transport, "request") as az,
        ):
            status, output = self.cli("rotate-key", "--slot", "key1", "--yes")

        self.assertEqual(status, 1)
        self.assertIn("Another operation", output)
        az.assert_not_called()

    def test_rotation_refuses_cross_account_and_refresh_migrates_legacy_slot(self):
        legacy = self.path.with_name("foundry.env.sh")
        legacy.write_text(
            "export AZURE_OPENAI_BASE_URL='https://my-foundry.openai.azure.com/openai/v1'\n"
            f"export AZURE_OPENAI_API_KEY='{KEYS['key2']}'\n",
            encoding="utf-8",
        )

        with mock.patch.object(
            transport, "request", side_effect=[account("other-account"), KEYS]
        ) as az:
            flags = [*ACCOUNT[:-1], "other-account"]
            status, output = self.cli("rotate-key", *flags, "--slot", "key1", "--yes")

        self.assertEqual(status, 1)
        self.assertIn("Cannot match", output)
        self.assertFalse(self.path.exists())
        self.assertEqual(az.call_count, 2)

        with mock.patch.object(transport, "request", side_effect=[account(), KEYS]):
            status, output = self.cli("credentials", *ACCOUNT)

        self.assertEqual(status, 0, output)
        self.assertEqual(self.saved()["api_key"], KEYS["key2"])
        self.assertTrue(legacy.exists())

    def test_quota_filters_units_json_and_partial_failure(self):
        meters = [
            meter(
                "OpenAI.GlobalStandard.model-a",
                "Tokens per minute (thousands)",
                limit=10,
                used=2,
            ),
            meter(
                "OpenAI.GlobalStandard.model-b",
                "Requests per minute",
                limit=5,
                used=1,
            ),
            meter("OpenAI.GlobalStandard.model-a", "Tokens per minute"),
        ]

        def fake_azure(method, path, api_version, **_):
            self.assertIn(f"/subscriptions/{SUB}/", path)

            if "/locations/west/" in path:
                raise FoundryError("failure")

            return page(*meters)

        stdout, stderr = io.StringIO(), io.StringIO()

        with (
            mock.patch.object(transport, "request", side_effect=fake_azure),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            status = foundry_cli.main(
                [
                    "quotas",
                    "--subscription",
                    SUB,
                    "--region",
                    "west",
                    "--region",
                    "east",
                    "--model",
                    "MODEL-A",
                    "--deployment-type",
                    "globalstandard",
                    "--json",
                ]
            )

        self.assertEqual(status, 0)
        self.assertIn("west", stderr.getvalue())
        self.assertIn("failure", stderr.getvalue())
        self.assertEqual(
            json.loads(stdout.getvalue()),
            [
                {
                    "Region": "east",
                    "Model": "model-a",
                    "DeploymentType": "GlobalStandard",
                    "Unit": "TPM",
                    "Limit": 10000,
                    "Allocated": 2000,
                    "Free": 8000,
                }
            ],
        )

    def test_discovery_and_include_zero(self):
        provider = {
            "resourceTypes": [
                {"resourceType": "locations/usages", "locations": ["East US"]}
            ]
        }
        locations = [
            {
                "name": "eastus",
                "displayName": "East US",
                "metadata": {"regionType": "Physical"},
            }
        ]
        usage = [
            meter("OpenAI.FineTuned.model", "Deployments"),
            meter("CognitiveServices.Accounts", limit=1),
        ]
        stdout = io.StringIO()

        with (
            mock.patch.object(
                transport,
                "request",
                side_effect=[provider, page(*locations), page(*usage)],
            ),
            contextlib.redirect_stdout(stdout),
        ):
            status = foundry_cli.main(
                ["quotas", "--subscription", SUB, "--include-zero", "--json"]
            )

        self.assertEqual(status, 0)
        self.assertEqual(
            [row["Model"] for row in json.loads(stdout.getvalue())], ["(shared)"]
        )

    def test_private_writer_real_replace_and_exclusive_create(self):
        with tempfile.TemporaryDirectory(dir=self.root) as directory:
            output = Path(directory) / "private" / "output"
            private_files.atomic_write(output, "first \u2603", replace=False)

            self.assertEqual(output.read_text(encoding="utf-8"), "first \u2603")

            if os.name != "nt":
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)

            with self.assertRaises(FileExistsError):
                private_files.atomic_write(output, "lost", replace=False)

            self.assertEqual(output.read_text(encoding="utf-8"), "first \u2603")

            private_files.atomic_write(output, "replaced")

            self.assertEqual(output.read_text(encoding="utf-8"), "replaced")

    def test_private_writer_rejects_linked_parent(self):
        with (
            mock.patch.object(Path, "is_symlink", return_value=True),
            self.assertRaises(OSError),
        ):
            private_files.atomic_write(Path("refused"), "secret")

    def test_quota_meters_are_labelled_with_unit_and_scale(self):
        cases = [
            ("Enqueued tokens (thousands)", "Queued tokens", 1000),
            ("Tokens Per Minute (thousands)", "TPM", 1000),
            ("Tokens per minute (ten thousand)", "TPM", 10000),
            ("Requests Per Minute - 10,000", "RPM", 10000),
            ("Requests per minute (1,000)", "RPM", 1000),
            ("Provisioned throughput unit", "PTU", 1),
            ("Standard deployments", "Deployments", 1),
            ("Something else", "Quota units", 1),
        ]

        for label, unit, scale in cases:
            with self.subTest(label=label):
                name = {"value": "OpenAI.Standard.gpt-x", "localizedValue": label}
                quota = {"name": name, "limit": 5, "currentValue": 2}

                row = quotas.quota_row("eastus", quota)

                expected = {
                    "Region": "eastus",
                    "Model": "gpt-x",
                    "DeploymentType": "Standard",
                    "Unit": unit,
                    "Limit": 5 * scale,
                    "Allocated": 2 * scale,
                    "Free": 3 * scale,
                }

                self.assertEqual(row, expected)

    def test_quota_meters_without_a_single_model_are_shared(self):
        cases = [
            ("OpenAI.Standard", "Standard"),
            ("OpenAI.FineTuned.gpt-x", "FineTuned"),
            ("", ""),
        ]

        for value, kind in cases:
            with self.subTest(value=value):
                row = quotas.quota_row("eastus", {"name": {"value": value}})

                self.assertEqual(
                    (row["Model"], row["DeploymentType"]), ("(shared)", kind)
                )


def azure_failure(document):
    """The exception that a refused deployment request raises."""
    entries = transport.error_entries(document)
    return transport.failure("deploy the template", entries, 400)


def codes(document):
    return [entry.code for entry in transport.error_entries(document)]


NESTED = {
    "status": "Failed",
    "error": {
        "code": "ResourceDeploymentFailure",
        "message": "wrapper",
        "details": [
            {
                "code": "InsufficientQuota",
                "message": "needs 50 units for deployment of key=SECRET-KEY",
            }
        ],
    },
}


class ErrorEntryTests(unittest.TestCase):
    def test_nested_error_yields_wrapper_then_cause(self):
        self.assertEqual(
            codes(NESTED), ["ResourceDeploymentFailure", "InsufficientQuota"]
        )

    def test_message_text_is_never_parsed_for_codes(self):
        message = "quota\nCode: InsufficientQuota\n(QuotaExceeded) x"

        self.assertEqual(
            codes({"error": {"code": "BadRequest", "message": message}}), ["BadRequest"]
        )

    def test_repeated_codes_keep_the_first_message(self):
        document = {
            "code": "Conflict",
            "details": [{"code": "Conflict", "message": "why"}, {"code": "Conflict"}],
        }

        self.assertEqual(
            transport.error_entries(document),
            (transport.ErrorEntry("Conflict", "why"),),
        )

    def test_nesting_depth_and_count_are_bounded(self):
        node: dict[str, Any] = {"code": "Innermost"}
        for level in range(200):
            node = {"code": f"Level{level}", "details": [node]}

        found = codes({"error": node})

        self.assertLessEqual(len(found), transport.MAX_ERROR_DEPTH)
        self.assertNotIn("Innermost", found)

        many = {"details": [{"code": f"Code{index}"} for index in range(100)]}
        self.assertEqual(len(codes(many)), transport.MAX_ERROR_ENTRIES)

    def test_malformed_errors_give_no_codes(self):
        documents: tuple[Any, ...] = (
            None,
            "text",
            [],
            {"code": 7},
            {"error": {"code": "bad code"}},
        )
        for document in documents:
            with self.subTest(document=document):
                self.assertEqual(codes(document), [])


class DiagnosticsTests(unittest.TestCase):
    def deploy(self, document, *extra):
        """Run a deploy whose ARM submission is refused with ``document``.

        Each run gets its own root, because a failed deployment leaves a
        journal that the next run on the same root would first try to settle.
        """
        directory = self.enterContext(
            tempfile.TemporaryDirectory(dir=Path.cwd(), prefix="tmp-foundry-")
        )
        self.enterContext(
            mock.patch.object(paths, "state_root", return_value=Path(directory))
        )
        foundry_account.credentials_path().parent.mkdir()

        failure = azure_failure(document)
        calls = []
        self.enterContext(mock.patch.object(foundry_deploy, "register_providers"))

        def azure(method, path, api_version, **_):
            calls.append((method, path))
            if method == "HEAD":
                raise MISSING
            if path.endswith("/rg"):
                return None
            raise failure

        output = io.StringIO()
        flags = ["deploy", *ACCOUNT, "--public-ip", "8.8.8.8", *extra]

        with (
            mock.patch.object(transport, "request", side_effect=azure),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            status = foundry_cli.main(flags)

        self.assertIn("/deployments/foundry-", calls[-1][1])
        return status, output.getvalue()

    def assert_redacted(self, output):
        for secret in ("SECRET-KEY", "req-secret-123", "needs 50 units", "wrapper"):
            self.assertNotIn(secret, output)
        self.assertNotIn("https://", output)
        self.assertNotIn("{", output)

    def test_nested_quota_failure_gets_quota_advice_without_raw_output(self):
        status, output = self.deploy(NESTED, "--location", "westeurope")

        self.assertEqual(status, 1)
        self.assertIn("Deployment failed", output)
        self.assertIn("InsufficientQuota (quota exhausted)", output)
        self.assertIn("Management center > Quota for westeurope", output)
        self.assertIn("rerun the same deploy command", output)
        self.assert_redacted(output)

    def test_unavailable_model_or_sku_suggests_another_region_or_model(self):
        for code in ("SkuNotAvailable", "DeploymentModelNotSupported"):
            with self.subTest(code=code):
                document = {"error": {"code": code, "message": "secret"}}

                status, output = self.deploy(document)

                self.assertEqual(status, 1)
                self.assertIn(f"{code} (model or capacity not available here)", output)
                self.assertIn("another region with --location", output)
                self.assertNotIn("secret", output)

    def test_capacity_constraint_failure_suggests_valid_sizing(self):
        document = {
            "error": {
                "code": "InvalidTemplateDeployment",
                "details": [
                    {
                        "code": "InvalidResourceProperties",
                        "message": "The specified Capacity '7' is not valid",
                    }
                ],
            }
        }

        status, output = self.deploy(document, "--capacity", "7", "--model", "gpt-a@1")

        self.assertEqual(status, 1)
        self.assertIn("InvalidResourceProperties (capacity not allowed)", output)
        self.assertIn("--max-quota picks the largest valid capacity", output)
        self.assertNotIn("'7'", output)

    def test_every_distinct_cause_is_reported_once(self):
        document = {
            "error": {
                "code": "DeploymentFailed",
                "details": [
                    {"code": "InsufficientQuota"},
                    {"code": "QuotaExceeded"},
                    {"code": "SkuNotAvailable"},
                ],
            }
        }

        status, output = self.deploy(document)

        self.assertEqual(status, 1)
        self.assertIn("InsufficientQuota (quota exhausted)", output)
        self.assertIn("QuotaExceeded (quota exhausted)", output)
        self.assertIn("SkuNotAvailable (model or capacity", output)
        self.assertEqual(output.count("Management center > Quota"), 1)
        self.assertEqual(output.count("another region with --location"), 1)

    def test_misleading_text_without_a_matching_code_stays_unknown(self):
        cases = (
            {
                "code": "BadRequest",
                "message": "InsufficientQuota quota exceeded, capacity must be a "
                "multiple of 10",
            },
            {
                "code": "InvalidResourceProperties",
                "message": "The quota tag is not valid",
            },
        )

        for error in cases:
            with self.subTest(code=error["code"]):
                status, output = self.deploy({"error": error})

                self.assertEqual(status, 1)
                self.assertIn("Azure could not deploy the template", output)
                self.assertIn(error["message"], output)
                self.assertNotIn("Deployment failed: Azure reported", output)
                self.assertNotIn("Management center", output)

    def test_a_refusal_without_an_error_code_reports_the_status(self):
        status, output = self.deploy("something odd happened")

        self.assertEqual(status, 1)
        self.assertEqual(
            output.strip(), "Error: Azure could not deploy the template: HTTP 400"
        )

    def test_a_code_wins_over_conflicting_text(self):
        document = {
            "error": {
                "code": "InsufficientQuota",
                "message": "capacity must be a multiple of 10; model not "
                "available in this region",
            }
        }

        _status, output = self.deploy(document)

        self.assertIn("InsufficientQuota (quota exhausted)", output)
        self.assertNotIn("capacity not allowed", output)
        self.assertNotIn("another region with --location", output)


class ProviderRegistrationTests(unittest.TestCase):
    REGISTERED = types.MappingProxyType({"registrationState": "Registered"})
    MISSING = types.MappingProxyType({"registrationState": "NotRegistered"})

    def register(self, *replies):
        with (
            mock.patch.object(transport, "request", side_effect=replies) as azure,
            mock.patch.object(foundry_deploy.time, "sleep"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            foundry_deploy.register_providers(SUB)
        return sent(azure)

    def test_only_a_missing_provider_is_registered(self):
        done, missing = dict(self.REGISTERED), dict(self.MISSING)
        network = "Microsoft.Network"

        self.assertEqual(
            self.register(done, missing, None, missing, done),
            [
                ("GET", "Microsoft.CognitiveServices"),
                ("GET", network),
                ("POST", "register"),
                ("GET", network),
                ("GET", network),
            ],
        )

    def test_a_limited_account_may_still_try_to_deploy(self):
        refused = transport.AzureError("no", status=403)

        self.assertEqual(
            [method for method, _ in self.register(refused, refused)], ["GET", "GET"]
        )

    def test_a_registration_that_fails_or_never_ends_is_an_error(self):
        missing = dict(self.MISSING)

        with self.assertRaises(FoundryError):
            self.register(missing, transport.AzureError("no", status=403))

        with (
            mock.patch.object(foundry_deploy, "REGISTRATION_POLLS", 2),
            self.assertRaisesRegex(FoundryError, "still registering"),
        ):
            self.register(missing, None, missing, missing)


class PreflightDiagnosticsTests(unittest.TestCase):
    """--max-quota checks, using the MaxQuotaAzure fake from this module."""

    @override
    def setUp(self):
        self.models = MODELS
        self.azure = MaxQuotaAzure(self.models)

    def preflight(self, azure=None, *, only=None):
        """Check all models, or only the one with the alias ``only``."""
        models = [model for model in self.models if only in (None, model["alias"])]
        with mock.patch.object(transport, "request", side_effect=azure or self.azure):
            return capacity.maximum_capacities(SUB, "francecentral", models)

    def failure(self, azure=None, *, only=None):
        with self.assertRaises(FoundryError) as error:
            self.preflight(azure, only=only)
        return str(error.exception)

    def assert_skipped(self, alias, reason):
        """Only this model is left out, and it alone would be a failure."""
        preflight = self.preflight()

        (skipped,) = preflight.skipped
        self.assertIn(alias, skipped)
        self.assertIn(reason, skipped)
        self.assertEqual(
            preflight.capacities.keys(),
            {model["alias"] for model in self.models} - {alias},
        )
        return self.failure(only=alias)

    def test_exhausted_quota_names_the_models_and_suggests_a_quota_change(self):
        self.azure.meters[1]["currentValue"] = 150

        message = self.assert_skipped("astra", "no unallocated quota")

        self.assertIn("astra", message)
        self.assertIn("no unallocated quota", message)
        self.assertIn("What to do:", message)
        self.assertIn("Management center > Quota for francecentral", message)
        self.assertNotIn("another region", message)

    def test_missing_regional_capacity_suggests_another_region_or_model(self):
        self.azure.regional_capacity(1, 0)

        message = self.assert_skipped("astra", "no Azure-reported regional capacity")

        self.assertIn("version with --model", message)
        self.assertIn("another region with --location", message)
        self.assertNotIn("Management center", message)

    def test_unlisted_model_suggests_another_region_or_model(self):
        self.azure.catalog.pop()

        message = self.assert_skipped("terra", "is not listed for GlobalStandard")

        self.assertIn("another region with --location", message)

    def test_a_retired_version_is_skipped_although_azure_reports_capacity(self):
        self.azure.catalog[0]["model"]["lifecycleStatus"] = "Deprecated"
        self.assert_skipped("luna", "has retired this version")

        self.azure.catalog[0]["model"]["lifecycleStatus"] = "Deprecating"
        self.assertEqual(self.preflight().skipped, [])

    def test_the_meter_of_fine_tuned_copies_is_ignored(self):
        model = self.azure.catalog[0]["model"]
        (sku,) = model["skus"]
        fine_tuned = {**sku, "usageName": f"{sku['usageName']}-finetune"}
        model["skus"] = [fine_tuned, sku]

        self.assertEqual(self.preflight().capacities["luna"], 70)

    def test_conflicting_catalog_entries_stop_the_deployment(self):
        model = self.azure.catalog[0]["model"]
        (sku,) = model["skus"]
        model["skus"] = [sku, {**sku, "usageName": "another"}]

        self.assertIn("conflicting GlobalStandard catalog entries", self.failure())

    def test_models_that_share_a_quota_have_no_largest_capacity(self):
        sku = self.azure.catalog[1]["model"]["skus"][0]
        sku["usageName"] = self.azure.meters[0]["name"]["value"]

        self.assertRegex(self.failure(), r"astra \(.*\): shares its quota with luna")

        # If only one of them can be deployed, it can have all of the quota.
        self.azure.regional_capacity(0, 0)
        self.assertEqual(self.preflight().capacities["astra"], 50)

    def test_a_failure_also_lists_the_models_that_would_be_skipped(self):
        self.azure.meters[1]["currentValue"] = 150
        self.azure.meters.pop(0)

        message = self.failure()

        self.assertIn("luna", message)
        self.assertIn("astra", message)
        self.assertNotIn("terra", message)

    def test_disallowed_sizes_suggest_valid_sizing(self):
        # astra only accepts 25, 50 or 100 units; only 20 are free.
        self.azure.meters[1]["currentValue"] = 130

        message = self.assert_skipped("astra", "no valid capacity fits")

        self.assertIn("--max-quota picks the largest valid capacity", message)

    def test_missing_quota_meter_is_reported_as_missing_data(self):
        self.azure.meters.pop(0)

        message = self.failure()

        self.assertIn("is missing, ambiguous, or blocked", message)
        self.assertIn("has access to the subscription", message)

    def test_azure_failure_with_a_known_code_hides_raw_output(self):
        def azure(method, path, api_version, **options):
            if path.endswith("/modelCapacities"):
                raise azure_failure(NESTED)
            return self.azure(method, path, api_version, **options)

        message = self.failure(azure)

        self.assertIn("Azure reported InsufficientQuota (quota exhausted)", message)
        self.assertIn("Management center > Quota", message)
        self.assertNotIn("SECRET-KEY", message)
        self.assertNotIn("req-secret-123", message)

    def test_azure_failure_without_a_known_code_keeps_the_existing_text(self):
        def azure(method, path, api_version, **options):
            if path.endswith("/modelCapacities"):
                raise azure_failure({"code": "Odd", "message": "plain failure"})
            return self.azure(method, path, api_version, **options)

        message = self.failure(azure)

        self.assertIn("(Odd) plain failure", message)
        self.assertNotIn("What to do", message)


if __name__ == "__main__":
    unittest.main()
