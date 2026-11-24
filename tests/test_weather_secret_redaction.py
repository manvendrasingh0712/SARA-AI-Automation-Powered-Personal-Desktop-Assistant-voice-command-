"""Ensure provider failures never disclose API keys embedded in request URLs."""
from __future__ import annotations

import json

from sara.gui.app import helpers


def test_weather_request_error_does_not_return_or_log_api_key(monkeypatch, capsys):
    marker = "test-weather-secret-marker"
    monkeypatch.setattr(helpers, "WEATHER_API_KEY", marker)

    def fail_with_url(request, **_kwargs):
        request_url = getattr(request, "full_url", request)
        raise OSError(f"request failed for {request_url}")

    monkeypatch.setattr(helpers.urllib.request, "urlopen", fail_with_url)

    result = helpers._fetch_weather_from_api()
    output = capsys.readouterr().out

    assert result["ok"] is False
    assert marker not in result["error"]
    assert marker not in output
    assert "OSError" in output


def test_aqi_failure_does_not_log_api_key_and_keeps_weather_result(monkeypatch, capsys):
    marker = "test-weather-secret-marker"
    monkeypatch.setattr(helpers, "WEATHER_API_KEY", marker)
    calls = 0

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return json.dumps(self.payload).encode("utf-8")

    def fake_urlopen(request, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Response(
                {
                    "name": "Test City",
                    "main": {"temp": 20, "temp_max": 22, "temp_min": 18, "humidity": 40},
                    "weather": [{"main": "Clear", "description": "clear sky"}],
                    "coord": {"lat": 1.0, "lon": 2.0},
                }
            )
        request_url = getattr(request, "full_url", request)
        raise OSError(f"request failed for {request_url}")

    monkeypatch.setattr(helpers.urllib.request, "urlopen", fake_urlopen)

    result = helpers._fetch_weather_from_api()
    output = capsys.readouterr().out

    assert result["ok"] is True
    assert result["aqi_label"] is None
    assert marker not in output
    assert "OSError" in output
