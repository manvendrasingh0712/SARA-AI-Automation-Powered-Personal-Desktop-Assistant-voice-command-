"""Focused regressions for startup and shutdown ownership boundaries."""
from __future__ import annotations

import queue
import threading
from types import SimpleNamespace

import pytest

from sara.gui.app.bootstrap import _start_thread_if_open
from sara.gui.app.core import ApiCoreMixin
from sara.orchestrator import core_wiring


def test_boot_does_not_start_logic_after_shutdown_was_requested():
    shutdown = threading.Event()
    shutdown.set()
    started = threading.Event()
    worker = threading.Thread(target=started.set)

    assert _start_thread_if_open(worker, shutdown, threading.Lock()) is False
    assert not worker.is_alive()
    assert not started.is_set()


def test_boot_starts_logic_when_shutdown_has_not_been_requested():
    shutdown = threading.Event()
    started = threading.Event()
    worker = threading.Thread(target=started.set)

    assert _start_thread_if_open(worker, shutdown, threading.Lock()) is True
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert started.is_set()


def test_command_shutdown_drains_queue_and_rejects_later_submissions(monkeypatch):
    import sara.core.security.guard as guard
    import sara.gui.app.core as core

    host = ApiCoreMixin.__new__(ApiCoreMixin)
    host._cmd_thread_lock = threading.Lock()
    host._command_closing = False
    host._command_shutdown_sent = False
    host._cmd_queue = queue.Queue(maxsize=3)
    host._cmd_queue.put_nowait("pending command")
    host._cmd_thread = None
    host.confirm_state = {"pending": "approval-1"}
    stopped_audio = []
    host.tts = SimpleNamespace(stop=lambda: stopped_audio.append(True))
    cancelled = []
    monkeypatch.setattr(
        core,
        "TURN_STATE",
        SimpleNamespace(
            cancel=lambda: cancelled.append(True),
            begin=lambda: cancelled.append("unexpected begin"),
        ),
    )
    monkeypatch.setattr(core, "VOICE_SESSION_CANCEL", threading.Event())
    monkeypatch.setattr(guard, "cancel_pending", lambda item: cancelled.append(item))

    assert host._shutdown_command_worker(timeout=0) is True
    assert host._shutdown_command_worker(timeout=0) is True
    assert host._command_closing is True
    assert host._cmd_queue.qsize() == 1
    assert host._cmd_queue.get_nowait() is None
    host._cmd_queue.task_done()
    assert host.send_text_command("too late") == {"ok": False, "reason": "closed"}
    assert host._cmd_queue.empty()
    host._run_text_command("already dequeued")
    assert host.confirm_state == {}
    assert "approval-1" in cancelled
    assert "unexpected begin" not in cancelled
    assert stopped_audio


def test_partial_audio_database_initialization_closes_successful_peers(monkeypatch):
    import sara.audio.aec as aec_module

    events = []

    class FakeAEC:
        def close(self):
            events.append("aec")

    class FakeTTS:
        def __init__(self, **_kwargs):
            pass

        def shutdown(self):
            events.append("tts")

    class FakeDB:
        def close(self):
            events.append("db")

    def fail_stt(**_kwargs):
        raise RuntimeError("STT setup failed")

    monkeypatch.setattr(core_wiring, "run_startup_diagnostics", lambda _update: None)
    monkeypatch.setattr(core_wiring.Config, "AEC_ENABLED", True)
    monkeypatch.setattr(aec_module, "AECProcessor", FakeAEC)
    monkeypatch.setattr(core_wiring, "TextToSpeech", FakeTTS)
    monkeypatch.setattr(core_wiring, "SpeechToText", fail_stt)
    monkeypatch.setattr(core_wiring, "PreferencesDB", FakeDB)

    with pytest.raises(RuntimeError, match="STT setup failed"):
        core_wiring.build_core_objects(lambda *_args: None)

    assert events == ["tts", "db", "aec"]
