"""One replay through the whole sequence: store -> leaks.recompute -> debrief.
Used by the watcher and the tests."""
from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from backpost import backfill, db, leaks, replay_stats, stats_store
from backpost import benchmarks as bm
from backpost.metrics import compute_extras as _default_compute_extras
from backpost.logutil import warn

compute_extras = _default_compute_extras


@dataclass
class GameResult:
    game_id: int | None
    qualifying: bool
    reason: str
    report_path: Path | None = None  # Always None, no report file is written
    debrief_path: Path | None = None


def _stage(enqueue, name: str, game_id: int | None) -> None:
    """Progress notifications must never interrupt replay processing."""
    if enqueue is not None:
        try:
            enqueue(("stage", name, game_id))
        except Exception as exc:
            print(f"stage failed: {type(exc).__name__}", flush=True)


def _debrief(cfg, con, game_id: int, frames=None, *, reports_dir="reports", derived=None) -> Path | None:
    """Publish a debrief without interrupting replay completion."""
    try:
        from backpost import debrief, win_format
        win_format.refresh()  # Each overlay sheet reads the Windows time form again
        if derived is not None:
            payload = debrief.build(con, game_id, frames=frames, cfg=cfg, derived=derived)
        else:
            payload = debrief.build(con, game_id, frames=frames, cfg=cfg)
        path = debrief.write(payload, reports_dir)
        db.set_list_facts(con, game_id, payload)  # The Match list's overtime and length, never raises
        return path
    except Exception as exc:
        print(f"debrief failed: {type(exc).__name__}", flush=True)
        return None


def _store_length_s(con: sqlite3.Connection, game_row) -> None:
    """Fill games.length_s from the stored match_detail when outputs=False (the historical / re-queued path), so
    Matches shows the game's Length without touching games.overtime. Never raises."""
    try:
        from backpost import debrief, match_store
        _, detail = match_store.lookup(con, game_row)
        if not isinstance(detail, dict):
            return
        _, length = db.list_facts({"meta": {"length": debrief.played_length(detail.get("length_s"))}})
        if length is None:
            return
        opened = con.in_transaction
        con.execute("UPDATE games SET length_s = ? WHERE id = ?", (length, int(game_row["id"])))
        if not opened:
            con.commit()
    except Exception as exc:
        warn("pipeline", exc, "match list length")


def _link_match(con: sqlite3.Connection, frames: dict | None, game_id: int, playlist) -> None:
    """Join the match's outcome ledger row by the replay header MatchGUID: sets its
    game_id and playlist. No MatchGUID or no ledger row changes nothing; a failure is reported on one line."""
    try:
        guid = dict((frames or {}).get("meta", {}).get("all_headers") or {}).get("MatchGUID")
        if guid:
            db.link_match(con, str(guid), game_id, playlist)
    except Exception as exc:
        print(f"ledger join failed: {type(exc).__name__}: {exc}", flush=True)


def _store_stats(con: sqlite3.Connection, game_id: int, game: dict) -> None:
    """stats_store.write_game_metrics in the game's transaction (its own savepoint): a failure there leaves no stat
    row and never the game row, and is reported on one line."""
    try:
        stats_store.write_game_metrics(con, game_id, game)
    except Exception as exc:
        print(f"stats not stored: {type(exc).__name__}: {exc}", flush=True)


def _store_detectors(con: sqlite3.Connection, game_id: int, frames: dict | None, *,
                     detected_touches=None) -> None:
    """The kickoff and turnover stats of every player (stat_values source 'backpost') from the frames in hand, in
    the game's transaction (write_stats' savepoint); a failure leaves no 'backpost' row and is reported on one line."""
    if frames is None:
        return
    try:
        from backpost import detectors
        if detected_touches is not None:
            detectors.store(con, game_id, frames, detected_touches=detected_touches)
        else:
            detectors.store(con, game_id, frames)
    except Exception as exc:
        print(f"detector stats not stored: {type(exc).__name__}: {exc}", flush=True)


def process_game(cfg, con: sqlite3.Connection, path, *, outputs: bool = True, defer_parse_error: bool = False,
                 overlay_enqueue=None, media: bool = True, on_early=None,
                 media_async: bool = False) -> GameResult:
    """One replay: insert as 'parsed', then (outputs=True) publish the debrief, then mark 'game'.
    A replay already 'parsed' is resumed: no parse, no insert. outputs=False (the backlog)
    stores the game only. With `media_async` (the watcher's live files) the debrief comes right after the insert and
    leaks.recompute, and the media queue then marks the replay 'game' (a game still queued at watch stop stays
    'parsed' and is resumed at the next start); without it the mark runs inline."""
    path = Path(path)
    t0 = time.perf_counter()
    timing: dict[str, float] = {}
    existing = con.execute("SELECT id FROM games WHERE path = ?", (str(path),)).fetchone()
    resume = existing is not None and db.replay_status(con, path) == "parsed"
    if existing and not resume:
        return GameResult(existing[0], False, "already known")

    benches = bm.own_band(bm.load(cfg), cfg, con)  # Judged vs own band
    frames = None
    if resume:
        game_id = existing[0]
    else:
        game, reason, frames = backfill.process_known(path, cfg, con)
        if game is None:
            if reason.startswith("duplicate:"):
                game_id = int(reason.split(":", 1)[1])
                db.mark_alias(con, path, game_id)
                con.commit()
                print(f"DUP {path.name} = game {game_id}", flush=True)
                return GameResult(game_id, False, f"duplicate of game {game_id}")
            if defer_parse_error and reason.startswith("parse_error"):
                return GameResult(None, False, "deferred:" + reason)  # watcher retries once, nothing recorded
            db.mark_replay(con, path, "skipped", reason, None)
            con.commit()
            print(f"SKIP {path.name}  {reason}", flush=True)
            return GameResult(None, False, reason)
        try:
            game_id = db.insert_game(con, game)
        except sqlite3.IntegrityError:
            con.rollback()
            duplicate = db.game_for_key(con, game.get("game_key"))
            if duplicate is None:
                raise
            db.mark_alias(con, path, duplicate)
            con.commit()
            print(f"DUP {path.name} = game {duplicate}", flush=True)
            return GameResult(duplicate, False, f"duplicate of game {duplicate}")
        detected_touches = None
        if isinstance(frames, dict) and "frame_data" in frames and compute_extras is _default_compute_extras:
            from backpost import touches as touches_mod
            detected_touches = touches_mod.detect(frames)
            extras = compute_extras(frames, game["player_id"], detected_touches=detected_touches)
        else:
            extras = compute_extras(frames, game["player_id"])
        db.upsert_game_extras(con, game_id, extras)
        _store_stats(con, game_id, game)  # The owner's metrics also as stat_values rows (same transaction)
        _store_detectors(con, game_id, frames, detected_touches=detected_touches)  # Kickoff and turnover stats
        _link_match(con, frames, game_id, game.get("playlist_id"))
        db.mark_replay(con, path, "parsed", None, game_id)
        con.commit()
        replay_stats.start(con, game_id)  # Every subtr stat, in an idle-priority child (the call holds the GIL)
        _stage(overlay_enqueue, "stored", game_id)
        leaks.recompute_if_changed(con, benches)

    cur = con.cursor()
    cur.row_factory = sqlite3.Row
    game_row = cur.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
    timing["parse"] = time.perf_counter() - t0
    db_path = _db_path(con) if media_async else ""
    media_async = bool(db_path)  # an in-memory database has no second connection: media stays inline
    result = GameResult(game_id, True, "")
    if not resume:
        print(backfill.game_line(dict(game_row), benches), flush=True)
    # The frame stores run before the first debrief, so its stat highlights (read from the 'site_aligned' rows)
    # are on the first pill; about 0.2-0.35 s on a 5-minute replay
    derived = None
    if frames is not None:  # The Match page's frame-derived detail, once, from the frames in hand
        mark = time.perf_counter()
        from backpost import match_store
        if isinstance(frames, dict) and "frame_data" in frames:
            try:
                from backpost import report_data
                derived = report_data.derived(frames, game_row["player_id"])
            except Exception as exc:
                warn("pipeline", exc, "frame derived bundle")
                derived = None
        if derived is not None:
            match_store.store(con, game_id, frames, game_row["player_id"], path, bundle=derived)
        else:
            match_store.store(con, game_id, frames, game_row["player_id"], path)
        from backpost import site_stats  # The site-rule stats beside the subtr rows, from the same frames
        site_stats.store(con, game_id, frames)
        timing["stores"] = time.perf_counter() - mark
    if outputs:
        mark = time.perf_counter()
        if derived is not None:
            result.debrief_path = _debrief(cfg, con, game_id, frames, derived=derived)
        else:
            result.debrief_path = _debrief(cfg, con, game_id, frames)
        timing["report"] = time.perf_counter() - mark
        try:
            timing["early_report"] = time.time() - path.stat().st_mtime
        except OSError:  # silent: a stored replay can still be resumed after its source was removed
            pass  # a stored replay can still be resumed after its source was removed
        _stage(overlay_enqueue, "report", game_id)
        if on_early is not None:
            on_early(result)
    elif frames is not None:
        _store_length_s(con, game_row)
    if media_async:
        try:
            _print_timing(game_id, timing)
        except Exception as err:
            warn("pipeline", err, "timing print")
        _queue_media((db_path, game_id, path))
        return result
    try:
        _print_timing(game_id, timing)
    except Exception as err:
        warn("pipeline", err, "timing print")
        pass  # a closed log pipe must never keep the replay 'parsed'
    db.mark_replay(con, path, "game", None, game_id)
    con.commit()
    return result


def _db_path(con) -> str:
    """The file of the connection's main database ('' for an in-memory one)."""
    try:
        return next((r[2] for r in con.execute("PRAGMA database_list") if r[1] == "main"), "") or ""
    except Exception as exc:
        warn("pipeline", exc, "db path")
        return ""


# ---------- The media queue (the replay's 'game' mark) off the poll thread ----------

_media_cv = threading.Condition()
_media_jobs: list[tuple] = []
_media_busy = 0  # jobs queued or running
media_games: dict[int, int] = {}  # Game id -> media jobs queued or running for it (under _media_cv)
_media_thread: threading.Thread | None = None


def _queue_media(job: tuple) -> None:
    """FIFO; one daemon worker runs while jobs are queued (started on demand, ends when the queue is empty)."""
    global _media_busy, _media_thread
    with _media_cv:
        _media_jobs.append(job)
        _media_busy += 1
        media_games[job[1]] = media_games.get(job[1], 0) + 1
        if _media_thread is None:
            _media_thread = threading.Thread(target=_media_worker, name="backpost-media", daemon=True)
            _media_thread.start()


def _media_worker() -> None:
    global _media_busy, _media_thread
    while True:
        with _media_cv:
            if not _media_jobs:
                _media_thread = None
                _media_cv.notify_all()
                return
            job = _media_jobs.pop(0)
        try:
            _run_media(*job)
        except Exception as exc:
            print(f"media failed: {type(exc).__name__}: {exc}", flush=True)
        finally:
            with _media_cv:
                _media_busy -= 1
                left = media_games.get(job[1], 1) - 1
                if left > 0:
                    media_games[job[1]] = left
                else:
                    media_games.pop(job[1], None)
                _media_cv.notify_all()


def media_busy_games() -> set[int]:
    """The game ids with a media job queued or running in this process."""
    with _media_cv:
        return set(media_games)


def drain_media(timeout: float = 10.0) -> bool:
    """Wait until the media queue is empty and idle (True) or `timeout` seconds passed (False)."""
    deadline = time.monotonic() + timeout
    with _media_cv:
        while _media_busy:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _media_cv.wait(remaining)
    return True


def _run_media(db_path: str, game_id: int, path) -> None:
    """One game on the media worker, on its own connection: mark the replay 'game'. Failures log one line and
    never block."""
    con = db.connect(db_path, timeout=30.0)
    try:
        db.mark_replay(con, path, "game", None, game_id)
        con.commit()
    finally:
        con.close()


def _print_timing(game_id, timing: dict) -> None:
    """One line per game, stage durations in seconds, stages that did not run omitted."""
    print("TIMING " + str(game_id) + " " + " ".join(f"{k}={max(v, 0.0):.2f}" for k, v in timing.items()), flush=True)
