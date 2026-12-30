"""The PsyNet calls the built-in replay fetch needs (a Python port of dank/rlapi v0.1.28 psynet.go and v0.1.27
auth.go, psynetrpc.go, matches.go and buildid.go, MIT, Copyright (c) 2025 dank, as used by Rockpload, Apache-2.0,
Copyright 2026 LEX0RE; see THIRD_PARTY_NOTICES.md).

AuthPlayer over HTTPS (PsySig-signed), then the per-connection WebSocket: `Key: value\\r\\n` headers, a blank line,
JSON; replies matched on PsyResponseID; PsyPing every 20 s. Only Matches/GetMatchHistory v1 is used. The game
version comes from Rocket League's Launch.log, else GAME_VERSION; the feature set and build secret come from the
build table KNOWN_BUILDS (or config psynet_build); no third-party service; an unknown build
fetches dank/rlapi's table once per 6 h (or once per 60 s on a manual retry)."""
from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import io
import ipaddress
import itertools
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path

from backpost import brand, tls
from backpost.logutil import warn

# dank/rlapi v0.1.29 psynet.go (build table: v0.1.27 7bdd750, v0.1.28 53b6668, v0.1.29 6a742b5)
BASE_URL = "https://api.rlpp.psynet.gg/rpc"
KNOWN_BUILDS: dict[str, tuple[str, str]] = {  # version -> (feature set, build secret), oldest first
    "261001.2867.529371": ("PrimeUpdate60", "1c72102bca07fb3ba34ef640656901df0658107ffe17bb3a6e9cd1cc578392ea"),
    "261013.63066.530866": ("PrimeUpdate60_FFE7A62B41040BB67F8829FD67F2EE8A",
                            "76656a5b51ec57a13549eef732c8a8367638aa3a7989bade1f7e4e5f93d57625"),
    "261031.63733.533021": ("PrimeUpdate60_FFE7A62B41040BB67F8829FD67F2EE8A",
                            "eba094a6fd9abbdf913dcbadf18ab59682671cdcc7cebc4902b81113273f5fa3"),
}
GAME_VERSION = "261031.63733.533021"
# The page shows this line as it is (Settings)
UPDATE_MESSAGE = "Rocket League updated ({}); rank and replay sync need a " + brand.NAME + " update"
BUILD_ERRORS = ("BuildNotFound", "VersionMismatch")
PSY_SIG_KEY = b"c338bd36fb8c42b1a431d30add939fc7"
PING_S = 20.0
HISTORY_TIMEOUT_S = 15.0  # Rockpload rlapi.go GetReplays
HTTP_TIMEOUT_S = 30.0
MAX_HTTP_BYTES = 2 * 1024 * 1024
MAX_GZIP_BYTES = 2 * 1024 * 1024
MAX_WS_BYTES = 4 * 1024 * 1024
_NAT64_NET = ipaddress.IPv6Network("64:ff9b::/96")
_NON_PUBLIC_SUFFIXES = (
    "localhost", "local", "internal", "localdomain", "lan", "home", "home.arpa", "corp", "intranet", "private",
)
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_TLD_RE = re.compile(r"^(?:[a-z]{2,63}|xn--[a-z0-9](?:[a-z0-9-]{0,57}[a-z0-9])?)$")
_CHECKED_CONNECTION = None

_ids = itertools.count()
_ids_lock = threading.Lock()


class PsyNetError(Exception):
    """A PsyNet call failed (type and message from PsyNet, or the HTTP status)."""


class RocketLeagueRunningError(PsyNetError):
    """Refused to sign in or send a PsyNet request while Rocket League is running."""


class GameUpdated(PsyNetError):
    """PsyNet does not know this Rocket League build (not in the table, or BuildNotFound/VersionMismatch)."""

    def __init__(self, version):
        self.version = version
        super().__init__(UPDATE_MESSAGE.format(version))


def builds(override=None) -> dict:
    """KNOWN_BUILDS, plus the config psynet_build override ({version, feature_set, build_secret}) when given."""
    table = dict(KNOWN_BUILDS)
    if isinstance(override, Mapping):
        table.pop(override["version"], None)
        table[override["version"]] = (override["feature_set"], override["build_secret"])
    return table


def fallback_entry(override=None) -> tuple[str, str, str]:
    """(version, feature_set, build_secret) of the newest known build (the last entry of builds(override))."""
    table = builds(override)
    if not table:
        raise PsyNetError("no known PsyNet build")
    ver, (feature_set, build_secret) = next(reversed(table.items()))
    return ver, feature_set, build_secret


RLAPI_URL = "https://raw.githubusercontent.com/dank/rlapi/master/psynet.go"
RLAPI_CACHE_NAME = "rlapi-build.json"
RLAPI_HOLD_S = 6 * 3600
RLAPI_MANUAL_HOLD_S = 60
RLAPI_MAX_BYTES = 256 * 1024
_RLAPI_CONST_RE = re.compile(r'^\s*(gameVersion|featureSet|buildSecret)\s*=\s*"([^"]*)"\s*$', re.M)
_RLAPI_KEYS = {"gameVersion": "version", "featureSet": "feature_set", "buildSecret": "build_secret"}


def rlapi_build(version: str, data_dir, now: float | None = None, *,
                manual: bool = False) -> tuple[dict | None, str]:
    """The build table entry {version, feature_set, build_secret} for `version` from dank/rlapi
    master psynet.go, with "fetched" or "cached"; (None, reason) when the table names another version, the fetch or
    the parse failed, or the last try for this version is under the hold (RLAPI_MANUAL_HOLD_S when manual, else
    RLAPI_HOLD_S). One GET at most; never raises.
    The cache is <data_dir>/logs/rlapi-build.json (no cache when data_dir is falsy)."""
    try:
        now = time.time() if now is None else float(now)
        hold_s = RLAPI_MANUAL_HOLD_S if manual else RLAPI_HOLD_S
        path = Path(data_dir) / "logs" / RLAPI_CACHE_NAME if data_dir else None
        cache = _rlapi_read(path)
        if cache.get("version") == version and _rlapi_valid(cache):
            return {k: cache[k] for k in _RLAPI_KEYS.values()}, "cached"
        fetched = cache.get("fetched")
        if (cache.get("asked") == version and isinstance(fetched, (int, float))
                and not isinstance(fetched, bool) and 0 <= now - fetched < hold_s):
            until = time.strftime("%H:%M", time.localtime(fetched + hold_s))
            why = f"rlapi table is at {cache['version']}" if cache.get("version") else cache.get("error") or "no table"
            return None, f"held until {until}: {why}"
        record = {"fetched": now, "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "asked": version}
        try:
            table = _rlapi_parse(_rlapi_get())
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
            _rlapi_write(path, record)
            return None, record["error"]
        record.update(table)
        _rlapi_write(path, record)
        if table["version"] == version:
            return table, "fetched"
        return None, f"rlapi table is at {table['version']}"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _rlapi_get() -> str:
    req = urllib.request.Request(RLAPI_URL, headers={"User-Agent": brand.NAME})
    with urllib.request.urlopen(req, timeout=30, context=tls.https_context()) as resp:
        raw = resp.read(RLAPI_MAX_BYTES)
    return raw.decode("utf-8", errors="replace")


def _rlapi_valid(entry: Mapping) -> bool:
    """The config psynet_build rule: a digits-and-dots version, a feature set, a 64-character lower-case hex secret."""
    ver, fs, secret = (entry.get(k) for k in _RLAPI_KEYS.values())
    return (isinstance(ver, str) and re.fullmatch(r"\d+\.\d+\.\d+", ver) is not None
            and isinstance(fs, str) and fs != ""
            and isinstance(secret, str) and re.fullmatch(r"[0-9a-f]{64}", secret) is not None)


def _rlapi_parse(text: str) -> dict:
    table = {}
    for name, value in _RLAPI_CONST_RE.findall(text):
        table.setdefault(_RLAPI_KEYS[name], value)
    missing = [name for name, key in _RLAPI_KEYS.items() if key not in table]
    if missing:
        raise ValueError(f"psynet.go has no {', '.join(missing)}")
    if not _rlapi_valid(table):
        raise ValueError("psynet.go build table is malformed")
    return table


def _rlapi_read(path) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):  # silent: no readable cache: empty
        return {}
    return data if isinstance(data, dict) else {}


def _rlapi_write(path, record: dict) -> None:
    """Written tmp + os.replace like the fetch status; never raises."""
    if path is None:
        return
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(record), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:
        warn("psynet", exc, "rlapi cache write")
        try:
            tmp.unlink()
        except OSError:  # silent: cleanup: temp file removal
            pass


def psy_sig(body) -> str:
    """PsySig: base64(HMAC-SHA256(key, "-" + body))."""
    if isinstance(body, str):
        body = body.encode("utf-8")
    return base64.b64encode(hmac.new(PSY_SIG_KEY, b"-" + bytes(body), hashlib.sha256).digest()).decode()


def build_id(version: str) -> int:
    """PsyBuildID: the non-reflected (big-endian) CRC-32, poly 0x04C11DB7, of the UTF-16LE version, as int32."""
    crc = 0xFFFFFFFF
    for b in str(version).encode("utf-16-le"):
        crc ^= b << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) if crc & 0x80000000 else (crc << 1)
            crc &= 0xFFFFFFFF
    crc ^= 0xFFFFFFFF
    return crc - 0x100000000 if crc & 0x80000000 else crc


def _request_id() -> str:
    with _ids_lock:
        return f"PsyNetMessage_X_{next(_ids)}"


def _dumps(obj) -> bytes:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


_VERSION_RE = re.compile(r"\bGPsyonixBuildID[ \t]+(\d+(?:\.\d+)+)(?!\S)")
_VERSION_CACHE_LOCK = threading.Lock()
_VERSION_CACHE: dict[str, tuple[int, int, str]] = {}  # path -> (mtime_ns, size, parsed version)


def launch_log() -> Path:
    from backpost import paths
    return paths.documents_dir() / paths.TAGAME_SUBDIR / "Logs" / "Launch.log"


def version(log_path=None, override=None) -> tuple[str, str]:
    """(game version, feature set): the version from Launch.log (as Rockpload reads it), else GAME_VERSION; the
    feature set from the build table, "" when the version is not in it. Cached by path, mtime_ns and size."""
    target = Path(log_path or launch_log())
    key = str(target)
    ver = GAME_VERSION
    try:
        st = target.stat()
        sig = (st.st_mtime_ns, st.st_size)
        with _VERSION_CACHE_LOCK:
            cached = _VERSION_CACHE.get(key)
        if cached is not None and cached[:2] == sig:
            ver = cached[2]
        else:
            text = target.read_text(encoding="utf-8", errors="replace")
            m = _VERSION_RE.findall(text)
            if m:
                ver = m[-1]
            with _VERSION_CACHE_LOCK:
                if len(_VERSION_CACHE) > 32:
                    _VERSION_CACHE.clear()
                _VERSION_CACHE[key] = (*sig, ver)
    except OSError:  # silent: no launch log: no version
        pass
    entry = builds(override).get(ver)
    return ver, (entry[0] if entry else "")


def _is_public_ip(ip) -> bool:
    """True only for globally routable unicast IP addresses."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public_ip(ip.ipv4_mapped)
        if ip.sixtofour is not None and not _is_public_ip(ip.sixtofour):
            return False
        if ip.teredo is not None and any(not _is_public_ip(addr) for addr in ip.teredo):
            return False
        if ip in _NAT64_NET:
            return _is_public_ip(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    return bool(ip.is_global and not ip.is_private and not ip.is_loopback and not ip.is_link_local
                and not ip.is_multicast and not ip.is_reserved and not ip.is_unspecified)


def _check_public_ip_text(text) -> None:
    if not isinstance(text, str) or not text or "%" in text:
        raise PsyNetError("WebSocket URL refused: non-public peer address")
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        raise PsyNetError("WebSocket URL refused: non-public peer address") from None
    if not _is_public_ip(ip):
        raise PsyNetError("WebSocket URL refused: non-public peer address")


def _check_public_host(host: str) -> str:
    """Return normalized host when it is a public IP or public DNS hostname; raise PsyNetError otherwise."""
    if not isinstance(host, str) or not host or "%" in host:
        raise PsyNetError("WebSocket URL refused: missing or invalid host")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in host):
        raise PsyNetError("WebSocket URL refused: invalid host characters")
    norm = host[:-1] if host.endswith(".") else host
    norm = norm.lower()
    if not norm or len(norm) > 253:
        raise PsyNetError("WebSocket URL refused: invalid host")
    if ":" in norm:
        try:
            ip = ipaddress.IPv6Address(norm)
        except ValueError:
            raise PsyNetError("WebSocket URL refused: invalid host") from None
        if not _is_public_ip(ip):
            raise PsyNetError("WebSocket URL refused: non-public host")
        return norm
    labels = norm.split(".")
    if len(labels) == 4 and all(part.isdigit() for part in labels):
        try:
            ip = ipaddress.IPv4Address(norm)
        except ValueError:
            raise PsyNetError("WebSocket URL refused: invalid host") from None
        if not _is_public_ip(ip):
            raise PsyNetError("WebSocket URL refused: non-public host")
        return norm
    if len(labels) < 2:
        raise PsyNetError("WebSocket URL refused: non-public host")
    if any(norm == suffix or norm.endswith("." + suffix) for suffix in _NON_PUBLIC_SUFFIXES):
        raise PsyNetError("WebSocket URL refused: non-public host")
    if not all(_LABEL_RE.fullmatch(label) for label in labels) or not _TLD_RE.fullmatch(labels[-1]):
        raise PsyNetError("WebSocket URL refused: invalid host")
    return norm


def check_ws_url(url) -> str:
    """Validate a PsyNet WebSocket URL: wss:// on a public host, no userinfo, fragment, or control chars."""
    if not isinstance(url, str) or not url:
        raise PsyNetError("WebSocket URL refused: missing URL")
    if "\\" in url or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise PsyNetError("WebSocket URL refused: invalid URL characters")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise PsyNetError("WebSocket URL refused: unreadable URL") from None
    scheme = parts.scheme.lower()
    if scheme != "wss":
        raise PsyNetError(f"WebSocket URL refused: {scheme or 'missing'} scheme")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise PsyNetError("WebSocket URL refused: userinfo not allowed")
    if parts.fragment:
        raise PsyNetError("WebSocket URL refused: fragment not allowed")
    try:
        port = parts.port
    except ValueError:
        raise PsyNetError("WebSocket URL refused: invalid port") from None
    if port is not None and not (1 <= port <= 65535):
        raise PsyNetError("WebSocket URL refused: invalid port")
    _check_public_host(parts.hostname or "")
    return url


def _auth_ws_url(auth: Mapping) -> str:
    """Extract and validate PerConURLv2 or its fallback PerConURL from an AuthPlayer answer."""
    url = auth.get("PerConURLv2")
    if url is None or url == "":
        url = auth.get("PerConURL")
    if url is None or url == "":
        raise PsyNetError("AuthPlayer: no WebSocket URL")
    return check_ws_url(url)


def _read_limited(resp, limit: int, label: str = "response") -> bytes:
    """Read up to `limit` bytes from `resp`, raising PsyNetError if the body exceeds `limit`."""
    headers = getattr(resp, "headers", None)
    length = str(headers.get("Content-Length") or "").strip() if headers is not None else ""
    if length.isdigit() and int(length) > limit:
        raise PsyNetError(f"{label}: response exceeds {limit} bytes")
    raw = resp.read(limit + 1)
    if len(raw) > limit:
        raise PsyNetError(f"{label}: response exceeds {limit} bytes")
    return raw


def _gunzip_limited(raw: bytes, limit: int, label: str = "response") -> bytes:
    """Decompress gzip bytes under `limit`, raising PsyNetError if the output exceeds `limit`."""
    chunks: list[bytes] = []
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        while True:
            step = min(65536, limit + 1 - total)
            part = gz.read(step)
            if not part:
                break
            total += len(part)
            if total > limit:
                raise PsyNetError(f"{label}: decompressed response exceeds {limit} bytes")
            chunks.append(part)
    return b"".join(chunks)


def _checked_ws_connection():
    """Return a ClientConnection subclass that refuses non-wss redirects and non-public peers before handshake."""
    global _CHECKED_CONNECTION
    if _CHECKED_CONNECTION is None:
        from websockets.sync.client import ClientConnection

        class _CheckedConnection(ClientConnection):
            def __init__(self, sock, protocol, **kwargs):
                if not protocol.uri.secure:
                    raise PsyNetError("WebSocket URL refused: non-wss redirect")
                _check_public_host(protocol.uri.host)
                try:
                    peer = sock.getpeername()
                except OSError:
                    raise PsyNetError("WebSocket URL refused: peer address unavailable") from None
                _check_public_ip_text(peer[0] if peer else None)
                super().__init__(sock, protocol, **kwargs)

        _CHECKED_CONNECTION = _CheckedConnection
    return _CHECKED_CONNECTION


def _post_json(path: str, params: dict, game_version: str, build_secret: str,
               reported_version: str | None = None) -> dict:
    if os.environ.get("BACKPOST_REPLICA") == "1":
        raise PsyNetError("BACKPOST_REPLICA=1 refuses to call PsyNet over the network")
    body = _dumps(params)
    req = urllib.request.Request(f"{BASE_URL}/{path}", data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("User-Agent", f"RL Win/{game_version} gzip (x86_64-pc-win32) curl-7.67.0 Schannel")
    req.add_header("PsyBuildID", str(build_id(game_version)))
    req.add_header("PsyEnvironment", "Prod")
    req.add_header("PsyRequestID", _request_id())
    req.add_header("PsySig", psy_sig(body))
    req.add_header("PsyBuildSecret", build_secret)
    try:
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S, context=tls.https_context()) as resp:
            raw = _read_limited(resp, MAX_HTTP_BYTES, path)
            encoding = str(resp.headers.get("Content-Encoding") or "").strip().lower()
            if encoding in ("gzip", "x-gzip"):
                raw = _gunzip_limited(raw, MAX_GZIP_BYTES, path)
    except urllib.error.HTTPError as exc:
        raise PsyNetError(f"{path}: HTTP {exc.code}") from None
    wrapper = json.loads(raw.decode("utf-8"))
    if not isinstance(wrapper, Mapping):
        raise PsyNetError(f"{path}: unexpected response")
    if wrapper.get("Error"):
        err = wrapper["Error"]
        if err.get("Type") in BUILD_ERRORS:
            raise GameUpdated(reported_version or game_version)
        raise PsyNetError(f"{path}: {err.get('Type', '')}: {err.get('Message', '')}")
    return wrapper.get("Result") or {}


def auth_player(access_token: str, account_id: str, name: str = "", game_version: str | None = None,
                feature_set: str | None = None, build_secret: str | None = None) -> dict:
    """Auth/AuthPlayer/v2 with the EOS access token: {SessionID, PsyToken, PerConURLv2, VerifiedPlayerName, ...}."""
    reported = game_version
    if game_version is None or feature_set is None or build_secret is None:
        reported = version()[0]
        entry = builds().get(reported)
        if entry:
            game_version, feature_set, build_secret = reported, entry[0], entry[1]
        else:
            game_version, feature_set, build_secret = fallback_entry()
    local = f"Epic|{account_id}|0"
    return _post_json("Auth/AuthPlayer/v2", {
        "Platform": "Epic", "PlayerName": name, "PlayerID": account_id, "Language": "INT",
        "AuthTicket": access_token, "BuildRegion": "", "FeatureSet": feature_set, "Device": "PC",
        "LocalFirstPlayerID": local, "bSkipAuth": False, "bSetAsPrimaryAccount": True,
        "EpicAuthTicket": access_token, "EpicAccountID": account_id},
        game_version, build_secret, reported_version=reported)


def build_message(headers: dict, body=None) -> str:
    data = b""
    headers = dict(headers)
    if body is not None:
        data = _dumps(body)
        headers["PsySig"] = psy_sig(data)
    return "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n" + data.decode("utf-8")


def parse_message(message) -> tuple[dict, dict]:
    """(headers, JSON payload) of a PsyNet WebSocket message."""
    if isinstance(message, bytes):
        message = message.decode("utf-8", errors="replace")
    head, sep, payload = message.partition("\r\n\r\n")
    if not sep:
        raise PsyNetError("message without header delimiter")
    headers = {}
    for line in head.split("\r\n"):
        key, colon, value = line.partition(":")
        if colon:
            headers[key.strip()] = value.strip()
    return headers, (json.loads(payload) if payload.strip() else {})


class Rpc:
    """One authenticated PsyNet WebSocket (websockets sync client)."""

    def __init__(self, url: str, psy_token: str, session_id: str, game_version: str):
        from websockets.sync.client import connect
        url = check_ws_url(url)
        self._game_version = game_version
        self.ws = connect(url, additional_headers={
            "PsyBuildID": str(build_id(game_version)), "PsyEnvironment": "Prod",
            "PsyToken": psy_token, "PsySessionID": session_id},
            user_agent_header=f"RL Win/{game_version} gzip", open_timeout=HTTP_TIMEOUT_S,
            ping_interval=None, compression=None, max_size=MAX_WS_BYTES, proxy=None,
            ssl=tls.context(), create_connection=_checked_ws_connection())
        self._last_ping = time.monotonic()

    def close(self) -> None:
        try:
            self.ws.close()
        except Exception:  # silent: cleanup: socket close
            pass

    def _ping_if_due(self) -> None:
        if time.monotonic() - self._last_ping >= PING_S:
            self._last_ping = time.monotonic()
            self.ws.send(build_message({"PsyPing": ""}))

    def request(self, service: str, data: dict, timeout: float = HISTORY_TIMEOUT_S) -> dict:
        from websockets.exceptions import ConnectionClosedError, PayloadTooBig
        from websockets.frames import CloseCode
        req_id = _request_id()
        self.ws.send(build_message({"PsyService": service, "PsyRequestID": req_id}, data))
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise PsyNetError(f"{service}: timeout")
            self._ping_if_due()
            try:
                raw = self.ws.recv(timeout=min(left, 1.0))
            except TimeoutError:  # silent: no message within the slice: wait on
                continue
            except ConnectionClosedError as exc:
                # websockets 17.2 rejects frames over max_size by sending 1009 and raising ConnectionClosedError
                # (recv's `from self.recv_exc` clears __cause__ when recv_exc is None).
                if (isinstance(exc.__cause__, PayloadTooBig)
                        or (exc.sent is not None and exc.sent.code == CloseCode.MESSAGE_TOO_BIG
                            and not exc.rcvd_then_sent)):
                    raise PsyNetError(f"{service}: response exceeds {MAX_WS_BYTES} bytes") from None
                raise
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            if text.startswith("PsyPong:"):
                continue
            try:
                headers, payload = parse_message(text)
            except (PsyNetError, ValueError):  # silent: a push message we do not use
                continue  # a push message we do not use
            if headers.get("PsyResponseID") != req_id:
                continue
            if payload.get("Error"):
                err = payload["Error"]
                if err.get("Type") in BUILD_ERRORS:
                    raise GameUpdated(self._game_version)
                raise PsyNetError(f"{service}: {err.get('Type', '')}: {err.get('Message', '')}")
            return payload.get("Result") or {}


def replica_fake() -> str | None:
    """The fake PsyNet file's path, only in the replica sandbox: BACKPOST_FAKE_PSYNET counts only with
    BACKPOST_REPLICA=1 (tools/replica.py launch.cmd sets both). None in a normal run."""
    if os.environ.get("BACKPOST_REPLICA") != "1":
        return None
    return (os.environ.get("BACKPOST_FAKE_PSYNET") or "").strip() or None


def match_history(account_id: str, access_token: str, display_name: str = "", skills: list | None = None,
                  override=None, auth_cache: dict | None = None, may_sign_in=None) -> list[dict]:
    """The signed-in player's PsyNet match history (20 matches / 30 days):
    [{guid, replay_url, start, playlist}], plus `player_name` (PsyNet's verified name) on each entry.
    When `skills` is a list, the same session also sends Skills/GetPlayerSkill v1 and appends one
    {playlist, mu, tier, division, matches, mmr, placement_matches, placement_matches_played, keys} per playlist
    (mmr = round(Mu*20+100)); a skills request failure leaves it empty; one bad skills item is left out and the other items stay. Either
    sets `skills.error` when the list allows it; the history is never lost.
    A version not in the build table (plus `override`) falls back to the newest known build (fallback_entry);
    BuildNotFound or VersionMismatch raises GameUpdated naming the Launch.log build.
    The replica sandbox's fake file (replica_fake) gives its entries/skills, or raises its "error"; no PsyNet.
    `auth_cache` (a dict the caller keeps for one close) holds the AuthPlayer answer: a later call skips the
    sign-in and opens the WebSocket with it; a refused WebSocket or request drops it and signs in again once.
    `may_sign_in()` (when given) is asked right before every AuthPlayer and every WebSocket request; False raises
    RocketLeagueRunningError("Rocket League running") with nothing sent."""
    fake = replica_fake()
    if fake:
        data = json.loads(Path(fake).read_text(encoding="utf-8"))
        if data.get("error"):
            raise PsyNetError(str(data["error"]))
        if skills is not None:
            skills.extend(data.get("skills") or [])
        return list(data.get("entries") or [])
    if os.environ.get("BACKPOST_REPLICA") == "1":
        raise PsyNetError("BACKPOST_REPLICA=1 requires BACKPOST_FAKE_PSYNET; refusing to call PsyNet over the network")
    launch_version = version(override=override)[0]
    entry = builds(override).get(launch_version)
    if entry:
        send_version, feature_set, build_secret = launch_version, entry[0], entry[1]
    else:
        send_version, feature_set, build_secret = fallback_entry(override)

    def allowed():
        if may_sign_in is not None and not may_sign_in():
            raise RocketLeagueRunningError("Rocket League running")

    def sign_in() -> dict:
        allowed()
        try:
            got = auth_player(access_token, account_id, display_name, send_version, feature_set, build_secret)
        except GameUpdated:
            if auth_cache is not None:
                auth_cache.clear()
            raise GameUpdated(launch_version) from None
        try:
            _auth_ws_url(got)
        except PsyNetError:
            if auth_cache is not None:
                auth_cache.clear()
            raise
        if auth_cache is not None:
            auth_cache.clear()
            auth_cache.update(got, _account=account_id, _version=send_version)
        return got

    def connect(a):
        allowed()
        return Rpc(_auth_ws_url(a), a.get("PsyToken", ""), a.get("SessionID", ""), send_version)

    cached = (auth_cache is not None and auth_cache.get("_account") == account_id
              and auth_cache.get("_version") == send_version and bool(auth_cache.get("PsyToken")))
    auth = dict(auth_cache) if cached else sign_in()
    rpc = None
    try:
        rpc = connect(auth)
        result = rpc.request("Matches/GetMatchHistory v1", {"PlayerID": f"Epic|{account_id}|0"})
    except Exception as exc:
        if rpc is not None:
            rpc.close()
        if isinstance(exc, GameUpdated):
            if auth_cache is not None:
                auth_cache.clear()
            raise GameUpdated(launch_version) from None
        if not cached or isinstance(exc, RocketLeagueRunningError):
            if auth_cache is not None and not isinstance(exc, RocketLeagueRunningError):
                auth_cache.clear()  # a failed fresh session is not kept
            raise
        auth = sign_in()  # the kept session was refused (expired): one fresh sign-in
        rpc = None
        try:
            rpc = connect(auth)
            result = rpc.request("Matches/GetMatchHistory v1", {"PlayerID": f"Epic|{account_id}|0"})
        except Exception as exc2:
            if rpc is not None:  # the fresh session's request failed: not kept (a failed connect keeps it)
                rpc.close()
                auth_cache.clear()
            if isinstance(exc2, GameUpdated):
                raise GameUpdated(launch_version) from None
            raise
    try:
        if skills is not None:
            try:
                reply = rpc.request("Skills/GetPlayerSkill v1", {"PlayerID": f"Epic|{account_id}|0"})
                found, bad = [], None
                for item in reply.get("Skills") or []:
                    try:  # one bad item is kept out and reported; the items after it still count
                        mu = float(item.get("Mu") or 0.0)
                        found.append({"playlist": int(item.get("Playlist") or 0), "mu": mu,
                                      "tier": int(item.get("Tier") or 0), "division": int(item.get("Division") or 0),
                                      "matches": int(item.get("MatchesPlayed") or 0), "mmr": round(mu * 20 + 100),
                                      "placement_matches": _num(item.get("PlacementMatches"), int),
                                      "placement_matches_played": _num(item.get("PlacementMatchesPlayed"), int),
                                      "keys": sorted(item)})
                    except (AttributeError, TypeError, ValueError, OverflowError) as item_exc:
                        bad = bad or item_exc
                skills.extend(found)
                if bad is not None:
                    raise bad
            except Exception as exc:  # A connection-level failure too; the history is kept
                if isinstance(exc, GameUpdated):
                    exc = GameUpdated(launch_version)
                try:
                    skills.error = exc  # a list subclass from the caller carries it; a plain list cannot
                except AttributeError:  # silent: a plain list cannot carry the error
                    pass
    finally:
        rpc.close()
    out = []
    for item in result.get("Matches") or []:
        match = item.get("Match") if isinstance(item, Mapping) else None
        if not isinstance(match, Mapping) or not match.get("MatchGUID"):
            _skip_entry(ValueError("no match object, or no id in it"))
            continue
        out.append({"guid": match["MatchGUID"], "replay_url": item.get("ReplayUrl") or "",
                    "start": match.get("RecordStartTimestamp"), "playlist": match.get("Playlist"),
                    "player_name": auth.get("VerifiedPlayerName") or "", "match": match})  # The whole Match
    return out


# --- the match history kept in full (db psynet_matches) ---------------------------------------------------------------

def _num(value, kind=float):
    if isinstance(value, float) and not math.isfinite(value):
        return None  # JSON 1e400 or NaN: no int, no usable number
    try:
        return None if value is None or isinstance(value, bool) else kind(value)
    except (TypeError, ValueError):  # silent: a field PsyNet left out or sent as text
        return None


def _mmr_of(mu) -> int | None:
    return None if mu is None else round(mu * 20 + 100)


def _skip_entry(exc: BaseException) -> None:
    warn("psynet", exc, "malformed match history entry skipped", once="psynet-history-entry")


def history_row(entry: Mapping, account: str | None) -> dict | None:
    """One stored psynet_matches row for a match_history entry, or None (no MatchGUID, no Match object). `account`
    is the signed-in account in any form ('Epic:<hex>', 'Epic|<hex>|0' or the bare hex); its player in the entry gives
    team, won, abandoned and the skills (Mu, PrevMu, ...; mmr = round(Mu * 20 + 100))."""
    from datetime import datetime, timezone
    match = entry.get("match") if isinstance(entry.get("match"), Mapping) else None
    guid = str(entry.get("guid") or (match or {}).get("MatchGUID") or "").strip()
    if not guid or match is None:
        return None
    key = guid.replace("-", "").upper()
    if not key or "\0" in key:  # SQLite's length() stops at a NUL, and its refusal of an empty key undoes every row
        raise ValueError("no usable MatchGUID")
    raw = str(account or "").strip().lower()
    hexid = raw.split("|")[1] if raw.startswith("epic|") else raw.split(":", 1)[-1]
    owner = None
    for player in match.get("Players") or []:
        pid = str((player or {}).get("PlayerID") or "").lower()
        if hexid and pid.startswith("epic|") and pid.split("|")[1] == hexid:
            owner = player
            break
    start = _num(match.get("RecordStartTimestamp") or entry.get("start"))
    started = None if start is None else datetime.fromtimestamp(start, timezone.utc).isoformat(timespec="seconds")
    seconds = _num(match.get("SecondsPlayed"))
    row = {"match_key": key, "guid": guid, "account_id": f"Epic:{hexid}" if hexid else None,
           "playlist": _num(match.get("Playlist", entry.get("playlist")), int), "started_at": started,
           "seconds": seconds, "team": None, "won": None, "no_contest": int(bool(match.get("bNoContest"))),
           "forfeit": int(bool(match.get("bForfeit"))), "abandoned": 0,
           "mu": None, "prev_mu": None, "sigma": None, "prev_sigma": None, "tier": None, "prev_tier": None,
           "division": None, "prev_division": None, "skills_valid": None, "mmr": None, "prev_mmr": None,
           "entry": json.dumps(match, sort_keys=True, separators=(",", ":"))}
    if owner is not None:
        team = _num(owner.get("LastTeam"), int)
        winner = _num(match.get("WinningTeam"), int)
        row.update(team=team, won=None if team is None or winner is None or row["no_contest"] else int(team == winner),
                   abandoned=int(bool(owner.get("bAbandoned"))))
        skills = owner.get("Skills") if isinstance(owner.get("Skills"), Mapping) else {}
        for col, name, kind in (("mu", "Mu", float), ("prev_mu", "PrevMu", float), ("sigma", "Sigma", float),
                                ("prev_sigma", "PrevSigma", float), ("tier", "Tier", int),
                                ("prev_tier", "PrevTier", int), ("division", "Division", int),
                                ("prev_division", "PrevDivision", int)):
            row[col] = _num(skills.get(name), kind)
        row["skills_valid"] = None if "bValid" not in skills else int(bool(skills.get("bValid")))
        if row["skills_valid"] != 0:
            row["mmr"], row["prev_mmr"] = _mmr_of(row["mu"]), _mmr_of(row["prev_mu"])
    return row


_HISTORY_COLS = ("match_key", "guid", "account_id", "playlist", "started_at", "seconds", "team", "won", "no_contest",
                 "forfeit", "abandoned", "mu", "prev_mu", "sigma", "prev_sigma", "tier", "prev_tier", "division",
                 "prev_division", "skills_valid", "mmr", "prev_mmr", "entry")


def store_history(con, entries, account: str | None) -> int:
    """Upsert every match_history entry into psynet_matches (keyed on the normalised MatchGUID: a second fetch of the
    same match updates its row, first_seen stays) and commit; returns the count written. A malformed entry is logged
    and left out. Never raises: a failure is one warn line and the history fetch goes on."""
    from backpost import timeutil
    try:
        now = timeutil.now_iso()
        cols = ", ".join(_HISTORY_COLS)
        marks = ", ".join("?" * len(_HISTORY_COLS))
        update = ", ".join(f"{c} = excluded.{c}" for c in _HISTORY_COLS[1:])
        written = 0
        for entry in entries or []:
            try:
                row = history_row(entry, account)
                if row is None:
                    continue
                con.execute(f"INSERT INTO psynet_matches ({cols}, first_seen, last_seen) VALUES ({marks}, ?, ?) "
                            f"ON CONFLICT(match_key) DO UPDATE SET {update}, last_seen = excluded.last_seen",
                            tuple(row[c] for c in _HISTORY_COLS) + (now, now))
                written += 1
            except sqlite3.Error:  # the database, not the entry
                raise
            except Exception as exc:
                _skip_entry(exc)
        con.commit()
        return written
    except Exception as exc:
        warn("replays", exc, "match history store")
        try:
            con.rollback()
        except Exception:  # silent: the connection itself is gone
            pass
        return 0
