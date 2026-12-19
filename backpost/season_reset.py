"""Ranked season starts and current season lookup (read-only).

Sources in order of trust:
1. SEASON_CALENDAR: fixed UTC start instants for known seasons (wins at or before its last date).
2. Stored games-counter falls after the last calendar date (causal rule: before_fall_ts >= latest known start).
3. Fallback MMR shift across consecutive PsyNet readings (mmr.source 'psynet') of a playlist after the last
   calendar date, when no covering
   counter vetoes it, at least 60 days after the latest known start, with no match between the two readings,
   and either two or more playlists shifted across that same gap or one playlist shifted by 25 MMR or more.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta, timezone
import sqlite3

from backpost import db, timeutil
from backpost.logutil import warn

SEASON_CALENDAR: tuple[tuple[int, datetime], ...] = (
    (20, datetime(2025, 9, 17, 16, 0, 0, tzinfo=timezone.utc)),
    (21, datetime(2025, 12, 10, 17, 0, 0, tzinfo=timezone.utc)),
    (22, datetime(2026, 3, 11, 16, 0, 0, tzinfo=timezone.utc)),
    (23, datetime(2026, 6, 10, 16, 0, 0, tzinfo=timezone.utc)),
    (24, datetime(2026, 9, 23, 16, 0, 0, tzinfo=timezone.utc)),
    (25, datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc)),
)

COUNTER_VETO_ENABLED = True
SHIFT_MIN_DAYS = 60
SHIFT_MIN_DELTA = 25
SHIFT_SOURCE = "psynet"  # Rule 3 reads only rank readings a PsyNet rank read wrote
_COUNTER_PREFIX = db.GAMES_COUNTER_KEY.split("{}", 1)[0]


def _to_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    if dt.tzinfo is None:
        return dt.astimezone().astimezone(timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_utc(raw) -> datetime | None:
    when = timeutil.parse_stored(raw)
    return when.astimezone(timezone.utc) if when is not None else None


def _norm_account(account_id: str | None) -> str | None:
    """The account in one letter case: the stored forms ('Epic:<hex>') differ in case between tables."""
    if account_id is None:
        return None
    text = str(account_id).strip().lower()
    return text or None


def _safe_int(val) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        warn("season_reset", exc, f"non-integer value {val!r}", once="season-reset-int")
        return None


def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error as exc:
        warn("season_reset", exc, f"{table} table info", once=f"season-reset-info-{table}")
        return set()


def _read_falls(con: sqlite3.Connection, account_id: str | None) -> list[dict]:
    try:
        raw_falls = db.counter_falls(con)
    except sqlite3.Error as exc:
        warn("season_reset", exc, "counter falls read", once="season-reset-falls-read")
        return []
    out: list[dict] = []
    for entry in raw_falls:
        fall_acct = _norm_account(entry["account_id"])
        if account_id is not None and fall_acct != account_id:
            continue
        before_dt = _parse_utc(entry.get("before_fall_ts"))
        fall_dt = _parse_utc(entry.get("fall_ts"))
        if before_dt is None or fall_dt is None or before_dt > fall_dt:
            continue
        out.append({
            "account_id": fall_acct,
            "playlist": entry["playlist"],
            "before_fall_ts": before_dt,
            "fall_ts": fall_dt,
        })
    out.sort(key=lambda item: (item["fall_ts"], item["before_fall_ts"]))
    return out


def _counter_forms(con: sqlite3.Connection) -> dict[str, set[str]]:
    """Each stored counter account form by its one-case account (the counter key holds the account as written)."""
    try:
        rows = con.execute("SELECT key FROM meta WHERE key LIKE ? ESCAPE '\\'",
                           (_COUNTER_PREFIX.replace("_", "\\_") + "%",)).fetchall()
    except sqlite3.Error as exc:
        warn("season_reset", exc, "games counter keys read", once="season-reset-counter-keys")
        return {}
    forms: dict[str, set[str]] = {}
    for (key,) in rows:
        acct, _sep, _pl = str(key)[len(_COUNTER_PREFIX):].rpartition(":")
        norm = _norm_account(acct)
        if norm:
            forms.setdefault(norm, set()).add(acct)
    return forms


def _counter_window(
    con: sqlite3.Connection,
    account_id: str,
    stored_form: str,
    playlist: int,
    all_falls: list[dict],
) -> tuple[datetime, datetime, list[datetime]] | None:
    try:
        counter = db.games_counter(con, stored_form, playlist)
    except sqlite3.Error as exc:
        warn("season_reset", exc, "games counter read", once="season-reset-counter-read")
        return None
    if counter is None:
        return None
    end_ts = _parse_utc(counter.get("ts"))
    if end_ts is None:
        return None
    earliest = end_ts
    first_ts = _parse_utc(counter.get("first_ts"))
    if first_ts is not None:
        if first_ts < earliest:
            earliest = first_ts
        if first_ts > end_ts:
            end_ts = first_ts
    prev_ts = _parse_utc(counter.get("prev_ts"))
    if prev_ts is not None and prev_ts < earliest:
        earliest = prev_ts
    fall_times: list[datetime] = []
    for fall in all_falls:
        if fall["account_id"] == account_id and fall["playlist"] == playlist:
            if fall["before_fall_ts"] < earliest:
                earliest = fall["before_fall_ts"]
            fall_times.append(fall["fall_ts"])
    return earliest, end_ts, fall_times


def _counter_vetoes(
    con: sqlite3.Connection,
    acct: str | None,
    playlist: int,
    t1: datetime,
    t2: datetime,
    all_falls: list[dict],
    forms: dict[str, set[str]],
    cache: dict[tuple[str, int], list[tuple[datetime, datetime, list[datetime]]]],
) -> bool:
    if not COUNTER_VETO_ENABLED or not acct:
        return False
    key = (acct, playlist)
    if key not in cache:
        windows = (_counter_window(con, acct, form, playlist, all_falls) for form in sorted(forms.get(acct, ())))
        cache[key] = [window for window in windows if window is not None]
    for earliest, end_ts, fall_times in cache[key]:
        if (earliest <= t1 <= end_ts and earliest <= t2 <= end_ts
                and not any(t1 <= fall_ts <= t2 for fall_ts in fall_times)):
            return True
    return False


def _read_mmr(
    con: sqlite3.Connection,
    acct: str | None,
    now_utc: datetime,
) -> dict[str | None, dict[int, list[tuple[datetime, int]]]]:
    cols = _table_columns(con, "mmr")
    if not {"playlist", "value", "entered_at"} <= cols:
        return {}
    has_acct = "account_id" in cols
    has_id = "id" in cols
    acct_col = "account_id" if has_acct else "NULL"
    id_col = "id" if has_id else "rowid"
    clauses: list[str] = []
    args: list[str] = []
    if has_acct and acct:
        clauses.append("(account_id IS NULL OR lower(account_id) = ?)")
        args.append(acct)
    if "source" in cols:
        clauses.append("source = ?")
        args.append(SHIFT_SOURCE)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    try:
        rows = con.execute(
            f"SELECT playlist, value, entered_at, {acct_col}, {id_col} FROM mmr{where}",
            args,
        ).fetchall()
    except sqlite3.Error as exc:
        warn("season_reset", exc, "mmr read", once="season-reset-mmr-read")
        return {}
    grouped: dict[str | None, dict[int, list[tuple[datetime, int, int]]]] = {}
    for pl_raw, val_raw, entered_raw, row_acct, row_id in rows:
        playlist = _safe_int(pl_raw)
        value = _safe_int(val_raw)
        when = _parse_utc(entered_raw)
        if playlist is None or value is None or when is None or when > now_utc:
            continue
        group_acct = acct if acct is not None else _norm_account(row_acct)
        grouped.setdefault(group_acct, {}).setdefault(playlist, []).append((when, int(row_id or 0), value))
    out: dict[str | None, dict[int, list[tuple[datetime, int]]]] = {}
    for group_acct, playlists in grouped.items():
        out[group_acct] = {}
        for playlist, items in playlists.items():
            items.sort(key=lambda item: (item[0], item[1]))
            out[group_acct][playlist] = [(when, val) for when, _rid, val in items]
    return out


def _read_match_times(
    con: sqlite3.Connection,
    acct: str | None,
) -> tuple[list[datetime], list[datetime]]:
    live_ended: list[datetime] = []
    match_cols = _table_columns(con, "matches")
    if "ended_at" in match_cols:
        where = " WHERE player_id IS NULL OR lower(player_id) = ?" if "player_id" in match_cols and acct else ""
        args = (acct,) if where else ()
        try:
            rows = con.execute(f"SELECT ended_at FROM matches{where}", args).fetchall()
        except sqlite3.Error as exc:
            warn("season_reset", exc, "matches read", once="season-reset-matches-read")
            rows = []
        for (ended_raw,) in rows:
            when = _parse_utc(ended_raw)
            if when is not None:
                live_ended.append(when)
        live_ended.sort()

    psynet_started: list[datetime] = []
    psynet_cols = _table_columns(con, "psynet_matches")
    if "started_at" in psynet_cols:
        where = (" WHERE account_id IS NULL OR lower(account_id) = ?"
                 if "account_id" in psynet_cols and acct else "")
        args = (acct,) if where else ()
        try:
            rows = con.execute(f"SELECT started_at FROM psynet_matches{where}", args).fetchall()
        except sqlite3.Error as exc:
            warn("season_reset", exc, "psynet_matches read", once="season-reset-psynet-matches-read")
            rows = []
        for (started_raw,) in rows:
            when = _parse_utc(started_raw)
            if when is not None:
                psynet_started.append(when)
        psynet_started.sort()

    return live_ended, psynet_started


def _has_match_between(
    t1: datetime,
    t2: datetime,
    live_ended: list[datetime],
    psynet_started: list[datetime],
) -> bool:
    idx = bisect_right(live_ended, t1)
    if idx < len(live_ended) and live_ended[idx] <= t2:
        return True
    idx = bisect_left(psynet_started, t1)
    if idx < len(psynet_started) and psynet_started[idx] < t2:
        return True
    return False


def _shift_candidates(
    con: sqlite3.Connection,
    acct: str | None,
    now_utc: datetime,
    last_cal_start: datetime,
    all_falls: list[dict],
) -> list[datetime]:
    groups = _read_mmr(con, acct, now_utc)
    if not groups:
        return []
    forms = _counter_forms(con) if COUNTER_VETO_ENABLED else {}
    counter_cache: dict[tuple[str, int], list[tuple[datetime, datetime, list[datetime]]]] = {}
    qualifying: list[datetime] = []
    for group_acct, playlists in groups.items():
        live_ended, psynet_started = _read_match_times(con, group_acct)
        raw_shifts: list[tuple[int, datetime, datetime, int]] = []
        for playlist, readings in playlists.items():
            for (t1, v1), (t2, v2) in zip(readings, readings[1:]):
                if t2 <= last_cal_start or t2 > now_utc or t2 <= t1:
                    continue
                delta = abs(v2 - v1)
                if delta == 0:
                    continue
                if _counter_vetoes(con, group_acct, playlist, t1, t2, all_falls, forms, counter_cache):
                    continue
                if _has_match_between(t1, t2, live_ended, psynet_started):
                    continue
                raw_shifts.append((playlist, t1, t2, delta))
        qualifying.extend(_qualifying_shifts(raw_shifts))
    qualifying.sort()
    return qualifying


def _qualifying_shifts(raw_shifts: list[tuple[int, datetime, datetime, int]]) -> list[datetime]:
    """The later reading time of each shift of 25 MMR or more, or of a smaller one whose gap overlaps a shift of
    another playlist. The gaps of one playlist follow each other without overlap, so one bisect per playlist finds
    the only gap of that playlist that can overlap."""
    by_playlist: dict[int, tuple[list[datetime], list[datetime]]] = {}
    for playlist, t1, t2, _delta in sorted(raw_shifts, key=lambda item: (item[0], item[2])):
        starts, ends = by_playlist.setdefault(playlist, ([], []))
        starts.append(t1)
        ends.append(t2)
    out: list[datetime] = []
    for pl_a, t1_a, t2_a, delta_a in raw_shifts:
        if delta_a >= SHIFT_MIN_DELTA:
            out.append(t2_a)
            continue
        for pl_b, (starts, ends) in by_playlist.items():
            if pl_b == pl_a:
                continue
            idx = bisect_right(ends, t1_a)
            if idx < len(ends) and starts[idx] < t2_a:
                out.append(t2_a)
                break
    return out


def season_starts(
    con: sqlite3.Connection | None,
    account_id: str | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Every ranked season start at or before `now` (default: current UTC time), oldest first.
    Each entry is {"season": int, "start": aware UTC datetime, "source": "calendar" | "counter" | "shift"}."""
    now_utc = _to_utc(now)
    starts = [
        {"season": season, "start": start, "source": "calendar"}
        for season, start in SEASON_CALENDAR
        if start <= now_utc
    ]
    last_cal_start = SEASON_CALENDAR[-1][1]
    if now_utc <= last_cal_start or con is None:
        return starts

    acct = _norm_account(account_id)
    all_falls = _read_falls(con, acct)
    post_falls = [f for f in all_falls if last_cal_start < f["fall_ts"] <= now_utc]

    counter_starts: list[datetime] = []
    latest_counter = last_cal_start
    for fall in post_falls:
        if fall["before_fall_ts"] >= latest_counter:
            latest_counter = fall["fall_ts"]
            counter_starts.append(latest_counter)

    min_gap = timedelta(days=SHIFT_MIN_DAYS)
    shift_times = [
        t2
        for t2 in _shift_candidates(con, acct, now_utc, last_cal_start, all_falls)
        if all(abs(t2 - c_ts) >= min_gap for c_ts in counter_starts)
    ]

    events: list[tuple[datetime, int, str, dict | None]] = (
        [(fall["fall_ts"], 0, "counter", fall) for fall in post_falls]
        + [(t2, 1, "shift", None) for t2 in shift_times]
    )
    events.sort(key=lambda item: (item[0], item[1]))

    latest_start = starts[-1]["start"]
    latest_season = starts[-1]["season"]
    for when, _prio, kind, fall in events:
        if kind == "counter":
            if fall is not None and fall["before_fall_ts"] >= latest_start:
                latest_season += 1
                latest_start = when
                starts.append({"season": latest_season, "start": when, "source": "counter"})
        elif when - latest_start >= min_gap:
            latest_season += 1
            latest_start = when
            starts.append({"season": latest_season, "start": when, "source": "shift"})
    return starts


def current_season(
    con: sqlite3.Connection | None,
    account_id: str | None = None,
    now: datetime | None = None,
) -> dict | None:
    """The latest ranked season start at or before `now`, or None before season 20."""
    starts = season_starts(con, account_id=account_id, now=now)
    return starts[-1] if starts else None
