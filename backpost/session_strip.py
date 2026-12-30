"""The match strip of the Session page while a Rocket League run closes: one cell per eligible match with the real state
of its replay, the count of stored replays, one line about what happens now and one about the time.

The database is the truth: a match reads "Read" only when its game is stored in the run's window and joined to its live
row, if it has one. What is on its way comes from the engine's status file (replay_progress), read for the shown Session
page alone; without one (it is refused, late or not written) the strip falls back to what the database and the disk show.
Nothing is guessed: no percentage, and a time only from the next real check, from the closes before
(replay_progress.typical_s) or from the reads of this close (_Pace). Once something failed, waited or stalled, the close
shows no time but a real check's.

The eligible matches are the header's own count, the run's stored games and its counted live-only matches, plus the
matches with no live row that the match history lists in the run or whose replay the close brought. Each counts once,
under its match id. A match that fails stays in the total. The finished session keeps the count by the same rule."""
from __future__ import annotations

import math
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from backpost import brand, db, focus, replay_progress
from backpost.logutil import warn
from backpost.replay_progress import (CHECK, CHECK_AGAIN, CHECK_FAILED, COPY, DROPPED, GET, LATE, NONE, READ, SAVED,
                                      SIGN_IN_FAILED, UNREAD, WAIT, norm)

CLOSING_STATES = ("closing", "fetching", "analysing")
# A cell's `state` on the page and its word
WORDS = {"coming": brand.REPLAY_COMING, "late": brand.REPLAY_LATE, "none": brand.REPLAY_NONE,
         "downloading": brand.REPLAY_DOWNLOADING, "downloaded": brand.REPLAY_DOWNLOADED,
         "reading": brand.REPLAY_READING, "read": brand.REPLAY_READ, "skipped": brand.REPLAY_SKIPPED}
_ARRIVED = ("downloaded", "reading", "read", "skipped", "none")  # No file is on its way for a match in these


@dataclass
class Run:
    """One Rocket League run as every Session answer reads it. `games`: its stored games, one for each of the owner's
    accounts in a match; `once`: the same, each match once; `counted`: its live-only matches in the tracked playlists.
    `once` and `counted` are the header's matches."""
    windows: list
    rows: list[tuple]
    at: int
    target: dict
    sid: int
    started_at: str
    ended_at: str | None
    state: str
    until: str | None
    start: datetime
    end: datetime | None
    games: list[dict]
    once: list[dict]
    live_only: list[dict]
    counted: list[dict]


def run_of(con, session_id: int, cfg=None) -> Run | None:
    """The run `session_id`, or None when no session has that id."""
    from backpost import matches
    windows = focus.session_windows(con)
    rows = [(w["id"], w["started_at"], w["ended_at"], w["state"]) for w in windows]
    at = next((i for i, w in enumerate(windows) if session_id in w["member_ids"]), None)
    if at is None:
        return None
    target = windows[at]
    sid, started_at, ended_at, state = rows[at]
    games = [g for g in focus.run_games(con, started_at, ended_at)
             if focus.run_holding(windows, focus.try_local(g["played_at"])) is target]
    live_only = [m for m in focus.run_live_only(con, started_at, ended_at)
                 if focus.run_holding(windows, m["ended_at"]) is target]
    tracked = matches.tracked_playlists(cfg)
    return Run(windows, rows, at, target, sid, started_at, ended_at, state,
               rows[at + 1][1] if at + 1 < len(rows) else None, target["start"], focus.stored_local(ended_at),
               games, focus.one_per_match(con, games), live_only,
               [m for m in live_only if m["playlist_id"] in tracked])


def shown_state(run: Run, rl_up: Callable[[], bool] | None) -> str:
    """The run's state on the page: the newest 'playing' run with Rocket League closed is "closing" (the engine's row
    follows after its debounce). `rl_up` is asked only for that run."""
    if run.state == "playing" and run.at == len(run.rows) - 1 and rl_up is not None and not rl_up():
        return "closing"
    return run.state


@dataclass
class _Cell:
    guid: str
    when: float
    n: int | None  # The number of its row on the page; None: no row yet
    result: str | None = None  # "Win", "Loss" or matches.ABANDONED
    own: int | None = None
    opp: int | None = None
    game_id: int | None = None
    state: str = "coming"
    code: str | None = None  # The engine's state (replay_progress.STATES) behind `state`
    copy: int = 0
    again: int = 0


@dataclass
class _Facts:
    """What the database holds about the run's replays, read once per answer."""
    skipped: set[str] = field(default_factory=set)
    on_disk: set[str] = field(default_factory=set)  # Fetched, not processed
    unlinked: set[str] = field(default_factory=set)  # The game is stored, its live row is joined to none or another
    extra: dict[str, float] = field(default_factory=dict)  # Listed or brought by the close, with no live row -> time
    owed: Callable[[str], bool] | None = None  # Can a later fetch still bring this match's replay; None: of none


_HEADERS_MAX = 512
_headers: dict = {}  # (normcase abs path, mtime_ns, size) -> local header time, or None when unreadable
_headers_lock = threading.Lock()


def header_time(path) -> datetime | None:
    """A replay's header date as local time, or None when unreadable; read at most once per file version."""
    from backpost import replay
    try:
        st = os.stat(path)
        key = (os.path.normcase(os.path.abspath(path)), st.st_mtime_ns, st.st_size)
    except OSError:  # silent: a missing replay file has no cache key
        key = None
    if key is not None:
        with _headers_lock:
            if key in _headers:
                return _headers[key]
    try:
        when = focus.try_local(replay.load_info(path).date)
    except Exception as exc:
        warn("session", exc, "replay header")
        when = None
    if key is not None:
        with _headers_lock:
            _headers[key] = when
            while len(_headers) > _HEADERS_MAX:
                del _headers[next(iter(_headers))]
    return when


def _facts(con, run: Run, cfg) -> _Facts:
    from backpost import matches
    from backpost.replay_fetch import REFETCHED_KEY, owed_marks
    facts = _Facts()
    paths = {norm(guid): str(path) for guid, path in
             focus.run_fetched(con, run.ended_at, run.until, started_at=run.started_at)}
    waiting = {norm(m["match_guid"]) for m in run.counted}
    skipped = set()  # Paths
    if waiting or paths:
        for path, name in con.execute("SELECT path, UPPER(REPLACE(file_name, '-', '')) FROM replays "
                                      "WHERE status = 'skipped'").fetchall():
            skipped.add(path)
            if name and name.endswith(".REPLAY") and name[:-len(".REPLAY")] in waiting:
                facts.skipped.add(name[:-len(".REPLAY")])
    unread = set(focus.unprocessed(con, paths.values()))
    facts.on_disk = {key for key, path in paths.items() if path in unread}
    facts.skipped |= {key for key, path in paths.items() if path in skipped}
    # A replay set aside for one more download has lost its fetched row; its match stays in the total
    prefix, stop, aside = REFETCHED_KEY.format(""), focus.stored_local(run.until), set()
    for key, value in con.execute("SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
                                  (len(prefix), prefix)).fetchall():
        guid = norm(key[len(prefix):])
        if guid not in paths:
            aside.add(guid)
            fetched_at, _, copy = str(value).partition("|")
            when = focus.stored_local(fetched_at)
            if when is not None and run.end is not None and run.end <= when and (stop is None or when < stop):
                paths[guid] = copy
    stored = {guid: game["id"] for game in run.once if (guid := norm(game.get("match_guid")))}
    tracked = matches.tracked_playlists(cfg)
    # Once its replay is here, the file tells what became of a listed match, also when its game has no match id
    listed = _listed(con, run, tracked) - stored.keys() - paths.keys()
    # The reader can store a game before the fetch records its file (it records a batch in its order), and a game with no
    # match id is its match by the file's name alone
    others = sorted((facts.on_disk | facts.skipped | aside | listed) - waiting - _files(run) - {""})
    if others:
        facts.extra = _extras(con, run, others, paths, tracked)
    if stored:
        facts.unlinked = {guid for raw, game_id in con.execute(
            "SELECT match_guid, game_id FROM matches WHERE REPLACE(UPPER(match_guid), '-', '') "
            f"IN ({','.join('?' * len(stored))})", list(stored)) if game_id != stored[guid := norm(raw)]}
    mark = owed_marks(con, run.sid).get(run.sid)
    facts.owed = mark.holds if mark is not None else None
    return facts


def _files(run: Run) -> set[str]:
    """The names (a fetched replay's is its match id) of the replay files that the run's games came from."""
    return {norm(Path(game["path"] or "").stem) for game in run.once}


def _listed(con, run: Run, tracked: set) -> set[str]:
    """The matches that the match history lists in the run. The fetch stores the whole answer before its first download,
    so the total is known from there on."""
    lo, hi = focus._sql_window(run.start, run.end, utc=True)
    return {norm(key) for key, began in con.execute(
        f"SELECT match_key, started_at FROM psynet_matches WHERE playlist IN ({','.join('?' * len(tracked))}) "
        f"AND {focus._range_sql('started_at', hi)} AND no_contest = 0",
        (*tracked, lo) if hi is None else (*tracked, lo, hi))
        if focus.run_holding(run.windows, focus.stored_local(began)) is run.target}


def _extras(con, run: Run, keys: list[str], paths: dict[str, str], tracked: set) -> dict[str, float]:
    """The matches of `keys` that belong to the run and have no counted live row: played while no engine ran, or
    abandoned (a replay of one becomes a game). A match is the run's by its live row, by the match history's start, or by
    the header time of its copy in `paths`, the copies this run's close brought. A copy with no readable time counts in
    the close that brought it."""
    marks = ",".join("?" * len(keys))
    stored = {norm(g) for (g,) in con.execute(
        f"SELECT match_guid FROM games WHERE REPLACE(UPPER(match_guid), '-', '') IN ({marks})", keys)}
    live = {norm(guid): (ended, playlist, outcome) for guid, ended, playlist, outcome in con.execute(
        "SELECT match_guid, ended_at, playlist, outcome FROM matches "
        f"WHERE REPLACE(UPPER(match_guid), '-', '') IN ({marks})", keys)}
    listed = {norm(key): (began, playlist) for key, began, playlist in con.execute(
        f"SELECT match_key, started_at, playlist FROM psynet_matches WHERE match_key IN ({marks})", keys)}
    found = {}
    for key in keys:
        if key in stored:
            continue
        playlist = None
        if key in live:
            ended, playlist, outcome = live[key]
            if outcome != "abandoned":
                continue  # In the count already, or of another run or playlist
            when = focus.stored_local(ended)
        else:
            began, playlist = listed.get(key, (None, None))
            when = focus.stored_local(began)
            if when is None and key in paths:
                when = header_time(paths[key]) or run.end
        if when is None or (playlist is not None and playlist not in tracked):
            continue
        if focus.run_holding(run.windows, when) is run.target:
            found[key] = when.timestamp()
    return found


def _cells(con, run: Run, shown: str, cfg, status: replay_progress.Status | None) -> list[_Cell]:
    """The run's eligible matches, oldest first, each with its state now."""
    from backpost import matches
    facts = _facts(con, run, cfg)
    abandoned = matches.abandoned_ids(con)
    cells = []
    for game in run.once:
        when = focus.try_local(game["played_at"])
        at = when.timestamp() if when is not None else 0.0
        guid = norm(game.get("match_guid"))
        cells.append(_Cell(guid, at, None, matches._result(game, abandoned), game["own_score"], game["opp_score"],
                           game["id"], "downloaded" if guid in facts.unlinked else "read"))
    for m in run.counted:
        cells.append(_Cell(norm(m["match_guid"]), m["ended_at"].timestamp(), None,
                           "Draw" if m["won"] is None else ("Win" if m["won"] else "Loss"),
                           m["own_score"], m["opp_score"]))
    cells.sort(key=lambda cell: cell.when)  # The page numbers its rows so: each counted match, oldest first
    for n, cell in enumerate(cells, 1):
        cell.n = n
    cells += [_Cell(key, at, None) for key, at in facts.extra.items()]
    cells.sort(key=lambda cell: cell.when)
    for cell in cells:
        if cell.state != "read":
            _set_state(cell, status, facts, shown)
    return cells


def _set_state(cell: _Cell, status: replay_progress.Status | None, facts: _Facts, shown: str) -> None:
    cell.code, cell.copy, cell.again = (status.of(cell.guid) if status is not None else None) or (None, 0, 0)
    if cell.guid in facts.skipped:
        cell.state = "skipped"
    elif cell.code in (READ, GET):
        cell.state = "reading" if cell.code == READ else "downloading"
    elif cell.code in (SAVED, UNREAD) or cell.guid in facts.on_disk or cell.guid in facts.unlinked:
        cell.state = "downloaded"
    elif shown == "analysing":  # The close fetch is done: nothing more comes in this close
        # A mark names live rows alone: a match without one (`extra`) can come while the run has a mark at all
        owed = facts.owed is not None and (cell.guid in facts.extra or facts.owed(cell.guid))
        cell.state = "coming" if owed else "none"
    elif cell.code in (LATE, NONE):
        cell.state = "late" if cell.code == LATE else "none"
    else:
        cell.state = "coming"


# ---------------------------------------------------------------- the line about what happens now

def _match(cells: list[_Cell]) -> str:
    """'match 3', '1 match' (no row, so no number yet) or '2 matches'."""
    if len(cells) > 1:
        return f"{len(cells)} matches"
    return "1 match" if cells[0].n is None else f"match {cells[0].n}"


def _head(cells: list[_Cell], step: str | None, shown: str) -> str:
    """What happens now, the most telling fact first: a read or a download that has to be done again, what failed, what
    the close waits for, then the ordinary steps."""
    def having(state=None, code=None, **more) -> list[_Cell]:
        return [c for c in cells if (state is None or c.state == state) and (code is None or c.code == code)
                and all(getattr(c, k) == v for k, v in more.items())]

    def said(text: str, found: list[_Cell]) -> str:
        line = text.format(match=_match(found))
        return line[0].upper() + line[1:]

    if found := having("downloaded", UNREAD):
        return said(brand.STRIP_READ_FAILED, found)
    if found := having("reading", again=1) or having("reading", copy=1):
        if found[0].copy:
            return brand.STRIP_READING_COPY_AGAIN if found[0].again else brand.STRIP_READING_COPY
        return said(brand.STRIP_READING_AGAIN, found)
    if found := having("downloading"):
        if all(c.copy for c in found):
            return said(brand.STRIP_DOWNLOADING_AGAIN, found)
        alone = len(found) == 1 and len(cells) > 1 and not having("coming") and not having("downloaded")
        return said(brand.STRIP_DOWNLOADING_ONE, found) if alone and having("read") else brand.REPLAYS_DOWNLOADING
    if step == SIGN_IN_FAILED:
        return brand.STRIP_SIGN_IN_FAILED
    if step == CHECK_AGAIN:
        return brand.STRIP_SIGN_IN_AGAIN
    if step == CHECK_FAILED:
        return brand.STRIP_CHECK_FAILED
    if shown != "analysing" and (found := having("coming", DROPPED)):
        return said(brand.STRIP_DOWNLOAD_FAILED, found)
    if found := having(code=COPY):
        return said(brand.STRIP_READ_FAILED, found)
    if found := having("late"):
        return said(brand.STRIP_LATE, found)
    if having("reading") or (having("downloaded") and having("read")):
        return brand.STRIP_READING
    if having("downloaded") and not having("coming"):
        return brand.STRIP_DOWNLOADED
    if step == CHECK:
        return brand.STRIP_CHECKING
    if having("coming", WAIT):
        return brand.REPLAYS_DOWNLOADING
    if shown == "analysing":
        if found := having("none"):
            return said(brand.STRIP_NONE, found)
    return brand.STRIP_READING if having("read") or having("downloaded") else brand.STRIP_WAITING


# ---------------------------------------------------------------- the line about the time

PAUSE_S = 2.5  # Answers further apart than this do not show when a read ended
STEADY = 2.0  # The slowest interval at most this many times the fastest; a wait longer than that is a stall


class _Pace:
    """The reads of one close as the page's answers saw them: the time of each rise of the count, and of the first
    read's start. `stalled`: a read took far longer than the ones before it, and stays so for the close."""

    def __init__(self, now: float) -> None:
        self.began = now  # The first answer about this close
        self.seen: tuple[float, int, bool] | None = None  # (time, reads done, a read runs)
        self.marks: list[tuple[float, int]] = []
        self.due = now  # The running read counts from here: the last rise, or when a file came after none
        self.stalled = False

    def observe(self, now: float, done: int, reading: bool, waiting: int) -> None:
        was, self.seen = self.seen, (now, done, reading)
        if was is None or now - was[0] > PAUSE_S or done < was[1]:
            self.marks, self.due = [], now
            return
        if done > was[1] or (reading and not was[2] and not self.marks):
            self.marks.append((now, done))
        if done > was[1] or not waiting:
            self.due = now
        steps = self._steps()
        self.stalled = self.stalled or bool(steps) and now - self.due > STEADY * sum(steps) / len(steps)

    def _steps(self) -> list[float]:
        """The seconds of each of the last three reads."""
        return [(t1 - t0) / (r1 - r0) for (t0, r0), (t1, r1) in zip(self.marks, self.marks[1:]) if r1 > r0][-3:]

    def left_s(self, now: float, waiting: int) -> float | None:
        """Seconds for `waiting` more reads at the pace of the last ones; None without two steady intervals. A late read
        never takes the time of the ones behind it."""
        steps = self._steps()
        if len(steps) < 2 or min(steps) <= 0 or max(steps) > STEADY * min(steps):
            return None
        each = sum(steps) / len(steps)
        left = each * waiting - min(now - self.marks[-1][0], each)
        return left if left > 0 else None


_paces: dict[tuple, _Pace] = {}  # By the run and its end: a session that closes a second time starts anew
_paces_lock = threading.Lock()


def _pace(run: Run, cells: list[_Cell], now: float) -> tuple[_Pace, float | None]:
    """(the pace of this close, the seconds left by it)."""
    key, waiting = (run.sid, run.ended_at), sum(1 for c in cells if c.state in ("downloaded", "reading"))
    with _paces_lock:
        for old in [k for k, pace in _paces.items() if k != key and pace.seen is not None and now - pace.seen[0] > 60.0]:
            del _paces[old]
        pace = _paces.setdefault(key, _Pace(now))
        pace.observe(now, sum(1 for c in cells if c.state == "read"), any(c.state == "reading" for c in cells), waiting)
        return pace, pace.left_s(now, waiting)


def _five(seconds: float) -> int:
    """Whole seconds to the nearest five."""
    return 5 * math.floor(seconds / 5 + 0.5)


def _time(run: Run, cells: list[_Cell], status: replay_progress.Status | None, wall: float, clock: float) -> str:
    """The next real check, else what is left, else how long such a close usually takes; "" when none is known, and for
    the rest of a close in which something failed, waited or stalled."""
    pace, left = _pace(run, cells, clock)
    if status is not None and status.next_at is not None:
        wait = math.ceil(status.next_at - wall)
        if wait <= 0:
            return ""
        # A try follows a failure that the strip shows. The close fetch waits for a match with no cell too (a casual or
        # an abandoned one), and then nothing on the strip says what failed
        failed = status.step is not None or (any(c.code in (DROPPED, COPY) for c in cells)
                                             and not any(c.state == "late" for c in cells))
        if failed:
            return brand.STRIP_NEXT_TRY.format(n=wait)
        return brand.STRIP_LAST_CHECK if status.last else brand.STRIP_NEXT_CHECK.format(n=wait)
    # The engine follows a run from the exit on, so no status is no word that nothing failed
    if status is None or not status.clean or pace.stalled or any(c.state in ("late", "none", "skipped") for c in cells):
        return ""
    if all(c.state in _ARRIVED for c in cells) and left is not None:
        n = _five(left)
        return brand.STRIP_LEFT.format(n=n) if n >= 5 else brand.STRIP_LEFT_SHORT
    usual = replay_progress.typical_s(len(cells))
    since = wall - run.end.timestamp() if run.end is not None else clock - pace.began
    if usual is None or since >= usual or not any(c.state != "read" for c in cells):
        return ""
    return brand.STRIP_USUALLY.format(n=max(5, _five(usual)))


# ---------------------------------------------------------------- the answers

STATUS_GAP_S = 0.5  # Between two reads of a status file, whichever run and whichever of the page's two questions asks
_status: tuple | None = None  # (the file, the time of its read, what it said)
_status_lock = threading.Lock()


def _followed(run: Run, wall: float, clock: float) -> replay_progress.Status | None:
    """The engine's status of the run, from a read at most STATUS_GAP_S old. None too when the last read was of another
    run and no new one is due yet: the database alone answers then."""
    global _status
    path = replay_progress.status_path(run.sid, run.started_at)
    with _status_lock:
        if _status is None or not 0 <= clock - _status[1] < STATUS_GAP_S:
            _status = (path, clock, replay_progress.read_status(run.sid, run.started_at, now=wall))
        return _status[2] if _status[0] == path else None


_full: tuple[tuple, bool] | None = None  # (the run, its list was full when its downloads were first seen)


def _again(con, run: Run, cfg, status: replay_progress.Status | None, wall: float) -> str:
    """The line about the game's next start; "" while the match history has not answered. Whether the list is full is
    asked once for the downloads that run: the oldest replay can come before others that the next match still stops."""
    global _full
    if status is None:  # A status that could not be read ends no download
        return ""
    if status.answered and status.downloading:
        full, key = _full, (run.sid, run.started_at)
        if full is None or full[0] != key:
            from backpost import replay_count
            found = replay_count.list_full(con, cfg, now=wall)
            full = _full = None if found is None else (key, found)
        if full is not None and full[1]:
            return brand.RL_CAN_OPEN_FULL
    else:
        _full = None
    if not status.answered:
        return ""
    return brand.RL_CAN_OPEN_LATE if status.late else brand.RL_CAN_OPEN


def _name_unsaved(con, cfg, cells: list[_Cell], download: str) -> None:
    """With replay download not on (`download`), a match whose replay is not in the replay folder gets none: the rule of
    the match notes (matches.live_note)."""
    from backpost import matches
    replays = matches.LocalReplays(con, cfg)
    for cell in cells:
        if cell.state in ("coming", "late") and replays.unsaved(
                {"match_guid": cell.guid, "ended_at": datetime.fromtimestamp(cell.when, timezone.utc)}, download):
            cell.state = "none"


def _count(cells: list[_Cell]) -> dict[str, int]:
    return {"read": sum(1 for c in cells if c.state == "read"), "total": len(cells)}


def progress_of(con, run: Run, shown: str, cfg=None, *, follow: bool = False, wall: float | None = None,
                clock: float | None = None) -> tuple[dict | None, dict | None, dict | None]:
    """(progress, strip, replays) of a run in the page's state `shown`. `progress` {text, done, total}: None unless it
    closes or its close failed. `strip` {read, total, count, head, eta, cells (newest first)}: None when no match is known,
    or when replay download is not on and no replay is here; done and total are None then too, so the page keeps its plain
    line. `again` in the strip, and in `progress` when there is no strip: Rocket League can open again ("" or absent: not
    yet).
    `replays` {read, total}: the same count in every state but 'playing'. `follow`: the Session page shows the run,
    so the engine's status file is read and the reads are timed. `wall` and `clock` are injectable (tests)."""
    if shown == "playing":
        return None, None, None
    if shown not in CLOSING_STATES:
        failed = {"text": brand.REPLAYS_FAILED, "done": None, "total": None} if shown == "error" else None
        return failed, None, _count(_cells(con, run, "analysing", cfg, None))
    wall = datetime.now(timezone.utc).timestamp() if wall is None else wall
    clock = time.monotonic() if clock is None else clock
    status = _followed(run, wall, clock) if follow else None
    cells = _cells(con, run, shown, cfg, status)
    again = _again(con, run, cfg, status, wall)
    unknown = {"text": brand.REPLAYS_DOWNLOADING, "done": None, "total": None, **({"again": again} if again else {})}
    replays = _count(cells)
    if not cells:
        return unknown, None, replays
    read, total = replays["read"], replays["total"]
    if any(c.state in ("coming", "late", "none") for c in cells):
        from backpost import app_settings
        download = app_settings.replay_download_state()
        if download != "on":
            if all(c.state in ("coming", "late", "none") for c in cells):
                return unknown, None, replays
            _name_unsaved(con, cfg, cells, download)
    text = brand.REPLAYS_READING.format(done=read, total=total) if shown == "analysing" else brand.REPLAYS_DOWNLOADING
    progress = {"text": text, "done": read, "total": total}
    from backpost import report_fmt
    head = _head(cells, status.step if status is not None else None, shown)
    return progress, {
        "read": read, "total": total, "again": again, "head": head,
        "eta": _time(run, cells, status, wall, clock) if follow else "",
        "count": brand.REPLAYS_READ.format(done=read, total=total, replays="replay" if total == 1 else "replays"),
        "cells": [{"n": c.n, "result": c.result, "state": c.state, "word": WORDS[c.state],
                   "score": report_fmt.score_text(c.own, c.opp) if c.result is not None else None,
                   "game_id": c.game_id, "match_guid": c.guid or None} for c in reversed(cells)]}, replays


def answer(con, session_id: int, cfg=None, *, rl_up=None) -> dict:
    """The small answer the page asks for while a run closes: {ok, id, state, strip}, without the report's parts."""
    run = run_of(con, session_id, cfg)
    if run is None:
        return {"ok": False, "error": "Session not found."}
    shown = shown_state(run, rl_up)
    return {"ok": True, "id": run.sid, "state": shown,
            "strip": progress_of(con, run, shown, cfg, follow=True)[1]}


def end_followed(con, session_id: int, cfg=None, *, tracker: replay_progress.Tracker | None = None) -> None:
    """The run's close is over: its status file goes, and a clean close that read every match leaves its duration.
    Never raises."""
    tracker = replay_progress.TRACKER if tracker is None else tracker
    count = {}
    try:
        with db.one_view(con):
            run = run_of(con, session_id, cfg)
            if run is not None:
                count = {**_count(_cells(con, run, "analysing", cfg, None)), "files": _files(run)}
    except Exception as exc:
        warn("session", exc, "closed run read", once="session-closed-run")
    tracker.end(session_id, **count)
