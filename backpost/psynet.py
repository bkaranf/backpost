"""The PsyNet calls the built-in replay fetch needs (a Python port of dank/rlapi v0.1.28 psynet.go and v0.1.27
auth.go, psynetrpc.go, matches.go and buildid.go, MIT, Copyright (c) 2025 dank, as used by Rockpload, Apache-2.0,
Copyright 2026 LEX0RE; see THIRD_PARTY_NOTICES.md).

AuthPlayer over HTTPS (PsySig-signed), then the per-connection WebSocket: `Key: value\\r\\n` headers, a blank line,
JSON; replies matched on PsyResponseID; PsyPing every 20 s. Only Matches/GetMatchHistory v1 is used. The game
version comes from Rocket League's Launch.log, else GAME_VERSION; the feature set and build secret come from the
build table KNOWN_BUILDS (or config psynet_build); no third-party service; an unknown build
fetches dank/rlapi's table once per 6 h."""
from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import itertools
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from pathlib import Path

from backpost import brand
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
# The page shows this line as it is (Settings): the one verb, "download"
UPDATE_MESSAGE = "Rocket League updated ({}); replay downloads need a " + brand.NAME + " update"
BUILD_ERRORS = ("BuildNotFound", "VersionMismatch")
PSY_SIG_KEY = b"c338bd36fb8c42b1a431d30add939fc7"
PING_S = 20.0
HISTORY_TIMEOUT_S = 15.0  # Rockpload rlapi.go GetReplays
HTTP_TIMEOUT_S = 30.0

_ids = itertools.count()
_ids_lock = threading.Lock()


class PsyNetError(Exception):
    """A PsyNet call failed (type and message from PsyNet, or the HTTP status)."""


class GameUpdated(PsyNetError):
    """PsyNet does not know this Rocket League build (not in the table, or BuildNotFound/VersionMismatch)."""

    def __init__(self, version):
        self.version = version
        super().__init__(UPDATE_MESSAGE.format(version))


def builds(override=None) -> dict:
    """KNOWN_BUILDS, plus the config psynet_build override ({version, feature_set, build_secret}) when given."""
    table = dict(KNOWN_BUILDS)
    if isinstance(override, Mapping):
        table[override["version"]] = (override["feature_set"], override["build_secret"])
    return table


RLAPI_URL = "https://raw.githubusercontent.com/dank/rlapi/master/psynet.go"
RLAPI_CACHE_NAME = "rlapi-build.json"
RLAPI_HOLD_S = 6 * 3600
RLAPI_MAX_BYTES = 256 * 1024
_RLAPI_CONST_RE = re.compile(r'^\s*(gameVersion|featureSet|buildSecret)\s*=\s*"([^"]*)"\s*$', re.M)
_RLAPI_KEYS = {"gameVersion": "version", "featureSet": "feature_set", "buildSecret": "build_secret"}


def rlapi_build(version: str, data_dir, now: float | None = None) -> tuple[dict | None, str]:
    """The build table entry {version, feature_set, build_secret} for `version` from dank/rlapi
    master psynet.go, with "fetched" or "cached"; (None, reason) when the table names another version, the fetch or
    the parse failed, or the last try for this version is under RLAPI_HOLD_S old. One GET at most; never raises.
    The cache is <data_dir>/logs/rlapi-build.json (no cache when data_dir is falsy)."""
    try:
        now = time.time() if now is None else float(now)
        path = Path(data_dir) / "logs" / RLAPI_CACHE_NAME if data_dir else None
        cache = _rlapi_read(path)
        if cache.get("version") == version and _rlapi_valid(cache):
            return {k: cache[k] for k in _RLAPI_KEYS.values()}, "cached"
        fetched = cache.get("fetched")
        if (cache.get("asked") == version and isinstance(fetched, (int, float))
                and now - fetched < RLAPI_HOLD_S):
            until = time.strftime("%H:%M", time.localtime(fetched + RLAPI_HOLD_S))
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
    with urllib.request.urlopen(req, timeout=30) as resp:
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


def launch_log() -> Path:
    from backpost import paths
    return paths.documents_dir() / paths.TAGAME_SUBDIR / "Logs" / "Launch.log"


def version(log_path=None, override=None) -> tuple[str, str]:
    """(game version, feature set): the version from Launch.log (as Rockpload reads it), else GAME_VERSION; the
    feature set from the build table, "" when the version is not in it."""
    ver = GAME_VERSION
    try:
        text = Path(log_path or launch_log()).read_text(encoding="utf-8", errors="replace")
    except OSError:  # silent: no launch log: no version
        text = ""
    m = _VERSION_RE.findall(text)
    if m:
        ver = m[-1]
    entry = builds(override).get(ver)
    return ver, (entry[0] if entry else "")


def _post_json(path: str, params: dict, game_version: str, build_secret: str) -> dict:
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
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_S) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                raw = gzip.decompress(raw)
    except urllib.error.HTTPError as exc:
        raise PsyNetError(f"{path}: HTTP {exc.code}") from None
    wrapper = json.loads(raw.decode("utf-8"))
    if wrapper.get("Error"):
        err = wrapper["Error"]
        if err.get("Type") in BUILD_ERRORS:
            raise GameUpdated(game_version)
        raise PsyNetError(f"{path}: {err.get('Type', '')}: {err.get('Message', '')}")
    return wrapper.get("Result") or {}


def auth_player(access_token: str, account_id: str, name: str = "", game_version: str | None = None,
                feature_set: str | None = None, build_secret: str | None = None) -> dict:
    """Auth/AuthPlayer/v2 with the EOS access token: {SessionID, PsyToken, PerConURLv2, VerifiedPlayerName, ...}."""
    if game_version is None or feature_set is None or build_secret is None:
        game_version, feature_set = version()
        entry = builds().get(game_version)
        if not entry:
            raise GameUpdated(game_version)
        build_secret = entry[1]
    local = f"Epic|{account_id}|0"
    return _post_json("Auth/AuthPlayer/v2", {
        "Platform": "Epic", "PlayerName": name, "PlayerID": account_id, "Language": "INT",
        "AuthTicket": access_token, "BuildRegion": "", "FeatureSet": feature_set, "Device": "PC",
        "LocalFirstPlayerID": local, "bSkipAuth": False, "bSetAsPrimaryAccount": True,
        "EpicAuthTicket": access_token, "EpicAccountID": account_id}, game_version, build_secret)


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
        self.ws = connect(url, additional_headers={
            "PsyBuildID": str(build_id(game_version)), "PsyEnvironment": "Prod",
            "PsyToken": psy_token, "PsySessionID": session_id},
            user_agent_header=f"RL Win/{game_version} gzip", open_timeout=HTTP_TIMEOUT_S,
            ping_interval=None, compression=None, max_size=None, proxy=None)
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
                raise PsyNetError(f"{service}: {err.get('Type', '')}: {err.get('Message', '')}")
            return payload.get("Result") or {}


def match_history(account_id: str, access_token: str, display_name: str = "", skills: list | None = None,
                  override=None, auth_cache: dict | None = None, may_sign_in=None) -> list[dict]:
    """The signed-in player's PsyNet match history (20 matches / 30 days):
    [{guid, replay_url, start, playlist}], plus `player_name` (PsyNet's verified name) on each entry.
    When `skills` is a list, the same session also sends Skills/GetPlayerSkill v1 and appends one
    {playlist, mu, tier, division, matches, mmr} per playlist (mmr = round(Mu*20+100)); a skills failure leaves it
    empty (and sets `skills.error` when the list allows it), never losing the history.
    A version not in the build table (plus `override`) raises GameUpdated before any auth or WebSocket call.
    BACKPOST_FAKE_PSYNET=<json path> (replica) returns the file's entries/skills, or raises its "error"; no PsyNet.
    `auth_cache` (a dict the caller keeps for one close) holds the AuthPlayer answer: a later call skips the
    sign-in and opens the WebSocket with it; a refused WebSocket or request drops it and signs in again once.
    `may_sign_in()` (when given) is asked right before every AuthPlayer and every WebSocket request; False raises
    PsyNetError("Rocket League running") with nothing sent."""
    fake = os.environ.get("BACKPOST_FAKE_PSYNET")
    if fake:
        data = json.loads(Path(fake).read_text(encoding="utf-8"))
        if data.get("error"):
            raise PsyNetError(str(data["error"]))
        if skills is not None:
            skills.extend(data.get("skills") or [])
        return list(data.get("entries") or [])
    game_version = version(override=override)[0]
    entry = builds(override).get(game_version)
    if not entry:
        raise GameUpdated(game_version)
    def allowed():
        if may_sign_in is not None and not may_sign_in():
            raise PsyNetError("Rocket League running")

    def sign_in() -> dict:
        allowed()
        got = auth_player(access_token, account_id, display_name, game_version, entry[0], entry[1])
        if not (got.get("PerConURLv2") or got.get("PerConURL")):
            raise PsyNetError("AuthPlayer: no WebSocket URL")
        if auth_cache is not None:
            auth_cache.clear()
            auth_cache.update(got, _account=account_id, _version=game_version)
        return got

    def connect(a):
        allowed()
        return Rpc(a.get("PerConURLv2") or a.get("PerConURL"), a.get("PsyToken", ""), a.get("SessionID", ""),
                   game_version)

    cached = (auth_cache is not None and auth_cache.get("_account") == account_id
              and auth_cache.get("_version") == game_version and bool(auth_cache.get("PsyToken")))
    auth = dict(auth_cache) if cached else sign_in()
    rpc = None
    try:
        rpc = connect(auth)
        result = rpc.request("Matches/GetMatchHistory v1", {"PlayerID": f"Epic|{account_id}|0"})
    except Exception as exc:
        if rpc is not None:
            rpc.close()
        if not cached or str(exc) == "Rocket League running":
            if auth_cache is not None and str(exc) != "Rocket League running":
                auth_cache.clear()  # a failed fresh session is not kept
            raise
        auth = sign_in()  # the kept session was refused (expired): one fresh sign-in
        rpc = connect(auth)
        try:
            result = rpc.request("Matches/GetMatchHistory v1", {"PlayerID": f"Epic|{account_id}|0"})
        except Exception:
            rpc.close()
            auth_cache.clear()
            raise
    try:
        if skills is not None:
            try:
                reply = rpc.request("Skills/GetPlayerSkill v1", {"PlayerID": f"Epic|{account_id}|0"})
                found = []
                for entry in reply.get("Skills") or []:
                    mu = float(entry.get("Mu") or 0.0)
                    found.append({"playlist": int(entry.get("Playlist") or 0), "mu": mu,
                                  "tier": int(entry.get("Tier") or 0), "division": int(entry.get("Division") or 0),
                                  "matches": int(entry.get("MatchesPlayed") or 0), "mmr": round(mu * 20 + 100)})
                skills.extend(found)
            except Exception as exc:  # A connection-level failure too; the history is kept
                try:
                    skills.error = exc  # a list subclass from the caller carries it; a plain list cannot
                except AttributeError:  # silent: a plain list cannot carry the error
                    pass
    finally:
        rpc.close()
    out = []
    for entry in result.get("Matches") or []:
        match = entry.get("Match") or {}
        if not match.get("MatchGUID"):
            continue
        out.append({"guid": match["MatchGUID"], "replay_url": entry.get("ReplayUrl") or "",
                    "start": match.get("RecordStartTimestamp"), "playlist": match.get("Playlist"),
                    "player_name": auth.get("VerifiedPlayerName") or "", "match": match})  # The whole Match
    return out


# --- the match history kept in full (db psynet_matches) ---------------------------------------------------------------

def _num(value, kind=float):
    try:
        return None if value is None or isinstance(value, bool) else kind(value)
    except (TypeError, ValueError):  # silent: a field PsyNet left out or sent as text
        return None


def _mmr_of(mu) -> int | None:
    return None if mu is None else round(mu * 20 + 100)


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
    same match updates its row, first_seen stays) and commit; returns the count written. Never raises: a failure is
    one warn line and the history fetch goes on."""
    from backpost import timeutil
    try:
        rows = [r for r in (history_row(e, account) for e in entries or [] if isinstance(e, Mapping)) if r]
        if not rows:
            return 0
        now = timeutil.now_iso()
        cols = ", ".join(_HISTORY_COLS)
        marks = ", ".join("?" * len(_HISTORY_COLS))
        update = ", ".join(f"{c} = excluded.{c}" for c in _HISTORY_COLS[1:])
        con.executemany(f"INSERT INTO psynet_matches ({cols}, first_seen, last_seen) VALUES ({marks}, ?, ?) "
                        f"ON CONFLICT(match_key) DO UPDATE SET {update}, last_seen = excluded.last_seen",
                        [tuple(r[c] for c in _HISTORY_COLS) + (now, now) for r in rows])
        con.commit()
        return len(rows)
    except Exception as exc:
        warn("replays", exc, "match history store")
        try:
            con.rollback()
        except Exception:  # silent: the connection itself is gone
            pass
        return 0
