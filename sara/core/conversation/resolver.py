"""Deterministic, non-executing follow-up classification."""
from __future__ import annotations

import re
from typing import Optional

from .contracts import ActionRecord, ResolutionCategory, ResolutionResult

_REPEAT = re.compile(r"\b(?:again|once more|one more time|repeat|dobara|phir se|ek baar aur)\b", re.I)
_CORRECTION = re.compile(r"\b(?:no|nope|actually|instead|correct|nahi|nahin|galat|mera matlab|replace)\b", re.I)
_INCREASE = re.compile(r"\b(?:increase|raise|higher|badhao|badhaiye|zyada|upar)\b", re.I)
_DECREASE = re.compile(r"\b(?:less|reduce|lower|decrease|kam|ghatao|ghataiye|thoda kam|neeche)\b", re.I)
_MORE_ONLY = re.compile(r"^(?:(?:a little|a bit|thoda|thodi)\s+)?more(?:\s+(?:please|now))?$", re.I)
_UP_DOWN_VERB = re.compile(r"\b(?:turn|move|bring|make|set)\s+(?:it\s+)?(?:up|down)\b|\b(?:upar|neeche)\s+(?:karo|kar do|do)\b", re.I)
# _REFERENCE: matches pronouns and demonstratives ONLY when used as standalone
# referential pro-forms or when explicitly specifying an entity noun (e.g. "that file"),
# NOT as determiners preceding an open-world noun phrase ("in this world").
#
# "explain this"      → matches (standalone "this", no following content word)
# "open that file"    → matches ("that" + entity noun "file")
# "close that app"    → matches ("that" + entity noun "app")
# "in this world"     → does NOT match ("this" followed by non-entity noun ≥3 chars)
# "in this country"   → does NOT match (same reason)
# "this morning"      → does NOT match ("morning" is non-entity noun)
# "isko band karo"    → matches (Hindi pronoun, always referential)
_ENTITY_SPECIFIER_NOUNS = r"(?:one|file|app|application|link|item|result|tab|window|page|video|wala|waali|waale)"

_REFERENCE = re.compile(
    rf"""(?:
        \bit\b                                               # bare "it"
      | \b(?:this|that)\s+{_ENTITY_SPECIFIER_NOUNS}\b       # "this/that" + entity noun
      | \b(?:this|that)\b(?!\s+[a-z]{{3,}})                 # "this/that" NOT before content word
      | \b(?:isko|usko|ise|wahi|yeh|ye|iska|uska)\b         # Hindi referential pronouns
    )""",
    re.I | re.VERBOSE,
)

# _EXPLAIN: matches content-request verbs / phrases ONLY when they are NOT
# the head of a full open-ended question (i.e., "what is X" where X is a
# substantive multi-word NP is regular chat, not a reference-explain request).
#
# "explain this"              → matches (short, standalone)
# "describe it"               → matches
# "what is the best in this world?" → does NOT trigger reference path
#       (checked below: 6+ words + question-word + topic noun)
# "samjhao yeh"               → matches (Hindi)
_EXPLAIN = re.compile(r"\b(?:explain|describe|summari[sz]e|what is|samjhao|batao)\b", re.I)

# Question-opener pattern: "what is/are/was ...", "which ...", "who is ...", "how ..."
# Used to suppress false _EXPLAIN hits in full open-ended questions.
_OPEN_QUESTION = re.compile(
    r"""^(?:
        (?:what|which|who|whose|when|where|how)\s+(?:is|are|was|were|does|do|did|can|could|should|would|will|have|has|had)\b
      | (?:what|which|who|whose|when|where|how)\s+\w+\s+\w+   # "what kind of ..." etc.
    )""",
    re.I | re.VERBOSE,
)
_REFERENCE_OPERATION = re.compile(r"\b(?:open|close|read|delete|remove|move|select|play|download|search|find|save|change|modify)\b", re.I)
_ORDINAL_OBJECT = re.compile(r"\b(?:one|result|item|option|link|file|app|application|video|wala|waali|waale|ko)\b", re.I)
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
_CHAIN = re.compile(r"\b(?:also|and then|after that|plus|saath mein|aur ek|phir)\b", re.I)
_CANCEL = re.compile(r"\b(?:cancel|never mind|stop that|forget it|radd|mat karo|rehne do)\b", re.I)
_CONFIRM = re.compile(r"^(?:yes|yeah|yep|haan|ji haan|confirm|okay|ok)\b", re.I)
_TOPIC_SWITCH = re.compile(r"^(?:what about|how about|aur\s+.+\s+(?:ka|ki|ke|about))\b", re.I)
_PARAMETER_SET = re.compile(r"\b(?:set|make|keep|put|rakho|rakh do|kar do)\b", re.I)
_NUMBER = re.compile(r"(?<!\w)(\d{1,3})(\s*%|\s+percent)?\b", re.I)


def domain_for_intent(intent: str) -> str:
    name = (intent or "").lower()
    for domain, prefixes in {
        "media": ("play_", "pause_", "resume_", "next_", "previous_", "stop_media"),
        "web": ("weather", "news", "web_", "open_url", "summarize_url", "followup_"),
        "apps": ("open_app", "close_app", "switch_to_application", "restart_application"),
        "files": ("find_file", "open_file", "notify_on_file"),
        "productivity": ("reminder_", "set_timer", "set_alarm", "take_note", "read_notes", "todo", "calendar_"),
        "audio": ("volume", "mute", "unmute", "brightness"),
        "system": ("system", "wifi", "bluetooth", "service", "window", "lock_pc", "shutdown", "restart"),
        "memory": ("memory_", "notes_"),
    }.items():
        if any(name.startswith(prefix) for prefix in prefixes):
            return domain
    return "conversation"


def _clarify(reason: str, prompt: str, *, category: ResolutionCategory = ResolutionCategory.AMBIGUOUS,
             candidate: Optional[str] = None, operation: Optional[str] = None,
             used: tuple[str, ...] = ()) -> ResolutionResult:
    return ResolutionResult(
        category=category,
        canonical_intent_candidate=candidate,
        proposed_operation=operation,
        context_references_used=used,
        certainty="low",
        clarification_required=True,
        clarification_prompt=prompt,
        reason=reason,
    )


def _recent_actions(context) -> tuple[ActionRecord, ...]:
    return context.recent_actions() if hasattr(context, "recent_actions") else ()


def _references(context):
    return context.references() if hasattr(context, "references") else ()


def resolve_followup(
    user_input: str,
    context,
    *,
    detected_intent: Optional[str] = None,
    available_capabilities: Optional[dict[str, tuple[str, ...]]] = None,
) -> ResolutionResult:
    """Classify a turn from deterministic cues and session context; never invokes a tool."""
    text = " ".join((user_input or "").strip().split())
    lower = text.lower()
    actions = _recent_actions(context)
    refs = _references(context)
    latest = actions[-1] if actions else None
    capabilities = available_capabilities or {}

    if _CANCEL.search(lower) or _CONFIRM.match(lower):
        return ResolutionResult(
            ResolutionCategory.CONFIRMATION_CANCELLATION,
            certainty="high", reason="explicit confirmation/cancellation wording; dispatcher owns pending state",
        )

    if _REPEAT.search(lower):
        repeatable = [record for record in actions if "repeat" in record.action.modification_capabilities]
        if len(repeatable) == 1:
            repeat_action = repeatable[0]
            return ResolutionResult(
                ResolutionCategory.REPETITION,
                repeat_action.action.intent,
                repeat_action.action.target_reference,
                repeat_action.action.operation,
                context_references_used=(repeat_action.record_id,),
                certainty="high",
                reason="one fresh successful action explicitly marked repeatable",
            )
        if len(repeatable) > 1:
            return _clarify("multiple recent actions are repeatable", "Which action should I repeat?", category=ResolutionCategory.REPETITION)
        return _clarify("repeat requested without one repeatable successful action", "What would you like me to repeat?", category=ResolutionCategory.REPETITION)

    correction = bool(_CORRECTION.search(lower))
    increase = bool(
        _INCREASE.search(lower)
        or _MORE_ONLY.fullmatch(lower)
        or (_UP_DOWN_VERB.search(lower) and re.search(r"\bup\b|\bupar\b", lower))
    )
    decrease = bool(
        _DECREASE.search(lower)
        or (_UP_DOWN_VERB.search(lower) and re.search(r"\bdown\b|\bneeche\b", lower))
    )
    if increase and decrease and not correction:
        return _clarify("both increase and decrease directions were detected", "Should I increase it or decrease it?", category=ResolutionCategory.AMBIGUOUS)
    adjustment = increase or decrease
    if correction or adjustment:
        expected = "replace" if correction else ("increase" if increase else "decrease")
        eligible = [
            record for record in actions
            if expected in (
                set(record.action.modification_capabilities)
                | set(capabilities.get(record.action.intent, ()))
            )
        ]
        if len(eligible) > 1:
            return _clarify(
                "multiple recent successful actions support this change",
                "Which recent action should I adjust?",
                category=ResolutionCategory.AMBIGUOUS,
                operation=expected,
            )
        target_action = eligible[0] if eligible else None
        if target_action is None:
            prompt = "Which recent action or value should I change?"
            return _clarify("no recent successful action is available", prompt,
                            category=ResolutionCategory.CORRECTION if correction else ResolutionCategory.INCREMENTAL_ADJUSTMENT)
        parameter = None
        match = _NUMBER.search(lower)
        if match:
            parameter = {"value": int(match.group(1)), "unit": "%" if match.group(2) else "number"}
        cat = ResolutionCategory.CORRECTION if correction else ResolutionCategory.INCREMENTAL_ADJUSTMENT
        return ResolutionResult(
            category=cat,
            canonical_intent_candidate=target_action.action.intent,
            target_reference=target_action.action.target_reference,
            proposed_operation=expected,
            extracted_parameters=parameter or {},
            context_references_used=(target_action.record_id,),
            certainty="medium",
            reason="one fresh successful action declares the requested modification capability",
        )

    parameter_match = _NUMBER.search(lower)
    if parameter_match and _PARAMETER_SET.search(lower) and _REFERENCE.search(lower):
        eligible = [
            record for record in actions
            if "replace" in (
                set(record.action.modification_capabilities)
                | set(capabilities.get(record.action.intent, ()))
            )
        ]
        if len(eligible) == 1:
            target_action = eligible[0]
            return ResolutionResult(
                ResolutionCategory.PARAMETER_MODIFICATION,
                canonical_intent_candidate=target_action.action.intent,
                target_reference=target_action.action.target_reference,
                proposed_operation="replace",
                extracted_parameters={
                    "value": int(parameter_match.group(1)),
                    "unit": "%" if parameter_match.group(2) else "number",
                },
                context_references_used=(target_action.record_id,),
                certainty="medium",
                reason="one fresh successful action permits replacement of the referenced parameter",
            )
        return _clarify(
            "parameter replacement has no unique modifiable successful action",
            f"Which value should I set to {parameter_match.group(1)}{parameter_match.group(2) or ''}?",
            category=ResolutionCategory.PARAMETER_MODIFICATION,
        )

    ordinal_match = _ORDINAL.search(lower)
    ordinal_reference = bool(
        ordinal_match
        and (_ORDINAL_OBJECT.search(lower) or _REFERENCE_OPERATION.search(lower) or len(text.split()) <= 2)
    )
    if ordinal_reference:
        ordinal_text = ordinal_match.group(1).lower()
        index = _ORDINAL_MAP.get(ordinal_text, 0)
        reference_set_id = getattr(context, "latest_reference_set_id", None)
        ref = context.reference_set_item(reference_set_id, index) if reference_set_id and hasattr(context, "reference_set_item") else None
        operation = "open" if re.search(r"\b(?:open|kholo|kholna)\b", lower) else None
        if ref:
            return ResolutionResult(
                ResolutionCategory.ENTITY_REFERENCE,
                target_reference=ref.reference_id,
                proposed_operation=operation,
                context_references_used=(ref.reference_id,),
                certainty="high",
                reason="ordinal resolved against the current unexpired result set",
            )
        return _clarify("ordinal reference has no current result set", "Which result do you mean?", category=ResolutionCategory.ENTITY_REFERENCE, operation=operation)

    # A reference-explain must have an actual standalone reference pronoun AND
    # (a) an explicit explain/describe verb, OR (b) a reference-operation verb,
    # OR (c) the message is very short (≤3 words, e.g. "explain this", "open it").
    # Guard: open-ended questions with 6+ words beginning with a question-word
    # (e.g. "what is the best in this world?") are NOT reference-explain –
    # they are ordinary conversational questions that must reach the LLM.
    _is_open_question = bool(
        _OPEN_QUESTION.search(lower)
        and len(text.split()) >= 6
    )
    _has_explain = _EXPLAIN.search(lower) and not _is_open_question
    reference_requested = bool(
        _REFERENCE.search(lower)
        and (_has_explain or _REFERENCE_OPERATION.search(lower) or len(text.split()) <= 3)
    )
    if reference_requested:
        candidates = list(refs)
        if _has_explain:
            if len(candidates) == 1:
                ref = candidates[0]
                return ResolutionResult(
                    ResolutionCategory.ENTITY_REFERENCE,
                    target_reference=ref.reference_id,
                    proposed_operation="explain",
                    context_references_used=(ref.reference_id,),
                    certainty="medium",
                    reason="one fresh session entity matches a content-reference request",
                )
            return _clarify("content reference is missing or has multiple live candidates", "What should I explain?", category=ResolutionCategory.ENTITY_REFERENCE, operation="explain")
        if len(candidates) == 1:
            ref = candidates[0]
            return ResolutionResult(
                ResolutionCategory.ENTITY_REFERENCE,
                target_reference=ref.reference_id,
                context_references_used=(ref.reference_id,),
                certainty="medium",
                reason="one fresh entity reference is available",
            )
        return _clarify("entity reference is missing or ambiguous", "Which item are you referring to?", category=ResolutionCategory.ENTITY_REFERENCE)

    if _TOPIC_SWITCH.search(lower):
        if latest:
            return ResolutionResult(
                ResolutionCategory.CONTINUATION,
                canonical_intent_candidate=latest.action.intent,
                target_reference=latest.action.target_reference,
                proposed_operation="switch_topic",
                context_references_used=(latest.record_id,),
                certainty="low",
                clarification_required=True,
                clarification_prompt="What topic or place should I check?",
                reason="topic-switch cue needs an explicit new topic/place",
            )
        return _clarify("topic-switch cue has no eligible prior topic", "What topic or place are you asking about?", category=ResolutionCategory.CONTINUATION)

    if detected_intent and detected_intent != "chat":
        if _CHAIN.search(lower):
            return ResolutionResult(
                ResolutionCategory.ADDITION,
                canonical_intent_candidate=detected_intent,
                proposed_operation=detected_intent,
                certainty="high",
                reason="explicit intent detected with a chaining cue",
            )
        if _CORRECTION.search(lower) and _NUMBER.search(lower):
            value_match = _NUMBER.search(lower)
            parameter = {"value": int(value_match.group(1)), "unit": "%" if value_match.group(2) else "number"}
            return ResolutionResult(
                ResolutionCategory.CORRECTION,
                canonical_intent_candidate=detected_intent,
                proposed_operation=detected_intent,
                extracted_parameters=parameter,
                certainty="medium",
                reason="explicit intent and correction marker; dispatcher must still validate and authorize",
            )
        return ResolutionResult(
            ResolutionCategory.NEW_INTENT,
            canonical_intent_candidate=detected_intent,
            proposed_operation=detected_intent,
            certainty="high",
            reason="existing deterministic intent detector selected this intent",
        )

    return ResolutionResult(
        ResolutionCategory.NEW_INTENT,
        canonical_intent_candidate="chat",
        certainty="high",
        reason="no follow-up structure or explicit intent was detected",
    )
