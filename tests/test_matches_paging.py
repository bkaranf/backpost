"""Paged Matches reads (backpost/matches.py match_list and backpost/app.py Api.matches).

Verifies value-for-value equality between walking pages to the end and the unpaged read, whole-session
boundaries, cursor end, bounded highlight/SQL work on page 1, and empty/malformed cursor handling."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backpost import app, brand, db, highlights, matches, site_stats, stat_list, stats_store
from backpost.metrics import METRICS


def _add_game(con, when_utc: datetime, idx: int, *, playlist: int = 13, won: int = 1,
              length_s: int | None = 300, stats: dict[str, float] | None = None) -> int:
    row = {m: 1.0 for m in METRICS}
    guid = f"{idx:08X}AA0040008000000000000001"
    row.update(
        path=f"p-{idx}.replay",
        player_id="Epic:me",
        played_at=when_utc.strftime("%Y-%m-%d %H-%M-%S"),
        playlist_id=playlist,
        team_size=3 if playlist == 13 else (2 if playlist == 11 else 1),
        duration_s=300.0,
        won=won,
        own_score=3 if won else 1,
        opp_score=1 if won else 3,
        active_seconds=290.0,
        match_guid=guid,
        game_key=f"guid:{guid}|Epic:me#{idx}",
    )
    gid = db.insert_game(con, row)
    if length_s is not None:
        con.execute("UPDATE games SET length_s = ? WHERE id = ?", (length_s, gid))
    if stats:
        rows = [{"player": "Epic:me", "is_owner": True, "key": key, "value": float(val)} for key, val in stats.items()]
        rows.append({"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0})
        stats_store.write_stats(con, guid, rows, site_stats.SOURCE, "1", played_at=when_utc.isoformat())
    return gid


def _seed_mixed_history(con) -> None:
    """Five sessions + one loose day group: includes same-day sessions, live-only, lost, and stat highlights."""
    base = datetime(2026, 11, 10, 18, 0, tzinfo=timezone.utc)
    gid_n = 1
    # 3 earlier sessions on separate days (3 games each, with stat_values so highlights have real own history)
    for day_off in (0, 2, 4):
        s_start = base + timedelta(days=day_off)
        con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
            ((s_start - timedelta(minutes=5)).isoformat(), (s_start + timedelta(minutes=45)).isoformat(),
             (s_start - timedelta(minutes=5)).isoformat()),
        )
        for g in range(3):
            _add_game(
                con, s_start + timedelta(minutes=10 * (g + 1)), gid_n,
                playlist=13 if day_off != 2 else 11, won=(gid_n % 2),
                stats={"boost.amount_stolen": 400.0 + gid_n * 35.0, "movement.count_powerslide": 40.0 + g * 8.0},
            )
            gid_n += 1
    # Loose day group outside any run
    loose_at = base + timedelta(days=5, hours=1)
    _add_game(
        con, loose_at, gid_n, playlist=13, won=1, length_s=None,
        stats={"boost.amount_stolen": 750.0, "movement.count_powerslide": 62.0},
    )
    gid_n += 1
    # Two sessions on the same day, same part of day (must both get 'from HH:MM' labels)
    same_day = base + timedelta(days=6)
    for off_min in (0, 30):
        s_start = same_day + timedelta(minutes=off_min)
        con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
            ((s_start - timedelta(minutes=5)).isoformat(), (s_start + timedelta(minutes=22)).isoformat(),
             (s_start - timedelta(minutes=5)).isoformat()),
        )
        for g in range(2):
            _add_game(
                con, s_start + timedelta(minutes=6 * (g + 1)), gid_n, playlist=13, won=1 - g,
                stats={"boost.amount_stolen": 900.0 + gid_n * 20.0, "movement.count_powerslide": 30.0 + g * 15.0},
            )
            gid_n += 1
    # Add a live-only match and a lost match in the newest session
    newest_start = same_day + timedelta(minutes=30)
    db.insert_match(
        con, "LIVE0001000040008000000000000001", (newest_start + timedelta(minutes=18)).isoformat(),
        "3v3", 13, 2, 1, 1, "win", "avg_speed",
    )
    con.execute(
        "INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome, end_reason) "
        "VALUES (?, ?, '3v3', 13, 0, 1, NULL, 'abandoned', 'game_exited')",
        ("LOST0001000040008000000000000001", (newest_start + timedelta(minutes=20)).isoformat()),
    )
    con.commit()


@pytest.mark.parametrize("page_size", [1, 3, 5, 10, 50])
def test_paged_walk_equals_unpaged_read_value_for_value(tmp_path, monkeypatch, page_size):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    reports.mkdir()
    _seed_mixed_history(con)

    unpaged = matches.match_list(con, reports)
    assert unpaged["has_more"] is False
    assert unpaged["next_cursor"] is None

    walked_sessions = []
    pages = 0
    cursor = None
    first_page = None
    while True:
        page = matches.match_list(con, reports, before=cursor, limit=page_size)
        pages += 1
        assert pages <= 20, "cursor walk did not terminate"
        if first_page is None:
            first_page = page
        walked_sessions.extend(page["sessions"])
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        assert isinstance(page["next_cursor"], str) and page["next_cursor"]
        cursor = page["next_cursor"]
    con.close()

    assert walked_sessions == unpaged["sessions"]
    assert first_page["summaries"] == unpaged["summaries"]
    assert first_page["summary"] == unpaged["summary"]
    assert first_page.get("bands") == unpaged.get("bands")


def test_session_is_never_split_over_two_pages(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    reports.mkdir()
    base = datetime(2026, 11, 15, 18, 0, tzinfo=timezone.utc)
    # Two sessions, 6 games each; request limit=2 -> page 1 must hold all 6 rows of session 2
    gid = 1
    for day in (0, 2):
        s_start = base + timedelta(days=day)
        con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
            ((s_start - timedelta(minutes=5)).isoformat(), (s_start + timedelta(minutes=70)).isoformat(),
             (s_start - timedelta(minutes=5)).isoformat()),
        )
        for g in range(6):
            _add_game(con, s_start + timedelta(minutes=10 * (g + 1)), gid)
            gid += 1
    con.commit()

    p1 = matches.match_list(con, reports, limit=2)
    assert len(p1["sessions"]) == 1
    assert len(p1["sessions"][0]["rows"]) == 6
    assert p1["has_more"] is True
    assert p1["next_cursor"] is not None

    p2 = matches.match_list(con, reports, before=p1["next_cursor"], limit=2)
    assert len(p2["sessions"]) == 1
    assert len(p2["sessions"][0]["rows"]) == 6
    assert p2["has_more"] is False
    assert p2["next_cursor"] is None
    con.close()


def test_first_page_does_not_read_or_compute_older_session_highlights(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    reports.mkdir()
    base = datetime(2026, 9, 1, 18, 0, tzinfo=timezone.utc)
    # 12 sessions x 4 games = 48 games total (well past OWN_GAMES=20 baseline window)
    gid = 1
    for s_idx in range(12):
        s_start = base + timedelta(days=s_idx * 2)
        con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
            ((s_start - timedelta(minutes=5)).isoformat(), (s_start + timedelta(minutes=50)).isoformat(),
             (s_start - timedelta(minutes=5)).isoformat()),
        )
        for g in range(4):
            _add_game(
                con, s_start + timedelta(minutes=10 * (g + 1)), gid, playlist=13, won=(gid % 2),
                stats={"boost.amount_stolen": 400.0 + gid * 10.0},
            )
            gid += 1
    con.commit()

    hl_gids: list[int] = []
    real_mh = highlights.match_highlights

    def spy_mh(c, game, *args, **kwargs):
        hl_gids.append(int(game["id"]))
        return real_mh(c, game, *args, **kwargs)

    read_keys: list[str] = []
    real_reads = stat_list.owner_aligned_reads

    def spy_reads(c, keys):
        read_keys.extend(keys)
        return real_reads(c, keys)

    monkeypatch.setattr(highlights, "match_highlights", spy_mh)
    monkeypatch.setattr(stat_list, "owner_aligned_reads", spy_reads)

    sqls: list[str] = []
    con.set_trace_callback(sqls.append)
    p1 = matches.match_list(con, reports, limit=4)
    con.set_trace_callback(None)
    con.close()

    page_gids = [r["game_id"] for s in p1["sessions"] for r in s["rows"]]
    assert len(page_gids) == 4
    assert sorted(hl_gids) == sorted(page_gids), "match_highlights ran for games outside page 1"
    # Stat rows read should be at most page (4) + OWN_GAMES (20) = 24 unique keys, never all 48
    assert len(set(read_keys)) <= len(page_gids) + highlights.OWN_GAMES
    full_star = [s for s in sqls if "SELECT * FROM games" in s and "WHERE id IN" not in s]
    assert full_star == [], f"unexpected full SELECT * FROM games: {full_star}"


def test_empty_and_malformed_cursor_and_api_passthrough(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    reports = tmp_path / "reports"
    reports.mkdir()
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("player_ids: []\n", encoding="utf-8")

    # Missing database
    api = app.Api(SimpleNamespace(), reports, cfg_path)
    empty_ans = api.matches()
    assert empty_ans["ok"] is True
    assert empty_ans["sessions"] == []
    assert empty_ans["has_more"] is False
    assert empty_ans["next_cursor"] is None

    # Populate DB and test malformed cursors + Api.matches(before, limit)
    con = db.connect(tmp_path / brand.DB_NAME)
    _seed_mixed_history(con)
    for bad_cursor in (
        "not-a-timestamp", "", -1, "-1", "1960-01-01T00:00:00+00:00",
        "2099-01-01T00:00:00+00:00", "9999-01-01T00:00:00+00:00",
        "2026-02-30T12:00:00", float("nan"), float("inf"), True,
    ):
        ans = matches.match_list(con, reports, before=bad_cursor, limit=5)
        assert ans["ok"] is False and ans.get("error"), (bad_cursor, ans)
    for bad_limit in (0, -3):
        ans = matches.match_list(con, reports, limit=bad_limit)
        assert ans["ok"] is False and ans.get("error"), (bad_limit, ans)
    con.close()

    # Api.matches: None / blank returns first page; bad cursors return error and never raise
    first_null = api.matches(before=None, limit=3)
    first_blank = api.matches(before="  ", limit=3)
    assert first_null["ok"] is True and first_null["sessions"] == first_blank["sessions"]
    for bad_cursor in ("not-a-timestamp", -1, "-1", "2099-01-01T00:00:00+00:00", "9999-01-01T00:00:00+00:00"):
        err = api.matches(before=bad_cursor, limit=3)
        assert err["ok"] is False and err.get("error"), (bad_cursor, err)

    p1 = api.matches(limit=3)
    assert p1["ok"] is True and p1["has_more"] is True and p1["next_cursor"]
    p2 = api.matches(before=p1["next_cursor"], limit=3)
    assert p2["ok"] is True and len(p2["sessions"]) >= 1
    assert {r["game_id"] for s in p1["sessions"] for r in s["rows"] if r["game_id"]}.isdisjoint(
        {r["game_id"] for s in p2["sessions"] for r in s["rows"] if r["game_id"]}
    )
    # Invalid limit falls back cleanly to default page size
    fallback = api.matches(limit="bad")
    assert fallback["ok"] is True and len(fallback["sessions"]) >= 1


def test_awkward_histories_touching_equal_timestamps_edges_and_exact_pages(tmp_path, monkeypatch):
    """Walk paged reads to the end on awkward data and verify value-for-value equality with the unpaged read:
    empty history, exact 1 page, exact N pages, 1-match session, touching runs, equal-timestamp sessions on a
    page edge (broken by second cursor key), and lost / live-only matches on a page edge."""
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    reports = tmp_path / "reports"
    reports.mkdir()

    def walk(con, page_size):
        out, cursor, pages = [], None, 0
        while True:
            page = matches.match_list(con, reports, before=cursor, limit=page_size)
            assert page["ok"] is True, page
            pages += 1
            assert pages <= 20
            out.extend(page["sessions"])
            if not page["has_more"]:
                assert page["next_cursor"] is None
                return out, pages
            assert isinstance(page["next_cursor"], str) and page["next_cursor"]
            cursor = page["next_cursor"]

    # 1. Empty history (with DB)
    con = db.connect(tmp_path / "empty.db")
    unpaged = matches.match_list(con, reports)
    walked, pages = walk(con, 5)
    assert walked == unpaged["sessions"] == [] and pages == 1
    con.close()

    # 2. Awkward history: touching runs, equal-start runs, 1-match session, live-only & lost edge sessions
    con = db.connect(tmp_path / "awkward.db")
    base = datetime(2026, 11, 1, 18, 0, tzinfo=timezone.utc)
    # Two sessions with the EXACT same start timestamp: a loose day group + a run starting at the exact same instant
    # Wait: put two separate runs with equal start (e.g. a 1-match lost session and a 1-match live session,
    # or two runs whose first games share played_at - duration_s)
    t0 = base
    # Loose day group with 1 game at t0 + 5m (duration 300s -> start = t0)
    _add_game(con, t0 + timedelta(minutes=5), 1, playlist=13, won=1)
    # Run 1 starting at t0 + 10m (one live-only match at t0 + 10m -> start = t0 + 10m)
    r1_start = t0 + timedelta(minutes=10)
    r1_end = t0 + timedelta(minutes=20)
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
        (r1_start.isoformat(), r1_end.isoformat(), r1_start.isoformat()),
    )
    db.insert_match(con, "LIVEEDGE000040008000000000000001", r1_start.isoformat(), "3v3", 13, 2, 1, 1, "win", "avg")
    # Run 2 touching Run 1 in time (starts exactly at r1_end, holds a single lost match on a page edge)
    r2_end = r1_end + timedelta(minutes=10)
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
        (r1_end.isoformat(), r2_end.isoformat(), r1_end.isoformat()),
    )
    con.execute(
        "INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome, end_reason) "
        "VALUES (?, ?, '3v3', 13, 0, 2, NULL, 'abandoned', 'owner_left')",
        ("LOSTEDGE000040008000000000000001", (r1_end + timedelta(minutes=5)).isoformat()),
    )
    # Two runs on a later day with IDENTICAL start timestamps (t_tie): one via live-only, one via game
    t_tie = base + timedelta(days=2)
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
        (t_tie.isoformat(), (t_tie + timedelta(minutes=10)).isoformat(), t_tie.isoformat()),
    )
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
        (t_tie.isoformat(), (t_tie + timedelta(minutes=12)).isoformat(), t_tie.isoformat()),
    )
    # Put one game in loose day on t_tie (outside runs: before t_tie, wait: at t_tie - 5m + 5m? Use t_tie + 5m
    # for run and a loose game on t_tie - 1s with duration 0 -> distinct; for exact same start timestamp:
    # Run A has game at t_tie + 5m with duration 300s (start = t_tie), AND a loose game at t_tie + 20m with duration
    # 1200s (start = t_tie) outside every run!)
    _add_game(con, t_tie + timedelta(minutes=5), 2, playlist=13, won=1)
    row_loose = {m: 1.0 for m in METRICS}
    row_loose.update(
        path="p-tie.replay", player_id="Epic:me",
        played_at=(t_tie + timedelta(minutes=20)).strftime("%Y-%m-%d %H-%M-%S"),
        playlist_id=13, team_size=3, duration_s=1200.0, won=0, own_score=1, opp_score=2,
        active_seconds=290.0, match_guid="00000003AA0040008000000000000001", game_key="guid:tie|Epic:me#3",
    )
    db.insert_game(con, row_loose)
    # 1-match session on day 4 (exact N pages when limit=1)
    d4 = base + timedelta(days=4)
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
        ((d4 - timedelta(minutes=2)).isoformat(), (d4 + timedelta(minutes=10)).isoformat(), d4.isoformat()),
    )
    _add_game(con, d4 + timedelta(minutes=5), 4, playlist=11, won=1)
    con.commit()

    unpaged = matches.match_list(con, reports)
    # Every run is its own session (including touching Run 1 and Run 2): 6 sessions across 6 rows
    assert len(unpaged["sessions"]) == 6
    # Walking with limit=1 must return 6 separate pages (each 1-row session on its own page; t_tie split by second key)
    walked1, pages1 = walk(con, 1)
    assert walked1 == unpaged["sessions"]
    assert pages1 == 6, f"expected 6 pages (ties broken by second key), got {pages1}"
    # Exact 1 page (limit == total rows)
    walked_exact, pages_exact = walk(con, 6)
    assert walked_exact == unpaged["sessions"] and pages_exact == 1
    # Exact N=3 pages (2 rows per page)
    walked_n, pages_n = walk(con, 2)
    assert walked_n == unpaged["sessions"] and pages_n == 3
    con.close()


def test_cursor_stable_when_new_match_or_new_session_arrives_between_pages(tmp_path, monkeypatch):
    """When a new match is stored between page 1 and page 2 (either growing the newest session or starting a
    new session), page 2 with page 1's cursor splits, skips and duplicates zero sessions."""
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    con = db.connect(tmp_path / "backpost.db")
    reports = tmp_path / "reports"
    reports.mkdir()
    base = datetime(2026, 11, 1, 18, 0, tzinfo=timezone.utc)
    gid = 1
    for s_idx in range(4):
        s_start = base + timedelta(days=s_idx * 2)
        con.execute(
            "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
            ((s_start - timedelta(minutes=5)).isoformat(),
             None if s_idx == 3 else (s_start + timedelta(minutes=30)).isoformat(),
             (s_start - timedelta(minutes=5)).isoformat()),
        )
        for g in range(2):
            _add_game(con, s_start + timedelta(minutes=10 * (g + 1)), gid)
            gid += 1
    con.commit()

    # Read page 1 (sessions 3 and 2)
    p1 = matches.match_list(con, reports, limit=3)
    assert len(p1["sessions"]) == 2 and p1["has_more"] is True
    p1_gids = [r["game_id"] for s in p1["sessions"] for r in s["rows"]]

    # Case A: newest session (session 3) grows by one new match before page 2 is read
    newest_start = base + timedelta(days=6)
    _add_game(con, newest_start + timedelta(minutes=30), gid)
    gid += 1
    con.commit()
    p2_a = matches.match_list(con, reports, before=p1["next_cursor"], limit=3)
    p2_a_gids = [r["game_id"] for s in p2_a["sessions"] for r in s["rows"]]
    assert p2_a["has_more"] is False
    assert set(p1_gids).isdisjoint(p2_a_gids)
    assert sorted(p1_gids + p2_a_gids) == list(range(1, 9))

    # Case B: a brand-new session (session 4) starts before page 2 is read
    s4_start = base + timedelta(days=8)
    con.execute(
        "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, 'ready', ?)",
        ((s4_start - timedelta(minutes=5)).isoformat(), (s4_start + timedelta(minutes=25)).isoformat(),
         (s4_start - timedelta(minutes=5)).isoformat()),
    )
    _add_game(con, s4_start + timedelta(minutes=10), gid)
    con.commit()
    p2_b = matches.match_list(con, reports, before=p1["next_cursor"], limit=3)
    assert p2_b["sessions"] == p2_a["sessions"]
    assert p2_b["has_more"] is False
    con.close()
