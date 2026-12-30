"""What the Session page shows: the list of the Rocket League runs, one run with its matches, rank cards and usual, and
the notes for a match without its replay. Home and Progress read a few of these parts too. `con` is the open connection
that backpost/app.py's Api gives them."""
from __future__ import annotations

from backpost import brand, timeutil
from backpost.app_log import _log_exc
from backpost.logutil import warn

RANK_AFTER_S = 2 * 3600  # the close fetch's rank read lands after Rocket League closed: count it for the run
RANK_PROVED_S = 7 * 86400  # A `before` read older than this before the run start proves nothing


def _session_groups(con) -> list[tuple]:
    """The Session page's sessions, oldest first: (id, started_at, ended_at, state, member ids).
    Reads focus.session_windows so Session, Matches and the match page share one session rule."""
    from backpost import focus
    return [(s["id"], s["started_at"], s["ended_at"], s["state"], list(s["member_ids"]))
            for s in focus.session_windows(con)]


def _duration(start, end) -> str | None:
    if start is None or end is None:
        return None
    minutes = max(0, int(round((end - start).total_seconds() / 60)))
    return f"{minutes // 60} h {minutes % 60:02d} min" if minutes >= 60 else f"{minutes} min"


def _session_duration(games, live, start, end) -> str | None:
    """The Session duration (page and list) over the same bounds as its span (matches.session_bounds: first
    game start to last match end); the run's own start and end only when it holds no match."""
    from backpost import matches
    first, last = matches.session_bounds(games, live)
    return _duration(first, last) if first is not None else _duration(start, end)


def _session_date(start) -> str | None:
    """'Wed 25 Nov, 10:52' or 'Wed, Nov 25, 10:52 AM' (the short day of matches._day, the year only when it is
    not this year; the Windows form, timeutil.day_clock_text). The day alone is the answer's own field "day"
    (_session_day): no page cuts it out of this text."""
    from backpost import debrief, timeutil
    return timeutil.day_clock_text(start, debrief._now()) if start is not None else None


def _session_day(start) -> str | None:
    """The day of _session_date alone: 'Wed 25 Nov' or 'Wed, Nov 25' (the Session header)."""
    from backpost import matches
    return matches._day(start) if start is not None else None


def _counted_live(live_only, cfg) -> list[dict]:
    """The live-only matches that count in a run (playlist in cfg.playlists, else the defaults);
    the others are listed with their note only. A ranked forfeit counts."""
    from backpost import matches
    tracked = matches.tracked_playlists(cfg)
    return [m for m in live_only if m["playlist_id"] in tracked]


def _result_counts(games, live_only, abandoned=frozenset()) -> tuple[int, int]:
    """(wins, losses) of a run: its games (an abandoned one in neither) and its counted live-only
    matches."""
    from backpost import matches
    return matches.wins_losses([matches._result(g, abandoned) for g in games] +
                               ["Draw" if m["won"] is None else ("Win" if m["won"] else "Loss") for m in live_only])


def session_list(con, cfg=None) -> dict:
    """The Rocket League runs newest first: {ok, sessions: [{id, state, started_at, ended_at, date, duration,
    matches, wins, losses}]}."""
    from backpost import focus, matches
    windows = focus.session_windows(con)
    if not windows:
        return {"ok": True, "sessions": []}
    abandoned = matches.abandoned_ids(con)
    games_by_sid: dict[int, list[dict]] = {}
    timed_games = []
    for gid, played_at, duration_s, won, match_guid in con.execute(
            "SELECT id, played_at, duration_s, won, match_guid FROM games ORDER BY played_at, id").fetchall():
        when = focus.try_local(played_at)
        if when is not None:
            timed_games.append((when, {"id": gid, "played_at": played_at, "duration_s": duration_s, "won": won,
                                       "match_guid": match_guid}))
    timed_games.sort(key=lambda item: (item[0], item[1]["id"]))
    for when, game in timed_games:
        run = focus.run_holding(windows, when)
        if run is not None:
            games_by_sid.setdefault(run["id"], []).append(game)
    raw_live = focus._select_live(
        con, "match_guid, ended_at, playlist, own_score, opp_score, won, outcome, mode",
        f"FROM matches WHERE {focus.NO_GAME_SQL} AND outcome != 'abandoned' ORDER BY ended_at, id")
    raw_live.sort(key=lambda r: timeutil.instant_key(r[1]))
    live_by_sid: dict[int, list[dict]] = {}
    for guid, ended, playlist, own, opp, won, outcome, mode, began in raw_live:
        when = focus.stored_local(ended)
        if when is None:
            continue
        run = focus.run_holding(windows, when)
        if run is not None:
            live_by_sid.setdefault(run["id"], []).append(
                {"match_guid": guid, "ended_at": when, "started_at": focus._live_started_local(began, when),
                 "playlist_id": playlist, "own_score": own, "opp_score": opp, "won": won, "mode": mode})
    out = []
    for w in reversed(windows):
        sid, started_at, ended_at, state = w["id"], w["started_at"], w["ended_at"], w["state"]
        start = w["start"]
        end = None if w["end"] is None else w["end"] - focus.RUN_END_PAD
        games = focus.one_per_match(con, games_by_sid.get(sid, []))
        every_live = live_by_sid.get(sid, [])
        live_only = _counted_live(every_live, cfg)
        wins, losses = _result_counts(games, live_only, abandoned)
        out.append({"id": sid, "state": state, "started_at": focus.shown(started_at), "ended_at": focus.shown(ended_at),
                    "date": _session_date(start), "duration": _session_duration(games, every_live, start, end),
                    "matches": len(games) + len(live_only), "wins": wins, "losses": losses})
    return {"ok": True, "sessions": out}


class _RankHistory:
    """Per-call parsed, instant-ordered rank history and bounded match times (no module cache)."""

    def __init__(self, con, account_id: str | None = None):
        self._con = con
        self._account_id = account_id
        self._account_low = str(account_id).strip().lower() or None if account_id else None
        self._window: tuple | None = None  # (lo, hi) aware datetimes bounding the date-range table reads
        self._mmr: dict[int, tuple[list, list]] = {}
        self._matches_loaded = False
        self._matches_by_playlist: dict[int | None, tuple[list, list]] = {}
        self._psynet_loaded = False
        self._psynet_by_playlist: dict[int, tuple[list, list[dict]]] = {}
        self._games_loaded = False
        self._games_by_playlist: dict[int | None, tuple[list, list]] = {}
        self._queues_loaded = False
        self._queues_by_playlist: dict[int, list] = {}
        self._seasons_loaded = False
        self._season_starts: list[dict] = []

    def _set_window(self, lo, hi) -> None:
        if self._window is None:
            self._window = (lo, hi)
            return
        cur_lo, cur_hi = self._window
        new_lo = min(cur_lo, lo)
        new_hi = max(cur_hi, hi)
        if new_lo != cur_lo or new_hi != cur_hi:
            self._window = (new_lo, new_hi)
            self._matches_loaded = False
            self._psynet_loaded = False
            self._games_loaded = False
            self._queues_loaded = False

    def _same_account(self, raw) -> bool:
        if self._account_low is None or raw is None:
            return True
        text = str(raw).strip().lower()
        return not text or text == self._account_low

    def season_cutoff(self, at_time, *, through=None):
        """The newest ranked season start at or before `at_time` (aware UTC), or None when none exists
        or the season read failed. Reads season_reset.season_starts at most once per _RankHistory."""
        if at_time is None:
            return None
        from datetime import timezone
        at_utc = at_time.astimezone(timezone.utc)
        if not self._seasons_loaded:
            self._seasons_loaded = True
            from backpost import season_reset
            try:
                # The first playlist can finish before another playlist's close read. Cache the whole
                # window once, then restrict each lookup to its own reading time.
                self._season_starts = season_reset.season_starts(
                    self._con, account_id=self._account_id, now=through or at_utc
                )
            except Exception as exc:
                warn("app", exc, "session rank card season starts", once="session-rank-season-read")
                self._season_starts = []
        cutoff = None
        for entry in self._season_starts:
            start = entry.get("start")
            if start is not None and start <= at_utc and (cutoff is None or start > cutoff):
                cutoff = start
        return cutoff

    def mmr(self, playlist: int) -> tuple[list, list]:
        cached = self._mmr.get(playlist)
        if cached is not None:
            return cached
        from backpost import focus
        cols = {r[1] for r in self._con.execute("PRAGMA table_info(mmr)")}
        who = (
            " AND (account_id IS NULL OR LOWER(account_id) = LOWER(?))"
            if "account_id" in cols and self._account_id
            else ""
        )
        args = (playlist, self._account_id) if who else (playlist,)
        parsed = []
        for value, entered, source, tier, division in self._con.execute(
                f"SELECT value, entered_at, source, tier, division FROM mmr WHERE playlist = ?{who} "
                "ORDER BY entered_at, id", args).fetchall():
            when = focus.stored_local(entered)
            if when is not None:
                parsed.append((when, int(value), source, tier, division))
        parsed.sort(key=lambda item: item[0])  # Stable sort preserves SQL (entered_at, id) on equal instants
        times = [item[0] for item in parsed]
        self._mmr[playlist] = (times, parsed)
        return times, parsed

    def _matches_buckets(self, playlist: int) -> tuple[tuple[list, list], ...]:
        from backpost import db, focus, matches
        if not self._matches_loaded:
            playlists = tuple(matches.MMR_PLAYLISTS)
            marks = ", ".join("?" * len(playlists))
            raw: dict[int | None, list] = {}
            lo, hi = focus._sql_window(self._window[0], self._window[1], utc=False)
            r_sql = focus._range_sql("ended_at", hi)
            r_args = (lo,) if hi is None else (lo, hi)
            # Two OR branches keep SQLite on MULTI-INDEX OR over matches_playlist_ended.
            sql = (f"SELECT playlist, ended_at, match_guid, player_id FROM matches "
                   f"WHERE playlist IN ({marks}) AND {r_sql} OR playlist IS NULL AND {r_sql}")
            for pl, ended, guid, player_id in self._con.execute(sql, (*playlists, *r_args, *r_args)).fetchall():
                if not self._same_account(player_id):
                    continue
                played = focus.stored_local(ended)
                if played is not None:
                    raw.setdefault(pl, []).append((played, db._norm_guid(guid)))
            self._matches_by_playlist = {}
            for pl, lst in raw.items():
                lst.sort(key=lambda item: item[0])
                self._matches_by_playlist[pl] = ([item[0] for item in lst], lst)
            self._matches_loaded = True
        out = []
        for key in (playlist, None):
            bucket = self._matches_by_playlist.get(key)
            if bucket is not None:
                out.append(bucket)
        return tuple(out)

    def _psynet_bucket(self, playlist: int) -> tuple[list, list[dict]]:
        """Sorted by match end time; older v6 databases without psynet_matches return empty after one warning."""
        import math
        import sqlite3
        from datetime import timedelta
        from backpost import db, focus, matches, stat_list

        if not self._psynet_loaded:
            playlists = tuple(matches.MMR_PLAYLISTS)
            marks = ", ".join("?" * len(playlists))
            raw: dict[int, list[dict]] = {}
            lo, hi = focus._sql_window(self._window[0], self._window[1], utc=True)
            r_sql = focus._range_sql("started_at", hi)
            r_args = (lo,) if hi is None else (lo, hi)
            sql = (
                "SELECT playlist, match_key, account_id, started_at, seconds, "
                "skills_valid, prev_mmr, mmr FROM psynet_matches "
                f"WHERE playlist IN ({marks}) AND {r_sql} AND no_contest = 0"
            )
            try:
                for pl, match_key, account_id, started_at, seconds, skills_valid, prev_mmr, mmr in (
                    self._con.execute(sql, (*playlists, *r_args)).fetchall()
                ):
                    if not self._same_account(account_id):
                        continue
                    started = focus.stored_local(started_at)
                    if started is None:
                        continue
                    dur = 0.0
                    if seconds is not None and not isinstance(seconds, bool):
                        try:
                            val = float(seconds)
                            if math.isfinite(val) and val > 0:
                                dur = val
                        except (TypeError, ValueError) as exc:
                            warn("app", exc, "session match history duration", once="session-psynet-seconds")
                            dur = 0.0
                    ended = started + timedelta(seconds=dur)
                    acct = str(account_id).strip().lower() or None if account_id else None
                    raw.setdefault(pl, []).append({
                        "key": db._norm_guid(match_key),
                        "account": acct,
                        "start": started,
                        "end": ended,
                        "skills_valid": skills_valid,
                        "prev_mmr": prev_mmr,
                        "mmr": mmr,
                    })
            except sqlite3.OperationalError as exc:
                if not stat_list.is_missing_table(exc):
                    raise
                warn("app", exc, "session match history read", once="session-psynet-matches-read")
            self._psynet_by_playlist = {}
            for pl, lst in raw.items():
                lst.sort(key=lambda item: item["end"])
                self._psynet_by_playlist[pl] = ([item["end"] for item in lst], lst)
            self._psynet_loaded = True
        return self._psynet_by_playlist.get(playlist, ([], []))

    def _games_buckets(self, playlist: int) -> tuple[tuple[list, list], ...]:
        from backpost import db, focus, matches
        if not self._games_loaded:
            playlists = tuple(matches.MMR_PLAYLISTS)
            marks = ", ".join("?" * len(playlists))
            raw: dict[int | None, list] = {}
            lo, hi = focus._sql_window(self._window[0], self._window[1], utc=True)
            r_sql = focus._range_sql("played_at", hi)
            r_args = (lo,) if hi is None else (lo, hi)
            sql = (f"SELECT playlist_id, played_at, match_guid, player_id FROM games "
                   f"WHERE (playlist_id IN ({marks}) OR playlist_id IS NULL) AND {r_sql}")
            for pl, played_at, guid, player_id in self._con.execute(sql, (*playlists, *r_args)).fetchall():
                if not self._same_account(player_id):
                    continue
                played = focus.try_local(played_at)
                if played is not None:
                    raw.setdefault(pl, []).append((played, db._norm_guid(guid)))
            self._games_by_playlist = {}
            for pl, lst in raw.items():
                lst.sort(key=lambda item: item[0])
                self._games_by_playlist[pl] = ([item[0] for item in lst], lst)
            self._games_loaded = True
        out = []
        for key in (playlist, None):
            bucket = self._games_by_playlist.get(key)
            if bucket is not None:
                out.append(bucket)
        return tuple(out)

    def _queues_times(self, playlist: int) -> list:
        """Queue start instants from Launch.log backups (launchlog_queues_at index), bounded by `_window`."""
        import sqlite3
        from backpost import focus, matches, stat_list
        if not self._queues_loaded:
            playlists = tuple(matches.MMR_PLAYLISTS)
            marks = ", ".join("?" * len(playlists))
            raw: dict[int, list] = {}
            lo, hi = focus._sql_window(self._window[0], self._window[1], utc=True)
            r_sql = focus._range_sql("queued_at", hi)
            r_args = (lo,) if hi is None else (lo, hi)
            sql = f"SELECT playlist, queued_at FROM launchlog_queues WHERE playlist IN ({marks}) AND {r_sql}"
            try:
                for pl, queued_at in self._con.execute(sql, (*playlists, *r_args)).fetchall():
                    when = focus.stored_local(queued_at)
                    if when is not None:
                        raw.setdefault(pl, []).append(when)
            except sqlite3.OperationalError as exc:
                if not stat_list.is_missing_table(exc):
                    raise
                warn("app", exc, "session queue history read", once="session-launchlog-queues-read")
            for lst in raw.values():
                lst.sort()
            self._queues_by_playlist = raw
            self._queues_loaded = True
        return self._queues_by_playlist.get(playlist, [])

    def has_match_between(self, playlist: int, after, before, *, run_end=None) -> bool:
        """True when a match of `playlist` (or without a playlist in matches or games) ended strictly
        between `after` and `before`. When `run_end` is given (the check after a run's end before a
        delayed rank read), a listed PsyNet match that started at or before `run_end` belongs to the
        run (for example, the player left the last match, so its listed end falls after the run's end)
        and is skipped."""
        from bisect import bisect_left, bisect_right
        if before <= after:
            return False
        for times, _ in self._matches_buckets(playlist):
            idx = bisect_right(times, after)
            if idx < len(times) and times[idx] < before:
                return True
        times, rows = self._psynet_bucket(playlist)
        lo = bisect_right(times, after)
        if run_end is None:
            if lo < len(times) and times[lo] < before:
                return True
        else:
            hi = bisect_left(times, before)
            if any(row["start"] > run_end for row in rows[lo:hi]):
                return True
        for times, _ in self._games_buckets(playlist):
            idx = bisect_right(times, after)
            if idx < len(times) and times[idx] < before:
                return True
        return False

    def has_queue_between(self, playlist: int, after, before) -> bool:
        from bisect import bisect_right
        if before <= after:
            return False
        times = self._queues_times(playlist)
        idx = bisect_right(times, after)
        return idx < len(times) and times[idx] < before

    def proved_session_before(
        self, playlist: int, start, end, after_at, until=None, *, since=None,
    ) -> int | None:
        """The kickoff MMR (psynet_matches.prev_mmr) of the run's earliest match in `playlist`,
        when skills_valid == 1, no earlier match in the run is missing from psynet_matches, and
        the run stays inside one season. Returns None whenever any guard fails."""
        from bisect import bisect_left
        from backpost import db, focus
        if since is not None and start < since:
            return None
        session_end = end + focus.RUN_END_PAD

        def _in_run(when) -> bool:
            return start <= when <= session_end and when <= after_at and (until is None or when < until)

        run_local: list[tuple] = []
        for buckets in (self._matches_buckets(playlist), self._games_buckets(playlist)):
            for times, entries in buckets:
                for idx in range(bisect_left(times, start), len(times)):
                    t, key = entries[idx]
                    if t > session_end or t > after_at or (until is not None and t >= until):
                        break
                    run_local.append((t, key))
        run_keys = {key for _, key in run_local if key}

        _, psynet_rows = self._psynet_bucket(playlist)
        run_history: list[dict] = []
        for item in psynet_rows:
            m_end = item["end"]
            if m_end > after_at or (until is not None and m_end >= until):
                break
            if _in_run(m_end) or start <= item["start"] <= end or (item["key"] and item["key"] in run_keys):
                run_history.append(item)
        if not run_history:
            return None
        if since is not None and any(item["start"] < since for item in run_history):
            return None
        if self._account_low is None:
            accounts = {item["account"] for item in run_history if item["account"]}
            if len(accounts) > 1:
                return None

        first = min(run_history, key=lambda item: (item["start"], item["end"], item["key"] or ""))
        if first["skills_valid"] != 1 or first["prev_mmr"] is None:
            return None
        prev_mmr = int(first["prev_mmr"])
        if not 0 <= prev_mmr <= db.MMR_MAX:
            return None

        # Any earlier match of the run absent from psynet_matches means `first` is not the run's opening match.
        hist_keys = {item["key"] for item in run_history if item["key"]}
        for t, key in run_local:
            if (not key or key not in hist_keys) and t < first["start"]:
                return None
        return prev_mmr


def _proved_before(con, playlist, start, *, since=None, _history: _RankHistory | None = None) -> int | None:
    """The newest snapshot at or before the run start, in the same season as the after reading.
    Only a close-fetch read within RANK_PROVED_S counts, with no intervening match (matches,
    psynet_matches or games) or Launch.log queue start of that playlist. Otherwise None."""
    from bisect import bisect_right
    from datetime import timedelta
    history = _history if _history is not None else _RankHistory(con)
    history._set_window(start - timedelta(seconds=RANK_PROVED_S), start)
    times, entries = history.mmr(playlist)
    idx = bisect_right(times, start)
    if idx == 0:
        return None
    when, value, source, *_ = entries[idx - 1]
    if since is not None and when < since:
        return None
    if source != "psynet" or start - when > timedelta(seconds=RANK_PROVED_S):
        return None
    if history.has_match_between(playlist, when, start) or history.has_queue_between(playlist, when, start):
        return None
    return value


def _session_mmr(con, start, end, until, *, _history: _RankHistory | None = None) -> list[dict]:
    """MMR per ranked playlist: `after` = the last snapshot stored during the run (or by its close fetch's rank read),
    `tier` and `division` = the rank stored with it (None when it has none); `before` = the kickoff MMR of the run's
    first PsyNet match-history entry when proved, else _proved_before, so `change` is proved; unproved: before and
    change None. No `after`: no entry."""
    from bisect import bisect_right
    from datetime import timedelta
    from backpost import focus, matches
    if start is None or end is None:
        return []
    stop = end + timedelta(seconds=RANK_AFTER_S)
    if until is not None:
        stop = min(stop, until)
    if stop < start:
        return []
    session_end = end + focus.RUN_END_PAD
    history = _history if _history is not None else _RankHistory(con)
    history._set_window(start - timedelta(seconds=RANK_PROVED_S), stop)
    out = []
    for playlist, mode in matches.MMR_PLAYLISTS.items():
        times, entries = history.mmr(playlist)
        hi = bisect_right(times, stop)
        if hi > 0 and times[hi - 1] >= start:
            after_at, after, _, tier, division = entries[hi - 1]
            cutoff = history.season_cutoff(after_at, through=stop)
            if history.has_match_between(playlist, session_end, after_at, run_end=end):
                before = None
            else:
                before = history.proved_session_before(
                    playlist, start, end, after_at, until, since=cutoff,
                )
                if before is None:
                    before = _proved_before(con, playlist, start, since=cutoff, _history=history)
            out.append({"playlist_id": playlist, "mode": mode, "before": before, "after": after,
                        "change": None if before is None else after - before, "tier": tier, "division": division})
    return out


def _rank_cards(con, rows, at, mmr, cards, *, _history: _RankHistory | None = None) -> list[dict]:
    """Rank cards: _session_mmr entries plus band (the rank of the session's own last reading: its stored tier, else the
    band of its MMR; band and its names are None while the rank of the session's account is not read, also when a
    reading that names no account gives the MMR) and wl (W/L per match of that playlist, oldest first)."""
    if not mmr:
        return []
    from backpost import matches, rank_benchmarks
    history = _history if _history is not None else _RankHistory(con)
    out = []
    for m in mmr:
        playlist = m["playlist_id"]
        rank = ((m["after"], m["tier"], m["division"])
                if rank_benchmarks.current_rank(con, playlist, player_id=history._account_id) is not None else None)
        tier_band = rank_benchmarks.band_of_tier(rank[1]) if rank is not None else None
        tier = rank[1] if tier_band is not None else None
        band = ("champion" if rank is None else
                tier_band or rank_benchmarks.default_band(playlist, rank[0], rank_benchmarks.thresholds()))
        own_name = rank_benchmarks.LABELS.get(band, band) if rank is not None else None
        out.append(dict(m, band=band if rank is not None else None, band_label=own_name,
                        tier=tier, division=rank[2] if rank is not None and tier is not None else None,
                        rank_label=rank_benchmarks.TIER_NAMES.get(tier) or own_name,
                        reference_label=rank_benchmarks.LABELS[rank_benchmarks.reference_band(band)],
                        playlist=matches.playlist_label(playlist, m["mode"]),  # "Ranked 2v2", the chip's title
                        wl=["W" if c["result"] == "Win" else "L" for c in cards if c.get("playlist_id") == playlist
                            and c["result"] in ("Win", "Loss") and c.get("counted", True) and not c.get("again")]))
    return out


def _home_stats(cards: list[dict]) -> list[dict]:
    """Home shows a percentage reference as a whole percent ('vs Champion 70%'), next to the
    whole-percent gap; the report rows and the overlay keep their 1 dp."""
    import re
    from decimal import Decimal, ROUND_HALF_UP
    out = []
    for c in cards:
        m = re.fullmatch(r"(-?\d+(?:\.\d+)?)%", str(c.get("ref") or ""))
        if m:
            c = {**c, "ref": format(Decimal(m[1]).quantize(Decimal(1), rounding=ROUND_HALF_UP), "f") + "%"}
        out.append(c)
    return out


def _live_card(reports_dir, match_guid, band=None) -> dict:
    """A live-only card's live rows and live goals (matches.live_card); judged at
    read time against the own band (`band`, benchmarks.own_reference), as Matches and Home."""
    from backpost import matches
    return matches.live_card(reports_dir, match_guid, band, judged=True)


STATS_FILL_S = 600.0  # The usual card waits this long after the run's end for its games' stat rows


def session_detail(con, session_id: int, reports_dir, cfg=None, *, rl_up=None, now=None,
                   band=None, sort=None, follow=False) -> dict:
    """One Rocket League run for the Session page: {ok, id, state, started_at, ended_at, date, duration, progress,
    matches, wins, losses, mmr, cards (oldest first; a live-only match says matches.MISSING_NOTE)}. Board: mmr[]
    rank cards (+ band, wl), band_label;
    cards[] gain playlist_id and duration_s. No session digest, proposal or other carry-over key.
    `rl_up` (a callable, True while Rocket League runs or its state is unknown): the newest session's 'playing'
    run with Rocket League closed is shown as state "closing". `strip`: the closing run's matches with the real state of
    each replay (session_strip), from the engine's status file too when the page shows the run (`follow`). `replays`:
    {read, total} by the strip's own rule, also once the close is over. `waiting`: while the run plays, how near its
    replays are to the end of the match history (replay_count.shown). `now` (aware) is the clock of usual.fill."""
    from backpost import focus, matches, replay_count, report_fmt, session_strip
    run = session_strip.run_of(con, session_id, cfg)
    if run is None:
        return {"ok": False, "error": "Session not found."}
    windows, rows, at, target = run.windows, run.rows, run.at, run.target
    sid, started_at, ended_at, state, until = run.sid, run.started_at, run.ended_at, run.state, run.until
    start, end, games, live_only, counted = run.start, run.end, run.games, run.live_only, run.counted
    abandoned = matches.abandoned_ids(con)
    wins, losses = _result_counts(run.once, counted, abandoned)
    row_of = {session_strip.norm(game["match_guid"]): game["id"] for game in run.once}
    once = {game["id"] for game in run.once}
    shown = session_strip.shown_state(run, rl_up)
    progress, strip, replays_in = session_strip.progress_of(con, run, shown, cfg, follow=follow)
    from backpost import highlights
    # Every average of the page leaves out the games out of the averages (matches.average_out: abandoned and short
    # games); a short game's card keeps its stats and its highlight, and its result counts as any other
    left_out = matches.average_out(con, abandoned)
    session_hl = highlights.session_highlights(con, games, abandoned=abandoned)
    own_ref = matches._own_refs(con)  # The own band of each playlist and account, read once for the page
    short = matches.short_ids(con)
    cards = []
    for game in games:
        when = focus.try_local(game["played_at"])
        result = matches._result(game, abandoned)
        card = {
            "game_id": game["id"], "time": timeutil.clock_text(when) if when else None, "replay": True,
            # The match's row, when that is another one: the match was read under two accounts of the owner's
            "again": None if game["id"] in once else row_of[session_strip.norm(game["match_guid"])],
            "weekday": f"{when:%a}" if when else None, "date": f"{when:%Y-%m-%d}" if when else None,
            "playlist_id": game["playlist_id"], "duration_s": game.get("duration_s"),
            "playlist": matches._playlist(game), "mode": matches.game_mode(game),
            "result": result,
            "score": report_fmt.score_text(game["own_score"], game["opp_score"]),
            "own": game["own_score"], "opp": game["opp_score"],
            "highlights": session_hl.get(game["id"]),  # The row's first highlight on the Session page
            "overtime": matches.list_overtime(game, reports_dir),  # "· OT": the stored column, else the file
            "report_url": matches._report_url(game, reports_dir)}
        if result == matches.ABANDONED:
            card["note"] = "Abandoned, not in your averages"
        elif game["id"] in short:
            card["note"] = matches.SHORT_NOTE
        cards.append((when, card))
    from backpost import app_settings, rank_benchmarks as _rb
    data_dir = getattr(cfg, "data_dir", None)
    owed_marks: dict | None = None  # The fetch_owed marks, read once for the page when a ready run's note needs them
    dl_state: str | None = None
    game_updated: bool | None = None

    unread_note_text = matches.skipped_note("parse_error")
    unread = 0
    replays = matches.LocalReplays(con, cfg)  # The replay folder listed at most once for the page
    live_ko = _rb.kickoff_ranks(con, live_only)
    for m in live_only:
        is_owed = None  # live_note asks for it of a ready run alone
        if state == "ready":
            if owed_marks is None:
                owed_marks = matches._owed_marks(con)
            is_owed = matches._fetch_owed(con, m, owed_marks)
        if is_owed:
            if dl_state is None:
                dl_state = app_settings.replay_download_state()
            if game_updated is None and dl_state == "on":
                game_updated = matches._last_fetch_game_updated(con, data_dir)
        note = matches.live_note(con, m, state, is_owed, download_state=dl_state,
                                 game_updated=game_updated, data_dir=data_dir, replays=replays)
        is_counted = m in counted
        if is_counted and note == unread_note_text:
            unread += 1
        ko = live_ko.get(_rb.kickoff_key(m["playlist_id"], m.get("player_id"), m.get("match_guid")))
        live_band = own_ref(m["playlist_id"], m["player_id"], ko["band"] if ko else None)
        cards.append((m["ended_at"], {
            "game_id": None, "match_guid": m["match_guid"], "time": timeutil.clock_text(m["ended_at"]), "replay": False,
            "note": note, "playlist_id": m["playlist_id"], "duration_s": None,
            "playlist": matches._live_playlist(m["playlist_id"], m.get("mode")), "counted": is_counted,
            "mode": matches.mode_of(m["playlist_id"], None, m.get("mode")),  # Was None
            "weekday": f"{m['ended_at']:%a}", "date": f"{m['ended_at']:%Y-%m-%d}",
            "result": "Draw" if m["won"] is None else ("Win" if m["won"] else "Loss"),
            "score": report_fmt.score_text(m["own_score"], m["opp_score"]),
            "own": m["own_score"], "opp": m["opp_score"],
            "report_url": None,
            **_live_card(reports_dir, m["match_guid"], live_band)}))
    lost = [m for m in matches.run_lost(con, started_at, ended_at)
            if focus.run_holding(windows, m["ended_at"]) is target]
    for m in lost:  # A lost match: a card with its fact line, in no W-L count and not in `matches`
        cards.append((m["ended_at"], {**matches.lost_fields(m), "counted": False, "duration_s": None}))
    cards.sort(key=lambda item: item[0].timestamp() if item[0] is not None else 0.0)
    cards = [card for _, card in cards]
    from backpost import progress as _pg, rank_benchmarks, stat_list, stat_views as _sv
    session_account = (
        _sv.session_owner_id(con, [g["id"] for g in games])
        if games
        else stat_list.account_of(m["player_id"] for m in live_only)
        or _pg.owner_id(con, player_ids=getattr(cfg, "player_ids", None))
    )
    rank_history = _RankHistory(con, account_id=session_account)
    mmr = _session_mmr(con, start, end, focus.stored_local(until), _history=rank_history)
    bands = []
    for c in cards:
        if c["replay"] and c["playlist_id"] not in bands:
            bands.append(c["playlist_id"])
    # band_label names the compared rank (resolved against the baseline file); own_label names the own rank of the
    # session's account
    own_keys = [stat_list.resolve_band(pl, key, averages=True)
                for pl in bands if (key := rank_benchmarks.own_rank_key(con, pl, session_account))]
    band_labels = list(dict.fromkeys(rank_benchmarks.band_label(key) for key in own_keys))
    own_labels = list(dict.fromkeys(
        label for pl in bands if (label := rank_benchmarks.known_own_label(con, pl, session_account))))
    return {"ok": True, "id": sid, "state": shown, "started_at": focus.shown(started_at),
            "ended_at": focus.shown(ended_at),
            "date": _session_date(start), "day": _session_day(start),
            "duration": _session_duration(games, live_only, start, end),
            "progress": progress, "strip": strip, "replays": replays_in,
            "waiting": (replay_count.shown(con, cfg, matches=len(run.once) + len(counted),
                                           now=None if now is None else now.timestamp())
                        if shown == "playing" and at == len(rows) - 1 else None),
            "matches": len(run.once) + len(counted), "wins": wins, "losses": losses, "lost": len(lost),
            "mmr": _rank_cards(con, rows, at, mmr, cards, _history=rank_history), "cards": cards,
            "band_label": " / ".join(band_labels) or None, "own_label": " / ".join(own_labels) or None,
            "history_note": _history_note(con, sid),
            "unread_note": _unread_note(unread) if state in ("ready", "error") else None,
            "missing_note": _missing_note(con, run, cards) if state == "ready" and games else None,
            # The owner's stats of the run's analysed games through the registry (stat_list.owner_summary);
            # With `fill` while stat rows may still come (_stats_card_fill)
            "stats": _session_stats(con, games, left_out, end, now),
            # The session's stats table (backpost/stat_views.py) and per-game breakdown
            "target": rank_benchmarks.target_rank_info(getattr(cfg, "target_rank", None)),
            "usual": _session_usual(con, games, left_out, end, now,
                                    counted if state in ("ready", "error") else (),
                                    band=band, sort=sort, target_rank=getattr(cfg, "target_rank", None),
                                    player_ids=getattr(cfg, "player_ids", None)),  # Replays all in
            "games": _session_games(con, games, left_out, target_rank=getattr(cfg, "target_rank", None)),
            # The Matches span (first game start to last game end, live rows included)
            "span": matches.session_span(games, live_only)}


def _session_stats(con, games, abandoned, end=None, now=None) -> dict:
    """The mean per game of every stored stat of the owner over the run's counted analysed games (`abandoned`: the
    games left out, matches.average_out). `fill`
    {n, m, filling} (_stats_card_fill) only while fewer of those games hold stat rows than can hold them; Home's Last
    session card reads the same answer."""
    from backpost import stat_list
    ids = [g["id"] for g in games if g["id"] not in abandoned]
    try:  # a failed read costs only the stats card: the rest of the Session page and Home's card load
        summary = stat_list.owner_summary(con, ids, averages=True)
        fill = _stats_card_fill(con, summary, ids, end, now)
    except Exception as exc:
        _log_exc("session stats read", exc)
        return {"error": True}  # the page shows "Stats unavailable" in place of the tiles
    if fill is not None:
        summary["fill"] = fill
    return summary


def _stats_card_fill(con, summary: dict, ids: list, end, now) -> dict | None:
    """The usual card's fill rule (_stats_fill) for the stats card: n, the games that hold an owner stat
    (owner_summary `games`), against m, the run's games that can hold stat rows (a games row with a match key, the
    rows owner_summary reads; one per match and player); None when all are in. `filling` (_filling): the run is open or ended
    under STATS_FILL_S ago, so the rows may still come (the page keeps asking)."""
    import json
    from backpost import stats_store
    # stats_store.match_key_for_game of every id, in one read
    rows = con.execute("SELECT match_guid, game_key, player_id FROM games WHERE id IN (SELECT value FROM json_each(?))",
                       (json.dumps([int(gid) for gid in ids]),)).fetchall() if ids else []
    m = len({(key, player) for guid, game_key, player in rows
             if (key := stats_store.match_key(guid) or stats_store.match_key(game_key))})
    n = int(summary.get("games") or 0)
    if n >= m:
        return None
    return {"n": n, "m": m, "filling": _filling(end, now)}


def _session_usual(con, games, abandoned, end=None, now=None, live=(), *, band=None, sort=None,
                   target_rank=None, player_ids=None) -> dict | None:
    """stat_views.session_usual over the run's counted analysed games; None (no card) when it cannot be read.
    `fill` {n, m, filling} while fewer of the card's games hold stat rows than are analysed (_stats_fill). While
    no game holds them yet and more may come, the card still shows: state "filling" (_usual_filling).
    `no_replay`: the counted live-only matches (`live`) of the card's playlist, which the card leaves out."""
    from backpost import matches, stat_views
    ids = [g["id"] for g in games if g["id"] not in abandoned]
    try:  # a failed read costs only this card
        kw = {k: v for k, v in (("band", band), ("sort", sort), ("target_rank", target_rank),
                                ("player_ids", player_ids)) if v is not None}
        usual = stat_views.session_usual(con, ids, **kw)
        if usual:
            def _annotate(block):
                block["fill"] = _stats_fill(con, block, ids, end, now)
                # the card reads the ranked playlist of its mode only (stat_views._read_games, matches.MMR_PLAYLISTS): a
                # casual or other match of the same team size is not one of its games, so it is not named here either
                block["no_replay"] = sum(1 for m in live or ()
                                         if matches.MMR_PLAYLISTS.get(m.get("playlist_id")) == block.get("mode"))
            _annotate(usual)
            for mblock in usual.get("modes") or ():
                _annotate(mblock)
            return usual
        return _usual_filling(con, ids, end, now, player_ids=player_ids)
    except Exception as exc:
        _log_exc("session usual read", exc)
        return None


def _session_games(con, games, abandoned, *, target_rank=None) -> dict | None:
    """stat_views.session_games over the run's counted analysed games; None when it cannot be read."""
    from backpost import stat_views
    ids = [g["id"] for g in games if g["id"] not in abandoned]
    try:
        kw = {"target_rank": target_rank} if target_rank is not None else {}
        return stat_views.session_games(con, ids, **kw)
    except Exception as exc:
        _log_exc("session games read", exc)
        return None


def _stat_game_counts(con, ids) -> dict:
    """{playlist name: the session's analysed games of that ranked playlist that can hold stat rows}
    (progress._stat_games, the set stat_views reads)."""
    from backpost import matches, progress, stat_views
    wanted, owner = set(ids), stat_views.session_owner_id(con, ids)
    return {name: sum(1 for g in progress._stat_games(con, pid, owner) if g["game_id"] in wanted)
            for pid, name in matches.MMR_PLAYLISTS.items()}


def _filling(end, now) -> bool:
    """The per-game stat rows may still come: the run is open or ended less than STATS_FILL_S before `now`."""
    from datetime import datetime
    clock = now or datetime.now().astimezone()
    return end is None or (clock - end).total_seconds() < STATS_FILL_S


def _stats_fill(con, usual: dict, ids: list, end, now) -> dict | None:
    """The card's games of its playlist that hold stat rows (n, usual['games']) against the session's analysed
    games of that playlist that can hold them (m, _stat_game_counts); None when all are in. `filling` (_filling): the
    page keeps asking."""
    m = _stat_game_counts(con, ids).get(usual.get("mode"), 0)
    n = int(usual.get("games") or 0)
    if n >= m:
        return None
    return {"n": n, "m": m, "filling": _filling(end, now)}


def _usual_filling(con, ids: list, end, now, *, player_ids=None) -> dict | None:
    """The usual card before any game of the session holds stat rows: state "filling", the playlist with the most
    games that can hold them, fill {n 0, m, filling true}. None (no card) when no game can hold them or no more can
    come (the run ended STATS_FILL_S ago)."""
    from backpost import stat_views
    counts = _stat_game_counts(con, ids)
    mode = max(counts, key=lambda k: counts[k]) if counts else None
    if not mode or not counts[mode] or not _filling(end, now):
        return None
    return {"ok": True, "state": "filling", "mode": mode, "n": 0, "games": 0, "won": 0, "lost": 0, "rows": [],
            "new": [], "words": stat_views.words("usual"), "fill": {"n": 0, "m": counts[mode], "filling": True},
            **stat_views.compare_row(con, mode, stat_views.session_owner_id(con, ids), player_ids=player_ids)}


def _progress_views(con, playlist: str, range_: str, band=None, target_rank=None, *, player_ids=None) -> dict:
    """The Progress page's band position (the page's playlist and range); None (no block) when it cannot be read,
    so the rest of the page loads. "Your highest" left (progress.moving's two lists took its place). `band`
    the picked rank band."""
    from backpost import stat_views
    out: dict = {}
    for name, read in (("band_position", lambda: stat_views.band_position(
            con, playlist, range_, band=band, target_rank=target_rank, player_ids=player_ids)),):
        try:
            out[name] = read()
        except Exception as exc:
            _log_exc(f"progress {name} read", exc)
            out[name] = None
    return out


def _history_gone(con, session_id) -> int:
    """How many replays of the run were older than PsyNet's 20-match history (the close fetch's meta row)."""
    from backpost import replay_fetch
    try:
        row = con.execute("SELECT value FROM meta WHERE key = ?", (replay_fetch.HISTORY_GAP_KEY.format(session_id),)
                          ).fetchone()
        return int(row[0]) if row and row[0] else 0
    except Exception as exc:
        warn("app", exc, "history gap read")
        return 0


def _history_note(con, session_id) -> str | None:
    """The run lost replays older than PsyNet's 20-match history."""
    n = _history_gone(con, session_id)
    if n <= 0:
        return None
    # The replay word ("No replay"), never the service's name
    return (f"{brand.REPLAY_NONE} for {n} {'match' if n == 1 else 'matches'}: Rocket League keeps the replays of "
            f"your last 20 matches only.")


def _unread_note(n: int) -> str | None:
    """Count of counted live-only matches whose replay could not be read."""
    if n <= 0:
        return None
    if n == 1:
        return f"{brand.REPLAY_SKIPPED} for 1 match: the replay could not be read."
    return f"{brand.REPLAY_SKIPPED} for {n} matches: the replays could not be read."


def _missing_note(con, run, cards: list[dict]) -> str | None:
    """The counted matches of a finished run that has replays but none for them; one is named by its number in the
    page's list (each counted match once, oldest first). None when the history note already counts them all."""
    from backpost import matches
    found = [(n, c["match_guid"]) for n, c in
             enumerate([c for c in cards if c.get("counted", True) and not c.get("again")], 1)
             if not c["replay"] and c["note"] == matches.MISSING_NOTE]
    guids = {guid for _, guid in found}
    if not found or _all_in_history_note(con, run, [m for m in run.counted if m["match_guid"] in guids]):
        return None
    return brand.STRIP_NONE.format(match=f"match {found[0][0]}" if len(found) == 1 else f"{len(found)} matches")


def _all_in_history_note(con, run, missing: list[dict]) -> bool:
    """True when the history note counts each match of `missing` (live-only matches of the run).
    The note stores a count and no match, and two equal counts can speak of different matches. So the matches decide:
    each one ended before the first match that the history lists in the run began, with one account across the run.
    False when the database cannot tell, because a second line hides no loss."""
    from backpost import focus
    if len(missing) > _history_gone(con, run.sid):
        return False
    lo, hi = focus._sql_window(run.start, run.end, utc=True)
    try:
        rows = con.execute("SELECT started_at, account_id FROM psynet_matches "
                           f"WHERE {focus._range_sql('started_at', hi)}", (lo,) if hi is None else (lo, hi)).fetchall()
    except Exception as exc:
        warn("app", exc, "match history read")
        return False
    listed = [(began, account) for text, account in rows
              if focus.run_holding(run.windows, began := focus.stored_local(text)) is run.target]
    accounts = {str(account).lower() for account in
                [m["player_id"] for m in run.live_only] + [g["player_id"] for g in run.games]
                + [account for _, account in listed] if account}
    newest = max(m["ended_at"] for m in missing)
    return len(accounts) <= 1 and all(began > newest for began, _ in listed)


def _with_band(con, m):
    """A live-only match with the own band reference of its playlist and account (its rank at kickoff when known,
    else benchmarks.own_reference) under "band", so Home judges its live card as Matches and Session do; None stays None."""
    if m is None:
        return None
    from backpost import benchmarks, rank_benchmarks
    try:
        ko = rank_benchmarks.kickoff_rank(con, m["playlist_id"], m.get("player_id"), m.get("match_guid"))
        band = benchmarks.own_reference(con, m["playlist_id"], band=ko["band"] if ko else None,
                                        player_id=m.get("player_id"))
    except Exception as exc:  # no thresholds or no readable table: the GC rows as stored
        warn("app", exc, "own rank band")
        band = None
    return {**m, "band": band}
