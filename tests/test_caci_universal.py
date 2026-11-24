"""Comprehensive integration tests for CACI Prompt 4: Universal Intent & Entity-Aware Integration."""
from __future__ import annotations

from unittest.mock import patch

from sara.core.conversation.context import ContextManager, get_context_manager
from sara.core.conversation.contracts import ExecutionStatus
from sara.core.conversation.universal import (
    UNIVERSAL_CAPABILITIES,
    UniversalProposal,
    execute_universal,
    resolve_app_window,
    resolve_conversation_refinement,
    resolve_file_folder,
    resolve_notes_todos,
    resolve_reminders_calendar,
    resolve_routines_automation,
    resolve_settings_personalization,
    resolve_universal_command,
    resolve_web_navigation,
)
from sara.orchestrator.dispatcher import _handle_command


class FakeClock:
    def __init__(self, start: float = 1_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ── 1. AI Conversation & Response Refinement Tests ───────────────────

def test_conversation_refinement_simpler():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)
    state = {"last_reply": "Photosynthesis is the biochemical synthesis of organic compounds."}

    proposal = resolve_conversation_refinement("simple language mein samjhao", state, mgr)
    assert proposal is not None
    assert proposal.domain == "conversation"
    assert proposal.intent == "chat"
    assert proposal.operation == "simplify"
    assert "simple" in proposal.parameters["instruction"].lower()
    assert "Photosynthesis" in proposal.parameters["prior_reply"]


def test_conversation_refinement_detail_and_bullets():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)
    state = {"last_reply": "Here is how sorting algorithms function."}

    prop_detail = resolve_conversation_refinement("aur detail mein batao", state, mgr)
    assert prop_detail is not None
    assert prop_detail.operation == "detail"

    prop_bullets = resolve_conversation_refinement("bullet points mein samjhao", state, mgr)
    assert prop_bullets is not None
    assert prop_bullets.operation == "bullet_points"


def test_conversation_refinement_example_technical_continue():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)
    state = {"last_reply": "Recursion involves functions calling themselves until a base condition."}

    prop_ex = resolve_conversation_refinement("example ke saath samjhao", state, mgr)
    assert prop_ex is not None
    assert prop_ex.operation == "example"

    prop_tech = resolve_conversation_refinement("technical level par batao", state, mgr)
    assert prop_tech is not None
    assert prop_tech.operation == "technical"

    prop_cont = resolve_conversation_refinement("aage batao", state, mgr)
    assert prop_cont is not None
    assert prop_cont.operation == "continue"


def test_conversation_refinement_translation_and_points():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)
    state = {"last_reply": "Quantum computing uses superposition."}

    prop_hi = resolve_conversation_refinement("Hindi mein batao", state, mgr)
    assert prop_hi is not None
    assert prop_hi.operation == "translate_hindi"

    prop_en = resolve_conversation_refinement("nahi, English mein", state, mgr)
    assert prop_en is not None
    assert prop_en.operation == "translate_english"

    prop_pt = resolve_conversation_refinement("second point explain karo", state, mgr)
    assert prop_pt is not None
    assert prop_pt.operation == "point"


def test_conversation_refinement_without_prior_reply_clarifies():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)
    state = {"last_reply": ""}

    proposal = resolve_conversation_refinement("simple language mein samjhao", state, mgr)
    assert proposal is not None
    assert proposal.clarification is not None
    assert "What would you like me to explain" in proposal.clarification


# ── 2. Web Search & Browser Navigation Tests ─────────────────────────

def test_web_search_ordinal_and_pronoun_resolution():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    r1 = mgr.remember_entity("web_result", "Python Home -- https://www.python.org", "web_search")
    r2 = mgr.remember_entity("web_result", "Learn Python -- https://docs.python.org/3/", "web_search")
    r3 = mgr.remember_entity("web_result", "PyPI -- https://pypi.org", "web_search")
    mgr.remember_reference_set("search_results", [r1.reference_id, r2.reference_id, r3.reference_id])

    # 1. First result
    prop_1 = resolve_web_navigation("pehla link open karo", mgr)
    assert prop_1 is not None
    assert prop_1.intent == "open_url"
    assert prop_1.parameters["url"] == "https://www.python.org"

    # 2. Second result
    prop_2 = resolve_web_navigation("second wala kholo", mgr)
    assert prop_2 is not None
    assert prop_2.intent == "open_url"
    assert prop_2.parameters["url"] == "https://docs.python.org/3/"

    # 3. Last result
    prop_last = resolve_web_navigation("aakhri result kholo", mgr)
    assert prop_last is not None
    assert prop_last.intent == "open_url"
    assert prop_last.parameters["url"] == "https://pypi.org"

    # 4. Pronoun
    prop_pro = resolve_web_navigation("us link par jao", mgr)
    assert prop_pro is not None
    assert prop_pro.intent == "open_url"


def test_web_search_missing_set_clarifies():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    prop = resolve_web_navigation("second wala kholo", mgr)
    assert prop is not None
    assert prop.clarification is not None
    assert "Which search result" in prop.clarification


def test_browser_navigation_controls():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    assert resolve_web_navigation("page refresh karo", mgr).intent == "reload_page"
    assert resolve_web_navigation("tab band karo", mgr).intent == "close_tab"
    assert resolve_web_navigation("naya tab kholo", mgr).intent == "new_tab"


# ── 3. Applications & Window Management Tests ────────────────────────

def test_window_controls():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    assert resolve_app_window("isko minimize karo", mgr).intent == "minimize_active_window"
    assert resolve_app_window("maximize karo", mgr).intent == "maximize_active_window"
    assert resolve_app_window("windows wapas lao", mgr).intent == "restore_windows"
    assert resolve_app_window("dusri app par jao", mgr).intent == "switch_window"


def test_close_app_referenced_vs_active():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    # Without active app entity -> close active window
    assert resolve_app_window("band kar do", mgr).intent == "close_active_window"

    # With active app entity -> close specific app
    mgr.remember_entity("app", "notepad", "apps")
    prop = resolve_app_window("band kar do", mgr)
    assert prop.intent == "close_app"
    assert prop.parameters["app_name"] == "notepad"


def test_ordinal_app_switch():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    a1 = mgr.remember_entity("app", "notepad", "list_apps")
    a2 = mgr.remember_entity("app", "calculator", "list_apps")
    mgr.remember_reference_set("app_results", [a1.reference_id, a2.reference_id])

    prop = resolve_app_window("dusri app par switch karo", mgr)
    assert prop.intent == "switch_to_application"
    assert prop.parameters["app_name"] == "calculator"


# ── 4. File & Folder Management Tests ─────────────────────────────────

def test_file_ordinal_and_folder_navigation(tmp_path):
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    f1 = tmp_path / "doc1.txt"
    f2 = tmp_path / "doc2.txt"
    f1.write_text("file 1")
    f2.write_text("file 2")

    r1 = mgr.remember_entity("file_path", str(f1), "find_file")
    r2 = mgr.remember_entity("file_path", str(f2), "find_file")
    mgr.remember_reference_set("file_results", [r1.reference_id, r2.reference_id])

    # 1. Open second file
    prop_open = resolve_file_folder("second wali kholo", mgr)
    assert prop_open is not None
    assert prop_open.intent == "open_file"
    assert prop_open.parameters["file_path"] == str(f2)

    # 2. Open parent folder
    prop_folder = resolve_file_folder("iska folder dikhao", mgr)
    assert prop_folder is not None
    assert prop_folder.intent == "open_file_explorer"
    assert prop_folder.parameters["folder_path"] == str(tmp_path)


def test_file_revalidation_fails_on_deleted_file(tmp_path):
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    missing = tmp_path / "deleted.txt"
    ref = mgr.remember_entity("file_path", str(missing), "find_file")
    mgr.remember_reference_set("file_results", [ref.reference_id])

    prop = resolve_file_folder("pehla wala kholo", mgr)
    assert prop is not None
    assert prop.unsupported_message is not None
    assert "could not be found" in prop.unsupported_message


# ── 5. Notes & Todos Tests ───────────────────────────────────────────

def test_note_append_and_read():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    prop_add = resolve_notes_todos("isme ek point aur add karo: buy groceries", mgr)
    assert prop_add is not None
    assert prop_add.intent == "take_note"
    assert prop_add.parameters["text"] == "buy groceries"

    assert resolve_notes_todos("notes dikhao", mgr).intent == "read_notes"
    assert resolve_notes_todos("notes clear karo", mgr).intent == "clear_notes"


def test_todo_ordinal_completion_and_deletion():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    t1 = mgr.remember_entity("todo_item", "[1a2b3c] Buy groceries", "list_todos")
    t2 = mgr.remember_entity("todo_item", "[4d5e6f] Call doctor", "list_todos")
    mgr.remember_reference_set("todo_items", [t1.reference_id, t2.reference_id])

    # Complete 2nd todo
    prop_comp = resolve_notes_todos("second task complete mark karo", mgr)
    assert prop_comp is not None
    assert prop_comp.intent == "complete_todo"
    assert prop_comp.parameters["identifier"] == "4d5e6f"

    # Delete 1st todo
    prop_del = resolve_notes_todos("pehla task delete kar do", mgr)
    assert prop_del is not None
    assert prop_del.intent == "delete_todo"
    assert prop_del.parameters["identifier"] == "1a2b3c"


# ── 6. Reminders & Calendar Tests ─────────────────────────────────────

def test_reminder_and_calendar_reschedule():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    # Establish previous reminder action
    from sara.core.conversation.contracts import ActionContract, ExecutionOutcome
    action = ActionContract(
        session_id=mgr.session_id,
        turn_id="turn-1",
        intent="reminder_add",
        domain="productivity",
        operation="add",
        validated_parameters={"message": "Doctor appointment", "when": "5:00 PM"},
    )
    aid = mgr.begin_action(action)
    mgr.finish_action(aid, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, establishes_context=True))

    prop = resolve_reminders_calendar("nahi, 6 baje ka tha", mgr)
    assert prop is not None
    assert prop.intent == "reminder_add"
    assert prop.parameters["message"] == "Doctor appointment"
    assert "6" in prop.parameters["when"]


# ── 7. Settings & Personalization Tests ───────────────────────────────

def test_settings_theme_language_speed():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    # Themes
    assert resolve_settings_personalization("dark mode on karo", mgr).intent == "dark_mode"
    assert resolve_settings_personalization("light mode on karo", mgr).intent == "light_mode"

    # Languages
    assert resolve_settings_personalization("response language Hindi karo", mgr).parameters["language"] == "hindi"
    assert resolve_settings_personalization("English mein bolo", mgr).parameters["language"] == "english"

    # Speeds
    assert resolve_settings_personalization("bolne ki speed badhao", mgr).parameters["delta"] == 0.1
    assert resolve_settings_personalization("speed kam karo", mgr).parameters["delta"] == -0.1
    assert resolve_settings_personalization("normal speed karo", mgr).parameters["speed"] == 1.0


# ── 8. Routines & Automation Tests ────────────────────────────────────

def test_routines_run_and_toggle():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)

    prop_run = resolve_routines_automation("morning routine chalao", mgr)
    assert prop_run is not None
    assert prop_run.intent == "run_routine"
    assert prop_run.parameters["name"] == "morning"

    prop_dis = resolve_routines_automation("morning routine disable karo", mgr)
    assert prop_dis is not None
    assert prop_dis.intent == "set_routine_enabled"
    assert prop_dis.parameters["enabled"] is False

    prop_en = resolve_routines_automation("morning routine enable karo", mgr)
    assert prop_en is not None
    assert prop_en.parameters["enabled"] is True


# ── 9. Session Isolation & Expiry Tests ───────────────────────────────

def test_session_isolation_and_expiry():
    clock = FakeClock()
    mgr1 = ContextManager("session-1", clock=clock)
    mgr2 = ContextManager("session-2", clock=clock)

    r = mgr1.remember_entity("web_result", "Title -- https://python.org", "web")
    mgr1.remember_reference_set("search_results", [r.reference_id])

    # Accessible in session 1
    assert resolve_web_navigation("second wala kholo", mgr1) is not None

    # Completely invisible in session 2
    prop2 = resolve_web_navigation("second wala kholo", mgr2)
    assert prop2.clarification is not None

    # Expiry after TTL
    clock.advance(200.0)
    prop_expired = resolve_web_navigation("second wala kholo", mgr1)
    assert prop_expired.clarification is not None


# ── 10. Dispatcher End-to-End Integration Tests ───────────────────────

class DummyBrain:
    def __init__(self):
        self.model_name = "test-model"
        self.recorded = []

    def record_exchange(self, prompt, reply):
        self.recorded.append((prompt, reply))

    def generate_response_stream(self, prompt, reference_context=None):
        yield f"Generated reply with context: {reference_context}"


class DummyTTS:
    def speak_stream(self, stream, on_first_chunk=None, on_chunk=None):
        return list(stream)

    def speak(self, text, fast=False):
        return text


class DummyUI:
    def __call__(self, *args, **kwargs):
        pass


def test_dispatcher_conversational_refinement_flow():
    brain = DummyBrain()
    tts = DummyTTS()
    ui = DummyUI()
    state = {
        "last_reply": "Deep learning uses multi-layer neural networks.",
        "recent_entities": {},
    }

    reply = _handle_command(
        "simple language mein samjhao",
        brain=brain,
        tts=tts,
        ears=None,
        db=None,
        reminders=None,
        vision=None,
        ui_update=ui,
        volume_state={},
        context_state=state,
        stt_confidence=1.0,
    )

    assert "Generated reply" in reply
    assert "Refinement instruction: Explain the previous answer in simple" in reply
    assert "multi-layer neural networks" in reply


def test_dispatcher_web_ordinal_open_flow():
    brain = DummyBrain()
    tts = DummyTTS()
    ui = DummyUI()
    state = {"recent_entities": {}}
    mgr = get_context_manager(state)

    ref1 = mgr.remember_entity("web_result", "Python Home -- https://www.python.org", "web_search")
    ref2 = mgr.remember_entity("web_result", "Python Docs -- https://docs.python.org/3/", "web_search")
    mgr.remember_reference_set("search_results", [ref1.reference_id, ref2.reference_id])

    with patch("webbrowser.open", return_value=True):
        reply = _handle_command(
            "second wala kholo",
            brain=brain,
            tts=tts,
            ears=None,
            db=None,
            reminders=None,
            vision=None,
            ui_update=ui,
            volume_state={},
            context_state=state,
            stt_confidence=1.0,
        )

    assert "Opening https://docs.python.org" in reply and "in your browser" in reply


def test_universal_capabilities_metadata():
    for intent, cap in UNIVERSAL_CAPABILITIES.items():
        assert cap.intent == intent
        assert cap.domain in ("conversation", "web", "apps", "files", "productivity", "settings", "routines")
        assert len(cap.operations) > 0
        assert cap.risk_tier in (0, 1, 2, 3)


def test_resolve_universal_command_master():
    clock = FakeClock()
    mgr = ContextManager("session-1", clock=clock)
    state = {"last_reply": "Deep learning models require training data."}

    # Refinement
    p1 = resolve_universal_command("aur detail mein batao", "chat", None, mgr, state)
    assert p1 is not None
    assert p1.domain == "conversation"

    # Settings
    p2 = resolve_universal_command("dark mode on karo", "chat", None, mgr, state)
    assert p2 is not None
    assert p2.intent == "dark_mode"

    # Routine
    p3 = resolve_universal_command("morning routine chalao", "chat", None, mgr, state)
    assert p3 is not None
    assert p3.intent == "run_routine"


def test_execute_universal_direct():
    ctx = {"context_state": {}, "caci_context": ContextManager("session-1")}

    # 1. Reload page
    with patch("sara.tools.system.reload_page", return_value="Reloading page."):
        prop = UniversalProposal(domain="web", intent="reload_page", operation="reload")
        res = execute_universal(ctx, prop)
        assert "Reloading" in res

    # 2. Dark mode
    with patch("sara.tools.system.dark_mode", return_value="Dark mode activated."):
        prop = UniversalProposal(domain="settings", intent="dark_mode", operation="set")
        res = execute_universal(ctx, prop)
        assert "Dark mode" in res

    # 3. Take note
    with patch("sara.tools.system.take_note", return_value="Saved note."):
        prop = UniversalProposal(domain="productivity", intent="take_note", operation="append", parameters={"text": "Hello"})
        res = execute_universal(ctx, prop)
        assert "Saved note" in res

