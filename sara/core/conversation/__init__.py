"""Session-scoped context and conservative follow-up resolution."""

from .context import ContextManager, execute_tracked, get_context_manager
from .contracts import (
    ActionContract,
    ActionRecord,
    CACIDiagnosticEvent,
    EntityReference,
    ExecutionOutcome,
    ExecutionStatus,
    ResolutionCategory,
    ResolutionResult,
    emit_caci_diagnostic,
)
from .resolver import resolve_followup
from .universal import (
    UNIVERSAL_CAPABILITIES,
    UniversalCapability,
    UniversalProposal,
    execute_universal,
    resolve_universal_command,
)

__all__ = [
    "ActionContract", "ActionRecord", "CACIDiagnosticEvent", "ContextManager", "EntityReference",
    "ExecutionOutcome", "ExecutionStatus", "ResolutionCategory",
    "ResolutionResult", "UNIVERSAL_CAPABILITIES", "UniversalCapability",
    "UniversalProposal", "emit_caci_diagnostic", "execute_tracked", "execute_universal",
    "get_context_manager", "resolve_followup", "resolve_universal_command",
]
