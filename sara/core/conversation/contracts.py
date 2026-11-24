"""Small serializable contracts shared by the CACI context and dispatcher."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
import logging
import time
from typing import Any, Mapping, Optional, Tuple

_caci_diag_logger = logging.getLogger("sara.caci.diagnostics")


class ExecutionStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNVERIFIED = "unverified"


class ResolutionCategory(str, Enum):
    NEW_INTENT = "new_intent"
    CONTINUATION = "continuation_refinement"
    INCREMENTAL_ADJUSTMENT = "incremental_adjustment"
    REPETITION = "repetition"
    CORRECTION = "correction_replacement"
    ENTITY_REFERENCE = "entity_reference"
    PARAMETER_MODIFICATION = "parameter_modification"
    ADDITION = "action_addition_chaining"
    CONFIRMATION_CANCELLATION = "confirmation_cancellation"
    AMBIGUOUS = "ambiguous_unresolved"


def _safe_scalar_map(values: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """Keep only small scalar metadata; never accept raw transcript/object data."""
    if not isinstance(values, Mapping):
        return {}
    safe: dict[str, Any] = {}
    for key, value in list(values.items())[:16]:
        if not isinstance(key, str) or any(
            marker in key.lower() for marker in ("secret", "token", "password", "credential", "api_key")
        ):
            continue
        if isinstance(value, bool) or value is None:
            safe[key[:48]] = value
        elif isinstance(value, (int, float)):
            safe[key[:48]] = value
        elif isinstance(value, str):
            text = value.strip()[:160]
            if text and not any(marker in text.lower() for marker in ("bearer ", "api_key=", "password=")):
                safe[key[:48]] = text
    return safe


@dataclass(frozen=True)
class EntityReference:
    """Ephemeral, stable-identity reference to a mentioned or observed entity."""

    reference_id: str
    kind: str
    label: str
    session_id: str
    source: str
    created_at: float
    expires_at: float
    observed_successfully: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ActionContract:
    """Canonical action metadata; it describes a proposal, never grants authority."""

    session_id: str
    turn_id: str
    intent: str
    domain: str
    operation: str
    target_reference: Optional[str] = None
    validated_parameters: Mapping[str, Any] = field(default_factory=dict)
    status: ExecutionStatus = ExecutionStatus.PENDING
    created_at: float = 0.0
    modification_capabilities: Tuple[str, ...] = ()
    target: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        data["validated_parameters"] = _safe_scalar_map(self.validated_parameters)
        data["modification_capabilities"] = list(self.modification_capabilities)
        return data


@dataclass(frozen=True)
class ExecutionOutcome:
    """Result produced at an execution boundary, distinct from the spoken reply."""

    status: ExecutionStatus
    actual_result: Mapping[str, Any] = field(default_factory=dict)
    result_summary: Optional[str] = None
    observed_state: Mapping[str, Any] = field(default_factory=dict)
    previous_values: Mapping[str, Any] = field(default_factory=dict)
    resulting_values: Mapping[str, Any] = field(default_factory=dict)
    error_class: Optional[str] = None
    establishes_context: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        for name in ("actual_result", "observed_state", "previous_values", "resulting_values"):
            data[name] = _safe_scalar_map(getattr(self, name))
        if data["result_summary"]:
            data["result_summary"] = str(data["result_summary"])[:160]
        if data["error_class"]:
            data["error_class"] = str(data["error_class"])[:64]
        return data


@dataclass(frozen=True)
class ActionRecord:
    record_id: str
    action: ActionContract
    outcome: ExecutionOutcome
    completed_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "action": self.action.to_dict(),
            "outcome": self.outcome.to_dict(),
            "completed_at": self.completed_at,
        }


@dataclass(frozen=True)
class ResolutionResult:
    category: ResolutionCategory
    canonical_intent_candidate: Optional[str] = None
    target_reference: Optional[str] = None
    proposed_operation: Optional[str] = None
    extracted_parameters: Mapping[str, Any] = field(default_factory=dict)
    context_references_used: Tuple[str, ...] = ()
    certainty: str = "low"
    clarification_required: bool = False
    clarification_prompt: Optional[str] = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["category"] = self.category.value
        data["extracted_parameters"] = _safe_scalar_map(self.extracted_parameters)
        data["context_references_used"] = list(self.context_references_used)
        return data


@dataclass(frozen=True)
class CACIDiagnosticEvent:
    event: str
    category: Optional[str] = None
    intent: Optional[str] = None
    domain: Optional[str] = None
    status: Optional[str] = None
    clarification_reason: Optional[str] = None
    latency_ms: Optional[float] = None
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            k: v for k, v in asdict(self).items() if v is not None
        }


def emit_caci_diagnostic(
    event: str,
    *,
    category: Optional[str] = None,
    intent: Optional[str] = None,
    domain: Optional[str] = None,
    status: Optional[str] = None,
    clarification_reason: Optional[str] = None,
    latency_ms: Optional[float] = None,
) -> CACIDiagnosticEvent:
    """Emits a structured, privacy-safe diagnostic event for CACI operations."""
    evt = CACIDiagnosticEvent(
        event=event,
        category=str(category) if category else None,
        intent=str(intent) if intent else None,
        domain=str(domain) if domain else None,
        status=str(status) if status else None,
        clarification_reason=str(clarification_reason)[:120] if clarification_reason else None,
        latency_ms=round(float(latency_ms), 3) if latency_ms is not None else None,
    )
    _caci_diag_logger.debug("caci_diagnostic: %s", evt.to_dict())
    return evt

