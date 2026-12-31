"""The models command, which lists what can be deployed now."""

from collections import Counter
import contextlib
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, override
import unittest
from unittest import mock

from mintweir.cli import foundry as foundry_cli
from mintweir.foundry import azure as transport
from mintweir.foundry import capacity
from mintweir.shared import paths

SUB = "12345678-1234-1234-1234-123456789abc"
VERSION = "2026-01-01"


def row(region, name, free, largest):
    return {
        "Region": region,
        "Name": name,
        "Version": VERSION,
        "FreeQuota": free,
        "MaxCapacity": largest,
    }


class Azure:
    """Azure with two regions, east and west, and one model, gpt-a, in both."""

    def __init__(self):
        self.failing: set[str] = set()
        self.requests: Counter[tuple[str, str]] = Counter()
        self.catalog: dict[str, list[Any]] = {"east": [], "west": []}
        self.usage: dict[str, list[Any]] = {"east": [], "west": []}
        self.capacity: dict[str, list[Any]] = {}

        self.add("east", "gpt-a", quota=100, available=60)
        self.add("west", "gpt-a", quota=30, available=60)

    def add(self, region, name, *, quota, available, used=0, **model):
        meter = f"OpenAI.GlobalStandard.{name}"
        sku = {"name": "GlobalStandard", "usageName": meter, "capacity": {"default": 1}}
        identity = {"format": "OpenAI", "name": name, "version": VERSION}
        details = {"capabilities": {"responses": "true"}, "skus": [sku]} | model

        # Azure lists each model once per kind of account.
        for kind in ("OpenAI", "AIServices"):
            self.catalog[region].append({"kind": kind, "model": identity | details})
        self.usage[region].append(
            {"name": {"value": meter}, "limit": quota, "currentValue": used}
        )
        properties = {
            "model": identity,
            "skuName": "GlobalStandard",
            "availableCapacity": available,
        }
        self.capacity.setdefault(name, []).append(
            {"location": region, "properties": properties}
        )

    def __call__(self, method, path, api_version, *, action, query=None, **_):
        assert method == "GET", "the command only reads"

        *_, region, kind = path.split("/")
        name = query["modelName"] if query else region
        self.requests[kind, name] += 1
        if name in self.failing:
            raise transport.AzureError(f"Azure could not {action}")

        match kind:
            case "models":
                return {"value": self.catalog[region]}
            case "usages":
                return {"value": self.usage[region]}
            case "modelCapacities":
                return {"value": self.capacity[name]}
            case _:
                raise AssertionError(f"Unexpected request: {path}")


class ModelsTests(unittest.TestCase):
    @override
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(
            mock.patch.object(paths, "state_root", return_value=directory)
        )
        self.azure = Azure()

    def run_command(self, *flags):
        output, errors = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(transport, "request", side_effect=self.azure),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            status = foundry_cli.main(["models", "--subscription", SUB, *flags])
        return status, output.getvalue(), errors.getvalue()

    def rows(self, *regions):
        """Return the listed rows and the warnings."""
        flags = [flag for region in regions for flag in ("--region", region)]
        status, output, errors = self.run_command(*flags, "--json")
        self.assertEqual(status, 0, errors)
        return json.loads(output), errors

    def test_several_regions_need_one_capacity_request_for_each_model(self):
        rows, errors = self.rows("West", "east", "EAST")

        # Quota limits one region, and capacity the other.
        self.assertEqual(
            rows, [row("east", "gpt-a", 100, 60), row("west", "gpt-a", 30, 30)]
        )
        self.assertEqual(errors, "")
        self.assertEqual(self.azure.requests["modelCapacities", "gpt-a"], 1)
        self.assertEqual(self.azure.requests["models", "east"], 1)

    def test_all_regions_are_the_default(self):
        with mock.patch(
            "mintweir.foundry.quotas.discover_regions", return_value=["east", "west"]
        ):
            rows, _ = self.rows()

        self.assertEqual([found["Region"] for found in rows], ["east", "west"])

    def test_a_region_that_fails_is_a_warning_unless_none_is_left(self):
        self.azure.failing.add("west")

        rows, errors = self.rows("east", "west")

        self.assertEqual([found["Region"] for found in rows], ["east"])
        self.assertIn("could not read the models in west", errors)

        status, output, errors = self.run_command("--region", "west", "--json")

        self.assertEqual((status, output), (1, ""))
        self.assertIn("in any requested region", errors)

    def test_a_model_that_cannot_be_deployed_now_is_left_out(self):
        self.azure.add("east", "gpt-used-up", quota=50, used=50, available=60)
        self.azure.add("east", "gpt-full", quota=50, available=0)
        self.azure.add(
            "east", "gpt-old", quota=50, available=60, lifecycleStatus="Deprecated"
        )
        self.azure.add("east", "gpt-regional", quota=50, available=60, skus=[])
        self.azure.add(
            "east", "gpt-audio", quota=50, available=60, capabilities={"audio": "true"}
        )

        rows, errors = self.rows("east")

        self.assertEqual([found["Name"] for found in rows], ["gpt-a"])
        self.assertEqual(errors, "")

        # Without free quota, there is no reason to ask for the capacity.
        self.assertEqual(self.azure.requests["modelCapacities", "gpt-used-up"], 0)

    def test_unclear_data_for_a_model_is_a_warning(self):
        self.azure.add("east", "gpt-b", quota=50, available=60)
        self.azure.usage["east"].pop()
        self.azure.add("east", "gpt-c", quota=50, available=-1)
        self.azure.add("east", "gpt-d", quota=50, available=60)
        self.azure.failing.add("gpt-d")

        rows, errors = self.rows("east")

        self.assertEqual([found["Name"] for found in rows], ["gpt-a"])
        for name in ("gpt-b", "gpt-c", "gpt-d"):
            self.assertIn(f"skipping {name} {VERSION}", errors)

    def test_no_answer_about_capacity_is_an_error_rather_than_an_empty_list(self):
        self.azure.failing.add("gpt-a")

        status, output, errors = self.run_command("--region", "east", "--json")

        self.assertEqual((status, output), (1, ""))
        self.assertIn("Could not read the capacity of any model", errors)

    def test_the_table_names_its_columns_and_an_empty_one_says_so(self):
        _, output, _ = self.run_command("--region", "east")

        self.assertEqual(
            [line.split() for line in output.splitlines()],
            [
                ["Region", "Name", "Version", "FreeQuota", "MaxCapacity"],
                ["east", "gpt-a", VERSION, "100", "60"],
            ],
        )

        self.azure.usage["east"][0]["currentValue"] = 100
        status, output, _ = self.run_command("--region", "east")

        self.assertEqual(status, 0)
        self.assertIn("No model can be deployed", output)

    def test_every_listed_model_gets_the_same_capacity_from_max_quota(self):
        self.azure.add("east", "gpt-b", quota=50, available=60)
        rows, _ = self.rows("east")

        models = [
            {"alias": found["Name"], "name": found["Name"], "version": found["Version"]}
            for found in rows
        ]
        with mock.patch.object(transport, "request", side_effect=self.azure):
            preflight = capacity.maximum_capacities(SUB, "east", models)

        self.assertEqual(
            preflight.capacities,
            {found["Name"]: found["MaxCapacity"] for found in rows},
        )


if __name__ == "__main__":
    unittest.main()
