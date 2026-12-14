"""Tests of the match length: one "m:ss played" for one match on every page.

One match showed three lengths (the made-up lengths below have the same shape): Home said "4:24 played", the match
view "4:23 played" and All stats "Play time 294 s". The replay header's TotalSecondsPlayed (263.741 s) runs on after
0:00 until the ball lands; the match clock ended at 4:23 (the stored detail's length_s 263); the site's play time
(294.32 s) is the time base of the per-minute and percent stats. The rule: the match clock on every page through
matches.played_text; the play-time row leaves All stats."""
from types import SimpleNamespace

import pytest

from backpost import app, brand, db, match_store, matches, stat_list, stats_store
from backpost.metrics import METRICS

OWNER = "Epic:len" + "0" * 29  # made-up ids (no real Epic id in a test file)
OPP = "Epic:len" + "1" * 29
GUID = "AA11BB22000000000000000000000001"
HEADER_S = 263.7412109375  # made up: the replay header's TotalSecondsPlayed (games.duration_s), past the clock end
PLAY_S = 294.318603515625  # made up: the site play time (stat_values, player 'match', source site_aligned)


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))


def _game(con, path) -> int:
    row = {m: 1.0 for m in METRICS}
    row.update(path=str(path), player_id=OWNER, played_at="2026-07-17 16-24-18", playlist_id=11, team_size=2,
               duration_s=HEADER_S, won=1, own_score=3, opp_score=1, active_seconds=255.0, match_guid=GUID,
               game_key=f"guid:{GUID}|{OWNER}#1")
    gid = db.insert_game(con, row)
    con.commit()
    return gid


def _detail(length_s: float, overtime: bool) -> dict:
    """A stored detail (match_store's payload shape) of a match whose clock ended at `length_s`."""
    def player(pid, name, team, goals):
        return {"remote_id": pid, "name": name, "team": team, "is_bot": False, "goals": goals, "shots": goals + 1,
                "saves": 1, "assists": 0, "score": 100 * goals + 50}
    return {"version": match_store.DETAIL_VERSION, "match_guid": GUID, "map": "stadium_p",
            "players": [player(OWNER, "Player One", 0, 2), player(OPP, "Mate One", 1, 1)],
            "length_s": length_s, "overtime": overtime, "boost": [], "marks": [], "goals": [], "cells": [], "speed": {}}


def test_one_duration_on_home_and_the_match_view(tmp_path, monkeypatch):
    """Home's card and the match view's hero show the stored match clock, one "played" also in overtime; with no
    published debrief Home no longer falls back to the header ("4:24 played"). A match whose detail is still pending
    shows no length on either page (no header value that changes once the detail is built)."""
    import subtr_actor
    header = {"replay_meta": {"all_headers": [["TotalSecondsPlayed", HEADER_S], ["MapName", "stadium_p"]],
                              "team_zero": [], "team_one": []}}
    monkeypatch.setattr(subtr_actor, "get_replay_meta", lambda path: header)  # the replay header, no file parse
    root = tmp_path / "root"
    root.mkdir()
    replay = tmp_path / "played.replay"
    replay.write_bytes(b"not parsed")
    con = db.connect(root / brand.DB_NAME)
    try:
        gid = _game(con, replay)
        reports = root / "reports"  # no published debrief (reports\debrief\<id>.json) for this game
        api = app.Api(SimpleNamespace(), reports, root / "config.yaml")
        for length_s, overtime, want in ((263.0, False, "4:23 played"), (342.0, True, "5:42 played")):
            match_store.write(con, gid, _detail(length_s, overtime))
            con.commit()
            view = matches.match_detail(con, gid, reports)
            assert view["detail_state"] == "ready" and view["hero"]["overtime"] is overtime, view["hero"]
            home = api._latest_card(gid)
            assert (home.get("played"), view["hero"]["played"]) == (want, want), (length_s, home, view["hero"])
            assert home.get("arena"), home  # the header is still read for the arena
        con.execute("DELETE FROM match_detail WHERE game_id = ?", (gid,))
        con.commit()
        view = matches.match_detail(con, gid, reports)
        assert view["detail_state"] == "pending", view["detail_state"]
        assert (api._latest_card(gid).get("played"), view["hero"]["played"]) == (None, None), view["hero"]
    finally:
        con.close()


def test_all_stats_has_no_match_chip(tmp_path):
    """All stats shows no Match chip and no play-time row (it read as a third length, "Play time 294 s"); the play
    time stays the time base of the per-minute and percent stats."""
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        gid = _game(con, tmp_path / "played.replay")
        key = stats_store.match_key_for_game(con, gid)
        stats_store.write_stats(con, key, [
            {"player": OWNER, "key": "core.goals", "value": 2.0, "is_owner": True, "team": 0, "name": "Player One"},
            {"player": OWNER, "key": "boost.time_zero_boost", "value": 92.35, "is_owner": True, "team": 0,
             "name": "Player One"},
            {"player": "team:0", "key": "core.goals", "value": 4.0, "team": 0},
            # A kept stat of the owner and the team, so both rows show (powerslides)
            {"player": OWNER, "key": "powerslide.press_count", "value": 40.0, "is_owner": True, "team": 0,
             "name": "Player One"},
            {"player": "team:0", "key": "powerslide.press_count", "value": 90.0, "team": 0},
            {"player": OWNER, "key": "boost.time_boost_0_25", "value": 92.35, "is_owner": True, "team": 0,
             "name": "Player One"},
            {"player": stats_store.MATCH_PLAYER, "key": "core.length", "value": 263.0}], "subtr", "v2")
        stats_store.write_stats(con, key, [{"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY,
                                            "value": PLAY_S}], "site_aligned", "v1")
        con.commit()
        got = stat_list.match_stat_list(con, gid)
    finally:
        con.close()
    assert got["ok"] is True
    assert [(p["id"], p["kind"]) for p in got["players"]] == [(OWNER, "player"), ("team:0", "team")], got["players"]
    assert stats_store.MATCH_PLAYER not in got["values"] and stat_list.PLAY not in got["stats"], sorted(got["values"])
    assert not [pid for pid, values in got["values"].items() if stat_list.PLAY in values]
    assert "match" not in [g["key"] for g in got["groups"]], got["groups"]
    # the play time is still the base of the owner's percent: 92.35 s with 0 to 25 boost of 294.32 s of play (a
    # kept percent)
    assert round(got["values"][OWNER]["boost.percent_boost_0_25"], 4) == round(92.35 / PLAY_S * 100, 4)
