"""Coordinate-free semantic DOM workflow planning and execution (v129).

Provides lightweight DOM/accessibility element references, deterministic
semantic target resolution (exact > normalized > substring), a bounded-retry
workflow executor with an injectable driver callback, and brief Spanish
fallback diagnostics.

All helpers are pure, typed, and decoupled from protected security/prompt paths.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "DomAction",
    "DomElementRef",
    "SemanticSelector",
    "DomStep",
    "DomStepResult",
    "DomWorkflowResult",
    "DomWorkflowPlan",
    "resolve_dom_target",
    "format_dom_fallback_hint",
]

DomAction = Literal["click", "fill", "select", "press", "assert_text", "wait_for"]

_VALID_ACTIONS: frozenset[str] = frozenset(
    {"click", "fill", "select", "press", "assert_text", "wait_for"}
)

_WHITESPACE_RE = re.compile(r"\s+")

_FIELD_WEIGHTS: tuple[tuple[str, int], ...] = (
    ("test_id", 100),
    ("aria_label", 70),
    ("label", 65),
    ("name", 60),
    ("placeholder", 50),
    ("text", 40),
    ("role", 30),
    ("tag", 20),
)

_IDENTITY_FIELDS: frozenset[str] = frozenset(
    {"test_id", "aria_label", "label", "name", "placeholder", "text"}
)

_MAX_ALLOWED_RETRIES = 10


def _normalize(value: str) -> str:
    """Fold case, strip accents/diacritics, and collapse whitespace."""
    decomposed = unicodedata.normalize("NFKD", value)
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _WHITESPACE_RE.sub(" ", without_marks).strip().casefold()


def _match_tier(actual: str, expected: str) -> int:
    """Return 3 (exact), 2 (normalized), 1 (substring), or 0 (no match)."""
    if not actual or not expected:
        return 0
    if actual.strip() == expected.strip():
        return 3
    norm_actual = _normalize(actual)
    norm_expected = _normalize(expected)
    if not norm_actual or not norm_expected:
        return 0
    if norm_actual == norm_expected:
        return 2
    if norm_expected in norm_actual:
        return 1
    return 0


@dataclass(frozen=True)
class DomElementRef:
    """Lightweight representation of a DOM or accessibility node without coordinates."""

    element_id: str
    role: str = ""
    name: str = ""
    label: str = ""
    placeholder: str = ""
    text: str = ""
    aria_label: str = ""
    test_id: str = ""
    tag: str = ""
    enabled: bool = True
    visible: bool = True

    def searchable_text(self) -> str:
        """Combined semantic text used by assert_text checks."""
        parts = (self.text, self.label, self.aria_label, self.name, self.placeholder)
        return " ".join(part.strip() for part in parts if part and part.strip())


@dataclass(frozen=True)
class SemanticSelector:
    """Coordinate-free semantic selector for DOM elements."""

    role: str | None = None
    name: str | None = None
    label: str | None = None
    placeholder: str | None = None
    text: str | None = None
    aria_label: str | None = None
    test_id: str | None = None
    tag: str | None = None

    def criteria(self) -> tuple[tuple[str, str], ...]:
        """Return ordered (field_name, value) pairs for all non-empty criteria."""
        items: list[tuple[str, str]] = []
        for field_name, _weight in _FIELD_WEIGHTS:
            raw = getattr(self, field_name)
            if isinstance(raw, str) and raw.strip():
                items.append((field_name, raw.strip()))
        return tuple(items)


def _score_candidate(
    element: DomElementRef,
    criteria: tuple[tuple[str, str], ...],
    requires_identity_match: bool,
) -> tuple[int, int, int, int] | None:
    """Return a comparison key (score, exact_count, matched_count, -len_delta) or None."""
    weight_map = dict(_FIELD_WEIGHTS)
    score = 0
    exact_count = 0
    matched_count = 0
    identity_matched = False
    len_delta = 0

    for field_name, expected in criteria:
        actual = getattr(element, field_name)
        tier = _match_tier(actual, expected)
        if tier == 0:
            continue
        weight = weight_map[field_name]
        score += weight * tier
        matched_count += 1
        if tier == 3:
            exact_count += 1
        if field_name in _IDENTITY_FIELDS:
            identity_matched = True
        norm_actual = _normalize(actual)
        norm_expected = _normalize(expected)
        len_delta += abs(len(norm_actual) - len(norm_expected))

    if matched_count == 0:
        return None
    if requires_identity_match and not identity_matched:
        return None

    return (score, exact_count, matched_count, -len_delta)


def resolve_dom_target(
    elements: Sequence[DomElementRef],
    selector: SemanticSelector,
) -> DomElementRef | None:
    """Select the best visible, enabled DOM element matching *selector*.

    Scoring is deterministic (exact > normalized > substring) weighted by
    semantic attribute strength. Ties are broken by exact match count, total
    matched fields, tighter length delta, and finally ``element_id`` ascending.
    Returns ``None`` when no reliable match exists.
    """
    criteria = selector.criteria()
    if not criteria:
        return None

    requires_identity_match = any(field_name in _IDENTITY_FIELDS for field_name, _ in criteria)

    best_element: DomElementRef | None = None
    best_rank: tuple[int, int, int, int] | None = None

    for element in elements:
        if not element.visible or not element.enabled:
            continue
        rank = _score_candidate(element, criteria, requires_identity_match)
        if rank is None:
            continue
        if best_rank is None or rank > best_rank or (
            rank == best_rank and best_element is not None and element.element_id < best_element.element_id
        ):
            best_rank = rank
            best_element = element

    return best_element


def format_dom_fallback_hint(selector: SemanticSelector) -> str:
    """Build a brief Spanish diagnostic message when a target is not found."""
    criteria = selector.criteria()
    if not criteria:
        return (
            "No se encontró el elemento porque el selector semántico está vacío. "
            "Indica al menos un atributo (test_id, aria_label, label, name, placeholder, text, role o tag)."
        )
    parts = ", ".join(f"{field}={value!r}" for field, value in criteria)
    return (
        f"No se encontró un elemento visible y habilitado para ({parts}). "
        "Verifica que el nodo esté renderizado, habilitado o usa un atributo semántico alternativo "
        "(test_id, aria_label, label o role)."
    )


@dataclass(frozen=True)
class DomStep:
    """Single step in a coordinate-free DOM workflow."""

    step_id: str
    action: DomAction
    selector: SemanticSelector
    value: str | None = None
    max_retries: int | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not self.step_id or not self.step_id.strip():
            raise ValueError("DomStep.step_id must not be empty")
        if self.action not in _VALID_ACTIONS:
            raise ValueError(f"Unsupported DomAction: {self.action!r}")
        if self.max_retries is not None and (self.max_retries < 0 or self.max_retries > _MAX_ALLOWED_RETRIES):
            raise ValueError(
                f"DomStep.max_retries must be between 0 and {_MAX_ALLOWED_RETRIES}, got {self.max_retries}"
            )


@dataclass(frozen=True)
class DomStepResult:
    """Structured outcome of executing a single DOM workflow step."""

    step_id: str
    action: DomAction
    ok: bool
    attempts: int
    target_element_id: str | None = None
    error: str | None = None
    fallback_hint: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class DomWorkflowResult:
    """Structured summary of executing a complete DomWorkflowPlan."""

    ok: bool
    workflow_name: str
    steps: tuple[DomStepResult, ...]
    failed_step_id: str | None = None
    total_attempts: int = 0


DomDriverCallback = Callable[[DomStep, DomElementRef], bool | None]
DomSnapshotProvider = Callable[[], Sequence[DomElementRef]]


class DomWorkflowPlan:
    """Generic planner and executor for multi-step semantic DOM workflows."""

    def __init__(
        self,
        name: str,
        steps: Sequence[DomStep] = (),
        *,
        default_max_retries: int = 1,
    ) -> None:
        if not name or not name.strip():
            raise ValueError("DomWorkflowPlan.name must not be empty")
        if default_max_retries < 0 or default_max_retries > _MAX_ALLOWED_RETRIES:
            raise ValueError(
                f"default_max_retries must be between 0 and {_MAX_ALLOWED_RETRIES}, got {default_max_retries}"
            )
        self.name = name.strip()
        self.default_max_retries = default_max_retries
        self._steps: list[DomStep] = list(steps)

    @property
    def steps(self) -> tuple[DomStep, ...]:
        return tuple(self._steps)

    def add_step(self, step: DomStep) -> DomWorkflowPlan:
        """Append a step to the workflow plan and return self for chaining."""
        self._steps.append(step)
        return self

    def execute(
        self,
        elements: Sequence[DomElementRef] | DomSnapshotProvider,
        driver: DomDriverCallback | None = None,
        *,
        stop_on_failure: bool = True,
    ) -> DomWorkflowResult:
        """Execute planned steps using semantic resolution and bounded retries.

        *elements* may be a fixed sequence or a zero-argument callable returning
        the latest DOM snapshot on each attempt.
        *driver* receives ``(step, target_element)`` and signals failure either by
        returning ``False`` or raising an exception.
        """
        results: list[DomStepResult] = []
        failed_step_id: str | None = None
        total_attempts = 0
        snapshot_fn: DomSnapshotProvider = elements if callable(elements) else (lambda: elements)

        for step in self._steps:
            retries = self.default_max_retries if step.max_retries is None else step.max_retries
            max_attempts = retries + 1
            step_result = self._execute_step(step, snapshot_fn, driver, max_attempts)
            results.append(step_result)
            total_attempts += step_result.attempts
            if not step_result.ok:
                failed_step_id = failed_step_id or step.step_id
                if stop_on_failure:
                    break

        overall_ok = failed_step_id is None
        return DomWorkflowResult(
            ok=overall_ok,
            workflow_name=self.name,
            steps=tuple(results),
            failed_step_id=failed_step_id,
            total_attempts=total_attempts,
        )

    def _execute_step(
        self,
        step: DomStep,
        snapshot_fn: DomSnapshotProvider,
        driver: DomDriverCallback | None,
        max_attempts: int,
    ) -> DomStepResult:
        last_error: str | None = None
        last_target_id: str | None = None
        last_hint: str | None = None

        for attempt in range(1, max_attempts + 1):
            try:
                snapshot = snapshot_fn()
            except Exception as exc:
                last_error = f"Snapshot error: {exc}"
                last_target_id = None
                last_hint = format_dom_fallback_hint(step.selector)
                continue

            target = resolve_dom_target(snapshot, step.selector)
            if target is None:
                last_error = "Target element not found"
                last_target_id = None
                last_hint = format_dom_fallback_hint(step.selector)
                continue

            last_target_id = target.element_id
            last_hint = None

            if step.action == "assert_text":
                expected = (step.value or "").strip()
                if expected and _normalize(expected) not in _normalize(target.searchable_text()):
                    last_error = f"Expected text {expected!r} not found in element {target.element_id!r}"
                    continue

            if step.action in {"click", "fill", "select", "press"} and driver is None:
                last_error = f"No driver callback configured for action {step.action!r}"
                continue

            if driver is not None:
                try:
                    outcome = driver(step, target)
                except Exception as exc:
                    last_error = f"Driver error: {exc}"
                    continue
                if outcome is False:
                    last_error = f"Driver reported failure for action {step.action!r}"
                    continue

            return DomStepResult(
                step_id=step.step_id,
                action=step.action,
                ok=True,
                attempts=attempt,
                target_element_id=target.element_id,
                detail=step.description or f"{step.action} -> {target.element_id}",
            )

        return DomStepResult(
            step_id=step.step_id,
            action=step.action,
            ok=False,
            attempts=max_attempts,
            target_element_id=last_target_id,
            error=last_error,
            fallback_hint=last_hint,
        )
