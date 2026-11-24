"""
CACI Conversational Intelligence Regression Tests
==================================================
Covers the two confirmed bugs fixed in 2026-11:

  Bug A – _REFERENCE/_EXPLAIN regex false positives caused ordinary open-ended
           conversational questions (e.g. "what is the best in this world") to
           be intercepted by the CACI follow-up resolver instead of reaching
           the LLM.

  Bug B – Generic CACI clarification / dispatcher fallback strings were stored
           in SaraLLM._history, causing small local models (qwen3:4b) to enter
           in-context attractor loops that repeated the refusal template.

  Bug C – Cross-turn guard: even if Bug B write-filter is somehow bypassed,
           _build_messages_ollama must silently skip refusal pairs when
           assembling the Ollama prompt.

No live Ollama or running application is required: all tests use unit-level
mocks and direct API calls.
"""
from __future__ import annotations

import sys
import os
import types
import unittest
from collections import deque
from unittest.mock import MagicMock, patch

# ---------------------------------------------------------------------------
# Make sure the project root is on sys.path regardless of how pytest is invoked
# ---------------------------------------------------------------------------
_PROJECT_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


# ===========================================================================
# A.  RESOLVER FALSE-POSITIVE TESTS
# ===========================================================================

class TestResolverFalsePositives(unittest.TestCase):
    """Ordinary open-ended questions must NOT be classified as reference_requested."""

    def _make_context(self, refs=(), actions=()):
        """Return a minimal SessionContext stub with no active entities."""
        ctx = MagicMock()
        ctx.fresh_entity_references.return_value = list(refs)
        ctx.recent_successful_actions.return_value = list(actions)
        ctx.latest_reference_set_id = None
        ctx.reference_set_item = MagicMock(return_value=None)
        return ctx

    def _resolve(self, text, intent=None, ctx=None):
        from sara.core.conversation.resolver import resolve_followup
        if ctx is None:
            ctx = self._make_context()
        return resolve_followup(text, context=ctx, detected_intent=intent or "chat")

    # ---- Phrases that must NOT trigger reference_requested ----------------

    def test_what_is_best_in_this_world(self):
        result = self._resolve("what is the best in this world")
        self.assertNotEqual(result.category.name, "ENTITY_REFERENCE",
            "'what is the best in this world' must not trigger ENTITY_REFERENCE")
        # Must fall through to NEW_INTENT/chat
        self.assertEqual(result.canonical_intent_candidate, "chat")

    def test_which_thing_is_bestest_one_in_this_world(self):
        result = self._resolve("which thing is bestest one in this world")
        self.assertEqual(result.canonical_intent_candidate, "chat")

    def test_what_is_happening_in_this_country(self):
        result = self._resolve("what is happening in this country")
        self.assertEqual(result.canonical_intent_candidate, "chat")

    def test_who_is_greatest_leader_in_this_era(self):
        result = self._resolve("who is the greatest leader in this era")
        self.assertEqual(result.canonical_intent_candidate, "chat")

    def test_what_is_meaning_of_life(self):
        result = self._resolve("what is the meaning of life")
        self.assertEqual(result.canonical_intent_candidate, "chat")

    def test_tell_me_which_is_best_thing_or_feeling(self):
        result = self._resolve("tell me which is best thing or feeling in this world")
        self.assertEqual(result.canonical_intent_candidate, "chat")

    def test_what_is_this_world_made_of(self):
        result = self._resolve("what is this world made of")
        self.assertEqual(result.canonical_intent_candidate, "chat")

    def test_how_does_this_technology_work(self):
        result = self._resolve("how does this technology work")
        self.assertEqual(result.canonical_intent_candidate, "chat")

    # ---- Phrases that MUST still trigger reference detection ---------------

    def test_explain_this_with_entity(self):
        """'explain this' with one live entity → ENTITY_REFERENCE."""
        ref = MagicMock()
        ref.reference_id = "entity-1"
        ctx = self._make_context(refs=[ref])
        result = self._resolve("explain this", ctx=ctx)
        self.assertEqual(result.category.name, "ENTITY_REFERENCE")

    def test_open_it_with_entity(self):
        """'open it' with one live entity → ENTITY_REFERENCE."""
        ref = MagicMock()
        ref.reference_id = "entity-2"
        ctx = self._make_context(refs=[ref])
        result = self._resolve("open it", ctx=ctx)
        self.assertEqual(result.category.name, "ENTITY_REFERENCE")

    def test_explain_this_without_entity_gives_clarification(self):
        """'explain this' with no entities → clarification (not error, not chat)."""
        result = self._resolve("explain this")
        # Should be ENTITY_REFERENCE with clarification_required, not chat
        self.assertEqual(result.category.name, "ENTITY_REFERENCE")
        self.assertTrue(result.clarification_required)

    def test_hindi_reference_isko_band_karo_with_entity(self):
        """'isko band karo' (Hindi) must still trigger entity reference."""
        ref = MagicMock()
        ref.reference_id = "entity-3"
        ctx = self._make_context(refs=[ref])
        result = self._resolve("isko band karo", intent="close_app", ctx=ctx)
        self.assertEqual(result.category.name, "ENTITY_REFERENCE")

    def test_short_bare_this(self):
        """Very short text 'this?' with one entity → ENTITY_REFERENCE."""
        ref = MagicMock()
        ref.reference_id = "entity-4"
        ctx = self._make_context(refs=[ref])
        result = self._resolve("this?", ctx=ctx)
        self.assertEqual(result.category.name, "ENTITY_REFERENCE")

    def test_open_that_file_with_operation(self):
        """'open that file' has _REFERENCE_OPERATION match → ENTITY_REFERENCE."""
        ref = MagicMock()
        ref.reference_id = "entity-5"
        ctx = self._make_context(refs=[ref])
        result = self._resolve("open that file", ctx=ctx)
        self.assertEqual(result.category.name, "ENTITY_REFERENCE")

    def test_that_world_no_reference(self):
        """'that world is fictional' – 'that' before 'world' (5 chars) must NOT be referential."""
        result = self._resolve("that world is fictional tell me about it more")
        # Should NOT be ENTITY_REFERENCE (no entity, and "that world" is a determiner)
        self.assertNotEqual(result.category.name, "ENTITY_REFERENCE",
            "'that world is fictional' has 'that' as determiner before 'world'")


# ===========================================================================
# B.  ENGINE HISTORY POISONING TESTS
# ===========================================================================

def _make_minimal_engine():
    """
    Import SaraLLM and instantiate it with the minimum stubs so the class
    can be constructed without a live Ollama / GPU process.
    """
    # Patch heavy optional dependencies before importing engine
    for mod in [
        "sara.core.telemetry", "sara.core.router", "sara.core.rolling_summary",
        "sara.core.diag",
    ]:
        if mod not in sys.modules:
            sys.modules[mod] = types.ModuleType(mod)

    # Provide stub swallowed contextmanager
    diag = sys.modules["sara.core.diag"]
    if not hasattr(diag, "swallowed"):
        from contextlib import suppress
        diag.swallowed = suppress  # type: ignore

    # Rolling summary stub
    rs = sys.modules["sara.core.rolling_summary"]
    if not hasattr(rs, "RollingSummary"):
        class _RS:
            line = ""
            def push(self, *a, **kw): pass
        rs.RollingSummary = _RS  # type: ignore

    # telemetry stubs
    tel = sys.modules["sara.core.telemetry"]
    for fn in ("annotate", "mark", "current_turn_id"):
        if not hasattr(tel, fn):
            setattr(tel, fn, lambda *a, **kw: None)

    from config import Config
    from sara.core.llm.engine import SaraLLM

    cfg = MagicMock(spec=Config)
    cfg.MAX_MEMORY_EXCHANGES = 10
    cfg.HISTORY_MAX_CHARS = 10000
    cfg.ROUTER_MODE = "off"
    cfg.GEMINI_API_KEY = ""
    cfg.USE_GEMINI = False
    cfg.GEMINI_MODEL = ""
    cfg.OLLAMA_MODEL = "test-model"
    cfg.OLLAMA_HOST = "127.0.0.1"
    cfg.OLLAMA_PORT = 11434
    cfg.OLLAMA_GPU_LAYERS = 0
    cfg.OLLAMA_CONTEXT_WINDOW = 2048
    cfg.OLLAMA_THREADS = 4
    cfg.LANGUAGE = "en"

    with patch("sara.core.llm.engine._get_ollama_client", return_value=None), \
         patch("sara.core.llm.engine._get_gemini_client", return_value=None), \
         patch("sara.core.llm.engine.register_gate", return_value=None):
        llm = SaraLLM.__new__(SaraLLM)
        llm._cfg = cfg
        llm._history_lock = __import__("threading").Lock()
        llm._history = deque(maxlen=cfg.MAX_MEMORY_EXCHANGES)
        llm._rolling = None
        llm.system_instruction = "You are Sara."

    return llm


class TestEngineHistoryPoisoning(unittest.TestCase):
    """record_exchange must not store generic refusal strings in _history."""

    def setUp(self):
        self.llm = _make_minimal_engine()

    def test_normal_reply_is_stored(self):
        self.llm.record_exchange(
            "What is the capital of France?",
            "Paris is the capital of France.",
        )
        self.assertEqual(len(self.llm._history), 1)
        self.assertEqual(self.llm._history[0][1], "Paris is the capital of France.")

    def test_generic_refusal_is_not_stored(self):
        self.llm.record_exchange(
            "which thing is bestest one in this world",
            "I don't understand \"which thing is bestest one in this world\". "
            "Please rephrase your question clearly.",
        )
        self.assertEqual(len(self.llm._history), 0,
            "Generic refusal must not be stored in _history deque")

    def test_please_rephrase_alone_is_not_stored(self):
        self.llm.record_exchange("huh", "Please rephrase your question.")
        self.assertEqual(len(self.llm._history), 0)

    def test_which_item_clarification_is_not_stored(self):
        self.llm.record_exchange(
            "open that",
            "Which item are you referring to?",
        )
        self.assertEqual(len(self.llm._history), 0)

    def test_what_should_i_explain_clarification_not_stored(self):
        self.llm.record_exchange("explain this", "What should I explain?")
        self.assertEqual(len(self.llm._history), 0)

    def test_history_continues_after_refusal_skipped(self):
        """After a skipped refusal, a real reply is stored normally."""
        self.llm.record_exchange("huh", "Please rephrase your question.")
        self.llm.record_exchange("What is AI?", "AI stands for Artificial Intelligence.")
        self.assertEqual(len(self.llm._history), 1)
        self.assertEqual(self.llm._history[0][0], "What is AI?")

    def test_blank_reply_is_not_stored(self):
        self.llm.record_exchange("hello", "")
        self.assertEqual(len(self.llm._history), 0)

    def test_blank_input_is_not_stored(self):
        self.llm.record_exchange("", "some reply")
        self.assertEqual(len(self.llm._history), 0)


# ===========================================================================
# C.  CROSS-TURN GUARD TEST (_build_messages_ollama history filter)
# ===========================================================================

class TestCrossTurnHistoryFilter(unittest.TestCase):
    """_build_messages_ollama must silently skip history pairs that contain
    a generic refusal in the assistant slot, even if they were written before
    the write-time guard was deployed (e.g. loaded from DB via load_history)."""

    def setUp(self):
        self.llm = _make_minimal_engine()

    def _inject_history_directly(self, pairs):
        """Bypass record_exchange to simulate old DB-loaded poisoned history."""
        for u, a in pairs:
            self.llm._history.append((u, a))

    def test_refusal_pair_excluded_from_prompt(self):
        self._inject_history_directly([
            ("which thing is bestest one in this world",
             "I don't understand that. Please rephrase your question clearly."),
            ("What is AI?", "AI is Artificial Intelligence."),
        ])
        history_snapshot = list(self.llm._history)

        from sara.core.llm.engine import _is_refusal_response, _clip_history

        # Simulate the loop logic from _build_messages_ollama
        msgs = [{"role": "system", "content": "You are Sara."}]
        for u, a in history_snapshot:
            if _is_refusal_response(a):
                continue
            msgs.append({"role": "user", "content": _clip_history(u)})
            msgs.append({"role": "assistant", "content": _clip_history(a)})

        # Only the clean pair should appear; the refusal pair must be absent
        user_msgs = [m["content"] for m in msgs if m["role"] == "user"]
        assistant_msgs = [m["content"] for m in msgs if m["role"] == "assistant"]
        self.assertIn("What is AI?", user_msgs)
        self.assertNotIn("which thing is bestest one in this world", user_msgs)
        self.assertNotIn("Please rephrase your question clearly.", " ".join(assistant_msgs))

    def test_clean_history_passes_through_unchanged(self):
        self._inject_history_directly([
            ("What is the capital of France?", "Paris is the capital of France."),
            ("Tell me more.", "France is a country in Western Europe."),
        ])
        history_snapshot = list(self.llm._history)
        from sara.core.llm.engine import _is_refusal_response

        filtered = [(u, a) for u, a in history_snapshot if not _is_refusal_response(a)]
        self.assertEqual(len(filtered), 2)


# ===========================================================================
# D.  _GENERIC_REFUSAL_RE PATTERN TESTS
# ===========================================================================

class TestGenericRefusalRegex(unittest.TestCase):
    """Unit tests for the _GENERIC_REFUSAL_RE pattern itself."""

    def setUp(self):
        from sara.core.llm.engine import _GENERIC_REFUSAL_RE
        self.pat = _GENERIC_REFUSAL_RE

    def _matches(self, text):
        return bool(self.pat.search(text))

    # Should match (refusal strings):
    def test_i_dont_understand_variant_1(self):
        self.assertTrue(self._matches(
            "I don't understand \"what is best\". Please rephrase your question clearly."
        ))

    def test_i_dont_understand_contraction(self):
        self.assertTrue(self._matches("I don't understand your request."))

    def test_please_rephrase(self):
        self.assertTrue(self._matches("Please rephrase your question clearly."))

    def test_please_clarify(self):
        self.assertTrue(self._matches("Please clarify what you'd like me to do."))

    def test_which_item_referring(self):
        self.assertTrue(self._matches("Which item are you referring to?"))

    def test_what_should_i_explain(self):
        self.assertTrue(self._matches("What should I explain?"))

    def test_which_result_do_you_mean(self):
        self.assertTrue(self._matches("Which result do you mean?"))

    # Should NOT match (normal assistant replies):
    def test_normal_factual_reply(self):
        self.assertFalse(self._matches("Paris is the capital of France."))

    def test_normal_question_answer(self):
        self.assertFalse(self._matches(
            "The best feeling in the world is love and connection."
        ))

    def test_sorry_reply_not_refusal(self):
        self.assertFalse(self._matches("Sorry, I don't have that information right now."))

    def test_hindi_reply_not_refusal(self):
        self.assertFalse(self._matches("Volume 50 percent set kar diya."))


# ===========================================================================
# ENTRY POINT
# ===========================================================================

if __name__ == "__main__":
    unittest.main(verbosity=2)
