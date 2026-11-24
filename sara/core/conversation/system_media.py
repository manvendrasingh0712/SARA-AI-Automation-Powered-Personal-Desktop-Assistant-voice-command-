"""Small, deterministic adapters for system audio, brightness, and media controls."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from sara.core.security.tiers import tier_of

from .contracts import ExecutionOutcome, ExecutionStatus, ResolutionCategory
from .context import ContextManager, report_execution_outcome


@dataclass(frozen=True)
class ControlCapability:
    intent: str
    domain: str
    target: str
    operations: tuple[str, ...]
    parameters: tuple[str, ...]
    can_read_state: bool
    repeatable: bool
    followups: tuple[ResolutionCategory, ...]
    risk_tier: int


@dataclass(frozen=True)
class ControlProposal:
    intent: str
    domain: str
    target: str
    operation: str
    parameters: Mapping[str, int] = field(default_factory=dict)
    category: ResolutionCategory = ResolutionCategory.NEW_INTENT
    clarification: Optional[str] = None
    unsupported_message: Optional[str] = None

    @property
    def guard_arguments(self) -> dict[str, int]:
        return dict(self.parameters)


@dataclass(frozen=True)
class ControlResult:
    message: str
    outcome: ExecutionOutcome


_FOLLOWUPS = (
    ResolutionCategory.INCREMENTAL_ADJUSTMENT,
    ResolutionCategory.CORRECTION,
    ResolutionCategory.PARAMETER_MODIFICATION,
    ResolutionCategory.REPETITION,
)
_MEDIA_FOLLOWUPS = (
    ResolutionCategory.CONTINUATION,
    ResolutionCategory.REPETITION,
    ResolutionCategory.CONFIRMATION_CANCELLATION,
)
_CAPABILITY_ROWS = (
    ("set_volume", "audio", "system_volume", ("set", "increase", "decrease", "restore", "repeat", "replace"), ("level", "delta"), True, True, _FOLLOWUPS),
    ("mute", "audio", "system_volume", ("mute", "restore", "repeat"), ("level",), True, True, _FOLLOWUPS),
    ("unmute", "audio", "system_volume", ("unmute", "restore", "repeat"), ("level",), True, True, _FOLLOWUPS),
    ("increase_brightness", "display", "screen_brightness", ("increase", "decrease", "restore", "repeat", "replace"), ("delta",), True, True, _FOLLOWUPS),
    ("decrease_brightness", "display", "screen_brightness", ("increase", "decrease", "restore", "repeat", "replace"), ("delta",), True, True, _FOLLOWUPS),
    ("set_brightness", "display", "screen_brightness", ("set", "increase", "decrease", "restore", "repeat", "replace"), ("level", "delta"), True, True, _FOLLOWUPS),
    ("max_brightness", "display", "screen_brightness", ("set", "restore", "repeat"), ("level",), True, True, _FOLLOWUPS),
    ("min_brightness", "display", "screen_brightness", ("set", "restore", "repeat"), ("level",), True, True, _FOLLOWUPS),
    ("max_volume", "audio", "system_volume", ("set", "restore", "repeat"), ("level",), True, True, _FOLLOWUPS),
    ("min_volume", "audio", "system_volume", ("set", "restore", "repeat"), ("level",), True, True, _FOLLOWUPS),
    ("play_pause_media", "media", "active_media_session", ("pause", "resume"), (), True, True, _MEDIA_FOLLOWUPS),
    ("next_track", "media", "active_media_session", ("next",), (), False, False, ()),
    ("previous_track", "media", "active_media_session", ("previous",), (), False, False, ()),
    ("stop_media", "media", "active_media_session", ("stop",), (), False, False, ()),
)
SYSTEM_MEDIA_CAPABILITIES = {
    row[0]: ControlCapability(*row, int(tier_of(row[0]))) for row in _CAPABILITY_ROWS
}

_VOL = re.compile(r"\b(?:volume|sound|audio|awaaz|awaz|आवाज़|आवाज|वॉल्यूम|ध्वनि)\b", re.I)
_BRIGHT = re.compile(r"\b(?:brightness|screen|roshni|रोशनी|ब्राइटनेस|चमक|dim|bright(?:er)?)\b", re.I)
_TOO_BRIGHT = re.compile(r"\b(?:too bright|very bright|zyada bright|kaafi bright|brightness (?:is )?(?:too high|too much|high)|too much brightness|bahut brightness|zyada brightness|brightness zyada)\b|बहुत चमक|ज्यादा चमक", re.I)
_MEDIA = re.compile(r"\b(?:music|song|track|media|playback|video|gaana|gana|गाना|वीडियो|मीडिया)\b", re.I)
_LOWER = re.compile(r"\b(?:lower|reduce|decrease|down|quieter|softer|less|dim|kam|ghata|ghatao|neeche|dheere|dheemi|dhimi|कम|घटा|नीचे|धीमा|धीमी)\b", re.I)
_RAISE = re.compile(r"\b(?:increase|raise|higher|louder|loud|up|badhao|badhaiye|zyada|jyada|tez|tez(?:i)?|bright(?:er)?|upar|roshni|बढ़ा|बढ़ाओ|तेज़|ज्यादा|ऊपर|चमकाओ)\b", re.I)
_SMALL = re.compile(r"\b(?:thoda|thodi|zara|jara|slightly|little|a bit|a little|small)\b|थोड़ा|थोड़ी|जरा|ज़रा", re.I)
_LARGE = re.compile(r"\b(?:bahut|bohot|kaafi|much|a lot|significantly|very)\b|बहुत|काफी", re.I)
_RESTORE = re.compile(r"\b(?:restore|back to before|as before|same as before|previous level|wapas|pehle jaisa|pahle jaisa|wahi level)\b|वापस|पहले जैसा", re.I)
_REPEAT = re.compile(r"\b(?:again|repeat|once more|dobara|phir se|ek baar aur)\b|दोबारा|फिर से", re.I)
_NUMBER = re.compile(r"(?<!\w)(\d{1,3})(?:\s*(%|percent|percentage|प्रतिशत))?\b", re.I)
_BY_AMOUNT = re.compile(r"\bby\s+\d|\b(?:badhao|badhaiye|kam|ghatao|increase|raise|lower|reduce|decrease)\s+(?:by\s+)?\d", re.I)
_MUTE = re.compile(r"\b(?:mute|silence|awaaz band|awaz band|volume band|म्यूट|आवाज़ बंद|आवाज बंद)\b", re.I)
_UNMUTE = re.compile(r"\b(?:unmute|awaaz chalu|awaz chalu|volume chalu|अनम्यूट|आवाज़ चालू)\b", re.I)
_SPEED = re.compile(r"\b(?:speed|faster|slower|fast|slow|tez chalao|playback rate|normal speed)\b|गति तेज|धीमी गति", re.I)
_SEEK = re.compile(
    r"\b(?:seek|skip ahead|rewind|seconds? (?:ahead|back)|start from the beginning|from the start)\b"
    r"|\b\d+\s*(?:second|seconds|sec)\b"
    r"|\b(?:thoda\s+)?(?:aage|peeche|piche)\b"
    r"|\b(?:start|shuru)\s+se\b"
    r"|सेकंड|शुरू से|आगे|पीछे",
    re.I,
)
_CONTEXTUAL = re.compile(r"\b(?:it|that|this|aur|ab|wahi|same|more|kam|badhao|badhaiye|loud|neeche|upar|again|wapas|restore)\b|और|अब|वही|कम|बढ़ाओ|नीचे|ऊपर|वापस", re.I)
_MEDIA_ACTION = re.compile(r"\b(?:pause|resume|continue|play|chalao|chala|roko|rok|stop|next|previous|last|skip|agla|pichla|अगला|पिछला|चलाओ|रुको|पॉज़|प्ले)\b", re.I)


def capability_for_intent(intent: str) -> Optional[ControlCapability]:
    return SYSTEM_MEDIA_CAPABILITIES.get(intent)


def _latest_focus(manager: ContextManager):
    attempt = manager.latest_attempt()
    if attempt is not None:
        action, outcome, _ = attempt
        if action.intent in SYSTEM_MEDIA_CAPABILITIES:
            if outcome.status is not ExecutionStatus.SUCCEEDED:
                return None, "The last control action did not complete successfully. Which control should I adjust?"
            return action.target, None
        # A newer completed non-control action means an old control target is
        # no longer the active subject for a pronoun-only adjustment.
        return None, None
    return None, None


def _last_target_action(manager: ContextManager, target: str):
    for record in reversed(manager.recent_actions()):
        if record.action.target == target:
            return record
    return None


def _operation(text: str):
    lower = text.lower()
    down, up = bool(_LOWER.search(lower)), bool(_RAISE.search(lower))
    if down and up:
        if re.search(r"\b(?:reduce|lower|decrease|kam|dheere|dheemi|down)\b", lower) and not re.search(r"\b(?:increase|raise|louder|loud|up|badhao)\b", lower):
            return "decrease", ResolutionCategory.INCREMENTAL_ADJUSTMENT
        if re.search(r"\b(?:increase|raise|louder|loud|up|badhao)\b", lower) and not re.search(r"\b(?:reduce|lower|decrease|kam|dheere|dheemi|down)\b", lower):
            return "increase", ResolutionCategory.INCREMENTAL_ADJUSTMENT
        return "ambiguous", ResolutionCategory.AMBIGUOUS
    if down:
        return "decrease", ResolutionCategory.INCREMENTAL_ADJUSTMENT
    if up:
        return "increase", ResolutionCategory.INCREMENTAL_ADJUSTMENT
    if _RESTORE.search(lower):
        return "restore", ResolutionCategory.CORRECTION
    if _REPEAT.search(lower):
        return "repeat", ResolutionCategory.REPETITION
    return None, None


def _step(text: str) -> int:
    if _SMALL.search(text):
        return 5
    if _LARGE.search(text):
        return 20
    return 10


def _proposal(intent: str, target: str, operation: str, *, parameters=None, category=ResolutionCategory.NEW_INTENT):
    return ControlProposal(intent, "audio" if target == "system_volume" else "display" if target == "screen_brightness" else "media", target, operation, parameters or {}, category)


def _media_proposal(intent: str, operation: str):
    return _proposal(intent, "active_media_session", operation)


def resolve_control_command(
    text: str,
    detected_intent: str,
    match: Any,
    manager: ContextManager,
) -> Optional[ControlProposal]:
    """Build a validated system/media proposal; never executes or authorizes it."""
    raw = " ".join((text or "").strip().split())
    lower = raw.lower()
    focused_target, _focus_error = _latest_focus(manager)
    volume_target = (
        bool(_VOL.search(lower))
        or bool(_MUTE.search(lower))
        or bool(_UNMUTE.search(lower))
        or detected_intent in {"set_volume", "mute", "unmute", "max_volume", "min_volume"}
    )
    brightness_target = (
        bool(_BRIGHT.search(lower))
        or bool(_TOO_BRIGHT.search(lower))
        or detected_intent in {
            "set_brightness", "increase_brightness", "decrease_brightness", "max_brightness", "min_brightness"
        }
    )
    if volume_target and brightness_target and re.search(r"\b(?:and|then|also|bhi|aur)\b", lower):
        # Let the existing compound-command splitter create two separately
        # guarded dispatcher turns instead of silently choosing one control.
        return None
    media_target = bool(_MEDIA.search(lower)) or detected_intent in {
        "play_pause_media", "next_track", "previous_track", "stop_media"
    }

    if _SPEED.search(lower) and (media_target or "video" in lower or "playback" in lower or focused_target == "active_media_session"):
        return ControlProposal("play_pause_media", "media", "active_media_session", "unsupported_speed", unsupported_message="Playback-speed control isn't available through SARA's current media integration.")
    if _SEEK.search(lower):
        return ControlProposal("play_pause_media", "media", "active_media_session", "unsupported_seek", unsupported_message="Seeking isn't available through SARA's current media integration.")

    # Exact, explicit intents keep their reviewed intent/risk classification.
    if detected_intent == "mute" or (volume_target and _MUTE.search(lower)):
        return _proposal("mute", "system_volume", "mute")
    if detected_intent == "unmute" or (volume_target and _UNMUTE.search(lower)):
        return _proposal("unmute", "system_volume", "unmute")

    media_intents = {"play_pause_media", "next_track", "previous_track", "stop_media"}
    if detected_intent in media_intents or (media_target and _MEDIA_ACTION.search(lower)):
        if re.search(r"\b(?:pause|roko|rok)\b|पॉज़|रुको", lower):
            return _media_proposal("play_pause_media", "pause")
        if re.search(r"\b(?:resume|continue|play|chalao|chala|phir se)\b|चलाओ|प्ले", lower):
            return _media_proposal("play_pause_media", "resume")
        if re.search(r"\b(?:next|agla)\b|अगला", lower):
            return _media_proposal("next_track", "next")
        if re.search(r"\b(?:previous|last|pichla)\b|पिछला", lower):
            return _media_proposal("previous_track", "previous")
        if re.search(r"\b(?:stop|band)\b|बंद", lower):
            return _media_proposal("stop_media", "stop")
        # A detected play/pause command without a directional verb is a
        # toggle; it is allowed only when the active session can be read.
        return _media_proposal("play_pause_media", "toggle")

    operation, category = _operation(lower)
    if brightness_target and _TOO_BRIGHT.search(lower):
        operation, category = "decrease", ResolutionCategory.INCREMENTAL_ADJUSTMENT
    number_match = _NUMBER.search(lower)
    if volume_target:
        if detected_intent == "max_volume":
            return _proposal("max_volume", "system_volume", "set", parameters={"level": 100})
        if detected_intent == "min_volume":
            return _proposal("min_volume", "system_volume", "set", parameters={"level": 0})
        if operation == "ambiguous":
            return ControlProposal("set_volume", "audio", "system_volume", "clarify", clarification="Should I raise or lower the system volume?")
        if operation in {"increase", "decrease"} and number_match:
            delta = int(number_match.group(1)) * (1 if operation == "increase" else -1)
            return _proposal("set_volume", "system_volume", operation, parameters={"delta": delta}, category=category)
        if operation in {"increase", "decrease"}:
            return _proposal("set_volume", "system_volume", operation, parameters={"delta": _step(lower) * (1 if operation == "increase" else -1)}, category=category)
        if detected_intent == "set_volume" and number_match:
            direction = _operation(lower)[0]
            if direction in {"increase", "decrease"} and (_BY_AMOUNT.search(lower) or number_match.group(2)):
                delta = int(number_match.group(1)) * (1 if direction == "increase" else -1)
                return _proposal("set_volume", "system_volume", direction, parameters={"delta": delta}, category=ResolutionCategory.INCREMENTAL_ADJUSTMENT)
            return _proposal("set_volume", "system_volume", "set", parameters={"level": int(number_match.group(1))})
        if detected_intent == "set_volume" and number_match is None and operation is None:
            return ControlProposal("set_volume", "audio", "system_volume", "clarify", clarification="What volume level or change would you like?")

    if brightness_target:
        if detected_intent in {"max_brightness", "min_brightness"}:
            level = 100 if detected_intent == "max_brightness" else 10
            return _proposal(detected_intent, "screen_brightness", "set", parameters={"level": level})
        if operation == "ambiguous":
            return ControlProposal("set_brightness", "display", "screen_brightness", "clarify", clarification="Should I raise or lower the brightness?")
        if operation in {"increase", "decrease"}:
            delta = int(number_match.group(1)) if number_match else _step(lower)
            intent = "increase_brightness" if operation == "increase" else "decrease_brightness"
            return _proposal(intent, "screen_brightness", operation, parameters={"delta": delta * (1 if operation == "increase" else -1)}, category=category)
        if detected_intent == "set_brightness" and number_match:
            return _proposal("set_brightness", "screen_brightness", "set", parameters={"level": int(number_match.group(1))})

    # A target-free follow-up uses only the latest verified control action.
    if operation or _CONTEXTUAL.search(lower):
        target, focus_error = _latest_focus(manager)
        if focus_error:
            return ControlProposal("set_volume", "audio", "unknown", "clarify", clarification=focus_error, category=ResolutionCategory.AMBIGUOUS)
        if target in {"system_volume", "screen_brightness"}:
            if operation == "ambiguous":
                return ControlProposal("set_volume", "audio", target, "clarify", clarification="Should I raise or lower it?", category=ResolutionCategory.AMBIGUOUS)
            previous = _last_target_action(manager, target)
            if previous is None:
                return None
            if operation in {"increase", "decrease"}:
                sign = 1 if operation == "increase" else -1
                number = int(number_match.group(1)) if number_match else _step(lower)
                category = category or ResolutionCategory.INCREMENTAL_ADJUSTMENT
                if target == "system_volume":
                    return _proposal("set_volume", target, operation, parameters={"delta": sign * number}, category=category)
                intent = "increase_brightness" if sign > 0 else "decrease_brightness"
                return _proposal(intent, target, operation, parameters={"delta": sign * number}, category=category)
            if operation in {"restore", "repeat"}:
                return _proposal("set_volume" if target == "system_volume" else "set_brightness", target, operation, category=category)
        if target == "active_media_session" and operation in {"increase", "decrease"}:
            return ControlProposal("play_pause_media", "media", target, "clarify", clarification="Do you mean system volume or playback speed? SARA can change system volume, but playback-speed control is unavailable.", category=ResolutionCategory.AMBIGUOUS)
        if target == "active_media_session" and operation == "repeat":
            return _media_proposal("play_pause_media", "resume")

    if detected_intent == "chat" and _MEDIA_ACTION.search(lower) and len(lower.split()) <= 5:
        if focused_target == "active_media_session":
            if re.search(r"\b(?:next|agla)\b|अगला", lower):
                return _media_proposal("next_track", "next")
            if re.search(r"\b(?:previous|last|pichla)\b|पिछला", lower):
                return _media_proposal("previous_track", "previous")
            if re.search(r"\b(?:pause|roko|rok)\b|पॉज़|रुको", lower):
                return _media_proposal("play_pause_media", "pause")
            if re.search(r"\b(?:resume|continue|play|chalao|chala|phir se)\b|चलाओ|प्ले", lower):
                return _media_proposal("play_pause_media", "resume")
        if re.search(r"\b(?:next|previous|last|agla|pichla|chalao|chala)\b|अगला|पिछला|चलाओ", lower):
            return ControlProposal("play_pause_media", "media", "active_media_session", "clarify", clarification="What media should I control?", category=ResolutionCategory.AMBIGUOUS)

    # A naked contextual phrase without a live successful target must not be
    # reinterpreted as a system control.
    if detected_intent == "chat" and operation:
        return ControlProposal("set_volume", "audio", "unknown", "clarify", clarification="Which control should I adjust: system volume or screen brightness?", category=ResolutionCategory.AMBIGUOUS)
    return None


def proposal_from_tool_call(intent: str, arguments: Mapping[str, Any]) -> Optional[ControlProposal]:
    """Adapt already schema-validated planner/tool-router arguments."""
    if intent == "set_volume":
        raw = arguments.get("level", arguments.get("volume"))
        if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= 100:
            raise ValueError("volume level must be an integer from 0 to 100")
        return _proposal(intent, "system_volume", "set", parameters={"level": raw})
    if intent == "set_brightness":
        raw = arguments.get("level", arguments.get("brightness"))
        if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= 100:
            raise ValueError("brightness level must be an integer from 0 to 100")
        return _proposal(intent, "screen_brightness", "set", parameters={"level": raw})
    if intent in {"increase_brightness", "decrease_brightness"}:
        sign = 1 if intent == "increase_brightness" else -1
        return _proposal(intent, "screen_brightness", "increase" if sign > 0 else "decrease", parameters={"delta": sign * 10})
    if intent in {"mute", "unmute"}:
        return _proposal(intent, "system_volume", intent)
    if intent in {"play_pause_media", "next_track", "previous_track", "stop_media"}:
        return _media_proposal(intent, {"play_pause_media": "toggle", "next_track": "next", "previous_track": "previous", "stop_media": "stop"}[intent])
    return None


def _outcome(status, *, target, actual=None, previous=None, requested=None, error_class=None, summary=None):
    value_key = "state" if target == "active_media_session" else "level"
    actual_map = {"target": target}
    observed = {}
    previous_values = {}
    resulting = {}
    if actual is not None:
        actual_map[value_key] = actual
        observed[value_key] = actual
        resulting[value_key] = actual
    if previous is not None:
        previous_values[value_key] = previous
    if requested is not None:
        actual_map["requested"] = requested
    return ExecutionOutcome(
        status,
        actual_result=actual_map,
        result_summary=summary,
        observed_state=observed,
        previous_values=previous_values,
        resulting_values=resulting,
        error_class=error_class,
        establishes_context=status is ExecutionStatus.SUCCEEDED,
    )


def execute_control(ctx: dict, proposal: ControlProposal) -> str:
    """Execute a previously authorized proposal and report typed readback outcome."""
    if proposal.unsupported_message:
        outcome = _outcome(ExecutionStatus.UNVERIFIED, target=proposal.target, error_class="unsupported_capability", summary=proposal.unsupported_message)
        report_execution_outcome(ctx, outcome)
        return proposal.unsupported_message
    if proposal.clarification:
        return proposal.clarification
    if proposal.target == "unknown":
        return proposal.clarification or "Which control should I adjust?"

    if ctx.get("cancel_event") is not None and ctx["cancel_event"].is_set():
        report_execution_outcome(ctx, _outcome(ExecutionStatus.CANCELLED, target=proposal.target, error_class="cancelled"))
        return "Okay, I cancelled that control change."

    if proposal.target == "active_media_session":
        return _execute_media(ctx, proposal)
    return _execute_setting(ctx, proposal)


def _execute_setting(ctx: dict, proposal: ControlProposal) -> str:
    from sara.tools import system as system_tools

    target = proposal.target
    try:
        if target == "system_volume":
            if proposal.operation in {"increase", "decrease"}:
                prior, requested, actual = system_tools.adjust_volume_level_verified(int(proposal.parameters["delta"]))
            elif proposal.operation == "set":
                prior, requested, actual = system_tools.set_volume_level_verified(int(proposal.parameters["level"]))
            elif proposal.operation == "restore":
                record = _last_target_action(ctx["caci_context"], target)
                level = record.outcome.previous_values.get("level") if record else None
                if not isinstance(level, int):
                    return "I don't have a verified previous volume level to restore."
                prior, requested, actual = system_tools.set_volume_level_verified(level)
            elif proposal.operation == "repeat":
                record = _last_target_action(ctx["caci_context"], target)
                delta = record.action.validated_parameters.get("delta") if record else None
                if isinstance(delta, int) and delta:
                    prior, requested, actual = system_tools.adjust_volume_level_verified(delta)
                else:
                    level = record.outcome.resulting_values.get("level") if record else None
                    if not isinstance(level, int):
                        return "I don't have a verified volume change to repeat."
                    prior, requested, actual = system_tools.set_volume_level_verified(level)
            elif proposal.operation == "mute":
                prior = system_tools.get_volume_level()
                prior, requested, actual = system_tools.set_volume_level_verified(0)
            elif proposal.operation == "unmute":
                level = ctx.get("volume_state", {}).get("pre_mute")
                if isinstance(level, bool) or not isinstance(level, int):
                    return "I don't have a saved pre-mute volume level to restore. Tell me the level you'd like."
                prior, requested, actual = system_tools.set_volume_level_verified(level)
                if actual == requested:
                    ctx["volume_state"].pop("pre_mute", None)
            else:
                raise ValueError("unsupported volume operation")
            message = _setting_message("Volume", proposal.operation, requested, actual)
        elif target == "screen_brightness":
            if proposal.operation in {"increase", "decrease"}:
                prior, requested, actual = system_tools.adjust_brightness_level_verified(int(proposal.parameters["delta"]))
            elif proposal.operation == "set":
                prior, requested, actual = system_tools.set_brightness_level_verified(int(proposal.parameters["level"]))
            elif proposal.operation == "restore":
                record = _last_target_action(ctx["caci_context"], target)
                level = record.outcome.previous_values.get("level") if record else None
                if not isinstance(level, int):
                    return "I don't have a verified previous brightness level to restore."
                prior, requested, actual = system_tools.set_brightness_level_verified(level)
            elif proposal.operation == "repeat":
                record = _last_target_action(ctx["caci_context"], target)
                delta = record.action.validated_parameters.get("delta") if record else None
                if isinstance(delta, int) and delta:
                    prior, requested, actual = system_tools.adjust_brightness_level_verified(delta)
                else:
                    level = record.outcome.resulting_values.get("level") if record else None
                    if not isinstance(level, int):
                        return "I don't have a verified brightness change to repeat."
                    prior, requested, actual = system_tools.set_brightness_level_verified(level)
            else:
                raise ValueError("unsupported brightness operation")
            message = _setting_message("Brightness", proposal.operation, requested, actual)
        else:
            raise ValueError("unknown system control target")
    except (ImportError, RuntimeError, OSError, ValueError, TypeError) as exc:
        detail = "This control isn't available on the current device." if isinstance(exc, (ImportError, RuntimeError)) else "The control change failed."
        report_execution_outcome(ctx, _outcome(ExecutionStatus.FAILED, target=target, error_class=type(exc).__name__, summary=detail))
        return detail

    verified = actual == requested
    status = ExecutionStatus.SUCCEEDED if verified else ExecutionStatus.UNVERIFIED
    result = _outcome(status, target=target, actual=actual, previous=prior, requested=requested,
                      error_class=None if verified else "readback_mismatch", summary=message)
    report_execution_outcome(ctx, result)
    if not verified:
        return f"I requested {requested}% {('volume' if target == 'system_volume' else 'brightness')}, but read-back was {actual}%; I couldn't verify the requested level."
    if proposal.operation == "mute" and actual == 0:
        if prior > 0:
            ctx.setdefault("volume_state", {})["pre_mute"] = prior
        return "The system volume is muted."
    if proposal.operation == "unmute":
        return f"The system volume is restored to {actual}%."
    return message


def _setting_message(name: str, operation: str, requested: int, actual: int) -> str:
    if operation in {"increase", "decrease"}:
        return f"{name} adjusted to {actual}%."
    return f"{name} set to {actual}%."


def _execute_media(ctx: dict, proposal: ControlProposal) -> str:
    from sara.tools import system as system_tools

    operation = proposal.operation
    if operation == "toggle":
        # Toggle is safe only when a Windows media session can be read.
        state = system_tools.get_current_media_playback_state()
        if state not in {"playing", "paused"}:
            message = "I couldn't read a controllable media session, so I didn't toggle playback."
            report_execution_outcome(ctx, _outcome(ExecutionStatus.UNVERIFIED, target=proposal.target, error_class="session_unavailable", summary=message))
            return message
        operation = "pause" if state == "playing" else "resume"

    if operation in {"pause", "resume"}:
        state = system_tools.set_current_media_playback_state(operation)
        if state is None:
            message = "I couldn't find a controllable Windows media session, so I couldn't verify playback."
            report_execution_outcome(ctx, _outcome(ExecutionStatus.UNVERIFIED, target=proposal.target, error_class="session_unavailable", summary=message))
            return message
        if state.get("verified"):
            actual = str(state.get("after"))
            message = "Media is paused." if actual == "paused" else "Media is playing."
            outcome = _outcome(ExecutionStatus.SUCCEEDED, target=proposal.target, actual=actual,
                               previous=state.get("before"), summary=message)
            report_execution_outcome(ctx, outcome)
            return message
        message = "The media session did not confirm the playback change."
        report_execution_outcome(ctx, _outcome(ExecutionStatus.UNVERIFIED, target=proposal.target,
                                               actual=state.get("after"), previous=state.get("before"),
                                               error_class="media_readback_mismatch", summary=message))
        return message

    key_action = {"next": ("next_track", "next track"), "previous": ("previous_track", "previous track"), "stop": ("stop_media", "stop media")}.get(operation)
    if key_action is None:
        raise ValueError("unsupported media operation")
    intent, key_name = key_action
    message = system_tools.SIMPLE_ACTIONS[intent]()
    if isinstance(message, str) and ("couldn't" in message.lower() or "requires" in message.lower()):
        report_execution_outcome(ctx, _outcome(ExecutionStatus.FAILED, target=proposal.target, error_class="media_key_failed", summary=message))
        return message
    unverified = f"I sent the {key_name} command, but the player doesn't report state, so I couldn't verify it."
    report_execution_outcome(ctx, _outcome(ExecutionStatus.UNVERIFIED, target=proposal.target, error_class="keyboard_action_unverified", summary=unverified))
    return unverified
