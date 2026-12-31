"""Regression tests for the shared operations transport."""

import ssl
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, Request

import pytest

from oncall_ops import http_probe, native_health, probe


@pytest.mark.parametrize("url", ["file:///tmp/test", "http://user@localhost/", "http://@localhost/",
                                 "http://localhost/#invalid", "https://example.invalid"])
def test_local_mode_rejects_unsafe_destinations_before_open(monkeypatch, url):
    def unexpected(*args, **kwargs):
        pytest.fail("Invalid checks must not attempt a connection")

    monkeypatch.setattr(http_probe.OpenerDirector, "open", unexpected)
    with pytest.raises(ValueError):
        native_health.open_http(Request(url))


@pytest.mark.parametrize("host", ["127.0.0.1", "LOCALHOST", "[::1]"])
def test_local_plain_http_avoids_tls_and_proxy_discovery(monkeypatch, host):
    def unexpected(*args, **kwargs):
        pytest.fail("Plain local HTTP must not initialize TLS or use proxy discovery")

    def capture(self, request, *, timeout):
        assert timeout == 0.05
        assert not any(hasattr(handler, "http_error_302") for handler in self.handlers)
        return request.full_url

    monkeypatch.setattr(http_probe, "HTTPSHandler", unexpected)
    monkeypatch.setattr(http_probe, "ProxyHandler", unexpected)
    monkeypatch.setattr(http_probe.OpenerDirector, "open", capture)
    request = Request(f"http://{host}:9090/ready")
    assert native_health.open_http(request, timeout=0.05) == request.full_url
    assert http_probe.open_check(request, timeout=0.05, local_only=False) == request.full_url


def test_remote_https_keeps_certificate_verification_and_proxy_support(monkeypatch):
    used_proxy = []
    proxy = http_probe.ProxyHandler

    def isolated_proxy():
        used_proxy.append(True)
        return proxy({})

    def capture(self, request, *, timeout):
        assert timeout == 1.5
        handler, = (h for h in self.handlers if isinstance(h, HTTPSHandler))
        context = handler._context or ssl.create_default_context()
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is True
        return request.full_url

    monkeypatch.setattr(http_probe, "ProxyHandler", isolated_proxy)
    monkeypatch.setattr(http_probe.OpenerDirector, "open", capture)
    request = Request("https://example.invalid/ready")
    assert http_probe.open_check(request, timeout=1.5, local_only=False) == request.full_url
    assert used_proxy == [True]


def test_probe_closes_and_sanitizes_redirect_error(monkeypatch):
    from io import BytesIO

    stream = BytesIO(b"private-response")

    def reject(request, **options):
        assert request.get_header("X-api-key") == "fixture-key"
        raise HTTPError(request.full_url, 307, "private-error", {}, stream)

    monkeypatch.setattr(probe, "open_check", reject)
    result = probe._check(
        {"url": "http://127.0.0.1/ready", "api_key_env": "PROBE_TEST_KEY"},
        0.5,
        {"PROBE_TEST_KEY": "fixture-key"},
    )
    assert stream.closed
    assert result["error"] == "http_307" and not result["ok"]
    assert "private" not in repr(result) and "fixture-key" not in repr(result)
