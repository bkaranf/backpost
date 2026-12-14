"""the team chip of All stats (stat_list.match_stat_list) holds only the stat site's team values.

Previously, the Blue team chip showed "Percent at zero boost 43%" = 29 + 14, the sum of
the two players' percents. The team rows are the parser's team sums (source 'subtr', team:0 / team:1), and
site_values runs them through the per-player forms: a percent over the play time then reads the summed seconds as one
player's. The stat site gives no team percent but the shooting percentage (team goals over team shots), so a team
chip keeps only stat_list.TEAM_KEYS: the site's team keys that a surface shows (counts, amounts, time sums,
boost.bcpm, core.shooting_percentage). The player chips keep every key.
"""
from backpost import db, stat_list, stats_store
from backpost.metrics import METRICS

GUID = "B98C0FFEE0000000000000000000B98A"
OWNER = "Epic:dad" + "0" * 29  # made-up ids (no real Epic id in a test file)
MATE = "Epic:dad" + "1" * 29
OPP = "Epic:dad" + "2" * 29
PLAY_S = 300.0

# the parser's (subtr) stats of each player and the team rows (team:0 = the two blue players' sums)
BLUE = {
    OWNER: {"boost.time_zero_boost": 87.0, "boost.amount_collected": 500.0, "core.goals": 1.0, "core.shots": 2.0,
            "boost.time_boost_0_25": 150.0, "boost.time_boost_50_75": 45.0,
            "powerslide.total_duration": 30.0, "powerslide.press_count": 60.0},
    MATE: {"boost.time_zero_boost": 42.0, "boost.amount_collected": 400.0, "core.goals": 1.0, "core.shots": 3.0,
           "boost.time_boost_0_25": 78.0, "boost.time_boost_50_75": 51.0,
           "powerslide.total_duration": 20.0, "powerslide.press_count": 40.0},
}
TEAM0 = {k: BLUE[OWNER][k] + BLUE[MATE][k] for k in BLUE[OWNER]}
ORANGE = {"boost.time_zero_boost": 60.0, "boost.amount_collected": 450.0, "core.goals": 0.0, "core.shots": 4.0,
          "boost.time_boost_0_25": 120.0, "boost.time_boost_50_75": 30.0,
          "powerslide.total_duration": 25.0, "powerslide.press_count": 50.0}


def _seed(con, tmp_path) -> int:
    row = {m: 1.0 for m in METRICS}
    row.update(path=str(tmp_path / "chip.replay"), player_id=OWNER, played_at="2026-07-13 19-25-00", playlist_id=11,
               team_size=2, duration_s=PLAY_S, won=1, own_score=2, opp_score=0, active_seconds=PLAY_S,
               match_guid=GUID, game_key=f"guid:{GUID}|{OWNER}#1")
    gid = db.insert_game(con, row)
    key = stats_store.match_key_for_game(con, gid)
    rows = []
    for pid, name in ((OWNER, "Owner"), (MATE, "Mate")):
        rows += [{"player": pid, "key": k, "value": v, "is_owner": pid == OWNER, "team": 0, "name": name}
                 for k, v in BLUE[pid].items()]
    rows += [{"player": OPP, "key": k, "value": v, "team": 1, "name": "Opponent"} for k, v in ORANGE.items()]
    rows += [{"player": "team:0", "key": k, "value": v, "team": 0} for k, v in TEAM0.items()]
    rows += [{"player": "team:1", "key": k, "value": v, "team": 1} for k, v in ORANGE.items()]
    stats_store.write_stats(con, key, rows, "subtr", "v1")
    stats_store.write_stats(con, key, [{"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": PLAY_S}],
                            "site_aligned", "v1")
    con.commit()
    return gid


def test_team_chip_holds_only_the_site_team_keys(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    con = db.connect(tmp_path / "backpost.db")
    gid = _seed(con, tmp_path)
    con.close()
    ro = db.connect_readonly(tmp_path / "backpost.db", timeout=2.0)
    got = stat_list.match_stat_list(ro, gid)
    ro.close()
    assert got["ok"] is True
    kinds = {p["id"]: p["kind"] for p in got["players"]}
    assert kinds == {OWNER: "player", MATE: "player", OPP: "player", "team:0": "team", "team:1": "team"}
    values = got["values"]

    # the team chips: no percent of the play time, no mean, nothing outside the site's team set
    for team in ("team:0", "team:1"):
        chip = values[team]
        assert not [k for k in chip if k.split(".", 1)[-1].startswith(("percent_", "avg_"))], (team, sorted(chip))
        assert set(chip) <= stat_list.TEAM_KEYS, (team, sorted(set(chip) - stat_list.TEAM_KEYS))
        # of the team keys, the kept stats only (stat_list.KEPT): the team's powerslides
        assert set(chip) == {"movement.count_powerslide"}, (team, sorted(chip))
    blue = values["team:0"]
    assert "boost.percent_boost_0_25" not in blue, "no sum of the players' percents"
    assert blue["movement.count_powerslide"] == 100.0

    # the player chips keep their percents and means (the kept ones)
    mine, mate = values[OWNER], values[MATE]
    assert round(mine["boost.percent_boost_0_25"], 4) == 50.0 and round(mate["boost.percent_boost_50_75"], 4) == 17.0
    assert mine["movement.avg_powerslide_duration"] == 0.5
    assert round(values[OPP]["boost.percent_boost_0_25"], 4) == 40.0
    # the words of the player percents stay listed; no match chip (its play time is the percents' base above)
    assert {"boost.percent_boost_0_25", "movement.avg_powerslide_duration"} <= set(got["stats"])
    assert stats_store.MATCH_PLAYER not in values and stat_list.PLAY not in got["stats"]
    # the team rows never get a variance cell
    assert not {"team:0", "team:1"} & set(got["variance"])


def test_team_keys_are_shown_site_keys_with_no_percent_or_mean():
    keys = stat_list.TEAM_KEYS
    assert isinstance(keys, frozenset) and set(keys) <= stat_list.SHOWN, sorted(set(keys) - stat_list.SHOWN)
    assert not keys & stat_list.HIDDEN
    means = [k for k in keys if k.split(".", 1)[1].startswith(("percent_", "avg_"))]
    assert not means, means
    # the one team ratio the stat site gives, and the team's collection rate (the site's team bcpm is the sum)
    assert {"core.shooting_percentage", "boost.bcpm"} <= keys
    # every team key has its words (the page reads them from `stats`)
    assert all(k in stat_list.SITE_STATS for k in keys)
