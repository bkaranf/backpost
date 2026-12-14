"""Ball touches from ball-velocity impulses attributed to the nearest closing car, with the replay's
touch_events as a cross-check (carball's method).

An impulse is a change of the ball's velocity by more than IMPULSE_UU_S between two consecutive in-play
frames. It is a touch when a car's centre is within CONTACT_UU of the ball at that frame or the frame
before, the car is closing on the ball before the impulse, and the velocity change points away from the
car (cosine with the car -> ball direction of at least ALIGN_MIN). With several such cars the best aligned
one touched. An impulse with no such car is a bounce (wall, floor, post, ceiling) and is dropped.

touch_events within EVENT_MERGE_S of an impulse touch of the same team merge into it (source "both").
The others are kept (source "event") when an impulse (touch or bounce) lies within EVENT_MERGE_S or some car
is within EVENT_RADIUS of the ball at their frame, and attributed as before: the named player, else the
nearest car of the touching team within EVENT_RADIUS of the ball. A touch_event with neither is dropped.
"""
from __future__ import annotations

import math

from backpost.metrics import _active_mask, _body, _tracked
from backpost.replay import remote_id_str, roster

IMPULSE_UU_S = 300.0   # ball velocity change between consecutive frames that counts as an impulse
CONTACT_UU = 220.0     # car centre to ball centre at the impulse frame or the frame before
CLOSING_MIN = 0.0      # car -> ball relative velocity along the car -> ball line before the impulse (uu/s)
ALIGN_MIN = 0.5        # cosine of the velocity change with the car -> ball direction
DUPLICATE_S = 0.1      # impulses by the same car this close together are one touch
EVENT_MERGE_S = 0.25   # a touch_event this close to an impulse touch of its team merges into it
EVENT_RADIUS = 300.0   # touch_event without a player: nearest car of the team within this distance;
                       # a touch_event with no impulse near it and no car at all within it is dropped


def _sub(a, b):
    return {k: a[k] - b[k] for k in "xyz"}


def _dot(a, b) -> float:
    return sum(a[k] * b[k] for k in "xyz")


def _norm(a) -> float:
    return math.sqrt(_dot(a, a))


def _ball_body(ball, i):
    b = _body(ball[i]) if 0 <= i < len(ball) else None
    return b if b is not None and b.get("location") and b.get("linear_velocity") else None


def _car_body(fs, i):
    return _body(fs[i]) if 0 <= i < len(fs) and _tracked(fs[i]) else None


def _impulse_touch(cars, ball, i):
    """(player, distance, alignment) of the car that caused the impulse between frames i-1 and i, or None."""
    b0, b1 = _ball_body(ball, i - 1), _ball_body(ball, i)
    dv = _sub(b1["linear_velocity"], b0["linear_velocity"])
    dv_n = _norm(dv)
    best = None
    for rid, fs in cars.items():
        c0, c1 = _car_body(fs, i - 1), _car_body(fs, i)
        if c0 is None or c1 is None:
            continue
        line = _sub(b0["location"], c0["location"])
        d = min(_norm(line), _norm(_sub(b1["location"], c1["location"])))
        line_n = _norm(line)
        if d > CONTACT_UU or line_n == 0.0:
            continue
        closing = _dot(_sub(c0["linear_velocity"], b0["linear_velocity"]), line) / line_n
        align = _dot(dv, line) / line_n / dv_n
        if closing <= CLOSING_MIN or align < ALIGN_MIN:
            continue
        if best is None or align > best[2]:
            best = (rid, d, align)
    return best


def _car_near(cars, ball, i) -> bool:
    """Some car's centre is within EVENT_RADIUS of the ball at frame i."""
    b = _ball_body(ball, i)
    if b is None:
        return False
    for fs in cars.values():
        c = _car_body(fs, i)
        if c is not None and _norm(_sub(c["location"], b["location"])) <= EVENT_RADIUS:
            return True
    return False


def _event_touch(e, cars, teams, ball, times):
    i = e["frame"]
    team0 = e.get("team_is_team_0")
    team = None if team0 is None else (0 if team0 else 1)
    who, best = None, None
    if e.get("player"):
        who = remote_id_str(e["player"])
    else:
        b = _ball_body(ball, i)
        for rid, fs in cars.items():
            c = _car_body(fs, i)
            if b is None or c is None or (team is not None and teams.get(rid) != team):
                continue
            d = _norm(_sub(c["location"], b["location"]))
            if d <= EVENT_RADIUS and (best is None or d < best):
                who, best = rid, d
    if team is None and who is not None:
        team = teams.get(who)
    t = times[i] if i < len(times) else e.get("time")
    return {"frame": i, "time": t, "player": who, "team": team, "source": "event",
            "distance": None if best is None else round(best, 1)}


def detect(frames: dict) -> list[dict]:
    """Touches in frame order: {"frame", "time", "player", "team", "source", "distance"}. `source` is
    "impulse", "event" or "both"; `distance` is the car centre to ball distance (None when unknown)."""
    fd = frames["frame_data"]
    times = [m["time"] for m in fd["metadata_frames"]]
    ball = fd["ball_data"]["frames"]
    cars = {remote_id_str(rid): (d or {}).get("frames") or [] for rid, d in fd["players"]}
    teams = {p.remote_id: p.team for p in roster(frames["meta"])}
    active = _active_mask(frames)

    out: list[dict] = []
    last: dict[str, dict] = {}
    impulses: list[float] = []  # times of all impulses, bounces included
    for i in range(1, min(len(ball), len(active))):
        if not (active[i] and active[i - 1]):
            continue
        b0, b1 = _ball_body(ball, i - 1), _ball_body(ball, i)
        if b0 is None or b1 is None or _norm(_sub(b1["linear_velocity"], b0["linear_velocity"])) <= IMPULSE_UU_S:
            continue
        impulses.append(times[i])
        hit = _impulse_touch(cars, ball, i)
        if hit is None:
            continue  # bounce: never attributed to a player
        rid, d, _ = hit
        prev = last.get(rid)
        if prev is not None and times[i] - prev["time"] <= DUPLICATE_S:
            continue
        t = {"frame": i, "time": times[i], "player": rid, "team": teams.get(rid), "source": "impulse",
             "distance": round(d, 1)}
        out.append(t)
        last[rid] = t

    for e in frames.get("touch_events") or []:
        if not isinstance(e.get("frame"), int) or e["frame"] < 0:
            continue
        ev = _event_touch(e, cars, teams, ball, times)
        if ev["time"] is None:
            continue
        near = [t for t in out if t["source"] != "event" and abs(t["time"] - ev["time"]) <= EVENT_MERGE_S
                and (ev["team"] is None or t["team"] == ev["team"])]
        if near:
            min(near, key=lambda t: abs(t["time"] - ev["time"]))["source"] = "both"
        elif any(abs(it - ev["time"]) <= EVENT_MERGE_S for it in impulses) or _car_near(cars, ball, ev["frame"]):
            out.append(ev)  # else no impulse and no car near the ball: a bogus event (sample2 frame 2425)
    out.sort(key=lambda t: t["frame"])
    return out
