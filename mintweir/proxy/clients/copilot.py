"""Copilot CLI's providers.json: this proxy's entries next to everyone else's."""

from collections.abc import Set
import json
import os
from pathlib import Path
import re
import shlex
from typing import Any

from mintweir.proxy.address import HOST
from mintweir.shared.models import model_limits
from mintweir.shared.private_files import atomic_write

PROVIDER = "litellm"


# What a Copilot model entry says the model can do. Entries written before a
# profile was known lack these fields; see ``_add_entries``.
CAPABILITY_FIELDS = ("maxPromptTokens", "maxOutputTokens", "capabilities")


def providers_path() -> Path:
    """Return Copilot's providers.json, honouring its environment overrides."""
    override = os.getenv("COPILOT_PROVIDERS_CONFIG")
    home = os.getenv("COPILOT_HOME") or Path.home() / ".copilot"
    return Path(override or Path(home) / "providers.json").expanduser()


def _capability_fields(model: str) -> dict[str, Any]:
    """What Copilot should know about a model of the user's or the built-in list.

    Any other model is left to Copilot's own defaults rather than guessed.
    """
    limits = model_limits(model)
    if limits is None:
        return {}

    supports = {
        "vision": True,
        "toolCalls": True,
        "thinking": True,
        "reasoning_effort": limits["reasoning_efforts"],
    }
    values = (
        limits["max_prompt_tokens"],
        limits["max_output_tokens"],
        {"supports": supports},
    )
    return dict(zip(CAPABILITY_FIELDS, values, strict=True))


def key_command(key: list[str]) -> str:
    """Return how Copilot runs the command that prints the key."""
    return " ".join(key) if os.name == "nt" else shlex.join(key)


def provider_entries(
    url: str, key: list[str], models_by_alias: dict[str, str]
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Build the provider and model entries Copilot needs for this proxy."""
    provider = {
        "name": PROVIDER,
        "type": "openai",
        "baseUrl": url,
        "wireApi": "responses",
        "apiKeyCommand": key_command(key),
    }

    models = []
    for alias, model in models_by_alias.items():
        entry: dict[str, Any] = {
            "id": alias,
            "provider": PROVIDER,
            "wireModel": alias,
            "modelId": model,
            "name": f"{model} (Foundry: {alias})",
            **_capability_fields(model),
        }
        models.append(entry)

    return provider, models


def merge_providers(
    path: Path,
    provider: dict[str, str],
    models: list[dict[str, Any]],
    known_commands: Set[str] = frozenset(),
) -> None:
    """Add this proxy's entries to providers.json, keeping every existing setting.

    ``known_commands`` read the keys of our other proxies on this machine.
    """
    original = path.read_bytes() if path.exists() else None
    document = json.loads(original) if original is not None else {}
    if not isinstance(document, dict):
        raise ValueError("Expected an object in providers.json; file left unchanged.")

    added_providers = _add_entries(
        document,
        "providers",
        [provider],
        identity=("name",),
        path=path,
        known_commands=known_commands,
    )
    added_models = _add_entries(
        document, "models", models, identity=("provider", "id"), path=path
    )

    changed = added_providers or added_models
    if changed:
        if original != (path.read_bytes() if path.exists() else None):
            raise ValueError("Providers file changed during configuration; retry.")

        text = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        atomic_write(path, text, replace=original is not None)

    print(f"{'Configured' if changed else 'Already configured'}: {path}")


def _add_entries(
    document: dict[str, Any],
    field: str,
    additions: list[Any],
    *,
    identity: tuple[str, ...],
    path: Path,
    known_commands: Set[str] = frozenset(),
) -> bool:
    """Append the missing entries to ``document[field]``.

    Returns whether anything was added. An entry with the same identity but
    different settings is a conflict, and nothing should be written. What a
    model can do is no conflict: an entry that does not say gets the known
    values, and one that does keeps its own. Nor is another port of this
    machine, or the key of our other proxy here, in an entry that is otherwise ours:
    it follows the proxy, because whatever listens on the old port would receive the
    key and the prompts.
    """
    entries = document.setdefault(field, [])
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise ValueError(f"Expected a list of objects in {field}; file left unchanged.")

    changed = False
    for addition in additions:
        matches = [
            entry
            for entry in entries
            if all(entry.get(key) == addition[key] for key in identity)
        ]
        if not matches:
            entries.append(addition)
            changed = True
            continue

        if len(matches) == 1 and _is_our_other_proxy(
            matches[0], addition, known_commands
        ):
            matches[0].update(
                {key: addition[key] for key in ("baseUrl", "apiKeyCommand")}
            )
            changed = True

        expected = addition
        # Accept the display name that earlier versions of this command wrote.
        if field == "models":
            old_name = f"{addition['modelId']} (Foundry)"
            if matches[0].get("name") == old_name:
                expected = dict(addition, name=old_name)

        differs = any(
            matches[0].get(key) != value
            for key, value in expected.items()
            if key not in CAPABILITY_FIELDS
        )
        if len(matches) != 1 or differs:
            raise ValueError(
                f"Conflicting {field} entry for {addition['name']} in {path}. "
                "Resolve it or choose --providers-file; nothing was written."
            )

        for key in CAPABILITY_FIELDS:
            if key in addition and key not in matches[0]:
                matches[0][key] = addition[key]
                changed = True

    return changed


def _is_our_other_proxy(
    entry: dict[str, Any], provider: dict[str, Any], known_commands: Set[str]
) -> bool:
    """Whether an entry is ours, on another port or with the key of another proxy."""
    moved = {key: entry.get(key) for key in ("baseUrl", "apiKeyCommand")}
    if any(not isinstance(value, str) for value in moved.values()):
        return False
    if all(provider.get(key) == value for key, value in moved.items()):
        return False
    if not re.fullmatch(
        re.escape(f"http://{HOST}:") + r"\d+/v1", str(moved["baseUrl"])
    ):
        return False
    if moved["apiKeyCommand"] not in {provider["apiKeyCommand"], *known_commands}:
        return False
    return {**entry, **provider, **moved} == entry
