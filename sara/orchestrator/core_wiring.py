"""
sara.orchestrator.core_wiring
build_core_objects() constructs every subsystem (LLM, TTS, STT, DB,
reminders, vision) at startup; _WakeWatcher + run_sara_logic() are the
main always-on conversation loop.
"""
from sara.orchestrator.state import STATE_LOCK, TURN_STATE, VOICE_SESSION_CANCEL
from .lazy import _debug_log, _Lazy
from .state import LanguageState, AssistantState
from .ui_bridge import _UICoalescer
from .tts_worker import TTSWorker
from sara.core.diag import swallowed

try:
    from sara.core.telemetry import (
        begin_turn as _t_begin,
        end_turn as _t_end,
        mark_pending as _t_pending,
    )
except Exception as _telemetry_import_error:  # optional: fall back to no-ops
    # D67: say so. This fallback is SILENT, and a silent degradation here
    # means every voice turn is discarded with no error anywhere -- the
    # recorder is simply not there. Telemetry is genuinely optional, so the
    # fallback itself is right; printing nothing is not.
    #
    # This is the last unexplained candidate for the 05:54 session writing
    # ZERO voice rows while reporting no errors. Everything else was
    # eliminated by measurement: tracing was ON (the saved preference reads
    # '1'), the code path from listen() to _t_begin to _t_end has no early
    # exit, the store never reported "persistence disabled", retention is
    # clamped to >= 1 day so pruning cannot remove fresh rows, and
    # _sweep()/_flush_at_exit() were both verified to persist a tool-only
    # turn (no tts_done) at t+23s. If the import is fine, this line costs
    # one grep; if it is not, it names the cause on the next boot.
    print(
        "[Telemetry] UNAVAILABLE -- voice turns will NOT be recorded this "
        f"session: {type(_telemetry_import_error).__name__}: "
        f"{_telemetry_import_error}"
    )

    def _t_begin(*args, **kwargs) -> str:
        return ""

    def _t_end(*args, **kwargs) -> None:
        return None

    def _t_pending(*args, **kwargs) -> None:
        return None
from .db_writer import AsyncDBWriter
from .history import _apply_saved_preferences, _finish_brain_setup
from .intent_handlers import _handle_command
from .network_utils import _shutdown_network_executor
from .proactive import ActivityTracker, ProactiveEngine
from .supervisor import ThreadSupervisor, get_notification_watcher_if_any
from ._constants import (
    _MAX_EMPTY_RETRIES,
    _EMPTY_RETRY_GRACE_S,
    _IDLE_SLEEP_TIMEOUT_S,
    _WAKE_POLL_INTERVAL_S,
    _WAKE_WAIT_TIMEOUT_S,
    _DEBUG,
    _POST_TTS_SETTLE_WITH_AEC_S,
    _THREAD_ERROR_BACKOFF_S,
)

import time
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from typing import Any, NamedTuple, Optional

# FALLBACK-DISCLOSURE FIX: spoken once per wake session, the first turn
# SaraLLM.used_fallback_last_turn() flips True/False (see run_sara_logic
# below) -- so a sudden drop (or return) in answer quality is legible
# instead of feeling like a random glitch. Keyed the same way as
# engine.py's own message dicts (english/hindi/hinglish), picked via
# brain.get_language() so the disclosure matches whatever language the
# turn itself was already in.
_FALLBACK_DISCLOSURE_MESSAGES = {
    "english": "Quick heads up — I'm running on my lighter local brain right now, so I might be a bit slower on the uptake.",
    "hindi": "Ek baat bata doon — abhi main apne chhote, local brain pe chal raha hoon, jawab thode simple ho sakte hain.",
    "hinglish": "Quick heads up yaar — abhi main apne lighter local brain pe chal raha hoon, thoda different lag sakta hoon.",
}

_FALLBACK_RECOVERY_MESSAGES = {
    "english": "And I'm back on my full brain now — should be sharper again.",
    "hindi": "Aur haan, ab main wapas apne poore brain pe aa gaya hoon.",
    "hinglish": "Aur ab main wapas apne full brain pe aa gaya hoon.",
}

from health_check import run_startup_diagnostics

from config import Config
from sara.core.llm import SaraLLM

from sara.audio.tts import TextToSpeech
from sara.audio.stt import SpeechToText
from sara.core.memory import PreferencesDB
from sara.core.memory_consolidation import start_memory_consolidation   # ← NEW
from sara.tools.reminders import ReminderManager, play_alarm_beep
from sara.tools.reminder_composer import ReminderComposer
from sara.tools.reminder_evidence import ReminderContextBuilder
from sara.tools.vision import VisionAssistant

# PRODUCTION-AUDIT ADDITION (Phase 2): long-term memory (RAG) and the
# LLM tool-calling fallback are both optional, additive features — if
# either module fails to import for any reason (e.g. numpy missing),
# the whole app must still start exactly as before, just without that
# one feature. Both are re-checked as None/False below wherever used.
try:
    from sara.core.rag import LongTermMemory

    _HAS_RAG = True
except Exception as _rag_import_err:  # noqa: BLE001
    LongTermMemory = None
    _HAS_RAG = False
    print(
        f"[Core] sara.core.rag unavailable, long-term memory disabled: {_rag_import_err}"
    )

try:
    from sara.core.tool_router import (
        resolve_tool_call,
        build_fake_match,
        TOOL_NAME_TO_INTENT,
        has_probable_tool_intent,
    )

    _HAS_TOOL_ROUTER = True
except Exception as _tool_router_import_err:  # noqa: BLE001
    resolve_tool_call = None
    build_fake_match = None
    TOOL_NAME_TO_INTENT = {}
    has_probable_tool_intent = lambda _t: False
    _HAS_TOOL_ROUTER = False
    print(
        f"[Core] sara.core.tool_router unavailable, LLM tool-calling fallback "
        f"disabled: {_tool_router_import_err}"
    )

# ----------------------------------------------------------------------------
# Logging
# ----------------------------------------------------------------------------

logger = logging.getLogger("sara.core_logic")

# ----------------------------------------------------------------------------
# Constants
# ----------------------------------------------------------------------------






class CoreObjects(NamedTuple):
    """
    Named return value of build_core_objects().

    Ye pehle plain positional tuple tha. Ab NamedTuple hai taaki har field
    naam se access ho (co.brain, co.confirm_state) aur order-mismatch se
    silent bug na bane. NamedTuple isliye (dataclass nahi) kyunki ye abhi
    bhi ek real tuple hai — indexing/iteration wala purana behavior intact
    rehta hai.

    confirm/volume/playback/context_state: CROSS-MODALITY FIX -- ye 4 dicts
    ab yahan ek hi baar bante hain aur GUI path (Api) + voice loop
    (run_sara_logic) dono ko SAME instance milta hai, bilkul waise hi jaise
    lang_state/assistant_state ke saath pehle se hota aa raha hai. Pehle
    dono side apni-apni copy banate the, isliye voice se bola gaya
    "close explorer" GUI mein type kiye "yes" se confirm nahi hota tha.
    """
    brain: Any
    tts: Any
    ears: Any
    db: Any
    vision: Any
    reminders: Any
    db_writer: Any
    lang_state: Any
    assistant_state: Any
    notes_memory: Any
    confirm_state: dict
    volume_state: dict
    playback_state: dict
    context_state: dict
    reminder_composer: Any = None


def build_core_objects(ui_update):
    """
    Returns: CoreObjects (see above) -- named fields, not a raw tuple.

    v8 (NEW UI WIRING): also constructs the shared AssistantState used
    by the Home page's Pause/Resume Listening control, restoring its
    initial value from the "assistant_active" preference (defaults to
    active/True if never saved before).
    """
    ui_update("boot_progress", "Running startup diagnostics...", 3)
    run_startup_diagnostics(ui_update)

    ui_update("boot_progress", "Initializing audio engine...", 10)

    from sara.audio.aec import AECProcessor

    aec = None
    if getattr(Config, "AEC_ENABLED", True):
        try:
            aec = AECProcessor()
        except Exception as e:
            print(
                f"[Core] AECProcessor construction failed, continuing without AEC: {e}"
            )
            aec = None

    ui_update("boot_progress", "Starting voice engine...", 20)

    initialized = {}
    init_futures = {}
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="sara-init") as pool:
        # audio_level: GUI orb's live level meter (js/home.js 'ev:audio_level').
        # Both callbacks are called from a dedicated background thread inside
        # the audio engine itself (never the real-time mic/output callback),
        # so calling straight into ui_update() here is safe.
        init_futures["voice"] = pool.submit(
            TextToSpeech,
            aec=aec,
            on_audio_level=lambda lvl: ui_update("audio_level", "tts", lvl),
        )
        init_futures["ears"] = pool.submit(
            SpeechToText,
            aec=aec,
            on_audio_level=lambda lvl: ui_update("audio_level", "mic", lvl),
        )
        init_futures["db"] = pool.submit(PreferencesDB)
        init_errors = []
        for name, future in init_futures.items():
            try:
                initialized[name] = future.result()
            except Exception as init_error:
                init_errors.append((name, init_error))

    if init_errors:
        # All constructors have now settled because the pool context was
        # exited. Close every peer that completed successfully before
        # propagating the original initialization failure.
        for name, method in (("ears", "close"), ("voice", "shutdown"), ("db", "close")):
            resource = initialized.get(name)
            close = getattr(resource, method, None) if resource is not None else None
            if not callable(close):
                continue
            try:
                close()
            except Exception as cleanup_error:
                logger.warning(
                    "Startup cleanup for %s failed (%s)",
                    name,
                    type(cleanup_error).__name__,
                )
        if aec is not None:
            try:
                aec.close()
            except Exception as cleanup_error:
                logger.warning(
                    "Startup cleanup for AEC failed (%s)",
                    type(cleanup_error).__name__,
                )
        name, init_error = init_errors[0]
        logger.error(
            "Startup initialization failed for %s (%s)",
            name,
            type(init_error).__name__,
        )
        raise init_error

    voice = initialized["voice"]
    ears = initialized["ears"]
    db = initialized["db"]

    ui_update("boot_progress", "Voice engine ready...", 45)

    restored_mode, restored_lang = _apply_saved_preferences(db, ears)
    lang_state = LanguageState(initial_lang=restored_lang)
    if restored_mode == "manual":
        lang_state.set_manual(restored_lang)

    # v8 NEW UI WIRING: restore the assistant pause/resume state saved
    # by a previous session (default: active/listening).
    try:
        _saved_active = db.get_preference("assistant_active")
        initial_active = True if _saved_active is None else (_saved_active == "1")
    except Exception as e:
        print(f"[Warning] Could not restore assistant_active preference: {e}")
        initial_active = True
    assistant_state = AssistantState(initial_active=initial_active)

    # CROSS-MODALITY FIX: ye 4 session-state dicts yahan, lang_state/
    # assistant_state ke saath hi bante hain -- ek hi instance jo aage
    # Api(...) aur run_sara_logic(...) dono ko pass hota hai. Pehle dono
    # apni local copy banate the (core.py __init__ aur run_sara_logic ke
    # andar), jiski wajah se voice<->GUI ke beech confirm/mute/playback/
    # follow-up context kabhi share hi nahi hota tha.
    confirm_state: dict = {}
    volume_state: dict = {}
    playback_state: dict = {}
    context_state: dict = {}

    ui_update("boot_progress", "Restoring preferences...", 58)

    tts = TTSWorker(voice, ears, db)
    db_writer = AsyncDBWriter(db)

    ui_update("boot_progress", "Starting core services...", 68)

    # BUGFIX (Bug 1 — RAG memory never reached the chat brain): built here,
    # BEFORE _make_brain is defined/wrapped in _Lazy(...) below. This
    # ordering is required, not cosmetic: _Lazy starts a background thread
    # and calls its factory (_make_brain) IMMEDIATELY inside __init__ (see
    # sara/orchestrator/lazy.py) — not on first access, despite the name —
    # so notes_memory must already exist before that thread can possibly
    # run, or _make_brain's closure could read it before assignment.
    notes_memory = LongTermMemory() if _HAS_RAG else None

    def _make_brain():
        # BUGFIX (Bug 1): pass the SAME notes_memory instance used by the
        # voice-intent path (ctx["notes_memory"], see run_sara_logic below)
        # into the brain, so a memory saved via one path is recallable via
        # the other instead of each path silently keeping its own store.
        b = SaraLLM(memory=notes_memory)
        _finish_brain_setup(db, b)
        ui_update("boot_progress", "AI brain ready...", 88)
        return b

    brain = _Lazy(_make_brain)
    vision = _Lazy(VisionAssistant)

    def _deliver(
        text,  # str, or a callable returning str (resolved after the beep)
        *,
        beep: bool = False,
        speak: bool = True,
        transcript: bool = True,
        icon: str = "ti-bell-ringing",
        color: str = "#fbbf24",
        trigger: str = "reminder_due",
        reason: str = "",
    ) -> None:
        # Single delivery path for reminder speech: one final text goes to the
        # alarm beep (optional), TTS, transcript, notification and proactive_log.
        if speak:
            ui_update("status", "speaking")
            if beep:
                try:
                    play_alarm_beep(repetitions=3)
                except Exception as e:
                    print(f"[Warning] alarm beep failed: {e}")
        if callable(text):
            # Wording may still be generating while the beep plays.
            text = text()
        if speak:
            try:
                tts.speak(text, fast=True)
            except Exception as e:
                print(f"[Warning] reminder speech failed: {e}")
        if transcript:
            ui_update("transcript", "sara", f"\U0001f514 {text}")
        ui_update("notification", icon, color, text)
        if reason:
            _log_reminder_event(trigger, text, reason)

    def _on_reminder(msg: str) -> None:
        _deliver(
            f"Reminder: {msg}",
            beep=True,
            reason=f'Your reminder "{msg}" came due.',
        )

    class _BrainBreaker:
        # Lets short reminder generations share chat's primary-backend breaker.
        def active(self) -> bool:
            return bool(brain.primary_breaker_active())

        def record(self, ok: bool) -> None:
            brain.note_primary_result(ok)

        def trip_for(self, seconds: float) -> None:
            brain.trip_primary_for(seconds)

    def _reminder_breaker():
        # Only once the brain is built, so a reminder never waits for it.
        try:
            if brain._ready.is_set() and brain._error is None:
                return _BrainBreaker()
        except Exception as _exc:
            swallowed(logger, "core_wiring._reminder_breaker:353", _exc)
        return None

    def _reminder_notes_search(query, top_k, min_similarity):
        return notes_memory.search(
            query, top_k=top_k, min_similarity=min_similarity, source_prefix="notes:"
        )

    _context_builder = ReminderContextBuilder(
        notes_search=_reminder_notes_search if notes_memory is not None else None,
        recent_messages=db.get_recent_messages,
        recent_actions=db.get_recent_actions,
        enabled=lambda: db.get_preference("setting:contextual_notes") != "0",
        min_score=Config.CONTEXTUAL_REMINDER_NOTES_MIN_SCORE,
        high_score=Config.CONTEXTUAL_REMINDER_NOTES_HIGH_SCORE,
    )
    _composer = ReminderComposer(
        Config, breaker_getter=_reminder_breaker, context_builder=_context_builder
    )

    def _on_reminder_event(event) -> None:
        fallback_text = f"Reminder: {event.message}"
        reason = f'Your reminder "{event.message}" came due.'
        try:
            if db.get_preference("setting:contextual_reminders") == "0":
                _deliver(fallback_text, beep=True, reason=reason)
                return
            wait_for_text = _composer.start(event.message)
        except Exception as e:
            print(f"[Warning] contextual reminder failed, using plain wording: {e}")
            _deliver(fallback_text, beep=True, reason=reason)
            return

        def _text() -> str:
            try:
                result = wait_for_text()
                print(result.describe())
                return result.text or fallback_text
            except Exception as e:
                print(f"[Warning] contextual reminder wording failed: {e}")
                return fallback_text

        _deliver(_text, beep=True, reason=reason)

    def _focus_mode_on() -> bool:
        try:
            return db.get_preference("focus_mode") == "1"
        except Exception:
            return False

    def _log_reminder_event(trigger: str, text: str, reason: str) -> None:
        try:
            db.log_proactive_event(trigger, text, reason, wait=False)
        except Exception as e:
            print(f"[Warning] reminder event log failed: {e}")

    def _on_reminder_late(messages: list) -> None:
        # Slightly late reminders from a previous run: one calm grouped line,
        # no beep. Focus mode keeps it silent (toast only).
        if not messages:
            return
        if len(messages) == 1:
            text = f"Heads up, a reminder just passed: {messages[0]}."
        else:
            text = f"Heads up, {len(messages)} reminders just passed: " + ", ".join(messages) + "."
        focus = _focus_mode_on()
        _deliver(
            text,
            speak=not focus,
            transcript=not focus,
            trigger="reminder_late",
            reason="These reminders came due while Sara was not running, but are still inside their grace window.",
        )

    def _on_reminder_missed(messages: list) -> None:
        # Too late to speak about: small notification only.
        if not messages:
            return
        if len(messages) == 1:
            text = f"You missed a reminder: {messages[0]}."
        else:
            text = f"You missed {len(messages)} reminders: " + ", ".join(messages) + "."
        _deliver(
            text,
            speak=False,
            transcript=False,
            icon="ti-bell-off",
            color="#9ca3af",
            trigger="reminder_missed",
            reason="These reminders came due while Sara was not running and their grace window had passed.",
        )

    def _make_reminders():
        r = ReminderManager(
            on_trigger=_on_reminder,
            on_late=_on_reminder_late,
            on_missed=_on_reminder_missed,
            on_trigger_event=_on_reminder_event,
        )
        r.start()
        ui_update("boot_progress", "Reminders ready...", 95)
        return r

    reminders = _Lazy(_make_reminders)

    ui_update("boot_progress", "Finalizing startup...", 97)

    return CoreObjects(
        brain=brain,
        tts=tts,
        ears=ears,
        db=db,
        vision=vision,
        reminders=reminders,
        db_writer=db_writer,
        lang_state=lang_state,
        assistant_state=assistant_state,
        notes_memory=notes_memory,
        confirm_state=confirm_state,
        volume_state=volume_state,
        playback_state=playback_state,
        context_state=context_state,
        reminder_composer=_composer,
    )


# ----------------------------------------------------------------------------
# Wake watcher
# ----------------------------------------------------------------------------


class _WakeWatcher:
    __slots__ = (
        "_ears",
        "_manual",
        "_stop",
        "_shutdown",
        "_assistant_state",
        "wake_event",
        "_session_active",
        "_thread",
        "_wake_diag_error_seen",
    )

    def __init__(
        self,
        ears,
        manual_wake_event: threading.Event,
        stop_event: threading.Event,
        assistant_state=None,
    ):
        self._ears = ears
        self._manual = manual_wake_event
        self._stop = stop_event
        self._shutdown = threading.Event()
        # v8 NEW UI WIRING: optional shared AssistantState — when
        # inactive ("paused" from the GUI), wake-WORD detection is
        # skipped every poll cycle below, but an explicit manual wake
        # (self._manual, set by Api.wake_now()) always still works,
        # since that's a deliberate user action rather than passive
        # background listening.
        self._assistant_state = assistant_state
        self.wake_event = threading.Event()
        self._session_active = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set() and not self._shutdown.is_set():
            try:
                if self._session_active.is_set():
                    time.sleep(_WAKE_POLL_INTERVAL_S)
                    continue

                if self.wake_event.is_set():
                    time.sleep(_WAKE_POLL_INTERVAL_S)
                    continue

                manual_triggered = self._manual.is_set()

                if manual_triggered:
                    # Deliberate user action — never let the (potentially
                    # multi-second, STT-fallback) wake-word probe delay this.
                    wake_word_hit = False
                else:
                    assistant_active = True
                    if self._assistant_state is not None:
                        assistant_active = self._assistant_state.is_active()


                    wake_word_hit = (
                        assistant_active and self._ears.is_wake_word_detected()
                    )

                if wake_word_hit or manual_triggered:
                    self._manual.clear()
                    self.wake_event.set()
                    continue
                time.sleep(_WAKE_POLL_INTERVAL_S)
            except Exception as e:
                logger.exception(f"[WakeWatcher] unexpected error (continuing): {e}")
                if not getattr(self, "_wake_diag_error_seen", False):
                    self._wake_diag_error_seen = True
                    import traceback
                    print(
                        "[WakeDiag] WakeWatcher._run() caught an exception "
                        f"(first occurrence, will keep repeating silently after this): {e!r}"
                    )
                    traceback.print_exc()
                time.sleep(_THREAD_ERROR_BACKOFF_S)

    def wait_for_wake(self) -> bool:
        while not self._stop.is_set() and not self._shutdown.is_set():
            if self.wake_event.wait(timeout=_WAKE_WAIT_TIMEOUT_S):
                self.wake_event.clear()
                if self._stop.is_set() or self._shutdown.is_set():
                    return False
                return True
        return False

    def stop(self) -> None:
        """Stop this watcher without changing the app-wide stop event."""
        self._shutdown.set()
        self.wake_event.set()
        if self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)

    def begin_session(self) -> None:
        self._session_active.set()
        self.wake_event.clear()

    def end_session(self) -> None:
        self._session_active.clear()
        self.wake_event.clear()


# ----------------------------------------------------------------------------
# Main conversation loop
# ----------------------------------------------------------------------------


def _wait_for_model(brain, ui_update, timeout_s: float, stop_event=None) -> bool:
    """Hold the start-up screen until the local model has loaded (bounded by `timeout_s`; 0 = do not wait).

    Live test: "Hello! I am Sara. Systems are online." was spoken about 35 s after launch, but the language model only answered
    from about 55 s on, so a command given right after the greeting waited 18-23 s with no sign of life. The greeting (and the
    "ready" state of the start-up screen) now follow the model. Never raises; True when the model reported ready in time."""
    if not timeout_s or timeout_s <= 0:
        return True
    try:
        ui_update("boot_progress", "Warming up the language model...", 97)
        if stop_event is None:
            result = brain.wait_until_warm(timeout=float(timeout_s))
            return bool(getattr(result, "ok", True))

        deadline = time.monotonic() + float(timeout_s)
        while not stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            result = brain.wait_until_warm(timeout=min(0.25, remaining))
            if bool(getattr(result, "ok", False)):
                return True
            error = str(getattr(result, "error", "") or "")
            if error and "timed out" not in error.lower():
                return False
        return False
    except Exception as exc:  # noqa: BLE001 -- a missing / failed model must not block start-up
        logger.debug("model warm-up wait skipped: %s", exc)
        return False


def _festival_greeting() -> Optional[str]:
    """
    Returns a special greeting if today matches a known festival, else
    None (caller falls back to the normal greeting). Fixed-date national
    days are hardcoded here since they're the same date every year;
    Diwali/Holi come from Config.DIWALI_DATE/HOLI_DATE instead since
    those shift yearly on the lunar calendar — see config.py's comment
    on why they're deliberately NOT hardcoded.
    """
    today = date.today()
    fixed = {
        (1, 1): "Happy New Year! I am Sara. Systems are online.",
        (1, 26): "Happy Republic Day! I am Sara. Systems are online.",
        (8, 15): "Happy Independence Day! I am Sara. Systems are online.",
        (9, 5): "Happy Teachers' Day! I am Sara. Systems are online.",
        (10, 2): "Happy Gandhi Jayanti! I am Sara. Systems are online.",
        (12, 25): "Merry Christmas! I am Sara. Systems are online.",
    }
    if (today.month, today.day) in fixed:
        return fixed[(today.month, today.day)]

    for env_date, name in (
        (getattr(Config, "DIWALI_DATE", ""), "Diwali"),
        (getattr(Config, "HOLI_DATE", ""), "Holi"),
    ):
        if not env_date:
            continue
        try:
            configured = datetime.strptime(env_date, "%Y-%m-%d").date()
        except ValueError:
            continue
        if configured == today:
            return f"Happy {name}! I am Sara. Systems are online."
    return None


_ACK_ECHO_WINDOW_S = 4.0


def _is_ack_echo(text: str, ack: str, since_wake_s: float, confirm_pending: bool) -> bool:
    """True when `text` is only SARA's own wake acknowledgement ("Yes?")
    heard back within a few seconds of the wake word. A real "yes" is only
    meaningful as the answer to a question, i.e. while a confirmation is
    pending, so that case is never treated as an echo."""
    import re as _re

    if confirm_pending or since_wake_s > _ACK_ECHO_WINDOW_S:
        return False
    norm = lambda t: _re.sub(r"[^\w\s]", "", str(t or "").lower()).strip()
    return bool(norm(ack)) and norm(text) == norm(ack)


def run_sara_logic(
    ui_update,
    stop_event,
    brain,
    tts,
    ears,
    db,
    vision,
    reminders,
    db_writer,
    notes_memory,
    manual_wake_event=None,
    lang_state=None,
    assistant_state=None,
    confirm_state=None,
    volume_state=None,
    playback_state=None,
    context_state=None,
    reminder_composer=None,
) -> None:
    if manual_wake_event is None:
        manual_wake_event = threading.Event()
    if lang_state is None:
        lang_state = LanguageState()

    ui_update = _UICoalescer(ui_update)

    # CROSS-MODALITY FIX: ye 4 dicts ab build_core_objects() mein bante
    # hain aur yahan parameter ki tarah aate hain, taaki GUI path (Api)
    # aur ye voice loop bilkul SAME instance share karein. Fallback
    # lang_state wale pattern jaisa hi hai: agar koi purana/dusra caller
    # inhe pass na kare to crash nahi hoga, bas purana (per-path isolated,
    # buggy) behavior wapas mil jayega.
    # playback_state = "play next video" YouTube follow-up;
    # confirm_state = close_app/stop_service risky-action yes/cancel flow;
    # volume_state  = mute / pre-mute volume;
    # context_state = "what about jaipur?" type short follow-ups
    #                 (intent_handlers.py -> _h_followup_query / _remember_context).
    if confirm_state is None:
        confirm_state = {}
    if volume_state is None:
        volume_state = {}
    if playback_state is None:
        playback_state = {}
    if context_state is None:
        context_state = {}
    # v8 NEW UI WIRING: assistant_state is passed straight through to
    # _WakeWatcher, which is the only place it's actually consulted.
    wake_watcher = _WakeWatcher(ears, manual_wake_event, stop_event, assistant_state)

    # PROACTIVE ENGINE: Sara's agentic background loop (battery / upcoming
    # reminders / idle-break nudges). Independent daemon thread, started
    # here and stopped in the `finally:` block below alongside every other
    # background worker — see sara/orchestrator/proactive.py for the full
    # design. `activity_tracker.touch()` is called at wake and on every
    # real user turn further down in this same function so the idle/break
    # trigger has an accurate "time since last real conversation" clock.
    activity_tracker = ActivityTracker()
    proactive_engine = ProactiveEngine(
        db=db,
        reminders=reminders,
        tts=tts,
        ui_update=ui_update,
        activity_tracker=activity_tracker,
        assistant_state=assistant_state,
        lang_state=lang_state,
        reminder_composer=reminder_composer,
    )
    proactive_engine.start()

    # GC pause histogram (always) and, once the models are warm, GC hygiene for the audio loop (see sara/core/gc_tuning.py).
    try:
        from sara.core import gc_tuning

        gc_tuning.install_histogram()
        gc_tuning.start_reporter(60.0)
        if getattr(Config, "GC_TUNING_ENABLED", True):
            _gc_timer = threading.Timer(float(getattr(Config, "GC_TUNING_DELAY_S", 75.0)), gc_tuning.tune_after_warmup)
            _gc_timer.daemon = True
            _gc_timer.start()
    except Exception as _e:  # noqa: BLE001
        logger.debug("gc tuning not started: %s", _e)

    # Part 3 / P16: no EcoQoS throttling when minimised, optional keep-warm of the local model while idle.
    try:
        from sara.core import proc_tuning

        if getattr(Config, "POWER_THROTTLING_OPT_OUT", True):
            proc_tuning.disable_power_throttling(above_normal=bool(getattr(Config, "PROCESS_ABOVE_NORMAL", False)))
        _warm_s = float(getattr(Config, "KEEP_WARM_INTERVAL_S", 0.0))
        if _warm_s > 0:
            from sara.core.llm.clients import _get_ollama_client, ollama_load_options

            def _ping_ollama() -> None:
                _get_ollama_client(Config).chat(
                    model=Config.OLLAMA_MODEL,
                    messages=[{"role": "user", "content": "hi"}],
                    options={**ollama_load_options(Config), "num_predict": 1},
                    keep_alive=getattr(Config, "OLLAMA_KEEP_ALIVE", "30m"),
                )

            proc_tuning.KeepWarm(
                _ping_ollama, _warm_s, idle=lambda: activity_tracker.idle_seconds() >= _warm_s / 2
            ).start()
    except Exception as _e:  # noqa: BLE001
        logger.debug("process tuning not started: %s", _e)

    # Installed-app index for "open <app>" (replaces ~2.8 s of Windows Search waits with a dictionary lookup).
    if getattr(Config, "APP_INDEX_ENABLED", True):
        try:
            from sara.tools.system.app_index import start_background_refresh

            start_background_refresh()
        except Exception as _e:  # noqa: BLE001
            logger.debug("app index not started: %s", _e)

    # Headlines are fetched in the background so "news sunao" is answered from the cache (cold fetch ~5 s, cached 0 ms).
    if getattr(Config, "NEWS_WARMER_ENABLED", True):
        try:
            from sara.tools.web import start_news_warmer

            start_news_warmer()
        except Exception as _e:  # noqa: BLE001
            logger.debug("news warmer not started: %s", _e)

    # THREAD SUPERVISOR (sara/orchestrator/supervisor.py): every 30s confirms
    # the reminders / notifications / proactive daemon threads are still
    # alive and logs a WARNING if one died. Must never block startup.
    thread_supervisor = None
    try:
        thread_supervisor = ThreadSupervisor(interval_s=30.0)
        thread_supervisor.register(
            "reminders", "sara-reminders", lambda: reminders, restartable=True
        )
        thread_supervisor.register(
            "notifications",
            "sara-notifications",
            get_notification_watcher_if_any,
            restartable=True,
        )
        thread_supervisor.register(
            "proactive", "sara-proactive", lambda: proactive_engine, restartable=True
        )
        thread_supervisor.start()
    except Exception as e:
        print(f"[Supervisor] failed to start (continuing without it): {e}")
        thread_supervisor = None

    # NOTES Q&A (sara/skills/notes_qa.py): notes_memory is now built in
    # build_core_objects() and shared with the brain (see Bug 1 fix in
    # that function) — it arrives here as a parameter instead of being
    # constructed locally, but is otherwise used exactly as before: passed
    # into _handle_command() below via notes_memory so the skill can
    # search() it, and synced once here in a background thread (embedding
    # a folder of notes can take a few seconds and must never delay the
    # assistant becoming responsive).
    if notes_memory is not None:
        def _sync_notes_once():
            try:
                from sara.skills.notes_qa import sync_notes_folder

                sync_notes_folder(notes_memory, db)
            except Exception as e:
                print(f"[NotesQA] startup sync failed: {e}")

        threading.Thread(
            target=_sync_notes_once, daemon=True, name="sara-notes-sync"
        ).start()
        
    start_memory_consolidation(db, brain, notes_memory)

    # D42: this tested only that the AEC OBJECT EXISTS, not that it is
    # actually cancelling echo. AECProcessor.__init__ sets
    #
    #     self.enabled = bool(Config.AEC_ENABLED) and _HAS_AEC_LIB
    #
    # and construction succeeds even when `aec-audio-processing` is missing
    # -- the import failure is caught at module level and only prints a
    # warning. So on a machine without that wheel, `_aec` was a live object
    # with enabled=False, this read True, and SARA then took BOTH of the
    # shortcuts that only AEC makes safe: the per-turn mic settle dropped
    # from STT_SETTLE_MIN_GAP_S (1.3s) to 0.3s, and the wake ack was fired
    # non-blocking. With no echo cancellation actually running, SARA's own
    # ack goes into the microphone and gets transcribed as the user's
    # command.
    #
    # engine.py's own Ready line already had this right --
    #   AEC={'✓ (worker thread)' if (self._aec is not None
    #        and getattr(self._aec, 'enabled', False)) else '✗'}
    # -- so the two reports could disagree about the same AEC. That line is
    # the correct one; this now matches it.
    aec_active = (
        bool(getattr(Config, "AEC_ENABLED", True))
        and getattr(ears, "_aec", None) is not None
        and bool(getattr(getattr(ears, "_aec", None), "enabled", False))
    )
    post_tts_settle_s = (
        _POST_TTS_SETTLE_WITH_AEC_S
        if aec_active
        else float(getattr(Config, "STT_SETTLE_MIN_GAP_S", 1.3))
    )
    if not aec_active:
        logger.warning(
            f"[Logic] AEC unavailable — per-turn mic settle is {post_tts_settle_s}s"
        )
    if _DEBUG:
        print(
            f"[Logic] Post-TTS mic settle: {post_tts_settle_s}s (AEC active={aec_active})"
        )

    # D53: say out loud whether tracing is recording, and where.
    #
    # It was previously invisible. Config.TELEMETRY_ENABLED defaults to True,
    # but sara/gui/app/perf_api.py's _apply_saved() re-applies a PERSISTED
    # "ui:telemetry_enabled" preference the first time the GUI asks for a
    # perf summary -- which the dashboard does on load. So a user who once
    # switched tracing off in the GUI has it switched off in every later
    # session, with nothing printed and no error.
    #
    # The failure mode that cost a whole measurement session: speak ~15
    # commands as instructed, then run bench/voice_latency.py and be told
    # "no turns recorded", with no way to tell a telemetry problem from a
    # voice problem. One line at boot removes that ambiguity.
    try:
        from sara.core.telemetry import is_enabled as _t_is_enabled
        from sara.core.telemetry.store import db_path as _t_db_path

        if _t_is_enabled():
            print(f"[Telemetry] recording ON -> {_t_db_path()}")
        else:
            # D68: name the SOURCE, do not guess it. The first version of
            # this message blamed the GUI preference outright. On the target
            # machine that was wrong and cost a round trip: the saved
            # preference read '1' (ON) while the app still reported OFF,
            # because `_enabled` is initialised from
            # Config.TELEMETRY_ENABLED at import and the GUI preference is
            # only re-applied later, when the performance panel first asks
            # for a summary. So the two can disagree, and a message that
            # names only one of them sends the reader to the wrong file.
            _cfg_on = bool(getattr(Config, "TELEMETRY_ENABLED", True))
            _saved = None
            try:
                _saved = db.get_preference("ui:telemetry_enabled")
            except Exception as _exc:
                swallowed(logger, "core_wiring.run_sara_logic:824", _exc)
            print(
                "[Telemetry] recording OFF -- no turns will be measured this "
                "session."
            )
            print(
                f"[Telemetry]   TELEMETRY_ENABLED (.env/config) = {_cfg_on}"
                + ("   <-- this is what disabled it" if not _cfg_on else "")
            )
            print(
                f"[Telemetry]   saved GUI preference            = "
                f"{_saved!r}"
                + (
                    "   <-- this is what disabled it"
                    if _cfg_on and str(_saved).strip() not in ("1", "None")
                    else ""
                )
            )
            if not _cfg_on:
                print(
                    "[Telemetry]   fix: set TELEMETRY_ENABLED=True in .env "
                    "and restart"
                )
            else:
                print(
                    "[Telemetry]   fix: re-enable tracing in the GUI's "
                    "performance panel"
                )
    except Exception as e:
        print(f"[Telemetry] state unknown ({e})")

    wake_words_display = ", ".join(
        getattr(Config, "WAKE_WORDS", None) or [Config.WAKE_WORD]
    )

    _RAPID_TURN_WINDOW_S = 12.0
    _RAPID_TURN_MAX_COUNT = 5
    recent_turn_times: list = []

    def _record_turn_and_check_runaway() -> bool:
        now = time.monotonic()
        recent_turn_times.append(now)
        while recent_turn_times and (now - recent_turn_times[0]) > _RAPID_TURN_WINDOW_S:
            recent_turn_times.pop(0)
        if len(recent_turn_times) > _RAPID_TURN_MAX_COUNT:
            return True
        return False

    try:
        _wait_for_model(
            brain,
            ui_update,
            float(getattr(Config, "STARTUP_WARM_WAIT_S", 45.0)),
            stop_event,
        )
        if stop_event.is_set():
            return
        ui_update("boot_progress", "Ready!", 100)

        greeting = _festival_greeting() or "Hello! I am Sara. Systems are online."
        tts.speak(greeting, fast=True)
        ui_update("transcript", "sara", greeting)
        ui_update("footer", f"Wake words: {wake_words_display}")

        while not stop_event.is_set():
            ui_update("status", "sleeping")
            ui_update("footer", f"Say '{wake_words_display}' to wake me...")

            woke = wake_watcher.wait_for_wake()
            if stop_event.is_set() or not woke:
                break

            _t_pending("wake")
            wake_watcher.begin_session()
            VOICE_SESSION_CANCEL.clear()
            activity_tracker.touch()
            try:
                db.record_interaction_day()
            except Exception as e:
                print(f"[Streak] record_interaction_day failed: {e}")
            ui_update("status", "waking")
            if hasattr(tts, "clear_interrupt"):
                tts.clear_interrupt()

            # LATENCY: short ack ("Yes?" instead of a full sentence) cuts
            # synthesis+playback time drastically on its own — combined
            # with the TTS phrase cache (see engine.py), after the first
            # cycle this phrase costs ~0 synthesis time, just playback.
            #
            # When AEC is actively cancelling echo (aec_active, computed
            # above), fire the ack asynchronously (block=False) so
            # ears.wait_settle()/listen() below start immediately instead
            # of waiting for playback to finish — this is what actually
            # removes the fixed 1-1.5s tax per wake cycle. Without AEC we
            # keep it blocking, since the mic would otherwise pick up our
            # own ack and STT could misfire on it.
            #
            # D20 FIX (audit batch B): this call passed block=True
            # unconditionally, so the behaviour the comment above describes
            # was never actually implemented -- every wake cycle waited for
            # the ack to finish synthesising AND playing before listen()
            # began. block=True is also TTSWorker.speak()'s default, so
            # dropping the argument would not have helped; the aec_active
            # test has to be explicit. The no-AEC branch deliberately keeps
            # blocking, for the reason stated above.
            ack = getattr(Config, "WAKE_ACK_PHRASE", "Yes?")
            try:
                tts.speak(ack, fast=True, block=not aec_active)
            except Exception as e:
                # Ack failing must NEVER stop the command-listening cycle.
                print(f"[Logic] wake-ack speak failed (continuing): {e}")

            empty_retries = 0
            session_start = time.monotonic()
            last_active_time = session_start
            recent_turn_times.clear()
            # FALLBACK-DISCLOSURE FIX: one-shot-per-direction gates, reset
            # at the start of every wake session so a user who wakes SARA
            # again while still degraded (or freshly recovered) hears
            # about it again rather than only once ever.
            session_fallback_disclosed = False
            session_recovery_disclosed = False

            while not stop_event.is_set():
                if VOICE_SESSION_CANCEL.is_set():
                    break
                ui_update("status", "listening")
                ui_update("footer", "Listening...")
                ears.wait_settle(min_gap=post_tts_settle_s)

                # SPECULATIVE WARM-UP: fire ui_update("status", "thinking")
                # the instant a partial (interim) transcript first looks
                # tool-shaped, instead of waiting for the final transcript --
                # shortens the perceived gap before Sara responds. No actual
                # tool runs early; this only nudges the UI status sooner.
                # `_signaled` default-dict is fresh every loop iteration
                # (evaluated at def-time), so it's naturally per-turn.
                def _on_partial_transcript(t, _signaled={"fired": False}):
                    ui_update("transcript_partial", "user", t)
                    if not _signaled["fired"] and has_probable_tool_intent(t):
                        _signaled["fired"] = True
                        ui_update("status", "thinking")

                user_input = ears.listen(
                    mode="command",
                    on_partial_transcript=_on_partial_transcript,
                    cancel_event=VOICE_SESSION_CANCEL,
                )
                # NEW: confidence signal riding along on the
                # TranscriptionResult (str subclass) returned by
                # ears.listen() -- see engine.py's TranscriptionResult.
                # Default 1.0 = "fully confident" if this attribute is
                # ever missing, so the new confirmation gate never fires
                # unexpectedly.
                stt_confidence = getattr(user_input, "confidence", 1.0)
                # TASK A/B signal capture: read straight off the
                # TranscriptionResult (str subclass) BEFORE any string
                # ops below (e.g. .strip()/.lower()) risk losing the
                # subclass attributes. Stashed into context_state so
                # dispatcher.py can build the mood/mix hint downstream.
                context_state["turn_signals"] = {
                    "confidence": getattr(user_input, "confidence", None),
                    "speech_rate": getattr(user_input, "speech_rate", None),
                }

                if stop_event.is_set() or VOICE_SESSION_CANCEL.is_set():
                    break

                # Wake acknowledgement echo (E2E log 2026-10-30): with AEC the
                # "Yes?" ack is spoken without blocking, and its tail was
                # transcribed as the user's command "Yes." (0.3 s, both
                # times right after a wake) -- SARA then answered "Got it!
                # Ready for next step?" to herself. Treat it as silence.
                if user_input and _is_ack_echo(
                    str(user_input), ack, time.monotonic() - session_start,
                    bool(confirm_state.get("pending")),
                ):
                    print(f"[Logic] Ignored wake-ack echo: {str(user_input)!r}")
                    user_input = ""

                # Self-Echo Guard (general case, see sara/audio/echo_guard.py):
                # transcript-level fallback for TTS self-hearing that AEC's
                # real-time cancellation missed (delayed final words / an
                # acoustic echo tail). A pending confirmation is excluded for
                # the same reason _is_ack_echo() excludes it above -- a real
                # "yes"/"no" answer must never be discarded just because it
                # resembles something SARA recently said.
                if (
                    user_input
                    and not confirm_state.get("pending")
                    and bool(getattr(Config, "ECHO_GUARD_ENABLED", True))
                ):
                    from sara.audio.echo_guard import get_default_guard

                    _guard = get_default_guard()
                    if _guard.is_echo(str(user_input), aec_enabled=aec_active, confidence=stt_confidence):
                        _score = _guard.best_match(str(user_input), aec_enabled=aec_active)
                        print(
                            f"[Logic] Ignored self-echo: {str(user_input)!r} "
                            f"(score={_score if _score is None else round(_score, 2)}, "
                            f"confidence={stt_confidence:.2f}, aec={aec_active})"
                        )
                        user_input = ""

                if not user_input:
                    ui_update("transcript_partial", "user", "")
                    empty_retries += 1
                    from sara.orchestrator.state import last_typed_activity

                    idle_elapsed = time.monotonic() - max(last_active_time, last_typed_activity())
                    retry_limit_hit = (
                        empty_retries >= _MAX_EMPTY_RETRIES
                        and idle_elapsed >= _EMPTY_RETRY_GRACE_S
                    )
                    if idle_elapsed >= _IDLE_SLEEP_TIMEOUT_S or retry_limit_hit:
                        bye = "Going back to sleep."
                        tts.speak(bye, fast=True)
                        ui_update("transcript", "sara", bye)
                        break
                    remaining = max(0, int(_IDLE_SLEEP_TIMEOUT_S - idle_elapsed))
                    ui_update(
                        "footer",
                        f"Didn't catch that \u2014 still listening... ({remaining}s to sleep)",
                    )
                    continue

                empty_retries = 0
                last_active_time = time.monotonic()
                activity_tracker.touch()
                ui_update("transcript", "user", user_input)
                turn_lang_mode, turn_manual_lang = lang_state.snapshot()
                context_state["turn_lang_mode"] = turn_lang_mode
                if turn_lang_mode == "auto":
                    detected_lang = ears.get_detected_language()
                    tts.set_language(detected_lang)
                    _debug_log(f"[Logic] Language this turn (auto): '{detected_lang}'")
                    # BRAIN-LANGUAGE-SYNC FIX: settings.py's manual toggle
                    # already syncs the LLM brain's reply language
                    # (self.brain.set_language) the instant the user picks
                    # one -- but this auto-detect branch never did, so
                    # brain.get_language() (used by core_wiring.py's own
                    # fallback-disclosure message lookup, and by the LLM's
                    # own reply-language selection) stayed frozen at
                    # Config.SARA_LANGUAGE for the whole session unless the
                    # user manually toggled language at least once. Same
                    # en/hi/hinglish -> english/hindi/hinglish mapping
                    # settings.py uses, confirmed against
                    # sara/audio/stt/helpers.py's _detect_language() /
                    # _lang_from_stt_language(), which are the only two
                    # producers of ears.get_detected_language()'s value.
                    try:
                        _brain_lang_map = {
                            "en": "english",
                            "hi": "hindi",
                            "hinglish": "hinglish",
                        }
                        brain_lang = _brain_lang_map.get(detected_lang)
                        if brain_lang:
                            # Per-turn, so a voice turn that flips en/hi
                            # does not rebuild the system prompt (and lose
                            # Ollama's prefix cache). The dispatcher refines
                            # it from the transcript text, which can also
                            # tell Hinglish apart.
                            turn_setter = getattr(brain, "set_turn_language", None)
                            if callable(turn_setter):
                                turn_setter(brain_lang)
                            else:
                                brain.set_language(brain_lang)
                    except Exception as e:
                        print(f"[Logic] brain.set_language (auto) failed (continuing): {e}")
                else:
                    tts.set_language(turn_manual_lang)
                    _debug_log(
                        f"[Logic] Language this turn (manual override): '{turn_manual_lang}'"
                    )

                # SESSION-CONTROL FIX: exit/sleep/forget-memory/"my name is X"
                # checks used to live HERE, before _handle_command() was ever
                # called -- so they only ever fired for voice input. The GUI's
                # send_text_command() calls _handle_command() directly and
                # never ran through this code, so typing "exit" or "my name
                # is X" in the GUI silently did nothing. Those checks now
                # live inside _handle_command() itself (intent_handlers.py)
                # so both callers get identical behavior. session_control is
                # an out-param: _handle_command() sets
                # session_control["action"] to "exit" or "sleep" when one of
                # those phrases matched; every other case leaves it empty.
                if hasattr(tts, "clear_interrupt"):
                    try:
                        tts.clear_interrupt()
                    except Exception as e:
                        print(f"[Logic] tts.clear_interrupt() failed (continuing): {e}")

                session_control: dict = {}
                with STATE_LOCK:
                    turn_gen, turn_cancel = TURN_STATE.begin()
                    # D67: keep the returned id and say it. The no-op stub
                    # installed by the import fallback above returns "",
                    # while the real begin_turn() returns a 12-hex id -- so
                    # this one line separates "the recorder is not there"
                    # from "the recorder is there and the row is being lost
                    # later", which is the exact ambiguity that left the
                    # 05:54 session with zero voice rows and no explanation.
                    _turn_id = _t_begin(
                        "voice",
                        text=user_input,
                        lang=getattr(brain, "get_language", lambda: None)(),
                    )
                    if _DEBUG:
                        # D68: begin_turn() allocates and RETURNS a turn id
                        # before it checks whether recording is enabled
                        # (trace.py: `turn_id = new_turn_id()` then
                        # `if not _enabled: return turn_id`). So a plain id
                        # here looked like proof of recording while nothing
                        # was being written -- this instrument misled me on
                        # the target machine. Ask the recorder directly.
                        try:
                            from sara.core.telemetry import is_enabled as _t_on
                            _rec = _t_on()
                        except Exception:
                            _rec = False
                        if not _turn_id:
                            _state = "<<NO-OP STUB -- telemetry unavailable>>"
                        elif not _rec:
                            _state = f"{_turn_id} <<NOT RECORDED -- tracing off>>"
                        else:
                            _state = _turn_id
                        print(f"[Telemetry] voice turn begun: {_state}")
                    from .command_helpers import start_filler

                    _filler = start_filler(
                        tts, ui_update, context_state, float(getattr(Config, "VOICE_FILLER_DELAY_S", 1.2))
                    )
                    try:
                        reply_text = _handle_command(
                            user_input,
                            brain,
                            tts,
                            ears,
                            db,
                            reminders,
                            vision,
                            ui_update,
                            volume_state,
                            notes_memory=notes_memory,
                            playback_state=playback_state,
                            confirm_state=confirm_state,
                            context_state=context_state,
                            stt_confidence=stt_confidence,
                            session_control=session_control,
                        )
                    finally:
                        _filler.cancel()

                _t_end("cancelled" if turn_cancel.is_set() else "ok")
                if _DEBUG and _turn_id:
                    # Pair with the line above: a turn that begins and never
                    # ends is dropped by _sweep() (it only finalises turns
                    # with ended_at set), so seeing both halves is what rules
                    # that out.
                    print(f"[Telemetry] voice turn ended: {_turn_id}")
                if turn_cancel.is_set():
                    logger.info("[Logic] turn cancelled by Stop; dropping late result")
                    continue

                try:
                    from sara.core.telemetry import current_turn_id
                    _reply_turn = current_turn_id()
                    if _reply_turn:
                        ui_update("reply_meta", str(_reply_turn)[:40], str(context_state.get("last_route", "command")))
                except Exception as e:
                    logger.info("[Logic] reply_meta skipped (%s)", type(e).__name__)
                if reply_text:        # an empty reply (e.g. a stray "Good." from the microphone) shows nothing; it used to show "(no response)"
                    ui_update("transcript", "sara", reply_text)
                db_writer.log_message("user", user_input)
                db_writer.log_message("assistant", reply_text or "")

                # FALLBACK-DISCLOSURE FIX: cheap in-memory flag read (no
                # LLM/network call, no added latency) -- see
                # SaraLLM.used_fallback_last_turn(). Wrapped defensively
                # since a disclosure check must never be able to take
                # down the main conversation loop.
                try:
                    used_fallback = brain.used_fallback_last_turn()
                except Exception as e:
                    used_fallback = None
                    print(f"[Logic] used_fallback_last_turn() check failed (continuing): {e}")

                if used_fallback and not session_fallback_disclosed:
                    disclosure = _FALLBACK_DISCLOSURE_MESSAGES.get(
                        brain.get_language(), _FALLBACK_DISCLOSURE_MESSAGES["english"]
                    )
                    try:
                        tts.speak(disclosure, fast=True)
                    except Exception as e:
                        print(f"[Logic] fallback-disclosure speak failed (continuing): {e}")
                    ui_update("transcript", "sara", disclosure)
                    session_fallback_disclosed = True
                    session_recovery_disclosed = False
                elif used_fallback is False and session_fallback_disclosed and not session_recovery_disclosed:
                    recovery = _FALLBACK_RECOVERY_MESSAGES.get(
                        brain.get_language(), _FALLBACK_RECOVERY_MESSAGES["english"]
                    )
                    try:
                        tts.speak(recovery, fast=True)
                    except Exception as e:
                        print(f"[Logic] fallback-recovery speak failed (continuing): {e}")
                    ui_update("transcript", "sara", recovery)
                    session_recovery_disclosed = True
                    session_fallback_disclosed = False

                # SESSION-CONTROL FIX: act on what _handle_command() decided.
                # "exit" stops the whole app (same as the old inline check);
                # "sleep" just breaks this wake-word loop, same as before.
                action = session_control.pop("action", None)
                if action == "exit":
                    stop_event.set()
                    break
                if action == "sleep":
                    break

                if _record_turn_and_check_runaway():
                    print(
                        "[Logic Warning] Rapid consecutive turns detected "
                        "(possible echo/feedback loop) — forcing sleep as a safety measure."
                    )
                    warn_msg = "I think I might be hearing myself — going back to sleep for a moment."
                    tts.speak(warn_msg, fast=True)
                    ui_update("transcript", "sara", warn_msg)
                    break

            wake_watcher.end_session()

    except Exception as e:
        logger.critical(f"[Fatal Error \u2014 Sara logic thread] {e}", exc_info=True)
    finally:
        try:
            wake_watcher.stop()
        except Exception as e:
            print(f"[Shutdown] wake watcher stop failed: {e}")
        try:
            ears.close()
        except Exception as e:
            print(f"[Warning] ears.close() failed: {e}")
        shutdown_logic_components(
            thread_supervisor=thread_supervisor,
            reminders=reminders,
            proactive_engine=proactive_engine,
            notes_memory=notes_memory,
            tts=tts,
            db_writer=db_writer,
        )

def shutdown_logic_components(
    *,
    thread_supervisor=None,
    reminders=None,
    proactive_engine=None,
    notes_memory=None,
    db_writer=None,
    tts=None,
) -> list:
    """
    Tear down everything run_sara_logic() owns, one independently-guarded
    step at a time. Returns the list of (step_name, exception) pairs that
    failed, so a caller or test can assert on them; the list is empty on a
    fully clean shutdown.

    BUGFIX (audit batch 6b(2)): this used to be an inline `finally:` block in
    which only `reminders.shutdown()` was wrapped. Every other step ran
    unguarded, in sequence, so ONE raising step silently skipped all the
    steps after it. That ordering mattered because `db_writer.shutdown()` sat
    second-to-last, and it is the step that FLUSHES QUEUED CONVERSATION-LOG
    WRITES (AsyncDBWriter._flush_pending). A failure in, say, tts.shutdown()
    -- which reaches TTSWorker._release_duck(), the chunker/synth pools and
    the sounddevice output stream, and whose own __del__ wraps it in
    try/except precisely because it can raise -- therefore meant the user's
    last messages were dropped on the floor with no error anywhere.

    This mirrors the pattern sara/gui/app/bootstrap.py already uses for the
    process-level teardown, whose comment states the rule outright: "each
    wrapped so one failing cleanup step can never block the rest of
    shutdown". The logic thread's teardown simply never got the same
    treatment.

    Ordering is UNCHANGED from the original inline block -- only the guarding
    is new. `db_writer` keeps its original second-to-last position, which is
    the whole point: it must be reachable whatever failed above it.
    """
    failures = []

    def _step(name, fn):
        if fn is None:
            return
        try:
            fn()
        except Exception as e:  # noqa: BLE001 -- a cleanup failure must never
            # prevent the remaining cleanup steps from running.
            failures.append((name, e))
            print(f"[Shutdown] {name} failed: {e}")

    # The ORDER below is byte-for-byte the order the original inline finally:
    # block used. Only the guarding changed. An earlier draft of this fix also
    # swapped notes_memory.close() and tts.shutdown() under a "stop producers
    # before draining" argument -- that was reverted, because tts.shutdown()
    # already ran before db_writer.shutdown() in the original sequence, so the
    # swap bought nothing for the flush guarantee while changing the order of
    # proven-working teardown on no evidence.
    if thread_supervisor is not None:
        _step("thread_supervisor.stop", thread_supervisor.stop)
    # `reminders` is a _Lazy proxy: this call waits for the background factory
    # to finish and raises RuntimeError if it failed.
    if reminders is not None:
        _step("reminders.shutdown", reminders.shutdown)
    if proactive_engine is not None:
        _step("proactive_engine.shutdown", proactive_engine.shutdown)
    if notes_memory is not None:
        _step("notes_memory.close", notes_memory.close)
    if tts is not None:
        _step("tts.shutdown", tts.shutdown)
    # db_writer LAST but one, exactly as before: it is the conversation-log
    # flush, and it must be reachable no matter what failed above.
    if db_writer is not None:
        _step("db_writer.shutdown", db_writer.shutdown)
    _step("network_executor.shutdown", _shutdown_network_executor)

    return failures
