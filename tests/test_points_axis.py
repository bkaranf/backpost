"""The points bars of the Matches list ("Score vs <rank>", matches.match_list) left:
core.score is no kept stat, so a row carries no points, no bar and no reference tick;
its stat is its first highlight. The single meters' axis stays in test_score_meter_axis.py."""
import pytest

from backpost import benchmarks, db, matches
from backpost.metrics import METRICS

OWNER = "Epic:me"
REF = {"label": "Champion", "values": {"score": 300}}


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(benchmarks, "own_reference", lambda c, playlist: REF if playlist == 13 else None)
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


def _game(con, n, score, playlist=13):
    row = {m: 1.0 for m in METRICS}
    row.update(path=f"g{n}.replay", player_id=OWNER, played_at=f"2026-11-15 2{n}-00-00", playlist_id=playlist,
               team_size=3, duration_s=300.0, won=1, own_score=3, opp_score=1, active_seconds=290.0, score=score,
               match_guid=None, game_key=f"g{n}|{OWNER}")
    gid = db.insert_game(con, row)
    con.commit()
    return gid


def test_the_list_rows_carry_no_points_meter(con, tmp_path):
    for n, score in enumerate((943, 675, 450), 1):
        _game(con, n, score)
    out = matches.match_list(con, tmp_path / "reports")
    rows = [r for s in out["sessions"] for r in s["rows"] if r.get("replay")]
    assert len(rows) == 3
    for row in rows:
        assert not {"points", "bar", "tick", "points_ref", "points_ref_label"} & set(row), row
        assert "highlight" in row
    assert [b.get("score") for b in out["bands"]] == [None], out["bands"]
