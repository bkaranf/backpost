"""Replay stats by the replay site's rules (stat_values source 'site_aligned', under the site's key names).

Our 'subtr' rows keep the parser's own rules; these rows sit beside them so a player's numbers can be set against
the site's rank-band baselines (bands.db player_rows carry the same keys). The rules were reverse-engineered on
sample replays and measured again later:

- Window: every frame where the player's car exists. Kickoff countdown and post-goal frames count; a frame whose
  step to the next frame is longer than GAP_S (the goal replay, cut out of the frame clock) does not; the DEMO_S
  seconds after the player is demolished do not.
- Play time: the window clock less the countdown frames (replicated countdown value above 0): the site's play_duration.
- Thirds at |y| = THIRD_Y (5120 / 3), halves at y = 0, both in the player's own direction of attack.
- Behind / in front of the ball: two states by y (the ball at its last known place).
- Speed bands: slow below BOOST_SPEED, supersonic from SUPERSONIC. Average speed = distance / play-window time.
- Height: ground up to GROUND_Z, high air from HIGH_AIR_Z, low air between.
- Distance to the ball and to team-mates: the play window (the window less the countdown); possession = the team of the
  last touch.
- Most back / most forward / closest / farthest: against the living team-mates, play window; their percents
  over the play time.
- Other percents over the player's window total.

Left out on purpose (the 'subtr' rows stay the only value): boost level and its bands, full / zero boost time, pad
counts and amounts, per-minute boost, boost used while supersonic, aerial hits, goals against while last defender.
Each was measured and none reproduced the site within its agree threshold.
"""
from __future__ import annotations

import bisect
import math
import sqlite3
import time
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path

from backpost import stats_store
from backpost.logutil import warn

SOURCE = "site_aligned"
ALIGN_VERSION = 1
GAP_S = 0.2           # s; a frame step longer than this is a cut in the clock (goal replay): out of every window
DEMO_S = 3.0          # s out after a demolition of the player
THIRD_Y = 5120.0 / 3  # uu; the site's thirds
GROUND_Z = 20.0       # uu; on the ground up to this height
HIGH_AIR_Z = 840.0    # uu; high air from this height
BOOST_SPEED = 1410.0  # uu/s; slow below
SUPERSONIC = 2200.0   # uu/s
MAX_SPEED = 2300.0    # uu/s; avg_speed_percentage = avg speed / this
PLAY_KEY = "play_duration"  # the match row: the site's top-level play_duration (s)

_ZONES = (("defensive_third", "def3"), ("neutral_third", "neu3"), ("offensive_third", "off3"),
          ("defensive_half", "defh"), ("offensive_half", "offh"), ("behind_ball", "behind"), ("infront_ball", "front"))
_ROLES = (("most_back", "back"), ("most_forward", "fwd"), ("closest_to_ball", "close"),
          ("farthest_from_ball", "far"))
_MOVES = (("slow_speed", "slow"), ("boost_speed", "boostspd"), ("supersonic_speed", "ss"), ("ground", "ground"),
          ("low_air", "low"), ("high_air", "high"))


def source_version() -> str:
    """'site-aligned <rules version>; subtr-actor-py <version>' (a new rule or parser makes the old rows stale)."""
    from importlib import metadata
    parser = next((d.version for d in metadata.distributions(name="subtr-actor-py")), "unknown")
    return f"site-aligned {ALIGN_VERSION}; subtr-actor-py {parser}"


def _pid(raw) -> str:
    from backpost.replay import remote_id_str
    return remote_id_str(raw)


def countdown_frames(meta: list) -> list[bool]:
    """True for the kickoff-countdown frames: a replicated countdown value above 0."""
    return [(m.get("replicated_game_state_time_remaining") or 0) > 0 for m in meta]


def _car(frame):
    """(is_team_0, x, y, z, speed) of one player frame; None for an empty frame."""
    if not isinstance(frame, dict):
        return None
    data = frame.get("Data")
    if not isinstance(data, dict):
        return None
    rb = data.get("rigid_body") or {}
    loc = rb.get("location")
    if not loc:
        return None
    vel = rb.get("linear_velocity") or {"x": 0.0, "y": 0.0, "z": 0.0}
    return (bool(data.get("is_team_0")), float(loc["x"]), float(loc["y"]), float(loc["z"]),
            math.sqrt(vel["x"] ** 2 + vel["y"] ** 2 + vel["z"] ** 2))


def _ball(fd: dict, n: int) -> list:
    out, last = [], None
    for f in ((fd.get("ball_data") or {}).get("frames") or [])[:n]:
        data = f.get("Data") if isinstance(f, dict) else None
        loc = (data.get("rigid_body") or {}).get("location") if isinstance(data, dict) else None
        if loc:
            last = (float(loc["x"]), float(loc["y"]), float(loc["z"]))
        out.append(last)
    return out + [last] * (n - len(out))


def _cars(frames: dict, times: list, n: int) -> dict[str, list]:
    """{player id: [car or None per frame]}; frames inside DEMO_S after a demolition of the player are None."""
    demos = defaultdict(list)
    for d in frames.get("demolish_infos") or []:
        demos[_pid(d.get("victim"))].append(float(d["time"]))
    out = {}
    for raw, body in frames["frame_data"].get("players") or []:
        seq = [_car(f) for f in (body.get("frames") or [])[:n]]
        seq += [None] * (n - len(seq))
        pid = _pid(raw)
        gone = demos.get(pid)
        if gone:
            seq = [None if c is not None and any(t <= times[i] < t + DEMO_S for t in gone) else c
                   for i, c in enumerate(seq)]
        if any(c is not None for c in seq):
            out[pid] = seq
    return out


def compute(frames: dict) -> tuple[dict[str, dict[str, float]], float]:
    """({player id: {site key: value}}, play seconds) from the frames dict of
    replay.load_frames. Pure: reads the frames, writes nothing."""
    fd = frames["frame_data"]
    meta = fd["metadata_frames"]
    n = len(meta)
    times = [float(m["time"]) for m in meta]
    countdown = countdown_frames(meta)
    step = [times[i + 1] - times[i] if i + 1 < n else 0.0 for i in range(n)]
    live = [0.0 < step[i] <= GAP_S for i in range(n)]
    ball = _ball(fd, n)
    touches = sorted((float(t["time"]), bool(t["team_is_team_0"])) for t in frames.get("touch_events") or []
                     if t.get("team_is_team_0") is not None)
    touch_times = [t for t, _ in touches]
    cars = _cars(frames, times, n)
    acc = {pid: defaultdict(float) for pid in cars}
    play = 0.0
    for i in range(n):
        if not live[i]:
            continue
        dt = step[i]
        in_play = not countdown[i]
        play += dt if in_play else 0.0
        b = ball[i]
        j = bisect.bisect_right(touch_times, times[i]) - 1
        last_team = touches[j][1] if j >= 0 else None
        alive = {pid: seq[i] for pid, seq in cars.items() if seq[i] is not None}
        for pid, c in alive.items():
            a = acc[pid]
            team0, x, y, z, speed = c
            ny = y if team0 else -y
            a["total"] += dt
            a["def3" if ny < -THIRD_Y else "off3" if ny > THIRD_Y else "neu3"] += dt
            a["defh" if ny < 0 else "offh"] += dt
            a["slow" if speed < BOOST_SPEED else "boostspd" if speed < SUPERSONIC else "ss"] += dt
            a["ground" if z <= GROUND_Z else "high" if z >= HIGH_AIR_Z else "low"] += dt
            a["distance"] += speed * dt
            if b is not None:
                a["behind" if ny < (b[1] if team0 else -b[1]) else "front"] += dt
            if not in_play:
                continue
            a["play"] += dt
            mates = [m for p, m in alive.items() if p != pid and m[0] == team0]
            for m in mates:
                a["mates_d"] += math.dist((x, y, z), m[1:4]) * dt
                a["mates_t"] += dt
            if b is None:
                continue
            dist = math.dist((x, y, z), b)
            a["dist_t"] += dt
            a["dist"] += dist * dt
            if last_team is not None:
                own = "p" if last_team == team0 else "n"
                a["dist_t" + own] += dt
                a["dist_" + own] += dist * dt
            if mates:
                ys = [m[2] if team0 else -m[2] for m in mates]
                ds = [math.dist(m[1:4], b) for m in mates]
                a["back"] += dt if ny < min(ys) else 0.0
                a["fwd"] += dt if ny > max(ys) else 0.0
                a["close"] += dt if dist < min(ds) else 0.0
                a["far"] += dt if dist > max(ds) else 0.0
    return {pid: s for pid, a in acc.items() if (s := _stats(a, play))}, play


def _stats(a: dict, play: float) -> dict[str, float]:
    total = a["total"]
    if total <= 0:
        return {}
    s: dict[str, float] = {}
    for name, k in _ZONES:
        s[f"positioning.time_{name}"] = a[k]
        s[f"positioning.percent_{name}"] = 100.0 * a[k] / total
    if a["mates_t"] > 0:
        for name, k in _ROLES:
            s[f"positioning.time_{name}"] = a[k]
            if play > 0:
                s[f"positioning.percent_{name}"] = 100.0 * a[k] / play
    for key, num, den in (("avg_distance_to_ball", "dist", "dist_t"),
                          ("avg_distance_to_ball_possession", "dist_p", "dist_tp"),
                          ("avg_distance_to_ball_no_possession", "dist_n", "dist_tn"),
                          ("avg_distance_to_mates", "mates_d", "mates_t")):
        if a[den] > 0:
            s[f"positioning.{key}"] = a[num] / a[den]
    for name, k in _MOVES:
        s[f"movement.time_{name}"] = a[k]
        s[f"movement.percent_{name}"] = 100.0 * a[k] / total
    s["movement.total_distance"] = a["distance"]
    if a["play"] > 0:
        s["movement.avg_speed"] = a["distance"] / a["play"]
        s["movement.avg_speed_percentage"] = 100.0 * a["distance"] / a["play"] / MAX_SPEED
    return s


def _roster(frames: dict) -> dict[str, str]:
    meta = frames.get("meta") or {}
    return {_pid(e.get("remote_id")): str(e.get("name", "")) for part in ("team_zero", "team_one")
            for e in meta.get(part) or [] if isinstance(e, dict)}


def rows(frames: dict, owner_id: str | None) -> list[dict]:
    """Rows for stats_store.write_stats: one per (player, site key), plus the match row PLAY_KEY."""
    stats, play = compute(frames)
    names = _roster(frames)
    out: list[dict] = []
    for pid, s in sorted(stats.items()):
        team = _team(frames, pid)
        for key, value in sorted(s.items()):
            out.append({"player": pid, "key": key, "value": value, "name": names.get(pid),
                        "team": None if team is None else (0 if team else 1), "is_owner": pid == owner_id})
    if play > 0:
        out.append({"player": stats_store.MATCH_PLAYER, "key": PLAY_KEY, "value": play})
    return out


def _team(frames: dict, pid: str) -> bool | None:
    """is_team_0 of the player's first car frame; None when the player has none."""
    for raw, body in frames["frame_data"].get("players") or []:
        if _pid(raw) == pid:
            return next((c[0] for c in map(_car, body.get("frames") or []) if c is not None), None)
    return None


# ---------- writing ----------

def write_for_game(con: sqlite3.Connection, game_id: int, frames: dict, stat_rows: list[dict] | None = None) -> int:
    """Replace the game's 'site_aligned' rows from `frames`, or with `stat_rows` when the caller has them (no commit).
    0 for no games row or no match key."""
    row = con.execute("SELECT player_id, played_at FROM games WHERE id = ?", (int(game_id),)).fetchone()
    key = stats_store.match_key_for_game(con, game_id)
    if row is None or not key:
        return 0
    if stat_rows is None:
        stat_rows = rows(frames, row[0])
    return stats_store.write_stats(con, key, stat_rows, SOURCE, source_version(),
                                   played_at=row[1], roster_game_id=game_id)


def store(con: sqlite3.Connection, game_id: int, frames: dict) -> bool:
    """Pipeline time: the game's 'site_aligned' rows from the frames in hand, then commit. Never raises; a failure
    rolls back only this write and prints one line (the backfill fills the game later)."""
    t0 = time.perf_counter()
    try:
        written = write_for_game(con, game_id, frames)
        con.commit()
    except Exception as exc:
        try:
            con.rollback()
        except sqlite3.Error as err:
            warn("site_stats", err, "rollback")
        print(f"site-aligned stats: game {game_id} not stored: {type(exc).__name__}: {exc}", flush=True)
        return False
    print(f"TIMING site_aligned {game_id} rows={written} s={time.perf_counter() - t0:.2f}", flush=True)
    return True


def has_current(con: sqlite3.Connection, game_id: int) -> bool:
    """True when the game's account has current 'site_aligned' rows."""
    return stats_store.has_current_for_game(con, game_id, SOURCE, source_version())


# ---------- the backfill (tools/subtr_backfill.py --what aligned) ----------

def _backfill_game(con: sqlite3.Connection, game_id: int, path: str, load: Callable) -> int:
    """Read, check and write one game (no commit). A function of its own, so the frames of one replay (hundreds of MB)
    are gone before the next one loads."""
    from backpost import backfill as stored_games
    frames = load(path)
    stored_games.check_stored_match(stored_games.stored_match(con, game_id),
                                    *stored_games.match_identity(frames.get("meta")))
    return write_for_game(con, game_id, frames)


def backfill(con: sqlite3.Connection, *, limit: int | None = None, dry_run: bool = False,
             rl_up: Callable[[], bool], loader: Callable | None = None, out=print) -> dict:
    """Write the 'site_aligned' rows of every stored game whose account lacks current rows,
    oldest game first, one commit per game (resumable). `limit` caps the games parsed; `dry_run` lists them and
    parses nothing. Rocket League up (or unknown) before a game stops the run. Returns {todo, done, rows, current,
    missing, failed, stopped, seconds}. A file not shown to hold the stored match counts as failed."""
    from backpost import replay
    load = loader or replay.load_frames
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
    out(f"site-aligned backfill: {len(games)} games, {current} current, {missing} without a replay file, "
        f"{len(todo)} to parse{' (dry run)' if dry_run else ''}")
    t0 = time.perf_counter()
    for i, (game_id, path) in enumerate(todo, 1):
        if dry_run:
            out(f"[{i}/{len(todo)}] game {game_id}: {Path(path).name}")
            continue
        if rl_up():
            out("site-aligned backfill: Rocket League is running: stopped")
            result["stopped"] = True
            break
        mark = time.perf_counter()
        try:
            written = _backfill_game(con, game_id, path, load)
            con.commit()
        except Exception as exc:
            con.rollback()
            result["failed"] += 1
            out(f"[{i}/{len(todo)}] game {game_id}: failed: {type(exc).__name__}: {exc}")
            continue
        result["done"] += 1
        result["rows"] += written
        out(f"[{i}/{len(todo)}] game {game_id}: {written} rows, {time.perf_counter() - mark:.1f} s")
    result["seconds"] = time.perf_counter() - t0
    if not dry_run:
        out(f"site-aligned backfill: {result['done']} games, {result['rows']} rows, {result['failed']} failed, "
            f"{result['seconds']:.0f} s{', stopped' if result['stopped'] else ''}")
    return result
