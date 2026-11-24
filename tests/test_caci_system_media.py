"""Deterministic integration tests for CACI audio/display/media adapters."""
from __future__ import annotations

import ctypes
import sys
import types
from types import SimpleNamespace

import pytest

from sara.core.conversation.context import ContextManager, execute_tracked
from sara.core.conversation.contracts import ExecutionStatus, ResolutionCategory
from sara.core.conversation.system_media import (
    SYSTEM_MEDIA_CAPABILITIES,
    execute_control,
    resolve_control_command,
)
from sara.core.intent import detect_intent
from sara.core.security.tiers import tier_of
from sara.orchestrator import dispatcher
from sara.tools.system import audio_display


class FakeControls:
    def __init__(self, volume=40, brightness=60):
        self.values = {"system_volume": volume, "screen_brightness": brightness}

    def set(self, key, requested):
        before = self.values[key]
        actual = max(0, min(100, int(requested)))
        self.values[key] = actual
        return before, int(requested), actual

    def adjust(self, key, delta):
        before = self.values[key]
        requested = max(0, min(100, before + int(delta)))
        self.values[key] = requested
        return before, requested, requested


def _attach_controls(monkeypatch, state):
    from sara.tools import system

    monkeypatch.setattr(system, "get_volume_level", lambda: state.values["system_volume"])
    monkeypatch.setattr(system, "set_volume_level_verified", lambda n: state.set("system_volume", n))
    monkeypatch.setattr(system, "adjust_volume_level_verified", lambda n: state.adjust("system_volume", n))
    monkeypatch.setattr(system, "get_brightness_level", lambda: state.values["screen_brightness"])
    monkeypatch.setattr(system, "set_brightness_level_verified", lambda n: state.set("screen_brightness", n))
    monkeypatch.setattr(system, "adjust_brightness_level_verified", lambda n: state.adjust("screen_brightness", n))
    monkeypatch.setattr(system, "get_current_media_playback_state", lambda: "paused")
    monkeypatch.setattr(system, "set_current_media_playback_state", lambda action: {
        "before": "playing" if action == "pause" else "paused",
        "after": "paused" if action == "pause" else "playing",
        "verified": True,
        "changed": True,
    })


def _proposal(manager, text):
    intent, match = detect_intent(text)
    return resolve_control_command(text, intent, match, manager)


def _run(manager, proposal, *, volume_state=None):
    state = {"_caci_context_manager": manager}
    ctx = {
        "context_state": state,
        "caci_context": manager,
        "volume_state": volume_state if volume_state is not None else {},
        "user_input": "test",
    }
    capability = SYSTEM_MEDIA_CAPABILITIES.get(proposal.intent)
    result = execute_tracked(
        ctx,
        proposal.intent,
        lambda: execute_control(ctx, proposal),
        domain=proposal.domain,
        target=proposal.target,
        operation=proposal.operation,
        validated_parameters=dict(proposal.parameters),
        modification_capabilities=capability.operations if capability else (),
    )
    return str(result), ctx


def test_capabilities_are_explicit_and_keep_existing_security_tiers():
    assert SYSTEM_MEDIA_CAPABILITIES["set_volume"].target == "system_volume"
    assert SYSTEM_MEDIA_CAPABILITIES["set_brightness"].target == "screen_brightness"
    assert SYSTEM_MEDIA_CAPABILITIES["set_volume"].risk_tier == int(tier_of("set_volume"))
    assert SYSTEM_MEDIA_CAPABILITIES["play_pause_media"].risk_tier == int(tier_of("play_pause_media"))
    assert "increase" in SYSTEM_MEDIA_CAPABILITIES["set_volume"].operations
    assert "increase" not in SYSTEM_MEDIA_CAPABILITIES["next_track"].operations
    assert not SYSTEM_MEDIA_CAPABILITIES["next_track"].can_read_state


@pytest.mark.parametrize(
    "text,intent,operation,parameter",
    [
        ("Volume 60%", "set_volume", "set", ("level", 60)),
        ("Volume 10% badhao", "set_volume", "increase", ("delta", 10)),
        ("volume 20% kam karo", "set_volume", "decrease", ("delta", -20)),
        ("brightness 70% karo", "set_brightness", "set", ("level", 70)),
        ("Brightness bhi kam karo", "decrease_brightness", "decrease", ("delta", -10)),
        ("volume bhi badhao", "set_volume", "increase", ("delta", 10)),
        ("mute karo", "mute", "mute", None),
        ("unmute karo", "unmute", "unmute", None),
    ],
)
def test_explicit_english_hinglish_and_hindi_commands_build_structured_proposals(
    text, intent, operation, parameter
):
    proposal = _proposal(ContextManager(), text)
    assert proposal.intent == intent
    assert proposal.operation == operation
    if parameter:
        assert proposal.parameters[parameter[0]] == parameter[1]


def test_contextual_magnitudes_use_small_normal_and_large_steps():
    manager = ContextManager()
    from sara.core.conversation.contracts import ActionContract, ExecutionOutcome

    for _ in range(1):
        action_id = manager.begin_action(ActionContract(
            manager.session_id, "t", "set_volume", "audio", "set", target="system_volume",
            modification_capabilities=("increase", "decrease", "repeat", "restore"),
        ))
        manager.finish_action(action_id, ExecutionOutcome(
            ExecutionStatus.SUCCEEDED, resulting_values={"level": 40}, establishes_context=True,
        ))
    expected = {
        "Aur kam karo": -10,
        "Thoda aur kam": -5,
        "Zara sa neeche": -5,
        "Thoda loud karo": 5,
        "Bahut kam kar do": -20,
        "Ab badhao": 10,
    }
    for text, delta in expected.items():
        proposal = _proposal(manager, text)
        assert proposal.target == "system_volume"
        assert proposal.parameters["delta"] == delta
        assert proposal.category is ResolutionCategory.INCREMENTAL_ADJUSTMENT


def test_volume_sequence_uses_latest_verified_readback(monkeypatch):
    controls = FakeControls(volume=60)
    _attach_controls(monkeypatch, controls)
    manager = ContextManager()
    seen = []
    for text in ("Volume 60%", "Aur kam karo", "Thoda aur kam", "Ab badhao"):
        proposal = _proposal(manager, text)
        result, _ctx = _run(manager, proposal)
        seen.append((proposal.operation, proposal.parameters, controls.values["system_volume"], result))
    assert [item[2] for item in seen] == [60, 50, 45, 55]
    assert [item[0] for item in seen] == ["set", "decrease", "decrease", "increase"]
    assert all(record.outcome.observed_state["level"] == actual for record, actual in zip(manager.recent_actions(), [60, 50, 45, 55]))


def test_explicit_target_switch_and_override_follow_latest_verified_target(monkeypatch):
    controls = FakeControls(volume=50, brightness=70)
    _attach_controls(monkeypatch, controls)
    manager = ContextManager()
    _run(manager, _proposal(manager, "volume kam karo"))
    brightness = _proposal(manager, "Brightness bhi kam karo")
    assert brightness.target == "screen_brightness"
    _run(manager, brightness)
    followup = _proposal(manager, "Aur kam karo")
    assert followup.target == "screen_brightness"
    _run(manager, followup)
    explicit_volume = _proposal(manager, "Volume bhi badhao")
    assert explicit_volume.target == "system_volume"
    _run(manager, explicit_volume)
    assert controls.values == {"system_volume": 50, "screen_brightness": 50}


def test_restore_previous_level_and_repeat_relative_delta(monkeypatch):
    controls = FakeControls(volume=40)
    _attach_controls(monkeypatch, controls)
    manager = ContextManager()
    _run(manager, _proposal(manager, "volume 60%"))
    _run(manager, _proposal(manager, "Aur kam karo"))
    assert controls.values["system_volume"] == 50
    restore = _proposal(manager, "Pehle jaisa kar do")
    assert restore.operation == "restore"
    _run(manager, restore)
    assert controls.values["system_volume"] == 60
    repeat = _proposal(manager, "phir se")
    assert repeat.operation == "repeat"


def test_ambiguous_missing_or_failed_control_context_requests_clarification(monkeypatch):
    no_context = _proposal(ContextManager(), "Aur kam karo")
    assert no_context.clarification
    assert "volume or screen brightness" in no_context.clarification

    controls = FakeControls()
    _attach_controls(monkeypatch, controls)
    manager = ContextManager()
    _run(manager, _proposal(manager, "volume kam karo"))
    def fail(_delta):
        raise RuntimeError("simulated endpoint failure")
    from sara.tools import system
    monkeypatch.setattr(system, "adjust_volume_level_verified", fail)
    failed_proposal = _proposal(manager, "Aur kam karo")
    _run(manager, failed_proposal)
    assert len(manager.recent_actions()) == 1
    assert manager.latest_attempt()[1].status is ExecutionStatus.FAILED
    next_turn = _proposal(manager, "Aur kam karo")
    assert next_turn.clarification


def test_volume_mute_and_unmute_restore_only_recorded_level(monkeypatch):
    controls = FakeControls(volume=35)
    _attach_controls(monkeypatch, controls)
    manager = ContextManager()
    volume_state = {}
    result, _ = _run(manager, _proposal(manager, "mute karo"), volume_state=volume_state)
    assert controls.values["system_volume"] == 0
    assert volume_state["pre_mute"] == 35
    assert "muted" in result.lower()
    _run(manager, _proposal(manager, "unmute karo"), volume_state=volume_state)
    assert controls.values["system_volume"] == 35
    assert "pre_mute" not in volume_state

    no_restore = _proposal(manager, "unmute")
    result, _ = _run(manager, no_restore, volume_state={})
    assert "don't have a saved" in result.lower()
    assert manager.latest_attempt()[1].status is ExecutionStatus.UNVERIFIED


def test_brightness_updates_are_verified_and_unsupported_provider_fails(monkeypatch):
    controls = FakeControls(brightness=80)
    _attach_controls(monkeypatch, controls)
    manager = ContextManager()
    proposal = _proposal(manager, "Bahut brightness hai")
    assert proposal and proposal.target == "screen_brightness" and proposal.parameters["delta"] == -20
    result, _ = _run(manager, proposal)
    assert controls.values["screen_brightness"] == 60
    assert "60%" in result

    from sara.tools import system
    monkeypatch.setattr(system, "adjust_brightness_level_verified", lambda _delta: (_ for _ in ()).throw(RuntimeError("unsupported display")))
    failed, _ = _run(manager, _proposal(manager, "Brightness kam karo"))
    assert "isn't available" in failed
    assert manager.latest_attempt()[1].status is ExecutionStatus.FAILED


def test_media_pause_resume_are_verified_but_keyboard_navigation_is_not(monkeypatch):
    from sara.tools import system
    state = {"playback": "playing"}
    def set_state(action):
        before = state["playback"]
        state["playback"] = "paused" if action == "pause" else "playing"
        return {"before": before, "after": state["playback"], "verified": True, "changed": True}
    monkeypatch.setattr(system, "set_current_media_playback_state", set_state)
    monkeypatch.setitem(system.SIMPLE_ACTIONS, "next_track", lambda: "Skipped to the next track.")
    manager = ContextManager()
    _run(manager, _proposal(manager, "pause karo"))
    assert manager.recent_actions()[-1].action.target == "active_media_session"
    next_proposal = _proposal(manager, "next wala")
    assert next_proposal.intent == "next_track"
    result, _ = _run(manager, next_proposal)
    assert "couldn't verify" in result
    assert manager.latest_attempt()[1].status is ExecutionStatus.UNVERIFIED
    assert len(manager.recent_actions()) == 1


def test_seek_and_speed_are_explicitly_unavailable_not_reported_as_success():
    manager = ContextManager()
    speed = _proposal(manager, "video tez chalao")
    seek = _proposal(manager, "10 second aage")
    assert speed.unsupported_message and "Playback-speed" in speed.unsupported_message
    assert seek.unsupported_message and "Seeking" in seek.unsupported_message


def test_cancelled_control_does_not_update_successful_context(monkeypatch):
    controls = FakeControls(volume=50)
    _attach_controls(monkeypatch, controls)
    manager = ContextManager()
    proposal = _proposal(manager, "volume 70%")
    state = {"_caci_context_manager": manager}
    ctx = {"context_state": state, "caci_context": manager, "volume_state": {}, "cancel_event": SimpleNamespace(is_set=lambda: True)}
    execute_tracked(ctx, proposal.intent, lambda: execute_control(ctx, proposal), target=proposal.target, cancel_check=ctx["cancel_event"].is_set)
    assert not manager.recent_actions()
    assert manager.latest_attempt()[1].status is ExecutionStatus.CANCELLED


def test_audio_endpoint_helpers_perform_atomic_readback(monkeypatch):
    monkeypatch.setattr(audio_display, "_IS_WINDOWS", True)
    monkeypatch.setattr(audio_display, "run_on_com_thread", lambda fn: fn())
    current = {"value": 40}

    class Endpoint:
        def GetMasterVolumeLevelScalar(self):
            return current["value"] / 100
        def SetMasterVolumeLevelScalar(self, value, _context):
            current["value"] = round(value * 100)

    endpoint = Endpoint()
    class Device:
        def Activate(self, *_args):
            return object()
    class Interface(ctypes.c_void_p):
        _iid_ = object()

    fake_pycaw = types.SimpleNamespace(AudioUtilities=types.SimpleNamespace(GetSpeakers=lambda: Device()), IAudioEndpointVolume=Interface)
    comtypes = types.ModuleType("comtypes")
    comtypes.CLSCTX_ALL = 1
    monkeypatch.setitem(sys.modules, "comtypes", comtypes)
    monkeypatch.setitem(sys.modules, "pycaw", types.ModuleType("pycaw"))
    monkeypatch.setitem(sys.modules, "pycaw.pycaw", fake_pycaw)
    monkeypatch.setattr(ctypes, "cast", lambda *_args: endpoint)
    assert audio_display.get_volume_level() == 40
    assert audio_display.adjust_volume_level_verified(-15) == (40, 25, 25)
    assert audio_display.set_volume_level_verified(120) == (25, 100, 100)


def test_dispatcher_keeps_control_action_behind_existing_guard(monkeypatch):
    controls = FakeControls()
    _attach_controls(monkeypatch, controls)
    monkeypatch.setattr(dispatcher, "_quick", lambda _ctx, message: message)
    monkeypatch.setattr(dispatcher, "_acknowledge_reminder", lambda *_args: None)
    monkeypatch.setattr(dispatcher, "_log_action", lambda *_args: None)
    calls = []
    actual_guard = dispatcher._guard_check
    def guard(tool, origin, **kwargs):
        calls.append((tool, origin, kwargs))
        return actual_guard(tool, origin, **kwargs)
    monkeypatch.setattr(dispatcher, "_guard_check", guard)
    dispatcher.TURN_STATE.begin()
    brain = SimpleNamespace(record_exchange=lambda *_args: None, model_name="local")
    result = dispatcher._handle_command(
        "Volume 60%", brain, SimpleNamespace(speak=lambda *_a, **_k: None), None, None,
        None, None, lambda *_a: None, {}, context_state={},
    )
    assert "60%" in result
    assert controls.values["system_volume"] == 60
    assert calls and calls[0][0] == "set_volume"
    assert calls[0][1] == dispatcher._ORIGIN_USER_DIRECT
    assert calls[0][2]["args"] == {"level": 60}


def test_wapas_badhao_and_contextual_directional_precedence(monkeypatch):
    controls = FakeControls(volume=50)
    _attach_controls(monkeypatch, controls)
    manager = ContextManager()
    _run(manager, _proposal(manager, "volume 50%"))
    _run(manager, _proposal(manager, "Bahut kam kar do"))
    assert controls.values["system_volume"] == 30
    _run(manager, _proposal(manager, "Pehle jaisa kar do"))
    assert controls.values["system_volume"] == 50
    _run(manager, _proposal(manager, "Wapas badhao"))
    assert controls.values["system_volume"] == 60


def test_extended_seeking_and_speed_paraphrases_report_unsupported():
    manager = ContextManager()
    from sara.core.conversation.contracts import ActionContract, ExecutionOutcome
    # Establish active media context so follow-ups target media
    action_id = manager.begin_action(ActionContract(
        manager.session_id, "t", "play_pause_media", "media", "resume", target="active_media_session",
        modification_capabilities=("pause", "resume"),
    ))
    manager.finish_action(action_id, ExecutionOutcome(
        ExecutionStatus.SUCCEEDED, establishes_context=True, resulting_values={"state": "playing"}
    ))

    for phrase in ("10 second aage", "Thoda peeche", "Aur 15 seconds", "Start se chalao"):
        prop = _proposal(manager, phrase)
        assert prop is not None, f"Expected proposal for seeking phrase: {phrase}"
        assert prop.unsupported_message is not None
        assert "Seeking" in prop.unsupported_message

    for phrase in ("Fast karo", "Thoda slow", "Normal speed par lao"):
        prop = _proposal(manager, phrase)
        assert prop is not None, f"Expected proposal for speed phrase: {phrase}"
        assert prop.unsupported_message is not None
        assert "Playback-speed" in prop.unsupported_message


def test_volume_vs_playback_speed_disambiguation(monkeypatch):
    manager = ContextManager()
    vol_prop = _proposal(manager, "Awaaz tez karo")
    assert vol_prop.target == "system_volume"
    assert vol_prop.operation == "increase"
    assert vol_prop.parameters.get("delta") == 10

    vid_prop = _proposal(manager, "Video tez chalao")
    assert vid_prop.target == "active_media_session"
    assert vid_prop.unsupported_message and "Playback-speed" in vid_prop.unsupported_message

    # Ambiguous "aur tez" when active focus is media session requests clarification
    from sara.core.conversation.contracts import ActionContract, ExecutionOutcome
    action_id = manager.begin_action(ActionContract(
        manager.session_id, "t", "play_pause_media", "media", "resume", target="active_media_session",
        modification_capabilities=("pause", "resume"),
    ))
    manager.finish_action(action_id, ExecutionOutcome(
        ExecutionStatus.SUCCEEDED, establishes_context=True, resulting_values={"state": "playing"}
    ))
    ambig_prop = _proposal(manager, "aur tez")
    assert ambig_prop.clarification is not None
    assert "system volume or playback speed" in ambig_prop.clarification


def test_context_expiration_sequence_e():
    clock_time = [1000.0]
    manager = ContextManager(clock=lambda: clock_time[0])
    from sara.core.conversation.contracts import ActionContract, ExecutionOutcome
    action_id = manager.begin_action(ActionContract(
        manager.session_id, "t", "set_volume", "audio", "set", target="system_volume",
        modification_capabilities=("increase", "decrease"),
    ))
    manager.finish_action(action_id, ExecutionOutcome(
        ExecutionStatus.SUCCEEDED, establishes_context=True, resulting_values={"level": 50}
    ))
    # Within TTL (120s): follow-up targets system_volume
    clock_time[0] = 1050.0
    valid_prop = _proposal(manager, "Aur kam karo")
    assert valid_prop.target == "system_volume"
    assert valid_prop.clarification is None

    # After expiration (>900s ACTION_TTL_SECONDS later): stale target is not used, clarification requested
    clock_time[0] = 2000.0
    expired_prop = _proposal(manager, "Aur kam karo")
    assert expired_prop.clarification is not None
    assert "volume or screen brightness" in expired_prop.clarification


def test_topic_switching_sequence_f():
    manager = ContextManager()
    from sara.core.conversation.contracts import ActionContract, ExecutionOutcome
    action_id1 = manager.begin_action(ActionContract(
        manager.session_id, "t1", "set_volume", "audio", "set", target="system_volume",
        modification_capabilities=("increase", "decrease"),
    ))
    manager.finish_action(action_id1, ExecutionOutcome(
        ExecutionStatus.SUCCEEDED, establishes_context=True, resulting_values={"level": 50}
    ))
    # Next turn: unrelated topic/command (e.g. weather query)
    action_id2 = manager.begin_action(ActionContract(
        manager.session_id, "t2", "weather", "web", "weather", target="delhi",
    ))
    manager.finish_action(action_id2, ExecutionOutcome(
        ExecutionStatus.SUCCEEDED, establishes_context=True, resulting_values={"temperature": 25}
    ))
    # Subsequent naked follow-up must not blindly adjust volume
    switched_prop = _proposal(manager, "Aur kam karo")
    assert switched_prop.clarification is not None
    assert "volume or screen brightness" in switched_prop.clarification


def test_extended_brightness_followups_and_magnitudes(monkeypatch):
    controls = FakeControls(brightness=50)
    _attach_controls(monkeypatch, controls)
    manager = ContextManager()
    _run(manager, _proposal(manager, "Brightness 70% karo"))
    assert controls.values["screen_brightness"] == 70

    _run(manager, _proposal(manager, "Thoda aur bright"))
    assert controls.values["screen_brightness"] == 75

    _run(manager, _proposal(manager, "Thoda dim karo"))
    assert controls.values["screen_brightness"] == 70

    _run(manager, _proposal(manager, "Ab thoda badhao"))
    assert controls.values["screen_brightness"] == 75

    _run(manager, _proposal(manager, "Pehle jaisa kar do"))
    assert controls.values["screen_brightness"] == 70

