"""The long stat table: read and write db stat_values.

One row = one stat (stat_key, a REAL value) of one player of one match from one source, with the source's version
text. A player row has the stable player id ('Epic:<hex>'); a team row has team_player(team) ('team:0', 'team:1');
a match row has MATCH_PLAYER ('match'). The owner's rows carry is_owner = 1 (the Progress trend reads them).

The match key (db._STAT_TABLE) is the normalised MatchGUID, or games.game_key for a game whose replay has none:
match_key_for_game gives it for a games row. Writes take parameters only (no SQL is built from a key or a name).
"""
from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import timezone
from functools import lru_cache

from backpost import timeutil

MATCH_PLAYER = "match"
_GUID = re.compile(r"[0-9A-Fa-f]{8}-?[0-9A-Fa-f]{4}-?[0-9A-Fa-f]{4}-?[0-9A-Fa-f]{4}-?[0-9A-Fa-f]{12}")


class StatValueError(ValueError):
    """A stat row the table refuses (a value that is not a finite number, an empty key or player, a duplicate in
    one write). Raised before any SQL runs: nothing of that write is stored."""


def team_player(team: int) -> str:
    """The player text of a team row: 'team:0' (blue) or 'team:1' (orange)."""
    return f"team:{int(team)}"


def match_key(match) -> str:
    """The stored form of a match key: a MatchGUID (with or without dashes, any case) becomes upper-case hex with no
    dashes (the matches / live_events form); any other text (a games.game_key) is kept as it is, stripped."""
    text = "" if match is None else str(match).strip()
    if _GUID.fullmatch(text):
        return text.replace("-", "").upper()
    return text


def match_key_for_game(con: sqlite3.Connection, game_id: int) -> str | None:
    """The match key of one games row: its MatchGUID when stored, else its game_key; None for no row or no key."""
    row = con.execute("SELECT match_guid, game_key FROM games WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        return None
    key = match_key(row[0]) or match_key(row[1])
    return key or None


def has_current_for_game(con: sqlite3.Connection, game_id: int, source: str, source_version: str) -> bool:
    """A roster entry alone does not mean this account's own replay has been processed."""
    key = match_key_for_game(con, game_id)
    return bool(key) and con.execute(
        "SELECT 1 FROM stat_values WHERE match_key = ? AND player = (SELECT player_id FROM games WHERE id = ?) "
        "AND is_owner = 1 AND source = ? AND source_version = ? LIMIT 1",
        (key, game_id, source, source_version)).fetchone() is not None


def _stamp(played_at) -> str | None:
    """A stored stamp of any form (timeutil.parse_stored) as UTC ISO seconds, so text order is time order."""
    when = timeutil.parse_stored(played_at)
    return None if when is None else when.astimezone(timezone.utc).isoformat(timespec="seconds")


def _number(value, key, player) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StatValueError(f"stat {key!r} of {player!r}: {type(value).__name__} is not a number")
    out = float(value)
    if not math.isfinite(out):
        raise StatValueError(f"stat {key!r} of {player!r}: {out} is not finite")
    return out


def _text(value, what) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StatValueError(f"{what}: {value!r} is not a non-empty text")
    return value


def _rows(rows: Iterable[Mapping], source: str, source_version: str, played_at: str | None, written_at: str
          ) -> list[tuple]:
    out, seen = [], set()
    for i, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise StatValueError(f"row {i}: {type(row).__name__} is not a mapping")
        player = _text(row.get("player"), f"row {i} player")
        key = _text(row.get("key"), f"row {i} key")
        if (player, key) in seen:
            raise StatValueError(f"row {i}: stat {key!r} of {player!r} twice in one write")
        seen.add((player, key))
        value = _number(row.get("value"), key, player)
        team = row.get("team")
        if team is not None and (isinstance(team, bool) or not isinstance(team, int)):
            raise StatValueError(f"row {i}: team {team!r} is not an integer")
        name = row.get("name")
        out.append((player, None if name is None else str(name), 1 if row.get("is_owner") else 0, team, key, value,
                    source, source_version, played_at, written_at))
    return out


def write_stats(con: sqlite3.Connection, match, rows: Iterable[Mapping], source: str, source_version: str, *,
                played_at=None, roster_game_id: int | None = None) -> int:
    """Replace the rows of `source` for one match with `rows`, in one transaction (a savepoint: inside the caller's
    open transaction it commits with the caller; with none open, the release commits it). Each row is a mapping:
    player (str), key (str), value (int or float, finite), and optional is_owner (truthy), team (int), name (str).
    `played_at` is the match time (any stored stamp form; kept as UTC ISO). Every row is checked before any SQL:
    a bad row raises StatValueError and nothing changes. Returns the rows written.
    For a whole roster, pass `roster_game_id` to keep other accounts' own rows instead of the new replay's
    view of those players. Team, match and other non-owner rows still come from the new replay."""
    key = match_key(match)
    if not key:
        raise StatValueError(f"match {match!r}: no match key")
    source = _text(source, "source")
    if not isinstance(source_version, str):
        raise StatValueError(f"source_version {source_version!r} is not a text")
    checked = _rows(rows, source, source_version, _stamp(played_at), timeutil.now_iso())
    return _replace_stats(con, key, source, checked, roster_game_id=roster_game_id)


def _replace_stats(con: sqlite3.Connection, key: str, source: str, checked: list[tuple], *,
                   player: str | None = None, roster_game_id: int | None = None) -> int:
    con.execute("SAVEPOINT stat_values_write")
    try:
        if player is not None:
            # A game supplies one player's metrics, even when none remain.
            deleted = con.execute("DELETE FROM stat_values WHERE match_key = ? AND player = ? AND source = ?",
                                  (key, player, source)).rowcount
        elif roster_game_id is not None:
            deleted = con.execute(
                "DELETE FROM stat_values WHERE match_key = ? AND source = ? "
                "AND (is_owner = 0 OR player = (SELECT player_id FROM games WHERE id = ?))",
                (key, source, roster_game_id)).rowcount
            # Only other accounts remain. Exclude each entire player, even keys absent from their own replay.
            kept = {r[0] for r in con.execute(
                "SELECT DISTINCT player FROM stat_values WHERE match_key = ? AND source = ?", (key, source))}
            if kept:
                checked = [row for row in checked if row[0] not in kept]
        else:
            deleted = con.execute("DELETE FROM stat_values WHERE match_key = ? AND source = ?",
                                  (key, source)).rowcount
        con.executemany("INSERT INTO stat_values (match_key, player, player_name, is_owner, team, stat_key, value, "
                        "source, source_version, played_at, written_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [(key, *row) for row in checked])
        if deleted > 0 or checked:
            from backpost import db
            db.bump_stat_values_rev(con)
    except BaseException:
        con.execute("ROLLBACK TO SAVEPOINT stat_values_write")
        con.execute("RELEASE SAVEPOINT stat_values_write")
        raise
    con.execute("RELEASE SAVEPOINT stat_values_write")
    return len(checked)


def row_parts(rows: Iterable[Mapping]) -> set[tuple[str, str]]:
    """(player, part) of every row. The part is the first word of the stat key: for 'subtr' the parser module."""
    return {(row["player"], row["key"].split(".")[0]) for row in rows}


def replaced_parts(con: sqlite3.Connection, game_id: int, source: str) -> set[tuple[str, str]]:
    """row_parts of the stored rows that write_stats with this `roster_game_id` deletes: every row of the source but
    the other accounts' own."""
    return row_parts({"player": player, "key": key} for player, key in con.execute(
        "SELECT player, stat_key FROM stat_values WHERE match_key = ? AND source = ? "
        "AND (is_owner = 0 OR player = (SELECT player_id FROM games WHERE id = ?))",
        (match_key_for_game(con, game_id), source, game_id)))


REPLAY_SOURCE = "replay"


@lru_cache(maxsize=1)
def replay_version() -> str:
    """The source_version of the replay metrics: the metric definitions' version and the parser package's."""
    from importlib import metadata
    from backpost.metrics import METRICS_VERSION
    # a build without the package metadata names the parser version unknown
    parser = next((d.version for d in metadata.distributions(name="subtr-actor-py")), "unknown")
    return f"backpost-metrics {METRICS_VERSION}; subtr-actor-py {parser}"


def replay_metrics_match(con: sqlite3.Connection, key: str, player: str, values: Mapping) -> bool:
    """Compare only this player's replay rows. A version change alone does not change a metric."""
    from backpost.metrics import METRICS
    expected = {(m, float(values[m]), 1) for m in METRICS if values.get(m) is not None}
    existing = con.execute("SELECT stat_key, value, is_owner FROM stat_values "
                           "WHERE match_key = ? AND player = ? AND source = ?", (key, player, REPLAY_SOURCE))
    return {tuple(row) for row in existing} == expected


def write_game_metrics(con: sqlite3.Connection, game_id: int, game: Mapping) -> int:
    """Replace replay rows for one player in one match, omitting None metrics. Return the number of rows
    written, or zero for unchanged metrics, a missing key or an empty set. Use the caller's transaction if open."""
    from backpost.metrics import METRICS
    key = match_key_for_game(con, game_id)
    player = game.get("player_id")
    if not key or not isinstance(player, str) or not player:
        return 0
    if replay_metrics_match(con, key, player, game):
        return 0
    rows = [{"player": player, "key": m, "value": float(game[m]), "is_owner": True}
            for m in METRICS if game.get(m) is not None]
    checked = _rows(rows, REPLAY_SOURCE, replay_version(), _stamp(game.get("played_at")), timeutil.now_iso())
    return _replace_stats(con, key, REPLAY_SOURCE, checked, player=player)


_COLUMNS = ("match_key", "player", "player_name", "is_owner", "team", "stat_key", "value", "source",
            "source_version", "played_at", "written_at")


def match_stats(con: sqlite3.Connection, match, source: str | None = None) -> list[dict]:
    """Every row of one match (of one source when given) as dicts keyed by the column names, ordered by player,
    stat_key, source. Works on a read-only connection."""
    args: tuple = (match_key(match),)
    where = "match_key = ?"
    if source is not None:
        where += " AND source = ?"
        args += (source,)
    cur = con.execute(f"SELECT {', '.join(_COLUMNS)} FROM stat_values WHERE {where} "
                      "ORDER BY player, stat_key, source", args)
    return [dict(zip(_COLUMNS, r)) for r in cur]
