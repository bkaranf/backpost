"""Share ranked replays: after the player's yes in Settings, the engine sends each new ranked replay to
ballchasing.com, where it is public. Off is the default, and Off means that the file below does not exist.

replay-share.dat in the state folder holds the whole yes: the player's own upload key, the time of the yes, the matches
sent since and what the row in Settings shows. It is encrypted with Windows DPAPI for the Windows user. The app writes it
at the yes and deletes it at Off; the engine alone sends, and its changes land only while the same yes still stands
(the `id`). backup.py copies named settings and system_facts.py lists named files, so neither one takes this file.

A replay goes only when its own header says so: a ranked playlist, an online match and a match start after the yes.
Requests go only while Rocket League is closed; an upload that runs when the game starts stops at the next piece."""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from backpost import brand, db, dpapi, epic, frozen, fsutil, live, lock, logutil, opener, replay, timeutil, tls
from backpost.constants import ONLINE_MATCH_TYPE

SITE = "ballchasing.com"
API = f"https://{SITE}/api"
KEY_PAGE = f"https://{SITE}/upload"
FILE = "replay-share.dat"
LOCK_FILE = "replay-share.lock"
LOCK_WAIT_S = 10.0  # a holder keeps the lock for one read or one save (fsutil.replace_with_retry: about 1 s at most)
FAKE_ENV = "BACKPOST_FAKE_SHARE"  # the replica sandbox's file with the address of its stand-in server

# Ranked 1v1, 2v2 and 3v3. Not constants.DEFAULT_PLAYLISTS: what the app reads can grow, what the player said yes to not
RANKED = (10, 11, 13)

ON, LIMIT, REFUSED = "on", "limit", "refused"

WAKE_S = 15.0
PAUSE_S = 2.0  # between two uploads
LIMIT_CHECK_S = 900.0  # the site counts uploads over 24 hours and 7 days, so room comes back at any moment
RETRY_S = (60.0, 300.0, 900.0, 3600.0)  # after a failure of the network or of the site; growing, then the last one
TIMEOUT_S = 60.0
PIECE = 64 * 1024
MAX_BYTES = 50 * 1024 * 1024  # the site's limit for one file
CLOCK_SLACK_S = 5.0
DAY_SLACK_S = 2 * 86400.0  # games.played_at can be the local time of another time zone; the header decides after it

OFF_TEXT = f"Off. Sends each new ranked replay to {SITE}."
ON_TEXT = "On since {day}. {sent} sent, {waiting} waiting. Off stops new ones. Delete sent ones on " + SITE + "."
LIMIT_TEXT = "Your upload limit is reached. {waiting} replays wait and go later by themselves."
LIMIT_ONE_TEXT = "Your upload limit is reached. 1 replay waits and goes later by itself."
REFUSED_TEXT = f"{SITE} did not accept your key. Turn this off and on again to paste a new one."
BAD_KEY = "That is not an upload key. Copy the whole key from the upload page."

# Printable ASCII with no space: http.client names a header value that it refuses in its error text, which goes to the log
_KEY = re.compile(r"[\x21-\x7e]{8,200}")
_STAND_IN = re.compile(r"http://127\.0\.0\.1:\d{1,5}/api")


class ShareError(Exception):
    pass


class _Halted(Exception):
    """The switch went off, the game started or the engine stops while an upload runs."""


def _now() -> float:
    return time.time()


def _replica() -> bool:
    return os.environ.get("BACKPOST_REPLICA") == "1"


# ---------------------------------------------------------------- the stored yes
def share_path() -> Path:
    if _replica() and not epic.state_isolated():
        raise ShareError("BACKPOST_REPLICA=1 requires an isolated LOCALAPPDATA; refusing to touch the real share file")
    return frozen.state_dir() / FILE


@contextlib.contextmanager
def _locked():
    """Every read and write of the file, by the app and by the engine: a read never meets a half-done replace, and a
    save of the engine never lands after the delete of Off."""
    path = share_path().with_name(LOCK_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + LOCK_WAIT_S
    while (handle := lock.acquire(path)) is None:
        if time.monotonic() >= deadline:
            raise ShareError("the lock of the share file is not free")
        time.sleep(0.02)
    try:
        yield
    finally:
        lock.release(handle)


def _valid(data) -> bool:
    return (isinstance(data, dict) and isinstance(data.get("id"), str) and isinstance(data.get("key"), str)
            and _KEY.fullmatch(data["key"]) is not None and type(data.get("since")) in (int, float)
            and all(isinstance(data.get(k), list) for k in ("sent", "never")) and type(data.get("waiting")) is int
            and data.get("state") in (ON, LIMIT, REFUSED) and isinstance(data.get("checked"), bool))


def _read() -> dict | None:
    """Lock held. None when there is no yes, or when DPAPI or JSON refuses the bytes. A failed read of the file
    raises so callers do not mistake a temporary lock for Off."""
    try:
        raw = share_path().read_bytes()
    except FileNotFoundError:  # silent: no file is the switch's Off
        return None
    try:
        data = json.loads(dpapi.unprotect(raw))
    except (OSError, ValueError) as exc:
        logutil.warn("replay share", exc, "share file not read; nothing is sent", once="replay-share-read")
        return None
    return data if _valid(data) else None


def _save(data: dict) -> None:
    fsutil.publish_bytes(share_path(), dpapi.protect(json.dumps(data).encode("utf-8")))


def load() -> dict | None:
    if not share_path().exists():
        return None
    with _locked():
        return _read()


def is_key(text) -> bool:
    return isinstance(text, str) and _KEY.fullmatch(text.strip()) is not None


def turn_on(key: str) -> None:
    """The player's yes. ValueError when `key` cannot be a key; its text does not hold the key."""
    if not is_key(key):
        raise ValueError("not an upload key")
    with _locked():
        _save({"id": uuid.uuid4().hex, "key": key.strip(), "since": _now(), "sent": [], "never": [], "waiting": 0,
               "state": ON, "checked": False})


def turn_off() -> None:
    """Deletes the key with the rest, also in a temp file that a crash left."""
    path = share_path()
    with _locked():
        path.unlink(missing_ok=True)
        for left in path.parent.glob(f"{FILE}.*.tmp"):
            left.unlink(missing_ok=True)


def _change(yes_id: str, **values) -> bool:
    """The engine's save. False, and nothing saved, when the yes with `yes_id` no longer stands."""
    with _locked():
        data = _read()
        if data is None or data["id"] != yes_id:
            return False
        new = {**data, **values}
        if new != data:
            _save(new)
    return True


def status() -> dict:
    """The row in Settings: {"state": "off", "on", "limit" or "refused", "text"}."""
    data = load()
    if data is None:
        return {"state": "off", "text": OFF_TEXT}
    waiting = data["waiting"]
    if data["state"] == REFUSED:
        return {"state": REFUSED, "text": REFUSED_TEXT}
    if data["state"] == LIMIT and waiting:
        return {"state": LIMIT, "text": LIMIT_ONE_TEXT if waiting == 1 else LIMIT_TEXT.format(waiting=waiting)}
    sent = len(data["sent"])
    day = timeutil.day_text(datetime.fromtimestamp(data["since"]), datetime.fromtimestamp(_now()))
    return {"state": ON, "text": ON_TEXT.format(day=day, sent=f"{sent} {'replay' if sent == 1 else 'replays'}",
                                                waiting=waiting)}


# ---------------------------------------------------------------- which replays
def _games(db_path, since: float) -> list[tuple[str, list[str]]]:
    """(match id or "", the paths of its replay) of ranked games and too-short skipped replays that can be newer."""
    cutoff = since - DAY_SLACK_S
    first = datetime.fromtimestamp(cutoff, timezone.utc).strftime("%Y-%m-%d")
    con = db.connect_readonly(db_path)
    try:
        rows = con.execute("SELECT g.id, g.match_guid, g.path, r.path FROM games g LEFT JOIN replays r "
                           "ON r.game_id = g.id WHERE g.playlist_id IN (?, ?, ?) AND substr(g.played_at, 1, 10) >= ? "
                           "ORDER BY g.id", (*RANKED, first)).fetchall()
        short = con.execute("SELECT path FROM replays WHERE status = 'skipped' AND reason LIKE 'too short: %' "
                            "AND mtime >= ? ORDER BY rowid", (cutoff,)).fetchall()
    finally:
        con.close()
    games: dict[int, tuple[str, list[str]]] = {}
    for game_id, guid, *paths in rows:
        _, found = games.setdefault(game_id, (live.normalize_guid(guid), []))
        found += [p for p in paths if p and p not in found]
    return [*games.values(), *(("", [p]) for p, in short if p)]


def _goes(info: replay.ReplayInfo, guid: str, since: float) -> bool:
    """`guid`: the match that the database names for this file ("" when it names none)."""
    own = live.normalize_guid(info.match_guid)
    return (info.playlist_id in RANKED and info.match_type == ONLINE_MATCH_TYPE
            and re.fullmatch(r"[0-9A-Z]+", own) is not None and guid in ("", own)
            and info.started_at is not None and info.started_at >= since)


# ---------------------------------------------------------------- the site
class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib sends the Authorization header along to the address that a redirect names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_base() -> str:
    """The site's API. In the replica sandbox only the stand-in server on this PC that FAKE_ENV's file names."""
    if not _replica():
        return API
    file = (os.environ.get(FAKE_ENV) or "").strip()
    text = Path(file).read_text(encoding="utf-8").strip() if file and Path(file).is_file() else ""
    if _STAND_IN.fullmatch(text) is None:
        raise ShareError(f"BACKPOST_REPLICA=1 requires {FAKE_ENV}; refusing to call {SITE} over the network")
    return text


def _call(request: urllib.request.Request) -> tuple[int, dict, object]:
    """(status, JSON body or {}, headers). OSError for a failure of the network."""
    try:
        try:
            with urllib.request.build_opener(
                _NoRedirects(),
                urllib.request.HTTPSHandler(context=tls.https_context()),
            ).open(request, timeout=TIMEOUT_S) as resp:
                code, headers, raw = resp.status, resp.headers, resp.read(PIECE)
        except urllib.error.HTTPError as exc:
            with exc:
                code, headers, raw = exc.code, exc.headers, exc.read(PIECE)
    except http.client.HTTPException as exc:  # no HTTP or a cut answer; http.client's own errors are not OSErrors
        raise ConnectionError(f"{SITE} gave no answer that can be read") from exc
    try:
        body = json.loads(raw.decode("utf-8"))
    except ValueError:  # silent: parse fallback: a body that is not JSON reads as empty
        body = {}
    return code, body if isinstance(body, dict) else {}, headers


def _request(yes: dict, path: str, body=None, headers=None) -> urllib.request.Request:
    return urllib.request.Request(api_base() + path, data=body, method="GET" if body is None else "POST",
                                  headers={"Authorization": yes["key"], "User-Agent": brand.NAME, **(headers or {})})


def _room(body: dict) -> int | None:
    """The uploads that both windows of the site's Ping answer still allow; None when it names no window."""
    quota = body.get("quota") if isinstance(body.get("quota"), dict) else {}
    left = [w["max"] - w["used"] for w in (quota.get("uploads_in_24h"), quota.get("uploads_in_7d"))
            if isinstance(w, dict) and type(w.get("max")) is int and type(w.get("used")) is int]
    return max(0, min(left)) if left else None


def _retry_after(headers) -> float:
    """The seconds of a 429, plus one: the site rounds them down."""
    text = str(headers.get("Retry-After") or "").strip()
    return float(text) + 1.0 if text.isdecimal() else RETRY_S[0]


def _clock_behind(headers) -> float:
    """How far this PC's clock is behind the site's, in seconds; 0 when it is not."""
    try:
        behind = parsedate_to_datetime(headers.get("Date") or "").timestamp() - _now()
    except (TypeError, ValueError):  # silent: parse fallback: no Date in the answer
        return 0.0
    return behind if behind > CLOCK_SLACK_S else 0.0


class Sharer:
    """The engine's sharing thread. tick() is one wake: read the yes, count what waits, and send while the game is
    closed. The site's Ping goes first each time: it tells whether the key works and how many uploads are left."""

    def __init__(self, db_path, *, rl_up=None, wake_s: float = WAKE_S, pause_s: float = PAUSE_S):
        self.db_path = db_path
        self.rl_up = rl_up if rl_up is not None else (lambda: opener.rl_up_or_unknown(fresh=True))
        self.wake_s, self.pause_s = float(wake_s), float(pause_s)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._headers: dict[str, tuple[tuple[int, int], replay.ReplayInfo | None]] = {}
        self._begin("")

    def _begin(self, yes_id: str) -> None:
        self._yes_id = yes_id
        self._next = 0.0  # no request before this wall-clock time
        self._fails = 0
        self._sent: set[str] = set()  # also when a save of the ledger failed: never a second send by this engine
        self._failed: dict[str, int] = {}  # a replay that failed goes behind the others

    # ---- the queue
    def _info(self, path: str) -> tuple[replay.ReplayInfo | None, tuple[int, int]] | None:
        """The header of `path` with the file's stamp; None when the file is not there or is held open."""
        try:
            stat = os.stat(path)
            stamp = (stat.st_mtime_ns, stat.st_size)
            if (kept := self._headers.get(path)) is None or kept[0] != stamp:
                try:
                    self._headers[path] = stamp, replay.load_info(path)
                except replay.ParseError:  # silent: the engine read this header before it stored the path, so the file broke later
                    self._headers[path] = stamp, None
            return self._headers[path][1], stamp
        except OSError:  # silent: the file moved or a program holds it: the next tick looks again
            return None

    def _queue(self, yes: dict) -> list[tuple[str, str, tuple[int, int]]]:
        """(match id, path, stamp) of each replay that waits; the oldest match first."""
        done = {*yes["sent"], *yes["never"], *self._sent}
        found: dict[str, tuple[int, float, str, tuple[int, int]]] = {}
        for guid, paths in _games(self.db_path, yes["since"]):
            if guid in done:
                continue
            for path in paths:
                info, stamp = self._info(path) or (None, (0, 0))
                if info is None or not _goes(info, guid, yes["since"]) or not 0 < stamp[1] <= MAX_BYTES:
                    continue
                own = live.normalize_guid(info.match_guid)
                if own not in done:
                    found.setdefault(own, (self._failed.get(own, 0), info.started_at, path, stamp))
                break
        return [(guid, path, stamp) for guid, (_, _, path, stamp) in sorted(found.items(), key=lambda i: i[1][:2])]

    # ---- one wake
    def tick(self) -> None:
        yes = load()
        if yes is None:
            self._headers.clear()
            return self._begin("")
        if yes["id"] != self._yes_id:
            self._begin(yes["id"])
        if yes["state"] == REFUSED:
            return
        queue = self._queue(yes)
        if not _change(yes["id"], waiting=len(queue)) or _now() < self._next or not (queue or not yes["checked"]):
            return
        if self._may_send():
            try:
                self._send(yes, queue)
            except _Halted:  # silent: the replay still waits, and the next tick starts again
                return
            except OSError as exc:
                self._later(exc)

    def _may_send(self) -> bool:
        """Asked before each request and before each piece of an upload."""
        if self._stop.is_set() or self.rl_up():
            return False
        try:
            yes = load()
        except (OSError, ShareError) as exc:
            logutil.warn("replay share", exc, "share file busy; waiting", once="replay-share-read-busy")
            return False
        return yes is not None and yes["id"] == self._yes_id

    def _later(self, why) -> None:
        self._next = _now() + RETRY_S[min(self._fails, len(RETRY_S) - 1)]
        self._fails += 1
        if isinstance(why, BaseException):
            logutil.warn("replay share", why, "no answer; tries again later", once="replay-share-network")
        else:
            logutil.emit(f"replay share: {SITE} answered HTTP {why}; tries again later")

    def _common(self, code: int, headers) -> bool:
        """The answers that both calls can give. True when `code` was one: this wake is over."""
        if code in (401, 403):
            _change(self._yes_id, state=REFUSED)
            logutil.emit(f"replay share: {SITE} did not accept the key (HTTP {code}); nothing goes until a new yes")
        elif code == 429:
            self._next = _now() + _retry_after(headers)
            logutil.emit(f"replay share: {SITE} asks to wait {self._next - _now():.0f} s")
        else:
            return False
        return True

    def _limit(self, waiting: int, wait_s: float = LIMIT_CHECK_S) -> None:
        self._next = _now() + wait_s
        _change(self._yes_id, checked=True, state=LIMIT, waiting=waiting)
        logutil.emit(f"replay share: the upload limit is reached; waiting {waiting}")

    def _send(self, yes: dict, queue: list) -> None:
        code, body, headers = _call(_request(yes, "/"))
        if self._common(code, headers):
            return
        if code != 200:
            return self._later(code)
        if not yes["checked"] and (behind := _clock_behind(headers)):
            # The yes was later than this PC's clock said: a match played before it must not count as new
            _change(self._yes_id, checked=True, since=yes["since"] + behind)
            return
        room = _room(body)
        if queue and room == 0:
            return self._limit(len(queue))
        if not _change(self._yes_id, checked=True, state=ON):
            return
        sent, never = list(yes["sent"]), list(yes["never"])
        waiting = len(queue)
        for guid, path, stamp in queue:
            if room == 0:
                return self._limit(waiting)
            if not self._may_send():  # urllib sends the request's head before it asks for the first piece
                return
            answer = self._upload(yes, guid, path, stamp)
            if answer is None:
                continue
            code, body, headers = answer
            if code in (201, 409):  # 409: the site already has this replay
                self._sent.add(guid)
                sent.append(guid)
                waiting -= 1
                self._fails = 0
                room = room - 1 if room is not None and code == 201 else room
                if not _change(self._yes_id, sent=sent, waiting=waiting):
                    return
                logutil.emit(f"replay share: sent {len(sent)}, waiting {waiting}")
            elif code == 429 and ("window" in body or "max_uploads" in body):  # the account's quota, not the rate
                return self._limit(waiting, max(LIMIT_CHECK_S, _retry_after(headers)))
            elif self._common(code, headers):
                return
            elif code in (400, 413):  # the site cannot take this file: the same bytes get the same answer
                never.append(guid)
                waiting -= 1
                logutil.emit(f"replay share: {SITE} cannot take one replay (HTTP {code}); it stays on this PC")
                if not _change(self._yes_id, never=never, waiting=waiting):
                    return
            else:
                self._failed[guid] = self._failed.get(guid, 0) + 1
                return self._later(code)
            if self._stop.wait(self.pause_s):
                return

    def _upload(self, yes: dict, guid: str, path: str, stamp: tuple[int, int]) -> tuple[int, dict, object] | None:
        """One replay, public. None when the file changed since its header was read: the next tick looks again."""
        try:
            data = Path(path).read_bytes()
        except OSError:  # silent: the file moved or a program holds it: the next tick looks again
            return None
        now = self._info(path)
        if now is None or now[1] != stamp or len(data) != stamp[1]:
            return None
        edge = uuid.uuid4().hex
        head = (f'--{edge}\r\nContent-Disposition: form-data; name="file"; filename="{guid}.replay"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n").encode("ascii")
        tail = f"\r\n--{edge}--\r\n".encode("ascii")

        def pieces():
            for piece in (head, *(data[i:i + PIECE] for i in range(0, len(data), PIECE)), tail):
                if not self._may_send():  # without its tail and its full length the site has no replay
                    raise _Halted
                yield piece

        try:
            return _call(_request(yes, "/v2/upload?visibility=public", pieces(), {
                "Content-Type": f"multipart/form-data; boundary={edge}",
                "Content-Length": str(len(head) + len(data) + len(tail))}))
        except OSError:
            self._failed[guid] = self._failed.get(guid, 0) + 1
            raise

    # ---- the thread
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:
                logutil.warn("replay share", exc, "sharing tick", once="replay-share-tick")
            self._stop.wait(self.wake_s)

    def start(self) -> "Sharer":
        self._thread = threading.Thread(target=self._run, name="backpost-replay-share", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
