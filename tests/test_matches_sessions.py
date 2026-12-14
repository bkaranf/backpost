"""One Rocket League run per session across Matches, Session, match detail, and focus."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from backpost import app, db, focus, lobby, matches


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _insert_run(con, start: datetime, end: datetime | None, state: str = "ready") -> int:
    return con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
        (_iso(start), _iso(end) if end is not None else None, state),
    ).lastrowid


def _insert_game(con, idx: int, played_at: datetime, *, won: int = 1, playlist_id: int = 13,
                 duration_s: float = 300.0, guid: str | None = None) -> int:
    cur = con.execute(
        "INSERT INTO games (path, played_at, playlist_id, team_size, won, own_score, opp_score, "
        "duration_s, player_id, match_guid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (f"r_{idx}.replay", played_at.strftime("%Y-%m-%d %H:%M:%S"), playlist_id,
         2 if playlist_id == 11 else 3, won, 3 if won else 1, 1 if won else 3,
         duration_s, "Epic:me", guid),
    )
    return cur.lastrowid


def _insert_live(con, guid: str, ended: datetime, *, playlist_id: int = 13, won: int | None = 1,
                 outcome: str = "win", mode: str = "3v3", end_reason: str | None = None) -> None:
    db.insert_match(
        con, guid, _iso(ended), mode, playlist_id,
        3 if won else 1, 1 if won else 3, won, outcome, "rules",
        end_reason=end_reason,
    )


def test_runs_four_minutes_apart_are_two_matches_sessions(tmp_path):
    """Two runs 4 min apart stay two Matches sessions with their own counts, game numbers, and labels."""
    con = db.connect(tmp_path / "split4.db")
    try:
        base = datetime(2026, 12, 8, 21, 53, tzinfo=timezone.utc)
        r1 = _insert_run(con, base, base + timedelta(minutes=30), "ready")
        r2 = _insert_run(con, base + timedelta(minutes=34), base + timedelta(minutes=60), "ready")
        g1 = _insert_game(con, 1, base + timedelta(minutes=8), won=1)
        g2 = _insert_game(con, 2, base + timedelta(minutes=20), won=0)
        g3 = _insert_game(con, 3, base + timedelta(minutes=42), won=1)
        g4 = _insert_game(con, 4, base + timedelta(minutes=54), won=0)
        con.commit()

        listed = matches.match_list(con, tmp_path / "reports")
        assert listed["ok"] is True
        assert len(listed["sessions"]) == 2, listed["sessions"]
        s_new, s_old = listed["sessions"]
        assert s_new["session"] is True and s_old["session"] is True
        assert s_new["label"] != s_old["label"], (s_new["label"], s_old["label"])
        assert s_new["count"] == 2 and s_old["count"] == 2
        assert (s_new["wins"], s_new["losses"], s_new["abandoned"], s_new["lost"]) == (1, 1, 0, 0)
        assert (s_old["wins"], s_old["losses"], s_old["abandoned"], s_old["lost"]) == (1, 1, 0, 0)
        assert [row["n"] for row in s_new["rows"]] == [2, 1]
        assert [row["n"] for row in s_old["rows"]] == [2, 1]

        slist = app.session_list(con)["sessions"]
        assert [s["id"] for s in slist] == [r2, r1]
        assert [s["count"] for s in listed["sessions"]] == [s["matches"] for s in slist]

        for gid, expected_n, sess in ((g1, 1, s_old), (g2, 2, s_old), (g3, 1, s_new), (g4, 2, s_new)):
            detail = matches.match_detail(con, gid, tmp_path / "reports")
            assert detail["ok"] is True
            hero = detail["hero"]
            assert hero["session_label"] == sess["label"]
            assert (hero["session_game"], hero["session_games"]) == (expected_n, 2)

        # focus.run_rows (used by the sheet) holds only the game's own run
        assert [g["id"] for g in focus.run_rows(con, g2)] == [g1, g2]
        assert [g["id"] for g in focus.run_rows(con, g4)] == [g3, g4]
    finally:
        con.close()


def test_runs_five_minutes_apart_are_two_sessions_on_session_and_matches(tmp_path):
    """Two closed runs 5 min apart are two sessions across Session, Matches, match hero, Home, lobby, and focus."""
    con = db.connect(tmp_path / "five_min.db")
    try:
        base = datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc)
        r1 = _insert_run(con, base, base + timedelta(minutes=25), "ready")
        r2 = _insert_run(con, base + timedelta(minutes=30), base + timedelta(minutes=55), "ready")
        g1 = _insert_game(con, 1, base + timedelta(minutes=10), won=1)
        g2 = _insert_game(con, 2, base + timedelta(minutes=20), won=1)
        g3 = _insert_game(con, 3, base + timedelta(minutes=40), won=0)
        con.commit()

        slist = app.session_list(con)["sessions"]
        assert [s["id"] for s in slist] == [r2, r1]
        assert [s["matches"] for s in slist] == [1, 2]
        assert [(s["wins"], s["losses"]) for s in slist] == [(0, 1), (2, 0)]
        d1 = app.session_detail(con, r1, tmp_path / "reports")
        d2 = app.session_detail(con, r2, tmp_path / "reports")
        assert d1["ok"] and d1["id"] == r1 and d1["matches"] == 2 and (d1["wins"], d1["losses"]) == (2, 0)
        assert [c["game_id"] for c in d1["cards"]] == [g1, g2]
        assert d2["ok"] and d2["id"] == r2 and d2["matches"] == 1 and (d2["wins"], d2["losses"]) == (0, 1)
        assert [c["game_id"] for c in d2["cards"]] == [g3]

        # Home's Last session card picks the newest non-empty session with matches (r2 only)
        home_pick = next(s for s in slist if s["state"] != "empty" and s["matches"] != 0)
        assert home_pick["id"] == r2 and home_pick["matches"] == 1
        assert app.session_detail(con, home_pick["id"], tmp_path / "reports")["matches"] == 1

        listed = matches.match_list(con, tmp_path / "reports")
        assert listed["ok"] is True
        assert len(listed["sessions"]) == 2
        s_new, s_old = listed["sessions"]
        assert s_new["label"] != s_old["label"]
        assert [s["count"] for s in listed["sessions"]] == [1, 2]
        assert [(s["wins"], s["losses"]) for s in listed["sessions"]] == [(0, 1), (2, 0)]
        assert [r["n"] for r in s_new["rows"]] == [1]
        assert [r["n"] for r in s_old["rows"]] == [2, 1]

        h1 = matches.match_detail(con, g1, tmp_path / "reports")["hero"]
        h2 = matches.match_detail(con, g2, tmp_path / "reports")["hero"]
        h3 = matches.match_detail(con, g3, tmp_path / "reports")["hero"]
        assert h1["session_label"] == s_old["label"] and (h1["session_game"], h1["session_games"]) == (1, 2)
        assert h2["session_label"] == s_old["label"] and (h2["session_game"], h2["session_games"]) == (2, 2)
        assert h3["session_label"] == s_new["label"] and (h3["session_game"], h3["session_games"]) == (1, 1)

        # No open run: lobby._session_start is None; focus.run_rows scopes each game to its own run
        assert lobby._session_start(con) is None
        assert [g["id"] for g in focus.run_rows(con, g1)] == [g1, g2]
        assert [g["id"] for g in focus.run_rows(con, g3)] == [g3]
    finally:
        con.close()


def test_closed_then_open_run_five_minutes_apart_are_two_sessions(tmp_path):
    """A closed run followed by an open run 5 min later stays two sessions on every surface and in lobby."""
    con = db.connect(tmp_path / "closed_open.db")
    try:
        base = datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc)
        r2_start = base + timedelta(minutes=30)
        r1 = _insert_run(con, base, base + timedelta(minutes=25), "ready")
        r2 = _insert_run(con, r2_start, None, "playing")
        g1 = _insert_game(con, 1, base + timedelta(minutes=10), won=1)
        g2 = _insert_game(con, 2, base + timedelta(minutes=20), won=0)
        g3 = _insert_game(con, 3, base + timedelta(minutes=40), won=1)
        con.commit()

        slist = app.session_list(con)["sessions"]
        assert [s["id"] for s in slist] == [r2, r1]
        assert [s["state"] for s in slist] == ["playing", "ready"]
        assert [s["matches"] for s in slist] == [1, 2]
        assert [(s["wins"], s["losses"]) for s in slist] == [(1, 0), (1, 1)]
        d1 = app.session_detail(con, r1, tmp_path / "reports")
        d2 = app.session_detail(con, r2, tmp_path / "reports")
        assert d1["ok"] and d1["state"] == "ready" and [c["game_id"] for c in d1["cards"]] == [g1, g2]
        assert d2["ok"] and d2["state"] == "playing" and [c["game_id"] for c in d2["cards"]] == [g3]

        # Home's Last session card selects the open run once it has a match
        home_pick = next(s for s in slist if s["state"] != "empty" and s["matches"] != 0)
        assert home_pick["id"] == r2 and home_pick["matches"] == 1

        listed = matches.match_list(con, tmp_path / "reports")
        assert listed["ok"] is True
        assert len(listed["sessions"]) == 2
        s_new, s_old = listed["sessions"]
        assert s_new["label"] != s_old["label"]
        assert [s["count"] for s in listed["sessions"]] == [1, 2]
        assert [(s["wins"], s["losses"]) for s in listed["sessions"]] == [(1, 0), (1, 1)]
        assert [r["n"] for r in s_new["rows"]] == [1]
        assert [r["n"] for r in s_old["rows"]] == [2, 1]

        h1 = matches.match_detail(con, g1, tmp_path / "reports")["hero"]
        h2 = matches.match_detail(con, g2, tmp_path / "reports")["hero"]
        h3 = matches.match_detail(con, g3, tmp_path / "reports")["hero"]
        assert h1["session_label"] == s_old["label"] and (h1["session_game"], h1["session_games"]) == (1, 2)
        assert h2["session_label"] == s_old["label"] and (h2["session_game"], h2["session_games"]) == (2, 2)
        assert h3["session_label"] == s_new["label"] and (h3["session_game"], h3["session_games"]) == (1, 1)

        # Lobby's session start is the open run's start only, not the earlier closed run's
        assert lobby._session_start(con) == r2_start.timestamp()
        assert [g["id"] for g in focus.run_rows(con, g1)] == [g1, g2]
        assert [g["id"] for g in focus.run_rows(con, g3)] == [g3]
    finally:
        con.close()


def test_empty_relaunch_shows_no_empty_session_on_matches_and_matches_lone_empty_run(tmp_path):
    """A quick empty restart 2 min after a played run adds no session row on Matches and has the same
    empty shape on session_list as a lone empty run."""
    con = db.connect(tmp_path / "empty_relaunch.db")
    lone_con = db.connect(tmp_path / "lone_empty.db")
    try:
        base = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)
        r1 = _insert_run(con, base, base + timedelta(minutes=20), "ready")
        r2 = _insert_run(con, base + timedelta(minutes=22), base + timedelta(minutes=24), "empty")
        _insert_game(con, 1, base + timedelta(minutes=10), won=1)
        con.commit()

        _insert_run(lone_con, base + timedelta(minutes=22), base + timedelta(minutes=24), "empty")
        lone_con.commit()

        # Matches: no empty session row appears
        listed = matches.match_list(con, tmp_path / "reports")
        assert listed["ok"] is True
        assert len(listed["sessions"]) == 1
        assert listed["sessions"][0]["count"] == 1
        assert matches.match_list(lone_con, tmp_path / "reports")["sessions"] == []

        # Session list: the empty relaunch has the exact same empty shape as a lone empty run
        slist = app.session_list(con)["sessions"]
        lone_list = app.session_list(lone_con)["sessions"]
        assert [s["id"] for s in slist] == [r2, r1]
        empty_row, played_row = slist
        assert played_row["state"] == "ready" and played_row["matches"] == 1
        assert empty_row["state"] == "empty" and empty_row["matches"] == 0
        same_keys = ("state", "started_at", "ended_at", "date", "duration", "matches", "wins", "losses")
        assert {k: empty_row[k] for k in same_keys} == {k: lone_list[0][k] for k in same_keys}
        # Session detail for the empty relaunch also matches a lone empty run (0 matches, no cards)
        d_relaunch = app.session_detail(con, r2, tmp_path / "reports")
        d_lone = app.session_detail(lone_con, lone_list[0]["id"], tmp_path / "reports")
        detail_keys = ("state", "started_at", "ended_at", "date", "duration", "matches", "wins", "losses", "cards")
        assert {k: d_relaunch[k] for k in detail_keys} == {k: d_lone[k] for k in detail_keys}
        assert d_relaunch["cards"] == []
        # Session and Home UI filter state != 'empty', leaving only r1
        assert [s["id"] for s in slist if s["state"] != "empty"] == [r1]
    finally:
        con.close()
        lone_con.close()


def test_paged_read_keeps_each_session_intact_and_matches_unpaged(tmp_path):
    """Paging with a small limit keeps each run's session intact and yields the same sessions as unpaged."""
    con = db.connect(tmp_path / "paged.db")
    try:
        day1 = datetime(2026, 12, 6, 20, 0, tzinfo=timezone.utc)
        day2 = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)
        day3 = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)

        # Day 1: single run (2 games)
        r1 = _insert_run(con, day1, day1 + timedelta(minutes=25), "ready")
        _insert_game(con, 1, day1 + timedelta(minutes=8), won=1)
        _insert_game(con, 2, day1 + timedelta(minutes=18), won=0)

        # Day 2: two runs 5 min apart -> 2 separate sessions (2 games each)
        r2_a = _insert_run(con, day2, day2 + timedelta(minutes=25), "ready")
        r2_b = _insert_run(con, day2 + timedelta(minutes=30), day2 + timedelta(minutes=55), "ready")
        _insert_game(con, 3, day2 + timedelta(minutes=8), won=1)
        _insert_game(con, 4, day2 + timedelta(minutes=18), won=1)
        _insert_game(con, 5, day2 + timedelta(minutes=38), won=0)
        _insert_game(con, 6, day2 + timedelta(minutes=48), won=1)

        # Day 3: two runs 3 min apart -> 2 separate sessions (1 game, 2 games)
        r3_a = _insert_run(con, day3, day3 + timedelta(minutes=20), "ready")
        r3_b = _insert_run(con, day3 + timedelta(minutes=23), day3 + timedelta(minutes=45), "ready")
        _insert_game(con, 7, day3 + timedelta(minutes=8), won=0)
        _insert_game(con, 8, day3 + timedelta(minutes=30), won=1)
        _insert_game(con, 9, day3 + timedelta(minutes=40), won=1)
        con.commit()

        full = matches.match_list(con, tmp_path / "reports")
        assert len(full["sessions"]) == 5

        collected = []
        cursors = []
        cursor = None
        while True:
            page = matches.match_list(con, tmp_path / "reports", before=cursor, limit=2)
            assert page["ok"] is True
            collected.extend(page["sessions"])
            if not page["has_more"]:
                assert page["next_cursor"] is None
                break
            assert page["next_cursor"] is not None
            cursors.append(page["next_cursor"])
            cursor = page["next_cursor"]

        assert len(collected) == 5
        assert cursors[0].endswith(f"|1|{r3_b:012d}"), cursors
        assert cursors[1].endswith(f"|1|{r2_b:012d}"), cursors
        assert cursors[2].endswith(f"|1|{r2_a:012d}"), cursors
        assert r1 < r2_a < r2_b < r3_a < r3_b
        assert collected == full["sessions"]
    finally:
        con.close()


def test_header_counts_abandoned_lost_not_counted_and_loose_groups(tmp_path):
    """wins + losses + abandoned == count; lost and not-counted stay outside count; loose groups keep len(rows)."""
    con = db.connect(tmp_path / "counts.db")
    try:
        # Session 1: 3 wins, 2 losses, 1 abandoned game -> count 6, abandoned 1, lost 0
        s1 = datetime(2026, 12, 4, 0, 14, tzinfo=timezone.utc)
        _insert_run(con, s1, s1 + timedelta(minutes=45), "ready")
        for i, won in enumerate((1, 1, 1, 0, 0), 1):
            _insert_game(con, i, s1 + timedelta(minutes=i * 5), won=won)
        ab_gid = _insert_game(con, 6, s1 + timedelta(minutes=35), won=0, guid="AB" * 16)
        con.execute("INSERT INTO matches (game_id, match_guid, outcome) VALUES (?, ?, 'abandoned')",
                    (ab_gid, "AB" * 16))

        # Session 2: 2 wins, 1 loss, 1 tracked live win, 1 casual not-counted live, 1 lost match -> count 4, lost 1
        s2 = datetime(2026, 12, 5, 20, 0, tzinfo=timezone.utc)
        _insert_run(con, s2, s2 + timedelta(minutes=50), "ready")
        _insert_game(con, 10, s2 + timedelta(minutes=6), won=1)
        _insert_game(con, 11, s2 + timedelta(minutes=14), won=1)
        _insert_game(con, 12, s2 + timedelta(minutes=22), won=0)
        _insert_live(con, "11" * 16, s2 + timedelta(minutes=30), playlist_id=13, won=1, outcome="win")
        _insert_live(con, "22" * 16, s2 + timedelta(minutes=36), playlist_id=3, won=1, outcome="win")
        _insert_live(con, "33" * 16, s2 + timedelta(minutes=42), playlist_id=13, won=None,
                     outcome="abandoned", end_reason="game_exited")

        # Loose game outside every run
        loose_t = datetime(2026, 12, 3, 18, 0, tzinfo=timezone.utc)
        _insert_game(con, 20, loose_t, won=1, playlist_id=3)
        con.commit()

        listed = matches.match_list(con, tmp_path / "reports")
        assert listed["ok"] is True
        by_count_len = listed["sessions"]
        assert len(by_count_len) == 3

        # Newest first: Session 2, Session 1, Loose
        sess2, sess1, loose = by_count_len
        assert sess2["session"] is True
        assert sess2["count"] == 4
        assert (sess2["wins"], sess2["losses"], sess2["abandoned"], sess2["lost"]) == (3, 1, 0, 1)
        assert sess2["wins"] + sess2["losses"] + sess2["abandoned"] == sess2["count"]
        assert len(sess2["rows"]) == 6  # 4 counted + 1 not counted + 1 lost

        assert sess1["session"] is True
        assert sess1["count"] == 6
        assert (sess1["wins"], sess1["losses"], sess1["abandoned"], sess1["lost"]) == (3, 2, 1, 0)
        assert sess1["wins"] + sess1["losses"] + sess1["abandoned"] == sess1["count"]

        assert loose["session"] is False
        assert loose["count"] == len(loose["rows"]) == 1

        # Matches count equals Session list's matches for both sessions
        slist = app.session_list(con)["sessions"]
        assert [sess2["count"], sess1["count"]] == [s["matches"] for s in slist]
    finally:
        con.close()


def test_session_windows_edge_cases(tmp_path):
    """Empty table, unreadable start skipped, and separate windows for closed, empty, and open runs."""
    con = db.connect(tmp_path / "edges.db")
    try:
        assert list(focus.session_windows(con)) == []
        base = datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc)
        con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                    ("not-a-date", None, "ready"))
        r1 = _insert_run(con, base, base + timedelta(minutes=20), "ready")
        r2 = _insert_run(con, base + timedelta(minutes=25), base + timedelta(minutes=30), "empty")
        r3 = _insert_run(con, base + timedelta(minutes=32), None, "playing")
        con.commit()

        wins = focus.session_windows(con)
        assert len(wins) == 3
        assert [w["id"] for w in wins] == [r1, r2, r3]
        assert [w["member_ids"] for w in wins] == [[r1], [r2], [r3]]
        assert [w["state"] for w in wins] == ["ready", "empty", "playing"]
        assert wins[0]["end"] is not None and wins[1]["end"] is not None and wins[2]["end"] is None
    finally:
        con.close()


def test_session_windows_close_gaps_overlap_open_and_pad(tmp_path):
    """Every run stays its own window across short gaps, negative gaps, 30 s end-pad overlap, and open runs."""
    con = db.connect(tmp_path / "boundary.db")
    try:
        # 1. Runs 10 min and 10 min 1 s apart stay three separate sessions
        d1 = datetime(2026, 12, 1, 20, 0, tzinfo=timezone.utc)
        r_a = _insert_run(con, d1, d1 + timedelta(minutes=20), "ready")
        r_b = _insert_run(con, d1 + timedelta(minutes=30), d1 + timedelta(minutes=50), "ready")
        r_c = _insert_run(con, d1 + timedelta(minutes=60, seconds=1), d1 + timedelta(minutes=80), "ready")
        _insert_game(con, 1, d1 + timedelta(minutes=10), won=1)
        _insert_game(con, 2, d1 + timedelta(minutes=40), won=0)
        _insert_game(con, 3, d1 + timedelta(minutes=70), won=1)

        # 2. Negative gap (clock change): B starts 5 min before A ends -> separate; overlap game gets one home
        d2 = datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc)
        r_neg1 = _insert_run(con, d2, d2 + timedelta(minutes=30), "ready")
        r_neg2 = _insert_run(con, d2 + timedelta(minutes=25), d2 + timedelta(minutes=50), "ready")
        g_neg_overlap = _insert_game(con, 4, d2 + timedelta(minutes=27), won=1)
        g_neg1 = _insert_game(con, 5, d2 + timedelta(minutes=10), won=0)

        # 3. Three runs 30 s and 5 min apart + match in run A end pad & run B window
        d3 = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)
        r_ch1 = _insert_run(con, d3, d3 + timedelta(minutes=20), "ready")
        r_ch2 = _insert_run(con, d3 + timedelta(minutes=20, seconds=30), d3 + timedelta(minutes=40), "ready")
        r_ch3 = _insert_run(con, d3 + timedelta(minutes=45), d3 + timedelta(minutes=65), "ready")
        g_pad = _insert_game(con, 6, d3 + timedelta(minutes=20, seconds=40), won=1)  # in A's 60 s pad & B's window
        g_ch1 = _insert_game(con, 7, d3 + timedelta(minutes=10), won=1)
        _insert_game(con, 8, d3 + timedelta(minutes=55), won=0)

        # 4. Open run followed by nothing
        d4 = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)
        r_open = _insert_run(con, d4, None, "playing")
        _insert_game(con, 9, d4 + timedelta(minutes=10), won=1)
        con.commit()

        wins = focus.session_windows(con)
        by_id = {w["id"]: w for w in wins}
        for rid in (r_a, r_b, r_c, r_neg1, r_neg2, r_ch1, r_ch2, r_ch3, r_open):
            assert by_id[rid]["member_ids"] == [rid]
        assert by_id[r_open]["end"] is None
        # Overlap game in A's end pad & B's window belongs to the later run (r_ch2)
        assert focus.run_holding(wins, focus.try_local(
            con.execute("SELECT played_at FROM games WHERE id = ?", (g_pad,)).fetchone()[0]))["id"] == r_ch2
        assert focus.run_holding(wins, focus.try_local(
            con.execute("SELECT played_at FROM games WHERE id = ?", (g_neg_overlap,)).fetchone()[0]))["id"] == r_neg2

        listed = matches.match_list(con, tmp_path / "reports")
        assert listed["ok"] is True
        all_gids = [r["game_id"] for s in listed["sessions"] for r in s["rows"]]
        assert len(all_gids) == 9 and len(set(all_gids)) == 9  # no row twice, no row lost
        assert g_neg_overlap in all_gids and g_pad in all_gids
        assert [s["count"] for s in listed["sessions"]] == [1, 1, 1, 1, 1, 1, 1, 1, 1]

        slist = app.session_list(con)["sessions"]
        slist_by_id = {s["id"]: s["matches"] for s in slist}
        # Every run, including end-pad overlap (r_ch1/r_ch2) and negative-gap overlap (r_neg1/r_neg2), counts once
        for rid in (r_open, r_ch3, r_ch2, r_ch1, r_neg2, r_neg1, r_c, r_b, r_a):
            assert slist_by_id[rid] == 1, (rid, slist_by_id)
        d_ch1 = app.session_detail(con, r_ch1, tmp_path / "reports")
        d_ch2 = app.session_detail(con, r_ch2, tmp_path / "reports")
        assert [c["game_id"] for c in d_ch1["cards"]] == [g_ch1]
        assert [c["game_id"] for c in d_ch2["cards"]] == [g_pad]
        d_neg1 = app.session_detail(con, r_neg1, tmp_path / "reports")
        d_neg2 = app.session_detail(con, r_neg2, tmp_path / "reports")
        assert [c["game_id"] for c in d_neg1["cards"]] == [g_neg1]
        assert [c["game_id"] for c in d_neg2["cards"]] == [g_neg_overlap]
    finally:
        con.close()


def test_match_page_numbers_separate_runs_with_live_not_counted_and_lost(tmp_path):
    """Two runs 4 min apart number their games separately; not-counted and lost rows stay unnumbered."""
    con = db.connect(tmp_path / "match_page.db")
    try:
        base = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)
        _insert_run(con, base, base + timedelta(minutes=25), "ready")
        _insert_run(con, base + timedelta(minutes=29), base + timedelta(minutes=60), "ready")
        g_first = _insert_game(con, 1, base + timedelta(minutes=8), won=1)
        g_mid = _insert_game(con, 2, base + timedelta(minutes=18), won=0)
        _insert_live(con, "AA" * 16, base + timedelta(minutes=34), playlist_id=13, won=1, outcome="win")
        _insert_live(con, "BB" * 16, base + timedelta(minutes=40), playlist_id=3, won=1, outcome="win")  # not counted
        _insert_live(con, "CC" * 16, base + timedelta(minutes=46), playlist_id=13, won=None,
                     outcome="abandoned", end_reason="game_exited")  # lost
        g_last = _insert_game(con, 3, base + timedelta(minutes=54), won=1)
        con.commit()

        listed = matches.match_list(con, tmp_path / "reports")
        assert len(listed["sessions"]) == 2
        s_new, s_old = listed["sessions"]
        assert s_old["count"] == 2
        assert (s_old["wins"], s_old["losses"], s_old["abandoned"], s_old["lost"]) == (1, 1, 0, 0)
        assert s_new["count"] == 2
        assert (s_new["wins"], s_new["losses"], s_new["abandoned"], s_new["lost"]) == (2, 0, 0, 1)
        assert [s["count"] for s in listed["sessions"]] == [s["matches"] for s in app.session_list(con)["sessions"]]

        by_guid = {r["match_guid"]: r for r in s_new["rows"] if r.get("match_guid")}
        assert by_guid["BB" * 16]["n"] is None  # not-counted row gets no number
        assert by_guid["CC" * 16]["n"] is None  # lost match gets no number

        for gid, expected_n, sess in ((g_first, 1, s_old), (g_mid, 2, s_old), (g_last, 2, s_new)):
            hero = matches.match_detail(con, gid, tmp_path / "reports")["hero"]
            assert hero["session_label"] == sess["label"]
            assert (hero["session_game"], hero["session_games"]) == (expected_n, sess["count"])
    finally:
        con.close()


def test_paging_sizes_and_cursor_stability_when_new_run_starts_after_newest(tmp_path):
    """Page sizes 1, 5, 50 match unpaged; cursor stays stable when a new run starts 4 min after the newest."""
    con = db.connect(tmp_path / "cursor_runs.db")
    try:
        for d in range(4):
            day = datetime(2026, 12, 1 + d, 20, 0, tzinfo=timezone.utc)
            _insert_run(con, day, day + timedelta(minutes=25), "ready")
            _insert_run(con, day + timedelta(minutes=29), day + timedelta(minutes=55), "ready")
            _insert_game(con, d * 3 + 1, day + timedelta(minutes=8), won=1)
            _insert_game(con, d * 3 + 2, day + timedelta(minutes=18), won=0)
            _insert_game(con, d * 3 + 3, day + timedelta(minutes=40), won=1)
        con.commit()

        full = matches.match_list(con, tmp_path / "reports")
        assert len(full["sessions"]) == 8

        for limit in (1, 5, 50):
            collected, cursor = [], None
            while True:
                page = matches.match_list(con, tmp_path / "reports", before=cursor, limit=limit)
                assert page["ok"] is True
                collected.extend(page["sessions"])
                if not page["has_more"]:
                    assert page["next_cursor"] is None
                    break
                cursor = page["next_cursor"]
            assert collected == full["sessions"], f"mismatch at limit={limit}"

        # Read page 1 (newest 2 sessions: 1 + 2 = 3 rows), then append a new run 4 min after the newest before page 2
        p1 = matches.match_list(con, tmp_path / "reports", limit=2)
        assert len(p1["sessions"]) == 2 and p1["has_more"] is True
        newest_day = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)
        _insert_run(con, newest_day + timedelta(minutes=59), newest_day + timedelta(minutes=85), "ready")
        _insert_game(con, 99, newest_day + timedelta(minutes=70), won=1)
        con.commit()

        rest, cursor = [], p1["next_cursor"]
        while cursor is not None:
            page = matches.match_list(con, tmp_path / "reports", before=cursor, limit=2)
            assert page["ok"] is True
            rest.extend(page["sessions"])
            cursor = page["next_cursor"]
        assert rest == full["sessions"][2:]  # zero split, skip or duplicate
    finally:
        con.close()
