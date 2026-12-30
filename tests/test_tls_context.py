"""TLS client contexts (backpost/tls.py) and the six Epic, PsyNet, and replay outbound HTTPS/WSS call sites.

GitHub update HTTPS calls (the seventh outbound call site) are tested in tests/test_update_tls.py.
Generates ephemeral P-256 X.509v3 certificates in memory so the suite runs without openssl or committed key files.
Verifies Python 3.12 verification flags (VERIFY_X509_STRICT and VERIFY_X509_PARTIAL_CHAIN cleared), ALPN http/1.1
preservation on HTTPS (unset on WSS), loose-root connectivity across these six call sites, and rejection of expired,
wrong-hostname, untrusted-root, partial-chain, and non-CA certificates."""
from __future__ import annotations

import base64
import hashlib
import http.server
import io
import json
import os
import socket
import ssl
import threading
import urllib.error
from pathlib import Path

import pytest

from backpost import epic, psynet, replay_fetch, replay_share, tls

# ---------------------------------------------------------------- Ephemeral P-256 X.509v3 certificate builder
_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
_G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)


def _point_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    x1, y1 = p1
    x2, y2 = p2
    if x1 == x2:
        if (y1 + y2) % _P == 0:
            return None
        lam = (3 * x1 * x1 + _A) * pow(2 * y1, -1, _P) % _P
    else:
        lam = (y2 - y1) * pow(x2 - x1, -1, _P) % _P
    x3 = (lam * lam - x1 - x2) % _P
    y3 = (lam * (x1 - x3) - y1) % _P
    return x3, y3


def _point_mul(k: int, point):
    out = None
    addend = point
    while k:
        if k & 1:
            out = _point_add(out, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return out


def _ec_keypair() -> tuple[int, bytes]:
    d = 1 + (int.from_bytes(os.urandom(32), "big") % (_N - 1))
    qx, qy = _point_mul(d, _G)
    return d, b"\x04" + qx.to_bytes(32, "big") + qy.to_bytes(32, "big")


def _tlv(tag: int, body: bytes) -> bytes:
    n = len(body)
    if n < 0x80:
        length = bytes([n])
    else:
        raw = n.to_bytes((n.bit_length() + 7) // 8, "big")
        length = bytes([0x80 | len(raw)]) + raw
    return bytes([tag]) + length + body


def _der_int(val: int) -> bytes:
    if val == 0:
        raw = b"\x00"
    else:
        raw = val.to_bytes((val.bit_length() + 7) // 8, "big")
        if raw[0] & 0x80:
            raw = b"\x00" + raw
    return _tlv(0x02, raw)


def _der_oid(dotted: str) -> bytes:
    parts = [int(p) for p in dotted.split(".")]
    out = bytearray([40 * parts[0] + parts[1]])
    for part in parts[2:]:
        if part == 0:
            out.append(0)
            continue
        chunks = []
        while part:
            chunks.append(part & 0x7F)
            part >>= 7
        chunks.reverse()
        for idx, chunk in enumerate(chunks):
            out.append(chunk | (0x80 if idx + 1 < len(chunks) else 0))
    return _tlv(0x06, bytes(out))


def _der_seq(*items: bytes) -> bytes:
    return _tlv(0x30, b"".join(items))


def _der_set(*items: bytes) -> bytes:
    return _tlv(0x31, b"".join(items))


def _der_bits(data: bytes, unused: int = 0) -> bytes:
    return _tlv(0x03, bytes([unused]) + data)


def _der_octets(data: bytes) -> bytes:
    return _tlv(0x04, data)


def _der_ecdsa_sign(priv: int, tbs: bytes) -> bytes:
    z = int.from_bytes(hashlib.sha256(tbs).digest(), "big")
    while True:
        k = 1 + (int.from_bytes(os.urandom(32), "big") % (_N - 1))
        r = _point_mul(k, _G)[0] % _N
        if r == 0:
            continue
        s = pow(k, -1, _N) * (z + r * priv) % _N
        if s != 0:
            return _der_seq(_der_int(r), _der_int(s))


def _pem(der: bytes, label: str) -> str:
    encoded = base64.encodebytes(der).decode("ascii")
    return f"-----BEGIN {label}-----\n{encoded}-----END {label}-----\n"


def _pkcs8_der(priv: int, pub: bytes) -> bytes:
    ec_priv = _der_seq(
        _der_int(1),
        _der_octets(priv.to_bytes(32, "big")),
        _tlv(0xA1, _der_bits(pub)),
    )
    alg = _der_seq(_der_oid("1.2.840.10045.2.1"), _der_oid("1.2.840.10045.3.1.7"))
    return _der_seq(_der_int(0), alg, _der_octets(ec_priv))


def _name(cn: str) -> bytes:
    return _der_seq(_der_set(_der_seq(_der_oid("2.5.4.3"), _tlv(0x0C, cn.encode("utf-8")))))


def _ext(oid: str, value: bytes, *, critical: bool) -> bytes:
    items = [_der_oid(oid)]
    if critical:
        items.append(_tlv(0x01, b"\xFF"))
    items.append(_der_octets(value))
    return _der_seq(*items)


def _build_cert(
    subject_cn: str,
    subject_pub: bytes,
    issuer_cn: str,
    issuer_priv: int,
    issuer_pub: bytes,
    *,
    serial: int,
    is_ca: bool,
    bc_critical: bool,
    not_before: bytes = b"200101000000Z",
    not_after: bytes = b"491231235959Z",
    dns_names: tuple[str, ...] = (),
    ip_addrs: tuple[bytes, ...] = (),
) -> bytes:
    sig_alg = _der_seq(_der_oid("1.2.840.10045.4.3.2"))
    spki = _der_seq(
        _der_seq(_der_oid("1.2.840.10045.2.1"), _der_oid("1.2.840.10045.3.1.7")),
        _der_bits(subject_pub),
    )
    validity = _der_seq(_tlv(0x17, not_before), _tlv(0x17, not_after))
    bc_val = _der_seq(_tlv(0x01, b"\xFF")) if is_ca else _der_seq()
    subject_ski = hashlib.sha256(subject_pub).digest()[:20]
    issuer_ski = hashlib.sha256(issuer_pub).digest()[:20]
    exts = [
        _ext("2.5.29.19", bc_val, critical=bc_critical),
        _ext("2.5.29.14", _der_octets(subject_ski), critical=False),
        _ext("2.5.29.35", _der_seq(_tlv(0x80, issuer_ski)), critical=False),
    ]
    if is_ca:
        exts.append(_ext("2.5.29.15", _der_bits(b"\x04", unused=2), critical=True))
    else:
        exts.append(_ext("2.5.29.15", _der_bits(b"\x80", unused=7), critical=True))
    san_items = [_tlv(0x82, host.encode("ascii")) for host in dns_names]
    san_items += [_tlv(0x87, ip) for ip in ip_addrs]
    if san_items:
        exts.append(_ext("2.5.29.17", _der_seq(*san_items), critical=False))
    tbs = _der_seq(
        _tlv(0xA0, _der_int(2)),
        _der_int(serial),
        sig_alg,
        _name(issuer_cn),
        validity,
        _name(subject_cn),
        spki,
        _tlv(0xA3, _der_seq(*exts)),
    )
    return _der_seq(tbs, sig_alg, _der_bits(_der_ecdsa_sign(issuer_priv, tbs)))


def _make_chain(
    tmp_path: Path,
    tag: str,
    *,
    ca_is_ca: bool,
    bc_critical: bool,
    not_after: bytes = b"491231235959Z",
    dns_names: tuple[str, ...] = ("localhost",),
    ip_addrs: tuple[bytes, ...] = (b"\x7f\x00\x00\x01",),
    alpn_protocols: list[str] | None = None,
) -> tuple[bytes, ssl.SSLContext]:
    """Create a CA + leaf cert pair and return (ca_der, server_ssl_context)."""
    ca_priv, ca_pub = _ec_keypair()
    leaf_priv, leaf_pub = _ec_keypair()
    ca_cn = f"Backpost Test CA {tag}"
    leaf_cn = dns_names[0] if dns_names else "localhost"
    ca_der = _build_cert(ca_cn, ca_pub, ca_cn, ca_priv, ca_pub, serial=1, is_ca=ca_is_ca, bc_critical=bc_critical)
    leaf_der = _build_cert(
        leaf_cn, leaf_pub, ca_cn, ca_priv, ca_pub, serial=2, is_ca=False, bc_critical=True,
        not_after=not_after, dns_names=dns_names, ip_addrs=ip_addrs,
    )
    cert_path = tmp_path / f"{tag}.crt"
    key_path = tmp_path / f"{tag}.dat"
    cert_path.write_text(_pem(leaf_der, "CERTIFICATE"), encoding="ascii")
    key_path.write_text(_pem(_pkcs8_der(leaf_priv, leaf_pub), "PRIVATE " + "KEY"), encoding="ascii")
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    if alpn_protocols is not None:
        srv_ctx.set_alpn_protocols(alpn_protocols)
    return ca_der, srv_ctx


def _make_intermediate_chain(tmp_path: Path, tag: str) -> tuple[bytes, bytes, ssl.SSLContext]:
    """Create untrusted root -> intermediate -> leaf and return (root_der, intermediate_der, server_ssl_context)."""
    root_priv, root_pub = _ec_keypair()
    inter_priv, inter_pub = _ec_keypair()
    leaf_priv, leaf_pub = _ec_keypair()
    root_cn = f"Backpost Untrusted Root {tag}"
    inter_cn = f"Backpost Intermediate CA {tag}"
    root_der = _build_cert(root_cn, root_pub, root_cn, root_priv, root_pub, serial=1, is_ca=True, bc_critical=True)
    inter_der = _build_cert(inter_cn, inter_pub, root_cn, root_priv, root_pub, serial=2, is_ca=True, bc_critical=True)
    leaf_der = _build_cert(
        "localhost", leaf_pub, inter_cn, inter_priv, inter_pub, serial=3, is_ca=False, bc_critical=True,
        dns_names=("localhost",), ip_addrs=(b"\x7f\x00\x00\x01",),
    )
    chain_path = tmp_path / f"{tag}-chain.crt"
    key_path = tmp_path / f"{tag}.dat"
    chain_path.write_text(_pem(leaf_der, "CERTIFICATE") + _pem(inter_der, "CERTIFICATE"), encoding="ascii")
    key_path.write_text(_pem(_pkcs8_der(leaf_priv, leaf_pub), "PRIVATE " + "KEY"), encoding="ascii")
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(chain_path), keyfile=str(key_path))
    return root_der, inter_der, srv_ctx


def _with_trusted_ca(factory, ca_der: bytes) -> ssl.SSLContext:
    """Return the real app context from `factory()` with an extra test CA loaded into its store."""
    ctx = factory()
    ctx.load_verify_locations(cadata=ca_der)
    return ctx


def _start_https(server_ctx: ssl.SSLContext, handler_cls):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.socket = server_ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _raw_tls_connect(server_ctx: ssl.SSLContext, client_ctx: ssl.SSLContext, server_hostname: str) -> str | None:
    """One local TCP + TLS handshake; returns the server's selected ALPN protocol."""
    srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv_sock.bind(("127.0.0.1", 0))
    srv_sock.listen(1)
    port = srv_sock.getsockname()[1]
    selected: list[str | None] = []

    def accept_one():
        try:
            conn, _ = srv_sock.accept()
            with conn:
                try:
                    with server_ctx.wrap_socket(conn, server_side=True) as tls_conn:
                        selected.append(tls_conn.selected_alpn_protocol())
                        tls_conn.sendall(b"ok")
                except OSError:  # silent: client rejected certificate during TLS handshake
                    pass
        finally:
            srv_sock.close()

    t = threading.Thread(target=accept_one, daemon=True)
    t.start()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as raw:
            with client_ctx.wrap_socket(raw, server_hostname=server_hostname) as wrapped:
                assert wrapped.recv(2) == b"ok"
    finally:
        t.join(timeout=5.0)
    return selected[0] if selected else None


class _PublicPeerSocket:
    """Wrap a loopback socket so getpeername() returns a public IPv4 address for psynet._CheckedConnection."""

    def __init__(self, real: socket.socket, peer: tuple[str, int]):
        self._real = real
        self._peer = peer

    def getpeername(self):
        return self._peer

    def __getattr__(self, name):
        return getattr(self._real, name)


# ---------------------------------------------------------------- Tests
def test_tls_contexts_match_python_312_verification_flags():
    ws_ctx = tls.context()
    https_ctx = tls.https_context()
    for ctx in (ws_ctx, https_ctx):
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is True
        assert ctx.verify_flags == ssl.VERIFY_X509_TRUSTED_FIRST
        assert (ctx.verify_flags & ssl.VERIFY_X509_STRICT) == 0
        assert (ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN) == 0
    assert https_ctx.post_handshake_auth is True
    assert ws_ctx.post_handshake_auth is False


def test_loose_root_fails_default_and_connects_with_tls_contexts(tmp_path):
    loose_ca, srv_ctx = _make_chain(
        tmp_path, "loose", ca_is_ca=True, bc_critical=False, alpn_protocols=["http/1.1", "h2"],
    )

    default_ctx = ssl.create_default_context()
    default_ctx.load_verify_locations(cadata=loose_ca)
    with pytest.raises(ssl.SSLCertVerificationError, match="Basic Constraints of CA cert not marked critical"):
        _raw_tls_connect(srv_ctx, default_ctx, "localhost")

    assert _raw_tls_connect(srv_ctx, _with_trusted_ca(tls.https_context, loose_ca), "localhost") == "http/1.1"
    assert _raw_tls_connect(srv_ctx, _with_trusted_ca(tls.context, loose_ca), "localhost") is None


def test_strict_root_connects_with_tls_contexts(tmp_path):
    strict_ca, strict_srv = _make_chain(tmp_path, "strict", ca_is_ca=True, bc_critical=True)

    default_ctx = ssl.create_default_context()
    default_ctx.load_verify_locations(cadata=strict_ca)
    _raw_tls_connect(strict_srv, default_ctx, "localhost")
    _raw_tls_connect(strict_srv, _with_trusted_ca(tls.context, strict_ca), "localhost")
    _raw_tls_connect(strict_srv, _with_trusted_ca(tls.https_context, strict_ca), "localhost")


def test_partial_chain_intermediate_only_is_refused(tmp_path):
    """Trusting only a non-self-signed intermediate without its root is refused, matching Python 3.12."""
    _root_der, inter_der, srv_ctx = _make_intermediate_chain(tmp_path, "partial")

    # Python 3.13+ default context accepts an intermediate alone because VERIFY_X509_PARTIAL_CHAIN is set.
    default_ctx = ssl.create_default_context()
    default_ctx.load_verify_locations(cadata=inter_der)
    _raw_tls_connect(srv_ctx, default_ctx, "localhost")

    for factory in (tls.context, tls.https_context):
        with pytest.raises(ssl.SSLCertVerificationError, match="unable to get (?:local )?issuer certificate"):
            _raw_tls_connect(srv_ctx, _with_trusted_ca(factory, inter_der), "localhost")


def test_expired_certificate_is_refused(tmp_path):
    loose_ca, expired_srv = _make_chain(
        tmp_path, "expired", ca_is_ca=True, bc_critical=False, not_after=b"210101000000Z",
    )
    for factory in (tls.context, tls.https_context):
        with pytest.raises(ssl.SSLCertVerificationError, match="certificate has expired"):
            _raw_tls_connect(expired_srv, _with_trusted_ca(factory, loose_ca), "localhost")


def test_wrong_hostname_is_refused(tmp_path):
    loose_ca, wrong_host_srv = _make_chain(
        tmp_path, "wrong-host", ca_is_ca=True, bc_critical=False,
        dns_names=("wrong.example.test",), ip_addrs=(),
    )
    for factory in (tls.context, tls.https_context):
        with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch"):
            _raw_tls_connect(wrong_host_srv, _with_trusted_ca(factory, loose_ca), "localhost")


def test_untrusted_root_is_refused(tmp_path):
    _loose_ca, loose_srv = _make_chain(tmp_path, "untrusted", ca_is_ca=True, bc_critical=False)
    for factory in (tls.context, tls.https_context):
        with pytest.raises(ssl.SSLCertVerificationError, match="unable to get local issuer certificate"):
            _raw_tls_connect(loose_srv, factory(), "localhost")


def test_non_ca_issuer_is_refused(tmp_path):
    non_ca, non_ca_srv = _make_chain(tmp_path, "non-ca", ca_is_ca=False, bc_critical=False)
    for factory in (tls.context, tls.https_context):
        with pytest.raises(ssl.SSLCertVerificationError, match="invalid CA certificate"):
            _raw_tls_connect(non_ca_srv, _with_trusted_ca(factory, non_ca), "localhost")


def test_all_https_call_sites_connect_with_loose_root_send_alpn_and_reject_untrusted(tmp_path, monkeypatch):
    loose_ca, srv_ctx = _make_chain(
        tmp_path, "https-loose", ca_is_ca=True, bc_critical=False, alpn_protocols=["http/1.1", "h2"],
    )
    alpn_seen: list[tuple[str, str | None]] = []

    rlapi_go = (
        '\tgameVersion  = "261031.63733.533021"\n'
        '\tfeatureSet   = "PrimeUpdate60_TEST"\n'
        f'\tbuildSecret  = "{"a" * 64}"\n'
    ).encode("utf-8")
    replay_bytes = b"\x00\x01\x02\x03REPLAYDATA"

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            alpn_seen.append((self.path, self.connection.selected_alpn_protocol()))
            if self.path == "/epic/exchange-redir":
                self.send_response(302)
                self.send_header("Location", "/epic/exchange")
                self.end_headers()
            elif self.path == "/epic/exchange":
                body = json.dumps({"code": "exch123"}).encode("utf-8")
                self._send(200, body, "application/json")
            elif self.path == "/rlapi/psynet.go":
                self._send(200, rlapi_go, "text/plain")
            elif self.path == "/replays/redir":
                self.send_response(302)
                self.send_header("Location", "/replays/match.replay")
                self.end_headers()
            elif self.path == "/replays/match.replay":
                self._send(200, replay_bytes, "application/octet-stream")
            elif self.path == "/api/":
                body = json.dumps({"quota": {"uploads_in_24h": {"max": 10, "used": 1}}}).encode("utf-8")
                self._send(200, body, "application/json")
            else:
                self._send(404, b"{}", "application/json")

        def do_POST(self):
            alpn_seen.append((self.path, self.connection.selected_alpn_protocol()))
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            if self.path == "/epic/token":
                body = json.dumps({"access_token": "tok1"}).encode("utf-8")
                self._send(200, body, "application/json")
            elif self.path == "/rpc/Auth/AuthPlayer/v2":
                body = json.dumps({"Result": {"SessionID": "s1", "PsyToken": "p1"}}).encode("utf-8")
                self._send(200, body, "application/json")
            elif self.path == "/api/v2/upload?visibility=public":
                body = json.dumps({"id": "u1"}).encode("utf-8")
                self._send(201, body, "application/json")
            else:
                self._send(404, b"{}", "application/json")

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    server, thread = _start_https(srv_ctx, Handler)
    base = f"https://127.0.0.1:{server.server_port}"
    orig_https_context = tls.https_context
    monkeypatch.setattr(psynet, "RLAPI_URL", f"{base}/rlapi/psynet.go")
    monkeypatch.setattr(psynet, "BASE_URL", f"{base}/rpc")
    monkeypatch.setattr(replay_share, "API", f"{base}/api")
    yes = {"key": "test-upload-key-123456"}
    ver = psynet.GAME_VERSION
    fs, secret = psynet.KNOWN_BUILDS[ver]

    try:
        # With the loose CA added to the real app context, every HTTPS call site connects and sends ALPN http/1.1.
        monkeypatch.setattr(tls, "https_context", lambda: _with_trusted_ca(orig_https_context, loose_ca))

        status, body = epic._post(f"{base}/epic/token", {"grant_type": "refresh_token"})
        assert status == 200 and body == {"access_token": "tok1"}

        status, body = epic._egs_http("GET", f"{base}/epic/exchange-redir", None, "bearer tok1")
        assert status == 200 and body == {"code": "exch123"}

        assert "PrimeUpdate60_TEST" in psynet._rlapi_get()

        auth = psynet.auth_player("tok1", "abc", "Player", ver, fs, secret)
        assert auth == {"SessionID": "s1", "PsyToken": "p1"}

        dest = tmp_path / "downloaded.replay"
        with dest.open("wb") as fh:
            assert replay_fetch._get(f"{base}/replays/redir", fh) == "saved"
        assert dest.read_bytes() == replay_bytes

        code, share_body, _ = replay_share._call(replay_share._request(yes, "/"))
        assert code == 200 and share_body["quota"]["uploads_in_24h"]["max"] == 10

        code, up_body, _ = replay_share._call(replay_share._request(yes, "/v2/upload?visibility=public", b"data"))
        assert code == 201 and up_body == {"id": "u1"}

        assert len(alpn_seen) == 9
        assert all(proto == "http/1.1" for _path, proto in alpn_seen), alpn_seen

        # With the unmodified real app context (Windows store only), every HTTPS call site refuses the untrusted CA.
        monkeypatch.setattr(tls, "https_context", orig_https_context)

        for call in (
            lambda: epic._post(f"{base}/epic/token", {"grant_type": "refresh_token"}),
            lambda: epic._egs_http("GET", f"{base}/epic/exchange", None, "bearer tok1"),
            lambda: psynet._rlapi_get(),
            lambda: psynet.auth_player("tok1", "abc", "Player", ver, fs, secret),
            lambda: replay_fetch._get(f"{base}/replays/match.replay", io.BytesIO()),
            lambda: replay_share._call(replay_share._request(yes, "/")),
        ):
            with pytest.raises(urllib.error.URLError) as exc_info:
                call()
            assert isinstance(exc_info.value.reason, ssl.SSLCertVerificationError)
            assert "unable to get local issuer certificate" in str(exc_info.value.reason)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def test_psynet_rpc_wss_connects_with_loose_root_leaves_alpn_unset_and_rejects_bad_certs(tmp_path, monkeypatch):
    import websockets.sync.client as ws_client
    from websockets.sync.server import serve as ws_serve

    ws_host = "ws-test.rlpp.psynet.gg"
    loose_ca, srv_ctx = _make_chain(
        tmp_path, "wss-loose", ca_is_ca=True, bc_critical=False,
        dns_names=(ws_host,), ip_addrs=(), alpn_protocols=["http/1.1"],
    )
    ws_alpn: list[str | None] = []

    def handler(ws):
        ws_alpn.append(ws.socket.selected_alpn_protocol())
        for raw in ws:
            headers, _ = psynet.parse_message(raw)
            req_id = headers.get("PsyRequestID", "")
            service = headers.get("PsyService", "")
            if service == "Matches/GetMatchHistory v1":
                ws.send(psynet.build_message({"PsyResponseID": req_id}, {"Result": {"Matches": []}}))
            elif service == "Skills/GetPlayerSkill v1":
                ws.send(psynet.build_message({"PsyResponseID": req_id}, {"Result": {"Skills": [{"Playlist": 11}]}}))

    orig_context = tls.context
    with ws_serve(handler, "127.0.0.1", 0, ssl=srv_ctx) as srv:
        port = srv.socket.getsockname()[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            orig_enable_tls = ws_client.reconnect.enable_tls
            monkeypatch.setattr(
                ws_client.reconnect,
                "open_socket",
                lambda self, deadline: socket.create_connection(("127.0.0.1", port), timeout=5.0),
            )
            monkeypatch.setattr(
                ws_client.reconnect,
                "enable_tls",
                lambda self, sock, deadline: _PublicPeerSocket(
                    orig_enable_tls(self, sock, deadline), ("52.1.2.3", 443)
                ),
            )

            # Loose trusted CA connects without sending ALPN and exchanges real PsyNet RPC frames.
            monkeypatch.setattr(tls, "context", lambda: _with_trusted_ca(orig_context, loose_ca))
            rpc = psynet.Rpc(f"wss://{ws_host}/ws", "tok", "sid", psynet.GAME_VERSION)
            try:
                assert rpc.request("Matches/GetMatchHistory v1", {"PlayerID": "Epic|abc|0"}, timeout=5.0) == {"Matches": []}
                assert rpc.request("Skills/GetPlayerSkill v1", {"PlayerID": "Epic|abc|0"}, timeout=5.0) == {"Skills": [{"Playlist": 11}]}
            finally:
                rpc.close()
            assert ws_alpn == [None]

            # Wrong hostname fails even with the trusted loose CA.
            with pytest.raises(ssl.SSLCertVerificationError, match="Hostname mismatch"):
                psynet.Rpc("wss://other.rlpp.psynet.gg/ws", "tok", "sid", psynet.GAME_VERSION)

            # Unmodified real app context refuses the untrusted CA on wss://.
            monkeypatch.setattr(tls, "context", orig_context)
            with pytest.raises(ssl.SSLCertVerificationError, match="unable to get local issuer certificate"):
                psynet.Rpc(f"wss://{ws_host}/ws", "tok", "sid", psynet.GAME_VERSION)
        finally:
            srv.shutdown()
            thread.join(timeout=5.0)
