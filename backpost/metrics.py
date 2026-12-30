"""The 15 per-player metrics from subtr-actor-py frame data.

Time bases (Ballchasing's, as measured):
- tracked frames: every frame where the player's car has a rigid body with a linear velocity, in any
  game state; tracked seconds sum the `time` deltas between consecutive tracked frames.
- in-play frames: tracked frames in the replay's active game state (ball in play or still asleep after
  a kickoff); the boost metrics and the average speed use them.
- play seconds: time spent in the active and the kickoff countdown states (the replay minus goal
  replays and the pre-game frame), up to the clock reaching zero unless the game goes to overtime.
"""
from __future__ import annotations

import math
from collections import Counter

from backpost.constants import BOOST_MAX_RAW, SUPERSONIC_SPEED
from backpost.replay import _winning_team, remote_id_str, roster

# Bump when metric definitions change.
METRICS_VERSION = 3

METRICS: tuple[str, ...] = (
    "goals", "shots", "saves", "assists", "score", "shooting_percentage",
    "bpm", "bcpm", "avg_amount", "percent_zero_boost", "amount_stolen",
    "avg_speed", "percent_supersonic_speed", "percent_behind_ball", "percent_defensive_half",
)

PAD_AMOUNT = {"Big": 100.0, "Small": 12.0}  # boost percent a pad gives (capped at 100)
RESPAWN_S = 3.5  # a demolished car is back on the field after 3.0 to 3.1 s
COUNTDOWN_MAX_SECONDS = 5.0  # longest single kickoff countdown span accepted


def active_game_state(frames: dict):
    """The replay's active `replicated_game_state_name` value (an index into its own name table).

    It is the state seen most often on frames whose `seconds_remaining` differs from the
    previous frame's (the clock only runs during active play). None when the clock never changes.
    """
    meta = frames["frame_data"]["metadata_frames"]
    counts = Counter(meta[i].get("replicated_game_state_name") for i in range(1, len(meta))
                     if meta[i].get("seconds_remaining") != meta[i - 1].get("seconds_remaining"))
    return counts.most_common(1)[0][0] if counts else None


def countdown_game_state(frames: dict):
    """The replay's kickoff countdown state, or None when the replay has no recognisable one.

    A state qualifies only when it is the state of the frame just before *every* active-state run
    (every kickoff), it is not the active state, and the clock (`seconds_remaining`) never changes
    while in it (frozen at kickoff), and no contiguous span of it lasts more than COUNTDOWN_MAX_SECONDS
    (real countdowns last about 4 s; this rejects a long pre-game state when there is one kickoff).
    """
    active = active_game_state(frames)
    if active is None:
        return None
    meta = frames["frame_data"]["metadata_frames"]
    states = [m.get("replicated_game_state_name") for m in meta]
    before = {states[i - 1] for i in range(1, len(states)) if states[i] == active and states[i - 1] != active}
    if len(before) != 1:
        return None
    (state,) = before
    if state is None:
        return None
    for i in range(1, len(meta)):
        if (states[i] == state and states[i - 1] == state
                and meta[i].get("seconds_remaining") != meta[i - 1].get("seconds_remaining")):
            return None
    start = None  # time the current span of `state` began
    for i, m in enumerate(meta):
        if states[i] == state:
            if start is None:
                start = m["time"]
            continue
        if start is not None:
            if m["time"] - start > COUNTDOWN_MAX_SECONDS:  # span ends at the next frame's time
                return None
            start = None
    if start is not None and meta[-1]["time"] - start > COUNTDOWN_MAX_SECONDS:
        return None
    return state


def _active_mask(frames: dict) -> list[bool]:
    """Active frame: active game state AND ball in play (ball rigid body has a linear velocity)."""
    ball = frames["frame_data"]["ball_data"]["frames"]
    state = active_game_state(frames)
    mask = []
    for i, m in enumerate(frames["frame_data"]["metadata_frames"]):
        body = _body(ball[i]) if i < len(ball) else None
        mask.append(state is not None and m.get("replicated_game_state_name") == state
                    and body is not None and body.get("linear_velocity") is not None)
    return mask


def active_seconds(frames: dict) -> float:
    """Sum of `time` deltas between adjacent frames that are both active (informational since rev 5)."""
    meta = frames["frame_data"]["metadata_frames"]
    active = _active_mask(frames)
    return float(sum(meta[i]["time"] - meta[i - 1]["time"]
                     for i in range(1, len(meta)) if active[i] and active[i - 1]))


def play_end(frames: dict) -> int:
    """Index of the first frame after play: the frame where the clock first reaches zero, unless a goal
    follows it or the clock counts up after 0:00 (overtime); otherwise the frame count."""
    meta = frames["frame_data"]["metadata_frames"]
    zero = next((i for i, m in enumerate(meta) if m.get("seconds_remaining") == 0), None)
    if zero is None or any((g.get("frame") or 0) > zero for g in frames.get("goal_events") or []):
        return len(meta)
    if any((m.get("seconds_remaining") or 0) > 0 for m in meta[zero + 1:]):
        return len(meta)
    return zero + 1


def play_seconds(frames: dict) -> float:
    """Ballchasing's "(mm:ss played)": time in the active and kickoff countdown states.

    Time after the clock first reaches zero is left out unless a goal follows it or the clock
    counts up after 0:00 (overtime).
    """
    meta = frames["frame_data"]["metadata_frames"]
    states = {active_game_state(frames), countdown_game_state(frames)} - {None}
    if not states:
        return 0.0
    end = play_end(frames)
    return float(sum(meta[i]["time"] - meta[i - 1]["time"] for i in range(1, end)
                     if meta[i - 1].get("replicated_game_state_name") in states))


def in_play_mask(frames: dict) -> list[bool]:
    """Per frame: in the active state and inside the play window of play_seconds. All False when the
    replay has no derivable active state (no frame is ever treated as active then)."""
    meta = frames["frame_data"]["metadata_frames"]
    active = active_game_state(frames)
    if active is None:
        return [False] * len(meta)
    end = play_end(frames) - 1  # same window as play_seconds
    return [i < end and m.get("replicated_game_state_name") == active for i, m in enumerate(meta)]


def _body(frame):
    """Rigid body of a player/ball frame, or None when absent (string frame or no body)."""
    if isinstance(frame, dict):
        return (frame.get("Data") or {}).get("rigid_body")
    return None


def _tracked(frame) -> bool:
    body = _body(frame)
    return body is not None and body.get("linear_velocity") is not None


def measured(frames: dict, player_id: str) -> bool:
    """True when the frames hold a time step in play with the player tracked at both ends and a ball position at its
    start. Missing frame data can produce zeros instead of an error. Require a measured interval before replacing stored
    values."""
    fd = frames["frame_data"]
    meta, ball, in_play = fd["metadata_frames"], fd["ball_data"]["frames"], in_play_mask(frames)
    car = {remote_id_str(rid): (d or {}).get("frames") or [] for rid, d in fd["players"]}.get(player_id, [])
    return any(in_play[i - 1] and in_play[i] and meta[i]["time"] > meta[i - 1]["time"]
               and _tracked(car[i - 1]) and _tracked(car[i]) and _body(ball[i - 1]) is not None
               for i in range(1, min(len(car), len(meta), len(ball))))


def played_to_end(frames: dict, player_id: str) -> bool:
    """True when the replay holds the match to its end (a named winner, a forfeit or the clock at zero) and the
    player's car was on the field at the end of its play. A car that is away then counts only while it waits for its
    respawn after a demolition: a player who left has no car either."""
    fd = frames["frame_data"]
    meta, headers = fd["metadata_frames"], dict(frames["meta"].get("all_headers") or {})
    # Rocket League names no winner when Blue wins in time, and a replay saved during the match names none either:
    # only the clock tells them apart
    if not (headers.get("bForfeit") or _winning_team(headers) is not None
            or any(m.get("seconds_remaining") == 0 for m in meta)):
        return False
    car = {remote_id_str(rid): (d or {}).get("frames") or [] for rid, d in fd["players"]}.get(player_id, [])
    last = max((i for i, on in enumerate(in_play_mask(frames)) if on), default=None)
    seen = max((i for i, f in enumerate(car[:len(meta)]) if _tracked(f)), default=None)
    if last is None or seen is None:
        return False
    if seen >= last:
        return True
    gone = meta[seen]["time"]
    return meta[last]["time"] - gone <= RESPAWN_S and any(
        remote_id_str(d.get("victim")) == player_id and 0 <= d["time"] - gone <= 0.5
        for d in frames.get("demolish_infos") or [])


def _boost_pct(frame) -> float:
    return frame["Data"]["boost_amount"] * 100.0 / BOOST_MAX_RAW


def _boosting(frame) -> bool:
    return isinstance(frame, dict) and bool((frame.get("Data") or {}).get("boost_active"))


def _speed(body) -> float:
    v = body["linear_velocity"]
    return math.sqrt(v["x"] ** 2 + v["y"] ** 2 + v["z"] ** 2)


def _stolen(frames: dict, rid: str, pframes: list, tracked: list[bool], in_play: list[bool],
            sign: float) -> float:
    """Boost taken from pads in the opponent half during play.

    The pad is the one nearest the car at the pickup (subtr-actor's pad_id -> position mapping is wrong
    for some pickups); midfield pads (y = 0) are never stolen. The amount is the boost increase at the
    pickup frame; when it shows no increase while the car is boosting (the gain is masked), the pad's
    amount capped at 100 minus the boost before the pickup.
    """
    pads = [p for p in frames.get("boost_pads") or [] if p.get("position")]
    if not pads:
        return 0.0
    n = len(tracked)
    stolen = 0.0
    for e in frames.get("boost_pad_events") or []:
        kind = e.get("kind")
        if not (isinstance(kind, dict) and "PickedUp" in kind) or remote_id_str(e.get("player")) != rid:
            continue
        f = e.get("frame")
        if (f is None or not (0 < f < n) or not (tracked[f] and tracked[f - 1])
                or not (in_play[f] and in_play[f - 1])):
            continue
        car = e.get("player_position") or _body(pframes[f])["location"]
        pad = min(pads, key=lambda p: (p["position"]["x"] - car["x"]) ** 2 + (p["position"]["y"] - car["y"]) ** 2)
        if sign * pad["position"]["y"] <= 0:
            continue
        before = _boost_pct(pframes[f - 1])
        gain = _boost_pct(pframes[f]) - before
        if gain <= 0 and (_boosting(pframes[f]) or (f + 1 < n and _boosting(pframes[f + 1]))):
            gain = min(PAD_AMOUNT.get(pad.get("size"), 0.0), 100.0 - before)
        stolen += max(0.0, gain)
    return stolen


def _player(frames: dict, p, pframes: list, in_play: list[bool], play_s: float) -> dict[str, float | None]:
    rid = p.remote_id
    sign = 1.0 if p.team == 0 else -1.0  # team-relative y: own goal at negative ty
    meta = frames["frame_data"]["metadata_frames"]
    ball = frames["frame_data"]["ball_data"]["frames"]

    goals = sum(1 for e in frames.get("goal_events") or [] if remote_id_str(e.get("player")) == rid)
    stat_events = [e for e in frames.get("player_stat_events") or []
                   if remote_id_str(e.get("player")) == rid]
    shots = sum(1 for e in stat_events if e.get("kind") == "Shot")
    saves = sum(1 for e in stat_events if e.get("kind") == "Save")

    n = min(len(pframes), len(meta), len(in_play))
    tracked = [_tracked(pframes[i]) for i in range(n)]

    tracked_s = supersonic = behind = defensive = 0.0
    in_play_s = speed_sum = consumed = collected = zero = 0.0
    changed = []  # boost percent at in-play frames where the boost value changed
    for i in range(1, n):
        if not (tracked[i] and tracked[i - 1]):
            continue
        j = i - 1
        dt = meta[i]["time"] - meta[j]["time"]
        body = _body(pframes[j])
        speed = _speed(body)
        tracked_s += dt
        if speed >= SUPERSONIC_SPEED:
            supersonic += dt
        ty = sign * body["location"]["y"]
        if ty < 0:
            defensive += dt
        ball_body = _body(ball[j]) if j < len(ball) else None
        if ball_body is not None and ty < sign * ball_body["location"]["y"]:
            behind += dt
        if not (in_play[j] and in_play[i]):  # both frames of the pair in play
            continue
        in_play_s += dt
        speed_sum += speed * dt
        before, after = pframes[j]["Data"]["boost_amount"], pframes[i]["Data"]["boost_amount"]
        if before == 0:
            zero += dt
        delta = (after - before) * 100.0 / BOOST_MAX_RAW
        if delta < 0:
            consumed -= delta
        else:
            collected += delta
        if after != before:
            changed.append(_boost_pct(pframes[i]))

    play_min = play_s / 60.0
    return {
        "goals": goals,
        "shots": shots,
        "saves": saves,
        "assists": p.assists,
        "score": p.score,
        "shooting_percentage": 100.0 * goals / shots if shots else 0.0,
        "bpm": consumed / play_min if play_min else 0.0,
        "bcpm": collected / play_min if play_min else 0.0,
        "avg_amount": sum(changed) / len(changed) if changed else None,
        "percent_zero_boost": min(100.0, 100.0 * zero / play_s) if play_s else 0.0,
        "amount_stolen": _stolen(frames, rid, pframes, tracked, in_play, sign),
        "avg_speed": speed_sum / in_play_s if in_play_s else 0.0,
        "percent_supersonic_speed": 100.0 * supersonic / tracked_s if tracked_s else 0.0,
        "percent_behind_ball": 100.0 * behind / tracked_s if tracked_s else 0.0,
        "percent_defensive_half": 100.0 * defensive / tracked_s if tracked_s else 0.0,
    }


def _compute(frames: dict, only: str | None = None) -> dict[str, dict[str, float | None]]:
    in_play = in_play_mask(frames)
    play_s = play_seconds(frames)
    by_id = {remote_id_str(rid): (d or {}).get("frames") or []
             for rid, d in frames["frame_data"]["players"]}
    out = {}
    for p in roster(frames["meta"]):
        if only is None or p.remote_id == only:
            out[p.remote_id] = _player(frames, p, by_id.get(p.remote_id, []), in_play, play_s)
    return out


def compute_for(frames: dict, player_id: str) -> dict[str, float | None]:
    result = _compute(frames, player_id)
    if player_id not in result:
        raise KeyError(f"player {player_id} not on a roster")
    return result[player_id]
