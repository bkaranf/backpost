"""The owner's stats on every surface, in the stat site's key set only.

A surface shows only stats of the replay site's own set, under the
site's key ('<group>.<key>' of the site's per-player stats), in the site's unit, never a stat of our own making. The
three counts of PER_FIVE_KEYS show per five minutes of the match's play time. Each site key reads, in this order:
1. source 'replay': Backpost's own calculation (backpost/metrics.py), stored for the owner's account under bare names ('bcpm' -> 'boost.bcpm', REPLAY_KEYS);
2. source 'site_aligned' (backpost/site_stats.py): our value by the site's measured rules, under the site key;
3. source 'subtr', only for a site key the aligned source does not compute (ALIGNED_KEYS): the measured pair of our
   parser's stat (SUBTR_FORMS; boost amounts 0-255 -> the site's 0-100, a per-minute or percent over the match row's
   play time). Only the parser's modules with a site pair are stored (replay_stats.MODULES). A parser stat with no
   pair and every own detector stat (source 'backpost': kickoff.*, turnover.*) never reach a surface.
Hidden on purpose (HIDDEN): the 12 boost keys whose value no measured rule could bring to the site's (they
still differ); and core.aerial_hits: the site reads Rocket League's own counter, our touch.aerial_touch_count counts
something else (15-28 against the site's 1-8 per game), so no pair exists and nothing shows.

Every shown key has its words here (SITE_STATS: label, display unit, scale, precision, group). Its band baseline is the
own rank band's median of the site's computed stats (BASELINE_FILE, built by tools/band_baseline.py from the band pull);
a key or band the file does not hold shows no baseline (never invented). Neither does a cell under 50
replays; a cell under 500 carries its replay count beside its values (band_cell, MARK_REPLAYS).

match_stat_list (the Match page's All stats): {ok, game_id, players: [{id, name, team, owner, kind}],
groups: [{key, label}], stats: {key: words}, values: {player id: {key: value}} (a team row: TEAM_KEYS only),
baseline: {key: median}, baseline_label, baseline_replays (only for a cell under 500 replays), variance: {player
id: {key: {diff, text, side, rank}}} (the player rows only)}; players in the order owner, the owner's team, the
other team, the team rows. No match row (the site's play time is the time base of the per-minute,
per-five-minute and percent stats, not a match length).
owner_summary (the sheet, Home, Session, the debrief payload) and owner_stat_keys (the Progress picker) read the owner's
rows the same way. Facts only: no judgement, no advice.
The surface answers (owner_summary, owner_stat_keys, match_stat_list) hold the kept stats (KEPT)
only; SHOWN and listed_keys stay whole for the engine rules (better_side, ssl_ranking).
"""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading
from collections import Counter
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from backpost import site_stats, stats_store, timeutil
from backpost.logutil import warn

TEAM_WORDS = {"team:0": "Blue team", "team:1": "Orange team"}
UNKNOWN_PLAYER = "Unknown player"
GROUP_OTHER = "other"


def is_missing_table(exc: BaseException) -> bool:
    """True when `exc` is SQLite's missing-table OperationalError (an older schema before the table existed)."""
    return isinstance(exc, sqlite3.OperationalError) and str(exc).strip().lower().startswith("no such table:")

BOOST = 100.0 / 255.0       # our boost amount 0-255 -> the site's 0-100
PLAY = site_stats.PLAY_KEY  # the match row's play time (s, source site_aligned): the site's play_duration
PER_FIVE_S = 300.0          # regulation match length (s) for per-5-minute kept counts
PER_FIVE_KEYS = frozenset({"movement.count_powerslide", "boost.count_stolen_small", "boost.amount_stolen"})
SOURCES = ("replay", site_stats.SOURCE, "subtr")  # the only sources a surface reads, in this order

# The keys site_stats.compute writes (backpost/site_stats.py _stats): read from 'site_aligned' (or 'replay') only.
ALIGNED_KEYS = frozenset(
    [f"positioning.{w}_{n}" for n, _ in site_stats._ZONES for w in ("time", "percent")]
    + [f"positioning.{w}_{n}" for n, _ in site_stats._ROLES for w in ("time", "percent")]
    + [f"positioning.{k}" for k in ("avg_distance_to_ball", "avg_distance_to_ball_possession",
                                    "avg_distance_to_ball_no_possession", "avg_distance_to_mates")]
    + [f"movement.{w}_{n}" for n, _ in site_stats._MOVES for w in ("time", "percent")]
    + ["movement.total_distance", "movement.avg_speed", "movement.avg_speed_percentage"])

# Source 'replay' (Backpost's own calculation in backpost/metrics.py, stored for the owner's account under bare names) -> site key.
REPLAY_KEYS = {"goals": "core.goals", "shots": "core.shots", "saves": "core.saves", "assists": "core.assists",
               "score": "core.score", "shooting_percentage": "core.shooting_percentage", "bpm": "boost.bpm",
               "bcpm": "boost.bcpm", "avg_amount": "boost.avg_amount", "percent_zero_boost": "boost.percent_zero_boost",
               "amount_stolen": "boost.amount_stolen", "avg_speed": "movement.avg_speed",
               "percent_supersonic_speed": "movement.percent_supersonic_speed",
               "percent_behind_ball": "positioning.percent_behind_ball",
               "percent_defensive_half": "positioning.percent_defensive_half"}

# Site key -> its value from the parser's stats (the measured key map, tools/site_compare.py KEY_MAP) for the keys
# outside ALIGNED_KEYS. ("same", our key, factor) = value x factor; ("ratio", num, den, factor) = num / den x factor; a
# den of PLAY is the match row's play time.
SUBTR_FORMS: dict[str, tuple] = {
    "core.goals": ("same", "core.goals", 1.0), "core.shots": ("same", "core.shots", 1.0),
    "core.saves": ("same", "core.saves", 1.0), "core.assists": ("same", "core.assists", 1.0),
    "core.score": ("same", "core.score", 1.0),
    "core.shooting_percentage": ("ratio", "core.goals", "core.shots", 100.0),
    "boost.bpm": ("ratio", "boost.amount_used", PLAY, 60 * BOOST),
    "boost.bcpm": ("ratio", "boost.amount_collected", PLAY, 60 * BOOST),
    "boost.avg_amount": ("ratio", "boost.boost_integral", "boost.tracked_time", BOOST),
    "boost.amount_collected": ("same", "boost.amount_collected", BOOST),
    "boost.amount_stolen": ("same", "boost.amount_stolen", BOOST),
    "boost.amount_collected_big": ("same", "boost.amount_collected_big", BOOST),
    "boost.amount_stolen_big": ("same", "boost.amount_stolen_big", BOOST),
    "boost.amount_collected_small": ("same", "boost.amount_collected_small", BOOST),
    "boost.amount_stolen_small": ("same", "boost.amount_stolen_small", BOOST),
    "boost.count_collected_big": ("same", "boost.big_pads_collected", 1.0),
    "boost.count_stolen_big": ("same", "boost.big_pads_stolen", 1.0),
    "boost.count_collected_small": ("same", "boost.small_pads_collected", 1.0),
    "boost.count_stolen_small": ("same", "boost.small_pads_stolen", 1.0),
    "boost.amount_overfill": ("same", "boost.overfill_total", BOOST),
    "boost.amount_overfill_stolen": ("same", "boost.overfill_from_stolen", BOOST),
    "boost.amount_used_while_supersonic": ("same", "boost.amount_used_while_supersonic", BOOST),
    "boost.time_zero_boost": ("same", "boost.time_zero_boost", 1.0),
    "boost.percent_zero_boost": ("ratio", "boost.time_zero_boost", PLAY, 100.0),
    "boost.time_full_boost": ("same", "boost.time_hundred_boost", 1.0),
    "boost.percent_full_boost": ("ratio", "boost.time_hundred_boost", PLAY, 100.0),
    "movement.time_powerslide": ("same", "powerslide.total_duration", 1.0),
    "movement.count_powerslide": ("same", "powerslide.press_count", 1.0),
    "movement.avg_powerslide_duration": ("ratio", "powerslide.total_duration", "powerslide.press_count", 1.0),
    # Closest to the site's rule (our last-defender counter never fires)
    "positioning.goals_against_while_last_defender": ("same", "core.goals_against_while_most_back", 1.0),
    "demo.inflicted": ("same", "demo.demos_inflicted", 1.0), "demo.taken": ("same", "demo.demos_taken", 1.0),
}
for _band in ("0_25", "25_50", "50_75", "75_100"):
    SUBTR_FORMS[f"boost.time_boost_{_band}"] = ("same", f"boost.time_boost_{_band}", 1.0)
    SUBTR_FORMS[f"boost.percent_boost_{_band}"] = ("ratio", f"boost.time_boost_{_band}", PLAY, 100.0)

# The 12 boost keys that still differ from the site: hidden, the rows stay in the database.
HIDDEN = frozenset({"boost.time_full_boost", "boost.percent_full_boost", "boost.time_boost_25_50",
                    "boost.percent_boost_25_50", "boost.time_boost_75_100", "boost.percent_boost_75_100",
                    "boost.avg_amount", "boost.amount_collected_small", "boost.count_collected_small",
                    "boost.amount_stolen_small", "boost.bpm", "boost.amount_used_while_supersonic"})


def _w(label, group, unit="", scale=1.0, precision=0, short=None):
    return {"label": label, "short": short or label, "unit": unit, "scale": scale, "precision": precision,
            "group": group}


_KMH = 0.036  # uu/s -> km/h
# The one source of stat names. Every surface reads a stat's words here, by its site key:
# `label` is the full name (lists: All stats, the Session tables, the Progress picker), `short` the tile name (tiles,
# cards, the overlay rows, highlights): it leads with the thing, not "Percent" or "Time", and the value carries the
# unit ("Supersonic 14%", "Zero boost 16%"); a time twin ends in "time" ("Zero boost time 41 s"). A short name is at
# most 18 characters where the words allow it. report_fmt.LABELS, debrief.SHORT_LABELS, the Progress cards and the
# highlights read short_name/full_name; no module keeps a name of its own.
# Words of every shown site key (the measured label list): display = value x scale, at precision, in unit.
SITE_STATS: dict[str, dict] = {
    "core.goals": _w("Goals", "core"), "core.shots": _w("Shots", "core"), "core.saves": _w("Saves", "core"),
    "core.assists": _w("Assists", "core"), "core.score": _w("Score", "core"),
    "core.shooting_percentage": _w("Shooting percentage", "core", "%", short="Shooting"),
    "boost.bcpm": _w("Boost collected per minute", "boost", "/min", short="Boost per min"),
    "boost.amount_collected": _w("Boost collected", "boost"),
    "boost.amount_stolen": _w("Boost stolen per 5 min", "boost"),
    "boost.amount_collected_big": _w("Boost collected from big pads", "boost", short="Big pad boost"),
    "boost.amount_stolen_big": _w("Boost stolen from big pads", "boost", short="Big pad boost stolen"),
    "boost.count_collected_big": _w("Big pads collected", "boost"),
    "boost.count_stolen_big": _w("Big pads stolen", "boost"),
    "boost.count_stolen_small": _w("Small pads stolen per 5 min", "boost", short="Small pads per 5 min"),
    "boost.amount_overfill": _w("Boost lost to overfill", "boost", short="Overfill"),
    "boost.amount_overfill_stolen": _w("Stolen boost lost to overfill", "boost", short="Stolen overfill"),
    "boost.time_zero_boost": _w("Time at zero boost", "boost", "s", short="Zero boost time"),
    "boost.percent_zero_boost": _w("Percent at zero boost", "boost", "%", short="Zero boost"),
    "boost.time_boost_0_25": _w("Time with 0 to 25 boost", "boost", "s", short="0 to 25 boost time"),
    "boost.percent_boost_0_25": _w("Percent with 0 to 25 boost", "boost", "%", short="0 to 25 boost"),
    "boost.time_boost_50_75": _w("Time with 50 to 75 boost", "boost", "s", short="50 to 75 boost time"),
    "boost.percent_boost_50_75": _w("Percent with 50 to 75 boost", "boost", "%", short="50 to 75 boost"),
    "movement.avg_speed": _w("Average speed", "movement", "km/h", _KMH),
    "movement.avg_speed_percentage": _w("Average speed, % of supersonic", "movement", "%",
                                        short="Speed, % supersonic"),
    "movement.total_distance": _w("Distance driven", "movement", "km", 1e-05, 1),
    "movement.time_supersonic_speed": _w("Time at supersonic speed", "movement", "s", short="Supersonic time"),
    "movement.percent_supersonic_speed": _w("Percent at supersonic speed", "movement", "%", short="Supersonic"),
    "movement.time_boost_speed": _w("Time at boost speed", "movement", "s", short="Boost speed time"),
    "movement.percent_boost_speed": _w("Percent at boost speed", "movement", "%", short="Boost speed"),
    "movement.time_slow_speed": _w("Time at slow speed", "movement", "s", short="Slow speed time"),
    "movement.percent_slow_speed": _w("Percent at slow speed", "movement", "%", short="Slow speed"),
    "movement.time_ground": _w("Time on the ground", "movement", "s", short="On the ground time"),
    "movement.percent_ground": _w("Percent on the ground", "movement", "%", short="On the ground"),
    "movement.time_low_air": _w("Time low in the air", "movement", "s", short="Low in the air time"),
    "movement.percent_low_air": _w("Percent low in the air", "movement", "%", short="Low in the air"),
    "movement.time_high_air": _w("Time high in the air", "movement", "s", short="High in the air time"),
    "movement.percent_high_air": _w("Percent high in the air", "movement", "%", short="High in the air"),
    "movement.time_powerslide": _w("Powerslide time", "movement", "s", precision=1),
    "movement.count_powerslide": _w("Powerslides per 5 min", "movement"),
    "movement.avg_powerslide_duration": _w("Average powerslide duration", "movement", "s", precision=2,
                                           short="Powerslide length"),
    "positioning.avg_distance_to_ball": _w("Average distance to the ball", "positioning", "m", 0.01, 1,
                                           short="Distance to ball"),
    "positioning.avg_distance_to_ball_possession":
        _w("Average distance to the ball when your team has the ball", "positioning", "m", 0.01, 1,
           short="Distance, your ball"),
    "positioning.avg_distance_to_ball_no_possession":
        _w("Average distance to the ball when the other team has the ball", "positioning", "m", 0.01, 1,
           short="Distance, their ball"),
    "positioning.avg_distance_to_mates": _w("Average distance to team-mates", "positioning", "m", 0.01, 1,
                                            short="Distance to mates"),
    "positioning.time_defensive_third": _w("Time in the defensive third", "positioning", "s",
                                           short="Defensive third time"),
    "positioning.percent_defensive_third": _w("Percent in the defensive third", "positioning", "%",
                                              short="Defensive third"),
    "positioning.time_neutral_third": _w("Time in the neutral third", "positioning", "s",
                                         short="Neutral third time"),
    "positioning.percent_neutral_third": _w("Percent in the neutral third", "positioning", "%",
                                            short="Neutral third"),
    "positioning.time_offensive_third": _w("Time in the offensive third", "positioning", "s",
                                           short="Offensive third time"),
    "positioning.percent_offensive_third": _w("Percent in the offensive third", "positioning", "%",
                                              short="Offensive third"),
    "positioning.time_defensive_half": _w("Time in the defensive half", "positioning", "s",
                                          short="Defensive half time"),
    "positioning.percent_defensive_half": _w("Percent in the defensive half", "positioning", "%",
                                             short="Defensive half"),
    "positioning.time_offensive_half": _w("Time in the offensive half", "positioning", "s",
                                          short="Offensive half time"),
    "positioning.percent_offensive_half": _w("Percent in the offensive half", "positioning", "%",
                                             short="Offensive half"),
    "positioning.time_behind_ball": _w("Time behind the ball", "positioning", "s", short="Behind the ball time"),
    "positioning.percent_behind_ball": _w("Percent behind the ball", "positioning", "%", short="Behind the ball"),
    "positioning.time_infront_ball": _w("Time in front of the ball", "positioning", "s",
                                        short="In front of ball time"),
    "positioning.percent_infront_ball": _w("Percent in front of the ball", "positioning", "%",
                                           short="In front of ball"),
    "positioning.time_most_back": _w("Time furthest back in the team", "positioning", "s",
                                     short="Furthest back time"),
    "positioning.percent_most_back": _w("Percent furthest back in the team", "positioning", "%",
                                        short="Furthest back"),
    "positioning.time_most_forward": _w("Time furthest forward in the team", "positioning", "s",
                                        short="Furthest forward time"),
    "positioning.percent_most_forward": _w("Percent furthest forward in the team", "positioning", "%",
                                           short="Furthest forward"),
    "positioning.time_closest_to_ball": _w("Time closest to the ball", "positioning", "s",
                                           short="Closest to ball time"),
    "positioning.percent_closest_to_ball": _w("Percent closest to the ball", "positioning", "%",
                                              short="Closest to ball"),
    "positioning.time_farthest_from_ball": _w("Time furthest from the ball", "positioning", "s",
                                              short="Furthest from ball time"),
    "positioning.percent_farthest_from_ball": _w("Percent furthest from the ball", "positioning", "%",
                                                 short="Furthest from ball"),
    "positioning.goals_against_while_last_defender": _w("Goals against as the last defender", "positioning",
                                                        short="Last defender goals against"),
    "demo.inflicted": _w("Demolitions", "demo"), "demo.taken": _w("Times demolished", "demo"),
    PLAY: _w("Play time", "match", "s"),  # the match row only: the site's top-level play_duration
}
GROUPS = {"core": "Core", "boost": "Boost", "movement": "Movement", "positioning": "Positioning",
          "demo": "Demolitions", "match": "Match"}
# Every key a surface may show: the site set we pair, less the hidden ones (SITE_STATS holds exactly these).
SHOWN = frozenset((ALIGNED_KEYS | set(SUBTR_FORMS) | set(REPLAY_KEYS.values()) | {PLAY}) - HIDDEN)

# The keys a team row (TEAM_WORDS) shows: the stat site's team keys (its team `stats`, read from the band pull)
# that SHOWN holds. The team rows are the parser's team sums, so every count, amount and time is the team's sum;
# core.shooting_percentage is the pooled ratio (team goals over team shots, the site's own team value) and boost.bcpm
# the team's total collection rate (the site's team bcpm is the players' sum too). No percent_* or avg_* key: the
# site gives none for a team, and the per-player forms over the play time would read the team's summed seconds as one
# player's (a team "Percent at zero boost" of 43% = 29 + 14).
TEAM_KEYS = frozenset({
    "core.goals", "core.shots", "core.saves", "core.assists", "core.score", "core.shooting_percentage",
    "boost.bcpm", "boost.amount_collected", "boost.amount_stolen", "boost.amount_collected_big",
    "boost.amount_stolen_big", "boost.count_collected_big", "boost.count_stolen_big", "boost.count_stolen_small",
    "boost.amount_overfill", "boost.amount_overfill_stolen", "boost.time_zero_boost", "boost.time_boost_0_25",
    "boost.time_boost_50_75",
    "movement.total_distance", "movement.time_supersonic_speed", "movement.time_boost_speed",
    "movement.time_slow_speed", "movement.time_ground", "movement.time_low_air", "movement.time_high_air",
    "movement.time_powerslide", "movement.count_powerslide",
    "positioning.time_defensive_third", "positioning.time_neutral_third", "positioning.time_offensive_third",
    "positioning.time_defensive_half", "positioning.time_offensive_half", "positioning.time_behind_ball",
    "positioning.time_infront_ball",
    "demo.inflicted", "demo.taken"})

# The 11 keys hidden in 1v1 (Duel): assists, distance to mates, the 8 team-role keys, last-defender goals against.
SOLO_HIDDEN = frozenset(
    {"core.assists", "positioning.avg_distance_to_mates", "positioning.goals_against_while_last_defender"}
    | {f"positioning.{w}_{n}" for n, _ in site_stats._ROLES for w in ("time", "percent")})


def is_solo(playlist_id, team_size=None) -> bool:
    """True for a 1v1 game: team size 1, or a 1v1 playlist (Casual Duel 1, Ranked Duel 10)."""
    if isinstance(team_size, int) and not isinstance(team_size, bool) and team_size == 1:
        return True
    if isinstance(playlist_id, int) and not isinstance(playlist_id, bool):
        from backpost import report_fmt
        return report_fmt.PLAYLIST_MODES.get(playlist_id) == "1v1"
    return False

# The 13 kept stats, in SSL ranking order (ssl_ranking()). A surface shows a
# stat only when its key is here; every other key of SHOWN stays stored and listed for the engine rules (better_side,
# ssl_ranking), never in a surface payload. First five = Progress cards/quick buttons; first ten = Session list A.
KEPT = ("movement.percent_supersonic_speed", "movement.percent_high_air", "movement.count_powerslide",
        "movement.percent_low_air", "boost.count_stolen_small", "boost.amount_stolen",
        "movement.avg_powerslide_duration", "positioning.avg_distance_to_mates",
        "positioning.percent_neutral_third", "boost.percent_boost_0_25", "boost.percent_boost_50_75",
        "positioning.avg_distance_to_ball", "positioning.avg_distance_to_ball_no_possession")
KEPT_SET = frozenset(KEPT)


def kept_keys(keys) -> list[str]:
    """The keys of `keys` that are kept stats (KEPT), in KEPT order."""
    held = set(keys)
    return [k for k in KEPT if k in held]


# The short default set every surface shows first (site keys, each with its words above): the kept stats.
DEFAULT_KEYS = KEPT

# The stored keys a site key may read (for the owner-row queries).
_INPUT_KEYS = tuple(sorted(
    set(REPLAY_KEYS) | ALIGNED_KEYS | {PLAY}
    | {k for f in SUBTR_FORMS.values() for k in (f[1:2] if f[0] == "same" else f[1:3])}))


def _stored_keys(keys) -> tuple[str, ...]:
    """The stored keys that site_values reads for the site keys `keys`."""
    wanted = set(keys)
    forms = [SUBTR_FORMS[k] for k in wanted if k in SUBTR_FORMS]
    return tuple(k for k in _INPUT_KEYS if k in wanted or REPLAY_KEYS.get(k) in wanted
                 or any(k in form[1:3] for form in forms))


def group_label(group: str) -> str:
    return GROUPS.get(group) or (" ".join(str(group).replace("_", " ").split()).capitalize() or "Other")


def _entry(key: str) -> dict:
    """The words of a shown site key; a key outside SHOWN gets its own name (no surface lists such a key)."""
    found = SITE_STATS.get(key)
    return dict(found) if found else {"label": str(key), "short": str(key), "unit": "", "scale": 1.0,
                                      "precision": None, "group": GROUP_OTHER}


def full_name(key: str) -> str:
    """The full name of a site key (lists); the key itself outside SITE_STATS."""
    return _entry(key)["label"]


def short_name(key: str) -> str:
    """The tile name of a site key (tiles, cards, overlay rows, highlights); the key itself outside SITE_STATS."""
    return _entry(key)["short"]


def metric_short_name(metric: str) -> str | None:
    """The tile name of a games-column metric ('percent_supersonic_speed') through its site key (REPLAY_KEYS);
    None for a metric outside the shown site set (boost.bpm and boost.avg_amount are HIDDEN)."""
    key = REPLAY_KEYS.get(metric)
    return SITE_STATS[key]["short"] if key in SITE_STATS else None


def _num(v):
    """A finite number as float, else None (text, None, a bool, NaN)."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    x = float(v)
    return x if x == x and abs(x) != float("inf") else None


def site_values(rows, keys=SHOWN) -> dict[str, dict[str, float]]:
    """{player: {site key: value}} of one match from its stat_values rows (any sources; rows of other sources are
    left out). Only `keys` of SHOWN. The match row's play time feeds the per-minute, per-five-minute and percent
    stats."""
    by: dict = {}
    for row in rows:
        source = row["source"]
        if source not in SOURCES:
            continue
        v = row["value"]
        if type(v) is not float or v - v != 0.0:  # true for NaN and both infinities: _num refuses them
            v = _num(v)
            if v is None:
                continue
        player = row["player"]
        srcs = by.get(player)
        if srcs is None:
            srcs = by[player] = {}
        stored = srcs.get(source)
        if stored is None:
            stored = srcs[source] = {}
        stored.setdefault(row["stat_key"], v)
    play = (by.get(stats_store.MATCH_PLAYER, {}).get(site_stats.SOURCE) or {}).get(PLAY)
    out: dict = {}
    for player, srcs in by.items():
        replay = {REPLAY_KEYS[k]: v for k, v in (srcs.get("replay") or {}).items() if k in REPLAY_KEYS}
        aligned = srcs.get(site_stats.SOURCE) or {}
        subtr = srcs.get("subtr") or {}
        mine: dict = {}
        for key in keys:
            if key == PLAY:
                if player == stats_store.MATCH_PLAYER and key in aligned:
                    mine[key] = aligned[key]
                continue
            v = None
            if key in replay:
                v = replay[key]
            elif key in aligned:
                v = aligned[key]
            elif key not in ALIGNED_KEYS and key in SUBTR_FORMS:
                v = _form(SUBTR_FORMS[key], subtr, play)
            if v is not None:
                if key in PER_FIVE_KEYS:
                    if play is None or play <= 0:
                        continue
                    v = v * PER_FIVE_S / play
                mine[key] = v
        if mine:
            out[player] = sane_shots(mine)
    return out


def sane_shots(values: dict) -> dict:
    """A goal is a shot on goal (the stat site's rule), so shots >= goals and shooting percentage <= 100. Rocket
    League's own shot counter (the replay header, which the parser's core.shots echoes) can miss the shot of a goal
    (e.g. goals 2, shots 1, 200 %); rows stored before the write-time floor (replay_stats.floor_shots) are lifted
    here, at read time, in this one function. Changes `values` in place and returns it."""
    goals, shots = values.get("core.goals"), values.get("core.shots")
    if goals is not None and shots is not None and shots < goals:
        values["core.shots"] = shots = goals
    pct = values.get("core.shooting_percentage")
    if pct is not None:
        if goals is not None and shots:
            values["core.shooting_percentage"] = min(pct, goals / shots * 100.0)
        values["core.shooting_percentage"] = min(values["core.shooting_percentage"], 100.0)
    return values


def _form(form, ours: dict, play):
    if form[0] == "same":
        v = ours.get(form[1])
        return None if v is None else v * form[2]
    num = ours.get(form[1])
    den = play if form[2] == PLAY else ours.get(form[2])
    if num is None or not den:
        return None
    return num / den * form[3]


def _meta(rows) -> dict:
    """{player: {name, team, owner}} from the rows of the sources a surface reads."""
    seen: dict = {}
    for row in rows:
        if row["source"] not in SOURCES:
            continue
        p = seen.setdefault(row["player"], {"name": None, "team": None, "owner": False})
        if row.get("player_name") and not p["name"]:
            p["name"] = row["player_name"]
        if isinstance(row.get("team"), int) and p["team"] is None:
            p["team"] = row["team"]
        p["owner"] = p["owner"] or bool(row.get("is_owner"))
    return seen


def _players(meta: dict, ids) -> list[dict]:
    own_team = next((p["team"] for p in meta.values() if p["owner"]), None)
    out = []
    for pid in ids:
        p = meta.get(pid) or {"name": None, "team": None, "owner": False}
        if pid in TEAM_WORDS:
            kind, name = "team", TEAM_WORDS[pid]
            order = (3, 0 if p["team"] == own_team else 1, pid)
        else:
            kind, name = "player", p["name"] or UNKNOWN_PLAYER
            order = (0 if p["owner"] else 1 if own_team is not None and p["team"] == own_team else 2, 0,
                     name.casefold())
        out.append(({"id": pid, "name": name, "team": p["team"], "owner": p["owner"], "kind": kind}, order))
    out.sort(key=lambda item: item[1])
    return [p for p, _ in out]


def _group_order(groups) -> list[str]:
    known = [g for g in GROUPS if g in groups]
    return known + sorted(g for g in groups if g not in GROUPS)


def _groups(keys) -> list[dict]:
    return [{"key": g, "label": group_label(g)} for g in _group_order({_entry(k)["group"] for k in keys})]


# --- the band baseline (the site's computed stats per playlist and rank band) -----------------------------------------

BASELINE_FILE = Path(__file__).with_name("site_baseline.json")  # tools/band_baseline.py writes it
_BASELINE_CACHE: dict = {}


def baseline_data(path=None) -> dict | None:
    """The shipped baseline file ({source, pull_id, built_at, replay_dates, directions, playlists: {"11": {rank key:
    {n_replays, replay_dates: {from, to}, stats: {site key: {median, p25, p75, n}} (single games), mean10: {site key:
    {median, p25, p75}} (10-game means)}}}}; a rank key is a whole band or, in 2v2 and 3v3, an exact step such as
    "champion-1"), or None when it is missing or unreadable (logged once). Read once per file change."""
    p = Path(path or BASELINE_FILE)
    try:
        stamp = os.stat(p).st_mtime_ns
    except OSError as exc:
        warn("band baseline", exc, "baseline file", once="site-baseline-file")
        return None
    hit = _BASELINE_CACHE.get(str(p))
    if hit and hit[0] == stamp:
        return hit[1]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warn("band baseline", exc, "baseline file", once="site-baseline-read")
        return None
    if not isinstance(data, dict) or not isinstance(data.get("playlists"), dict):
        warn("band baseline", ValueError("bad shape"), "baseline file", once="site-baseline-shape")
        return None
    _BASELINE_CACHE[str(p)] = (stamp, data)
    return data


# A cell's median rests on its replay count (`n_replays`). At 50 replays the error of a median equals a whole
# band step (the measured noise table), so a cell under rank_benchmarks.THIN_REPLAYS (the one home of that 50) sends no
# value; a cell under MARK_REPLAYS sends its count with its values ("60 replays" beside the band value on the surfaces).
MARK_REPLAYS = 500


def band_replays(playlist_id, band, path=None) -> int | None:
    """The replay count of one playlist and band of the baseline file (its `n_replays`); None when the file lacks
    the cell or the cell has no whole count."""
    data = baseline_data(path)
    cell = ((data or {}).get("playlists", {}).get(str(playlist_id)) or {}).get(band)
    n = cell.get("n_replays") if isinstance(cell, dict) else None
    return n if isinstance(n, int) and not isinstance(n, bool) else None


def band_dates(playlist_id, band, path=None) -> dict | None:
    """{'from': YYYY-MM-DD, 'to': YYYY-MM-DD} of one playlist and band/step, falling back to file-level replay_dates."""
    data = baseline_data(path)
    if not data:
        return None
    cell = ((data.get("playlists") or {}).get(str(playlist_id)) or {}).get(band)
    rd = cell.get("replay_dates") if isinstance(cell, dict) else None
    if not isinstance(rd, dict) or not rd.get("from") or not rd.get("to"):
        rd = data.get("replay_dates")
    if isinstance(rd, dict) and rd.get("from") and rd.get("to"):
        return {"from": str(rd["from"]), "to": str(rd["to"])}
    return None


def band_cell(playlist_id, band, path=None, *, averages: bool = False) -> dict:
    """{site key: {median, p25, p75, n}} of one playlist and band (whole band or exact step) for the SHOWN keys;
    {} when the file lacks it, and when the cell rests on fewer than rank_benchmarks.THIN_REPLAYS replays: no surface
    shows its values. A cell with no replay count is read as it is. With averages=True, reads 10-game-mean stats
    (cell['mean10']) when present, falling back per key to single-game cell['stats']."""
    from backpost import rank_benchmarks
    n = band_replays(playlist_id, band, path)
    if n is not None and n < rank_benchmarks.THIN_REPLAYS:
        return {}
    data = baseline_data(path)
    cell = ((data or {}).get("playlists", {}).get(str(playlist_id)) or {}).get(band) or {}
    stats = cell.get("stats") if isinstance(cell, dict) else None
    m10 = cell.get("mean10") if (averages and isinstance(cell, dict) and isinstance(cell.get("mean10"), dict)) else None
    out = {}
    for key, s in (stats or {}).items():
        if key not in SHOWN or not isinstance(s, dict):
            continue
        chosen = m10.get(key) if m10 is not None else None
        if isinstance(chosen, dict) and _num(chosen.get("median")) is not None:
            out[key] = {**chosen, "n": s.get("n")} if "n" in s and "n" not in chosen else chosen
        elif _num(s.get("median")) is not None:
            out[key] = s
    return out


def resolve_band(playlist_id, band: str | None, path=None, *, averages: bool = False) -> str | None:
    """Resolve a rank key against the baseline file: keep an exact step when the file holds its cell, else fall
    back to its whole band if that cell exists (or keep `band` when neither exists)."""
    from backpost import rank_benchmarks
    if band is None:
        return None
    if band_cell(playlist_id, band, path, averages=averages):
        return band
    base = rank_benchmarks.base_band(band)
    if base and base != band and band_cell(playlist_id, base, path, averages=averages):
        return base
    return band


def band_baseline(con, playlist_id, path=None, band: str | None = None, *, averages: bool = False,
                  player_id=None, player_ids=None) -> dict | None:
    """The band's baseline of one playlist: {band, label, mode, legend '<Band> · 2v2 median', values: {site key:
    median}, lo: {key: p25}, hi: {key: p75}, n_replays, replays (< MARK_REPLAYS else None), dates, rank_known};
    None for a playlist outside the pull, a band the file does not hold or a cell under rank_benchmarks.THIN_REPLAYS
    replays (band_cell). `player_id`: the account whose own rank it is (rank_benchmarks.current_rank); `band`:
    optional whole band or exact step key, or lobby_baseline.KEY for the players in that account's lobbies, less the
    accounts ticked in Setup, `player_ids` (an invalid key, and lobbies with too few matches, are ignored)."""
    from backpost import lobby_baseline, rank_benchmarks
    pid = playlist_id if isinstance(playlist_id, int) and not isinstance(playlist_id, bool) else None
    mode = rank_benchmarks.PLAYLIST_LABELS.get(pid) if pid is not None else None
    if mode is None:
        return None
    if band == lobby_baseline.KEY and (lobbies := lobby_baseline.baseline(con, pid, player_id, player_ids=player_ids,
                                                                          averages=averages)):
        return lobbies
    if not ((baseline_data(path) or {}).get("playlists") or {}).get(str(pid)):
        return None
    picked = band if rank_benchmarks.is_valid_band(band) else None
    rank = rank_benchmarks.current_rank(con, pid, player_id=player_id)
    own_key = rank_benchmarks.rank_key_from(pid, rank)
    known = own_key is not None
    target = picked or own_key or "champion"
    cell = band_cell(pid, target, path, averages=averages)
    if not cell:
        base = rank_benchmarks.base_band(target)
        if base and base != target:
            target = base
            cell = band_cell(pid, target, path, averages=averages)
    if not cell:
        return None
    label = rank_benchmarks.band_label(target)
    n = band_replays(pid, target, path)
    return {"band": target, "label": label, "mode": mode, "legend": f"{label} · {mode} median",
            "values": {k: float(s["median"]) for k, s in cell.items()},
            "lo": {k: float(s["p25"]) for k, s in cell.items() if _num(s.get("p25")) is not None},
            "hi": {k: float(s["p75"]) for k, s in cell.items() if _num(s.get("p75")) is not None},
            "n_replays": n, "replays": n if n is not None and n < MARK_REPLAYS else None,
            "dates": band_dates(pid, target, path), "rank_known": known}


def _band_stats(playlist_id, path=None) -> dict:
    """{band: {site key: {median, p25, p75, n}}} of one playlist of the baseline file, every band of
    rank_benchmarks.BAND_ORDER the file holds (no replay-count floor: the rules below read the whole ladder)."""
    data = baseline_data(path)
    cells = ((data or {}).get("playlists") or {}).get(str(playlist_id)) or {}
    return {b: c["stats"] for b, c in cells.items() if isinstance(c, dict) and isinstance(c.get("stats"), dict)}


def twin_of(key: str) -> str | None:
    """The listed stat a key repeats in another form, or None: a `time_*` stat is its `percent_*` stat times
    the play time (so it also moves with the match length); Average speed (% of supersonic) is Average speed over a
    constant. A twin has no rank of its own in the SSL ranking and no row in the two trend lists."""
    group, _, name = key.partition(".")
    if key == "movement.avg_speed_percentage":
        return "movement.avg_speed"
    if name.startswith("time_"):
        other = f"{group}.percent_{name[len('time_'):]}"
        return other if other in SHOWN else None
    return None


def listed_keys() -> list[str]:
    """The stats a list or picker may show, in the registry's order: SHOWN less the match row's play time (69)."""
    return [k for k in SITE_STATS if k in SHOWN and k != PLAY]


# --- the quick buttons of the Progress Stat trend (first five of KEPT in SSL order) -----------------------------------
QUICK_N = 5


def _ssl_score(cells: dict, key: str) -> float | None:
    """One playlist: the mean over the seven other ranks b of |SSL median - b median| / (b p75 - b p25). None when a
    rank lacks the stat or has a middle half of width 0."""
    from backpost import rank_benchmarks
    top = (cells.get("ssl") or {}).get(key)
    if not isinstance(top, dict) or _num(top.get("median")) is None:
        return None
    gaps = []
    for band in rank_benchmarks.BAND_ORDER[:-1]:
        s = (cells.get(band) or {}).get(key)
        if not isinstance(s, dict) or None in (_num(s.get("median")), _num(s.get("p25")), _num(s.get("p75"))):
            return None
        width = float(s["p75"]) - float(s["p25"])
        if width <= 0:
            return None
        gaps.append(abs(float(top["median"]) - float(s["median"])) / width)
    return sum(gaps) / len(gaps)


def ssl_ranking(path=None) -> list[tuple[str, float]]:
    """[(site key, score)] of the listed stats, high to low (ties by key). A
    stat's score is the mean of its _ssl_score over the team playlists in rank_benchmarks.PLAYLIST_LABELS (non-1v1:
    2v2 and 3v3); a stat with no score in any of those playlists and every twin (twin_of) is left out."""
    from backpost import rank_benchmarks
    per = [_band_stats(pid, path) for pid in rank_benchmarks.PLAYLIST_LABELS if not is_solo(pid)]
    out = []
    for key in listed_keys():
        if twin_of(key):
            continue
        scores = [_ssl_score(cells, key) for cells in per]
        if per and None not in scores:
            out.append((key, round(sum(scores) / len(scores), 4)))
    out.sort(key=lambda r: (-r[1], r[0]))
    return out


def quick_keys(path=None) -> list[str]:
    """The Progress quick buttons: the first QUICK_N (5) of KEPT in SSL order."""
    if path is None:
        return list(KEPT[:QUICK_N])
    ranked = [k for k, _ in ssl_ranking(path) if k in KEPT_SET]
    return ranked[:QUICK_N] if ranked else list(KEPT[:QUICK_N])


# --- the better side of a stat, from the rank ladder of the shipped medians -------------------------------------------
# The better side of a stat for a playlist is the side to which the rank medians move from the lowest rank (Bronze) to
# the top rank (SSL): "higher" when they rise, "lower" when they fall, None when the move is under the noise limit.
# The rule (a test computes it again from the file):
#   rho  = Spearman's rank correlation of the eight medians with the rank order (Bronze 0 ... SSL 7);
#   span = (SSL median - Bronze median) / the median of the eight middle-half widths (p75 - p25);
#   a side when |rho| >= BETTER_RHO and |span| >= BETTER_SPAN and both have one sign; else None.
#   A count whose eight medians are all whole numbers and whose SSL and Bronze medians are at most 1 apart has no side
#   (its median steps by the rounding of a count: demolitions 0 to 1, assists 0 to 1).
BETTER_RHO = 0.8
BETTER_SPAN = 0.5
# The three fixed-core stats are always higher-is-better in every playlist the medians file covers.
FIXED_HIGHER = frozenset({"core.goals", "core.assists", "core.shooting_percentage"})


def _ranks(values: list[float]) -> list[float]:
    """The rank of each value (0 = smallest), ties at their mean rank."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    out = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = (i + j) / 2
        i = j + 1
    return out


def spearman(xs: list[float], ys: list[float]) -> float:
    """Spearman's rank correlation of two equal-length lists; 0.0 when either is constant."""
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = (sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)) ** 0.5
    return num / den if den else 0.0


def _ladder(cells: dict, key: str) -> list[dict] | None:
    """The stat's cell in each rank of BAND_ORDER, or None when a rank lacks it or a number."""
    from backpost import rank_benchmarks
    out = []
    for band in rank_benchmarks.BAND_ORDER:
        s = (cells.get(band) or {}).get(key)
        if not isinstance(s, dict) or None in (_num(s.get("median")), _num(s.get("p25")), _num(s.get("p75"))):
            return None
        out.append({k: float(s[k]) for k in ("median", "p25", "p75")})
    return out


def better_measure(playlist_id, key, path=None) -> dict | None:
    """The numbers of better_side's rule for one playlist and stat: {rho, span, coarse}; None when the file lacks a
    rank of the ladder."""
    ladder = _ladder(_band_stats(playlist_id, path), key)
    if not ladder:
        return None
    medians = [c["median"] for c in ladder]
    widths = sorted(c["p75"] - c["p25"] for c in ladder)
    width = (widths[3] + widths[4]) / 2
    span = (medians[-1] - medians[0]) / width if width > 0 else 0.0
    coarse = all(float(m).is_integer() for m in medians) and abs(medians[-1] - medians[0]) <= 1
    return {"rho": round(spearman(list(range(len(medians))), medians), 4), "span": round(span, 4), "coarse": coarse}


_BETTER_CACHE: dict[int, tuple[object, dict[tuple[str, str], str | None]]] = {}
_BETTER_LOCK = threading.Lock()


def better_side(playlist_id, key, path=None) -> str | None:
    """"higher" or "lower", the side of a stat's value the rank medians move to from Bronze
    to SSL in one playlist; FIXED_HIGHER keys are always "higher" when the playlist is in the file; None when the move
    is under the noise limit (the rule above) or the file lacks the stat or playlist."""
    data = baseline_data(path)
    data_id = id(data)
    pair = (str(playlist_id), key)
    with _BETTER_LOCK:
        bucket = _BETTER_CACHE.get(data_id)
        if bucket is not None and bucket[0] is data and pair in bucket[1]:
            return bucket[1][pair]
    if key in FIXED_HIGHER:
        result = "higher" if _band_stats(playlist_id, path) else None
    else:
        m = better_measure(playlist_id, key, path)
        if not m or m["coarse"]:
            result = None
        elif m["rho"] >= BETTER_RHO and m["span"] >= BETTER_SPAN:
            result = "higher"
        elif m["rho"] <= -BETTER_RHO and m["span"] <= -BETTER_SPAN:
            result = "lower"
        else:
            result = None
    with _BETTER_LOCK:
        if len(_BETTER_CACHE) > 8 and data_id not in _BETTER_CACHE:
            _BETTER_CACHE.clear()
        bucket = _BETTER_CACHE.get(data_id)
        if bucket is None or bucket[0] is not data:
            bucket = (data, {})
            _BETTER_CACHE[data_id] = bucket
        bucket[1][pair] = result
    return result


def _with_baseline(out: dict, con, playlist_id, band: str | None = None, base: dict | None = None, *,
                   averages: bool = False, player_id=None) -> dict:
    """`baseline` {key: band median} and `baseline_label`; `baseline_replays` (the cell's replay count) only
    when the cell rests on fewer than MARK_REPLAYS replays, so the answer of a full cell keeps its keys.
    `better` {key: better_side of the playlist} for each key with a baseline, only when there is one (an answer
    with no baseline keeps its keys). For owner_summary answers (no `players` key), `side` maps each baseline key to
    range_side against the rank's middle half."""
    if base is None:
        base = (band_baseline(con, playlist_id, band=band, averages=averages, player_id=player_id)
                if playlist_id is not None and out["stats"] else None)
    values = {k: round(v, 4) for k, v in (base or {}).get("values", {}).items() if k in out["stats"]}
    out["baseline"] = values
    out["baseline_label"] = base["legend"] if base and values else None
    if base and values and base.get("replays") is not None:
        out["baseline_replays"] = base["replays"]
    if base and values:
        better = {k: better_side(playlist_id, k) for k in values}
        out["better"] = better
        if "players" not in out:
            lo_map, hi_map = base.get("lo") or {}, base.get("hi") or {}
            own_vals = out.get("values") or {}
            out["side"] = {
                k: range_side(own_vals.get(k), lo_map.get(k), hi_map.get(k), better.get(k),
                              out["stats"].get(k) or _entry(k))
                for k in values
            }
    return out


# --- the surfaces ----------------------------------------------------------------------------------------------------

def account_of(player_ids) -> str | None:
    """The account whose rank stands for several matches (`player_ids`: one id or None per match): the one that played
    most of them, the first by id when two played as many (stat_views.session_owner_id's rule); None with no id."""
    held = Counter(player_id for player_id in player_ids if player_id)
    return min(held, key=lambda player_id: (-held[player_id], player_id), default=None)


def owner_summary(con: sqlite3.Connection, game_ids, *, averages: bool = False) -> dict:
    """The owner's kept stats (KEPT only) over some games rows (one game: the sheet; a run's games: Home and
    Session): {games: the games that hold any kept stat (N), default: the DEFAULT_KEYS held, groups, stats: {key: words}, values:
    {key: value (one game) or the mean per game over the games that hold it}, counts: {key: games that hold it (K;
    A surface says "Average of K of N matches" where K is under N)}, baseline: {key: own band median of the games'
    playlist, of the account with most of the games (as stat_views.session_owner_id)}, baseline_label,
    baseline_replays (_with_baseline), and `by_mode` (when two or more playlists hold
    stats: one summary block per mode against its own playlist rank, most-played mode first)}. Read-only. Ids that are not whole numbers are
    left out; a failed read raises to the caller, whose read shows its error state."""
    valid = [gid for gid in (game_ids or []) if not isinstance(gid, bool) and isinstance(gid, int)]
    info: dict[int, tuple[str, str | None, int | None, int | None]] = {}
    unique_ids = list(dict.fromkeys(valid))
    for i in range(0, len(unique_ids), 400):
        chunk = unique_ids[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for gid, guid, game_key, player, pid, tsize in con.execute(
                f"SELECT id, match_guid, game_key, player_id, playlist_id, team_size FROM games WHERE id IN ({marks})",
                chunk):
            mk = stats_store.match_key(guid) or stats_store.match_key(game_key)
            if mk:
                info[gid] = (mk, player, pid, tsize)
    # Count a repeated game once, but keep both accounts when they played the same match.
    selected = {}
    for gid in unique_ids:
        if gid in info:
            mk, player, pid, tsize = info[gid]
            selected.setdefault((mk, player), (pid, tsize))
    keys = list(dict.fromkeys(mk for mk, _ in selected))
    by_match: dict[str, list[dict]] = {}
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for mk, player, stat_key, value, source, owner in con.execute(
                f"SELECT match_key, player, stat_key, value, source, is_owner "
                f"FROM stat_values WHERE match_key IN ({marks}) AND (is_owner = 1 OR player = ?)",
                (*chunk, stats_store.MATCH_PLAYER)):
            by_match.setdefault(mk, []).append(_row(player, stat_key, value, source, owner))
    def _build_subset(subset_items, pl_id, account) -> dict:
        sub_sums: dict = {}
        sub_counts: dict = {}
        sub_games = 0
        for (mk, player), (pid, tsize) in subset_items:
            values = _owner_values(by_match.get(mk, []), player) or {}
            mine = {k: v for k, v in values.items() if k in KEPT_SET}
            if is_solo(pid, tsize):
                mine = {k: v for k, v in mine.items() if k not in SOLO_HIDDEN}
            if not mine:
                continue
            sub_games += 1
            for k, v in mine.items():
                sub_sums[k] = sub_sums.get(k, 0.0) + v
                sub_counts[k] = sub_counts.get(k, 0) + 1
        sub_stats = {k: _entry(k) for k in sorted(sub_sums)}
        sub_out = {"games": sub_games, "default": [k for k in DEFAULT_KEYS if k in sub_stats],
                   "groups": _groups(sub_stats), "stats": sub_stats,
                   "values": {k: round(sub_sums[k] / sub_counts[k], 4) for k in sub_stats}, "counts": sub_counts}
        return _with_baseline(sub_out, con, pl_id if sub_stats else None, averages=averages, player_id=account)

    by_pl: dict[int | None, list] = {}
    first_idx: dict[int | None, int] = {}
    for idx, item in enumerate(selected.items()):
        pid = item[1][0]
        by_pl.setdefault(pid, []).append(item)
        first_idx.setdefault(pid, idx)

    from backpost import rank_benchmarks
    mode_blocks = []
    for pid, items in by_pl.items():
        block = _build_subset(items, pid, account_of(player for (_mk, player), _game in items))
        if block["games"] > 0:
            tsize = items[0][1][1]
            label = rank_benchmarks.PLAYLIST_LABELS.get(pid) or (f"{tsize}v{tsize}" if tsize else "")
            mode_blocks.append((pid, label, block))
    mode_blocks.sort(key=lambda entry: (-entry[2]["games"], first_idx.get(entry[0], 0)))

    if len(mode_blocks) <= 1:
        pl_id = mode_blocks[0][0] if mode_blocks else None
        return mode_blocks[0][2] if mode_blocks else _build_subset(list(selected.items()), pl_id, None)

    # Mixed session: top-level keeps combined counts across all selected games, while `by_mode` gives one block per
    # mode against its own playlist rank.
    first_mode = mode_blocks[0][0]
    combined = _build_subset(list(selected.items()), first_mode,
                             account_of(player for (_mk, player), _game in by_pl[first_mode]))
    combined["by_mode"] = [{"mode": label, "playlist_id": pid, **b} for pid, label, b in mode_blocks]
    return combined


# --- the owner reader: one row rule, one owner rule, read one match at a time through the primary key -----------------
# The rows every owner read takes: the owner's flagged rows of the read keys (_INPUT_KEYS) and the match row's play
# time (player MATCH_PLAYER, not flagged). owner_match_values takes the first owner id by name of a match that gives a
# value; owner_game_values takes the given owner id.
_INPUT_SET = frozenset(_INPUT_KEYS)
_MARKS = ",".join("?" * len(_INPUT_KEYS))
# every flagged row of one match (any key) and its match rows of the play time: the primary key's match_key prefix
_MATCH_ROWS = ("SELECT player, stat_key, value, source, is_owner FROM stat_values WHERE match_key = ? "
               "AND (is_owner = 1 OR (stat_key = ? AND player = ?))")
# the whole table in one pass (owner_match_values without match keys; step 8 dropped stat_values_owner_trend)
_ALL_ROWS = (f"SELECT match_key, player, stat_key, value, source, is_owner FROM stat_values "
             f"WHERE (is_owner = 1 AND stat_key IN ({_MARKS})) "
             f"OR (is_owner = 0 AND player = ? AND stat_key = ?)")


def _row(player, stat_key, value, source, owner) -> dict:
    return {"player": player, "stat_key": stat_key, "value": value, "source": source, "is_owner": owner}


def _taken(player, stat_key, owner) -> bool:
    """The row rule of owner_match_values: an owner row of a read key, or the match row's play time."""
    if owner == 1:
        return stat_key in _INPUT_SET
    return owner == 0 and stat_key == PLAY and player == stats_store.MATCH_PLAYER


def _owner_values(mrows: list[dict], player_id: str | None = None) -> dict | None:
    """Use the game's account. Only a match without an account can take the first owner by name with values."""
    values = site_values(mrows)
    if player_id is not None:
        return values.get(player_id)
    owners = sorted({r["player"] for r in mrows if r["is_owner"] and r["player"] in values
                     and r["source"] in SOURCES})
    return values[owners[0]] if owners else None


def owner_match_read(con: sqlite3.Connection, match_key: str,
                     player_id: str | None = None) -> tuple[dict | None, frozenset]:
    """One match of owner_match_values, read through the primary key: ({site key: the owner's value} or None, the
    sources of the owner's flagged rows of the match, any key). Read-only; a failed read raises."""
    rows, sources = [], set()
    for player, stat_key, value, source, owner in con.execute(_MATCH_ROWS, (match_key, PLAY,
                                                                            stats_store.MATCH_PLAYER)):
        if owner == 1:
            if player_id is not None and player != player_id:
                continue
            sources.add(source)
        if _taken(player, stat_key, owner):
            rows.append(_row(player, stat_key, value, source, owner))
    return _owner_values(rows, player_id), frozenset(sources)


# owner_aligned_reads: the match keys go in as one JSON list (one query for any number of matches); the rows of the
# _taken rule plus the owner's flagged rows of the 'site_aligned' source (any key: they tell that the match holds them)
_ALIGNED_ROWS = (f"SELECT match_key, player, stat_key, value, source, is_owner FROM stat_values "
                 f"WHERE match_key IN (SELECT value FROM json_each(?)) "
                 f"AND ((is_owner = 1 AND (stat_key IN ({_MARKS}) OR source = ?)) "
                 f"OR (is_owner = 0 AND player = ? AND stat_key = ?))")


def owner_aligned_reads(con: sqlite3.Connection, match_keys) -> dict[str | tuple[str, str | None], dict | None]:
    """Read (match key, player id) pairs in one query. A bare match key keeps the match-only rule.
    Each input key maps to the requested owner's values ({} without a value), or None without aligned rows."""
    requested = {}
    for key in match_keys or ():
        if isinstance(key, str):
            requested[key] = (key, None)
        elif (isinstance(key, tuple) and len(key) == 2 and isinstance(key[0], str)
              and (key[1] is None or isinstance(key[1], str))):
            requested[key] = key
    if not requested:
        return {}
    ordered = list(dict.fromkeys(mk for mk, _ in requested.values()))
    rows: dict[str, list[dict]] = {}
    aligned: set[tuple[str, str | None]] = set()
    for mk, player, stat_key, value, source, owner in con.execute(
            _ALIGNED_ROWS, (json.dumps(ordered), *_INPUT_KEYS, site_stats.SOURCE, stats_store.MATCH_PLAYER, PLAY)):
        if owner == 1 and source == site_stats.SOURCE:
            aligned.add((mk, player))
            aligned.add((mk, None))
        if _taken(player, stat_key, owner):
            rows.setdefault(mk, []).append(_row(player, stat_key, value, source, owner))
    return {key: (_owner_values(rows.get(mk, []), player) or {}) if (mk, player) in aligned else None
            for key, (mk, player) in requested.items()}


def owner_match_values(con: sqlite3.Connection, match_keys=None) -> dict[str, dict[str, float]]:
    """{match key: {site key: the owner's value}} over the owner's rows (one owner id per match: the first by name).
    `match_keys` limits the read: then only those matches are read, batched through the primary key. Without it the
    whole table is read in one pass. Read-only; a failed read raises."""
    out: dict = {}
    if match_keys is not None:
        ordered = list(dict.fromkeys(mk for mk in match_keys if isinstance(mk, str)))
        if not ordered:
            return out
        rows: dict[str, list[dict]] = {}
        for i in range(0, len(ordered), 400):
            chunk = ordered[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for mk, player, stat_key, value, source, owner in con.execute(
                    f"SELECT match_key, player, stat_key, value, source, is_owner FROM stat_values "
                    f"WHERE match_key IN ({marks}) AND (is_owner = 1 OR (stat_key = ? AND player = ?))",
                    (*chunk, PLAY, stats_store.MATCH_PLAYER)):
                if _taken(player, stat_key, owner):
                    rows.setdefault(mk, []).append(_row(player, stat_key, value, source, owner))
        for mk in ordered:
            mrows = rows.get(mk)
            if mrows:
                values = _owner_values(mrows)
                if values is not None:
                    out[mk] = values
        return out
    rows = {}
    for mk, player, stat_key, value, source, owner in con.execute(_ALL_ROWS, (*_INPUT_KEYS,
                                                                              stats_store.MATCH_PLAYER, PLAY)):
        rows.setdefault(mk, []).append(_row(player, stat_key, value, source, owner))
    for mk, mrows in rows.items():
        values = _owner_values(mrows)
        if values is not None:
            out[mk] = values
    return out


def owner_game_values(con: sqlite3.Connection, owners: dict, keys=SHOWN) -> dict[str, dict[str, float]]:
    """owner_match_values for known games: {match key: {site key: the owner's value}} for `owners` ({match key:
    the owner's player id, games.player_id}). The same row rule and site_values as owner_match_values, batched by
    owner id through the full primary key (match_key, player, stat_key), only the given owner id's rows (no owner id
    to find). `keys` limits the read to these site keys. A match without a value of them is left out."""
    by_player: dict[str, list[str]] = {}
    for mk, player in owners.items():
        if mk and player:
            by_player.setdefault(player, []).append(mk)
    if not by_player:
        return {}
    stored = _INPUT_KEYS if keys is SHOWN else _stored_keys(keys)
    stored_marks = ",".join("?" * len(stored))
    by_mk: dict[str, list[dict]] = {}
    owner_of: dict[str, str] = {}
    for player, mks in by_player.items():
        for i in range(0, len(mks), 400):
            chunk = mks[i:i + 400]
            marks = ",".join("?" * len(chunk))
            for mk, p, stat_key, value, source, owner in con.execute(
                    f"SELECT match_key, player, stat_key, value, source, is_owner FROM stat_values "
                    f"WHERE match_key IN ({marks}) AND player = ? AND stat_key IN ({stored_marks}) AND is_owner = 1",
                    (*chunk, player, *stored)):
                by_mk.setdefault(mk, []).append(_row(p, stat_key, value, source, owner))
                owner_of[mk] = player
    if not by_mk:
        return {}
    found_mks = list(by_mk)
    for i in range(0, len(found_mks), 400):
        chunk = found_mks[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for mk, p, stat_key, value, source, owner in con.execute(
                f"SELECT match_key, player, stat_key, value, source, is_owner FROM stat_values "
                f"WHERE match_key IN ({marks}) AND player = ? AND stat_key = ?",
                (*chunk, stats_store.MATCH_PLAYER, PLAY)):
            by_mk[mk].append(_row(p, stat_key, value, source, owner))
    out: dict = {}
    for mk, rows in by_mk.items():
        values = site_values(rows, keys).get(owner_of[mk])
        if values:
            out[mk] = values
    return out


def history_values(con: sqlite3.Connection, owners: dict) -> dict[str, dict[str, float]]:
    """owner_game_values with the kept stats alone, for the reads of a whole history that show no other. The same
    matches as the full read: a match counts as read when it holds any stat, so a match without a kept value takes the
    full read, and its other stats come along."""
    out = owner_game_values(con, owners, KEPT)
    bare = {mk: player for mk, player in owners.items() if KEPT_SET.isdisjoint(out.get(mk, ()))}
    if bare:
        out.update(owner_game_values(con, bare))
    return out


def player_values(con: sqlite3.Connection, match_keys, player_id: str | None) -> dict[str, dict[str, float]]:
    """Read a single account's history (history_values). Legacy game rows without a player id only have a match key:
    they take every stat (owner_match_values)."""
    if player_id is None:
        return owner_match_values(con, match_keys)
    return history_values(con, dict.fromkeys(match_keys, player_id))


PICKER_WINDOW = 10
PICKER_SERIES = 20

_OWNER_KEYS_CACHE: dict = {}
_OWNER_KEYS_LOCK = threading.Lock()


def _baseline_stamp() -> tuple[str, int | None, int | None]:
    """Identity of BASELINE_FILE for cache keying; (path, None, None) when missing or unreadable."""
    p = Path(BASELINE_FILE)
    try:
        st = os.stat(p)
    except OSError as exc:
        warn("band baseline", exc, "baseline file", once="site-baseline-file")
        return (str(p), None, None)
    return (str(p), st.st_mtime_ns, st.st_size)


def _build_owner_stat_keys(con: sqlite3.Connection, pid: int | None, playlist_name: str | None, now: datetime, *,
                           player_ids=None) -> tuple[dict, datetime | None]:
    """(owner_stat_keys' answer of the games up to `now`, the date of the newest game, also when it is after `now`)."""
    from backpost import matches, progress
    solo = pid is not None and is_solo(pid)
    ordered_keys: list[str] | None = None
    if pid is not None:
        owner = progress.owner_id(con, player_ids=player_ids)
        games = progress._stat_games(con, pid, owner)
        newest = games[-1]["when"] if games else None
        ordered_keys = [g["key"] for g in progress._until(games, now)]
        by_match = player_values(con, ordered_keys, owner)
    else:
        by_match = owner_match_values(con)
        newest = None
        if by_match:
            left_out = matches.average_out(con)
            order_map: dict[str, tuple] = {}
            excluded_mks: set[str] = set()
            for gid, played, guid, gkey in con.execute(
                    "SELECT id, played_at, match_guid, game_key FROM games ORDER BY played_at, id"):
                mk = stats_store.match_key(guid) or stats_store.match_key(gkey)
                if not mk:
                    continue
                when = timeutil.try_local(played)
                if when is not None:
                    newest = max(newest or when, when)
                if gid in left_out or (when is not None and when > now):
                    excluded_mks.add(mk)
                    continue
                if mk not in order_map:
                    order_map[mk] = (0, str(played or ""), gid)
            drop = excluded_mks - set(order_map)
            ordered_keys = sorted((mk for mk in by_match if mk not in drop),
                                  key=lambda mk: order_map.get(mk, (1, mk, 0)))
        else:
            ordered_keys = []
    series_by_key: dict[str, list[float]] = {k: [] for k in KEPT}
    for mk in ordered_keys:
        values = by_match.get(mk)
        if not values:
            continue
        for k in KEPT:
            if k in values:
                series_by_key[k].append(values[k])
    held: dict[str, int] = {k: len(v) for k, v in series_by_key.items() if v}
    if solo:
        for k in SOLO_HIDDEN:
            held.pop(k, None)
    stats = {k: {**_entry(k), "n": n} for k, n in sorted(held.items())}
    rows = []
    for k in KEPT:
        if solo and k in SOLO_HIDDEN:
            continue
        vals = series_by_key[k]
        last_slice = vals[-PICKER_WINDOW:]
        prev_slice = vals[-2 * PICKER_WINDOW:-PICKER_WINDOW]
        last_mean = round(sum(last_slice) / len(last_slice), 4) if last_slice else None
        before_mean = round(sum(prev_slice) / len(prev_slice), 4) if prev_slice else None
        change = round(last_mean - before_mean, 4) if last_mean is not None and before_mean is not None else None
        side = None
        if change is not None and change != 0 and pid is not None and not solo:
            better = better_side(pid, k)
            if better in ("higher", "lower"):
                side = "toward" if (change > 0) == (better == "higher") else "away"
        info = _entry(k)
        rows.append({"key": k, "label": info["label"], "short": info["short"], "info": info, "n": len(vals),
                     "last": last_mean, "before": before_mean, "change": change, "side": side,
                     "series": [round(v, 4) for v in vals[-PICKER_SERIES:]]})
    return {"ok": True, "playlist": playlist_name, "default": [k for k in quick_keys() if k in stats],
            "groups": _groups(stats), "stats": stats, "rows": rows}, newest


def owner_stat_keys(con: sqlite3.Connection, playlist=None, now: datetime | None = None, *, player_ids=None) -> dict:
    """The Progress page's Find a stat picker: every kept site key (KEPT, in SSL order), with its words, match count,
    and per-stat summary rows (last-10 mean, 10-before mean, change, side toward/away from the rank or None, and a
    short trend series). With `playlist` ("1v1" / "2v2" / "3v3") only the owner's analysed games of that playlist
    count; without one every playlist counts. A match dated after `now` counts nowhere, as in progress.stat_trend.
    Cached per database state (`stat_views._stamp`), playlist, account pick, and baseline file, while no match is dated
    after `now` (a corrected PC clock changes the answer, not the database); returns a copy so caller edits never alter
    the cache. Read-only; a failed read raises."""
    from backpost import matches, progress, stat_views
    pid = {name: p for p, name in matches.MMR_PLAYLISTS.items()}.get(str(playlist)) if playlist is not None else None
    playlist_name = matches.MMR_PLAYLISTS.get(pid)
    solo = pid is not None and is_solo(pid)
    picked = tuple(progress._clean_player_ids(player_ids))
    now = (now or datetime.now()).astimezone()
    stamp = stat_views._stamp(con)
    if stamp is not None:
        base_stamp = _baseline_stamp() if pid is not None and not solo else None
        cache_key = (stamp, pid, playlist_name, base_stamp, picked)
        slot = (stamp[0], pid, picked)
        with _OWNER_KEYS_LOCK:
            hit = _OWNER_KEYS_CACHE.get(slot)
            if hit and hit[0] == cache_key and (hit[2] is None or hit[2] <= now):
                return copy.deepcopy(hit[1])
    out, newest = _build_owner_stat_keys(con, pid, playlist_name, now, player_ids=picked or None)
    if stamp is not None and (newest is None or newest <= now):
        with _OWNER_KEYS_LOCK:
            stale = [k for k, v in _OWNER_KEYS_CACHE.items() if k[0] == stamp[0] and v[0][0] != stamp]
            for k in stale:
                _OWNER_KEYS_CACHE.pop(k, None)
            _OWNER_KEYS_CACHE[slot] = (cache_key, out, newest)
        return copy.deepcopy(out)
    return out


def match_stat_list(con: sqlite3.Connection, game_id, band: str | None = None, *, player_ids=None) -> dict:
    """Every site-set stat of one games row for the All stats tab (module docstring). {"ok": False, "error"} for an
    unknown game. Works on a read-only connection; writes nothing. `band`: optional whole band, exact step key or
    lobby_baseline.KEY (less `player_ids`, the accounts ticked in Setup); without one, the rank as the match started
    (rank_benchmarks.kickoff_rank), else the last reading."""
    from backpost import lobby_baseline, rank_benchmarks
    try:
        gid = int(game_id)
    except (TypeError, ValueError):  # silent: a bad id from the page is refused with player text
        return {"ok": False, "error": "Unknown match."}
    row = con.execute("SELECT playlist_id, team_size, player_id, match_guid FROM games WHERE id = ?", (gid,)).fetchone()
    if row is None:
        return {"ok": False, "error": "This match wasn't found."}
    if not (rank_benchmarks.is_valid_band(band)
            or lobby_baseline.picked(con, band, row[0], row[2], player_ids=player_ids)):
        band = (rank_benchmarks.kickoff_rank(con, row[0], row[2], row[3]) or {}).get("band")
    solo = is_solo(row[0], row[1])
    key = stats_store.match_key_for_game(con, gid)
    try:
        rows = stats_store.match_stats(con, key) if key else []
    except sqlite3.OperationalError as exc:  # a database before the stat table has no stats to list
        if not is_missing_table(exc):
            raise
        warn("stat_list", exc, "match stats read")
        rows = []
    # The kept stats only (KEPT)
    values = {pid: kept for pid, vals in site_values(rows).items()
              if (kept := {k: v for k, v in vals.items() if k in KEPT_SET})}
    # A team row keeps only the site's team keys (no percent or mean of the summed team row). No match row:
    # its play time is the time base of the per-minute, per-five-minute and percent stats, not the match length (the
    # hero's "4:23 played", matches.played_text); site_values keeps it as that base.
    if solo:
        values = {pid: filtered for pid, vals in values.items()
                  if pid != stats_store.MATCH_PLAYER and pid not in TEAM_WORDS
                  and (filtered := {k: v for k, v in vals.items() if k not in SOLO_HIDDEN})}
    else:
        values = {pid: ({k: v for k, v in vals.items() if k in TEAM_KEYS} if pid in TEAM_WORDS else vals)
                  for pid, vals in values.items() if pid != stats_store.MATCH_PLAYER}
    stats = {k: _entry(k) for k in sorted({k for v in values.values() for k in v})}
    meta = _meta(rows)
    if row[2] is not None:
        for player, details in meta.items():
            details["owner"] = player == row[2]
    out = {"ok": True, "game_id": gid, "players": _players(meta, values), "groups": _groups(stats),
           "stats": stats, "values": values}
    base = (band_baseline(con, row[0], band=band, player_id=row[2], player_ids=player_ids)
            if row[0] is not None and out["stats"] else None)
    return _with_variance(_with_baseline(out, con, row[0], band=band, base=base, player_id=row[2]), base=base)


# --- the variance column of All stats ---------------------------------------------------------------------------------
# A player's value minus the band baseline, as shown (the stat's unit and precision; a percent stat bare), with
# its side: 'better' or 'worse' against the stat's good direction, 'even' for a 0 difference, 'flat' for a stat with
# no better side. The direction comes from the shipped file's `directions` block (tools/band_baseline.py writes it:
# the GC to SSL trend, or the fixed core); nothing here computes one, and a key the block lacks is flat.
DIRECTIONS = ("higher", "lower")


def stat_directions(path=None) -> dict[str, str]:
    """{site key: 'higher' | 'lower'} of the shipped baseline file; flat keys and keys the file lacks are left out."""
    block = (baseline_data(path) or {}).get("directions")
    out = {}
    for key, d in (block if isinstance(block, dict) else {}).items():
        direction = d.get("direction") if isinstance(d, dict) else None
        if direction in DIRECTIONS:
            out[key] = direction
    return out


def _shown_or_num(value, words: dict | None):
    if words is not None:
        n = _num(value)
        return None if n is None else _as_shown(words, n)
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    return _num(value)


def range_side(value, lo, hi, direction: str | None, words: dict | None = None) -> str | None:
    """One range rule for a value against a rank's middle half (p25..p75, both ends included):
    'neutral' when lo <= value <= hi (as shown at the stat's precision when `words` is given), 'better' or 'worse'
    outside by `direction` ('higher' / 'lower'), None when `direction` has no better side or any bound is missing."""
    if direction not in DIRECTIONS:
        return None
    v, lo_v, hi_v = _shown_or_num(value, words), _shown_or_num(lo, words), _shown_or_num(hi, words)
    if v is None or lo_v is None or hi_v is None or lo_v > hi_v:
        return None
    if lo_v <= v <= hi_v:
        return "neutral"
    return "better" if (v > hi_v) == (direction == "higher") else "worse"


def variance(words: dict, value, base, direction: str | None, lo=None, hi=None) -> dict | None:
    """One variance cell: {diff (display units), text ("+2", "−307", "+50 s"), side, rank}; None without a value or a
    baseline. When `lo` and `hi` are given, `side` follows `range_side` ('neutral' inside [lo, hi], 'better'/'worse'
    outside); without a range, keeps 'even' / 'better' / 'worse'. A stat with no better side is always 'flat'.
    rank: the direction-corrected relative difference (diff / |baseline| as shown, plus when better) for a graded stat
    with a baseline that is not 0; None otherwise (a flat stat, a baseline of 0)."""
    from backpost import report_fmt
    value, base = _num(value), _num(base)
    if value is None or base is None:
        return None
    p = int(words.get("precision") or 0)
    shown_value, shown_base = _as_shown(words, value), _as_shown(words, base)
    d = shown_value - shown_base
    diff = 0 if d == 0 else int(d) if p == 0 else float(d)
    unit = words.get("unit") or ""
    # a 0 difference reads "0": no sign, no unit, no trailing decimals
    text = "0" if diff == 0 else report_fmt.change_text(diff, p, "" if unit in ("", "%") else f" {unit}")
    if direction not in DIRECTIONS:
        return {"diff": diff, "text": text, "side": "flat", "rank": None}
    sign = 1 if direction == "higher" else -1
    rside = range_side(value, lo, hi, direction, words)
    if rside is not None:
        side = rside
    else:
        side = "even" if diff == 0 else "better" if diff * sign > 0 else "worse"
    rank = round(float(sign * d / abs(shown_base)), 6) if shown_base else None
    return {"diff": diff, "text": text, "side": side, "rank": 0.0 if diff == 0 else rank}


def _as_shown(words: dict, value: float) -> Decimal:
    """A stored value as the All stats table shows it: times the scale, at the precision, half away from zero (the
    page's Intl.NumberFormat rounding: 346.5 shows 347, where Python's round gives 346)."""
    p = int(words.get("precision") or 0)
    scaled = Decimal(repr(float(value) * float(words.get("scale") or 1.0)))  # the page's double product
    return scaled.quantize(Decimal(1).scaleb(-p), rounding=ROUND_HALF_UP)


def _with_variance(out: dict, path=None, base: dict | None = None) -> dict:
    """out["variance"]: {player id: {site key: variance cell}} for the player rows. Team and match rows get none: the
    band baseline is a per-player median, and a team row holds the site's team values (TEAM_KEYS, the team's sums
    such as goals of both and shots of both, and the pooled shooting percentage), so a player's median says nothing
    about it; the match row holds only the play time."""
    base_vals = out.get("baseline") or {}
    lo_map = (base or {}).get("lo") or {}
    hi_map = (base or {}).get("hi") or {}
    # One better side in the whole app: an answer that carries `better` (_with_baseline, the
    # better_side rule) is graded by it; a hand-built answer without it keeps the file's directions block
    better = out.get("better")
    dirs = ({k: d for k, d in better.items() if d in DIRECTIONS} if isinstance(better, dict)
            else stat_directions(path)) if base_vals else {}
    kinds = {p["id"]: p["kind"] for p in out.get("players") or []}
    graded: dict = {}
    for pid, vals in (out.get("values") or {}).items():
        if kinds.get(pid) != "player":
            continue
        cells = {k: c for k, v in vals.items() if k in base_vals
                 and (c := variance(out["stats"].get(k) or _entry(k), v, base_vals[k], dirs.get(k),
                                    lo_map.get(k), hi_map.get(k))) is not None}
        if cells:
            graded[pid] = cells
    out["variance"] = graded
    return out
