"""Report pieces the app model, the overlay and the debrief share: bullet meters and scoreboard facts (moved from
backpost/report.py). The GC benchmark rows, their above / on par / below counts and title left (unread, judging).
The HTML report is gone with its page chrome, hero, bench strip, review workspace, tab sections
and embed script; only these shared pieces stay here (the Boost / Positioning / Speed tab model is
report_data.tab_model)."""
from __future__ import annotations

import math

from backpost.report_fmt import display


# Bullet-meter axis per metric in display units, the one source for every meter: the debrief "This game"
# meters and the Home cards (debrief._rows), the live rows (debrief_ui.live_rows) and the match view's band rows
# (meter_axis). Rule: bar = value / scale, tick = reference / scale, both
# clamped to 0..1 of one shared axis. The score's 600 and the counts' axes are floors, not cuts.
METER_SCALE = {"shots": 5, "score": 600, "saves": 4, "percent_behind_ball": 100, "percent_supersonic_speed": 25,
               "percent_defensive_half": 100, "percent_zero_boost": 100, "shooting_percentage": 100, "avg_speed": 100}
# Count meters whose axis grows past its floor (METER_SCALE, or the live sheet's own floor)
COUNT_METERS = frozenset({"shots", "saves", "goals", "assists"})
SCORE_STEP = 300  # A single score meter over 600 takes the next multiple of this


def _meter_scale(metric, values) -> float:
    """The shared axis maximum for one metric: fixed where known, else 1.6 x the largest of you and every reference,
    so switching the reference moves only the tick."""
    shown = [abs(display(metric, v)) for v in values if v is not None]
    return METER_SCALE.get(metric) or (max(shown, default=0) * 1.6) or 1.0


def meter_axis(metric, values, floor=None) -> float:
    """The axis of a single meter (one game's value and its reference ticks, `values`), in display units, so
    the bar and every tick share one axis that holds them all and none is cut. `floor`: the metric's METER_SCALE entry
    unless given (the live sheet gives the goals and assists floor).
    - score: the floor 600 while every value is at most 600, else the next multiple of SCORE_STEP at
      or above the largest (675 against 489: 900, bar 0.75, tick 0.543; 900: 900; 901: 1200).
    - a count meter with a floor (COUNT_METERS): the largest of the floor and every value (7 shots
      against 3: axis 7, a full bar, the tick at 3/7); under the floor the old axis.
    - every other meter: _meter_scale, as before (a fixed axis, else 1.6 x the largest)."""
    shown = [abs(display(metric, v)) for v in values if v is not None]
    floor = METER_SCALE.get(metric) if floor is None else floor
    if metric == "score":
        top = max(shown, default=0)
        return floor if top <= floor else math.ceil(top / SCORE_STEP) * SCORE_STEP
    if metric in COUNT_METERS and floor:
        return max([floor] + shown)
    return _meter_scale(metric, values)


def _meter_frac(metric, value, scale):
    """Fraction 0..1 of the meter axis (debrief._rows rule), or None for a missing value."""
    return None if value is None else round(min(1, max(0, display(metric, value) / scale)), 4)


def _scoreboard_facts(game, players, owner_id):
    """(owner, own team, MVP, {team: goals}) of the replay roster: the MVP is the winning team's top score."""
    owner = next((p for p in players if p.remote_id == owner_id), None)
    own_team = owner.team if owner else 0
    win_team = own_team if game["won"] else 1 - own_team
    winners = [p for p in players if p.team == win_team]
    mvp = max(winners, key=lambda p: p.score) if winners else None
    team_score = {own_team: game["own_score"], 1 - own_team: game["opp_score"]}
    return owner, own_team, mvp, team_score
