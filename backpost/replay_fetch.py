"""Built-in replay fetch (Rockpload's job inside Backpost; a Python port of its Epic -> PsyNet match history ->
ReplayUrl download, Apache-2.0, Copyright 2026 LEX0RE, changed; see THIRD_PARTY_NOTICES.md).

ReplayFetcher(cfg, demos_dir, con): `con` is an sqlite connection (used on the calling thread) or the database
path (each fetch opens its own connection, so the watch thread can fetch). A replay is new when its MatchGUID is
not in `fetched_replays` and no non-empty `<guid>.replay` exists; it is streamed to
`<guid>.backpost-<pid>-<tid>.replay.tmp` and published without replacing a non-empty file, so the watcher's
stable-file check picks it up.
While Rocket League runs, or its state is unknown, nothing signs
in to Epic/PsyNet: no post-match attempt, no rank read, no startup or timer fetch, and fetch_now() refuses with a
"close Rocket League" line. Proof: in a live run the old +90 s post-match sign-in made Rocket League's
PsyNet connection close with Reason=DuplicateLogin and the game dropped to "not connected to the Rocket League
servers". Rocket League closing (RL_CLOSE_DEBOUNCE_S after the exit is seen) fetches everything missing, the
rank read (skills) included; with Rocket League closed the 30 s startup fetch and the 45 min + 0-15 min jitter
timer run as before.
Each Rocket League run is an rl_sessions row, opened 'playing' at the first check that sees
RocketLeague.exe (started_at is RocketLeague.exe's creation time, so an engine started or
restarted mid-run back-dates the row to the run's start) and closed (ended_at = the exit seen, state 'fetching') at
the debounced close, right before the close fetch; watcher.advance_sessions takes it from there. Windows ending
the session closes it at that moment (session_end); a run an earlier engine left open takes the matches played after
it while no engine ran (ReplayFetcher._cover_gap). That cover is owed until a fetch gets PsyNet's match history
(a stored mark, GAP_OWED_KEY): its close fetch, or a later fetch when the close fetch got none.
Nothing touches the network or the disk while `in_match()` is true.
The loop also keeps the stretch in which it saw every match (replay_count.Watch), and each close compares the count of
waiting replays that the player saw with the match history, in one log line. A close that the game's next start cuts off
before the match list came is told to the red notice (last_close), and is made up at the next exit (_close_again).
The fetcher runs whether or not the owner is signed in to Epic; every fetch
reads the sign-in from disk, so a sign-in during the run takes effect at the next fetch with no restart."""
from __future__ import annotations

import json
import os
import random
import socket
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Mapping
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_futures
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from backpost import db, epic, fsutil, psynet, replay_progress, timeutil, tls
from backpost.constants import NO_REPLAY_PLAYLISTS
from backpost.guids import safe_guid
from backpost.logutil import warn

TIMER_S = 45 * 60.0
JITTER_S = 15 * 60.0
STARTUP_DELAY_S = 30.0  # watch start: one fetch soon after (Rockpload's ticker also runs at its start)
RL_CHECK_S = 1.5
# The Stats API drop (live_up True -> False) says Rocket League is closing: the RL check runs every
# RL_FAST_CHECK_S for RL_FAST_WINDOW_S after it, and during the close debounce; the debounce keeps
# RL_CLOSE_DEBOUNCE_S of "not running" readings (protecting PsyNet against DuplicateLogin on a quick relaunch),
# while on_exit signals the app immediately on the first "not running" reading so the Session state shows within 2 s.
RL_FAST_CHECK_S = 0.5
# Keep the fast window after a live drop because a drop is often the game closing and the exit must show within
# 2 s; cost while the game keeps running without a held handle is at most 121 process snapshots per drop (60 s / 0.5 s
# + 1), then normal RL_CHECK_S cadence resumes.
RL_FAST_WINDOW_S = 60.0
RL_CLOSE_DEBOUNCE_S = 3.0
DOWNLOAD_WORKERS = 4  # Replay downloads in parallel (urllib waits on the socket without the GIL)
DOWNLOAD_TIMEOUT_S = 30.0  # Overall elapsed time bound for one replay download
DOWNLOAD_CHUNK_BYTES = 64 * 1024
MAX_REPLAY_BYTES = 32 * 1024 * 1024  # 32 MiB cap per replay download
BATCH_STALL_S = 2.0  # Bound on a stalled download batch from first arrival with no transfer progress
SIGN_IN_LINE = "replays: sign in to Epic in Settings"
SIGNED_IN_LINE = "replays: signed in"  # The first fetch that finds a sign-in after a signed-out stretch
BACK_DATED_LINE = "session: run {} back-dated to RL start {}"
NO_RL_START_LINE = "session: RL start time unknown; run {} starts at engine clock"
RL_RUNNING_LINE = ("replays: Rocket League is running, so close Rocket League first (signing in to fetch replays "
                   "disconnects the game)")  # No spaced-hyphen dash
CLOSING: set[int] = set()  # rl_sessions ids whose close fetch runs now (watcher.advance_sessions waits)
LOCK_NAME = ".backpost-fetch.lock"  # The cross-process fetch lock in the demos dir (never deleted)
BUSY_LINE = "replays: another fetch is running"
# A close fetch that failed, or that left a replay that can still come (_sort_missing), is retried at these offsets from
# the RL exit seen. PsyNet lists the newest match 40-75 s after its end, so the first 90 s poll every
# 10 s (the newest replay lands about 10 s after it is listed), then 120, 160, 200 s as before
CLOSE_RETRY_AT_S = (15.0, 25.0, 35.0, 45.0, 55.0, 65.0, 75.0, 90.0, 120.0, 160.0, 200.0)
CLOSE_TRIES = 1 + len(CLOSE_RETRY_AT_S)  # the close try plus the retries; the run's ids stay in CLOSING meanwhile
LATE_S = 120.0  # A match that PsyNet does not list this long after its end is left to the timed fetch
RL_START_SLACK_S = 10.0  # A 'playing' row started this long before RocketLeague.exe is still its run
NOT_PUBLISHED_LINE = "replays: {} match(es) not published by PsyNet yet; next timer fetch"
# meta key per fetched guid set aside for one more download (once, for good). Its value "<fetched_at>|<path of the copy
# set aside>" keeps the match in its session's count (session_strip) while its fetched row is gone; older keys hold '1'
REFETCHED_KEY = "refetched:{}"
OTHER_ACCOUNT_LINE = "replays: {} was played on {}; sign in with that account to fetch it"
HISTORY_SIZE = 20  # PsyNet's match history lists the last 20 matches
# <data_dir>/logs/replay-fetch.json {time, count, error, failed, table, game_updated}. game_updated outlives `error`:
# once a fetch ended on psynet.GameUpdated it stays true until PsyNet answers a fetch (it knows this RL build again;
# a replay download may still fail), whatever the fetches between fail on
STATUS_NAME = "replay-fetch.json"
CLEARED_ON_SUCCESS = ("history:", "epic:", "download:")  # Dedup keys a successful fetch resets
HISTORY_GAP_KEY = "history_gap:{}"  # meta key (rl_sessions id) -> matches older than the history
_FETCH_LOCK = threading.Lock()  # One fetch at a time across every fetcher in this process
# Windows ending the session (sign-out, shutdown) closes the open run of every running fetcher (session_end)
SESSION_END_LINE = "session: run {} closed: Windows is ending the session; its close fetch runs at the next start"
SESSION_END_DB_WAIT_S = 2.0  # the lock wait of that close: Windows gives the process only seconds
RUNNING: set = set()  # the started fetchers (start adds, stop removes)
_RUNNING_LOCK = threading.Lock()
# A run closed by a later engine than the one that saw it (left 'playing' or re-owned 'fetching') may be followed
# by matches played while no engine ran (once the games after a sign-out went to no run). After a fetch that gets
# the history the run ends at the last match PsyNet lists after its end and before the next run (or the start of the
# engine that closed it), up to
# the first break longer than progress.GAP_S (the owner's play-session rule). Such a
# match ends by its start + SecondsPlayed + GAP_MATCH_TAIL_S: on real matches the replay's played_at came up to
# about four minutes after start + SecondsPlayed (goal replays and countdowns are not played time).
GAP_MATCH_TAIL_S = 600.0
GAP_LINE = "session: run {} now ends {}: {} match(es) played while the engine was not running"
# A run's gap cover is owed (meta key (rl_sessions id) -> the gap's bound, the start of the engine that closed
# the run), stored so an engine restart keeps it. A fetch that gets the match history covers the gap and drops the
# mark: the run's close fetch (_finish_close), or a later fetch when the close fetch got no history (PsyNet failed,
# signed out): _cover_owed.
GAP_OWED_KEY = "gap_owed:{}"
# The replays of a released run that a later fetch may still bring (meta key (rl_sessions id) -> "<time of the
# release>|<normalised match ids, comma-separated>"; an older version stored the time alone: every match of the run).
# The run is 'ready' and these matches read "Replay coming" (matches.live_note), the others "No replay". Stored so an
# engine restart keeps it. Written with the run's release (_finish_close). A match leaves its mark when its replay is
# read or cannot come any more (_settle_marks) and the mark goes with its last match, or by age (FETCH_OWED_DAYS), so
# the note never stays for ever.
FETCH_OWED_KEY = "fetch_owed:{}"
FETCH_OWED_DAYS = 14
# The timed fetch asks for a match that no list names a file for until this long after its end; the mark and its words
# stay. Each question is a sign-in, which can end a match that the same Epic account plays on another device
TIMED_ASK_S = 3 * 3600.0
# A timed fetch whose only fault is failed downloads is one try for each of them. After TIMED_TRIES of them (about five
# hours) the timer has no reason to ask for that match. The tries are stored (meta key (Epic account, normalised match
# id) -> tries), because Download now runs in the app's process and starts them again for the timer in the engine's
TIMED_TRIES = 6
TIMED_TRIES_KEY = "timed_tries:{}|{}"
# What an answered match history says of a replay that is not here (ReplayFetcher._sort_missing)
LISTED = "listed"  # With its file: the download failed or was put off
CANCELLED = "cancelled"  # The match ended in no contest, so it has no replay unless PsyNet lists one
LATE = "late"  # Asked less than LATE_S after the match's end: PsyNet may list it yet
TOO_OLD = "too old"  # More than HISTORY_SIZE matches ago: PsyNet never lists it again
UNLISTED = "unlisted"  # None of these; or listed with no file, which a later list can still name


class _Missing(NamedTuple):
    kind: str
    ended: float  # The match's end (epoch s)


class OwedMark(NamedTuple):
    """A FETCH_OWED_KEY mark: its value as stored, and the matches it names (None: every match of the run)."""
    value: str
    guids: frozenset[str] | None

    @property
    def since(self) -> str:
        return self.value.partition("|")[0]

    def holds(self, guid) -> bool:
        return self.guids is None or _norm(guid) in self.guids


def _epic_id(raw) -> str | None:
    """An Epic account id as the ledger stores a player ('Epic:<account_id>'), None without one."""
    raw = str(raw or "").strip()
    return (raw if raw.startswith("Epic:") else f"Epic:{raw}") if raw else None


def _owed_value(since: str, guids) -> str:
    return f"{since}|{','.join(sorted(guids))}"


def owed_marks(con, sid: int | None = None) -> dict[int, OwedMark]:
    """The FETCH_OWED_KEY marks by their run's id, or that of run `sid` alone, in one read. Raises on a database that
    cannot be read."""
    prefix, marks = FETCH_OWED_KEY.format(""), {}
    where, args = (("substr(key, 1, ?) = ?", (len(prefix), prefix)) if sid is None
                   else ("key = ?", (FETCH_OWED_KEY.format(sid),)))
    for key, value in con.execute(f"SELECT key, value FROM meta WHERE {where}", args):
        run, (_, named, guids) = str(key)[len(prefix):], str(value).partition("|")
        if run.isdigit():
            marks[int(run)] = OwedMark(str(value), frozenset(guids.split(",")) - {""} if named else None)
    return marks


def game_update_stands(data_dir) -> bool:
    """True when a fetch ended on psynet.GameUpdated and PsyNet answered none since (`game_updated` of STATUS_NAME; a
    file of an older version has only its error). False when the file is absent or unreadable."""
    path = Path(data_dir) / "logs" / STATUS_NAME
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        warn("replays", exc, "fetch status read", once="replays-fetch-status")
        return False
    if not isinstance(data, dict):
        return False
    err = data.get("error")
    return data.get("game_updated") is True or (
        isinstance(err, str) and err.startswith(psynet.UPDATE_MESSAGE.split("{}", 1)[0]))


def session_end() -> list[int]:
    """Windows is ending the session. Each running fetcher stops its loop and closes its open run through the
    normal close (ReplayFetcher.end_session); the next engine start re-owns the runs left 'fetching' and runs their
    close fetch. Returns the run ids closed. Never raises."""
    with _RUNNING_LOCK:
        fetchers = list(RUNNING)
    ids: list[int] = []
    for fetcher in fetchers:
        try:
            ids.extend(fetcher.end_session())
        except Exception as exc:
            warn("replays", exc, "session end")
    return ids


def _lock_file(fh) -> None:
    """A non-blocking OS lock on byte 0 of the open lock file (OSError when another process holds it; the OS
    frees it if the holder dies)."""
    fh.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fh) -> None:
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:  # silent: cleanup: unlock
        pass


def _wall() -> str:
    """timeutil.now_iso() (UTC ISO '+00:00'; compares with games.played_at through timeutil)."""
    return timeutil.now_iso()


def _older(stamp, cutoff: datetime) -> bool:
    """True when a stored _wall() time is before `cutoff` (UTC), or cannot be read (such a mark would never go)."""
    try:
        when = datetime.fromisoformat(str(stamp))
    except ValueError:  # silent: an unreadable time counts as old, so its mark is dropped
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when < cutoff


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")  # http only here, and only under the fake PsyNet
SKIP_LINE = "replays: skipped a match with an unusable id"  # Once per engine run


def _check_url(url) -> None:
    """OSError("download refused: <scheme> URL") unless `url` is https with a host, or http to a
    loopback host in the replica sandbox (psynet.replica_fake). Opens nothing."""
    try:
        parts = urllib.parse.urlsplit(str(url))
        scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
    except Exception:  # urlsplit refuses it (a bad IPv6 literal): not a URL to open
        raise OSError("download refused: unreadable URL") from None
    if not scheme:
        raise OSError("download refused: URL without a scheme")
    if scheme == "https" and host:
        return
    if scheme == "http" and host in LOOPBACK_HOSTS and psynet.replica_fake():
        return
    raise OSError(f"download refused: {scheme} URL")


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """Every redirect target passes _check_url before urllib follows it. The check runs at the top of
    the redirect step, ahead of urllib's own scheme test, so a refused target always gives the same OSError."""

    def http_error_302(self, req, fp, code, msg, headers):
        target = headers.get("location") or headers.get("uri")
        if target:
            _check_url(urllib.parse.urljoin(req.full_url, target))
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)  # the URL as urllib will open it
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_replay_head(head: bytes) -> None:
    """Reject empty bodies and obvious HTML/XML error pages before saving a replay."""
    if not head:
        raise OSError("download failed: empty response")
    sample = head.lstrip()[:16].lower()
    if sample.startswith((b"<!doctype", b"<html", b"<?xml")):
        raise OSError("download failed: non-replay response")


def _expected_content_length(resp) -> int | None:
    headers = getattr(resp, "headers", None)
    length = str(headers.get("Content-Length") or "").strip() if headers is not None else ""
    if not length.isdigit():
        return None
    val = int(length)
    if val > MAX_REPLAY_BYTES:
        raise OSError(f"download failed: exceeds {MAX_REPLAY_BYTES} bytes")
    return val


def _resp_socket(resp):
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    return getattr(raw, "_sock", None)


def _get(url: str, dest, *, deadline: float | None = None,
         stop: threading.Event | None = None, batch_stop: threading.Event | None = None,
         in_match=None, on_progress=None, on_socket=None) -> str:
    """The one replay download function: plain GET of PsyNet's ReplayUrl (no headers, as Rockpload).
    Checks the URL and every redirect target (_check_url), streams directly into open binary file `dest`,
    fsyncs, bounds size (MAX_REPLAY_BYTES) and overall elapsed time (DOWNLOAD_TIMEOUT_S) on each receive
    (read1), and rejects empty, HTML/XML and truncated (shorter than Content-Length) responses.
    Returns 'saved', 'deferred' (live match started) or 'abandoned' (batch stopped)."""
    _check_url(url)
    end_at = (time.monotonic() + DOWNLOAD_TIMEOUT_S) if deadline is None else deadline
    left = end_at - time.monotonic()
    if left <= 0:
        raise OSError(f"download failed: exceeded {DOWNLOAD_TIMEOUT_S:g}s time limit")
    opener = urllib.request.build_opener(
        _CheckedRedirects(),
        urllib.request.HTTPSHandler(context=tls.https_context()),
    )
    with opener.open(urllib.request.Request(url), timeout=min(DOWNLOAD_TIMEOUT_S, left)) as resp:
        if resp.status != 200:
            raise OSError(f"download failed: HTTP {resp.status}")
        expected_len = _expected_content_length(resp)
        read_fn = getattr(resp, "read1", None) or resp.read
        sock = _resp_socket(resp)
        if on_socket is not None and sock is not None:
            on_socket(sock, True)
        total = 0
        checked_head = False
        try:
            while True:
                if stop is not None and stop.is_set():
                    raise OSError("download cancelled: engine stopping")
                if batch_stop is not None and batch_stop.is_set():
                    return "abandoned"
                if in_match is not None and in_match():
                    return "deferred"
                if time.monotonic() >= end_at:
                    raise OSError(f"download failed: exceeded {DOWNLOAD_TIMEOUT_S:g}s time limit")
                try:
                    part = read_fn(DOWNLOAD_CHUNK_BYTES)
                except OSError:
                    if batch_stop is not None and batch_stop.is_set():
                        return "abandoned"
                    raise
                if not part:
                    break
                if not checked_head:
                    _check_replay_head(part[:64])
                    checked_head = True
                total += len(part)
                if total > MAX_REPLAY_BYTES:
                    raise OSError(f"download failed: exceeds {MAX_REPLAY_BYTES} bytes")
                dest.write(part)
                if on_progress is not None:
                    on_progress()
        finally:
            if on_socket is not None and sock is not None:
                on_socket(sock, False)
        if batch_stop is not None and batch_stop.is_set():
            return "abandoned"
        if total == 0:
            raise OSError("download failed: empty response")
        if expected_len is not None and total < expected_len:
            raise OSError(f"download failed: truncated response ({total} of {expected_len} bytes)")
        dest.flush()
        os.fsync(dest.fileno())
        return "saved"


def _publish_new(tmp: Path, final: Path) -> bool:
    """Publish `tmp` to `final` without replacing a non-empty existing file. A 0-byte existing file holds nothing
    of the player's and is replaced atomically. Returns True when `tmp` became `final`, False when a non-empty
    `final` already existed."""
    try:
        if os.name == "nt":
            os.rename(tmp, final)
        else:
            os.link(tmp, final)
            os.unlink(tmp)
        return True
    except FileExistsError:
        if final.is_file() and final.stat().st_size == 0:
            os.replace(tmp, final)
            return True
        return False


class _Skills(list):
    """The skills list handed to psynet.match_history; `error` is the skills request's failure, or the first bad item's, if any (the good items stay)."""
    error: BaseException | None = None


RANK_NAMES = {10: "1v1", 11: "2v2", 13: "3v3"}  # The playlists whose rank is stored as an mmr snapshot


def _entry_counter(entry) -> tuple[int, int, int | None, int | None] | None:
    """(playlist, matches, placement_matches, placement_matches_played) when `entry` carries a MatchesPlayed
    counter for a ranked playlist (RANK_NAMES), else None. Absent is never 0: `'MatchesPlayed'` must be in
    `entry['keys']` (an entry with no `keys` list has no counter)."""
    if not isinstance(entry, Mapping):
        return None
    keys = entry.get("keys")
    if not isinstance(keys, (list, tuple, set, frozenset)) or "MatchesPlayed" not in keys:
        return None
    playlist, matches = _plain_int(entry.get("playlist")), _plain_int(entry.get("matches"))
    if playlist not in RANK_NAMES or matches is None or matches < 0:
        return None  # text, a float, a bool or None is no counter: never coerced, never raised on
    return (playlist, matches, _plain_int(entry.get("placement_matches")),
            _plain_int(entry.get("placement_matches_played")))


def _plain_int(val) -> int | None:
    """`val` when it is a plain int (not a bool), else None."""
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _norm(guid) -> str:
    return "".join(ch for ch in str(guid or "") if ch.isalnum()).upper()


def _match_time(value) -> float | None:
    """A history entry's match time (PsyNet RecordStartTimestamp) as epoch seconds: a number (seconds,
    or milliseconds when that large) or an ISO time (naive = local); None when absent or unreadable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        when = float(value)
    except (TypeError, ValueError):  # silent: parse fallback: not epoch seconds, try ISO text
        try:
            when = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, OverflowError, OSError):  # silent: parse fallback: not a stamp
            return None
    if when > 1e11:  # milliseconds
        when /= 1000.0
    return when if 0 < when < 4e9 else None


def rl_created() -> float | None:
    """RocketLeague.exe's creation time (GetProcessTimes) as epoch seconds, the earliest when several
    run; None when it is not running, not on Windows or unreadable. Never raises."""
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        from backpost import opener
        pids = [pid for pid, _, exe in opener._processes() if exe == opener.RL_EXE]
        if not pids:
            return None
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        found = []
        for pid in pids:
            h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                continue
            try:
                created, ended, kernel, user = (ctypes.c_uint64() for _ in range(4))
                if k32.GetProcessTimes(h, ctypes.byref(created), ctypes.byref(ended), ctypes.byref(kernel),
                                       ctypes.byref(user)) and created.value:
                    found.append(created.value / 1e7 - 11644473600.0)  # FILETIME (100 ns since 1601) -> epoch
            finally:
                k32.CloseHandle(h)
        return min(found) if found else None
    except Exception as exc:
        warn("replays", exc, "Rocket League start time", once="replays-rl-created")
        return None


class ReplayFetcher:
    def __init__(self, cfg, demos_dir, con, log=print, clock=time.monotonic):
        self.cfg = cfg
        self.demos_dir = Path(demos_dir)
        self.con = con
        self.log = log
        self.clock = clock
        self.in_match = lambda: False  # watch mode wires the live client's in-match phase
        self.rl_running = None  # () -> bool; None: backpost.opener.rl_running
        self.progress = replay_progress.TRACKER  # What the Session page shows of a close (its events never raise)
        self._busy = False  # The last fetch_now found another fetch running (one line per busy streak)
        self._closing: list[int] = []  # Close-session ids whose close fetch has not run yet (busy)
        self._failed = False  # The last fetch failed (Epic, PsyNet history or database error)
        self._game_updated = False  # The last fetch failed because PsyNet does not know this RL build
        self._history_read = False  # PsyNet answered the last fetch, so it knows this RL build
        self._sign_in_expired = False  # The last fetch saw an expired sign-in (needs_sign_in, not signed out)
        self._manual_fetch = False  # True while a manual fetch_now() runs (60 s rlapi hold instead of 6 h)
        self._close_tries = 0  # Close-fetch tries for the ids in _closing
        self._close_retry_at: float | None = None  # When the next close-fetch try is due
        self._close_base: float | None = None  # The clock the retries count from (RL exit seen)
        # Failed run writes are tried again after one more debounce (RL_CLOSE_DEBOUNCE_S), CLOSE_TRIES times in a row
        # at most: the close (its exit kept) and the release (on its own, no fetch: _release_at)
        self._close_writes = 0
        self._release_writes = 0
        self._release_at: float | None = None
        self._owed_checked = False  # The first tick re-owns runs left 'fetching'
        self._history: list[dict] = []  # The last history PsyNet returned
        self._history_at = 0.0  # When it was asked for (epoch s)
        self._account: str | None = None  # 'Epic:<account_id>' of the last fetch's session
        self.rl_started = None  # () -> RocketLeague.exe creation time (epoch s) or None; None = probe
        self._state_lock = threading.Lock()
        self._folder_lock = threading.Lock()
        self._reported: set[str] = set()
        self._wrote: set[str] = set()  # Lower-case names of final .replay files renamed in this run
        self._pending = False  # a trigger arrived during a match: run when it is over (Rocket League closed)
        self._next_timer = clock() + TIMER_S + random.uniform(0.0, JITTER_S)
        # The timed fetch is skipped while Rocket League has not run since the last good fetch (_good_fetch: at most
        # downloads failed), no close left a match for the timer (_timer_owed), and neither a download that failed then
        # (_refused) nor a FETCH_OWED_KEY mark gives a reason to ask now (_settle_marks); the first fetch of an engine
        # run and of an Epic account is never skipped
        self._good_fetch = False
        self._refused: set[str] = set()  # The normalised ids of the last good fetch's failed downloads
        self._rl_ran = False
        self._timer_owed = False
        self.timer_skips = 0  # Timed fetches skipped this engine run (tests and the scratch measurement read it)
        self._was_running: bool | None = None  # last Rocket League check (None: not checked yet = running)
        self._closed_at: float | None = None
        self._close_try_owed = False  # The close try after the debounce has not run yet (busy re-arms it)
        self._next_rl = 0.0
        self._fast_until: float | None = None  # RL checks every RL_FAST_CHECK_S until then (live drop)
        # One PsyNet sign-in and one rank read per close: the close try and its retries reuse them
        # (psynet.match_history auth_cache; _close_skills holds (account_id, skills) once a try answers);
        # None outside a close (a timer or startup fetch signs in and asks for rank afresh)
        self._psy_auth: dict | None = None
        self._close_skills: tuple[str, list[dict]] | None = None
        self._close_skills_ts: str | None = None
        self._close_counters_done = False
        self.live_up = None  # () -> bool: the live client is connected (watch mode wires it); None: never
        self._live_was = False  # The last tick's live_up() answer (a False -> True edge checks RL at once)
        self._session_id: int | None = None  # The open rl_sessions row of this Rocket League run
        self._exit_wall: str | None = None  # Wall time the exit was seen (the session's ended_at)
        self._left_open = False  # Closing a run left 'playing' by an engine stopped mid-run (no exit seen)
        # This engine's start (the gap's bound stored in the GAP_OWED_KEY mark of a run it closes); the
        # closing runs whose close got the match history (_finish_close drops their mark); Windows ended the session
        # (end_session: no run opens again); one thread at a time changes the run rows (the loop, the session-end handler)
        self._listed: set[int] = set()
        # The match list of the last close (last_close). Owed from Rocket League's exit until a list with matches comes
        # or a try fails for another reason than the game's next start
        self._list_owed = False
        self._game_blocked = False  # What the last _rl_blocks_sign_in answered
        self._downloading = False
        self._cut_run: int | None = None  # The run whose close the game's next start cut off (_close_again)
        self._born = _wall()
        self._ended = False
        self._session_lock = threading.RLock()
        from backpost import replay_count
        self._watch = replay_count.Watch(self._rl_started_at, started=self._wall_epoch())
        self._compared = False  # This close has its log line (_store_history)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self.on_exit = None  # callable(session_id) when RL exit is first seen (signals the app at once)
        self.on_relaunch = None  # callable(session_id) when RL relaunches inside the close debounce
        self.on_close_again = None  # callable(session_id) before a run that was cut off closes again (_close_again)
        self.on_saved = None  # callable() when a replay file is saved or a fetch finishes (wakes the watcher)
        self._async_fetch = False  # True when start() runs the loop, so downloads never block RL tracking
        self._fetch_thread: threading.Thread | None = None
        self._fetch_active = False
        self._fetch_state_lock = threading.Lock()
        self._transfer_slots = threading.BoundedSemaphore(DOWNLOAD_WORKERS)
        self.thread: threading.Thread | None = None
        self.last_count: int | None = None
        self.last_error: str | None = None
        self.last_failed = 0  # Failed downloads in the last fetch
        self.signed_out = False  # The last fetch (or the watch start) found no Epic sign-in
        self._db_checked = False  # Caller already ran quick_check_state before a manual fetch_now()

    # ------------------------------------------------------------ logging
    def _say(self, line: str) -> None:
        try:
            if self.log is print:
                print(line, flush=True)
            elif self.log is not None:
                self.log(line)
        except Exception:  # silent: the log line itself failed: nowhere else to report
            pass

    def _report(self, where: str, exc: BaseException) -> None:
        """One line per kind of error (like live._report); never a token."""
        self.last_error = f"{where}: {type(exc).__name__}"
        key = f"{where}:{type(exc).__name__}"
        if key not in self._reported:
            self._reported.add(key)
            self._say(f"replays: {where} error {type(exc).__name__}: {exc}")

    # ------------------------------------------------------------ fetch
    def _target_dir(self) -> Path:
        """Where downloads write now: self.demos_dir, except when self.demos_dir is a chosen replay_download_dir that
        is gone or unreachable, in which case Backpost's own replays folder takes new downloads until it is back."""
        from backpost import paths
        custom = paths.replay_download_dir(self.cfg)
        if custom is not None and os.path.normcase(os.path.abspath(self.demos_dir)) == os.path.normcase(os.path.abspath(custom)):
            if not paths.dir_exists(custom, warn_module="replays", warn_label="replay download folder check",
                                    once="replays-download-dir-check"):
                own = paths.backpost_replays_dir(self.cfg)
                if own is not None:
                    return own
        return self.demos_dir

    def _ensure_folder(self, folder: Path | None = None) -> None:
        """Create the replay folder (one level only, one line) when it is missing and its parent
        (Rocket League's TAGame folder or Backpost's data folder) exists; the watcher then finds it. A missing parent
        creates nothing (the write fails as a download error). A custom replay_download_dir that is gone is never
        recreated. Raises OSError only from the mkdir itself."""
        from backpost import paths
        folder = Path(folder) if folder is not None else self._target_dir()
        if paths.dir_exists(folder, warn_module="replays", warn_label="replay folder check", once="replays-dir-check"):
            return
        if not paths.dir_exists(folder.parent, warn_module="replays", warn_label="replay parent folder check",
                                once="replays-parent-check"):
            return
        custom = paths.replay_download_dir(self.cfg)
        if custom is not None and os.path.normcase(os.path.abspath(folder)) == os.path.normcase(os.path.abspath(custom)):
            return
        folder.mkdir(exist_ok=True)
        self._say(f"replays: created the replay folder {folder}")

    def _connection(self, timeout: float | None = None):
        if isinstance(self.con, sqlite3.Connection):
            return self.con, False
        from backpost import restore
        if restore.unfinished(Path(self.con).parent):  # "Download now" runs in the app, also while no engine may run
            raise sqlite3.OperationalError("a restore of the database is not finished")
        return (db.connect(self.con) if timeout is None else db.connect(self.con, timeout=timeout)), True

    @staticmethod
    def _close_own(con: sqlite3.Connection, own: bool, *, damaged: bool = False) -> None:
        if not own:
            return
        if damaged:
            db.close_unwritten(con)
        else:
            con.close()

    def fetch_now(self, *, manual: bool = True) -> int:
        """One fetch: the number of replays written. 0 while Rocket League runs (no sign-in, one line saying
        to close it), while in a match (deferred), when signed out (one sign-in line) or on an error (one line per
        kind). `manual` defaults to True (Settings "Download now": 60 s rlapi hold); automatic callers pass False."""
        if self._rl_blocks_sign_in():
            return 0
        if manual and not self._db_checked and not isinstance(self.con, sqlite3.Connection):
            from backpost import restore
            if restore.unfinished(Path(self.con).parent):
                self._failed = True
                self.last_failed = 0
                self.last_count = 0
                self._report("database", sqlite3.OperationalError("a restore of the database is not finished"))
                return 0
            state, detail = db.quick_check_state(self.con)
            if state != "ok":
                self._failed = True
                self.last_failed = 0
                self.last_count = 0
                exc = sqlite3.DatabaseError(detail) if state == "damaged" else sqlite3.OperationalError(detail)
                self._report("database", exc)
                return 0
        if manual:  # Before the fetch: the press counts also when Epic does not answer or another fetch runs
            self._count_tries((), again=True)
        return self._locked_fetch(manual=manual)

    def _rl_blocks_sign_in(self) -> bool:
        """Rocket League runs, or the probe failed (unknown: never risk kicking the game): the error and the
        one line are set here. Asked at fetch_now() and again right before the PsyNet sign-in. Always a fresh
        process snapshot (opener.fresh_checks), never the shared answer of the polls."""
        from backpost import opener
        try:
            with opener.fresh_checks():
                running = self._rl_is_running()
        except Exception as exc:
            warn("replays", exc, "Rocket League running check")
            running = True
        self._game_blocked = running
        if running:
            self.last_error = "rocket league running"
            self._say(RL_RUNNING_LINE)
        return running

    def last_close(self) -> tuple[bool, bool]:
        """(cut_off, downloading) for the red notice, asked while Rocket League runs (replay_limit.reader). `cut_off`:
        the game started before the match list of its last close came, and no try had failed. `downloading`: a fetch
        that began before the start still asks for that list or gets its files."""
        # Another thread sets both, and settles the list before the download is over. So the download is read first: a
        # fetch that fails between the two reads is then "downloading" for one read more, and never a false "cut off"
        downloading = self._downloading
        return self._list_owed, downloading

    def _locked_fetch(self, *, manual: bool = True) -> int:
        """One fetch at a time across all fetchers in all processes (in-process lock + OS file lock)."""
        if not _FETCH_LOCK.acquire(blocking=False):
            return self._busy_now()
        try:
            try:
                fh = open(self._target_dir() / LOCK_NAME, "a+b")
            except OSError:  # silent: no lock file (e.g. no demos folder): the in-process lock only
                fh = None  # no lock file (e.g. no demos folder): the in-process lock only
            if fh is not None:
                try:
                    _lock_file(fh)
                except OSError:  # silent: another process holds the fetch lock: busy
                    fh.close()
                    return self._busy_now()
            try:
                self._busy = False
                return self._fetch(manual=manual)
            finally:
                if fh is not None:
                    _unlock_file(fh)
                    fh.close()
        finally:
            _FETCH_LOCK.release()

    def _busy_now(self) -> int:
        self._pending, self.last_error = True, "busy"
        if not self._busy:
            self._busy = True
            self._say(BUSY_LINE)
        return 0

    def _live(self) -> bool:
        try:
            return bool(self.in_match())
        except Exception as exc:
            warn("replays", exc, "in-match check", once="replays-in-match")
            return True  # Unreadable live phase: defer transfers instead of risking a download during play

    def _write_status(self, count: int, failed: int) -> None:
        """The last fetch for Settings > Replay download, written atomically; never raises."""
        data_dir = getattr(self.cfg, "data_dir", None)
        if not data_dir:
            return
        logs = Path(data_dir) / "logs"
        tmp = logs / f"{STATUS_NAME}.{os.getpid()}-{threading.get_ident()}.tmp"
        try:
            updated = self._game_updated or (not self._history_read and game_update_stands(data_dir))
            logs.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps({"time": _wall(), "count": count, "error": self.last_error, "failed": failed,
                                       "table": getattr(self, "_table", None), "game_updated": updated}),
                           encoding="utf-8")
            os.replace(tmp, logs / STATUS_NAME)
        except Exception as exc:
            warn("replays", exc, "status write")
            try:
                tmp.unlink()
            except OSError:  # silent: cleanup: temp file removal
                pass

    def _fetch(self, *, manual: bool = True) -> int:
        self._failed = False
        self._game_updated = self._history_read = False
        self._sign_in_expired = False
        if self._live():
            self._pending = True
            return 0
        self._pending = False
        self.last_failed = 0
        self._clear_marks_if_signed_out(aged=False)  # The app's Download now also runs while the engine is Off
        self._manual_fetch = bool(manual)
        timed = not (manual or self._closing or self._close_try_owed)  # Read now: a game's start changes them
        try:
            count = self._fetch_once()
        finally:
            self._manual_fetch = self._downloading = False
        self._write_status(count, self.last_failed)
        if not self._failed and not self.signed_out and (self.last_error is None or self.last_failed):
            self._count_tries(self._refused if timed else (), again=not timed or self._rl_ran)
            self._good_fetch, self._rl_ran, self._timer_owed = True, False, False
        self._settle_marks()  # Before the old marks go: it stores the counts of their lost replays
        self._drop_fetch_marks()
        return count

    def _clear_marks_if_signed_out(self, *, aged: bool) -> None:
        """After an explicit sign-out (epic.signed_out_at), drop every FETCH_OWED_KEY mark set up to its time, then
        forget it; a mark set after it (a later sign-in) stays. `aged` also drops the marks past FETCH_OWED_DAYS.
        Raises EpicError under BACKPOST_REPLICA=1 when LOCALAPPDATA is not isolated."""
        signed_out = epic.signed_out_at()
        if signed_out is None and not aged:
            return
        if self._drop_fetch_marks(before=signed_out) and signed_out is not None:
            epic.clear_sign_out_mark()

    @staticmethod
    def _stored_sign_in() -> Mapping:
        """epic.account() (no network); empty when signed out or unreadable."""
        try:
            acct = epic.account()
        except Exception as exc:
            warn("replays", exc, "Epic account check", once="replays-epic-account")
            return {}
        return acct if isinstance(acct, Mapping) else {}

    def _is_expired_sign_in(self) -> bool:
        """True when stored Epic tokens exist and need a new sign-in (expired, not signed out)."""
        return bool(self._stored_sign_in().get("needs_sign_in"))

    def _new_account(self) -> bool:
        """Another Epic account is signed in than the last fetch had, so no fetch has asked for its replays yet."""
        account = _epic_id(self._stored_sign_in().get("account_id"))
        return account is not None and account != self._account

    def _drop_fetch_marks(self, before: datetime | None = None) -> bool:
        """Drop the FETCH_OWED_KEY marks older than FETCH_OWED_DAYS or set before `before`. True when the database check
        committed cleanly. Never raises (one line)."""
        from datetime import timedelta
        prefix = FETCH_OWED_KEY.format("")
        try:
            con, own = self._connection()
            damaged = False
            try:
                rows = con.execute("SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
                                   (len(prefix), prefix)).fetchall()
                cutoff = datetime.fromisoformat(_wall()) - timedelta(days=FETCH_OWED_DAYS)
                old = [key for key, value in rows if _older(since := str(value).partition("|")[0], cutoff)
                       or (before is not None and _older(since, before))]
                if old:
                    con.executemany("DELETE FROM meta WHERE key = ?", [(key,) for key in old])
                    con.commit()
                return True
            except Exception as exc:
                damaged = isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError)
                con.rollback()  # No transaction stays open on a shared connection
                raise
            finally:
                self._close_own(con, own, damaged=damaged)
        except Exception as exc:
            self._report("replay mark", exc)
            return False

    def _count_tries(self, refused, *, again: bool) -> None:
        """Store one more timed try (TIMED_TRIES_KEY) for each match of `refused`; the account's other matches lose
        theirs. `again`: every match of every account loses them first. Never raises (one line)."""
        account = self._account or ""
        keys = [TIMED_TRIES_KEY.format(account, guid) for guid in sorted(refused)]
        gone, keep = (TIMED_TRIES_KEY.partition("{")[0], []) if again else (TIMED_TRIES_KEY.format(account, ""), keys)
        try:
            con, own = self._connection()
            damaged = False
            try:
                con.execute("DELETE FROM meta WHERE substr(key, 1, ?) = ? "
                            "AND key NOT IN (SELECT value FROM json_each(?))", (len(gone), gone, json.dumps(keep)))
                if not self._stop.is_set():  # The engine's stop ends a download too
                    con.executemany("INSERT INTO meta (key, value) VALUES (?, '1') ON CONFLICT (key) "
                                    "DO UPDATE SET value = CAST(value AS INTEGER) + 1", [(key,) for key in keys])
                con.commit()
            except Exception as exc:
                damaged = isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError)
                con.rollback()  # No transaction stays open on a shared connection
                raise
            finally:
                self._close_own(con, own, damaged=damaged)
        except Exception as exc:
            self._report("replay tries", exc)

    def _tried_out(self, con) -> set[str]:
        """The matches that the timer tried TIMED_TRIES times for the Epic account that is signed in now."""
        account = _epic_id(self._stored_sign_in().get("account_id")) or self._account or ""
        prefix = TIMED_TRIES_KEY.format(account, "")
        return {key[len(prefix):] for (key,) in con.execute(
            "SELECT key FROM meta WHERE substr(key, 1, ?) = ? AND CAST(value AS INTEGER) >= ?",
            (len(prefix), prefix, TIMED_TRIES))}

    def _timer_skip(self) -> bool:
        """A timed fetch now would sign in to PsyNet for nothing: at most downloads failed in the last fetch, Rocket
        League has not run since, no close left a match for the timer (not published yet, or the close gave up: one
        fetch that gets an answer) and neither a failed download nor a mark gives a reason to ask now (_settle_marks,
        asked last: it reads the database)."""
        return self._good_fetch and not self._rl_ran and not self._timer_owed and not self._settle_marks()

    def _build_override(self):
        """config psynet_build, else dank/rlapi's table when Launch.log names a build missing
        from the built-in table (one line per version either way), else None (the built-in table)."""
        override = getattr(self.cfg, "psynet_build", None)
        if override is not None:
            self._table = "config"
            return override
        self._table = "built-in"
        try:
            ver, fs = psynet.version()
        except Exception as exc:
            warn("replays", exc, "build override")
            return None
        if fs != "":
            return None
        table, note = psynet.rlapi_build(ver, getattr(self.cfg, "data_dir", None), manual=self._manual_fetch)
        if table:
            self._table = f"rlapi {ver}"
            key, line = f"rlapi:{ver}", f"replays: build table fetched from rlapi ({ver})"
        else:
            key, line = f"rlapi-fail:{ver}", f"replays: build table fetch failed ({note})"
        if key not in self._reported:
            self._reported.add(key)
            self._say(line)
        return table

    def _note_build_fallback(self, override) -> None:
        """When Launch.log names a build missing from every build table and PsyNet answered with the newest
        known build, say one line once per game build (no secret). Never raises."""
        if psynet.replica_fake():
            return
        try:
            ver, fs = psynet.version(override=override)
            if fs != "" or ver in psynet.builds(override):
                return
            fallback = psynet.fallback_entry(override)[0]
        except Exception as exc:
            warn("replays", exc, "build fallback note", once="replays-build-fallback")
            return
        if not fallback or fallback == ver:
            return
        key = f"fallback:{ver}"
        if key not in self._reported:
            self._reported.add(key)
            self._say(f"replays: PsyNet answered build {fallback} for Rocket League {ver}")

    def _fetch_once(self) -> int:
        self.progress.step(self._closing, replay_progress.CHECK)
        try:
            sess = epic.session()
        except Exception as exc:
            self._failed, self._list_owed = True, False
            self.progress.step(self._closing, replay_progress.SIGN_IN_FAILED)
            self._report("epic", exc)
            return 0
        if not sess:
            if "signin" not in self._reported:
                self._reported.add("signin")
                self._say(SIGN_IN_LINE)
            self.last_error = "signed out"
            self.signed_out, self._list_owed = True, False
            self.progress.drop_activity()
            self._sign_in_expired = self._is_expired_sign_in()
            return 0
        self._reported.discard("signin")
        if self.signed_out:  # Once per sign-in, no restart needed
            self.signed_out = False
            self._say(SIGNED_IN_LINE)
        before, self._account = self._account, _epic_id(sess.get("account_id"))
        if before is not None and before != self._account:
            self._history = []  # The other account's list: by it, this one's matches would be too old (_sort_missing)
            self._good_fetch = False  # Nor did an answer to it tell anything of this one's
            self.progress.drop_activity()
            self.progress.step(self._closing, replay_progress.CHECK)
        override = self._build_override()
        account_id = sess.get("account_id", "")
        cached_skills = (self._close_skills[1]
                         if self._closing and self._close_skills is not None and self._close_skills[0] == account_id
                         else None)
        skills = None if cached_skills is not None else _Skills()
        if self._rl_blocks_sign_in():  # The session read above can take seconds; the game may have started
            return 0
        asked_at = self._wall_epoch()
        self._downloading = True
        try:
            history = psynet.match_history(account_id, sess.get("access_token", ""),
                                           sess.get("display_name", ""), skills=skills,
                                           override=override, auth_cache=self._psy_auth,
                                           may_sign_in=lambda: not self._rl_blocks_sign_in())
        except Exception as exc:
            self._failed = True
            if not self._game_blocked:  # PsyNet's answer or the network, not may_sign_in
                self._list_owed = False
            if isinstance(exc, psynet.GameUpdated):  # No retry; one line per version
                self._game_updated = True
                self.last_error = str(exc)
                key = f"update:{exc.version}"
                if key not in self._reported:
                    self._reported.add(key)
                    self._say(f"replays: {exc}")
                return 0
            self.progress.step(self._closing, replay_progress.CHECK_FAILED)
            self._report("history", exc)
            return 0
        self._history_read = True
        if history:
            self._list_owed = False
        self.progress.step(self._closing, None)
        self._note_build_fallback(override)
        read_ts: str | None = None
        if skills is not None and skills.error is None and self._closing:
            read_ts = _wall()
            self._close_skills = (account_id, list(skills))
            self._close_skills_ts = read_ts
            self._close_counters_done = False
        rank_skills = cached_skills if skills is None else skills
        self._history, self._history_at = list(history or []), asked_at
        if history and history[0].get("player_name") and history[0]["player_name"] != sess.get("display_name"):
            try:
                epic.set_display_name(history[0]["player_name"])
            except Exception as err:
                warn("replays", err, "display name")
        try:
            con, own = self._connection()
        except Exception as exc:
            self._failed = True
            self._report("database", exc)
            return 0
        count = 0
        failed: set[str] = set()  # The normalised ids of the failed downloads in this run
        first_failure = None
        if skills is not None and skills.error is not None:
            self._report("skills", skills.error)
        write_counters = skills is not None or (cached_skills is not None and not self._close_counters_done)
        if read_ts is None and skills is None:
            read_ts = self._close_skills_ts
        self._store_rank(con, rank_skills, account_id, write_counters=write_counters, read_ts=read_ts)
        if cached_skills is not None or (skills is not None and skills.error is None and self._closing):
            self._close_counters_done = True
        self._store_history(con, history, asked_at)
        if history:
            self._listed.update(self._closing)  # Their close got the history (_finish_close drops their mark)
        damaged = False
        try:
            known = {_norm(r[0]) for r in con.execute("SELECT guid FROM fetched_replays")}
            known.discard("")
            # A match already stored as a game (e.g. from Rockpload) is known too: no download.
            stored = {_norm(g): p for g, p in con.execute(
                "SELECT match_guid, path FROM games WHERE match_guid IS NOT NULL AND match_guid != ''")}
            stored.pop("", None)
            write_dir = self._target_dir()
            queued: set[str] = set()
            jobs: list[tuple] = []  # (index, entry, guid, url, final) to download
            for index, entry in enumerate(history):
                guid, url = str(entry.get("guid") or ""), entry.get("replay_url") or ""
                if not guid:
                    continue
                if safe_guid(guid) is None:  # No request, no file, no row for an id we cannot name
                    if "unusable-id" not in self._reported:
                        self._reported.add("unusable-id")
                        self._say(SKIP_LINE)
                    continue
                norm = _norm(guid)
                if not norm or norm in known or norm in queued:
                    continue
                if norm in stored:
                    self._record(con, guid, Path(stored[norm] or ""))
                    known.add(norm)
                    continue
                final = write_dir / f"{guid}.replay"
                try:
                    exists_nonempty = fsutil.is_file(final) and final.stat().st_size > 0
                except OSError as exc:
                    warn("replays", exc, "replay file check", once="replays-final-check")
                    exists_nonempty = False
                if exists_nonempty:
                    self._record(con, guid, final)
                    self.progress.saved(guid)
                    known.add(norm)
                    continue
                if not url:
                    continue  # no replay stored for this match (yet)
                queued.add(norm)
                jobs.append((index, entry, guid, url, final))
            # The downloads run DOWNLOAD_WORKERS at a time; the database rows are written here, on this thread.
            # Once the first replay arrives, remaining stalled transfers are bounded by BATCH_STALL_S.
            asked = [guid for _index, _entry, guid, _url, _final in jobs]
            self.progress.waiting(asked)
            # Before the downloads start, so a download that fails at once always takes `answered` back
            self._note_not_listed(con, asked)
            if jobs:
                pool = ThreadPoolExecutor(max_workers=min(DOWNLOAD_WORKERS, len(jobs)),
                                          thread_name_prefix="backpost-replay-get")
                batch_stop = threading.Event()
                last_activity = [time.monotonic()]
                active_socks: set = set()
                socks_lock = threading.Lock()

                def note_progress() -> None:
                    last_activity[0] = time.monotonic()

                def track_socket(sock, active: bool) -> None:
                    with socks_lock:
                        if active:
                            active_socks.add(sock)
                        else:
                            active_socks.discard(sock)

                def abort_sockets() -> None:
                    with socks_lock:
                        socks = list(active_socks)
                    for sock in socks:
                        try:
                            sock.shutdown(socket.SHUT_RDWR)
                        except OSError as exc:
                            warn("replays", exc, "stalled transfer shutdown", once="replays-abort-sock")
                        try:
                            # SocketIO holds _io_refs > 0 during read1(), so plain sock.close() defers
                            # closesocket() on Windows; _real_close() closes the handle and wakes read1().
                            real_close = getattr(sock, "_real_close", None)
                            if callable(real_close):
                                real_close()
                            else:
                                sock.close()
                        except OSError as exc:
                            warn("replays", exc, "stalled transfer close", once="replays-abort-close")

                pending = {pool.submit(self._download, *job, batch_stop=batch_stop,
                                       on_progress=note_progress, on_socket=track_socket): job for job in jobs}
                stalled = False
                try:
                    batch_deadline = time.monotonic() + DOWNLOAD_TIMEOUT_S + 2.0
                    first_arrival: float | None = None
                    while pending:
                        now_m = time.monotonic()
                        if first_arrival is not None:
                            stall_at = max(first_arrival, last_activity[0]) + BATCH_STALL_S
                            timeout = max(0.0, stall_at - now_m)
                        else:
                            timeout = max(0.0, batch_deadline - now_m)
                        done_futs, _ = wait_futures(pending, timeout=timeout, return_when=FIRST_COMPLETED)
                        if not done_futs:
                            now_m = time.monotonic()
                            if first_arrival is not None and now_m - last_activity[0] < BATCH_STALL_S:
                                continue  # A transfer received bytes recently: batch is moving, not stalled
                            stalled = True
                            batch_stop.set()
                            abort_sockets()
                            for fut, (_index, _entry, guid, _url, _final) in list(pending.items()):
                                fut.cancel()
                                self.progress.transfer_failed(guid)
                                failed.add(_norm(guid))
                                err = OSError(f"download stalled past {BATCH_STALL_S:g}s batch limit")
                                self._report("download", err)
                                if first_failure is None:
                                    first_failure = f"{type(err).__name__}: {err}"
                            pending.clear()
                            break
                        for fut in done_futs:
                            _index, _entry, guid, _url, final = pending.pop(fut)
                            last_activity[0] = time.monotonic()
                            try:
                                outcome = fut.result()
                            except Exception as exc:
                                self._report("download", exc)
                                failed.add(_norm(guid))
                                if first_failure is None:
                                    first_failure = f"{type(exc).__name__}: {exc}"
                                continue
                            if outcome == "abandoned":
                                continue
                            if outcome == "deferred" or not outcome:  # a match started: the rest waits for its end
                                self._pending = True
                                continue
                            if first_arrival is None:
                                first_arrival = time.monotonic()
                            if outcome == "saved":
                                self._record(con, guid, final)
                                count += 1
                                self._fire_saved()
                            elif outcome == "exists":
                                if final.is_file() and final.stat().st_size > 0:
                                    self._record(con, guid, final)
                                    self._fire_saved()
                finally:
                    if stalled:
                        batch_stop.set()
                        abort_sockets()
                    pool.shutdown(wait=not stalled, cancel_futures=stalled)
            if history:
                self._cover_owed(con)  # After the downloads, so the run waits for the replays they wrote
        except Exception as exc:
            damaged = isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError)
            self._failed = True
            self._report("database", exc)
        finally:
            self._close_own(con, own, damaged=damaged)
        self.last_failed = len(failed)
        self.last_count = count
        if not self._failed:
            self._refused = failed
        if first_failure is not None:
            self.last_error = first_failure
        elif not self._failed:
            self.last_error = None
        if failed:
            self._say(f"replays: fetched {count}; {len(failed)} failed: {first_failure}")
        else:
            if not self._failed:  # A clean fetch: the next failure of these kinds is logged again
                self._reported = {k for k in self._reported if not k.startswith(CLEARED_ON_SUCCESS)}
            self._say(f"replays: fetched {count}")
        if count > 0:
            self._fire_saved()
        return count

    def _store_history(self, con, history, asked_at: float) -> None:
        """Every listing entry in full (psynet.store_history), and which of them have no replay file. The first answer of
        a close also gives the log line that compares the count of waiting replays with the list. Never raises."""
        from backpost import paths, replay_count
        account, before, folders = self._account, None, []
        try:
            if self._closing and history and account and not self._compared:
                self._compared = True
                folders = paths.replay_watch_dirs(self.cfg)
                before = replay_count.seen(con, account, folders, now=asked_at, over=True)
        except Exception as exc:
            warn("replays", exc, "replay count at the close", once="replays-count-close")
        stored = psynet.store_history(con, history, account)  # Never raises
        if not stored or not account:
            return
        try:
            replay_count.store_no_file(con, history, account, asked_at)
            after = None if before is None else replay_count.seen(con, account, folders, now=asked_at, over=True)
            if after is not None:
                self._say(replay_count.close_line(before, after))
        except Exception as exc:
            con.rollback()  # No transaction stays open on a shared connection
            warn("replays", exc, "replay count at the close", once="replays-count-close")

    def _download(self, index: int, entry: dict, guid: str, url: str, final: Path, *,
                  batch_stop: threading.Event | None = None, on_progress=None, on_socket=None) -> str:
        """One replay to `final` on a pool thread: acquire one of DOWNLOAD_WORKERS fetcher-wide slots, stream
        to `<guid>.backpost-<pid>-<tid>.replay.tmp`, fsync, date it from its match, mark it written, and publish
        without overwriting a non-empty existing file. Returns 'saved', 'exists', 'deferred' (a match is live),
        or 'abandoned' (batch stopped); raises on a failed download (temp file removed). No database access here."""
        if batch_stop is not None and batch_stop.is_set():
            return "abandoned"
        if self._live():
            self.progress.transfer_put_off(guid)
            return "deferred"
        acquired = False
        while not acquired:
            if batch_stop is not None and batch_stop.is_set():
                return "abandoned"
            if self._stop.is_set():
                raise OSError("download cancelled: engine stopping")
            acquired = self._transfer_slots.acquire(timeout=0.1)
        tmp = final.parent / f"{guid}.backpost-{os.getpid()}-{threading.get_ident()}.replay.tmp"
        try:
            if batch_stop is not None and batch_stop.is_set():
                return "abandoned"
            if self._live():
                self.progress.transfer_put_off(guid)
                return "deferred"
            self.progress.transfer(guid)
            with self._folder_lock:  # one created-folder line across the pool threads
                self._ensure_folder(final.parent)  # A fresh install or fallback folder may not exist yet
            deadline = time.monotonic() + DOWNLOAD_TIMEOUT_S
            with tmp.open("wb") as fh:
                status = _get(url, fh, deadline=deadline, stop=self._stop, batch_stop=batch_stop,
                              in_match=self._live, on_progress=on_progress, on_socket=on_socket)
            if status in ("deferred", "abandoned"):
                try:
                    tmp.unlink()
                except OSError:  # silent: cleanup: temp file removal
                    pass
                if status == "deferred":
                    self.progress.transfer_put_off(guid)
                return status
            if batch_stop is not None and batch_stop.is_set():
                try:
                    tmp.unlink()
                except OSError:  # silent: cleanup: temp file removal
                    pass
                return "abandoned"
            stamp = _match_time(entry.get("start"))  # The file dates from its match
            if stamp is None:
                stamp = datetime.now().timestamp() - index  # history is newest first
            os.utime(tmp, (stamp, stamp))
            with self._state_lock:  # Before the rename, so the watcher never sees it unrecorded
                self._wrote.add(final.name.lower())
            if not _publish_new(tmp, final):
                with self._state_lock:
                    self._wrote.discard(final.name.lower())
                try:
                    tmp.unlink()
                except OSError:  # silent: cleanup: temp file removal
                    pass
                if final.is_file() and final.stat().st_size > 0:
                    self.progress.saved(guid)
                return "exists"
            self.progress.saved(guid)
        except Exception:
            if batch_stop is None or not batch_stop.is_set():
                self.progress.transfer_failed(guid)
            with self._state_lock:
                if not final.exists():
                    self._wrote.discard(final.name.lower())
            try:
                tmp.unlink()
            except OSError:  # silent: cleanup: temp file removal
                pass
            if batch_stop is not None and batch_stop.is_set():
                return "abandoned"
            raise
        finally:
            self._transfer_slots.release()
        return "saved"

    @staticmethod
    def _wall_epoch() -> float:
        return datetime.fromisoformat(_wall()).timestamp()

    def _answered(self) -> bool:
        """The last fetch got a match history that can tell what became of a missing replay. An empty one cannot: a
        match was played, so the list came too early or is wrong."""
        return self._history_read and bool(self._history)

    def _sort_missing(self, con, candidates: dict[int, dict[str, float]]) -> dict[int, dict[str, _Missing]]:
        """Per run of `candidates` (_expected), what the last match history says of each replay that is not here. A file
        in the replay folder is here, also when nothing has read it yet.
        The order decides: a cancelled match is never waited for or counted as lost, and a match that just ended is late
        before it is too old, so a PC clock behind PsyNet's never takes the newest replay for a lost one."""
        missing = self._not_here(con, candidates)
        cancelled = self._cancelled(con, {guid for ends in missing.values() for guid in ends})
        has_file = {_norm(e.get("guid")): bool(e.get("replay_url")) for e in self._history}
        starts = [at for e in self._history if (at := _match_time(e.get("start"))) is not None]
        oldest = min(starts) if starts and len(self._history) >= HISTORY_SIZE else None

        def kind(guid: str, ended: float) -> str:
            if has_file.get(guid):
                return LISTED
            if guid in cancelled:
                return CANCELLED
            if self._history_at < ended + LATE_S:
                return LATE
            if oldest is not None and ended < oldest and guid not in has_file:
                return TOO_OLD
            return UNLISTED

        return {sid: {guid: _Missing(kind(guid, ended), ended) for guid, ended in ends.items()}
                for sid, ends in missing.items()}

    def _not_here(self, con, runs: dict[int, dict]) -> dict[int, dict]:
        """The matches of `runs` (_expected) whose replay is not fetched, not stored as a game and not in the replay
        folder; a run with none is left out."""
        known = self._known(con) if runs else set()
        return {sid: rest for sid, found in runs.items()
                if (rest := {guid: what for guid, what in found.items()
                             if guid not in known and not self._on_disk(guid)})}

    def _on_disk(self, guid: str) -> Path | None:
        """Path to an existing non-empty `<guid>.replay` in `_target_dir()`, else None."""
        name = safe_guid(guid)
        if name is None:
            return None
        file = self._target_dir() / f"{name}.replay"
        try:
            return file if fsutil.is_file(file) and file.stat().st_size > 0 else None
        except OSError as exc:
            warn("replays", exc, "replay file check", once="replays-on-disk")
            return None

    @staticmethod
    def _cancelled(con, guids: set[str]) -> set[str]:
        """The matches of `guids` that Rocket League cancelled: their first stored MatchEnded names no contest
        (live.is_no_contest). A forfeited or a short match has a winner, so neither the score nor the length can
        tell."""
        from backpost.live import is_no_contest
        first: dict[str, bool] = {}
        for guid, data in con.execute(
                "SELECT match_guid, data FROM live_events WHERE event = 'MatchEnded' AND json_valid(data) "
                "AND match_guid IN (SELECT value FROM json_each(?)) ORDER BY received_at, rowid",
                (json.dumps(sorted(guids)),)):
            first.setdefault(guid, is_no_contest(json.loads(data)))
        return {guid for guid, cancelled in first.items() if cancelled}

    def _history_gap(self, con, found: dict[int, dict[str, _Missing]]) -> bool:
        """Store how many replays of each run are TOO_OLD: a meta row the Session page shows, and one log line when the
        count is new. False when that failed (one line). Never raises."""
        from backpost import debrief
        try:
            for sid, guids in found.items():
                key, gone = HISTORY_GAP_KEY.format(sid), sum(m.kind == TOO_OLD for m in guids.values())
                stored = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
                if not gone or (stored is not None and stored[0] == str(gone)):
                    continue
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(gone)))
                con.commit()
                self._say(f"replays: {debrief.plural(gone, 'match')} older than PsyNet's 20-match history")
        except Exception as exc:
            con.rollback()  # No transaction stays open on a shared connection
            self._report("history gap", exc)
            return False
        return True

    def _to_come(self, con, expected, others) -> tuple[dict[int, dict[str, _Missing]], dict[int, set[str]]]:
        """Per run of _expected's two answers, the matches whose replay is not here and can still come: (those of the
        signed-in account, those of another one, which only that account's sign-in brings). A cancelled match has no
        replay to come, and neither has one too old for the list. Its count is stored here for the No replay note
        (_history_gap): until that works it stays, so that a later fetch stores it."""
        found = self._sort_missing(con, expected)
        gone = (CANCELLED, TOO_OLD) if self._history_gap(con, found) else (CANCELLED,)
        away = self._not_here(con, others)
        cancelled = self._cancelled(con, {guid for guids in away.values() for guid in guids}) if away else set()
        return ({sid: {guid: m for guid, m in guids.items() if m.kind not in gone} for sid, guids in found.items()},
                {sid: guids.keys() - cancelled for sid, guids in away.items()})

    def _unread(self, con, guids: set[str]) -> set[str]:
        """The matches of `guids` whose replay file is here and was not read yet."""
        from backpost import focus, paths
        files = {str(found): guid for guid in guids if (found := self._on_disk(guid)) is not None}
        for guid, path in con.execute("SELECT guid, path FROM fetched_replays"):
            if (key := _norm(guid)) not in guids or not path:
                continue
            p = Path(path)
            if paths.dir_exists(p.parent, warn_module="replays", warn_label="unread replay folder check",
                                once="replays-unread-dir"):
                files[str(p)] = key
        read = {_norm(g) for (g,) in con.execute("SELECT match_guid FROM games WHERE match_guid IS NOT NULL")}
        try:
            pending = focus.unprocessed(con, files)
        except OSError as exc:
            warn("replays", exc, "unread replay check", once="replays-unread-check")
            pending = []
        return {files[path] for path in pending} - read

    @staticmethod
    def _never_coming(con, guids: set[str]) -> set[str]:
        """The matches of `guids` that no page calls "Replay coming", marked or not: the player left them or they were
        cancelled, or their playlist is not counted (matches.match_list, matches.live_note)."""
        from backpost.matches import _is_not_counted_playlist
        return {_norm(guid) for guid, outcome, playlist in con.execute(
            "SELECT match_guid, outcome, playlist FROM matches WHERE REPLACE(UPPER(match_guid), '-', '') IN "
            "(SELECT value FROM json_each(?))", (json.dumps(sorted(guids)),))
            if outcome in (None, "abandoned") or _is_not_counted_playlist(playlist)}

    def _settle_marks(self) -> bool:
        """Each FETCH_OWED_KEY mark keeps the matches whose replay can still come (_to_come) or is here and not read
        yet; with none left it goes. After each fetch, and before a timed one. True while the timer has a reason to ask
        with this sign-in: a download of the last good fetch failed, or a match of a mark is listed and not here, each
        until its timed tries are over (_tried_out); or a match of a mark ended less than TIMED_ASK_S ago, or the
        account is new. A mark's match that no page calls "Replay coming" (_never_coming, or its session is in 'error')
        is no reason. Never raises: False with one line when the database cannot be read, which could not store a
        replay either."""
        wanted = False
        try:
            con, own = self._connection()
            damaged = False
            try:
                marks, tried_out = owed_marks(con), self._tried_out(con)
                failing = self._refused - tried_out
                wanted = bool(failing) and not failing <= self._known(con)
                if not marks:
                    return wanted
                expected, others = self._expected(con, list(marks))
                coming, away = self._to_come(con, expected, others)
                named = {sid: mark.guids if mark.guids is not None
                         else expected.get(sid, {}).keys() | others.get(sid, {}).keys() for sid, mark in marks.items()}
                everything, now = set().union(*named.values()), self._wall_epoch()
                unread, silent = self._unread(con, everything), self._never_coming(con, everything)
                failed = {sid for (sid,) in con.execute("SELECT id FROM rl_sessions WHERE state = 'error'")}
                for sid, mark in marks.items():
                    ours, theirs = named[sid] & coming.get(sid, {}).keys(), named[sid] & away.get(sid, set())
                    left = ours | theirs | named[sid] & unread
                    asks = () if sid in failed else ((guid, coming[sid][guid]) for guid in ours - silent)
                    wanted = (wanted or any(guid not in tried_out if m.kind == LISTED else now < m.ended + TIMED_ASK_S
                                            for guid, m in asks)
                              or (bool(theirs) and self._new_account()))
                    # Only the value that was read is changed: another process may have dropped or settled it since
                    at = (FETCH_OWED_KEY.format(sid), mark.value)
                    if not left:
                        con.execute("DELETE FROM meta WHERE key = ? AND value = ?", at)
                    elif left != mark.guids:
                        con.execute("UPDATE meta SET value = ? WHERE key = ? AND value = ?",
                                    (_owed_value(mark.since, left), *at))
                con.commit()
            except Exception as exc:
                damaged = isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError)
                con.rollback()  # No transaction stays open on a shared connection
                raise
            finally:
                self._close_own(con, own, damaged=damaged)
        except Exception as exc:
            self._report("replay mark", exc)
            return False
        return wanted

    def _owed_at_release(self, closing: list[int]) -> dict[int, str]:
        """The FETCH_OWED_KEY values of the closing runs with a replay that a later fetch may still bring, however their
        close ended: it failed, the match was not listed yet, or Rocket League started again first. Another account's
        matches count for a run whose close got no history. None after a sign-out: nothing fetches then. A run that
        cannot be judged gets the time alone, so no release waits for this (one line). Never raises."""
        if self.signed_out and not self._sign_in_expired:
            return {}
        since = _wall()
        try:
            con, own = self._connection()
            try:
                coming, away = self._to_come(con, *self._expected(con, closing))
            finally:
                if own:
                    con.close()
        except Exception as exc:
            self._report("replay mark", exc)
            return dict.fromkeys(closing, since)
        left = {sid: coming.get(sid, {}).keys() | (set() if sid in self._listed else away.get(sid, set()))
                for sid in closing}
        return {sid: _owed_value(since, guids) for sid, guids in left.items() if guids}

    def _missing(self, con) -> dict[int, set[str]]:
        """Per closing run, the normalised GUIDs of its expected replays (_expected) not fetched or stored
        yet. A match played on another account is logged once and never expected."""
        candidates, others = self._expected(con)
        for found in others.values():
            for key, (guid, player_id) in found.items():
                if f"other:{key}" not in self._reported:
                    self._reported.add(f"other:{key}")
                    self._say(OTHER_ACCOUNT_LINE.format(guid, player_id))
        known = self._known(con) if candidates else set()
        return {sid: rest for sid, ends in candidates.items() if (rest := ends.keys() - known)}

    @staticmethod
    def _known(con) -> set[str]:
        """The normalised GUIDs of the replays fetched or stored as a game."""
        known = {_norm(g) for (g,) in con.execute("SELECT guid FROM fetched_replays")}
        return known | {_norm(g) for (g,) in con.execute("SELECT match_guid FROM games WHERE match_guid IS NOT NULL")}

    def _note_not_listed(self, con, asked) -> None:
        """After an answered match history, for the Session page: the closing runs' expected replays that are neither
        here nor in `asked` (the downloads of this fetch), late or never to come, and their matches of another account.
        Then the answer itself, and whether it misses the match that just ended. Never raises."""
        if not self._closing:
            return
        try:
            candidates, others = self._expected(con)
            here = {_norm(guid) for guid in asked}
            missing = self._sort_missing(con, candidates)
            for sid, guids in missing.items():
                never = {guid for guid, m in guids.items() if m.kind in (CANCELLED, TOO_OLD)}
                self.progress.not_listed(sid, guids.keys() - here - never)
                self.progress.not_listed(sid, never - here, never=True)
            for sid, found in others.items():
                self.progress.not_listed(sid, found, other_account=True)
            if self._history:
                late = any(m.kind == LATE for guids in missing.values() for m in guids.values())
                self.progress.answered(self._closing, late=late)
        except Exception as exc:
            warn("replays", exc, "replays not listed yet", once="replays-not-listed")

    def _expected(self, con, sids=None) -> tuple[dict[int, dict[str, float]], dict[int, dict[str, tuple[str, str]]]]:
        """Per run of `sids` (None: the closing runs), {normalised GUID: the match's end (epoch s)} of the replays its
        close fetch expects, and {normalised GUID: (GUID, account)} of its matches played on another account. Expected:
        ledger matches ended inside [run start, run end + RUN_END_PAD], not a no-replay playlist (abandoned included),
        played on the signed-in account (player_id NULL = older rows)."""
        from backpost import focus
        runs = []
        for sid in self._closing if sids is None else sids:
            row = con.execute("SELECT started_at, ended_at FROM rl_sessions WHERE id = ?", (sid,)).fetchone()
            start = focus.stored_local(row[0]) if row else None
            if start is None:
                continue
            end = focus.stored_local(row[1])
            runs.append((sid, start, end + focus.RUN_END_PAD if end is not None else None))
        if not runs:
            return {}, {}
        min_start = min(s for _, s, _ in runs)
        max_end = None if any(e is None for _, _, e in runs) else max(e for _, _, e in runs)
        lo, hi = focus._sql_window(min_start, max_end, utc=False)
        ledger = con.execute(
            "SELECT match_guid, ended_at, playlist, player_id FROM matches "
            f"WHERE match_guid IS NOT NULL AND {focus._range_sql('ended_at', hi)}",
            (lo,) if hi is None else (lo, hi)).fetchall()
        account = (self._account or "").lower()
        candidates: dict[int, dict[str, float]] = {}
        others: dict[int, dict[str, tuple[str, str]]] = {}
        for sid, start, end in runs:
            for guid, ended, playlist, player_id in ledger:
                when = focus.stored_local(ended)
                if when is None or when < start or (end is not None and when > end):
                    continue
                if playlist in NO_REPLAY_PLAYLISTS:
                    continue
                if player_id and account and str(player_id).lower() != account:
                    others.setdefault(sid, {})[_norm(guid)] = (guid, player_id)
                    continue
                candidates.setdefault(sid, {})[_norm(guid)] = when.timestamp()
        return candidates, others

    def arrived(self, guid) -> bool:
        """The match's own replay is here: <guid>.replay in the demos folder, a fetched_replays row or
        a games row with its MatchGUID. Never raises (False)."""
        key = _norm(guid)
        if not key:
            return False
        try:
            for candidate in (guid, key):  # An unsafe id names no file to probe
                if self._on_disk(candidate) is not None:
                    return True
            if isinstance(self.con, sqlite3.Connection):
                con, own = self.con, False
            else:
                path = Path(self.con)
                if not path.is_file():
                    return False
                con, own = db.connect_readonly(path, timeout=2.0), True
            try:
                raw = str(guid)
                if con.execute("SELECT 1 FROM fetched_replays WHERE guid = ? OR guid = ? LIMIT 1",
                               (key, raw)).fetchone() is not None:
                    return True
                if con.execute("SELECT 1 FROM fetched_replays WHERE REPLACE(UPPER(guid), '-', '') = ? LIMIT 1",
                               (key,)).fetchone() is not None:
                    return True
                if con.execute("SELECT 1 FROM games WHERE match_guid = ? "
                               "OR (match_guid IS NOT NULL AND REPLACE(UPPER(match_guid), '-', '') = ?) LIMIT 1",
                               (key, key)).fetchone() is not None:
                    return True
            finally:
                if own:
                    con.close()
        except Exception as exc:
            warn("replays", exc, "arrival check", once="replays-arrived")
        return False

    def closing(self) -> bool:
        """A close is owed or running: Rocket League's exit is being debounced, or run ids are in
        CLOSING waiting for (or retrying) their close fetch. Or the last RL check still says running (exit not
        seen yet), or the close try after the debounce has not run yet, so a notice waits for the close fetch of
        that exit."""
        return (self._was_running is not False or self._closed_at is not None or bool(self._closing)
                or self._close_try_owed)

    def wrote(self, file_name: str) -> bool:
        """True only for a final `<guid>.replay` this fetcher renamed into the demos folder this run (the
        watcher skips the settle wait for it; the file is complete once renamed)."""
        with self._state_lock:
            return str(file_name).lower() in self._wrote

    def _store_rank(self, con, skills, account_id="", *, write_counters: bool = True,
                    read_ts: str | None = None) -> None:
        """Ranked 1v1/2v2/3v3 MMR from the session's skills as a psynet mmr snapshot, only when it changed; one
        log line per stored value. The row carries the signed-in account ('Epic:<hex>' from the session's
        raw account_id) and "changed" compares with that account's own last row (mmr, tier and division).
        When `write_counters` is True and an account is signed in, also records each entry's MatchesPlayed
        counter (independent of tier/MMR/change guards and under its own error guard). Rank fields are plain ints; an
        entry with a text, float or bool one writes no row."""
        account = _epic_id(account_id)
        for entry in skills or ():
            # One guard per entry: a bad entry is reported and the entries after it still write their rows
            try:
                fields = [0 if entry.get(k) is None else _plain_int(entry.get(k))
                          for k in ("playlist", "mmr", "tier", "division")]
                if None in fields:
                    continue  # a text, float or bool number is no rank value: never coerced
                playlist, mmr, tier, division = fields
                if playlist not in RANK_NAMES or tier <= 0 or not 0 <= mmr <= db.MMR_MAX:
                    continue
                if db.last_rank(con, playlist, account_id=account) == (mmr, tier, division):
                    continue  # A row only when the mmr, the tier or the division changed
                db.insert_mmr(con, playlist, mmr, source="psynet", account_id=account, tier=tier, division=division)
                con.commit()
                self._say(f"replays: rank {RANK_NAMES[playlist]} mmr {mmr} (tier {tier} div {division})")
            except Exception as exc:
                try:
                    if con.in_transaction:
                        con.rollback()
                except Exception as rb_exc:
                    warn("replays", rb_exc, "rank rollback")
                self._report("rank", exc)
        if write_counters and account:
            self._store_counters(con, skills, account, read_ts=read_ts)

    def _store_counters(self, con, skills, account: str, *, read_ts: str | None = None) -> None:
        """Record MatchesPlayed counters from a fresh skills read (RANK_NAMES playlists only; entries without
        MatchesPlayed in `keys` are skipped). Own try/report guard so a fault never stops mmr snapshots."""
        stamp = read_ts or _wall()
        try:
            wrote = False
            for entry in skills or ():
                parsed = _entry_counter(entry)
                if parsed is None:
                    continue
                playlist, matches, pm, pmp = parsed
                db.record_games_counter(con, account, playlist, matches, stamp,
                                        placement_matches=pm, placement_matches_played=pmp)
                wrote = True
            if wrote:
                con.commit()
        except Exception as exc:
            try:
                if con.in_transaction:
                    con.rollback()
            except Exception as rb_exc:
                warn("replays", rb_exc, "counter rollback")
            self._report("counter", exc)

    @staticmethod
    def _record(con, guid: str, path: Path) -> None:
        # Offset-aware, so the DST fall-back hour compares right (old naive rows stay readable)
        con.execute("INSERT OR REPLACE INTO fetched_replays(guid, fetched_at, path) VALUES (?, ?, ?)",
                    (guid, _wall(), str(path)))
        con.commit()

    def _timer_due(self, now: float) -> bool:
        if now >= self._next_timer:
            self._next_timer = now + TIMER_S + random.uniform(0.0, JITTER_S)
            return True
        return False

    def _live_now(self) -> bool:
        """live_up() read safely (None or an error: False)."""
        fn = self.live_up
        if fn is None:
            return False
        try:
            return bool(fn())
        except Exception as exc:
            warn("replays", exc, "live connected check", once="replays-live-up")
            return False

    def _rl_is_running(self) -> bool:
        fn = self.rl_running
        if fn is None:
            from backpost import opener
            fn = opener.rl_running_strict  # An unreadable process list raises, it never means "not running"
        return bool(fn())

    def tick(self, now: float) -> None:
        """One iteration of the fetch loop: the Rocket League check every RL_CHECK_S, then at most one fetch. None
        after Windows ended the session (end_session)."""
        if self._ended:
            return
        if not self._owed_checked:
            self._owed_checked = True
            self.progress.discard_all()  # An earlier engine's states; the runs it left closing begin again below
            self._reown_fetching()
            self._clear_marks_if_signed_out(aged=True)  # A mark past FETCH_OWED_DAYS goes also when no fetch runs
        live = self._live_now()
        if live and not self._live_was:
            self._next_rl = now  # A Stats API connect proves Rocket League runs: the run row opens at this tick
            self._fast_until = None
        elif self._live_was and not live:  # The Stats API dropped: Rocket League is likely closing
            self._fast_until = now + RL_FAST_WINDOW_S
            self._next_rl = min(self._next_rl, now)
        self._live_was = live
        if now >= self._next_rl:
            self._next_rl = now + RL_CHECK_S
            from backpost import opener
            # While RL is closed (idle) the poll reads the process-wide shared answer (at most one
            # snapshot per NOT_SEEN_TTL_S = 5 s). While RL runs, during the fast post-live-drop window, and during
            # the close debounce, fresh_checks() runs (a held handle still answers via WaitForSingleObject with zero
            # snapshots; without a handle it avoids SEEN_TTL_S = 2 s hiding an exit).
            fast = self._closed_at is not None or (self._fast_until is not None and now < self._fast_until)
            scope = opener.fresh_checks() if (fast or self._was_running is True) else opener.shared_checks()
            try:
                with scope:
                    running = self._rl_is_running()
            except Exception as exc:
                warn("replays", exc, "Rocket League running check", once="replays-rl-running")
                running = self._was_running
            if self._was_running and running is False:
                self._closed_at, self._list_owed = now, True
                self._exit_wall = _wall()
                if self._session_id is not None:  # Before its end is written, so a failure of that write shows too
                    self._show_progress([self._session_id], exit_ago=self.clock() - now)
                self._fire_exit()
            if running:
                if self._closed_at is not None:
                    self.progress.end(self._session_id)  # It does not close after all
                    self._fire_relaunch()
                if self._was_running is False:
                    self.progress.drop_activity()
                self._rl_ran = True  # The next timed fetch runs (unknown counts too: never skip on a doubt)
                self._closed_at, self._left_open, self._close_try_owed, self._close_writes = None, False, False, 0
                self._psy_auth = None  # A session kept for a close never outlives a relaunch
                self._close_skills, self._close_skills_ts, self._close_counters_done = None, None, False
                if running is True:
                    self._open_session()
                if self._closing and self._close_retry_at is not None:
                    self._finish_close()  # Rocket League started again: the retries stop
            elif running is False and self._was_running is None and self._open_left():
                # a run left open by an engine stopped mid-run: it ends at its last known activity
                self._closed_at, self._exit_wall, self._left_open, self._list_owed = now, None, True, True
            self._was_running = running
            if self._closed_at is not None or (self._fast_until is not None and now < self._fast_until):
                self._next_rl = now + RL_FAST_CHECK_S  # Closing: every reading counts toward the debounce
        self._keep_watch(now, live)
        if self._release_at is not None and now >= self._release_at and not self._live():
            self._release_at = None
            if self._closing:
                self._finish_close()  # A failed release write, tried again on its own (Rocket League may run, no match)
        running = self._was_running is not False  # unknown counts as running: no sign-in
        waiting = self._closed_at is not None and now - self._closed_at < RL_CLOSE_DEBOUNCE_S
        if self._live():
            if self._timer_due(now) and not running and not waiting:
                self._pending = True
            return
        if running or waiting:
            self._timer_due(now)  # timer / startup due times pass without a sign-in while RL runs or closes
            self._pending = False  # Rocket League closing fetches everything missing
            return
        with self._fetch_state_lock:
            if self._async_fetch and self._fetch_active:
                return  # Keep _close_retry_at and _pending intact until the active transfer finishes
            timer = self._timer_due(now)
            if timer and self._timer_skip():
                timer = False  # No sign-in for nothing; the due time passes as while Rocket League runs
                self.timer_skips += 1
                self._drop_fetch_marks()  # A fetch drops the marks past FETCH_OWED_DAYS, and none comes now
            trigger = timer or self._pending
            if self._closed_at is not None and now - self._closed_at >= RL_CLOSE_DEBOUNCE_S:
                base = self._closed_at
                self._close_try_owed = True
                self._closed_at, self._fast_until = None, None
                self._next_rl = now + RL_CHECK_S
                whole = not self._left_open and not self._close_writes  # Seen from the exit on, its end written at once
                closed = self._close_session()
                if closed is None:
                    # The write failed (one line): no close fetch yet. The run stays open with its exit seen, and its
                    # close is tried again after one more debounce, CLOSE_TRIES times in a row; then it is left open as
                    # before (the next Rocket League launch or engine start closes it) and the close fetch runs
                    self._close_writes += 1
                    self.progress.retried()
                    if self._close_writes < CLOSE_TRIES:
                        self._close_try_owed, self._closed_at, trigger, self._pending = False, now, False, False
                    else:
                        self._close_writes, trigger = 0, True
                        self.progress.end(self._session_id)
                        with self._session_lock:
                            self._session_id, self._exit_wall, self._left_open = None, None, False
                else:
                    trigger = True
                    self._close_writes = 0
                    self._release_at, self._release_writes = None, 0  # this close's release takes every closing run
                    self._closing.extend(sid for sid in closed if sid not in self._closing)
                    self._psy_auth = {}
                    self._close_skills, self._close_skills_ts, self._close_counters_done = None, None, False
                    self._close_tries, self._close_retry_at, self._close_base = 0, None, base
                    self._show_progress(closed, exit_ago=self.clock() - base if whole else None)
                    self._close_again(closed)
            if self._closing and self._close_retry_at is not None:
                if now < self._close_retry_at:
                    trigger = False  # The retry waits; the ids stay in CLOSING
                else:
                    self._close_retry_at, trigger = None, True
            if trigger and self._async_fetch:
                self._fetch_active = True
                self._fetch_thread = threading.Thread(
                    target=self._run_triggered_fetch, args=(now,),
                    name="backpost-replay-transfer", daemon=True)
                self._fetch_thread.start()
                return
        if trigger:
            self._run_triggered_fetch_sync(now)

    def _keep_watch(self, now: float, linked: bool) -> None:
        """The stretch in which this engine saw every match goes on (replay_count.Watch). Runs during a match only
        until the first stretch row commits, so a break before this engine is recorded before the match ends.
        Never raises."""
        if self._was_running is None or (self._live() and self._watch.recorded):
            return
        try:
            self._watch.tick(self._connection, running=self._was_running, linked=linked, clock=now,
                             wall=self._wall_epoch())
        except Exception as exc:
            warn("replays", exc, "replay count watch", once="replays-count-watch")

    def _run_triggered_fetch_sync(self, now: float) -> None:
        self._failed = self._history_read = False  # A fetch that Rocket League stops leaves both as they are
        try:
            self.fetch_now(manual=False)
        finally:
            with self._fetch_state_lock:
                if self._busy and self.last_error == "busy":  # A busy close fetch re-arms (pending)
                    self.progress.retried()
                else:
                    self._after_close_try(now)
                    self._close_try_owed = False

    def _run_triggered_fetch(self, now: float) -> None:
        try:
            self._run_triggered_fetch_sync(now)
        except Exception as exc:
            self._report("fetch", exc)
        finally:
            with self._fetch_state_lock:
                self._fetch_active = False
            self._wake.set()
            self._fire_saved()

    def _after_close_try(self, now: float) -> None:
        """A close fetch that failed, or after which a closing run still misses a replay that can come, keeps its ids in
        CLOSING and is tried again at CLOSE_RETRY_AT_S after the RL exit seen (an owed close: after its first try),
        CLOSE_TRIES tries in all. An answered match history (_sort_missing) ends the wait for a cancelled match and for
        one too old for the list (_history_gap) at once, and for a late one LATE_S after its end. Without an answer
        every missing replay can still come. Then one line (gave up, or N not published yet) and the ids are released:
        the runs go 'analysing'. A GameUpdated failure is not retried and releases them at once."""
        if not self._closing:
            return
        if self._close_base is None:
            self._close_base = now
        self._close_tries += 1
        if not self._failed:
            self.progress.step(self._closing, None)
        if self._game_updated or (not self._failed and self.last_error == "signed out"):
            self._finish_close()
            return
        again, until = self._failed, None  # One more try; the time (epoch s) after which it is for nothing
        owed = 0  # The replays that a later fetch may bring
        if not self._failed:
            try:
                con, own = self._connection()
                try:
                    owed = sum(len(guids) for guids in self._missing(con).values())
                    again = owed > 0
                    if again and self._answered():
                        found = self._sort_missing(con, self._expected(con)[0])
                        self._history_gap(con, found)
                        rest = [m for guids in found.values() for m in guids.values()
                                if m.kind not in (CANCELLED, TOO_OLD)]
                        late = [m.ended for m in rest if m.kind == LATE]
                        owed, again = len(rest), any(m.kind in (LISTED, LATE) for m in rest)
                        if late and not any(m.kind == LISTED for m in rest):
                            until = max(late) + LATE_S
                finally:
                    if own:
                        con.close()
            except Exception as exc:
                self._report("expected replays", exc)
        if self._was_running is True:
            self._finish_close()
            return
        if again and self._close_tries < CLOSE_TRIES:
            due, last = self._close_base + CLOSE_RETRY_AT_S[self._close_tries - 1], self._close_tries == CLOSE_TRIES - 1
            if until is not None:  # The schedule's steps are up to 40 s apart: its last one comes forward to the limit
                end = self.clock() + until - self._wall_epoch()
                due, last = min(due, end), last or end <= due
            self._close_retry_at = max(due, now + 1.0)
            # From the clock, not from `now`: the fetch took its time
            self.progress.next_check(self._closing, self._close_retry_at - self.clock(), last=last)
            return
        if self._failed:
            self._timer_owed = True  # The next timed fetch runs (the line below says so)
            self._say(f"replays: close fetch gave up after {self._close_tries} tries ({self.last_error}); "
                      "the next timer fetch tries again")
        elif owed:
            self._timer_owed = True  # The next timed fetch runs for the matches not published yet
            self._say(NOT_PUBLISHED_LINE.format(owed))
        if not self._game_blocked:  # The tries are over, so the next start of the game cuts nothing off
            self._list_owed = False
        self._finish_close()

    def _finish_close(self) -> None:
        """Release the closing ids: their runs leave 'fetching' for 'analysing' (watcher.advance_sessions takes them
        from there), then they leave CLOSING. A run whose gap cover is owed (GAP_OWED_KEY: an earlier engine left it
        open) first takes the matches played after it while no engine ran (_cover_gap), in the same commit; its
        mark goes only when a fetch of this close got the match history and the cover finished (else a later
        fetch covers it, _cover_owed). Never raises. A failed write (one line per kind) is rolled back and changes
        nothing: the runs stay 'fetching' and their ids stay in CLOSING. The close fetch is over (its retries stop and
        its session is dropped); the write alone is tried again after one more debounce (no fetch, also while Rocket
        League runs, never in a match), CLOSE_TRIES times in a row; then the next fetch releases them (the timed one
        runs). The same commit marks the runs with a replay that can still come (FETCH_OWED_KEY)."""
        closing = list(self._closing)
        self.progress.fetch_over(closing)
        owed = self._owed_at_release(closing)  # Before the release's own writes: it can commit a count
        try:
            con, own = self._connection()
            try:
                marks = self._gap_marks(con)
                for sid in closing:
                    if sid in marks:
                        if self._cover_gap(con, sid, marks[sid]) and sid in self._listed:
                            con.execute("DELETE FROM meta WHERE key = ?", (GAP_OWED_KEY.format(sid),))
                    con.execute("UPDATE rl_sessions SET state = 'analysing' WHERE id = ? AND state = 'fetching'",
                                (sid,))
                    if sid in owed:
                        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                                    (FETCH_OWED_KEY.format(sid), owed[sid]))
                con.commit()
            except Exception:
                con.rollback()  # No transaction stays open on a shared connection
                raise
            finally:
                if own:
                    con.close()
        except Exception as exc:
            self._report("session", exc)
            self.progress.retried()
            self._close_retry_at, self._psy_auth = None, None
            self._close_skills, self._close_skills_ts, self._close_counters_done = None, None, False
            self._close_tries = CLOSE_TRIES  # its retries are spent: a later fetch is one try, then releases them
            self._release_writes += 1
            if self._release_writes < CLOSE_TRIES:
                self._release_at = self.clock() + RL_CLOSE_DEBOUNCE_S
            else:
                self._release_at, self._release_writes, self._timer_owed = None, 0, True
            return
        if self._list_owed and owed:  # The game started before the list came
            self._cut_run = max(owed)
        self._closing = [sid for sid in self._closing if sid not in closing]
        self._release_at, self._release_writes = None, 0
        self._close_tries, self._close_retry_at, self._close_base = 0, None, None
        self._compared = False
        self._psy_auth = None  # the close is over (or Rocket League started again): the kept session is dropped
        self._close_skills, self._close_skills_ts, self._close_counters_done = None, None, False
        for sid in closing:
            CLOSING.discard(sid)
            self._listed.discard(sid)

    def _close_again(self, closed: list[int]) -> None:
        """The run whose close was cut off closes again with this one, so that the Session page opens on it and shows its
        download (watcher.advance_sessions). Only when no match was played since: a run in `closed` with a match has its
        own page. The replays come either way. Never raises: a failed write is one line and changes nothing."""
        from backpost import focus
        sid, self._cut_run = self._cut_run, None
        if sid is None or sid in self._closing:
            return
        try:
            con, own = self._connection()
            try:
                for run in closed:
                    window = con.execute("SELECT started_at, ended_at FROM rl_sessions WHERE id = ?", (run,)).fetchone()
                    if focus.run_games(con, *window) or focus.run_live_only(con, *window):
                        return
                if self.on_close_again is not None:
                    self.on_close_again(sid)  # Before the watch loop can see the new state and signal the app
                again = con.execute("UPDATE rl_sessions SET state = 'fetching', app_opened_at = NULL WHERE id = ? "
                                    "AND state IN ('analysing', 'ready', 'error')", (sid,)).rowcount
                con.commit()
            except Exception:
                con.rollback()  # No transaction stays open on a shared connection
                raise
            finally:
                if own:
                    con.close()
        except Exception as exc:
            self._report("session", exc)
            return
        if again:
            CLOSING.add(sid)
            self._closing.append(sid)
            self._show_progress([sid])
            self._fire_saved()  # The watch loop may sleep long while the game is closed

    def _cover_owed(self, con) -> None:
        """After a fetch that got the match history. Each run whose gap cover is still owed (GAP_OWED_KEY: its
        close fetch got no history, maybe in an earlier engine) and whose close is over takes its gap now (_cover_gap; a
        'ready', 'empty' or 'error' run whose end moves is 'analysing' again, so watcher.advance_sessions judges it
        again once the replays this fetch wrote are games), and its mark goes when the cover finished. A run whose
        close fetch is owed or running keeps its mark for _finish_close. Never raises."""
        try:
            marks = self._gap_marks(con)
            for sid, bound in marks.items():
                if sid in CLOSING or sid in self._closing:
                    continue
                row = con.execute("SELECT state FROM rl_sessions WHERE id = ?", (sid,)).fetchone()
                if row is not None and row[0] in ("playing", "fetching"):
                    continue  # its close fetch is owed: _finish_close covers it
                if row is not None and not self._cover_gap(con, sid, bound):
                    continue  # the cover failed (one line): the mark stays for the next fetch with the history
                con.execute("DELETE FROM meta WHERE key = ?", (GAP_OWED_KEY.format(sid),))
            if marks:
                con.commit()
        except Exception as exc:
            self._report("session gap", exc)

    def _gap_marks(self, con) -> dict[int, str]:
        """The runs whose gap cover is owed (meta GAP_OWED_KEY) -> the gap's bound as stored; none when the
        marks cannot be read (one line). Never raises."""
        prefix = GAP_OWED_KEY.format("")
        out: dict[int, str] = {}
        try:
            rows = con.execute("SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
                               (len(prefix), prefix)).fetchall()
        except Exception as exc:
            self._report("session gap", exc)
            return out
        for key, value in rows:
            sid = str(key)[len(prefix):]
            if sid.isdigit():
                out[int(sid)] = value
        return out

    def _owe_gap(self, con, ids) -> None:
        """Runs closed by this engine after an earlier one left them open (no exit seen:
        'playing' at this start, or 'fetching' with their close fetch owed) are owed their gap cover: one GAP_OWED_KEY
        mark each, with this engine's start as the gap's bound. The caller commits, in the same transaction as its run
        change (both or neither), and reports a failed write: this raises it."""
        if not ids:
            return
        con.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        [(GAP_OWED_KEY.format(sid), self._born) for sid in ids])

    def _cover_gap(self, con, sid: int, bound_at) -> bool:
        """Run `sid`, whose gap cover is owed (GAP_OWED_KEY), takes the matches PsyNet lists (psynet_matches, the
        signed-in account) that started after its end and before the next run's start, or before `bound_at` (the start
        of the engine that closed it, stored in the mark) when that comes first: those matches were played while no
        engine ran, and their games belong to no other run.
        The owner's play-session rule, progress.GAP_S. In time order, a match joins only
        while it starts at most GAP_S after the end of the match before it (start + SecondsPlayed; the first: after the
        run's end); the first longer break stops the walk, and the matches after it stay without a run. The run ends
        at the last joined match's start + SecondsPlayed + GAP_MATCH_TAIL_S, at most that bound. One line when the end
        moves; a 'ready', 'empty' or 'error' run whose end moves is 'analysing' again (judged again). The caller
        commits. True when the cover finished (also when nothing moved); False when it failed (one line): the caller
        keeps the mark. Never raises."""
        from datetime import timedelta
        from backpost import focus
        from backpost.progress import GAP_S
        try:
            row = con.execute("SELECT started_at, ended_at FROM rl_sessions WHERE id = ?", (sid,)).fetchone()
            start, end = (focus.stored_local(row[0]), focus.stored_local(row[1])) if row else (None, None)
            bound = focus.stored_local(bound_at)
            if start is None or end is None or bound is None:
                return True  # nothing to cover, and a later try reads the same
            for run in focus.run_windows(con):
                if run["id"] != sid and start < run["start"] < bound:
                    bound = run["start"]  # the next run holds what was played after its start
            account = (self._account or "").lower()
            gap: list[tuple[datetime, float]] = []
            for started_at, seconds, account_id in con.execute(
                    "SELECT started_at, seconds, account_id FROM psynet_matches WHERE started_at IS NOT NULL"
            ).fetchall():
                begun = focus.stored_local(started_at)
                if begun is None or not end < begun < bound:
                    continue
                if account and account_id and str(account_id).lower() != account:
                    continue  # another account's match is not this owner's run
                gap.append((begun, float(seconds or 0.0)))
            gap.sort(key=lambda match: match[0])
            last, before, count = end, end, 0
            for begun, seconds in gap:
                if (begun - before).total_seconds() > GAP_S:
                    break  # a new play session: it and the matches after it stay without a run
                count += 1
                before = max(before, begun + timedelta(seconds=seconds))
                last = max(last, min(bound, begun + timedelta(seconds=seconds + GAP_MATCH_TAIL_S)))
            if last > end:
                con.execute("UPDATE rl_sessions SET ended_at = ?, state = CASE WHEN state IN ('ready', 'empty', "
                            "'error') THEN 'analysing' ELSE state END WHERE id = ? AND state != 'playing'",
                            (last.astimezone(timezone.utc).isoformat(timespec="seconds"), sid))
                self._say(GAP_LINE.format(sid, f"{last:%H:%M:%S}", count))
            return True
        except Exception as exc:
            self._report("session gap", exc)
            return False

    def _owe(self, ids) -> None:
        """These runs' close fetch is owed: in CLOSING, and the next fetch with RL closed is theirs."""
        for sid in ids:
            CLOSING.add(sid)
            if sid not in self._closing:
                self._closing.append(sid)
        if ids:
            self._pending = self._list_owed = True
            self._show_progress(ids)

    def _show_progress(self, ids, *, exit_ago: float | None = None) -> None:
        """The replays of these runs, closed or with Rocket League's exit seen, are followed for the Session page
        (replay_progress) until the watch loop ends the close. The state is read again after the follow began: a run
        whose close ended in between (the watch loop at an engine start) is not followed. Never raises."""
        if not ids:
            return
        marks, args = ",".join("?" * len(ids)), list(ids)
        try:
            con, own = self._connection()
            try:
                for sid, started_at in con.execute(f"SELECT id, started_at FROM rl_sessions WHERE id IN ({marks})",
                                                   args).fetchall():
                    self.progress.begin(int(sid), started_at, exit_ago=exit_ago)
                busy = {int(sid) for (sid,) in con.execute(
                    "SELECT id FROM rl_sessions WHERE state IN ('playing', 'fetching', 'analysing') "
                    f"AND id IN ({marks})", args)}
            finally:
                if own:
                    con.close()
            for sid in set(ids) - busy:
                self.progress.end(sid)
        except Exception as exc:
            warn("replays", exc, "replay status begin", once="replays-status-begin")

    def _reown_fetching(self) -> None:
        """Runs left 'fetching' (an engine stopped before or during their close fetch) are owed
        their close fetch again; a failed gap mark write (one line) does not stop that. Never raises."""
        ids: list[int] = []
        reading: list[int] = []  # Their close fetch is done; the watch loop still reads their replays
        try:
            con, own = self._connection()
            try:
                ids = [int(r[0]) for r in con.execute("SELECT id FROM rl_sessions WHERE state = 'fetching' "
                                                      "ORDER BY id")]
                reading = [int(r[0]) for r in con.execute("SELECT id FROM rl_sessions WHERE state = 'analysing'")]
                self._owe_gap(con, ids)  # An earlier engine closed them; what it never saw may follow (_cover_gap)
                con.commit()
            finally:
                if own:
                    con.close()
        except Exception as exc:
            self._report("session", exc)
        self._owe(ids)
        self._show_progress(reading)

    def _rl_started_at(self) -> float | None:
        """RocketLeague.exe's creation time (epoch s) or None when unknown; a time after this fetcher's
        wall clock is no reading of this run (None)."""
        fn = self.rl_started if self.rl_started is not None else rl_created
        try:
            created = fn()
            if created is None:
                return None
            created = float(created)
        except Exception as exc:
            warn("replays", exc, "Rocket League start time", once="replays-rl-started")
            return None
        return None if created > datetime.now().timestamp() + 60.0 else created

    # ------------------------------------------------------------ Sessions
    def _open_session(self) -> None:
        """The rl_sessions row of this run. A 'playing' row that started inside
        RocketLeague.exe's lifetime ([creation - RL_START_SLACK_S, now]) is this run and is adopted unchanged; an older
        one is a run of an earlier boot: it ends at its last activity, goes 'fetching' and is
        owed its close fetch. With no 'playing' row left a new row starts at RocketLeague.exe's creation time
        (an engine started or restarted mid-run back-dates it, one line); when that time cannot be read, or belongs to
        an earlier process (_earlier_process), at the engine clock (one line). A relaunch inside an earlier run's
        end tail keeps its creation time and trims that run's end to it (same transaction). One thread at a time,
        and no run opens after Windows ended the session (end_session). Never raises."""
        with self._session_lock:
            if self._session_id is None and not self._ended:
                self._open_session_now()

    def _open_session_now(self) -> None:
        try:
            from backpost import focus
            con, own = self._connection()
            try:
                rows = con.execute("SELECT id, started_at FROM rl_sessions WHERE state = 'playing' ORDER BY id DESC"
                                   ).fetchall()
                created = self._rl_started_at()
                adopt, stale = None, []
                for sid, started_at in rows:
                    when = focus.stored_local(started_at)
                    if created is not None and when is not None and when.timestamp() < created - RL_START_SLACK_S:
                        stale.append(int(sid))
                    elif adopt is None:
                        adopt = int(sid)
                for sid in stale:
                    con.execute("UPDATE rl_sessions SET ended_at = ?, state = 'fetching' WHERE id = ?",
                                (self._last_activity(con, sid), sid))
                if stale:
                    self._owe_gap(con, stale)  # What was played after them before this run is theirs
                    con.commit()
                    self._owe(stale)
                if adopt is None:
                    tails: list[int] = []
                    if created is not None:
                        earlier, tails = self._earlier_process(con, created, stale)
                        if earlier:
                            created = None  # no reading of this run: it belongs to an earlier Rocket League process
                    now = datetime.fromisoformat(timeutil.now_iso()).astimezone()  # Stored when no RL start
                    start = (datetime.fromtimestamp(int(created), timezone.utc).astimezone() if created is not None
                             else now)
                    stored = start.astimezone(timezone.utc).isoformat(timespec="seconds")
                    for sid in tails if created is not None else []:  # RL relaunched inside an earlier run's tail
                        con.execute("UPDATE rl_sessions SET ended_at = ? WHERE id = ?", (stored, sid))
                    cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, "
                                      "'playing')", (stored,))
                    con.commit()
                    self._session_id = int(cur.lastrowid)
                    if created is None:
                        self._say(NO_RL_START_LINE.format(self._session_id))
                    elif now.timestamp() - int(created) >= 1.0:
                        self._say(BACK_DATED_LINE.format(self._session_id, f"{start:%H:%M:%S}"))
                else:
                    self._session_id = adopt
            finally:
                if own:
                    con.close()
        except Exception as exc:
            self._report("session", exc)

    @staticmethod
    def _earlier_process(con, created: float, skip) -> tuple[bool, list[int]]:
        """(earlier, tails) for RocketLeague.exe's creation time `created`, over the closed runs whose stored
        end lies after it. `earlier`: `created` belongs to an earlier Rocket League process, because it lies before
        such a run's start + RL_START_SLACK_S or before its last live match (runs in `skip`, the stale rows just closed
        at their last activity, are not checked; a run whose start cannot be read counts). Otherwise `created` falls
        only in such a run's tail (its RUN_END_PAD or a late exit seen: Rocket League relaunched inside it), and
        those runs are `tails`, whose end the new run's start trims so runs never overlap."""
        from backpost import focus
        ledger = [when for when in (focus.stored_local(e) for (e,) in con.execute(
            "SELECT ended_at FROM matches WHERE ended_at IS NOT NULL").fetchall()) if when is not None]
        tails: list[int] = []
        for sid, started_at, ended_at in con.execute(
                "SELECT id, started_at, ended_at FROM rl_sessions WHERE ended_at IS NOT NULL").fetchall():
            end = focus.stored_local(ended_at)
            if end is None or end.timestamp() <= created:
                continue
            start = focus.stored_local(started_at)
            last = (max((w.timestamp() for w in ledger if start <= w <= end), default=start.timestamp())
                    if start is not None else None)
            if start is None or created < start.timestamp() + RL_START_SLACK_S or created < last:
                if int(sid) not in skip:
                    return True, []
                continue
            tails.append(int(sid))
        return False, tails

    def _open_left(self) -> bool:
        try:
            con, own = self._connection()
            try:
                return con.execute("SELECT 1 FROM rl_sessions WHERE state = 'playing' LIMIT 1").fetchone() is not None
            finally:
                if own:
                    con.close()
        except Exception as exc:
            self._report("session", exc)
            return False

    def _close_session(self, timeout: float | None = None) -> list[int] | None:
        """Every 'playing' row ends (ended_at = the exit seen, state 'fetching'); their ids are in CLOSING until the
        close fetch returns. A run left open by an earlier engine ends at its last activity and is owed its gap cover
        (_owe_gap). `timeout`: the database lock wait (None: db.connect's). Never raises: a failed write (one line per
        kind) is rolled back and returns None; the runs stay 'playing' and this run keeps its exit for the next try."""
        ids: list[int] = []
        with self._session_lock:
            try:
                con, own = self._connection(timeout)
                try:
                    ids = [int(r[0]) for r in con.execute("SELECT id FROM rl_sessions WHERE state = 'playing'")]
                    if ids:
                        CLOSING.update(ids)
                        if self._left_open:
                            for sid in ids:
                                con.execute("UPDATE rl_sessions SET ended_at = ?, state = 'fetching' WHERE id = ?",
                                            (self._last_activity(con, sid), sid))
                            self._owe_gap(con, ids)
                        else:
                            con.execute("UPDATE rl_sessions SET ended_at = ?, state = 'fetching' "
                                        "WHERE state = 'playing'", (self._exit_wall or _wall(),))
                        con.commit()
                except Exception:
                    con.rollback()  # No transaction stays open on a shared connection
                    raise
                finally:
                    if own:
                        con.close()
            except Exception as exc:
                for sid in ids:
                    CLOSING.discard(sid)
                self._report("session", exc)
                return None
            self._session_id, self._exit_wall, self._left_open = None, None, False
        return ids

    def end_session(self) -> list[int]:
        """Windows is ending the session (sign-out, shutdown), which ends Rocket League too. The loop stops, no run
        opens again in this process, and the open run closes through the normal close: ended_at = now (or the exit
        being debounced; a run left open by an earlier engine: its last activity), state 'fetching', in CLOSING. The
        next engine start re-owns it (_reown_fetching) and runs its close fetch. The lock wait is at most
        SESSION_END_DB_WAIT_S. One line per run closed. Never raises."""
        self._stop.set()
        self._wake.set()
        with self._session_lock:
            self._ended = True
            if self._closed_at is None:
                self._exit_wall = _wall()  # no exit seen (or a stale one from before a relaunch): the session end
            ids = self._close_session(timeout=SESSION_END_DB_WAIT_S) or []
        for sid in ids:
            self._say(SESSION_END_LINE.format(sid))
        return ids

    @staticmethod
    def _last_activity(con, session_id: int) -> str:
        """The end of a run left open by a stopped engine: the latest end time of the live matches since its
        start (plus focus.RUN_END_PAD), else its started_at (never the time this engine saw Rocket
        League closed)."""
        from backpost import focus
        started_at = con.execute("SELECT started_at FROM rl_sessions WHERE id = ?", (session_id,)).fetchone()[0]
        start = focus.stored_local(started_at)
        if start is None:
            return started_at if started_at is not None else _wall()
        last = None
        for (ended,) in con.execute("SELECT ended_at FROM matches WHERE ended_at IS NOT NULL").fetchall():
            when = focus.stored_local(ended)
            if when is not None and when >= start and (last is None or when > last):
                last = when
        return ((last + focus.RUN_END_PAD).astimezone(timezone.utc).isoformat(timespec="seconds") if last is not None
                else started_at)

    def wake(self) -> None:
        """Wake the fetch loop immediately (e.g. on a Stats API connect/disconnect)."""
        self._wake.set()

    def exiting_session_id(self) -> int | None:
        """The open session id whose RL exit has been seen and is currently inside the close debounce."""
        if self._closed_at is not None and not self._left_open and self._session_id is not None:
            return self._session_id
        return None

    def _fire_exit(self) -> None:
        cb, sid = self.on_exit, self._session_id
        if cb is None or sid is None:
            return
        try:
            cb(sid)
        except Exception as exc:
            warn("replays", exc, "session exit callback")

    def _fire_relaunch(self) -> None:
        cb, sid = self.on_relaunch, self._session_id
        if cb is None or sid is None:
            return
        try:
            cb(sid)
        except Exception as exc:
            warn("replays", exc, "session relaunch callback")

    def _fire_saved(self) -> None:
        cb = self.on_saved
        if cb is None:
            return
        try:
            cb()
        except Exception as exc:
            warn("replays", exc, "replay saved callback", once="replays-saved-cb")

    def _sleep_s(self) -> float:
        now = self.clock()
        if self._closed_at is not None or (self._fast_until is not None and now < self._fast_until):
            return RL_FAST_CHECK_S
        if self._was_running is True and self._next_rl > now:
            return max(0.05, min(1.0, self._next_rl - now))
        return 1.0

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(self._sleep_s())
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.tick(self.clock())
            except Exception as exc:  # the fetch thread never dies
                self._report("fetch", exc)

    def start(self) -> "ReplayFetcher":
        self._async_fetch = not isinstance(self.con, sqlite3.Connection)
        self._next_timer = self.clock() + STARTUP_DELAY_S
        self.thread = threading.Thread(target=self._run, name="backpost-replay-fetch", daemon=True)
        with _RUNNING_LOCK:
            RUNNING.add(self)  # Windows ending the session reaches it (session_end)
        self.thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with _RUNNING_LOCK:
            RUNNING.discard(self)
