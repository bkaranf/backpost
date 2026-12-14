"""The 1v1 rulings in matches.py, debrief.py and debrief_ui.py (no MVP, no place on score,
no assists in 1v1), and the better side of a stat (each stat table row sends the stat's better side)."""
from __future__ import annotations

import pytest

from backpost import db, debrief, debrief_ui, logutil, matches, match_store, rank_benchmarks, stat_list
from test_stats_1v1 import OPP, OWNER, _write_full_1v1_game


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    monkeypatch.setattr(rank_benchmarks, "_signed_in_player_id", lambda: None)  # no Epic sign-in read
    stat_list._BASELINE_CACHE.clear()
    logutil.reset()
    monkeypatch.setattr(logutil, "emit", lambda line: None)


def _game(con, gid):
    return matches._rows(con, "SELECT * FROM games WHERE id = ?", (gid,))[0]


def test_a_1v1_match_has_no_mvp_and_no_place_on_score(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    gid, _ = _write_full_1v1_game(con, 1, playlist=10, team_size=1)
    page = matches.match_detail(con, gid, tmp_path / "reports")
    assert page["ok"], page
    assert page["scoreboard"]["mvp"] is None
    assert not any(p.get("mvp") for t in page["scoreboard"]["teams"] for p in t["players"])
    game = _game(con, gid)
    roster = match_store.roster_without_detail(con, game)
    assert {p.remote_id for p in roster} == {OWNER, OPP}
    assert "on score" not in (debrief.verdict(game, roster)["sub"] or "")
    con.close()


def test_verdict_keeps_the_place_on_score_off_1v1():
    class P:
        def __init__(self, rid, score):
            self.remote_id, self.score = rid, score
    players = [P("me", 400), P("a", 300), P("b", 200), P("c", 100)]
    game = {"player_id": "me", "playlist_id": 11, "team_size": 2, "saves": 1, "opp_score": 1}
    assert debrief.verdict(game, players)["sub"].startswith("1st of 4 on score (400)")
    solo = {"player_id": "me", "playlist_id": 10, "team_size": 1, "saves": 1, "opp_score": 1}
    assert debrief.verdict(solo, players[:2])["sub"] == "1 save"


def test_stat_table_rows_send_the_better_side(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    gid, _ = _write_full_1v1_game(con, 1, playlist=11, team_size=2, assists=2.0)
    table = matches.stat_table(con, _game(con, gid))
    assert table and table["rows"]
    for row in table["rows"]:
        assert row["better"] == stat_list.better_side(11, row["key"]), row
    con.close()


@pytest.mark.parametrize("playlist,solo", [(10, True), (11, False)])
def test_the_live_count_line_drops_assists_in_1v1(tmp_path, monkeypatch, playlist, solo):
    monkeypatch.chdir(tmp_path)  # the live report resolves against the data root (cwd)
    controller = debrief_ui.DebriefController(clock=lambda: 0.0, sink=lambda op: None, playlists=[playlist])
    controller.match_guid = "ABCDEF0123456789"
    info = {"own": 2, "opp": 1, "owner_team": 0, "playlist": playlist, "mode": "1v1" if solo else "2v2",
            "line": {"score": 400, "goals": 2, "assists": 0, "saves": 1, "shots": 3}}
    controller._write_live(info)
    assert controller.payload is not None
    assert ("assists" in controller.payload["line"]) is not solo
    assert controller.payload["line"]["goals"] == 2
