"""Stat views over the owner's per-game values of the stat site's set.

- session_usual: a session's stats furthest from the owner's usual (proposal 5, the Session page);
- band_position: every shown stat's mean against the own band's middle half (proposal 3, the Progress page);
- new_highest: the lead stats a game set as the owner's highest (the Session line and Home's latest card). The Progress
  page's "Your highest" block left; its place is progress.moving's two trend lists.

Every value is a stat_list.SHOWN key (HIDDEN and the match row's play time left out) read the way every surface reads
it (stat_list.owner_game_values: site_values, with the shots >= goals floor, stat_list.sane_shots). The games are the
trends' games (progress._stat_games): the owner's analysed ranked 2v2 and 3v3 games, abandoned games left out, a game
without the owner's rows left out. Means, standard deviations, highest values and the band's p25, median and p75 of
site-set stats only: no stat of our own making. Words come from debrief.TEXT (`words` of each answer). Facts only: no
judgement and no advice.

The games and their values are read once per stored-match change (games, stat_values, abandoned matches and
database file identity) and kept for the process: every call after the first is a filter over that list. Callers that
miss that cache with the same stamp at the same time share one read (owner_games).
"""
from __future__ import annotations

import itertools
import math
import os
import sqlite3
import threading
from datetime import datetime

from backpost import db, report_fmt, stat_list
from backpost.logutil import warn

# One window on the card, the match view and Session: the usual is
# the same-playlist games before the session, the last USUAL_LAST of them (highlights.OWN_GAMES); no date window, so a
# player who plays a couple of days a week keeps a full usual after days off (it was the 30 days before)
USUAL_LAST = 20
USUAL_MIN = 10       # fewer usual games than this: the card's empty state
USUAL_ROWS = 10      # List A = first ten of stat_list.KEPT
SESSION_KEYS = stat_list.KEPT[:USUAL_ROWS]
SAME_SWING = 0.25    # "Same" = a change smaller than a quarter of the usual swing (sd)
SESSION_SORTS = ("rank", "toward", "away")
RECORD_MIN_BEFORE = 10  # a "New highest" needs this many earlier games that hold the stat
# The lead set of "New highest" (in this order): counts and rates whose highest reads as a feat (proposal 4), as site
# keys. Each is a feat (feat_keys); demolitions, distance driven, big pads stolen
# and behind the ball left (flat from GC to SSL), big pads collected came in. Average speed is a feat only
# through its twin (the percent of supersonic decides); it stays in the rest, beside the Supersonic card.
# The kept stats (stat_list.KEPT); _holders keeps those whose larger value is a feat.
LEAD_KEYS = stat_list.KEPT
# A ratio of counted events is a highest (Your highest, New highest) only from a game whose denominator reaches a
# minimum; below it the game holds no highest of that stat (its other stats are not affected). A missing denominator
# counts as 0. {site key: (denominator site key, minimum)}.
#   key                               denominator               min  why
#   core.shooting_percentage          core.shots                5    1 goal from 1 shot is 100 %; a typical game has
#                                                                    about 3 shots, so 5 is a game with real volume
#   movement.avg_powerslide_duration  movement.count_powerslide 10   one or two long slides make a false high average;
#                                                                    a usual game has 30 to 100 presses (no feat
#                                                                    today; kept for a band file that grades it higher)
# Not in the map: percent-of-time stats and time averages (avg speed, distances, percent_*) run over the whole game;
# boost.bcpm is per minute of play time (no events), and the play time is not among the view's values;
# positioning.avg_distance_to_ball_(no_)possession are averages over possession time, which is not a stored value.
RATIO_MIN = {"core.shooting_percentage": ("core.shots", 5),
             "movement.avg_powerslide_duration": ("movement.count_powerslide", 10)}
# A stat holds a highest (Your highest, New highest) only when more of
# it is a feat: its direction is "higher" by the band file's grading rule: a fixed core, every other
# stat by its GC to SSL band trend, one direction for both playlists, as the All stats variance column grades it.
# feat_keys reads the `directions` block of the shipped band file (stat_list.baseline_data; tools/band_baseline.py
# writes it), so both surfaces follow one table. FEAT_FALLBACK is that block's "higher" set as the first block
# held it (average speed takes its twin's verdict); it holds while the shipped file has no block or
# cannot be read. A lower or flat stat (a goal against, a demolition taken, boost lost, a role share, distance driven)
# holds none; the band block and the trends keep every stat.
FEAT_FALLBACK = frozenset({
    "core.goals", "core.assists", "core.saves", "core.score", "core.shots", "core.shooting_percentage",
    "boost.amount_collected", "boost.amount_collected_big", "boost.amount_stolen", "boost.amount_stolen_big",
    "boost.bcpm", "boost.count_collected_big", "boost.count_stolen_small", "movement.avg_speed",
    "movement.avg_speed_percentage", "movement.count_powerslide", "movement.percent_supersonic_speed",
    "movement.time_supersonic_speed"})


def feat_keys() -> frozenset:
    """The site keys whose larger value is a feat: "higher" in the shipped band file's directions block, else
    FEAT_FALLBACK."""
    block = (stat_list.baseline_data() or {}).get("directions")
    if isinstance(block, dict) and block:
        return frozenset(k for k, d in block.items() if isinstance(d, dict) and d.get("direction") == "higher")
    return FEAT_FALLBACK


# The stats the band block shows first (mock 3). The kept stats (stat_list.KEPT), which are all a view shows.
BAND_LEAD = stat_list.KEPT
# The band above is "at the band" when its median lies within this many usual standard deviations of
# the usual mean (no direction then); the card's shared axis reaches at least +-2 (USUAL_AXIS_MIN, with a 0.25 margin).
AT_BAND = 0.1
USUAL_AXIS_MIN = 2.25
# The words of "This session and your usual", laid over debrief.TEXT's (the card's own; debrief.TEXT
# keeps its keys for the payloads that carry them). "{gap}" is a value in the stat's own unit.
USUAL_TEXT = {
    # The window is your last USUAL_LAST games of the playlist before the session ({n}: how many there are)
    "usual_legend": "Usual: your mean per game in your last {n} {mode} games before this session. This session: "
                    "{games} {mode} {games_word} with replays, {won} won, {lost} lost.",
    "usual_thin": "Your usual needs {need} {mode} games before this session. You have {n}.",
    "usual_game": "game", "usual_games": "games",
    "usual_tonight": "This session",
    "usual_against": "Against {band}",
    "usual_key_bar_b": "This session’s mean", "usual_key_bar": ", from your usual (0) to the bar’s end",
    "usual_key_band_b": "{band} {mode}",
    "usual_key_band": ", the band above your {own}: the median player in {n} public ranked {mode} replays",
    "usual_key_band_dates": ", replays of {from} to {to}",
    "usual_key_zero_b": "0", "usual_key_zero": " = your usual",
    "usual_key_range_b": "Your usual range", "usual_key_range": ", −1 to +1: two thirds of your usual games fall in it",
    "usual_key_unit_b": "1 on the scale", "usual_key_unit": " = one standard deviation of your usual games of that stat",
    "usual_axis": "lower than your usual  ←  0  →  higher than your usual", "usual_axis_zero": "0 usual",
    "usual_toward": "toward", "usual_past": "past", "usual_away": "away", "usual_at": "at the band",
    # The gap names no target: this session's mean under or over the band (named in the column
    # head and the row's small line), in the stat's unit
    "usual_under": "{gap} under", "usual_over": "{gap} over",
    "usual_no_band": "no number",
    # The foot is one line with the direction words only
    "usual_foot": "toward: between 0 and the band. past: beyond the band. away: the other side of 0. at the band: "
                  "within 0.1 of your usual.",
    "usual_foot_none": "No {band} number: {stats}.",
    "usual_hover": "{stat}, each game of this session: {values}",
    # A mixed session's card names the games of the other playlist it leaves out
    "usual_left_one": "{n} {mode} game is not in this card.", "usual_left_many": "{n} {mode} games are not in this card.",
    # The session's matches of the card's playlist with no read replay (missing, or skipped: a forfeit's replay
    # exists but is skipped as "Ended early"), which the card leaves out (app._session_usual)
    "usual_no_replay_one": "{n} match with no replay stats is not in this card.",
    "usual_no_replay_many": "{n} matches with no replay stats are not in this card.",
}
# The Progress words of the band block, laid over debrief.TEXT's.
PROGRESS_TEXT = {
    # The band card says "average", never "mean" or "analysed"
    "band": {"band_no_band": "No {mode} numbers for your rank yet.",
             "band_none": "No {mode} stats in this range yet. Stats come when a replay is read.",
             "band_legend": "Shaded: the middle half of {band} {mode} players (25th to 75th percentile). Tick: their "
                            "median. Dot: your average over {n} games."},
}
WORD_KEYS = {
    "usual": ("usual_title", "usual_legend", "usual_thin", "usual_tonight", "usual_usual", "usual_change",
              "new_highest"),
    "band": ("band_title", "band_rank", "band_legend", "band_above", "band_middle", "band_below", "band_of", "band_place_above",
             "band_place_middle", "band_place_below", "band_range", "band_more", "band_less", "band_none",
             "band_no_band"),
}

_CACHE: dict = {}  # database path -> (stamp, games, (turn before, turn after) its stamp read)
_LOADS: dict = {}  # database path -> [_Load]: the reads of owner_games in flight, one per stamp
_TURNS = itertools.count(1)
_LOCK = threading.Lock()


def words(part: str) -> dict:
    """The debrief.TEXT words one view's surface prints (the usual card: with USUAL_TEXT laid over them)."""
    from backpost import debrief
    out = {k: debrief.TEXT[k] for k in WORD_KEYS[part]}
    return {**out, **USUAL_TEXT} if part == "usual" else {**out, **PROGRESS_TEXT.get(part, {})}


def shown_keys() -> list[str]:
    """Every key a view may show, in the registry's order: the kept stats (stat_list.KEPT) of SHOWN less the
    match row's play time."""
    return [k for k in stat_list.SITE_STATS if k in stat_list.KEPT_SET and k in stat_list.SHOWN and k != stat_list.PLAY]


# ---------------------------------------------------------------- the games

def _stamp(con) -> tuple | None:
    """Cache key of the connection's main database: file identity (st_dev, st_ino), `games` rows, `stat_values`
    write counter (`meta.stat_values_rev`), and abandoned `matches` rows; None in memory, when the file cannot be
    stat'd, or when `meta` is missing. Live-match writes that store no game, stat_values or abandoned row keep the
    cache warm."""
    path = next((r[2] for r in con.execute("PRAGMA database_list") if r[1] == "main"), "") or ""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError as exc:
        warn("stat_views", exc, "database stat", once="stat-views-stat")
        return None
    file_id = (st.st_dev, st.st_ino)
    rev = db.stat_values_rev(con)
    if rev is None:
        return None
    g_rows = tuple(tuple(r) for r in con.execute(
        "SELECT id, played_at, won, playlist_id, player_id, match_guid, game_key, own_score, opp_score, duration_s "
        "FROM games ORDER BY id"
    ).fetchall())
    try:
        ab_rows = tuple(tuple(r) for r in con.execute(
            "SELECT id, game_id, match_guid FROM matches WHERE outcome = 'abandoned' ORDER BY id"
        ).fetchall())
    except sqlite3.OperationalError as exc:
        if stat_list.is_missing_table(exc):
            warn("stat_views", exc, "abandoned stamp read", once="stat-views-abandoned")
            ab_rows = ()
        else:
            raise
    return (path, file_id, g_rows, rev, ab_rows)


class _Load:
    """One read of owner_games in flight for one stamp. Its caller reads; the callers with the same stamp wait for
    `done`, then take `games` (None: that read raised)."""
    __slots__ = ("stamp", "done", "games")

    def __init__(self, stamp):
        self.stamp, self.done, self.games = stamp, threading.Event(), None


def owner_games(con: sqlite3.Connection) -> list[dict]:
    """The owner's analysed ranked games with values, oldest first: {game_id, key, when (aware local), won,
    playlist_id, mode ("2v2"), own, opp, values: {site key: value}}. Read once per database change.

    pywebview answers each page call on a thread of its own, so pages that open together (Home and Session at a game
    close) miss the cache together. The first caller with a stamp reads, on its own connection; the callers with the
    same stamp wait for its games and share no connection. When that read raises, its waiters are released and each
    starts again from a new stamp. A late result of an older stamp never replaces a newer one in the cache (_keep)."""
    while True:
        with _LOCK:
            before = next(_TURNS)
        stamp = _stamp(con)
        if not stamp:
            return _read_games(con)
        with _LOCK:
            after = next(_TURNS)
        path = stamp[0]
        with _LOCK:
            hit = _CACHE.get(path)
            if hit and hit[0] == stamp:
                return hit[1]
            loads = _LOADS.setdefault(path, [])
            load = next((x for x in loads if x.stamp == stamp), None)
            lead = load is None
            if lead:
                load = _Load(stamp)
                loads.append(load)
        if not lead:
            load.done.wait()
            if load.games is not None:
                return load.games
            continue  # that read raised: the database may have moved on since this stamp
        try:
            games = _read_games(con)
            load.games = games
            _keep(path, stamp, games, (before, after))
            return games
        finally:
            # Always: a waiter that is never released hangs its page call
            with _LOCK:
                loads = _LOADS.get(path, [])
                if load in loads:
                    loads.remove(load)
                if not loads:
                    _LOADS.pop(path, None)
            load.done.set()


def _keep(path: str, stamp: tuple, games: list[dict], turns: tuple[int, int]) -> None:
    """Cache `games` of `stamp`, read between `turns`. A stamp read that began after another ended sees the same
    database or a newer one; two stamp reads that overlap give no order. So the games replace the cached ones when
    their stamp read began after the cached one ended or holds the same stamp; are dropped when it ended before the
    cached one began (a late result of an older stamp); and the cache is emptied when the two overlap with different
    stamps (the next read loads again)."""
    with _LOCK:
        hit = _CACHE.get(path)
        if hit is None:
            _CACHE[path] = (stamp, games, turns)
            return
        held = hit[2]
        if turns[1] < held[0]:
            return
        if held[1] < turns[0] or hit[0] == stamp:
            _CACHE[path] = (stamp, games, turns)
        else:
            _CACHE.pop(path, None)


def _read_games(con) -> list[dict]:
    from backpost import matches, progress
    owner = progress.owner_id(con)
    abandoned = matches.abandoned_ids(con)
    found = []
    for pid, mode in matches.MMR_PLAYLISTS.items():
        found += [{**g, "playlist_id": pid, "mode": mode}
                  for g in progress._stat_games(con, pid, owner, abandoned=abandoned)]
    scores = {gid: (own, opp) for gid, own, opp in con.execute(
        "SELECT id, own_score, opp_score FROM games WHERE player_id IS ?", (owner,))}
    values = stat_list.owner_game_values(con, {g["key"]: owner for g in found})
    out = []
    for g in found:
        got = values.get(g["key"])
        if not got:
            continue
        own, opp = scores.get(g["game_id"], (None, None))
        solo = stat_list.is_solo(g["playlist_id"])
        shown = {k: v for k, v in got.items()
                 if k in stat_list.SHOWN and k != stat_list.PLAY and not (solo and k in stat_list.SOLO_HIDDEN)}
        out.append({**g, "own": own, "opp": opp, "values": shown})
    out.sort(key=lambda g: (g["when"], g["game_id"]))
    return out


# ---------------------------------------------------------------- numbers and words

def _w(key: str) -> dict:
    return stat_list.SITE_STATS[key]


def _scale(key: str) -> float:
    return float(_w(key).get("scale") or 1.0)


def _precision(key: str, *values) -> int:
    """The registry precision; a mean of a plain count under 10 (goals 1.7) keeps one decimal."""
    w = _w(key)
    p = int(w.get("precision") or 0)
    shown = [abs(v * _scale(key)) for v in values if v is not None]
    if p == 0 and not w.get("unit") and shown and max(shown) < 10:
        return 1
    return p


def _row_precision(key: str, mean: float) -> int:
    """The decimal digits a Progress peers row shows, read from the one formatter (report_fmt.shown_number with
    mean=True, the twin of ui/src/format.ts num / Progress.tsx digitsOf)."""
    pr = int(_w(key).get("precision") or 0)
    shown = report_fmt.shown_number(mean * _scale(key), pr, mean=True)
    return len(shown.split(".", 1)[1]) if "." in shown else pr


def _show(key: str, value, precision: int):
    """A stored value in display units at `precision` (an int at 0); None for None."""
    if value is None:
        return None
    v = round(value * _scale(key), precision)
    v = int(v) if precision == 0 else v
    return 0 if v == 0 else v


def _text(key: str, value, precision: int) -> str | None:
    from backpost import highlights
    return highlights.number_text({**_w(key), "precision": precision}, value)


def _mean_text(key: str, value) -> str | None:
    """A mean over games as the usual table shows it, the same text as "Stats per game" shows for
    the stat (format.ts num with mean, withUnit): report_fmt.shown_number by the decimal rule (the registry precision;
    one decimal more only for a whole-number stat under 10: 0.7 goals, but 54 km/h and 20 shots) and
    report_fmt.with_unit (a no-break space before the unit). None for None."""
    if value is None:
        return None
    w = _w(key)
    shown = report_fmt.shown_number(value * _scale(key), int(w.get("precision") or 0), mean=True)
    return report_fmt.with_unit(shown, w.get("unit") or "")


def _mean_show(key: str, value):
    """The number of _mean_text's text (an int when it is whole at registry precision 0); None for None."""
    from backpost import highlights
    return highlights._shown(_w(key), value, mean=True)


def _mean_diff(key: str, a, b):
    """The change the two shown means give (_mean_show numbers a minus b), with as many decimals as the finer of the
    two (a usual of 0.7 against 3 reads +2.3); None when one is missing."""
    if a is None or b is None:
        return None
    p = int(_w(key).get("precision") or 0)
    fine = any(isinstance(x, float) and x != int(x) for x in (a, b))
    d = round(a - b, max(p, 1 if fine else 0))
    d = int(d) if p == 0 and d == int(d) else d
    return 0 if d == 0 else d


def _diff_text(key: str, diff, precision: int) -> str | None:
    from backpost import highlights
    return highlights.diff_text({**_w(key), "precision": precision}, diff)


def _gap_size(key: str, gap, precision: int) -> str | None:
    """The size of a gap between two values (stored units) as the one change formatter gives it, unsigned: a
    percent stat bare ("3 under", not "3% under"), any other unit kept ("12 km/h under")."""
    from backpost import highlights, report_fmt
    w = {**_w(key), "precision": precision}
    shown = highlights._shown(w, gap)
    return None if shown is None else report_fmt.change_text(shown, precision, highlights._unit(w), sign=False)


def _mean(values: list[float]) -> float:
    return sum(values) / len(values)


def _sd(values: list[float], mean: float) -> float:
    """The sample standard deviation (n - 1); 0 for one value."""
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1)) if len(values) > 1 else 0.0


# ---------------------------------------------------------------- New highest

def _holders(games: list[dict], key: str) -> list[dict]:
    """The games that may hold `key`'s highest: none when more of it is no feat (feat_keys); else the games
    that hold the value and, for a RATIO_MIN key, reach its minimum."""
    if key not in feat_keys():
        return []
    den, low = RATIO_MIN.get(key, (None, 0))
    return [g for g in games if key in g["values"] and (den is None or (g["values"].get(den) or 0) >= low)]


SOLO_POOL = 10  # 1v1 holds its own New highest pool; 2v2 and 3v3 share one


def _record_pool(game: dict) -> str:
    """The New highest pool of a game: "1v1" for playlist SOLO_POOL, else "team" (2v2 and 3v3 together)."""
    return "1v1" if game.get("playlist_id") == SOLO_POOL else "team"


def new_highest(con: sqlite3.Connection, game_ids) -> list[dict]:
    """The lead stats (LEAD_KEYS) whose highest of all the owner's games in a pool (scope "all"; _record_pool: 1v1
    alone, 2v2 and 3v3 together) is one of `game_ids` and beat every earlier game of that pool, with at least
    RECORD_MIN_BEFORE earlier games of the pool holding the stat (a first game sets no record):
    [{key, label, text, game_id}] in LEAD_KEYS order (the team pool before the 1v1 pool for one key)."""
    ids = {int(g) for g in game_ids or [] if isinstance(g, int) and not isinstance(g, bool)}
    if not ids:
        return []
    games = owner_games(con)
    out = []
    for key in LEAD_KEYS:
        pools: dict[str, list[dict]] = {}
        for g in _holders(games, key):
            pools.setdefault(_record_pool(g), []).append(g)
        for pool in ("team", "1v1"):
            holders = pools.get(pool)
            if not holders:
                continue
            best = sorted(holders, key=lambda g: (-g["values"][key], g["when"], g["game_id"]))[0]
            if best["game_id"] not in ids:
                continue
            earlier = [g for g in holders if (g["when"], g["game_id"]) < (best["when"], best["game_id"])]
            if len(earlier) < RECORD_MIN_BEFORE:
                continue
            p = int(_w(key).get("precision") or 0)
            out.append({"key": key, "label": _w(key)["label"], "text": _text(key, best["values"][key], p),
                        "game_id": best["game_id"]})
    return out


# ---------------------------------------------------------------- Session and your usual

def _session_games(games: list[dict], game_ids) -> list[dict]:
    ids = {int(g) for g in game_ids or [] if isinstance(g, int) and not isinstance(g, bool)}
    return [g for g in games if g["game_id"] in ids]


def band_against(key: str, t_mean: float, u_mean: float, sd: float, median, precision: int) -> dict | None:
    """One row's band mark and words (stored units in). The scale is the usual's: 0 = the usual mean, 1 = one
    usual standard deviation. {band_value (display units), band_text, band_pos (the band's place on the scale),
    direction, direction_text, gap_text}; None when the usual has no spread (sd 0) or the band gives no value.
    direction: "at" (the band within AT_BAND of the usual, or equal to this session at the shown precision), "away"
    (this session on the other side of 0 from the band, or at 0), "toward" (between 0 and the band), "past" (beyond the
    band on the same side). The gap is |band - this session| in the stat's own unit at `precision`; its words say
    whether this session is under or over the band ("105 under"), never a target."""
    if median is None or not sd or sd <= 0 or not math.isfinite(sd):
        return None
    t_pos = (t_mean - u_mean) / sd
    b_pos = (median - u_mean) / sd
    left = abs(median - t_mean)
    if abs(b_pos) < AT_BAND or _show(key, left, precision) == 0:
        direction = "at"
    elif t_pos * math.copysign(1, b_pos) <= 0:
        direction = "away"
    elif abs(t_pos) <= abs(b_pos):
        direction = "toward"
    else:
        direction = "past"
    gap = None if direction == "at" else ("usual_under" if t_mean < median else "usual_over")
    return {"band_value": round(median * _scale(key), 4), "band_text": _text(key, median, precision),
            "band_pos": round(b_pos, 3), "direction": direction, "direction_text": USUAL_TEXT[f"usual_{direction}"],
            "gap_text": USUAL_TEXT[gap].format(gap=_gap_size(key, left, precision)) if gap else None}


_NO_BAND = {"band_value": None, "band_text": None, "band_pos": None, "direction": None, "direction_text": None,
            "gap_text": None, "side": None}


def _playlist_of(mode: str):
    """The playlist id of a mode name ("2v2"); None for an unknown one."""
    from backpost import rank_benchmarks as rb
    return next((p for p, m in rb.PLAYLIST_LABELS.items() if m == mode), None)


def usual_axis(rows: list[dict]) -> float:
    """The half width of the card's one shared scale: every bar end (`pos`) and band mark (`band_pos`) fits, on
    a 0.5 step with a 0.25 margin, never under USUAL_AXIS_MIN (so the axis shows at least -2 to +2)."""
    far = max([abs(r[k]) for r in rows for k in ("pos", "band_pos") if isinstance(r.get(k), (int, float))] or [0.0])
    return max(USUAL_AXIS_MIN, math.ceil(far * 2) / 2 + 0.25)


def _picked_band(con, mode: str, band: str | None = None) -> tuple[dict | None, dict]:
    """({key, label, own_label, mode, n_replays, from, to} of the picked band, or the band above when band is
    None) and that band's baseline cell. None (and {}) for 1v1 (no rank data), at the top band with no pick, for an
    unknown band, or when the shipped baseline holds no stat of that band."""
    from backpost import rank_benchmarks as rb
    pid = _playlist_of(mode)
    if pid is None or stat_list.is_solo(pid):
        return None, {}
    target = band if isinstance(band, str) and band in rb.BAND_ORDER else rb.band_above(con, pid)
    cell = stat_list.band_cell(pid, target) if target else {}
    if not cell:
        return None, {}
    data = stat_list.baseline_data() or {}
    raw = ((data.get("playlists") or {}).get(str(pid)) or {}).get(target) or {}
    dates = data.get("replay_dates") if isinstance(data.get("replay_dates"), dict) else {}
    n = raw.get("n_replays") if isinstance(raw, dict) else None
    return ({"key": target, "label": rb.LABELS.get(target, target), "own_label": rb.own_label(con, pid), "mode": mode,
             "n_replays": n if isinstance(n, int) and not isinstance(n, bool) else None,
             "from": dates.get("from"), "to": dates.get("to")}, cell)


def _band_above(con, mode: str) -> tuple[dict | None, dict]:
    """The band above the own band of the playlist and its baseline cell."""
    return _picked_band(con, mode, None)


def _change_side(val: float, u_mean: float, sd: float, ssl_med, change) -> str | None:
    """"same" when |val - u_mean| < SAME_SWING * sd or when the shown change is 0 (the two shown numbers are
    equal); "toward" when moved the way SSL sits; "away" the other way; None when no SSL median exists (1v1 before
    rank data)."""
    if ssl_med is None:
        return None
    if change == 0 or sd <= 0 or abs(val - u_mean) < SAME_SWING * sd:
        return "same"
    diff = val - u_mean
    to_ssl = ssl_med - u_mean
    if to_ssl == 0:
        return "away"
    return "toward" if diff * to_ssl > 0 else "away"


def _ssl_word(val: float, ssl_med) -> str | None:
    """"Higher" or "Lower" comparing value against the SSL median; None when equal or no SSL median."""
    if ssl_med is None:
        return None
    if val > ssl_med:
        return "Higher"
    if val < ssl_med:
        return "Lower"
    return None


def _majority_session(games: list[dict], game_ids):
    """(mode, tonight, usual, left_out, ids) for a session's analysed games, or None when no game holds values."""
    tonight_all = _session_games(games, game_ids)
    if not tonight_all:
        return None
    counts: dict = {}
    for g in tonight_all:
        counts[g["mode"]] = counts.get(g["mode"], 0) + 1
    mode = max(counts, key=lambda m: (counts[m], -min(i for i, g in enumerate(tonight_all) if g["mode"] == m)))
    tonight = [g for g in tonight_all if g["mode"] == mode]
    start = tonight[0]["when"]
    ids = {g["game_id"] for g in tonight_all}
    before = [g for g in games if g["mode"] == mode and g["game_id"] not in ids and g["when"] < start]
    usual = sorted(before, key=lambda g: g["when"])[-USUAL_LAST:]
    left_out = [{"mode": m, "games": counts[m]} for m in sorted(counts) if m != mode]
    return mode, tonight, usual, left_out, ids


def session_usual(con: sqlite3.Connection, game_ids, *, band: str | None = None,
                  sort: str | None = None) -> dict | None:
    """The Session table (list A = first ten of stat_list.KEPT): This session, Usual (20 games before, min 10,
    same majority playlist), Change ("same" within 0.25 usual sd or when the shown change is 0, "toward"/"away" vs
    SSL), the picked rank's number (default rank above), the SSL number and "Higher"/"Lower" (session vs SSL). Three
    sort keys: "rank" (gap to picked rank, largest first), "toward" (largest move toward), "away" (largest move
    away). 1v1 shows Usual and Change only (no rank columns, change without side) until 1v1 rank data exists."""
    games = owner_games(con)
    picked = _majority_session(games, game_ids)
    if picked is None:
        return None
    mode, tonight, usual, left_out, ids = picked
    base = {"ok": True, "mode": mode, "n": len(usual), "need": USUAL_MIN, "games": len(tonight),
            "won": sum(1 for g in tonight if g["won"] is True), "lost": sum(1 for g in tonight if g["won"] is False),
            "left_out": left_out, "new": new_highest(con, sorted(ids)), "words": words("usual")}
    if len(usual) < USUAL_MIN:
        return {**base, "state": "thin", "rows": []}
    pid = _playlist_of(mode)
    solo = pid is not None and stat_list.is_solo(pid)
    band_info, cell = (None, {}) if solo else _picked_band(con, mode, band)
    ssl_cell = {} if solo or pid is None else stat_list.band_cell(pid, "ssl")
    rows = []
    for key in SESSION_KEYS:
        if solo and key in stat_list.SOLO_HIDDEN:
            continue
        t_vals = [g["values"][key] for g in tonight if key in g["values"]]
        u_vals = [g["values"][key] for g in usual if key in g["values"]]
        if not t_vals or len(u_vals) < USUAL_MIN:
            continue
        u_mean = _mean(u_vals)
        sd = _sd(u_vals, u_mean)
        if sd <= 0:
            continue
        t_mean = _mean(t_vals)
        z = abs(t_mean - u_mean) / sd
        p = _precision(key, t_mean, u_mean)
        t_shown, u_shown = _mean_show(key, t_mean), _mean_show(key, u_mean)
        change = _mean_diff(key, t_shown, u_shown)
        scale = _scale(key)
        band_entry = cell.get(key) or {}
        band_med = band_entry.get("median")
        bp25, bp75 = stat_list._num(band_entry.get("p25")), stat_list._num(band_entry.get("p75"))
        against = band_against(key, t_mean, u_mean, sd, band_med, p) or _NO_BAND
        if against["direction"] is not None:
            better = stat_list.better_side(pid, key) if pid is not None else None
            against = {**against, "side": stat_list.range_side(t_mean, bp25, bp75, better, _w(key))}
        else:
            against = {**against, "side": None}
        ssl_med = (ssl_cell.get(key) or {}).get("median")
        c_side = _change_side(t_mean, u_mean, sd, ssl_med, change)
        b_width = (bp75 - bp25) if (bp25 is not None and bp75 is not None and bp75 > bp25) else sd
        rank_gap = abs(t_mean - band_med) / b_width if band_med is not None and b_width > 0 else None
        toward_score = z if c_side == "toward" else (-z if c_side == "away" else 0.0)
        rows.append({"key": key, "label": _w(key)["label"], "short": stat_list.short_name(key),
                     "unit": _w(key).get("unit") or "",
                     "tonight": t_shown, "usual": u_shown,
                     "sd": round(sd * scale, 4), "lo": round((u_mean - sd) * scale, 4),
                     "hi": round((u_mean + sd) * scale, 4), "change": change,
                     "change_side": c_side,
                     "tonight_text": _mean_text(key, t_mean), "usual_text": _mean_text(key, u_mean),
                     "change_text": _diff_text(key, change, int(_w(key).get("precision") or 0)),
                     "z": round(z, 2), "pos": round((t_mean - u_mean) / sd, 3),
                     "rank_gap": round(rank_gap, 4) if rank_gap is not None else None,
                     "ssl_value": round(ssl_med * scale, 4) if ssl_med is not None else None,
                     "ssl_text": _text(key, ssl_med, p) if ssl_med is not None else None,
                     "ssl_word": _ssl_word(t_mean, ssl_med),
                     "_toward": toward_score,
                     **against,
                     "dots": [{"value": round(g["values"][key] * scale, 4), "text": _text(key, g["values"][key], p),
                               "won": g["won"], "game_id": g["game_id"]} for g in tonight if key in g["values"]]})
    active_sort = sort if sort in SESSION_SORTS else "rank"
    if active_sort == "toward":
        rows.sort(key=lambda r: (r["change_side"] != "toward", -r["_toward"], r["key"]))
    elif active_sort == "away":
        rows.sort(key=lambda r: (r["change_side"] != "away", r["_toward"], r["key"]))
    else:
        rows.sort(key=lambda r: (r["rank_gap"] is None, -(r["rank_gap"] or 0.0), -r["z"], r["key"]))
    for r in rows:
        r.pop("_toward", None)
    sorts = []
    if band_info:
        sorts.append({"key": "rank", "label": band_info["label"]})
    if ssl_cell:
        sorts += [{"key": "toward", "label": "Toward SSL"}, {"key": "away", "label": "Away from SSL"}]
    return {**base, "state": "ready", "rows": rows, "band": band_info, "sort": active_sort, "sorts": sorts,
            "axis": usual_axis(rows)}


def session_games(con: sqlite3.Connection, game_ids) -> dict | None:
    """Per-game table of the session: per game (with its result) and per kept stat (all 13, 12 in 1v1), each
    game's value and its side against the usual ("toward", "away", "same", or None; "same" also when the cell shows
    the usual's number); plus session mean and usual."""
    from backpost import highlights
    games = owner_games(con)
    picked = _majority_session(games, game_ids)
    if picked is None:
        return None
    mode, tonight, usual, _left_out, _ids = picked
    pid = _playlist_of(mode)
    solo = pid is not None and stat_list.is_solo(pid)
    ssl_cell = {} if solo or pid is None else stat_list.band_cell(pid, "ssl")
    headers = [{"game_id": g["game_id"], "won": g["won"], "own": g["own"], "opp": g["opp"],
                "result": "Win" if g["won"] is True else "Loss" if g["won"] is False else None} for g in tonight]
    rows = []
    for key in stat_list.KEPT:
        if solo and key in stat_list.SOLO_HIDDEN:
            continue
        t_vals = [g["values"][key] for g in tonight if key in g["values"]]
        u_vals = [g["values"][key] for g in usual if key in g["values"]]
        u_mean = _mean(u_vals) if len(u_vals) >= USUAL_MIN else None
        u_sd = _sd(u_vals, u_mean) if u_mean is not None else 0.0
        t_mean = _mean(t_vals) if t_vals else None
        ssl_med = (ssl_cell.get(key) or {}).get("median")
        scale = _scale(key)
        pr = int(_w(key).get("precision") or 0)
        cells = []
        for g in tonight:
            val = g["values"].get(key)
            shown_change = highlights.shown_diff(_w(key), val, u_mean, mean=True)
            side = (_change_side(val, u_mean, u_sd, ssl_med, shown_change)
                    if (val is not None and u_mean is not None) else None)
            cells.append({"game_id": g["game_id"], "won": g["won"],
                          "value": round(val * scale, 4) if val is not None else None,
                          "text": _text(key, val, pr) if val is not None else None,
                          "side": side})
        rows.append({"key": key, "label": _w(key)["label"], "short": stat_list.short_name(key),
                     "unit": _w(key).get("unit") or "",
                     "mean": _mean_show(key, t_mean), "mean_text": _mean_text(key, t_mean),
                     "usual": _mean_show(key, u_mean), "usual_text": _mean_text(key, u_mean),
                     "cells": cells})
    return {"ok": True, "mode": mode, "n": len(usual), "need": USUAL_MIN, "games": headers, "rows": rows}


# ---------------------------------------------------------------- You and <band>

def band_end_texts(key: str, mean: float, lo: float, hi: float, place: str, p: int, pr: int) -> tuple:
    """(mean_text, lo_text, hi_text) of one band row. The mean prints at `p`, the band ends at `pr`. A mean inside the
    band, or one that prints apart from both ends, keeps them. A mean outside the band that prints as an end ("4%"
    beside "4% to 7%" and "below the middle half") makes all three take one digit more than the mean shows, and more (up
    to three) until the mean differs from both ends, so the words never contradict the numbers."""
    texts = (_text(key, mean, p), _text(key, lo, pr), _text(key, hi, pr))
    if place == "middle" or texts[0] not in texts[1:]:
        return texts
    for extra in range(1, 4):
        d = p + extra
        texts = (_text(key, mean, d), _text(key, lo, d), _text(key, hi, d))
        if texts[0] not in texts[1:]:
            break
    return texts


def band_position(con: sqlite3.Connection, playlist: str, range_: str, now: datetime | None = None,
                  band: str | None = None) -> dict:
    """Every shown stat's mean over the range's games against the own band's middle half (proposal 3): {ok, state
    ("ready", "none": no analysed game of the playlist in the range, "no_band": the baseline holds no cell for the
    band), band (its name), replays (the cell's replay count under stat_list.MARK_REPLAYS, else None), mode,
    games (the range's games with values), above, middle, below, total (stats with a p25 and a p75 and a mean), lead
    (how many of `stats` lead, BAND_LEAD), stats, words}. A stat: key, label, short (the tile name, as the
    Progress cards beside the block), unit, mean, lo (p25), median, hi (p75) in display units, mean_text, lo_text,
    median_text, hi_text, place ("above": the mean over p75, "below": under p25, else "middle"); better (the stat's
    stat_list.better_side in the playlist) and side (stat_list.range_side of the mean: "neutral" inside the middle half
    as shown, "better" or "worse" outside it, None with no better side). The band is the
    owner's current band of the playlist
    (stat_list.band_baseline, as the Match view's "You against <band>" block reads it). A stat the baseline gives no
    p25 or p75 is left out. The range is progress's (last20, 30d, 90d, all). `band` the Progress page's picked
    band (progress.picked_band, progress.band_base) in place of the own band."""
    from backpost import highlights, matches, progress
    by_name = {name: pid for pid, name in matches.MMR_PLAYLISTS.items()}
    mode = playlist if playlist in by_name else "2v2"
    range_ = range_ if range_ in progress.RANGES else progress.DEFAULT_RANGE
    base = progress.band_base(con, by_name[mode], progress.picked_band(con, by_name[mode], band))
    # `replays` the band cell's replay count when it is under stat_list.MARK_REPLAYS (the Progress page shows it
    # beside its band values), else None; a cell under rank_benchmarks.THIN_REPLAYS has no baseline: "no_band"
    out = {"ok": True, "mode": mode, "range": range_, "band": base["label"] if base else None,
           "replays": base["replays"] if base else None, "games": 0,
           "above": 0, "middle": 0, "below": 0, "total": 0, "lead": 0, "stats": [], "words": words("band")}
    if not base:
        return {**out, "state": "no_band"}
    now = (now or datetime.now()).astimezone()
    rows, _ = progress._window([g for g in owner_games(con) if g["mode"] == mode], range_, now)
    if not rows:
        return {**out, "state": "none"}
    medians = base["values"]
    pid = by_name[mode]
    ssl_cell = stat_list.band_cell(pid, "ssl") if not stat_list.is_solo(pid) else {}
    order = [k for k in BAND_LEAD if k in stat_list.SHOWN] + [k for k in shown_keys() if k not in BAND_LEAD]
    stats = []
    for key in order:
        lo, hi, med = base["lo"].get(key), base["hi"].get(key), medians.get(key)
        vals = [g["values"][key] for g in rows if key in g["values"]][-progress.ROLL:]
        if lo is None or hi is None or med is None or not vals:
            continue
        mean = _mean(vals)
        place = "above" if mean > hi else "below" if mean < lo else "middle"
        p = _row_precision(key, mean)
        w_shown = {**_w(key), "precision": p}
        scale = _scale(key)
        mean_text, lo_text, hi_text = band_end_texts(key, mean, lo, hi, place, p, p)
        better = stat_list.better_side(pid, key)
        side = stat_list.range_side(mean, lo, hi, better, w_shown)
        gap_shown = highlights.shown_diff(w_shown, mean, med)
        gap_text = "same" if gap_shown == 0 else _diff_text(key, gap_shown, p)
        ssl_med = (ssl_cell.get(key) or {}).get("median")
        stats.append({"key": key, "label": _w(key)["label"], "short": stat_list.short_name(key),
                      "unit": _w(key).get("unit") or "", "mean": round(mean * scale, 4), "lo": round(lo * scale, 4),
                      "median": round(med * scale, 4), "hi": round(hi * scale, 4), "mean_text": mean_text,
                      "lo_text": lo_text, "median_text": _text(key, med, p), "hi_text": hi_text, "place": place,
                      "better": better, "side": side,
                      "gap": round((mean - med) * scale, 4), "gap_text": gap_text,
                      "ssl": round(ssl_med * scale, 4) if ssl_med is not None else None,
                      "ssl_text": _text(key, ssl_med, p) if ssl_med is not None else None,
                      "ssl_word": _ssl_word(mean, ssl_med)})
    return {**out, "state": "ready", "games": len(rows), "stats": stats, "total": len(stats),
            "lead": sum(1 for s in stats if s["key"] in BAND_LEAD),
            **{p: sum(1 for s in stats if s["place"] == p) for p in ("above", "middle", "below")}}
