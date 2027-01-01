"""What a model can do, as Azure reported it.

``sync-deployments`` detects it and keeps it in the snapshot; ``configure`` tells
the clients. What could not be detected stays None and is left out: a client's own
default is better than a guess.
"""

from dataclasses import dataclass, fields
import re
from typing import Any, Self

EFFORT = re.compile(r"[a-z][a-z0-9_-]*")


@dataclass(frozen=True)
class Capabilities:
    """The limits and abilities of one model; None means unknown."""

    max_prompt_tokens: int | None = None
    max_output_tokens: int | None = None
    vision: bool | None = None
    tool_calls: bool | None = None
    reasoning: bool | None = None
    # Empty for a model that does not accept an effort level.
    reasoning_efforts: tuple[str, ...] | None = None

    def document(self) -> dict[str, Any]:
        """Return the known values, as the snapshot stores them."""
        values = {field.name: getattr(self, field.name) for field in fields(self)}
        if self.reasoning_efforts is not None:
            values["reasoning_efforts"] = list(self.reasoning_efforts)
        return {name: value for name, value in values.items() if value is not None}

    @classmethod
    def read(cls, document: Any) -> Self:
        """Read what ``document`` returned; raise ValueError if it is malformed."""
        names = {field.name for field in fields(cls)}
        if not isinstance(document, dict) or not names.issuperset(document):
            raise ValueError("Invalid model capabilities.")

        values = dict(document)
        for name, value in document.items():
            match name:
                case "max_prompt_tokens" | "max_output_tokens":
                    valid = type(value) is int and value > 0
                case "reasoning_efforts":
                    valid = isinstance(value, list) and all(
                        isinstance(effort, str) and EFFORT.fullmatch(effort)
                        for effort in value
                    )
                    values[name] = tuple(value) if valid else None
                case _:
                    valid = type(value) is bool
            if not valid:
                raise ValueError(f"Invalid model capability: {name}.")
        return cls(**values)


@dataclass(frozen=True)
class ServedModel:
    """The Azure model behind a route of the proxy."""

    name: str
    capabilities: Capabilities = Capabilities()
