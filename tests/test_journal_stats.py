"""The journal stats. One table over all ranked playlists (2v2, 3v3, 1v1): win rate, +/- MMR per game,
MMR gained in 2v2, 3v3 and 1v1, and total MMR gain with its running game-by-game series, grouped by mood, substance
and sleep group. Complete entries only (all 3 fields); incomplete sessions stay out. Session-keyed entries apply to
their own session; legacy day entries (session_key IS NULL) apply to that day's sessions."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backpost import db, journal

OWNER = "Epic:me"
NOW = datetime(2026, 11, 27, 18, 0).astimezone()
n = 0


def _session(con, day: int, hour: int = 12, duration_h: int = 2) -> str:
    start = datetime(2026, 11, day, hour, 0, tzinfo=timezone.utc)
    end = start + timedelta(hours=duration_h)
    cur = con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
        (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")),
    )
    return journal.session_key(cur.lastrowid)


def _game(con, day: int, k: int, won: bool, *, playlist: int = 11, hour: int = 12,
          mmr: tuple | None = None) -> None:
    global n
    n += 1
    when = datetime(2026, 11, day, hour, 5, tzinfo=timezone.utc) + timedelta(minutes=10 * k)
    stamp, guid = when.strftime("%Y-%m-%d %H-%M-%S"), f"G{n:05d}"
    team_size = {10: 1, 11: 2, 13: 3}[playlist]
    db.insert_game(con, dict(path=f"{guid}.replay", player_id=OWNER, played_at=stamp, playlist_id=playlist,
                             team_size=team_size, duration_s=300.0, won=int(won), own_score=3 if won else 1,
                             opp_score=1 if won else 3, active_seconds=290.0, game_key=guid, match_guid=guid))
    if mmr:
        start = (when - timedelta(minutes=6)).isoformat(timespec="seconds")
        con.execute("INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, won, mmr, "
                    "prev_mmr, entry, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, 300, ?, ?, ?, '{}', ?, ?)",
                    (guid, guid, OWNER, playlist, start, int(won), mmr[1], mmr[0], start, start))


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db", backup_dir=tmp_path / "bk")
    names = {x["name"]: x["id"] for x in journal.names(c)}
    caffeine, weed = names["Caffeine"], names["Medication"]
    # Four sessions with complete entries across 2v2 (11), 3v3 (13), 1v1 (10)
    s1 = _session(c, 20)  # mood 5, none, 8h: 5 games (5W), all 2v2, +10 each (+50)
    s2 = _session(c, 21)  # mood 5, caffeine, 6.5h: 5 games (4W), 3x2v2 (+10,+10,-8) + 2x3v3 (+12,+12)
    s3 = _session(c, 22)  # mood 5, caffeine+weed, 8h: 5 games (3W), 3x3v3 (+10,-10,+10) + 2x1v1 (+8,-4)
    s4 = _session(c, 23)  # mood 1, none, 5.5h: 5 games (0W), all 2v2, -10 each (-50)
    s5 = _session(c, 24)  # incomplete (mood only): 3 games stay out of Journal page
    s6 = _session(c, 25)  # no entry: 2 games stay out

    for k in range(5):
        _game(c, 20, k, True, playlist=11, mmr=(1000, 1010))
    for k, (won, pid, delta) in enumerate([(True, 11, 10), (True, 11, 10), (False, 11, -8),
                                           (True, 13, 12), (True, 13, 12)]):
        _game(c, 21, k, won, playlist=pid, mmr=(1000, 1000 + delta))
    for k, (won, pid, delta) in enumerate([(True, 13, 10), (False, 13, -10), (True, 13, 10),
                                           (True, 10, 8), (False, 10, -4)]):
        _game(c, 22, k, won, playlist=pid, mmr=(1000, 1000 + delta))
    for k in range(5):
        _game(c, 23, k, False, playlist=11, mmr=(1000, 990))
    for k in range(3):
        _game(c, 24, k, True, playlist=11, mmr=(1000, 1010))
    for k in range(2):
        _game(c, 25, k, True, playlist=11, mmr=(1000, 1010))

    complete_entries = {
        s1: {"mood": 5, "substances": ["none"], "sleep": 8},
        s2: {"mood": 5, "substances": [caffeine], "sleep": 6.5},
        s3: {"mood": 5, "substances": [caffeine, weed], "sleep": 8},
        s4: {"mood": 1, "substances": ["none"], "sleep": 5.5},
    }
    for key, fields in complete_entries.items():
        for field, value in fields.items():
            journal.save(c, key, field, value)
    journal.save(c, s5, "mood", 3)  # incomplete (1 of 3): games stay out
    s_empty = _session(c, 26)
    for field, value in {"mood": 3, "substances": ["none"], "sleep": 7}.items():
        journal.save(c, s_empty, field, value)  # complete session with no games: counts nowhere
    c.commit()
    yield c
    c.close()


def add_matches_without_a_reading(con) -> None:
    """Two more complete sessions, with 7 h of sleep: 2 matches of 1v1 with no MMR reading and 4 of 3v3 with one."""
    for day in (17, 18):
        key = _session(con, day)
        _game(con, day, 0, True, playlist=10)
        for k in (3, 6):
            _game(con, day, k, True, playlist=13, mmr=(1000, 1010))
        for field, value in {"mood": 3, "substances": ["none"], "sleep": 7}.items():
            journal.save(con, key, field, value)
    con.commit()


def _rows(out, group):
    return {r["label"]: r for r in out["groups"][group]}


def test_columns_are_ranked_mmr_and_goals_saves_shots_score_are_gone(con):
    out = journal.stats(con, range_="all", now=NOW)
    assert out["columns"] == ["win", "mmr", "mmr_2v2", "mmr_3v3", "mmr_1v1", "mmr_total"]
    assert list(out["base"]["cells"].keys()) == list(journal.COLUMNS)
    for gone in ("core.goals", "core.saves", "core.shots", "core.score"):
        assert gone not in out["base"]["cells"]


def test_one_table_over_all_ranked_playlists_and_incomplete_sessions_stay_out(con):
    out = journal.stats(con, 11, "all", NOW)
    # 25 ranked games total; 20 in complete sessions (s1..s4), 5 out (3 in incomplete s5 + 2 in unrecorded s6)
    assert (out["games_in_range"], out["games"], out["games_no_entry"], out["journal_sessions"]) == (25, 20, 5, 4)
    base = out["base"]
    assert (base["label"], base["games"], base["sessions"], base["tier"]) == ("All entries", 20, 4, "full")
    assert base["cells"]["win"]["text"] == "60%"
    # 2v2: +50 (s1) + 12 (s2) - 50 (s4) = +12; 3v3: +24 (s2) + 10 (s3) = +34; 1v1: +4 (s3); total = +50
    assert base["cells"]["mmr_2v2"]["total"] == 12.0 and base["cells"]["mmr_2v2"]["text"] == "+12"
    assert base["cells"]["mmr_3v3"]["total"] == 34.0 and base["cells"]["mmr_3v3"]["text"] == "+34"
    assert base["cells"]["mmr_1v1"]["total"] == 4.0 and base["cells"]["mmr_1v1"]["text"] == "+4"
    assert base["cells"]["mmr_total"]["total"] == 50.0 and base["cells"]["mmr_total"]["text"] == "+50"
    assert base["cells"]["mmr"]["text"] == "+2.5"
    # Running MMR gain series: 20 games, ends at +50.0
    series = base["cells"]["mmr_total"]["series"]
    assert len(series) == 20 and series[:5] == [10.0, 20.0, 30.0, 40.0, 50.0] and series[-1] == 50.0
    assert all(c["colour"] is None for c in base["cells"].values()), "the average row takes no colour"


def test_mood_rows_tiers_and_colour_rules(con):
    out = journal.stats(con, range_="all", now=NOW)
    assert [r["label"] for r in out["groups"]["mood"]] == ["Very low", "Low", "OK", "Good", "Very good"]
    rows = _rows(out, "mood")
    vg = rows["Very good"]
    assert (vg["games"], vg["sessions"], vg["tier"]) == (15, 3, "full")
    assert (vg["cells"]["win"]["text"], vg["cells"]["win"]["look"], vg["cells"]["win"]["colour"]) == (
        "80%", "above", "pr")
    # Very good has 15 games with MMR: +50 + 36 + 14 = +100 total, +6.7/game
    assert vg["cells"]["mmr"]["text"] == "+6.7" and vg["cells"]["mmr"]["colour"] == "pr"
    assert vg["cells"]["mmr_total"]["text"] == "+100" and vg["cells"]["mmr_total"]["colour"] == "pr"
    assert vg["cells"]["mmr_total"]["series"][-1] == 100.0
    # 1v1 has only 2 games (< FLOOR_GAMES=5) -> "count"
    assert vg["cells"]["mmr_1v1"]["games"] == 2 and vg["cells"]["mmr_1v1"]["look"] == "count"
    # Very low: 5 games on 1 session (< FLOOR_SESSIONS=2) -> "count" tier (too few games to show)
    assert (rows["Very low"]["games"], rows["Very low"]["sessions"], rows["Very low"]["tier"]) == (5, 1, "count")
    assert all(c["look"] == "hidden" for c in rows["Very low"]["cells"].values())
    assert rows["OK"]["games"] == 0 and rows["OK"]["tier"] == "count"


def test_substance_rows_and_sleep_rows(con):
    out = journal.stats(con, range_="all", now=NOW)
    subs = out["groups"]["substances"]
    assert [(r["label"], r["games"], r["sessions"], r["tier"]) for r in subs] == [
        ("None", 10, 2, "few"), ("Caffeine", 10, 2, "few"), ("Medication", 5, 1, "count")]
    assert subs[1]["cells"]["win"]["look"] == "muted" and subs[1]["cells"]["win"]["text"] == "70%"
    sleep = out["groups"]["sleep"]
    assert [(r["label"], r["games"], r["sessions"]) for r in sleep] == [
        ("Under 6 h", 5, 1), ("6 or 6.5 h", 5, 1), ("7 or 7.5 h", 0, 0), ("8 h or more", 10, 2)]


def test_a_playlist_tells_its_matches_from_those_with_an_mmr_reading(con):
    """A true text for a playlist without a number: it has matches and no reading of them, or it has no match."""
    add_matches_without_a_reading(con)
    cells = _rows(journal.stats(con, range_="all", now=NOW), "sleep")["7 or 7.5 h"]["cells"]
    assert {col: (cells[col]["played"], cells[col]["games"], cells[col]["text"]) for _, col in journal.PLAYLIST_COLUMNS} == {
        "mmr_1v1": (2, 0, None), "mmr_2v2": (0, 0, None), "mmr_3v3": (4, 4, "+40")}


def test_two_sessions_on_the_same_day_have_separate_entries(tmp_path):
    c = db.connect(tmp_path / "backpost.db", backup_dir=tmp_path / "bk")
    try:
        morning = _session(c, 27, hour=9, duration_h=1)
        evening = _session(c, 27, hour=19, duration_h=1)
        _game(c, 27, 0, True, playlist=11, hour=9, mmr=(1000, 1010))
        _game(c, 27, 0, False, playlist=11, hour=19, mmr=(1010, 1000))
        for field, val in {"mood": 5, "substances": ["none"], "sleep": 8}.items():
            journal.save(c, morning, field, val)
        for field, val in {"mood": 2, "substances": ["none"], "sleep": 6}.items():
            journal.save(c, evening, field, val)
        c.commit()
        out = journal.stats(c, range_="all", now=NOW + timedelta(days=1))
        rows = _rows(out, "mood")
        assert out["games"] == 2 and out["journal_sessions"] == 2
        assert rows["Very good"]["games"] == 1 and rows["Low"]["games"] == 1
    finally:
        c.close()


def test_legacy_day_entries_read_as_the_entry_of_that_days_sessions(tmp_path):
    c = db.connect(tmp_path / "backpost.db", backup_dir=tmp_path / "bk")
    try:
        _session(c, 20, hour=12, duration_h=2)
        _game(c, 20, 0, True, playlist=11, hour=12, mmr=(1000, 1010))
        _game(c, 20, 1, True, playlist=13, hour=12, mmr=(1000, 1012))
        # Legacy calendar-day row (session_key IS NULL)
        for field, val in {"mood": 4, "substances": ["none"], "sleep": 7.5}.items():
            journal.save(c, "2026-11-20", field, val)
        c.commit()
        out = journal.stats(c, range_="all", now=NOW)
        assert out["games"] == 2 and _rows(out, "mood")["Good"]["games"] == 2
        assert out["base"]["cells"]["mmr_total"]["total"] == 22.0
    finally:
        c.close()


def test_a_renamed_name_keeps_its_row_and_a_removed_one_stays_under_its_last_name(con):
    weed = next(x["id"] for x in journal.names(con) if x["name"] == "Medication")
    journal.rename_name(con, weed, "Supplement")
    journal.remove_name(con, weed)
    rows = journal.stats(con, range_="all", now=NOW)["groups"]["substances"]
    assert [r["label"] for r in rows] == ["None", "Caffeine", "Supplement"] and rows[2]["games"] == 5


def test_a_name_added_again_after_its_removal_is_one_group(con):
    weed = next(x["id"] for x in journal.names(con) if x["name"] == "Medication")
    journal.remove_name(con, weed)
    assert journal.add_name(con, "medication")["id"] == weed
    rows = journal.stats(con, range_="all", now=NOW)["groups"]["substances"]
    assert [r["label"] for r in rows].count("medication") == 1 and "Medication" not in [r["label"] for r in rows]


def test_the_range_limits_the_games(con):
    out = journal.stats(con, 11, "30d", NOW + timedelta(days=25))  # 30 days back: Nov 23..25
    assert (out["games_in_range"], out["games"], out["journal_sessions"]) == (10, 5, 1)


def test_mmr_steps_take_the_nearest_counted_game_within_20_minutes():
    base = datetime(2026, 11, 20, 12, 0).astimezone()
    rows = [{"when": base}, {"when": base + timedelta(minutes=10)}, {"when": base + timedelta(hours=2)}]
    history = [{"start": base + timedelta(minutes=4), "end": base + timedelta(minutes=9),
                "mmr": 1012, "prev_mmr": 1000},
               {"start": base - timedelta(minutes=6), "end": base - timedelta(minutes=1), "mmr": 990, "prev_mmr": 1000},
               {"start": base + timedelta(hours=1), "end": base + timedelta(hours=1, minutes=5), "mmr": 5,
                "prev_mmr": 0},
               {"start": base, "end": base, "mmr": None, "prev_mmr": 1000}]
    for h in history:
        h.update(won=True, abandoned=False, no_contest=False)
    assert journal.mmr_steps(rows, history) == {1: 12.0, 0: -10.0}


@pytest.mark.parametrize("change", [{"abandoned": True}, {"no_contest": True}, {"won": None}])
def test_mmr_steps_skip_a_listed_match_that_counts_nowhere(change):
    base = datetime(2026, 11, 20, 12, 0).astimezone()
    rows = [{"when": base}]
    h = {"start": base - timedelta(minutes=5), "end": base, "mmr": 1020, "prev_mmr": 1000, "won": True,
         "abandoned": False, "no_contest": False}
    assert journal.mmr_steps(rows, [h]) == {0: 20.0}
    assert journal.mmr_steps(rows, [{**h, **change}]) == {}


def test_the_numbers_read_as_the_product_writes_them():
    assert journal._text("win", 45.5) == "46%" and journal._text("win", None) is None
    assert journal._text("mmr", -1.64) == "−1.6" and journal._text("mmr", 0.04) == "0.0"
    assert journal._text("mmr", 2.0) == "+2.0"
    assert journal._text("mmr_2v2", 12.0) == "+12" and journal._text("mmr_3v3", -8.0) == "−8"
    assert journal._text("mmr_total", 0.0) == "0"


def test_the_app_call_returns_the_stats(con, tmp_path):
    from backpost import app_engine

    class Api(app_engine.JournalApi):
        _journal_now = staticmethod(lambda: NOW)

        def _db_path(self):
            return str(tmp_path / "backpost.db")
    out = Api().journal_stats(11, "all")
    assert out["ok"] and out["games"] == 20 and out["base"]["cells"]["win"]["text"] == "60%"
    assert out["base"]["cells"]["mmr_total"]["text"] == "+50"
    assert Api().journal_stats("x")["ok"] is False


def test_the_mark_tells_of_every_game_the_table_newly_counts_and_of_nothing_else(con, tmp_path):
    """The open Journal page reads its table again when the mark moves (new games refresh it): an older replay, a
    ledger match with no replay and a match of the history alone each count, whatever the newest match is; so
    does a listed match whose stored row is corrected in place."""
    from backpost import app_engine, psynet

    class Api(app_engine.JournalApi):
        _journal_now = staticmethod(lambda: NOW)

        def _db_path(self):
            return str(tmp_path / "backpost.db")

    def listed(*, left=False, **match):
        match = {"MatchGUID": "H1", "SecondsPlayed": 300, "Playlist": 11, "WinningTeam": 0, **match, "Players": [
            {"PlayerID": "epic|me|0", "LastTeam": 0, "bAbandoned": left, "Skills": {"Mu": 45.5, "PrevMu": 45.0}}]}
        assert psynet.store_history(con, [{"guid": "H1", "match": match}], OWNER) == 1

    def read():
        con.commit()
        table = Api().journal_stats(None, "all")
        assert table["games_mark"] == Api().journal_today()["games_mark"]
        return table["games_in_range"], table["games_mark"]

    seen = [read()]
    _game(con, 20, 6, True)
    seen.append(read())
    db.insert_match(con, "L1", "2026-11-20T13:20:00+00:00", "ranked", 11, 3, 1, 1, "win", "test", OWNER)
    seen.append(read())
    began = int(datetime(2026, 11, 20, 13, 10, tzinfo=timezone.utc).timestamp())
    for row in ({"WinningTeam": None, "RecordStartTimestamp": began}, {"RecordStartTimestamp": None},
                {"RecordStartTimestamp": began, "left": True}, {"RecordStartTimestamp": began, "bNoContest": True},
                {"RecordStartTimestamp": began}):
        listed(**row)
        seen.append(read())
    assert [games for games, _ in seen] == [25, 26, 27, 27, 27, 27, 27, 28]
    assert len({mark for _, mark in seen}) == 8
    listed(RecordStartTimestamp=began)
    journal.save(con, journal.session_key(5), "sleep", 7)
    assert read() == seen[-1]


def _run_game(c, start: datetime, played: datetime, guid: str) -> str:
    played_at = played.astimezone(timezone.utc).strftime("%Y-%m-%d %H-%M-%S")  # a stored played_at is UTC
    cur = c.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                    (start.isoformat(timespec="seconds"), (start + timedelta(hours=3)).isoformat(timespec="seconds")))
    db.insert_game(c, dict(path=f"{guid}.replay", player_id=OWNER, played_at=played_at, playlist_id=11, team_size=2,
                           duration_s=300.0, won=1, own_score=3, opp_score=1, active_seconds=290.0, game_key=guid,
                           match_guid=guid))
    c.execute("INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at) "
              "VALUES ('2026-11-20', 4, 15, 0, '2026-11-20T18:00:00+00:00')")
    return journal.session_key(cur.lastrowid)


def test_a_session_after_midnight_reads_the_old_day_entry_of_its_start_day(tmp_path):
    """Old calendar-day rows still count in Journal stats (for the session's start day), while entry(skey)
    for a session starts blank and no longer inherits old day rows."""
    c = db.connect(tmp_path / "backpost.db", backup_dir=tmp_path / "bk")
    try:
        skey = _run_game(c, datetime(2026, 11, 20, 23, 0).astimezone(),
                         datetime(2026, 11, 21, 0, 30).astimezone(), "late")
        c.commit()
        games, _ = journal._games_and_days(c, "all", NOW)
        assert [g["session_key"] for g in games] == [skey] and games[0]["day"] == "2026-11-21"
        assert journal.entry(c, skey)["recorded"] == 0
        out = journal.stats(c, range_="all", now=NOW)
        assert out["games"] == 1 and _rows(out, "mood")["Good"]["games"] == 1
    finally:
        c.close()


def test_a_session_own_partial_or_cleared_entry_shadows_the_old_day_entry_in_the_stats(tmp_path):
    """A session with its own incomplete row keeps its games out of the stats, though its day has an old complete
    entry; cleared to nothing it keeps an empty row, so the old entry does not come back; the old row stays."""
    c = db.connect(tmp_path / "backpost.db", backup_dir=tmp_path / "bk")
    try:
        skey = _run_game(c, datetime(2026, 11, 20, 12, 0).astimezone(),
                         datetime(2026, 11, 20, 12, 30).astimezone(), "g")
        assert journal.stats(c, range_="all", now=NOW)["games"] == 1
        journal.save(c, skey, "mood", 3)
        c.commit()
        assert journal.entry(c, skey)["recorded"] == 1
        assert journal.stats(c, range_="all", now=NOW)["games"] == 0
        journal.save(c, skey, "mood", None)
        c.commit()
        assert journal.entry(c, skey)["recorded"] == 0
        assert journal.stats(c, range_="all", now=NOW)["games"] == 0
        assert c.execute("SELECT mood, sleep_half, substances FROM journal_days WHERE day = '2026-11-20'").fetchone() \
            == (4, 15, 0)
    finally:
        c.close()
