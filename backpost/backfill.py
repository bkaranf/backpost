"""--backfill: parse the newest replays into backpost.db."""
from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
from pathlib import Path

from backpost import benchmarks as bm
from backpost import db, leaks, report_fmt, stats_store
from backpost.metrics import METRICS, METRICS_VERSION, active_seconds, compute_for, play_seconds
from backpost.constants import MIN_TOTAL_SECONDS
from backpost.paths import demos_dir
from backpost.replay import ParseError, load_frames, load_info, qualify
from backpost.timeutil import HEADER_FORMAT, try_local
from backpost.logutil import warn

TOP_DELTAS = 3
METRICS_VERSION_KEY = "metrics_version"
METRICS_PROGRESS_KEY = "metrics_recompute_progress"  # [version, last game id committed]


def newest_replays(folder: Path, limit: int) -> list[Path]:
    files = [p for p in folder.glob("*.replay") if p.is_file()]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files[:limit]


def _fmt(x: float, scale: float, signed: bool = False) -> str:
    """Decimals by magnitude of the benchmark: >=100 -> 0, >=10 -> 1, else 2."""
    s = abs(scale)
    spec = ".0f" if s >= 100 else ".1f" if s >= 10 else ".2f"
    return format(x, ("+" if signed else "") + spec)


def game_line(game: dict, benches: dict) -> str:
    """OK  <date>  <n>v<n>  W|L own-opp  then the 3 metrics with the largest |value - benchmark| / benchmark."""
    deltas = []
    for metric, per_pl in benches.items():
        b = per_pl.get(game["playlist_id"])
        if b is None or game.get(metric) is None or b.value == 0:
            continue
        deltas.append((abs(game[metric] - b.value) / abs(b.value), metric, game[metric], b.value))
    deltas.sort(reverse=True)
    parts = [f"{m} {_fmt(v, ref)} ({_fmt(v - ref, ref, signed=True)})" for _, m, v, ref in deltas[:TOP_DELTAS]]
    size = game["team_size"]
    result = f"{'W' if game['won'] else 'L'} {report_fmt.score_text(game['own_score'], game['opp_score'])}"
    local = try_local(game["played_at"])  # stored UTC, shown local
    when = local.strftime(HEADER_FORMAT) if local else str(game["played_at"])
    return "  ".join(["OK", when, f"{size}v{size}", result, *parts])


def _match_player(info, cfg) -> tuple[str | None, str]:
    """(id, "") for the first configured id that qualifies; else (None, reason).

    Ids are tried in order with qualify; an id on the roster that fails qualify for another reason
    (playlist, ...) gives that reason. When no id is on the roster the reason names every id tried.
    """
    roster = {p.remote_id for p in info.players}
    for pid in cfg.player_ids:
        ok, reason = qualify(info, pid, cfg.playlists)
        if ok:
            return pid, ""
        if pid in roster:
            return None, reason
    return None, "none of player_ids on roster: " + ", ".join(cfg.player_ids)


def game_key(path, player_id: str, guid=None) -> tuple[str, str | None]:
    from backpost.live import normalize_guid
    guid = normalize_guid(guid) if guid else None
    if guid:
        return f"guid:{guid}|{player_id}", guid
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}|{player_id}", None


def _stored_game_key(con, path, player_id: str, guid=None) -> tuple[str, str | None]:
    """Reuse a file identity only while its size/mtime match; caller commits the meta cache."""
    path = Path(path)
    st = path.stat()
    signature = [st.st_size, st.st_mtime_ns]
    cache_id = "replay_key:" + json.dumps([str(path), player_id])
    row = con.execute("SELECT value FROM meta WHERE key = ?", (cache_id,)).fetchone()
    if row is not None:
        cached = json.loads(row[0])
        if cached[:2] == signature:
            return cached[2], cached[3]
    key, guid = game_key(path, player_id, guid)
    after = path.stat()
    if signature == [after.st_size, after.st_mtime_ns]:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (cache_id, json.dumps([*signature, key, guid])))
    return key, guid


def _process(path: Path, cfg, is_known=None, con=None) -> tuple[dict | None, str, dict | None]:
    """(game dict, "", frames) for a qualifying replay, else (None, reason, None). The frames are the
    ones the metrics came from, so callers never parse the replay twice."""
    try:
        info = load_info(path)
    except ParseError as exc:
        return None, "parse_error: " + str(exc), None  # the watcher's one retry keys on this prefix
    me, reason = _match_player(info, cfg)
    if me is None:
        return None, reason, None
    try:
        guid = getattr(info, "match_guid", None)
        key, guid = (game_key(path, me, guid) if con is None
                     else _stored_game_key(con, path, me, guid))
    except OSError as exc:
        return None, "parse_error: " + str(exc), None
    if con is not None:
        con.commit()  # the key cache row is written now, so the replay parse below holds no write lock
    known = is_known(key) if is_known is not None else None
    if known is not None:
        return None, f"duplicate:{known}", None
    try:
        frames = load_frames(path)
        metrics = compute_for(frames, me)
        active = active_seconds(frames)
    except ParseError as exc:
        return None, "parse_error: " + str(exc), None  # the watcher's one retry keys on this prefix
    except KeyError as exc:
        return None, f"metrics failed: {exc}", None
    duration = info.total_seconds
    if duration is None:  # No header TotalSecondsPlayed; the frame play seconds are the length
        try:
            duration = play_seconds(frames)
        except (KeyError, TypeError, IndexError) as exc:
            return None, f"metrics failed: {exc}", None
        if duration < MIN_TOTAL_SECONDS:
            return None, f"too short: {duration:.0f}s < {MIN_TOTAL_SECONDS:.0f}s (play seconds, no header)", None
    owner = next(p for p in info.players if p.remote_id == me)
    own, opp = ((info.team0_score, info.team1_score) if owner.team == 0
                else (info.team1_score, info.team0_score))
    game = {
        "path": str(path), "player_id": me, "played_at": info.date, "playlist_id": info.playlist_id,
        "team_size": info.team_size, "duration_s": duration, "won": int(own > opp),
        "own_score": own, "opp_score": opp, "active_seconds": active,
        "match_guid": guid, "game_key": key,
    }
    game.update({m: None if v is None else float(v) for m, v in metrics.items()})  # None stays NULL
    return game, "", frames


def process_known(path, cfg, con):
    """Keep the two-argument parser adapter seam compatible while passing identity to newer adapters."""
    params = inspect.signature(_process).parameters
    if "is_known" in params or any(p.kind == p.VAR_KEYWORD for p in params.values()):
        kwargs = {"con": con} if "con" in params else {}
        return _process(path, cfg, is_known=lambda key: db.game_for_key(con, key), **kwargs)
    return _process(path, cfg)


def backfill_game_keys(con) -> tuple[int, int, int]:
    """Key legacy games in id order; collisions stay separate and unreadable files are retried."""
    keyed = unkeyed = collisions = 0
    rows = con.execute("SELECT id, path, player_id, match_guid FROM games WHERE game_key IS NULL ORDER BY id").fetchall()
    try:
        for game_id, path, player_id, guid in rows:
            con.commit()  # No write transaction stays open across a header read or a sha256
            try:
                if not guid:
                    guid = getattr(load_info(Path(path)), "match_guid", None)
                key, guid = _stored_game_key(con, path, player_id, guid)
            except (OSError, ParseError, TypeError, ValueError) as exc:
                warn("backfill", exc, "game key", once="backfill-game-key")
                unkeyed += 1
                continue
            if guid:
                con.execute("UPDATE games SET match_guid = ? WHERE id = ?", (guid, game_id))
            other = db.game_for_key(con, key)
            if other is not None:
                first, later = sorted((other, game_id))
                print(f"duplicate games {first} and {later} (same match); not merged", flush=True)
                collisions += 1
                unkeyed += 1
                if other < game_id:
                    continue
                # An earlier unreadable row can become readable on a later start.
                con.execute("UPDATE games SET game_key = NULL WHERE id = ?", (other,))
            con.execute("UPDATE games SET game_key = ? WHERE id = ?", (key, game_id))
            keyed += 1
        con.commit()
    except BaseException:
        con.rollback()
        raise
    return keyed, unkeyed, collisions


def _metric_equal(stored, recomputed) -> bool:
    if stored is None or recomputed is None:
        return stored is None and recomputed is None
    return float(stored) == float(recomputed)


def _replay_stats_match(con: sqlite3.Connection, game_id: int, player_id: str, values: dict) -> bool:
    """True when stat_values (source='replay') for this game already holds the exact metric values."""
    key = stats_store.match_key_for_game(con, game_id)
    if not key or not isinstance(player_id, str) or not player_id:
        return True
    expected = {(player_id, 1, m, float(values[m])) for m in METRICS if values.get(m) is not None}
    existing = stats_store.match_stats(con, key, source=stats_store.REPLAY_SOURCE)
    current = {(r["player"], r["is_owner"], r["stat_key"], r["value"]) for r in existing}
    return len(existing) == len(expected) and current == expected


def recompute_metrics(con, benches) -> int | None:
    """Metrics-version recompute.

    When meta `metrics_version` differs from METRICS_VERSION: every stored game whose replay file still
    exists gets its 15 metric columns recomputed in place (same id) and its `stat_values` (`source='replay'`)
    rows kept in step through `stats_store.write_game_metrics`; games whose recomputed metrics already match
    both `games` and `stat_values` are left untouched; games whose file is missing, no longer parses or fails
    the metrics (any error: a once-keyed warning line with the file name) or the stat write (a warning line with
    the file name) are left as they are and are not tried again until the next version; a database fault in the
    games update or the commit is raised; the new version and the effective benchmarks are stored.
    Prints one line and returns the number of games recomputed; None when the version already matches.
    """
    row = con.execute("SELECT value FROM meta WHERE key = ?", (METRICS_VERSION_KEY,)).fetchone()
    if row is not None and row[0] == str(METRICS_VERSION):
        return None
    # Each game commits with the progress marker, so an interrupted recompute resumes after
    # the last finished game; the version key and leaks.recompute come after the loop
    version = str(METRICS_VERSION)
    progress = con.execute("SELECT value FROM meta WHERE key = ?", (METRICS_PROGRESS_KEY,)).fetchone()
    done_through = 0
    if progress is not None:
        try:
            done_version, done_id = json.loads(progress[0])
            if str(done_version) == version:
                done_through = int(done_id)
        except (TypeError, ValueError):  # silent: parse fallback: no progress stored, start over
            done_through = 0
    con.commit()
    count = 0
    metric_cols = ", ".join(METRICS)
    rows = con.execute(
        f"SELECT id, path, player_id, played_at, {metric_cols} FROM games WHERE id > ? ORDER BY id",
        (done_through,),
    ).fetchall()
    for game_id, path, player_id, played_at, *stored_vals in rows:
        if not path or not Path(path).is_file():
            continue
        try:
            metrics = compute_for(load_frames(Path(path)), player_id)
            values = {m: None if v is None else float(v) for m, v in metrics.items()}
        except Exception as exc:  # an unreadable or odd replay keeps its stored metrics; the next game goes on
            warn("backfill", exc, f"metrics recompute {Path(path).name}", once="backfill-metrics")
            continue
        stored = dict(zip(METRICS, stored_vals))
        games_changed = any(not _metric_equal(stored[m], values.get(m)) for m in METRICS)
        try:
            stats_changed = not _replay_stats_match(con, game_id, player_id, values)
            if not games_changed and not stats_changed:
                con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                            (METRICS_PROGRESS_KEY, json.dumps([version, game_id])))
                con.commit()
                continue
            if games_changed:
                db.update_game_metrics(con, game_id, values)
            con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        (METRICS_PROGRESS_KEY, json.dumps([version, game_id])))
            if stats_changed:
                game_row = {"player_id": player_id, "played_at": played_at, **values}
                try:
                    stats_store.write_game_metrics(con, game_id, game_row)
                except Exception as exc:  # the game keeps its stored metrics and rows; the next game goes on
                    con.rollback()
                    warn("backfill", exc, f"stat values {Path(path).name}")
                    continue
            con.commit()
        except BaseException:
            con.rollback()
            raise
        count += 1
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (METRICS_VERSION_KEY, version))
    con.execute("DELETE FROM meta WHERE key = ?", (METRICS_PROGRESS_KEY,))
    leaks.recompute(con, benches)
    con.commit()
    print(f"recomputed metrics for {count} games (version {METRICS_VERSION})", flush=True)
    return count


def run(cfg, con, limit: int = 30, folder: Path | None = None) -> tuple[int, int, int]:
    """Process the newest `limit` replays not yet in `replays`; prints one line per file and a summary."""
    folder = Path(folder) if folder is not None else demos_dir(cfg)
    backfill_game_keys(con)
    benches = bm.load(cfg, con=con)
    recompute_metrics(con, benches)
    known = db.known_paths(con)
    games = skipped = already = 0
    for path in newest_replays(folder, limit):
        if str(path) in known:
            already += 1
            continue
        game, reason, _ = process_known(path, cfg, con)
        if game is None:
            if reason.startswith("duplicate:"):
                db.mark_alias(con, path, int(reason.split(":", 1)[1]))
                con.commit()
                already += 1
                continue
            db.mark_replay(con, path, "skipped", reason, None)
            con.commit()
            skipped += 1
            print(f"SKIP {path.name}  {reason}", flush=True)
            continue
        try:
            game_id = db.insert_game(con, game)
        except sqlite3.IntegrityError:
            con.rollback()
            duplicate = db.game_for_key(con, game.get("game_key"))
            if duplicate is None:
                raise
            db.mark_alias(con, path, duplicate)
            con.commit()
            already += 1
            continue
        try:
            try:
                stats_store.write_game_metrics(con, game_id, game)
            except Exception as exc:  # the game is kept; write_stats' savepoint left no stat row and no bump
                warn("backfill", exc, f"stat values {path.name}")
            db.mark_replay(con, path, "game", None, game_id)
            con.commit()
        except BaseException:
            con.rollback()
            raise
        games += 1
        print(game_line(game, benches), flush=True)
    leaks.recompute(con, benches)
    print(f"backfill: {games} games, {skipped} skipped, {already} already known", flush=True)
    return games, skipped, already
