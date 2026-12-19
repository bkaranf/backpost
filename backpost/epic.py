"""Epic sign-in for the built-in replay fetch (a Python port of Rockpload's auth, Apache-2.0, Copyright 2026
LEX0RE, over dank/rlapi v0.1.27 egs.go, MIT, Copyright (c) 2025 dank; see THIRD_PARTY_NOTICES.md).

Device-code flow only (RFC 8628 against Epic's EOS OAuth with Rocket League's EOS client): Backpost never sees the
Epic password. The tokens live DPAPI-encrypted (current Windows user) in %LOCALAPPDATA%\\Backpost\\epic.tokens;
they are never logged and never written to config.yaml. The EOS access token is refreshed 15 min before expiry.

The engine's KeepAlive refreshes the tokens on a timer (refresh token below half of its life), so a sign-in
lives as long as the engine runs, not 8 h after the last replay fetch.

The long-lived sign-in through the Epic launcher client (the chain of Rockpload's
app/rocket_network/auth.go getValidToken l.215-259 and refreshEGSAccess l.350-395, over rlapi egs.go). The owner signs in
once in his own browser on Epic's login page (authorization code; Backpost never sees the password); the launcher
refresh token is stored beside the EOS tokens. When the EOS pair is dead (8 h) the launcher token is refreshed (stored at
once: it rotates), an exchange code is taken with it and new EOS tokens are minted. Only a rejected or expired launcher
refresh token (or no launcher token and a dead EOS pair) needs a new sign-in. A network error never signs out."""
from __future__ import annotations

import base64
import contextlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from backpost import brand
from backpost import dpapi, fsutil, logutil

# dank/rlapi v0.1.27 egs.go l.14-22
EGS_USER_AGENT = "UELauncher/11.0.1-14907503+++Portal+Release-Live Windows/10.0.19041.1.256.64bit"
EOS_DEPLOYMENT_ID = "da32ae9c12ae40e8a112c52e1f17f3ba"  # Rocket League
EOS_CLIENT_ID = "xyza7891p5D7s9R6Gm6moTHWGloerp7B"
EOS_SECRET = "Knh18du4NVlFs+3uQ+ZPpDCVto0WYf4yXP8+OcwVt1o"
EOS_TOKEN_URL = "https://api.epicgames.dev/epic/oauth/v2/token"
EOS_DEVICE_URL = "https://api.epicgames.dev/epic/oauth/v2/deviceAuthorization"
# The Epic launcher client (dank/rlapi egs.go l.16-18), its token endpoint (AuthenticateWithCode l.87 and
# AuthenticateWithRefreshToken l.96: POST, Basic launcher client, token_type=eg1) and the exchange code (GetExchangeCode
# l.151: GET with the launcher bearer token); ExchangeEOSToken l.186 is _eos_token(grant_type=exchange_code)
EGS_CLIENT_ID = "34a02cf8f4414e29b15921876da36f9a"
EGS_CLIENT_SECRET = "daafbccc737745039dffe53d94fc76cf"
EGS_OAUTH_HOST = "account-public-service-prod03.ol.epicgames.com"
EGS_TOKEN_URL = f"https://{EGS_OAUTH_HOST}/account/api/oauth/token"
EGS_EXCHANGE_URL = f"https://{EGS_OAUTH_HOST}/account/api/oauth/exchange"
# The browser login (rlapi egs.go GetAuthURL l.81-83; the same pages as Legendary utils/webview_login.py l.23-24): Epic's
# login page, then its redirect page shows {"authorizationCode": "<32 hex>", ...} for the launcher client
EGS_REDIRECT_URL = f"https://www.epicgames.com/id/api/redirect?clientId={EGS_CLIENT_ID}&responseType=code"
EGS_LOGIN_URL = "https://www.epicgames.com/id/login?redirectUrl=" + urllib.parse.quote(EGS_REDIRECT_URL, safe="")
EGS_ACCESS_MARGIN_S = 5 * 60  # a stored launcher access token with less left is refreshed before the exchange call
REFRESH_MARGIN_S = 15 * 60
TIMEOUT_S = 30.0
# Keep-alive: a check every KEEPALIVE_TICK_S of wall-clock time (and at engine start and after a wall-clock jump,
# a resume from sleep); the thread wakes every KEEPALIVE_WAKE_S to compare the wall clock. A refresh is due when less
# than half of the refresh token's life is left; the life is refresh_expires_at - refreshed_at of the stored file.
KEEPALIVE_TICK_S = 10 * 60
KEEPALIVE_WAKE_S = 60.0
KEEPALIVE_JUMP_S = 120.0  # a wall-clock step this much past the wake interval counts as a resume from sleep
KEEPALIVE_RETRY_S = (60, 120, 300, 600)  # the delay after the 1st, 2nd, 3rd, 4th+ failed refresh in a row
# Measured refresh token lifetime (8 h); used only while the file has no refreshed_at
DEFAULT_REFRESH_LIFE_S = 8 * 3600
_now = time.time  # the wall clock (tests replace it)

_lock = threading.RLock()
_device: dict | None = None  # the sign-in in progress: device_code, interval, expires (monotonic), next poll


class EpicError(Exception):
    """An Epic OAuth call failed (status and Epic's error code only; never a token)."""


def tokens_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / brand.STATE_FOLDER / "epic.tokens"


# ---------------------------------------------------------------- DPAPI
def _dpapi(data: bytes, protect: bool) -> bytes:
    """A thin alias over backpost.dpapi (kept for callers and tests that use it)."""
    return dpapi.protect(data) if protect else dpapi.unprotect(data)


# Leaf lock for _load_cache only (never held across I/O or network; lock order is always _lock -> _cache_lock)
_cache_lock = threading.Lock()
_load_cache: tuple[str, bytes, object, dict] | None = None


def _load() -> dict | None:
    global _load_cache
    path = tokens_path()
    try:
        raw = path.read_bytes()
    except OSError as exc:  # no readable tokens file: signed out (a missing file is the normal signed-out state)
        if not isinstance(exc, FileNotFoundError):
            logutil.warn("epic", exc, "tokens read", once="epic-tokens-read")
        with _cache_lock:
            _load_cache = None
        return None
    key_path = str(path)
    with _cache_lock:
        hit = _load_cache
        if hit is not None and hit[0] == key_path and hit[1] == raw and hit[2] is _dpapi:
            return dict(hit[3])
    try:
        data = json.loads(_dpapi(raw, protect=False).decode("utf-8"))
    except Exception as exc:  # unreadable (another Windows user, corrupt): treated as signed out; no token text
        logutil.warn("epic", exc, "tokens unreadable", once="epic-tokens-unreadable")
        return None
    if not (isinstance(data, dict) and data.get("refresh_token")):
        return None
    with _cache_lock:
        _load_cache = (key_path, raw, _dpapi, dict(data))
    return data


def _save(data: dict) -> None:
    """The app and the engine both save this file: a temp file of this process and thread, flushed to disk, then a
    replace retried while the other process has the file open for its read (a lost save after a refresh loses the
    rotated refresh token). A replace still refused after the retries raises."""
    global _load_cache
    path = tokens_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = fsutil.temp_path(path)
    protected = _dpapi(json.dumps(data).encode("utf-8"), protect=True)
    try:
        with tmp.open("wb") as fh:
            fh.write(protected)
            fh.flush()
            os.fsync(fh.fileno())
        fsutil.replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    with _cache_lock:
        _load_cache = (str(path), protected, _dpapi, dict(data)) if data.get("refresh_token") else None
    _sweep_stale_temps(path)


STALE_TEMP_S = 600  # a save's temp lives for seconds at most: one this old is left by a save killed before its replace


def _sweep_stale_temps(path: Path) -> None:
    """Remove the temps that saves killed between their write and their replace left (this per-process name, and the
    one shared name of older versions). A temp younger than STALE_TEMP_S may be another process's save now: kept."""
    cutoff = time.time() - STALE_TEMP_S  # the file clock, never _now
    for old in (path.with_name(path.name + ".tmp"), *path.parent.glob(f"{path.name}.*.tmp")):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink()
        except OSError as exc:  # a missing temp (none, or another save removed it first) is the normal case
            if not isinstance(exc, FileNotFoundError):
                logutil.warn("epic", exc, "old tokens temp not removed", once="epic-tokens-temp")


# ---------------------------------------------------------------- HTTP
def _post(url: str, form: dict, basic: bool = True) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode(), method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("User-Agent", EGS_USER_AGENT)
    if basic:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{EOS_CLIENT_ID}:{EOS_SECRET}".encode()).decode())
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            status, body = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read()
    try:
        data = json.loads(body.decode("utf-8") or "{}")
    except ValueError:  # silent: parse fallback: a non-JSON body reads as empty
        data = {}
    return status, data if isinstance(data, dict) else {}


def _error_code(data: dict) -> str:
    return str(data.get("errorCode") or data.get("error") or "")


def _eos_token(params: dict) -> tuple[int, dict]:
    form = dict(params)
    form["deployment_id"] = EOS_DEPLOYMENT_ID
    form["scope"] = "basic_profile"
    fake = os.environ.get("BACKPOST_FAKE_EPIC") if os.environ.get("BACKPOST_REPLICA") == "1" else None
    if fake:  # The replica sandbox only (tools/replica.py launch.cmd); never the network
        return _fake_eos_token(fake, form.get("grant_type"))
    return _post(EOS_TOKEN_URL, form)


def _fake_eos_token(path: str, grant: str | None, endpoint: str | None = None) -> tuple[int, dict]:
    """The replica world's token answer from the file `path` ({"status": int, "body": {...}}; the launcher
    endpoint's answer under "launcher", the exchange code's under "exchange", each {"status", "body"}); every call is
    appended to `<path>.calls` as its grant type and time (plus "endpoint" for a launcher or exchange call; never
    a token). No file or no answer for that endpoint: 503, no network."""
    try:
        entry = {"t": time.time(), "grant_type": grant}
        if endpoint:
            entry["endpoint"] = endpoint
        with open(path + ".calls", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if endpoint:
            data = data.get(endpoint) or {}
        return int(data.get("status", 503)), dict(data.get("body") or {})
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        logutil.warn("epic._fake_eos_token", exc, "replica token file unreadable: 503")
        return 503, {}


def _replica_fake() -> str | None:
    return os.environ.get("BACKPOST_FAKE_EPIC") if os.environ.get("BACKPOST_REPLICA") == "1" else None


def _egs_http(method: str, url: str, form: dict | None, auth: str) -> tuple[int, dict]:
    """One launcher-endpoint call (rlapi egs.go requestToken / GetExchangeCode): (status, JSON body)."""
    data = urllib.parse.urlencode(form).encode() if form is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if form is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("User-Agent", EGS_USER_AGENT)
    req.add_header("Authorization", auth)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            status, body = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, body = exc.code, exc.read()
    try:
        out = json.loads(body.decode("utf-8") or "{}")
    except ValueError as exc:
        logutil.warn("epic", exc, "launcher answer is not JSON", once="epic-egs-json")
        out = {}
    return status, out if isinstance(out, dict) else {}


def _egs_token(params: dict) -> tuple[int, dict]:
    """The launcher token endpoint (rlapi egs.go l.87-104): grant authorization_code or refresh_token, token_type eg1."""
    form = dict(params)
    form["token_type"] = "eg1"
    fake = _replica_fake()
    if fake:  # The replica sandbox only; never the network
        return _fake_eos_token(fake, form.get("grant_type"), "launcher")
    basic = base64.b64encode(f"{EGS_CLIENT_ID}:{EGS_CLIENT_SECRET}".encode()).decode()
    return _egs_http("POST", EGS_TOKEN_URL, form, "Basic " + basic)


def _egs_exchange(access_token: str) -> tuple[int, dict]:
    """An exchange code from the launcher access token (rlapi egs.go GetExchangeCode l.151): {"code": ...}."""
    fake = _replica_fake()
    if fake:
        return _fake_eos_token(fake, "exchange", "exchange")
    return _egs_http("GET", EGS_EXCHANGE_URL, None, "bearer " + access_token)


def _display_name(tok: dict) -> str:
    """The Epic display name from the id_token claims when present (display only, not verified)."""
    for key in ("displayName", "display_name"):
        if tok.get(key):
            return str(tok[key])
    idt = tok.get("id_token")
    if isinstance(idt, str) and idt.count(".") == 2:
        try:
            part = idt.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            for key in ("preferred_username", "dn", "name"):
                if claims.get(key):
                    return str(claims[key])
        except Exception:  # silent: parse fallback: a token without readable claims has no display name
            pass
    return ""


EGS_KEYS = ("egs_access_token", "egs_expires_at", "egs_refresh_token", "egs_refresh_expires_at", "egs_refreshed_at",
            "egs_refresh_life_s")


def _store(tok: dict, previous: dict | None = None, *, new_sign_in: bool | None = None) -> dict:
    """Save an EOS token answer. previous None (or new_sign_in) = a new sign-in: first_sign_in_at is now (kept
    through every refresh, so the log shows how long one sign-in lasts). refreshed_at = when refresh_expires_at was
    set. The launcher keys (EGS_KEYS) of `previous` are kept."""
    now = _now()
    new_sign_in = previous is None if new_sign_in is None else new_sign_in
    previous = previous or {}
    fresh_refresh = bool(tok.get("refresh_expires_in"))
    data = {"account_id": tok.get("account_id") or previous.get("account_id", ""),
            "display_name": _display_name(tok) or previous.get("display_name", ""),
            "access_token": tok.get("access_token", ""),
            "expires_at": now + float(tok.get("expires_in") or 0),
            "refresh_token": tok.get("refresh_token") or previous.get("refresh_token", ""),
            "refresh_expires_at": (now + float(tok["refresh_expires_in"])) if fresh_refresh
            else previous.get("refresh_expires_at"),
            "refreshed_at": now if fresh_refresh else previous.get("refreshed_at"),
            "first_sign_in_at": now if new_sign_in else previous.get("first_sign_in_at")}
    data.update({k: previous[k] for k in EGS_KEYS if previous.get(k) is not None})
    _save(data)
    return data


def _egs_fields(tok: dict, now: float) -> dict:
    """The launcher keys from a launcher token answer. refresh_expires (seconds) is Epic's stated life of the launcher
    refresh token (logged on every refresh); refresh_expires_at (ISO) is not read."""
    life = tok.get("refresh_expires")
    try:
        life = float(life) if life is not None else None
    except (TypeError, ValueError) as exc:
        logutil.warn("epic", exc, "launcher refresh_expires unreadable", once="epic-egs-life")
        life = None
    return {"egs_access_token": tok.get("access_token", ""),
            "egs_expires_at": now + float(tok.get("expires_in") or 0),
            "egs_refresh_token": tok.get("refresh_token", ""),
            "egs_refresh_expires_at": now + life if life else None,
            "egs_refreshed_at": now, "egs_refresh_life_s": life}


def _store_egs(tok: dict, data: dict) -> dict:
    """Save a launcher token answer into `data` at once (the launcher refresh token rotates on every refresh)."""
    new = dict(data)
    new.update(_egs_fields(tok, _now()))
    new.pop("needs_sign_in", None)
    _save(new)
    return new


def parse_auth_code(text) -> str | None:
    """The authorization code from what the user pasted: the bare 32-character code, or the JSON text of Epic's
    redirect page ({"redirectUrl": ..., "authorizationCode": "<code>", ...}); None for anything else."""
    if not isinstance(text, str):
        return None
    text = text.strip().strip("'\"` \t\r\n")
    if len(text) > 4096:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{32}", text):
        return text
    found = re.search(r'"authorizationCode"\s*:\s*"([0-9a-fA-F]{32})"', text)
    return found.group(1) if found else None


# ---------------------------------------------------------------- public
def start_sign_in() -> dict:
    """Begin a device-code sign-in: {user_code, verification_uri_complete, expires_in}. The owner approves the code
    in the browser; poll_sign_in() then finishes it."""
    global _device
    status, data = _post(EOS_DEVICE_URL, {"client_id": EOS_CLIENT_ID}, basic=False)
    if status != 200 or not data.get("device_code"):
        raise EpicError(f"device authorization failed: HTTP {status} {_error_code(data)}".strip())
    expires_in = int(data.get("expires_in") or 600)
    interval = max(1, int(data.get("interval") or 5))
    with _lock:
        _device = {"device_code": data["device_code"], "interval": interval,
                   "expires": time.monotonic() + expires_in, "next": time.monotonic() + interval}
    uri = data.get("verification_uri_complete") or data.get("verification_uri") or ""
    return {"user_code": data.get("user_code", ""), "verification_uri_complete": uri, "expires_in": expires_in}


def poll_sign_in() -> dict:
    """One poll of the sign-in in progress (at most once per Epic's interval):
    {"status": "pending" | "done" | "expired" | "none" | "error", ...}; done stores the tokens."""
    global _device
    with _lock:
        dev = dict(_device) if _device else None
    if dev is None:
        return {"status": "none"}
    now = time.monotonic()
    if now >= dev["expires"]:
        with _lock:
            _device = None
        return {"status": "expired"}
    if now < dev["next"]:
        return {"status": "pending"}
    with _lock:
        if _device:
            _device["next"] = now + dev["interval"]
    status, data = _eos_token({"grant_type": "device_code", "device_code": dev["device_code"]})
    if status == 200 and data.get("access_token"):
        with _lock:
            _device = None
            stored = _store(data)
        return {"status": "done", "display_name": stored["display_name"] or stored["account_id"]}
    code = _error_code(data)
    if "slow_down" in code:
        with _lock:
            if _device:
                _device["interval"] += 5
                _device["next"] = now + _device["interval"]
    if "pending" in code or "slow_down" in code:
        return {"status": "pending"}
    if "expired" in code:
        with _lock:
            _device = None
        return {"status": "expired"}
    return {"status": "error", "message": f"HTTP {status} {code}".strip()}


def cancel_sign_in() -> None:
    global _device
    with _lock:
        _device = None


def _eos_dead(data: dict) -> bool:
    """The EOS pair cannot be refreshed: Epic rejected its refresh token (needs_sign_in, or eos_refresh_dead while a
    launcher token can restore it) or refresh_expires_at has passed."""
    if data.get("needs_sign_in") or data.get("eos_refresh_dead"):
        return True
    rexp = data.get("refresh_expires_at")
    try:
        return rexp is not None and float(rexp) <= _now()
    except (TypeError, ValueError):  # silent: parse fallback: no readable expiry
        return False


def _egs_usable(data: dict) -> bool:
    """A launcher refresh token is stored, not rejected (needs_sign_in) and not past its stated expiry."""
    if data.get("needs_sign_in") or not data.get("egs_refresh_token"):
        return False
    rexp = _num(data, "egs_refresh_expires_at")
    return rexp is None or rexp > _now()


def _expired(data: dict) -> bool:
    """The sign-in needs the user again: the EOS pair is dead and no usable launcher token can restore it (a live
    launcher refresh token keeps signed_in() and account() signed in while the EOS pair is dead)."""
    return _eos_dead(data) and not _egs_usable(data)


def signed_in() -> bool:
    """Usable tokens exist on disk (no network): False while the sign-in has expired (sign in again)."""
    data = _load()
    return data is not None and not _expired(data)


def account() -> dict | None:
    """{account_id, display_name[, needs_sign_in]} of the stored sign-in, no network; None when signed out.
    needs_sign_in True: the name is kept but Epic needs a new sign-in."""
    data = _load()
    if data is None:
        return None
    out = {"account_id": data.get("account_id", ""), "display_name": data.get("display_name", "")}
    if _expired(data):
        out["needs_sign_in"] = True
    return out


def _mark_needs_sign_in(data: dict) -> None:
    """Persist needs_sign_in=true, keeping account_id and display_name. Caller holds _lock."""
    if not data.get("needs_sign_in"):
        data = dict(data)
        data["needs_sign_in"] = True
        _save(data)


def set_display_name(name: str) -> None:
    """Remember the PsyNet-verified player name for Settings (display only)."""
    if not name:
        return
    with _lock:
        data = _load()
        if data is not None and data.get("display_name") != name:
            data["display_name"] = name
            _save(data)


def _pick(data: dict) -> dict:
    return {k: data.get(k, "") for k in ("account_id", "access_token", "display_name")}


def session(_depth: int = 0) -> dict | None:
    """{account_id, access_token, display_name} with an access token valid for at least 15 min (refreshed when
    needed); None when signed out or the sign-in needs the user again. Network errors raise (the sign-in is kept).
    Order: a valid EOS access token; the EOS refresh; when the EOS pair is dead or rejected and a usable launcher
    refresh token is stored: the launcher chain (_restore)."""
    with _lock:
        data = _load()
        if data is None:
            return None
        if _expired(data):  # The name stays, Settings asks for a new sign-in
            if data.get("needs_sign_in"):  # Epic refused it before: no call
                return None
            # Only the wall clock says the sign-in ran out, and a clock set ahead is wrong: one refresh asks Epic.
            # Only Epic's refusal saves needs_sign_in; a network error raises and keeps the sign-in.
            outcome, new, status, code = _past_expiry(data)
            if outcome == "ok":
                return _pick(new)
            if outcome == "rotated":
                return session(_depth + 1) if _depth < 2 else None
            if outcome == "rejected":
                return None
            raise EpicError(f"sign-in check failed: HTTP {status} {code}".strip())
        if (not _eos_dead(data) and float(data.get("expires_at") or 0) - _now() > REFRESH_MARGIN_S
                and data.get("access_token")):
            return _pick(data)
        if not _eos_dead(data):
            outcome, new, status, code = _refresh(data)
            if outcome == "ok":
                return _pick(new)
            if outcome == "rotated":
                return session(_depth + 1) if _depth < 2 else _pick(new)
            if outcome == "rejected":
                return None
            if outcome == "failed":
                raise EpicError(f"token refresh failed: HTTP {status} {code}".strip())
            data = new  # "eos_dead": the launcher chain restores it
        outcome, new, status, code = _restore(data, "fetch")
        if outcome == "ok":
            return _pick(new)
        if outcome == "rotated":
            return session(_depth + 1) if _depth < 2 else None
        if outcome == "rejected":
            return None
        raise EpicError(f"sign-in restore failed: HTTP {status} {code}".strip())


def _refresh(data: dict) -> tuple[str, dict | None, int, str]:
    """One refresh_token grant for the stored `data`; the caller holds _lock. (outcome, data now, HTTP status, Epic's
    error code): "ok" (stored), "rotated" (Epic said 400/401 but another Backpost process had already refreshed and
    rotated the file: its data), "eos_dead" (Epic said 400/401 and a usable launcher token can restore the pair:
    eos_refresh_dead persisted, its data), "rejected" (needs_sign_in persisted), "failed" (any other answer: the
    sign-in is kept). A network error or timeout raises (the sign-in is kept)."""
    status, tok = _eos_token({"grant_type": "refresh_token", "refresh_token": data["refresh_token"]})
    if status == 200 and tok.get("access_token"):
        return "ok", _store(tok, data), status, ""
    code = _error_code(tok)
    if status in (400, 401):
        fresh = _load()  # another Backpost process may have refreshed (and rotated) it meanwhile
        if fresh is not None and fresh.get("refresh_token") != data.get("refresh_token"):
            return "rotated", fresh, status, code
        if _egs_usable(data):
            dead = dict(data)
            dead["eos_refresh_dead"] = True
            _save(dead)
            return "eos_dead", dead, status, code
        _mark_needs_sign_in(data)
        return "rejected", None, status, code
    return "failed", None, status, code


def _egs_refresh(data: dict, reason: str) -> tuple[str, dict | None, int, str]:
    """One launcher refresh (rlapi egs.go AuthenticateWithRefreshToken l.96); the caller holds _lock. The rotated
    launcher refresh token is stored at once. Outcomes as _refresh: "ok", "rotated" (another process had rotated it:
    its data), "rejected" (needs_sign_in persisted), "failed". One log line per refresh with Epic's stated lifetime of
    the launcher refresh token and the age of the sign-in. A network error raises."""
    now = _now()
    before = _hours(_left(data, "egs_refresh_expires_at", now))
    status, tok = _egs_token({"grant_type": "refresh_token", "refresh_token": data["egs_refresh_token"]})
    if status == 200 and tok.get("access_token") and tok.get("refresh_token"):
        new = _store_egs(tok, data)
        life = new.get("egs_refresh_life_s")
        logutil.emit(f"epic: launcher token refreshed ({reason}); Epic states the launcher refresh token lives "
                     f"{'unknown' if life is None else f'{life:.0f} s'} ({_hours(life)}); launcher refresh token "
                     f"left before {before}, after {_hours(_left(new, 'egs_refresh_expires_at', _now()))}; "
                     f"{_age(new, _now())}")
        return "ok", new, status, ""
    code = _error_code(tok)
    if status in (400, 401):
        fresh = _load()  # another Backpost process may have rotated the launcher token meanwhile
        if fresh is not None and fresh.get("egs_refresh_token") != data.get("egs_refresh_token"):
            return "rotated", fresh, status, code
        _mark_needs_sign_in(data)
        logutil.emit(f"epic: launcher token refused by Epic (HTTP {status} {code}) ({reason}); launcher refresh token "
                     f"left {before}; {_age(data, now)}; sign in again in Settings")
        return "rejected", None, status, code
    return "failed", None, status, code


def _mint_eos(data: dict, *, new_sign_in: bool = False) -> tuple[str, dict | None, int, str]:
    """An exchange code with the launcher access token, then new EOS tokens with it (rlapi egs.go GetExchangeCode
    l.151, ExchangeEOSToken l.186), stored with the launcher keys of `data`. "ok" or "failed" (or "auth": the launcher
    access token was refused, refresh it first). A network error raises."""
    status, ex = _egs_exchange(str(data.get("egs_access_token") or ""))
    if status != 200 or not ex.get("code"):
        return ("auth" if status in (400, 401) else "failed"), None, status, _error_code(ex)
    status, tok = _eos_token({"grant_type": "exchange_code", "exchange_code": ex["code"]})
    if status != 200 or not tok.get("access_token"):
        return "failed", None, status, _error_code(tok)
    return "ok", _store(tok, data, new_sign_in=new_sign_in), status, ""


RL_RUNNING_CODE = "postponed: Rocket League runs"


def _rl_running() -> bool:
    """Rocket League runs, or that is unknown (opener.rl_up_or_unknown: unknown counts as running). A fresh
    process snapshot (a token refresh guard), never the shared poll answer. Never raises."""
    from backpost import opener
    with opener.fresh_checks():
        return bool(opener.rl_up_or_unknown())


def _past_expiry(data: dict) -> tuple[str, dict | None, int, str]:
    """The stored sign-in looks expired by the wall clock (not refused by Epic). One refresh asks Epic: the
    launcher chain when a launcher refresh token is stored, else the EOS refresh. Outcomes as _restore; "rejected"
    only from Epic's 400/401 answer, or when no refresh token is stored at all. The caller holds _lock. A network
    error raises."""
    if data.get("egs_refresh_token"):
        return _restore(data, "expiry check", clock=False)
    if data.get("refresh_token") and not data.get("eos_refresh_dead"):
        outcome, new, status, code = _refresh(data)
        return ("failed" if outcome == "eos_dead" else outcome), new, status, code
    _mark_needs_sign_in(data)
    return "rejected", None, 0, ""


def _restore(data: dict, reason: str, *, clock: bool = True) -> tuple[str, dict | None, int, str]:
    """The launcher chain for a dead EOS pair (Rockpload auth.go refreshEGSAccess l.350-395); the caller holds _lock.
    The launcher access token is refreshed when it has less than EGS_ACCESS_MARGIN_S left or Epic refuses it at the
    exchange call. Outcomes: "ok" (new EOS pair stored), "rotated", "rejected" (needs_sign_in), "failed" (kept).
    Postponed ("failed", RL_RUNNING_CODE, nothing sent) while Rocket League runs or that is unknown: a new
    session is not started under the game's client. clock=False: a launcher token past its stated expiry by the wall
    clock is still tried (Epic decides). A network error raises."""
    if _rl_running():
        return "failed", None, 0, RL_RUNNING_CODE
    usable = _egs_usable(data) if clock else bool(data.get("egs_refresh_token") and not data.get("needs_sign_in"))
    if not usable:
        _mark_needs_sign_in(data)
        return "rejected", None, 0, ""
    refreshed = False
    if (_num(data, "egs_expires_at") or 0) - _now() <= EGS_ACCESS_MARGIN_S or not data.get("egs_access_token"):
        outcome, new, status, code = _egs_refresh(data, reason)
        if outcome != "ok":
            return outcome, new, status, code
        data, refreshed = new, True
    outcome, new, status, code = _mint_eos(data)
    if outcome == "auth" and not refreshed:
        outcome, new, status, code = _egs_refresh(data, reason)
        if outcome != "ok":
            return outcome, new, status, code
        outcome, new, status, code = _mint_eos(new)
    if outcome == "ok":
        logutil.emit(f"epic: sign-in restored through the launcher token ({reason}); after: {_times(new, _now())}; "
                     f"{_age(new, _now())}")
        return "ok", new, status, code
    return "failed", None, status, code


def sign_in_with_code(text) -> dict:
    """Finish the browser sign-in with the authorization code the user pasted (bare code or the redirect page's
    JSON): the launcher token (rlapi egs.go AuthenticateWithCode l.87), then new EOS tokens through the exchange code.
    {"status": "done", "display_name"} or {"status": "error", "message", "fallback"}: fallback True when the launcher
    route itself failed (the page offers the device-code sign-in). Never logs the code or a token."""
    code = parse_auth_code(text)
    if code is None:
        return {"status": "error", "message": "That is not a sign-in code. Copy the whole text from the Epic page.",
                "fallback": False}
    try:
        status, tok = _egs_token({"grant_type": "authorization_code", "code": code})
    except Exception as exc:
        logutil.warn("epic", exc, "browser sign-in: launcher token call failed")
        return {"status": "error", "message": "Could not reach Epic. Check the connection and try again.",
                "fallback": True}
    if status != 200 or not tok.get("access_token") or not tok.get("refresh_token"):
        logutil.emit(f"epic: browser sign-in refused by Epic (HTTP {status} {_error_code(tok)})")
        return {"status": "error", "message": "Epic did not accept the code. Get a new code and try again.",
                "fallback": True}
    with _lock:
        now = _now()
        base = {"account_id": tok.get("account_id", ""), "display_name": _display_name(tok)}
        base.update(_egs_fields(tok, now))
        try:
            outcome, new, status, err = _mint_eos(base, new_sign_in=True)
        except Exception as exc:
            logutil.warn("epic", exc, "browser sign-in: EOS token call failed")
            return {"status": "error", "message": "Could not reach Epic. Check the connection and try again.",
                    "fallback": True}
        if outcome != "ok":
            logutil.emit(f"epic: browser sign-in: EOS token refused (HTTP {status} {err})")
            return {"status": "error", "message": "Epic sign-in failed. Try again or use the other way to sign in.",
                    "fallback": True}
        life = new.get("egs_refresh_life_s")
        logutil.emit(f"epic: signed in through the browser; Epic states the launcher refresh token lives "
                     f"{'unknown' if life is None else f'{life:.0f} s'} ({_hours(life)}); {_times(new, _now())}")
    cancel_sign_in()
    return {"status": "done", "display_name": new.get("display_name") or new.get("account_id", "")}


# ---------------------------------------------------------------- keep-alive
def _num(data: dict, key: str) -> float | None:
    try:
        value = data.get(key)
        return None if value is None else float(value)
    except (TypeError, ValueError) as exc:
        logutil.warn("epic", exc, f"stored {key} unreadable", once=f"epic-num-{key}")
        return None


def refresh_due(data: dict, now: float, prefix: str = "") -> tuple[bool, float]:
    """(a keep-alive refresh is due, the refresh token's life used): due when less than half of the life is left.
    The life is refresh_expires_at - refreshed_at; DEFAULT_REFRESH_LIFE_S while refreshed_at is not stored yet
    (a file from before the launcher sign-in). No refresh_expires_at: never due (Epic gave no expiry to keep ahead of).
    prefix "egs_": the same rule for the launcher refresh token (egs_refresh_expires_at - egs_refreshed_at)."""
    rexp = _num(data, prefix + "refresh_expires_at")
    if rexp is None:
        return False, 0.0
    since = _num(data, prefix + "refreshed_at")
    life = rexp - since if since is not None and rexp > since else float(DEFAULT_REFRESH_LIFE_S)
    return rexp - now < life / 2.0, life


def _hours(seconds: float | None) -> str:
    return "unknown" if seconds is None else f"{seconds / 3600.0:.2f} h"


def _left(data: dict, key: str, now: float) -> float | None:
    value = _num(data, key)
    return None if value is None else value - now


def _times(data: dict, now: float) -> str:
    """Time left on the tokens (never a token or a part of one); the launcher refresh token when one is stored."""
    out = (f"refresh token left {_hours(_left(data, 'refresh_expires_at', now))}, "
           f"access token left {_hours(_left(data, 'expires_at', now))}")
    if data.get("egs_refresh_token"):
        out += f", launcher refresh token left {_hours(_left(data, 'egs_refresh_expires_at', now))}"
    return out


def _age(data: dict, now: float) -> str:
    first = _num(data, "first_sign_in_at")
    return "sign-in age unknown (an older sign-in)" if first is None else f"sign-in age {_hours(now - first)}"


@contextlib.contextmanager
def _refresh_lock():
    """A non-blocking lock across Backpost processes (msvcrt byte lock on epic.tokens.lock; Windows frees it when
    the process ends). Yields False when another process holds it now; True when held, or when the lock file
    cannot be used (logged; the in-process _lock and _refresh's re-read still cover the rotation)."""
    path = tokens_path().with_name("epic.tokens.lock")
    try:
        import msvcrt
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+b")
    except (ImportError, OSError) as exc:
        logutil.warn("epic", exc, "keep-alive lock file not used", once="epic-keepalive-lockfile")
        yield True
        return
    try:
        busy: OSError | None = None
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            busy = exc  # another process holds the byte: it is refreshing now (the caller logs the skip)
        if busy is not None:
            yield False
            return
        try:
            yield True
        finally:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError as exc:
                logutil.warn("epic", exc, "keep-alive lock release", once="epic-keepalive-unlock")
    finally:
        fh.close()


def keep_alive_once(reason: str = "tick") -> str:
    """One keep-alive check (no network unless a refresh is due). Returns "none" (signed out or needs a sign-in),
    "fresh" (no refresh due), "busy" (another process holds the refresh lock), "refreshed", "rotated" (another
    process had refreshed: taken over), "rejected" (Epic refused: needs_sign_in), "failed" (network error, timeout,
    5xx or another answer: the sign-in is kept, retried later). One log line per refresh and per failure."""
    with _lock:
        now = _now()
        data = _load()
        if data is None or _expired(data):
            return "none"
        if not _eos_due(data, now) and not _egs_due(data, now):
            return "fresh"
        with _refresh_lock() as held:
            if not held:
                logutil.emit(f"epic: keep-alive skipped ({reason}): another {brand.NAME} process is refreshing; "
                             f"{_times(data, now)}")
                return "busy"
            data = _load()  # re-read under the cross-process lock: the other process may have refreshed already
            if data is None or _expired(data):
                return "none"
            results = []
            if _eos_due(data, now):
                outcome, new = _keep_eos(data, reason)
                results.append(outcome)
                data = new if new is not None else data
            if "rejected" not in results and _egs_due(data, _now()):
                results.append(_keep_egs(data, reason))
            for worst in ("rejected", "failed", "refreshed", "rotated"):
                if worst in results:
                    return worst
            return "fresh"


def _eos_due(data: dict, now: float) -> bool:
    """The EOS pair needs work: dead (restored through the launcher token) or below half of its refresh life."""
    return _eos_dead(data) or refresh_due(data, now)[0]


def _egs_due(data: dict, now: float) -> bool:
    """A usable launcher refresh token below half of its life."""
    return _egs_usable(data) and refresh_due(data, now, "egs_")[0]


def _keep_eos(data: dict, reason: str) -> tuple[str, dict | None]:
    """The keep-alive's EOS step: the EOS refresh, or the launcher chain when the pair is dead or Epic rejects it.
    (outcome, data now or None); one log line per refresh and per failure."""
    now = _now()
    before = _times(data, now)
    chain = _eos_dead(data)
    try:
        if chain:
            outcome, new, status, code = _restore(data, reason)
        else:
            outcome, new, status, code = _refresh(data)
            if outcome == "eos_dead":
                chain = True
                outcome, new, status, code = _restore(new, reason)
    except Exception as exc:  # a network error or timeout keeps the sign-in
        logutil.warn("epic", exc, f"keep-alive refresh failed ({reason}); {before}; sign-in kept, retry later")
        return "failed", None
    after_now = _now()
    if outcome == "ok":
        if not chain:  # _restore logs its own line
            logutil.emit(f"epic: keep-alive refreshed ({reason}); before: {before}; "
                         f"after: {_times(new, after_now)}; {_age(new, after_now)}")
        return "refreshed", new
    if outcome == "rotated":
        logutil.emit(f"epic: keep-alive took over a refresh by another {brand.NAME} process ({reason}); "
                     f"after: {_times(new, after_now)}; {_age(new, after_now)}")
        return "rotated", new
    if outcome == "rejected":
        if not chain:  # _egs_refresh logs a refused launcher token itself
            logutil.emit(f"epic: keep-alive refresh refused by Epic (HTTP {status} {code}) ({reason}); "
                         f"{before}; {_age(data, after_now)}; sign in again in Settings")
        return "rejected", None
    logutil.emit(f"epic: keep-alive {'restore' if chain else 'refresh'} failed (HTTP {status} {code}) ({reason}); "
                 f"{before}; sign-in kept, retry later")
    return "failed", None


def _keep_egs(data: dict, reason: str) -> str:
    """The keep-alive's launcher step: refresh the launcher token before half of its life is gone."""
    before = _times(data, _now())
    try:
        outcome, new, status, code = _egs_refresh(data, reason)
    except Exception as exc:
        logutil.warn("epic", exc, f"keep-alive launcher refresh failed ({reason}); {before}; sign-in kept, retry later")
        return "failed"
    if outcome == "ok":
        return "refreshed"
    if outcome == "rotated":
        logutil.emit(f"epic: keep-alive took over a launcher refresh by another {brand.NAME} process ({reason}); "
                     f"after: {_times(new, _now())}")
        return "rotated"
    if outcome == "rejected":
        return "rejected"
    logutil.emit(f"epic: keep-alive launcher refresh failed (HTTP {status} {code}) ({reason}); {before}; "
                 "sign-in kept, retry later")
    return "failed"


class KeepAlive:
    """The engine's Epic keep-alive thread. tick() is one wake: a check runs at the first wake (engine start),
    when the wall clock reaches the next check, and at once after a wall-clock jump (a resume from sleep). A failed
    or busy check is retried after KEEPALIVE_RETRY_S (growing); else after KEEPALIVE_TICK_S. stop() ends it."""

    def __init__(self, wake_s: float = KEEPALIVE_WAKE_S):
        self.wake_s = float(wake_s)
        self.next_check: float | None = None  # wall clock; None = not checked yet (engine start)
        self.last_wall: float | None = None
        self.fails = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> str | None:
        """One wake; the check's outcome, or None when no check was due."""
        now = _now()
        woke = self.last_wall is not None and (now - self.last_wall > self.wake_s + KEEPALIVE_JUMP_S
                                               or now < self.last_wall)
        self.last_wall = now
        if self.next_check is not None and not woke and now < self.next_check:
            return None
        reason = "start" if self.next_check is None else ("wake" if woke else "tick")
        outcome = keep_alive_once(reason)
        if outcome in ("failed", "busy"):
            self.fails += 1
            delay = KEEPALIVE_RETRY_S[min(self.fails, len(KEEPALIVE_RETRY_S)) - 1]
        else:
            self.fails = 0
            delay = KEEPALIVE_TICK_S
        self.next_check = _now() + delay
        return outcome

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                logutil.warn("epic", exc, "keep-alive tick", once="epic-keepalive-tick")
            self._stop.wait(self.wake_s)

    def start(self) -> "KeepAlive":
        self._thread = threading.Thread(target=self._run, name="backpost-epic-keepalive", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)


def _sign_out_mark_path() -> Path:
    return tokens_path().with_name("epic.signed_out")


def signed_out_at() -> datetime | None:
    """When the last explicit sign_out() ran (UTC; the mark beside the tokens holds only that time), until
    clear_sign_out_mark(); None with no mark. A mark whose time cannot be read counts as now."""
    path = _sign_out_mark_path()
    try:
        if not path.is_file():  # No sign-out waits (the normal state)
            return None
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        logutil.warn("epic", exc, "sign-out mark read", once="epic-sign-out-read")
        return None
    try:
        when = datetime.fromisoformat(text)
    except ValueError as exc:  # An unreadable time counts as now, so every earlier mark goes
        logutil.warn("epic", exc, "sign-out mark time", once="epic-sign-out-time")
        return datetime.fromtimestamp(_now(), timezone.utc)
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


def clear_sign_out_mark() -> None:
    """Remove the sign-out mark once the marks it clears are gone."""
    try:
        _sign_out_mark_path().unlink(missing_ok=True)
    except OSError as exc:
        logutil.warn("epic", exc, "sign-out mark remove", once="epic-sign-out-clear")


def sign_out() -> None:
    """Forget the tokens (and any sign-in in progress)."""
    global _load_cache
    cancel_sign_in()
    with _lock:
        try:
            tokens_path().unlink()
        except FileNotFoundError:  # silent: already signed out
            pass
        with _cache_lock:
            _load_cache = None
        mark = _sign_out_mark_path()
        try:  # The engine drops the replay marks set up to this time (a sign-in that only ran out keeps them)
            mark.parent.mkdir(parents=True, exist_ok=True)
            mark.write_text(datetime.fromtimestamp(_now(), timezone.utc).isoformat(), encoding="utf-8")
        except OSError as exc:
            logutil.warn("epic", exc, "sign-out mark write", once="epic-sign-out-mark")
