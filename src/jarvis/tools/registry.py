from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from jarvis.core.contracts import ToolSpec, VerificationResult


@dataclass
class RegisteredTool:
    spec: ToolSpec
    handler: Callable[[dict[str, Any]], Any]
    verifier: Callable[[dict[str, Any], Any], VerificationResult] | None = None
    untrusted_output: bool = False


class InMemoryToolRegistry:
    """Typed registry mapping tool names to ToolSpec, handler, and independent verifier."""

    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(
        self,
        spec: ToolSpec,
        handler: Callable[[dict[str, Any]], Any],
        verifier: Callable[[dict[str, Any], Any], VerificationResult] | None = None,
        *,
        untrusted_output: bool = False,
    ) -> None:
        self._tools[spec.name] = RegisteredTool(
            spec=spec,
            handler=handler,
            verifier=verifier,
            untrusted_output=untrusted_output,
        )

    def unregister(self, name: str) -> bool:
        return self._tools.pop(name, None) is not None

    def get(self, name: str) -> RegisteredTool | None:
        return self._tools.get(name)

    def get_spec(self, name: str) -> ToolSpec | None:
        item = self._tools.get(name)
        return item.spec if item else None

    def list_specs(self) -> list[ToolSpec]:
        return [item.spec for item in self._tools.values()]
