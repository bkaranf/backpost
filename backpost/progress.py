"""The Progress page data: the history of every match the owner played in one ranked playlist, live or not.

Source of truth: the owner's analysed games (`games`, the main account = the player id with the most games) plus the
live-ledger matches that never got a replay (`matches.game_id IS NULL`, results only), plus the PsyNet
match-history matches in neither (`psynet_matches`, results only). "All time" starts at the first of them all. Abandoned games count nowhere.
Live Rocket League runs (rl_sessions) do not decide what shows: a game played while the app was off counts the same.

One playlist ("1v1" / "2v2" / "3v3", matches.MMR_PLAYLISTS) over one range (RANGES). The engine aggregates; the page gets compact series:
- rank: every MMR reading of the playlist in the range ([epoch ms, value]), the newest reading and the change
  over the range (None with fewer than two readings: one reading is no change, never "900 to 900"). The
  readings join three sources (_readings): the mmr snapshots, each PsyNet match-history entry's MMR before and after
  the match (db psynet_matches) and the shown MMR at each queue start (db launchlog_queues);
- record: wins, losses, win rate, the win rate of the last win_window games at each game with its times;
- activity: games per day / week / month across the range (zeros kept), play sessions (GAP_S without a game);
- moving: the stats moving away from and toward the median of the page's rank (the picked one, else the
  owner's own) (moving).
The page shows one MMR number. The "MMR at queue" card (`mmr_log`, the
Launch.log readings alone) left the answer; the queue readings stay stored and feed the rank line (_readings).
stat_trend answers the trend of any one stored stat (db stat_values) for the page's stat picker; rank_bands is
the one seam for the rank band overlay.
Numbers only; no judgement text on this page."""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timedelta

from backpost import stat_list, timeutil
from backpost.logutil import warn

_CACHE: dict = {}
_LOCK = threading.Lock()
_UNSET = object()

RANGES = ("last20", "30d", "90d", "all")
DEFAULT_RANGE = "90d"
RANGE_DAYS = {"30d": 30, "90d": 90}
LAST_GAMES = 20
MIN_GAMES = 5    # the page is empty while the playlist holds fewer games than this (all time)
ROLL = 10        # the rolling window of a stat trend and band position
# The Win rate line is the rate of the last WIN_ROLL games at each game; one game in
# and one out moves it by 100 / WIN_ROLL = 5 points at most once the window is full (the card's caption names it).
# A range of more than WIN_LONG_FROM games takes WIN_ROLL_LONG games (2.5
# points a step), so a long range reads as a slow line, not a comb of 5-point teeth (win_window)
WIN_ROLL = 20
WIN_ROLL_LONG = 40
WIN_LONG_FROM = 150
# The two trend lists of the Progress page ("Moved toward <rank>",
# "Moved away from <rank>"; the page's rank). Now: the mean of the last MOVE_LAST games of the range that hold the
# stat; before: the MOVE_LAST before them. A stat needs MOVE_LEAST games in the range; a move under MOVE_FLOOR of the
# own band's middle half is in no list.
MOVE_LAST = 10
MOVE_LEAST = 2 * MOVE_LAST
MOVE_FLOOR = 0.1
# Product scope, no goals-against analysis: a stat that is in no list by name
MOVE_LEFT_OUT = ("positioning.goals_against_while_last_defender",)
GAP_S = 7200     # a new play session after two hours without a game (the owner's default)
MAX_POINTS = 400  # per-game series are thinned to this many points (the newest kept)
QUEUE_NEAR_S = 1200  # A queue reading this close to a listed match gives way to the match's own MMR values
SAME_VALUE_S = 7200  # A reading with the value of the reading before it, this soon after it, adds no point


def own_band(con, pid: int) -> str | None:
    """The owner's rank band of the playlist (rank_benchmarks.BAND_ORDER) from the last rank reading: its tier's
    band, else its MMR's (rank_benchmarks.default_band); None with no reading or no band (no Champion fallback here)."""
    from backpost import rank_benchmarks as rb
    rank = rb.current_rank(con, pid)
    if rank is None:
        return None
    own = rb.band_of_tier(rank[1])
    floors = rb.thresholds()
    if own is None and rank[0] is not None and str(pid) in floors:  # a playlist with no MMR floors: band unknown
        own = rb.default_band(pid, rank[0], floors)
    return own if own in rb.BAND_ORDER else None


def picked_band(con, pid: int, band) -> str | None:
    """The band the page asked to compare with, or None for the default: an unknown name, no name and the own band
    (own_band) all read as no pick (the "You" segment clears the pick)."""
    from backpost import rank_benchmarks as rb
    if not isinstance(band, str) or band not in rb.BAND_ORDER:
        return None
    return None if band == own_band(con, pid) else band


def band_base(con, pid: int, band: str | None = None) -> dict | None:
    """The baseline of the compared band in stat_list.band_baseline's shape. No band: the own band's
    (stat_list.band_baseline itself); a picked band (picked_band): that band's cell of the shipped file. None for a
    playlist outside the pull or a cell under rank_benchmarks.THIN_REPLAYS replays (stat_list.band_cell)."""
    from backpost import rank_benchmarks as rb
    if band is None:
        return stat_list.band_baseline(con, pid)
    mode = rb.PLAYLIST_LABELS.get(pid)
    cell = stat_list.band_cell(pid, band) if mode else {}
    if not cell:
        return None
    label = rb.LABELS.get(band, band)
    n = stat_list.band_replays(pid, band)
    return {"band": band, "label": label, "mode": mode, "legend": f"{label} · {mode} median",
            "values": {k: float(s["median"]) for k, s in cell.items()},
            "lo": {k: float(s["p25"]) for k, s in cell.items() if stat_list._num(s.get("p25")) is not None},
            "hi": {k: float(s["p75"]) for k, s in cell.items() if stat_list._num(s.get("p75")) is not None},
            "n_replays": n, "replays": n if n is not None and n < stat_list.MARK_REPLAYS else None}


def compare_bands(pid: int) -> list[dict]:
    """The eight rank bands of the compare row in ladder order: {key, label, replays (the shipped cell's replay
    count, None when the file has none), numbers (the cell gives values: stat_list.band_cell, 50 replays or more)}; []
    for a playlist the band file does not cover (1v1 before its band pull: the page draws no row)."""
    from backpost import rank_benchmarks as rb
    if pid not in rb.PLAYLIST_LABELS:
        return []
    out = [{"key": b, "label": rb.LABELS.get(b, b), "replays": stat_list.band_replays(pid, b),
            "numbers": bool(stat_list.band_cell(pid, b))} for b in rb.BAND_ORDER]
    return out if any(r["numbers"] or r["replays"] is not None for r in out) else []


def _read_season_starts(con: sqlite3.Connection | None, account_id: str | None, now: datetime) -> list[dict] | None:
    """Every ranked season start at or before `now` (season_reset.season_starts), or None on a read fault (logged)."""
    from backpost import season_reset
    try:
        return season_reset.season_starts(con, account_id=account_id, now=now)
    except Exception as exc:
        warn("progress", exc, "season read", once="progress-season-read")
        return None


def _games_played(con: sqlite3.Connection | None, account_id: str | None, pid: int) -> int | None:
    """Stored PsyNet games counter value for (account_id, pid), or None when absent or unreadable (logged)."""
    if con is None or not account_id:
        return None
    from backpost import db
    try:
        counter = db.games_counter(con, account_id, pid)
    except Exception as exc:
        warn("progress", exc, "games counter read", once="progress-games-counter-read")
        return None
    return counter["value"] if counter is not None else None


def rank_top(
    pid: int,
    value,
    tier,
    now: datetime,
    *,
    con: sqlite3.Connection | None = None,
    account_id: str | None = None,
    season=_UNSET,
) -> dict | None:
    """The "Top X%" line of the Rank card: {share (percent), floor (True at or over the top tier's floor: "Top <
    share%"), text (the share's digits, rank_percentile.share_text), season}; None with no reading, a stale or empty
    table, or an MMR the table does not hold. With a stored tier the share stays inside that tier (rank_percentile
    top_share_in_tier). Passes the current season (season_reset) and its start/games counter to rank_percentile."""
    from backpost import rank_percentile
    if value is None:
        return None
    if season is _UNSET:
        from backpost import season_reset
        try:
            season = season_reset.current_season(con, account_id=account_id, now=now)
        except Exception as exc:
            warn("progress", exc, "season read", once="progress-season-read")
            season = None
    cur_num = season["season"] if isinstance(season, dict) else None
    cur_start = season["start"] if isinstance(season, dict) else None
    games_played = None
    if cur_num is not None:
        tbl_season = rank_percentile.table_season()
        if tbl_season is not None and cur_num == tbl_season + 1:
            games_played = _games_played(con, account_id, pid)
    try:
        got = rank_percentile.top_share_in_tier(
            pid,
            value,
            tier,
            today=now,
            current_season=cur_num,
            season_start=cur_start,
            games_played=games_played,
        )
    except Exception as exc:
        warn("progress", exc, "rank share read")
        return None
    if got is None:
        return None
    share = round(got.share * 100, 4)
    return {"share": share, "floor": got.upper_bound, "text": rank_percentile.share_text(share),
            "season": rank_percentile.table_season()}


def _rank_label(playlist_id: int, value, tier) -> str | None:
    from backpost import rank_benchmarks
    if value is None:
        return None
    if rank_benchmarks.band_of_tier(tier):
        return rank_benchmarks.TIER_NAMES[int(tier)]
    try:
        floors = rank_benchmarks.thresholds()
        if str(playlist_id) not in floors:  # No MMR floors (1v1 has them too): no tier, no rank name
            return None
        band = rank_benchmarks.default_band(playlist_id, value, floors)
    except Exception as exc:
        warn("progress", exc, "rank label")
        return None
    return rank_benchmarks.LABELS.get(band, band)


def owner_id(con) -> str | None:
    """The owner's main account: the player id with the most games (a second account's few games stay out)."""
    row = con.execute("SELECT player_id FROM games WHERE player_id IS NOT NULL GROUP BY player_id "
                      "ORDER BY COUNT(*) DESC, player_id LIMIT 1").fetchone()
    return row[0] if row else None


def _rows(con, pid: int, owner: str | None, *, abandoned=None, history=None) -> list[dict]:
    """Every counted match of the playlist, oldest first: {when (aware local), won, game_id, metrics...}. Analysed
    games of the owner, then live-only ledger matches (no replay game, not abandoned, no games row with the same
    MatchGuid), then PsyNet match-history matches in neither (results only; abandoned and no-contest out)."""
    if abandoned is None:
        from backpost import matches
        abandoned = matches.abandoned_ids(con)
    out, guids = [], set()
    for gid, played, won, guid in con.execute("SELECT id, played_at, won, match_guid FROM games WHERE playlist_id = ? "
                                              "AND player_id IS ?", (pid, owner)):
        if guid:
            guids.add(str(guid).replace("-", "").upper())
        when = timeutil.try_local(played)
        if when is None or gid in abandoned:
            continue
        out.append({"when": when, "won": bool(won), "game_id": gid})
    try:
        live = con.execute("SELECT match_guid, ended_at, won, player_id FROM matches WHERE game_id IS NULL "
                           "AND playlist = ? AND outcome IN ('win', 'loss')", (pid,)).fetchall()
    except sqlite3.OperationalError as exc:  # an old database without the ledger
        if not stat_list.is_missing_table(exc):
            raise
        warn("progress", exc, "live ledger read")
        live = []
    for guid, ended, won, player in live:
        if player not in (None, owner) or (guid and str(guid).replace("-", "").upper() in guids):
            continue
        when = timeutil.parse_stored(ended)
        if when is None:
            continue
        if guid:
            guids.add(str(guid).replace("-", "").upper())
        out.append({"when": when.astimezone(), "won": bool(won), "game_id": None})
    try:  # every ledger match, whatever its outcome (an abandoned one counts nowhere)
        guids |= {str(g).replace("-", "").upper() for (g,) in con.execute(
            "SELECT match_guid FROM matches WHERE match_guid IS NOT NULL")}
    except sqlite3.OperationalError as exc:  # an old database without the ledger
        if not stat_list.is_missing_table(exc):
            raise
        warn("progress", exc, "live ledger guids")
    for h in (_history(con, pid, owner) if history is None else history):  # A listed match with no replay game and no ledger row
        if h["key"] in guids or h["won"] is None or h["abandoned"] or h["no_contest"]:
            continue
        out.append({"when": h["end"], "won": bool(h["won"]), "game_id": None})
    out.sort(key=lambda r: (r["when"], r["game_id"] or 0))
    return out


def _mmr(con, pid: int, owner: str | None) -> list[tuple[datetime, int, int | None]]:
    """Every MMR reading of the playlist (the owner's account or no account), oldest first: (when, value, tier)."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(mmr)")}
    tier = "tier" if "tier" in cols else "NULL"
    who = " AND (account_id IS NULL OR account_id = ?)" if "account_id" in cols and owner else ""
    args = (pid, owner) if who else (pid,)
    out = []
    for value, t, entered in con.execute(f"SELECT value, {tier}, entered_at FROM mmr WHERE playlist = ?{who}", args):
        when = timeutil.parse_stored(entered)
        if when is not None and value is not None:
            out.append((when.astimezone(), int(value), None if t is None else int(t)))
    out.sort(key=lambda r: r[0])
    return out


def _history(con, pid: int, owner: str | None) -> list[dict]:
    """The owner's PsyNet match-history matches of the playlist (db psynet_matches), oldest first: {key, start,
    end (aware local), won, abandoned, no_contest, mmr, prev_mmr, tier, prev_tier}. A row of another account stays
    out; with no owner yet every row counts."""
    try:
        found = con.execute("SELECT match_key, started_at, seconds, won, abandoned, no_contest, mmr, prev_mmr, tier, "
                            "prev_tier, account_id FROM psynet_matches WHERE playlist = ?", (pid,)).fetchall()
    except sqlite3.OperationalError as exc:  # a database from before schema step 7
        if not stat_list.is_missing_table(exc):
            raise
        warn("progress", exc, "match history read")
        return []
    out = []
    for key, started, seconds, won, abandoned, no_contest, mmr, prev, tier, prev_tier, account in found:
        if owner and account and str(account).lower() != str(owner).lower():
            continue
        start = timeutil.parse_stored(started)
        if start is None:
            continue
        start = start.astimezone()
        out.append({"key": key, "start": start, "end": start + timedelta(seconds=float(seconds or 0)),
                    "won": won, "abandoned": bool(abandoned), "no_contest": bool(no_contest), "mmr": mmr,
                    "prev_mmr": prev, "tier": tier, "prev_tier": prev_tier})
    out.sort(key=lambda h: h["start"])
    return out


def _queues(con, pid: int) -> list[tuple[datetime, int]]:
    """The shown MMR at each queue start of the playlist (db launchlog_queues), oldest first: (when, value)."""
    found = con.execute("SELECT queued_at, mmr_shown FROM launchlog_queues WHERE playlist = ? "
                        "AND mmr_shown IS NOT NULL", (pid,)).fetchall()
    out = []
    for queued, value in found:
        when = timeutil.parse_stored(queued)
        if when is not None:
            out.append((when.astimezone(), round(float(value))))
    out.sort(key=lambda r: r[0])
    return out


def _readings(con, pid: int, owner: str | None, *, history=None) -> list[tuple[datetime, int, int | None]]:
    """The rank line, oldest first: (when, value, tier) from three sources.
    - each listed match (psynet_matches) gives two exact points: its MMR before at its start, after at its end;
    - the mmr snapshots (_mmr: the close-fetch reading, a manual entry);
    - each queue start of the game's log (launchlog_queues; the party leader's MMR, no playlist tier), except one
      within QUEUE_NEAR_S of a listed match of the playlist: that match's own values stand for it.
    One match gives one step: a reading with the same value as the kept reading before it, within SAME_VALUE_S, is
    dropped (the after point of a match, the next queue start and the close-fetch snapshot read the same MMR)."""
    all_history = _history(con, pid, owner) if history is None else history
    history = [h for h in all_history if h["mmr"] is not None]
    points: list[tuple[datetime, int, int | None, int]] = []  # (when, value, tier, order on a tie)
    for h in history:
        if h["prev_mmr"] is not None:
            points.append((h["start"], int(h["prev_mmr"]), h["prev_tier"], 0))
        points.append((h["end"], int(h["mmr"]), h["tier"], 1))
    points += [(w, v, t, 2) for w, v, t in _mmr(con, pid, owner)]
    near = timedelta(seconds=QUEUE_NEAR_S)
    windows: list[tuple[datetime, datetime]] = []
    for h in history:
        lo, hi = h["start"] - near, h["end"] + near
        if lo > hi:
            continue
        if windows and lo <= windows[-1][1]:
            if hi > windows[-1][1]:
                windows[-1] = (windows[-1][0], hi)
        else:
            windows.append((lo, hi))
    starts = [w[0] for w in windows]
    from bisect import bisect_right
    for when, value in _queues(con, pid):
        idx = bisect_right(starts, when) - 1
        if idx < 0 or when > windows[idx][1]:
            points.append((when, value, None, 0))
    points.sort(key=lambda p: (p[0], p[3]))
    out: list[tuple[datetime, int, int | None]] = []
    for when, value, tier, _ in points:
        if out and out[-1][1] == value and (when - out[-1][0]).total_seconds() <= SAME_VALUE_S:
            if out[-1][2] is None and tier is not None:
                out[-1] = (out[-1][0], value, tier)
            continue
        out.append((when, value, tier))
    return out


def _window(rows: list[dict], range_: str, now: datetime) -> tuple[list[dict], datetime | None]:
    """(the rows in the range, the range's start; None = from the first match)."""
    if range_ == "last20":
        picked = rows[-LAST_GAMES:]
        return picked, picked[0]["when"] if picked else None
    if range_ in RANGE_DAYS:
        start = now - timedelta(days=RANGE_DAYS[range_])
        return [r for r in rows if r["when"] >= start], start
    return rows, None


def _thin(values: list, limit: int = MAX_POINTS) -> list:
    """At most `limit` items, evenly picked, the newest always kept."""
    n = len(values)
    if n <= limit:
        return values
    step = n / limit
    keep = sorted({n - 1 - int(i * step) for i in range(limit)})
    return [values[i] for i in keep]


def _rolling(values: list, size: int = ROLL, settle: bool = False) -> list:
    """The mean of the last `size` known values at each point (None until one is known). With `settle`, a point whose
    window holds fewer than `size` values is None too: on a long history the line starts once the window is full, so
    the first few games do not swing it."""
    out, window = [], []
    for v in values:
        if v is not None:
            window.append(v)
            if len(window) > size:
                window.pop(0)
        out.append(round(sum(window) / len(window), 2) if window and (not settle or len(window) == size) else None)
    return out


def _sessions(rows: list[dict]) -> int:
    n, last = 0, None
    for r in rows:
        if last is None or (r["when"] - last).total_seconds() > GAP_S:
            n += 1
        last = r["when"]
    return n


def _buckets(rows: list[dict], start: datetime | None, now: datetime) -> dict:
    """Games and wins per day (a span up to 31 days), week (up to 26 weeks, Monday first) or month, from the range's
    first day to its last; empty buckets kept so a gap shows as a gap."""
    if not rows:
        return {"unit": "day", "buckets": []}
    first = (start or rows[0]["when"]).astimezone().date()
    last = max(now.astimezone().date() if start is not None else rows[-1]["when"].date(), rows[-1]["when"].date())
    span = (last - first).days + 1
    unit = "day" if span <= 31 else "week" if span <= 26 * 7 else "month"

    def key(d):
        if unit == "day":
            return d
        if unit == "week":
            return d - timedelta(days=d.weekday())
        return d.replace(day=1)

    keys, k = [], key(first)
    while k <= last:
        keys.append(k)
        if unit == "day":
            k = k + timedelta(days=1)
        elif unit == "week":
            k = k + timedelta(days=7)
        else:
            k = (k.replace(day=28) + timedelta(days=4)).replace(day=1)
    games = {k: [0, 0] for k in keys}
    for r in rows:
        slot = games.setdefault(key(r["when"].date()), [0, 0])
        slot[0] += 1
        slot[1] += int(r["won"])
    return {"unit": unit, "buckets": [{"start": k.isoformat(), "games": g, "wins": w}
                                      for k, (g, w) in sorted(games.items())]}


def _rank(
    pid: int,
    readings,
    start: datetime | None,
    now: datetime,
    first_game: datetime | None = None,
    *,
    con: sqlite3.Connection | None = None,
    account_id: str | None = None,
) -> dict:
    """The rank card. When a ranked season start lies inside the range, `delta`, `first`, `readings` and `since`
    count from the readings at or after that start. `season` and `season_start` name the boundary, not the rank
    table. Fewer than two readings after the start leave `delta` and `top` None. Without a season start, `since`
    is the first reading's local date when the readings start on a later day than the range's first game."""
    now_aware = now.astimezone() if now.tzinfo is None else now
    start_aware = start.astimezone() if start is not None and start.tzinfo is None else start
    first_game_aware = first_game.astimezone() if first_game is not None and first_game.tzinfo is None else first_game
    inside = [r for r in readings
              if (start_aware is None or r[0] >= start_aware) and r[0] <= now_aware + timedelta(days=1)]
    newest = readings[-1] if readings else None
    starts = _read_season_starts(con, account_id, now_aware)
    current = starts[-1] if starts else None
    range_start = start_aware
    if range_start is None:
        bounds = [t for t in (first_game_aware, inside[0][0] if inside else None) if t is not None]
        range_start = min(bounds) if bounds else None
    season_dt = None
    if starts and range_start is not None:
        in_range = [s["start"] for s in starts if range_start < s["start"] <= now_aware]
        if in_range:
            season_dt = in_range[-1]
    if season_dt is not None:
        counted = [r for r in inside if r[0] >= season_dt]
        first = counted[0] if counted else None
        since = first[0].astimezone().date().isoformat() if first else None
        top = (None if len(counted) < 2
               else rank_top(pid, newest[1], newest[2], now_aware, con=con, account_id=account_id, season=current)
               if newest else None)
    else:
        counted = inside
        first = counted[0] if counted else None
        first_day = first[0].astimezone().date() if first else None
        since = (first_day.isoformat()
                 if first_day is not None and first_game_aware is not None
                 and first_day > first_game_aware.astimezone().date() else None)
        top = (rank_top(pid, newest[1], newest[2], now_aware, con=con, account_id=account_id, season=current)
               if newest else None)
    # Thinning can omit the oldest reading. The shaded label starts with the first point actually drawn.
    plotted = _thin(inside)
    first_season = None
    if season_dt is not None and plotted:
        first_season = next((s["season"] for s in reversed(starts) if s["start"] <= plotted[0][0]), None)
    return {
        "value": newest[1] if newest else None,
        "label": _rank_label(pid, newest[1], newest[2]) if newest else None,
        "readings": len(counted),
        "first": first[1] if first else None,
        "since": since,
        # one reading is no change: the delta needs two readings in the range
        "delta": counted[-1][1] - counted[0][1] if len(counted) >= 2 else None,
        "series": [[int(when.timestamp() * 1000), value] for when, value, _ in plotted],
        "season_start": _when_ms(season_dt) if season_dt is not None else None,
        "season": current["season"] if season_dt is not None else None,
        "first_season": first_season,
        # The share of the playlist's players at or above the newest reading; it never follows a band pick
        "top": top,
    }


def _series(every: list[dict], rows: list[dict], values: dict) -> tuple[list, list, list, int]:
    """One stat over the playlist's analysed games (`every`, _stat_games) in the range (`rows`), from `values` ({match
    key: stored value}): (points [[epoch ms, value, won]] of the range's games that hold it, rolling [[epoch ms, mean
    of the last ROLL values]] (the window runs over the games before the range too), the range's values oldest
    first, the games of all time that hold it). Unthinned. The one reading of stat_trend and the stat cards."""
    series = [values.get(r["key"]) for r in every]
    settle = sum(1 for v in series if v is not None) >= 2 * ROLL
    inside = {id(r) for r in rows}
    points, rolling, known = [], [], []
    for r, value, mean in zip(every, series, _rolling(series, settle=settle)):
        if id(r) not in inside or value is None:
            continue
        ms = _when_ms(r["when"])
        points.append([ms, value, r["won"]])
        known.append(value)
        if mean is not None:
            rolling.append([ms, mean])
    return points, rolling, known, sum(1 for v in series if v is not None)


def _mean(values: list) -> float | None:
    return round(sum(values) / len(values), 4) if values else None


def _better(pid: int, key: str) -> str | None:
    """The stat's better side in the playlist (stat_list.better_side: "higher", "lower" or None); None when the
    file cannot be read (logged)."""
    try:
        return stat_list.better_side(pid, key)
    except Exception as exc:
        warn("progress", exc, "better side read")
        return None


def moving(con, pid: int, every: list[dict], rows: list[dict], by_match: dict, band: str | None = None) -> dict:
    """The two trend lists of the Progress page for the range's analysed games (`rows`, oldest first; `by_match`
    the owner's values of the playlist's games). The baseline is the median of the picked rank, or with no pick the
    owner's own rank (matching the table above). For each listed stat (stat_list.listed_keys; twins
    (stat_list.twin_of) and MOVE_LEFT_OUT left out; a stat whose own cell lacks a number for p25 or p75
    is left out, the lists stay) with MOVE_LEAST games or more in the range: now (the mean of the last MOVE_LAST),
    before (the MOVE_LAST before them), change (now - before), base (the baseline median), better (the stat's better
    side, stat_list.better_side: the page colours the change by it) and move: |before - base| - |now - base| in widths
    of the own band's middle half. "toward": the distance to the baseline shrank by MOVE_FLOOR widths or more; "away":
    it grew by that much; a smaller move is in no list. Each list by the size of the move, largest first (ties by
    key). Only the kept stats (stat_list.KEPT) are in a list. Stored units; `info` gives the words.
    {state ("ready"; "no_rank": no rank reading; "no_band": the file holds no cell of the two ranks; "few": fewer than
    MOVE_LEAST games with stats in the range), mode, own, own_label, base_band, base_label, top (the owner is in the top
    rank), games (the range's analysed games with values), last, least, away, toward}.
    `band` the picked band (picked_band): the lists set the stats against that band's median in place of
    the own rank. The width stays the own band's middle half; with no rank reading it is the picked band's (open
    point 2), so a pick draws the lists with no reading too."""
    from backpost import matches, rank_benchmarks as rb
    mode = matches.MMR_PLAYLISTS.get(pid)
    out = {"state": "no_rank", "mode": mode, "own": None, "own_label": None, "base_band": None, "base_label": None,
           "top": False, "games": 0, "last": MOVE_LAST, "least": MOVE_LEAST, "away": [], "toward": []}
    own = own_band(con, pid)
    if own is None and band is None:
        return out
    base_band = band or own
    out.update(own=own, own_label=rb.LABELS.get(own, own) if own else None, base_band=base_band,
               base_label=rb.LABELS.get(base_band, base_band), top=band is None and own == rb.BAND_ORDER[-1])
    own_cell, base_cell = stat_list.band_cell(pid, own or base_band), stat_list.band_cell(pid, base_band)
    if not own_cell or not base_cell:
        return {**out, "state": "no_band"}
    held = [r for r in rows if by_match.get(r["key"])]
    out["games"] = len(held)
    if len(held) < MOVE_LEAST:
        return {**out, "state": "few"}
    lists: dict = {"away": [], "toward": []}
    for key in stat_list.kept_keys(stat_list.listed_keys()):  # The kept stats only
        mine, base = own_cell.get(key), base_cell.get(key)
        if stat_list.twin_of(key) or key in MOVE_LEFT_OUT or not mine or not base:
            continue
        lo, hi = stat_list._num(mine.get("p25")), stat_list._num(mine.get("p75"))
        if lo is None or hi is None:
            continue
        known = [by_match[r["key"]][key] for r in held if key in by_match[r["key"]]]
        width = hi - lo
        if len(known) < MOVE_LEAST or width <= 0:
            continue
        last, prev = known[-MOVE_LAST:], known[-2 * MOVE_LAST:-MOVE_LAST]
        now, before, target = sum(last) / len(last), sum(prev) / len(prev), float(base["median"])
        move = (abs(before - target) - abs(now - target)) / width
        if abs(move) < MOVE_FLOOR:
            continue
        side = "toward" if move > 0 else "away"
        change = round(now - before, 4)
        # Colour follows the list (green toward, red away); a row in "away" is never green
        row_better = "higher" if (side == "toward") == (change > 0) else "lower"
        lists[side].append({
            "key": key, "label": stat_list.full_name(key), "short": stat_list.short_name(key),
            "info": stat_list._entry(key), "now": round(now, 4), "before": round(before, 4),
            "change": change, "base": round(target, 4), "better": row_better,
            "side": side, "tone": "better" if side == "toward" else "worse",
            "n": len(known), "move": round(move, 4)})
    for side in lists:
        lists[side].sort(key=lambda r: (-abs(r["move"]), r["key"]))
    return {**out, "state": "ready", **lists}



def rank_bands(con, pid: int, what: str, band: str | None = None) -> list[dict] | None:
    """The bands to draw behind a trend, as [{"label", "lo", "hi"}] in the trend's display unit. For a stat of
    the site's set, the own band's middle half (p25 to p75 of the site's computed stats, stat_list.band_baseline);
    None for the MMR line, a key outside the set, or a band or stat the baseline file does not hold. Never invented.
    A band read that raises gives None too (the trend shows with no band). `band` the picked band
    (picked_band) in place of the own band."""
    from backpost import stat_list
    if what not in stat_list.SHOWN:
        return None
    try:
        base = band_base(con, pid, band)
    except Exception as exc:
        warn("progress", exc, "band read for the stat trend")
        return None
    if not base or what not in base["lo"] or what not in base["hi"]:
        return None
    scale = stat_list._entry(what)["scale"]
    # `rank` names the rank alone for the band's gutter on the plot
    return [{"label": f"{base['label']} middle half", "rank": base["label"], "lo": round(base["lo"][what] * scale, 4),
             "hi": round(base["hi"][what] * scale, 4)}]


def _when_ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def _stat_games(con, pid: int, owner: str | None, *, abandoned=None) -> list[dict]:
    """The owner's analysed games of the playlist, oldest first: {when, won, game_id, key (the stat table's match
    key)}; abandoned games and games under constants.AVERAGE_MIN_SECONDS of play left out (the games every average
    reads: the trends, their rolling means, the moving lists, stat_views.owner_games; matches.average_out). Their
    results stay in _rows."""
    from backpost import matches, stats_store
    left_out = matches.average_out(con, abandoned)
    out = []
    for gid, played, won, guid, game_key in con.execute(
            "SELECT id, played_at, won, match_guid, game_key FROM games WHERE playlist_id = ? AND player_id IS ?",
            (pid, owner)):
        when = timeutil.try_local(played)
        key = stats_store.match_key(guid) or stats_store.match_key(game_key)
        if when is None or gid in left_out or not key:
            continue
        out.append({"when": when, "won": None if won is None else bool(won), "game_id": gid, "key": key})
    out.sort(key=lambda r: (r["when"], r["game_id"]))
    return out


def win_window(games: int) -> int:
    """The games of the Win rate line's window for a range of `games` games: WIN_ROLL_LONG over WIN_LONG_FROM games,
    else WIN_ROLL."""
    return WIN_ROLL_LONG if games > WIN_LONG_FROM else WIN_ROLL


def _record(every: list, rows: list, wins: int, losses: int) -> dict:
    """The Win rate card: wins, losses, the rate, the win rate of the last `window` games at each game of the range
    (window = win_window of the range's games; thinned; the window runs over the games before the range too, and
    the line starts with a full window, at the window-th game of the playlist, so every point is the rate of `window`
    games as the caption says; fewer games draw no line), rolling_at (the epoch ms of each point, for the date labels),
    its length before thinning (rolling_n, the readout names the true game) and window (the caption's number).
    Each point is the exact count of wins over the window, in percent at one decimal (21 of 40 is 52.5)."""
    size = win_window(len(rows))
    won = [1 if r["won"] else 0 for r in every]
    first = len(every) - len(rows)
    kept = [(every[i], round(100 * sum(won[i - size + 1:i + 1]) / size, 1))
            for i in range(max(first, size - 1), len(every))]
    return {"wins": wins, "losses": losses, "rate": round(100 * wins / len(rows), 1) if rows else None,
            "rolling": _thin([v for _, v in kept]),
            "rolling_at": _thin([_when_ms(r["when"]) for r, _ in kept]), "rolling_n": len(kept), "window": size}


def _key_row(con, sql: str, args: tuple, what: str) -> tuple:
    """The one row of one key read; () for a table an old database does not have yet (logged once)."""
    try:
        return tuple(con.execute(sql, args).fetchone())
    except sqlite3.OperationalError as exc:
        if not stat_list.is_missing_table(exc):
            raise
        warn("progress", exc, f"{what} key read", once=f"progress-key-{what}")
        return ()


def _stamp(con: sqlite3.Connection, pid: int) -> tuple | None:
    """Cache key of one playlist's data: the main database's path and file identity (st_dev, st_ino), the
    `stat_values` write counter (`meta.stat_values_rev`) and one row of counts per table _playlist_data reads, worked
    out by SQLite (no row comes back to Python): `games` (rows, last id, keyed rows), `matches` (rows, last id,
    abandoned and lost rows, rows with no game yet), and the playlist's `mmr`, `psynet_matches` and
    `launchlog_queues` (rows, last id). `psynet_matches` also gives its newest last_seen: a second history fetch
    rewrites a stored row in place and stamps it. None in memory, when the file cannot be stat'd or without `meta`.
    A match in play writes none of these (live_events, the scoreboard), so it keeps the cache. An in-place
    UPDATE that keeps every count misses the key (a game_key moved between two games by the start's key backfill)."""
    from backpost import db
    path = next((r[2] for r in con.execute("PRAGMA database_list") if r[1] == "main"), "") or ""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError as exc:
        warn("progress", exc, "database stat", once="progress-stat")
        return None
    rev = db.stat_values_rev(con)
    if rev is None:
        return None
    games = _key_row(con, "SELECT COUNT(*), MAX(id), (SELECT COUNT(*) FROM games WHERE game_key IS NOT NULL) "
                     "FROM games", (), "games")
    ledger = _key_row(con, "SELECT COUNT(*), MAX(id), (SELECT COUNT(*) FROM matches WHERE outcome = 'abandoned'), "
                      "(SELECT COUNT(*) FROM matches WHERE game_id IS NULL) FROM matches", (), "matches")
    mmr = _key_row(con, "SELECT COUNT(*), MAX(id) FROM mmr WHERE playlist = ?", (pid,), "rank readings")
    history = _key_row(con, "SELECT COUNT(*), MAX(rowid), MAX(last_seen) FROM psynet_matches WHERE playlist = ?",
                       (pid,), "match history")
    queues = _key_row(con, "SELECT COUNT(*), MAX(id) FROM launchlog_queues WHERE playlist = ?", (pid,), "queues")
    return (path, (st.st_dev, st.st_ino), rev, games, ledger, mmr, history, queues)


def _playlist_data(con: sqlite3.Connection, pid: int) -> tuple:
    """Memo: read a playlist's games, readings and stat values once and keep them until what they show changes
    (_stamp)."""
    stamp = _stamp(con, pid)
    cache_key = (stamp[0], pid) if stamp else None
    if cache_key is not None:
        with _LOCK:
            hit = _CACHE.get(cache_key)
            if hit and hit[0] == stamp:
                return hit[1]
    from backpost import matches, stat_views
    owner = owner_id(con)
    abandoned = matches.abandoned_ids(con)
    hist = _history(con, pid, owner)
    every = _rows(con, pid, owner, abandoned=abandoned, history=hist)
    readings = _readings(con, pid, owner, history=hist)
    analysed = _stat_games(con, pid, owner, abandoned=abandoned)
    if not analysed:
        by_match = {}
    elif (cache_key is not None and owner is not None and pid in matches.MMR_PLAYLISTS
          and not stat_list.is_solo(pid)):  # the shared loader drops the stats 1v1 hides (SOLO_HIDDEN)
        by_match = {g["key"]: g["values"] for g in stat_views.owner_games(con) if g["playlist_id"] == pid}
    else:
        by_match = stat_list.player_values(con, [r["key"] for r in analysed], owner)
    data = (owner, every, readings, analysed, by_match)
    if cache_key is not None:
        with _LOCK:
            _CACHE[cache_key] = (stamp, data)
    return data


def stat_trend(con: sqlite3.Connection, playlist: str, range_: str, stat_key: str, now: datetime | None = None,
               band: str | None = None) -> dict:
    """One stored stat of the owner over time in one playlist and range: {ok, playlist, range, key, info
    (the registry words: label, unit, scale, precision, group), games (analysed games in the range), n (games in the
    range that hold the stat), total (all games that hold it), points: [[epoch ms, stored value, won]], rolling:
    [[epoch ms, mean of the last ROLL values]] (the window runs over the games before the range too), recent (mean of
    the last ROLL values in the range), mean (the range's mean), first, last (local dates), bands (rank_bands), band
    (the picked band the bands are of, picked_band; None for the own band)}.
    Values stay in the stored unit; the page shows value x scale in the display unit. Facts only."""
    from backpost import matches, stat_list
    by_name = {name: pid for pid, name in matches.MMR_PLAYLISTS.items()}
    playlist = playlist if playlist in by_name else "2v2"
    range_ = range_ if range_ in RANGES else DEFAULT_RANGE
    key = str(stat_key or "")
    pid = by_name[playlist]
    band = picked_band(con, pid, band)
    now = (now or datetime.now()).astimezone()
    _, _, _, every, by_match = _playlist_data(con, pid)
    rows, _start = _window(every, range_, now)
    values = {mk: v[key] for mk, v in by_match.items() if key in v} if key in stat_list.SHOWN else {}
    points, rolling, known, total = _series(every, rows, values)
    with_value = [r for r in rows if values.get(r["key"]) is not None]
    return {"ok": True, "playlist": playlist, "range": range_, "key": key, "info": stat_list._entry(key),
            "games": len(rows), "n": len(known), "total": total,
            "points": _thin(points), "rolling": _thin(rolling),
            "recent": _mean(known[-ROLL:]), "mean": _mean(known),
            "first": with_value[0]["when"].date().isoformat() if with_value else None,
            "last": with_value[-1]["when"].date().isoformat() if with_value else None,
            "bands": rank_bands(con, pid, key, band), "band": band,
            "better": _better(pid, key) if key in stat_list.SHOWN else None}


def progress(con: sqlite3.Connection, playlist: str, range_: str, now: datetime | None = None,
             band: str | None = None) -> dict:
    """The Progress page answer for one playlist ("1v1" / "2v2" / "3v3") and one range (RANGES; anything else is
    DEFAULT_RANGE). Module docstring for the shape. `band` the rank band to compare with (picked_band; None, an
    unknown name or the own band: the default). The Moving lists follow it; the rank, record and activity never do.
    Adds band (the pick or None), own_band (own_band), compare (the band in use: the pick, else the own band, else
    Champion as stat_list.band_baseline reads it; None for a playlist outside the band file) and bands
    (compare_bands)."""
    from backpost import matches
    by_name = {name: pid for pid, name in matches.MMR_PLAYLISTS.items()}
    playlist = playlist if playlist in by_name else "2v2"
    range_ = range_ if range_ in RANGES else DEFAULT_RANGE
    pid = by_name[playlist]
    own = own_band(con, pid)
    band = picked_band(con, pid, band)
    bands = compare_bands(pid)
    now = (now or datetime.now()).astimezone()
    owner, every, readings, analysed, by_match = _playlist_data(con, pid)
    rows, start = _window(every, range_, now)
    wins = sum(1 for r in rows if r["won"])
    losses = len(rows) - wins
    in_range = _window(analysed, range_, now)[0]
    try:  # A failed read costs only the two lists
        moved = moving(con, pid, analysed, in_range, by_match, band)
    except Exception as exc:
        warn("progress", exc, "trend lists read")
        moved = None
    return {
        "ok": True, "playlist": playlist, "range": range_, "ranges": list(RANGES),
        "empty": len(every) < MIN_GAMES, "need": max(0, MIN_GAMES - len(every)), "total_games": len(every),
        "games": len(rows), "with_replay": sum(1 for r in rows if r["game_id"] is not None),
        "first": rows[0]["when"].date().isoformat() if rows else None,
        "last": rows[-1]["when"].date().isoformat() if rows else None,
        "sessions": _sessions(rows),
        "rank": _rank(pid, readings, start, now, rows[0]["when"] if rows else None, con=con, account_id=owner),
        "record": _record(every, rows, wins, losses),
        "activity": _buckets(rows, start, now),
        "moving": moved,
        "band": band, "own_band": own, "bands": bands,
        "compare": (band or own or "champion") if bands else None,
    }


def empty(playlist: str, range_: str) -> dict:
    """The answer with no database: no games, the empty state."""
    from backpost import matches
    return {"ok": True, "playlist": playlist if playlist in matches.MMR_PLAYLISTS.values() else "2v2",
            "range": range_ if range_ in RANGES else DEFAULT_RANGE, "ranges": list(RANGES),
            "empty": True, "need": MIN_GAMES, "total_games": 0, "games": 0, "with_replay": 0, "first": None,
            "last": None, "sessions": 0,
            "rank": {"value": None, "label": None, "readings": 0, "first": None, "since": None, "delta": None, "series": [],
                     "season_start": None, "season": None, "first_season": None, "top": None},
            "record": {"wins": 0, "losses": 0, "rate": None, "rolling": [], "rolling_at": [], "rolling_n": 0,
                       "window": WIN_ROLL},
            "activity": {"unit": "day", "buckets": []},
            "moving": None, "band": None, "own_band": None, "bands": [], "compare": None}
