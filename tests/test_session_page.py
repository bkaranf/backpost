"""Tests of the Session page and the Matches list."""
import json
from pathlib import Path
from types import SimpleNamespace
import re
import pytest
from rulings import CHEVRON_CHARS, judgement_words_in


REPO = Path(__file__).resolve().parents[1]


def texts(states):
    """Every expected text of the states, their steps and their `min` blocks."""
    out = []

    def take(block):
        out.extend(v for v in (block.get("expect") or {}).values() if v)
        if block.get("min"):
            take(block["min"])

    for st in states.values():
        take(st)
        for step in st.get("steps") or []:
            take(step.get("then") or {})
    return out


def test_session_and_match_words_respect_the_page_rules():
    for page in ("session", "matches"):
        spec = json.loads((REPO / "ui" / "smoke" / f"{page}.fixtures.json").read_text(encoding="utf-8"))
        words = " ".join(texts(spec["states"])).replace("<b>x</b>", "")
        assert not re.search(rf"[>{CHEVRON_CHARS}]\s|\d\.\d+%|\bundefined\b|\bNaN\b", words), page
        if page == "session":
            assert not re.search(r"Tonight|to go|Most often above|Goals against", words)
        else:
            assert not re.search(r"\bpts\b|Goals against|Your points|fit the search|\bclips?\b|on video", words)


def test_session_duration_switches_to_hours_at_sixty_minutes():
    from datetime import datetime, timedelta
    from backpost import app

    start = datetime(2026, 11, 12, 19, 30)
    assert app._duration(start, start + timedelta(minutes=59)) == "59 min"
    assert app._duration(start, start + timedelta(minutes=60)) == "1 h 00 min"


def test_the_session_list_and_the_session_page_give_one_duration_when_a_live_only_game_opens_it(tmp_path):
    """A session whose first game has no replay but a stored start: the Sessions list and the Session page both
    measure from that start, so they show the same duration."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db
    con = db.connect(tmp_path / "backpost.db")
    base = datetime(2026, 11, 20, 20, 15, tzinfo=timezone.utc)
    run = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                      ((base - timedelta(minutes=12)).isoformat(), (base + timedelta(minutes=12)).isoformat())
                      ).lastrowid
    db.insert_match(con, "LIVE1", (base - timedelta(minutes=4)).isoformat(), "3v3", 13, 3, 1, 1, "win", "rules",
                    started_at=(base - timedelta(minutes=9)).isoformat())
    db.insert_game(con, dict(path="g0.replay", player_id="Epic:me",
                             played_at=(base + timedelta(minutes=10)).strftime("%Y-%m-%d %H-%M-%S"), playlist_id=13,
                             team_size=3, duration_s=300.0, won=1, own_score=3, opp_score=1, active_seconds=290.0,
                             game_key="G0", match_guid="g0"))
    con.commit()
    try:
        listed = next(s for s in app.session_list(con)["sessions"] if s["id"] == run)
        detail = app.session_detail(con, run, tmp_path / "reports")
        assert listed["duration"] == detail["duration"] == "19 min", (listed["duration"], detail["duration"])
    finally:
        con.close()


def test_session_detail_unread_note_counts_failed_replays(tmp_path):
    """Session detail reports how many counted live-only matches have unreadable replays, only in ready/error."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db
    con = db.connect(tmp_path / "backpost.db")
    base = datetime(2026, 11, 20, 20, 15, tzinfo=timezone.utc)
    run = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                      ((base - timedelta(minutes=12)).isoformat(), (base + timedelta(minutes=12)).isoformat())
                      ).lastrowid
    reports = tmp_path / "reports"
    try:
        # 0 unreadable matches -> None
        assert app.session_detail(con, run, reports)["unread_note"] is None

        # Three live-only ranked matches: parse_error, metrics failed, too short; plus a non-ranked parse_error
        db.insert_match(con, "LIVE_PARSE", (base - timedelta(minutes=6)).isoformat(), "3v3", 13, 3, 1, 1, "win",
                        "rules")
        db.insert_match(con, "LIVE_METRICS", (base - timedelta(minutes=4)).isoformat(), "3v3", 13, 1, 3, 0, "loss",
                        "rules")
        db.insert_match(con, "LIVE_SHORT", (base - timedelta(minutes=2)).isoformat(), "3v3", 13, 2, 0, 1, "win",
                        "rules")
        db.insert_match(con, "LIVE_CASUAL", (base - timedelta(minutes=1)).isoformat(), "3v3", 3, 4, 2, 1, "win",
                        "rules")
        db.mark_replay(con, tmp_path / "LIVE_PARSE.replay", "skipped", "parse_error: x", None)
        db.mark_replay(con, tmp_path / "LIVE_METRICS.replay", "skipped", "metrics failed: y", None)
        db.mark_replay(con, tmp_path / "LIVE_SHORT.replay", "skipped", "too short: 90s", None)
        db.mark_replay(con, tmp_path / "LIVE_CASUAL.replay", "skipped", "parse_error: z", None)
        con.commit()

        plural = "Skipped for 2 matches: the replays could not be read."
        singular = "Skipped for 1 match: the replay could not be read."
        detail = app.session_detail(con, run, reports)
        assert detail["unread_note"] == plural, detail["unread_note"]
        # A ranked playlist left out of the analysed playlists is not counted, so its failed reads are not either
        untracked = app.session_detail(con, run, reports, SimpleNamespace(playlists=[11]))
        assert untracked["unread_note"] is None, untracked["unread_note"]

        # State gating: analysing and playing -> None; error -> sentence
        for state, expected in (("analysing", None), ("playing", None), ("error", plural)):
            con.execute("UPDATE rl_sessions SET state = ? WHERE id = ?", (state, run))
            con.commit()
            assert app.session_detail(con, run, reports)["unread_note"] == expected, state

        # One failed read -> singular sentence
        con.execute("UPDATE rl_sessions SET state = 'ready' WHERE id = ?", (run,))
        con.execute("DELETE FROM replays WHERE file_name = ?", ("LIVE_METRICS.replay",))
        con.commit()
        one = app.session_detail(con, run, reports)["unread_note"]
        assert one == singular, one

        # A past session is a done run: a newer run playing leaves its line as it is
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                    ((base + timedelta(minutes=40)).isoformat(),))
        con.commit()
        past = app.session_detail(con, run, reports, rl_up=lambda: False)
        assert past["unread_note"] == singular, past["unread_note"]

        # Both forms have no judgement words and no chevron characters
        for sentence in (singular, plural):
            assert not judgement_words_in(sentence), sentence
            assert not re.search(rf"[>{CHEVRON_CHARS}]", sentence), sentence

        # Only not-counted match with parse_error left -> None
        con.execute("DELETE FROM replays WHERE file_name = ?", ("LIVE_PARSE.replay",))
        con.commit()
        assert app.session_detail(con, run, reports)["unread_note"] is None
    finally:
        con.close()


def _seed_rank_run(con, start, end, readings):
    """Insert one ready session and its (playlist, value, entered_at) psynet MMR readings."""
    sid = con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
        (start.isoformat(), end.isoformat()),
    ).lastrowid
    for playlist, value, entered_at in readings:
        con.execute(
            "INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
            "VALUES (?, ?, ?, 'psynet', 'Epic:me', 17, 2)",
            (playlist, value, entered_at.isoformat()),
        )
    return sid


@pytest.mark.parametrize("start,end,duel_before,duel_after,team_after", [
    pytest.param(-30, 30, -90, -10, 0, id="session-crosses-start"),
    pytest.param(30, 90, 0, 64, 92, id="prior-reading-before-start"),
    pytest.param(-60, -5, -90, -10, 7, id="close-fetch-crosses-counter-fall"),
])
def test_session_rank_chip_compares_only_same_season_readings(tmp_path, start, end, duel_before, duel_after, team_after):
    """Session rule: show only the after value across a season start, even for a late close read.
    All offsets are minutes from the start. A reading exactly at the start belongs to the new season."""
    from datetime import timedelta
    from backpost import app, db, season_reset

    con = db.connect(tmp_path / "backpost.db")
    reset = dict(season_reset.SEASON_CALENDAR)[25]
    try:
        if end < 0:
            reset += timedelta(days=10)
            db.record_games_counter(con, "Epic:me", 13, 40, (reset - timedelta(days=1)).isoformat())
            db.record_games_counter(con, "Epic:me", 13, 2, reset.isoformat())

        def at(minutes):
            return reset + timedelta(minutes=minutes)

        sid = _seed_rank_run(con, at(start), at(end), [
            (10, 1210, at(duel_before)), (10, 1230, at(duel_after)),
            (13, 1510, at(-90)), (13, 1441, at(team_after)),
        ])
        con.commit()
        ranks = app.session_detail(con, sid, tmp_path / "reports")["mmr"]
        assert {r["playlist_id"]: (r["before"], r["after"], r["change"]) for r in ranks} == {
            10: (1210, 1230, 20), 13: (None, 1441, None),
        }
    finally:
        con.close()


def test_session_rank_card_sparkline_resets_at_season_start(tmp_path):
    """Across season 25 start (2026-12-14T17:00:00Z): a post-start session keeps only post-start
    points in its sparkline, while a pre-start session stays untouched."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    s25 = datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc)
    try:
        # Two sessions before season 25 start (both inside season 24): 1490, then 1510
        _seed_rank_run(
            con, s25 - timedelta(days=2, hours=1), s25 - timedelta(days=2),
            [(11, 1490, s25 - timedelta(days=2) + timedelta(minutes=2))],
        )
        sid_before = _seed_rank_run(
            con, s25 - timedelta(hours=3), s25 - timedelta(hours=2),
            [(11, 1510, s25 - timedelta(hours=2) + timedelta(minutes=2))],
        )
        # Two sessions after season 25 start: 1441, then 1534
        sid_one_after = _seed_rank_run(
            con, s25 + timedelta(hours=1), s25 + timedelta(hours=2),
            [(11, 1441, s25 + timedelta(hours=2) + timedelta(minutes=2))],
        )
        sid_two_after = _seed_rank_run(
            con, s25 + timedelta(hours=4), s25 + timedelta(hours=5),
            [(11, 1534, s25 + timedelta(hours=5) + timedelta(minutes=2))],
        )
        con.commit()

        # Session after season 25 start with 1510 before and 1441, 1534 after -> only [1441, 1534]
        after_two = {r["playlist_id"]: r for r in app.session_detail(con, sid_two_after, reports)["mmr"]}[11]
        assert after_two["sparkline"] == [1441, 1534], after_two
        assert after_two["after"] == 1534 and after_two["before"] == 1441 and after_two["change"] == 93

        # Session after season 25 start with only one reading after -> headline kept, sparkline empty
        after_one = {r["playlist_id"]: r for r in app.session_detail(con, sid_one_after, reports)["mmr"]}[11]
        assert after_one["sparkline"] == [], after_one
        assert after_one["after"] == 1441 and after_one["rank_label"] == "Champion II"

        # Session that ended before season 25 start -> untouched, 1510 stays in the sparkline
        before = {r["playlist_id"]: r for r in app.session_detail(con, sid_before, reports)["mmr"]}[11]
        assert before["sparkline"] == [1490, 1510], before
        assert before["after"] == 1510 and before["before"] == 1490 and before["change"] == 20
    finally:
        con.close()


def test_session_rank_card_sparkline_empty_when_no_reading_after_season_start(tmp_path):
    """A session that ends after the season start with only pre-start readings keeps its headline
    and draws an empty sparkline."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    s25 = datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc)
    try:
        _seed_rank_run(
            con, s25 - timedelta(hours=3), s25 - timedelta(hours=2),
            [(11, 1490, s25 - timedelta(hours=2) + timedelta(minutes=2))],
        )
        sid_straddle = _seed_rank_run(
            con, s25 - timedelta(minutes=30), s25 + timedelta(minutes=30),
            [(11, 1510, s25 - timedelta(minutes=15))],
        )
        con.commit()

        card = {r["playlist_id"]: r for r in app.session_detail(con, sid_straddle, reports)["mmr"]}[11]
        assert card["sparkline"] == [], card
        assert card["after"] == 1510 and card["rank_label"] == "Champion II"
    finally:
        con.close()


def test_session_rank_card_reads_season_starts_once_for_two_playlists(tmp_path, monkeypatch):
    """A Session page with two playlists calls season_reset.season_starts once."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db, season_reset

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    s25 = datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc)
    try:
        _seed_rank_run(
            con, s25 - timedelta(hours=3), s25 - timedelta(hours=2),
            [(11, 1510, s25 - timedelta(hours=2) + timedelta(minutes=2)),
             (13, 1310, s25 - timedelta(hours=2) + timedelta(minutes=2))],
        )
        _seed_rank_run(
            con, s25 + timedelta(hours=1), s25 + timedelta(hours=2),
            [(11, 1441, s25 + timedelta(hours=2) + timedelta(minutes=2)),
             (13, 1240, s25 + timedelta(hours=2) + timedelta(minutes=2))],
        )
        sid_last = _seed_rank_run(
            con, s25 + timedelta(hours=4), s25 + timedelta(hours=5),
            [(11, 1534, s25 + timedelta(hours=5) + timedelta(minutes=2)),
             (13, 1280, s25 + timedelta(hours=5) + timedelta(minutes=2))],
        )
        con.commit()

        calls = []
        orig = season_reset.season_starts

        def spy(*args, **kwargs):
            calls.append((args, kwargs))
            return orig(*args, **kwargs)

        monkeypatch.setattr(season_reset, "season_starts", spy)
        detail = app.session_detail(con, sid_last, reports)
        by_pl = {r["playlist_id"]: r for r in detail["mmr"]}
        assert len(calls) == 1, calls
        assert by_pl[11]["sparkline"] == [1441, 1534]
        assert by_pl[13]["sparkline"] == [1240, 1280]
    finally:
        con.close()


def test_session_rank_card_falls_back_with_one_warning_when_season_read_raises(tmp_path, monkeypatch):
    """A raising season_starts falls back to pre-reset sparkline behaviour and logs one warning."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db, season_reset

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    s25 = datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc)
    try:
        _seed_rank_run(
            con, s25 - timedelta(hours=3), s25 - timedelta(hours=2),
            [(11, 1510, s25 - timedelta(hours=2) + timedelta(minutes=2))],
        )
        _seed_rank_run(
            con, s25 + timedelta(hours=1), s25 + timedelta(hours=2),
            [(11, 1441, s25 + timedelta(hours=2) + timedelta(minutes=2))],
        )
        sid_last = _seed_rank_run(
            con, s25 + timedelta(hours=4), s25 + timedelta(hours=5),
            [(11, 1534, s25 + timedelta(hours=5) + timedelta(minutes=2))],
        )
        con.commit()

        def boom(*_args, **_kwargs):
            raise RuntimeError("season read broken")

        warnings = []
        monkeypatch.setattr(season_reset, "season_starts", boom)
        monkeypatch.setattr(app, "warn", lambda *args, **kwargs: warnings.append((args, kwargs)))

        card = {r["playlist_id"]: r for r in app.session_detail(con, sid_last, reports)["mmr"]}[11]
        assert card["sparkline"] == [1510, 1441, 1534], card
        assert len(warnings) == 1, warnings
        assert warnings[0][0][0] == "app" and isinstance(warnings[0][0][1], RuntimeError)
    finally:
        con.close()


def test_session_rank_card_season_read_fault_logs_once_across_page_reads(tmp_path, monkeypatch, capsys):
    """The Session page is read again every few seconds: a lasting season read fault prints one line, not one
    per read."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db, logutil, season_reset

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    s25 = datetime(2026, 12, 14, 17, 0, 0, tzinfo=timezone.utc)
    logutil.reset()
    try:
        _seed_rank_run(
            con, s25 - timedelta(hours=3), s25 - timedelta(hours=2),
            [(11, 1510, s25 - timedelta(hours=2) + timedelta(minutes=2))],
        )
        sid = _seed_rank_run(
            con, s25 + timedelta(hours=1), s25 + timedelta(hours=2),
            [(11, 1441, s25 + timedelta(hours=2) + timedelta(minutes=2))],
        )
        con.commit()

        def boom(*_args, **_kwargs):
            raise RuntimeError("season read broken")

        monkeypatch.setattr(season_reset, "season_starts", boom)
        capsys.readouterr()
        for _ in range(3):
            app.session_detail(con, sid, reports)
        printed = [ln for ln in capsys.readouterr().out.splitlines() if "season read broken" in ln]
        assert len(printed) == 1, printed
    finally:
        logutil.reset()
        con.close()


def test_session_rank_card_sparkline_untouched_before_first_calendar_season(tmp_path):
    """Before the calendar's first season (season 20), no cutoff applies and sparkline stays as before."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    early = datetime(2025, 8, 1, 18, 0, 0, tzinfo=timezone.utc)
    try:
        _seed_rank_run(
            con, early, early + timedelta(hours=1),
            [(11, 1400, early + timedelta(hours=1, minutes=2))],
        )
        sid2 = _seed_rank_run(
            con, early + timedelta(days=1), early + timedelta(days=1, hours=1),
            [(11, 1420, early + timedelta(days=1, hours=1, minutes=2))],
        )
        con.commit()

        card = {r["playlist_id"]: r for r in app.session_detail(con, sid2, reports)["mmr"]}[11]
        assert card["sparkline"] == [1400, 1420], card
    finally:
        con.close()
