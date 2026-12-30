"""One replay through the whole sequence: store -> leaks.recompute -> debrief.
Used by the watcher and the tests."""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from backpost import backfill, db, focus, leaks, replay_stats, stats_store, timeutil
from backpost import benchmarks as bm
from backpost.logutil import warn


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


def _rollback(con: sqlite3.Connection, where: str) -> None:
    """Roll back an open transaction on `con` without masking the caller's exception."""
    if not con.in_transaction:
        return
    try:
        con.rollback()
    except sqlite3.Error as err:
        warn("pipeline", err, where)


def _debrief(cfg, con, game_id: int, frames=None, *, reports_dir="reports", derived=None) -> Path | None:
    """Publish a debrief without interrupting replay completion."""
    opened = con.in_transaction
    try:
        from backpost import debrief, win_format
        win_format.refresh()  # Each overlay sheet reads the Windows time form again
        if derived is not None:
            payload = debrief.build(con, game_id, frames=frames, cfg=cfg, derived=derived)
        else:
            payload = debrief.build(con, game_id, frames=frames, cfg=cfg)
        path = debrief.write(payload, reports_dir)
        db.set_list_facts(con, game_id, payload)  # The Match list's overtime and length, never raises
        if not opened and con.in_transaction:
            _rollback(con, "debrief list facts rollback")
        return path
    except Exception as exc:
        if not opened:
            _rollback(con, "debrief rollback")
        print(f"debrief failed: {type(exc).__name__}", flush=True)
        return None


def _store_length_s(con: sqlite3.Connection, game_row) -> None:
    """Fill games.length_s from the stored match_detail when outputs=False (the historical / re-queued path), so
    Matches shows the game's Length without touching games.overtime. Never raises."""
    opened = con.in_transaction
    try:
        from backpost import debrief, match_store
        _, detail = match_store.lookup(con, game_row)
        if not isinstance(detail, dict):
            return
        _, length = db.list_facts({"meta": {"length": debrief.played_length(detail.get("length_s"))}})
        if length is None:
            return
        con.execute("UPDATE games SET length_s = ? WHERE id = ?", (length, int(game_row["id"])))
        if not opened:
            con.commit()
    except Exception as exc:
        if not opened:
            _rollback(con, "match list length rollback")
        warn("pipeline", exc, "match list length")


def _link_match(con: sqlite3.Connection, frames: dict | None, game_id: int, playlist, *, player_id: str,
                won=None) -> None:
    """Join the match's outcome ledger row by the replay header MatchGUID in its own savepoint: sets its
    game_id, playlist and win/loss result so a failure never leaves a partial update or aborts the game row. No
    MatchGUID or no ledger row changes nothing; a failure is reported on one line."""
    try:
        guid = dict((frames or {}).get("meta", {}).get("all_headers") or {}).get("MatchGUID")
        if not guid:
            return
        con.execute("SAVEPOINT link_match_write")
        try:
            db.link_match(con, str(guid), game_id, playlist, won=won,
                          finished=lambda: backfill.finished_with_owner(frames, player_id))
        except BaseException:
            con.execute("ROLLBACK TO SAVEPOINT link_match_write")
            con.execute("RELEASE SAVEPOINT link_match_write")
            raise
        con.execute("RELEASE SAVEPOINT link_match_write")
    except Exception as exc:
        print(f"ledger join failed: {type(exc).__name__}: {exc}", flush=True)


def _reopen_empty_run(con: sqlite3.Connection, played_at) -> None:
    """A run (rl_sessions) judged 'empty' before this game's replay came goes back to 'analysing', in the game's
    transaction: watcher.advance_sessions judges it again, as any closed run. It counts as opened (app_opened_at), so
    a late replay never brings the app to the front. A failure is one line and never costs the game."""
    try:
        run = focus.run_holding(focus.run_windows(con), focus.try_local(played_at))
        if run is not None and run["state"] == "empty":
            con.execute("UPDATE rl_sessions SET state = 'analysing', app_opened_at = COALESCE(app_opened_at, ?) "
                        "WHERE id = ? AND state = 'empty'", (timeutil.now_iso(), run["id"]))
    except Exception as exc:
        print(f"session: late game not added: {type(exc).__name__}: {exc}", flush=True)


def _store_stats(con: sqlite3.Connection, game_id: int, game: dict) -> None:
    """stats_store.write_game_metrics in the game's transaction (its own savepoint): a failure there leaves no stat
    row and never the game row, and is reported on one line."""
    try:
        stats_store.write_game_metrics(con, game_id, game)
    except Exception as exc:
        print(f"stats not stored: {type(exc).__name__}: {exc}", flush=True)


def process_game(cfg, con: sqlite3.Connection, path, *, outputs: bool = True, defer_parse_error: bool = False,
                 overlay_enqueue=None, on_early=None) -> GameResult:
    """One replay: insert as 'parsed', then (outputs=True) publish the debrief, then mark 'game'.
    A replay already 'parsed' is resumed: no parse, no insert. outputs=False (the backlog)
    stores the game only."""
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
        _store_stats(con, game_id, game)  # The owner's metrics also as stat_values rows (same transaction)
        _link_match(con, frames, game_id, game.get("playlist_id"), won=game.get("_won_decided"),
                    player_id=game["player_id"])
        _reopen_empty_run(con, game.get("played_at"))
        db.mark_replay(con, path, "parsed", None, game_id)
        con.commit()
        replay_stats.start(con, game_id)  # The subtr stats, in an idle-priority child (the call holds the GIL)
        _stage(overlay_enqueue, "stored", game_id)
        leaks.recompute_if_changed(con, benches)

    cur = con.cursor()
    cur.row_factory = sqlite3.Row
    game_row = cur.execute("SELECT * FROM games WHERE id = ?", (game_id,)).fetchone()
    if resume:
        frames = _resume_missing_stats(con, game_id, path)
    timing["parse"] = time.perf_counter() - t0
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
    try:
        _print_timing(game_id, timing)
    except Exception as err:
        warn("pipeline", err, "timing print")
    db.mark_replay(con, path, "game", None, game_id)
    con.commit()
    return result


def _has_stats(con: sqlite3.Connection, match_key: str, source: str) -> bool:
    return con.execute("SELECT 1 FROM stat_values WHERE match_key = ? AND source = ? LIMIT 1",
                       (match_key, source)).fetchone() is not None


def _missing_stats(con: sqlite3.Connection, game_id: int) -> tuple[bool, bool, bool]:
    """(missing_detail, missing_site_aligned, missing_subtr) for a stored game."""
    from backpost import match_store, site_stats
    has_detail = match_store.has_current(con, int(game_id))
    mk = stats_store.match_key_for_game(con, int(game_id))
    has_site = bool(mk) and _has_stats(con, mk, site_stats.SOURCE)
    has_subtr = bool(mk) and _has_stats(con, mk, replay_stats.SOURCE)
    return (not has_detail), (not has_site), (not has_subtr)


def _resume_missing_stats(con: sqlite3.Connection, game_id: int, path: Path) -> dict | None:
    """When resuming a 'parsed' replay, build any detailed stats that did not finish before the stop."""
    missing_detail, missing_site, missing_subtr = _missing_stats(con, game_id)
    if missing_subtr and path.is_file():
        replay_stats.start(con, game_id)
    if (missing_detail or missing_site) and path.is_file():
        try:
            return backfill.load_frames(path)
        except Exception as exc:
            warn("pipeline", exc, "resume frames")
    return None


def scan_missing_details(con: sqlite3.Connection, limit: int = 20, *, rl_up=None) -> int:
    """Queue detailed-stat builds for stored games missing current match_detail or subtr stats.
    Returns 0 while Rocket League runs (the watcher runs the scan once Rocket League closes), checks file
    existence before applying `limit`, reuses match_store.has_current (so failed rebuilds are not retried),
    skips replays still 'parsed', and queues each game at most once."""
    from backpost import match_store, opener
    is_rl_up = rl_up if rl_up is not None else opener.rl_up_or_unknown
    try:
        if is_rl_up():
            return 0
    except Exception as exc:
        warn("pipeline", exc, "scan missing details rl check")
        return 0
    queued = 0
    seen_detail: set[int] = set()
    seen_subtr: set[int] = set()
    try:
        parsed_ids = {
            int(r[0]) for r in con.execute(
                "SELECT game_id FROM replays WHERE status = 'parsed' AND game_id IS NOT NULL"
            ).fetchall()
        }
        detail_count = 0
        for gid, raw_path in con.execute(
            "SELECT g.id, g.path FROM games g "
            "LEFT JOIN match_detail d ON d.game_id = g.id AND d.detail_version = ? "
            "WHERE d.game_id IS NULL ORDER BY g.played_at DESC, g.id DESC",
            (match_store.DETAIL_VERSION,),
        ).fetchall():
            if detail_count >= limit:
                break
            gid = int(gid)
            if gid in parsed_ids or gid in seen_detail or not raw_path or not Path(raw_path).is_file():
                continue
            if match_store.has_current(con, gid):
                continue
            seen_detail.add(gid)
            match_store.request(con, gid)
            detail_count += 1
            queued += 1
        subtr_count = 0
        for gid, raw_path in con.execute("SELECT id, path FROM games ORDER BY played_at DESC, id DESC").fetchall():
            if subtr_count >= limit:
                break
            gid = int(gid)
            key = stats_store.match_key_for_game(con, gid)
            if not key or _has_stats(con, key, replay_stats.SOURCE):  # No key: no stat row can be stored for it
                continue
            if gid in parsed_ids or gid in seen_subtr or not raw_path or not Path(raw_path).is_file():
                continue
            seen_subtr.add(gid)
            replay_stats.start(con, gid)
            subtr_count += 1
            queued += 1
    except Exception as exc:
        warn("pipeline", exc, "scan missing details")
    return queued


def _print_timing(game_id, timing: dict) -> None:
    """One line per game, stage durations in seconds, stages that did not run omitted."""
    print("TIMING " + str(game_id) + " " + " ".join(f"{k}={max(v, 0.0):.2f}" for k, v in timing.items()), flush=True)
