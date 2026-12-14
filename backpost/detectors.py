"""Own detectors from the replay frames, after the game: kickoff types and turnovers.

The logic of carball (SaltieRL, Apache 2.0) was read as a reference only; this is own code, with own definitions.

Kickoffs. A kickoff starts at the first frame of the active game state after a countdown frame, with the ball at
rest at the centre (|x|, |y| <= CENTRE_UU, no linear velocity). It ends at its first touch (backpost.touches.detect),
or after KICKOFF_MAX_S with no touch (then it has no first touch). Per kickoff and player: the spawn slot (from the
start position, left/right as seen by the player facing the opponent goal), one type (go_to_ball, cheat, take_boost,
defend, afk, other), first_touch, boost used (percent), and per team the outcome (ball y OUTCOME_S after the first
touch, sign-normalised: over OUTCOME_NEUTRAL_UU = won, under minus that = lost, else neutral; a goal before then
decides it) and a goal within GOAL_WINDOW_S of the first touch, for or against.

Turnovers. On the ordered touches of one kickoff period (kickoff start to the next goal), a touch by P is a
turnover when the next two touches are both by the opposing team (a single opposing touch that P's team answers is
a challenge). The winner is the player of the first of those two touches. Touches within KICKOFF_TOUCH_S of a
kickoff's first touch (the 50/50) and within GOAL_RESET_S after a goal never start one. A touch with no player
(attribute) still counts for its team. Half: ball y at P's touch, sign-normalised (own half < 0).

Rows go to stat_values with source SOURCE, for every roster player.
"""
from __future__ import annotations

import math
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path

from backpost import stats_store, touches as touches_mod
from backpost.constants import BOOST_MAX_RAW
from backpost.metrics import _body, active_game_state
from backpost.replay import remote_id_str, roster

SOURCE = "backpost"
VERSION = 1
SOURCE_VERSION = f"backpost-detectors {VERSION}"

# ---------- thresholds (tuned on sample replays) ----------
CENTRE_UU = 50.0            # ball at the centre at kickoff start
KICKOFF_MAX_S = 10.0        # a kickoff with no touch by then has no first touch
SPAWN_TOL_UU = 150.0        # start position to a spawn point
CONTEST_S = 0.5             # a team's first touch this soon after the kickoff's first touch is its kicker's touch
BALL_NEAR_UU = 700.0        # go_to_ball: car centre to ball at the first touch
CHEAT_MIN_UU = 700.0        # cheat: car distance from the field centre at the first touch, lower bound
CHEAT_MAX_UU = 3400.0       # ... upper bound (brief 2800: left a gap to the defend line; 3 percent 'other')
ADVANCE_UU = 500.0          # cheat: the car closed at least this much on the ball from its start
DEFEND_Y_UU = 3400.0        # defend: own-side |y| at the first touch over this
GOAL_AREA_X_UU = 1200.0     # take_boost beats defend only when the car left the goal line area (|x| over this)
BIG_PAD_NEAR_UU = 500.0     # take_boost: path end this close to a big pad
BOOST_GRACE_S = 1.0         # take_boost: a big pad picked up this long after the first touch still counts (a back
                            # car on its way to the corner pad at the touch: 'defend' 6.6 -> 2.4 percent)
AFK_UU = 100.0              # afk: the car never got further than this from its start
OUTCOME_S = 2.0             # outcome: ball y this long after the first touch
OUTCOME_NEUTRAL_UU = 300.0  # ... within this of the centre line: neutral
GOAL_WINDOW_S = 10.0        # kickoff goal: a goal this soon after the first touch
GOAL_RESET_S = 1.0          # touches this soon after a goal never start a turnover
KICKOFF_TOUCH_S = 0.5       # touches this soon after a kickoff's first touch (the 50/50) never start a turnover

SPAWNS = {  # (|x|, |y|) of each spawn point on its own side
    "diagonal": (2048.0, 2560.0),
    "off_centre": (256.0, 3840.0),
    "far_back": (0.0, 4608.0),
}
TYPES = ("go_to_ball", "cheat", "take_boost", "defend", "afk", "other")


def _dist2(a, b) -> float:
    return math.hypot(a["x"] - b["x"], a["y"] - b["y"])


def _dist3(a, b) -> float:
    return math.sqrt(sum((a[k] - b[k]) ** 2 for k in "xyz"))


def _loc(frames_list, i):
    b = _body(frames_list[i]) if 0 <= i < len(frames_list) else None
    return b.get("location") if b else None


def _boost(frames_list, i) -> float | None:
    f = frames_list[i] if 0 <= i < len(frames_list) else None
    if not isinstance(f, dict):
        return None
    raw = (f.get("Data") or {}).get("boost_amount")
    return None if raw is None else float(raw) * 100.0 / BOOST_MAX_RAW


class _Match:
    """The frame data one detector run needs, read once."""

    def __init__(self, frames: dict):
        fd = frames["frame_data"]
        self.meta = fd["metadata_frames"]
        self.times = [m["time"] for m in self.meta]
        self.ball = fd["ball_data"]["frames"]
        self.cars = {remote_id_str(rid): (d or {}).get("frames") or [] for rid, d in fd["players"]}
        self.players = roster(frames["meta"])
        self.teams = {p.remote_id: p.team for p in self.players}
        self.goals = sorted((g["frame"], 0 if g.get("scoring_team_is_team_0") else 1)
                            for g in frames.get("goal_events") or [] if isinstance(g.get("frame"), int))
        pads = [p for p in frames.get("boost_pads") or [] if p.get("position")]
        self.big_pads = [p["position"] for p in pads if p.get("size") == "Big"]
        self.pads = pads
        self.raw_touches = sorted(  # (frame, time, team) of the replay's own touch_events with a known team
            (e["frame"], self.times[e["frame"]], 0 if e["team_is_team_0"] else 1)
            for e in frames.get("touch_events") or []
            if isinstance(e.get("frame"), int) and 0 <= e["frame"] < len(self.times)
            and e.get("team_is_team_0") is not None)
        self.pickups: list[tuple[int, str, bool]] = []  # (frame, player, big pad)
        for e in frames.get("boost_pad_events") or []:
            kind = e.get("kind")
            if not (isinstance(kind, dict) and "PickedUp" in kind) or not isinstance(e.get("frame"), int):
                continue
            rid = remote_id_str(e.get("player"))
            car = e.get("player_position") or _loc(self.cars.get(rid, []), e["frame"])
            big = False
            if car and pads:
                pad = min(pads, key=lambda p: _dist2(p["position"], car))
                big = pad.get("size") == "Big"
            self.pickups.append((e["frame"], rid, big))

    def frame_at(self, t: float, lo: int = 0) -> int:
        """The first frame at or after time t (searching from lo); the last frame when none."""
        i = max(0, lo)
        while i < len(self.times) - 1 and self.times[i] < t:
            i += 1
        return i


def attribute(m: _Match, touch_list: list[dict]) -> list[dict]:
    """The touches of a known team, in order; a touch with no player gets the nearest car of its team within
    BALL_NEAR_UU of the ball at its frame (touches.detect keeps a touch_event with no car within 300 uu: at a kickoff
    50/50 the first touch is often one of those), else keeps player None (it still counts for its team)."""
    out = []
    for t in touch_list:
        if t.get("team") not in (0, 1):
            continue
        if not t.get("player"):
            b = _loc(m.ball, t["frame"])
            best = None
            for rid, fs in m.cars.items():
                c = _loc(fs, t["frame"])
                if b is None or c is None or m.teams.get(rid) != t["team"]:
                    continue
                d = _dist3(c, b)
                if d <= BALL_NEAR_UU and (best is None or d < best[1]):
                    best = (rid, d)
            t = {**t, "player": best[0] if best else None}
        out.append(t)
    return out


def _sign(team: int) -> float:
    return 1.0 if team == 0 else -1.0  # team-relative y: own goal at negative y


def kickoff_starts(m: _Match, active) -> list[int]:
    """Frames where a kickoff starts: first active-state frame after a non-active one, ball resting at the centre."""
    states = [x.get("replicated_game_state_name") for x in m.meta]
    out = []
    for i in range(1, len(states)):
        if states[i] != active or states[i - 1] == active:
            continue
        b = _body(m.ball[i]) if i < len(m.ball) else None
        loc = b.get("location") if b else None
        if loc is None or abs(loc["x"]) > CENTRE_UU or abs(loc["y"]) > CENTRE_UU:
            continue
        if b.get("linear_velocity") is not None and math.hypot(*(b["linear_velocity"][k] for k in "xy")) > 1.0:
            continue
        out.append(i)
    return out


def spawn_slot(loc, team: int) -> str:
    """diagonal_left/right, off_centre_left/right, far_back or unknown; left as seen by the player facing the
    opponent goal. The field axes are left-handed (Unreal): blue faces +y and its left is +x; orange faces -y and
    its left is -x (sample replays: 'left goes' shows as diagonal_left go_to_ball in 98 percent of 2v2 kickoffs)."""
    if loc is None or _sign(team) * loc["y"] >= 0:
        return "unknown"
    ax, ay = abs(loc["x"]), abs(loc["y"])
    for name, (sx, sy) in SPAWNS.items():
        if abs(ax - sx) <= SPAWN_TOL_UU and abs(ay - sy) <= SPAWN_TOL_UU:
            if name == "far_back":
                return name
            return f"{name}_{'left' if _sign(team) * loc['x'] > 0 else 'right'}"
    return "unknown"


def _boost_used(cars_frames, lo: int, hi: int) -> float | None:
    """Boost spent from lo to hi: the sum of drops between consecutive known values (a pickup adds, never
    subtracts, so the start minus the end with the pickups added back)."""
    used, prev = 0.0, None
    for i in range(lo, hi + 1):
        b = _boost(cars_frames, i)
        if b is None:
            continue
        if prev is not None and b < prev:
            used += prev - b
        prev = b
    return used if prev is not None else None


def classify(start, end, ball, team: int, toucher: bool, took_big: bool, max_move: float,
             big_pads=()) -> str:
    """One kickoff type from the start and end (first touch) car positions, the ball position at the end, whether
    the player is its team's kicker (toucher), took a big pad before the end, its largest distance from start, and
    the big pad positions (a path that ends at an own-side big pad is take_boost: the pickup may not be logged)."""
    if start is None or end is None:
        return "other"
    if max_move < AFK_UU:
        return "afk"
    d_end = _dist3(end, ball) if ball is not None else None
    d_start = _dist3(start, ball) if ball is not None else None
    if toucher or (d_end is not None and d_end <= BALL_NEAR_UU and d_start is not None and d_end < d_start):
        return "go_to_ball"
    rel_y = _sign(team) * end["y"]
    near_big = rel_y < 0 and any(_dist2(end, p) <= BIG_PAD_NEAR_UU for p in big_pads)
    defend = rel_y < -DEFEND_Y_UU
    boost = took_big or near_big
    if boost and defend:
        return "take_boost" if abs(end["x"]) > GOAL_AREA_X_UU else "defend"
    if boost:
        return "take_boost"
    if defend:
        return "defend"
    centre = math.hypot(end["x"], end["y"])
    if (rel_y <= 0 and CHEAT_MIN_UU <= centre <= CHEAT_MAX_UU and d_start is not None and d_end is not None
            and d_start - d_end >= ADVANCE_UU):
        return "cheat"
    return "other"


def _goal_after(m: _Match, lo: int, t_hi: float):
    """(frame, scoring team) of the first goal at or after frame lo with time <= t_hi, or None."""
    for f, team in m.goals:
        if f >= lo and f < len(m.times) and m.times[f] <= t_hi:
            return f, team
        if f >= lo:
            return None
    return None


def _raw_first(m: _Match, start: int, first: dict, touch_list: list[dict]) -> dict:
    """The kickoff's first touch, checked against the replay's own touch_events: touches.detect merges a
    touch_event into its team's impulse touch up to 0.25 s later and keeps the impulse frame (at a 50/50 the ball
    has no velocity before the touch, so the impulse shows one or two frames late). When an earlier touch_event of
    the other team lies in [start, first], that team touched first: its frame and time, and the player of that
    team's touch within CONTEST_S of it in the attributed list."""
    raw = next((e for e in m.raw_touches if start <= e[0] < first["frame"]), None)
    if raw is None or raw[2] == first["team"]:
        return first
    frame, time_s, team = raw
    mate = next((t for t in touch_list if t["team"] == team and 0 <= t["time"] - time_s <= CONTEST_S), None)
    return {**(mate or {}), "player": mate["player"] if mate else None, "team": team, "frame": frame, "time": time_s}


def kickoffs(frames: dict, touch_list: list[dict] | None = None, m: _Match | None = None) -> list[dict]:
    """Every kickoff: {frame, time, end_frame, first_touch: {player, team, frame, time} | None, time_to_first_touch_s,
    outcome {team: won|lost|neutral|None}, goal_team (scoring team within GOAL_WINDOW_S or None),
    players: {id: {slot, type, first_touch, boost_used, team}}}."""
    m = m or _Match(frames)
    active = active_game_state(frames)
    if active is None:
        return []
    touch_list = attribute(m, touches_mod.detect(frames)) if touch_list is None else touch_list
    starts = kickoff_starts(m, active)
    out = []
    for n, s in enumerate(starts):
        t0 = m.times[s]
        nxt = starts[n + 1] if n + 1 < len(starts) else len(m.times)
        first = next((t for t in touch_list if s <= t["frame"] < nxt and t.get("team") in (0, 1)
                      and t["time"] - t0 <= KICKOFF_MAX_S), None)
        if first:
            first = _raw_first(m, s, first, touch_list)
        end = first["frame"] if first else min(m.frame_at(t0 + KICKOFF_MAX_S, s), nxt - 1)
        ball_end = _loc(m.ball, end)
        kickers = {}
        if first:
            for t in touch_list:
                if t["frame"] < first["frame"] or t["time"] - first["time"] > CONTEST_S:
                    continue
                if t.get("player") and t.get("team") in (0, 1) and t["team"] not in kickers:
                    kickers[t["team"]] = t["player"]
        boost_end = m.frame_at(m.times[end] + BOOST_GRACE_S, end) if first else end
        rows = {}
        for p in m.players:
            cf = m.cars.get(p.remote_id, [])
            start = _loc(cf, s)
            end_loc = _loc(cf, end)
            locs = [loc for i in range(s, end + 1) if (loc := _loc(cf, i)) is not None]
            max_move = max((_dist2(start, loc) for loc in locs), default=0.0) if start else 0.0
            took_big = any(s <= f <= boost_end and rid == p.remote_id and big for f, rid, big in m.pickups)
            kind = classify(start, end_loc, ball_end, p.team, kickers.get(p.team) == p.remote_id, took_big, max_move,
                            m.big_pads)
            rows[p.remote_id] = {"team": p.team, "slot": spawn_slot(start, p.team), "type": kind,
                                 "first_touch": bool(first and first["player"] == p.remote_id),
                                 "boost_used": _boost_used(cf, s, end), "took_big": took_big,
                                 "max_move": round(max_move, 1),
                                 "end": None if end_loc is None else {k: round(end_loc[k]) for k in "xyz"},
                                 "ball_dist": None if end_loc is None or ball_end is None
                                 else round(_dist3(end_loc, ball_end))}
        outcome: dict[int, str | None] = {0: None, 1: None}
        goal_team = None
        if first:
            goal = _goal_after(m, first["frame"], first["time"] + GOAL_WINDOW_S)
            goal_team = goal[1] if goal else None
            early = _goal_after(m, first["frame"], first["time"] + OUTCOME_S)
            if early:
                for team in (0, 1):
                    outcome[team] = "won" if early[1] == team else "lost"
            else:
                bl = _loc(m.ball, m.frame_at(first["time"] + OUTCOME_S, first["frame"]))
                for team in (0, 1):
                    if bl is None:
                        continue
                    y = _sign(team) * bl["y"]
                    outcome[team] = "won" if y > OUTCOME_NEUTRAL_UU else "lost" if y < -OUTCOME_NEUTRAL_UU else "neutral"
        out.append({"frame": s, "time": t0, "end_frame": end,
                    "first_touch": None if not first else {k: first[k] for k in ("player", "team", "frame", "time")},
                    "time_to_first_touch_s": None if not first else first["time"] - t0,
                    "outcome": outcome, "goal_team": goal_team, "players": rows})
    return out


def turnovers(frames: dict, touch_list: list[dict] | None = None, kicks: list[dict] | None = None,
              m: _Match | None = None) -> list[dict]:
    """Every turnover: {frame, time, player, team, winner, half ('own' | 'their' | None), ball_y}."""
    m = m or _Match(frames)
    touch_list = attribute(m, touches_mod.detect(frames)) if touch_list is None else touch_list
    kicks = kickoffs(frames, touch_list, m) if kicks is None else kicks
    goal_frames = [f for f, _ in m.goals]
    bounds = [k["frame"] for k in kicks]
    first_times = [k["first_touch"]["time"] for k in kicks if k["first_touch"]]
    usable = [t for t in touch_list if t.get("team") in (0, 1)]  # a touch with no player still counts for its team

    def period(frame):
        """(kickoff start, goal end) period index of a frame, or None outside play (after a goal, before the next)."""
        start = max((b for b in bounds if b <= frame), default=None)
        if start is None:
            return None
        if any(start <= g < frame for g in goal_frames):
            return None
        return start

    out = []
    for i, t in enumerate(usable):
        p0 = period(t["frame"])
        if p0 is None or not t.get("player"):
            continue
        if any(0 <= t["time"] - ft <= KICKOFF_TOUCH_S for ft in first_times):
            continue  # the kickoff's first touch and the 50/50 touches right after it
        if any(0 <= t["time"] - m.times[g] <= GOAL_RESET_S for g in goal_frames if g < len(m.times)):
            continue
        if i + 2 >= len(usable):
            continue
        a, b = usable[i + 1], usable[i + 2]
        if period(a["frame"]) != p0 or period(b["frame"]) != p0:
            continue
        if a["team"] == t["team"] or b["team"] == t["team"]:
            continue
        bl = _loc(m.ball, t["frame"])
        y = None if bl is None else _sign(t["team"]) * bl["y"]
        half = None if y is None or y == 0 else ("own" if y < 0 else "their")
        out.append({"frame": t["frame"], "time": t["time"], "player": t["player"], "team": t["team"],
                    "winner": a["player"], "half": half, "ball_y": y})
    return out


def detect(frames: dict, *, detected_touches=None) -> dict:
    """{kickoffs, turnovers, touches} of one replay's frames."""
    m = _Match(frames)
    raw = touches_mod.detect(frames) if detected_touches is None else detected_touches
    touch_list = attribute(m, raw)
    kicks = kickoffs(frames, touch_list, m)
    return {"kickoffs": kicks, "turnovers": turnovers(frames, touch_list, kicks, m), "touches": touch_list}


def player_stats(result: dict, players) -> dict[str, dict[str, float]]:
    """{player id: {key: value}} of the match stats for every roster player (a mean with no data is left out)."""
    out: dict[str, dict[str, float]] = {}
    for p in players:
        rid = p.remote_id
        rows = [(k, k["players"][rid]) for k in result["kickoffs"] if rid in k["players"]]
        s: dict[str, float] = {"kickoff.count": float(len(rows))}
        for t in TYPES:
            s[f"kickoff.{t}"] = float(sum(1 for _, r in rows if r["type"] == t))
        firsts = sum(1 for _, r in rows if r["first_touch"])
        s["kickoff.first_touches"] = float(firsts)
        if rows:
            s["kickoff.first_touch_pct"] = 100.0 * firsts / len(rows)
        times = [k["time_to_first_touch_s"] for k, _ in rows if k["time_to_first_touch_s"] is not None]
        if times:
            s["kickoff.time_to_first_touch_mean_s"] = sum(times) / len(times)
        boost = [r["boost_used"] for _, r in rows if r["boost_used"] is not None]
        if boost:
            s["kickoff.boost_used_mean"] = sum(boost) / len(boost)
        for res in ("won", "lost", "neutral"):
            s[f"kickoff.{res}"] = float(sum(1 for k, _ in rows if k["outcome"].get(p.team) == res))
        s["kickoff.goals_for"] = float(sum(1 for k, _ in rows if k["goal_team"] == p.team))
        s["kickoff.goals_against"] = float(sum(1 for k, _ in rows if k["goal_team"] is not None
                                               and k["goal_team"] != p.team))
        mine = [t for t in result["turnovers"] if t["player"] == rid]
        s["turnover.count"] = float(len(mine))
        s["turnover.own_half"] = float(sum(1 for t in mine if t["half"] == "own"))
        s["turnover.their_half"] = float(sum(1 for t in mine if t["half"] == "their"))
        s["turnover.won"] = float(sum(1 for t in result["turnovers"] if t["winner"] == rid))
        out[rid] = s
    return out


def rows_for(frames: dict, owner_id: str, *, detected_touches=None) -> list[dict]:
    """The stat_values rows (stats_store.write_stats form) of one replay's frames."""
    players = roster(frames["meta"])
    stats = player_stats(detect(frames, detected_touches=detected_touches), players)
    rows = []
    for p in players:
        for key, value in stats[p.remote_id].items():
            rows.append({"player": p.remote_id, "key": key, "value": value, "name": p.name, "team": p.team,
                         "is_owner": p.remote_id == owner_id})
    return rows


def store(con: sqlite3.Connection, game_id: int, frames: dict, *, detected_touches=None) -> int:
    """Replace the game's match rows of SOURCE from its frames (write_stats' savepoint; no commit). 0 when the game
    has no match key."""
    row = con.execute("SELECT player_id, played_at FROM games WHERE id = ?", (game_id,)).fetchone()
    key = stats_store.match_key_for_game(con, game_id)
    if row is None or not key:
        return 0
    return stats_store.write_stats(con, key, rows_for(frames, row[0], detected_touches=detected_touches),
                                   SOURCE, SOURCE_VERSION, played_at=row[1])


def has_current(con: sqlite3.Connection, game_id: int) -> bool:
    """True when the game's match has SOURCE rows of the current SOURCE_VERSION."""
    key = stats_store.match_key_for_game(con, game_id)
    return bool(key) and con.execute(
        "SELECT 1 FROM stat_values WHERE match_key = ? AND source = ? AND source_version = ? LIMIT 1",
        (key, SOURCE, SOURCE_VERSION)).fetchone() is not None


def _load(path) -> dict:
    from backpost import replay
    return replay.load_frames(path)


def backfill(con: sqlite3.Connection, *, limit: int | None = None, dry_run: bool = False,
             rl_up: Callable[[], bool], loader: Callable[[str], dict] = _load, out=print) -> dict:
    """Write the SOURCE rows of every stored game whose match lacks rows of the current SOURCE_VERSION, oldest game
    first, one commit per game (resumable). `limit` caps the games parsed; `dry_run` lists them and parses nothing.
    Rocket League up (or unknown) before a game stops the run. The replay files are only read.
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
    out(f"detector backfill: {len(games)} games, {current} current, {missing} without a replay file, "
        f"{len(todo)} to parse{' (dry run)' if dry_run else ''}")
    t0 = time.perf_counter()
    for i, (game_id, path) in enumerate(todo, 1):
        if dry_run:
            out(f"[{i}/{len(todo)}] game {game_id}: {Path(path).name}")
            continue
        if rl_up():
            out("detector backfill: Rocket League is running: stopped")
            result["stopped"] = True
            break
        mark = time.perf_counter()
        try:
            rows = store(con, game_id, loader(path))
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
        out(f"detector backfill: {result['done']} games, {result['rows']} rows, {result['failed']} failed, "
            f"{result['seconds']:.0f} s{', stopped' if result['stopped'] else ''}")
    return result
