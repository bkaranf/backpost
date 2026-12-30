"""Post-game report helpers. The app's Matches view draws every
match from matches.match_detail; no report file is written. This module stays the facade the app, overlay and debrief
import the report helpers from (report_fmt, report_data). report.write, the goal-against
reviews it recorded and the goal analysis helpers are gone."""
from __future__ import annotations

import json
import sqlite3

from backpost import focus, live
from backpost.metrics import METRICS
from backpost.report_fmt import (  # noqa: F401
    LABELS, PAR_BAND, PLAYLIST_NAMES, REGULATION_S, TEAM_NAMES, UU_TO_KMH, _NEUTRAL_METRICS,
    _status, _when, display, fmt, gap_in_unit, ordinal, shown_gap,
)
from backpost.report_data import (  # noqa: F401
    _bench, _benchmarks, _boost_series, _goal_frames, _goal_marks, _heat_and_speed, _heat_cells, _heat_cells_by_player,
    _match_clock, _own_ref, _player_frames, _times, shown_value, tab_model,
)
from backpost.report_html import (  # noqa: F401
    METER_SCALE, _meter_frac, _scoreboard_facts,
)
from backpost.logutil import warn


def _live_players(con, guid: str | None) -> tuple[list[dict], bool]:
    """Players of the last pre-MatchEnded UpdateState for a match, and whether the stream saw overtime."""
    if not guid:
        return [], False
    rows = con.execute("SELECT event, data FROM live_events WHERE match_guid = ? "
                       "AND event IN ('UpdateState', 'MatchEnded', 'PodiumStart', 'MatchDestroyed') ORDER BY rowid",
                       (live.normalize_guid(guid),)).fetchall()
    players, overtime = [], False
    for event, raw in rows:
        if event != "UpdateState":
            break
        try:
            data = json.loads(raw) if raw else {}
        except ValueError as exc:
            warn("report", exc, "live row parse")
            continue
        if not isinstance(data, dict):
            continue
        if isinstance(data.get("Players"), list):
            players = [p for p in data["Players"] if isinstance(p, dict)]
        game = data.get("Game") if isinstance(data.get("Game"), dict) else {}
        overtime = overtime or bool(game.get("bOvertime"))
    return players, overtime


# ---------- public ----------

def session_counts(rows: list[dict], game_id, abandoned=frozenset(), live=()) -> tuple[int, int, int, int] | None:
    """(game_number, wins, losses, loss_streak) for `game_id` in its Rocket League run (`rows` + counted `live`),
    or None when `game_id` is not in `rows`. The one counting rule shared by the match page and the overlay sheet."""
    timed = []
    for row in rows:
        when = focus.try_local(row.get("played_at"))
        if when is not None:
            timed.append((when.timestamp(), 0, row["id"], "game", row))
    for m in live or ():
        when = m.get("ended_at")
        if when is not None:
            dt = when if hasattr(when, "timestamp") else focus.stored_local(when)
            if dt is not None:
                timed.append((dt.timestamp(), 1, 0, "live", m))
    timed.sort(key=lambda item: (item[0], item[1], item[2]))
    current = next((i for i, item in enumerate(timed) if item[3] == "game" and item[4]["id"] == game_id), None)
    if current is None:
        return None
    session = timed[:current + 1]
    counted = []
    for _ts, _k, _id, kind, item in session:
        if kind == "game":
            if item["id"] not in abandoned:
                counted.append(bool(item.get("won")))
        elif item.get("won") is not None:
            counted.append(bool(item.get("won")))
    wins = sum(counted)
    losses = len(counted) - wins
    streak = 0
    for won in reversed(counted):
        if won:
            break
        streak += 1
    return len(session), wins, losses, streak


def session_line(rows: list[dict], game_id, abandoned=frozenset(), live=()) -> str:
    """Facts for the session up to this game. `rows` are the games of the Rocket League run
    holding the game (focus.run_rows), and `live` are its counted live-only matches; a game not in `rows` is outside
    every run and has no session line (""). A game in `abandoned` (matches.abandoned_ids) counts in the game number
    but in neither W-L nor the loss streak."""
    got = session_counts(rows, game_id, abandoned, live=live)
    if got is None:
        return ""
    count, wins, losses, streak = got
    if count == 1:
        return "Session: first game"
    # The app header reads 'game N of N' and the record from this line, the report shows
    # 'game N'. A record reads '1W 3L', never the score-like '1–3'
    parts = [f"Session: game {count} of {count}", f"{wins}W {losses}L"]
    # No gaps between games, no boost drift; a streak only from 2
    if streak >= 2:
        parts.append(f"Lost {streak} in a row")
    return " \u00b7 ".join(parts)


def trend_average(values) -> float | None:
    """Average the available metric values; missing evidence is never zero."""
    known = [float(value) for value in values if value is not None]
    return sum(known) / len(known) if known else None


def last_n(con: sqlite3.Connection, game, metric: str, n: int = 10) -> tuple[float | None, int, int]:
    """Average known values in the player's n playlist games up to and including the given game (anchored as
    _trends), with slot and known counts."""
    values = last_series(con, game, metric, n)
    return trend_average(values), len(values), sum(value is not None for value in values)


def last_series(con: sqlite3.Connection, game, metric: str, n: int = 10) -> list[float | None]:
    """The metric's values in the player's n playlist games up to and including the given game (the games of
    last_n), oldest to newest: the last value is the given game's. None where a game has no value."""
    if metric not in METRICS:
        raise ValueError(f"unknown metric: {metric}")
    if n <= 0:
        return []
    from backpost import matches
    short = matches.short_ids(con)
    rows = [
        row[1] for row in con.execute(
            f"SELECT id, {metric} FROM games WHERE playlist_id = ? AND player_id = ? "
            "AND (played_at < ? OR (played_at = ? AND id <= ?)) ORDER BY played_at DESC, id DESC LIMIT ?",
            (game["playlist_id"], game["player_id"], game["played_at"], game["played_at"], game["id"],
             n + len(short))).fetchall()
        if row[0] not in short
    ][:n]
    return list(reversed(rows))
