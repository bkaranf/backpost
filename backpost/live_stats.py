"""The Rocket League Stats API in full, stored per match in structured tables (db step 6).

live_events keeps the raw messages (UpdateState 1 per 5 s; prune_live_events removes the bulk rows after 30 days);
these tables are the permanent per-match store, never pruned:
- live_scoreboard: every player's scoreboard (score, goals, shots, assists, saves, touches, car touches, demos), one
  row per player each time any of its numbers changes (lossless at the API's own rate), plus the first reading.
- live_ball: ball speed and the last team to touch, every UpdateState of live play (BALL_GAP_S).
- live_cars: car state (speed, boost, flags) of each player the API sends it for (owner and teammates in ranked play),
  CAR_GAP_S apart per match.
- live_hits: every BallHit of live play, one row per player in the hit.
- live_goals: every real GoalScored (the empty-Scorer copy at replay end is not a goal: live.real_goal).
- live_crossbars: every CrossbarHit of live play (a goal replay re-sends one).
- live_statfeed: every StatfeedEvent.
Speeds are the API's raw values (km/h in real data; the reference page says uu/s).
Only events whose MatchGuid is the current match are kept (an empty MatchGuid is never stored); nothing after the
match's first end event. The collector buffers rows; the live client writes them in batches (insert_batch)."""
from __future__ import annotations

import sqlite3

# Store rates, sized from full-rate matches (about 7 minutes at ~10 Hz UpdateState):
# every UpdateState for the cars is ~10k rows / ~1 MB per match, at 1 s ~1k rows / ~100 KB; the ball at
# every UpdateState is ~3k rows / ~200 KB. No extra transaction at any rate (the rows ride the existing commits).
BALL_GAP_S = 0.0   # every UpdateState of live play (about 10 Hz)
CAR_GAP_S = 1.0    # car state 1 per second per match (the owner's BackpostSnap rate)
STATS_BATCH_S = 2.0  # buffered rows reach the write queue at least this often (sooner when another row is written)

SCORE_KEYS = ("Score", "Goals", "Shots", "Assists", "Saves", "Touches", "CarTouches", "Demos")
SCORE_COLS = ("score", "goals", "shots", "assists", "saves", "touches", "car_touches", "demos")
CAR_FLAGS = ("bHasCar", "bBoosting", "bOnGround", "bOnWall", "bPowersliding", "bDemolished", "bSupersonic")
CAR_COLS = ("has_car", "boosting", "on_ground", "on_wall", "powersliding", "demolished", "supersonic")

# Table -> its columns in insert order. The DDL lives in db.py (_LIVE_STATS_TABLES); a test pins that both agree.
COLUMNS: dict[str, tuple[str, ...]] = {
    "live_scoreboard": ("match_key", "received_at", "clock", "overtime", "player", "player_name", "team", *SCORE_COLS),
    "live_ball": ("match_key", "received_at", "clock", "overtime", "speed", "touch_team"),
    "live_cars": ("match_key", "received_at", "clock", "overtime", "player", "player_name", "team", "speed", "boost",
                  *CAR_COLS, "attacker_name", "attacker_team"),
    "live_hits": ("match_key", "received_at", "seq", "clock", "overtime", "player", "player_name", "team",
                  "pre_speed", "post_speed", "x", "y", "z"),
    "live_goals": ("match_key", "received_at", "clock", "overtime", "scorer", "scorer_name", "scorer_team",
                   "assister", "assister_name", "last_touch", "last_touch_name", "last_touch_team", "last_touch_speed",
                   "goal_speed", "goal_time", "x", "y", "z"),
    "live_crossbars": ("match_key", "received_at", "clock", "overtime", "ball_speed", "impact_force", "last_touch",
                       "last_touch_name", "last_touch_team", "last_touch_speed", "x", "y", "z"),
    "live_statfeed": ("match_key", "received_at", "clock", "overtime", "event_name", "label", "player", "player_name",
                      "team", "other", "other_name", "other_team"),
}
_ORDER = {"live_scoreboard": "received_at, player", "live_cars": "received_at, player", "live_hits": "received_at, seq"}


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _team(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


def _loc(value) -> tuple:
    loc = _obj(value)
    return _num(loc.get("X")), _num(loc.get("Y")), _num(loc.get("Z"))


_LIVE_HELPERS = None


def _live():
    """Cached (normalize_guid, primary_to_player_id, real_goal) from backpost.live (avoids hot-loop imports)."""
    global _LIVE_HELPERS
    if _LIVE_HELPERS is None:
        from backpost.live import normalize_guid, primary_to_player_id, real_goal
        _LIVE_HELPERS = (normalize_guid, primary_to_player_id, real_goal)
    return _LIVE_HELPERS


class Collector:
    """Turns the decoded events of the current match into table rows (buffered until take()). Fed after
    LiveState.feed with the same event; `state` is that LiveState (match guid, phase, clock, end)."""

    def __init__(self, state):
        self.state = state
        self.rows: dict[str, list[tuple]] = {}
        self.count = 0
        self._guid: str | None = None
        self._reset()

    def _reset(self) -> None:
        self._ids: dict[tuple, str] = {}       # (name, team) -> player id, from UpdateState Players
        self._last_score: dict[str, tuple] = {}
        self._last_ball: float | None = None
        self._last_car: float | None = None

    def take(self) -> dict[str, list[tuple]]:
        """The buffered rows by table (and an empty buffer after)."""
        out, self.rows, self.count = self.rows, {}, 0
        return out

    def _add(self, table: str, row: tuple) -> None:
        self.rows.setdefault(table, []).append(row)
        self.count += 1

    def _who(self, p) -> tuple:
        """(player id or None, name, team) of an event's player object."""
        p = _obj(p)
        name, team = p.get("Name"), _team(p.get("TeamNum"))
        if not p or name in (None, ""):
            return None, None, None
        _, primary_to_player_id, _ = _live()
        pid = primary_to_player_id(p["PrimaryId"]) if p.get("PrimaryId") else self._ids.get((name, team))
        return pid, str(name), team

    def feed(self, ev: dict, now_s: float, stamp) -> None:
        """One decoded event; `stamp()` gives the row's received_at (epoch seconds), called at most once."""
        normalize_guid, _, real_goal = _live()
        st = self.state
        name, data = ev.get("Event"), _obj(ev.get("Data"))
        raw = data.get("MatchGuid")
        if not raw or st.match_guid is None or normalize_guid(raw) != st.match_guid:
            return  # an empty MatchGuid (solo session) or another match: never stored
        if self._guid != st.match_guid:
            self._guid = st.match_guid
            self._reset()
        if st.ended_seen:
            return
        key = st.match_guid
        when: list[float] = []

        def at() -> float:
            if not when:
                when.append(float(stamp()))
            return when[0]

        clock, ot = st.clock, int(bool(st.overtime))
        if name == "UpdateState":
            self._update(data, now_s, key, at, clock, ot)
        elif name == "BallHit" and st.live():
            ball = _obj(data.get("Ball"))
            x, y, z = _loc(ball.get("Location"))
            for seq, p in enumerate(data.get("Players") or []):
                pid, pname, team = self._who(p)
                if pname is not None:
                    self._add("live_hits", (key, at(), seq, clock, ot, pid, pname, team, _num(ball.get("PreHitSpeed")),
                                            _num(ball.get("PostHitSpeed")), x, y, z))
        elif name == "GoalScored" and real_goal(data):
            scorer, assister = self._who(data.get("Scorer")), self._who(data.get("Assister"))
            last = _obj(data.get("BallLastTouch"))
            toucher = self._who(last.get("Player"))
            self._add("live_goals", (key, at(), clock, ot, *scorer, *assister[:2], *toucher, _num(last.get("Speed")),
                                     _num(data.get("GoalSpeed")), _num(data.get("GoalTime")),
                                     *_loc(data.get("ImpactLocation"))))
        elif name == "CrossbarHit" and st.live():
            last = _obj(data.get("BallLastTouch"))
            self._add("live_crossbars", (key, at(), clock, ot, _num(data.get("BallSpeed")),
                                         _num(data.get("ImpactForce")), *self._who(last.get("Player")),
                                         _num(last.get("Speed")), *_loc(data.get("BallLocation"))))
        elif name == "StatfeedEvent":
            label = data.get("Type")
            self._add("live_statfeed", (key, at(), clock, ot, str(data.get("EventName") or ""),
                                        None if label is None else str(label), *self._who(data.get("MainTarget")),
                                        *self._who(data.get("SecondaryTarget"))))

    def _update(self, data: dict, now_s: float, key: str, at, clock, ot: int) -> None:
        _, primary_to_player_id, _ = _live()
        st = self.state
        players = [p for p in data.get("Players") or [] if isinstance(p, dict)]
        for p in players:
            if p.get("PrimaryId") and p.get("Name"):
                self._ids[(p["Name"], _team(p.get("TeamNum")))] = primary_to_player_id(p["PrimaryId"])
        if st.game_replay:
            return  # a goal replay shows replay cars and ball; the scoreboard does not move in it
        for p in players:
            if not p.get("PrimaryId"):
                continue
            pid = primary_to_player_id(p["PrimaryId"])
            line = tuple(int(v) if (v := _num(p.get(k))) is not None else None for k in SCORE_KEYS)
            if self._last_score.get(pid) != line:
                self._last_score[pid] = line
                self._add("live_scoreboard", (key, at(), clock, ot, pid, str(p.get("Name") or ""),
                                              _team(p.get("TeamNum")), *line))
        if not st.live():
            return
        game = _obj(data.get("Game"))
        ball = _obj(game.get("Ball"))
        speed = _num(ball.get("Speed"))
        if speed is not None and (self._last_ball is None or now_s < self._last_ball
                                  or now_s - self._last_ball >= BALL_GAP_S):
            self._last_ball = now_s
            self._add("live_ball", (key, at(), clock, ot, speed, _team(ball.get("TeamNum"))))
        if self._last_car is not None and 0 <= now_s - self._last_car < CAR_GAP_S:
            return
        wrote = False
        for p in players:
            if not p.get("PrimaryId") or not any(k in p for k in ("Speed", "bHasCar", "Boost")):
                continue  # no car state for this player (opponents in ranked play)
            attacker = _obj(p.get("Attacker"))
            self._add("live_cars", (key, at(), clock, ot, primary_to_player_id(p["PrimaryId"]),
                                    str(p.get("Name") or ""), _team(p.get("TeamNum")), _num(p.get("Speed")),
                                    int(_num(p.get("Boost")) or 0), *(int(p.get(k) is True) for k in CAR_FLAGS),
                                    attacker.get("Name") or None, _team(attacker.get("TeamNum"))))
            wrote = True
        if wrote:
            self._last_car = now_s


def insert_batch(con: sqlite3.Connection, batch: dict[str, list[tuple]]) -> None:
    """Insert one batch of rows (table -> rows in COLUMNS order). A row whose key is stored already is skipped
    (INSERT OR IGNORE on the primary key), so a retried batch never writes a row twice. No commit."""
    for table, rows in batch.items():
        if rows:
            cols = COLUMNS[table]
            con.executemany(f"INSERT OR IGNORE INTO {table} ({', '.join(cols)}) "
                            f"VALUES ({', '.join('?' * len(cols))})", rows)


def _read(con: sqlite3.Connection, table: str, match_guid) -> list[dict]:
    from backpost.db import _epoch
    key = str(match_guid or "").replace("-", "").upper()
    cols = COLUMNS[table]
    out = []
    for row in con.execute(f"SELECT {', '.join(cols)} FROM {table} WHERE match_key = ? "
                           f"ORDER BY {_ORDER.get(table, 'received_at')}", (key,)):
        item = dict(zip(cols, row))
        item["received_at"] = _epoch(item["received_at"])
        item["overtime"] = bool(item["overtime"])
        out.append(item)
    return out


def scoreboard(con: sqlite3.Connection, match_guid) -> list[dict]:
    """Every player's scoreboard readings of the match, oldest first: one dict per change (columns of
    live_scoreboard; player is the 'Epic:<hex>' id form)."""
    return _read(con, "live_scoreboard", match_guid)
