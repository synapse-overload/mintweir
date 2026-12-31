"""The models that ``deploy`` creates, and what each of them can do.

This module alone reads both lists: the built-in ``foundry-models.json``, and the
user's own file of the same name in the state directory, which replaces it.
Bicep deploys from the list, the capacity preflight checks it, and clients are
told what its models can do.
"""

from collections import Counter
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from mintweir.shared import paths, system_state
from mintweir.shared.snapshot import MODEL_NAME

# One model as it is written in a list.
Model = dict[str, Any]

REQUIRED_FIELDS = ("alias", "name", "version")

# What Copilot is told about a model. It needs all of these or none.
LIMIT_FIELDS = ("max_prompt_tokens", "max_output_tokens", "reasoning_efforts")


@dataclass(frozen=True)
class ModelList:
    """The models of one file, checked, in the order of the file."""

    path: Path
    models: list[Model]
    is_users: bool


def model_list() -> ModelList:
    """Return the list to deploy: the user's own, or the built-in one without it.

    Raises ValueError, naming the file and the wrong entry, if it cannot be used.
    """
    own = _users_models()
    if own is None:
        return ModelList(paths.MODELS, pinned_models(), is_users=False)
    return ModelList(paths.user_models(), own, is_users=True)


def pinned_models() -> list[Model]:
    """Return the built-in models."""
    return _checked(paths.MODELS, paths.MODELS.read_bytes())


def model_limits(name: str) -> Model | None:
    """Return the entry that says what the model with this Azure name can do.

    A user's list may leave out models or their limits, so the built-in list
    fills in what it does not say.
    """
    wanted = name.casefold()
    for model in [*(_users_models() or []), *pinned_models()]:
        if model["name"].casefold() == wanted and LIMIT_FIELDS[0] in model:
            return model
    return None


def _users_models() -> list[Model] | None:
    """Return the models of the user's own list, or None if there is none."""
    path = paths.user_models()
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    except PermissionError:
        raise ValueError(_unreadable(path)) from None
    return _checked(path, content)


def _unreadable(path: Path) -> str:
    message = f"You may not read the model list {path}. It holds no secrets"
    if system_state.in_use():
        return f"{message}, so make it readable: sudo chmod 644 {path}"
    return f"{message}, so make it readable for your user."


def _checked(path: Path, content: bytes) -> list[Model]:
    """Return the models in a file, or raise ValueError for the first mistake."""
    try:
        # Some Windows editors start a file with a byte order mark.
        models = json.loads(content.decode("utf-8-sig"))
    except ValueError as error:
        raise ValueError(f"{path} is not valid JSON: {error}") from None

    if not isinstance(models, list) or not models:
        raise ValueError(f"{path} must hold a JSON list with at least one model.")

    for number, model in enumerate(models, start=1):
        if problem := _problem(model):
            alias = model.get("alias") if isinstance(model, dict) else None
            label = f"{number} ({alias})" if isinstance(alias, str) else str(number)
            raise ValueError(f"{path}, model {label}: {problem}.")

    # Azure does not distinguish deployment names by case.
    aliases = Counter(model["alias"].casefold() for model in models)
    if repeated := [alias for alias, count in aliases.items() if count > 1]:
        raise ValueError(
            f"{path}: each alias must be unique, but these are repeated: "
            f"{', '.join(repeated)}."
        )
    return models


def _problem(model: Any) -> str | None:
    """Say what is wrong with one entry of a list, or return None."""
    if not isinstance(model, dict):
        return "expected an object in braces"

    for field in REQUIRED_FIELDS:
        if field not in model:
            return f'"{field}" is missing'
        if not isinstance(model[field], str) or not model[field].strip():
            return f'"{field}" must be text in quotes'

    for field in ("alias", "name"):
        if not MODEL_NAME.fullmatch(model[field]):
            return (
                f'"{field}" may only hold letters, digits and . _ : - and must '
                "start with a letter or digit"
            )

    if unknown := [key for key in model if key not in REQUIRED_FIELDS + LIMIT_FIELDS]:
        return f'"{unknown[0]}" is not a known field'

    return _limits_problem(model)


def _limits_problem(model: Model) -> str | None:
    """Say what is wrong with the optional fields of an entry."""
    given = [field for field in LIMIT_FIELDS if field in model]
    if not given:
        return None

    if missing := [field for field in LIMIT_FIELDS if field not in model]:
        return (
            f'"{missing[0]}" is missing; give all of {", ".join(LIMIT_FIELDS)}, or none'
        )

    for field in ("max_prompt_tokens", "max_output_tokens"):
        if type(model[field]) is not int or model[field] <= 0:
            return f'"{field}" must be a whole number above zero'

    efforts = model["reasoning_efforts"]
    if (
        not isinstance(efforts, list)
        or not efforts
        or any(not isinstance(effort, str) or not effort for effort in efforts)
    ):
        return '"reasoning_efforts" must be a list of names, such as ["low", "high"]'
    return None
