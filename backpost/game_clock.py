"""The game clock at a goal, as the Stats API shows it (TimeSeconds, bOvertime). A match fact of the replay's goal
events: the goal list and the Match flow pins read it."""
from __future__ import annotations

import math

from backpost.metrics import _body, in_play_mask

REGULATION_S = 300.0  # the game clock counts down from this; overtime counts up from 0


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _in_play_s(times: list[float], in_play: list[bool], a: int, b: int) -> float:
    """In-play seconds between frames a and b."""
    return sum(times[i] - times[i - 1] for i in range(a + 1, min(b + 1, len(in_play)))
               if in_play[i] and in_play[i - 1])


def _ball_moves(ball: list, kickoff: int, hi: int) -> int:
    """The first frame from `kickoff` on at which the ball moves (speed > 0); `kickoff` when it never does."""
    for i in range(kickoff, hi + 1):
        b = _body(ball[i]) if 0 <= i < len(ball) else None
        v = b.get("linear_velocity") if b is not None else None
        if v is not None and math.sqrt(v["x"] ** 2 + v["y"] ** 2 + v["z"] ** 2) > 0.0:
            return i
    return kickoff


class GoalClock:
    """Precomputed per-match frame series for goal_seconds_remaining, built once per match."""

    def __init__(self, frames: dict):
        fd = frames["frame_data"]
        meta = fd["metadata_frames"]
        self.times = [m["time"] for m in meta]
        self.ball = fd["ball_data"]["frames"]
        self.in_play = in_play_mask(frames)
        self.rem = [m.get("seconds_remaining") for m in meta]

    def at(self, goal_frame: int) -> tuple[float, bool]:
        gf = goal_frame
        rem = self.rem
        zero = next((i for i in range(gf + 1) if _num(rem[i]) and rem[i] <= 0), None)
        if zero is not None:
            restart = next((i for i in range(zero + 1, gf + 1) if self.in_play[i] and not self.in_play[i - 1]), None)
            if restart is not None:
                # The replicated clock (the Stats API's TimeSeconds); else counted from the kickoff touch
                if _num(rem[gf]):
                    return float(rem[gf]), True
                return float(math.ceil(_in_play_s(self.times, self.in_play, _ball_moves(self.ball, restart, gf), gf))), True
        if _num(rem[gf]):
            return float(rem[gf]), False
        return round(max(0.0, REGULATION_S - _in_play_s(self.times, self.in_play, 0, gf)), 2), False


def goal_seconds_remaining(frames: dict, goal_frame: int, *, prepared: GoalClock | None = None) -> tuple[float, bool]:
    """The game clock at frame `goal_frame`: (seconds remaining in regulation, False), or (seconds since overtime
    began, True). Overtime: the clock reached 0 and a new kickoff followed; it then counts up over in-play time.
    Regulation: the replay's replicated seconds_remaining, or 300 minus the in-play seconds when the replay lacks it."""
    return (prepared if prepared is not None else GoalClock(frames)).at(goal_frame)


def goal_clock_label(data: dict | None) -> str:
    """Visible game clock from a {seconds, overtime} clock; empty when unavailable."""
    if not data or not _num(data.get("seconds")) or not math.isfinite(data["seconds"]):
        return ""
    seconds = max(0, int(round(data["seconds"])))
    time = f"{seconds // 60}:{seconds % 60:02d}"
    return f"+{time} OT" if data.get("overtime") else f"{time} left"
