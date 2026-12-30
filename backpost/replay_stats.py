"""Every numeric stat of the subtr-actor stat modules the app shows into the stat table (source 'subtr').

One call per replay: subtr_actor.get_summed_stats(path, module_names=MODULES) (about 0.1 to 0.25 s; every module
the parser has takes 0.5 to 0.75 s). That call holds the GIL for its whole run, so a new replay, which can arrive
while Rocket League runs, never makes it on the watcher, live or overlay threads: start() hands the game to one child
process at idle priority, one game at a time. The call takes a path, so the replay is parsed again (subtr has no
parsed-replay object to reuse).

Rows: one per (player, key). A player row has the replay.remote_id_str form ('Epic:<hex>', the games/matches form);
the owner's rows carry is_owner (games.player_id). A team row is 'team:0' / 'team:1', a match row 'match'
(stats_store). Key = '<module>.<stat>' with the parser's own names; a nested number table gives '<module>.<stat>.<sub>';
a labelled table ({"entries": [{"labels": [{key, value}], count | value}]}) gives one key per entry:
'<module>.<stat>[<k>=<v>,<k>=<v>]' (labels in key order). Booleans (the parser's is_last_<x> tracker flags), text,
None, lists and non-finite numbers are not stats: they are skipped and counted in the one summary line per replay.
Event lists (events, *_events, timeline, ...) are not read. A module whose shape fails is left out with one line;
the other modules are written.
"""
from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from backpost import stats_store
from backpost.logutil import warn

SOURCE = "subtr"
MODULES = ("boost", "core", "demo", "powerslide")  # every module stat_list.SUBTR_FORMS and match_store read
DISABLE_ENV = "BACKPOST_NO_SUBTR_STATS"  # "1": start() spawns nothing (the test suite sets it; a test clears it)
TEAM_PARTS = (("team_zero", 0), ("team_one", 1))
IDLE_PRIORITY_CLASS = 0x40
CHILD_TIMEOUT_S = 60.0  # Bound on one child game reply; a hung parser is killed instead of blocking the queue


class SummedError(Exception):
    """subtr-actor could not give the summed stats of a replay. The original exception is chained."""


# ---------- the parser ----------

def summed(path, modules=MODULES) -> dict:
    """subtr_actor.get_summed_stats of one replay file (never the snapshot call); `modules` None is every module the
    parser has. A panic inside the Rust parser is a SummedError too; the engine's stop (KeyboardInterrupt, SystemExit)
    passes."""
    import subtr_actor
    from backpost.replay import _parser_panic
    try:
        return subtr_actor.get_summed_stats(str(path), module_names=None if modules is None else list(modules))
    except Exception as exc:
        raise SummedError(f"summed stats of {path}: {type(exc).__name__}: {exc}") from exc
    except BaseException as exc:
        if not _parser_panic(exc):
            raise
        raise SummedError(f"summed stats of {path}: {type(exc).__name__}: {exc}") from exc


@lru_cache(maxsize=2)
def source_version(modules=MODULES) -> str:
    """'subtr-actor-py <version>; modules <n> <sha256[:8] of the sorted module names>' (None: every module)."""
    from importlib import metadata
    import subtr_actor
    parser = next((d.version for d in metadata.distributions(name="subtr-actor-py")), "unknown")
    names = sorted(str(n) for n in (subtr_actor.get_stats_module_names() if modules is None else modules))
    digest = hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()[:8]
    return f"subtr-actor-py {parser}; modules {len(names)} {digest}"


# ---------- flattening ----------

def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def _kind(value) -> str:
    """The skip counter's name for a value that is not a stat."""
    if isinstance(value, bool):
        return "flag"
    if value is None:
        return "empty"
    if isinstance(value, str):
        return "text"
    if isinstance(value, (int, float)):
        return "not finite"
    return type(value).__name__


def _label(labels) -> str:
    pairs = sorted((str(item["key"]), str(item["value"])) for item in labels)
    return ",".join(f"{k}={v}" for k, v in pairs)


def flatten(prefix: str, stats: dict, skipped: Counter) -> list[tuple[str, float]]:
    """(key, value) pairs of one stats dict under `prefix` ('<module>'); values that are not stats go to `skipped`."""
    out: list[tuple[str, float]] = []
    for name, value in stats.items():
        key = f"{prefix}.{name}"
        number = _number(value)
        if number is not None:
            out.append((key, number))
        elif isinstance(value, dict) and isinstance(value.get("entries"), list):
            for entry in value["entries"]:
                raw = entry.get("count", entry.get("value"))
                got = _number(raw)
                if got is None:
                    skipped[_kind(raw)] += 1
                    continue
                out.append((f"{key}[{_label(entry.get('labels') or [])}]", got))
        elif isinstance(value, dict):
            out.extend(flatten(key, value, skipped))
        else:
            skipped[_kind(value)] += 1
    return out


def _roster(summary: dict) -> dict[str, tuple[str, int]]:
    """{player id: (name, team)} from the summed output's replay_meta."""
    from backpost.replay import remote_id_str
    meta = summary.get("replay_meta") or {}
    out = {}
    for part, team in TEAM_PARTS:
        for entry in meta.get(part) or []:
            out[remote_id_str(entry.get("remote_id"), entry.get("local_id"))] = (str(entry.get("name", "")), team)
    return out


def _module_rows(module: str, body, owner_id: str, roster: dict, skipped: Counter) -> list[dict]:
    from backpost.replay import remote_id_str
    if not isinstance(body, dict):
        raise TypeError(f"module body is {type(body).__name__}, not a dict")
    rows: list[dict] = []
    players = body.get("player_stats")
    if players is not None:
        if not isinstance(players, list):
            raise TypeError(f"player_stats is {type(players).__name__}, not a list")
        for entry in players:
            player = remote_id_str(entry["player_id"])
            name, team = roster.get(player, (None, None))
            for key, value in flatten(module, entry["stats"], skipped):
                rows.append({"player": player, "key": key, "value": value, "name": name, "team": team,
                             "is_owner": player == owner_id})
    for part, team in TEAM_PARTS:
        stats = body.get(part)
        if stats is not None:
            if not isinstance(stats, dict):
                raise TypeError(f"{part} is {type(stats).__name__}, not a dict")
            rows += [{"player": stats_store.team_player(team), "key": key, "value": value, "team": team}
                     for key, value in flatten(module, stats, skipped)]
    stats = body.get("stats")
    if stats is not None:
        if not isinstance(stats, dict):
            raise TypeError(f"stats is {type(stats).__name__}, not a dict")
        rows += [{"player": stats_store.MATCH_PLAYER, "key": key, "value": value}
                 for key, value in flatten(module, stats, skipped)]
    return rows


def rows_from_summed(summary: dict, owner_id: str) -> tuple[list[dict], dict]:
    """(rows for stats_store.write_stats, report). report: modules (count read), failed ([module names]),
    skipped (Counter of value kinds), duplicates (rows dropped: a (player, key) seen before), owner_rows."""
    modules = summary.get("modules")
    if not isinstance(modules, dict):
        raise SummedError(f"summed stats: modules is {type(modules).__name__}, not a dict")
    roster = _roster(summary)
    rows, failed, skipped, seen, duplicates = [], [], Counter(), set(), 0
    for module in sorted(modules):
        try:
            got = _module_rows(str(module), modules[module], owner_id, roster, skipped)
        except Exception as exc:  # one module's odd shape never loses the others
            warn("replay_stats", exc, f"module {module} not stored")
            failed.append(str(module))
            continue
        for row in got:
            pair = (row["player"], row["key"])
            if pair in seen:
                duplicates += 1
                continue
            seen.add(pair)
            rows.append(row)
    floor_shots(rows)
    report = {"modules": len(modules), "failed": failed, "skipped": skipped, "duplicates": duplicates,
              "owner_rows": sum(1 for r in rows if r.get("is_owner"))}
    return rows, report


def floor_shots(rows: list[dict]) -> int:
    """A goal is a shot on goal (the stat site's rule). The parser's core.shots is Rocket League's own counter
    (the replay header's Shots), which can miss the shot of a goal (e.g. goals 2, shots 1). Each player row
    pair is lifted to shots = goals, and the player's team row (team:0 / team:1) gains the same lift, so the team's
    shots stay the sum of its players'. Changes `rows` in place; returns the shots added."""
    by = {(r["player"], r["key"]): r for r in rows}
    lifts: dict[int, float] = {}
    added = 0.0
    for (player, key), row in by.items():
        if key != "core.shots" or str(player).startswith("team:") or player == stats_store.MATCH_PLAYER:
            continue
        goals = by.get((player, "core.goals"))
        if goals is not None and row["value"] < goals["value"]:
            lift = goals["value"] - row["value"]
            row["value"] = goals["value"]
            added += lift
            if isinstance(row.get("team"), int):
                lifts[row["team"]] = lifts.get(row["team"], 0.0) + lift
    for team, lift in lifts.items():
        team_row = by.get((stats_store.team_player(team), "core.shots"))
        if team_row is not None:
            team_row["value"] += lift
    return int(added)


# ---------- writing ----------

def _game(con: sqlite3.Connection, game_id: int):
    return con.execute("SELECT path, player_id, played_at FROM games WHERE id = ?", (game_id,)).fetchone()


def write_for_game(con: sqlite3.Connection, game_id: int, summary: dict | None = None,
                   loader: Callable[[str], dict] = summed, *, read: tuple[list[dict], dict] | None = None) -> int:
    """Parse the game's replay (or take `summary`, or `read`: what rows_from_summed gave) and replace its 'subtr' rows,
    in one savepoint; no commit. A file read here that is not shown to hold the game's match is a ParseError.
    Prints one summary line. Returns the rows written; 0 for no games row or no match key."""
    row = _game(con, game_id)
    key = stats_store.match_key_for_game(con, game_id)
    if row is None or not key:
        print(f"subtr stats: game {game_id}: no games row or match key, nothing written", flush=True)
        return 0
    path, owner, played_at = row
    if read is None and summary is None:
        from backpost import backfill as stored_games
        summary = loader(path)
        stored_games.check_stored_match(stored_games.stored_match(con, game_id),
                                        *stored_games.match_identity(summary.get("replay_meta")))
    rows, report = read or rows_from_summed(summary, owner)
    written = stats_store.write_stats(con, key, rows, SOURCE, source_version(), played_at=played_at,
                                      roster_game_id=game_id)
    skipped = ", ".join(f"{k} {n}" for k, n in sorted(report["skipped"].items())) or "none"
    print(f"subtr stats: game {game_id}: {written} rows ({report['owner_rows']} owner), {report['modules']} modules, "
          f"{len(report['failed'])} failed{' (' + ', '.join(report['failed']) + ')' if report['failed'] else ''}, "
          f"skipped values: {skipped}, duplicates {report['duplicates']}", flush=True)
    if not report["owner_rows"]:
        print(f"subtr stats: game {game_id}: owner {owner} not in the stat rows", flush=True)
    return written


def has_current(con: sqlite3.Connection, game_id: int) -> bool:
    """True when the game's account has current 'subtr' rows."""
    return stats_store.has_current_for_game(con, game_id, SOURCE, source_version())


# ---------- the child process (engine) ----------

def _idle_priority() -> None:
    if os.name != "nt":
        return
    import ctypes
    kernel32 = ctypes.windll.kernel32
    kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), IDLE_PRIORITY_CLASS)


def _worker_one(db_path: str, game_id: int) -> int:
    """Write the 'subtr' rows of one game on its own connection and commit. Returns 0 when stored, 2 when the
    database did not open, 1 when the rows were not stored."""
    from backpost import db
    t0 = time.perf_counter()
    try:
        con = db.connect(db_path, timeout=30.0)
    except Exception as exc:
        print(f"subtr stats: game {game_id}: database not opened: {type(exc).__name__}: {exc}", flush=True)
        return 2
    try:
        write_for_game(con, game_id)
        con.commit()
    except Exception as exc:
        con.rollback()
        print(f"subtr stats: game {game_id}: not stored: {type(exc).__name__}: {exc}", flush=True)
        return 1
    finally:
        con.close()
    print(f"TIMING subtr {game_id} stats={time.perf_counter() - t0:.2f}", flush=True)
    return 0


def _worker(conn) -> None:
    """Child process at idle priority: reads (db_path, game_id) pairs from `conn` until None or EOF, writes each
    game's 'subtr' rows on its own connection, and sends back (game_id, code)."""
    try:
        _idle_priority()
    except Exception as exc:
        warn("replay_stats", exc, "worker priority")
    try:
        while True:
            try:
                item = conn.recv()
            except (EOFError, OSError) as exc:
                warn("replay_stats", exc, "worker pipe closed")
                break
            if item is None:
                break
            db_path, game_id = item
            code = _worker_one(db_path, game_id)
            try:
                conn.send((game_id, code))
            except OSError as exc:
                warn("replay_stats", exc, "worker reply")
                break
    finally:
        try:
            conn.close()
        except OSError as exc:
            warn("replay_stats", exc, "worker pipe close")


_queue: list[tuple[str, int]] = []
_queue_lock = threading.Lock()
_runner: threading.Thread | None = None
_current = None  # the running child (_Child), for wait() and stop_child()
_last: dict | None = None  # the last child that ended (last_child()), kept after _current is cleared


class ChildFailed(RuntimeError):
    """The subtr child did not spawn or did not exit 0 (the game row is never touched by this)."""


def _db_file(con: sqlite3.Connection) -> str:
    return next((r[2] for r in con.execute("PRAGMA database_list") if r[1] == "main"), "") or ""


class _Child:
    """Parent-side handle to one spawned subtr worker process and its duplex pipe."""

    def __init__(self, proc, conn):
        self._proc = proc
        self._conn = conn

    @property
    def pid(self):
        return self._proc.pid

    @property
    def exitcode(self):
        return self._proc.exitcode

    def run(self, db_path: str, game_id: int) -> int:
        """Send one game to the child and return its status code (0, 1 or 2); raises EOFError/OSError if it died,
        or TimeoutError if the child does not reply within CHILD_TIMEOUT_S."""
        self._conn.send((db_path, game_id))
        if not self._conn.poll(CHILD_TIMEOUT_S):
            raise TimeoutError(f"game {game_id}: child pid {self.pid} timed out after {CHILD_TIMEOUT_S:g}s")
        _got_id, code = self._conn.recv()
        return int(code)

    def finish(self) -> None:
        """Tell the child no more games are queued and wait for it to exit."""
        try:
            self._conn.send(None)
        except OSError as exc:
            warn("replay_stats", exc, "subtr child shutdown", once="subtr-child-finish")
        finally:
            self.close()
        self._proc.join(10)
        if self._proc.exitcode is None:
            self._proc.kill()
            self._proc.join(2)

    def close(self) -> None:
        try:
            self._conn.close()
        except OSError as exc:
            warn("replay_stats", exc, "subtr child pipe close", once="subtr-child-pipe-close")

    def kill(self) -> None:
        self._proc.kill()

    def join(self, timeout: float | None = None) -> None:
        self._proc.join(timeout)


def _spawn() -> _Child:
    import multiprocessing
    ctx = multiprocessing.get_context("spawn")
    parent_conn, child_conn = ctx.Pipe(duplex=True)
    proc = ctx.Process(target=_worker, args=(child_conn,), name="backpost-subtr-stats", daemon=True)
    try:
        proc.start()
    except Exception:
        parent_conn.close()
        child_conn.close()
        raise
    child_conn.close()
    return _Child(proc, parent_conn)


def _child_failed(kind: str, text: str) -> None:
    """One warning line per failure kind per process (later ones are counted: logutil.warn once)."""
    warn("replay_stats", ChildFailed(text), "subtr child", once=f"subtr-child-{kind}")


def _finish_child(child, game_id: int, started: float, last_code: int, *, died: bool,
                  kill_now: bool = False) -> None:
    global _current, _last
    try:
        if died:
            child.close()
            if not kill_now:
                child.join(10)
            if child.exitcode is None:
                child.kill()
                child.join(2)
        else:
            child.finish()
    except Exception as exc:
        _child_failed("finish", f"game {game_id}: child pid {child.pid} finish failed: {type(exc).__name__}: {exc}")
    finally:
        if died:
            try:
                child.close()
            except Exception as exc:
                warn("replay_stats", exc, "subtr child pipe close", once="subtr-child-pipe-close")
        raw = child.exitcode
        code = raw if raw not in (0, None) else last_code
        _last = {"game_id": game_id, "pid": child.pid, "exitcode": code, "started": started,
                 "ended": time.perf_counter()}  # set before _current is cleared: a gone child always has a record
        _current = None
    if died:
        label = "died" if raw is None else str(raw)
        _child_failed(f"exit-{label}", f"game {game_id}: child pid {child.pid} exited {label}")


def _run_queue() -> None:
    global _runner, _current
    child = None
    started = 0.0
    last_game_id = 0
    last_code = 0
    while True:
        with _queue_lock:
            if not _queue:
                if child is None:
                    _runner = None
                    return
                item = None
            else:
                item = _queue.pop(0)
        if item is None:
            _finish_child(child, last_game_id, started, last_code, died=False)
            child = None
            continue
        db_path, game_id = item
        if child is None:
            try:
                child = _spawn()
            except Exception as exc:
                _child_failed("spawn", f"game {game_id}: did not spawn: {type(exc).__name__}: {exc}")
                continue
            started = time.perf_counter()
            last_code = 0
            _current = child
            print(f"subtr stats: game {game_id}: child started pid {child.pid}", flush=True)
        last_game_id = game_id
        last_code = 0
        try:
            code = child.run(db_path, game_id)
        except Exception as exc:
            if not isinstance(exc, (EOFError, OSError)):
                _child_failed("queue", f"game {game_id}: {type(exc).__name__}: {exc}")
            _finish_child(child, game_id, started, last_code, died=True,
                          kill_now=isinstance(exc, TimeoutError))
            child = None
            continue
        last_code = code
        if code != 0:
            _child_failed(f"exit-{code}", f"game {game_id}: child pid {child.pid} exited {code}")


def wait(timeout: float) -> bool:
    """True when the queue is empty and no child runs within `timeout` seconds (the probe's bound)."""
    deadline = time.monotonic() + timeout
    while True:  # looks at least once: wait(0.0) answers "idle now?"
        with _queue_lock:
            if _runner is None and not _queue:
                return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def last_child() -> dict | None:
    """The last child that ended (killed or not): game_id, pid, exitcode and its started/ended time.perf_counter()
    values; None when no child ran in this process. A copy, so the caller may keep it."""
    return None if _last is None else dict(_last)


def stop_child() -> int | None:
    """Drop the queue and kill the running child; its pid, or None when none ran."""
    proc = _current
    with _queue_lock:
        _queue.clear()
    if proc is None:
        return None
    proc.kill()
    proc.join(10)
    return proc.pid


def start(con: sqlite3.Connection, game_id: int) -> bool:
    """Queue the game for the idle-priority child (one child at a time, in order). False when nothing was queued:
    DISABLE_ENV set, playback (BACKPOST_PLAYBACK: goldens, replica), an in-memory database, or an error (one line).
    Never raises."""
    global _runner
    from backpost import playback
    if os.environ.get(DISABLE_ENV) or playback.active():  # playback: a tmp sandbox a later child could outlive
        return False
    try:
        db_path = _db_file(con)
        if not db_path:
            return False
        with _queue_lock:
            _queue.append((db_path, int(game_id)))
            if _runner is None:
                _runner = threading.Thread(target=_run_queue, name="backpost-subtr-queue", daemon=True)
                _runner.start()
        return True
    except Exception as exc:
        print(f"subtr stats: game {game_id}: not queued: {type(exc).__name__}: {exc}", flush=True)
        return False


# ---------- the backfill (tools/subtr_backfill.py) ----------

def backfill(con: sqlite3.Connection, *, limit: int | None = None, dry_run: bool = False,
             rl_up: Callable[[], bool], loader: Callable[[str], dict] = summed, out=print) -> dict:
    """Write the 'subtr' rows of every stored game whose account lacks current rows, oldest
    game first, one commit per game (resumable: a stopped run starts again where it was). `limit` caps the games
    parsed; `dry_run` lists them and parses nothing. Rocket League up (or unknown) before a game stops the run.
    Returns {todo, done, rows, current, missing, failed, stopped, seconds}."""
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
    result = {"todo": len(todo), "done": 0, "rows": 0, "current": current, "missing": missing, "failed": 0,
              "stopped": False, "seconds": 0.0}
    out(f"subtr backfill: {len(games)} games, {current} current, {missing} without a replay file, "
        f"{len(todo)} to parse{' (dry run)' if dry_run else ''}")
    t0 = time.perf_counter()
    for i, (game_id, path) in enumerate(todo, 1):
        if dry_run:
            out(f"[{i}/{len(todo)}] game {game_id}: {Path(path).name}")
            continue
        if rl_up():
            out("subtr backfill: Rocket League is running: stopped")
            result["stopped"] = True
            break
        mark = time.perf_counter()
        try:
            rows = write_for_game(con, game_id, loader=loader)
            con.commit()
        except Exception as exc:
            con.rollback()
            result["failed"] += 1
            out(f"[{i}/{len(todo)}] game {game_id}: failed: {type(exc).__name__}: {exc}")
            continue
        result["done"] += 1
        result["rows"] += rows
        out(f"[{i}/{len(todo)}] game {game_id}: {rows} rows, {time.perf_counter() - mark:.1f} s")
    result["seconds"] = time.perf_counter() - t0
    if not dry_run:
        per = result["seconds"] / result["done"] if result["done"] else 0.0
        out(f"subtr backfill: {result['done']} games, {result['rows']} rows, {result['failed']} failed, "
            f"{result['seconds']:.0f} s ({per:.1f} s per game){', stopped' if result['stopped'] else ''}")
    return result
