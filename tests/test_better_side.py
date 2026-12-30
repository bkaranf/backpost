"""One stat colour rule in the whole app. Better than the
rank average is the win green, worse is the loss red; a stat with no better side stays white. The better side of a stat
is the side to which the medians of the shipped medians file (backpost/site_baseline.json) move from Bronze to SSL,
with the fixed core (core.goals, core.assists, core.shooting_percentage) always "higher" in every playlist the file
covers.

The engine side, fast: the stat answers the surfaces read (owner_summary for Home, Session and the sheet;
match_stat_list for the match view's All stats) carry `better` from stat_list.better_side, and the All stats variance
grades by it, so the match view and the other surfaces follow one rule. Those answers hold the kept stats only
(stat_list.KEPT), so the tests below use kept stats; the fixed core stays an engine rule (tested above).
"""
import json
from datetime import datetime, timedelta, timezone

import pytest

from backpost import db, site_stats, stat_list, stats_store
from backpost.metrics import METRICS
from conftest import SAMPLE

OWNER = "Epic:side" + "0" * 28  # made-up id (no real Epic id in a test file)
NOW = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
FIXED_CORE = ("core.goals", "core.assists", "core.shooting_percentage")


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))


def _game(con, n, *, playlist=11):
    played = (NOW - timedelta(days=1)).strftime("%Y-%m-%d %H-%M-%S")
    guid = f"{n:08X}FA4E00000000000000000036"
    row = {m: 1.0 for m in METRICS}
    row.update(path=str(SAMPLE.with_name(f"colour-{n}.replay")), player_id=OWNER, played_at=played,
               playlist_id=playlist, team_size=2 if playlist == 11 else 3, duration_s=300.0, won=1, own_score=3,
               opp_score=1, active_seconds=290.0, match_guid=guid, game_key=f"guid:{guid}|{OWNER}#{n}")
    gid = db.insert_game(con, row)
    con.commit()
    return gid


def _stats(con, gid, values, play=300.0):
    """The owner's parser rows of one game and the match row's play time (the time base of a percent stat)."""
    key = stats_store.match_key_for_game(con, gid)
    rows = [{"player": OWNER, "key": k, "value": float(v), "is_owner": True, "team": 0, "name": "Owner"}
            for k, v in values.items()]
    stats_store.write_stats(con, key, rows, "subtr", "v1")
    stats_store.write_stats(con, key, [{"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": play}],
                            site_stats.SOURCE, "v1")
    con.commit()


# ---------------------------------------------------------------- the fixed-core rule on missing/sparse playlists

def test_fixed_core_better_side_on_missing_and_sparse_playlists(tmp_path):
    """Fixed-core keys are 'higher' whenever the playlist is in the medians file (even without a row
    for the key); a playlist absent from the file (such as Casual Duel, playlist 1) gives None for every key."""
    for key in FIXED_CORE:
        assert stat_list.better_side(11, key) == "higher"
        assert stat_list.better_side(13, key) == "higher"
        assert stat_list.better_side(10, key) == "higher"
        assert stat_list.better_side(1, key) is None
    assert {k: stat_list.better_side(1, k) for k in stat_list.listed_keys()} == {k: None for k in stat_list.listed_keys()}

    sparse = tmp_path / "sparse.json"
    sparse.write_text(json.dumps({"playlists": {"11": {"champion": {"stats": {"core.shots": {"median": 3, "p25": 2,
                                                                                              "p75": 4}}}}}}),
                      encoding="utf-8")
    for key in FIXED_CORE:
        assert stat_list.better_side(11, key, path=sparse) == "higher"
        assert stat_list.better_side(10, key, path=sparse) is None
    assert stat_list.better_side(11, "core.saves", path=sparse) is None
    assert stat_list.better_side(11, "core.goals", path=tmp_path / "missing.json") is None


# ---------------------------------------------------------------- the export to the stat answers
# Kept stats the parser rows give (stat_list.SUBTR_FORMS) and their sides in the shipped file (2v2 and 3v3):
# small pads stolen and powerslides "higher", powerslide length "lower", 0 to 25 boost no side.
SMALL, SLIDES, LENGTH, LOW = ("boost.count_stolen_small", "movement.count_powerslide",
                              "movement.avg_powerslide_duration", "boost.percent_boost_0_25")
SIDES = {SMALL: "higher", SLIDES: "higher", LENGTH: "lower", LOW: None}


def _kept(small=5, presses=40, slide_s=20.0, low_s=60.0, goals=2):
    """Parser rows of the four kept stats above, plus a cut stat (goals) that no answer may carry."""
    return {"boost.small_pads_stolen": small, "powerslide.press_count": presses,
            "powerslide.total_duration": slide_s, "boost.time_boost_0_25": low_s, "core.goals": goals}


def test_owner_summary_carries_the_better_side_of_each_baseline_stat(tmp_path):
    """Home, Session and the sheet read owner_summary: each kept stat with a band baseline carries its better side
    (stat_list.better_side), None for a stat with no side; a cut stat is in no part of the answer."""
    con = db.connect(tmp_path / "backpost.db")
    for n, pid in ((1, 11), (2, 13)):
        gid = _game(con, n, playlist=pid)  # ranked, no rank reading: the own band is Champion
        _stats(con, gid, _kept())
        got = stat_list.owner_summary(con, [gid])
        assert set(got["baseline"]) == set(SIDES), got["baseline"]
        assert got["better"] == {k: stat_list.better_side(pid, k) for k in SIDES} == SIDES
        assert "core.goals" not in got["values"] and "core.goals" not in got["better"]
        assert json.dumps(got)
    con.close()


def test_an_answer_with_no_baseline_carries_no_better_map(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    casual = _game(con, 3, playlist=6)
    _stats(con, casual, {"boost.small_pads_stolen": 2})
    got = stat_list.owner_summary(con, [casual])
    assert got["baseline"] == {} and "better" not in got
    empty = _game(con, 4)
    assert "better" not in stat_list.owner_summary(con, [empty])
    ranked = _game(con, 5, playlist=11)
    _stats(con, ranked, {"boost.small_pads_stolen": 2})
    assert stat_list.owner_summary(con, [ranked])["better"] == {SMALL: "higher"}
    con.close()


def test_match_view_all_stats_grade_by_the_same_better_side(tmp_path):
    """The match view's All stats: variance follows better_side (one rule with every other surface): a
    higher-is-better stat grades 'better' above the median and 'worse' below, a lower-is-better stat the other way,
    'even' at the median as shown; a stat with no better side grades 'flat' (white)."""
    con = db.connect(tmp_path / "backpost.db")
    seq = 10
    for pid in (11, 13):
        bb = stat_list.band_baseline(con, pid)
        base, lo, hi = bb["values"], bb["lo"], bb["hi"]
        gid_hi = _game(con, seq, playlist=pid)
        seq += 1
        # above p75: small pads (p75 + 5), powerslide length (x 3), 0 to 25 boost (+20 points)
        _stats(con, gid_hi, _kept(small=hi[SMALL] + 5, slide_s=hi[LENGTH] * 3 * 40,
                                  low_s=(base[LOW] + 20) * 3))
        got = stat_list.match_stat_list(con, gid_hi)
        assert {k: got["better"][k] for k in SIDES} == SIDES
        assert "core.goals" not in got["stats"]
        cells = got["variance"][OWNER]
        assert cells[SMALL]["side"] == "better"
        assert cells[LENGTH]["side"] == "worse"
        assert cells[LOW]["side"] == "flat" and cells[LOW]["rank"] is None

        # below p25: small pads 0, a short powerslide; inside [p25, p75] at the median -> neutral
        gid_lo = _game(con, seq, playlist=pid)
        seq += 1
        _stats(con, gid_lo, _kept(small=0, slide_s=lo[LENGTH] / 3 * 40))
        lo_cells = stat_list.match_stat_list(con, gid_lo)["variance"][OWNER]
        assert lo_cells[SMALL]["side"] == "worse"
        assert lo_cells[LENGTH]["side"] == "better"
        gid_eq = _game(con, seq, playlist=pid)
        seq += 1
        _stats(con, gid_eq, _kept(small=base[SMALL]))
        assert stat_list.match_stat_list(con, gid_eq)["variance"][OWNER][SMALL]["side"] == "neutral"
    con.close()
