"""Universal intent and entity-aware conversational integration for CACI domains."""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional
from urllib.parse import urlparse

from sara.core.security.tiers import tier_of
from sara.tools import system as system_tools
from sara.tools import web as web_tools

from .context import ContextManager, report_execution_outcome
from .contracts import ExecutionOutcome, ExecutionStatus, ResolutionCategory

logger = logging.getLogger("sara.caci.universal")


@dataclass(frozen=True)
class UniversalCapability:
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
class UniversalProposal:
    domain: str
    intent: str
    operation: str
    target: Optional[str] = None
    target_reference: Optional[str] = None
    parameters: Mapping[str, Any] = field(default_factory=dict)
    category: ResolutionCategory = ResolutionCategory.ENTITY_REFERENCE
    clarification: Optional[str] = None
    unsupported_message: Optional[str] = None
    reason: str = ""

    @property
    def guard_arguments(self) -> dict[str, Any]:
        return dict(self.parameters)


_FOLLOWUPS_STANDARD = (
    ResolutionCategory.CONTINUATION,
    ResolutionCategory.ENTITY_REFERENCE,
    ResolutionCategory.CORRECTION,
    ResolutionCategory.PARAMETER_MODIFICATION,
    ResolutionCategory.REPETITION,
)

_CAPABILITY_ROWS = (
    ("chat", "conversation", "assistant_reply", ("refine", "continue", "simplify", "detail", "concise", "bullet_points", "example", "technical", "translate"), ("mode", "instruction", "prior_reply"), True, True, _FOLLOWUPS_STANDARD),
    ("open_url", "web", "web_url", ("open",), ("url",), False, True, _FOLLOWUPS_STANDARD),
    ("web_search", "web", "search_results", ("search", "more"), ("query",), True, True, _FOLLOWUPS_STANDARD),
    ("reload_page", "web", "browser_tab", ("reload",), (), False, True, _FOLLOWUPS_STANDARD),
    ("close_tab", "web", "browser_tab", ("close",), (), False, False, ()),
    ("new_tab", "web", "browser_tab", ("new",), (), False, True, _FOLLOWUPS_STANDARD),
    ("open_app", "apps", "application", ("open",), ("app_name",), True, True, _FOLLOWUPS_STANDARD),
    ("close_app", "apps", "application", ("close",), ("app_name",), True, False, ()),
    ("switch_to_application", "apps", "application", ("switch",), ("app_name",), True, True, _FOLLOWUPS_STANDARD),
    ("minimize_active_window", "apps", "active_window", ("minimize",), (), False, True, _FOLLOWUPS_STANDARD),
    ("maximize_active_window", "apps", "active_window", ("maximize",), (), False, True, _FOLLOWUPS_STANDARD),
    ("restore_windows", "apps", "all_windows", ("restore",), (), False, True, _FOLLOWUPS_STANDARD),
    ("close_active_window", "apps", "active_window", ("close",), (), False, False, ()),
    ("switch_window", "apps", "active_window", ("switch",), (), False, True, _FOLLOWUPS_STANDARD),
    ("find_file", "files", "file_search", ("find", "more"), ("file_query",), True, True, _FOLLOWUPS_STANDARD),
    ("open_file", "files", "file_path", ("open",), ("file_path",), True, True, _FOLLOWUPS_STANDARD),
    ("open_file_explorer", "files", "folder_path", ("open_folder",), ("folder_path",), True, True, _FOLLOWUPS_STANDARD),
    ("take_note", "productivity", "quick_notes", ("append", "take"), ("text",), True, True, _FOLLOWUPS_STANDARD),
    ("read_notes", "productivity", "quick_notes", ("read",), (), True, True, _FOLLOWUPS_STANDARD),
    ("clear_notes", "productivity", "quick_notes", ("clear",), (), True, False, ()),
    ("add_todo", "productivity", "todo_list", ("add",), ("text",), True, True, _FOLLOWUPS_STANDARD),
    ("list_todos", "productivity", "todo_list", ("list",), ("pending_only",), True, True, _FOLLOWUPS_STANDARD),
    ("complete_todo", "productivity", "todo_item", ("complete",), ("identifier", "task_text"), True, False, _FOLLOWUPS_STANDARD),
    ("delete_todo", "productivity", "todo_item", ("delete",), ("identifier", "task_text"), True, False, _FOLLOWUPS_STANDARD),
    ("reminder_add", "productivity", "reminder", ("add", "reschedule"), ("message", "when"), True, True, _FOLLOWUPS_STANDARD),
    ("reminder_list", "productivity", "reminder", ("list",), (), True, True, _FOLLOWUPS_STANDARD),
    ("reminder_cancel", "productivity", "reminder", ("cancel",), (), True, False, ()),
    ("calendar_today", "productivity", "calendar", ("view",), (), True, True, _FOLLOWUPS_STANDARD),
    ("calendar_create", "productivity", "calendar", ("create", "reschedule"), ("title", "when"), True, True, _FOLLOWUPS_STANDARD),
    ("dark_mode", "settings", "theme", ("enable",), (), True, True, _FOLLOWUPS_STANDARD),
    ("light_mode", "settings", "theme", ("enable",), (), True, True, _FOLLOWUPS_STANDARD),
    ("set_language", "settings", "response_language", ("set",), ("language",), True, True, _FOLLOWUPS_STANDARD),
    ("set_speech_speed", "settings", "tts_speed", ("set", "increase", "decrease", "restore"), ("speed", "delta"), True, True, _FOLLOWUPS_STANDARD),
    ("run_routine", "routines", "routine", ("run",), ("name",), True, True, _FOLLOWUPS_STANDARD),
    ("set_routine_enabled", "routines", "routine", ("enable", "disable"), ("name", "enabled"), True, True, _FOLLOWUPS_STANDARD),
)

UNIVERSAL_CAPABILITIES: dict[str, UniversalCapability] = {
    row[0]: UniversalCapability(*row, int(tier_of(row[0]))) for row in _CAPABILITY_ROWS
}

# ── Ordinal Recognition ───────────────────────────────────────────────
_ORDINAL = re.compile(
    r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th|last|latest|pehla|pahla|pehle|pahle|pehli|dusra|doosra|dusri|doosri|teesra|teesri|chautha|chauthi|panchwa|panchva|panchvi|aakhri|akhri|antim)\b",
    re.I,
)
_ORDINAL_MAP: dict[str, int] = {
    "first": 0, "1st": 0, "pehla": 0, "pahla": 0, "pehle": 0, "pahle": 0, "pehli": 0,
    "second": 1, "2nd": 1, "dusra": 1, "doosra": 1, "dusri": 1, "doosri": 1,
    "third": 2, "3rd": 2, "teesra": 2, "teesri": 2,
    "fourth": 3, "4th": 3, "chautha": 3, "chauthi": 3,
    "fifth": 4, "5th": 4, "panchwa": 4, "panchva": 4, "panchvi": 4,
    "last": -1, "latest": -1, "aakhri": -1, "akhri": -1, "antim": -1,
}

# ── Domain 1: Conversation & Response Refinement Regexes ──────────────
_SIMPLIFY = re.compile(
    r"\b(?:simple|simpler|simplify|simple language|aa?saa?n|aa?saa?ni|easy terms|in simple words|saral)\b"
    r"|\b(?:aa?saa?n|saral)\s+(?:bhasha|shabdo|shabd)\b"
    r"|\b(?:aur\s+)?simple\s+(?:karo|banao|samjhao)\b"
    r"|सरल|आसान",
    re.I,
)
_DETAIL = re.compile(
    r"\b(?:detail|details|in detail|detailed|elaborate|explain more|more detail|vistaar|vistaar se|gahrai|depth)\b"
    r"|\b(?:aur\s+)?detail\s+mein\b"
    r"|विस्तार|गहराई",
    re.I,
)
_CONCISE = re.compile(
    r"\b(?:short|brief|briefly|concise|summarize|summary|chhota|sanksep|kam shabdo|few words)\b"
    r"|\b(?:short|brief)\s+(?:version|mein)\b"
    r"|\bchhota\s+karo\b"
    r"|संक्षेप|छोटा",
    re.I,
)
_BULLETS = re.compile(
    r"\b(?:bullet|bullets|bullet points|points|list|points mein|numbered list)\b"
    r"|\bpoints\s+mein\s+(?:batao|samjhao|likho)\b"
    r"|बुलेट|पॉइंट",
    re.I,
)
_EXAMPLE = re.compile(
    r"\b(?:example|examples|instance|for instance|udaharan|misaal)\b"
    r"|\bexample\s+(?:ke\s+saath|ke\s+sath|do|batao|dikhao)\b"
    r"|\biska\s+example\b"
    r"|उदाहरण|मिसाल",
    re.I,
)
_TECHNICAL = re.compile(
    r"\b(?:technical|technically|architecture|deep dive|under the hood|code level)\b"
    r"|\btechnical\s+(?:level|terms|mein)\b"
    r"|तकनीकी",
    re.I,
)
_CONTINUE = re.compile(
    r"\b(?:continue|next|next part|keep going|more about this|go on|aage|aur aage)\b"
    r"|\baage\s+(?:batao|chalo|samjhao|bolo)\b"
    r"|\bcontinue\s+karo\b"
    r"|\biske\s+baare\s+mein\s+aur\b"
    r"|आगे|जारी",
    re.I,
)
_HINDI_SWITCH = re.compile(
    r"\b(?:hindi|hindi mein|hindi translation|hindi mein batao|hindi mein samjhao|hindi mein bolo)\b|हिन्दी|हिंदी",
    re.I,
)
_ENGLISH_SWITCH = re.compile(
    r"\b(?:english|in english|english mein|english translation|english mein batao|english please)\b|अंग्रेजी",
    re.I,
)
_PREV_EXPLANATION = re.compile(
    r"\b(?:pehle\s+wale|previous|earlier)\s+(?:explanation|answer|reply|par\s+wapas)\b|पहले वाला",
    re.I,
)
_POINT_EXPLAIN = re.compile(
    r"\b(?:ye|yeh|this|second|first|third|dusra|pehla|teesra)\s+point\s+(?:samjhao|explain|batao)\b",
    re.I,
)

# ── Domain 2: Web & Browser Navigation Regexes ────────────────────────
_URL_REF = re.compile(r"\b(?:link|url|result|website|page|site)\b", re.I)
_BROWSER_RELOAD = re.compile(r"\b(?:reload|refresh|page\s+refresh|page\s+reload)\b|रिफ्रेश", re.I)
_BROWSER_CLOSE_TAB = re.compile(r"\b(?:close\s+(?:this\s+|the\s+)?tab|tab\s+band\s+karo|band\s+karo\s+tab)\b|टैब बंद", re.I)
_BROWSER_NEW_TAB = re.compile(r"\b(?:new\s+tab|naya\s+tab)\b|नया टैब", re.I)
_SEARCH_MORE = re.compile(r"\b(?:aur\s+results|more\s+results|aur\s+search\s+karo|search\s+more)\b", re.I)

# ── Domain 3: Applications & Window Management Regexes ────────────────
_WINDOW_MINIMIZE = re.compile(r"\b(?:minimize|chhota\s+karo|chhota\s+kar\s+do|screen\s+minimize)\b|छोटा करो", re.I)
_WINDOW_MAXIMIZE = re.compile(r"\b(?:maximize|bada\s+karo|bada\s+kar\s+do|wapas\s+bada|full\s*screen)\b|बड़ा करो", re.I)
_WINDOW_RESTORE = re.compile(r"\b(?:restore|bring\s+back|windows\s+wapas|wapas\s+lao)\b|वापस लाओ", re.I)
_WINDOW_CLOSE = re.compile(r"\b(?:band\s+karo|band\s+kar\s+do|isko\s+close\s*(?:karo)?|close\s+(?:this|that|window|the\s+window|active\s+window))\b|बंद करो", re.I)
_WINDOW_SWITCH = re.compile(r"\b(?:switch|switch\s+window|switch\s+app|dusri\s+app|dusri\s+window|next\s+app)\b", re.I)

# ── Domain 4: File & Folder Regexes ───────────────────────────────────
_FILE_KW = re.compile(r"\b(?:file|document|doc|pdf|txt|folder)\b|फ़ाइल|फाइल", re.I)
_FOLDER_OPEN = re.compile(r"\b(?:folder\s+dikhao|folder\s+kholo|open\s+folder|show\s+folder|iska\s+folder|open\s+its\s+folder)\b|फ़ोल्डर|फोल्डर", re.I)

# ── Domain 5: Notes & Todos Regexes ───────────────────────────────────
_NOTE_ADD_POINT = re.compile(
    r"\b(?:isme\s+)?(?:ek\s+)?point\s+(?:aur\s+)?(?:add\s+karo|likho|banao)\b[:\s]*(.*)"
    r"|\b(?:add\s+point|ek\s+point\s+aur|aur\s+note\s+karo|note\s+this\s+too|ek\s+aur\s+point|point\s+add\s+karo)\b[:\s]*(.*)",
    re.I,
)
_TODO_COMPLETE = re.compile(r"\b(?:complete|mark\s+done|done\s+karo|complete\s+karo|finish|khatam\s+karo|task\s+complete|todo\s+complete)\b|पूरा करो", re.I)
_TODO_DELETE = re.compile(r"\b(?:delete\s+todo|delete\s+task|task\s+delete|todo\s+delete|us\s+task\s+ko\s+delete|hata\s+do|remove\s+task|task\s+hatao|todo\s+hatao)\b|हटाओ", re.I)
_TODO_ADD = re.compile(r"\b(?:add\s+todo|add\s+task|ek\s+aur\s+task|task\s+add\s+karo)\b[:\s]*(.*)", re.I)

# ── Domain 6: Reminders & Calendar Regexes ─────────────────────────────
_RESCHEDULE_CUE = re.compile(
    r"\b(?:nahi|actually|instead|reschedule|change\s+time|galat|mera\s+matlab|time\s+badlo)\b"
    r"|\b(?:remind\s+me\s+at|schedule\s+(?:for|at)|move\s+to)\b",
    re.I,
)
_TIME_EXTRACTION = re.compile(
    r"(\d{1,2}(?::\d{2})?\s*(?:am|pm|baje|बजे)?|\d{1,2}\s+baje)",
    re.I,
)

# ── Domain 7: Settings & Personalization Regexes ───────────────────────
_DARK_THEME = re.compile(r"\b(?:dark\s+mode|dark\s+theme)\b|डार्क मोड", re.I)
_LIGHT_THEME = re.compile(r"\b(?:light\s+mode|light\s+theme)\b|लाइट मोड", re.I)
_LANG_HINDI = re.compile(r"\b(?:response\s+language\s+hindi|hindi\s+mein\s+baat\s+karo|hindi\s+mein\s+bolo|talk\s+in\s+hindi)\b|हिंदी में बात", re.I)
_LANG_ENGLISH = re.compile(r"\b(?:response\s+language\s+english|english\s+mein\s+baat\s+karo|english\s+mein\s+bolo|talk\s+in\s+english)\b|अंग्रेजी में बात", re.I)
_SPEED_INCREASE = re.compile(r"\b(?:speak\s+faster|tez\s+bolo|bolne\s+ki\s+speed\s+badhao|speed\s+badhao|faster\s+speech)\b|तेज बोलो", re.I)
_SPEED_DECREASE = re.compile(r"\b(?:speak\s+slower|dheere\s+bolo|bolne\s+ki\s+speed\s+kam|speed\s+kam\s+karo|slower\s+speech)\b|धीमे बोलो", re.I)
_SPEED_NORMAL = re.compile(r"\b(?:normal\s+speed|default\s+speech\s+speed|default\s+speed|speed\s+1(?:\.0)?)\b", re.I)

# ── Domain 8: Routines & Automation Regexes ───────────────────────────
_ROUTINE_RUN = re.compile(r"\b(?:run\s+routine|routine\s+chalao|chalao\s+routine|start\s+routine)\b", re.I)
_ROUTINE_DISABLE = re.compile(r"\b(?:disable\s+routine|routine\s+disable|routine\s+band\s+karo|band\s+kar\s+do\s+routine)\b", re.I)
_ROUTINE_ENABLE = re.compile(r"\b(?:enable\s+routine|routine\s+enable|routine\s+chalu\s+karo)\b", re.I)


def _safe_extract_url(text: str) -> Optional[str]:
    """Safely extracts a valid HTTP/HTTPS URL from entity text or URL string."""
    if not text:
        return None
    match = re.search(r"https?://[^\s\"'>]+", text)
    if not match:
        return None
    url = match.group(0).rstrip(".,;)")
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    host = parsed.netloc.split(":")[0].strip()
    if host.lower() in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return None
    return url


# ── Domain Resolvers ──────────────────────────────────────────────────

def resolve_conversation_refinement(
    user_input: str,
    context_state: dict,
    caci_context: ContextManager,
) -> Optional[UniversalProposal]:
    """Resolves response refinement and continuation commands against the prior assistant response."""
    text = " ".join((user_input or "").strip().split())
    if not text:
        return None
    lower = text.lower()
    if bool(re.search(r"\b(?:screen|window|app|application|volume|awaaz|sound|brightness)\b", lower)):
        return None

    mode: Optional[str] = None
    instruction: str = ""

    if _SIMPLIFY.search(lower) and len(text.split()) <= 10:
        mode = "simplify"
        instruction = "Explain the previous answer in simple, easy-to-understand language for a general audience."
    elif _DETAIL.search(lower) and len(text.split()) <= 8:
        mode = "detail"
        instruction = "Provide a comprehensive, detailed, and in-depth explanation of the previous answer."
    elif _CONCISE.search(lower) and len(text.split()) <= 8:
        mode = "concise"
        instruction = "Provide a very brief, concise, and short summary of the previous answer."
    elif _BULLETS.search(lower) and len(text.split()) <= 8:
        mode = "bullet_points"
        instruction = "Format the key points of the previous explanation into clear, concise bullet points."
    elif _EXAMPLE.search(lower) and len(text.split()) <= 8:
        mode = "example"
        instruction = "Give concrete, practical examples that clearly illustrate the previous explanation."
    elif _TECHNICAL.search(lower) and len(text.split()) <= 8:
        mode = "technical"
        instruction = "Explain the technical details, architecture, and engineering principles behind the previous answer."
    elif _CONTINUE.search(lower) and len(text.split()) <= 8:
        mode = "continue"
        instruction = "Continue explaining the next logical part of the topic from where the previous answer left off, without repeating."
    elif _ENGLISH_SWITCH.search(lower) and len(text.split()) <= 6:
        mode = "translate_english"
        instruction = "Translate and restate the previous answer clearly in English."
    elif _HINDI_SWITCH.search(lower) and len(text.split()) <= 6:
        mode = "translate_hindi"
        instruction = "Translate and restate the previous answer naturally in Hindi / Hinglish."
    elif _PREV_EXPLANATION.search(lower):
        mode = "restore_prior"
        instruction = "Return to and re-explain the previous topic clearly."
    elif _POINT_EXPLAIN.search(lower):
        mode = "point"
        instruction = f"Explain the referenced point from the previous answer: '{text}'."

    if not mode:
        return None

    last_reply = str(context_state.get("last_reply") or "").strip()
    if not last_reply:
        ref = caci_context.latest_reference("assistant_turn")
        if ref:
            last_reply = ref.label.strip()
    if not last_reply and isinstance(context_state.get("conversation"), dict):
        history = context_state["conversation"].get("history", [])
        for entry in reversed(history):
            if isinstance(entry, dict) and entry.get("role") == "assistant" and entry.get("text"):
                last_reply = str(entry["text"]).strip()
                break
    if not last_reply:
        return UniversalProposal(
            domain="conversation",
            intent="chat",
            operation=mode,
            category=ResolutionCategory.CONTINUATION,
            clarification="What would you like me to explain or refine?",
            reason="refinement requested without active prior assistant reply",
        )

    # Safe bounded excerpt: never persist sensitive or unbounded full dumps
    safe_prior = last_reply[:600]
    return UniversalProposal(
        domain="conversation",
        intent="chat",
        operation=mode,
        category=ResolutionCategory.CONTINUATION,
        parameters={"mode": mode, "instruction": instruction, "prior_reply": safe_prior},
        reason=f"conversational follow-up resolved mode={mode}",
    )


def resolve_web_navigation(
    user_input: str,
    caci_context: ContextManager,
) -> Optional[UniversalProposal]:
    """Resolves search result ordinal opening and browser tab controls."""
    text = " ".join((user_input or "").strip().split())
    lower = text.lower()

    if _BROWSER_RELOAD.search(lower) and len(text.split()) <= 5:
        return UniversalProposal(domain="web", intent="reload_page", operation="reload", reason="reload page requested")
    if _BROWSER_CLOSE_TAB.search(lower) and len(text.split()) <= 5:
        return UniversalProposal(domain="web", intent="close_tab", operation="close", reason="close tab requested")
    if _BROWSER_NEW_TAB.search(lower) and len(text.split()) <= 5:
        return UniversalProposal(domain="web", intent="new_tab", operation="new", reason="new tab requested")
    if _SEARCH_MORE.search(lower):
        return UniversalProposal(domain="web", intent="web_search", operation="more", reason="additional results requested")

    ordinal_match = _ORDINAL.search(lower)
    web_cue = bool(_URL_REF.search(lower) or re.search(r"\b(?:open|kholo|kholna|jao|chalo)\b", lower))
    is_ordinal_web = (
        ordinal_match
        and not _FILE_KW.search(lower)
        and not bool(re.search(r"\b(?:app|application|window)\b", lower))
        and (web_cue or len(text.split()) <= 3)
    )

    # Pronoun reference to web result: "open that link" / "us link par jao"
    is_pronoun_web = bool(_URL_REF.search(lower) and re.search(r"\b(?:that|this|us|wahi|yeh|ye)\b", lower))

    if not is_ordinal_web and not is_pronoun_web:
        return None

    ref = None
    if ordinal_match:
        index = _ORDINAL_MAP.get(ordinal_match.group(1).lower(), 0)
        ref = caci_context.reference_set_item("search_results", index)
    else:
        ref = caci_context.latest_reference("web_result")

    if ref is None:
        # Check if generic latest_reference_set_id is search_results
        set_id = caci_context.latest_reference_set_id
        if set_id == "search_results" and ordinal_match:
            index = _ORDINAL_MAP.get(ordinal_match.group(1).lower(), 0)
            ref = caci_context.reference_set_item(set_id, index)

    if ref is None:
        if caci_context.latest_reference_set_id in {"file_results", "app_results", "todo_items"} and not bool(_URL_REF.search(lower)):
            return None
        return UniversalProposal(
            domain="web",
            intent="open_url",
            operation="open",
            category=ResolutionCategory.ENTITY_REFERENCE,
            clarification="Which search result do you mean?",
            reason="web result reference has no matching active session result",
        )

    url = _safe_extract_url(ref.label)
    if not url:
        return UniversalProposal(
            domain="web",
            intent="open_url",
            operation="open",
            category=ResolutionCategory.ENTITY_REFERENCE,
            unsupported_message="Sorry, that search result does not contain a valid web address.",
            reason="stored web result missing valid URL",
        )

    return UniversalProposal(
        domain="web",
        intent="open_url",
        operation="open",
        target=url,
        target_reference=ref.reference_id,
        parameters={"url": url},
        category=ResolutionCategory.ENTITY_REFERENCE,
        reason=f"opened web result from session reference {ref.reference_id}",
    )


def resolve_app_window(
    user_input: str,
    caci_context: ContextManager,
) -> Optional[UniversalProposal]:
    """Resolves window management and application switching."""
    text = " ".join((user_input or "").strip().split())
    lower = text.lower()

    if _WINDOW_MINIMIZE.search(lower) and len(text.split()) <= 5:
        return UniversalProposal(domain="apps", intent="minimize_active_window", operation="minimize", target="active_window", reason="window minimize requested")
    if _WINDOW_MAXIMIZE.search(lower) and len(text.split()) <= 5:
        return UniversalProposal(domain="apps", intent="maximize_active_window", operation="maximize", target="active_window", reason="window maximize requested")
    if _WINDOW_RESTORE.search(lower) and len(text.split()) <= 5:
        return UniversalProposal(domain="apps", intent="restore_windows", operation="restore", target="all_windows", reason="windows restore requested")
    if _WINDOW_CLOSE.search(lower) and len(text.split()) <= 5:
        app_ref = caci_context.latest_reference("last_app") or caci_context.latest_reference("app")
        if app_ref:
            return UniversalProposal(
                domain="apps", intent="close_app", operation="close",
                target=app_ref.label, target_reference=app_ref.reference_id,
                parameters={"app_name": app_ref.label}, reason=f"closed referenced app {app_ref.label}",
            )
        return UniversalProposal(domain="apps", intent="close_active_window", operation="close", target="active_window", reason="active window close requested")
    if _WINDOW_SWITCH.search(lower) and len(text.split()) <= 5:
        ordinal_match = _ORDINAL.search(lower)
        if ordinal_match:
            index = _ORDINAL_MAP.get(ordinal_match.group(1).lower(), 0)
            app_ref = caci_context.reference_set_item("app_results", index)
            if app_ref:
                return UniversalProposal(
                    domain="apps", intent="switch_to_application", operation="switch",
                    target=app_ref.label, target_reference=app_ref.reference_id,
                    parameters={"app_name": app_ref.label}, reason=f"switched to app {app_ref.label}",
                )
        return UniversalProposal(domain="apps", intent="switch_window", operation="switch", target="active_window", reason="generic window switch requested")

    return None


def resolve_file_folder(
    user_input: str,
    caci_context: ContextManager,
) -> Optional[UniversalProposal]:
    """Resolves file search result opening, path revalidation, and parent folder navigation."""
    text = " ".join((user_input or "").strip().split())
    lower = text.lower()

    if bool(re.search(r"\b(?:app|application|window|task|todo|routine|event|reminder)\b", lower)):
        return None

    is_folder_request = bool(_FOLDER_OPEN.search(lower))
    ordinal_match = _ORDINAL.search(lower)
    file_cue = bool(_FILE_KW.search(lower) or re.search(r"\b(?:open|kholo|kholna|wali|wala)\b", lower))
    is_ordinal_file = ordinal_match and (file_cue or len(text.split()) <= 4)
    is_pronoun_file = bool(_FILE_KW.search(lower) and re.search(r"\b(?:that|this|us|wahi|same|ye)\b", lower))

    if not is_folder_request and not is_ordinal_file and not is_pronoun_file:
        return None

    ref = None
    if is_folder_request:
        ref = caci_context.latest_reference("file_path") or caci_context.latest_reference("last_file")
        if ref is None:
            return UniversalProposal(
                domain="files", intent="open_file_explorer", operation="open_folder",
                category=ResolutionCategory.ENTITY_REFERENCE,
                clarification="Which file's folder would you like me to open?",
                reason="parent folder requested without active file context",
            )
        file_path = ref.label
        folder_path = os.path.dirname(file_path) if os.path.isfile(file_path) else file_path
        if not os.path.exists(folder_path):
            return UniversalProposal(
                domain="files", intent="open_file_explorer", operation="open_folder",
                category=ResolutionCategory.ENTITY_REFERENCE,
                unsupported_message=f"The folder for '{os.path.basename(file_path)}' could not be found on disk.",
                reason="folder does not exist on disk",
            )
        return UniversalProposal(
            domain="files", intent="open_file_explorer", operation="open_folder",
            target=folder_path, target_reference=ref.reference_id,
            parameters={"folder_path": folder_path},
            category=ResolutionCategory.ENTITY_REFERENCE,
            reason=f"open parent folder of {file_path}",
        )

    if not ordinal_match and is_pronoun_file:
        file_set = caci_context.reference_set("file_results")
        if file_set and len(file_set) > 1:
            return UniversalProposal(
                domain="files", intent="open_file", operation="open",
                category=ResolutionCategory.AMBIGUOUS,
                clarification="Which file do you mean?",
                reason="multiple active files in result set without ordinal reference",
            )
        ref = caci_context.latest_reference("file_path") or caci_context.latest_reference("last_file")
    elif ordinal_match:
        index = _ORDINAL_MAP.get(ordinal_match.group(1).lower(), 0)
        ref = caci_context.reference_set_item("file_results", index)
        if ref is None and caci_context.latest_reference_set_id == "file_results":
            ref = caci_context.reference_set_item(None, index)
    else:
        ref = caci_context.latest_reference("file_path") or caci_context.latest_reference("last_file")

    if ref is None:
        return UniversalProposal(
            domain="files", intent="open_file", operation="open",
            category=ResolutionCategory.ENTITY_REFERENCE,
            clarification="Which file do you mean?",
            reason="file reference has no matching active session file",
        )

    file_path = ref.label
    if not os.path.exists(file_path):
        return UniversalProposal(
            domain="files", intent="open_file", operation="open",
            category=ResolutionCategory.ENTITY_REFERENCE,
            unsupported_message=f"The file '{os.path.basename(file_path)}' could not be found on disk.",
            reason="revalidated path does not exist on disk",
        )

    return UniversalProposal(
        domain="files", intent="open_file", operation="open",
        target=file_path, target_reference=ref.reference_id,
        parameters={"file_path": file_path},
        category=ResolutionCategory.ENTITY_REFERENCE,
        reason=f"opened file from session reference {ref.reference_id}",
    )


def resolve_notes_todos(
    user_input: str,
    caci_context: ContextManager,
) -> Optional[UniversalProposal]:
    """Resolves note appending/reading/clearing and to-do item completions/deletions."""
    text = " ".join((user_input or "").strip().split())
    lower = text.lower()

    # Note point addition
    match_note = _NOTE_ADD_POINT.search(text)
    if match_note:
        raw_text = (match_note.group(1) or match_note.group(2) or "").strip()
        point_text = re.sub(r"^(?:aur\s+)?(?:add\s+)?(?:karo|likho)?[:\s]*", "", raw_text, flags=re.I).strip()
        if point_text:
            return UniversalProposal(
                domain="productivity", intent="take_note", operation="append",
                parameters={"text": point_text},
                reason="append point to notes",
            )

    # Note read / clear
    if re.search(r"\b(?:notes\s+dikhao|show\s+notes|read\s+notes|list\s+notes)\b", lower) and len(text.split()) <= 4:
        return UniversalProposal(domain="productivity", intent="read_notes", operation="read", reason="read notes")
    if re.search(r"\b(?:clear\s+notes|notes\s+clear|delete\s+all\s+notes)\b", lower) and len(text.split()) <= 4:
        return UniversalProposal(domain="productivity", intent="clear_notes", operation="clear", reason="clear notes")

    # To-do addition
    match_todo_add = _TODO_ADD.search(text)
    if match_todo_add:
        todo_text = match_todo_add.group(1).strip()
        if todo_text:
            return UniversalProposal(
                domain="productivity", intent="add_todo", operation="add",
                parameters={"text": todo_text},
                reason="add new to-do task",
            )

    # To-do completion or deletion
    is_complete = bool(_TODO_COMPLETE.search(lower))
    is_delete = bool(_TODO_DELETE.search(lower))
    if not is_complete and not is_delete:
        return None

    ordinal_match = _ORDINAL.search(lower)
    ref = None
    if ordinal_match:
        index = _ORDINAL_MAP.get(ordinal_match.group(1).lower(), 0)
        ref = caci_context.reference_set_item("todo_items", index)
        if ref is None and caci_context.latest_reference_set_id == "todo_items":
            ref = caci_context.reference_set_item(None, index)
    else:
        ref = caci_context.latest_reference("todo_item")

    op_name = "complete" if is_complete else "delete"
    intent_name = "complete_todo" if is_complete else "delete_todo"

    if ref is None:
        return UniversalProposal(
            domain="productivity", intent=intent_name, operation=op_name,
            category=ResolutionCategory.ENTITY_REFERENCE,
            clarification=f"Which to-do would you like me to {'mark as done' if is_complete else 'delete'}?",
            reason=f"to-do {op_name} requested without active to-do item",
        )

    # Extract ID from label "[1a2b3c] task text"
    label = ref.label
    id_match = re.search(r"\[([a-f0-9]{4,8})\]", label)
    identifier = id_match.group(1) if id_match else label

    return UniversalProposal(
        domain="productivity", intent=intent_name, operation=op_name,
        target=identifier, target_reference=ref.reference_id,
        parameters={"identifier": identifier, "task_text": label},
        category=ResolutionCategory.ENTITY_REFERENCE,
        reason=f"to-do {op_name} resolved from session reference {ref.reference_id}",
    )


def resolve_reminders_calendar(
    user_input: str,
    caci_context: ContextManager,
) -> Optional[UniversalProposal]:
    """Resolves reminder and calendar reschedule/correction follow-ups."""
    text = " ".join((user_input or "").strip().split())
    lower = text.lower()

    if not _RESCHEDULE_CUE.search(lower):
        return None

    time_match = _TIME_EXTRACTION.search(lower)
    if not time_match:
        return None

    new_time = time_match.group(1).strip()
    recent = caci_context.recent_actions()
    last_action = recent[-1].action if recent else None

    # Check if last action was reminder
    if last_action and last_action.intent == "reminder_add":
        orig_msg = last_action.validated_parameters.get("message") or "reminder"
        return UniversalProposal(
            domain="productivity", intent="reminder_add", operation="reschedule",
            target="reminder",
            parameters={"message": orig_msg, "when": new_time},
            category=ResolutionCategory.CORRECTION,
            reason=f"rescheduled reminder to {new_time}",
        )

    # Check if last action was calendar create
    if last_action and last_action.intent == "calendar_create":
        orig_title = last_action.validated_parameters.get("title") or "Meeting"
        return UniversalProposal(
            domain="productivity", intent="calendar_create", operation="reschedule",
            target="calendar",
            parameters={"title": orig_title, "when": new_time},
            category=ResolutionCategory.CORRECTION,
            reason=f"rescheduled calendar event to {new_time}",
        )

    # Check active entities
    rem_ref = caci_context.latest_reference("reminder")
    if rem_ref:
        return UniversalProposal(
            domain="productivity", intent="reminder_add", operation="reschedule",
            target="reminder",
            parameters={"message": rem_ref.label, "when": new_time},
            category=ResolutionCategory.CORRECTION,
            reason=f"rescheduled reminder from entity to {new_time}",
        )

    return None


def resolve_settings_personalization(
    user_input: str,
    caci_context: ContextManager,
    db: Any = None,
) -> Optional[UniversalProposal]:
    """Resolves theme, language, and speech speed personalizations."""
    text = " ".join((user_input or "").strip().split())
    lower = text.lower()

    if _DARK_THEME.search(lower) and len(text.split()) <= 6:
        return UniversalProposal(domain="settings", intent="dark_mode", operation="set", reason="dark mode requested")
    if _LIGHT_THEME.search(lower) and len(text.split()) <= 6:
        return UniversalProposal(domain="settings", intent="light_mode", operation="set", reason="light mode requested")

    if _LANG_HINDI.search(lower) and len(text.split()) <= 7:
        return UniversalProposal(domain="settings", intent="set_language", operation="set", parameters={"language": "hindi"}, reason="language set to hindi")
    if _LANG_ENGLISH.search(lower) and len(text.split()) <= 7:
        return UniversalProposal(domain="settings", intent="set_language", operation="set", parameters={"language": "english"}, reason="language set to english")

    if _SPEED_INCREASE.search(lower) and len(text.split()) <= 7:
        return UniversalProposal(domain="settings", intent="set_speech_speed", operation="increase", parameters={"delta": 0.1}, reason="speech speed increase")
    if _SPEED_DECREASE.search(lower) and len(text.split()) <= 7:
        return UniversalProposal(domain="settings", intent="set_speech_speed", operation="decrease", parameters={"delta": -0.1}, reason="speech speed decrease")
    if _SPEED_NORMAL.search(lower) and len(text.split()) <= 6:
        return UniversalProposal(domain="settings", intent="set_speech_speed", operation="restore", parameters={"speed": 1.0}, reason="speech speed restore")

    return None


def resolve_routines_automation(
    user_input: str,
    caci_context: ContextManager,
    db: Any = None,
) -> Optional[UniversalProposal]:
    """Resolves routine execution, enable, and disable follow-up operations."""
    text = " ".join((user_input or "").strip().split())
    lower = text.lower()

    is_run = bool(_ROUTINE_RUN.search(lower))
    is_disable = bool(_ROUTINE_DISABLE.search(lower))
    is_enable = bool(_ROUTINE_ENABLE.search(lower))

    if not is_run and not is_disable and not is_enable:
        return None

    # Extract routine name: strip cues
    cleaned = re.sub(r"\b(?:run|chalao|start|trigger|kick\s+off|disable|enable|band\s+karo|chalu\s+karo|routine|my|the|mera|us)\b", "", lower).strip()
    routine_name = cleaned or None

    if not routine_name:
        ref = caci_context.latest_reference("routine")
        if ref:
            routine_name = ref.label

    if not routine_name:
        return UniversalProposal(
            domain="routines", intent="run_routine" if is_run else "set_routine_enabled",
            operation="run" if is_run else ("disable" if is_disable else "enable"),
            category=ResolutionCategory.ENTITY_REFERENCE,
            clarification="Which routine do you mean?",
            reason="routine requested without identifiable routine name",
        )

    if is_run:
        return UniversalProposal(
            domain="routines", intent="run_routine", operation="run",
            target=routine_name, parameters={"name": routine_name},
            reason=f"run routine '{routine_name}'",
        )
    return UniversalProposal(
        domain="routines", intent="set_routine_enabled",
        operation="disable" if is_disable else "enable",
        target=routine_name, parameters={"name": routine_name, "enabled": is_enable},
        reason=f"{'enable' if is_enable else 'disable'} routine '{routine_name}'",
    )


def resolve_universal_command(
    user_input: str,
    detected_intent: Optional[str],
    match: Any,
    caci_context: ContextManager,
    context_state: dict,
    db: Any = None,
) -> Optional[UniversalProposal]:
    """
    Master resolution entrypoint for CACI Universal Domains.
    Tests candidate domains in priority order; never invokes external tools or shell commands.
    """
    text = " ".join((user_input or "").strip().split())
    if not text:
        return None

    # 1. AI Conversation Refinement (highest relevance when modifying prior answer)
    refinement = resolve_conversation_refinement(text, context_state, caci_context)
    if refinement is not None:
        return refinement

    # 2. Web search & browser navigation
    web_prop = resolve_web_navigation(text, caci_context)
    if web_prop is not None:
        return web_prop

    # 3. File & Folder management
    file_prop = resolve_file_folder(text, caci_context)
    if file_prop is not None:
        return file_prop

    # 4. Applications & window controls
    app_prop = resolve_app_window(text, caci_context)
    if app_prop is not None:
        return app_prop

    # 5. Notes & to-dos
    notes_prop = resolve_notes_todos(text, caci_context)
    if notes_prop is not None:
        return notes_prop

    # 6. Reminders & Calendar
    rem_prop = resolve_reminders_calendar(text, caci_context)
    if rem_prop is not None:
        return rem_prop

    # 7. Settings & Personalization
    set_prop = resolve_settings_personalization(text, caci_context, db=db)
    if set_prop is not None:
        return set_prop

    # 8. Routines & Automation
    rout_prop = resolve_routines_automation(text, caci_context, db=db)
    if rout_prop is not None:
        return rout_prop

    return None


def execute_universal(ctx: dict, proposal: UniversalProposal) -> str:
    """Executes a validated UniversalProposal through existing application handlers."""
    intent = proposal.intent
    db = ctx.get("db")

    # Domain: Web
    if intent == "open_url":
        url = proposal.parameters.get("url") or proposal.target or ""
        msg = web_tools.open_url(url)
        report_execution_outcome(
            ctx,
            ExecutionOutcome(
                status=ExecutionStatus.SUCCEEDED if "Opening" in msg else ExecutionStatus.FAILED,
                actual_result={"url": url},
                result_summary=msg,
                establishes_context=True,
            ),
        )
        return msg

    if intent == "reload_page":
        msg = system_tools.reload_page()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=True))
        return msg

    if intent == "close_tab":
        msg = system_tools.close_tab()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=False))
        return msg

    if intent == "new_tab":
        msg = system_tools.new_tab()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=True))
        return msg

    # Domain: Files
    if intent == "open_file":
        path = proposal.parameters.get("file_path") or proposal.target or ""
        msg = system_tools.find_and_open_file(path)
        report_execution_outcome(
            ctx,
            ExecutionOutcome(
                status=ExecutionStatus.SUCCEEDED if "Opening" in msg or "opened" in msg.lower() else ExecutionStatus.FAILED,
                actual_result={"path": path},
                result_summary=msg,
                establishes_context=True,
            ),
        )
        return msg

    if intent == "open_file_explorer":
        folder = proposal.parameters.get("folder_path") or proposal.target or ""
        if folder and os.path.isdir(folder):
            try:
                os.startfile(folder)
                msg = f"Opening folder: {os.path.basename(folder) or folder}"
                report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"folder": folder}, result_summary=msg, establishes_context=True))
                return msg
            except Exception as exc:
                msg = f"Could not open folder: {exc}"
                report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.FAILED, error_class=type(exc).__name__, result_summary=msg))
                return msg
        return "Folder not found."

    # Domain: Apps & Windows
    if intent == "open_app":
        app_name = proposal.parameters.get("app_name") or proposal.target or ""
        msg = system_tools.open_application(app_name)
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"app": app_name}, result_summary=msg, establishes_context=True))
        return msg

    if intent == "close_app":
        app_name = proposal.parameters.get("app_name") or proposal.target or ""
        msg = system_tools.close_application(app_name)
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"app": app_name}, result_summary=msg, establishes_context=False))
        return msg

    if intent == "switch_to_application":
        app_name = proposal.parameters.get("app_name") or proposal.target or ""
        msg = system_tools.switch_to_application(app_name)
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"app": app_name}, result_summary=msg, establishes_context=True))
        return msg

    if intent == "minimize_active_window":
        msg = system_tools.minimize_active_window()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=True))
        return msg

    if intent == "maximize_active_window":
        msg = system_tools.maximize_active_window()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=True))
        return msg

    if intent == "restore_windows":
        msg = system_tools.restore_windows()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=True))
        return msg

    if intent == "close_active_window":
        msg = system_tools.close_active_window()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=False))
        return msg

    if intent == "switch_window":
        msg = system_tools.switch_window()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=True))
        return msg

    # Domain: Notes & Todos
    if intent == "take_note":
        text = str(proposal.parameters.get("text") or "")
        msg = system_tools.take_note(text)
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"note": text}, result_summary=msg, establishes_context=True))
        return msg

    if intent == "read_notes":
        msg = system_tools.read_notes()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=True))
        return msg

    if intent == "clear_notes":
        msg = system_tools.clear_notes()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=False))
        return msg

    if intent == "add_todo":
        text = str(proposal.parameters.get("text") or "")
        msg = system_tools.add_todo(text)
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"todo": text}, result_summary=msg, establishes_context=True))
        return msg

    if intent == "complete_todo":
        identifier = str(proposal.parameters.get("identifier") or proposal.target or "")
        msg = system_tools.complete_todo(identifier)
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"identifier": identifier}, result_summary=msg, establishes_context=True))
        return msg

    if intent == "delete_todo":
        identifier = str(proposal.parameters.get("identifier") or proposal.target or "")
        msg = system_tools.delete_todo(identifier)
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"identifier": identifier}, result_summary=msg, establishes_context=False))
        return msg

    # Domain: Reminders & Calendar
    if intent == "reminder_add":
        reminders = ctx.get("reminders")
        msg = proposal.parameters.get("message", "reminder")
        when = proposal.parameters.get("when", "in 5 minutes")
        if reminders and hasattr(reminders, "add_reminder"):
            reply = reminders.add_reminder(msg, when)
            report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"message": msg, "when": when}, result_summary=reply, establishes_context=True))
            return reply
        return "Reminder service is not currently available."

    if intent == "calendar_create":
        from sara.tools import calendar as cal_tools
        title = proposal.parameters.get("title", "Event")
        when = proposal.parameters.get("when", "tomorrow")
        try:
            reply = cal_tools.create_event(title, when)
            report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"title": title, "when": when}, result_summary=str(reply), establishes_context=True))
            return f"Scheduled {title} for {when}."
        except Exception as exc:
            report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.FAILED, error_class=type(exc).__name__, result_summary=str(exc)))
            return "Could not schedule that event."

    # Domain: Settings
    if intent == "dark_mode":
        msg = system_tools.dark_mode()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=True))
        return msg

    if intent == "light_mode":
        msg = system_tools.light_mode()
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, result_summary=msg, establishes_context=True))
        return msg

    if intent == "set_language":
        lang = str(proposal.parameters.get("language") or "english").lower()
        if db and hasattr(db, "set_preference"):
            db.set_preference("language_mode", lang)
        brain = ctx.get("brain")
        if brain and hasattr(brain, "set_language"):
            brain.set_language(lang)
        msg = f"Response language set to {lang.capitalize()}."
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"language": lang}, result_summary=msg, establishes_context=True))
        return msg

    if intent == "set_speech_speed":
        current_speed = 1.0
        if db and hasattr(db, "get_preference"):
            try:
                current_speed = float(db.get_preference("speech_speed", "1.0") or 1.0)
            except Exception:
                current_speed = 1.0
        if "speed" in proposal.parameters:
            new_speed = float(proposal.parameters["speed"])
        else:
            delta = float(proposal.parameters.get("delta", 0.0))
            new_speed = current_speed + delta
        new_speed = max(0.5, min(2.0, round(new_speed, 2)))
        if db and hasattr(db, "set_preference"):
            db.set_preference("speech_speed", str(new_speed))
        msg = f"Speech speed set to {new_speed}x."
        report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"speed": new_speed}, result_summary=msg, establishes_context=True))
        return msg

    # Domain: Routines
    if intent == "run_routine":
        name = str(proposal.parameters.get("name") or proposal.target or "")
        from sara.core.routines import run_routine
        try:
            run_routine(name, ctx)
            msg = f"Routine '{name}' completed."
            report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"routine": name}, result_summary=msg, establishes_context=True))
            return msg
        except Exception as exc:
            msg = f"Could not run routine '{name}'."
            report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.FAILED, error_class=type(exc).__name__, result_summary=msg))
            return msg

    if intent == "set_routine_enabled":
        name = str(proposal.parameters.get("name") or proposal.target or "")
        enabled = bool(proposal.parameters.get("enabled", True))
        if db and hasattr(db, "set_routine_enabled"):
            db.set_routine_enabled(name, enabled)
            state_str = "enabled" if enabled else "disabled"
            msg = f"Routine '{name}' has been {state_str}."
            report_execution_outcome(ctx, ExecutionOutcome(status=ExecutionStatus.SUCCEEDED, actual_result={"routine": name, "enabled": enabled}, result_summary=msg, establishes_context=True))
            return msg
        return "Could not update routine setting."

    return "Operation completed."


def proposal_from_tool_call(intent: str, tool_args: Mapping[str, Any]) -> Optional[UniversalProposal]:
    """Bridges planner / tool-router tool calls into a validated UniversalProposal."""
    capability = UNIVERSAL_CAPABILITIES.get(intent)
    if capability is None:
        return None
    return UniversalProposal(
        domain=capability.domain,
        intent=intent,
        operation=capability.operations[0] if capability.operations else "execute",
        parameters=dict(tool_args),
        reason=f"proposal bridged from planner tool call '{intent}'",
    )
