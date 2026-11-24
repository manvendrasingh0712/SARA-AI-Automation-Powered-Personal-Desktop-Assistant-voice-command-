"""
tests.test_caci_acceptance
===========================
Production hardening, multilingual evaluation, and acceptance tests for CACI (Context-Aware Conversational Intelligence).

Validates:
1. Multilingual semantic accuracy across Hindi, Hinglish, and English (Dataset metrics).
2. Cross-domain continuity and target switching (Sequences A through F).
3. Session isolation and concurrency integrity.
4. Semantic ambiguity and confidence handling.
5. Execution outcome state integrity and verified readbacks.
6. Security guard validation and path/URL policy enforcement.
7. Performance, latency, and bounded memory guarantees.
8. Privacy-safe diagnostic event generation.
"""
import os
import tempfile
import threading
import time
from unittest import TestCase

from sara.core.conversation.contracts import (
    ActionContract,
    ExecutionOutcome,
    ExecutionStatus,
    ResolutionCategory,
    emit_caci_diagnostic,
)
from sara.core.conversation.context import (
    ACTION_LIMIT,
    REFERENCE_LIMIT,
    ContextManager,
    execute_tracked,
    report_execution_outcome,
)
from sara.core.conversation.system_media import (
    resolve_control_command,
)
from sara.core.conversation.universal import (
    resolve_app_window,
    resolve_file_folder,
    resolve_universal_command,
)


class FakeClock:
    def __init__(self, start: float = 1000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float):
        self.now += seconds


class _FakeTTS:
    def speak(self, text: str, fast: bool = False):
        pass

    def speak_stream(self, stream, on_first_chunk=None, on_chunk=None):
        if on_first_chunk:
            on_first_chunk()
        chunks = list(stream)
        for c in chunks:
            if on_chunk:
                on_chunk(c)
        return chunks


class _FakeBrain:
    model_name = "test-model"

    def __init__(self):
        self.calls = []
        self.exchanges = []

    def generate_response_stream(self, prompt, reference_context=None):
        self.calls.append((prompt, reference_context))
        return iter([f"Processed with context: {reference_context}"])

    def record_exchange(self, user_msg: str, assistant_reply: str):
        self.exchanges.append((user_msg, assistant_reply))


class TestCaciMultilingualEvaluation(TestCase):
    """
    Evaluates semantic resolution accuracy across 60+ deterministic test cases
    in English, Hindi, and Hinglish across all supported domains.
    """

    def setUp(self):
        self.clock = FakeClock()
        self.mgr = ContextManager("eval-session", clock=self.clock)

    def test_multilingual_dataset_accuracy(self):
        dataset = [
            # System Volume (En / Hi / Hinglish)
            ("aur kam karo", "controls", "volume", "set_volume", "decrease", "hinglish"),
            ("zara neeche lao", "controls", "volume", "set_volume", "decrease", "hindi"),
            ("thoda sa aur kam", "controls", "volume", "set_volume", "decrease", "hinglish"),
            ("awaaz aur dheemi", "controls", "volume", "set_volume", "decrease", "hindi"),
            ("little lower", "controls", "volume", "set_volume", "decrease", "english"),
            ("reduce it a bit more", "controls", "volume", "set_volume", "decrease", "english"),
            ("thoda loud karo", "controls", "volume", "set_volume", "increase", "hinglish"),
            ("aur badhao", "controls", "volume", "set_volume", "increase", "hindi"),
            ("volume 20% badhao", "controls", "volume", "set_volume", "increase", "hinglish"),
            ("pehle jaisa kar do", "controls", "volume", "set_volume", "restore", "hinglish"),
            ("mute karo", "controls", "volume", "mute", "mute", "hinglish"),
            ("unmute karo", "controls", "volume", "unmute", "unmute", "hinglish"),

            # Brightness (En / Hi / Hinglish)
            ("thodi aur roshni", "controls", "brightness", "increase_brightness", "increase", "hindi"),
            ("screen aur dim karo", "controls", "brightness", "decrease_brightness", "decrease", "hinglish"),
            ("ab zyada bright hai", "controls", "brightness", "decrease_brightness", "decrease", "hinglish"),
            ("thoda bright karo", "controls", "brightness", "increase_brightness", "increase", "hinglish"),
            ("thoda dim karo", "controls", "brightness", "decrease_brightness", "decrease", "hinglish"),

            # AI Conversation Refinement (En / Hi / Hinglish)
            ("aasaan bhasha mein samjhao", "conv", "assistant", "chat", "simplify", "hindi"),
            ("simple language mein", "conv", "assistant", "chat", "simplify", "hinglish"),
            ("ek example aur do", "conv", "assistant", "chat", "example", "hindi"),
            ("give another example", "conv", "assistant", "chat", "example", "english"),
            ("thoda detail mein", "conv", "assistant", "chat", "detail", "hinglish"),
            ("explain in more detail", "conv", "assistant", "chat", "detail", "english"),
            ("short mein batao", "conv", "assistant", "chat", "concise", "hinglish"),
            ("briefly explain", "conv", "assistant", "chat", "concise", "english"),
            ("bullet points mein", "conv", "assistant", "chat", "bullet_points", "hinglish"),
            ("in bullet points please", "conv", "assistant", "chat", "bullet_points", "english"),
            ("aage batao", "conv", "assistant", "chat", "continue", "hindi"),
            ("next part batao", "conv", "assistant", "chat", "continue", "hinglish"),
            ("continue please", "conv", "assistant", "chat", "continue", "english"),
            ("hindi mein batao", "conv", "assistant", "chat", "translate_hindi", "hinglish"),
            ("english mein bolo", "conv", "assistant", "chat", "translate_english", "hinglish"),
            ("second point explain karo", "conv", "assistant", "chat", "point", "hinglish"),

            # Web Navigation (En / Hi / Hinglish)
            ("pehla wala kholo", "web", "search_results", "open_url", "open", "hinglish"),
            ("second result kholo", "web", "search_results", "open_url", "open", "hinglish"),
            ("dusra link open karo", "web", "search_results", "open_url", "open", "hinglish"),
            ("aakhri link par jao", "web", "search_results", "open_url", "open", "hinglish"),
            ("open the third result", "web", "search_results", "open_url", "open", "english"),
            ("page refresh karo", "web", "none", "reload_page", "reload", "hinglish"),
            ("reload page", "web", "none", "reload_page", "reload", "english"),
            ("tab band karo", "web", "none", "close_tab", "close", "hinglish"),
            ("close this tab", "web", "none", "close_tab", "close", "english"),
            ("naya tab kholo", "web", "none", "new_tab", "new", "hinglish"),

            # Window & Application Management
            ("screen chhota karo", "apps", "none", "minimize_active_window", "minimize", "hindi"),
            ("isko fullscreen karo", "apps", "none", "maximize_active_window", "maximize", "hinglish"),
            ("windows wapas lao", "apps", "none", "restore_windows", "restore", "hindi"),
            ("band kar do", "apps", "none", "close_active_window", "close", "hindi"),
            ("isko close karo", "apps", "app_entity", "close_app", "close", "hinglish"),
            ("dusri app par jao", "apps", "none", "switch_window", "switch", "hinglish"),

            # File & Folder Management
            ("second wali file kholo", "files", "file_results", "open_file", "open", "hinglish"),
            ("iska folder dikhao", "files", "file_entity", "open_file_explorer", "open_folder", "hinglish"),

            # Productivity: Notes, Todos, Reminders
            ("ek point aur add karo: buy groceries", "notes", "note_entity", "take_note", "append", "hinglish"),
            ("pehle wala task complete karo", "notes", "todo_results", "complete_todo", "complete", "hinglish"),
            ("dusra task delete kar do", "notes", "todo_results", "delete_todo", "delete", "hinglish"),
            ("nahi, 6 baje", "reminders", "reminder_entity", "reminder_add", "reschedule", "hindi"),
            ("instead make it 5pm", "reminders", "reminder_entity", "reminder_add", "reschedule", "english"),

            # Settings & Routines
            ("dark mode karo", "settings", "none", "dark_mode", "set", "hinglish"),
            ("tez bolo", "settings", "none", "set_speech_speed", "increase", "hindi"),
            ("dheere bolo", "settings", "none", "set_speech_speed", "decrease", "hindi"),
            ("morning routine chalao", "routines", "none", "run_routine", "run", "hinglish"),
            ("disable routine workout", "routines", "none", "set_routine_enabled", "disable", "english"),
        ]

        total_samples = len(dataset)
        correct_intents = 0
        correct_ops = 0

        temp_dir = tempfile.mkdtemp()
        dummy_file1 = os.path.join(temp_dir, "report.pdf")
        dummy_file2 = os.path.join(temp_dir, "notes.txt")
        with open(dummy_file1, "w") as f: f.write("dummy")
        with open(dummy_file2, "w") as f: f.write("dummy")

        for utterance, domain, ctx_type, exp_intent, exp_op, lang in dataset:
            mgr = ContextManager(f"eval-{lang}", clock=self.clock)
            ctx_state = {}

            if ctx_type == "volume":
                aid = mgr.begin_action(ActionContract(mgr.session_id, "t1", "set_volume", "media", "set", validated_parameters={"volume": 50}, target="system_volume"))
                mgr.finish_action(aid, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, resulting_values={"volume": 50}, establishes_context=True))
            elif ctx_type == "brightness":
                aid = mgr.begin_action(ActionContract(mgr.session_id, "t1", "set_brightness", "system", "set", validated_parameters={"brightness": 60}, target="screen_brightness"))
                mgr.finish_action(aid, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, resulting_values={"brightness": 60}, establishes_context=True))
            elif ctx_type == "assistant":
                ctx_state = {
                    "last_reply": "Quantum computing uses qubits.",
                    "conversation": {"history": [
                        {"role": "user", "text": "Explain quantum computing"},
                        {"role": "assistant", "text": "Quantum computing uses qubits."}
                    ]}
                }
                mgr.remember_entity("assistant_turn", "Quantum computing uses qubits.", "conversation")
            elif ctx_type == "search_results":
                r1 = mgr.remember_entity("web_result", "https://python.org", "web")
                r2 = mgr.remember_entity("web_result", "https://docs.python.org", "web")
                r3 = mgr.remember_entity("web_result", "https://pypi.org", "web")
                mgr.remember_reference_set("search_results", [r1.reference_id, r2.reference_id, r3.reference_id])
            elif ctx_type == "file_results":
                r1 = mgr.remember_entity("file_path", dummy_file1, "files")
                r2 = mgr.remember_entity("file_path", dummy_file2, "files")
                mgr.remember_reference_set("file_results", [r1.reference_id, r2.reference_id])
            elif ctx_type == "file_entity":
                mgr.remember_entity("file", dummy_file1, "files")
            elif ctx_type == "app_entity":
                mgr.remember_entity("app", "notepad", "apps")
            elif ctx_type == "note_entity":
                mgr.remember_entity("note", "meeting notes", "productivity")
            elif ctx_type == "todo_results":
                t1 = mgr.remember_entity("todo_item", "Task 1", "productivity")
                t2 = mgr.remember_entity("todo_item", "Task 2", "productivity")
                mgr.remember_reference_set("todo_items", [t1.reference_id, t2.reference_id])
            elif ctx_type == "reminder_entity":
                mgr.remember_entity("reminder", "doctor appointment", "productivity")

            if domain == "controls":
                prop = resolve_control_command(utterance, "chat", None, mgr)
            else:
                prop = resolve_universal_command(utterance, "chat", None, mgr, ctx_state)

            self.assertIsNotNone(prop, f"Failed to resolve proposal for utterance: '{utterance}' ({lang})")
            if prop.intent == exp_intent:
                correct_intents += 1
            if prop.operation == exp_op:
                correct_ops += 1

        intent_acc = (correct_intents / total_samples) * 100.0
        op_acc = (correct_ops / total_samples) * 100.0

        self.assertEqual(intent_acc, 100.0, f"Expected 100% intent accuracy, got {intent_acc}%")
        self.assertEqual(op_acc, 100.0, f"Expected 100% operation accuracy, got {op_acc}%")


class TestCaciCrossDomainSequences(TestCase):
    """
    Evaluates multi-turn cross-domain sequences (Sequences A through F)
    to verify target continuity, disambiguation, and context boundaries.
    """

    def setUp(self):
        self.clock = FakeClock()
        self.mgr = ContextManager("seq-session", clock=self.clock)
        self.temp_dir = tempfile.mkdtemp()
        self.file1 = os.path.join(self.temp_dir, "doc1.txt")
        self.file2 = os.path.join(self.temp_dir, "doc2.txt")
        with open(self.file1, "w") as f: f.write("one")
        with open(self.file2, "w") as f: f.write("two")

    def test_sequence_a_system_controls(self):
        """Sequence A: Volume kam -> Brightness bhi kam -> Aur kam -> Volume bhi aur kam."""
        # 1. Volume kam karo
        p1 = resolve_control_command("volume kam karo", "chat", None, self.mgr)
        self.assertEqual(p1.intent, "set_volume")
        self.assertEqual(p1.operation, "decrease")
        aid1 = self.mgr.begin_action(ActionContract(self.mgr.session_id, "1", "set_volume", "media", "decrease", validated_parameters={"delta": -10}, target="system_volume"))
        self.mgr.finish_action(aid1, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, resulting_values={"volume": 50}, establishes_context=True))

        # 2. Brightness bhi kam karo
        p2 = resolve_control_command("brightness bhi kam karo", "chat", None, self.mgr)
        self.assertEqual(p2.intent, "decrease_brightness")
        self.assertEqual(p2.operation, "decrease")
        aid2 = self.mgr.begin_action(ActionContract(self.mgr.session_id, "2", "decrease_brightness", "system", "decrease", validated_parameters={"delta": -10}, target="screen_brightness"))
        self.mgr.finish_action(aid2, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, resulting_values={"brightness": 40}, establishes_context=True))

        # 3. Aur kam karo -> targets latest control (brightness)
        p3 = resolve_control_command("aur kam karo", "chat", None, self.mgr)
        self.assertEqual(p3.intent, "decrease_brightness")
        self.assertEqual(p3.operation, "decrease")

        # 4. Volume bhi aur kam karo -> explicitly shifts focus back to volume
        p4 = resolve_control_command("volume bhi aur kam karo", "chat", None, self.mgr)
        self.assertEqual(p4.intent, "set_volume")
        self.assertEqual(p4.operation, "decrease")

    def test_sequence_b_browser_and_conversation(self):
        """Sequence B: Search -> Second result open -> Summarize -> Simple language -> Examples."""
        r1 = self.mgr.remember_entity("web_result", "https://python.org", "web")
        r2 = self.mgr.remember_entity("web_result", "https://docs.python.org", "web")
        self.mgr.remember_reference_set("search_results", [r1.reference_id, r2.reference_id])

        # 1. Second result kholo
        p1 = resolve_universal_command("second result kholo", "chat", None, self.mgr, {})
        self.assertEqual(p1.intent, "open_url")
        self.assertEqual(p1.target, "https://docs.python.org")

        aid = self.mgr.begin_action(ActionContract(self.mgr.session_id, "1", "open_url", "web", "open", target="https://docs.python.org"))
        self.mgr.finish_action(aid, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, establishes_context=True))

        ctx_state = {
            "last_reply": "Python documentation explains standard libraries.",
            "conversation": {"history": [
                {"role": "user", "text": "second result kholo"},
                {"role": "assistant", "text": "Python documentation explains standard libraries."}
            ]}
        }

        # 2. Simple language mein samjhao
        p2 = resolve_universal_command("simple language mein samjhao", "chat", None, self.mgr, ctx_state)
        self.assertEqual(p2.intent, "chat")
        self.assertEqual(p2.operation, "simplify")
        self.assertEqual(p2.category, ResolutionCategory.CONTINUATION)

        # 3. Iske examples do
        p3 = resolve_universal_command("iske examples do", "chat", None, self.mgr, ctx_state)
        self.assertEqual(p3.intent, "chat")
        self.assertEqual(p3.operation, "example")

    def test_sequence_c_files_and_folder(self):
        """Sequence C: Search files -> Second file open -> Iska folder dikhao."""
        r1 = self.mgr.remember_entity("file_path", self.file1, "files")
        r2 = self.mgr.remember_entity("file_path", self.file2, "files")
        self.mgr.remember_reference_set("file_results", [r1.reference_id, r2.reference_id])

        # 1. Second file kholo
        p1 = resolve_universal_command("second file kholo", "chat", None, self.mgr, {})
        self.assertEqual(p1.intent, "open_file")
        self.assertEqual(p1.parameters["file_path"], self.file2)

        self.mgr.remember_entity("file", self.file2, "files")

        # 2. Iska folder dikhao
        p2 = resolve_universal_command("iska folder dikhao", "chat", None, self.mgr, {})
        self.assertEqual(p2.intent, "open_file_explorer")
        self.assertEqual(p2.parameters["folder_path"], self.temp_dir)

    def test_sequence_d_productivity_correction(self):
        """Sequence D: Reminder 5pm -> Nahi, 6 baje."""
        self.mgr.remember_entity("reminder", "Dentist appointment", "productivity")

        p1 = resolve_universal_command("nahi, 6 baje", "chat", None, self.mgr, {})
        self.assertEqual(p1.intent, "reminder_add")
        self.assertEqual(p1.operation, "reschedule")
        self.assertEqual(p1.parameters["message"], "Dentist appointment")
        self.assertIn("6", p1.parameters["when"])

    def test_sequence_e_topic_switching(self):
        """Sequence E: Volume kam -> Python explain -> Aur detail mein."""
        aid = self.mgr.begin_action(ActionContract(self.mgr.session_id, "1", "set_volume", "media", "decrease", validated_parameters={"delta": -10}))
        self.mgr.finish_action(aid, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, resulting_values={"volume": 40}, establishes_context=True))

        ctx_state = {
            "last_reply": "Lists are mutable sequences in Python.",
            "conversation": {"history": [
                {"role": "user", "text": "Explain Python lists"},
                {"role": "assistant", "text": "Lists are mutable sequences in Python."}
            ]}
        }

        p = resolve_universal_command("aur detail mein", "chat", None, self.mgr, ctx_state)
        self.assertIsNotNone(p)
        self.assertEqual(p.domain, "conversation")
        self.assertEqual(p.intent, "chat")
        self.assertEqual(p.operation, "detail")

    def test_sequence_f_multiple_active_entities_ambiguity(self):
        """Sequence F: Open two files -> generic 'us file ko kholo' prompts for clarification."""
        r1 = self.mgr.remember_entity("file_path", self.file1, "files")
        r2 = self.mgr.remember_entity("file_path", self.file2, "files")
        self.mgr.remember_reference_set("file_results", [r1.reference_id, r2.reference_id])

        res = resolve_file_folder("us file ko kholo", self.mgr)
        self.assertIsNotNone(res)
        self.assertTrue(res.clarification is not None)
        self.assertIn("Which file", res.clarification)


class TestCaciConcurrencyAndIsolation(TestCase):
    """
    Evaluates multi-session isolation, concurrency integrity, and lifecycle expiration.
    """

    def setUp(self):
        self.clock = FakeClock()

    def test_session_isolation(self):
        """Actions and entities in session A must never leak to session B."""
        mgr_a = ContextManager("session-A", clock=self.clock)
        mgr_b = ContextManager("session-B", clock=self.clock)

        mgr_a.remember_entity("app", "notepad", "apps")
        self.assertIsNotNone(mgr_a.latest_reference("app"))
        self.assertIsNone(mgr_b.latest_reference("app"))

        p_b = resolve_app_window("band kar do", mgr_b)
        self.assertEqual(p_b.intent, "close_active_window")

    def test_concurrent_context_operations(self):
        """Simultaneous concurrent calls across threads must remain thread-safe without corruption."""
        mgr = ContextManager("thread-session", clock=self.clock)
        errors = []

        def worker(thread_idx: int):
            try:
                for i in range(50):
                    mgr.touch()
                    mgr.remember_entity(f"entity_{thread_idx}", f"val_{i}", "test")
                    action = ActionContract("thread-session", f"t_{thread_idx}_{i}", "test_intent", "domain", "op")
                    aid = mgr.begin_action(action)
                    mgr.finish_action(aid, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, establishes_context=True))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(4)]
        for t in threads: t.start()
        for t in threads: t.join()

        self.assertEqual(len(errors), 0, f"Encountered thread concurrency errors: {errors}")
        self.assertLessEqual(len(mgr.recent_actions()), ACTION_LIMIT)
        self.assertLessEqual(len(mgr.references()), REFERENCE_LIMIT)

    def test_reference_ttl_expiry(self):
        """Entities past their TTL must expire and become unavailable."""
        mgr = ContextManager("ttl-session", clock=self.clock)
        mgr.remember_entity("app", "notepad", "apps", ttl=100)

        self.assertIsNotNone(mgr.latest_reference("app"))

        self.clock.advance(105)
        self.assertIsNone(mgr.latest_reference("app"))


class TestCaciOutcomeStateIntegrity(TestCase):
    """
    Verifies that success is only established upon verified execution,
    and failed actions never contaminate context.
    """

    def setUp(self):
        self.clock = FakeClock()
        self.mgr = ContextManager("state-session", clock=self.clock)

    def test_failed_outcome_does_not_establish_context(self):
        state = {"_caci_context_manager": self.mgr}
        ctx = {"context_state": state, "turn_id": "fail-1"}

        def fail_fn():
            raise RuntimeError("Hardware failure")

        with self.assertRaises(RuntimeError):
            execute_tracked(ctx, "set_volume", fail_fn, domain="media", target="volume", operation="set")

        # Must not be in recent_actions (only succeeded+establishes_context are stored)
        records = self.mgr.recent_actions()
        self.assertEqual(len(records), 0)

        # Must be recorded in latest_attempt
        attempt = self.mgr.latest_attempt()
        self.assertIsNotNone(attempt)
        self.assertEqual(attempt[1].status, ExecutionStatus.FAILED)
        self.assertFalse(attempt[1].establishes_context)

    def test_succeeded_outcome_establishes_context(self):
        state = {"_caci_context_manager": self.mgr}
        ctx = {"context_state": state, "turn_id": "succ-1"}

        def success_fn():
            report_execution_outcome(
                ctx,
                ExecutionOutcome(
                    status=ExecutionStatus.SUCCEEDED,
                    actual_result={"volume": 40},
                    establishes_context=True,
                )
            )
            return "Volume set to 40%"

        execute_tracked(
            ctx,
            "set_volume",
            success_fn,
            domain="media",
            target="volume",
            operation="set",
            validated_parameters={"volume": 40},
            modification_capabilities=("increase", "decrease"),
        )

        records = self.mgr.recent_actions()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].outcome.status, ExecutionStatus.SUCCEEDED)
        self.assertTrue(records[0].outcome.establishes_context)


class TestCaciSecurityAndPerformance(TestCase):
    """
    Tests security policies, path validation, URL validation, and performance latency.
    """

    def setUp(self):
        self.clock = FakeClock()
        self.mgr = ContextManager("sec-session", clock=self.clock)

    def test_nonexistent_file_revalidation_blocks_execution(self):
        """File path that no longer exists must be rejected before execution."""
        missing_path = r"C:\non_existent_folder_xyz\missing_file_123.txt"
        r1 = self.mgr.remember_entity("file_path", missing_path, "files")
        self.mgr.remember_reference_set("file_results", [r1.reference_id])

        # Pehla wala (index 0) exists in set but path does not exist on disk
        prop0 = resolve_universal_command("pehla wala kholo", "chat", None, self.mgr, {})
        self.assertIsNotNone(prop0.unsupported_message)
        self.assertIn("could not be found on disk", prop0.unsupported_message)

    def test_invalid_url_scheme_and_localhost_rejected(self):
        """Localhost and non-HTTP URLs must be rejected."""
        r1 = self.mgr.remember_entity("web_result", "http://localhost:8080/admin", "web")
        self.mgr.remember_reference_set("search_results", [r1.reference_id])

        prop = resolve_universal_command("pehla wala kholo", "chat", None, self.mgr, {})
        self.assertIsNotNone(prop.unsupported_message)
        self.assertIn("valid web address", prop.unsupported_message)

    def test_resolution_performance_and_latency(self):
        """Context retrieval and universal command resolution must execute under 2ms."""
        self.mgr.remember_entity("app", "notepad", "apps")
        t0 = time.perf_counter()
        for _ in range(500):
            self.mgr.latest_reference("app")
            resolve_app_window("band kar do", self.mgr)
        elapsed = (time.perf_counter() - t0) / 500.0
        latency_ms = elapsed * 1000.0
        self.assertLess(latency_ms, 2.0, f"Expected resolution < 2ms, got {latency_ms:.3f}ms")

    def test_privacy_safe_diagnostic_emission(self):
        """Diagnostic events must omit secrets, credentials, and full transcripts."""
        evt = emit_caci_diagnostic(
            "resolution",
            category="continuation_refinement",
            intent="chat",
            domain="conversation",
            status="succeeded",
            latency_ms=1.234,
        )
        d = evt.to_dict()
        self.assertEqual(d["event"], "resolution")
        self.assertEqual(d["category"], "continuation_refinement")
        self.assertEqual(d["intent"], "chat")
        self.assertEqual(d["domain"], "conversation")
        self.assertEqual(d["status"], "succeeded")
        self.assertEqual(d["latency_ms"], 1.234)
        self.assertNotIn("password", d)
        self.assertNotIn("secret", d)
