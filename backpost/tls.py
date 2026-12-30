"""Shared TLS client contexts matching Backpost 0.2.7 (Python 3.12) for outbound HTTPS and WSS requests.

Python 3.13 added ssl.VERIFY_X509_STRICT and ssl.VERIFY_X509_PARTIAL_CHAIN to ssl.create_default_context().
VERIFY_X509_STRICT rejects trusted root CAs whose Basic Constraints extension lacks the critical mark (some
corporate and school HTTPS filters install such roots); VERIFY_X509_PARTIAL_CHAIN treats Windows intermediate
certificates as trust anchors even without a trusted root. Clearing both flags restores Python 3.12's certificate
verification (VERIFY_X509_TRUSTED_FIRST, CERT_REQUIRED, check_hostname, and the system trust store). HTTPS contexts
also preserve http.client's ALPN http/1.1 and TLS 1.3 post-handshake authentication settings."""
from __future__ import annotations

import ssl
import urllib.parse

_CLEAR_FLAGS = ssl.VERIFY_X509_STRICT | ssl.VERIFY_X509_PARTIAL_CHAIN


def origin(url: str) -> tuple[str, str, int | None]:
    """Return normalized (scheme, host, port) for redirect origin comparison."""
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port if parts.port is not None else {"https": 443, "http": 80}.get(scheme)
    return scheme, (parts.hostname or "").lower(), port


def context() -> ssl.SSLContext:
    """Return a TLS client context for WebSocket (wss://) connections with Python 3.12 verification flags."""
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~_CLEAR_FLAGS
    return ctx


def https_context() -> ssl.SSLContext:
    """Return a TLS client context for HTTPS (urllib/http.client) connections with ALPN http/1.1 preserved."""
    ctx = context()
    ctx.set_alpn_protocols(["http/1.1"])
    if ctx.post_handshake_auth is not None:
        ctx.post_handshake_auth = True
    return ctx
