"""Tests for backpost.season_reset (calendar, causal counter falls, MMR shift fallback, veto)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
import time

from backpost import db, season_reset

ACCT = "Epic:me"
ALT = "Epic:alt"


def _utc(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _add_mmr(
    con: sqlite3.Connection,
    playlist: int,
    value: int,
    when: datetime,
    *,
    account_id: str | None = ACCT,
    source: str = "psynet",
) -> None:
    con.execute(
        "INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (?, ?, ?, ?, ?)",
        (playlist, value, _iso(when), source, account_id),
    )
    con.commit()


def _add_fall(
    con: sqlite3.Connection,
    account_id: str,
    playlist: int,
    before_ts: datetime,
    fall_ts: datetime,
    before: int = 40,
    after: int = 2,
) -> None:
    db.record_games_counter(con, account_id, playlist, before, _iso(before_ts))
    fell = db.record_games_counter(con, account_id, playlist, after, _iso(fall_ts))
    assert fell is True
    con.commit()


def test_calendar_exact_rows_and_now_bounds(tmp_path):
    expected = (
        (20, _utc(2025, 9, 17, 16, 0)),
        (21, _utc(2025, 12, 10, 17, 0)),
        (22, _utc(2026, 3, 11, 16, 0)),
        (23, _utc(2026, 6, 10, 16, 0)),
        (24, _utc(2026, 9, 23, 16, 0)),
        (25, _utc(2026, 12, 14, 17, 0)),
    )
    assert season_reset.SEASON_CALENDAR == expected
    assert season_reset.COUNTER_VETO_ENABLED is True

    con = db.connect(tmp_path / "cal.db")
    try:
        before = _utc(2025, 9, 17, 15, 59)
        assert season_reset.season_starts(con, now=before) == []
        assert season_reset.current_season(con, now=before) is None

        mid = _utc(2026, 4, 1, 0, 0)
        mid_starts = season_reset.season_starts(con, now=mid)
        assert [s["season"] for s in mid_starts] == [20, 21, 22]
        assert all(s["source"] == "calendar" for s in mid_starts)
        assert season_reset.current_season(con, now=mid) == {
            "season": 22,
            "start": _utc(2026, 3, 11, 16, 0),
            "source": "calendar",
        }

        cur = season_reset.current_season(con, now=_utc(2026, 12, 15, 12, 0))
        assert cur == {"season": 25, "start": _utc(2026, 12, 14, 17, 0), "source": "calendar"}
    finally:
        con.close()


def test_counter_fall_after_calendar_creates_season_26(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "fall.db")
    try:
        before_ts = _utc(2027, 3, 1, 18, 0)
        fall_ts = _utc(2027, 3, 10, 18, 0)
        _add_fall(con, ACCT, 11, before_ts, fall_ts)

        starts = season_reset.season_starts(con, ACCT, now=_utc(2027, 3, 15, 0, 0))
        assert len(starts) == 7
        assert starts[-1] == {"season": 26, "start": fall_ts, "source": "counter"}
        assert season_reset.current_season(con, ACCT, now=_utc(2027, 3, 15, 0, 0)) == starts[-1]
        # Before fall_ts, season 26 is not yet active
        assert season_reset.current_season(con, ACCT, now=_utc(2027, 3, 10, 17, 59))["season"] == 25
        # Disabling the counter veto does not affect rule 2 counter-fall detection
        monkeypatch.setattr(season_reset, "COUNTER_VETO_ENABLED", False)
        assert season_reset.current_season(con, ACCT, now=_utc(2027, 3, 15, 0, 0)) == starts[-1]
    finally:
        con.close()


def test_three_playlists_falling_in_one_read_produce_one_start(tmp_path):
    con = db.connect(tmp_path / "three.db")
    try:
        before_ts = _utc(2027, 3, 9, 20, 0)
        fall_ts = _utc(2027, 3, 10, 20, 0)
        for pl in (10, 11, 13):
            _add_fall(con, ACCT, pl, before_ts, fall_ts, before=25, after=0)

        starts = season_reset.season_starts(con, ACCT, now=_utc(2027, 3, 20, 0, 0))
        detected = [s for s in starts if s["source"] != "calendar"]
        assert detected == [{"season": 26, "start": fall_ts, "source": "counter"}]
    finally:
        con.close()


def test_late_fall_with_earlier_before_fall_ts_produces_one_start(tmp_path):
    con = db.connect(tmp_path / "late.db")
    try:
        day0 = _utc(2027, 3, 9, 12, 0)
        day1 = _utc(2027, 3, 10, 18, 0)
        day21 = day1 + timedelta(days=20)
        _add_fall(con, ACCT, 11, day0, day1, before=50, after=1)
        _add_fall(con, ACCT, 13, day0 - timedelta(days=5), day21, before=30, after=0)

        starts = season_reset.season_starts(con, ACCT, now=day21 + timedelta(days=5))
        detected = [s for s in starts if s["source"] != "calendar"]
        assert detected == [{"season": 26, "start": day1, "source": "counter"}]
    finally:
        con.close()


def test_second_causal_fall_produces_season_27(tmp_path):
    con = db.connect(tmp_path / "second.db")
    try:
        fall1 = _utc(2027, 3, 10, 18, 0)
        fall2 = _utc(2027, 6, 10, 18, 0)
        _add_fall(con, ACCT, 11, _utc(2027, 3, 1, 18, 0), fall1, before=40, after=1)
        _add_fall(con, ACCT, 11, _utc(2027, 5, 20, 18, 0), fall2, before=35, after=0)

        starts = season_reset.season_starts(con, ACCT, now=_utc(2027, 7, 1, 0, 0))
        detected = [s for s in starts if s["source"] != "calendar"]
        assert detected == [
            {"season": 26, "start": fall1, "source": "counter"},
            {"season": 27, "start": fall2, "source": "counter"},
        ]
    finally:
        con.close()


def test_fall_at_or_before_last_calendar_date_ignored(tmp_path):
    con = db.connect(tmp_path / "pre_cal.db")
    try:
        last_cal = season_reset.SEASON_CALENDAR[-1][1]
        _add_fall(con, ACCT, 11, _utc(2026, 9, 25, 12, 0), _utc(2026, 12, 10, 12, 0))
        _add_fall(con, ACCT, 13, _utc(2026, 12, 1, 12, 0), last_cal)

        starts = season_reset.season_starts(con, ACCT, now=_utc(2027, 1, 15, 0, 0))
        assert [s["season"] for s in starts] == [20, 21, 22, 23, 24, 25]
        assert all(s["source"] == "calendar" for s in starts)
    finally:
        con.close()


def test_counter_veto_blocks_shift_when_enabled_and_allows_when_disabled(tmp_path, monkeypatch):
    con = db.connect(tmp_path / "veto.db")
    try:
        t1 = _utc(2027, 2, 15, 12, 0)
        t2 = _utc(2027, 2, 20, 12, 0)  # > 60 days after 2026-12-14
        _add_mmr(con, 11, 1200, t1)
        _add_mmr(con, 11, 1240, t2)
        # Counter covers [t1 - 2d, t2 + 1d] (9 -> 10 before t1, still 10 after t2) and did not fall
        db.record_games_counter(con, ACCT, 11, 9, _iso(t1 - timedelta(days=2)))
        db.record_games_counter(con, ACCT, 11, 10, _iso(t1 - timedelta(days=1)))
        db.record_games_counter(con, ACCT, 11, 10, _iso(t2 + timedelta(days=1)))
        con.commit()

        now = _utc(2027, 3, 1, 0, 0)
        assert season_reset.current_season(con, ACCT, now=now)["season"] == 25

        monkeypatch.setattr(season_reset, "COUNTER_VETO_ENABLED", False)
        cur = season_reset.current_season(con, ACCT, now=now)
        assert cur == {"season": 26, "start": t2, "source": "shift"}
    finally:
        con.close()


def test_shift_inside_60_days_is_no_start(tmp_path):
    con = db.connect(tmp_path / "early_shift.db")
    try:
        last_cal = season_reset.SEASON_CALENDAR[-1][1]
        t1 = last_cal + timedelta(days=10)
        t2 = last_cal + timedelta(days=20)
        _add_mmr(con, 11, 1200, t1)
        _add_mmr(con, 11, 1260, t2)
        _add_mmr(con, 13, 1100, t1)
        _add_mmr(con, 13, 1050, t2)

        assert season_reset.current_season(con, ACCT, now=t2 + timedelta(days=1))["season"] == 25
    finally:
        con.close()


def test_shift_60_days_in_single_playlist_up_and_down_25_mmr(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    t1 = last_cal + timedelta(days=55)
    t2 = last_cal + timedelta(days=60)

    for delta in (25, -25):
        con = db.connect(tmp_path / f"shift_{delta}.db")
        try:
            _add_mmr(con, 11, 1200, t1)
            _add_mmr(con, 11, 1200 + delta, t2)
            cur = season_reset.current_season(con, ACCT, now=t2 + timedelta(days=1))
            assert cur == {"season": 26, "start": t2, "source": "shift"}
        finally:
            con.close()


def test_shift_60_days_in_two_playlists_up_and_down(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    t1 = last_cal + timedelta(days=58)
    t2 = last_cal + timedelta(days=60)

    for d1, d2 in ((10, 8), (-12, -5)):
        con = db.connect(tmp_path / f"two_{d1}.db")
        try:
            _add_mmr(con, 11, 1200, t1)
            _add_mmr(con, 11, 1200 + d1, t2)
            _add_mmr(con, 13, 1100, t1)
            _add_mmr(con, 13, 1100 + d2, t2)
            cur = season_reset.current_season(con, ACCT, now=t2 + timedelta(days=1))
            assert cur == {"season": 26, "start": t2, "source": "shift"}
        finally:
            con.close()


def test_shift_single_playlist_by_24_mmr_is_no_start(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    t1 = last_cal + timedelta(days=55)
    t2 = last_cal + timedelta(days=65)

    for delta in (24, -24):
        con = db.connect(tmp_path / f"small_{delta}.db")
        try:
            _add_mmr(con, 11, 1200, t1)
            _add_mmr(con, 11, 1200 + delta, t2)
            assert season_reset.current_season(con, ACCT, now=t2 + timedelta(days=1))["season"] == 25
        finally:
            con.close()


def test_shift_blocked_by_match_in_matches_or_psynet_matches(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    t1 = last_cal + timedelta(days=55)
    t_mid = last_cal + timedelta(days=60)
    t2 = last_cal + timedelta(days=65)

    # Blocked by live `matches` table (different playlist of same account still blocks)
    con1 = db.connect(tmp_path / "match_live.db")
    try:
        _add_mmr(con1, 11, 1200, t1)
        _add_mmr(con1, 11, 1240, t2)
        db.insert_match(
            con1, "GUIDLIVE1", _iso(t_mid), "3v3", 13, 3, 2, 1, "win", "v1", player_id=ACCT,
        )
        con1.commit()
        assert season_reset.current_season(con1, ACCT, now=t2 + timedelta(days=1))["season"] == 25
    finally:
        con1.close()

    # Blocked by `psynet_matches` table
    con2 = db.connect(tmp_path / "match_psynet.db")
    try:
        _add_mmr(con2, 11, 1200, t1)
        _add_mmr(con2, 11, 1240, t2)
        con2.execute(
            "INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, entry, "
            "first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("GUIDPSY1", "GUIDPSY1", ACCT, 13, _iso(t_mid), "{}", _iso(t_mid), _iso(t_mid)),
        )
        con2.commit()
        assert season_reset.current_season(con2, ACCT, now=t2 + timedelta(days=1))["season"] == 25
    finally:
        con2.close()


def test_rule_2_and_rule_3_merge_no_duplicate_inside_60_days(tmp_path):
    con = db.connect(tmp_path / "merge.db")
    try:
        last_cal = season_reset.SEASON_CALENDAR[-1][1]
        fall_ts = last_cal + timedelta(days=62)
        _add_fall(con, ACCT, 11, last_cal + timedelta(days=50), fall_ts)
        # A shift on playlist 13 (no counter) 5 days after the counter start: no second start
        _add_mmr(con, 13, 1100, last_cal + timedelta(days=50))
        _add_mmr(con, 13, 1150, fall_ts + timedelta(days=5))
        # A later shift 65 days after the counter start: makes season 27
        shift2 = fall_ts + timedelta(days=65)
        _add_mmr(con, 13, 1150, fall_ts + timedelta(days=60))
        _add_mmr(con, 13, 1110, shift2)

        starts = season_reset.season_starts(con, ACCT, now=shift2 + timedelta(days=1))
        detected = [s for s in starts if s["source"] != "calendar"]
        assert detected == [
            {"season": 26, "start": fall_ts, "source": "counter"},
            {"season": 27, "start": shift2, "source": "shift"},
        ]
    finally:
        con.close()


def test_readonly_connection_empty_db_and_missing_tables(tmp_path):
    path = tmp_path / "ro.db"
    con = db.connect(path)
    fall_ts = _utc(2027, 3, 10, 18, 0)
    try:
        _add_fall(con, ACCT, 11, _utc(2027, 3, 1, 18, 0), fall_ts)
        rw_starts = season_reset.season_starts(con, ACCT, now=_utc(2027, 3, 20, 0, 0))
    finally:
        con.close()

    ro = db.connect_readonly(path)
    try:
        ro_starts = season_reset.season_starts(ro, ACCT, now=_utc(2027, 3, 20, 0, 0))
        assert ro_starts == rw_starts
    finally:
        ro.close()

    # Completely empty SQLite database with no tables at all
    bare = sqlite3.connect(":memory:")
    try:
        starts = season_reset.season_starts(bare, now=_utc(2027, 3, 20, 0, 0))
        assert [s["season"] for s in starts] == [20, 21, 22, 23, 24, 25]
        assert all(s["source"] == "calendar" for s in starts)
    finally:
        bare.close()


def test_malformed_rows_and_two_accounts_do_not_break_or_cross_contaminate(tmp_path):
    con = db.connect(tmp_path / "edge.db")
    try:
        last_cal = season_reset.SEASON_CALENDAR[-1][1]
        t1 = last_cal + timedelta(days=61)
        t2 = last_cal + timedelta(days=62)
        # Malformed entered_at and malformed counter JSON are skipped without raising
        con.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (11, 1200, 'not-a-date', "
            "'psynet', ?)",
            (ACCT,),
        )
        con.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (db.COUNTER_FALLS_KEY, json.dumps([{"account_id": ACCT, "playlist": 11, "before_fall_ts": "bad",
                                                "fall_ts": "bad", "before": 10, "after": 1}])),
        )
        # Two different accounts with different MMR in same playlist must not create a false shift
        _add_mmr(con, 11, 1400, t1, account_id=ACCT)
        _add_mmr(con, 11, 900, t2, account_id=ALT)

        starts = season_reset.season_starts(con, account_id=None, now=t2 + timedelta(days=1))
        assert [s["season"] for s in starts] == [20, 21, 22, 23, 24, 25]
    finally:
        con.close()


def test_now_naive_other_zone_and_exactly_at_a_start():
    start = season_reset.SEASON_CALENDAR[-1][1]
    eastern = timezone(timedelta(hours=-5))
    for now in (start, start.astimezone(eastern), start.astimezone().replace(tzinfo=None)):
        assert season_reset.current_season(None, now=now)["season"] == 25
    assert season_reset.current_season(None, now=start - timedelta(seconds=1))["season"] == 24


def test_fall_at_the_latest_start_is_new_and_falls_read_in_time_order(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    fall1 = last_cal + timedelta(days=80)
    fall2 = fall1 + timedelta(days=90)
    falls = [  # Stored newest first: the order of the list never decides
        {"account_id": ACCT, "playlist": 11, "before_fall_ts": _iso(fall2 + timedelta(days=5)),
         "fall_ts": _iso(fall2 + timedelta(days=9)), "before": 30, "after": 1},
        {"account_id": ACCT, "playlist": 13, "before_fall_ts": _iso(fall1), "fall_ts": _iso(fall2),
         "before": 30, "after": 1},
        {"account_id": ACCT, "playlist": 11, "before_fall_ts": _iso(last_cal + timedelta(days=70)),
         "fall_ts": _iso(fall1), "before": 30, "after": 1},
    ]
    con = db.connect(tmp_path / "equal.db")
    try:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (db.COUNTER_FALLS_KEY, json.dumps(falls)))
        con.commit()
        starts = season_reset.season_starts(con, ACCT, now=fall2 + timedelta(days=1))
        assert [(s["season"], s["start"]) for s in starts if s["source"] == "counter"] == [(26, fall1), (27, fall2)]
    finally:
        con.close()


def test_only_psynet_readings_make_a_shift(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    t1 = last_cal + timedelta(days=55)
    t2 = last_cal + timedelta(days=60)
    now = t2 + timedelta(days=1)
    for source, expected in (("manual", 25), ("psynet-history", 25), ("psynet", 26)):
        con = db.connect(tmp_path / f"src_{source}.db")
        try:
            _add_mmr(con, 11, 1200, t1, source=source)
            _add_mmr(con, 11, 1230, t2, source=source)
            assert season_reset.current_season(con, ACCT, now=now)["season"] == expected, source
        finally:
            con.close()


def test_hand_typed_reading_between_psynet_readings_is_not_one_of_the_pair(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    t1 = last_cal + timedelta(days=50)
    t_hand = last_cal + timedelta(days=62)
    t2 = last_cal + timedelta(days=64)
    con = db.connect(tmp_path / "hand_between.db")
    try:
        _add_mmr(con, 11, 1200, t1)
        _add_mmr(con, 11, 1300, t_hand, source="manual")
        _add_mmr(con, 11, 1230, t2)
        cur = season_reset.current_season(con, ACCT, now=t2 + timedelta(days=1))
        assert cur == {"season": 26, "start": t2, "source": "shift"}
    finally:
        con.close()


def test_mmr_table_without_source_column_reads_every_row():
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    t1 = last_cal + timedelta(days=55)
    t2 = last_cal + timedelta(days=60)
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE mmr (id INTEGER PRIMARY KEY, playlist INTEGER, value INTEGER, entered_at TEXT)")
        con.execute("INSERT INTO mmr (playlist, value, entered_at) VALUES (11, 1200, ?)", (_iso(t1),))
        con.execute("INSERT INTO mmr (playlist, value, entered_at) VALUES (11, 1230, ?)", (_iso(t2),))
        cur = season_reset.current_season(con, ACCT, now=t2 + timedelta(days=1))
        assert cur == {"season": 26, "start": t2, "source": "shift"}
    finally:
        con.close()


def test_account_forms_meet_in_any_letter_case(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    stored, asked = "Epic:AbC123", "epic:abc123"

    con = db.connect(tmp_path / "case_fall.db")
    try:
        fall_ts = last_cal + timedelta(days=80)
        _add_fall(con, stored, 11, last_cal + timedelta(days=70), fall_ts)
        assert season_reset.current_season(con, asked, now=fall_ts + timedelta(days=1)) == {
            "season": 26, "start": fall_ts, "source": "counter"}
        assert season_reset.current_season(con, ALT, now=fall_ts + timedelta(days=1))["season"] == 25
    finally:
        con.close()

    con = db.connect(tmp_path / "case_reading.db")
    try:
        t1, t2 = last_cal + timedelta(days=55), last_cal + timedelta(days=60)
        _add_mmr(con, 11, 1200, t1, account_id=stored)
        _add_mmr(con, 11, 1240, t2, account_id=stored)
        assert season_reset.current_season(con, asked, now=t2 + timedelta(days=1)) == {
            "season": 26, "start": t2, "source": "shift"}
        assert season_reset.current_season(con, ALT, now=t2 + timedelta(days=1))["season"] == 25

        # A counter stored in a third letter case covers both readings and did not fall: the veto holds
        db.record_games_counter(con, "EPIC:ABC123", 11, 9, _iso(t1 - timedelta(days=2)))
        db.record_games_counter(con, "EPIC:ABC123", 11, 10, _iso(t1 - timedelta(days=1)))
        db.record_games_counter(con, "EPIC:ABC123", 11, 10, _iso(t2 + timedelta(days=1)))
        con.commit()
        now = t2 + timedelta(days=2)
        assert season_reset.current_season(con, asked, now=now)["season"] == 25
        assert season_reset.current_season(con, None, now=now)["season"] == 25
    finally:
        con.close()


def test_each_stored_letter_case_of_a_counter_keeps_its_own_span(tmp_path):
    """Reported fault: two forms stored before the readers met them. The older row's unchanged span covers both rank
    readings and still vetoes the shift; the newer row alone does not cover them. A later read of the same count under
    the older form keeps that span."""
    t1 = season_reset.SEASON_CALENDAR[-1][1] + timedelta(days=65)
    t2 = t1 + timedelta(days=5)
    con = db.connect(tmp_path / "two_forms.db")
    try:
        _add_mmr(con, 11, 1200, t1, account_id="Epic:abc123")
        _add_mmr(con, 11, 1240, t2, account_id="Epic:abc123")
        for form, first, last in (("Epic:ABC123", t1 - timedelta(days=1), t2 + timedelta(days=1)),
                                  ("Epic:abc123", t2 + timedelta(days=2), t2 + timedelta(days=3))):
            con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (db.GAMES_COUNTER_KEY.format(form, 11),
                        json.dumps({"value": 10, "ts": _iso(last), "first_ts": _iso(first)})))
        con.commit()
        assert season_reset.current_season(con, "Epic:abc123", now=t2 + timedelta(days=4))["season"] == 25
        db.record_games_counter(con, "Epic:ABC123", 11, 10, _iso(t2 + timedelta(days=4)))
        con.commit()
        assert season_reset.current_season(con, "Epic:abc123", now=t2 + timedelta(days=5))["season"] == 25
    finally:
        con.close()


def test_two_playlists_count_only_when_their_gaps_overlap(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    a1, a2 = last_cal + timedelta(days=70), last_cal + timedelta(days=75)

    con = db.connect(tmp_path / "gap_seconds.db")
    try:
        _add_mmr(con, 11, 1200, a1)
        _add_mmr(con, 11, 1210, a2)
        _add_mmr(con, 13, 1100, a1 + timedelta(seconds=30))
        _add_mmr(con, 13, 1092, a2 + timedelta(seconds=30))
        cur = season_reset.current_season(con, ACCT, now=a2 + timedelta(days=1))
        assert cur == {"season": 26, "start": a2, "source": "shift"}
    finally:
        con.close()

    con = db.connect(tmp_path / "gap_apart.db")
    try:
        _add_mmr(con, 11, 1200, a1)
        _add_mmr(con, 11, 1210, a2)
        # Playlist 13 changed in a gap that ends before playlist 11's gap begins, and does not change across it
        _add_mmr(con, 13, 1100, a1 - timedelta(days=4))
        _add_mmr(con, 13, 1092, a1 - timedelta(days=1))
        _add_mmr(con, 13, 1092, a2 + timedelta(days=1))
        assert season_reset.current_season(con, ACCT, now=a2 + timedelta(days=2))["season"] == 25
    finally:
        con.close()


def test_many_readings_stay_fast(tmp_path):
    last_cal = season_reset.SEASON_CALENDAR[-1][1]
    con = db.connect(tmp_path / "many.db")
    try:
        rows = [(10 + i % 3, 1000 + (i * 7) % 20, _iso(last_cal + timedelta(minutes=20 * i)), "psynet", ACCT)
                for i in range(20000)]
        con.executemany("INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (?, ?, ?, ?, ?)",
                        rows)
        con.commit()
        now = last_cal + timedelta(days=300)
        began = time.perf_counter()
        starts = season_reset.season_starts(con, ACCT, now=now)
        took = time.perf_counter() - began
        detected = [s for s in starts if s["source"] != "calendar"]
        assert [s["season"] for s in detected] == [26, 27, 28, 29]
        assert took < 3.0
    finally:
        con.close()


def test_unchanged_counter_span_vetoes_shift_and_bounds_hold(tmp_path, monkeypatch):
    """Owner ruling: repeated unchanged counter readings span [first_ts, ts] so season_reset vetoes a shift
    inside that span without needing a prior value change, and stops vetoing when the span does not cover t1."""
    t1 = _utc(2027, 2, 15, 12, 0)
    t2 = _utc(2027, 2, 20, 12, 0)
    now = _utc(2027, 3, 1, 0, 0)

    con = db.connect(tmp_path / "unchanged_veto.db")
    try:
        _add_mmr(con, 11, 1200, t1)
        _add_mmr(con, 11, 1240, t2)
        db.record_games_counter(con, ACCT, 11, 10, _iso(t1 - timedelta(days=2)))
        db.record_games_counter(con, ACCT, 11, 10, _iso(t1 + timedelta(days=1)))
        db.record_games_counter(con, ACCT, 11, 10, _iso(t2 + timedelta(days=1)))
        con.commit()

        assert season_reset.current_season(con, ACCT, now=now)["season"] == 25

        with monkeypatch.context() as mp:
            mp.setattr(season_reset, "COUNTER_VETO_ENABLED", False)
            assert season_reset.current_season(con, ACCT, now=now) == {
                "season": 26, "start": t2, "source": "shift",
            }
    finally:
        con.close()

    # Span starts after t1: does not cover [t1, t2], so the shift is not vetoed.
    con2 = db.connect(tmp_path / "unchanged_late.db")
    try:
        _add_mmr(con2, 11, 1200, t1)
        _add_mmr(con2, 11, 1240, t2)
        db.record_games_counter(con2, ACCT, 11, 10, _iso(t1 + timedelta(days=1)))
        db.record_games_counter(con2, ACCT, 11, 10, _iso(t2 + timedelta(days=1)))
        con2.commit()
        assert season_reset.current_season(con2, ACCT, now=now) == {
            "season": 26, "start": t2, "source": "shift",
        }
    finally:
        con2.close()

    # Clock stepped back between equal readings: span still covers [min, max].
    con3 = db.connect(tmp_path / "unchanged_clock_back.db")
    try:
        _add_mmr(con3, 11, 1200, t1)
        _add_mmr(con3, 11, 1240, t2)
        db.record_games_counter(con3, ACCT, 11, 10, _iso(t2 + timedelta(days=1)))
        db.record_games_counter(con3, ACCT, 11, 10, _iso(t1 - timedelta(days=1)))
        con3.commit()
        assert season_reset.current_season(con3, ACCT, now=now)["season"] == 25
    finally:
        con3.close()


def test_counter_fall_then_repeated_readings_creates_start_and_vetoes_later_shift(tmp_path):
    """Repeated readings before and after a counter fall record one counter start at fall_ts and veto a later
    non-fall MMR shift inside the post-fall span."""
    con = db.connect(tmp_path / "fall_repeat.db")
    try:
        d0 = _utc(2027, 2, 1, 12, 0)
        d1 = _utc(2027, 3, 1, 12, 0)
        d2 = _utc(2027, 3, 10, 18, 0)
        db.record_games_counter(con, ACCT, 11, 40, _iso(d0))
        db.record_games_counter(con, ACCT, 11, 40, _iso(d1))
        assert db.record_games_counter(con, ACCT, 11, 0, _iso(d2)) is True
        db.record_games_counter(con, ACCT, 11, 0, _iso(d2 + timedelta(days=10)))
        db.record_games_counter(con, ACCT, 11, 0, _iso(d2 + timedelta(days=80)))

        # MMR shift 65 days after the fall, covered by the unchanged counter span [d2, d2 + 80d]
        _add_mmr(con, 11, 1200, d2 + timedelta(days=5))
        _add_mmr(con, 11, 1245, d2 + timedelta(days=70))
        con.commit()

        row = db.games_counter(con, ACCT, 11)
        assert row["first_ts"] == _iso(d2) and row["ts"] == _iso(d2 + timedelta(days=80))
        starts = season_reset.season_starts(con, ACCT, now=d2 + timedelta(days=85))
        detected = [s for s in starts if s["source"] != "calendar"]
        assert detected == [{"season": 26, "start": d2, "source": "counter"}]
    finally:
        con.close()


def test_unchanged_counter_span_is_isolated_by_account(tmp_path):
    """Another account's unchanged counter span on the same playlist never vetoes the target account's shift."""
    con = db.connect(tmp_path / "acct_iso.db")
    try:
        t1 = _utc(2027, 2, 15, 12, 0)
        t2 = _utc(2027, 2, 20, 12, 0)
        now = _utc(2027, 3, 1, 0, 0)

        _add_mmr(con, 11, 1200, t1, account_id=ACCT)
        _add_mmr(con, 11, 1240, t2, account_id=ACCT)
        _add_mmr(con, 11, 1200, t1, account_id=ALT)
        _add_mmr(con, 11, 1240, t2, account_id=ALT)
        db.record_games_counter(con, ALT, 11, 10, _iso(t1 - timedelta(days=1)))
        db.record_games_counter(con, ALT, 11, 10, _iso(t2 + timedelta(days=1)))
        con.commit()

        assert season_reset.current_season(con, ALT, now=now)["season"] == 25
        assert season_reset.current_season(con, ACCT, now=now) == {
            "season": 26, "start": t2, "source": "shift",
        }
        assert season_reset.current_season(con, None, now=now) == {
            "season": 26, "start": t2, "source": "shift",
        }
    finally:
        con.close()


def test_legacy_counter_row_without_first_ts_reads_as_before_and_upgrades_on_repeat(tmp_path):
    """Legacy counter rows without first_ts behave as before in season_reset, and gain the span on the next
    unchanged reading."""
    t1 = _utc(2027, 2, 15, 12, 0)
    t2 = _utc(2027, 2, 20, 12, 0)
    now = _utc(2027, 3, 1, 0, 0)

    # Legacy row without first_ts and without prev_ts: single-point span does not cover t1.
    con = db.connect(tmp_path / "legacy_single.db")
    try:
        _add_mmr(con, 11, 1200, t1)
        _add_mmr(con, 11, 1240, t2)
        con.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (db.GAMES_COUNTER_KEY.format(ACCT, 11),
             json.dumps({"value": 10, "ts": _iso(t2 + timedelta(days=1)), "prev_value": None, "prev_ts": None})),
        )
        con.commit()
        assert season_reset.current_season(con, ACCT, now=now) == {
            "season": 26, "start": t2, "source": "shift",
        }
    finally:
        con.close()

    # Legacy row without first_ts but with prev_ts covering t1 still vetoes as before.
    con2 = db.connect(tmp_path / "legacy_prev.db")
    try:
        _add_mmr(con2, 11, 1200, t1)
        _add_mmr(con2, 11, 1240, t2)
        con2.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (db.GAMES_COUNTER_KEY.format(ACCT, 11),
             json.dumps({"value": 10, "ts": _iso(t2 + timedelta(days=1)),
                         "prev_value": 9, "prev_ts": _iso(t1 - timedelta(days=1))})),
        )
        con2.commit()
        assert season_reset.current_season(con2, ACCT, now=now)["season"] == 25
    finally:
        con2.close()

    # Legacy row at t1 - 1d upgraded by one unchanged reading at t2 + 1d now covers [t1, t2] and vetoes.
    con3 = db.connect(tmp_path / "legacy_upgrade.db")
    try:
        _add_mmr(con3, 11, 1200, t1)
        _add_mmr(con3, 11, 1240, t2)
        con3.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (db.GAMES_COUNTER_KEY.format(ACCT, 11),
             json.dumps({"value": 10, "ts": _iso(t1 - timedelta(days=1)), "prev_value": None, "prev_ts": None})),
        )
        db.record_games_counter(con3, ACCT, 11, 10, _iso(t2 + timedelta(days=1)))
        con3.commit()
        assert season_reset.current_season(con3, ACCT, now=now)["season"] == 25
    finally:
        con3.close()


def test_season_calendar_module_matches_season_reset_and_checks_boundaries():
    """Shared stdlib-only season_calendar provides SEASON_CALENDAR and boundary lookups."""
    from backpost import season_calendar

    assert season_reset.SEASON_CALENDAR is season_calendar.SEASON_CALENDAR
    s25 = dict(season_calendar.SEASON_CALENDAR)[25]
    s20 = dict(season_calendar.SEASON_CALENDAR)[20]
    assert season_calendar.season_for_time(s20 - timedelta(seconds=1)) is None
    assert season_calendar.season_start_for_time(s20 - timedelta(seconds=1)) is None
    assert season_calendar.season_for_time(s25 - timedelta(seconds=1)) == 24
    assert season_calendar.season_for_time(s25) == 25
    assert season_calendar.season_start_for_time(s25 + timedelta(days=2)) == s25
    assert season_calendar.same_calendar_season(s25 - timedelta(seconds=1), s25) is False
    assert season_calendar.same_calendar_season(s25, s25 + timedelta(days=10)) is True
    assert season_calendar.same_calendar_season(s20 - timedelta(days=1), s20 - timedelta(days=2)) is False


def test_season_starts_skips_db_scans_within_shift_min_days_of_calendar(tmp_path):
    """Within SHIFT_MIN_DAYS of the last calendar season start, season_starts skips database scans."""
    con = db.connect(tmp_path / "skip.db")
    try:
        last_cal_start = season_reset.SEASON_CALENDAR[-1][1]
        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        inside = season_reset.season_starts(con, ACCT, now=last_cal_start + timedelta(days=season_reset.SHIFT_MIN_DAYS - 1))
        con.set_trace_callback(None)
        assert [s["season"] for s in inside] == [n for n, _ in season_reset.SEASON_CALENDAR]
        assert sqls == [], sqls
    finally:
        con.close()
