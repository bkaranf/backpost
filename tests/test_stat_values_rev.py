"""Tests that backfill.run and backfill.recompute_metrics keep stat_values and meta.stat_values_rev in step."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from backpost import backfill, brand, config, db, leaks, logutil, progress, replay, stat_views, stats_store
from backpost.metrics import METRICS

OWNER = "Epic:me"
MATE = "Epic:m1"
OPP1 = "Epic:o1"
OPP2 = "Epic:o2"


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    stat_views._CACHE.clear()
    progress._CACHE.clear()
    logutil.reset()
    yield
    stat_views._CACHE.clear()
    progress._CACHE.clear()
    logutil.reset()


def _metrics(base: float, **overrides: float | None) -> dict[str, float | None]:
    vals: dict[str, float | None] = {m: float(base + i) for i, m in enumerate(METRICS)}
    vals.update(overrides)
    return vals


def _make_info(path: Path, guid: str, *, played_at: str = "2026-11-10 18-00-00",
               playlist_id: int = 11, owner: str = OWNER) -> replay.ReplayInfo:
    return replay.ReplayInfo(
        path=str(path),
        playlist_id=playlist_id,
        match_type="Online",
        team_size=2,
        date=played_at,
        total_seconds=310.0,
        team0_score=3,
        team1_score=1,
        players=[
            replay.Player(owner, "Player One", 0, False, 2, 4, 1, 1, 420),
            replay.Player(MATE, "Mate One", 0, False, 1, 2, 1, 1, 310),
            replay.Player(OPP1, "Opp One", 1, False, 1, 3, 2, 0, 290),
            replay.Player(OPP2, "Opp Two", 1, False, 0, 1, 1, 1, 210),
        ],
        match_guid=guid,
    )


def _setup_backfill_stubs(monkeypatch, infos: dict[str, replay.ReplayInfo],
                          metrics_by_name: dict[str, dict[str, float | None]]):
    monkeypatch.setattr(backfill, "load_info", lambda p: infos[Path(p).name])
    monkeypatch.setattr(backfill, "load_frames", lambda p: {"name": Path(p).name})
    monkeypatch.setattr(backfill, "compute_for", lambda frames, _me: dict(metrics_by_name[frames["name"]]))
    monkeypatch.setattr(backfill, "active_seconds", lambda _frames: 300.0)


def _insert_stored_game(con: sqlite3.Connection, path: Path, guid: str | None, *,
                        played_at: str = "2026-11-10 18:00:00", values: dict[str, float | None],
                        game_key: str | None = None, write_stats: bool = True) -> int:
    key = game_key if game_key is not None else (f"guid:{guid}|{OWNER}" if guid else None)
    row = {
        "path": str(path),
        "player_id": OWNER,
        "played_at": played_at,
        "playlist_id": 11,
        "team_size": 2,
        "duration_s": 310.0,
        "won": 1,
        "own_score": 3,
        "opp_score": 1,
        "active_seconds": 300.0,
        "match_guid": guid,
        "game_key": key,
        **values,
    }
    gid = db.insert_game(con, row)
    if write_stats:
        stats_store.write_game_metrics(con, gid, row)
    return gid


def test_backfill_run_writes_stat_values_bumps_rev_and_moves_stamp(tmp_path, monkeypatch):
    demos = tmp_path / "demos"
    demos.mkdir()
    r1 = demos / "g1.replay"
    r1.write_bytes(b"replay-1")
    guid1 = "A" * 32
    expected = _metrics(10.0, bcpm=412.5, goals=2.0)
    _setup_backfill_stubs(monkeypatch, {"g1.replay": _make_info(r1, guid1)}, {"g1.replay": expected})

    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    ro = db.connect_readonly(db_path)
    try:
        cfg = config.Config(player_ids=[OWNER], playlists=[11, 13])
        rev_before = db.stat_values_rev(con)
        stamp_before = stat_views._stamp(ro)
        prog_stamp_before = progress._stamp(ro, 11)
        assert rev_before == 0

        games, skipped, already = backfill.run(cfg, con, limit=10, folder=demos)
        assert (games, skipped, already) == (1, 0, 0)

        rev_after = db.stat_values_rev(con)
        assert rev_after > rev_before
        rows = stats_store.match_stats(con, guid1, source=stats_store.REPLAY_SOURCE)
        assert {r["stat_key"]: r["value"] for r in rows} == pytest.approx(expected)
        assert {(r["player"], r["is_owner"], r["source"]) for r in rows} == {(OWNER, 1, stats_store.REPLAY_SOURCE)}
        assert rows[0]["source_version"] == stats_store.replay_version()
        assert rows[0]["played_at"] and rows[0]["played_at"].endswith("+00:00")

        # Separate read-only connection sees the moved stamps
        stamp_after = stat_views._stamp(ro)
        prog_stamp_after = progress._stamp(ro, 11)
        assert stamp_after != stamp_before
        assert stamp_after[3] == rev_after
        assert prog_stamp_after != prog_stamp_before
        assert prog_stamp_after[2] == rev_after

        # Second run immediately after inserts nothing, rewrites nothing, leaves counter unchanged
        written_at_before = {r["stat_key"]: r["written_at"] for r in rows}
        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        try:
            games2, skipped2, already2 = backfill.run(cfg, con, limit=10, folder=demos)
        finally:
            con.set_trace_callback(None)
        assert (games2, skipped2, already2) == (0, 0, 1)
        assert db.stat_values_rev(con) == rev_after
        rows_after = stats_store.match_stats(con, guid1, source=stats_store.REPLAY_SOURCE)
        assert {r["stat_key"]: r["written_at"] for r in rows_after} == written_at_before
        assert not any("stat_values" in s and s.lstrip().upper().startswith(("INSERT", "DELETE", "UPDATE"))
                       for s in sqls), sqls
    finally:
        ro.close()
        con.close()


def test_backfill_run_inserting_no_game_leaves_rev_unchanged(tmp_path, monkeypatch):
    demos = tmp_path / "demos"
    demos.mkdir()
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        cfg = config.Config(player_ids=[OWNER], playlists=[11, 13])
        assert db.stat_values_rev(con) == 0

        # Empty folder
        assert backfill.run(cfg, con, limit=10, folder=demos) == (0, 0, 0)
        assert db.stat_values_rev(con) == 0

        # Non-qualifying replay (wrong playlist -> skipped)
        bad = demos / "skip.replay"
        bad.write_bytes(b"skip-me")
        _setup_backfill_stubs(
            monkeypatch,
            {"skip.replay": _make_info(bad, "B" * 32, playlist_id=99)},
            {"skip.replay": _metrics(5.0)},
        )
        assert backfill.run(cfg, con, limit=10, folder=demos) == (0, 1, 0)
        assert db.stat_values_rev(con) == 0
    finally:
        con.close()


def test_recompute_metrics_updates_replay_stats_and_moves_stamp(tmp_path, monkeypatch):
    new_version = int(backfill.METRICS_VERSION) + 1
    monkeypatch.setattr(backfill, "METRICS_VERSION", new_version)
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    ro = db.connect_readonly(db_path)
    try:
        r1 = tmp_path / "g1.replay"
        r1.write_bytes(b"x")
        guid1 = "1" * 32
        old_vals = _metrics(10.0, bcpm=350.0)
        new_vals = _metrics(10.0, bcpm=485.0)
        _insert_stored_game(con, r1, guid1, values=old_vals, write_stats=True)
        # Coexisting source must stay untouched
        stats_store.write_stats(con, guid1, [
            {"player": OWNER, "key": "core.score", "value": 420.0, "is_owner": True},
        ], "subtr", "v1")
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (backfill.METRICS_VERSION_KEY, str(new_version - 1)))
        con.commit()

        rev_before = db.stat_values_rev(con)
        stamp_before = stat_views._stamp(ro)
        prog_before = progress._stamp(ro, 11)

        monkeypatch.setattr(backfill, "load_frames", lambda p: {"path": str(p)})
        monkeypatch.setattr(backfill, "compute_for", lambda _f, _p: dict(new_vals))
        monkeypatch.setattr(leaks, "recompute", lambda _c, _b: None)

        assert backfill.recompute_metrics(con, {}) == 1
        rev_after = db.stat_values_rev(con)
        assert rev_after > rev_before

        replay_rows = stats_store.match_stats(con, guid1, source=stats_store.REPLAY_SOURCE)
        assert {r["stat_key"]: r["value"] for r in replay_rows} == pytest.approx(new_vals)
        assert replay_rows[0]["played_at"] and replay_rows[0]["played_at"].endswith("+00:00")
        subtr_rows = stats_store.match_stats(con, guid1, source="subtr")
        assert [(r["stat_key"], r["value"]) for r in subtr_rows] == [("core.score", 420.0)]

        # Stamp differs solely via meta.stat_values_rev (games non-metric columns did not change)
        stamp_after = stat_views._stamp(ro)
        prog_after = progress._stamp(ro, 11)
        assert stamp_after != stamp_before
        assert stamp_after[2] == stamp_before[2]  # games stamp tuple unchanged; rev moved it
        assert stamp_after[3] == rev_after
        assert prog_after != prog_before
        assert prog_after[2] == rev_after

        # Second run immediately after returns None, rewrites nothing, leaves rev unchanged
        written_at_before = {r["stat_key"]: r["written_at"] for r in replay_rows}
        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        try:
            assert backfill.recompute_metrics(con, {}) is None
        finally:
            con.set_trace_callback(None)
        assert db.stat_values_rev(con) == rev_after
        replay_rows2 = stats_store.match_stats(con, guid1, source=stats_store.REPLAY_SOURCE)
        assert {r["stat_key"]: r["written_at"] for r in replay_rows2} == written_at_before
        assert not any(s.lstrip().upper().startswith(("INSERT", "DELETE", "UPDATE")) for s in sqls), sqls
    finally:
        ro.close()
        con.close()


def test_recompute_metrics_unchanged_rewrites_nothing_and_keeps_rev(tmp_path, monkeypatch):
    new_version = int(backfill.METRICS_VERSION) + 1
    monkeypatch.setattr(backfill, "METRICS_VERSION", new_version)
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        r1 = tmp_path / "same.replay"
        r1.write_bytes(b"x")
        guid1 = "2" * 32
        same_vals = _metrics(20.0, bcpm=390.0)
        _insert_stored_game(con, r1, guid1, values=same_vals, write_stats=True)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (backfill.METRICS_VERSION_KEY, str(new_version - 1)))
        con.commit()

        rev_before = db.stat_values_rev(con)
        stamp_before = stat_views._stamp(con)
        written_before = {
            r["stat_key"]: r["written_at"]
            for r in stats_store.match_stats(con, guid1, source=stats_store.REPLAY_SOURCE)
        }

        monkeypatch.setattr(backfill, "load_frames", lambda p: {"path": str(p)})
        monkeypatch.setattr(backfill, "compute_for", lambda _f, _p: dict(same_vals))
        monkeypatch.setattr(leaks, "recompute", lambda _c, _b: None)

        sqls: list[str] = []
        con.set_trace_callback(sqls.append)
        try:
            assert backfill.recompute_metrics(con, {}) == 0
        finally:
            con.set_trace_callback(None)

        assert db.stat_values_rev(con) == rev_before
        assert stat_views._stamp(con) == stamp_before
        written_after = {
            r["stat_key"]: r["written_at"]
            for r in stats_store.match_stats(con, guid1, source=stats_store.REPLAY_SOURCE)
        }
        assert written_after == written_before
        assert not any("UPDATE games" in s for s in sqls), sqls
        assert not any("stat_values" in s and s.lstrip().upper().startswith(("INSERT", "DELETE", "UPDATE"))
                       for s in sqls), sqls
    finally:
        con.close()


def test_recompute_metrics_fills_missing_replay_stats_even_when_games_match(tmp_path, monkeypatch):
    new_version = int(backfill.METRICS_VERSION) + 1
    monkeypatch.setattr(backfill, "METRICS_VERSION", new_version)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        r1 = tmp_path / "legacy.replay"
        r1.write_bytes(b"x")
        guid1 = "3" * 32
        vals = _metrics(30.0, bcpm=405.0)
        # Simulates a legacy game stored in games without stat_values replay rows
        _insert_stored_game(con, r1, guid1, values=vals, write_stats=False)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (backfill.METRICS_VERSION_KEY, str(new_version - 1)))
        con.commit()
        assert db.stat_values_rev(con) == 0

        monkeypatch.setattr(backfill, "load_frames", lambda p: {"path": str(p)})
        monkeypatch.setattr(backfill, "compute_for", lambda _f, _p: dict(vals))
        monkeypatch.setattr(leaks, "recompute", lambda _c, _b: None)

        assert backfill.recompute_metrics(con, {}) == 1
        assert db.stat_values_rev(con) == 1
        rows = stats_store.match_stats(con, guid1, source=stats_store.REPLAY_SOURCE)
        assert {r["stat_key"]: r["value"] for r in rows} == pytest.approx(vals)
    finally:
        con.close()


def test_recompute_metrics_clears_stale_rows_when_all_metrics_become_none(tmp_path, monkeypatch):
    new_version = int(backfill.METRICS_VERSION) + 1
    monkeypatch.setattr(backfill, "METRICS_VERSION", new_version)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        r1 = tmp_path / "cleared.replay"
        r1.write_bytes(b"x")
        guid1 = "4" * 32
        _insert_stored_game(con, r1, guid1, values=_metrics(10.0), write_stats=True)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (backfill.METRICS_VERSION_KEY, str(new_version - 1)))
        con.commit()
        rev_before = db.stat_values_rev(con)

        monkeypatch.setattr(backfill, "load_frames", lambda p: {"path": str(p)})
        monkeypatch.setattr(backfill, "compute_for", lambda _f, _p: {m: None for m in METRICS})
        monkeypatch.setattr(leaks, "recompute", lambda _c, _b: None)

        assert backfill.recompute_metrics(con, {}) == 1
        assert stats_store.match_stats(con, guid1, source=stats_store.REPLAY_SOURCE) == []
        assert db.stat_values_rev(con) == rev_before + 1
    finally:
        con.close()


def test_backfill_run_stat_write_fault_keeps_the_game_without_rows_or_bump(tmp_path, monkeypatch, capsys):
    demos = tmp_path / "demos"
    demos.mkdir()
    r1, r2, r3 = demos / "g1.replay", demos / "g2.replay", demos / "g3.replay"
    for i, r in enumerate((r1, r2, r3)):
        r.write_bytes(f"replay-{i}".encode("ascii"))
    # newest_replays orders by mtime desc: g1 first, g2 second (faults), g3 third
    os.utime(r1, (3_000_000, 3_000_000))
    os.utime(r2, (2_000_000, 2_000_000))
    os.utime(r3, (1_000_000, 1_000_000))
    guid1, guid2, guid3 = "A" * 32, "B" * 32, "C" * 32
    m1 = _metrics(10.0, bcpm=401.0)
    # Real StatValueError inside write_stats (non-finite float) for g2
    m2 = _metrics(20.0, bcpm=float("nan"))
    m3 = _metrics(30.0, bcpm=403.0)
    _setup_backfill_stubs(
        monkeypatch,
        {
            "g1.replay": _make_info(r1, guid1, played_at="2026-11-10 18-00-00"),
            "g2.replay": _make_info(r2, guid2, played_at="2026-11-10 18-10-00"),
            "g3.replay": _make_info(r3, guid3, played_at="2026-11-10 18-20-00"),
        },
        {"g1.replay": m1, "g2.replay": m2, "g3.replay": m3},
    )
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        cfg = config.Config(player_ids=[OWNER], playlists=[11, 13])
        capsys.readouterr()
        games, skipped, already = backfill.run(cfg, con, limit=10, folder=demos)
        out = capsys.readouterr().out

        assert (games, skipped, already) == (3, 0, 0)
        # g1 and g3 committed with replay stats and one bump each; g2 is stored and marked, with no stat row, no bump
        stored_guids = [r[0] for r in con.execute("SELECT match_guid FROM games ORDER BY id").fetchall()]
        assert stored_guids == [guid1, guid2, guid3]
        assert con.execute("SELECT status FROM replays WHERE path = ?", (str(r2),)).fetchone() == ("game",)
        assert stats_store.match_stats(con, guid2, source=stats_store.REPLAY_SOURCE) == []
        assert {r["stat_key"]: r["value"] for r in stats_store.match_stats(
            con, guid1, source=stats_store.REPLAY_SOURCE)} == pytest.approx(m1)
        assert {r["stat_key"]: r["value"] for r in stats_store.match_stats(
            con, guid3, source=stats_store.REPLAY_SOURCE)} == pytest.approx(m3)
        assert db.stat_values_rev(con) == 2
        assert "backfill: warning stat values g2.replay: StatValueError:" in out
    finally:
        con.close()


def test_recompute_metrics_mid_pass_fault_rolls_back_failing_game_and_continues(tmp_path, monkeypatch, capsys):
    new_version = int(backfill.METRICS_VERSION) + 1
    monkeypatch.setattr(backfill, "METRICS_VERSION", new_version)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        paths, guids = [], []
        for i in range(3):
            p = tmp_path / f"g{i}.replay"
            p.write_bytes(b"x")
            g = f"{i + 5:X}" * 32
            paths.append(p)
            guids.append(g)
            _insert_stored_game(con, p, g, values=_metrics(10.0, bcpm=300.0 + i), write_stats=True)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (backfill.METRICS_VERSION_KEY, str(new_version - 1)))
        con.commit()
        rev_before = db.stat_values_rev(con)

        monkeypatch.setattr(backfill, "load_frames", lambda p: {"name": Path(p).name})
        monkeypatch.setattr(backfill, "compute_for", lambda frames, _p: _metrics(50.0, bcpm=500.0))
        monkeypatch.setattr(leaks, "recompute", lambda _c, _b: None)

        real_write = stats_store.write_game_metrics

        def flaky_write(c, game_id, game):
            if game_id == 2:
                raise sqlite3.OperationalError("injected stat write error")
            return real_write(c, game_id, game)

        monkeypatch.setattr(stats_store, "write_game_metrics", flaky_write)
        capsys.readouterr()
        assert backfill.recompute_metrics(con, {}) == 2
        out = capsys.readouterr().out

        # g0 and g2 updated in both games and stat_values (+2 bumps); g1 rolled back to old games + old stat_values
        bcpms = [r[0] for r in con.execute("SELECT bcpm FROM games ORDER BY id").fetchall()]
        assert bcpms == pytest.approx([500.0, 301.0, 500.0])
        stat_bcpms = [
            next(r["value"] for r in stats_store.match_stats(con, g, source=stats_store.REPLAY_SOURCE)
                 if r["stat_key"] == "bcpm")
            for g in guids
        ]
        assert stat_bcpms == pytest.approx([500.0, 301.0, 500.0])
        assert db.stat_values_rev(con) == rev_before + 2
        assert "backfill: warning stat values g1.replay: OperationalError: injected stat write error" in out
    finally:
        con.close()


def _stale_version(con: sqlite3.Connection, monkeypatch) -> None:
    new_version = int(backfill.METRICS_VERSION) + 1
    monkeypatch.setattr(backfill, "METRICS_VERSION", new_version)
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (backfill.METRICS_VERSION_KEY, str(new_version - 1)))
    con.commit()


def test_recompute_metrics_database_fault_in_the_games_update_is_raised(tmp_path, monkeypatch):
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        r1 = tmp_path / "a.replay"
        r1.write_bytes(b"a")
        g1 = "6" * 32
        _insert_stored_game(con, r1, g1, values=_metrics(10.0, bcpm=310.0))
        _stale_version(con, monkeypatch)
        rev_before = db.stat_values_rev(con)
        monkeypatch.setattr(backfill, "load_frames", lambda p: {})
        monkeypatch.setattr(backfill, "compute_for", lambda _f, _p: _metrics(40.0, bcpm=450.0))

        def locked(*_args):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(db, "update_game_metrics", locked)
        with pytest.raises(sqlite3.OperationalError):
            backfill.recompute_metrics(con, {})
        assert not con.in_transaction
        assert con.execute("SELECT bcpm FROM games").fetchone()[0] == pytest.approx(310.0)
        assert db.stat_values_rev(con) == rev_before
        # the version is not stored, so the next start tries the game again
        assert con.execute("SELECT value FROM meta WHERE key = ?",
                           (backfill.METRICS_VERSION_KEY,)).fetchone()[0] != str(backfill.METRICS_VERSION)
    finally:
        con.close()


def test_backfill_run_database_fault_in_the_mark_is_raised_and_stores_nothing(tmp_path, monkeypatch):
    demos = tmp_path / "demos"
    demos.mkdir()
    r1 = demos / "g1.replay"
    r1.write_bytes(b"replay-1")
    guid1 = "7" * 32
    _setup_backfill_stubs(monkeypatch, {"g1.replay": _make_info(r1, guid1)}, {"g1.replay": _metrics(10.0)})
    real_mark = db.mark_replay

    def mark(c, path, status, *args):
        if status == "game":
            raise sqlite3.OperationalError("database is locked")
        return real_mark(c, path, status, *args)

    monkeypatch.setattr(db, "mark_replay", mark)
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        with pytest.raises(sqlite3.OperationalError):
            backfill.run(config.Config(player_ids=[OWNER], playlists=[11, 13]), con, limit=10, folder=demos)
        assert not con.in_transaction
        assert con.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0
        assert stats_store.match_stats(con, guid1) == []
        assert db.stat_values_rev(con) == 0
    finally:
        con.close()


def test_a_reader_sees_old_rows_and_counter_until_the_game_commits(tmp_path, monkeypatch):
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    ro = db.connect_readonly(db_path)
    try:
        r1 = tmp_path / "a.replay"
        r1.write_bytes(b"a")
        g1 = "8" * 32
        _insert_stored_game(con, r1, g1, values=_metrics(10.0, bcpm=310.0))
        _stale_version(con, monkeypatch)
        rev_before = db.stat_values_rev(con)
        monkeypatch.setattr(backfill, "load_frames", lambda p: {})
        monkeypatch.setattr(backfill, "compute_for", lambda _f, _p: _metrics(40.0, bcpm=450.0))
        monkeypatch.setattr(leaks, "recompute", lambda _c, _b: None)
        real_write = stats_store.write_game_metrics
        seen = []

        def write_and_read(c, game_id, game):
            written = real_write(c, game_id, game)
            bcpm = next(r["value"] for r in stats_store.match_stats(ro, g1, source=stats_store.REPLAY_SOURCE)
                        if r["stat_key"] == "bcpm")
            seen.append((db.stat_values_rev(ro), bcpm))
            return written

        monkeypatch.setattr(stats_store, "write_game_metrics", write_and_read)
        assert backfill.recompute_metrics(con, {}) == 1
        after = next(r["value"] for r in stats_store.match_stats(ro, g1, source=stats_store.REPLAY_SOURCE)
                     if r["stat_key"] == "bcpm")
        assert seen == [(rev_before, pytest.approx(310.0))]
        assert (db.stat_values_rev(ro), after) == (rev_before + 1, pytest.approx(450.0))
    finally:
        ro.close()
        con.close()


def test_mid_transaction_abort_leaves_no_unbumped_rows(tmp_path, monkeypatch):
    new_version = int(backfill.METRICS_VERSION) + 1
    monkeypatch.setattr(backfill, "METRICS_VERSION", new_version)
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        r1, r2 = tmp_path / "a.replay", tmp_path / "b.replay"
        r1.write_bytes(b"a")
        r2.write_bytes(b"b")
        g1, g2 = "D" * 32, "E" * 32
        _insert_stored_game(con, r1, g1, values=_metrics(10.0, bcpm=310.0), write_stats=True)
        _insert_stored_game(con, r2, g2, values=_metrics(10.0, bcpm=320.0), write_stats=True)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (backfill.METRICS_VERSION_KEY, str(new_version - 1)))
        con.commit()
        rev_before = db.stat_values_rev(con)

        monkeypatch.setattr(backfill, "load_frames", lambda p: {"name": Path(p).name})
        monkeypatch.setattr(backfill, "compute_for", lambda _f, _p: _metrics(40.0, bcpm=450.0))
        monkeypatch.setattr(leaks, "recompute", lambda _c, _b: None)

        real_write = stats_store.write_game_metrics

        def abort_on_second(c, game_id, game):
            written = real_write(c, game_id, game)
            if game_id == 2:
                raise KeyboardInterrupt("stop mid-transaction")
            return written

        monkeypatch.setattr(stats_store, "write_game_metrics", abort_on_second)
        with pytest.raises(KeyboardInterrupt):
            backfill.recompute_metrics(con, {})
        assert not con.in_transaction

        # Game 1 committed cleanly (+1 bump); game 2 rolled back completely (no new rows, no bump)
        bcpms = [r[0] for r in con.execute("SELECT bcpm FROM games ORDER BY id").fetchall()]
        assert bcpms == pytest.approx([450.0, 320.0])
        s1 = next(r["value"] for r in stats_store.match_stats(con, g1, source=stats_store.REPLAY_SOURCE)
                  if r["stat_key"] == "bcpm")
        s2 = next(r["value"] for r in stats_store.match_stats(con, g2, source=stats_store.REPLAY_SOURCE)
                  if r["stat_key"] == "bcpm")
        assert (s1, s2) == pytest.approx((450.0, 320.0))
        assert db.stat_values_rev(con) == rev_before + 1

        # Next start resumes from game 2 and completes cleanly
        monkeypatch.setattr(stats_store, "write_game_metrics", real_write)
        assert backfill.recompute_metrics(con, {}) == 1
        assert db.stat_values_rev(con) == rev_before + 2
        s2_after = next(r["value"] for r in stats_store.match_stats(con, g2, source=stats_store.REPLAY_SOURCE)
                        if r["stat_key"] == "bcpm")
        assert s2_after == pytest.approx(450.0)
    finally:
        con.close()
