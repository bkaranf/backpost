"""Tests for PsyNet WebSocket address policy and HTTP, gzip, and WebSocket response size limits."""
from __future__ import annotations

import gzip
import http.server
import io
import json
import socket
import threading

import pytest

from backpost import psynet
from helpers_replica_switch import NORMAL_PLAY, set_switch
from helpers_ws_urls import PUBLIC_WSS_URLS, REFUSED_WS_URLS

# Realistic PsyNet Auth/AuthPlayer/v2 answer shape (synthetic tokens and names).
REAL_AUTH_RESULT = {
    "SessionID": "session-example-01",
    "PsyToken": "psy-token-example-01",
    "PerConURL": "wss://ws.rlpp.psynet.gg/ws",
    "PerConURLv2": "wss://ws-us-east-1.rlpp.psynet.gg/ws",
    "VerifiedPlayerName": "TestPlayer",
    "IsLastChanceAuth": False,
}

REAL_MATCH_RESULT = {
    "Matches": [
        {
            "ReplayUrl": "https://replays.rlpp.psynet.gg/example/M1.replay",
            "Match": {
                "MatchGUID": "A1B2C3D4FA4E00000102030405060708",
                "RecordStartTimestamp": 1797400000,
                "Playlist": 11,
                "SecondsPlayed": 300,
                "WinningTeam": 0,
                "bNoContest": False,
                "bForfeit": False,
                "Players": [
                    {
                        "PlayerID": "Epic|0123456789abcdef0123456789abcdef|0",
                        "LastTeam": 0,
                        "bAbandoned": False,
                        "Skills": {
                            "Mu": 55.0,
                            "PrevMu": 54.5,
                            "Sigma": 2.5,
                            "PrevSigma": 2.5,
                            "Tier": 15,
                            "PrevTier": 15,
                            "Division": 2,
                            "PrevDivision": 2,
                            "bValid": True,
                        },
                    }
                ],
            },
        }
    ]
}

REAL_SKILLS_RESULT = {
    "Skills": [
        {
            "Playlist": 11,
            "Mu": 55.0,
            "Tier": 15,
            "Division": 2,
            "MatchesPlayed": 18,
            "PlacementMatches": 10,
            "PlacementMatchesPlayed": 10,
        }
    ]
}


def _block_sockets(monkeypatch):
    def no_network(*_a, **_k):
        raise AssertionError("test must not open an external network socket")

    monkeypatch.setattr(socket.socket, "connect", no_network)


# ---------------------------------------------------------------- WebSocket URL policy
@pytest.mark.parametrize("url", PUBLIC_WSS_URLS)
def test_check_ws_url_accepts_public_wss_addresses(url):
    assert psynet.check_ws_url(url) == url


@pytest.mark.parametrize("url", REFUSED_WS_URLS)
def test_check_ws_url_refuses_non_wss_or_non_public_addresses(url):
    with pytest.raises(psynet.PsyNetError):
        psynet.check_ws_url(url)


def test_rpc_refuses_bad_url_before_connecting(monkeypatch):
    _block_sockets(monkeypatch)
    import websockets.sync.client as ws_client

    opened = []
    monkeypatch.setattr(ws_client, "connect", lambda *a, **k: opened.append((a, k)))

    for bad in ("ws://ws.rlpp.psynet.gg/ws", "wss://127.0.0.1:49124/ws", "wss://localhost/ws", "wss://169.254.169.254/"):
        with pytest.raises(psynet.PsyNetError):
            psynet.Rpc(bad, "tok", "sid", psynet.GAME_VERSION)
    assert opened == []


@pytest.mark.parametrize("switch, replica", NORMAL_PLAY)
def test_match_history_never_reads_the_fake_file_in_normal_play(monkeypatch, tmp_path, switch, replica):
    """The normal sign-in runs and PsyNet's own matches and skills come back, never the file's."""
    _block_sockets(monkeypatch)
    fake = tmp_path / "history.json"
    fake.write_text(json.dumps({"entries": [{"guid": "FROMFILE"}], "skills": [{"playlist": 11, "mmr": 1}]}),
                    encoding="utf-8")
    set_switch(monkeypatch, fake, switch, replica)
    monkeypatch.setattr(psynet, "version", lambda *a, **k: (psynet.GAME_VERSION, psynet.KNOWN_BUILDS[psynet.GAME_VERSION][0]))
    sign_ins = []

    class FakeRpc:
        def __init__(self, *_a, **_k):
            pass

        def request(self, service, _data, timeout=0):
            return REAL_MATCH_RESULT if service.startswith("Matches/") else REAL_SKILLS_RESULT

        def close(self):
            pass

    monkeypatch.setattr(psynet, "auth_player", lambda *a, **k: sign_ins.append(1) or dict(REAL_AUTH_RESULT))
    monkeypatch.setattr(psynet, "Rpc", FakeRpc)
    skills = []
    got = psynet.match_history("0123456789abcdef0123456789abcdef", "tok", "TestPlayer", skills=skills)
    assert sign_ins == [1]
    assert [m["guid"] for m in got] == ["A1B2C3D4FA4E00000102030405060708"], got
    assert [s["mmr"] for s in skills] == [1200], skills  # Mu 55.0 * 20 + 100


def test_match_history_checks_perconurlv2_fallback_and_cache(monkeypatch):
    _block_sockets(monkeypatch)
    monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)
    monkeypatch.setattr(psynet, "version", lambda *a, **k: (psynet.GAME_VERSION, psynet.KNOWN_BUILDS[psynet.GAME_VERSION][0]))

    auth_answer = [dict(REAL_AUTH_RESULT)]
    ws_urls = []

    class FakeRpc:
        def __init__(self, url, *_a, **_k):
            ws_urls.append(url)

        def request(self, service, _data, timeout=0):
            return REAL_MATCH_RESULT if service.startswith("Matches/") else REAL_SKILLS_RESULT

        def close(self):
            pass

    monkeypatch.setattr(psynet, "auth_player", lambda *a, **k: dict(auth_answer[0]))
    monkeypatch.setattr(psynet, "Rpc", FakeRpc)

    # Real PerConURLv2 succeeds.
    cache = {}
    skills = []
    got = psynet.match_history("0123456789abcdef0123456789abcdef", "tok", "TestPlayer", skills=skills, auth_cache=cache)
    assert [m["guid"] for m in got] == ["A1B2C3D4FA4E00000102030405060708"]
    assert skills and skills[0]["mmr"] == 1200
    assert ws_urls == ["wss://ws-us-east-1.rlpp.psynet.gg/ws"]
    assert cache.get("PerConURLv2") == "wss://ws-us-east-1.rlpp.psynet.gg/ws"

    # Fallback to PerConURL when PerConURLv2 is empty or absent.
    ws_urls.clear()
    auth_answer[0] = {k: v for k, v in REAL_AUTH_RESULT.items() if k != "PerConURLv2"}
    psynet.match_history("0123456789abcdef0123456789abcdef", "tok", "TestPlayer")
    assert ws_urls == ["wss://ws.rlpp.psynet.gg/ws"]

    # Refused fallback PerConURL raises before Rpc and is never cached.
    ws_urls.clear()
    bad_cache = {}
    auth_answer[0] = {**REAL_AUTH_RESULT, "PerConURLv2": "", "PerConURL": "wss://127.0.0.1/ws"}
    with pytest.raises(psynet.PsyNetError):
        psynet.match_history("0123456789abcdef0123456789abcdef", "tok", "TestPlayer", auth_cache=bad_cache)
    assert ws_urls == [] and bad_cache == {}

    # Refused PerConURLv2 fails closed (never falls back to PerConURL) and is never cached.
    auth_answer[0] = {**REAL_AUTH_RESULT, "PerConURLv2": "ws://127.0.0.1/ws", "PerConURL": "wss://ws.rlpp.psynet.gg/ws"}
    with pytest.raises(psynet.PsyNetError):
        psynet.match_history("0123456789abcdef0123456789abcdef", "tok", "TestPlayer", auth_cache=bad_cache)
    assert ws_urls == [] and bad_cache == {}

    # Non-string PerConURLv2 fails closed instead of falling back.
    auth_answer[0] = {**REAL_AUTH_RESULT, "PerConURLv2": 0, "PerConURL": "wss://ws.rlpp.psynet.gg/ws"}
    with pytest.raises(psynet.PsyNetError):
        psynet.match_history("0123456789abcdef0123456789abcdef", "tok", "TestPlayer", auth_cache=bad_cache)
    assert ws_urls == [] and bad_cache == {}

    # Poisoned cached URL is rejected before Rpc runs, then refreshed once with a valid sign-in.
    auth_answer[0] = dict(REAL_AUTH_RESULT)
    poisoned = {
        "_account": "0123456789abcdef0123456789abcdef",
        "_version": psynet.GAME_VERSION,
        "PsyToken": "old",
        "SessionID": "old",
        "PerConURLv2": "wss://127.0.0.1/ws",
    }
    psynet.match_history("0123456789abcdef0123456789abcdef", "tok", "TestPlayer", auth_cache=poisoned)
    assert ws_urls == ["wss://ws-us-east-1.rlpp.psynet.gg/ws"]
    assert poisoned["PerConURLv2"] == "wss://ws-us-east-1.rlpp.psynet.gg/ws"


def test_checked_ws_connection_refuses_non_public_peer_and_non_wss_redirect():
    from websockets.client import ClientProtocol
    from websockets.uri import parse_uri

    conn_cls = psynet._checked_ws_connection()
    public_proto = ClientProtocol(parse_uri("wss://ws-us-east-1.rlpp.psynet.gg/ws"))
    insecure_proto = ClientProtocol(parse_uri("ws://ws-us-east-1.rlpp.psynet.gg/ws"))
    local_proto = ClientProtocol(parse_uri("wss://localhost/ws"))

    # Real loopback TCP socket pair: peer is 127.0.0.1 -> refused before handshake.
    a, b = socket.socketpair()
    try:
        with pytest.raises(psynet.PsyNetError, match="non-public peer"):
            conn_cls(a, public_proto)
    finally:
        a.close()
        b.close()

    class FakeSock:
        def __init__(self, peer):
            self._peer = peer

        def getpeername(self):
            if isinstance(self._peer, Exception):
                raise self._peer
            return self._peer

    for bad_peer in (("169.254.169.254", 443), ("10.0.0.5", 443), ("::1", 443, 0, 0),
                     ("::ffff:127.0.0.1", 443, 0, 0), ("fe80::1%eth0", 443, 0, 0), OSError("closed")):
        with pytest.raises(psynet.PsyNetError):
            conn_cls(FakeSock(bad_peer), public_proto)

    with pytest.raises(psynet.PsyNetError, match="non-wss"):
        conn_cls(FakeSock(("52.1.2.3", 443)), insecure_proto)

    with pytest.raises(psynet.PsyNetError, match="non-public host"):
        conn_cls(FakeSock(("52.1.2.3", 443)), local_proto)

    # Positive path: wss:// public host and public peer IP pass validation into ClientConnection.__init__.
    import websockets.sync.client as ws_client

    entered = []
    orig_init = ws_client.ClientConnection.__init__
    try:
        ws_client.ClientConnection.__init__ = lambda self, s, p, **kw: entered.append((s.getpeername(), p.uri.host))
        conn_cls(FakeSock(("52.1.2.3", 443)), public_proto)
    finally:
        ws_client.ClientConnection.__init__ = orig_init
    assert entered == [(("52.1.2.3", 443), "ws-us-east-1.rlpp.psynet.gg")]


def test_rpc_connect_uses_real_websockets_protocol_uri_end_to_end(monkeypatch):
    """Real websockets.sync.client.connect + ClientProtocol + _CheckedConnection over loopback."""
    import websockets.sync.client as ws_client
    from websockets.sync.server import serve as real_ws_serve

    class _PublicPeerSocket:
        def __init__(self, raw_sock, peer):
            self._sock = raw_sock
            self._peer = peer

        def getpeername(self):
            return self._peer

        def __getattr__(self, name):
            return getattr(self._sock, name)

    def handler(ws):
        for raw in ws:
            headers, _body = psynet.parse_message(raw)
            req_id = headers["PsyRequestID"]
            service = headers["PsyService"]
            payload = REAL_MATCH_RESULT if service.startswith("Matches/") else REAL_SKILLS_RESULT
            ws.send(psynet.build_message({"PsyResponseID": req_id}, {"Result": payload}))

    with real_ws_serve(handler, "127.0.0.1", 0) as srv:
        port = srv.socket.getsockname()[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            # Unpatched websockets.sync.client.connect builds a real ClientProtocol and calls _CheckedConnection.
            with pytest.raises(psynet.PsyNetError, match="non-wss"):
                ws_client.connect(
                    f"ws://127.0.0.1:{port}",
                    open_timeout=5.0,
                    proxy=None,
                    create_connection=psynet._checked_ws_connection(),
                )

            # Full psynet.Rpc handshake and requests through real websockets connect/ClientProtocol/_CheckedConnection.
            monkeypatch.setattr(
                ws_client.reconnect,
                "open_socket",
                lambda self, deadline: _PublicPeerSocket(
                    socket.create_connection(("127.0.0.1", port), timeout=5.0),
                    ("52.1.2.3", 443),
                ),
            )
            monkeypatch.setattr(ws_client.reconnect, "enable_tls", lambda self, sock, deadline: sock)

            rpc = psynet.Rpc("wss://ws-us-east-1.rlpp.psynet.gg/ws", "tok", "sid", psynet.GAME_VERSION)
            try:
                assert isinstance(rpc.ws, ws_client.ClientConnection)
                assert rpc.ws.protocol.uri.host == "ws-us-east-1.rlpp.psynet.gg"
                got_matches = rpc.request("Matches/GetMatchHistory v1", {"PlayerID": "Epic|abc|0"}, timeout=5.0)
                got_skills = rpc.request("Skills/GetPlayerSkill v1", {"PlayerID": "Epic|abc|0"}, timeout=5.0)
                assert got_matches == REAL_MATCH_RESULT
                assert got_skills == REAL_SKILLS_RESULT
            finally:
                rpc.close()
        finally:
            srv.shutdown()
            thread.join(timeout=5)


# ---------------------------------------------------------------- Bounded HTTP read and gzip output
def _start_local_http(handler_cls):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_post_json_real_http_plain_gzip_and_bounds(monkeypatch):
    """Real urllib.request.urlopen + http.client.HTTPResponse + gzip.GzipFile over local loopback HTTP."""
    ver = psynet.GAME_VERSION
    fs, secret = psynet.KNOWN_BUILDS[ver]
    routes: dict[str, tuple[bytes, dict[str, str]]] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            body, hdrs = routes[self.path]
            self.send_response(200)
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    server, thread = _start_local_http(Handler)
    try:
        base = f"http://127.0.0.1:{server.server_port}/rpc"
        monkeypatch.setattr(psynet, "BASE_URL", base)

        auth_payload = json.dumps({"Result": REAL_AUTH_RESULT}).encode("utf-8")
        # 1. Plain real PsyNet AuthPlayer answer shape.
        routes["/rpc/Auth/AuthPlayer/v2"] = (auth_payload, {"Content-Type": "application/json"})
        got = psynet.auth_player("tok", "abc", "TestPlayer", ver, fs, secret)
        assert got == REAL_AUTH_RESULT

        # 2. Gzipped real PsyNet AuthPlayer answer shape (including concatenated gzip members).
        half = len(auth_payload) // 2
        gz_concat = gzip.compress(auth_payload[:half]) + gzip.compress(auth_payload[half:])
        routes["/rpc/Auth/AuthPlayer/v2"] = (gz_concat, {"Content-Type": "application/json", "Content-Encoding": "gzip"})
        got_gz = psynet.auth_player("tok", "abc", "TestPlayer", ver, fs, secret)
        assert got_gz == REAL_AUTH_RESULT

        # 3. Real gzip bomb: ~10 KB compressed expands to 10 MiB (> 2 MiB MAX_GZIP_BYTES) -> refused.
        bomb = gzip.compress(b"0" * (10 * 1024 * 1024))
        assert len(bomb) < psynet.MAX_HTTP_BYTES
        routes["/rpc/Auth/AuthPlayer/v2"] = (bomb, {"Content-Type": "application/json", "Content-Encoding": "gzip"})
        with pytest.raises(psynet.PsyNetError, match="decompressed response exceeds"):
            psynet.auth_player("tok", "abc", "TestPlayer", ver, fs, secret)

        # 4. Exact-limit and limit+1 plain HTTP body.
        monkeypatch.setattr(psynet, "MAX_HTTP_BYTES", len(auth_payload))
        routes["/rpc/Auth/AuthPlayer/v2"] = (auth_payload, {"Content-Type": "application/json"})
        assert psynet.auth_player("tok", "abc", "TestPlayer", ver, fs, secret) == REAL_AUTH_RESULT

        routes["/rpc/Auth/AuthPlayer/v2"] = (auth_payload + b" ", {"Content-Type": "application/json"})
        with pytest.raises(psynet.PsyNetError, match="response exceeds"):
            psynet.auth_player("tok", "abc", "TestPlayer", ver, fs, secret)

        # 5. Exact-limit and limit+1 gzipped output.
        monkeypatch.setattr(psynet, "MAX_HTTP_BYTES", 64 * 1024)
        monkeypatch.setattr(psynet, "MAX_GZIP_BYTES", len(auth_payload))
        routes["/rpc/Auth/AuthPlayer/v2"] = (gzip.compress(auth_payload), {"Content-Encoding": "gzip"})
        assert psynet.auth_player("tok", "abc", "TestPlayer", ver, fs, secret) == REAL_AUTH_RESULT

        routes["/rpc/Auth/AuthPlayer/v2"] = (gzip.compress(auth_payload + b" "), {"Content-Encoding": "gzip"})
        with pytest.raises(psynet.PsyNetError, match="decompressed response exceeds"):
            psynet.auth_player("tok", "abc", "TestPlayer", ver, fs, secret)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_read_limited_checks_content_length_and_passes_bound():
    calls = []

    class CountingResp:
        def __init__(self, data: bytes, headers: dict):
            self._buf = io.BytesIO(data)
            self.headers = headers

        def read(self, amt=-1):
            calls.append(amt)
            if amt is None or amt < 0:
                raise AssertionError("unbounded read() must not be called")
            return self._buf.read(amt)

    # Oversized Content-Length fails before read() is called at all.
    resp_hdr = CountingResp(b"{}", {"Content-Length": "101"})
    with pytest.raises(psynet.PsyNetError, match="response exceeds 100 bytes"):
        psynet._read_limited(resp_hdr, 100, "Auth/AuthPlayer/v2")
    assert calls == []

    # Missing Content-Length reads at most limit + 1 bytes and fails when > limit.
    resp_big = CountingResp(b"x" * 500, {})
    with pytest.raises(psynet.PsyNetError, match="response exceeds 100 bytes"):
        psynet._read_limited(resp_big, 100, "Auth/AuthPlayer/v2")
    assert calls == [101]

    # Exact limit succeeds.
    calls.clear()
    resp_ok = CountingResp(b"x" * 100, {})
    assert psynet._read_limited(resp_ok, 100, "Auth/AuthPlayer/v2") == b"x" * 100
    assert calls == [101]


# ---------------------------------------------------------------- Bounded WebSocket message size
def test_rpc_connect_passes_max_size_and_checked_connection(monkeypatch):
    _block_sockets(monkeypatch)
    import websockets.sync.client as ws_client

    connect_kwargs = []

    class FakeWs:
        def close(self):
            pass

    def fake_connect(url, **kw):
        connect_kwargs.append((url, kw))
        return FakeWs()

    monkeypatch.setattr(ws_client, "connect", fake_connect)
    rpc = psynet.Rpc("wss://ws-us-east-1.rlpp.psynet.gg/ws", "tok", "sid", psynet.GAME_VERSION)
    rpc.close()
    assert len(connect_kwargs) == 1
    assert connect_kwargs[0][1]["max_size"] == psynet.MAX_WS_BYTES
    assert connect_kwargs[0][1]["max_size"] is not None
    assert connect_kwargs[0][1]["create_connection"] is psynet._checked_ws_connection()


def test_rpc_request_bounds_real_websockets_connection(monkeypatch):
    """Real loopback websockets.sync.server + ClientConnection enforces max_size and raises PsyNetError."""
    import time
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import CloseCode
    from websockets.sync.client import connect as real_ws_connect
    from websockets.sync.server import serve as real_ws_serve

    mode = ["ok"]

    def handler(ws):
        req_text = ws.recv(timeout=5)
        headers, _body = psynet.parse_message(req_text)
        req_id = headers["PsyRequestID"]
        if mode[0] == "ok":
            ws.send(psynet.build_message({"PsyResponseID": req_id}, {"Result": REAL_MATCH_RESULT}))
        elif mode[0] == "single_oversize":
            ws.send("A" * 513)
        elif mode[0] == "fragmented_oversize":
            ws.send(["A" * 300, "B" * 300])
        elif mode[0] == "server_close_1009":
            ws.close(CloseCode.MESSAGE_TOO_BIG, "server rejected request")
        elif mode[0] == "server_close_1011":
            ws.close(CloseCode.INTERNAL_ERROR, "server error")

    def make_rpc(port: int, max_size: int) -> psynet.Rpc:
        rpc = psynet.Rpc.__new__(psynet.Rpc)
        rpc._game_version = psynet.GAME_VERSION
        rpc._last_ping = time.monotonic()
        rpc.ws = real_ws_connect(f"ws://127.0.0.1:{port}", compression=None, max_size=max_size, proxy=None,
                                 ping_interval=None, open_timeout=5.0, legacy=True)
        return rpc

    with real_ws_serve(handler, "127.0.0.1", 0) as srv:
        port = srv.socket.getsockname()[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            # 1. Normal real-shaped PsyNet match-history message succeeds under MAX_WS_BYTES.
            mode[0] = "ok"
            rpc = make_rpc(port, psynet.MAX_WS_BYTES)
            try:
                got = rpc.request("Matches/GetMatchHistory v1", {"PlayerID": "Epic|abc|0"}, timeout=5.0)
                assert got == REAL_MATCH_RESULT
            finally:
                rpc.close()

            # 2. Single oversized frame (> max_size) raises PsyNetError via real ClientConnection.
            monkeypatch.setattr(psynet, "MAX_WS_BYTES", 512)
            mode[0] = "single_oversize"
            rpc = make_rpc(port, 512)
            try:
                with pytest.raises(psynet.PsyNetError, match="response exceeds 512 bytes"):
                    rpc.request("Matches/GetMatchHistory v1", {"PlayerID": "Epic|abc|0"}, timeout=5.0)
            finally:
                rpc.close()

            # 3. Fragmented oversized message (> max_size) raises PsyNetError via real ClientConnection.
            mode[0] = "fragmented_oversize"
            rpc = make_rpc(port, 512)
            try:
                with pytest.raises(psynet.PsyNetError, match="response exceeds 512 bytes"):
                    rpc.request("Matches/GetMatchHistory v1", {"PlayerID": "Epic|abc|0"}, timeout=5.0)
            finally:
                rpc.close()

            # 4. Server-initiated closes (including 1009 and 1011) still surface as ConnectionClosedError.
            for close_mode in ("server_close_1009", "server_close_1011"):
                mode[0] = close_mode
                rpc = make_rpc(port, 512)
                try:
                    with pytest.raises(ConnectionClosedError):
                        rpc.request("Matches/GetMatchHistory v1", {"PlayerID": "Epic|abc|0"}, timeout=5.0)
                finally:
                    rpc.close()
        finally:
            srv.shutdown()
            thread.join(timeout=5)


def test_rocket_league_running_error_is_typed_psynet_error():
    """Refusing PsyNet sign-in while Rocket League runs raises RocketLeagueRunningError (a PsyNetError subclass)."""
    with pytest.raises(psynet.RocketLeagueRunningError) as exc_info:
        psynet.match_history("0123456789abcdef0123456789abcdef", "tok", "TestPlayer", may_sign_in=lambda: False)
    assert isinstance(exc_info.value, psynet.PsyNetError)
