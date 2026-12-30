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
            reset += timedelta(days=70)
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


def test_session_rank_card_resets_before_at_season_start(tmp_path):
    """Across season 25 start (2026-12-14T17:00:00Z): a post-start session proves before only from
    post-start readings (and never carries the retired sparkline key), while a pre-start session stays untouched."""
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

        # Session after season 25 start with 1510 before and 1441, 1534 after
        after_two = {r["playlist_id"]: r for r in app.session_detail(con, sid_two_after, reports)["mmr"]}[11]
        assert "sparkline" not in after_two
        assert after_two["after"] == 1534 and after_two["before"] == 1441 and after_two["change"] == 93

        # Session after season 25 start with only one reading after -> headline kept, before unproved across reset
        after_one = {r["playlist_id"]: r for r in app.session_detail(con, sid_one_after, reports)["mmr"]}[11]
        assert "sparkline" not in after_one
        assert after_one["after"] == 1441 and after_one["before"] is None and after_one["rank_label"] == "Champion II"

        # Session that ended before season 25 start -> untouched
        before = {r["playlist_id"]: r for r in app.session_detail(con, sid_before, reports)["mmr"]}[11]
        assert "sparkline" not in before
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
        assert "sparkline" not in card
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
        assert by_pl[11]["before"] == 1441 and by_pl[11]["after"] == 1534
        assert by_pl[13]["before"] == 1240 and by_pl[13]["after"] == 1280
    finally:
        con.close()


def test_session_rank_card_falls_back_with_one_warning_when_season_read_raises(tmp_path, monkeypatch):
    """A raising season_starts falls back to pre-reset sparkline behaviour and logs one warning."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db, season_reset, session_data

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
        monkeypatch.setattr(session_data, "warn", lambda *args, **kwargs: warnings.append((args, kwargs)))

        card = {r["playlist_id"]: r for r in app.session_detail(con, sid_last, reports)["mmr"]}[11]
        assert card["before"] == 1441 and card["after"] == 1534 and "sparkline" not in card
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
        assert card["before"] == 1400 and card["after"] == 1420 and "sparkline" not in card
    finally:
        con.close()


def _insert_psynet_match(
    con, key: str, started, prev_mmr: int | None, mmr: int | None, *, playlist: int | None = 11,
    seconds: float = 300.0, won: int = 1, no_contest: int = 0, skills_valid: int | None = 1,
    account_id: str | None = "Epic:me",
) -> None:
    from datetime import timedelta
    seen = (started + timedelta(minutes=10)).isoformat(timespec="seconds")
    con.execute(
        "INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, "
        "team, won, no_contest, forfeit, abandoned, tier, prev_tier, division, prev_division, "
        "skills_valid, mmr, prev_mmr, entry, first_seen, last_seen) "
        "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 0, 0, 16, 16, 1, 1, ?, ?, ?, '{}', ?, ?)",
        (key, key, account_id, playlist, started.isoformat(timespec="seconds"), seconds,
         won, no_contest, skills_valid, mmr, prev_mmr, seen, seen),
    )


def test_session_mmr_shows_exact_change_after_matches_without_backpost(tmp_path):
    """Session and Home (both read session_detail) show the real change from the session's first
    psynet_matches kickoff MMR after off-app matches, even when other playlists pushed the off-app
    matches out of PsyNet's 20-match history or when Backpost opened mid-match."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    base = datetime(2026, 12, 23, 21, 0, 0, tzinfo=timezone.utc)
    try:
        # Run 1 closes at 1108.
        _seed_rank_run(con, base, base + timedelta(hours=1),
                       [(11, 1108, base + timedelta(hours=1, minutes=2))])
        # Five 2v2 losses without Backpost (1108 -> 1063).
        off = base + timedelta(hours=20)
        cur = 1108
        for i in range(5):
            _insert_psynet_match(con, f"OFFLOSS{i:025d}", off + timedelta(minutes=i * 10),
                                 cur, cur - 9, won=0)
            cur -= 9

        # Run 2: three 2v2 wins with Backpost (1063 -> 1090); match 1 started 2 min before Run 2 opened.
        r2_s = base + timedelta(days=1, hours=3)
        r2_e = r2_s + timedelta(hours=1)
        sid2 = _seed_rank_run(con, r2_s, r2_e, [(11, 1090, r2_e + timedelta(minutes=2))])
        starts = [r2_s - timedelta(minutes=2), r2_s + timedelta(minutes=15), r2_s + timedelta(minutes=30)]
        for i, m_start in enumerate(starts):
            guid = f"RUN2WIN{i:025d}"
            m_end = m_start + timedelta(minutes=5)
            db.insert_match(con, guid, m_end.isoformat(timespec="seconds"), "2v2", 11, 3, 1, 1,
                            "win", "v1", started_at=m_start.isoformat(timespec="seconds"),
                            player_id="Epic:me")
            _insert_psynet_match(con, guid, m_start, cur, cur + 9, won=1)
            cur += 9

        # Run 3: off-app losses fell off PsyNet's 20-match history (none stored between Run 2 and Run 3),
        # yet Run 3's first match in psynet_matches proves its kickoff MMR (1045 -> 1072, +27).
        r3_s = base + timedelta(days=2, hours=3)
        r3_e = r3_s + timedelta(hours=1)
        sid3 = _seed_rank_run(con, r3_s, r3_e, [(11, 1072, r3_e + timedelta(minutes=2))])
        _insert_psynet_match(con, "RUN3WIN0000000000000000000000001", r3_s + timedelta(minutes=5), 1045, 1054)
        _insert_psynet_match(con, "RUN3WIN0000000000000000000000002", r3_s + timedelta(minutes=20), 1054, 1063)
        _insert_psynet_match(con, "RUN3WIN0000000000000000000000003", r3_s + timedelta(minutes=35), 1063, 1072)
        con.commit()

        c2 = {r["playlist_id"]: r for r in app.session_detail(con, sid2, reports)["mmr"]}[11]
        assert (c2["before"], c2["after"], c2["change"]) == (1063, 1090, 27), c2
        c3 = {r["playlist_id"]: r for r in app.session_detail(con, sid3, reports)["mmr"]}[11]
        assert (c3["before"], c3["after"], c3["change"]) == (1045, 1072, 27), c3
    finally:
        con.close()


def test_session_mmr_hides_change_when_offapp_matches_leave_before_unproved(tmp_path):
    """When off-app matches (in psynet_matches or games) invalidate the prior close-fetch snapshot and
    the session's first match cannot prove before (absent, invalid skills, earlier unrecorded match,
    post-session match before delayed rank read, or cross-season), before and change stay None."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db, season_reset

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    base = datetime(2026, 12, 20, 18, 0, 0, tzinfo=timezone.utc)
    try:
        # Case A: off-app psynet_matches losses, session has no psynet_matches rows.
        _seed_rank_run(con, base, base + timedelta(hours=1),
                       [(11, 1108, base + timedelta(hours=1, minutes=2))])
        _insert_psynet_match(con, "OFFA0000000000000000000000000001", base + timedelta(hours=4), 1108, 1063, won=0)
        sid_a = _seed_rank_run(con, base + timedelta(hours=8), base + timedelta(hours=9),
                               [(11, 1090, base + timedelta(hours=9, minutes=2))])

        # Case B: off-app psynet_matches loss + session match 1 has skills_valid=NULL while holding MMR
        # (must refuse NULL skills_valid and must not fall through to match 2).
        b_s = base + timedelta(days=1)
        _insert_psynet_match(con, "OFFB0000000000000000000000000001", b_s - timedelta(hours=4), 1090, 1054, won=0)
        sid_b = _seed_rank_run(con, b_s, b_s + timedelta(hours=1),
                               [(11, 1072, b_s + timedelta(hours=1, minutes=2))])
        _insert_psynet_match(con, "BWIN0000000000000000000000000001", b_s + timedelta(minutes=5),
                             1054, 1063, skills_valid=None)
        _insert_psynet_match(con, "BWIN0000000000000000000000000002", b_s + timedelta(minutes=20), 1063, 1072)

        # Case C: off-app psynet_matches loss + session match 1 exists only in matches before psynet_matches match 2.
        c_s = base + timedelta(days=2)
        _insert_psynet_match(con, "OFFC0000000000000000000000000001", c_s - timedelta(hours=4), 1072, 1045, won=0)
        sid_c = _seed_rank_run(con, c_s, c_s + timedelta(hours=1),
                               [(11, 1063, c_s + timedelta(hours=1, minutes=2))])
        db.insert_match(con, "CMISS000000000000000000000000001", (c_s + timedelta(minutes=10)).isoformat(),
                        "2v2", 11, 3, 1, 1, "win", "v1", player_id="Epic:me")
        _insert_psynet_match(con, "CWIN0000000000000000000000000002", c_s + timedelta(minutes=25), 1054, 1063)

        # Case D: off-app match present only in games (saved replay, no matches or psynet_matches).
        d_s = base + timedelta(days=3)
        db.insert_game(con, dict(
            path="off_d.replay", player_id="Epic:me",
            played_at=(d_s - timedelta(hours=4)).strftime("%Y-%m-%d %H-%M-%S"),
            playlist_id=11, team_size=2, duration_s=300.0, won=0, own_score=1, opp_score=3,
            active_seconds=290.0, game_key="off_d",
            match_guid="OFFD0000000000000000000000000001",
        ))
        sid_d = _seed_rank_run(con, d_s, d_s + timedelta(hours=1),
                               [(11, 1054, d_s + timedelta(hours=1, minutes=2))])

        # Case E: delayed close-fetch after an off-app match played between session end and after_at.
        e_s = base + timedelta(days=4)
        e_e = e_s + timedelta(hours=1)
        sid_e = _seed_rank_run(con, e_s, e_e, [(11, 1045, e_e + timedelta(minutes=40))])
        _insert_psynet_match(con, "EWIN0000000000000000000000000001", e_s + timedelta(minutes=10), 1054, 1063)
        _insert_psynet_match(con, "POSTE000000000000000000000000001", e_e + timedelta(minutes=15), 1063, 1045, won=0)

        # Case F: cross-season run keeps before=None even when psynet_matches has post-reset matches.
        reset = dict(season_reset.SEASON_CALENDAR)[25]
        sid_f = _seed_rank_run(con, reset - timedelta(minutes=30), reset + timedelta(minutes=30),
                               [(13, 1450, reset + timedelta(minutes=35))])
        _insert_psynet_match(con, "S25M0000000000000000000000000001", reset + timedelta(minutes=10),
                             1441, 1450, playlist=13)
        con.commit()

        for sid, pl, expected_after in (
            (sid_a, 11, 1090), (sid_b, 11, 1072), (sid_c, 11, 1063),
            (sid_d, 11, 1054), (sid_e, 11, 1045), (sid_f, 13, 1450),
        ):
            card = {r["playlist_id"]: r for r in app.session_detail(con, sid, reports)["mmr"]}[pl]
            assert (card["before"], card["after"], card["change"]) == (None, expected_after, None), (sid, card)
    finally:
        con.close()


def test_session_mmr_ignores_other_account_and_no_contest_and_handles_v6_schema(tmp_path):
    """Another account's match or a no-contest entry in psynet_matches does not invalidate the owner's
    prior reading, while the owner's own off-app match does; an older database without psynet_matches
    still computes the proved change without error."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    base = datetime(2026, 12, 22, 18, 0, 0, tzinfo=timezone.utc)
    try:
        _seed_rank_run(con, base, base + timedelta(hours=1),
                       [(11, 1100, base + timedelta(hours=1, minutes=2)),
                        (13, 1200, base + timedelta(hours=1, minutes=2))])
        # Another account's 2v2 match and owner's no_contest 2v2 match must not invalidate 2v2.
        _insert_psynet_match(con, "ALT00000000000000000000000000001", base + timedelta(hours=3),
                             900, 910, playlist=11, account_id="Epic:other")
        _insert_psynet_match(con, "NC000000000000000000000000000001", base + timedelta(hours=4),
                             1100, 1100, playlist=11, no_contest=1, account_id="Epic:me")
        # Owner's real off-app 3v3 match invalidates 3v3.
        _insert_psynet_match(con, "OWN3V300000000000000000000000001", base + timedelta(hours=5),
                             1200, 1191, playlist=13, won=0, account_id="Epic:me")
        r2_s = base + timedelta(hours=8)
        sid2 = _seed_rank_run(con, r2_s, r2_s + timedelta(hours=1),
                              [(11, 1118, r2_s + timedelta(hours=1, minutes=2)),
                               (13, 1209, r2_s + timedelta(hours=1, minutes=2))])
        db.insert_match(con, "R2OWN000000000000000000000000001", (r2_s + timedelta(minutes=10)).isoformat(),
                        "2v2", 11, 3, 1, 1, "win", "v1", player_id="Epic:me")
        con.commit()

        by_pl = {r["playlist_id"]: r for r in app.session_detail(con, sid2, reports)["mmr"]}
        assert (by_pl[11]["before"], by_pl[11]["after"], by_pl[11]["change"]) == (1100, 1118, 18), by_pl[11]
        assert (by_pl[13]["before"], by_pl[13]["after"], by_pl[13]["change"]) == (None, 1209, None), by_pl[13]

        # Older v6 database without psynet_matches still works without raising.
        from backpost import session_data
        con.execute("DROP TABLE psynet_matches")
        con.commit()
        by_pl_v6 = {r["playlist_id"]: r for r in session_data._session_mmr(
            con, r2_s.astimezone(), (r2_s + timedelta(hours=1)).astimezone(), None,
            _history=session_data._RankHistory(con, account_id="Epic:me"),
        )}
        assert (by_pl_v6[11]["before"], by_pl_v6[11]["after"], by_pl_v6[11]["change"]) == (1100, 1118, 18)
    finally:
        con.close()


def test_session_mmr_long_run_after_offapp_queues_and_ordinary_long_run(tmp_path):
    """A 21-match run pushes earlier off-app matches and its own match 1 off PsyNet's 20-match list:
    launchlog_queues between the prior reading and the run start hides the stale change, while an
    ordinary 21-match run with no intervening queue keeps its proved change."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    base = datetime(2026, 12, 20, 18, 0, 0, tzinfo=timezone.utc)
    try:
        # Run 1 closes at 1108.
        _seed_rank_run(con, base, base + timedelta(hours=1),
                       [(11, 1108, base + timedelta(hours=1, minutes=2))])
        # Five off-app losses logged in Launch.log (all rolled off PsyNet's 20-match history).
        off_q = base + timedelta(hours=6)
        con.execute(
            "INSERT INTO launchlog_queues (log_key, line_no, playlist, log_file, log_seconds, "
            "queued_at, playlists, mmr_raw, mmr_shown, read_at) "
            "VALUES ('log-off', 1, 11, 'Launch-backup.log', 10.0, ?, '11', 50.0, 1108.0, ?)",
            (off_q.isoformat(timespec="seconds"), (off_q + timedelta(hours=1)).isoformat(timespec="seconds")),
        )
        # Run 2: 21 matches in `matches`, only matches 2..21 in `psynet_matches` (match 1 rolled off).
        r2_s = base + timedelta(hours=12)
        r2_e = r2_s + timedelta(hours=4)
        sid2 = _seed_rank_run(con, r2_s, r2_e, [(11, 1072, r2_e + timedelta(minutes=2))])
        cur = 1063
        for i in range(21):
            m_start = r2_s + timedelta(minutes=5 + i * 10)
            m_end = m_start + timedelta(minutes=5)
            guid = f"LONG2M{i:026d}"
            nxt = cur + (9 if i == 0 else 0)
            db.insert_match(con, guid, m_end.isoformat(timespec="seconds"), "2v2", 11, 2, 1, 1,
                            "win", "v1", started_at=m_start.isoformat(timespec="seconds"),
                            player_id="Epic:me")
            if i >= 1:
                _insert_psynet_match(con, guid, m_start, cur, nxt, won=1)
            cur = nxt

        # Run 3: ordinary 21-match run with NO intervening off-app queue keeps its proved change (1072 -> 1117, +45).
        r3_s = base + timedelta(days=2)
        r3_e = r3_s + timedelta(hours=4)
        sid3 = _seed_rank_run(con, r3_s, r3_e, [(11, 1117, r3_e + timedelta(minutes=2))])
        cur = 1072
        for i in range(21):
            m_start = r3_s + timedelta(minutes=5 + i * 10)
            m_end = m_start + timedelta(minutes=5)
            guid = f"LONG3M{i:026d}"
            nxt = cur + (9 if i < 5 else 0)
            db.insert_match(con, guid, m_end.isoformat(timespec="seconds"), "2v2", 11, 2, 1, 1,
                            "win", "v1", started_at=m_start.isoformat(timespec="seconds"),
                            player_id="Epic:me")
            if i >= 1:
                _insert_psynet_match(con, guid, m_start, cur, nxt, won=1)
            cur = nxt
        con.commit()

        c2 = {r["playlist_id"]: r for r in app.session_detail(con, sid2, reports)["mmr"]}[11]
        assert (c2["before"], c2["after"], c2["change"]) == (None, 1072, None), c2
        c3 = {r["playlist_id"]: r for r in app.session_detail(con, sid3, reports)["mmr"]}[11]
        assert (c3["before"], c3["after"], c3["change"]) == (1072, 1117, 45), c3
    finally:
        con.close()


def test_session_mmr_keeps_change_when_player_left_last_match(tmp_path):
    """When a player leaves the last match and closes the game, the match's listed end falls after
    the run's end while its start is before the run's end. A timed rank read within two hours
    keeps the proved change, and a stray post-run queue without a match does not hide it."""
    from datetime import datetime, timedelta, timezone
    from backpost import app, db

    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    base = datetime(2026, 12, 22, 18, 0, 0, tzinfo=timezone.utc)
    try:
        _seed_rank_run(con, base, base + timedelta(hours=1),
                       [(11, 1100, base + timedelta(hours=1, minutes=2))])
        r2_s = base + timedelta(hours=4)
        r2_e = r2_s + timedelta(hours=1)
        # Timed rank read lands 30 min after Rocket League closed.
        sid2 = _seed_rank_run(con, r2_s, r2_e, [(11, 1099, r2_e + timedelta(minutes=30))])
        # Match 1 finished normally; match 2 started 1 min before RL closed and ran 5 min on the server.
        _insert_psynet_match(con, "LEFTLAST000000000000000000000001", r2_s + timedelta(minutes=10), 1100, 1109)
        _insert_psynet_match(con, "LEFTLAST000000000000000000000002", r2_e - timedelta(minutes=1),
                             1109, 1099, seconds=300.0, won=0)
        # A cancelled queue after the run's end (with no match) must not hide the change.
        post_q = r2_e + timedelta(minutes=10)
        con.execute(
            "INSERT INTO launchlog_queues (log_key, line_no, playlist, log_file, log_seconds, "
            "queued_at, playlists, mmr_raw, mmr_shown, read_at) "
            "VALUES ('log-post', 1, 11, 'Launch.log', 5.0, ?, '11', 50.0, 1099.0, ?)",
            (post_q.isoformat(timespec="seconds"), (post_q + timedelta(minutes=1)).isoformat(timespec="seconds")),
        )
        con.commit()

        c2 = {r["playlist_id"]: r for r in app.session_detail(con, sid2, reports)["mmr"]}[11]
        assert (c2["before"], c2["after"], c2["change"]) == (1100, 1099, -1), c2
    finally:
        con.close()
