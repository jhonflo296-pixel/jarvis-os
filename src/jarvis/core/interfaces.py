from __future__ import annotations

from typing import Any, Callable, Protocol, runtime_checkable

from jarvis.core.contracts import (
    ApprovalGrant,
    AuditEvent,
    MemoryRecord,
    PermissionDecision,
    Plan,
    TaskState,
    ToolRequest,
    ToolResult,
    ToolSpec,
    VerificationResult,
)


@runtime_checkable
class LLMProvider(Protocol):
    name: str
    kind: str  # local | hybrid | hybrid_cli | cloud

    def is_available(self) -> bool: ...
    def generate(
        self,
        prompt: str,
        *,
        system: str = "",
        json_schema: dict[str, Any] | None = None,
        timeout_s: float = 12.0,
    ) -> dict[str, Any]: ...


@runtime_checkable
class SpeechRecognizer(Protocol):
    name: str

    def is_available(self) -> bool: ...
    def transcribe_pcm16(self, pcm_bytes: bytes, sample_rate: int = 16000, language: str = "es") -> str: ...


@runtime_checkable
class SpeechSynthesizer(Protocol):
    name: str

    def is_available(self) -> bool: ...
    def synthesize(self, text: str, language: str = "es") -> bytes: ...


@runtime_checkable
class VisionProvider(Protocol):
    name: str

    def is_available(self) -> bool: ...
    def analyze_image(self, image_bytes: bytes, prompt: str) -> dict[str, Any]: ...


@runtime_checkable
class MemoryStore(Protocol):
    def put_memory(self, record: MemoryRecord) -> None: ...
    def query_memory(
        self, query: str, *, layer: str | None = None, limit: int = 10
    ) -> list[MemoryRecord]: ...
    def delete_memory(self, record_id: str) -> bool: ...


@runtime_checkable
class ToolRegistry(Protocol):
    def register(
        self,
        spec: ToolSpec,
        handler: Callable[[dict[str, Any]], Any],
        verifier: Callable[[dict[str, Any], Any], VerificationResult] | None = None,
    ) -> None: ...
    def get_spec(self, name: str) -> ToolSpec | None: ...
    def list_specs(self) -> list[ToolSpec]: ...


@runtime_checkable
class PolicyEngine(Protocol):
    def evaluate(
        self,
        spec: ToolSpec,
        request: ToolRequest,
        grant: ApprovalGrant | None = None,
    ) -> PermissionDecision: ...


@runtime_checkable
class Executor(Protocol):
    def execute_step(
        self,
        spec: ToolSpec,
        request: ToolRequest,
        grant: ApprovalGrant | None = None,
    ) -> ToolResult: ...


@runtime_checkable
class EventBus(Protocol):
    def publish(self, topic: str, payload: dict[str, Any]) -> bool: ...
    def subscribe(self, topic: str, callback: Callable[[str, dict[str, Any]], None]) -> str: ...


@runtime_checkable
class Scheduler(Protocol):
    def start(self) -> None: ...
    def stop(self) -> None: ...


@runtime_checkable
class SecretStore(Protocol):
    def set_secret(self, name: str, value: str) -> None: ...
    def get_secret(self, name: str) -> str | None: ...
    def delete_secret(self, name: str) -> bool: ...
    def list_secret_names(self) -> list[str]: ...


@runtime_checkable
class TaskRepository(Protocol):
    def save_task(self, state: TaskState) -> None: ...
    def get_task(self, task_id: str) -> TaskState | None: ...
    def append_audit(self, event: AuditEvent) -> None: ...


@runtime_checkable
class Planner(Protocol):
    def build_plan(self, task_id: str, goal: str, context: dict[str, Any]) -> Plan: ...
