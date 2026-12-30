"""Parse once. The frame-derived detail of a match (everything the Match page draws from the
replay frames that is not a scalar stat) is stored once, when the pipeline processes the game, in the match_detail
table (db step 5). The Match page reads it and never parses a replay.

Detail = roster players, MatchGUID, map, match length, overtime, the owner's boost series and every player's boost
series by match second, goal marks, the game clock of every goal frame, the Positioning heat cells and the Speed split.
The numeric per-player stats stay in stat_values.

A game with no detail row, or a row of an older DETAIL_VERSION (with its replay file on disk), reads "pending": a
readable older row is still returned so the page keeps drawing its old detail, and request() queues one rebuild in an
idle-priority child process (one game at a time; it waits while Rocket League runs or its state is unknown, and until a
restore ends). The rebuild writes the row; the next read has it. Bump DETAIL_VERSION when derive() changes: old rows
are rebuilt lazily by the same queue and by the backfill tool (tools/subtr_backfill.py).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import zlib
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from backpost import timeutil
from backpost.logutil import warn

DETAIL_VERSION = 4
DISABLE_ENV = "BACKPOST_NO_DETAIL_REBUILD"  # "1": request() queues nothing (the test suite sets it; a test clears it)
READY, PENDING, UNAVAILABLE = "ready", "pending", "unavailable"
RL_WAIT_S = 30.0  # The rebuild queue looks again this often while it has to wait
IDLE_PRIORITY_CLASS = 0x40
CHILD_TIMEOUT_S = 60.0  # Bound on one detail rebuild child; a hung parser is killed instead of blocking the queue


# ---------- derive (pipeline time: the frames are in hand) ----------

def derive(frames: dict, player_id: str, *, bundle: dict | None = None) -> dict:
    """The stored detail of one game from its parsed frames: the values matches.match_detail and debrief.game_model
    take from the frames, computed by the same helpers (report facade) so a stored read gives the same payload."""
    from backpost import live, report
    from backpost.replay import roster
    from backpost.report_data import derived as frame_bundle
    from backpost.game_clock import GoalClock, goal_seconds_remaining

    bundle = frame_bundle(frames, player_id) if bundle is None else bundle
    clock = bundle["clock"]
    players = roster(frames["meta"])
    headers = dict(frames["meta"].get("all_headers") or [])
    owner = next((p for p in players if p.remote_id == player_id), None)
    own_team = owner.team if owner else 0  # report._scoreboard_facts' rule
    cells, speed = report._heat_and_speed(bundle["times"], bundle["player_frames"], own_team)
    goal_frames = report._goal_frames(frames, len(clock))
    prepared_clock = GoalClock(frames) if goal_frames else None
    goals = []
    for fr, team, name in goal_frames:
        seconds, overtime = goal_seconds_remaining(frames, fr, prepared=prepared_clock)
        goals.append([team, name, seconds, bool(overtime)])
    guid = headers.get("MatchGUID")
    boost_by_player = bundle["boost_by_player"]
    # Every player's boost series in roster order (the owner's own "boost" stays for the pages); [] without frames
    boost_players = [{"id": p.remote_id, "name": p.name, "team": p.team,
                      "series": boost_by_player.get(p.remote_id, [])} for p in players]
    try:
        heat_by_player = report._heat_cells_by_player(
            frames, bundle["times"], own_team,
            owner_id=player_id, owner_cells=cells if bundle["player_frames"] else None,
        )
    except Exception as exc:
        warn("match_store", exc, "heat players")
        heat_by_player = {}
    heat_players = [{"id": p.remote_id, "name": p.name, "team": p.team,
                     "cells": cells if p.remote_id == player_id else heat_by_player.get(p.remote_id, [])}
                    for p in players]
    return {"version": DETAIL_VERSION,
            "players": [asdict(p) for p in players],
            "match_guid": live.normalize_guid(guid) if guid else None,
            "map": headers.get("MapName"),
            "length_s": max(clock) if clock else None,
            "overtime": bool(bundle["overtime"]),
            "boost": bundle["boost"], "boost_players": boost_players, "marks": bundle["marks"], "goals": goals,
            "cells": cells, "heat_players": heat_players, "speed": speed}


def player_parts(detail: dict) -> set[tuple[str, str]]:
    """(player, "boost" or "heat") for every boost series and heat grid that a detail holds. derive leaves the list of
    a player empty when the frames lack the player or cannot be read."""
    return {(player.get("id"), part) for part, players, values in (("boost", "boost_players", "series"),
                                                               ("heat", "heat_players", "cells"))
            for player in detail.get(players) or [] if player.get(values)}


def header_detail(path, info=None) -> dict:
    """The detail of a replay whose frames cannot be derived: the header's roster and MatchGUID (`info`, else
    replay.load_info, a header read), no frame parts ("frames": False). The page then shows the scoreboard as it did
    from the header."""
    from backpost import live, replay
    info = info or replay.load_info(path)
    return {"version": DETAIL_VERSION, "frames": False,
            "players": [asdict(p) for p in info.players],
            "match_guid": live.normalize_guid(info.match_guid) if info.match_guid else None, "map": None,
            "length_s": None, "overtime": False, "boost": [], "boost_players": [], "marks": [], "goals": [],
            "cells": [], "heat_players": [], "speed": {}}


_SCOREBOARD_KEYS = {"core.goals": "goals", "core.shots": "shots", "core.saves": "saves", "core.assists": "assists",
                    "core.score": "score"}


def roster_without_detail(con: sqlite3.Connection, game) -> list:
    """The scoreboard roster of a game with no stored frame detail, never from the frames: the stored subtr rows
    (stat_values, every player's name, team and core counts) when the match has them, else the replay HEADER
    (replay.load_info: subtr's get_replay_meta, about 0.02 s, as the Home card reads it) when the file still holds
    this match, else []."""
    from backpost import backfill as stored_games, replay, stats_store
    from backpost.replay import Player
    try:
        key = stats_store.match_key_for_game(con, game["id"])
        rows = con.execute(
            "SELECT player, player_name, team, stat_key, value FROM stat_values "
            "WHERE match_key = ? AND source = 'subtr' AND team IS NOT NULL AND player NOT LIKE 'team:%' AND player != 'match' AND stat_key IN "
            f"({','.join('?' * len(_SCOREBOARD_KEYS))})", (key, *_SCOREBOARD_KEYS)).fetchall() if key else []
    except sqlite3.Error as exc:  # an old file without the stat table
        warn("match_store", exc, "stored roster read", once="match-store-roster")
        rows = []
    if rows:
        found: dict[str, dict] = {}
        for player, name, team, stat, value in rows:
            entry = found.setdefault(player, {"remote_id": player, "name": name or "", "team": int(team),
                                              "is_bot": False, "goals": 0, "shots": 0, "saves": 0, "assists": 0,
                                              "score": 0})
            entry[_SCOREBOARD_KEYS[stat]] = int(value)
        return [Player(**p) for p in sorted(found.values(), key=lambda p: (p["team"], p["remote_id"]))]
    path = game["path"]
    if not path or not Path(path).is_file():
        return []
    try:
        info = replay.load_info(path)
        stored_games.check_stored_match(game, info.match_guid, info.date)
        return info.players
    except (replay.ParseError, OSError) as exc:
        warn("match_store", exc, "replay header roster")
        return []


def players(detail: dict | None) -> list:
    """The detail's roster as replay.Player objects ([] without a detail)."""
    from backpost.replay import Player
    return [Player(**p) for p in (detail or {}).get("players") or []]


# ---------- the table ----------

def _pack(detail: dict) -> bytes:
    return zlib.compress(json.dumps(detail, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6)


def _unpack(blob) -> dict:
    data = json.loads(zlib.decompress(bytes(blob)).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"detail is {type(data).__name__}, not an object")
    return data


def write(con: sqlite3.Connection, game_id: int, detail: dict | None, error: str | None = None) -> None:
    """Replace the game's row (no commit). detail None with `error` records a failed build at this version, so the
    page says unavailable and no poll queues it again until DETAIL_VERSION changes."""
    from backpost import stats_store
    con.execute("INSERT OR REPLACE INTO match_detail (game_id, match_key, detail_version, payload, error, written_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (int(game_id), stats_store.match_key_for_game(con, game_id), DETAIL_VERSION,
                 None if detail is None else _pack(detail), error, timeutil.now_iso()))


def lookup(con: sqlite3.Connection, game) -> tuple[str, dict | None]:
    """(state, detail) of a games row (a mapping with id and path); never parses, never writes.
    READY: the stored detail of the current version, or a readable older detail whose replay file is gone.
    UNAVAILABLE: the frames could not be read at this version (the detail is the header's, header_detail, or None
    when the header failed too), the file was not shown to hold this match (None, or the older header's detail), or
    no replay file to build from (with no readable older detail).
    PENDING: no row, an unreadable payload, or a readable older detail with the replay file present (returns
    `(PENDING, old)` so callers still draw the old detail while one rebuild runs)."""
    try:
        row = con.execute("SELECT detail_version, payload FROM match_detail WHERE game_id = ?",
                          (int(game["id"]),)).fetchone()
    except sqlite3.Error as exc:  # a read-only open of a file without the table
        warn("match_store", exc, "detail read", once="match-store-read")
        row = None
    old_detail = None
    if row is not None:
        if row[0] == DETAIL_VERSION:
            if row[1] is None:
                return UNAVAILABLE, None
            try:
                detail = _unpack(row[1])
                return (UNAVAILABLE if detail.get("frames") is False else READY), detail
            except (zlib.error, ValueError, TypeError) as exc:
                warn("match_store", exc, f"detail of game {game['id']} unreadable")
        elif row[1] is not None:
            try:
                old_detail = _unpack(row[1])
            except (zlib.error, ValueError, TypeError) as exc:
                warn("match_store", exc, f"detail of game {game['id']} unreadable")
    path = game["path"]
    if not path or not Path(path).is_file():
        if old_detail is not None:
            return (UNAVAILABLE if old_detail.get("frames") is False else READY), old_detail
        return UNAVAILABLE, None
    return PENDING, old_detail


def store(con: sqlite3.Connection, game_id: int, frames: dict, player_id: str, path=None, *,
          bundle: dict | None = None) -> bool:
    """Pipeline time: derive and write the game's detail from the frames in hand, then commit. Frames the derivation
    cannot read store the header's detail (header_detail of `path`). Never raises; a failure rolls back only this
    write and prints one line (the page then queues a rebuild)."""
    from backpost import db
    try:
        try:
            detail = derive(frames, player_id, bundle=bundle)
        except Exception as exc:
            if path is None:
                raise
            print(f"match detail: game {game_id}: frames not derived ({type(exc).__name__}: {exc}); header only",
                  flush=True)
            detail = header_detail(path)
        write(con, game_id, detail)
        con.commit()
        return True
    except Exception as exc:
        try:
            con.rollback()
        except sqlite3.Error as err:
            warn("match_store", err, "detail rollback")
        print(f"match detail: game {game_id} not stored: {type(exc).__name__}: {exc}", flush=True)
        return False


def _existing_detail(con: sqlite3.Connection, game_id: int) -> dict | None:
    """Readable stored detail of `game_id` (any version), or None when missing or unreadable."""
    row = con.execute("SELECT payload FROM match_detail WHERE game_id = ?", (int(game_id),)).fetchone()
    if row is None or row[0] is None:
        return None
    try:
        return _unpack(row[0])
    except (zlib.error, ValueError, TypeError) as exc:
        warn("match_store", exc, f"existing detail of game {game_id} unreadable")
        return None


def rebuild(con: sqlite3.Connection, game_id: int, loader: Callable | None = None) -> bool:
    """Parse the game's replay and write its detail (no commit). True when the frame detail was written. A failed
    parse or derivation, or a file not shown to hold this match (backfill.check_stored_match), keeps a readable older
    frame detail at the current version with the error text (False: the page keeps drawing it, nothing queues it
    again). Without one, frames the parser cannot read write the header's detail (header_detail), or a failed row when
    the header fails too or is not this match's (False both); any other error raises as before (the child exits 1, the
    backfill counts it failed and tries again on its next run). A missing games row raises KeyError."""
    from backpost import backfill as stored_games, replay
    # Read outside the try block: a database fault there would mark the older detail as current, with no second try
    game = stored_games.stored_match(con, game_id)
    if game is None:
        raise KeyError(f"game {game_id} not found")
    path, player_id = game["path"], game["player_id"]
    try:
        frames = (loader or replay.load_frames)(path)
        stored_games.check_stored_match(game, *stored_games.match_identity(frames.get("meta")))
        detail = derive(frames, player_id)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"[:500]
        existing = _existing_detail(con, game_id)
        if existing is not None and existing.get("frames") is not False:
            write(con, game_id, existing, error)
            return False
        if not isinstance(exc, (replay.ParseError, OSError)):
            raise
        try:
            info = replay.load_info(path)
            stored_games.check_stored_match(game, info.match_guid, info.date)
            write(con, game_id, header_detail(path, info), error)
        except (replay.ParseError, OSError) as header_exc:
            write(con, game_id, existing, f"{error}; header: {type(header_exc).__name__}: {header_exc}"[:1000])
        return False
    write(con, game_id, detail)
    return True


# ---------- the rebuild queue (engine) ----------

def _idle_priority() -> None:
    if os.name != "nt":
        return
    import ctypes
    kernel32 = ctypes.windll.kernel32
    kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), IDLE_PRIORITY_CLASS)


def _worker(db_path: str, game_id: int) -> None:
    """Child process at idle priority on its own connection: one game's detail, then commit. Exit code 0 when
    written (a failed row counts), 2 when the database did not open, 1 on any other failure."""
    try:
        _idle_priority()
    except Exception as exc:
        warn("match_store", exc, "worker priority")
    from backpost import db
    t0 = time.perf_counter()
    try:
        con = db.connect(db_path, timeout=30.0)
    except Exception as exc:
        print(f"match detail: game {game_id}: database not opened: {type(exc).__name__}: {exc}", flush=True)
        raise SystemExit(2) from exc
    try:
        rebuild(con, game_id)
        con.commit()
    except Exception as exc:
        con.rollback()
        print(f"match detail: game {game_id}: not stored: {type(exc).__name__}: {exc}", flush=True)
        raise SystemExit(1) from exc
    finally:
        con.close()
    print(f"TIMING detail {game_id} rebuild={time.perf_counter() - t0:.2f}", flush=True)


_lock = threading.Lock()
_queue: list[tuple[str, int]] = []
_queued: set[int] = set()  # game ids queued or rebuilding now (one rebuild per game, never one per poll)
_failed: set[int] = set()  # game ids whose child failed in this process: not queued again until a restart
_runner: threading.Thread | None = None


def _rl_up() -> bool:
    from backpost import opener
    return bool(opener.rl_up_or_unknown())  # Unknown counts as running


rl_up: Callable[[], bool] = _rl_up  # tests replace it
_sleep = time.sleep


def _spawn(db_path: str, game_id: int):
    import multiprocessing
    proc = multiprocessing.get_context("spawn").Process(
        target=_worker, args=(db_path, game_id), name="backpost-match-detail", daemon=True)
    proc.start()
    return proc


class ChildFailed(RuntimeError):
    """The detail child did not spawn or did not exit 0 (the page keeps reading "pending")."""


def _child_failed(kind: str, text: str) -> None:
    """One warning line per failure kind per process (later ones are counted: logutil.warn once)."""
    warn("match_store", ChildFailed(text), "detail child", once=f"detail-child-{kind}")


_current = None  # the running child (multiprocessing.Process), for probes and stop_child()


def _run_one(db_path: str, game_id: int) -> bool:
    global _current
    try:
        proc = _spawn(db_path, game_id)
    except Exception as exc:
        _child_failed("spawn", f"game {game_id}: did not spawn: {type(exc).__name__}: {exc}")
        return False
    _current = proc
    print(f"match detail: game {game_id}: child started pid {proc.pid}", flush=True)
    try:
        proc.join(CHILD_TIMEOUT_S)
        if proc.exitcode is None:
            _child_failed("timeout", f"game {game_id}: child pid {proc.pid} timed out after {CHILD_TIMEOUT_S:g}s")
            proc.kill()
            proc.join(2)
            return False
    finally:
        _current = None
    if proc.exitcode != 0:
        _child_failed(f"exit-{proc.exitcode}", f"game {game_id}: child pid {proc.pid} exited {proc.exitcode}")
        return False
    return True


def stop_child() -> int | None:
    """Drop the queue and kill the running child; its pid, or None when none ran."""
    proc = _current
    with _lock:
        _queue.clear()
        _queued.clear()
    if proc is None:
        return None
    proc.kill()
    proc.join(10)
    return proc.pid


def _run_queue() -> None:
    global _runner
    while True:
        with _lock:
            if not _queue:
                _runner = None
                return
            db_path, game_id = _queue[0]
        try:
            from backpost import restore
            # Never parse beside a running game, and write nothing until a restore ends. The queue waits and keeps its
            # order: a child that failed instead would leave its match pending until the app starts again.
            if rl_up() or restore.unfinished(Path(db_path).parent):
                _sleep(RL_WAIT_S)
                continue
            ok = _run_one(db_path, game_id)
        except Exception as exc:
            warn("match_store", exc, f"game {game_id}: rebuild", once="match-store-queue")
            ok = False
        with _lock:
            if _queue and _queue[0] == (db_path, game_id):
                _queue.pop(0)
            _queued.discard(game_id)
            if not ok:
                _failed.add(game_id)


def request(con: sqlite3.Connection, game_id: int) -> bool:
    """Queue one rebuild of the game's detail (True when queued now or already queued). False when nothing is
    queued: DISABLE_ENV set, playback (BACKPOST_PLAYBACK), an in-memory database, a game whose rebuild failed in this
    process, or an error (one line). Never raises, never parses on the caller's thread."""
    global _runner
    from backpost import playback
    if os.environ.get(DISABLE_ENV) or playback.active():
        return False
    try:
        db_path = next((r[2] for r in con.execute("PRAGMA database_list") if r[1] == "main"), "") or ""
        if not db_path:
            return False
        game_id = int(game_id)
        with _lock:
            if game_id in _queued:
                return True
            if game_id in _failed:
                return False
            _queued.add(game_id)
            _queue.append((db_path, game_id))
            if _runner is None:
                _runner = threading.Thread(target=_run_queue, name="backpost-detail-queue", daemon=True)
                _runner.start()
        return True
    except Exception as exc:
        warn("match_store", exc, f"game {game_id}: rebuild not queued", once="match-store-request")
        return False


def wait(timeout: float) -> bool:
    """True when the queue is empty and no child runs within `timeout` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        with _lock:
            if _runner is None and not _queue:
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


# ---------- the backfill (tools/subtr_backfill.py) ----------

def has_current(con: sqlite3.Connection, game_id: int) -> bool:
    """True when the game has a detail row of the current DETAIL_VERSION (a failed one counts: it is not retried)."""
    row = con.execute("SELECT detail_version FROM match_detail WHERE game_id = ?", (game_id,)).fetchone()
    return row is not None and row[0] == DETAIL_VERSION


def backfill(con: sqlite3.Connection, *, limit: int | None = None, dry_run: bool = False,
             rl_up: Callable[[], bool], loader: Callable | None = None, out=print) -> dict:
    """Write the detail of every stored game without a row of the current DETAIL_VERSION, oldest game first, one
    commit per game (resumable). `limit` caps the games parsed; `dry_run` lists them and parses nothing. Rocket
    League up (or unknown) before a game stops the run. Returns {todo, done, failed, current, missing, stopped,
    seconds, bytes}."""
    import gc
    games = con.execute("SELECT id, path FROM games ORDER BY id").fetchall()
    todo, current, missing = [], 0, 0
    for game_id, path in games:
        if has_current(con, game_id):
            current += 1
        elif not path or not Path(path).is_file():
            missing += 1
        else:
            todo.append((game_id, path))
    if limit is not None:
        todo = todo[:max(0, int(limit))]
    result = {"todo": len(todo), "done": 0, "failed": 0, "current": current, "missing": missing, "stopped": False,
              "seconds": 0.0, "bytes": 0}
    out(f"detail backfill: {len(games)} games, {current} current, {missing} without a replay file, "
        f"{len(todo)} to parse{' (dry run)' if dry_run else ''}")
    t0 = time.perf_counter()
    for i, (game_id, path) in enumerate(todo, 1):
        if dry_run:
            out(f"[{i}/{len(todo)}] game {game_id}: {Path(path).name}")
            continue
        if rl_up():
            out("detail backfill: Rocket League is running: stopped")
            result["stopped"] = True
            break
        mark = time.perf_counter()
        try:
            ok = rebuild(con, game_id, loader)
            con.commit()
        except Exception as exc:
            con.rollback()
            result["failed"] += 1
            out(f"[{i}/{len(todo)}] game {game_id}: failed: {type(exc).__name__}: {exc}")
            continue
        finally:
            gc.collect()  # the frames of one replay are hundreds of MB: let them go before the next
        size, error = con.execute("SELECT length(payload), error FROM match_detail WHERE game_id = ?",
                                  (game_id,)).fetchone()
        result["bytes"] += size or 0
        result["done" if ok else "failed"] += 1
        out(f"[{i}/{len(todo)}] game {game_id}: {'stored ' + str(size) + ' bytes' if ok else 'failed: ' + error}, "
            f"{time.perf_counter() - mark:.1f} s")
    result["seconds"] = time.perf_counter() - t0
    if not dry_run:
        per = result["seconds"] / max(1, result["done"] + result["failed"])
        out(f"detail backfill: {result['done']} games, {result['bytes']} bytes, {result['failed']} failed, "
            f"{result['seconds']:.0f} s ({per:.1f} s per game){', stopped' if result['stopped'] else ''}")
    return result
