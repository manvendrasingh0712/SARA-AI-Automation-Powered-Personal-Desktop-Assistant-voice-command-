"""Bounded, in-memory session context for CACI; no persistence or authorization."""
from __future__ import annotations

import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import replace
from typing import Callable, Iterable, Optional

from .contracts import ActionContract, ActionRecord, EntityReference, ExecutionOutcome, ExecutionStatus

ACTION_LIMIT = 12
RUNNING_LIMIT = 16
REFERENCE_LIMIT = 32
REFERENCE_SET_LIMIT = 16
ACTION_TTL_SECONDS = 15 * 60
REFERENCE_TTL_SECONDS = 120
SESSION_IDLE_TTL_SECONDS = 30 * 60
_SECRET_VALUE = re.compile(r"(?i)(?:bearer\s+\S+|(?:api[_-]?key|password|secret|token)\s*[:=]\s*\S+)")


class ContextManager:
    """One manager instance belongs to one shared voice/GUI conversation state."""

    def __init__(self, session_id: Optional[str] = None, *, clock: Callable[[], float] = time.time):
        self._lock = threading.RLock()
        self._clock = clock
        self._local = threading.local()
        self._session_id = session_id or uuid.uuid4().hex
        self._last_activity = clock()
        self._actions: OrderedDict[str, ActionRecord] = OrderedDict()
        self._running: dict[str, ActionContract] = {}
        self._latest_attempt: Optional[tuple[ActionContract, ExecutionOutcome, float]] = None
        self._references: OrderedDict[str, EntityReference] = OrderedDict()
        self._reference_sets: dict[str, tuple[float, tuple[str, ...]]] = {}
        self._latest_reference_set_id: Optional[str] = None

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def latest_reference_set_id(self) -> Optional[str]:
        with self._lock:
            return self._latest_reference_set_id

    def _expire_locked(self, now: float) -> None:
        if now - self._last_activity > SESSION_IDLE_TTL_SECONDS:
            self._actions.clear()
            self._running.clear()
            self._latest_attempt = None
            self._references.clear()
            self._reference_sets.clear()
            self._latest_reference_set_id = None
        for key, record in list(self._actions.items()):
            if now - record.completed_at > ACTION_TTL_SECONDS:
                self._actions.pop(key, None)
        for key, ref in list(self._references.items()):
            if ref.expires_at <= now:
                self._references.pop(key, None)
        for key, (expires, _) in list(self._reference_sets.items()):
            if expires <= now:
                self._reference_sets.pop(key, None)
                if self._latest_reference_set_id == key:
                    self._latest_reference_set_id = None

    def touch(self) -> None:
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            self._last_activity = now

    def start_session(self) -> str:
        """Explicitly begin an isolated session and discard its ephemeral context."""
        with self._lock:
            self._actions.clear()
            self._running.clear()
            self._latest_attempt = None
            self._references.clear()
            self._reference_sets.clear()
            self._latest_reference_set_id = None
            self._session_id = uuid.uuid4().hex
            self._last_activity = self._clock()
            self._local.last_outcome = None
            return self._session_id

    def clear(self) -> None:
        """Clear ephemeral context without touching confirmation or permanent memory."""
        with self._lock:
            self._actions.clear()
            self._running.clear()
            self._latest_attempt = None
            self._references.clear()
            self._reference_sets.clear()
            self._latest_reference_set_id = None
            self._last_activity = self._clock()
            self._local.last_outcome = None

    def begin_action(self, action: ActionContract) -> str:
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            if action.session_id != self._session_id:
                raise ValueError("action belongs to a different context session")
            if len(self._running) >= RUNNING_LIMIT:
                raise RuntimeError("too many CACI actions are already running")
            action_id = uuid.uuid4().hex
            self._running[action_id] = replace(action, status=ExecutionStatus.RUNNING)
            self._last_activity = now
            return action_id

    def bind_target_reference(self, action_id: str, reference_id: Optional[str]) -> None:
        if not reference_id:
            return
        with self._lock:
            action = self._running.get(action_id)
            ref = self._references.get(reference_id)
            if action is not None and ref is not None and ref.session_id == self._session_id:
                from dataclasses import replace

                self._running[action_id] = replace(action, target_reference=reference_id)

    def latest_reference(self, kind: str) -> Optional[EntityReference]:
        refs = self.references((kind,))
        return refs[-1] if refs else None

    def current_execution(self):
        return getattr(self._local, "execution", None)

    def set_current_execution(self, value) -> None:
        self._local.execution = value

    def last_outcome(self):
        return getattr(self._local, "last_outcome", None)

    def set_last_outcome(self, value) -> None:
        self._local.last_outcome = value

    def finish_action(self, action_id: str, outcome: ExecutionOutcome) -> Optional[ActionRecord]:
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            action = self._running.pop(action_id, None)
            self._last_activity = now
            if action is None:
                return None
            completed = replace(action, status=outcome.status)
            self._latest_attempt = (completed, outcome, now)
            if outcome.status is not ExecutionStatus.SUCCEEDED or not outcome.establishes_context:
                return None
            if completed.target_reference:
                ref = self._references.get(completed.target_reference)
                if ref is not None and ref.session_id == self._session_id:
                    self._references[ref.reference_id] = replace(ref, observed_successfully=True)
            record = ActionRecord(action_id, completed, outcome, now)
            self._actions[action_id] = record
            while len(self._actions) > ACTION_LIMIT:
                self._actions.popitem(last=False)
            return record

    def recent_actions(self) -> tuple[ActionRecord, ...]:
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            self._last_activity = now
            return tuple(self._actions.values())

    def latest_attempt(self) -> Optional[tuple[ActionContract, ExecutionOutcome, float]]:
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            attempt = self._latest_attempt
            if attempt is None or now - attempt[2] > ACTION_TTL_SECONDS:
                self._latest_attempt = None
                return None
            self._last_activity = now
            return attempt

    def remember_entity(self, kind: str, label: str, source: str, *, ttl: float = REFERENCE_TTL_SECONDS) -> Optional[EntityReference]:
        if not isinstance(kind, str) or not kind.strip() or not isinstance(label, str):
            return None
        clean_label = " ".join(label.split())[:120]
        if not clean_label or _SECRET_VALUE.search(clean_label):
            return None
        now = self._clock()
        with self._lock:
            self._expire_locked(now)
            if kind.startswith("last_"):
                for reference_id, existing in list(self._references.items()):
                    if existing.kind == kind:
                        self._references.pop(reference_id, None)
            ref = EntityReference(
                reference_id=uuid.uuid4().hex,
                kind=kind[:48],
                label=clean_label,
                session_id=self._session_id,
                source=(source or "unspecified")[:64],
                created_at=now,
                expires_at=now + max(1.0, min(float(ttl), SESSION_IDLE_TTL_SECONDS)),
            )
            self._references[ref.reference_id] = ref
            while len(self._references) > REFERENCE_LIMIT:
                self._references.popitem(last=False)
            self._last_activity = now
            return ref

    def references(self, kinds: Optional[Iterable[str]] = None) -> tuple[EntityReference, ...]:
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            allowed = set(kinds) if kinds is not None else None
            refs = tuple(
                ref for ref in self._references.values()
                if ref.session_id == self._session_id and (allowed is None or ref.kind in allowed)
            )
            self._last_activity = now
            return refs

    def remember_reference_set(self, set_id: str, references: Iterable[str], *, ttl: float = REFERENCE_TTL_SECONDS) -> None:
        """Store stable IDs for a result set; callers must supply existing session references."""
        values = tuple(str(value) for value in references)
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            available = set(self._references)
            if not set_id or not values or any(value not in available for value in values):
                return
            self._reference_sets[set_id[:80]] = (now + max(1.0, min(float(ttl), SESSION_IDLE_TTL_SECONDS)), values[:20])
            self._latest_reference_set_id = set_id[:80]
            while len(self._reference_sets) > REFERENCE_SET_LIMIT:
                oldest = next(iter(self._reference_sets))
                self._reference_sets.pop(oldest, None)
                if self._latest_reference_set_id == oldest:
                    self._latest_reference_set_id = None
            self._last_activity = now

    def reference_set_item(self, set_id: Optional[str] = None, index: int = 0) -> Optional[EntityReference]:
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            target_set_id = set_id or self._latest_reference_set_id
            if not target_set_id:
                return None
            entry = self._reference_sets.get(target_set_id)
            if not entry:
                return None
            items = entry[1]
            if index < 0:
                index = len(items) + index
            if index < 0 or index >= len(items):
                return None
            ref = self._references.get(items[index])
            if ref is None or ref.session_id != self._session_id:
                return None
            self._last_activity = now
            return ref

    def reference_set(self, set_id: Optional[str] = None) -> tuple[EntityReference, ...]:
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            target_set_id = set_id or self._latest_reference_set_id
            if not target_set_id:
                return ()
            entry = self._reference_sets.get(target_set_id)
            if not entry:
                return ()
            refs = []
            for ref_id in entry[1]:
                ref = self._references.get(ref_id)
                if ref is not None and ref.session_id == self._session_id:
                    refs.append(ref)
            self._last_activity = now
            return tuple(refs)


def get_context_manager(
    context_state: dict,
    *,
    session_id: Optional[str] = None,
    sync_legacy_entities: bool = True,
) -> ContextManager:
    """Return the manager attached to the shared state dict, creating one lazily."""
    if not isinstance(context_state, dict):
        raise TypeError("context_state must be a dict")
    manager = context_state.get("_caci_context_manager")
    if not isinstance(manager, ContextManager):
        manager = ContextManager(session_id=session_id)
        context_state["_caci_context_manager"] = manager
    if sync_legacy_entities:
        _sync_legacy_entities(context_state, manager)
    manager.touch()
    return manager


def _sync_legacy_entities(context_state: dict, manager: ContextManager) -> None:
    """Bridge pre-CACI short-lived slots once without refreshing their TTL."""
    entities = context_state.get("recent_entities")
    if not isinstance(entities, dict):
        return
    synced = context_state.setdefault("_caci_synced_legacy_entities", {})
    now = manager._clock()
    for kind, entry in entities.items():
        if not isinstance(entry, dict):
            continue
        try:
            ts = float(entry.get("ts", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if ts <= 0 or now - ts >= REFERENCE_TTL_SECONDS or synced.get(kind) == ts:
            continue
        label = entry.get("value")
        reference = manager.remember_entity(
            str(kind), str(label or ""),
            source=str(entry.get("intent") or "legacy_context"),
            ttl=max(1.0, REFERENCE_TTL_SECONDS - (now - ts)),
        )
        if reference is not None:
            synced[kind] = ts


def execute_tracked(
    ctx: dict,
    intent: str,
    call: Callable[[], object],
    *,
    domain: Optional[str] = None,
    validated_parameters: Optional[dict] = None,
    modification_capabilities=(),
    target: Optional[str] = None,
    operation: Optional[str] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    include_outcome: bool = False,
) -> object:
    """Run an existing authorized handler and record only an explicit typed success."""
    state = ctx.get("context_state") if isinstance(ctx, dict) else None
    manager = get_context_manager(state, sync_legacy_entities=False) if isinstance(state, dict) else None
    if manager is None:
        return call()
    from .resolver import domain_for_intent

    action = ActionContract(
        session_id=manager.session_id,
        turn_id=str(ctx.get("turn_id") or ""),
        intent=str(intent),
        domain=domain or domain_for_intent(intent),
        operation=str(operation or intent),
        validated_parameters=_safe_action_parameters(validated_parameters),
        status=ExecutionStatus.PENDING,
        created_at=time.time(),
        modification_capabilities=tuple(str(value) for value in modification_capabilities),
        target=str(target) if target else None,
    )
    action_id = manager.begin_action(action)
    previous = manager.current_execution()
    current = {"action_id": action_id, "outcome": None, "intent": intent}
    manager.set_current_execution(current)
    manager.set_last_outcome(None)
    try:
        result = call()
    except Exception as exc:
        current["outcome"] = ExecutionOutcome(
            ExecutionStatus.FAILED, error_class=type(exc).__name__
        )
        raise
    finally:
        cancelled = bool(cancel_check and cancel_check())
        if cancelled:
            current["outcome"] = ExecutionOutcome(
                ExecutionStatus.CANCELLED,
                error_class="cancelled",
            )
        elif current.get("outcome") is None:
            current["outcome"] = ExecutionOutcome(
                ExecutionStatus.UNVERIFIED, error_class="no_typed_outcome"
            )
        outcome = current["outcome"]
        target_kind = {
            "open_app": "last_app", "close_app": "last_app",
            "switch_to_application": "last_app", "restart_application": "last_app",
            "weather": "last_location", "news": "last_topic",
            "find_file": "last_file", "open_file": "last_file",
        }.get(intent)
        if target_kind:
            ref = manager.latest_reference(target_kind)
            if ref:
                manager.bind_target_reference(action_id, ref.reference_id)
        manager.finish_action(action_id, outcome)
        manager.set_last_outcome(outcome)
        manager.set_current_execution(previous)
    if include_outcome and isinstance(result, str):
        return TrackedExecutionResult(result, outcome)
    return result


def _safe_action_parameters(values):
    from .contracts import _safe_scalar_map

    return _safe_scalar_map(values)


class TrackedExecutionResult(str):
    """String-compatible planner result carrying an internal typed outcome."""

    def __new__(cls, value: str, outcome: ExecutionOutcome):
        instance = super().__new__(cls, value)
        instance.caci_execution_status = outcome.status.value
        instance.caci_error_class = outcome.error_class
        return instance


def report_execution_outcome(ctx: dict, outcome: ExecutionOutcome) -> None:
    """Attach an execution boundary's typed result to the current dispatcher action."""
    if not isinstance(ctx, dict):
        return
    manager = ctx.get("caci_context")
    if not isinstance(manager, ContextManager):
        state = ctx.get("context_state")
        manager = get_context_manager(state) if isinstance(state, dict) else None
    current = manager.current_execution() if isinstance(manager, ContextManager) else None
    if isinstance(current, dict):
        current["outcome"] = outcome


def action_log_outcome(ctx: dict, *, default: str = "unknown") -> str:
    manager = ctx.get("caci_context") if isinstance(ctx, dict) else None
    if not isinstance(manager, ContextManager):
        state = ctx.get("context_state") if isinstance(ctx, dict) else None
        manager = get_context_manager(state) if isinstance(state, dict) else None
    outcome = manager.last_outcome() if isinstance(manager, ContextManager) else None
    if not isinstance(outcome, ExecutionOutcome):
        return default
    return {
        ExecutionStatus.SUCCEEDED: "success",
        ExecutionStatus.FAILED: "fail",
        ExecutionStatus.CANCELLED: "skipped",
        ExecutionStatus.UNVERIFIED: "unknown",
    }.get(outcome.status, "unknown")
