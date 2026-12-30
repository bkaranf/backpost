"""The "Your lobbies" choice of the rank row: the kept stats of the other players in the user's own ranked matches of
one playlist this season, in place of a rank's median. The match page shows one match and gets their median. Progress
and Session show averages of the user's matches and get their average: the two differ where a few matches hold much of
a stat.

What counts:
- the matches the user's own averages read (progress._stat_games: no abandoned and no short match) of the account the
  page shows, from the start of the ranked season on;
- every player of those matches but the user: no account of the user counts, whichever one the page shows
  (_own_accounts, and the `player_ids` ticked in Setup);
- the PLAYER_MATCHES newest matches of one player at most, so a regular partner does not become the number;
- each stat over the players who have it: a missing stat is left out, never read as 0.
The values come from stat_list.site_values, the reader of the user's own numbers, out of the database alone.

Under NEED matches there are no numbers, only the count that the page shows ("31 of 50 ranked matches")."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime
from statistics import fmean
from typing import NamedTuple

from backpost import stat_list, stats_store
from backpost.logutil import warn

KEY = "lobbies"  # the pick's name in the pages' `band` argument, beside the rank keys
LABEL = "Your lobbies"
NEED = 50
PLAYER_MATCHES = 6

# The stored keys the kept stats read, with the play time of the match row
_STORED = tuple(sorted(
    {k for k, site in stat_list.REPLAY_KEYS.items() if site in stat_list.KEPT_SET}
    | (stat_list.ALIGNED_KEYS & stat_list.KEPT_SET)
    | {k for site in stat_list.KEPT if site in stat_list.SUBTR_FORMS
       for k in (stat_list.SUBTR_FORMS[site][1:2] if stat_list.SUBTR_FORMS[site][0] == "same"
                 else stat_list.SUBTR_FORMS[site][1:3])}
    | {stat_list.PLAY}))

_UNSET = object()
_CACHE: dict = {}
_CACHE_MAX = 12
_LOCK = threading.Lock()


class Lobbies(NamedTuple):
    """The other players of one account's ranked matches of one playlist this season."""
    mode: str
    matches: int
    players: int
    since: str                 # the season's start, a local date (YYYY-MM-DD)
    median: dict[str, float]   # {site key: value} in stored units; empty under NEED matches
    lo: dict[str, float]       # p25 and p75 of single matches
    hi: dict[str, float]
    average: dict[str, float]  # over the values of the median, so one player weighs PLAYER_MATCHES of them at most

    @property
    def ready(self) -> bool:
        return bool(self.median)


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def _account(player) -> str:
    """The account behind a stored player id, in one letter case (the tables differ in it). A split-screen guest
    ("Epic:<id>#1") plays on the account before the "#"."""
    return str(player).split("#", 1)[0].strip().lower()


def _own_accounts(con: sqlite3.Connection) -> set[str]:
    """Every account of the user that the database knows: with a match of its own, a live match, or a rank read of any
    mode. An account ticked in Setup is in none of these tables before its first match or rank read."""
    out = set()
    for table, column in (("games", "player_id"), ("matches", "player_id"), ("mmr", "account_id"),
                          ("psynet_matches", "account_id")):
        try:
            found = con.execute(f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL").fetchall()
        except sqlite3.OperationalError as exc:  # silent: an older database lacks the table or the column
            if not str(exc).lower().startswith(("no such table", "no such column")):
                raise
            continue
        out |= {_account(row[0]) for row in found}
    return out


def _match_values(con: sqlite3.Connection, keys: list[str]) -> tuple[dict[str, dict], set[str]]:
    """({match key: {player: {kept site key: value}}}, the players that own a match) of the given matches."""
    rows: dict[str, list[dict]] = {}
    owners = set()
    stored = ",".join("?" * len(_STORED))
    for i in range(0, len(keys), 400):
        chunk = keys[i:i + 400]
        marks = ",".join("?" * len(chunk))
        for mk, player, stat_key, value, source, owner in con.execute(
                f"SELECT match_key, player, stat_key, value, source, is_owner FROM stat_values "
                f"WHERE match_key IN ({marks}) AND stat_key IN ({stored})", (*chunk, *_STORED)):
            rows.setdefault(mk, []).append(
                {"player": player, "stat_key": stat_key, "value": value, "source": source})
            if owner:
                owners.add(_account(player))
    return {mk: {player: {k: v for k, v in values.items() if k in stat_list.KEPT_SET}
                 for player, values in stat_list.site_values(found).items()
                 if player != stats_store.MATCH_PLAYER and player not in stat_list.TEAM_WORDS}
            for mk, found in rows.items()}, owners


def _quantile(ordered: list[float], q: float) -> float:
    """The q-th quantile, linear between the order statistics (the rule of the shipped rank file)."""
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


def read(con: sqlite3.Connection, playlist_id, account: str | None, now: datetime | None = None, *,
         player_ids=None, stamp=_UNSET, starts=_UNSET, games=None, abandoned=None) -> Lobbies | None:
    """The lobbies of `account` in one ranked playlist. None for a playlist without ranks, with no account, before the
    first known season and after a failed read (logged): the page then loses the choice, not its numbers. `player_ids`:
    the accounts ticked in Setup. What the caller has read already, so that a page reads it once: `stamp` the state of
    the playlist's data (progress._stamp), `starts` the season starts (progress._read_season_starts), `games` the
    account's matches up to `now` (progress._stat_games), `abandoned` the abandoned ones (matches.abandoned_ids)."""
    from backpost import progress, rank_benchmarks
    mode = rank_benchmarks.PLAYLIST_LABELS.get(playlist_id) if isinstance(playlist_id, int) else None
    if mode is None or not account:
        return None
    now = (now or datetime.now()).astimezone()
    if starts is _UNSET:
        starts = progress._read_season_starts(con, account, now)
    if not starts:
        return None
    start = starts[-1]["start"].astimezone()
    try:
        if stamp is _UNSET:
            stamp = progress._stamp(con, playlist_id)
        ticked = {_account(player) for player in (account, *(player_ids or ()))}
        # The stamp counts the rank reads and the match history of every playlist, so it also moves when a row of
        # another playlist names an account of the user (_own_accounts reads every row)
        state = (stamp, start, ticked)
        # A later `now` can only add a match that the stamp does not see: one dated in the future by a wrong clock
        where = (stamp[0], playlist_id, account, now.date()) if stamp else None
        if where:
            with _LOCK:
                hit = _CACHE.get(where)
            if hit and hit[0] == state:
                return hit[1]
        if games is None:
            games = progress._stat_games(con, playlist_id, account, abandoned=abandoned)
        got = _read(con, playlist_id, mode, [g for g in games if start <= g["when"] <= now], start, ticked)
    except Exception as exc:
        warn("lobbies", exc, f"{mode} lobbies read", once=f"lobbies-read-{mode}")
        return None
    if where:
        with _LOCK:
            while len(_CACHE) >= _CACHE_MAX:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[where] = (state, got)
    return got


def _read(con, playlist_id: int, mode: str, games: list[dict], start: datetime, ticked: set[str]) -> Lobbies:
    keys = list(dict.fromkeys(g["key"] for g in reversed(games)))  # newest first
    by_match, owners = _match_values(con, keys)
    own = _own_accounts(con) | owners | ticked
    hidden = stat_list.SOLO_HIDDEN if stat_list.is_solo(playlist_id) else frozenset()
    matches, seen = 0, {}
    pooled: dict[str, list[float]] = {}
    for mk in keys:
        others = {player: values for player, values in by_match.get(mk, {}).items()
                  if values and _account(player) not in own}
        matches += bool(others)
        for player, values in others.items():
            seen[player] = seen.get(player, 0) + 1
            if seen[player] > PLAYER_MATCHES:
                continue
            for key, value in values.items():
                if key not in hidden:
                    pooled.setdefault(key, []).append(value)
    ordered = {key: sorted(values) for key, values in pooled.items()} if matches >= NEED else {}
    return Lobbies(mode, matches, len(seen), start.date().isoformat(),
                   *({key: _quantile(values, q) for key, values in ordered.items()} for q in (0.5, 0.25, 0.75)),
                   {key: fmean(values) for key, values in ordered.items()})


def picked(con: sqlite3.Connection, band, playlist_id, account: str | None, now: datetime | None = None, *,
           player_ids=None) -> bool:
    """The page asks for the lobbies and they have numbers. False while they have too few matches: the page then keeps
    its own rank."""
    if band != KEY:
        return False
    got = read(con, playlist_id, account, now, player_ids=player_ids)
    return got is not None and got.ready


def choice(con: sqlite3.Connection, playlist_id, account: str | None, now: datetime | None = None, *,
           player_ids=None, **known) -> dict | None:
    """The button and the note of the rank row: {key, label, numbers (it can be picked), matches, need, players,
    since (YYYY-MM-DD)}. None where the row has no such button (read, which takes `known`)."""
    got = read(con, playlist_id, account, now, player_ids=player_ids, **known)
    return None if got is None else {"key": KEY, "label": LABEL, "numbers": got.ready, "matches": got.matches,
                                     "need": NEED, "players": got.players, "since": got.since}


def baseline(con: sqlite3.Connection, playlist_id, account: str | None, now: datetime | None = None, *,
             player_ids=None, averages: bool = False) -> dict | None:
    """The lobbies in the shape of stat_list.band_baseline, for the places that read a rank's numbers; None while they
    are not ready. The values are medians. With `averages` (Progress and Session set a mean of matches against them)
    they are averages, and `lo` and `hi` stay empty: the middle half of ten-match means needs ten matches of one player,
    and few players come back that often."""
    from backpost import rank_benchmarks
    got = read(con, playlist_id, account, now, player_ids=player_ids)
    if got is None or not got.ready:
        return None
    return {"band": KEY, "label": LABEL, "mode": got.mode,
            "legend": f"{LABEL} · {got.mode} {'average' if averages else 'median'}",
            "values": dict(got.average if averages else got.median),
            "lo": {} if averages else dict(got.lo), "hi": {} if averages else dict(got.hi),
            "n_replays": None, "replays": None, "dates": None,
            "rank_known": rank_benchmarks.has_rank(con, playlist_id, player_id=account)}
