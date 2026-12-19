"""The Rocket League Stats API live scoreboard, stored per match (db step 6).

live_events keeps the raw messages (UpdateState 1 per 5 s; prune_live_events removes the bulk rows after 30 days);
live_scoreboard is the permanent per-match scoreboard store, never pruned:
- live_scoreboard: every player's scoreboard (score, goals, shots, assists, saves, touches, car touches, demos), one
  row per player each time any of its numbers changes (lossless at the API's own rate), plus the first reading.
The other six live_* tables from db step 6 (live_ball, live_cars, live_hits, live_goals, live_crossbars,
live_statfeed) remain in the schema for existing rows and are no longer written.
Only events whose MatchGuid is the current match are kept (an empty MatchGuid is never stored); nothing after the
match's first end event. The collector buffers rows; the live client writes them in batches (insert_batch)."""
from __future__ import annotations

import sqlite3

STATS_BATCH_S = 2.0  # buffered rows reach the write queue at least this often (sooner when another row is written)

SCORE_KEYS = ("Score", "Goals", "Shots", "Assists", "Saves", "Touches", "CarTouches", "Demos")
SCORE_COLS = ("score", "goals", "shots", "assists", "saves", "touches", "car_touches", "demos")

# Table -> its columns in insert order. The DDL lives in db.py (_LIVE_STATS_TABLES); a test pins that both agree.
COLUMNS: dict[str, tuple[str, ...]] = {
    "live_scoreboard": ("match_key", "received_at", "clock", "overtime", "player", "player_name", "team", *SCORE_COLS),
}


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _team(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


_LIVE_HELPERS = None


def _live():
    """Cached (normalize_guid, primary_to_player_id) from backpost.live (avoids hot-loop imports)."""
    global _LIVE_HELPERS
    if _LIVE_HELPERS is None:
        from backpost.live import normalize_guid, primary_to_player_id
        _LIVE_HELPERS = (normalize_guid, primary_to_player_id)
    return _LIVE_HELPERS


class Collector:
    """Turns the decoded events of the current match into live_scoreboard rows (buffered until take()). Fed after
    LiveState.feed with the same event; `state` is that LiveState (match guid, phase, clock, end)."""

    def __init__(self, state):
        self.state = state
        self.rows: dict[str, list[tuple]] = {}
        self.count = 0
        self._guid: str | None = None
        self._reset()

    def _reset(self) -> None:
        self._last_score: dict[str, tuple] = {}

    def take(self) -> dict[str, list[tuple]]:
        """The buffered rows by table (and an empty buffer after)."""
        out, self.rows, self.count = self.rows, {}, 0
        return out

    def feed(self, ev: dict, now_s: float, stamp) -> None:
        """One decoded event; `stamp()` gives the row's received_at (epoch seconds), called at most once."""
        if ev.get("Event") != "UpdateState":
            return
        normalize_guid, primary_to_player_id = _live()
        st = self.state
        data = _obj(ev.get("Data"))
        raw = data.get("MatchGuid")
        if not raw or st.match_guid is None or normalize_guid(raw) != st.match_guid:
            return  # an empty MatchGuid (solo session) or another match: never stored
        if self._guid != st.match_guid:
            self._guid = st.match_guid
            self._reset()
        if st.ended_seen or st.game_replay:
            return  # nothing after match end; a goal replay does not move the scoreboard
        key = st.match_guid
        when: list[float] = []
        clock, ot = st.clock, int(bool(st.overtime))
        players = data.get("Players")
        if not isinstance(players, list):
            return
        for p in players:
            if not isinstance(p, dict) or not p.get("PrimaryId"):
                continue
            pid = primary_to_player_id(p["PrimaryId"])
            line = tuple(int(v) if (v := _num(p.get(k))) is not None else None for k in SCORE_KEYS)
            if self._last_score.get(pid) != line:
                self._last_score[pid] = line
                if not when:
                    when.append(float(stamp()))
                self.rows.setdefault("live_scoreboard", []).append(
                    (key, when[0], clock, ot, pid, str(p.get("Name") or ""), _team(p.get("TeamNum")), *line))
                self.count += 1


def insert_batch(con: sqlite3.Connection, batch: dict[str, list[tuple]]) -> None:
    """Insert one batch of rows (table -> rows in COLUMNS order). A row whose key is stored already is skipped
    (INSERT OR IGNORE on the primary key), so a retried batch never writes a row twice. No commit."""
    for table, rows in batch.items():
        if rows:
            cols = COLUMNS[table]
            con.executemany(f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) "
                            f"VALUES ({', '.join('?' * len(cols))})", rows)


def scoreboard(con: sqlite3.Connection, match_guid) -> list[dict]:
    """Every player's scoreboard readings of the match, oldest first: one dict per change (columns of
    live_scoreboard; player is the 'Epic:<hex>' id form)."""
    from backpost.db import _epoch
    key = str(match_guid or "").replace("-", "").upper()
    cols = COLUMNS["live_scoreboard"]
    out = []
    for row in con.execute(f"SELECT {', '.join(cols)} FROM live_scoreboard WHERE match_key = ? "
                           "ORDER BY received_at, player", (key,)):
        item = dict(zip(cols, row))
        item["received_at"] = _epoch(item["received_at"])
        item["overtime"] = bool(item["overtime"])
        out.append(item)
    return out
