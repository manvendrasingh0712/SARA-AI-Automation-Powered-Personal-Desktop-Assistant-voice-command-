"""
sara.orchestrator.dispatcher

The _INTENT_HANDLERS registry (and register_handler(), used by
sara/skills/__init__.py's plugin auto-discovery), the pending-
destructive-action confirmation gate for multi-step plan steps
(_plan_step_confirmation_needed), the plan-execution dispatch callback
(_build_plan_dispatch_fn), and _handle_command() itself -- the single
entry point that routes one turn of user input all the way through
fast-path regex intents, zero-arg system actions, the multi-step
planner, and the single-tool LLM resolver, down to a plain chat
fallback. Split out of the former monolithic intent_handlers.py -- see
that module's docstring for the full design rationale behind each of
these pieces, in particular "LLM ROUTING IS MUTUALLY EXCLUSIVE" and
"ACTION AUDIT LOG".
"""
import difflib
import re
import logging
import time
from types import SimpleNamespace
from typing import Optional as _Optional

from config import Config

logger = logging.getLogger("sara.dispatcher")

from sara.core.intent import detect_intent, is_negated_action_request
from sara.core.unmatched_log import log_unmatched
from sara.core.conversation import emit_caci_diagnostic, execute_tracked, get_context_manager, resolve_followup
from sara.core.conversation.context import action_log_outcome
from sara.core.conversation.contracts import ResolutionCategory, ResolutionResult
from sara.core.conversation.resolver import _ORDINAL
from sara.core.conversation.system_media import (
    SYSTEM_MEDIA_CAPABILITIES,
    execute_control,
    proposal_from_tool_call,
    resolve_control_command,
)
from sara.core.conversation.universal import (
    UNIVERSAL_CAPABILITIES,
    execute_universal,
    resolve_universal_command,
)
from sara.tools import system as system_tools

from .text_utils import _extract_name, _is_exit_command
from .network_utils import _call_with_timeout
from .state import TURN_STATE
from .tts_worker import TTSWorker
from ._constants import _SLEEP_WORDS, _FORGET_WORDS

try:
    from sara.core.telemetry import annotate as _t_annotate, mark as _t_mark
except Exception:  # telemetry is optional: fall back to no-ops
    def _t_annotate(*args, **kwargs) -> None:
        return None

    def _t_mark(*args, **kwargs) -> None:
        return None

try:
    from sara.core.security import events as _sec_events, guard as _guard
except Exception:  # security layer is optional: fall back to "run"
    _sec_events = None
    _guard = None

_ORIGIN_USER_DIRECT = "user_direct"
_ORIGIN_LLM_TOOL = "llm_tool"

from ._shared_state import (
    _HAS_RAG,
    resolve_tool_call,
    build_fake_match,
    TOOL_NAME_TO_INTENT,
    try_plan_and_execute,
    PlanStepRequiresConfirmation,
    _RISKY_APP_KEYWORDS,
    _RISKY_SERVICE_KEYWORDS,
    _EXIT_WORDS,
    _CONFIRM_YES_WORDS,
    _CONFIRM_NO_WORDS,
    _CONFIRM_PENDING_TTL_S,
)
from .command_helpers import (
    _quick,
    _ack,
    _activity_label,
    _run_activity,
    _is_risky,
    _LOW_CONFIDENCE_CONFIRM_ACTIONS,
    _LOW_CONFIDENCE_CONFIRM_PHRASES,
    _STT_CONFIDENCE_CONFIRM_THRESHOLD,
    _LikelyMisfireReply,
    _log_action,
)
from .context_tracking import _h_followup_query, _remember_entity
from .route_chat import _route_chat_message, _retry_via_tool_router

from .handlers.timers import (
    _h_reminder_add,
    _h_reminder_list,
    _h_reminder_cancel,
    _h_set_timer,
    _h_set_alarm,
    _h_start_stopwatch,
    _h_stop_stopwatch,
    _h_lap_stopwatch,
)
from .handlers.notes import (
    _h_take_note,
    _h_read_notes,
    _h_clear_notes,
    _h_add_todo,
    _h_list_todos,
    _h_complete_todo,
    _h_delete_todo,
)
from .handlers.media import (
    _h_play_youtube,
    _h_play_next_youtube,
    _h_play_spotify,
    _h_web_search,
    _h_summarize_url,
    _h_open_url,
)
from .handlers.system import (
    _h_clipboard_read,
    _h_clipboard_write,
    _h_screenshot_describe,
    _h_calculator,
    _h_system_info,
    _h_set_volume,
    _h_set_brightness,
    _h_mute,
    _h_unmute,
    _h_open_app,
    _h_close_app,
    _h_typing_text,
    _h_press_key,
    _h_find_file,
    _h_open_file,
    _h_start_service,
    _h_stop_service,
    _h_restart_application,
    _h_switch_to_application,
    _h_move_resize_window,
    _h_always_on_top,
    _h_fullscreen,
    _h_notify_on_file,
)
from .handlers.info import (
    _h_weather,
    _h_news,
    _h_time_query,
    _h_date_query,
)
from .handlers.memory_intents import (
    _h_memory_recall,
    _h_memory_forget_specific,
    _h_memory_forget_all,
)
from .handlers.calendar import (
    _h_calendar_today,
    _h_calendar_create,
)
from .handlers.automation import _h_run_routine
from sara.tools.reminder_followup import acknowledge_if_applicable as _acknowledge_reminder
from .handlers.misc import (
    _h_why_proactive,
    _h_why_decision,
    _h_undo_setting_change,
    _h_switch_mode,
)

# ══════════════════════════════════════════════════════════════════════
# TASK A/B: per-turn mood/mix hint (emotion+time-aware tone, dynamic
# Hinglish mix matching) — built once per turn, right before the plain-
# chat generate_response_stream() call below, and appended to
# context_hint alongside whatever _route_chat_message()/the RAG
# follow-up lookup already put there.
# ══════════════════════════════════════════════════════════════════════

_HINDI_LATIN_MARKERS = frozenset({
    "hai", "hain", "ho", "hoon", "hoga", "hogi", "tha", "thi", "the",
    "kya", "kyun", "kaise", "kahan", "kab", "kaun", "nahi", "nahin",
    "haan", "yaar", "bhai", "acha", "accha", "theek", "matlab",
})


def _script_mix_ratio(text: str) -> _Optional[float]:
    """
    Approximate Latin(English)/Devanagari(Hindi) word-mix ratio for the
    CURRENT turn's text (Task B). 1.0 = pure Latin script, 0.0 = pure
    Devanagari. Devanagari-script words are counted directly via the
    Unicode block; Hindi-flavoured words typed in Latin script (very
    common in this app -- e.g. "kaise ho") are additionally caught via
    a small transliteration wordlist so they don't get miscounted as
    "English" just because they're not Devanagari. Still only an
    APPROXIMATE signal, not a real language-mix classifier.
    """
    words = text.split()
    if not words:
        return None
    devanagari = sum(1 for w in words if re.search(r"[\u0900-\u097F]", w))
    latin_hindi = sum(
        1 for w in words
        if not re.search(r"[\u0900-\u097F]", w)
        and re.sub(r"[^\w]", "", w).lower() in _HINDI_LATIN_MARKERS
    )
    hindi_ish = min(len(words), devanagari + latin_hindi)
    return round(1 - (hindi_ish / len(words)), 2)


def _time_of_day_bucket() -> str:
    hour = time.localtime().tm_hour
    if 5 <= hour < 12:
        return "morning"
    if 12 <= hour < 17:
        return "afternoon"
    if 17 <= hour < 21:
        return "evening"
    return "night"


_REPLY_LANG = {"en": "english", "hi": "hindi", "hinglish": "hinglish"}


def _match_reply_language(brain, user_input: str, context_state: dict) -> None:
    """In auto language mode, answer in the language of THIS message.

    E2E test 2026-10-30: typed English ("hello sara, how are you?", "why
    is the sky blue?") was answered in Hinglish, because a typed turn never
    changed the brain's language from SARA_LANGUAGE -- and Whisper only
    reports en/hi, so a voice turn could never select Hinglish either.
    A manual EN/HI choice ("manual" mode) is left alone. Never raises.
    """
    try:
        turn_setter = getattr(brain, "set_turn_language", None)
        if context_state.get("turn_lang_mode") != "auto":
            if callable(turn_setter):
                turn_setter(None)
            return
        from sara.audio.stt.helpers import _detect_language

        lang = _REPLY_LANG.get(_detect_language(user_input or ""))
        if not lang:
            return
        if callable(turn_setter):
            # Per-turn note, not set_language(): rebuilding the system
            # prompt on every switch cost ~2 s of prompt re-reading.
            turn_setter(lang)
            return
        setter = getattr(brain, "set_language", None)
        getter = getattr(brain, "get_language", None)
        if callable(setter) and (not callable(getter) or getter() != lang):
            setter(lang)
    except Exception as e:
        print(f"[Dispatcher] reply-language match failed (continuing): {e}")


def _build_turn_mood_mix_hint(user_input: str, context_state: dict) -> str:
    """
    Combines the STT confidence/speech_rate signals stashed by
    core_wiring.py (Task A), the current time-of-day bucket (Task A),
    and -- ONLY when this turn's language mode is "auto" (Task B) --
    the current message's English/Hindi script-mix ratio, into one
    small parenthetical hint string appended to context_hint before
    generate_response_stream(). Never raises: any failure here just
    means a shorter (or empty) hint, never a broken turn.
    """
    parts = []
    try:
        signals = context_state.get("turn_signals") or {}
        confidence = signals.get("confidence")
        speech_rate = signals.get("speech_rate")
        rushed = (confidence is not None and confidence < 0.6) or (
            speech_rate is not None and speech_rate > 3.0
        )
        if rushed:
            parts.append(
                "(User sounds a bit rushed/unsure — keep this reply "
                "brief, but still answer the question completely.)"
            )

        bucket = _time_of_day_bucket()
        if bucket == "night":
            parts.append(
                "(It's late at night — keep the tone calm. Still answer "
                "the question fully.)"
            )
        elif bucket == "morning":
            parts.append(
                "(It's morning — a bit more upbeat/energetic tone fits.)"
            )
    except Exception as e:
        print(f"[Dispatcher] mood-hint build failed (continuing): {e}")

    try:
        if context_state.get("turn_lang_mode") == "auto":
            # The system prompt already says "reply in the language the user wrote"; a percentage hint on top of
            # it made the 4B model write fragments ("Haan, haan haan.") instead of an answer, so it is no longer sent.
            pass
    except Exception as e:
        print(f"[Dispatcher] script-mix hint build failed (continuing): {e}")

    return " ".join(parts)


_INTENT_HANDLERS = {
    "switch_mode": _h_switch_mode,
    "undo_setting_change": _h_undo_setting_change,
    "reminder_add": _h_reminder_add,
    "reminder_list": _h_reminder_list,
    "reminder_cancel": _h_reminder_cancel,
    "set_timer": _h_set_timer,
    "set_alarm": _h_set_alarm,
    "start_stopwatch": _h_start_stopwatch,
    "stop_stopwatch": _h_stop_stopwatch,
    "lap_stopwatch": _h_lap_stopwatch,
    "take_note": _h_take_note,
    "read_notes": _h_read_notes,
    "clear_notes": _h_clear_notes,
    "add_todo": _h_add_todo,
    "list_todos": _h_list_todos,
    "complete_todo": _h_complete_todo,
    "delete_todo": _h_delete_todo,
    "clipboard_read": _h_clipboard_read,
    "clipboard_write": _h_clipboard_write,
    "screenshot_describe": _h_screenshot_describe,
    "weather": _h_weather,
    "news": _h_news,
    "followup_query": _h_followup_query,
    "play_youtube": _h_play_youtube,
    "play_next_youtube": _h_play_next_youtube,
    "play_spotify": _h_play_spotify,
    "web_search": _h_web_search,
    "summarize_url": _h_summarize_url,
    "open_url": _h_open_url,
    "calculator": _h_calculator,
    "system_info": _h_system_info,
    "set_volume": _h_set_volume,
    "set_brightness": _h_set_brightness,
    "mute": _h_mute,
    "unmute": _h_unmute,
    "open_app": _h_open_app,
    "close_app": _h_close_app,
    "typing_text": _h_typing_text,
    "press_key": _h_press_key,
    "find_file": _h_find_file,
    "open_file": _h_open_file,
    "start_service": _h_start_service,
    "stop_service": _h_stop_service,
    "restart_application": _h_restart_application,
    "switch_to_application": _h_switch_to_application,
    "move_window": _h_move_resize_window,
    "resize_window": _h_move_resize_window,
    "always_on_top": _h_always_on_top,
    "toggle_fullscreen": _h_fullscreen,
    "time_query": _h_time_query,
    "date_query": _h_date_query,
    "why_proactive": _h_why_proactive,
    "why_decision": _h_why_decision,
    "memory_recall": _h_memory_recall,
    "memory_forget_specific": _h_memory_forget_specific,
    "memory_forget_all": _h_memory_forget_all,
    "calendar_today": _h_calendar_today,
    "calendar_create": _h_calendar_create,
    "run_routine": _h_run_routine,
    "notify_on_file": _h_notify_on_file,
}

# Skills may add handlers, but must never replace application-owned routes:
# the tier table classifies these names, so replacing one would let plugin
# metadata inherit a built-in route's reviewed authorization level.
from sara.core.intent import patterns as _intent_patterns

_BUILTIN_INTENT_NAMES = frozenset(_INTENT_HANDLERS) | frozenset(
    name for name, _ in _intent_patterns._INTENT_PATTERNS
)


def register_handler(name: str, fn) -> None:
    """
    Registers (or replaces) the handler function for intent `name` —
    the sibling of sara.core.intent.register_intent(), used by
    sara/skills/__init__.py's plugin auto-discovery so a new skill file
    can wire up its own handle() without editing this file's
    _INTENT_HANDLERS table by hand. `fn` must accept (match, ctx) and
    return a string (or None to fall through, same contract as every
    handler above).
    """
    if not isinstance(name, str) or not name or not callable(fn):
        raise ValueError("handler registration requires a name and callable")
    if name in _BUILTIN_INTENT_NAMES:
        raise ValueError(f"cannot replace built-in intent handler: {name}")
    _INTENT_HANDLERS[name] = fn


def _guard_check(tool: str, origin: str, **kwargs):
    """Security verdict for a tool call; unavailable checks deny execution."""
    if _guard is None:
        return SimpleNamespace(
            action="deny", pending=None, tier=2,
            message="Security checks are unavailable; I did not run that action.",
        )
    try:
        outcome = _guard.check_tool_call(tool, origin, **kwargs)
    except Exception as exc:
        logger.error("tool authorization failed (%s); denying execution", type(exc).__name__)
        return SimpleNamespace(
            action="deny", pending=None, tier=2,
            message="Security checks are unavailable; I did not run that action.",
        )
    action = getattr(outcome, "action", None)
    if action == "run":
        return None
    if action in ("confirm", "deny"):
        return outcome
    logger.error("tool authorization returned an invalid verdict; denying execution")
    return SimpleNamespace(
        action="deny", pending=None, tier=2,
        message="Security checks are unavailable; I did not run that action.",
    )


def _arm_pending(ctx: dict, pending: dict) -> None:
    previous = ctx["confirm_state"].get("pending")
    if previous is not None and _guard is not None:
        _guard.cancel_pending(previous)
    ctx["confirm_state"]["pending"] = pending


def _cancel_pending(pending: object) -> None:
    if _guard is not None:
        try:
            _guard.cancel_pending(pending)
        except Exception:
            logger.warning("could not invalidate a pending tool approval")


def _guard_reply(ctx: dict, outcome) -> str:
    """Arm the guarded confirmation (if any) and return the sentence to speak."""
    if outcome.action == "confirm" and outcome.pending:
        _arm_pending(ctx, outcome.pending)
    return _quick(ctx, outcome.message)


def _replay_guarded(pending: dict, ctx: dict) -> _Optional[str]:
    """Run a guarded tool call the user just confirmed; None when it cannot be replayed."""
    if _guard is None:
        return None
    try:
        replay_intent = str(pending.get("tool") or pending.get("target") or "confirmed_action")
        return execute_tracked(
            ctx,
            replay_intent,
            lambda: _guard.replay_confirmed(
                pending,
                ctx,
                handlers=_INTENT_HANDLERS,
                simple_actions=system_tools.SIMPLE_ACTIONS,
                detect_intent=detect_intent,
                build_fake_match=build_fake_match,
                cancel_event=TURN_STATE.current_event(),
            ),
            validated_parameters=pending.get("arguments") or {},
            cancel_check=TURN_STATE.current_event().is_set,
        )
    except Exception:
        return None


def _log_guarded_denial(pending: dict) -> None:
    """Audit a declined guarded confirmation; never raises."""
    try:
        if _sec_events is not None and pending.get("action") == "guarded_tool":
            _sec_events.log_event(
                "denied_by_user",
                tool=str(pending.get("tool") or ""),
                origin=str(pending.get("origin") or ""),
            )
        _cancel_pending(pending)
    except Exception:
        return None


def _plan_step_confirmation_needed(mapped_intent: str, fake_match):
    """
    Mirrors _handle_command()'s existing pending-confirmation gate (see
    that function's "Pending destructive-action confirmation" block)
    for a step a multi-step PLAN is about to dispatch -- so a planned
    close_app/stop_service on a risky target, forget_all_memories, or
    anything in _LOW_CONFIDENCE_CONFIRM_ACTIONS can never auto-execute
    just because it arrived via the planner instead of a single command.
    Reuses _is_risky()/_RISKY_APP_KEYWORDS/_RISKY_SERVICE_KEYWORDS/
    _LOW_CONFIDENCE_CONFIRM_ACTIONS/_LOW_CONFIDENCE_CONFIRM_PHRASES
    exactly as-is -- no separate/duplicated risk logic.

    Returns (action, target, prompt) if this step needs confirmation
    before running, or None if it's safe to dispatch immediately.
    """
    if mapped_intent == "close_app":
        target = (
            fake_match.group(1).strip()
            if fake_match and fake_match.lastindex
            else ""
        )
        if target and _is_risky(target, _RISKY_APP_KEYWORDS):
            return (
                "close_app",
                target,
                f"{target} is a system app -- are you sure you want to close it? Say yes or cancel.",
            )
        return None

    if mapped_intent == "stop_service":
        target = (
            fake_match.group(1).strip()
            if fake_match and fake_match.lastindex
            else ""
        )
        if target and _is_risky(target, _RISKY_SERVICE_KEYWORDS):
            return (
                "stop_service",
                target,
                f"{target} looks like a core system service -- are you sure you want to stop it? Say yes or cancel.",
            )
        return None

    if mapped_intent == "memory_forget_all":
        return (
            "forget_all_memories",
            None,
            "This will permanently delete everything I've remembered about you "
            "long-term -- are you sure? Say yes or cancel.",
        )

    if mapped_intent in _LOW_CONFIDENCE_CONFIRM_ACTIONS:
        phrase = _LOW_CONFIDENCE_CONFIRM_PHRASES.get(
            mapped_intent, mapped_intent.replace("_", " ")
        )
        return (
            mapped_intent,
            None,
            f"Are you sure you want to {phrase}? Say yes or cancel.",
        )

    return None


def _build_plan_dispatch_fn(ctx: dict):
    """
    Builds the DispatchFn callback sara.core.planning.try_plan_and_execute()
    needs to actually execute a proposed plan's steps.

    Kept as its own small factory (rather than inlined in _handle_command
    below) so its contract is easy to unit-test in isolation: given a
    tool name from TOOL_NAME_TO_INTENT and a validated arguments dict, it
    builds a fake regex match via tool_router.build_fake_match() (the
    exact same mechanism the existing single-tool LLM resolver already
    uses) and calls the matching entry in _INTENT_HANDLERS -- i.e. a
    planned step reaches the real tool function through IDENTICAL code
    to a fast-path or single-tool-resolved command. There is no separate
    "plan execution" code path for the tool functions themselves; only
    the decision of WHICH tools to call and in WHAT order is new.

    SAFETY GATE (NEW): before calling the real handler, _dispatch() below
    checks _plan_step_confirmation_needed() -- the SAME risky-action gate
    _handle_command()'s single-command path already enforces (close_app/
    stop_service on a risky target, forget_all_memories, or anything in
    _LOW_CONFIDENCE_CONFIRM_ACTIONS). If the step needs confirmation, it
    raises sara.core.planning.executor.PlanStepRequiresConfirmation
    instead of dispatching -- execute_plan() catches that specifically,
    never retries it, and aborts the plan so _handle_command() can arm
    the same confirm_state/_CONFIRM_YES_WORDS mechanism already used for
    a single risky command.

    Raises RuntimeError (never returns None) on any failure -- the
    executor in sara.core.planning.executor treats any raised exception
    from this callback identically to a tool function raising directly,
    triggering its existing retry/skip/partial-success logic (except
    PlanStepRequiresConfirmation, which it handles separately -- see
    that exception's docstring).

    NOTE: steps executed through this callback are NOT written to the
    action_log audit table -- see this module's docstring ("KNOWN SCOPE
    LIMIT") for why.
    """

    def _dispatch(tool_name: str, tool_args: dict) -> str:
        mapped_intent = TOOL_NAME_TO_INTENT.get(tool_name)
        if not mapped_intent:
            raise RuntimeError(f"Unknown tool '{tool_name}' -- no mapped intent.")
        tool_handler = _INTENT_HANDLERS.get(mapped_intent)
        if tool_handler is None:
            raise RuntimeError(f"No handler registered for intent '{mapped_intent}'.")
        blocked = _guard_check(
            mapped_intent, _ORIGIN_LLM_TOOL, args=tool_args, tool_name=tool_name
        )
        if blocked is not None:
            if (
                blocked.action == "confirm"
                and blocked.pending
                and PlanStepRequiresConfirmation is not None
            ):
                ctx["confirm_state"]["pending"] = blocked.pending
                raise PlanStepRequiresConfirmation(
                    blocked.pending["action"], mapped_intent, blocked.message
                )
            raise _guard.PlanStepBlocked(blocked.message)
        fake_match = build_fake_match(tool_name, tool_args)
        if PlanStepRequiresConfirmation is not None:
            confirmation = _plan_step_confirmation_needed(mapped_intent, fake_match)
            if confirmation is not None:
                action, target, prompt = confirmation
                raise PlanStepRequiresConfirmation(action, target, prompt)
        control_proposal = proposal_from_tool_call(mapped_intent, tool_args)
        capability = SYSTEM_MEDIA_CAPABILITIES.get(mapped_intent)
        call = (
            (lambda: execute_control(ctx, control_proposal))
            if control_proposal is not None
            else (lambda: tool_handler(fake_match, ctx))
        )
        result = execute_tracked(
            ctx, mapped_intent,
            call,
            domain=control_proposal.domain if control_proposal else None,
            target=control_proposal.target if control_proposal else None,
            operation=control_proposal.operation if control_proposal else None,
            validated_parameters=tool_args,
            modification_capabilities=capability.operations if capability else (),
            cancel_check=TURN_STATE.current_event().is_set,
            include_outcome=True,
        )
        if result is None:
            raise RuntimeError(
                f"Handler for intent '{mapped_intent}' (tool '{tool_name}') "
                f"returned no result."
            )
        return result

    # Audit hook: sara.core.planning.executor.execute_plan() reads this to
    # write one action_log entry per plan step. None is a silent no-op.
    _dispatch.audit_db = ctx.get("db")

    # Live-progress hook: execute_plan() calls this at plan start/each
    # step/plan end so the GUI can show a running plan card. Never raises
    # -- a GUI push must never break plan execution.
    def _on_plan_event(stage, payload):
        try:
            ctx["ui_update"]("plan_progress", stage, payload)
        except Exception as e:
            print(f"[PlanProgress] event push failed (non-fatal): {e}")
    _dispatch.on_event = _on_plan_event

    return _dispatch


# Strong cues only: a bare "phir" also means "again" ("phir se chalao") and a
# bare "then" appears in ordinary sentences, so neither counts.
_SEQUENCE_CUE_RE = re.compile(
    r"\b(?:and\s+then|after\s+that|afterwards|uske\s+baad|iske\s+baad|aur\s+phir|और\s+फिर|उसके\s+बाद)\b",
    re.IGNORECASE,
)


_STRONG_SPLIT_RE = re.compile(
    r"\s*,?\s*\b(?:and\s+then|after\s+that|afterwards|uske\s+baad|iske\s+baad|aur\s+phir)\b\s*,?\s*"
    r"|\s*,\s*(?:then|phir)\s+",          # "open notepad, then open calculator"
    re.IGNORECASE,
)
_WEAK_SPLIT_RE = re.compile(r"\s*,?\s+\b(?:and|aur)\b\s+", re.IGNORECASE)
# Never run these as part of a chained sentence: they need their own "are you sure?".
_NEVER_CHAINED = frozenset(
    set(_LOW_CONFIDENCE_CONFIRM_ACTIONS)
    | {"clear_notes", "memory_forget_all", "memory_forget_specific", "sleep_system", "hibernate_system", "cancel_shutdown"}
)


def _split_compound(user_input):
    """["open notepad", "search for python"] for "open notepad and then search
    for python"; None unless the sentence is clearly two or three separate
    commands that the router recognises on their own.

    "and then" / "after that" / "uske baad" always split. A plain "and" / "aur"
    splits only into exactly two parts that route to DIFFERENT commands, so
    "search for salt and pepper", "play tom and jerry" and "take a note buy milk
    and eggs" (one half is not a command) stay whole. Destructive actions are
    never chained. E2E audit 2026-10-30: "open notepad and then search for
    python tutorials" ran only the search."""
    text = (user_input or "").strip()
    if not text or len(text) > 300:
        return None
    parts = [p.strip(" ,.;") for p in _STRONG_SPLIT_RE.split(text)]
    strong = len(parts) > 1
    if not strong:
        parts = [p.strip(" ,.;") for p in _WEAK_SPLIT_RE.split(text)]
    parts = [p for p in parts if p]
    if not (2 <= len(parts) <= 3 if strong else len(parts) == 2):
        return None
    intents = []
    for part in parts:
        intent, _ = detect_intent(part)
        if intent == "chat" or intent in _NEVER_CHAINED:
            return None
        intents.append(intent)
    if not strong and len(set(intents)) < 2:
        return None
    return parts


def _try_compound_plan(user_input, brain, ctx, cancel_event):
    """Run the multi-step planner for a command that clearly has several
    steps. Returns the spoken reply, or None when there is no plan (planning
    off, nothing to plan, an error) so the caller falls back to the normal
    single-action path. Never raises."""
    try:
        if not getattr(Config, "PLANNING_ENABLED", True) or try_plan_and_execute is None:
            return None
        from sara.core.planning.trigger import should_attempt_plan

        if not should_attempt_plan(user_input):
            return None
        _t_annotate(route="planner", intent="compound")
        _t_mark("route_done")
        _t_mark("tool_start")
        outcome = try_plan_and_execute(
            user_input,
            brain.model_name,
            _build_plan_dispatch_fn(ctx),
            Config,
            allowed_apps=frozenset(getattr(Config, "APP_LAUNCH_ALLOWLIST", [])),
        )
        _t_mark("tool_end")
        if cancel_event.is_set():
            return ""
        if outcome is None:
            return None
        reason = outcome.abort_reason or ""
        if outcome.aborted and reason.startswith("CONFIRMATION_REQUIRED::"):
            _, action, target, prompt = reason.split("::", 3)
            ctx["confirm_state"]["pending"] = {
                "action": action,
                "target": target or None,
                "expires_at": time.time() + _CONFIRM_PENDING_TTL_S,
            }
            reply = _quick(ctx, prompt)
        else:
            reply = _quick(ctx, outcome.final_message)
        brain.record_exchange(user_input, reply)
        return reply
    except Exception as exc:  # noqa: BLE001 -- the single-action path is the safety net
        print(f"[Planning] compound plan failed, using the single-action path: {exc}")
        return None


def _intent_tier(intent: str) -> int:
    try:
        from sara.core.security.tiers import tier_of

        return int(tier_of(intent))
    except Exception:  # noqa: BLE001 -- unknown tier: treat as impactful (fail-safe)
        return 2


def _handle_command(
    user_input,
    brain,
    tts: TTSWorker,
    ears,
    db,
    reminders,
    vision,
    ui_update,
    volume_state: dict,
    notes_memory=None,
    playback_state: dict = None,
    confirm_state: dict = None,
    context_state: dict = None,
    stt_confidence: float = 1.0,
    session_control: dict = None,
) -> str:
    if playback_state is None:
        playback_state = {}
    if confirm_state is None:
        confirm_state = {}
    if context_state is None:
        context_state = {}
    caci_context = get_context_manager(context_state)
    if session_control is None:
        session_control = {}

    # Cancellation: begin() is called by the CALLER (core.py / core_wiring.py).
    cancel_event = TURN_STATE.current_event()
    if cancel_event.is_set():
        return ""

    # SESSION-CONTROL FIX: exit/sleep/forget-memory/"my name is X" used to
    # be checked only in core_wiring.py's run_sara_logic() while-loop,
    # before _handle_command() was ever called -- so typing "exit" or
    # "my name is Priya" in the GUI (send_text_command -> _handle_command
    # directly) silently did nothing, only voice input honored them. Now
    # both callers go through here, so behavior matches for both.
    #
    # These 4 checks stay ahead of the pending-confirmation gate below on
    # purpose (same order as before the move): if Sara just asked "are you
    # sure?" and the user instead says "never mind" (a _SLEEP_WORDS
    # phrase) or "my name is Sam", that takes priority over re-parsing it
    # as a yes/cancel answer to the stale confirmation.
    lowered = (user_input or "").lower().strip()

    # Phase 2 safety pre-check: a clearly negated action must not reach
    # session controls, regex handlers, the planner, or the LLM tool router.
    if is_negated_action_request(user_input or ""):
        pending_negation = confirm_state.pop("pending", None)
        if pending_negation:
            _log_guarded_denial(pending_negation)
        reply = "Understood. I won't execute that command."
        ui_update("status", "speaking")
        tts.speak(reply, fast=True)
        return reply

    if _is_exit_command(lowered, _EXIT_WORDS):
        session_control["action"] = "exit"
        farewell = "Shutting down. Goodbye!"
        ui_update("status", "speaking")
        tts.speak(farewell, fast=True)
        return farewell

    if _is_exit_command(lowered, _SLEEP_WORDS):
        session_control["action"] = "sleep"
        reply = "Okay, going back to sleep."
        ui_update("status", "speaking")
        tts.speak(reply, fast=True)
        return reply

    if _is_exit_command(lowered, _FORGET_WORDS):
        ui_update("status", "thinking")
        brain.clear_memory()
        caci_context.start_session()
        for _key in ("recent_entities", "_caci_synced_legacy_entities", "last_reply", "last_intent", "last_user_input", "prev_intent", "prev_user_input", "last_resolution"):
            context_state.pop(_key, None)
        reply = "Done, I've cleared our conversation history."
        ui_update("status", "speaking")
        tts.speak(reply, fast=True)
        return reply

    name = _extract_name(user_input)
    if name:
        ui_update("status", "thinking")
        db.set_user_name(name)
        brain.set_user_name(name)
        reply = f"Nice to meet you, {name}!"
        ui_update("status", "speaking")
        tts.speak(reply, fast=True)
        return reply

    ctx = {
        "brain": brain,
        "tts": tts,
        "ears": ears,
        "db": db,
        "reminders": reminders,
        "vision": vision,
        "ui_update": ui_update,
        "volume_state": volume_state,
        "user_input": user_input,
        "notes_memory": notes_memory,
        "playback_state": playback_state,
        "confirm_state": confirm_state,
        "context_state": context_state,
        "caci_context": caci_context,
        "turn_id": str(TURN_STATE.generation()),
        "cancel_event": cancel_event,
        "stt_confidence": stt_confidence,
    }

    # ── Pending destructive-action confirmation (close_app / stop_service
    # on something risky, OR forget_all_memories) takes priority over
    # normal intent detection -- if Sara just asked "are you sure?", this
    # turn's job is to answer that, not to be re-parsed as a brand-new
    # command. Expires after _CONFIRM_PENDING_TTL_S so a stale "yes"
    # minutes later doesn't accidentally trigger an old, forgotten action.
    # "okay, going to sleep" right after Sara spoke about a reminder: mark it
    # acknowledged so no follow-up nudge comes. Never steals an answer to a
    # pending confirmation, and anything unrelated falls through unchanged.
    if not confirm_state.get("pending"):
        ack_reply = _acknowledge_reminder(user_input, reminders)
        if ack_reply:
            return _quick(ctx, ack_reply)

    pending = confirm_state.get("pending")
    if pending:
        if time.time() > pending.get("expires_at", 0):
            _cancel_pending(pending)
            confirm_state.pop("pending", None)
        elif pending.get("action") == "clarify_app_target":
            # SMART APP CLARIFICATION (NEW): Sara offered real candidate
            # app names ("Chrome ya Spotify, kaunsa band karu?") instead
            # of the old generic "which app?" -- this turn's job is to
            # match the user's reply against pending["candidates"], not
            # to be parsed as yes/no like the other pending actions
            # below.
            reply = (user_input or "").strip().lower()
            candidates = pending.get("candidates", [])
            matched = None
            for candidate in candidates:
                lowered = candidate.lower()
                if lowered in reply or reply in lowered:
                    matched = candidate
                    break
            if matched is None:
                close = difflib.get_close_matches(
                    reply, [c.lower() for c in candidates], n=1, cutoff=0.6
                )
                if close:
                    for candidate in candidates:
                        if candidate.lower() == close[0]:
                            matched = candidate
                            break
            confirm_state.pop("pending", None)
            if matched is not None:
                verb = pending.get("verb")
                _ack(ctx)
                label = _activity_label(matched)
                if verb == "open_app":
                    result = _run_activity(
                        ctx, "app", f"Opening {label}", f"{label} opened", f"Couldn't open {label}",
                        lambda: _call_with_timeout(
                            system_tools.open_application, matched, tool_name="open_application"
                        ),
                    )
                elif verb == "close_app":
                    result = _run_activity(
                        ctx, "app", f"Closing {label}", f"{label} closed", f"Couldn't close {label}",
                        lambda: _call_with_timeout(
                            system_tools.close_application, matched, tool_name="close_application"
                        ),
                    )
                elif verb == "restart_application":
                    result = _run_activity(
                        ctx, "app", f"Restarting {label}", f"{label} restarted", f"Couldn't restart {label}",
                        lambda: _call_with_timeout(
                            system_tools.restart_application, matched, tool_name="restart_application"
                        ),
                    )
                elif verb == "switch_to_application":
                    result = _call_with_timeout(
                        system_tools.switch_to_application, matched, tool_name="switch_to_application"
                    )
                else:
                    result = "Sorry, I lost track of what I was confirming."
                _remember_entity(ctx, "last_app", matched)
                return _quick(ctx, result)
            # Not matched -- fall through to normal intent detection
            # below (same "anything else" behavior the other pending
            # actions already have).
        else:
            reply = (user_input or "").strip().lower()
            if reply in _CONFIRM_YES_WORDS:
                if cancel_event.is_set():
                    confirm_state.pop("pending", None)
                    _cancel_pending(pending)
                    return ""
                confirm_state.pop("pending", None)
                action, target = pending["action"], pending["target"]
                _t_annotate(route="confirm", intent=action)
                _t_mark("route_done")
                _t_mark("tool_start")
                _ack(ctx)
                if action == "readback":
                    return _handle_command(
                        target, brain, tts, ears, db, reminders, vision, ui_update, volume_state,
                        notes_memory=notes_memory, playback_state=playback_state, confirm_state=confirm_state,
                        context_state=context_state, stt_confidence=1.0, session_control=session_control,
                    )
                if action == "guarded_tool":
                    result = _replay_guarded(pending, ctx)
                    if result is None:
                        result = "Sorry, I lost track of what I was confirming."
                elif action == "close_app":
                    label = _activity_label(target)
                    result = execute_tracked(
                        ctx, "close_app",
                        lambda: _run_activity(
                            ctx, "app", f"Closing {label}", f"{label} closed", f"Couldn't close {label}",
                            lambda: _call_with_timeout(
                                system_tools.close_application, target, tool_name="close_application"
                            ),
                        ),
                        cancel_check=cancel_event.is_set,
                    )
                elif action == "stop_service":
                    label = _activity_label(target)
                    result = execute_tracked(
                        ctx, "stop_service",
                        lambda: _run_activity(
                            ctx, "service", f"Stopping {label}", f"{label} stopped", f"Couldn't stop {label}",
                            lambda: _call_with_timeout(
                                system_tools.stop_service, target, tool_name="stop_service"
                            ),
                        ),
                        cancel_check=cancel_event.is_set,
                    )
                elif action == "forget_all_memories":
                    rag = ctx.get("notes_memory")
                    if rag is None or not _HAS_RAG or not getattr(rag, "enabled", False):
                        result = "I don't have long-term memory available right now."
                    else:
                        try:
                            ok = rag.clear_all()
                        except Exception as e:
                            print(f"[Memory] clear_all failed: {e}")
                            ok = False
                        try:
                            from sara.core.memory2 import forget as _m2_forget

                            _m2_forget.forget_all()
                        except Exception as e:
                            print(f"[Memory2] forget_all failed: {type(e).__name__}")
                        result = (
                            "Done -- I've forgotten everything I knew about you long-term."
                            if ok
                            else "Sorry, I ran into a problem clearing my memory."
                        )
                elif action == "forget_memory_items":
                    from sara.orchestrator.handlers.memory_intents import apply_forget_items

                    result = apply_forget_items(pending, ctx)
                elif action in _LOW_CONFIDENCE_CONFIRM_ACTIONS:
                    # NEW: confirmed low-confidence destructive action
                    # (shutdown_system / restart_system / log_off /
                    # empty_recycle_bin) -- reached the same way every
                    # other zero-arg action is, via SIMPLE_ACTIONS.
                    action_fn = system_tools.SIMPLE_ACTIONS.get(action)
                    if action_fn is None and action == "clear_notes":
                        action_fn = system_tools.clear_notes  # a handler, not a simple action
                    if action_fn is None:
                        result = "Sorry, I don't know how to do that anymore."
                        _log_action(db, "system_action", action, "fail")
                    else:
                        try:
                            result = action_fn()
                            _log_action(db, "system_action", action, "success")
                        except Exception as e:
                            print(f"[Core] Confirmed low-confidence action '{action}' raised: {e}")
                            result = "Sorry, I ran into a problem with that."
                            _log_action(db, "system_action", action, "fail")
                else:
                    result = "Sorry, I lost track of what I was confirming."
                _t_mark("tool_end")
                return _quick(ctx, result)
            if reply in _CONFIRM_NO_WORDS:
                confirm_state.pop("pending", None)
                _log_guarded_denial(pending)
                return _quick(ctx, "Okay, cancelled.")
            # Anything else: fall through to normal intent detection below
            # (user changed their mind / asked something unrelated) but
            # drop the stale pending confirmation so it can't fire later.
            _cancel_pending(confirm_state.pop("pending", None))

    intent, match = detect_intent(user_input)
    control_proposal = resolve_control_command(user_input or "", intent, match, caci_context)
    universal_proposal = None
    if control_proposal is not None:
        context_state["last_resolution"] = ResolutionResult(
            category=control_proposal.category,
            canonical_intent_candidate=control_proposal.intent,
            proposed_operation=control_proposal.operation,
            extracted_parameters=control_proposal.guard_arguments,
            certainty="high" if control_proposal.category is ResolutionCategory.NEW_INTENT else "medium",
            clarification_required=bool(control_proposal.clarification or control_proposal.unsupported_message),
            clarification_prompt=control_proposal.clarification or control_proposal.unsupported_message,
            reason="system/media adapter resolved from explicit wording and fresh typed state",
        ).to_dict()
        if control_proposal.unsupported_message:
            return _quick(ctx, control_proposal.unsupported_message)
        if control_proposal.clarification:
            return _quick(ctx, control_proposal.clarification)
        intent = control_proposal.intent
    else:
        universal_proposal = None
        _ENTITY_INTENTS = {
            "open_app", "close_app", "open_file", "open_url",
            "complete_todo", "delete_todo", "switch_to_application",
            "run_routine", "reminder_add", "calendar_create",
        }
        should_check_universal = (
            intent == "chat"
            or (intent in UNIVERSAL_CAPABILITIES and intent not in _INTENT_HANDLERS)
            or (
                intent in _ENTITY_INTENTS
                and bool(
                    _ORDINAL.search(user_input or "")
                    or re.search(
                        r"\b(?:wahi|us|that|this|same|folder|isko|isse|use|pehle|dusra|previous|nahi|actually|instead|routine)\b",
                        user_input or "",
                        re.I,
                    )
                )
            )
        )
        if should_check_universal:
            universal_proposal = resolve_universal_command(
                user_input or "", intent, match, caci_context, context_state, db=db
            )
        if universal_proposal is not None:
            context_state["last_resolution"] = ResolutionResult(
                category=universal_proposal.category,
                canonical_intent_candidate=universal_proposal.intent,
                proposed_operation=universal_proposal.operation,
                extracted_parameters=universal_proposal.guard_arguments,
                certainty="high" if universal_proposal.category is ResolutionCategory.NEW_INTENT else "medium",
                clarification_required=bool(universal_proposal.clarification or universal_proposal.unsupported_message),
                clarification_prompt=universal_proposal.clarification or universal_proposal.unsupported_message,
                reason=universal_proposal.reason or "universal CACI adapter resolved from session context",
            ).to_dict()
            emit_caci_diagnostic(
                "resolution",
                category=universal_proposal.category.value,
                intent=universal_proposal.intent,
                domain=universal_proposal.domain,
                clarification_reason=universal_proposal.clarification or universal_proposal.unsupported_message,
            )
            if universal_proposal.unsupported_message:
                return _quick(ctx, universal_proposal.unsupported_message)
            if universal_proposal.clarification:
                return _quick(ctx, universal_proposal.clarification)
            intent = universal_proposal.intent
        else:
            resolution = resolve_followup(user_input or "", caci_context, detected_intent=intent)
            context_state["last_resolution"] = resolution.to_dict()
            # Only short, unmistakable contextual fragments are intercepted here.
            # Resolved proposals never execute in the resolver; domain adapters and
            # this dispatcher still own validation, policy and tool execution.
            if intent == "chat" and resolution.clarification_required and len((user_input or "").split()) <= 8:
                return _quick(ctx, resolution.clarification_prompt or "Which item do you mean?")
    # Conversation state for follow-ups ("uska", "wahi dobara", "pehle wala"): what was asked and which route took it.
    # last_reply is filled in by _quick() / the chat path; last_entities is the existing recent_entities store.
    context_state["prev_intent"] = context_state.get("last_intent")
    context_state["prev_user_input"] = context_state.get("last_user_input")      # the same question twice in a row = "try again"
    context_state["last_route"] = "command"                                       # becomes "llm" below when the language model answers
    context_state["last_intent"] = intent
    context_state["last_user_input"] = user_input
    context_state["last_turn_at"] = time.time()
    # Learn how this user likes answers (one cached prompt line; see sara/core/style_profile.py)
    if intent == "chat" and getattr(Config, "STYLE_PROFILE_ENABLED", True) and db is not None:
        try:
            from sara.core.style_profile import StyleProfile

            _style = StyleProfile(db.get_preference, db.set_preference)
            # (barge-in is not used as a signal yet: last_interrupt_info() is never cleared, so it would be stale)
            _style.observe(user_input)
            if hasattr(brain, "set_style_line"):
                brain.set_style_line(_style.line())
        except Exception as _e:  # noqa: BLE001 -- style learning must never affect the reply
            logger.debug("style profile skipped: %s", _e)

    # ── Confirmation gate for the 4 irreversible actions ────────────────
    # E2E test 2026-10-30: a typed "shutdown the computer" (confidence 1.0)
    # really powered the PC off 10 s later -- the gate only asked when STT
    # confidence was low, so one clearly-heard misrecognition or a
    # sentence like the test's was enough. Now it always asks, unless
    # CONFIRM_DESTRUCTIVE_ACTIONS=False; low confidence keeps its wording.
    low_confidence = ctx["stt_confidence"] < _STT_CONFIDENCE_CONFIRM_THRESHOLD
    if intent in _LOW_CONFIDENCE_CONFIRM_ACTIONS and (
        low_confidence or getattr(Config, "CONFIRM_DESTRUCTIVE_ACTIONS", True)
    ):
        ctx["confirm_state"]["pending"] = {
            "action": intent,
            "target": None,
            "expires_at": time.time() + _CONFIRM_PENDING_TTL_S,
        }
        phrase = _LOW_CONFIDENCE_CONFIRM_PHRASES.get(intent, intent.replace("_", " "))
        if low_confidence:
            question = f"I didn't hear that too clearly -- are you sure you want to {phrase}?"
        else:
            question = f"Are you sure you want to {phrase}?"
        return _quick(ctx, f"{question} Say yes or cancel.")

    # Risk-tiered clarification (audit part 2, O9). Read-only and reversible commands (tiers 0-1) just run, even when
    # the transcript was shaky. A shaky transcript of an impactful command (tier 2: close an app, lock the PC, press a
    # key, delete a to-do ...) is read back first. Destructive ones (tier 3) were handled by the gate above.
    if (
        intent != "chat"
        and low_confidence
        and intent not in _LOW_CONFIDENCE_CONFIRM_ACTIONS
        and getattr(Config, "SMART_CONFIRM_ENABLED", True)
        and _intent_tier(intent) >= 2
    ):
        ctx["confirm_state"]["pending"] = {
            "action": "readback",
            "target": user_input,
            "expires_at": time.time() + _CONFIRM_PENDING_TTL_S,
        }
        return _quick(ctx, f'Did you say "{user_input}"? Say yes or cancel.')

    if cancel_event.is_set():
        return ""

    # Compound commands ("open notepad and then search for python tutorials"):
    # the fast regex route matches ONE half and silently drops the other
    # (E2E audit 2026-10-30: Notepad was never opened). With an explicit
    # sequencing cue, let the planner have the whole sentence first; when it
    # yields no plan the single-action path below runs exactly as before.
    if intent != "chat":
        parts = _split_compound(user_input)
        if parts is not None:
            replies = []
            for part in parts:
                replies.append(
                    _handle_command(
                        part, brain, tts, ears, db, reminders, vision, ui_update, volume_state,
                        notes_memory=notes_memory, playback_state=playback_state,
                        confirm_state=confirm_state, context_state=context_state,
                        stt_confidence=stt_confidence, session_control=session_control,
                    )
                )
                if cancel_event.is_set() or confirm_state.get("pending") or session_control.get("action"):
                    break
            return " ".join(r for r in replies if r)
        if _SEQUENCE_CUE_RE.search(user_input or ""):
            compound_reply = _try_compound_plan(user_input, brain, ctx, cancel_event)
            if compound_reply is not None:
                return compound_reply

    if control_proposal is not None:
        _t_annotate(route="caci_system_media", intent=intent)
        _t_mark("route_done")
        blocked = _guard_check(
            intent,
            _ORIGIN_USER_DIRECT,
            args=control_proposal.guard_arguments,
            text=user_input or "",
        )
        if blocked is not None:
            return _guard_reply(ctx, blocked)
        if cancel_event.is_set():
            return ""
        _t_mark("tool_start")
        capability = SYSTEM_MEDIA_CAPABILITIES.get(intent)
        capabilities = capability.operations if capability is not None else ()
        try:
            result = execute_tracked(
                ctx,
                intent,
                lambda: execute_control(ctx, control_proposal),
                domain=control_proposal.domain,
                target=control_proposal.target,
                operation=control_proposal.operation,
                validated_parameters=dict(control_proposal.parameters),
                modification_capabilities=capabilities,
                cancel_check=cancel_event.is_set,
            )
        except Exception as exc:
            logger.warning("system/media action failed (%s)", type(exc).__name__)
            _log_action(db, "system_action", intent, "fail")
            return _quick(ctx, "Sorry, the system control operation failed.")
        _t_mark("tool_end")
        if cancel_event.is_set():
            return ""
        reply = _quick(ctx, str(result))
        _log_action(db, "system_action", intent, action_log_outcome(ctx))
        if hasattr(brain, "record_exchange"):
            brain.record_exchange(user_input, reply)
        return reply

    if universal_proposal is not None and not (universal_proposal.domain == "conversation" and universal_proposal.intent == "chat"):
        _t_annotate(route="caci_universal", intent=intent)
        _t_mark("route_done")
        blocked = _guard_check(
            intent,
            _ORIGIN_USER_DIRECT,
            args=universal_proposal.guard_arguments,
            text=user_input or "",
        )
        if blocked is not None:
            return _guard_reply(ctx, blocked)
        if cancel_event.is_set():
            return ""
        _t_mark("tool_start")
        capability = UNIVERSAL_CAPABILITIES.get(intent)
        capabilities = capability.operations if capability is not None else ()
        try:
            result = execute_tracked(
                ctx,
                intent,
                lambda: execute_universal(ctx, universal_proposal),
                domain=universal_proposal.domain,
                target=universal_proposal.target,
                operation=universal_proposal.operation,
                validated_parameters=dict(universal_proposal.parameters),
                modification_capabilities=capabilities,
                cancel_check=cancel_event.is_set,
            )
        except Exception as exc:
            logger.warning("universal action failed (%s)", type(exc).__name__)
            _log_action(db, "universal_action", intent, "fail")
            return _quick(ctx, "Sorry, the operation failed.")
        _t_mark("tool_end")
        if cancel_event.is_set():
            return ""
        reply = _quick(ctx, str(result))
        _log_action(db, "universal_action", intent, action_log_outcome(ctx))
        emit_caci_diagnostic(
            "execution",
            intent=intent,
            domain=universal_proposal.domain,
            status=action_log_outcome(ctx),
        )
        if hasattr(brain, "record_exchange"):
            brain.record_exchange(user_input, reply)
        return reply

    handler = _INTENT_HANDLERS.get(intent)
    if handler is not None:
        _t_annotate(route="regex", intent=intent)
        _t_mark("route_done")
        blocked = _guard_check(intent, _ORIGIN_USER_DIRECT, match=match, text=user_input)
        if blocked is not None:
            return _guard_reply(ctx, blocked)
        _t_mark("tool_start")
        try:
            result = execute_tracked(
                ctx, intent, lambda: handler(match, ctx), cancel_check=cancel_event.is_set
            )
        except Exception as e:
            # A single bad handler (built-in or a sara/skills/ plugin) must
            # never be allowed to propagate up into run_sara_logic()'s
            # outer try/except, which treats any escaped exception as
            # fatal and exits the ENTIRE main voice loop thread. One
            # failed command should just be one failed command.
            print(f"[Core] Handler for intent '{intent}' raised: {e}")
            result = _quick(
                ctx, "Sorry, I ran into a problem with that. Let's try something else."
            )
            # AUDIT LOG (NEW): handler raised -- one "fail" entry for this
            # intent/skill. See this module's docstring for why this is
            # one of the two dispatch chokepoints action_log is written from.
            _log_action(db, "intent", intent, "fail")
            return result
        _t_mark("tool_end")
        if cancel_event.is_set():
            return ""
        if result is not None:
            if isinstance(result, _LikelyMisfireReply):
                # LIKELY-MISFIRE RETRY (NEW): the fast-path regex matched
                # something, but the handler itself doesn't trust what it
                # captured (see _LikelyMisfireReply) -- give the smarter
                # LLM tool router ONE genuine second attempt at the SAME
                # original user_input before accepting this as the final
                # answer. Gated on this exact signal ONLY, so a normal
                # success or a genuine/expected failure (neither of
                # which is ever wrapped as _LikelyMisfireReply) pays
                # zero added latency or LLM calls -- exactly as before
                # this feature existed.
                retried_result = _retry_via_tool_router(user_input, ctx, brain)
                if retried_result is not None:
                    # Second opinion actually resolved something -- use
                    # it. If it didn't (None), `result` still holds the
                    # original handler's clarifying message, so the user
                    # never ends up with silence or a worse experience.
                    result = retried_result
            # Only a typed activity outcome is logged as success/failure;
            # legacy string-only results remain explicitly unverified.
            _log_action(db, "intent", intent, action_log_outcome(ctx))
            # HISTORY FIX (NEW): fast-path intent handlers used to never
            # reach SaraLLM's conversation history -- only the plain-chat
            # path at the bottom of this function did. That left the LLM
            # with zero memory this turn happened, so a follow-up like
            # "cancel that" right after a fast-path handler ran would fail.
            # brain.record_exchange() is a no-op-safe public wrapper (see
            # engine.py) around the same _append_history() the plain-chat
            # path already uses, so this reuses its existing dedup logic
            # rather than introducing a second, divergent history mechanism.
            brain.record_exchange(user_input, result)
            return result
        # AUDIT LOG (NEW): handler explicitly declined (returned None,
        # e.g. "if not match: return None") -- one "skipped" entry, then
        # fall through to the next dispatch stage exactly as before.
        _log_action(db, "intent", intent, "skipped")

    if intent in system_tools.SIMPLE_ACTIONS:
        _t_annotate(route="regex", intent=intent)
        _t_mark("route_done")
        blocked = _guard_check(intent, _ORIGIN_USER_DIRECT, text=user_input)
        if blocked is not None:
            return _guard_reply(ctx, blocked)
        _t_mark("tool_start")
        try:
            _action = system_tools.SIMPLE_ACTIONS[intent]
            if intent == "play_pause_media":
                # "pause music" must pause, "play music" must resume: never one blind toggle.
                _action = system_tools.media_action_for(user_input)
            _action_result = execute_tracked(
                ctx, intent, _action, cancel_check=cancel_event.is_set
            )
            result = _quick(ctx, _action_result)
            _t_mark("tool_end")
            # AUDIT LOG (NEW): zero-arg system action executed successfully.
            _log_action(db, "system_action", intent, action_log_outcome(ctx))
            # HISTORY FIX (NEW): same gap as the fast-path handler block
            # above -- a zero-arg system action (lock_pc, mute, ...) never
            # made it into SaraLLM's history before. See that block's
            # comment for the full rationale.
            brain.record_exchange(user_input, result)
            return result
        except Exception as e:
            print(f"[Core] SIMPLE_ACTIONS['{intent}'] raised: {e}")
            # AUDIT LOG (NEW): zero-arg system action raised.
            _log_action(db, "system_action", intent, "fail")
            return _quick(
                ctx, "Sorry, I ran into a problem with that. Let's try something else."
            )

    # ── LLM routing: ONE stage at most (LATENCY FIX) ────────────────────
    # These two blocks used to be independent `if`s, so a "chat"-intent
    # message could pay for the planner LLM call AND the tool-router LLM
    # call AND the final chat LLM call -- three sequential round-trips for
    # a single turn. _route_chat_message() (defined above this function)
    # is a pure, LLM-free string heuristic that now picks exactly one of
    # them up front, so the worst case is 2 calls and a plain
    # conversational message costs just 1.
    #
    # Both branches below keep their original bodies verbatim, including
    # their defensive try/except -- a failure in either degrades to the
    # plain-chat answer at the bottom of this function, never to an error
    # shown to the user, and never to an exception escaping into
    # run_sara_logic()'s fatal outer handler.
    #
    # CONTEXT INJECTION (NEW): context_hint is declared here, OUTSIDE the
    # `if intent == "chat":` block below, so it's always defined by the
    # time the generate_response_stream() call at the bottom of this
    # function is reached -- that call is NOT itself gated on
    # intent == "chat" (any unmatched intent can fall through to it), so
    # leaving context_hint undefined for a non-chat intent would risk a
    # NameError instead of the intended "no hint" no-op.
    context_hint = None
    _tm_start = time.perf_counter()  # per-step timing for the [Timing] log line below
    if intent == "chat":
        if (
            universal_proposal is not None
            and universal_proposal.domain == "conversation"
            and universal_proposal.intent == "chat"
        ):
            chat_route = "chat"
            refine_instruction = universal_proposal.parameters.get("instruction", "")
            prior = universal_proposal.parameters.get("prior_reply", "")
            context_hint = f"(Refinement instruction: {refine_instruction})\n(Prior answer context: {prior})"
            _tm_route = time.perf_counter()
        else:
            chat_route, context_hint = _route_chat_message(user_input, context_state)
            _tm_route = time.perf_counter()

        if chat_route == "plan":
            _t_annotate(route="planner", intent=intent)
            _t_mark("route_done")
            # try_plan_and_execute() NEVER raises (see its own docstring);
            # this try/except is a second, redundant safety net purely so a
            # hypothetical future bug in that contract can never escalate
            # into killing the whole voice loop thread.
            try:
                allowed_apps = frozenset(getattr(Config, "APP_LAUNCH_ALLOWLIST", []))
                _t_mark("tool_start")
                plan_outcome = try_plan_and_execute(
                    user_input,
                    brain.model_name,
                    _build_plan_dispatch_fn(ctx),
                    Config,
                    allowed_apps=allowed_apps,
                )
                _t_mark("tool_end")
                if cancel_event.is_set():
                    return ""
                if plan_outcome is not None:
                    # SAFETY GATE (NEW): a plan step that hit a risky/
                    # destructive action (see PlanStepRequiresConfirmation
                    # in sara.core.planning.executor) aborts the plan and
                    # encodes the confirmation request in abort_reason --
                    # arm the SAME confirm_state/_CONFIRM_YES_WORDS
                    # mechanism _handle_command()'s single-command path
                    # already uses (see the "Pending destructive-action
                    # confirmation" block above), instead of speaking
                    # plan_outcome's normal final_message, which would
                    # misleadingly say the step just "couldn't complete."
                    plan_abort_reason = plan_outcome.abort_reason or ""
                    if plan_outcome.aborted and plan_abort_reason.startswith(
                        "CONFIRMATION_REQUIRED::"
                    ):
                        _, confirm_action, confirm_target, confirm_prompt = (
                            plan_abort_reason.split("::", 3)
                        )
                        armed = ctx["confirm_state"].get("pending")
                        if not (
                            confirm_action == "guarded_tool"
                            and isinstance(armed, dict)
                            and armed.get("action") == "guarded_tool"
                        ):
                            _arm_pending(ctx, {
                                "action": confirm_action,
                                "target": confirm_target or None,
                                "expires_at": time.time() + _CONFIRM_PENDING_TTL_S,
                            })
                        plan_result = _quick(ctx, confirm_prompt)
                        brain.record_exchange(user_input, plan_result)
                        return plan_result
                    plan_result = _quick(ctx, plan_outcome.final_message)
                    # HISTORY FIX (NEW): a completed multi-step plan never
                    # reached SaraLLM's history before -- see the fast-path
                    # handler block above for the full rationale. Recorded
                    # against the ORIGINAL user_input (not any intermediate
                    # per-step text the planner may have used internally),
                    # since that's what a follow-up turn will actually be
                    # replying to.
                    brain.record_exchange(user_input, plan_result)
                    return plan_result
            except Exception as e:  # noqa: BLE001 -- absolute safety net
                print(f"[Planning] Multi-step plan attempt failed unexpectedly: {e}")
            # NOTE: no longer falls through to the tool-router. The router
            # already judged this message multi-action; re-asking a second
            # LLM to squeeze it into one tool was both slow and usually
            # wrong (it could only ever execute the first action). Plain
            # chat is the correct, cheaper fallback.

        elif chat_route == "tool":
            try:
                resolved = resolve_tool_call(user_input, brain.model_name)
                tool_name = resolved.get("name")
                tool_args = resolved.get("arguments", {})
                mapped_intent = TOOL_NAME_TO_INTENT.get(tool_name)
                if mapped_intent:
                    _t_annotate(route="tool_router", intent=mapped_intent)
                    _t_mark("route_done")
                    fake_match = build_fake_match(tool_name, tool_args)
                    tool_handler = _INTENT_HANDLERS.get(mapped_intent)
                    if tool_handler is not None:
                        blocked = _guard_check(
                            mapped_intent, _ORIGIN_LLM_TOOL, args=tool_args, tool_name=tool_name
                        )
                        if blocked is not None:
                            return _guard_reply(ctx, blocked)
                        _t_mark("tool_start")
                        control_proposal = proposal_from_tool_call(mapped_intent, tool_args)
                        capability = SYSTEM_MEDIA_CAPABILITIES.get(mapped_intent)
                        tool_result = execute_tracked(
                            ctx,
                            mapped_intent,
                            (lambda: execute_control(ctx, control_proposal))
                            if control_proposal is not None
                            else (lambda: tool_handler(fake_match, ctx)),
                            domain=control_proposal.domain if control_proposal is not None else None,
                            target=control_proposal.target if control_proposal is not None else None,
                            operation=control_proposal.operation if control_proposal is not None else None,
                            validated_parameters=tool_args,
                            modification_capabilities=capability.operations if capability is not None else (),
                            cancel_check=cancel_event.is_set,
                        )
                        _t_mark("tool_end")
                        if cancel_event.is_set():
                            return ""
                        if tool_result is not None:
                            # HISTORY FIX (NEW): a resolved single-tool
                            # result never reached SaraLLM's history before
                            # -- see the fast-path handler block above for
                            # the full rationale. Recorded against the
                            # ORIGINAL user_input the user actually said,
                            # not the synthetic fake_match built from the
                            # tool-router's parsed arguments, so a later
                            # "that"/"it" follow-up resolves against what
                            # the user is actually referring back to.
                            brain.record_exchange(user_input, tool_result)
                            return tool_result
            except Exception as e:
                print(f"[ToolRouter] resolution failed: {e}")

        # chat_route == "chat": both LLM routing stages deliberately
        # skipped -- straight to the single generation call below.

    # ── Self-learning fallback log ───────────────────────────────────────
    # Reached only when the fast-path regex matcher, the multi-step
    # planner, AND the single-tool LLM resolver all failed to route this
    # to a real tool -- i.e. it's about to be answered as plain chat.
    # Logging it here (rather than at the top the moment detect_intent()
    # returns "chat") means a query the planner or tool-router DID
    # manage to resolve via the LLM never shows up as a "miss" -- only
    # genuinely unhandled input does, which is what's actually useful to
    # review later for new _INTENT_PATTERNS/_INTENT_GATES entries.
    if intent == "chat":
        log_unmatched(user_input)

    if cancel_event.is_set():
        return ""

    # RAG FOLLOW-UP CONTEXT (NEW): only for a plain chat message with no
    # context_hint already set from elsewhere -- a cheap, best-effort
    # lookup against long-term memory so the LLM can be reminded of
    # something the user explicitly told Sara before. Never allowed to
    # break or slow down the turn: any failure just leaves context_hint
    # as None, exactly as before this change.
    # The brain already searches long-term memory for every non-trivial chat turn (generate_response_stream), so a
    # second search here only repeated the same memory in the prompt and cost an extra embedding call (~0.3 s).
    if intent == "chat" and chat_route == "chat" and not context_hint and getattr(brain, "_memory", None) is None:
        try:
            rag = ctx.get("notes_memory")
            if rag is not None and _HAS_RAG:
                hits = rag.search(user_input, top_k=1, min_similarity=0.55)
                if hits:
                    try:
                        from sara.core.security.untrusted import drop_flagged_hits, wrap_untrusted

                        hits = drop_flagged_hits(hits, "memory")
                        note_text = wrap_untrusted(hits[0].text, "memory") if hits else ""
                    except Exception:
                        note_text = hits[0].text
                    if note_text:
                        context_hint = f"(Relevant past note: {note_text})"
        except Exception as e:
            print(f"[RAG] follow-up context lookup failed (continuing): {e}")

    if intent == "chat":
        # E2E 2026-10-30: every chat turn showed route_ms 2.06 s in the real
        # app but ~0.3 s in a quiet test. Where it goes is unknown from here,
        # so each chat turn logs it: route decision / planner / tool-router /
        # memory lookup, in ms.
        _tm_end = time.perf_counter()
        _tm_r = locals().get("_tm_route", _tm_start)
        logger.info(
            "[Timing] chat route=%s decide=%.0fms later_steps=%.0fms total_before_llm=%.0fms",
            chat_route, (_tm_r - _tm_start) * 1000, (_tm_end - _tm_r) * 1000,
            (_tm_end - _tm_start) * 1000,
        )
    _t_annotate(route="llm", intent=intent)
    _t_mark("route_done")
    ui_update("status", "thinking")
    _match_reply_language(brain, user_input, context_state)
    context_state["last_route"] = "llm"
    # Part 3 / P7: a stable knowledge question that was answered before is answered from the cache (still spoken through the TTS).
    # Only a plain chat turn with no memory / grounding / reference hint is eligible; see sara/core/response_cache.py for the rules.
    _rc = _rc_scope = None
    if intent == "chat" and chat_route == "chat" and not context_hint and getattr(Config, "RESPONSE_CACHE_ENABLED", True):
        try:
            from sara.core import response_cache as _rcm

            if _rcm.is_cacheable_question(user_input):
                _rc = _rcm.shared_cache(
                    Config.DB_PATH, float(getattr(Config, "RESPONSE_CACHE_TTL_DAYS", 7.0)),
                    int(getattr(Config, "RESPONSE_CACHE_MAX_ENTRIES", 500)),
                )
                _rc_scope = _rcm.scope_of(brain)
                _cached = None if context_state.get("prev_user_input") == user_input else _rc.get(user_input, *_rc_scope)   # asked again -> a fresh answer
                if _cached:
                    logger.info("[Cache] answered from the response cache")
                    ui_update("status", "speaking")
                    sentences = tts.speak_stream(
                        # sentence by sentence, like the model's stream, so the TTS starts on the first sentence
                        iter(re.findall(r"[^.!?\n]+[.!?]*\s*", _cached) or [_cached]),
                        on_first_chunk=lambda: ui_update("status", "speaking"),
                        on_chunk=lambda s: ui_update("transcript_chunk", "sara", s),
                    )
                    context_state["last_reply"] = " ".join(sentences)
                    return " ".join(sentences)
        except Exception as _c:  # noqa: BLE001 -- the cache is an optimisation; the normal answer follows
            logger.debug("response cache skipped: %s", _c)
            _rc = None
    _rc_clean = _rc is not None      # the only hints allowed on a cached turn are tone hints (mood / time of day), never content
    try:
        mood_mix_hint = _build_turn_mood_mix_hint(user_input, context_state)
        if mood_mix_hint:
            context_hint = f"{context_hint} {mood_mix_hint}" if context_hint else mood_mix_hint
        if intent == "chat" and getattr(Config, "GROUNDING_ENABLED", True):
            try:
                from sara.core.grounding import ground, needs_grounding

                if needs_grounding(user_input):
                    from sara.tools import web as web_tools

                    block = ground(user_input, web_tools.search_web, float(getattr(Config, "GROUNDING_TIMEOUT_S", 4.0)))
                    if block:
                        _rc_clean = False
                        context_hint = (context_hint + chr(10) + block) if context_hint else block
            except Exception as _g:  # noqa: BLE001 -- grounding is optional; the normal answer still goes out
                print(f"[Grounding] skipped: {_g}")
        stream = brain.generate_response_stream(user_input, reference_context=context_hint)
        if getattr(Config, "REPLY_GUARDRAILS_ENABLED", True):
            from sara.core.llm.guardrails import guard_stream

            _latin_user = not re.search("[ऀ-ॿ]", user_input or "") and context_state.get("turn_lang_mode") == "auto"
            stream = guard_stream(
                stream,
                user_input,
                expect_latin=_latin_user,
                regenerate=lambda: brain.generate_response_stream(
                    user_input + " (Reply in Roman script only: English or Hinglish, no Devanagari.)",
                    reference_context=context_hint,
                ),
            )
        sentences = tts.speak_stream(
            stream,
            on_first_chunk=lambda: ui_update("status", "speaking"),
            on_chunk=lambda s: ui_update("transcript_chunk", "sara", s),
        )
        context_state["last_reply"] = " ".join(sentences)
        if _rc_clean and not cancel_event.is_set():
            try:
                _rc.put(user_input, context_state["last_reply"], *_rc_scope)
            except Exception as _c:  # noqa: BLE001
                logger.debug("response cache store skipped: %s", _c)
        return " ".join(sentences)
    except Exception as e:
        print(f"[Error] LLM stream failed: {e}")
        return _quick(
            ctx, "Sorry, I had trouble responding to that. Could you try again?"
        )
