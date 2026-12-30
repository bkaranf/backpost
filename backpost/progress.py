"""The Progress page data: the history of every match the owner played in one ranked playlist, live or not.

Source of truth: the owner's analysed games (`games`, following the one account rule in `owner_id`: the account
picked in Setup first, else the player id with the most games, else a single live-ledger account) plus the
live-ledger matches that never got a replay (`matches.game_id IS NULL`, results only), plus the PsyNet
match-history matches in neither (`psynet_matches`, results only). "All time" starts at the first of them all. Abandoned games count nowhere.
Live Rocket League runs (rl_sessions) do not decide what shows: a game played while the app was off counts the same.

One playlist ("1v1" / "2v2" / "3v3", matches.MMR_PLAYLISTS) over one range (RANGES). The engine aggregates; the page gets compact series:
- rank: every MMR reading of the playlist in the range ([epoch ms, value]), the newest reading and the change
  over the range (None with fewer than two readings: one reading is no change, never "900 to 900"). The
  readings join three sources (_readings): the mmr snapshots, each PsyNet match-history entry's MMR before and after
  the match (db psynet_matches) and the shown MMR at each solo queue start (db launchlog_queues). They are the owner's
  own values: a queue start names no account, so beside a second account it counts only when a match ties it to the
  owner (_queue_accounts);
- record: wins, losses, win rate, the win rate of the last win_window games at each game with its times;
- activity: games per day / week / month across the range (zeros kept), play sessions (Rocket League runs in
  `rl_sessions`, falling back to GAP_S only for games outside every recorded run);
- moving: the stats moving away from and toward the median of the page's rank (the picked one, else the
  owner's own) or the average of the lobbies (moving).
The page shows one MMR number. The "MMR at queue" card (`mmr_log`, the
Launch.log readings alone) left the answer; the queue readings stay stored and feed the rank line (_readings).
stat_trend answers the trend of any one stored stat (db stat_values) for the page's stat picker; rank_bands is
the one seam for the rank band overlay.
Numbers only; no judgement text on this page."""
from __future__ import annotations

import os
import sqlite3
import threading
from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone

from backpost import stat_list, timeutil
from backpost.logutil import warn

_CACHE: dict = {}
_LOCK = threading.Lock()
_UNSET = object()


def clear_cache() -> None:
    """Drop all cached playlist histories and lobbies (called when the window hides to the tray or the data folder
    changes)."""
    from backpost import lobby_baseline
    with _LOCK:
        _CACHE.clear()
    lobby_baseline.clear_cache()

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
GAP_S = 7200     # fallback session gap (2 h) only for games outside every recorded rl_sessions run
MAX_POINTS = 400  # a longer per-game series is cut to this many even picks, plus its lowest and highest (_thin)
# A queue reading this close to a listed match gives way to the match's own MMR values (_readings), and the last queue
# start of a run leads to a match that starts this soon after it (_queue_accounts)
QUEUE_NEAR_S = 1200
STATS_WAIT_S = 600  # A match stored longer ago than this waits for no more stat rows (_stats_wait)
SAME_VALUE_S = 7200  # A reading with the value of the reading before it, this soon after it, adds no point


def own_band(con, pid: int, *, player_ids=None) -> str | None:
    """The owner's rank of the playlist (exact step in 2v2/3v3 Gold..Grand Champion when stored and present in the
    baseline file, else whole band); None with no reading or no band (no Champion fallback here)."""
    from backpost import rank_benchmarks as rb
    owner = owner_id(con, player_ids=player_ids) if player_ids else None
    key = rb.own_rank_key(con, pid, player_id=owner)
    if key is None:
        return None
    return stat_list.resolve_band(pid, key, averages=True)


def picked_band(con, pid: int, band, *, player_ids=None, now: datetime | None = None) -> str | None:
    """The band, exact step or lobbies (lobby_baseline.KEY) the page asked to compare with, or None for the default: an
    unknown name, no name, the own rank (own_band) and lobbies with too few matches all read as no pick."""
    from backpost import lobby_baseline, rank_benchmarks as rb
    if band == lobby_baseline.KEY:
        ready = lobby_baseline.picked(con, band, pid, owner_id(con, player_ids=player_ids), now, player_ids=player_ids)
        return band if ready else None
    if not rb.is_valid_band(band):
        return None
    resolved = stat_list.resolve_band(pid, band, averages=True)
    return None if resolved == own_band(con, pid, player_ids=player_ids) else resolved


def band_base(con, pid: int, band: str | None = None, *, player_ids=None, now: datetime | None = None) -> dict | None:
    """The 10-game-mean baseline of the compared rank in stat_list.band_baseline's shape. No band: the own rank's
    (stat_list.band_baseline with averages=True); a picked band or exact step: that cell of the shipped file; the
    lobbies: their averages, with no `lo` and `hi` (lobby_baseline.baseline). None for a playlist outside the pull or a
    cell under rank_benchmarks.THIN_REPLAYS replays (stat_list.band_cell)."""
    from backpost import lobby_baseline, rank_benchmarks as rb
    if band == lobby_baseline.KEY:
        return lobby_baseline.baseline(con, pid, owner_id(con, player_ids=player_ids), now, player_ids=player_ids,
                                       averages=True)
    owner = owner_id(con, player_ids=player_ids) if player_ids else None
    if band is None:
        return stat_list.band_baseline(con, pid, averages=True, player_id=owner)
    mode = rb.PLAYLIST_LABELS.get(pid)
    target = stat_list.resolve_band(pid, band, averages=True) if mode else None
    cell = stat_list.band_cell(pid, target, averages=True) if (mode and target) else {}
    if not cell:
        return None
    label = rb.band_label(target)
    n = stat_list.band_replays(pid, target)
    return {"band": target, "label": label, "mode": mode, "legend": f"{label} · {mode} median",
            "values": {k: float(s["median"]) for k, s in cell.items()},
            "lo": {k: float(s["p25"]) for k, s in cell.items() if stat_list._num(s.get("p25")) is not None},
            "hi": {k: float(s["p75"]) for k, s in cell.items() if stat_list._num(s.get("p75")) is not None},
            "n_replays": n, "replays": n if n is not None and n < stat_list.MARK_REPLAYS else None,
            "dates": stat_list.band_dates(pid, target), "rank_known": rb.has_rank(con, pid, player_id=owner)}


def compare_bands(pid: int) -> list[dict]:
    """The eight rank bands of the compare row in ladder order: {key, label, replays (< MARK_REPLAYS else None),
    dates ({from, to} or None), numbers (bool), and optional steps ([{key, step, label, replays, dates, numbers}])
    for Gold..Grand Champion in 2v2 and 3v3}; [] for a playlist the band file does not cover."""
    from backpost import rank_benchmarks as rb
    if pid not in rb.PLAYLIST_LABELS:
        return []
    counts = {b: stat_list.band_replays(pid, b) for b in rb.BAND_ORDER}
    out = []
    for b, n in counts.items():
        entry: dict = {
            "key": b, "label": rb.LABELS.get(b, b),
            "replays": n if n is not None and n < stat_list.MARK_REPLAYS else None,
            "dates": stat_list.band_dates(pid, b),
            "numbers": bool(stat_list.band_cell(pid, b, averages=True)),
        }
        if pid in rb.STEP_PLAYLISTS and b in rb.STEP_PARENTS:
            steps = []
            for s in rb.STEPS_OF[b]:
                if not stat_list.band_cell(pid, s, averages=True):
                    continue
                sn = stat_list.band_replays(pid, s)
                steps.append({
                    "key": s, "step": rb.band_step(s), "label": rb.band_label(s),
                    "replays": sn if sn is not None and sn < stat_list.MARK_REPLAYS else None,
                    "dates": stat_list.band_dates(pid, s),
                    "numbers": True,
                })
            if steps:
                entry["steps"] = steps
        out.append(entry)
    return out if any(r["numbers"] or counts[r["key"]] is not None for r in out) else []


def _read_season_starts(con: sqlite3.Connection | None, account_id: str | None, now: datetime) -> list[dict] | None:
    """Every ranked season start at or before `now` (season_reset.season_starts), or None on a read fault (logged)."""
    from backpost import season_reset
    try:
        return season_reset.season_starts(con, account_id=account_id, now=now)
    except Exception as exc:
        warn("progress", exc, "season read", once="progress-season-read")
        return None


def _games_played(con: sqlite3.Connection | None, account_id: str | None, pid: int, start: datetime) -> int | None:
    """Stored PsyNet games counter value for (account_id, pid) read at or after the season start `start`; None when
    absent, read before it (that value counts the last season's games) or unreadable (logged)."""
    if con is None or not account_id:
        return None
    from backpost import db
    try:
        counter = db.games_counter(con, account_id, pid)
    except Exception as exc:
        warn("progress", exc, "games counter read", once="progress-games-counter-read")
        return None
    read = timeutil.parse_stored(counter["ts"]) if counter is not None else None
    return counter["value"] if read is not None and read >= start else None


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
            games_played = _games_played(con, account_id, pid, cur_start)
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


def _clean_player_ids(player_ids) -> list[str]:
    if not player_ids:
        return []
    return [str(x).strip() for x in player_ids if str(x or "").strip()]


def owner_id(con, player_ids=None) -> str | None:
    """The one rule for which account counts across Progress, Journal, Session and stat views:
    1. Configured account(s) picked in Setup (`player_ids`): if any has rows in `games`, the one with the most games;
       otherwise the first picked account (`player_ids[0]`) so live matches before the first replay count only it.
    2. Without `player_ids`: the `player_id` with the most rows in `games`.
    3. Before the first analysed replay (no `games` row with `player_id`), if the live ledger (`matches`) has exactly
       one distinct `player_id`, return it. Multiple live accounts without a picked account are never combined."""
    picked = _clean_player_ids(player_ids)
    if picked:
        lower_map = {p.lower(): p for p in picked}
        rows = con.execute(
            "SELECT player_id, COUNT(*) FROM games WHERE player_id IS NOT NULL GROUP BY player_id "
            "ORDER BY COUNT(*) DESC, player_id"
        ).fetchall()
        for pid, _cnt in rows:
            if str(pid).lower() in lower_map:
                return pid
        return picked[0]
    row = con.execute("SELECT player_id FROM games WHERE player_id IS NOT NULL GROUP BY player_id "
                      "ORDER BY COUNT(*) DESC, player_id LIMIT 1").fetchone()
    if row:
        return row[0]
    try:
        live_ids = [r[0] for r in con.execute(
            "SELECT DISTINCT player_id FROM matches WHERE player_id IS NOT NULL AND player_id != ''"
        ).fetchall()]
    except sqlite3.OperationalError as exc:
        if stat_list.is_missing_table(exc):
            return None
        raise
    return live_ids[0] if len(live_ids) == 1 else None


def _same_account(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return a is b
    return str(a).lower() == str(b).lower()


def _rows(con, pid: int, owner: str | None, *, abandoned=None, history=None) -> list[dict]:
    """Every counted match of the playlist, oldest first: {when (aware local), won, game_id, metrics...}. Analysed
    games of the owner, then live-only ledger matches (no replay game, not abandoned, no games row with the same
    MatchGuid), then PsyNet match-history matches in neither (results only; abandoned and no-contest out).
    `gap_from`: the middle of the newest match before it, also of one that counts nowhere (None: no such match; a
    listed no contest moves no MMR and is left out)."""
    if abandoned is None:
        from backpost import matches
        abandoned = matches.abandoned_ids(con)
    hist = _history(con, pid, owner) if history is None else history
    listed = {str(h["key"]).replace("-", "").upper(): h for h in hist if h.get("key")}
    out, uncounted, guids = [], [], set()
    if owner is None:
        game_rows = con.execute(
            "SELECT id, played_at, won, match_guid, duration_s FROM games WHERE playlist_id = ? AND player_id IS NULL",
            (pid,),
        ).fetchall()
    else:
        game_rows = con.execute(
            "SELECT id, played_at, won, match_guid, duration_s FROM games WHERE playlist_id = ? "
            "AND LOWER(player_id) = LOWER(?)",
            (pid, owner),
        ).fetchall()
    for gid, played, won, guid, duration_s in game_rows:
        norm_guid = str(guid).replace("-", "").upper() if guid else None
        if norm_guid:
            guids.add(norm_guid)
        when = timeutil.try_local(played)
        if when is None:
            continue
        h = listed.get(norm_guid) if norm_guid else None
        start, end = ((h["start"], h["end"]) if h is not None
                      else (when - timedelta(seconds=float(duration_s)) if duration_s else when, when))
        if gid in abandoned:
            if not (h is not None and h["no_contest"]):
                uncounted.append({"start": start, "end": end})
            continue
        out.append({"when": when, "start": start, "end": end, "won": bool(won), "game_id": gid, "match_key": norm_guid})
    try:
        live = con.execute(
            "SELECT match_guid, ended_at, won, player_id, outcome, started_at FROM matches WHERE game_id IS NULL "
            "AND playlist = ?",
            (pid,),
        ).fetchall()
    except sqlite3.OperationalError as exc:  # an old database without the ledger or started_at
        if "no such column" in str(exc).lower() and "started_at" in str(exc).lower():
            live = con.execute(
                "SELECT match_guid, ended_at, won, player_id, outcome, NULL FROM matches WHERE game_id IS NULL "
                "AND playlist = ?",
                (pid,),
            ).fetchall()
        elif not stat_list.is_missing_table(exc):
            raise
        else:
            warn("progress", exc, "live ledger read")
            live = []
    for guid, ended, won, player, outcome, began in live:
        norm_guid = str(guid).replace("-", "").upper() if guid else None
        if (player is not None and not _same_account(player, owner)) or (norm_guid and norm_guid in guids):
            continue
        when = timeutil.parse_stored(ended)
        if when is None:
            continue
        when = when.astimezone()
        h = listed.get(norm_guid) if norm_guid else None
        if h is not None:
            start, end = h["start"], h["end"]
        else:
            began_dt = timeutil.parse_stored(began) if began else None
            began_local = began_dt.astimezone() if began_dt is not None else None
            start, end = (began_local if began_local is not None and began_local < when else when), when
        if outcome not in ("win", "loss"):
            if not (h is not None and h["no_contest"]):
                uncounted.append({"start": start, "end": end})
            continue
        if norm_guid:
            guids.add(norm_guid)
        out.append({"when": when, "start": start, "end": end, "won": bool(won), "game_id": None, "match_key": norm_guid})
    try:  # every ledger match, whatever its outcome (an abandoned one counts nowhere)
        guids |= {str(g).replace("-", "").upper() for (g,) in con.execute(
            "SELECT match_guid FROM matches WHERE match_guid IS NOT NULL")}
    except sqlite3.OperationalError as exc:  # an old database without the ledger
        if not stat_list.is_missing_table(exc):
            raise
        warn("progress", exc, "live ledger guids")
    for h in hist:  # A listed match with no replay game and no ledger row
        norm_key = str(h["key"]).replace("-", "").upper() if h.get("key") else None
        if (norm_key and norm_key in guids) or h["no_contest"]:  # a no contest moves no MMR
            continue
        if h["won"] is None or h["abandoned"]:
            uncounted.append({"start": h["start"], "end": h["end"]})
            continue
        out.append({"when": h["end"], "start": h["start"], "end": h["end"], "won": bool(h["won"]), "game_id": None,
                    "match_key": h["key"]})
    out.sort(key=lambda r: (r["when"], r["game_id"] or 0))
    middles = sorted(_middle(r) for r in (*out, *uncounted))
    for r in out:
        before = bisect_left(middles, _middle(r))
        r["gap_from"] = middles[before - 1] if before else None
    return out


def _middle(match: dict) -> datetime:
    """The middle of a match, taken as five minutes long when its length is not known. A match listed in the match
    history uses its listed start and end so its before and after readings lie on opposite sides of this point, even
    when the replay's played_at comes minutes later."""
    end = match["end"] if "end" in match else match["when"]
    return end - ((end - match["start"]) or timedelta(minutes=5)) / 2


def _stored(con, sql: str, args: tuple = ()) -> list[tuple]:
    """The rows of one read; [] for a table that an old database does not have yet."""
    try:
        return con.execute(sql, args).fetchall()
    except sqlite3.OperationalError as exc:
        if not stat_list.is_missing_table(exc):
            raise
        warn("progress", exc, "account read", once="progress-accounts")
        return []


def _column(con, table: str, name: str) -> str:
    """The column's name, or NULL for a column that an old database does not have yet."""
    return name if name in {r[1] for r in con.execute(f"PRAGMA table_info({table})")} else "NULL"


def _only_account(con, owner: str, picked=()) -> str | None:
    """The owner when Backpost knows no other account, else None. It knows each account ticked in Setup (`picked`) and
    each that a stored match or an MMR reading of any playlist names."""
    known = [*picked]
    for table, col in (("games", "player_id"), ("matches", "player_id"), ("psynet_matches", "account_id"),
                       ("mmr", _column(con, "mmr", "account_id"))):
        known += [who for who, in _stored(con, f"SELECT DISTINCT {col} FROM {table}")]
    return None if any(who and not _same_account(who, owner) for who in known) else owner


def _mmr(con, pid: int, owner: str | None, picked=()) -> list[tuple[datetime, int, int | None]]:
    """The owner's MMR readings of the playlist, oldest first: (when, value, tier). A reading that names no account (an
    old or a typed one) counts too, until another reading of the playlist names one and Backpost knows a second
    account (_only_account): from then on it can be either account's, and rank_benchmarks.current_rank leaves it out as
    well."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(mmr)")}
    tier, account = ("tier" if "tier" in cols else "NULL"), ("account_id" if "account_id" in cols else "NULL")
    rows = con.execute(f"SELECT value, {tier}, entered_at, {account} FROM mmr WHERE playlist = ?", (pid,)).fetchall()
    if owner:
        named = [r for r in rows if r[3] is not None]
        if 0 < len(named) < len(rows) and _only_account(con, owner, picked) is None:
            rows = named
        rows = [r for r in rows if r[3] is None or _same_account(r[3], owner)]
    out = []
    for value, t, entered, _who in rows:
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


def _match_starts(con) -> tuple[list[tuple[datetime, int | None, str]], set]:
    """Every stored match that names one account, oldest first: (start, playlist, account in lower case). Every
    playlist and every result counts, an abandoned match too. A match that two accounts hold names neither. A start
    that is not stored is worked out from the match's end; it lies inside the match. Beside them the guid of every
    stored match, also of one that names no account."""
    from backpost.live import normalize_guid
    began = _column(con, "matches", "started_at")
    found: dict = {}  # match -> [start, playlist, accounts]
    guids = set()
    for table, sql in (
            ("games", "SELECT id, match_guid, player_id, playlist_id, NULL, played_at, duration_s FROM games"),
            ("matches", f"SELECT id, match_guid, player_id, playlist, {began}, ended_at, 0 FROM matches"),
            ("psynet", "SELECT rowid, match_key, account_id, playlist, started_at, NULL, 0 FROM psynet_matches")):
        for rid, guid, account, playlist, started, ended, length in _stored(con, sql):
            key = normalize_guid(guid) if guid else (table, rid)
            guids.add(key)
            when = timeutil.parse_stored(started)
            if when is None and (end := timeutil.parse_stored(ended)) is not None:
                when = end - timedelta(seconds=float(length or 0))
            if when is None or not account:
                continue
            match = found.setdefault(key, [when, playlist, set()])
            match[0] = min(match[0], when)
            match[2].add(str(account).lower())
    return sorted(((when, playlist, *accounts) for when, playlist, accounts in found.values() if len(accounts) == 1),
                  key=lambda m: m[0]), guids


def _strange_ends(con, stored: set) -> list[datetime]:
    """The end of each match that Backpost saw live without a picked account in it, oldest first: the live client
    stores the events of every match, and a match row only when it saw a picked account (live.LiveClient._ledger). A
    match of `stored` (the guids of _match_starts) is the player's own: a replay or the match history can hold a match
    that has no match row."""
    from backpost.live import END_EVENTS, normalize_guid
    found = _stored(con, "SELECT match_guid, MIN(received_at) FROM live_events "
                         f"WHERE event IN ({', '.join('?' * len(END_EVENTS))}) GROUP BY match_guid", END_EVENTS)
    return sorted(datetime.fromtimestamp(ended, timezone.utc) for guid, ended in found
                  if isinstance(ended, (int, float)) and guid and normalize_guid(guid) not in stored)


def _queue_accounts(con, only: str | None = None) -> dict[int, str]:
    """{launchlog_queues.id: account} of each queue start that belongs to one account.
    The log names no account, but one log is one run of the game, and a run plays on one Epic account. So the matches
    of the run name it: each match that started between the opening of the log and its last queue start, and the match
    that this last queue led to (the same playlist, within QUEUE_NEAR_S, before another run opens). Matches of two
    accounts name none. A run with no such match is of `only`, the one account that Backpost knows (None: it knows a
    second one), unless Backpost saw a match without that account in it (_strange_ends). A log stored by its file name
    has no open time in its key, and the game uses that name again for each run: there each queue start stands alone."""
    from backpost import focus
    runs: dict = {}  # run -> [opened, (last queue start, its playlist), row ids]
    for rid, log_key, seconds, queued, playlist in con.execute(
            "SELECT id, log_key, log_seconds, queued_at, playlist FROM launchlog_queues").fetchall():
        when = timeutil.parse_stored(queued)
        if when is None:
            continue
        opened = when - timedelta(seconds=float(seconds or 0))
        run = runs.setdefault(log_key if timeutil.parse_stored(log_key) is not None else (log_key, rid),
                              [opened, (when, playlist), []])
        run[0] = min(run[0], opened)
        run[1] = max(run[1], (when, playlist))
        run[2].append(rid)
    played, stored = _match_starts(con)
    starts = [m[0] for m in played]
    opens = sorted([run[0] for run in runs.values()] + [w["start"] for w in focus.run_windows(con)])
    strange = None
    out = {}
    for opened, (last, playlist), rows in runs.values():
        after = bisect_right(opens, last)
        next_run = opens[after:after + 1]
        until = min([last + timedelta(seconds=QUEUE_NEAR_S), *next_run])
        i, j, k = bisect_left(starts, opened), bisect_right(starts, last), bisect_left(starts, until)
        accounts = {m[2] for m in played[i:j]} | {m[2] for m in played[j:k] if m[1] == playlist}
        if only and not accounts:
            if strange is None:  # read here, not above: it goes through the live events of every match
                strange = _strange_ends(con, stored)
            end = bisect_left(strange, next_run[0]) if next_run else len(strange)
            if bisect_left(strange, opened) >= end:
                accounts = {only}
        if len(accounts) == 1:
            out.update(dict.fromkeys(rows, *accounts))
    return out


def _queues(con, pid: int, owner: str | None, picked=()) -> list[tuple[datetime, int]]:
    """The owner's shown MMR at each solo queue start of the playlist (db launchlog_queues), oldest first: (when,
    value). A row counts only when its run is the owner's (_queue_accounts); with no owner yet every row counts.
    The log gives the party leader's MMR and does not name the leader, so a party's row can be another player's MMR
    and is left out: its two stored values differ (launchlog.queue_row). A row that lacks the pre-divide value
    cannot be told apart and stays."""
    found = con.execute("SELECT id, queued_at, mmr_shown FROM launchlog_queues WHERE playlist = ? "
                        "AND mmr_shown IS NOT NULL AND (pre_divide_mmr IS NULL OR pre_divide_mmr = mmr_raw)",
                        (pid,)).fetchall()
    if found and owner is not None:
        accounts = _queue_accounts(con, _only_account(con, owner, picked))
        found = [row for row in found if _same_account(accounts.get(row[0]), owner)]
    out = []
    for _id, queued, value in found:
        when = timeutil.parse_stored(queued)
        if when is not None:
            out.append((when.astimezone(), round(float(value))))
    out.sort(key=lambda r: r[0])
    return out


def _readings(con, pid: int, owner: str | None, *, history=None, picked=()) -> list[tuple[datetime, int, int | None]]:
    """The rank line, oldest first: (when, value, tier) from three sources.
    - each listed match (psynet_matches) gives two exact points: its MMR before at its start, after at its end;
    - the mmr snapshots (_mmr: the close-fetch reading, a manual entry);
    - each solo queue start of the owner in the game's log (_queues; no playlist tier), except one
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
    points += [(w, v, t, 2) for w, v, t in _mmr(con, pid, owner, picked)]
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
    for when, value in _queues(con, pid, owner, picked):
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


def _until(rows: list[dict], now: datetime) -> list[dict]:
    """The rows up to `now`: a match that a wrong PC clock dated in the future counts nowhere on the page."""
    now_aware = now.astimezone() if now.tzinfo is None else now
    return [r for r in rows if r["when"] <= now_aware]


def _window(rows: list[dict], range_: str, now: datetime) -> tuple[list[dict], datetime | None]:
    """(the rows in the range, the range's start; None = from the first match). Future-dated rows are excluded."""
    now_aware = now.astimezone() if now.tzinfo is None else now
    current = _until(rows, now_aware)
    if range_ == "last20":
        picked = current[-LAST_GAMES:]
        return picked, (picked[0].get("start") or picked[0]["when"]) if picked else None
    if range_ in RANGE_DAYS:
        start = now_aware - timedelta(days=RANGE_DAYS[range_])
        return [r for r in current if r["when"] >= start], start
    return current, None


def _thin(values: list, limit: int = MAX_POINTS, keep: list | tuple = ()) -> list:
    """A list longer than `limit` cut to `limit` evenly picked items, the newest always kept, plus the items at the
    indexes `keep` (_extremes: an even pick alone can drop the peak of a line). A shorter list stays whole.
    ui/src/surfaces/progressThin.ts repeats this pick."""
    n = len(values)
    if n <= limit:
        return values
    step = n / limit
    even = {n - 1 - int(i * step) for i in range(limit)}
    return [values[i] for i in sorted(even.union(keep))]


def _extremes(line: list) -> list:
    """The indexes of the first lowest and the first highest value of a line, oldest first; [] for an empty line."""
    return sorted({line.index(min(line)), line.index(max(line))}) if line else []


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


def _sessions(rows: list[dict], con: sqlite3.Connection | None = None) -> int:
    """Count distinct Rocket League runs (rl_sessions) holding `rows`, matching Home, Session and Matches.
    Games outside every recorded run fall back to GAP_S clustering."""
    if not rows:
        return 0
    windows = []
    if con is not None:
        from backpost import focus
        try:
            windows = focus.session_windows(con)
        except Exception as exc:
            warn("progress", exc, "session windows")
            windows = []
    run_ids: set[int] = set()
    loose: list[dict] = []
    if windows:
        from backpost import focus
        for r in rows:
            run = focus.run_holding(windows, r["when"])
            if run is not None:
                run_ids.add(run["id"])
            else:
                loose.append(r)
    else:
        loose = list(rows)
    n, last = len(run_ids), None
    for r in loose:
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
    today = now.astimezone().date()
    last = min(today, max(today if start is not None else rows[-1]["when"].date(), rows[-1]["when"].date()))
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
    match_one: dict | None = None,
    starts=_UNSET,
) -> dict:
    """The rank card. `match_one`: the first match (_rows) of a range that counts matches. Its readings begin with the
    MMR that match started on: the newest reading before the middle of it, with no other match of the playlist and no
    season start in between. Without such a reading `since` is the first reading's local date.
    When a ranked season start lies inside the range, `delta`, `first`, `readings` and `since`
    count from the readings at or after that start. `season` and `season_start` name the boundary, not the rank
    table. Fewer than two readings after the start leave `delta` and `top` None. Without a season start, `since`
    is the first reading's local date when the readings start on a later day than the range's first game.
    `starts`: the season starts, when the caller has read them (_read_season_starts)."""
    now_aware = now.astimezone() if now.tzinfo is None else now
    start_aware = start.astimezone() if start is not None and start.tzinfo is None else start
    first_game_aware = first_game.astimezone() if first_game is not None and first_game.tzinfo is None else first_game
    valid = [r for r in readings if r[0] <= now_aware + timedelta(days=1)]
    inside = [r for r in valid if start_aware is None or r[0] >= start_aware]
    newest = valid[-1] if valid else None
    if starts is _UNSET:
        starts = _read_season_starts(con, account_id, now_aware)
    begins = None
    if match_one is not None:
        middle = _middle(match_one)
        begins = next((r for r in reversed(valid) if r[0] < middle), None)
        floors = [s["start"] for s in starts or () if s["start"] <= middle]
        if match_one["gap_from"] is not None:
            floors.append(match_one["gap_from"])
        if begins is not None and floors and begins[0] < max(floors):
            begins = None
        inside = [*([begins] if begins else []), *(r for r in valid if r[0] >= middle)]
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
        late = (begins is None if match_one is not None else first_day is not None and first_game_aware is not None
                and first_day > first_game_aware.astimezone().date())
        since = first_day.isoformat() if first_day is not None and late else None
        top = (rank_top(pid, newest[1], newest[2], now_aware, con=con, account_id=account_id, season=current)
               if newest else None)
    # Thinning can omit the oldest reading. The shaded label starts with the first point actually drawn.
    plotted = _thin(inside, keep=_extremes([value for _, value, _ in inside]))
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
    key: stored value}): (points [[epoch ms, value, won, game_id]] of the range's games that hold it, rolling [[epoch
    ms, mean of the last ROLL values]] (the window runs over the games before the range too), the range's values oldest
    first, the games of all time that hold it). Unthinned. The one reading of stat_trend and the stat cards."""
    series = [values.get(r["key"]) for r in every]
    settle = sum(1 for v in series if v is not None) >= 2 * ROLL
    inside = {id(r) for r in rows}
    points, rolling, known = [], [], []
    for r, value, mean in zip(every, series, _rolling(series, settle=settle)):
        if id(r) not in inside or value is None:
            continue
        ms = _when_ms(r["when"])
        points.append([ms, value, r["won"], r.get("game_id")])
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


def moving(con, pid: int, every: list[dict], rows: list[dict], by_match: dict, band: str | None = None, *,
           player_ids=None, now: datetime | None = None) -> dict:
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
    point 2), so a pick draws the lists with no reading too. The base of the lobbies is their average. They have no
    middle half (lobby_baseline.baseline): beside them the width with no reading is Champion's, the rank every page
    falls back to."""
    from backpost import lobby_baseline, matches, rank_benchmarks as rb
    mode = matches.MMR_PLAYLISTS.get(pid)
    out = {"state": "no_rank", "mode": mode, "own": None, "own_label": None, "base_band": None, "base_label": None,
           "top": False, "games": 0, "last": MOVE_LAST, "least": MOVE_LEAST, "away": [], "toward": []}
    own = own_band(con, pid, player_ids=player_ids)
    if own is None and band is None:
        return out
    lobbies = band_base(con, pid, band, player_ids=player_ids, now=now) if band == lobby_baseline.KEY else None
    own_key = stat_list.resolve_band(pid, own or ("champion" if lobbies else band), averages=True)
    base_key = lobbies["band"] if lobbies else stat_list.resolve_band(pid, band or own, averages=True)
    out.update(own=own, own_label=rb.band_label(own) if own else None, base_band=base_key,
               base_label=lobbies["label"] if lobbies else rb.band_label(base_key),
               top=band is None and own == rb.BAND_ORDER[-1])
    own_cell = stat_list.band_cell(pid, own_key, averages=True)
    base_cell = ({k: {"median": v} for k, v in lobbies["values"].items()} if lobbies
                 else stat_list.band_cell(pid, base_key, averages=True))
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



def rank_bands(con, pid: int, what: str, band: str | None = None, *, player_ids=None,
               now: datetime | None = None) -> list[dict] | None:
    """The bands to draw behind a trend, as [{"label", "lo", "hi"}] in the trend's display unit. For a stat of
    the site's set, the own band's middle half (p25 to p75 of the site's computed stats, stat_list.band_baseline);
    None for the MMR line, a key outside the set, or a band or stat the baseline file does not hold. Never invented.
    A band read that raises gives None too (the trend shows with no band). `band` the picked band
    (picked_band) in place of the own band. The lobbies are one line: `lo` and `hi` are both their average."""
    from backpost import lobby_baseline, stat_list
    if what not in stat_list.SHOWN:
        return None
    try:
        base = band_base(con, pid, band, player_ids=player_ids, now=now)
    except Exception as exc:
        warn("progress", exc, "band read for the stat trend")
        return None
    if base and base["band"] == lobby_baseline.KEY:
        if what not in base["values"]:
            return None
        line = round(base["values"][what] * stat_list._entry(what)["scale"], 4)
        return [{"label": f"{base['label']} average", "rank": base["label"], "lo": line, "hi": line}]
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
    key), stored (games.parsed_at)}; abandoned games and games under constants.AVERAGE_MIN_SECONDS of play left out (the games every average
    reads: the trends, their rolling means, the moving lists, stat_views.owner_games; matches.average_out). Their
    results stay in _rows."""
    from backpost import matches, stats_store
    left_out = matches.average_out(con, abandoned)
    out = []
    for gid, played, won, guid, game_key, stored in con.execute(
            "SELECT id, played_at, won, match_guid, game_key, parsed_at FROM games "
            "WHERE playlist_id = ? AND player_id IS ?",
            (pid, owner)):
        when = timeutil.try_local(played)
        key = stats_store.match_key(guid) or stats_store.match_key(game_key)
        if when is None or gid in left_out or not key:
            continue
        out.append({"when": when, "won": None if won is None else bool(won), "game_id": gid, "key": key,
                    "stored": stored})
    out.sort(key=lambda r: (r["when"], r["game_id"]))
    return out


def _stats_wait(analysed: list[dict], by_match: dict, now: datetime) -> int | None:
    """The number of kept stats that the newest analysed match (the last of `analysed`) holds while more can come (0 is
    a wait too); None when it waits for nothing. A match is stored with its 'replay' rows; the site rows and the
    parser's rows follow, each source in one write. So it waits while every kept stat of one of these two is missing
    (one missing stat alone is a stat without a value), for STATS_WAIT_S at most: some matches never get them."""
    if not analysed:
        return None
    newest = analysed[-1]
    held = by_match.get(newest["key"]) or {}
    later = [k for k in stat_list.KEPT if k not in stat_list.REPLAY_KEYS.values()]
    site = [k for k in later if k in stat_list.ALIGNED_KEYS]
    parser = [k for k in later if k not in stat_list.ALIGNED_KEYS]
    if all(any(k in held for k in part) for part in (site, parser)):
        return None
    stored = timeutil.parse_stored(newest["stored"])
    # abs: a PC clock that was set back must not make the wait longer than the limit
    if stored is None or abs((now - stored).total_seconds()) >= STATS_WAIT_S:
        return None
    return sum(k in held for k in stat_list.KEPT)


def win_window(games: int) -> int:
    """The games of the Win rate line's window for a range of `games` games: WIN_ROLL_LONG over WIN_LONG_FROM games,
    else WIN_ROLL."""
    return WIN_ROLL_LONG if games > WIN_LONG_FROM else WIN_ROLL


def _record(every: list, rows: list, wins: int, losses: int) -> dict:
    """The Win rate card: wins, losses, the rate, the win rate of the last `window` games at each game of the range
    (window = win_window of the range's games; thinned; the window runs over the games before the range too, and
    the line starts with a full window, at the window-th game of the playlist, so every point is the rate of `window`
    games as the caption says; fewer games draw no line), rolling_at (the epoch ms of each point, for the date labels),
    its length before thinning (rolling_n) and the indexes kept on purpose (rolling_keep, _extremes; the readout names
    the true game from the two), and window (the caption's number).
    Each point is the exact count of wins over the window, in percent at one decimal (21 of 40 is 52.5)."""
    size = win_window(len(rows))
    won = [1 if r["won"] else 0 for r in every]
    first = len(every) - len(rows)
    kept = [(every[i], round(100 * sum(won[i - size + 1:i + 1]) / size, 1))
            for i in range(max(first, size - 1), len(every))]
    keep = _extremes([v for _, v in kept])
    return {"wins": wins, "losses": losses, "rate": round(100 * wins / len(rows), 1) if rows else None,
            "rolling": _thin([v for _, v in kept], keep=keep),
            "rolling_at": _thin([_when_ms(r["when"]) for r, _ in kept], keep=keep), "rolling_n": len(kept),
            "rolling_keep": keep, "window": size}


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
    out by SQLite (no row comes back to Python): `games` (rows, last id, keyed rows, the ids of the wins added up),
    `matches` (rows, last id, abandoned rows, rows with no game yet, the ids of the wins added up), `psynet_matches`,
    `launchlog_queues` and `mmr` (rows, last id; every playlist's, because a match of any playlist can tie a queue
    start and a reading of any playlist can name a second account, _queue_accounts) and `rl_sessions` (rows, last id,
    ended rows). `psynet_matches` also gives the playlist's newest last_seen: a second history fetch rewrites a stored
    row in place and stamps it. None in memory, when the file cannot be stat'd or without `meta`. A match in play
    writes none of these (live_events, the scoreboard), so it keeps the cache: a match without a picked account
    (_strange_ends) counts at the latest from the end of its run. A result corrected in place changes the sum of the
    wins' ids, also when a second correction keeps their count. An in-place UPDATE that keeps every number misses the
    key (a game_key moved between two games by the start's key backfill)."""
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
    games = _key_row(con, "SELECT COUNT(*), MAX(id), (SELECT COUNT(*) FROM games WHERE game_key IS NOT NULL), "
                     "TOTAL(won * id) FROM games", (), "games")
    ledger = _key_row(con, "SELECT COUNT(*), MAX(id), (SELECT COUNT(*) FROM matches WHERE outcome = 'abandoned'), "
                      "(SELECT COUNT(*) FROM matches WHERE game_id IS NULL), TOTAL(won * id) FROM matches", (), "matches")
    mmr = _key_row(con, "SELECT COUNT(*), MAX(id) FROM mmr", (), "rank readings")
    history = _key_row(con, "SELECT COUNT(*), MAX(rowid), (SELECT MAX(last_seen) FROM psynet_matches "
                       "WHERE playlist = ?) FROM psynet_matches", (pid,), "match history")
    queues = _key_row(con, "SELECT COUNT(*), MAX(id) FROM launchlog_queues", (), "queues")
    runs = _key_row(con, "SELECT COUNT(*), MAX(id), COUNT(ended_at) FROM rl_sessions", (), "game runs")
    return (path, (st.st_dev, st.st_ino), rev, games, ledger, mmr, history, queues, runs)


def _playlist_data(con: sqlite3.Connection, pid: int, *, player_ids=None, stamp=_UNSET) -> tuple:
    """Memo: read a playlist's games, readings and stat values once and keep them until what they show changes
    (`stamp`: the caller's own _stamp of this read)."""
    picked = tuple(_clean_player_ids(player_ids))
    if stamp is _UNSET:
        stamp = _stamp(con, pid)
    cache_key = (stamp[0], pid, picked) if stamp else None
    if cache_key is not None:
        with _LOCK:
            hit = _CACHE.get(cache_key)
            if hit and hit[0] == stamp:
                return hit[1]
    from backpost import matches, stat_views
    owner = owner_id(con, player_ids=picked or None)
    abandoned = matches.abandoned_ids(con)
    hist = _history(con, pid, owner)
    every = _rows(con, pid, owner, abandoned=abandoned, history=hist)
    readings = _readings(con, pid, owner, history=hist, picked=picked)
    analysed = _stat_games(con, pid, owner, abandoned=abandoned)
    if not analysed:
        by_match = {}
    elif (cache_key is not None and owner is not None and pid in matches.MMR_PLAYLISTS
          and not stat_list.is_solo(pid)):  # the shared loader drops the stats 1v1 hides (SOLO_HIDDEN)
        by_match = {g["key"]: g["values"]
                    for g in (stat_views.account_games(con, owner) if picked else stat_views.owner_games(con))
                    if g["playlist_id"] == pid}
    else:
        by_match = stat_list.player_values(con, [r["key"] for r in analysed], owner)
    data = (owner, every, readings, analysed, by_match)
    if cache_key is not None:
        with _LOCK:
            _CACHE[cache_key] = (stamp, data)
    return data


def stat_trend(con: sqlite3.Connection, playlist: str, range_: str, stat_key: str, now: datetime | None = None,
               band: str | None = None, *, player_ids=None) -> dict:
    """One stored stat of the owner over time in one playlist and range: {ok, playlist, range, key, info
    (the registry words: label, unit, scale, precision, group), games (analysed games in the range), n (games in the
    range that hold the stat), total (all games that hold it), points: [[epoch ms, stored value, won]], rolling:
    [[epoch ms, mean of the last ROLL values]] (the window runs over the games before the range too), keep (the indexes
    of the line's lowest and highest mean in the points before thinning, kept on purpose), recent (mean of
    the last ROLL values in the range), mean (the range's mean), first, last (local dates), bands (rank_bands), band
    (the picked band the bands are of, picked_band; None for the own band), better (the stat's better side, which
    colours the line outside the band; None beside the lobbies: a single line has no outside)}.
    Values stay in the stored unit; the page shows value x scale in the display unit. Facts only."""
    from backpost import lobby_baseline, matches, stat_list
    by_name = {name: pid for pid, name in matches.MMR_PLAYLISTS.items()}
    playlist = playlist if playlist in by_name else "2v2"
    range_ = range_ if range_ in RANGES else DEFAULT_RANGE
    key = str(stat_key or "")
    pid = by_name[playlist]
    now = (now or datetime.now()).astimezone()
    band = picked_band(con, pid, band, player_ids=player_ids, now=now)
    owner, _, _, every, by_match = (_playlist_data(con, pid, player_ids=player_ids)
                                    if player_ids is not None else _playlist_data(con, pid))
    if owner is not None and key in stat_list.SHOWN and key not in stat_list.KEPT_SET:
        # The matches in memory hold the kept stats alone (stat_list.history_values)
        by_match = stat_list.owner_game_values(con, dict.fromkeys((r["key"] for r in every), owner))
    every = _until(every, now)
    rows, _start = _window(every, range_, now)
    values = {mk: v[key] for mk, v in by_match.items() if key in v} if key in stat_list.SHOWN else {}
    points, rolling, known, total = _series(every, rows, values)
    # One pick cuts both lists, so a drawn point keeps its own mean. Only the first points of a history have none.
    skip = len(points) - len(rolling)
    keep = [skip + i for i in _extremes([mean for _, mean in rolling])]
    drawn = _thin(list(range(len(points))), keep=keep)
    with_value = [r for r in rows if values.get(r["key"]) is not None]
    return {"ok": True, "playlist": playlist, "range": range_, "key": key, "info": stat_list._entry(key),
            "games": len(rows), "n": len(known), "total": total,
            "points": [points[i] for i in drawn], "rolling": [rolling[i - skip] for i in drawn if i >= skip],
            "keep": keep,
            "recent": _mean(known[-ROLL:]), "mean": _mean(known),
            "first": with_value[0]["when"].date().isoformat() if with_value else None,
            "last": with_value[-1]["when"].date().isoformat() if with_value else None,
            "bands": rank_bands(con, pid, key, band, player_ids=player_ids, now=now), "band": band,
            "better": _better(pid, key) if key in stat_list.SHOWN and band != lobby_baseline.KEY else None}


def progress(con: sqlite3.Connection, playlist: str, range_: str, now: datetime | None = None,
             band: str | None = None, *, player_ids=None) -> dict:
    """The Progress page answer for one playlist ("1v1" / "2v2" / "3v3") and one range (RANGES; anything else is
    DEFAULT_RANGE). Module docstring for the shape. `band` the rank band to compare with (picked_band; None, an
    unknown name or the own band: the default). The Moving lists follow it; the rank, record and activity never do.
    Adds band (the pick or None), own_band (own_band), compare (the band in use: the pick, else the own band, else
    Champion as stat_list.band_baseline reads it; None for a playlist outside the band file), bands
    (compare_bands), lobbies (the row's one more choice, lobby_baseline.choice) and stats_wait (_stats_wait: while it
    is not None, the open page asks again)."""
    from backpost import lobby_baseline, matches
    by_name = {name: pid for pid, name in matches.MMR_PLAYLISTS.items()}
    playlist = playlist if playlist in by_name else "2v2"
    range_ = range_ if range_ in RANGES else DEFAULT_RANGE
    pid = by_name[playlist]
    now = (now or datetime.now()).astimezone()
    own = own_band(con, pid, player_ids=player_ids)
    band = picked_band(con, pid, band, player_ids=player_ids, now=now)
    bands = compare_bands(pid)
    stamp = _stamp(con, pid)
    owner, every, readings, analysed, by_match = _playlist_data(con, pid, player_ids=player_ids, stamp=stamp)
    starts = _read_season_starts(con, owner, now)
    every, analysed = _until(every, now), _until(analysed, now)
    rows, start = _window(every, range_, now)
    wins = sum(1 for r in rows if r["won"])
    losses = len(rows) - wins
    in_range = _window(analysed, range_, now)[0]
    try:  # A failed read costs only the two lists
        moved = moving(con, pid, analysed, in_range, by_match, band, player_ids=player_ids, now=now)
    except Exception as exc:
        warn("progress", exc, "trend lists read")
        moved = None
    return {
        "ok": True, "playlist": playlist, "range": range_, "ranges": list(RANGES),
        "empty": len(every) < MIN_GAMES, "need": max(0, MIN_GAMES - len(every)), "total_games": len(every),
        "games": len(rows), "with_replay": sum(1 for r in rows if r["game_id"] is not None),
        "first": rows[0]["when"].date().isoformat() if rows else None,
        "last": rows[-1]["when"].date().isoformat() if rows else None,
        "sessions": _sessions(rows, con),
        "rank": _rank(pid, readings, start, now, rows[0]["when"] if rows else None, con=con, account_id=owner,
                      match_one=rows[0] if range_ == "last20" and rows else None, starts=starts),
        "record": _record(every, rows, wins, losses),
        "activity": _buckets(rows, start, now),
        "moving": moved,
        "band": band, "own_band": own, "bands": bands,
        "lobbies": (lobby_baseline.choice(con, pid, owner, now, player_ids=player_ids, stamp=stamp, starts=starts,
                                          games=analysed) if bands else None),
        "compare": (band or own or "champion") if bands else None,
        "stats_wait": _stats_wait(analysed, by_match, now),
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
                       "rolling_keep": [], "window": WIN_ROLL},
            "activity": {"unit": "day", "buckets": []},
            "moving": None, "band": None, "own_band": None, "bands": [], "lobbies": None, "compare": None,
            "stats_wait": None}
