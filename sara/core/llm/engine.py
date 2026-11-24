"""
sara.core.llm.engine
SaraLLM -- the public class. Wires prompt + streaming + clients together
into generate_response()/generate_response_stream().
"""
from __future__ import annotations

from .prompt import _build_base_prompt, _time_of_day
from .streaming import WarmupResult, _split_sentences, _clause_flush, _clean_markdown, _estimate_tokens, _strip_emoji
from .clients import _get_ollama_client, _get_gemini_client, _build_gemini_generate_config, ollama_load_options
from .gemini_gate import GeminiGate, register as register_gate
from sara.core.rolling_summary import RollingSummary


import logging
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from config import Config
from sara.core.diag import swallowed

try:
    from sara.core.telemetry import annotate as _t_annotate, mark as _t_mark
except Exception:  # telemetry is optional: fall back to no-ops
    def _t_annotate(*args, **kwargs) -> None:
        return None

    def _t_mark(*args, **kwargs) -> None:
        return None


try:
    from sara.core.telemetry import current_turn_id as _t_turn_id
except Exception:  # telemetry is optional: fall back to a no-op
    def _t_turn_id():
        return None


def _router():
    """Learned-router singleton, or None when it is off or cannot be imported."""
    try:
        if str(getattr(Config, "ROUTER_MODE", "off") or "off").strip().lower() == "off":
            return None
        from sara.core.router import get_router

        return get_router()
    except Exception:
        return None


# System prompt for SaraLLM.generate_task(): background work, not chat.
_TASK_SYSTEM_PROMPT = (
    "You are a precise data-processing component inside a desktop assistant. "
    "Follow the instructions exactly and output only what they ask for."
)

# Per-turn reply language (SaraLLM.set_turn_language). Placed last, right
# before the user's message, so it overrides the base persona's language.
_TURN_LANGUAGE_NOTES = {
    "english": "Reply to this message in English only.",
    "hinglish": (
        "Reply to this message in Hinglish: Hindi written in Roman (English) "
        "letters, naturally mixed with English words. Do not use Devanagari."
    ),
    "hindi": "इस संदेश का उत्तर केवल हिंदी में, देवनागरी लिपि में दें।",
}


_HISTORY_CLIP_CHARS = 700


# ---------------------------------------------------------------------------
# BUG-FIX: LLM history poisoning guard (2026-11)
#
# Small local models (e.g. qwen3:4b) fall into in-context attractor loops
# when generic CACI clarification strings or resolver fallback responses are
# stored in _history.  The model sees an example of itself refusing a
# question and repeats that pattern on structurally similar follow-up turns.
#
# Pattern covers the two main generic-fallback templates emitted by:
#   • CACI FollowUpResolver._clarify() → "Which item are you referring to?"
#     "What should I explain?" etc.
#   • dispatcher quick-reply path   → "I don't understand X. Please rephrase"
#   • SaraLLM guard-rail fallback   → "Please rephrase your question clearly."
#
# GUI transcript DB (conversation_log) is NOT affected – those writes happen
# separately via db.log_message() in the dispatcher and are intentionally
# kept for debugging.  Only the in-context deque (_history) is filtered.
# ---------------------------------------------------------------------------
_GENERIC_REFUSAL_RE = re.compile(
    r"""(?:
        I\s+don'?t\s+understand\b          # "I don't understand …"
      | [Pp]lease\s+rephrase\b             # "Please rephrase …"
      | [Pp]lease\s+clarify\s+what\b       # "Please clarify what you'd like"
      | Which\s+item\s+are\s+you\s+referring\b  # CACI entity clarification
      | What\s+should\s+I\s+explain\b      # CACI explain clarification
      | Which\s+(?:item|result|file|app|action)\s+do\s+you\s+mean\b  # ordinal clarify
      | What\s+(?:topic|place|thing)\s+should\s+I\b  # topic-switch clarification
    )""",
    re.I | re.VERBOSE,
)


def _is_refusal_response(text: str) -> bool:
    """Return True when *text* is a generic CACI clarification or fallback
    string that must not be stored in the LLM few-shot history deque."""
    return bool(text and _GENERIC_REFUSAL_RE.search(text))


def _clip_history(text: str) -> str:
    """Old turns ride along in every later prompt, so one huge message (a
    pasted article, a 3000-letter keyboard slip) would slow the next ten
    answers. Long ones are shortened to their start; the current message is
    never clipped."""
    text = _strip_emoji(text or "")
    if len(text) <= _HISTORY_CLIP_CHARS:
        return text
    return text[:_HISTORY_CLIP_CHARS].rstrip() + " ... [shortened]"


def _current_time_note() -> str:
    """The real local date and time, given to the model with every turn so it
    never has to guess (it answered "8:45 AM" at 11:45). Placed after the
    history, so the cached prompt prefix is unaffected."""
    from datetime import datetime

    now = datetime.now()
    return f"Current local date and time: {now.strftime('%A, %d %B %Y, %I:%M %p').replace(' 0', ' ', 1)}."


def _log_ollama_timing(chunk) -> None:
    """One line per chat turn with Ollama's own breakdown, so a slow first
    word can be told apart: prompt processing (long prompt), model load
    (evicted / swapped), or slow generation (GPU shared with other work).
    E2E 2026-10-30: first token took 2.6-3.9 s in the app but ~0.5 s in
    isolated tests on the same model. Never raises."""
    try:
        ms = lambda v: (float(v or 0) / 1e6)
        ptok = int(getattr(chunk, "prompt_eval_count", 0) or 0)
        gtok = int(getattr(chunk, "eval_count", 0) or 0)
        gdur = float(getattr(chunk, "eval_duration", 0) or 0) / 1e9
        logging.getLogger("sara.llm").info(
            "[LLM] ollama: prompt=%d tok in %.0f ms | load=%.0f ms | gen=%d tok @ %.1f tok/s | total=%.0f ms",
            ptok, ms(getattr(chunk, "prompt_eval_duration", 0)), ms(getattr(chunk, "load_duration", 0)),
            gtok, (gtok / gdur) if gdur > 0 else 0.0, ms(getattr(chunk, "total_duration", 0)),
        )
        # A long prompt that took long to read means Ollama re-read the whole thing: the cached prefix did not match
        # (prompt text before the history changed, or the model was reloaded). Normal turns read only the new tail.
        if ptok >= 600 and ms(getattr(chunk, "prompt_eval_duration", 0)) > 1500:
            logging.getLogger("sara.llm").warning(
                "[LLM] prompt prefix cache probably missed: %d tokens took %.0f ms to read", ptok,
                ms(getattr(chunk, "prompt_eval_duration", 0)),
            )
    except Exception as _exc:
        swallowed(logger, "engine._log_ollama_timing:110", _exc)


def _first_chunk_cut(buffer: str) -> Optional[int]:
    """Where to cut the first speakable chunk of a streamed reply, or None.
    Delegates to the TTS chunker's first_chunk_end(); never raises."""
    try:
        from sara.audio.tts.chunker import first_chunk_end

        return first_chunk_end(buffer, False)
    except Exception:
        return None


def _looks_rate_limited(exc: BaseException) -> bool:
    """True for 429 / quota style errors (never logs the error text)."""
    try:
        code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
        text = f"{type(exc).__name__} {exc}".lower()
        return (
            code == 429
            or "429" in text
            or "resource_exhausted" in text
            or "quota" in text
            or "rate limit" in text
        )
    except Exception:
        return False


# D54: how long the SERVER itself asked us to wait.
#
# Google returns this on a quota 429, both as a structured
# google.rpc.RetryInfo detail and inside the message text:
#
#   'retryDelay': '23746s'
#   "Please retry in 6h35m46.05359687s"
#
# A DAILY quota is the case that matters. On the target machine every LLM
# turn made two attempts with a 1.5s sleep between them against a free-tier
# daily limit that resets in six and a half hours -- roughly 4s of pure
# waste per turn, for an attempt that could not possibly succeed.
#
# Returns None when the server said nothing, so "no advice" and "wait zero"
# stay distinguishable. Never raises, and never returns the error text:
# _looks_rate_limited() above sets the convention that these payloads are
# not logged.
_RETRY_DELAY_RE = re.compile(
    r"""['"]retryDelay['"]\s*:\s*['"](\d+(?:\.\d+)?)s['"]"""
)


def _server_retry_after_s(exc: BaseException) -> Optional[float]:
    """Seconds the server asked us to wait, or None if it did not say."""
    try:
        details = getattr(exc, "details", None)
        if isinstance(details, dict):
            details = details.get("error", {}).get("details")
        if isinstance(details, (list, tuple)):
            for d in details:
                if not isinstance(d, dict):
                    continue
                if "RetryInfo" not in str(d.get("@type", "")):
                    continue
                raw = str(d.get("retryDelay", "")).strip().rstrip("s")
                if raw:
                    return float(raw)
    except Exception as _exc:
        swallowed(logger, "engine._server_retry_after_s:178", _exc)
    try:
        m = _RETRY_DELAY_RE.search(str(exc))
        if m:
            return float(m.group(1))
    except Exception as _exc:
        swallowed(logger, "engine._server_retry_after_s:184", _exc)
    return None


def _router_report(router, decision_id: str, started: float, produced: bool, escalated: bool) -> None:
    """Hand the finished turn's outcome to the router; never raises."""
    try:
        router.report_done(
            decision_id,
            ok=produced,
            latency_ms=(time.monotonic() - started) * 1000.0,
            empty=not produced,
            escalated=escalated,
            error_code=None if produced else "no_output",
        )
    except Exception as _exc:
        swallowed(logger, "engine._router_report:200", _exc)

# ══════════════════════════════════════════════════════════════════════
# Module-level compiled regexes
# ══════════════════════════════════════════════════════════════════════

logger = logging.getLogger("sara.llm.engine")


def _current_cancel_event() -> threading.Event:
    """Current turn's cancel event (lazy import avoids a circular import)."""
    try:
        from sara.orchestrator.state import TURN_STATE

        return TURN_STATE.current_event()
    except (ImportError, AttributeError) as e:
        # Expected: lazy-import cycle / TURN_STATE not available yet.
        logger.debug("cancel event unavailable, using a fresh Event: %s", e)
        return threading.Event()
    except Exception as e:  # noqa: BLE001
        logger.exception("unexpected error getting cancel event: %s", e)
        return threading.Event()


# PRIORITY-7 FIX: dedicated subclass (still a RuntimeError, so any
# existing external `except RuntimeError` handling elsewhere keeps
# working unchanged) used ONLY for the two deterministic "client isn't
# available at all" cases below. This lets _stream_generic() fail-fast
# on exactly that case instead of blanket-matching RuntimeError, which
# would also swallow-and-not-retry genuinely transient RuntimeErrors
# raised deeper inside the ollama/genai client libraries.
class _EmptyReplyError(RuntimeError):
    """The backend finished the stream without a single token."""


class _ClientUnavailableError(RuntimeError):
    """Raised when the Ollama/Gemini client itself failed to load or
    initialize. Retrying this is pointless — the client won't spawn
    into existence on attempt 2 — so it's treated as non-retryable."""


# ══════════════════════════════════════════════════════════════════════
# Localized fallback messages (v7) — used instead of raw exception text
# anywhere a reply could reach speak_stream()/speak() and be read aloud.
# ══════════════════════════════════════════════════════════════════════

_STREAM_FAIL_MESSAGES = {
    "english": "Sorry, I'm having trouble reaching my brain right now — could you try that again in a moment?",
    "hindi": "Maafi chahta hoon, abhi thodi dikkat aa rahi hai — thodi der baad phir try karo.",
    "hinglish": "Sorry yaar, abhi thoda glitch ho raha hai — thodi der baad dobara try karna.",
}

_STREAM_INTERRUPTED_MESSAGES = {
    "english": "Hmm, my connection glitched mid-thought — that's all I've got for now.",
    "hindi": "Hmm, beech mein connection mein dikkat aa gayi — abhi itna hi keh sakta hoon.",
    "hinglish": "Hmm, beech mein thoda glitch ho gaya — abhi bas itna hi.",
}

# FALLBACK-DISCLOSURE FIX: single source of truth for the Ollama
# fallback stage's label, shared between where the stage is registered
# (generate_response_stream()) and where it's checked
# (used_fallback_last_turn()) so the two can never silently drift apart.
_FALLBACK_STAGE_LABEL = "ollama-fallback"
_GEMINI_FALLBACK_STAGE_LABEL = "gemini-fallback"

# TASK A (two-tier model routing): a short, known-vocabulary command
# ("set volume to 50", "what time is it") is routed to the smaller/
# faster Ollama model (self._ollama_fast_model_name) instead of the
# main one -- anything longer or open-ended (chat, multi-clause asks,
# questions) stays on the main model. Never raises; unknown/empty
# input is NOT simple (safer default = main model).
_SIMPLE_QUERY_MAX_WORDS = 6
_SIMPLE_QUERY_PATTERNS = re.compile(
    r"\b(volume|brightness|mute|unmute|time|date|battery|pause|"
    r"resume|stop|skip|next|previous|louder|quieter|screenshot)\b",
    re.IGNORECASE,
)


def _is_simple_query(text: str) -> bool:
    try:
        if not text or not text.strip():
            return False
        words = text.strip().split()
        if len(words) > _SIMPLE_QUERY_MAX_WORDS:
            return False
        return bool(_SIMPLE_QUERY_PATTERNS.search(text))
    except Exception:
        return False


# ══════════════════════════════════════════════════════════════════════
# Language-aware system prompt templates
# ══════════════════════════════════════════════════════════════════════




_SUMMARY_SYSTEM_PROMPTS = {
    "english": (
        "You are Sara, a voice assistant. Summarize the following article in "
        "2 to 3 short, natural sentences suitable for being read aloud. "
        "Do NOT use markdown. Be concise and conversational. "
        "Respond in English."
    ),
    "hindi": (
        "Aap Sara hain, ek voice assistant. Neeche diye gaye article ko "
        "2 se 3 chhote, natural vaakyon mein summarize karo, jo bolkar "
        "sunaye ja sakein. Markdown ka use mat karo. Chhota aur seedha "
        "jawab do. Hindi mein jawab do."
    ),
    "hinglish": (
        "Tu Sara hai, ek voice assistant. Neeche diye article ko 2 se 3 "
        "chhote, natural sentences mein summarize kar — jo bolkar sunaya "
        "ja sake. Markdown use nahi karna. Chhota aur seedha rakh. "
        "Hinglish mein jawab de."
    ),
}

_SUMMARY_FAIL_MESSAGES = {
    "english": "Sorry, I couldn't summarize that right now — give it another try in a bit.",
    "hindi": "Maafi chahta hoon, abhi summarize nahi ho paaya — thodi der baad try karo.",
    "hinglish": "Sorry yaar, abhi summarize nahi ho paya — thodi der baad phir try karna.",
}


# ══════════════════════════════════════════════════════════════════════
# Main class
# ══════════════════════════════════════════════════════════════════════


_ROMAN_HINDI_WORDS = frozenset(
    "aaj aap aapka aapke aapki abhi aur baad bada bade badi bahut bata bataiye batana batao bhi bilkul bol bolo btao chahiye dikhao din ekdum ghante ghar ghatao hafte hai hain hoga hogi honge hota hote hoti hua hue hui hum humara jaise janm jodo ka kaam kab kahaan kahan kahte kaisa kaise kaisi kal kam kar kare karna karo karte kaun kaunsa kaunse kaunsi ke kehta kehte ki kis kisko kisne kisse kitna kitne kitni ko koi kro kuch kya kyon kyun kyunki lagta lagti lekin liye mahine mat matlab me mein mera mere meri milta milte milti mujhe nahi nahin ne nikalta nikalti paani pani par pe pehle raha rahe rahi saal sab sabse sakta sakte sakti se suna sunao tha thhe thi toh tum tumhara tumhare tumhari ubalta wala wale wali wo woh ye yeh zyada".split()
)


class SaraLLM:
    """
    Unified LLM wrapper for Ollama (local) and Gemini API.
    Supports English, Hindi, and Hinglish personality modes.
    """

    # BUGFIX (root cause of "preview mode, no backend connected" hanging
    # forever, plus audio input/output overflow/underflow around startup):
    # pywebview's inject_pywebview()/get_functions() walks dir(Api_instance)
    # and RECURSES into every non-underscore, non-callable attribute that
    # has a __module__ (i.e. every plain class instance) to look for nested
    # API classes. self.brain (this SaraLLM instance) is reachable directly
    # off the Api object, so pywebview was recursively enumerating this
    # entire live LLM engine's internals (locks, queues, client handles) on
    # a background thread during window creation -- slow at best, and a
    # deadlock at worst if that walk ever touches something holding a lock
    # the audio threads need. `_serializable = False` is pywebview's own
    # documented flag for "don't walk into this object" -- see
    # https://pywebview.flowrl.com/guide/interdomain (nested classes with
    # _serializable = False are omitted).
    _serializable = False

    _VALID_LANGS = {"english", "hindi", "hinglish"}

    # PRIORITY-2 FIX (revised): fixed whitelist instead of a word-count
    # cutoff — a plain "<=2 words" rule wrongly caught short-but-real
    # memory-dependent queries like "my name?" or "remember me". Only
    # exact matches to obvious greetings/acknowledgements skip RAG.
    _TRIVIAL_PROMPTS = {
        "hi", "hello", "hey", "yo", "hii", "hiya",
        "ok", "okay", "k", "kk", "fine",
        "haan", "han", "ha", "haa", "nahi", "nahin", "no",
        "hmm", "hm", "achha", "acha", "theek hai", "thik hai",
        "thanks", "thank you", "thanks yaar", "thank you yaar", "ty",
        "bye", "bye bye", "goodbye", "good bye", "namaste", "ok bye",
        # E2E 2026-10-30: a 0.3 s noise blip became "Yes." and "Thank you.",
        # was answered, and each pair was saved as a long-term memory
        # ("User said: Yes. / Sara replied: Got it!"). These are the fillers
        # Whisper invents from noise, plus plain acknowledgements: they carry
        # nothing worth remembering (short-term history still has them).
        "yes", "yeah", "yep", "yup", "sure", "right", "cool", "nice", "great",
        "good", "oh", "oh ok", "oh okay", "uh huh", "you", "so", "well",
        "thank u", "thx", "thank you so much", "thanks a lot", "thank you very much",
        "thanks for watching", "welcome", "you're welcome", "no problem",
        "ji", "ji haan", "haan ji", "accha ji", "shukriya", "dhanyavad",
    }

    def __init__(self, cfg=None, memory=None) -> None:
        self._cfg = cfg if cfg is not None else Config
        # PRODUCTION-AUDIT ADDITION (Phase 2 — RAG): optional
        # sara.core.rag.LongTermMemory instance, shared with the rest of
        # the app (constructed once in gui_main.py's build_core_objects()).
        # None is a fully supported value — every retrieval call below is
        # guarded, so SaraLLM behaves EXACTLY as before this feature
        # existed if no memory store is provided (e.g. in tests).
        self._memory = memory
        # PRIORITY-3 FIX: single bounded background worker (stdlib
        # ThreadPoolExecutor, max_workers=1) reused across every call,
        # instead of spawning a brand-new daemon thread per request for
        # maybe_extract_fact(). Created lazily (see _fact_extract_pool
        # property) only the first time it's actually needed, and only
        # when a memory store is configured at all — no project-wide
        # worker/queue mechanism was found in the files available to
        # audit, so this is the smallest bounded stdlib option.
        self._fact_executor: Optional[ThreadPoolExecutor] = None
        # LIFECYCLE FIX: dedicated lock so _get_fact_extract_pool() can't
        # race and create two executors if two requests hit it at once.
        self._fact_executor_lock = threading.Lock()

        # CIRCUIT BREAKER FIX: instance-level (NOT global/class-level --
        # each SaraLLM owns its own breaker) state tracking consecutive
        # PRIMARY-backend failures across turns, so an outage doesn't
        # force every single turn to re-pay the full LLM_MAX_RETRIES
        # backoff before falling back. time.monotonic() is used for the
        # cooldown deadline rather than time.time() so a wall-clock
        # adjustment (NTP sync, DST, manual change) can never cause the
        # breaker to stay tripped forever or reset early. Guarded by its
        # own lock (same discipline as self._history_lock above) since
        # _stream_generic() can run concurrently across threads. See
        # _circuit_breaker_active()/_record_success()/_record_failure()
        # and _stream_generic() for where this is consulted/updated.
        self._cb_lock = threading.Lock()
        self._cb_consecutive_failures: int = 0
        self._cb_cooldown_until: float = 0.0

        # FALLBACK-DISCLOSURE FIX: which stage (see `stages` in
        # generate_response_stream()) actually produced the most
        # recently completed turn's tokens -- e.g. self._primary_backend
        # or _FALLBACK_STAGE_LABEL. Updated in _stream_generic() the
        # instant a stage proves itself by yielding its first real
        # token (see below), so core_wiring.py can tell the user when a
        # turn came from the much smaller local fallback model instead
        # of it just feeling randomly "dumb". A fully-failed turn (zero
        # tokens from every stage) deliberately leaves this untouched --
        # it reflects the last turn that actually produced something,
        # not every turn attempted. Guarded by its own lock (same
        # discipline as self._cb_lock above) since _stream_generic() can
        # run concurrently across threads (e.g. a GUI text command
        # racing the voice loop against the same SaraLLM instance). See
        # used_fallback_last_turn() below for the public read.
        self._last_stage_lock = threading.Lock()
        self._last_stage_used: Optional[str] = None

        self.user_name: Optional[str] = None
        self._tz: str = getattr(self._cfg, "SARA_TIMEZONE", "local")

        raw_lang = getattr(self._cfg, "SARA_LANGUAGE", "english").lower().strip()
        self._lang: str = raw_lang if raw_lang in self._VALID_LANGS else "english"
        self._turn_lang: Optional[str] = None

        self._tod: str = _time_of_day(self._tz, self._lang)
        self.system_instruction: str = ""
        self._sys_prompt_tokens: int = 0

        self._build_and_cache_system_instruction()

        self._history: deque[Tuple[str, str]] = deque(
            maxlen=self._cfg.MAX_MEMORY_EXCHANGES
        )
        self._history_lock = threading.Lock()

        self._warm_event = threading.Event()
        self._warmup_error: Optional[str] = None

        # FALLBACK FIX: dedicated per-backend model-name attributes.
        # self.model_name (used for display/debug) still reflects the
        # PRIMARY backend, but _open_ollama_stream/_open_gemini_stream
        # now always read their OWN backend's model name here, instead
        # of the shared self.model_name — otherwise, once Gemini falls
        # back to Ollama below, _open_ollama_stream would have sent the
        # Gemini model string to the Ollama client.
        self._ollama_model_name = getattr(self._cfg, "OLLAMA_MODEL", "llama3")
        # TASK A: falls back to the main model when unset/empty, so this
        # is a fully safe no-op default until Manav actually sets
        # OLLAMA_FAST_MODEL.
        self._ollama_fast_model_name = (
            getattr(self._cfg, "OLLAMA_FAST_MODEL", "") or self._ollama_model_name
        )
        self._gemini_model_name = getattr(
            self._cfg, "GEMINI_MODEL", "gemini-2.5-flash"
        )
        # TASK A (two-tier model routing, Gemini): mirrors
        # self._ollama_fast_model_name below -- falls back to the main
        # Gemini model when unset/empty, so this is a fully safe no-op
        # default until GEMINI_FAST_MODEL is actually set in .env.
        self._gemini_fast_model_name = (
            getattr(self._cfg, "GEMINI_FAST_MODEL", "") or self._gemini_model_name
        )

        # Ollama-as-primary remains a fully supported LOCAL/OFFLINE mode
        # for users without a Gemini API key (LLM_BACKEND=ollama in
        # config.py) -- but this project's default, INTENDED setup is
        # Gemini-primary with Ollama as the fallback (see
        # self._fallback_enabled just below), never the reverse. Don't
        # mistake this dual-primary code path for an oversight.
        # CONSISTENCY FIX: the getattr default here is now "gemini" too,
        # matching config.py's own LLM_BACKEND default -- previously it
        # said "ollama", so a Config-like object that omitted
        # LLM_BACKEND entirely (e.g. a hand-rolled cfg in a test) would
        # have silently degraded to local-only Ollama instead of the
        # intended Gemini-primary/Ollama-fallback setup.
        self._primary_backend = getattr(self._cfg, "LLM_BACKEND", "gemini")
        # Part 3 / P15: per-model quota buckets + breaker + failover chain (0 = no local cap; the meter still counts).
        self._gate = register_gate(GeminiGate(
            rpm=int(getattr(self._cfg, "GEMINI_RPM", 0) or 0),
            rpd=int(getattr(self._cfg, "GEMINI_RPD", 0) or 0),
            cooldown_s=float(getattr(self._cfg, "LLM_CIRCUIT_BREAKER_COOLDOWN_S", 60.0)),
        ))
        # Part 3 / P8: turns that fall out of the (capped) local history are folded into a short "conversation so far" line.
        self._rolling = None
        if self._primary_backend == "ollama" and getattr(self._cfg, "ROLLING_SUMMARY_ENABLED", False):
            self._rolling = RollingSummary(
                self._summarize_dropped,
                every=int(getattr(self._cfg, "ROLLING_SUMMARY_EVERY", 4)),
                max_chars=int(getattr(self._cfg, "ROLLING_SUMMARY_MAX_CHARS", 420)),
            )
        # Gemini -> Ollama automatic fallback (see _stream_generic /
        # generate_response_stream). Only meaningful when Gemini is the
        # primary backend -- Ollama has nowhere further to fall back to.
        self._fallback_enabled = self._primary_backend == "gemini" and getattr(
            self._cfg, "LLM_FALLBACK_ENABLED", True
        )

        if self._primary_backend == "ollama":
            self.model_name = self._ollama_model_name
            self._check_ollama()
        else:
            self.model_name = self._gemini_model_name
            # Pre-load Gemini imports in background to kill cold-start latency
            threading.Thread(
                target=self._preload_gemini, daemon=True, name="gemini-preload"
            ).start()
            self._warm_event.set()
            if self._fallback_enabled:
                # Warm the Ollama fallback path quietly in the background
                # too, so the FIRST time Gemini actually fails, the local
                # model isn't also paying a cold-start penalty on top of
                # the failed Gemini attempt(s). Failures here are fully
                # non-fatal -- self._warm_event (which gates readiness)
                # is untouched, and generate_response_stream() will just
                # eat whatever extra latency remains if this hasn't
                # finished yet by the time a fallback is actually needed.
                threading.Thread(
                    target=self._check_ollama,
                    args=(False,),
                    daemon=True,
                    name="ollama-fallback-warmup",
                ).start()

        self._log_init()

    # ── Context manager ────────────────────────────────────────────────

    def __enter__(self) -> "SaraLLM":
        return self

    def __exit__(self, *_) -> None:
        self._shutdown_fact_executor()

    def _shutdown_fact_executor(self) -> None:
        # LIFECYCLE FIX: only tears down the pool if one was actually
        # created (lazy init means many instances never need one).
        # wait=True blocks until any in-flight fact-extraction finishes,
        # but spawns no new thread and doesn't touch the LLM request path.
        if self._fact_executor is not None:
            self._fact_executor.shutdown(wait=True)

    # ── System prompt (Cached) ────────────────────────────────────────

    def _build_and_cache_system_instruction(self) -> None:
        name = getattr(self._cfg, "SARA_NAME", "Sara")
        self.system_instruction = _build_base_prompt(
            name, self._tod, self._lang, self.user_name
        )
        style = getattr(self, "_style_line", "")
        if style:
            self.system_instruction += " " + style
        self._sys_prompt_tokens = _estimate_tokens(self.system_instruction)

    def set_style_line(self, line: str) -> bool:
        """One learned line about how this user likes answers (sara/core/style_profile.py). The cached system
        instruction is rebuilt only when the line CHANGES, so the prompt prefix stays stable between turns."""
        line = (line or "").strip()
        if line == getattr(self, "_style_line", ""):
            return False
        self._style_line = line
        self._build_and_cache_system_instruction()
        return True

    # ── Runtime switches ──────────────────────────────────────────────

    def set_language(self, lang: str) -> None:
        lang = lang.lower().strip()
        if lang not in self._VALID_LANGS:
            if getattr(self._cfg, "DEBUG_MODE", False):
                print(f"[LLM] Unknown language '{lang}'. valid: {self._VALID_LANGS}")
            return
        self._lang = lang
        self._turn_lang = None  # an explicit choice beats a leftover per-turn note
        self._tod = _time_of_day(self._tz, self._lang)
        self._build_and_cache_system_instruction()
        if getattr(self._cfg, "DEBUG_MODE", False):
            print(f"[LLM] Language switched to '{self._lang}'.")

    def get_language(self) -> str:
        return self._lang

    def set_turn_language(self, lang: Optional[str]) -> None:
        """Language for the NEXT reply only, without touching the system
        prompt. set_language() rebuilds the whole prompt in another
        language, which throws away Ollama's processed prefix: a turn that
        switched language measured ~3.3 s to first word vs ~1 s (E2E
        2026-10-30). This adds a short note after the history instead.
        None clears it (reply in the prompt's own language)."""
        lang = (lang or "").lower().strip() or None
        if lang is not None and lang not in self._VALID_LANGS:
            return
        self._turn_lang = lang

    def _turn_language_note(self) -> Optional[str]:
        """The per-turn reply-language note, or None when the turn uses
        the system prompt's own language."""
        lang = getattr(self, "_turn_lang", None)
        if not lang or lang == self._lang:
            return None
        return _TURN_LANGUAGE_NOTES.get(lang)

    def set_user_name(self, name: str) -> None:
        self.user_name = name.strip() or None
        self._build_and_cache_system_instruction()

    def get_system_prompt(self) -> str:
        return self.system_instruction

    # ── Warm-up logic ─────────────────────────────────────────────────

    def _preload_gemini(self) -> None:
        try:
            _get_gemini_client(self._cfg)
        except Exception:
            pass  # Fail silently, real error will hit during generation

    def _check_ollama(self, report_event: bool = True) -> None:
        # FALLBACK FIX: report_event=False is used for the background
        # Ollama-fallback warm-up when Gemini is primary -- that path
        # must NOT touch self._warm_event, since that event gates
        # generate_response_stream()'s wait for the PRIMARY backend
        # (Gemini) being ready, not the fallback.
        client = _get_ollama_client(self._cfg)
        if not client:
            if report_event:
                self._warmup_error = "Ollama client not loaded."
                self._warm_event.set()
            return
        threading.Thread(
            target=self._wait_for_ollama_then_warm,
            args=(client, report_event),
            daemon=True,
            name="llm-warmup" if report_event else "ollama-fallback-warmup-model",
        ).start()

    def _wait_for_ollama_then_warm(self, client, report_event: bool = True) -> None:
        """main.py now starts Ollama in the background so the window opens
        at once (startup measured 41 s cold, 9 s warm, all of it waiting on
        Ollama). The server may therefore still be starting here: poll it
        for up to OLLAMA_STARTUP_WAIT_S before warming the model, instead
        of giving up and leaving the first question to pay a cold load."""
        deadline = time.monotonic() + float(getattr(self._cfg, "OLLAMA_STARTUP_WAIT_S", 90.0))
        while True:
            try:
                client.list()
                break
            except Exception as e:
                if time.monotonic() >= deadline:
                    if report_event:
                        self._warmup_error = f"Ollama unreachable: {e}"
                        self._warm_event.set()
                    return
                time.sleep(1.0)
        self._warm_up_embedder()
        self._warm_up_model(report_event)

    def _warm_up_embedder(self) -> None:
        """Load the local embedding model in the background. It costs ~2.6 s
        to load (measured), and the first memory lookup of the session used
        to pay that inside the user's first question ("route" 2.08 s on the
        first chat turn, 35-140 ms afterwards). Only for the Ollama
        embedding backend; never raises."""
        if str(getattr(self._cfg, "EMBEDDING_BACKEND", "gemini")).lower() != "ollama":
            return

        def _go() -> None:
            try:
                from sara.core.rag import embed_text

                embed_text("warm up")
            except Exception as _exc:
                swallowed(logger, "engine._go:666", _exc)

        threading.Thread(target=_go, daemon=True, name="embed-warmup").start()

    def _warm_up_model(self, report_event: bool = True) -> None:
        client = _get_ollama_client(self._cfg)
        try:
            # Warm with the real system prompt: Ollama keeps the processed
            # prefix, so the first real question skips re-reading ~700
            # tokens of instructions (first answer measured 5.8 s after a
            # bare "hi" warm-up).
            warm_messages = [{"role": "user", "content": "hi"}]
            if getattr(self, "system_instruction", None):
                warm_messages.insert(0, {"role": "system", "content": self.system_instruction})
            client.chat(
                model=self._ollama_model_name,
                messages=warm_messages,
                think=False,
                options={
                    "num_predict": 1,
                    **ollama_load_options(self._cfg),
                },
                keep_alive=getattr(self._cfg, "OLLAMA_KEEP_ALIVE", "5m"),
            )
        except Exception as e:
            if report_event:
                self._warmup_error = str(e)
            elif getattr(self._cfg, "DEBUG_MODE", False):
                print(f"[LLM] Ollama fallback warm-up failed (non-fatal): {e}")
        finally:
            if report_event:
                self._warm_event.set()

    def wait_until_warm(self, timeout: float = 30.0) -> WarmupResult:
        fired = self._warm_event.wait(timeout=timeout)
        if not fired:
            return WarmupResult(ok=False, error="Warm-up timed out.")
        if self._warmup_error:
            return WarmupResult(ok=False, error=self._warmup_error)
        return WarmupResult(ok=True)

    # ── Token budget ───────────────────────────────────────────────────

    def _trim_history_to_budget(
        self, prompt: str, extra_tokens: int = 0, backend: Optional[str] = None
    ) -> List[Tuple[str, str]]:
        # FALLBACK FIX: `backend` lets a caller ask for the trim sized to
        # a SPECIFIC backend's context window, instead of always reading
        # the configured LLM_BACKEND. This matters for the Gemini ->
        # Ollama fallback path: history trimmed to Gemini's much larger
        # GEMINI_MAX_HISTORY_TOKENS budget would silently overflow
        # Ollama's typically much smaller OLLAMA_NUM_CTX if reused as-is.
        active_backend = backend or getattr(self._cfg, "LLM_BACKEND", "ollama")
        if active_backend == "gemini":
            ctx_tokens = int(getattr(self._cfg, "GEMINI_MAX_HISTORY_TOKENS", 30_000))
            gen_tokens = 1000
        else:
            ctx_tokens = int(getattr(self._cfg, "OLLAMA_NUM_CTX", 4096))
            gen_tokens = int(getattr(self._cfg, "OLLAMA_NUM_PREDICT", 300))

        # PRIORITY-1 FIX: extra_tokens reserves room for the RAG
        # memory_context system message, which is injected into the
        # prompt (_build_messages_ollama/_build_contents_gemini) but was
        # never accounted for here before — on a small 4096-token ctx
        # this could silently overflow the model's context window.
        fixed_cost = self._sys_prompt_tokens + _estimate_tokens(prompt) + extra_tokens
        available = ctx_tokens - gen_tokens - fixed_cost

        if available <= 0:
            return []

        # Minimize lock duration
        with self._history_lock:
            snap = list(self._history)

        # Speed: Ollama only re-reads the part of the prompt that changed. A history window that slides by one turn
        # every turn changes the very first message each time, so the whole ~1,500-token prompt was read again on
        # every reply (measured 2.7-3.8 s in the app). The window therefore keeps its first turn fixed and only moves
        # forward in a big step (down to ~60 % of the cap) when it is full, so most turns re-read only what is new.
        if active_backend == "gemini":  # huge context, no local prefill cost: plain newest-first fit
            kept, used = [], 0
            for u, a in reversed(snap):
                cost = _estimate_tokens(u) + _estimate_tokens(a)
                if used + cost > available:
                    break
                kept.append((u, a))
                used += cost
            return list(reversed(kept))
        cap = min(available, int(getattr(self._cfg, "LLM_HISTORY_MAX_TOKENS", 700)))
        costs = [_estimate_tokens(u) + _estimate_tokens(a) for u, a in snap]
        start = 0
        anchor = getattr(self, "_hist_anchor", None)
        if anchor is not None:
            for i, pair in enumerate(snap):
                if pair is anchor:
                    start = i
                    break
        total = sum(costs[start:])
        if total > cap:
            target = int(cap * 0.6)
            while start < len(snap) - 1 and total > target:  # the newest turn always stays
                total -= costs[start]
                start += 1
        self._hist_anchor = snap[start] if start < len(snap) else None
        return snap[start:]

    # ── Message builders ───────────────────────────────────────────────

    # ── English gloss for Roman-script Hindi / Hinglish questions ───────────

    _GLOSS_SYSTEM = (
        "Translate the user's Hindi/Hinglish message into one clear English sentence. Output only the English "
        "sentence, nothing else. Examples: 'pani kitne degree par ubalta hai' -> 'At how many degrees does water "
        "boil?'; 'bharat ki rajdhani kya hai' -> 'What is the capital of India?'"
    )

    def _needs_gloss(self, prompt: str) -> bool:
        if not getattr(self._cfg, "LLM_HINGLISH_GLOSS", True) or self._primary_backend != "ollama":
            return False
        text = (prompt or "").strip()
        if not text or len(text.split()) > 30 or re.search("[\u0900-\u097f]", text):
            return False
        words = re.findall(r"[a-z]+", text.lower())
        hits = sum(1 for w in words if w in _ROMAN_HINDI_WORDS)
        return hits >= 2 or (hits >= 1 and hits / max(1, len(words)) >= 0.3)

    def _english_gloss(self, prompt: str) -> Optional[str]:
        """What a Roman-script Hindi question means, in English (one short call, ~0.25 s, same load options as every
        other call so the model is not reloaded). The 4B chat model gets Hindi facts right ~90 % of the time when it
        also sees the English meaning, ~65 % without it (64-question evaluation 2026-10-31). Never raises."""
        try:
            client = _get_ollama_client(self._cfg)
            if client is None:
                return None
            resp = client.chat(
                model=self._ollama_model_name,
                messages=[{"role": "system", "content": self._GLOSS_SYSTEM}, {"role": "user", "content": prompt}],
                think=False,
                options={"num_predict": 48, "temperature": 0, **ollama_load_options(self._cfg)},
                keep_alive=getattr(self._cfg, "OLLAMA_KEEP_ALIVE", "5m"),
            )
            gloss = (getattr(getattr(resp, "message", None), "content", "") or "").strip().split("\n")[0].strip()
            return gloss if 3 <= len(gloss) <= 240 else None
        except Exception:
            return None

    def _build_messages_ollama(
        self,
        prompt: str,
        history: List[Tuple[str, str]],
        memory_context: Optional[str] = None,
        reference_context: Optional[str] = None,
    ) -> list:
        _sys = self.system_instruction
        _rolling = getattr(self, "_rolling", None)
        if _rolling is not None and _rolling.line:
            # changes only when a background summary job finishes, so the prefix stays stable between updates
            _sys = f"{_sys}\n\nEarlier in this conversation (older turns, summarised): {_rolling.line}"
        msgs: list = [{"role": "system", "content": _sys}]
        # PROMPT-CACHE ORDER (E2E 2026-10-29): the stable part first -- the
        # cached system instruction, then the conversation history -- and
        # the per-turn context messages last, right before the new user
        # message. Ollama reuses the already-processed prefix of the
        # previous request; with the memory/context messages ahead of the
        # history every turn diverged at message 2, so all ~1,400 prompt
        # tokens were re-read on every turn (0.5-0.9 s measured).
        for u, a in history:
            # BUG-FIX cross-turn guard (2026-11): defence-in-depth filter.
            # _record_exchange() already blocks generic refusals at write time,
            # but history entries loaded from DB (load_history) or written by
            # older code paths may still contain fallback strings.  Skip any
            # pair whose assistant side is a known generic CACI/dispatcher
            # refusal so it cannot act as a few-shot "refuse this" example.
            if _is_refusal_response(a):
                continue
            msgs.append({"role": "user", "content": _clip_history(u)})
            msgs.append({"role": "assistant", "content": _clip_history(a)})
        # PRODUCTION-AUDIT ADDITION (Phase 2 — RAG): retrieved long-term
        # memories are injected as a SEPARATE system message, not merged
        # into self.system_instruction — that instruction string is
        # cached (_build_and_cache_system_instruction) and shared across
        # every call, so mutating it per-turn would either require
        # rebuilding+re-caching on every single message (defeating the
        # cache) or leak one turn's retrieved memories into the next
        # turn's prompt even after they're no longer relevant.
        if memory_context:
            msgs.append(
                {
                    "role": "system",
                    "content": (
                        "Relevant things you remember about this user from "
                        "past conversations (use only if actually relevant "
                        "to the current message; ignore anything that isn't):\n"
                        f"{memory_context}"
                    ),
                }
            )
        # CONTEXT INJECTION (NEW): same established pattern as
        # memory_context immediately above -- a separate system message,
        # never merged into self.system_instruction. This carries a
        # sara.orchestrator.intent_handlers._describe_recent_entities()
        # hint for an unresolved pronoun/reference ("it", "uska", "wo")
        # in `prompt`. Explicitly labeled as a hint to interpret, not a
        # fact to repeat back, so the model doesn't mistake it for
        # something to state verbatim to the user.
        if reference_context:
            msgs.append(
                {
                    "role": "system",
                    "content": (
                        "Context hint (do NOT repeat this back to the user "
                        "verbatim -- use it only to understand what a "
                        "pronoun or reference like \"it\"/\"that\"/\"uska\"/"
                        "\"wo\" in the user's message most likely means):\n"
                        f"{reference_context}"
                    ),
                }
            )
        msgs.append({"role": "system", "content": _current_time_note()})
        try:
            from sara.core.context_line import build as _context_line

            _pc = _context_line(self._cfg)
        except Exception:  # noqa: BLE001
            _pc = ""
        if _pc:
            msgs.append({"role": "system", "content": _pc})
        language_note = self._turn_language_note()
        if language_note:
            msgs.append({"role": "system", "content": language_note})
        gloss = getattr(self, "_gloss", None)
        if gloss and gloss[0] == prompt and gloss[1]:
            msgs.append(
                {
                    "role": "system",
                    "content": (
                        f"The user's message means in English: {gloss[1]} Answer it correctly, using the length rules above "
                        "(one sentence for a quick fact, three to five for an explanation). "
                        "Write only Latin letters. Use English for every noun, name, number and fact; Hindi only for "
                        "small connecting words (hai, ka, ki, ke, ne, mein, ko, se, the, hota). Example: Bharat ke "
                        "pehle President Rajendra Prasad the. Do not start with yes or no unless it is a yes/no question."
                    ),
                }
            )
        msgs.append({"role": "user", "content": prompt})
        return msgs

    def _build_contents_gemini(
        self,
        prompt: str,
        history: List[Tuple[str, str]],
        memory_context: Optional[str] = None,
        reference_context: Optional[str] = None,
    ) -> list:
        # PRIORITY-4 FIX: system_instruction used to ALSO be injected here
        # as a fake user/"Understood." turn, on top of being passed via
        # GenerateContentConfig(system_instruction=...) in
        # _open_gemini_stream(). That was pure duplication (same prompt
        # sent twice, doubling its token cost every single call) — the
        # config field is the correct/native way to send it, so it's the
        # only place it's sent now.
        contents: list = []
        if memory_context:
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "[System] Relevant things you remember about "
                                f"this user from past conversations:\n{memory_context}"
                            )
                        }
                    ],
                }
            )
            contents.append({"role": "model", "parts": [{"text": "Understood."}]})
        # CONTEXT INJECTION (NEW): same established fake user/"Understood."
        # pattern as memory_context immediately above -- Gemini's contents
        # list has no native "system" role for mid-conversation asides, so
        # this mirrors the exact mechanism already used there rather than
        # inventing a new one. Carries a
        # sara.orchestrator.intent_handlers._describe_recent_entities()
        # hint for an unresolved pronoun/reference ("it", "uska", "wo") in
        # `prompt`, explicitly labeled as a hint to interpret, not a fact
        # to repeat back.
        if reference_context:
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {
                            "text": (
                                "[System] Context hint (do NOT repeat this "
                                "back to the user verbatim -- use it only "
                                "to understand what a pronoun or reference "
                                "like \"it\"/\"that\"/\"uska\"/\"wo\" in the "
                                f"user's message most likely means):\n{reference_context}"
                            )
                        }
                    ],
                }
            )
            contents.append({"role": "model", "parts": [{"text": "Understood."}]})
        for u, a in history:
            if _is_refusal_response(a):
                continue
            contents.append({"role": "user", "parts": [{"text": _clip_history(u)}]})
            contents.append({"role": "model", "parts": [{"text": _clip_history(a)}]})
        contents.append({"role": "user", "parts": [{"text": f"[System] {_current_time_note()}"}]})
        contents.append({"role": "model", "parts": [{"text": "Understood."}]})
        language_note = self._turn_language_note()
        if language_note:
            contents.append({"role": "user", "parts": [{"text": f"[System] {language_note}"}]})
            contents.append({"role": "model", "parts": [{"text": "Understood."}]})
        contents.append({"role": "user", "parts": [{"text": prompt}]})
        return contents

    # ── History ────────────────────────────────────────────────────────

    def _append_history(self, prompt: str, reply: str) -> None:
        if _is_refusal_response(reply):
            return
        dropped = None
        with self._history_lock:
            if self._history and self._history[-1][0] == prompt:
                self._history.pop()
            rolling = getattr(self, "_rolling", None)
            if rolling is not None and self._history.maxlen and len(self._history) == self._history.maxlen:
                dropped = self._history[0]          # the append below pushes this exchange out of the window
            self._history.append((prompt, reply))
        if dropped is not None:
            rolling.note_dropped(*dropped)

    def _summarize_dropped(self, previous: str, batch: List[Tuple[str, str]]) -> str:
        """One small local-model call that folds the dropped exchanges into the running summary (P8)."""
        client = _get_ollama_client(self._cfg)
        if not client:
            return ""
        turns = "\n".join(f"User: {_clip_history(u)}\nSara: {_clip_history(a)}" for u, a in batch)
        r = client.chat(
            model=self._ollama_fast_model_name,
            messages=[
                {"role": "system", "content": (
                    "You keep a running memory of what the USER told the assistant about themselves. Merge the earlier "
                    "summary and the new turns into ONE note of at most 60 words. Keep ONLY facts about the user and the "
                    "people around them: names, relations, places, dates, plans, preferences, allergies, things to do "
                    "later. Drop general-knowledge questions and the assistant's answers to them. If the new turns hold "
                    "no such facts, return the earlier summary unchanged. Plain text, no preamble."
                )},
                {"role": "user", "content": f"Earlier summary: {previous or '(none)'}\n\nNew turns:\n{turns}"},
            ],
            stream=False,
            think=False,
            options={**ollama_load_options(self._cfg), "num_predict": 120, "temperature": 0.0},
            keep_alive=getattr(self._cfg, "OLLAMA_KEEP_ALIVE", "5m"),
        )
        return (getattr(getattr(r, "message", None), "content", "") or "").strip()

    def record_exchange(self, user_input: str, reply: str) -> None:
        """
        Public wrapper around _append_history() for callers OUTSIDE this
        module (e.g. sara.orchestrator.intent_handlers._handle_command()).

        FIX (missing conversation-history recording): only the plain-chat
        path (generate_response_stream() -> _stream_generic() ->
        _append_history(), above) used to ever write into self._history.
        Every other successful turn -- a fast-path intent handler, a
        zero-arg SIMPLE_ACTIONS result, a resolved single-tool result, or
        a completed multi-step plan -- never got recorded, so the LLM had
        no memory those turns happened and follow-ups like "that" / "it" /
        "the one you just did" referencing them would fail. This wrapper
        lets _handle_command() record those four paths using the exact
        same dedup-aware append logic the plain-chat path already relies
        on, without a private-method reach-across from another module and
        without touching _append_history()'s own behavior/signature.

        Guards against empty/blank input the same defensive way the rest
        of this codebase treats optional text (e.g. summarize_text()
        above) -- a blank prompt or reply is silently skipped rather than
        polluting history with a no-op turn.

        BUG-FIX (LLM history poisoning, 2026-11): generic CACI
        clarification strings and dispatcher fallback responses ("I don't
        understand … Please rephrase") are excluded from the in-context
        history deque.  Small local models (qwen3:4b) fall into attractor
        loops when these strings appear as "assistant" examples in their
        few-shot context, causing them to repeat the refusal template on
        structurally similar follow-up inputs.  The GUI DB transcript is
        not affected; callers still record those via db.log_message().
        """
        u_clean = (user_input or "").strip()
        r_clean = (reply or "").strip()
        if u_clean and r_clean:
            if _is_refusal_response(r_clean):
                return  # do not poison the LLM few-shot context
            self._append_history(u_clean, r_clean)


    def load_history(self, history: List[Tuple[str, str]]) -> None:
        if not history:
            return
        with self._history_lock:
            self._history.clear()
            limit = self._cfg.MAX_MEMORY_EXCHANGES
            for user_prompt, assistant_reply in history[-limit:]:
                u_clean = (user_prompt or "").strip()
                a_clean = (assistant_reply or "").strip()
                if u_clean and a_clean and not _is_refusal_response(a_clean):
                    self._history.append((u_clean, a_clean))

    # ── Streaming core (Highly Optimized) ──────────────────────────────

    @staticmethod
    def _flush_sentences(buffer_str: str) -> tuple[list[str], str]:
        parts = _split_sentences(buffer_str)
        if len(parts) > 1:
            ready = [_clean_markdown(s) for s in parts[:-1] if s.strip()]
            return ready, parts[-1]
        return [], buffer_str

    @staticmethod
    def _flush_clause(buffer_str: str) -> tuple[list[str], str]:
        ready, remainder = _clause_flush(buffer_str)
        clean_ready = [_clean_markdown(s) for s in ready if s.strip()]
        return clean_ready, remainder

    # ── Primary-backend circuit breaker ──────────────────────────────────

    def _circuit_breaker_active(self) -> bool:
        """Thread-safe check: True while the primary backend's breaker
        is still tripped (inside its LLM_CIRCUIT_BREAKER_COOLDOWN_S
        cooldown window). Once the deadline passes this reverts to
        False on its own -- the very next turn "probes" the primary
        normally again, per point 4 of the circuit-breaker spec."""
        with self._cb_lock:
            return time.monotonic() < self._cb_cooldown_until

    def _circuit_breaker_record_success(self) -> None:
        """Stage-0 (primary) succeeded -- immediately reset the failure
        streak and clear any active trip. A single success un-trips the
        breaker even mid-cooldown, since it proves the primary is
        healthy again right now."""
        with self._cb_lock:
            self._cb_consecutive_failures = 0
            self._cb_cooldown_until = 0.0

    def _circuit_breaker_record_failure(self) -> None:
        """Stage-0 (primary) exhausted its retries without yielding a
        single token. Bump the consecutive-failure streak and, once it
        reaches LLM_CIRCUIT_BREAKER_THRESHOLD, (re-)trip the breaker
        with a fresh LLM_CIRCUIT_BREAKER_COOLDOWN_S window."""
        threshold = int(getattr(self._cfg, "LLM_CIRCUIT_BREAKER_THRESHOLD", 3))
        cooldown = float(getattr(self._cfg, "LLM_CIRCUIT_BREAKER_COOLDOWN_S", 60.0))
        with self._cb_lock:
            self._cb_consecutive_failures += 1
            if self._cb_consecutive_failures >= threshold:
                self._cb_cooldown_until = time.monotonic() + cooldown

    def _circuit_breaker_trip_for(self, seconds: float) -> None:
        """Trip the breaker immediately for `seconds` (capped at 24 h).

        Used when the server itself said how long the primary cannot
        succeed (a daily-quota 429 carries a retryDelay of hours). Waiting
        for LLM_CIRCUIT_BREAKER_THRESHOLD more failures, then re-probing
        every LLM_CIRCUIT_BREAKER_COOLDOWN_S, would spend a doomed primary
        round-trip on turn after turn until the quota resets. Never
        shortens an already-longer trip."""
        try:
            seconds = min(float(seconds), 86400.0)
        except (TypeError, ValueError):
            return
        if seconds <= 0:
            return
        with self._cb_lock:
            self._cb_consecutive_failures = max(
                self._cb_consecutive_failures,
                int(getattr(self._cfg, "LLM_CIRCUIT_BREAKER_THRESHOLD", 3)),
            )
            self._cb_cooldown_until = max(
                self._cb_cooldown_until, time.monotonic() + seconds
            )

    def primary_breaker_active(self) -> bool:
        """Public read of the primary-backend circuit breaker, for other
        components (e.g. short stateless generators) that must agree with
        chat about whether the primary backend is currently down."""
        return self._circuit_breaker_active()

    def trip_primary_for(self, seconds: float) -> None:
        """Public: trip the shared primary breaker for a server-given wait."""
        self._circuit_breaker_trip_for(seconds)

    def note_primary_result(self, ok: bool) -> None:
        """Public write to the same breaker: True resets it, False counts
        one more consecutive failure (trips it at the usual threshold)."""
        if ok:
            self._circuit_breaker_record_success()
        else:
            self._circuit_breaker_record_failure()

    def is_usable(self) -> bool:
        """
        Cheap, read-only reflection of the same stage-selection logic
        _stream_generic() uses to decide whether at least one backend
        stage is currently viable for a turn:
          - if the primary's circuit breaker is NOT tripped, the primary
            is presumed healthy (or hasn't failed enough in a row yet
            to be distrusted) -- usable.
          - if the primary's breaker IS tripped, this brain is usable
            only when a fallback stage actually exists
            (self._fallback_enabled) -- the exact same condition
            _stream_generic() checks (`len(stages) > 1`) before it will
            skip stage 0 and try the fallback instead of yielding
            nothing at all.

        This makes no network call and takes no lock beyond
        _circuit_breaker_active()'s own -- safe for any external caller
        (e.g. memory_consolidation's tick gate) to poll at any
        frequency without adding latency anywhere on the hot path.
        """
        if not self._circuit_breaker_active():
            return True
        return self._fallback_enabled

    def used_fallback_last_turn(self) -> bool:
        """
        Cheap, read-only check: did the most recently completed
        streaming turn actually get served by the local Ollama fallback
        stage rather than the primary backend? Backed by
        self._last_stage_used, which _stream_generic() updates the
        instant a stage yields its first token -- so this is an
        in-memory read behind a single uncontended lock, no I/O, no new
        LLM/network call, safe to poll after every turn.

        NOTE: distinct from _is_fallback_reply() below, which checks
        whether a reply STRING is one of our own canned error messages
        -- unrelated question, easy to conflate by name.
        """
        with self._last_stage_lock:
            return self._last_stage_used in (_FALLBACK_STAGE_LABEL, _GEMINI_FALLBACK_STAGE_LABEL)

    def _stream_generic(
        self,
        prompt: str,
        stages,
        max_retries: Optional[int] = None,
        tier_labels: Optional[Dict[str, str]] = None,
        on_rate_limit: Optional[Callable[[str], None]] = None,
    ) -> Iterator[str]:
        # FALLBACK FIX: `stages` is an ordered list of (label, open_stream)
        # pairs instead of a single open_stream callable. Stage 0 is
        # always the primary backend and gets the normal LLM_MAX_RETRIES
        # exponential-backoff treatment; any stage after that (currently:
        # at most one -- the Ollama fallback when Gemini is primary) gets
        # its own, smaller LLM_FALLBACK_MAX_RETRIES budget, since "local
        # Ollama is also down" is usually a deterministic dead end, not
        # something worth the same long backoff as a flaky cloud API.
        #
        # A stage is only abandoned in favor of the NEXT stage when it
        # fails having yielded literally zero tokens back to the caller
        # (e.g. Gemini refused the connection, hit a quota/rate-limit
        # error, or DNS failed before the first chunk arrived). If a
        # stage fails PARTWAY through a reply (some tokens already sent
        # to the user), we do NOT silently splice in a second backend's
        # continuation -- that would risk an incoherent, mixed-voice
        # reply -- so the existing "interrupted" message behavior is
        # kept as-is for that case.
        if max_retries is None:
            max_retries = int(getattr(self._cfg, "LLM_MAX_RETRIES", 2))
        base_delay = float(getattr(self._cfg, "LLM_RETRY_BASE_DELAY_S", 1.5))
        max_delay = float(getattr(self._cfg, "LLM_RETRY_MAX_DELAY_S", 8.0))
        fallback_max_retries = int(
            getattr(self._cfg, "LLM_FALLBACK_MAX_RETRIES", 1)
        )
        is_debug = getattr(self._cfg, "DEBUG_MODE", False)

        cancel_event = _current_cancel_event()
        buffer_str: str = ""
        # E2E 2026-10-29: the TTS v2 chunker can only cut what this loop
        # yields, and this loop held the whole first SENTENCE back -- a
        # long first sentence meant ~2 s of silence. With the flag on, the
        # first chunk is cut by the same audited rule the TTS uses
        # (sentence end, clause after 25 chars, word after 60; never inside
        # numbers, URLs, abbreviations or Devanagari conjuncts).
        early_first_chunk = bool(getattr(self._cfg, "VOICE_CHUNKER_V2", False))
        reply_parts: list[str] = []
        stream_ok = False

        # CIRCUIT BREAKER FIX: if the primary has racked up
        # LLM_CIRCUIT_BREAKER_THRESHOLD consecutive zero-token failures
        # and we're still inside the resulting cooldown, skip stage 0
        # entirely this turn and go straight to the fallback -- but only
        # when a fallback stage actually exists (len(stages) > 1, i.e.
        # self._fallback_enabled). With a single-stage setup there is
        # nothing to fall back to, so behavior there is fully unchanged:
        # some attempt at the primary is always strictly better than
        # yielding nothing.
        skip_primary = len(stages) > 1 and self._circuit_breaker_active()
        if skip_primary and is_debug:
            print(
                "[LLM] Circuit breaker tripped — skipping primary backend "
                "this turn, going straight to fallback."
            )

        for stage_idx, (stage_name, open_stream) in enumerate(stages):
            if stage_idx == 0 and skip_primary:
                # Primary is presumed still down -- don't burn the
                # LLM_MAX_RETRIES backoff against it again this turn.
                continue
            is_last_stage = stage_idx == len(stages) - 1
            stage_retries = max_retries if stage_idx == 0 else fallback_max_retries
            yielded_any = False

            for attempt in range(stage_retries + 1):
                buffer_str = ""
                first_cut_pending = early_first_chunk
                reply_parts.clear()
                yielded_any = False
                stream_ok = False
                stream_iter = None

                try:
                    if cancel_event.is_set():
                        return
                    stream_iter = open_stream(attempt)

                    for piece in stream_iter:
                        if cancel_event.is_set():
                            return
                        if not piece:
                            continue

                        if not yielded_any:
                            # FALLBACK-DISCLOSURE FIX: this is the first
                            # real token this stage has produced this
                            # turn -- it has now proven itself, so record
                            # it as the stage serving this reply. Done
                            # here (not after the loop) so a stage that
                            # yields a few tokens and then dies mid-reply
                            # still correctly reports as the stage that
                            # served the (partial) reply.
                            with self._last_stage_lock:
                                self._last_stage_used = stage_name
                            _t_mark("llm_first_token")
                            _t_annotate(model=(tier_labels or {}).get(stage_name, stage_name))

                        buffer_str += piece
                        reply_parts.append(piece)
                        yielded_any = True

                        # Fast-path heuristic: avoid regex processing unless a
                        # boundary trigger (whitespace/newline) is present in
                        # the new chunk.
                        if " " in piece or "\n" in piece:
                            if first_cut_pending:
                                cut = _first_chunk_cut(buffer_str)
                                if cut:
                                    head = _clean_markdown(buffer_str[:cut])
                                    buffer_str = buffer_str[cut:]
                                    first_cut_pending = False
                                    if head:
                                        yield head
                            ready, buffer_str = self._flush_sentences(buffer_str)
                            for s in ready:
                                yield s

                            ready, buffer_str = self._flush_clause(buffer_str)
                            for s in ready:
                                yield s

                    # Yield final remainder
                    remainder = _clean_markdown(buffer_str)
                    if remainder:
                        yield remainder

                    if not yielded_any:
                        # Live test 2026-10-31: the server answered 200 and produced no text at all, which used to count
                        # as a success and left the user waiting for a reply that never came. Treat it as a failure so
                        # the retry / next stage / "try again" message takes over.
                        raise _EmptyReplyError("the model returned an empty reply")

                    stream_ok = True
                    break

                except Exception as e:
                    if is_debug:
                        print(
                            f"[LLM:{stage_name}] stream error on attempt {attempt+1}: {e}"
                        )
                    if on_rate_limit is not None and _looks_rate_limited(e):
                        try:
                            on_rate_limit(stage_name)
                        except Exception as _exc:
                            swallowed(logger, "engine._stream_generic:1292", _exc)

                    if yielded_any:
                        # v7: never speak the raw exception — the user already
                        # heard/received a partial reply, so just add a short,
                        # natural-language note instead of literal error text.
                        yield _STREAM_INTERRUPTED_MESSAGES.get(
                            self._lang, _STREAM_INTERRUPTED_MESSAGES["english"]
                        )
                        break

                    # PRIORITY-7 FIX: a missing/uninitialized client is a
                    # deterministic config problem, not a transient blip —
                    # retrying it just burns the backoff delay for zero
                    # chance of success. Fail fast instead. Any other
                    # exception (network hiccup, timeout, quota/rate-limit
                    # error, etc.) is retried exactly as before.
                    non_transient = isinstance(e, _ClientUnavailableError)
                    # Local server down (connection refused) won't recover
                    # within a retry's backoff; hand over to the next stage.
                    if (
                        not non_transient
                        and stage_idx < len(stages) - 1
                        and (
                            isinstance(e, ConnectionRefusedError)
                            or "10061" in str(e)
                            or "Failed to connect" in str(e)
                        )
                    ):
                        non_transient = True

                    # D54: do not retry what the server already told us
                    # cannot succeed yet. If it asked for longer than
                    # max_delay -- the longest this loop would ever sleep --
                    # another attempt is guaranteed to fail, so spend the
                    # fallback's time instead of the backoff's.
                    if not non_transient:
                        asked = _server_retry_after_s(e)
                        if asked is not None and asked > max_delay:
                            non_transient = True
                            if stage_idx == 0 and len(stages) > 1:
                                self._circuit_breaker_trip_for(asked)
                            if is_debug:
                                print(
                                    f"[LLM:{stage_name}] server asked to wait "
                                    f"{asked:.0f}s (> max_delay {max_delay:.0f}s) "
                                    f"-- not retrying, falling back now"
                                )

                    if attempt < stage_retries and not non_transient:
                        # P15: full-jitter backoff (many clients retrying in lock-step is what keeps a 429 going);
                        # the server's own Retry-After, when it is within max_delay, wins over the jitter.
                        delay = GeminiGate.backoff(
                            attempt, base=base_delay, cap=max_delay, retry_after_s=_server_retry_after_s(e)
                        )
                        if isinstance(e, _EmptyReplyError):
                            delay = min(delay, 0.2)  # nothing is overloaded; just ask again
                        if is_debug:
                            print(
                                f"[LLM:{stage_name}] Retry {attempt+1}/{stage_retries} "
                                f"in {delay:.1f}s: {e}"
                            )
                        if not GeminiGate.interruptible_sleep(delay, cancel_event):
                            return  # barge-in / cancel during the backoff: do not retry for a user who moved on
                    else:
                        # This stage is exhausted (or non-retryable) having
                        # yielded zero tokens. Break out of the attempt loop
                        # -- whether we now fall back to the next stage or
                        # give up for good is decided just below, once we're
                        # back outside this loop.
                        break

                finally:
                    if stream_iter is not None and hasattr(stream_iter, "close"):
                        try:
                            stream_iter.close()
                        except Exception as _exc:
                            swallowed(logger, "engine._stream_generic:1364", _exc)

            if stage_idx == 0:
                # CIRCUIT BREAKER FIX: record this turn's primary-backend
                # outcome. A full zero-token exhaustion (retries used up,
                # yielded_any still False) is what actually indicates
                # "primary is down" -- a partial mid-stream interruption
                # (yielded_any True) means the primary DID connect and
                # start responding, so that case is deliberately left
                # out of the failure count below.
                if stream_ok:
                    self._circuit_breaker_record_success()
                elif not yielded_any:
                    self._circuit_breaker_record_failure()

            if stream_ok:
                # This stage succeeded outright -- done.
                break

            if yielded_any:
                # Partial reply, already communicated via the "interrupted"
                # message above. Don't try a further backend mid-reply.
                break

            # This stage never yielded a single token. Move on to the next
            # stage (e.g. Gemini -> Ollama) if there is one, otherwise this
            # was the last chance and the user needs to be told.
            if is_last_stage:
                yield _STREAM_FAIL_MESSAGES.get(
                    self._lang, _STREAM_FAIL_MESSAGES["english"]
                )
            elif is_debug:
                print(
                    f"[LLM] '{stage_name}' unavailable — falling back to next backend."
                )

        full_reply = "".join(reply_parts).strip()
        # CRITICAL FIX: was `stream_ok or yielded_any` — a stream that
        # yielded SOME tokens before failing (yielded_any=True) still
        # got its incomplete text appended to history. Only a fully
        # completed stream (stream_ok) should be persisted; a partial/
        # interrupted reply is never appended, and the interrupted
        # fallback message itself was never in reply_parts to begin
        # with, so nothing further is needed to keep it out of history
        # or (downstream) long-term memory.
        if full_reply and stream_ok:
            self._append_history(prompt, full_reply)

    # ── Hot-path helpers (PRIORITY 2/3/8/9) ─────────────────────────────

    def _rag_context_budget(self, backend: Optional[str] = None) -> int:
        # PRIORITY-2 FIX: hard cap on how many tokens the ENTIRE RAG
        # memory block (wrapper text included) may consume, so a
        # handful of long/highly-relevant hits can never crowd out the
        # whole 4096-token Ollama context. Uses an explicit config value
        # if the project defines one; otherwise falls back to a small,
        # conservative fraction of whatever context size is already
        # configured (does NOT touch OLLAMA_NUM_CTX itself).
        # FALLBACK FIX: optional `backend` override, same rationale as
        # _trim_history_to_budget above.
        configured = getattr(self._cfg, "RAG_MAX_CONTEXT_TOKENS", None)
        if configured is not None:
            return int(configured)
        active_backend = backend or getattr(self._cfg, "LLM_BACKEND", "ollama")
        if active_backend == "gemini":
            ctx_tokens = int(getattr(self._cfg, "GEMINI_MAX_HISTORY_TOKENS", 30_000))
        else:
            ctx_tokens = int(getattr(self._cfg, "OLLAMA_NUM_CTX", 4096))
        return max(64, min(int(ctx_tokens * 0.15), int(getattr(self._cfg, "LLM_RAG_MAX_TOKENS", 320))))

    def _build_capped_memory_context(
        self, hits: list, cap: Optional[int] = None
    ) -> Tuple[Optional[str], int]:
        # PRIORITY-2 FIX: greedily include hits (highest-relevance first,
        # as returned by search()) only while the running token count —
        # PLUS a fixed allowance for the surrounding instructional
        # wrapper text added in _build_messages_ollama/
        # _build_contents_gemini — stays under _rag_context_budget().
        # FALLBACK FIX: optional explicit `cap` lets the Ollama-fallback
        # path re-cap the SAME hits to Ollama's smaller budget instead
        # of reusing whatever cap the primary (Gemini) backend used.
        if not hits:
            return None, 0
        try:
            from sara.core.security.untrusted import drop_flagged_hits

            hits = drop_flagged_hits(hits, "memory", cfg=self._cfg)
        except Exception:
            logger.exception("[security] memory hit filter failed; omitting memory context")
            return None, 0
        if not hits:
            return None, 0
        if cap is None:
            cap = self._rag_context_budget()
        wrapper_overhead = 40  # short fixed wrapper sentence, both backends
        available = max(0, cap - wrapper_overhead)

        kept_lines: list[str] = []
        used = 0
        for h in hits:
            text = h.text
            if getattr(h, "source", "") == "conversation":
                # An old exchange is only a pointer to what the user talked about. Its "Sara replied" half is the
                # model's own earlier answer, right or wrong, and quoting it back made wrong answers stick
                # ("first president: Nehru" said once, repeated on every later ask).
                text = text.split("Sara replied:", 1)[0].strip() or text
            line = f"- {text}"
            cost = _estimate_tokens(line)
            if used + cost > available:
                break
            kept_lines.append(line)
            used += cost

        if not kept_lines:
            return None, 0
        context = "\n".join(kept_lines)
        try:
            from sara.core.security.untrusted import wrap_untrusted

            wrapped = wrap_untrusted(context, "memory", cfg=self._cfg)
        except Exception:
            logger.exception("[security] memory wrap failed; omitting memory context")
            return None, 0
        extra = max(0, _estimate_tokens(wrapped) - _estimate_tokens(context))
        return wrapped, used + wrapper_overhead + extra

    def _get_fact_extract_pool(self) -> ThreadPoolExecutor:
        # LIFECYCLE FIX: double-checked locking — the fast path (executor
        # already exists) stays lock-free, and the lock is only taken on
        # the rare first-call race, so this doesn't add contention to
        # the hot path on every normal request.
        if self._fact_executor is None:
            with self._fact_executor_lock:
                if self._fact_executor is None:
                    self._fact_executor = ThreadPoolExecutor(
                        max_workers=1, thread_name_prefix="sara-fact-extract"
                    )
        return self._fact_executor

    def _secure_reference(self, reference_context: Optional[str]) -> Optional[str]:
        """Wrap caller-supplied reference text as untrusted data (T5)."""
        if not reference_context:
            return reference_context
        try:
            from sara.core.security.untrusted import wrap_untrusted

            return wrap_untrusted(reference_context, "reference", cfg=self._cfg)
        except Exception:
            logger.exception("[security] failed to wrap reference_context; dropping it")
            return None

    def _safe_extract_fact(self, prompt: str) -> None:
        # Runs on the background pool thread, not the hot path. Wrapped
        # in try/except here (rather than relying on callers to inspect
        # the Future) so a failure never surfaces anywhere.
        try:
            self._memory.maybe_extract_fact(prompt)
        except Exception as e:
            if getattr(self._cfg, "DEBUG_MODE", False):
                print(f"[LLM] Fact extraction failed (continuing): {e}")

    @staticmethod
    def _is_trivial_prompt(prompt: str) -> bool:
        # See _TRIVIAL_PROMPTS above for rationale. Lightweight
        # normalization only (lowercase + strip trailing punctuation) —
        # no regex/classifier/new dependency.
        normalized = prompt.strip().lower().strip(".,!?~ ")
        return normalized in SaraLLM._TRIVIAL_PROMPTS

    def _is_fallback_reply(self, reply: str) -> bool:
        # PRIORITY-8 FIX: used to decide whether a reply is one of our
        # own localized error/interrupted messages, so we don't pollute
        # long-term memory with "sorry, I'm having trouble" exchanges.
        # NOTE: despite the name, this has nothing to do with the Ollama
        # fallback BACKEND -- for that, see used_fallback_last_turn().
        reply = (reply or "").strip()
        return reply in _STREAM_FAIL_MESSAGES.values() or reply in _STREAM_INTERRUPTED_MESSAGES.values()

    def _filter_history_duplicates(self, hits: list, history: List[Tuple[str, str]]) -> list:
        # PRIORITY-9 FIX: drop retrieved long-term-memory hits whose text
        # is already present verbatim in the just-trimmed short-term
        # history window, so the same exchange isn't sent to the model
        # twice (once via history, once via the memory_context block).
        if not hits or not history:
            return hits
        existing = {f"User said: {u}\nSara replied: {a}" for u, a in history}
        return [h for h in hits if getattr(h, "text", None) not in existing]

    def _search_within_deadline(self, prompt: str) -> list:
        """Long-term memory search, but never longer than RAG_DEADLINE_S (default 0.8 s; 0 = wait as long as it takes).
        A slow embedding call (its own timeout is 15 s) must not hold back the first word of the reply: past the
        deadline the answer simply goes out without memory. The search keeps running in its worker and is discarded."""
        deadline = float(getattr(self._cfg, "RAG_DEADLINE_S", 0.8) or 0.0)
        if deadline <= 0:
            return self._memory.search(prompt)
        box: list = []

        def _go() -> None:
            try:
                box.append(self._memory.search(prompt))
            except Exception as exc:  # noqa: BLE001
                swallowed(logger, "llm.memory_search", exc)

        t = threading.Thread(target=_go, daemon=True, name="rag-search")
        t.start()
        t.join(timeout=deadline)
        if t.is_alive() or not box:
            logger.info("[LLM] memory search took longer than %.2f s; answering without it", deadline)
            return []
        return box[0]

    def _start_memory2_retrieval(self, prompt: str):
        """Start Memory 2.0 retrieval in a helper thread; None when disabled or unavailable."""
        try:
            import importlib
            import threading
            import time

            if not importlib.import_module("sara.core.memory2").is_enabled():
                return None
            module = importlib.import_module("sara.core.memory2.retrieve")
            budget_ms = int(getattr(self._cfg, "MEMORY2_RETRIEVAL_TIMEOUT_MS", 400) or 400)
        except Exception:
            return None
        box: dict = {}
        done = threading.Event()

        def _work() -> None:
            try:
                box["hits"] = list(module.retrieve(prompt, timeout_ms=budget_ms))
                box["question"] = bool(module.is_memory_question(prompt))
            except Exception as exc:
                logger.warning("[Memory2] retrieval helper failed (%s)", type(exc).__name__)
            finally:
                done.set()

        threading.Thread(target=_work, name="mem2-retrieve", daemon=True).start()
        return done, box, budget_ms, time.monotonic()

    def _merge_memory2_hits(self, hits: list, job) -> list:
        """Put Memory 2.0 hits first; add the fixed abstention line when both stores are empty."""
        if job is None:
            return hits
        try:
            import time

            from sara.core.rag import MemoryHit

            done, box, budget_ms, started = job
            wait_s = max(0.0, budget_ms / 1000.0 - (time.monotonic() - started))
            if not done.wait(wait_s) or "hits" not in box:
                return hits
            extra = [
                MemoryHit(id=-int(h.id), text=h.text, score=float(h.score), source="memory2", timestamp=h.when)
                for h in box["hits"]
            ]
            if not extra and not hits and box.get("question"):
                extra = [
                    MemoryHit(
                        id=0,
                        text="I have no stored memory that answers this question; say you do not know instead of guessing.",
                        score=0.0,
                        source="memory2",
                        timestamp="",
                    )
                ]
            return extra + list(hits) if extra else hits
        except Exception as exc:
            logger.warning("[Memory2] merge failed (%s)", type(exc).__name__)
            return hits

    # ── Backend stream openers ─────────────────────────────────────────

    def _open_ollama_stream(
        self,
        prompt: str,
        history: List[Tuple[str, str]],
        memory_context: Optional[str] = None,
        reference_context: Optional[str] = None,
        model_override: Optional[str] = None,
    ):
        client = _get_ollama_client(self._cfg)
        if not client:
            # PRIORITY-7 FIX: was a bare RuntimeError, indistinguishable
            # from a transient one — see _ClientUnavailableError above.
            raise _ClientUnavailableError("Ollama client not loaded.")

        reference_context = self._secure_reference(reference_context)
        messages = self._build_messages_ollama(prompt, history, memory_context, reference_context)
        raw_stream = client.chat(
            model=model_override
            or (
                self._ollama_fast_model_name
                if _is_simple_query(prompt)
                else self._ollama_model_name
            ),
            messages=messages,
            stream=True,
            think=False,
            options={
                "num_predict": int(getattr(self._cfg, "OLLAMA_NUM_PREDICT", 300)),
                **ollama_load_options(self._cfg),
                "temperature": float(getattr(self._cfg, "OLLAMA_TEMPERATURE", 0.4)),
                "top_k": int(getattr(self._cfg, "OLLAMA_TOP_K", 40)),
                "top_p": float(getattr(self._cfg, "OLLAMA_TOP_P", 0.9)),
                "repeat_penalty": float(
                    getattr(self._cfg, "OLLAMA_REPEAT_PENALTY", 1.15)
                ),
            },
            keep_alive=getattr(self._cfg, "OLLAMA_KEEP_ALIVE", "5m"),
        )

        def _iter():
            for chunk in raw_stream:
                if getattr(chunk, "done", False):
                    _log_ollama_timing(chunk)
                yield getattr(getattr(chunk, "message", None), "content", None)

        return _iter()

    def _open_gemini_stream(
        self,
        prompt: str,
        history: List[Tuple[str, str]],
        memory_context: Optional[str] = None,
        reference_context: Optional[str] = None,
        model_override: Optional[str] = None,
    ):
        client = _get_gemini_client(self._cfg)
        if not client:
            # PRIORITY-7 FIX: was a bare RuntimeError — see _ClientUnavailableError above.
            raise _ClientUnavailableError("Gemini client not initialized.")

        from google.genai import types

        reference_context = self._secure_reference(reference_context)
        contents = self._build_contents_gemini(prompt, history, memory_context, reference_context)

        used_model = model_override or (
            self._gemini_fast_model_name if _is_simple_query(prompt) else self._gemini_model_name
        )
        _budget = getattr(self._cfg, "GEMINI_THINKING_BUDGET", None)
        gate = getattr(self, "_gate", None)
        if gate is not None:
            # P15 failover: the requested model, then the main / fast Gemini models; none allowed -> raise at once
            # (non-transient) so the stage loop hands the turn to the local model without any backoff.
            allowed = gate.choose(used_model, (self._gemini_model_name, self._gemini_fast_model_name))
            if allowed is None:
                raise _ClientUnavailableError("Gemini quota gate closed (rate limit / breaker); using the local model.")
            used_model = allowed
            gate.note_request(used_model)
        try:
            raw_stream = client.models.generate_content_stream(
                model=used_model,
                contents=contents,
                config=_build_gemini_generate_config(
                    types,
                    None,  # a streamed reply can legitimately run long: no whole-request I/O timeout here
                    model=used_model,
                    thinking_budget=_budget,
                    system_instruction=self.system_instruction,
                    temperature=float(getattr(self._cfg, "GEMINI_TEMPERATURE", 0.7)),
                    top_p=float(getattr(self._cfg, "GEMINI_TOP_P", 0.9)),
                    top_k=int(getattr(self._cfg, "GEMINI_TOP_K", 40)),
                    max_output_tokens=int(getattr(self._cfg, "GEMINI_MAX_OUTPUT_TOKENS", 200)),
                ),
            )
        except Exception as exc:
            self._gate_note_failure(gate, used_model, exc)
            raise

        def _iter():
            try:
                for chunk in raw_stream:
                    yield getattr(chunk, "text", None)
            except Exception as exc:
                self._gate_note_failure(gate, used_model, exc)
                raise
            if gate is not None:
                gate.note_result(used_model, True)

        return _iter()

    @staticmethod
    def _gate_note_failure(gate, model: str, exc: BaseException) -> None:
        if gate is None:
            return
        asked = _server_retry_after_s(exc)
        # a Retry-After of an hour or more is a daily-quota 429: block this model at once
        gate.note_result(model, False, retry_after_s=asked, hard=bool(asked and asked >= 3600))

    # ── Public streaming API ───────────────────────────────────────────

    def generate_response_stream(
        self, prompt: str, reference_context: Optional[str] = None
    ) -> Iterator[str]:
        """
        Stream a chat reply for `prompt`.

        reference_context (NEW, optional): a short plain-text description
        of still-fresh ctx["context_state"]["recent_entities"] (see
        sara.orchestrator.intent_handlers._describe_recent_entities()),
        passed by _handle_command() only when _route_chat_message()
        detects an unresolved pronoun/reference ("it", "uska", "wo", ...)
        in this turn that plausibly points at one of them. Injected into
        the prompt as an additional system-role message (Ollama) / fake
        user+"Understood." turn (Gemini) -- the SAME established pattern
        already used below for the RAG memory_context block -- so the
        model treats it as "what the user is likely referring to", not a
        fact to restate verbatim. Defaults to None, so every existing
        caller that doesn't pass it behaves exactly as before this
        parameter existed.
        """
        prompt = (prompt or "").strip()
        if not prompt:
            nudges = {
                "hindi": "Bhai kuch toh poochho, main yahaan khali nahi baitha.",
                "hinglish": "Bol yaar kuch — main sun raha hoon.",
            }
            yield nudges.get(self._lang, "Please provide a valid question or command.")
            return

        # v7: absorb any still-in-progress cold-start warm-up HERE, with a
        # bounded wait, instead of racing it. Every call after the first
        # returns instantly (the Event is already set), so this adds real
        # latency exactly once — the first time the brain is actually used
        # — rather than letting a cold Ollama model produce a spurious
        # timeout on whatever happens to be the first real user command.
        if _current_cancel_event().is_set():
            return

        _t_mark("llm_req")

        warm_wait_s = float(getattr(self._cfg, "LLM_WARMUP_WAIT_S", 20.0))
        warm = self.wait_until_warm(timeout=warm_wait_s)
        if not warm.ok and getattr(self._cfg, "DEBUG_MODE", False):
            print(
                f"[LLM] Proceeding without confirmed warm-up ({warm.error}) — "
                f"first request may be slower than usual."
            )

        # PRIORITY-5 FIX: _tod previously only refreshed on set_language()/
        # clear_memory(), so a long-running session could keep saying
        # "good morning" into the evening. _time_of_day() is a cheap call
        # (time-of-day bucket lookup) so it's fine to call every turn —
        # the EXPENSIVE part (_build_and_cache_system_instruction, which
        # re-renders the whole prompt and re-estimates its tokens) only
        # runs when the bucket actually changed.
        current_tod = _time_of_day(self._tz, self._lang)
        if current_tod != self._tod:
            self._tod = current_tod
            self._build_and_cache_system_instruction()

        trivial = self._is_trivial_prompt(prompt)

        gloss_box: list = []
        gloss_thread = None
        self._gloss = None
        if self._needs_gloss(prompt):
            gloss_thread = threading.Thread(
                target=lambda: gloss_box.append(self._english_gloss(prompt)), daemon=True, name="llm-gloss"
            )
            gloss_thread.start()

        # PRODUCTION-AUDIT ADDITION (Phase 2 — RAG): retrieval happens on
        # the hot path right before the LLM call, so it must be bounded
        # and must never raise into the response — LongTermMemory.search()
        # already guarantees both (internal embedding-call timeout,
        # returns [] on any failure) so no extra try/except is needed
        # here, but it's added anyway as defense-in-depth since this is
        # a novel integration point.
        #
        # PRIORITY-1/2/4 FIX: history is trimmed FIRST, reserving the
        # RAG hard-cap (_rag_context_budget()) up front rather than the
        # exact-but-not-yet-known memory_context size. This sidesteps
        # the chicken-and-egg problem (trimming needs the memory token
        # cost; deduping the memory hits needs the trimmed history) with
        # no extra pass: the reserved amount is always >= what RAG will
        # actually use (memory_context is hard-capped to the same
        # budget), so the context-budget math stays correct, and
        # dedup below now runs against the REAL trimmed history.
        rag_budget = self._rag_context_budget() if (self._memory is not None and not trivial) else 0
        history = self._trim_history_to_budget(prompt, extra_tokens=rag_budget)

        memory_context = None
        memory_context_tokens = 0
        hits: list = []
        if self._memory is not None and not trivial:
            try:
                _m2_job = self._start_memory2_retrieval(prompt)
                hits = self._search_within_deadline(prompt)
                hits = self._merge_memory2_hits(hits, _m2_job)
                # PRIORITY-9 FIX (now against the actual trimmed history,
                # not the full untrimmed deque — see PRIORITY-4 above):
                # drop hits that duplicate what's already going into the
                # history window being sent to the model.
                hits = self._filter_history_duplicates(hits, history)
                memory_context, memory_context_tokens = self._build_capped_memory_context(hits)
                if memory_context and getattr(self._cfg, "DEBUG_MODE", False):
                    print(
                        f"[LLM] RAG retrieved {len(hits)} memor{'y' if len(hits)==1 else 'ies'} "
                        f"(top score={hits[0].score:.2f})"
                    )
            except Exception as e:
                if getattr(self._cfg, "DEBUG_MODE", False):
                    print(f"[LLM] RAG retrieval failed (continuing without it): {e}")

            # PRIORITY-3 FIX: fact extraction submitted to the bounded
            # background pool instead of running inline — keeps this a
            # true fire-and-forget as the original comment intended,
            # without blocking the hot path even briefly, and without
            # spawning an unbounded thread per request.
            self._get_fact_extract_pool().submit(self._safe_extract_fact, prompt)

        if gloss_thread is not None:
            gloss_thread.join(timeout=3.0)
            self._gloss = (prompt, gloss_box[0] if gloss_box else None)

        router = _router()
        choice = None
        override: Optional[str] = None
        cascade_tier = None
        tier_labels: Dict[str, str] = {}
        try:
            if router is not None and router.mode != "off":
                router.note_user_turn(prompt)
                choice = router.choose(
                    prompt, {"memory_injected": bool(hits), "depth": router.depth()}
                )
                if choice.decision_id:
                    router.bind_turn(choice.decision_id, _t_turn_id())
                    override = router.model_for(choice, self._primary_backend)
                    cascade_tier = router.cascade(choice)
                    if cascade_tier is not None and cascade_tier.backend != self._primary_backend:
                        cascade_tier = None
                    if self._primary_backend == "ollama":
                        legacy_model = (
                            self._ollama_fast_model_name
                            if _is_simple_query(prompt)
                            else self._ollama_model_name
                        )
                    else:
                        legacy_model = (
                            self._gemini_fast_model_name
                            if _is_simple_query(prompt)
                            else self._gemini_model_name
                        )
                    used_model = override or legacy_model
                    for tier in router.tiers():
                        if tier.backend == self._primary_backend and tier.model == used_model:
                            tier_labels[self._primary_backend] = tier.name
                            break
        except Exception:
            logger.warning("[router] routing step failed; using the legacy model selection")
            router, choice, override, cascade_tier = None, None, None, None
            tier_labels = {}

        def _open_primary(attempt: int):
            extra = {"model_override": override} if override else {}
            return (
                self._open_ollama_stream(prompt, history, memory_context, reference_context, **extra)
                if self._primary_backend == "ollama"
                else self._open_gemini_stream(prompt, history, memory_context, reference_context, **extra)
            )

        # FALLBACK FIX: build an ordered list of (label, opener) stages.
        # Stage 0 is always the configured primary backend. When Gemini
        # is primary and LLM_FALLBACK_ENABLED is true, a second stage
        # using the local Ollama model is appended -- _stream_generic
        # only reaches it if Gemini fails to yield a single token (no
        # network, quota/rate-limit exhausted, auth error, etc.).
        stages = [(self._primary_backend, _open_primary)]
        if cascade_tier is not None:

            def _open_cascade(attempt: int, _model: str = cascade_tier.model):
                extra = {"model_override": _model}
                return (
                    self._open_ollama_stream(prompt, history, memory_context, reference_context, **extra)
                    if self._primary_backend == "ollama"
                    else self._open_gemini_stream(prompt, history, memory_context, reference_context, **extra)
                )

            stages.append((cascade_tier.name, _open_cascade))
            tier_labels[cascade_tier.name] = cascade_tier.name
        if self._fallback_enabled:

            def _open_ollama_fallback(attempt: int):
                # FALLBACK FIX: don't reuse `history`/`memory_context` as
                # computed above -- those were sized for Gemini's much
                # larger GEMINI_MAX_HISTORY_TOKENS budget and could
                # silently overflow Ollama's typically much smaller
                # OLLAMA_NUM_CTX. Recompute both, sized for Ollama, from
                # the same underlying short-term history / RAG `hits`.
                fb_rag_budget = (
                    self._rag_context_budget(backend="ollama")
                    if (self._memory is not None and not trivial)
                    else 0
                )
                fb_history = self._trim_history_to_budget(
                    prompt, extra_tokens=fb_rag_budget, backend="ollama"
                )
                fb_hits = self._filter_history_duplicates(hits, fb_history)
                fb_memory_context, _ = self._build_capped_memory_context(
                    fb_hits, cap=fb_rag_budget or None
                )
                # FIX (alongside this feature): without passing
                # reference_context through here too, a turn that fell
                # back from Gemini to Ollama would silently lose the
                # pronoun/reference hint that _open_primary() above
                # would otherwise have included -- same content, same
                # user turn, so the fallback stage must carry it as well.
                return self._open_ollama_stream(prompt, fb_history, fb_memory_context, reference_context)

            stages.append((_FALLBACK_STAGE_LABEL, _open_ollama_fallback))
        elif (
            self._primary_backend == "ollama"
            and getattr(self._cfg, "LLM_FALLBACK_ENABLED", True)
            and getattr(self._cfg, "GEMINI_API_KEY", "")
        ):
            # Local-first, but a stopped Ollama must not leave the user with
            # only a "glitch" message when a cloud key is configured.
            def _open_gemini_fallback(attempt: int):
                return self._open_gemini_stream(prompt, history, memory_context, reference_context)

            stages.append((_GEMINI_FALLBACK_STAGE_LABEL, _open_gemini_fallback))

        if router is None or choice is None or not choice.decision_id:
            yield from self._stream_generic(prompt, stages)
        else:

            def _on_rate_limit(stage: str) -> None:
                name = tier_labels.get(stage)
                if name:
                    router.note_rate_limited(name)

            started = time.monotonic()
            produced = False
            completed = False
            try:
                for piece in self._stream_generic(
                    prompt,
                    stages,
                    tier_labels=tier_labels or None,
                    on_rate_limit=_on_rate_limit,
                ):
                    if piece.strip() and not self._is_fallback_reply(piece):
                        produced = True
                    yield piece
                completed = True
            finally:
                if completed and not _current_cancel_event().is_set():
                    with self._last_stage_lock:
                        served = self._last_stage_used
                    _router_report(
                        router,
                        choice.decision_id,
                        started,
                        produced,
                        produced and served not in (None, self._primary_backend),
                    )
        _t_mark("llm_done")

        # PRODUCTION-AUDIT ADDITION (Phase 2 — RAG): ingest this exchange
        # into long-term memory AFTER it completes, so future turns (even
        # in a later session) can recall it. Fire-and-forget — add_memory()
        # never blocks or raises. Uses self._history's own dedup rule (the
        # most recently appended pair) rather than re-deriving the reply
        # text here, since _stream_generic() already appended it via
        # _append_history() as a side effect of the yield above.
        if _current_cancel_event().is_set():
            return
        if self._memory is not None and not trivial:
            with self._history_lock:
                last_pair = self._history[-1] if self._history else None
            if (
                last_pair is not None
                and last_pair[0] == prompt
                and not self._is_fallback_reply(last_pair[1])
                and not last_pair[0].lstrip().startswith("You are extracting durable")
            ):
                exchange_text = (
                    f"User said: {last_pair[0]}\nSara replied: {last_pair[1]}"
                )
                self._memory.add_memory(exchange_text, source="conversation")

    # ── Non-streaming ──────────────────────────────────────────────────

    def generate_response(self, prompt: str) -> str:
        return " ".join(
            s.strip() for s in self.generate_response_stream(prompt)
        ).strip()

    def generate_task(
        self,
        prompt: str,
        *,
        system: str = _TASK_SYSTEM_PROMPT,
        max_tokens: int = 1500,
        timeout_s: float = 90.0,
    ) -> str:
        """One stateless model call for background work (memory
        extraction, consolidation). Unlike generate_response() it uses no
        chat persona, writes nothing into the conversation history, keeps
        the reply's newlines and symbols (no sentence joining or markdown
        stripping), and has its own token budget instead of the spoken
        reply cap. E2E 2026-10-30: through generate_response() the Memory2
        JSON was cut at OLLAMA_NUM_PREDICT=300 tokens (zero facts ever
        saved), "lives_in" lost its underscore, and every extraction
        prompt landed in the chat history. Raises RuntimeError on failure;
        the message names the failure kind (e.g. "quota")."""
        from sara.core.llm.provider_runtime import generate_short

        brain = self

        class _Breaker:
            def active(self) -> bool:
                return bool(brain.primary_breaker_active())

            def record(self, ok: bool) -> None:
                brain.note_primary_result(ok)

            def trip_for(self, seconds: float) -> None:
                brain.trip_primary_for(seconds)

        result = generate_short(
            prompt, system, self._cfg,
            timeout_s=timeout_s, max_tokens=max_tokens, breaker=_Breaker(),
        )
        if result.text is None:
            raise RuntimeError(f"task generation failed: {result.failure}")
        return result.text

    # ── Summarization ─────────────────────────────────────────────────

    def summarize_text(self, text: str) -> str:
        text = (text or "").strip()
        if not text:
            empties = {
                "hindi": "Bhai content hi nahi hai summarize karne ke liye.",
                "hinglish": "Yaar kuch diya hi nahi summarize karne ko.",
            }
            return empties.get(self._lang, "There's no content to summarize.")

        max_tokens = int(getattr(self._cfg, "OLLAMA_SUMMARY_NUM_CTX", 8192)) - 300
        max_words = int(max_tokens * 0.75)
        words = text.split()
        if len(words) > max_words:
            text = " ".join(words[:max_words]) + "..."

        try:
            from sara.core.security.untrusted import prepare_for_llm

            prepared = prepare_for_llm(
                text, "summary_input", cfg=self._cfg, lang=self._lang
            )
        except Exception:
            logger.exception("[security] summarize_text guard failed")
            return _SUMMARY_FAIL_MESSAGES.get(
                self._lang, _SUMMARY_FAIL_MESSAGES["english"]
            )
        if prepared.blocked:
            return prepared.prefix

        if getattr(self._cfg, "LLM_BACKEND", "ollama") == "ollama":
            summary = self._summarize_ollama(prepared.text)
        else:
            summary = self._summarize_gemini(prepared.text)
        return f"{prepared.prefix}{summary}" if prepared.prefix else summary

    def _summarize_ollama(self, text: str) -> str:
        client = _get_ollama_client(self._cfg)
        if not client:
            return _SUMMARY_FAIL_MESSAGES.get(
                self._lang, _SUMMARY_FAIL_MESSAGES["english"]
            )
        system_prompt = _SUMMARY_SYSTEM_PROMPTS.get(
            self._lang, _SUMMARY_SYSTEM_PROMPTS["english"]
        )

        last_exc: Optional[Exception] = None
        for attempt in range(3):
            if attempt:
                time.sleep(1.0 * attempt)
            try:
                resp = client.chat(
                    model=self.model_name,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": text},
                    ],
                    think=False,
                    options={
                        "num_predict": 200,
                        **ollama_load_options(self._cfg),
                        "num_ctx": getattr(self._cfg, "OLLAMA_SUMMARY_NUM_CTX", 8192),
                    },
                    keep_alive=getattr(self._cfg, "OLLAMA_KEEP_ALIVE", "5m"),
                )
                return (resp.message.content or "").strip() or "Could not summarize."
            except Exception as e:
                last_exc = e
                if getattr(self._cfg, "DEBUG_MODE", False):
                    print(f"[LLM] summarize_ollama attempt {attempt+1} failed: {e}")
        # BUGFIX: last_exc used to be assigned every attempt and then
        # discarded — in production (DEBUG_MODE off) the real reason for
        # the failure was never recorded anywhere, only the debug print
        # above showed it. Log it unconditionally now so ops/logs always
        # capture the actual cause, while the TTS-safe friendly message
        # below is still what gets returned/spoken (never the raw
        # exception text).
        logger.error(
            f"[LLM] summarize_ollama failed after 3 attempts: {last_exc}"
        )
        return _SUMMARY_FAIL_MESSAGES.get(self._lang, _SUMMARY_FAIL_MESSAGES["english"])

    def _summarize_gemini(self, text: str) -> str:
        client = _get_gemini_client(self._cfg)
        if not client:
            return _SUMMARY_FAIL_MESSAGES.get(
                self._lang, _SUMMARY_FAIL_MESSAGES["english"]
            )
        system_prompt = _SUMMARY_SYSTEM_PROMPTS.get(
            self._lang, _SUMMARY_SYSTEM_PROMPTS["english"]
        )

        last_exc: Optional[Exception] = None
        for attempt in range(3):
            if attempt:
                time.sleep(1.0 * attempt)
            try:
                from google.genai import types

                resp = client.models.generate_content(
                    model=self.model_name,
                    contents=[{"role": "user", "parts": [{"text": text}]}],
                    config=_build_gemini_generate_config(
                        types,
                        None,
                        model=self.model_name,
                        system_instruction=system_prompt,
                        temperature=0.5,
                    ),
                )
                return (resp.text or "").strip() or "Could not summarize."
            except Exception as e:
                last_exc = e
                if getattr(self._cfg, "DEBUG_MODE", False):
                    print(f"[LLM] summarize_gemini attempt {attempt+1} failed: {e}")
        # BUGFIX: same as _summarize_ollama above — surface the real
        # exception unconditionally via logger, keep the spoken/returned
        # text friendly and TTS-safe.
        logger.error(
            f"[LLM] summarize_gemini failed after 3 attempts: {last_exc}"
        )
        return _SUMMARY_FAIL_MESSAGES.get(self._lang, _SUMMARY_FAIL_MESSAGES["english"])

    # ── Memory ────────────────────────────────────────────────────────

    def clear_memory(self) -> None:
        with self._history_lock:
            self._history.clear()
        self._tod = _time_of_day(self._tz, self._lang)
        self._build_and_cache_system_instruction()

    def get_history_length(self) -> int:
        with self._history_lock:
            return len(self._history)

    def get_history_snapshot(self) -> List[Tuple[str, str]]:
        with self._history_lock:
            return list(self._history)

    # ── Debug ─────────────────────────────────────────────────────────

    def _log_init(self) -> None:
        fallback_note = (
            f" | fallback=ollama({self._ollama_model_name})"
            if self._fallback_enabled
            else ""
        )
        print(
            f"[LLM] Ready — backend={self._primary_backend} | "
            f"model={self.model_name}{fallback_note} | "
            f"memory={self._cfg.MAX_MEMORY_EXCHANGES} exchanges | "
            f"lang={self._lang}"
        )