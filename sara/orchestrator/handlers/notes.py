"""
sara.orchestrator.handlers.notes

Notes and to-dos. Split out of the former monolithic
intent_handlers.py -- see that module's docstring.
"""
from sara.tools import system as system_tools
from sara.core.security.untrusted import guard_spoken

from ..command_helpers import _quick

def _h_take_note(match, ctx):
    if not match:
        return None
    return _quick(ctx, system_tools.take_note(match.group(1).strip()))


def _h_read_notes(match, ctx):
    return _quick(ctx, guard_spoken(system_tools.read_notes(), "notes"))


def _h_clear_notes(match, ctx):
    return _quick(ctx, system_tools.clear_notes())


def _h_add_todo(match, ctx):
    if not match:
        return None
    return _quick(ctx, system_tools.add_todo(match.group(1).strip()))


def _h_list_todos(match, ctx):
    """
    "what are my to-dos" defaults to pending-only (group(1) absent/
    empty); "show me all my to-dos" / "show everything" captures
    "all"/"everything" into group(1), which flips pending_only off --
    same optional-capture-group shape as _h_news()'s topic handling
    above.
    """
    pending_only = not (match and match.lastindex and match.group(1))
    result = system_tools.list_todos(pending_only=pending_only)
    state = ctx.get("context_state")
    if isinstance(state, dict):
        try:
            from sara.core.conversation.context import get_context_manager
            from sara.tools.system.files_notes import _read_todos
            mgr = get_context_manager(state, sync_legacy_entities=False)
            todos = _read_todos()
            if pending_only:
                todos = [t for t in todos if not t.get("done")]
            ref_ids = []
            for t in todos:
                ref = mgr.remember_entity("todo_item", f"[{t.get('id')}] {t.get('text')}", source="list_todos")
                if ref:
                    ref_ids.append(ref.reference_id)
            if ref_ids:
                mgr.remember_reference_set("todo_items", ref_ids)
        except Exception:
            pass
    return _quick(ctx, result)


def _h_complete_todo(match, ctx):
    if not match:
        return None
    return _quick(ctx, system_tools.complete_todo(match.group(1).strip()))


def _h_delete_todo(match, ctx):
    if not match:
        return None
    return _quick(ctx, system_tools.delete_todo(match.group(1).strip()))

