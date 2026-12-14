"""Rocket League's Launch.log as a rating history.

The game keeps its log and about 19 backups (about 5 days), so the engine reads the folder once at start and once
after each session close (`start_read`). Three parts:

- `parse_lines`: pure. Text lines of one log in, typed records out (`QueueStart`, `MatchSeen`) plus the count of
  lines that hold a known marker but do not parse. No file, no database.
- `read_folder` / `read_file`: the file side. Read-only on the game's folder: every file is opened with shared
  read, write and delete access (the game holds Launch.log open and renames it at its next launch), streamed line by
  line; a last line with no newline (the game is still writing it) is left for the next read.
- `store`: the database side. `queue_row` (the lead's rule) turns a queue start into the stored rows; a unique key
  makes a second read of the same log add nothing.

Secrets: the log holds an auth exchange code (the command line, near line 3) and join lines with a DSRToken. Only
the line shapes below are ever matched; a stored raw line passes `_secret_free` first; a warning line never holds
log text. `PartyLeaderTier` is one value for all playlists, not the playlist rank: it is stored raw under its own name.
"""
from __future__ import annotations

import math
import os
import re
import sys
import threading
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator

from backpost import logutil, timeutil

DISABLE_ENV = "BACKPOST_NO_LAUNCHLOG"  # "1": start_read does nothing (the test suite sets it; a test clears it)
LOG_GLOB = "Launch*.log"
BLOCK_WINDOW_S = 5.0  # an MMR or tier line belongs to the queue start at most this many log seconds later

# `[0052.30] Matchmaking: Post-divide PartyLeaderMMR: 55.4120` (seconds since the game started)
_LINE = re.compile(r"^\[(\d+(?:\.\d+)?)\]\s+([A-Za-z0-9_]+):\s?(.*)$")
# line 1: `Log: Log file open, 26/08/2026 10:41:27` (local time, day first)
_OPEN = re.compile(r"^(?:\[\d+(?:\.\d+)?\]\s+)?Log: Log file open, (\d{2})/(\d{2})/(\d{4}) (\d{2}):(\d{2}):(\d{2})\s*$")
_NUM = r"(\d+(?:\.\d+)?)"
_PRE = re.compile(rf"^Pre-divide PartyLeaderMMR: {_NUM}\s*$")
_POST = re.compile(rf"^Post-divide PartyLeaderMMR: {_NUM}\s*$")
_TIER = re.compile(r"^PartyLeaderTier=\((\d+)\)\s*$")
_QUEUE = re.compile(r"^StartMatchmaking at (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) in (\S+) "
                    r"for playlists (\d+(?:\s*,\s*\d+)*)\s+on game server\b.*$")
_GUID = re.compile(r"^MatchGUID: ([0-9A-Fa-f]{32})\s*$")
_FINISHED = re.compile(r"^Ranked Game Finished\b")
_HUD = re.compile(r"^GFxHUD_TA\.HandleGameStateChanged Current player match score = (-?\d+), .*?"
                  rf"with total match time = {_NUM} seconds")
_XP = re.compile(rf"Total XP Earned = {_NUM}, in match with ID = ([0-9A-Fa-f]{{32}}) , "
                 rf"Current player match score = (-?\d+), .*?with total match time = {_NUM} seconds")

# kind -> the marker text; a line with the marker that does not parse is counted, never stored
MARKERS = {"mmr": "PartyLeaderMMR", "tier": "PartyLeaderTier", "queue": "StartMatchmaking at ",
           "match_guid": "MatchGUID:", "xp": "in match with ID ="}
# A stored raw line holds none of these (the auth code, join tokens, ids, names)
_SECRET = re.compile(r"AUTH_|PASSWORD|DSRToken|Reservation|Token|token|UniqueId|eyJ|Epic\||Steam\||"
                     r"https?://|PlayerName|DisplayName", re.I)


@dataclass(frozen=True)
class QueueStart:
    """One `StartMatchmaking` block: the queue line plus the MMR and tier lines just before it (None when absent)."""
    log_key: str  # the log's open time from line 1 (stays when the game renames the file), else the file name
    log_file: str
    line_no: int  # 1-based line of the StartMatchmaking line
    log_seconds: float
    queued_at: str  # UTC ISO from the queue line, '+00:00'
    regions: tuple[str, ...]
    playlists: tuple[int, ...]
    pre_divide_mmr: float | None
    post_divide_mmr: float | None
    party_leader_tier: int | None
    raw_line: str | None  # `Matchmaking: StartMatchmaking at ...` (no secret), None when it fails the check


@dataclass
class MatchSeen:
    """One `ScriptLog: MatchGUID:` match with what the log says after it (no win or loss, no MMR)."""
    log_key: str
    log_file: str
    line_no: int
    log_seconds: float
    match_guid: str  # 32 hex, upper case (as db.match_guid)
    seen_at: str | None  # UTC ISO: the queue line's time plus the log seconds since it; None with no queue before
    ranked_finished: bool = False
    score: int | None = None
    match_time_s: float | None = None
    xp: float | None = None


@dataclass
class ParseResult:
    log_key: str
    queues: list[QueueStart] = field(default_factory=list)
    matches: list[MatchSeen] = field(default_factory=list)
    unknown: Counter = field(default_factory=Counter)  # kind -> lines with the marker that did not parse


def _secret_free(text: str) -> bool:
    return not _SECRET.search(text)


def _utc(text: str) -> str:
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).isoformat(timespec="seconds")


def log_key_of(first_line: str, file_name: str) -> str:
    """The log's open time ('2026-08-26T10:41:27', local) from line 1; the file name when line 1 is not that."""
    m = _OPEN.match(first_line.strip().lstrip("﻿"))
    if not m:
        return file_name
    day, month, year, hh, mm, ss = m.groups()
    return f"{year}-{month}-{day}T{hh}:{mm}:{ss}"


def parse_lines(lines: Iterable[str], log_file: str = "Launch.log", log_key: str | None = None) -> ParseResult:
    """Pure: the complete lines of one log (newline optional) -> its records. `log_key` None: from line 1."""
    result = ParseResult(log_key=log_key or log_file)
    pre = post = tier = None  # (log seconds, value) since the last queue line
    queue_anchor: tuple[float, datetime] | None = None  # (log seconds, UTC time) of the last queue line
    current: MatchSeen | None = None
    by_guid: dict[str, MatchSeen] = {}
    for line_no, raw in enumerate(lines, 1):
        text = raw.rstrip("\r\n")
        if line_no == 1 and log_key is None:
            result.log_key = log_key_of(text, log_file)
            continue
        try:
            kinds = [kind for kind, marker in MARKERS.items() if marker in text]
            m = _LINE.match(text)
            if not m:
                for kind in kinds:
                    result.unknown[kind] += 1
                continue
            seconds, category, msg = float(m.group(1)), m.group(2), m.group(3)
            parsed = None
            if category == "Matchmaking":
                if (v := _PRE.match(msg)) is not None:
                    pre, parsed = (seconds, float(v.group(1))), "mmr"
                elif (v := _POST.match(msg)) is not None:
                    post, parsed = (seconds, float(v.group(1))), "mmr"
                elif (v := _TIER.match(msg)) is not None:
                    tier, parsed = (seconds, int(v.group(1))), "tier"
                elif (v := _QUEUE.match(msg)) is not None:
                    parsed = "queue"

                    def near(slot):
                        return slot[1] if slot is not None and 0 <= seconds - slot[0] <= BLOCK_WINDOW_S else None
                    raw_line = f"{category}: {msg}".rstrip()
                    result.queues.append(QueueStart(
                        log_key=result.log_key, log_file=log_file, line_no=line_no, log_seconds=seconds,
                        queued_at=_utc(v.group(1)), regions=tuple(r for r in v.group(2).split(",") if r),
                        playlists=tuple(int(p) for p in re.split(r"\s*,\s*", v.group(3).strip())),
                        pre_divide_mmr=near(pre), post_divide_mmr=near(post), party_leader_tier=near(tier),
                        raw_line=raw_line if _secret_free(raw_line) else None))
                    queue_anchor = (seconds, datetime.strptime(v.group(1), "%Y-%m-%d %H:%M:%S")
                                    .replace(tzinfo=timezone.utc))
                    pre = post = tier = None
            elif category == "ScriptLog" and (v := _GUID.match(msg)) is not None:
                parsed = "match_guid"
                guid = v.group(1).upper()
                if guid in by_guid:  # the same match seen again (a reconnect): one record
                    current = by_guid[guid]
                else:
                    seen_at = None
                    if queue_anchor is not None and seconds >= queue_anchor[0]:
                        seen_at = (queue_anchor[1] + timedelta(seconds=seconds - queue_anchor[0])
                                   ).isoformat(timespec="seconds")
                    current = by_guid[guid] = MatchSeen(log_key=result.log_key, log_file=log_file, line_no=line_no,
                                                        log_seconds=seconds, match_guid=guid, seen_at=seen_at)
                    result.matches.append(current)
            elif category == "Party" and _FINISHED.match(msg):
                if current is not None:
                    current.ranked_finished = True
            elif category == "XPProgression":
                if (v := _XP.search(msg)) is not None:
                    parsed = "xp"
                    match = by_guid.get(v.group(2).upper())
                    if match is not None:  # the drop line names its match: its values win
                        match.xp, match.score, match.match_time_s = (float(v.group(1)), int(v.group(3)),
                                                                     float(v.group(4)))
                elif (v := _HUD.match(msg)) is not None and current is not None and current.xp is None:
                    current.score, current.match_time_s = int(v.group(1)), float(v.group(2))
            for kind in kinds:
                if kind != parsed:
                    result.unknown[kind] += 1
        except (ValueError, OverflowError) as exc:  # one bad line never stops the read; no log text in the line
            logutil.warn("launchlog", type(exc)(f"line {line_no} of {log_file} skipped"), once="launchlog-line")
    return result


# --- the core rule (written by the lead) -------------------------------------------------------------------------

def queue_row(parsed: QueueStart) -> list[dict] | None:
    """The rule that turns one parsed queue start into the stored rating rows.

    In: a `QueueStart` (its `post_divide_mmr` is the internal value, e.g. 55.4120; `playlists` the queued ids, e.g.
    (11,); `pre_divide_mmr` differs from it in a party; `party_leader_tier` is NOT the playlist rank).
    Out: None to refuse the record (no row stored), else a list with one row dict with exactly the keys
        playlist  (int, the one id in `parsed.playlists`)
        mmr_raw   (float, the value as logged)
        mmr_shown (float, the in-game MMR: round(mmr_raw * 20 + 100, 2))
    `store` adds the rest (log key, line, time, regions, pre-divide value, tier, raw line) from the record itself.
    Rulings (never guess: a row is stored only when the value has exactly one owner):
    - Refuse a missing value, a value that is not a real number (a bool or a string included), not finite, or not
      in (0, 200] (shown MMR above 100 up to 4100).
    - Refuse a queue with no playlist or with several playlists: the log gives one value and does not say which
      playlist it is for (no such queue appeared in sample logs).
    - Keep a party record (pre-divide differs from post-divide): the row holds the pre-divide value, so a reader can
      tell a party queue from a solo one.
    """
    raw = parsed.post_divide_mmr
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw) or not 0.0 < raw <= 200.0:
        return None
    playlists = tuple(parsed.playlists or ())
    if len(playlists) != 1 or isinstance(playlists[0], bool) or not isinstance(playlists[0], int):
        return None
    return [{"playlist": playlists[0], "mmr_raw": float(raw), "mmr_shown": round(raw * 20.0 + 100.0, 2)}]


# --- files --------------------------------------------------------------------------------------------------------

def log_dir() -> Path:
    """The game's log folder (the folder of psynet.launch_log)."""
    from backpost import psynet
    return psynet.launch_log().parent


def _open_shared(path: Path):
    """A binary read handle that lets the game keep writing, renaming and deleting the file (Windows: share read,
    write and delete; never a lock). Elsewhere a plain open."""
    if sys.platform != "win32":
        return open(path, "rb")
    import ctypes
    import msvcrt
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE)
    generic_read, share_all, open_existing, normal = 0x80000000, 0x1 | 0x2 | 0x4, 3, 0x80
    handle = k32.CreateFileW(str(path), generic_read, share_all, None, open_existing, normal, None)
    if handle is None or handle == wintypes.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        k32.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


def complete_lines(fh) -> Iterator[str]:
    """Decoded lines of a binary file, streamed; a last line with no newline (still being written) is dropped."""
    for raw in fh:
        if not raw.endswith(b"\n"):
            return
        yield raw.decode("utf-8", errors="replace")


def read_file(path: Path) -> ParseResult:
    with _open_shared(path) as fh:
        return parse_lines(complete_lines(fh), log_file=path.name)


def _read_logs(folder: Path | None = None, *, skip=None) -> tuple[list[ParseResult], list[tuple[Path, tuple[int, int]]]]:
    """List and read every `Launch*.log` in `folder` (sorted); files that cannot be listed or read are logged and
    skipped. When `skip` is given, `skip(path, (size, mtime_ns))` returns True to skip an unchanged file."""
    target = Path(folder) if folder is not None else log_dir()
    try:
        paths = sorted(p for p in target.glob(LOG_GLOB) if p.is_file())
    except OSError as exc:
        logutil.warn("launchlog", exc, "folder not listed")
        return [], []
    results, stamps = [], []
    for path in paths:
        try:
            sig = None
            if skip is not None:
                st = path.stat()
                sig = (st.st_size, st.st_mtime_ns)
                if skip(path, sig):
                    continue
            results.append(read_file(path))
            if sig is not None:
                stamps.append((path, sig))
        except OSError as exc:
            logutil.warn("launchlog", exc, f"{path.name} not read")
    return results, stamps


def read_folder(folder: Path | None = None) -> list[ParseResult]:
    """Every `Launch*.log` in the folder (the current log and the backups); a file that cannot be read is logged
    and skipped."""
    return _read_logs(folder)[0]


# --- database -----------------------------------------------------------------------------------------------------

_QUEUE_INSERT = (
    "INSERT OR IGNORE INTO launchlog_queues (log_key, line_no, playlist, log_file, log_seconds, queued_at, regions, "
    "playlists, mmr_raw, mmr_shown, pre_divide_mmr, party_leader_tier, raw_line, read_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)")
_MATCH_UPSERT = (
    "INSERT INTO launchlog_matches (match_guid, log_key, log_file, line_no, log_seconds, seen_at, ranked_finished, "
    "score, match_time_s, xp, read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
    "ON CONFLICT(match_guid) DO UPDATE SET "
    "seen_at = COALESCE(launchlog_matches.seen_at, excluded.seen_at), "
    "ranked_finished = MAX(launchlog_matches.ranked_finished, excluded.ranked_finished), "
    "score = COALESCE(excluded.score, launchlog_matches.score), "
    "match_time_s = COALESCE(excluded.match_time_s, launchlog_matches.match_time_s), "
    "xp = COALESCE(excluded.xp, launchlog_matches.xp)")
_ROW_KEYS = {"playlist", "mmr_raw", "mmr_shown"}


def store(con, results: Iterable[ParseResult], *, rule=None) -> dict:
    """Write the records; returns {'queues': new rows, 'matches': match records written, 'refused': queue starts
    the rule refused, 'unknown': Counter of unparsed marker lines}. One commit. `rule` defaults to `queue_row`."""
    rule = rule or queue_row
    now = timeutil.now_iso()
    counts = {"queues": 0, "matches": 0, "refused": 0, "unknown": Counter()}
    for result in results:
        counts["unknown"].update(result.unknown)
        for q in result.queues:
            rows = rule(q)
            if not rows:
                counts["refused"] += 1
                continue
            for row in rows:
                if set(row) != _ROW_KEYS or row["playlist"] not in q.playlists:
                    raise ValueError(f"launchlog.queue_row gave keys {sorted(row)} playlist {row.get('playlist')!r}")
                cur = con.execute(_QUEUE_INSERT, (
                    q.log_key, q.line_no, int(row["playlist"]), q.log_file, q.log_seconds, q.queued_at,
                    ",".join(q.regions), ",".join(str(p) for p in q.playlists), float(row["mmr_raw"]),
                    float(row["mmr_shown"]), q.pre_divide_mmr, q.party_leader_tier, q.raw_line, now))
                counts["queues"] += cur.rowcount
        for m in result.matches:
            con.execute(_MATCH_UPSERT, (m.match_guid, m.log_key, m.log_file, m.line_no, m.log_seconds, m.seen_at,
                                        int(m.ranked_finished), m.score, m.match_time_s, m.xp, now))
            counts["matches"] += 1
    con.commit()
    return counts


def report_unknown(unknown: Counter) -> None:
    """One loud line per kind of marker line that did not parse: the count only, never the line."""
    for kind in sorted(unknown):
        if unknown[kind]:
            logutil.emit(f"launchlog: warning unknown format: {unknown[kind]} '{kind}' lines with the marker "
                         f"'{MARKERS[kind].strip()}' did not parse; no row stored for them")


_READ_CACHE_LOCK = threading.Lock()
_READ_CACHE: dict[tuple[str, str], tuple[int, int]] = {}


def read_into(db_path: str, folder: Path | None = None) -> dict | None:
    """Read the folder into the database at `db_path` on an own connection; never raises (None on failure)."""
    from backpost import db
    con = None
    try:
        use_cache = bool(db_path) and str(db_path) != ":memory:"
        abs_db = os.path.abspath(str(db_path)) if use_cache else ""
        if use_cache and not Path(abs_db).is_file():
            with _READ_CACHE_LOCK:
                for k in [k for k in _READ_CACHE if k[0] == abs_db]:
                    _READ_CACHE.pop(k, None)

        def _cached(path: Path, sig: tuple[int, int]) -> bool:
            with _READ_CACHE_LOCK:
                return _READ_CACHE.get((abs_db, str(path))) == sig

        results, stamps = _read_logs(folder, skip=_cached if use_cache else None)
        if not results and use_cache and Path(abs_db).is_file():
            counts = {"queues": 0, "matches": 0, "refused": 0, "unknown": Counter()}
            return counts
        con = db.connect(db_path, timeout=30.0)
        counts = store(con, results)
        if use_cache and stamps:
            with _READ_CACHE_LOCK:
                for path, sig in stamps:
                    _READ_CACHE[(abs_db, str(path))] = sig
        report_unknown(counts["unknown"])
        logutil.emit(f"launchlog: read {len(results)} logs, {counts['queues']} new queue rows, "
                     f"{counts['matches']} matches, {counts['refused']} refused")
        return counts
    except Exception as exc:  # the reader never stops the engine
        logutil.warn("launchlog", exc, "read failed", once="launchlog-read")
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except Exception as exc:
                logutil.warn("launchlog", exc, "close failed")


_busy = threading.Lock()


def start_read(db_path: str, folder: Path | None = None) -> threading.Thread | None:
    """Run `read_into` on a daemon thread, off the watch loop; never raises. None when disabled (DISABLE_ENV, or
    playback) or while a read already runs (the running read covers it)."""
    try:
        from backpost import playback
        if os.environ.get(DISABLE_ENV) == "1" or playback.active():
            return None
        if not _busy.acquire(blocking=False):
            return None

        def work():
            try:
                read_into(db_path, folder)
            finally:
                _busy.release()
        thread = threading.Thread(target=work, name="backpost-launchlog", daemon=True)
        try:
            thread.start()
        except Exception:
            _busy.release()
            raise
        return thread
    except Exception as exc:
        logutil.warn("launchlog", exc, "read not started", once="launchlog-start")
        return None
