"""User content and secrets must not be copied to diagnostic logs."""
from __future__ import annotations

import logging
import threading
from types import SimpleNamespace

from sara.audio.tts import synth
from sara.gui.app.helpers import _PrefWriter
from sara.tools import web


def test_preference_write_failure_does_not_log_preference_value(capsys):
    marker = "private-preference-value-marker"

    def fail_save(_key, value):
        raise RuntimeError(f"storage rejected {value}")

    writer = _PrefWriter(fail_save)
    writer.enqueue("setting:private", marker)
    writer.stop(timeout=1)

    output = capsys.readouterr().out
    assert marker not in output
    assert "RuntimeError" in output


def test_tts_diagnostic_does_not_log_spoken_text(monkeypatch, capsys):
    marker = "private-spoken-text-marker-that-exceeds-cache-limit"
    monkeypatch.setattr(synth.Config, "DEBUG_MODE", True)
    monkeypatch.setattr(synth, "_phrase_cache_get", lambda _key: None)
    model = SimpleNamespace(
        create=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError(marker))
    )

    result = synth._synth_kokoro(
        marker,
        model,
        synth._VoiceParams("voice", "en-us", 1.0),
        threading.Lock(),
    )

    assert result is None
    assert marker not in capsys.readouterr().out


def test_web_search_failure_does_not_log_user_query(monkeypatch, caplog):
    marker = "private-search-query-marker"

    class FailedSearch:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def text(self, query, **_kwargs):
            raise RuntimeError(f"provider failed for {query}")

    monkeypatch.setattr(web, "_DDGS_AVAILABLE", True)
    monkeypatch.setattr(web, "DDGS", FailedSearch)
    monkeypatch.setattr(web, "_retry", lambda fn, **_kwargs: fn())

    with caplog.at_level(logging.DEBUG, logger=web.__name__):
        result = web.search_web(marker)

    assert result == web._SEARCH_FALLBACK_MSG
    assert marker not in caplog.text
    assert "RuntimeError" in caplog.text
