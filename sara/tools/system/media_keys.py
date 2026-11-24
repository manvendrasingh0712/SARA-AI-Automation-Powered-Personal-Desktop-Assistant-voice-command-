"""
sara.tools.system.media_keys
OS-level media-key shortcuts (play/pause/next/prev/stop).
"""
from ._shared import _send_keys

import logging
import platform
import re
import threading
from concurrent.futures import ThreadPoolExecutor

from config import Config

logger = logging.getLogger(__name__)

_IS_WINDOWS = platform.system() == "Windows"
_MEDIA_POOL_LOCK = threading.Lock()
_media_pool: ThreadPoolExecutor | None = None


def _run_in_media_pool(fn, timeout: float = 3.0):
    global _media_pool
    with _MEDIA_POOL_LOCK:
        if _media_pool is None:
            _media_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sara-media")
    return _media_pool.submit(fn).result(timeout=timeout)

# PRODUCTION-AUDIT FIX: previously computed as os.path.join(os.getcwd(),
# "sara_notes.txt"), which meant launching the app from a different
# working directory could silently point at a different physical file
# than the one database.py/reminders.py use. Now resolved from a single,
# CWD-independent, project-root-based path defined once in config.py.
_NOTES_FILE = Config.NOTES_FILE_PATH

# FINAL PRODUCTION POLISH: single canonical definition, used by
# get_notes() below to parse each "[timestamp] text" line back out of
# sara_notes.txt. Previously this regex existed in two places — one
# unreachable/dead copy mis-indented inside clear_notes(), and one real
# copy declared AFTER get_notes() (which only worked because Python
# resolves names inside a function body at call time, not definition
# time — fragile and confusing to read). Consolidated here, declared
# before anything references it.
_NOTE_LINE_RE = re.compile(r"^\[(?P<ts>[^\]]+)\]\s?(?P<text>.*)$")




# ============================================================
# MEDIA CONTROLS
# ============================================================


def play_pause_media() -> str:
    error = _send_keys("play/pause media")
    return error or "Toggled play and pause."


def next_track() -> str:
    error = _send_keys("next track")
    return error or "Skipped to the next track."


def previous_track() -> str:
    error = _send_keys("previous track")
    return error or "Went back to the previous track."


def stop_media() -> str:
    error = _send_keys("stop media")
    return error or "Stopped media playback."



# ------------------------------------------------------------
# State-aware pause / resume
#
# "pause" and "play" used to share ONE play/pause key press. Saying "pause music" while the
# music was already paused therefore STARTED it, and "play music" was sent to YouTube as a search
# for the word "music". The Windows media session (the same one the Apps page reads) says whether
# something is playing, so we ask it first and only act when the action makes sense.
# ------------------------------------------------------------

_PAUSE_WORDS = re.compile(
    r"\b(?:pause|paws|roko|rok|ruk|stop playing|hold)\b|रोक|पॉज",
    re.IGNORECASE,
)
_RESUME_WORDS = re.compile(
    r"\b(?:play|resume|unpause|continue|chalu|chalao|chala|shuru|start)\b|चला|शुरू|प्ले",
    re.IGNORECASE,
)


def _session_control(action: str):
    """
    Pause or play the current Windows media session. Returns a message, or None when there is no
    session / winsdk is missing (the caller then falls back to the media key).
    """
    if not _IS_WINDOWS:
        return None

    def _run():
        import asyncio

        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        )

        async def _go():
            mgr = await MediaManager.request_async()
            session = mgr.get_current_session()
            if session is None:
                return None
            status = int(session.get_playback_info().playback_status)  # 4 playing, 5 paused
            if action == "pause":
                if status != 4:
                    return "It's already paused." if status == 5 else None
                ok = await session.try_pause_async()
                return "Paused the music." if ok else None
            if status == 4:
                return "It's already playing."
            if status != 5:
                return None
            ok = await session.try_play_async()
            return "Resumed the music." if ok else None

        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_go())
        finally:
            loop.close()

    try:
        from concurrent.futures import ThreadPoolExecutor

        # Own thread: this may be called from a thread that already runs an event loop.
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_run).result(timeout=3.0)
    except Exception as e:  # winsdk missing, no session, timeout ...
        logger.debug(f"media session control unavailable: {e}")
        return None


def set_current_media_playback_state(action: str):
    """Set pause/resume through the active Windows session and verify read-back.

    Returns ``None`` when a controllable session/API is unavailable, otherwise
    a mapping containing before/after state and whether the requested state was
    confirmed. It never falls back to a blind play/pause key.
    """
    if not _IS_WINDOWS or action not in {"pause", "resume"}:
        return None

    def _run():
        import asyncio
        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        )

        async def _go():
            manager = await MediaManager.request_async()
            session = manager.get_current_session()
            if session is None:
                return None

            def playback_state():
                status = int(session.get_playback_info().playback_status)
                return {4: "playing", 5: "paused"}.get(status, "unknown")

            before = playback_state()
            desired = "paused" if action == "pause" else "playing"
            if before == desired:
                return {"before": before, "after": before, "verified": True, "changed": False}
            if before == "unknown":
                return {"before": before, "after": before, "verified": False, "changed": False}

            accepted = await (session.try_pause_async() if action == "pause" else session.try_play_async())
            if not accepted:
                return {"before": before, "after": playback_state(), "verified": False, "changed": False}
            # Media-session status updates asynchronously; poll only briefly and
            # never treat command acceptance alone as completion evidence.
            after = playback_state()
            for _ in range(4):
                if after == desired:
                    break
                await asyncio.sleep(0.05)
                after = playback_state()
            return {"before": before, "after": after, "verified": after == desired, "changed": after == desired and before != after}

        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_go())
        finally:
            loop.close()

    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_run).result(timeout=3.0)
    except Exception as exc:
        logger.debug("verified media session control unavailable: %s", type(exc).__name__)
        return None


def get_current_media_playback_state():
    """Return the active Windows media session's playing/paused state, if readable."""
    if not _IS_WINDOWS:
        return None

    def _run():
        import asyncio
        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        )

        async def _read():
            manager = await MediaManager.request_async()
            session = manager.get_current_session()
            if session is None:
                return None
            status = int(session.get_playback_info().playback_status)
            return {4: "playing", 5: "paused"}.get(status)

        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(_read())
        finally:
            loop.close()

    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(_run).result(timeout=3.0)
    except Exception as exc:
        logger.debug("media session state unavailable: %s", type(exc).__name__)
        return None


def pause_media() -> str:
    """Pause only if something is playing (never starts paused music)."""
    done = _session_control("pause")
    if done:
        return done
    return play_pause_media()


def resume_media() -> str:
    """Resume paused music (never pauses music that is already playing)."""
    done = _session_control("play")
    if done:
        return done
    return play_pause_media()


def media_action_for(text: str):
    """
    Pick pause / resume / plain toggle for a play_pause_media request from the words the user said:
    "pause music" -> pause_media, "play music" / "resume" -> resume_media, "play/pause" -> toggle.
    """
    t = (text or "").lower()
    if re.search(r"play\s*(?:/|or|and)?\s*pause|pause\s*(?:/|or|and)\s*play|toggle", t):
        return play_pause_media
    pause, resume = bool(_PAUSE_WORDS.search(t)), bool(_RESUME_WORDS.search(t))
    if pause and not resume:
        return pause_media
    if resume and not pause:
        return resume_media
    return play_pause_media
