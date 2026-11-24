"""Focused tests for in-memory CACI context and safe follow-up classification."""
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from sara.core.conversation import (
    ActionContract,
    ContextManager,
    ExecutionOutcome,
    ExecutionStatus,
    ResolutionCategory,
    execute_tracked,
    resolve_followup,
)
from sara.core.conversation.context import action_log_outcome, report_execution_outcome


class Clock:
    def __init__(self):
        self.now = 1_000.0

    def __call__(self):
        return self.now


def _successful_action(manager, intent="set_volume", capabilities=(), target_reference=None):
    action_id = manager.begin_action(ActionContract(
        session_id=manager.session_id,
        turn_id="turn-1",
        intent=intent,
        domain="audio",
        operation=intent,
        target_reference=target_reference,
        modification_capabilities=tuple(capabilities),
    ))
    manager.finish_action(action_id, ExecutionOutcome(
        ExecutionStatus.SUCCEEDED,
        result_summary="operation completed",
        observed_state={"level": 40},
        establishes_context=True,
    ))
    return manager.recent_actions()[-1]


def test_actions_enter_context_only_after_explicit_success():
    manager = ContextManager(session_id="session-a")
    action = ActionContract(manager.session_id, "t1", "set_volume", "audio", "set_volume")
    action_id = manager.begin_action(action)
    assert manager.recent_actions() == ()
    assert manager.finish_action(action_id, ExecutionOutcome(
        ExecutionStatus.FAILED, error_class="device_error", establishes_context=True
    )) is None
    assert manager.finish_action("missing", ExecutionOutcome(ExecutionStatus.SUCCEEDED, establishes_context=True)) is None
    assert manager.recent_actions() == ()


@pytest.mark.parametrize("status", [ExecutionStatus.FAILED, ExecutionStatus.CANCELLED, ExecutionStatus.UNVERIFIED])
def test_failed_cancelled_and_unverified_outcomes_never_become_successful_context(status):
    manager = ContextManager()
    action_id = manager.begin_action(ActionContract(manager.session_id, "t", "open_app", "apps", "open_app"))
    manager.finish_action(action_id, ExecutionOutcome(status, establishes_context=True))
    assert not manager.recent_actions()


def test_sessions_are_isolated_and_start_session_discards_old_context():
    first, second = ContextManager(session_id="one"), ContextManager(session_id="two")
    _successful_action(first)
    assert len(first.recent_actions()) == 1
    assert second.recent_actions() == ()
    new_id = first.start_session()
    assert new_id != "one"
    assert first.recent_actions() == ()


def test_context_expiry_is_deterministic_and_bounded():
    clock = Clock()
    manager = ContextManager(clock=clock)
    for index in range(15):
        _successful_action(manager, intent=f"read_{index}")
        clock.now += 1
    assert len(manager.recent_actions()) == 12
    clock.now += 15 * 60 + 1
    assert manager.recent_actions() == ()


def test_context_clear_removes_actions_entities_and_result_sets():
    manager = ContextManager()
    _successful_action(manager)
    ref = manager.remember_entity("last_app", "Notepad", "open_app")
    manager.remember_reference_set("apps", [ref.reference_id])
    manager.clear()
    assert not manager.recent_actions()
    assert not manager.references()
    assert manager.reference_set_item("apps", 0) is None


def test_entity_references_expire_without_sleeping():
    clock = Clock()
    manager = ContextManager(clock=clock)
    ref = manager.remember_entity("last_file", "report.pdf", "open_file", ttl=3)
    assert manager.references() == (ref,)
    clock.now += 3
    assert manager.references() == ()


def test_concurrent_success_recording_is_thread_safe_and_bounded():
    manager = ContextManager()

    def record(i):
        _successful_action(manager, intent=f"read_{i}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(record, range(80)))
    records = manager.recent_actions()
    assert len(records) == 12
    assert len({record.record_id for record in records}) == len(records)


def test_execute_tracked_propagates_exceptions_and_excludes_failure():
    state = {}
    ctx = {"context_state": state, "turn_id": "e1"}

    def fail():
        raise RuntimeError("device failure")

    with pytest.raises(RuntimeError, match="device failure"):
        execute_tracked(ctx, "open_app", fail)
    assert not state["_caci_context_manager"].recent_actions()
    assert action_log_outcome(ctx) == "fail"


def test_tracked_activity_success_is_recorded_and_untyped_result_is_not():
    from sara.orchestrator.command_helpers import _run_activity

    ctx = {"context_state": {}, "turn_id": "e2", "ui_update": lambda *args: None}
    result = execute_tracked(
        ctx, "weather",
        lambda: _run_activity(ctx, "weather", "Checking", "Weather ready", "Weather failed", lambda: "Sunny"),
    )
    assert result == "Sunny"
    manager = ctx["context_state"]["_caci_context_manager"]
    assert manager.recent_actions()[0].action.intent == "weather"
    assert action_log_outcome(ctx) == "success"

    untyped_ctx = {"context_state": {}}
    execute_tracked(untyped_ctx, "take_note", lambda: "Saved a note.")
    assert not untyped_ctx["context_state"]["_caci_context_manager"].recent_actions()
    assert action_log_outcome(untyped_ctx) == "unknown"


def test_tracked_activity_failure_is_logged_but_never_becomes_context():
    from sara.orchestrator.command_helpers import _run_activity

    ctx = {"context_state": {}, "ui_update": lambda *args: None}
    result = execute_tracked(
        ctx, "open_app",
        lambda: _run_activity(ctx, "app", "Opening", "Opened", "Couldn't open", lambda: "Couldn't open it"),
    )
    assert "Couldn't" in result
    assert not ctx["context_state"]["_caci_context_manager"].recent_actions()
    assert action_log_outcome(ctx) == "fail"


def test_target_entity_is_linked_by_stable_id_only_after_success():
    from sara.orchestrator.context_tracking import _remember_entity
    from sara.orchestrator.command_helpers import _run_activity

    state = {}
    ctx = {"context_state": state, "ui_update": lambda *args: None}

    def work():
        _remember_entity(ctx, "last_app", "Notepad")
        return "opened"

    execute_tracked(ctx, "open_app", lambda: _run_activity(ctx, "app", "Opening", "Opened", "Failed", work))
    record = state["_caci_context_manager"].recent_actions()[0]
    assert record.action.target_reference
    assert record.action.status is ExecutionStatus.SUCCEEDED
    reference = next(
        ref for ref in state["_caci_context_manager"].references()
        if ref.reference_id == record.action.target_reference
    )
    assert reference.observed_successfully


def test_cancellation_overrides_a_reported_success():
    ctx = {"context_state": {}}

    def report_then_cancel():
        report_execution_outcome(ctx, ExecutionOutcome(ExecutionStatus.SUCCEEDED, establishes_context=True))
        return "done"

    execute_tracked(ctx, "open_app", report_then_cancel, cancel_check=lambda: True)
    assert not ctx["context_state"]["_caci_context_manager"].recent_actions()
    assert action_log_outcome(ctx) == "skipped"


def test_concurrent_execution_log_outcomes_are_isolated_by_dispatch_thread():
    state = {}
    manager = ContextManager()
    state["_caci_context_manager"] = manager
    ctx = {"context_state": state, "caci_context": manager}
    both_finished = threading.Barrier(2)

    def success():
        def call():
            report_execution_outcome(
                ctx, ExecutionOutcome(ExecutionStatus.SUCCEEDED, establishes_context=True)
            )
            return "completed"

        execute_tracked(ctx, "open_app", call)
        both_finished.wait(timeout=2)
        return action_log_outcome(ctx)

    def unverified():
        execute_tracked(ctx, "take_note", lambda: "Saved a note.")
        both_finished.wait(timeout=2)
        return action_log_outcome(ctx)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = {pool.submit(success), pool.submit(unverified)}
        outcomes = {future.result(timeout=3) for future in results}

    assert outcomes == {"success", "unknown"}


def test_resolver_classifies_new_intents_and_action_additions():
    manager = ContextManager()
    assert resolve_followup("check weather", manager, detected_intent="weather").category == ResolutionCategory.NEW_INTENT
    result = resolve_followup("also search for python", manager, detected_intent="web_search")
    assert result.category == ResolutionCategory.ADDITION
    assert result.canonical_intent_candidate == "web_search"


@pytest.mark.parametrize(
    "phrase,category,operation,parameter",
    [
        ("Aur kam karo", ResolutionCategory.INCREMENTAL_ADJUSTMENT, "decrease", None),
        ("Thoda aur badhao", ResolutionCategory.INCREMENTAL_ADJUSTMENT, "increase", None),
        ("Nahi, 60% rakho", ResolutionCategory.CORRECTION, "replace", 60),
        ("set it to 60%", ResolutionCategory.PARAMETER_MODIFICATION, "replace", 60),
        ("ek baar aur", ResolutionCategory.REPETITION, "set_volume", None),
    ],
)
def test_resolver_uses_only_capabilities_of_a_successful_action(phrase, category, operation, parameter):
    manager = ContextManager()
    _successful_action(manager, capabilities=("increase", "decrease", "replace", "repeat"))
    result = resolve_followup(phrase, manager)
    assert result.category == category
    if operation:
        assert result.proposed_operation == operation
    if parameter is not None:
        assert result.extracted_parameters["value"] == parameter
    assert not result.clarification_required


def test_resolver_clarifies_missing_failed_expired_and_ambiguous_references():
    manager = ContextManager()
    missing = resolve_followup("Aur kam karo", manager)
    assert missing.clarification_required

    failed_id = manager.begin_action(ActionContract(manager.session_id, "t", "set_volume", "audio", "set_volume"))
    manager.finish_action(failed_id, ExecutionOutcome(ExecutionStatus.FAILED))
    assert resolve_followup("Aur kam karo", manager).clarification_required

    manager.remember_entity("last_app", "Notepad", "open_app")
    manager.remember_entity("last_file", "report.pdf", "open_file")
    ambiguous = resolve_followup("Isko samjhao", manager)
    assert ambiguous.category == ResolutionCategory.ENTITY_REFERENCE
    assert ambiguous.clarification_required


def test_resolver_references_ordinal_even_when_intent_detector_found_open_action():
    manager = ContextManager()
    first = manager.remember_entity("search_result", "one", "web_search")
    second = manager.remember_entity("search_result", "two", "web_search")
    manager.remember_reference_set("web-1", (first.reference_id, second.reference_id))
    result = resolve_followup("second wala kholo", manager, detected_intent="open_url")
    assert result.category == ResolutionCategory.ENTITY_REFERENCE
    assert result.target_reference == second.reference_id
    assert result.proposed_operation == "open"


def test_entity_and_ordinal_references_use_stable_unexpired_ids():
    manager = ContextManager()
    app1 = manager.remember_entity("app_result", "Notepad", "search")
    app2 = manager.remember_entity("app_result", "Calculator", "search")
    manager.remember_reference_set("search-1", (app1.reference_id, app2.reference_id))
    selected = resolve_followup("second wala kholo", manager)
    assert selected.target_reference == app2.reference_id
    assert selected.proposed_operation == "open"

    manager2 = ContextManager()
    only = manager2.remember_entity("last_topic", "Python", "web_search")
    explained = resolve_followup("Isko samjhao", manager2)
    assert explained.category == ResolutionCategory.ENTITY_REFERENCE
    assert explained.target_reference == only.reference_id
    assert explained.proposed_operation == "explain"


def test_resolver_covers_confirmation_cancellation_topic_switch_and_ordinary_chat():
    manager = ContextManager()
    assert resolve_followup("haan", manager).category == ResolutionCategory.CONFIRMATION_CANCELLATION
    assert resolve_followup("cancel that", manager).category == ResolutionCategory.CONFIRMATION_CANCELLATION
    assert resolve_followup("what about Jaipur", manager).clarification_required
    assert resolve_followup("Tell me a joke", manager).category == ResolutionCategory.NEW_INTENT


def test_resolver_rejects_conflicting_adjustment_directions():
    manager = ContextManager()
    _successful_action(manager, capabilities=("increase", "decrease"))
    result = resolve_followup("increase and decrease it", manager)
    assert result.category == ResolutionCategory.AMBIGUOUS
    assert result.clarification_required


@pytest.mark.parametrize("phrase", [
    "Tell me more about AI",
    "What's up?",
    "I think that is interesting",
    "I came second in line",
])
def test_resolver_does_not_mistake_ordinary_chat_for_a_contextual_command(phrase):
    result = resolve_followup(phrase, ContextManager())
    assert result.category == ResolutionCategory.NEW_INTENT
    assert not result.clarification_required


def test_recent_action_unknown_outcome_is_not_worded_as_success():
    from sara.skills.recent_actions import describe_group

    phrase = describe_group({"name": "open_app", "outcome": "unknown", "count": 1}, False)
    assert "attempted" in phrase
    assert "couldn't verify completion" in phrase


def test_resolver_only_returns_data_and_never_invokes_capability_objects():
    class NoCall:
        def __call__(self, *args, **kwargs):
            raise AssertionError("resolver must not execute tools")

    manager = ContextManager()
    result = resolve_followup("open the second result", manager, available_capabilities={"open": NoCall()})
    assert result.category == ResolutionCategory.ENTITY_REFERENCE
    assert result.clarification_required




@pytest.mark.parametrize(
    "execution_status,step_status",
    [(ExecutionStatus.FAILED, "failed"), (ExecutionStatus.UNVERIFIED, "unverified")],
)
def test_planner_does_not_promote_reported_or_unverified_outcomes_to_success(execution_status, step_status):
    from sara.core.conversation.context import TrackedExecutionResult
    from sara.core.planning.executor import execute_plan
    from sara.core.planning.schema import Plan, PlanStep
    from tests.planning_doubles import FakeConfig

    calls = []
    plan = Plan((PlanStep("weather", {"location": "Ajmer"}),), 1)

    def dispatch(tool, arguments):
        calls.append((tool, arguments))
        return TrackedExecutionResult(
            "Weather failed or needs verification.",
            ExecutionOutcome(execution_status, error_class="test_result"),
        )

    result = execute_plan(
        plan,
        dispatch,
        model_name="local-test",
        cfg=FakeConfig(),
        step_timeout_s=2.0,
        total_timeout_s=4.0,
    )
    assert result.results[0].status.value == step_status
    assert result.results[0].attempts == 1
    assert len(calls) == 1
