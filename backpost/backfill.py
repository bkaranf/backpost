"""--backfill: parse the newest replays into backpost.db."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import deque
from pathlib import Path

from backpost import benchmarks as bm
from backpost import db, leaks, report_fmt, stats_store
from backpost.metrics import METRICS, active_seconds, compute_for, measured, play_seconds, played_to_end
from backpost.constants import MIN_TOTAL_SECONDS
from backpost.paths import demos_dir
from backpost.replay import ParseError, load_frames, load_info, qualify, replay_won_decided, replay_won_from_headers, roster
from backpost.timeutil import HEADER_FORMAT, try_local
from backpost.logutil import warn

TOP_DELTAS = 3
METRICS_VERSION_KEY = "metrics_version"  # stats_store.replay_version() of the last finished StoredReads run
METRICS_PROGRESS_KEY = "metrics_recompute_progress"  # [version, highest id to read, played_at, id]: the last two of the
# last game committed, null before the first
NOT_THE_MATCH = "nothing shows that the file still holds this match"
MISSING_PER_STEP = 100  # Games without a replay file that one StoredReads.step passes over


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
    """Reuse a file identity only while its size/mtime match; caller commits the meta cache.
    A replay with a match_guid formats its key without hashing the file, so it needs no meta row."""
    from backpost.live import normalize_guid
    norm = normalize_guid(guid) if guid else None
    if norm:
        return f"guid:{norm}|{player_id}", norm
    path = Path(path)
    st = path.stat()
    signature = [st.st_size, st.st_mtime_ns]
    cache_id = "replay_key:" + json.dumps([str(path), player_id])
    row = con.execute("SELECT value FROM meta WHERE key = ?", (cache_id,)).fetchone()
    if row is not None:
        cached = json.loads(row[0])
        if cached[:2] == signature:
            return cached[2], cached[3]
    key, guid = game_key(path, player_id, None)
    after = path.stat()
    if signature == [after.st_size, after.st_mtime_ns]:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (cache_id, json.dumps([*signature, key, guid])))
    return key, guid


def prune_replay_keys(con) -> int:
    """Remove stale or trivial replay_key: rows from meta (rows with a guid or whose replay file is gone)."""
    rows = con.execute("SELECT key, value FROM meta WHERE key LIKE 'replay_key:%'").fetchall()
    drop: list[str] = []
    for meta_key, raw in rows:
        remove = False
        try:
            payload = json.loads(meta_key[len("replay_key:"):])
            cached = json.loads(raw)
            file_path = Path(payload[0]) if isinstance(payload, list) and payload else None
            has_guid = isinstance(cached, list) and len(cached) >= 4 and bool(cached[3])
            if has_guid or file_path is None or not file_path.is_file():
                remove = True
        except (ValueError, TypeError, OSError) as exc:
            warn("backfill", exc, "replay key prune", once="backfill-prune-key")
            remove = True
        if remove:
            drop.append(meta_key)
    if drop:
        con.executemany("DELETE FROM meta WHERE key = ?", [(k,) for k in drop])
        con.commit()
    return len(drop)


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
    guid = getattr(info, "match_guid", None)
    key, guid = (game_key(path, me, guid) if con is None
                 else _stored_game_key(con, path, me, guid))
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
    won_decided = replay_won_decided(info.forfeit, info.winning_team, owner.team, own, opp)
    won_stored = int(bool(won_decided)) if won_decided is not None else 0
    if won_decided is None and con is not None and guid:
        live_won = _live_won(con, None, guid, own, opp)
        if live_won is not None:
            won_stored = live_won
    game = {
        "path": str(path), "player_id": me, "played_at": info.date, "playlist_id": info.playlist_id,
        "team_size": info.team_size, "duration_s": duration,
        "won": won_stored,
        "_won_decided": won_decided,
        "own_score": own, "opp_score": opp, "active_seconds": active,
        "match_guid": guid, "game_key": key,
    }
    game.update({m: None if v is None else float(v) for m, v in metrics.items()})  # None stays NULL
    return game, "", frames


def process_known(path, cfg, con):
    """Parse one replay with a duplicate lookup against `con`."""
    return _process(path, cfg, is_known=lambda key: db.game_for_key(con, key), con=con)


def finished_with_owner(frames: dict, player_id: str) -> bool:
    """metrics.played_to_end; False with one log line when the frames cannot tell: a lost match then stays
    abandoned."""
    try:
        return played_to_end(frames, player_id)
    except Exception as exc:
        warn("backfill", exc, "end of the match in the replay", once="backfill-played-to-end")
        return False


def _live_won(con, game_id: int | None, match_guid: str | None, own_score, opp_score) -> int | None:
    """Decided live-ledger won (0 or 1) for a game, or None when no decided win/loss ledger row with the score of the
    game exists. A live row with another score holds an earlier moment of the match (the owner left and joined again),
    so its result is not the result of the match."""
    guid = str(match_guid or "").replace("-", "").upper() or None
    if game_id is None and guid is None:
        return None
    row = con.execute(
        "SELECT won FROM matches WHERE (game_id = ? OR match_guid = ?) "
        "AND won IS NOT NULL AND outcome IN ('win', 'loss') AND own_score = ? AND opp_score = ? LIMIT 1",
        (game_id, guid, own_score, opp_score),
    ).fetchone()
    return int(bool(row[0])) if row is not None else None


def _same_match(game: dict, guid, date) -> bool:
    """True when the MatchGUID and the date of the replay file at a stored game's path show that it still holds that
    match: by the MatchGUID, else by the date, else by the content key of a game that has neither."""
    from backpost.live import normalize_guid
    for stored, read in ((normalize_guid(game["match_guid"]), normalize_guid(guid)), (game["played_at"], date)):
        if stored and read:
            return stored == read
    return bool(game["game_key"]) and game_key(game["path"], game["player_id"])[0] == game["game_key"]


def match_identity(meta) -> tuple:
    """(MatchGUID, date) in a replay meta of the parser; None for a value that the header lacks."""
    headers = dict((meta or {}).get("all_headers") or [])
    return headers.get("MatchGUID"), headers.get("Date")


def stored_match(con, game_id: int) -> dict | None:
    """The columns of a games row that check_stored_match needs; None without the row."""
    cols = ("path", "player_id", "played_at", "match_guid", "game_key")
    row = con.execute(f"SELECT {', '.join(cols)} FROM games WHERE id = ?", (int(game_id),)).fetchone()
    return None if row is None else dict(zip(cols, row))


def check_stored_match(game: dict | None, guid, date) -> None:
    """ParseError when the MatchGUID and the date of the file at a stored game's path do not show that it still holds
    that match. OSError when only the file's content can show it and the file cannot be read."""
    if game is None or not _same_match(game, guid, date):
        raise ParseError(NOT_THE_MATCH)


def backfill_game_keys(con) -> tuple[int, int, int]:
    """Key legacy games in id order; collisions stay separate and unreadable files are retried. A game without a
    MatchGUID takes the identity of the file at its path only when the dates agree: once it is stored, nothing tells
    another match's MatchGUID from the game's own."""
    keyed = unkeyed = collisions = 0
    rows = con.execute("SELECT id, path, player_id, match_guid, played_at FROM games WHERE game_key IS NULL "
                       "ORDER BY id").fetchall()
    try:
        for game_id, path, player_id, guid, played_at in rows:
            con.commit()  # No write transaction stays open across a header read or a sha256
            try:
                if not guid:
                    info = load_info(Path(path))
                    if not played_at or played_at != info.date:
                        raise ParseError(NOT_THE_MATCH)
                    guid = getattr(info, "match_guid", None)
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
    return stats_store.replay_metrics_match(con, key, player_id, values)


def _check_frames(game: dict, frames: dict) -> None:
    """ParseError when the parsed file of a stored game is not shown to hold that match, or gives nothing to measure
    the game's player in."""
    check_stored_match(game, *match_identity(frames.get("meta")))
    if not measured(frames, game["player_id"]):
        raise ParseError(f"no measured play of {game['player_id']}")


def _check_parts(read: set, stored: set) -> None:
    """StatValueError when a new read leaves out a (player, part) that is stored: the writer deletes the stored ones."""
    lost = stored - read
    if lost:
        raise stats_store.StatValueError(f"no {', '.join(sorted({part for _player, part in lost}))} stats of "
                                         f"{', '.join(sorted({player for player, _part in lost}))}")


class StoredReads:
    """The new read of every stored game after the metric rules or the replay parser changed: newest match first, one
    game per step().

    Due when meta `metrics_version` is not stats_store.replay_version(), which names both versions, so a new parser
    asks for it by itself. The games are those stored when the first start with this version makes the object: a game
    stored later, of any date, was read with this version. One read of a replay replaces the games metric columns, the
    'replay', 'site_aligned' and 'subtr' stat rows and the match detail in one commit with the progress marker, so an
    interrupted run goes on after the last finished game. A replay that shows the match to its end with the owner in it
    also gives its result to a lost match (db.correct_lost_match). A game whose replay file is missing still copies a
    decided live-ledger result with the score of the game into games.won when they differ, and keeps all other stored
    values without retrying until the next version. A game whose replay is not shown to hold that match, has no
    measured play of the game's player or fails the metrics keeps all it has and is not tried again until the next
    version. A site, subtr or detail part that fails or leaves out a stored player keeps what is stored, and the other
    parts are written. After the last game the version and the effective benchmarks are stored."""

    def __init__(self, con, benches):
        self.version = stats_store.replay_version()
        self.count = 0  # games whose stored values were replaced
        self._con, self._benches = con, benches
        row = con.execute("SELECT value FROM meta WHERE key = ?", (METRICS_VERSION_KEY,)).fetchone()
        self.waiting = row is None or row[0] != self.version
        self._last_id: int | None = None  # the highest id to read
        self._todo = deque(self._games_to_read() if self.waiting else ())  # (played_at, id), newest match first

    def _games_to_read(self) -> list[tuple]:
        con, after = self._con, None
        progress = con.execute("SELECT value FROM meta WHERE key = ?", (METRICS_PROGRESS_KEY,)).fetchone()
        if progress is not None:
            try:
                version, last_id, played_at, game_id = json.loads(progress[0])
                if version == self.version:
                    self._last_id = int(last_id)
                    after = None if game_id is None else (str(played_at), int(game_id))
            except (TypeError, ValueError):  # silent: parse fallback: the marker of an older build, start over
                self._last_id = None
        if self._last_id is None:
            self._last_id = con.execute("SELECT COALESCE(MAX(id), 0) FROM games").fetchone()[0]
            self._mark(None, None)  # Stored before the first new replay: a restart must not count that one as old
            con.commit()
        # COALESCE: a comparison with NULL is never true, so a game without a stamp would be left out
        where, args = ("", ()) if after is None else ("AND (COALESCE(played_at, ''), id) < (?, ?) ", after)
        return con.execute(f"SELECT COALESCE(played_at, '') AS stamp, id FROM games WHERE id <= ? {where}"
                           "ORDER BY stamp DESC, id DESC", (self._last_id, *args)).fetchall()

    def _mark(self, played_at, game_id) -> None:
        self._con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                          (METRICS_PROGRESS_KEY, json.dumps([self.version, self._last_id, played_at, game_id])))

    def step(self) -> None:
        """Read the next stored game that has a replay file, or end the run (`waiting` turns False) when none is
        left. After MISSING_PER_STEP games without a file it returns with no read, so the caller can look for a new
        replay. A database fault is raised with that game's stored values whole; the next step tries the game again."""
        try:
            for _ in range(MISSING_PER_STEP):
                if not self._todo:
                    self._finish()
                    return
                game = self._game(self._todo[0][1])
                here = game is not None and bool(game["path"]) and Path(game["path"]).is_file()
                if here:
                    if self._read(game, self._todo[0]):
                        self.count += 1
                elif game is not None:
                    live_won = _live_won(self._con, game["id"], game.get("match_guid"), game["own_score"],
                                         game["opp_score"])
                    if live_won is not None and live_won != int(bool(game.get("won"))):
                        self._con.execute("UPDATE games SET won = ? WHERE id = ?", (live_won, game["id"]))
                        self._con.commit()
                        self.count += 1
                self._todo.popleft()
                if here:
                    return
        except BaseException:
            self._con.rollback()
            raise

    def _game(self, game_id: int) -> dict | None:
        cols = ("id", "path", "player_id", "played_at", "match_guid", "game_key", "won", "own_score", "opp_score",
                *METRICS)
        row = self._con.execute(f"SELECT {', '.join(cols)} FROM games WHERE id = ?", (game_id,)).fetchone()
        return None if row is None else dict(zip(cols, row))

    def _read(self, game: dict, order: tuple) -> bool:
        """One game's new read and its commit. True when a stored value was replaced."""
        from backpost import match_store, replay_stats, site_stats
        con, game_id, player_id, path = self._con, game["id"], game["player_id"], Path(game["path"])
        # Read outside the try blocks: a database fault here is not a fault of the replay
        site_parts = stats_store.replaced_parts(con, game_id, site_stats.SOURCE)
        subtr_parts = {p for p in stats_store.replaced_parts(con, game_id, replay_stats.SOURCE)
                       if p[1] in replay_stats.MODULES}
        detail_parts = match_store.player_parts(match_store._existing_detail(con, game_id) or {})

        def site():
            rows = site_stats.rows(frames, player_id)
            _check_parts(stats_store.row_parts(rows), site_parts)
            return rows

        def subtr():
            read = replay_stats.rows_from_summed(replay_stats.summed(path), player_id)
            _check_parts(stats_store.row_parts(read[0]), subtr_parts)
            return read

        def detail():
            derived = match_store.derive(frames, player_id)
            _check_parts(match_store.player_parts(derived), detail_parts)
            return derived
        try:
            frames = load_frames(path)
            _check_frames(game, frames)
            metrics = compute_for(frames, player_id)
            values = {m: None if v is None else float(v) for m, v in metrics.items()}
        except Exception as exc:  # an unreadable or odd replay keeps its stored values; the next game goes on
            warn("backfill", exc, f"metrics recompute {path.name}", once="backfill-metrics")
            return False
        parts = {}  # Worked out before the write lock is taken: another connection never waits on a parse
        for name, work in (("site-aligned stats", site), ("match detail", detail), ("subtr stats", subtr)):
            try:
                parts[name] = work()
            except Exception as exc:
                warn("backfill", exc, f"{name} {path.name}", once=f"backfill-{name}")
        con.commit()
        con.execute("BEGIN IMMEDIATE")
        new_won = None
        meta = frames.get("meta") or {}
        headers = dict(meta.get("all_headers") or {})
        owner_p = next((p for p in roster(meta) if p.remote_id == player_id), None)
        if owner_p is not None and game.get("own_score") is not None and game.get("opp_score") is not None:
            new_won = replay_won_from_headers(headers, owner_p.team, int(game["own_score"]), int(game["opp_score"]))
        replay_decides = new_won is not None
        if new_won is None:
            live_won = _live_won(con, game_id, game.get("match_guid"), game["own_score"], game["opp_score"])
            if live_won is not None:
                new_won = bool(live_won)
        won_changed = new_won is not None and int(new_won) != int(bool(game.get("won")))
        games_changed = won_changed or any(not _metric_equal(game[m], values.get(m)) for m in METRICS)
        stats_changed = not _replay_stats_match(con, game_id, player_id, values)
        if won_changed:
            won_i = int(bool(new_won))
            con.execute("UPDATE games SET won = ? WHERE id = ?", (won_i, game_id))
            outcome = "win" if won_i else "loss"
            guid = str(game.get("match_guid") or "").replace("-", "").upper()
            if guid:
                con.execute(
                    "UPDATE matches SET won = ?, outcome = ? WHERE (game_id = ? OR match_guid = ?) "
                    "AND outcome IN ('win', 'loss')",
                    (won_i, outcome, game_id, guid),
                )
            else:
                con.execute(
                    "UPDATE matches SET won = ?, outcome = ? WHERE game_id = ? AND outcome IN ('win', 'loss')",
                    (won_i, outcome, game_id),
                )
        if replay_decides and game.get("match_guid"):
            db.correct_lost_match(con, game["match_guid"], lambda: finished_with_owner(frames, player_id))
        if games_changed:
            db.update_game_metrics(con, game_id, values)
        try:
            if stats_changed:
                row = {"player_id": player_id, "played_at": game["played_at"], **values}
                stats_store.write_game_metrics(con, game_id, row)
            if "site-aligned stats" in parts:
                site_stats.write_for_game(con, game_id, frames, parts["site-aligned stats"])
            if "match detail" in parts:
                match_store.write(con, game_id, parts["match detail"])
            if "subtr stats" in parts:
                replay_stats.write_for_game(con, game_id, read=parts["subtr stats"])
        except sqlite3.OperationalError:  # Busy, disk full, disk I/O: not a fault of this game, which is tried again
            raise
        except Exception as exc:  # the game keeps its stored values; the next game goes on
            con.rollback()
            warn("backfill", exc, f"stat values {path.name}")
            return False
        self._mark(*order)
        con.commit()
        return bool(games_changed or stats_changed or parts)

    def _finish(self) -> None:
        con = self._con
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (METRICS_VERSION_KEY, self.version))
        con.execute("DELETE FROM meta WHERE key = ?", (METRICS_PROGRESS_KEY,))
        leaks.recompute(con, self._benches)
        con.commit()
        self.waiting = False
        print(f"read {self.count} stored games again ({self.version})", flush=True)


def recompute_metrics(con, benches) -> int | None:
    """The whole StoredReads run at once (--backfill; the engine makes the steps one by one). Returns the number of
    games whose stored values were replaced; None when the stored version is already the current one."""
    reads = StoredReads(con, benches)
    if not reads.waiting:
        return None
    while reads.waiting:
        reads.step()
    return reads.count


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
        try:
            game, reason, _ = process_known(path, cfg, con)
        except OSError as exc:
            skipped += 1
            print(f"SKIP {path.name}  {type(exc).__name__}: {exc}", flush=True)
            continue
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
            except Exception as exc:  # keep the game; the stat savepoint protects the rows and revision together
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
