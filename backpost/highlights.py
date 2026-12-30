"""Stat highlights (the stat site's set): the few stats of one match that
differ most from the owner's own recent average on that playlist and from the own rank band's median. Data only:
numbers and differences. No sentence, no advice, no tone, no good/bad words. The colour flag
of the band difference follows the stat's better side (band_good), data only.
The candidates are the kept stats only (stat_list.KEPT, shown_keys).

The candidates are the site-set keys a surface shows (stat_list.SHOWN, which holds no HIDDEN key and no 'backpost'
detector key), with the game's own account and values from stat_values,
labels and display units from the stat registry (stat_list.SITE_STATS). A match without the owner's 'site_aligned'
rows (site_stats.SOURCE) has no highlight: nothing is invented and nothing falls back to the old games columns.
The comparison points:
- own: per key, the mean of the owner's last OWN_GAMES values of that key, from games on the same playlist played
  before this match (same player, abandoned games and games without 'site_aligned' rows left out), with the sample
  standard deviation; no own baseline with fewer than OWN_MIN_GAMES values;
- band: the own rank band's median of the site's computed stats (backpost/site_baseline.json through
  stat_list.band_baseline); its p25-p75 spread is the scale of a band difference. None for a playlist, band or key
  the file does not hold.

`candidates()` builds one Candidate per shown key with a match value. `pick_highlights()` (the one pick rule)
chooses and orders them. `match_highlights()` turns the picked ones into payload dicts.
"""
from __future__ import annotations

import math
import sqlite3
import threading
from collections import OrderedDict
from dataclasses import dataclass
from itertools import islice

from backpost import report_fmt, site_stats, stat_list, stats_store

OWN_GAMES = 20      # The own baseline is the last 20 values of the key on the playlist before the match
# Fewer own values than this: no "your usual" on any page. The sheet and Session read it as stat_views.USUAL_MIN.
OWN_MIN_GAMES = 10
LIMIT = 3           # highlights per match by default
PICK_CAP = 4.0               # pick rule: a size above 4 scale units counts as 4
PICK_MIN_STRENGTH = 0.5      # pick rule: below half a scale unit a difference is noise, not a highlight
# The keys never offered: the match row's play time (not a player stat) and any detector key (source 'backpost'; SHOWN
# holds none, this guards a later registry change).
_NEVER_PREFIX = ("kickoff.", "turnover.")

# Shown keys that measure one thing (one quantity in two units, or two shares that always add up to the whole).
# The pick takes at most one key of each group, so the highlights are different measures; every surface that skips a
# stat a highlight shows skips the whole group (the payload's measure_keys). A key outside every group is its own one.
_TIME_PERCENT = (
    "boost.{}_zero_boost", "boost.{}_boost_0_25", "boost.{}_boost_50_75",
    "movement.{}_supersonic_speed", "movement.{}_boost_speed", "movement.{}_slow_speed", "movement.{}_ground",
    "movement.{}_low_air", "movement.{}_high_air",
    "positioning.{}_defensive_third", "positioning.{}_neutral_third", "positioning.{}_offensive_third",
    "positioning.{}_most_back", "positioning.{}_most_forward", "positioning.{}_closest_to_ball",
    "positioning.{}_farthest_from_ball")
SAME_MEASURE: tuple[frozenset[str], ...] = (
    frozenset({"movement.avg_speed", "movement.avg_speed_percentage"}),  # speed: km/h and % of supersonic
    frozenset({"boost.amount_collected", "boost.bcpm"}),  # boost collected: per game and per minute
    frozenset({"boost.amount_collected_big", "boost.count_collected_big"}),  # big pads collected: boost and count
    frozenset({"boost.amount_stolen_big", "boost.count_stolen_big"}),  # big pads stolen: boost and count
    # time (s) and share of the match (%) of one state
    *(frozenset({t.format("time"), t.format("percent")}) for t in _TIME_PERCENT),
    # two halves of the field and the two sides of the ball: one share gives the other
    frozenset({"positioning.time_defensive_half", "positioning.percent_defensive_half",
               "positioning.time_offensive_half", "positioning.percent_offensive_half"}),
    frozenset({"positioning.time_behind_ball", "positioning.percent_behind_ball",
               "positioning.time_infront_ball", "positioning.percent_infront_ball"}),
)
_MEASURE_OF = {k: g for g in SAME_MEASURE for k in g}


def measure(key: str) -> frozenset[str]:
    """The keys that measure the same thing as `key` (its SAME_MEASURE group), `key` itself included."""
    return _MEASURE_OF.get(key, frozenset({key}))


def shown_keys() -> frozenset[str]:
    """The keys a highlight may show: the kept stats (stat_list.KEPT) of the site set every surface shows (SHOWN,
    HIDDEN already out), less the match row's play time and any detector key."""
    return frozenset(k for k in stat_list.KEPT if k in stat_list.SHOWN and k not in stat_list.HIDDEN
                     and k != stat_list.PLAY and not k.startswith(_NEVER_PREFIX) and k in stat_list.SITE_STATS)


@dataclass(frozen=True)
class Candidate:
    """One shown site key of one match, with every number the pick rule may need. All numbers are in the key's
    stored site unit (never display units). Signed differences are value minus reference: positive means the match
    value is higher.

    key          str            the site key ("positioning.percent_behind_ball")
    value        float          this match's value
    own_n        int            own values behind the mean (0..OWN_GAMES)
    own_mean     float | None   mean of those values; None when own_n < OWN_MIN_GAMES
    own_sd       float | None   sample standard deviation (n - 1) of those values; None when own_mean is None; can be 0
    own_diff     float | None   value - own_mean; None without own_mean
    own_z        float | None   own_diff / own_sd; None without own_sd or when own_sd is 0
    band         str | None     the own band ("champion"); None without a band median of the key
    band_median  float | None   the band's median of the key; None when the file holds none
    band_spread  float | None   p75 - p25 of the band; None without both or when not above 0
    band_diff    float | None   value - band_median; None without band_median
    band_z       float | None   band_diff / band_spread; None without band_spread
    """
    key: str
    value: float
    own_n: int
    own_mean: float | None
    own_sd: float | None
    own_diff: float | None
    own_z: float | None
    band: str | None
    band_median: float | None
    band_spread: float | None
    band_diff: float | None
    band_z: float | None


def pick_highlights(candidates: list[Candidate], limit: int) -> list[Candidate]:
    """The pick rule: which candidates become highlights, in shown order. Pure: no I/O, no clock. Returns at
    most `limit` entries, each one of `candidates`.

    A difference counts when it is a finite number, not 0, and (for known SITE_STATS keys) non-zero after rounding to
    shown precision (shown_diff). The strength of a candidate is the larger of two sizes on one scale:
    - own: |own_z| (own standard deviations); an own history with no spread (own_sd 0) and a difference gets the cap;
    - band: |band_z| (the band's p25-p75 spreads); a band without a spread gives no band size.
    Each size stops at PICK_CAP, so one freak value cannot hide the order of the others. A candidate whose strength
    is below PICK_MIN_STRENGTH (including one whose shown diff is 0 against every available baseline) is never a
    highlight, so a match can have 0 to `limit` highlights: a weak difference never fills a slot. Order: candidates
    with a non-zero shown rank-band diff first, then strength, then key, so the same input always gives the same
    output; of a repeated key the first entry counts. Of the keys of one measure (SAME_MEASURE, e.g. speed in km/h
    and in % of supersonic) only the strongest is taken, so the highlights are different measures."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return []

    def _finite(x) -> bool:
        return not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(x)

    def counts(diff) -> bool:
        return _finite(diff) and diff != 0

    def size(x) -> float | None:
        if isinstance(x, bool) or not isinstance(x, (int, float)) or math.isnan(x):
            return None
        return min(abs(float(x)), PICK_CAP)  # an infinite size (a scale near 0) is the cap, not dropped

    scored: list[tuple[bool, float, str, Candidate]] = []
    seen: set[str] = set()
    for c in candidates or []:
        if not isinstance(c, Candidate) or not isinstance(c.key, str) or c.key in seen:
            continue
        seen.add(c.key)
        w = stat_list.SITE_STATS.get(c.key)
        own_shown = shown_diff(w, c.value, c.own_mean, mean=True) if w and _finite(c.value) and _finite(c.own_mean) else None
        band_shown = shown_diff(w, c.value, c.band_median) if w and _finite(c.value) and _finite(c.band_median) else None
        strength = 0.0
        if counts(c.own_diff) and own_shown != 0:
            own = size(c.own_z)
            if own is None and c.own_sd == 0:
                own = PICK_CAP
            strength = max(strength, own or 0.0)
        if counts(c.band_diff) and band_shown != 0:
            strength = max(strength, size(c.band_z) or 0.0)
        if strength < PICK_MIN_STRENGTH:  # a weak difference is no highlight: fewer than `limit` is a valid result
            continue
        band_nonzero = (band_shown is not None and band_shown != 0) if w else counts(c.band_diff)
        scored.append((band_nonzero, strength, c.key, c))
    scored.sort(key=lambda s: (not s[0], -s[1], s[2]))
    out: list[Candidate] = []
    taken: set[str] = set()
    for _, _, key, c in scored:
        if len(out) >= limit:
            break
        if key in taken:  # a key of a measure already picked
            continue
        taken |= measure(key)
        out.append(c)
    return out


# ---------------------------------------------------------------- loading

_CACHE: dict = {}
_LOCK = threading.Lock()


class _Timeline(dict):
    """The rows of _timeline, with the answers worked out from them (stat_views.Answers)."""

    def __init__(self, groups):
        from backpost import stat_views
        super().__init__(groups)
        self.answers = stat_views.Answers()


def _timeline(con: sqlite3.Connection) -> dict[tuple, tuple[tuple[float, int, str | None], ...]] | None:
    """Parsed (when, row_id, match_key) tuples per (playlist_id, player_id), newest first, kept per database
    file under stat_views._stamp(con). None when _stamp returns None (in-memory DB, missing meta): caller
    parses without caching."""
    from backpost import stat_views
    stamp = stat_views._stamp(con)
    if stamp is None:
        return None
    g_rows = stamp[2]
    key = stamp[0]
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]
    groups: dict[tuple, list[tuple[float, int, str | None]]] = {}
    for row in g_rows:
        row_id, played, _won, pid, player, guid, game_key = row[:7]
        when = _when(played)
        if when is None:
            continue
        mk = stats_store.match_key(guid) or stats_store.match_key(game_key)
        groups.setdefault((pid, player), []).append((when, int(row_id), mk))
    for rows in groups.values():
        rows.sort(reverse=True)
    frozen = _Timeline((k, tuple(v)) for k, v in groups.items())
    with _LOCK:
        _CACHE[key] = (stamp, frozen)
    return frozen


def _num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None  # a missing or non-number stat is no value
    v = float(value)
    return v if math.isfinite(v) else None


def _when(text) -> float | None:
    from backpost.timeutil import try_local
    when = try_local(text)
    return when.timestamp() if when is not None else None


def _aligned_values(con: sqlite3.Connection, match_key: str, player_id: str | None = None) -> dict | None:
    """The owner's values of one match (stat_list.owner_match_read: one read of that match) when it holds the owner's
    'site_aligned' rows: {site key: value} ({} for such a match without a value); None without those rows."""
    values, sources = stat_list.owner_match_read(con, match_key, player_id)
    if site_stats.SOURCE not in sources:
        return None
    return values or {}


def _earlier_keys(con: sqlite3.Connection, game: dict, *, abandoned=None) -> list[str]:
    """The match keys of the owner's games before `game` on its playlist, newest first: same player_id and
    playlist_id; the match itself, games without a readable played_at or match key, later games and abandoned games
    stay out. Ties in time go by id."""
    at = _when(game.get("played_at"))
    if at is None:
        return []
    from backpost.matches import average_out
    excluded = average_out(con, abandoned)
    gid = int(game.get("id") or 0)
    timeline = _timeline(con)
    if timeline is not None:
        before = timeline.get((game.get("playlist_id"), game.get("player_id")), ())
    else:
        before = []
        for row_id, played, guid, game_key in con.execute(
                "SELECT id, played_at, match_guid, game_key FROM games WHERE playlist_id IS ? AND player_id IS ? "
                "AND id != ?", (game.get("playlist_id"), game.get("player_id"), gid)):
            when = _when(played)
            if when is None or row_id in excluded or (when, row_id) >= (at, gid):
                continue
            # the key of stats_store.match_key_for_game, from the row already read
            before.append((when, row_id, stats_store.match_key(guid) or stats_store.match_key(game_key)))
        before.sort(reverse=True)
    out: list[str] = []
    seen: set[str] = set()
    for when, row_id, mk in before:
        if row_id == gid or row_id in excluded or (when, row_id) >= (at, gid):
            continue
        if mk and mk not in seen:
            seen.add(mk)
            out.append(mk)
    return out


def own_values(con: sqlite3.Connection, game: dict, keys, *, abandoned=None,
               earlier: list[str] | None = None,
               reads: dict[tuple[str, str | None], dict | None] | None = None) -> dict[str, list[float]]:
    """{key: values} of the owner's last OWN_GAMES values per key before `game` on its playlist (newest first), from
    games with the owner's 'site_aligned' rows only (see _earlier_keys for the games). Reads stat_values in batches
    (stat_list.owner_aligned_reads) starting with OWN_GAMES keys, and stops once every key holds OWN_GAMES values.
    An optional `reads` dict ({(match key, player id): values | None}) is populated and shared across calls."""
    keys = list(keys)
    if earlier is None:
        earlier = _earlier_keys(con, game, abandoned=abandoned)
    out: dict[str, list[float]] = {k: [] for k in keys}
    if not earlier or not keys:
        return out
    open_keys = set(keys)
    player = game.get("player_id")
    pos = 0
    batch_size = OWN_GAMES
    n = len(earlier)
    while open_keys and pos < n:
        end = min(n, pos + batch_size)
        chunk = earlier[pos:end]
        pos = end
        batch_size = OWN_GAMES * 2
        batch = reads if reads is not None else {}
        missing = [(mk, player) for mk in chunk if (mk, player) not in batch]
        if missing:
            batch.update(stat_list.owner_aligned_reads(con, missing))
        for mk in chunk:
            if not open_keys:
                break
            values = batch.get((mk, player))
            if values is None:
                continue
            for k in keys:
                v = _num(values.get(k))
                if v is not None and len(out[k]) < OWN_GAMES:
                    out[k].append(v)
                    if len(out[k]) >= OWN_GAMES:
                        open_keys.discard(k)
    return out


def session_highlights(con: sqlite3.Connection, games: list[dict], *,
                       abandoned=None) -> dict[int, list[dict] | None]:
    """{game_id: match_highlights} for all replay games of one session, sharing one batched stat_values read
    (stat_list.owner_aligned_reads), one earlier-games query per (playlist_id, player_id) and one band cache. The same
    games are answered from memory (stat_views.Answers), unless one of them could not be read."""
    if not games:
        return {}
    from backpost import rank_benchmarks, stat_views
    from backpost.matches import abandoned_ids, average_out
    if abandoned is None:
        abandoned = abandoned_ids(con)
    left_out = average_out(con, abandoned)
    out: dict[int, list[dict] | None] = {}
    groups: dict[tuple, list[dict]] = {}
    for game in games:
        gid = game.get("id")
        if gid is None:
            continue
        if int(gid) in abandoned:
            out[int(gid)] = []
            continue
        groups.setdefault((game.get("playlist_id"), game.get("player_id")), []).append(game)
    if not groups:
        return out
    timeline = _timeline(con)

    def state() -> tuple:
        ko = rank_benchmarks.kickoff_ranks(con, games)
        ko_sig = tuple(
            (g.get("id"), (ko.get(rank_benchmarks.kickoff_key(g.get("playlist_id"), g.get("player_id"),
                                                              g.get("match_guid"))) or {}).get("band"))
            for g in games
        )
        return (set(abandoned), left_out, stat_list._baseline_stamp(),
                [stat_views.rank_state(con, pid, player) for pid, player in groups
                 if pid in rank_benchmarks.PLAYLIST_LABELS],
                ko_sig)

    fields = ("id", "playlist_id", "player_id", "played_at", "match_guid", "game_key")
    return stat_views.answered(timeline, repr([[game.get(f) for f in fields] for game in games]), state,
                               lambda: _group_highlights(con, groups, out, left_out, timeline),
                               whole=lambda found: None not in found.values())


def _group_highlights(con: sqlite3.Connection, groups: dict[tuple, list[dict]], out: dict, left_out: set[int],
                      timeline: _Timeline | None) -> dict[int, list[dict] | None]:
    """session_highlights of the games by (playlist_id, player_id), added to `out`."""
    earlier_by_gid: dict[int, list[str]] = {}
    own_mk_by_gid: dict[int, str | None] = {}
    batch_keys: list[tuple[str, str | None]] = []
    for (pid, player), group in groups.items():
        if timeline is not None:
            all_rows = timeline.get((pid, player), ())
        else:
            all_rows = []
            for row_id, played, guid, game_key in con.execute(
                    "SELECT id, played_at, match_guid, game_key FROM games "
                    "WHERE playlist_id IS ? AND player_id IS ?", (pid, player)):
                when = _when(played)
                if when is None or row_id in left_out:
                    continue
                all_rows.append((when, row_id, stats_store.match_key(guid) or stats_store.match_key(game_key)))
            all_rows.sort(reverse=True)
        for game in group:
            gid = int(game["id"])
            mk = stats_store.match_key(game.get("match_guid")) or stats_store.match_key(game.get("game_key"))
            own_mk_by_gid[gid] = mk
            if mk:
                batch_keys.append((mk, player))
            at = _when(game.get("played_at"))
            if at is None:
                earlier_by_gid[gid] = []
                continue
            ear: list[str] = []
            seen: set[str] = set()
            for when, row_id, rmk in all_rows:
                if row_id == gid or row_id in left_out or (when, row_id) >= (at, gid):
                    continue
                if rmk and rmk not in seen:
                    seen.add(rmk)
                    ear.append(rmk)
            earlier_by_gid[gid] = ear
            batch_keys.extend((key, player) for key in ear[:OWN_GAMES])
    try:
        reads = stat_list.owner_aligned_reads(con, batch_keys)
    except sqlite3.OperationalError as exc:
        if stat_list.is_missing_table(exc):
            from backpost.logutil import warn
            warn("matches", exc, "stat highlights", once="matches-highlights")
            for group in groups.values():
                for game in group:
                    out[int(game["id"])] = None
            return out
        raise
    from backpost import rank_benchmarks
    shown = set(shown_keys())
    bands: dict = {}
    ko_map = rank_benchmarks.kickoff_ranks(con, [g for grp in groups.values() for g in grp])
    for (_, player), group in groups.items():
        for game in group:
            gid = int(game["id"])
            try:
                mk = own_mk_by_gid.get(gid)
                got = reads.get((mk, player)) if mk else None
                if not got:
                    out[gid] = []
                    continue
                site = {k: v for k, v in ((k, _num(v)) for k, v in got.items()) if k in shown and v is not None}
                if not site:
                    out[gid] = []
                    continue
                own = own_values(con, game, sorted(site), abandoned=left_out,
                                 earlier=earlier_by_gid.get(gid, []), reads=reads)
                ko = ko_map.get(rank_benchmarks.kickoff_key(game.get("playlist_id"), player, game.get("match_guid")))
                out[gid] = match_highlights(con, dict(game), abandoned=left_out, site=site, own=own, bands=bands,
                                            band=ko["band"] if ko else None)
            except Exception as exc:
                from backpost.logutil import warn
                warn("matches", exc, "stat highlights", once="matches-highlights")
                out[gid] = None
    return out


def match_values(con: sqlite3.Connection, game: dict) -> dict[str, float]:
    """{shown key: the owner's value} of the match; {} when the match has no 'site_aligned' rows of the owner (no
    highlight then, never invented values)."""
    gid = game.get("id")
    if isinstance(gid, bool) or not isinstance(gid, int):
        return {}
    row = con.execute("SELECT match_guid, game_key, player_id FROM games WHERE id = ?", (gid,)).fetchone()
    if row is None:
        return {}
    mk = stats_store.match_key(row[0]) or stats_store.match_key(row[1])
    got = _aligned_values(con, mk, row[2]) if mk else None
    if not got:
        return {}
    keys = shown_keys()
    return {k: v for k, v in ((k, _num(v)) for k, v in got.items()) if k in keys and v is not None}


def _sd(values: list[float], mean: float) -> float:
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1)) if len(values) > 1 else 0.0


def candidate(key: str, value: float, own: list[float], band: str | None, cell: dict | None) -> Candidate:
    """The Candidate of one shown key from its match value, own values and band cell ({median, p25, p75})."""
    mean = sd = diff = z = None
    if len(own) >= OWN_MIN_GAMES:
        mean = sum(own) / len(own)
        sd = _sd(own, mean)
        diff = value - mean
        z = diff / sd if sd > 0 else None
    cell = cell or {}
    median = _num(cell.get("median"))
    lo, hi = _num(cell.get("p25")), _num(cell.get("p75"))
    spread = hi - lo if median is not None and lo is not None and hi is not None and hi - lo > 0 else None
    band_diff = None if median is None else value - median
    band_z = None if spread is None else band_diff / spread
    return Candidate(key=key, value=value, own_n=len(own), own_mean=mean, own_sd=sd, own_diff=diff, own_z=z,
                     band=band if median is not None else None, band_median=median, band_spread=spread,
                     band_diff=band_diff, band_z=band_z)


def _band(con, game: dict, bands: dict | None = None, band: str | None = None, *,
          player_ids=None) -> tuple[dict | None, dict]:
    """(band_baseline dict or None, {key: {median, p25, p75}}) of the game's playlist and account; `bands`
    ({(playlist, account, band): answer}) keeps the answer for the next game of both (first_highlights)."""
    pid, player_id = game.get("playlist_id"), game.get("player_id")
    ckey = (pid, player_id, band)
    if bands is not None and ckey in bands:
        return bands[ckey]
    base = stat_list.band_baseline(con, pid, band=band, player_id=player_id, player_ids=player_ids)
    cells = {k: {"median": v, "p25": base["lo"].get(k), "p75": base["hi"].get(k)}
             for k, v in base["values"].items()} if base else {}
    answer = (base or None, cells)
    if bands is not None:
        bands[ckey] = answer
    return answer


def _build(con, game: dict, *, abandoned=None, site=None, own=None, bands=None,
           band: str | None = None, player_ids=None) -> tuple[list[Candidate], dict | None]:
    values = match_values(con, game) if site is None else site
    shown = shown_keys()
    keys = sorted(k for k in (values or {}) if k in shown)  # A caller's site values may hold more keys
    if not keys:
        return [], None
    if own is None or not all(k in own for k in keys):
        own = own_values(con, game, keys, abandoned=abandoned)
    base, cells = _band(con, game, bands, band=band, player_ids=player_ids)
    used_band = base["band"] if base else None
    return [candidate(k, values[k], own.get(k, []), used_band, cells.get(k)) for k in keys], base


def candidates(con: sqlite3.Connection, game: dict) -> list[Candidate]:
    """One Candidate per shown key the match holds (key order); [] without the owner's 'site_aligned' rows."""
    return _build(con, dict(game))[0]


# ---------------------------------------------------------------- payload

def _words(key: str) -> dict:
    return stat_list.SITE_STATS[key]


def _shown(w: dict, value: float | None, mean: bool = False) -> float | int | None:
    """A stored-unit number in display units, rounded to the registry precision (an int at precision 0). Ties
    away from zero, as the text (report_fmt.shown_number), so a value of 2.5 goals is 3 in the number and the text.
    `mean`: the value is a mean over games and takes the mean decimal rule of the text (a whole-number stat keeps one
    decimal under 10: 0.7 stays 0.7; an int when it rounds whole)."""
    if value is None:
        return None
    p = int(w.get("precision") or 0)
    x = value * float(w.get("scale") or 1.0)
    dp = 1 if mean and p == 0 and abs(x) < 10 else p
    v = float(report_fmt._away(x, dp))
    v = int(v) if p == 0 and v == int(v) else v
    return 0 if v == 0 else v  # no -0


def _unit(w: dict) -> str:
    """The registry's display unit ("%", "km/h", "/min", ""); report_fmt.with_unit puts the space or none."""
    return w.get("unit") or ""


def number_text(w: dict, value: float | None, mean: bool = False) -> str | None:
    """'79%', '56 km/h', '412 /min', '12 s' (a no-break space, report_fmt.with_unit), '1,204'; the registry precision
    (report_fmt.shown_number, the decimal rule; `mean` for a mean over games: '0.7' goals), true minus below zero;
    None for None."""
    if value is None:
        return None
    shown = report_fmt.shown_number(value * float(w.get("scale") or 1.0), int(w.get("precision") or 0), mean=mean)
    return report_fmt.with_unit(shown, _unit(w))


def shown_diff(w: dict, value: float | None, reference: float | None, mean: bool = False) -> float | int | None:
    """The difference of the two numbers as shown (shown value minus shown reference), so '50 km/h' against
    '58 km/h' reads −8 and never −7; None when one is missing. `mean`: the reference is a mean over games, shown by
    the mean decimal rule (_shown), so 1 goal against a usual of 0.7 reads +0.3, the difference of the two texts."""
    a, b = _shown(w, value), _shown(w, reference, mean=mean)
    if a is None or b is None:
        return None
    p = int(w.get("precision") or 0)
    d = round(a - b, max(p, 1 if isinstance(b, float) and b != int(b) else 0))
    d = int(d) if d == int(d) and p == 0 else d
    return 0 if d == 0 else d


def diff_text(w: dict, diff: float | int | None) -> str | None:
    """A shown difference (display units, see shown_diff) with its sign: '+6' for a percent stat (bare),
    '−12 km/h', '0'; None for None. The one formatter is report_fmt.change_text. At the registry precision; a
    difference against a mean (shown_diff with `mean`) of a whole-number stat keeps its one decimal ('+0.3')."""
    if diff is None:
        return None
    p = int(w.get("precision") or 0)
    return report_fmt.change_text(diff, 1 if p == 0 and diff != int(diff) else p, _unit(w))


def band_good(side: str | None, value, lo=None, hi=None, words: dict | None = None) -> bool | None:
    """Colour flag of a value against a rank's middle half (stat_list.range_side): True outside on the stat's better
    side, False outside on the worse side, None inside the range, without a range, or without a better side."""
    rside = stat_list.range_side(value, lo, hi, side, words)
    if rside == "better":
        return True
    if rside == "worse":
        return False
    return None


def _side(playlist_id, key: str) -> str | None:
    """stat_list.better_side of the match's playlist; None for a playlist that is no whole number."""
    if isinstance(playlist_id, bool) or not isinstance(playlist_id, int):
        return None
    return stat_list.better_side(playlist_id, key)


def highlight(c: Candidate, base: dict | None, playlist_id=None) -> dict:
    """The payload dict of one picked candidate (field list in match_highlights). `direction` is the stat's
    better side in `playlist_id` (stat_list.better_side), band_good and good its colour flag against the rank's middle
    half (band_good); own_good stays None (the usual has no colour)."""
    w = _words(c.key)
    # the usual is a mean over the own games: the mean decimal rule, in its number, its text and the difference
    own_diff, band_diff = shown_diff(w, c.value, c.own_mean, mean=True), shown_diff(w, c.value, c.band_median)
    has_band = c.band is not None and base is not None
    side = _side(playlist_id, c.key)
    lo = (base or {}).get("lo", {}).get(c.key) if has_band else None
    hi = (base or {}).get("hi", {}).get(c.key) if has_band else None
    good = band_good(side, c.value, lo, hi, w) if has_band else None
    # measure_keys names the kept keys of the measure only (a cut twin such as a time_* key is on no surface)
    return {"key": c.key, "measure_keys": sorted(k for k in measure(c.key) if k in stat_list.KEPT_SET),
            "label": w["label"], "short": w["short"],
            "unit": w.get("unit") or "",
            "precision": int(w.get("precision") or 0), "direction": side,
            "value": _shown(w, c.value), "value_text": number_text(w, c.value),
            "own_mean": _shown(w, c.own_mean, mean=True), "own_mean_text": number_text(w, c.own_mean, mean=True),
            "own_n": c.own_n,
            "own_diff": own_diff, "own_diff_text": diff_text(w, own_diff), "own_good": None,
            "band": c.band if has_band else None, "band_label": base["label"] if has_band else None,
            "band_median": _shown(w, c.band_median) if has_band else None,
            "band_median_text": number_text(w, c.band_median) if has_band else None,
            "band_diff": band_diff if has_band else None,
            "band_diff_text": diff_text(w, band_diff) if has_band else None, "band_good": good,
            "good": good}


def match_highlights(con: sqlite3.Connection, game: dict, limit: int = LIMIT, *,
                     abandoned=None, site=None, own=None, bands=None, band: str | None = None,
                     player_ids=None) -> list[dict]:
    """The highlights of one replay game (a games row as a dict), in the pick rule's order; [] for a match without
    the owner's 'site_aligned' rows. Each highlight: key (site key), measure_keys (the sorted kept keys of its
    measure, SAME_MEASURE, key included: a surface shows none of them again), label and short (both the registry label), unit
    (display unit: "%", "km/h", "/min", "s", ""), precision (decimals shown), direction (the stat's better side
    in the game's playlist, stat_list.better_side: "higher", "lower" or None);
    value, value_text; own_mean, own_mean_text, own_n (values behind the mean), own_diff, own_diff_text; band
    ("champion"), band_label ("Champion"), band_median, band_median_text, band_diff, band_diff_text;
    band_good and good (stat_list.range_side against the band's p25..p75: True outside on the better side, False
    outside on the other, None inside the range, with no side or no band; band_good), own_good always None (the usual has no colour). Data flags
    only: no words of judgement. Numbers are display units rounded to
    precision; a difference is shown value minus shown reference (shown_diff); a missing reference gives None in its
    fields. No sentence, no advice. `band` and `player_ids` as in stat_list.band_baseline."""
    game = dict(game)
    cands, base = _build(con, game, abandoned=abandoned, site=site, own=own, bands=bands, band=band,
                         player_ids=player_ids)
    if not cands:
        return []
    picked = pick_highlights(list(cands), limit)
    seen, out = set(), []
    for c in picked[:max(0, int(limit))]:
        if c not in cands or c.key in seen:  # the rule may only order and drop the given candidates
            continue
        seen.add(c.key)
        out.append(highlight(c, base, game.get("playlist_id")))
    return out


def first_highlights(con: sqlite3.Connection, games: list[dict], abandoned=None) -> dict[int, dict | None]:
    """{game id: the game's first highlight (match_highlights with limit 1) or None} for many
    games rows at once, the Matches list's row line. The same numbers as match_highlights of each game: each
    match and player pair is read once and each game's own values are its
    earlier games of the same player and playlist (the _earlier_keys rule: newest first, abandoned games, games without
    a readable time or 'site_aligned' rows left out, one per match key, OWN_GAMES values per key). An abandoned game
    or a game without the owner's 'site_aligned' rows gets None.
    All matches are read in one query (stat_list.owner_aligned_reads), and each
    group's games are walked once, oldest first, keeping per key the values of the earlier matches (newest last, a
    match key once at its newest place): a game takes the last OWN_GAMES of each key, so a key the group never
    fills costs no walk back over every earlier game."""
    from backpost.matches import abandoned_ids, average_out
    if abandoned is None:
        abandoned = abandoned_ids(con)
    left_out = average_out(con, abandoned)
    keys = shown_keys()
    groups: dict = {}
    for game in games:
        gid = game.get("id")
        if isinstance(gid, bool) or not isinstance(gid, int):
            continue
        mk = stats_store.match_key(game.get("match_guid")) or stats_store.match_key(game.get("game_key"))
        groups.setdefault((game.get("playlist_id"), game.get("player_id")), []).append(
            (_when(game.get("played_at")), gid, mk, game))
    reads = stat_list.owner_aligned_reads(con, [(r[2], player) for (_, player), rows in groups.items() for r in rows
                                                if r[2] and r[1] not in abandoned])
    read = {pair: {k: v for k, v in ((k, _num(v)) for k, v in got.items()) if k in keys and v is not None}
            for pair, got in reads.items() if got}
    from backpost import rank_benchmarks
    out: dict[int, dict | None] = {}
    bands: dict = {}
    ko_map = rank_benchmarks.kickoff_ranks(con, games)
    for (_, player), rows in groups.items():
        timed = sorted((r for r in rows if r[0] is not None), key=lambda r: (r[0], r[1]))
        history: dict[str, OrderedDict] = {k: OrderedDict() for k in keys}  # key -> {match key: value}, newest last
        for when, gid, mk, game in [r for r in rows if r[0] is None] + timed:
            site = read.get((mk, player)) if mk and gid not in abandoned else None
            if site:
                own = {k: list(islice(reversed(history[k].values()), OWN_GAMES)) if when is not None else []
                       for k in keys}
                ko = ko_map.get(rank_benchmarks.kickoff_key(game.get("playlist_id"), player, game.get("match_guid")))
                picked = match_highlights(con, game, 1, abandoned=left_out, site=site, own=own, bands=bands,
                                          band=ko["band"] if ko else None)
                out[gid] = picked[0] if picked else None
            else:
                out[gid] = None
            if when is None or gid in left_out or not mk:
                continue
            for k, v in (site or {}).items():
                held = history[k]
                if mk in held:
                    held.move_to_end(mk)
                else:
                    held[mk] = v
    return out
