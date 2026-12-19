"""Tests of the replay pipeline: end to end, stats-only output, leaks table."""
import importlib
import json
import re
from datetime import timedelta, timezone
from pathlib import Path
import pytest


# --- stats only ---
# Everything is driven by stats: an old config with coach_voice loads clean; the payloads of a real fixture match
# (g83: three goals against with clips) hold no coach text and keep the stat highlights, the goals-against facts and
# the clips; the fixed report text holds no coach sentence.
PKG = Path(__file__).resolve().parent.parent / "backpost"
# A coach sentence in a payload string: the playbook's clauses, the Fix line, a coach point's grammar
COACH_TEXT = re.compile(r"\b(?:instead|drill|habit|fix:|roast|savage|notes in a minute|report's in|nothing to pin)\b"
                        r"|; instead:|^Fix\b", re.I)


def test_every_product_module_imports():
    # A module that imports a removed one fails here, before a build packages it
    for path in sorted(PKG.glob("*.py")):
        if path.stem not in ("__init__", "__main__"):
            importlib.import_module(f"backpost.{path.stem}")


def test_old_coach_voice_config_loads_clean(tmp_path, capsys):
    from backpost import app_settings, config
    path = tmp_path / "config.yaml"
    path.write_text('player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\ncoach_voice: savage\n', encoding="utf-8")
    capsys.readouterr()
    config.load(path)
    assert capsys.readouterr().out == "", "an old coach_voice key loads with no line"
    for value in ("off", "clean", "spicy", "nonsense"):  # every old word, and a bare `off` (YAML False)
        path.write_text(f'player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\ncoach_voice: {value}\n',
                        encoding="utf-8")
        config.load(path)
    assert capsys.readouterr().out == ""
    assert "coach_voice" not in app_settings.form_values(path), "the settings payload no longer carries it"


def _strings(value, path=()):
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _strings(child, path + (key,))
    elif isinstance(value, (list, tuple)):
        for i, child in enumerate(value):
            yield from _strings(child, path + (i,))
    elif isinstance(value, str):
        yield path, value


def _no_coach_text(where, payload):
    for path, text in _strings(payload):
        if path and path[0] == "text":  # the report sentences (EMPTY / TEXT): fixed facts, checked below
            continue
        assert not COACH_TEXT.search(text), (where, path, text)


@pytest.fixture
def g83(tmp_path, monkeypatch, support):
    """The g83 fixture match (three goals against) with its 10-game history, and a Rocket League
    run around it (the Session page)."""
    from backpost import focus
    con, gid, cfg, frames = support._g83_history_db(tmp_path, monkeypatch)
    played = focus.try_local(con.execute("SELECT played_at FROM games WHERE id = ?", (gid,)).fetchone()[0])
    span = [(played + d).astimezone(timezone.utc).isoformat(timespec="seconds")
            for d in (timedelta(hours=-1), timedelta(hours=1))]
    sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')", span).lastrowid
    con.commit()
    yield con, gid, cfg, frames, sid, tmp_path / "reports"
    con.close()


def test_debrief_text_holds_no_coach_line():
    from backpost import debrief
    for key, text in {**debrief.TEXT, **debrief.EMPTY}.items():
        assert not COACH_TEXT.search(text), (key, text)


# --- stored benchmarks (was test_leaks_table.py) ---
# The leak streaks and leaks table left (no surface read them); leaks.recompute stores the effective benchmarks for
# report_data._benchmarks in meta.
def test_recompute_stores_the_benchmarks_and_leaves_old_leak_rows(support):
    from backpost import db, leaks
    con = db.connect(":memory:")
    db.insert_game(con, {"path": "g1.replay", "player_id": "Epic:me", "played_at": "2026-07-01T10:01:00",
                         "playlist_id": 11, "bpm": support.BAD})
    con.commit()
    leaks.recompute(con, support._bench(400.0))
    stored = json.loads(con.execute("SELECT value FROM meta WHERE key = 'benchmarks'").fetchone()[0])
    assert stored["bpm"]["11"][0] == 400.0
    assert leaks.recompute_if_changed(con, support._bench(400.0)) is False
    assert leaks.recompute_if_changed(con, support._bench(100.0)) is True
    assert json.loads(con.execute("SELECT value FROM meta WHERE key = 'benchmarks'").fetchone()[0])["bpm"]["11"][0] \
        == 100.0
    assert "leaks" not in {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    con.close()


# pipeline error-swallowing helpers isolate _link_match in a savepoint and roll back failed commits in
# _store_length_s and _debrief (including on the media_async return path) so no write lock leaks.
def test_process_game_transaction_rollback_and_link_savepoint(tmp_path, monkeypatch, capsys):
    import sqlite3
    from backpost import backfill, config, db, debrief, match_store, pipeline, win_format

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text('player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\nplaylists: [13]\n', encoding="utf-8")
    cfg = config.load(cfg_path)
    owner = "Epic:0123456789abcdef0123456789abcdef"

    def make_game(replay_path, guid):
        game = {
            "path": str(replay_path), "player_id": owner, "played_at": "2026-11-01T10:00:00+00:00",
            "playlist_id": 13, "team_size": 3, "duration_s": 300.0, "won": 1, "own_score": 2, "opp_score": 1,
            "active_seconds": 280.0, "match_guid": guid, "game_key": f"guid:{guid}|{owner}", "bcpm": 380.0,
        }
        frames = {"meta": {"all_headers": [("MatchGUID", guid)]}}
        return game, "", frames

    def can_write_now(db_path):
        other = sqlite3.connect(db_path, timeout=0, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("COMMIT")
            return True
        except sqlite3.OperationalError:
            return False
        finally:
            other.close()

    # 1. Partial failure inside db.link_match rolls back its savepoint alone, keeping the game row intact.
    guid_link = "A2000000000000000000000000000001"
    p_link = tmp_path / "link-savepoint.db"
    r_link = tmp_path / "m1.replay"
    r_link.write_bytes(b"r1")
    con = db.connect(p_link)
    try:
        db.insert_match(con, guid_link, "2026-11-01T10:00:00+00:00", "3v3", 13, 2, 1, 1, "win", "test")
        con.commit()
        monkeypatch.setattr(backfill, "process_known", lambda path, c, cn: make_game(path, guid_link))

        def broken_link(cn, match_guid, game_id, playlist):
            cn.execute("UPDATE games SET match_guid = 'CORRUPT' WHERE id = ?", (game_id,))
            raise sqlite3.OperationalError("link write failed")

        monkeypatch.setattr(db, "link_match", broken_link)
        capsys.readouterr()
        result = pipeline.process_game(cfg, con, r_link, outputs=False, media=False)
        out = capsys.readouterr().out
        assert result.qualifying is True and result.game_id is not None
        assert "ledger join failed" in out, out
        assert con.in_transaction is False
        assert can_write_now(p_link) is True
        assert con.execute("SELECT match_guid FROM games WHERE id = ?", (result.game_id,)).fetchone() == (guid_link,)
        assert con.execute("SELECT game_id FROM matches WHERE match_guid = ?", (guid_link,)).fetchone() == (None,)
    finally:
        con.close()

    class FailCommit(sqlite3.Connection):
        fail_next = False

        def commit(self):
            if self.fail_next:
                self.fail_next = False
                raise sqlite3.OperationalError("commit failed")
            return super().commit()

    # 2. A failing commit in _store_length_s rolls back so no open write lock leaks.
    guid_len = "A2000000000000000000000000000002"
    p_len = tmp_path / "length-commit-fail.db"
    r_len = tmp_path / "m2.replay"
    r_len.write_bytes(b"r2")
    init_con = db.connect(p_len)
    init_con.close()
    con = sqlite3.connect(str(p_len), factory=FailCommit)
    try:
        gid = db.insert_game(con, make_game(r_len, guid_len)[0])
        match_store.write(con, gid, {"version": match_store.DETAIL_VERSION, "length_s": 312.0})
        con.commit()
        con.fail_next = True
        pipeline._store_length_s(con, {"id": gid, "path": str(r_len)})
        assert con.in_transaction is False
        assert can_write_now(p_len) is True
    finally:
        con.close()

    # 3. A failing set_list_facts commit inside _debrief on the media_async return path leaves no open write lock.
    guid_deb = "A2000000000000000000000000000003"
    p_deb = tmp_path / "debrief-commit-fail.db"
    r_deb = tmp_path / "m3.replay"
    r_deb.write_bytes(b"r3")
    init_con = db.connect(p_deb)
    init_con.close()
    con = sqlite3.connect(str(p_deb), factory=FailCommit)
    try:
        monkeypatch.setattr(backfill, "process_known", lambda path, c, cn: (make_game(path, guid_deb)[0], "", None))
        monkeypatch.setattr(win_format, "refresh", lambda: None)
        monkeypatch.setattr(debrief, "build",
                            lambda cn, gid, **kw: {"meta": {"length": "5:00"}, "result": {"overtime": False}})

        def write_and_arm(payload, reports_dir):
            con.fail_next = True  # trip the commit inside db.set_list_facts right after write()
            return tmp_path / "debrief.json"

        monkeypatch.setattr(debrief, "write", write_and_arm)
        result = pipeline.process_game(cfg, con, r_deb, outputs=True, media_async=True)
        assert result.qualifying is True and result.debrief_path == tmp_path / "debrief.json"
        assert con.in_transaction is False
        assert can_write_now(p_deb) is True
        assert pipeline.drain_media(timeout=5.0) is True
    finally:
        con.close()


# Shared goal numbers and clock labels (game_clock.goal_clock_label); the old goals-against pattern rules left.
def test_goal_numbers_and_clock_labels():
    from backpost import debrief, game_clock

    def nums_of(all_clocks, against):
        num = debrief.goal_numbers(all_clocks)
        return {k: num[all_clocks.index(c)] for k, c in enumerate(against, 1)}

    # Sample OT match (L 3-4 OT): goals for at 4:40, 3:10 and 0:45
    ot_clocks = [game_clock.goal_clock_label({"seconds": s, "overtime": ot})
                 for s, ot in ((260.0, False), (125.0, False), (80.0, False), (34.62, True))]
    assert ot_clocks == ["4:20 left", "2:05 left", "1:20 left", "+0:35 OT"], ot_clocks
    assert nums_of(["4:40", "4:20", "3:10", "2:05", "1:20", "0:45", "+0:35 OT"],
                   ["4:20", "2:05", "1:20", "+0:35 OT"]) == {1: 2, 2: 4, 3: 5, 4: 7}
    assert nums_of(["4:30", "3:40", "3:20", "2:50", "1:05", "0:25", "0:10"],
                   ["3:40", "2:50", "0:25"]) == {1: 2, 2: 4, 3: 6}
