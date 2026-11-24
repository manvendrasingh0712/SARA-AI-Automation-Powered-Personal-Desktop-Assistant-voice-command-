"""Regression tests for URL boundary checks and secret-safe diagnostics."""
from __future__ import annotations

import socket
from urllib.parse import urlsplit

import pytest

from sara.tools import web


def _addrinfo(address: str):
    ip = address.split("%", 1)[0]
    version = 6 if ":" in ip else 4
    family = socket.AF_INET6 if version == 6 else socket.AF_INET
    sockaddr = (ip, 443, 0, 0) if version == 6 else (ip, 443)
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)]


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "169.254.10.20",
        "::1",
        "fe80::1",
        "::ffff:127.0.0.1",
    ],
)
def test_web_fetch_rejects_non_public_ipv4_and_ipv6(monkeypatch, address):
    monkeypatch.setattr(web.socket, "getaddrinfo", lambda *_a, **_k: _addrinfo(address))

    reason, pinned = web._validate_url_and_pin("https://safe.example/article")

    assert reason == "address is not a public internet address"
    assert pinned is None


def test_web_fetch_rejects_mixed_public_and_private_dns_answers(monkeypatch):
    public = _addrinfo("93.184.216.34")[0]
    private = _addrinfo("10.0.0.4")[0]
    monkeypatch.setattr(web.socket, "getaddrinfo", lambda *_a, **_k: [public, private])

    reason, pinned = web._validate_url_and_pin("https://mixed.example/")

    assert reason == "address is not a public internet address"
    assert pinned is None


def test_embedded_url_credentials_are_rejected_before_dns_resolution(monkeypatch):
    monkeypatch.setattr(
        web.socket,
        "getaddrinfo",
        lambda *_a, **_k: pytest.fail("credential URL must be rejected before DNS"),
    )

    reason, pinned = web._validate_url_and_pin("https://user:secret@example.com/")

    assert reason == "credentials in URLs are not allowed"
    assert pinned is None


@pytest.mark.parametrize(
    "url",
    [
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "data:text/plain,hello",
        "ftp://example.com/file",
        "https://user:password@example.com/private",
        "http://user@example.com/",
        "https://example.com/path\r\nheader: injected",
    ],
)
def test_url_normalization_does_not_turn_unsafe_schemes_or_credentials_into_web_urls(url):
    normalized = web._normalize_url(url)

    assert web._url_syntax_reason(normalized) is not None


def test_browser_opener_rejects_unsafe_schemes_without_launching(monkeypatch):
    opened = []
    monkeypatch.setattr(web.webbrowser, "open", lambda url: opened.append(url) or True)

    result = web.open_url("javascript:alert(1)")

    assert "couldn't open" in result.lower()
    assert opened == []


def test_browser_opener_keeps_legitimate_local_http_service_access(monkeypatch):
    opened = []
    monkeypatch.setattr(web.webbrowser, "open", lambda url: opened.append(url) or True)

    result = web.open_url("http://127.0.0.1:11434/api/tags")

    assert result.startswith("Opening http://127.0.0.1:11434/")
    assert opened == ["http://127.0.0.1:11434/api/tags"]


def test_redirect_to_private_address_is_rejected_before_second_request(monkeypatch):
    first_url = "https://public.example/start"
    requested = []

    class Response:
        status_code = 302
        headers = {"Location": "http://127.0.0.1/private"}

        def close(self):
            pass

    class Session:
        def get(self, url, **_kwargs):
            requested.append(url)
            return Response()

        def close(self):
            pass

    monkeypatch.setattr(web, "_build_session", lambda **_kwargs: Session())

    def validate(url):
        if url == first_url:
            return None, "93.184.216.34"
        return "address is not a public internet address", None

    monkeypatch.setattr(web, "_validate_url_and_pin", validate)

    response, session, blocked = web._pinned_get(first_url, "93.184.216.34")

    assert response is None and session is None
    assert blocked[1] == "address is not a public internet address"
    assert len(requested) == 1


def test_page_download_stops_at_the_configured_byte_cap(monkeypatch):
    chunks = [
        b"<html><body><p>",
        b"This paragraph contains enough useful information to extract.",
        b"This later response content must not be consumed.",
    ]
    consumed = []

    class Response:
        encoding = "utf-8"

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            for chunk in chunks:
                consumed.append(chunk)
                yield chunk

        def close(self):
            pass

    monkeypatch.setattr(web, "_MAX_PAGE_DOWNLOAD_BYTES", 20)
    monkeypatch.setattr(web, "_validate_url_and_pin", lambda _url: (None, "93.184.216.34"))
    monkeypatch.setattr(web, "_pinned_get", lambda *_args: (Response(), None, None))
    monkeypatch.setattr("sara.core.security.untrusted.note_untrusted", lambda *_args: None)

    result = web.read_webpage("https://public.example/article")

    assert not result.startswith("Error:")
    assert len(consumed) == 2


def test_url_diagnostics_redact_credentials_query_and_fragment():
    display = web._safe_url_for_display(
        "https://user:pass@example.com/path?access_token=private&x=1#section"
    )

    parsed = urlsplit(display)
    assert parsed.netloc == "example.com"
    assert parsed.query == "[redacted]"
    assert parsed.fragment == ""
    assert "private" not in display and "user" not in display and "pass" not in display
