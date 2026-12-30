"""The Matches strip (backpost/matches.py strip_summaries): one summary per filter, all, 1v1, 2v2, 3v3.

Each is the last 10 ranked games of its filter. "Ranked" is the three ranked playlists only. A game left
early is a dash (ABANDONED) in no W-L count; a match whose replay is not read yet counts from its live record.
The form reads newest first; the list draws it oldest left. No goals-against total, no score mean."""
from datetime import datetime

from backpost import matches

ABANDONED = matches.ABANDONED


def _game(gid, won, day, playlist=13):
    return {"id": gid, "won": won, "played_at": f"2026-11-{day:02d}T20:00:00", "score": 300 + gid,
            "own_score": 2 if won else 1, "opp_score": 1 if won else 2, "playlist_id": playlist}


def _live(day, won, playlist=13, hour=21):
    return {"match_guid": f"G{day}{hour}", "ended_at": datetime(2026, 11, day, hour), "playlist_id": playlist,
            "own_score": 1, "opp_score": 0, "won": won, "mode": None}


def test_strip_label_counts_the_real_number():
    assert matches.strip_label(10) == "Last 10 ranked matches"
    assert matches.strip_label(7) == "Last 7 ranked matches"
    assert matches.strip_label(1) == "Last ranked match"
    assert matches.strip_label(0) == "Last 10 ranked matches"


def test_each_filter_holds_its_last_ten_ranked_games_newest_first():
    # 12 3v3 games by time, oldest first; the newest 3 are wins, the rest losses, game 3 is abandoned
    games = [_game(i, i > 9, i) for i in range(1, 13)]
    strips = matches.strip_summaries(games, abandoned={3})
    assert set(strips) == {"all", "1v1", "2v2", "3v3"}
    for key in ("all", "3v3"):
        s = strips[key]
        assert s["games"] == 10 and s["label"] == matches.strip_label(10), s
        assert s["form"] == ["Win", "Win", "Win"] + ["Loss"] * 6 + [ABANDONED], s["form"]
        assert (s["wins"], s["losses"]) == (3, 6)
        assert "against" not in s, s
    assert strips["2v2"] == {"games": 0, "wins": 0, "losses": 0, "form": [], "label": matches.strip_label(0)}


def test_three_ranked_3v3_games_and_a_casual_one():
    games = [_game(1, True, 1), _game(2, False, 2), _game(3, True, 3), _game(4, True, 4, playlist=3)]
    strips = matches.strip_summaries(games)
    assert strips["3v3"] == {"games": 3, "wins": 2, "losses": 1, "form": ["Win", "Loss", "Win"],
                             "label": matches.strip_label(3)}
    assert strips["all"]["games"] == 3  # the casual game is in no summary
    assert strips["1v1"]["games"] == strips["2v2"]["games"] == 0


def test_left_early_is_a_dash_in_neither_count():
    games = [_game(1, True, 1, playlist=11), _game(2, False, 2, playlist=11)]
    lost = [{"match_guid": "L", "ended_at": datetime(2026, 11, 3, 21), "playlist_id": 11}]
    strips = matches.strip_summaries(games, abandoned={1}, lost=lost)
    s = strips["2v2"]
    assert s["form"] == [ABANDONED, "Loss", ABANDONED], s
    assert (s["games"], s["wins"], s["losses"]) == (3, 0, 1)


def test_a_match_with_no_replay_read_counts_from_its_live_record():
    games = [_game(1, False, 1, playlist=10)]
    live = [_live(2, 1, playlist=10), _live(3, None, playlist=10), _live(4, 1, playlist="10"), _live(5, 1, playlist=6)]
    s = matches.strip_summaries(games, live=live)["1v1"]
    assert s["form"] == ["Win", ABANDONED, "Win", "Loss"], s  # no known result: a dash; a private match: none
    assert (s["wins"], s["losses"], s["label"]) == (2, 1, matches.strip_label(4))


def test_one_game_reads_in_time_order_with_live_matches():
    games = [_game(1, True, 2, playlist=13)]
    live = [_live(1, 0, playlist=11)]
    s = matches.strip_summaries(games, live=live)["all"]
    assert s["form"] == ["Win", "Loss"], s
    one = matches.strip_summaries([], live=live)["2v2"]
    assert one["label"] == matches.strip_label(1) and one["games"] == 1


def test_summary_holds_no_score_numbers():
    """The strip is the record, the form and its label only: no points mean, no GC or band score."""
    strips = matches.strip_summaries([_game(i, i % 2 == 0, i) for i in range(1, 5)])
    assert set(strips["all"]) == {"games", "wins", "losses", "form", "label"}, strips


def test_match_list_builds_the_strips_from_its_games_and_live_ledger(tmp_path):
    """The list answer: a ranked 3v3 game (its ledger row too, one square), a casual game (in no strip), a ranked 2v2
    live-only win (counted from the live record), a lost ranked 2v2 match and a 3v3 match left early with no replay
    read (both a dash) and one left early whose replay is read (one dash); summary is the "all" strip."""
    from backpost import db
    con = db.connect(tmp_path / "backpost.db")
    # A replay stamp is UTC, a ledger time local: the games sit a day off the ledger rows, in order in any zone
    for n, (playlist, stamp) in enumerate([(13, "2026-11-19 20-00-00"), (6, "2026-11-19 20-10-00"),
                                             (13, "2026-11-21 20-00-00")]):
        db.insert_game(con, dict(path=f"g{n}.replay", player_id="me", played_at=stamp, playlist_id=playlist,
                                 team_size=3, duration_s=300.0, won=1, own_score=3, opp_score=1, active_seconds=290.0,
                                 game_key=f"G{n}", match_guid=f"g{n}"))
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                "VALUES ('LIVE1', '2026-11-20T20:30:00', '2v2', 11, 2, 0, 1, 'win')")
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome, "
                "end_reason, end_json) VALUES ('LOST1', '2026-11-20T20:40:00', '2v2', 11, 0, 1, NULL, 'abandoned', "
                "'owner_left', '{}')")
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                "VALUES ('LEFT1', '2026-11-20T20:50:00', '3v3', 13, 0, 2, NULL, 'abandoned')")
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                "VALUES ('g0', '2026-11-20T20:05:00', '3v3', 13, 3, 1, 1, 'win')")  # read as game g0: one square
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                "VALUES ('g2', '2026-11-20T21:05:00', '3v3', 13, 0, 2, NULL, 'abandoned')")  # left early, read: one dash
    con.commit()
    listing = matches.match_list(con, tmp_path / "reports")
    strips = listing["summaries"]
    assert strips["all"]["form"] == [ABANDONED, ABANDONED, ABANDONED, "Win", "Win"], strips
    assert strips["2v2"]["form"] == [ABANDONED, "Win"] and strips["3v3"]["form"] == [ABANDONED, ABANDONED, "Win"], strips
    assert strips["1v1"]["games"] == 0
    assert listing["summary"] == strips["all"]
    con.close()


def test_same_part_of_day_session_label_uses_session_start_time(tmp_path):
    """Two sessions in the same part of the day get 'from <start>' matching the start of session_span
    (played_at - duration_s), not the first game's end time."""
    from datetime import timedelta, timezone
    from backpost import db
    con = db.connect(tmp_path / "backpost.db")
    # Two runs in the same hour (same part of day in any whole-hour timezone); 5-min games
    base = datetime(2026, 11, 20, 20, 10, tzinfo=timezone.utc)
    for idx, offset_min in enumerate((0, 30)):
        g_end = base + timedelta(minutes=offset_min)
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
                    ((g_end - timedelta(minutes=6)).isoformat(), (g_end + timedelta(minutes=10)).isoformat(),
                     (g_end - timedelta(minutes=6)).isoformat()))
        db.insert_game(con, dict(path=f"s{idx}a.replay", player_id="Epic:me",
                                 played_at=g_end.strftime("%Y-%m-%d %H-%M-%S"), playlist_id=13,
                                 team_size=3, duration_s=300.0, won=1, own_score=3, opp_score=1,
                                 active_seconds=290.0, game_key=f"S{idx}A", match_guid=f"s{idx}a"))
        db.insert_game(con, dict(path=f"s{idx}b.replay", player_id="Epic:me",
                                 played_at=(g_end + timedelta(minutes=7)).strftime("%Y-%m-%d %H-%M-%S"),
                                 playlist_id=13, team_size=3, duration_s=300.0, won=0, own_score=1, opp_score=2,
                                 active_seconds=290.0, game_key=f"S{idx}B", match_guid=f"s{idx}b"))
    con.commit()
    listing = matches.match_list(con, tmp_path / "reports")
    con.close()
    assert len(listing["sessions"]) == 2
    for s in listing["sessions"]:
        span_start = s["span"].split(" to ")[0]
        assert s["label"].endswith(f", from {span_start}"), (s["label"], s["span"])


def test_a_session_that_opens_with_a_game_with_no_replay_starts_at_that_game(tmp_path):
    """When a live-only first game has no started_at (NULL), the span (session_bounds) keeps today's rule and
    starts at its ended_at (the time its row shows). A lost match before it (listed, never counted) does not, so
    Matches and the Session page show one span; the list label and the match hero read the same start."""
    from datetime import timedelta, timezone
    from backpost import app, db, focus
    con = db.connect(tmp_path / "backpost.db")
    # Two runs in the same hour (same part of day in any whole-hour timezone); 5-min games
    base = datetime(2026, 11, 20, 20, 15, tzinfo=timezone.utc)
    runs = [con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                        ((base + timedelta(minutes=a)).isoformat(), (base + timedelta(minutes=b)).isoformat())
                        ).lastrowid for a, b in ((-10, 12), (25, 40))]
    lost_end, live_end = base - timedelta(minutes=8), base - timedelta(minutes=4)
    db.insert_match(con, "LOST1", lost_end.isoformat(), "3v3", 13, 0, 1, None, "abandoned", "rules",
                    end_reason="game_exited")
    db.insert_match(con, "LIVE1", live_end.isoformat(), "3v3", 13, 3, 1, 1, "win", "rules")
    ends = [(base + timedelta(minutes=m)).strftime("%Y-%m-%d %H-%M-%S") for m in (3, 10, 35)]
    ids = [db.insert_game(con, dict(path=f"g{i}.replay", player_id="Epic:me", played_at=end, playlist_id=13,
                                    team_size=3, duration_s=300.0, won=1, own_score=3, opp_score=1,
                                    active_seconds=290.0, game_key=f"G{i}", match_guid=f"g{i}"))
           for i, end in enumerate(ends)]
    con.commit()
    try:
        listing = matches.match_list(con, tmp_path / "reports")
        first = next(s for s in listing["sessions"] if any(r.get("match_guid") == "LIVE1" for r in s["rows"]))
        start = focus.stored_local(live_end.isoformat())
        assert first["span"] == matches.span_text(start, matches.try_local(ends[1])), first["span"]
        assert first["label"].endswith(f", from {matches.clock_text(start)}"), first["label"]
        assert app.session_detail(con, runs[0], tmp_path / "reports")["span"] == first["span"]
        assert matches.match_detail(con, ids[0], tmp_path / "reports")["hero"]["session_label"] == first["label"]
    finally:
        con.close()


def test_a_session_that_opens_with_a_live_only_game_starts_at_its_started_at(tmp_path):
    """A live-only first game with UTC started_at before ended_at moves the span, session label, match hero label
    and Session duration earlier to started_at; bad or non-before started_at counts as missing, and a replay-first
    session is unchanged."""
    from datetime import timedelta, timezone
    from backpost import app, db, focus
    con = db.connect(tmp_path / "backpost.db")
    base = datetime(2026, 11, 20, 20, 15, tzinfo=timezone.utc)
    runs = [con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                        ((base + timedelta(minutes=a)).isoformat(), (base + timedelta(minutes=b)).isoformat())
                        ).lastrowid for a, b in ((-12, 12), (25, 42))]
    live_start, live_end = base - timedelta(minutes=9), base - timedelta(minutes=4)
    db.insert_match(con, "LIVE1", live_end.isoformat(), "3v3", 13, 3, 1, 1, "win", "rules",
                    started_at=live_start.isoformat())
    # Run 2 opens with a replay game (30..35) followed by a live-only game (36..41): replay-first stays unchanged
    db.insert_match(con, "LIVE2", (base + timedelta(minutes=41)).isoformat(), "3v3", 13, 2, 1, 1, "win", "rules",
                    started_at=(base + timedelta(minutes=36)).isoformat())
    ends = [(base + timedelta(minutes=m)).strftime("%Y-%m-%d %H-%M-%S") for m in (3, 10, 35)]
    ids = [db.insert_game(con, dict(path=f"g{i}.replay", player_id="Epic:me", played_at=end, playlist_id=13,
                                    team_size=3, duration_s=300.0, won=1, own_score=3, opp_score=1,
                                    active_seconds=290.0, game_key=f"G{i}", match_guid=f"g{i}"))
           for i, end in enumerate(ends)]
    con.commit()
    try:
        listing = matches.match_list(con, tmp_path / "reports")
        first = next(s for s in listing["sessions"] if any(r.get("match_guid") == "LIVE1" for r in s["rows"]))
        second = next(s for s in listing["sessions"] if any(r.get("match_guid") == "LIVE2" for r in s["rows"]))
        want_start = focus.stored_local(live_start.isoformat())
        want_end = matches.try_local(ends[1])
        assert first["span"] == matches.span_text(want_start, want_end), first["span"]
        assert first["label"].endswith(f", from {matches.clock_text(want_start)}"), first["label"]
        detail = app.session_detail(con, runs[0], tmp_path / "reports")
        assert detail["span"] == first["span"]
        assert detail["duration"] == "19 min", detail["duration"]
        assert matches.match_detail(con, ids[0], tmp_path / "reports")["hero"]["session_label"] == first["label"]

        # Replay-first session starts at played_at - duration_s (unchanged)
        replay_start = matches.try_local(ends[2]) - timedelta(seconds=300)
        live2_end = focus.stored_local((base + timedelta(minutes=41)).isoformat())
        assert second["span"] == matches.span_text(replay_start, live2_end), second["span"]

        # Non-before or unreadable started_at counts as missing (falls back to ended_at)
        for idx, bad in enumerate((live_end.isoformat(), (live_end + timedelta(minutes=2)).isoformat(),
                                   "not-a-time", "")):
            end_dt = focus.stored_local((base + timedelta(hours=idx + 2)).isoformat())
            r_start = (end_dt - timedelta(minutes=10)).isoformat()
            r_end = (end_dt + timedelta(minutes=5)).isoformat()
            db.insert_match(con, f"BAD{idx}", end_dt.isoformat(), "3v3", 13, 1, 0, 1, "win", "rules",
                            started_at=bad if idx >= 2 else (
                                end_dt.isoformat() if idx == 0 else (end_dt + timedelta(minutes=2)).isoformat()))
            con.commit()
            rows = focus.run_live_only(con, r_start, r_end)
            assert len(rows) == 1 and rows[0]["started_at"] is None, (bad, rows)
            assert matches.session_bounds([], rows) == (end_dt, end_dt)
        # Direct session_bounds call with equal, after or unreadable started_at also falls back to ended_at
        end_dt = focus.stored_local(live_end.isoformat())
        for bad in (end_dt, end_dt + timedelta(seconds=1), "bad-stamp", None):
            assert matches.session_bounds([], [{"ended_at": end_dt, "started_at": bad}]) == (end_dt, end_dt)
    finally:
        con.close()
