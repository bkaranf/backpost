"""The lobby's With and Vs numbers read each past ranked match from the database once: the start of the next match reads
only the matches since the last one, and shows the same numbers."""
from datetime import datetime, timezone

from backpost import db, lobby

from test_lobby import OWNER, OWNER_PID, _insert_hist_match

NOW = 1_800_000_000.0
RIVAL = "Steam|7|0"
PLAYERS = [{"id": OWNER_PID, "owner": True}, {"id": RIVAL}]


def _iso(ago: float) -> str:
    return datetime.fromtimestamp(NOW - ago, timezone.utc).isoformat(timespec="seconds")


def _world(tmp_path, monkeypatch, matches):
    """A database with `matches` ((guid, seconds ago, outcome, the rival's team)) and the list of the match sets whose
    rosters were read from it."""
    path = tmp_path / "backpost.db"
    con = db.connect(str(path))
    for guid, ago, outcome, team in matches:
        _insert_hist_match(con, guid, _iso(ago), outcome, 13, 0, [(RIVAL, team)], NOW)
    con.commit()
    read, real = [], lobby._rosters

    def counted(c, guids):
        read.append({lobby._guid(g) for g in guids})
        return real(c, guids)
    monkeypatch.setattr(lobby, "_rosters", counted)
    return path, con, read


def _numbers(path, now=NOW):
    return lobby.numbers(path, [OWNER], PLAYERS, "CUR", now=now)["players"][RIVAL]


def test_the_next_start_reads_only_the_matches_since(tmp_path, monkeypatch):
    old = [(f"OLD{i}", 86400.0 * (i + 1), "win" if i % 2 else "loss", 1) for i in range(30)]
    path, con, read = _world(tmp_path, monkeypatch, [*old, ("LAST", 600.0, "win", 0)])
    first = _numbers(path)
    assert first["against"] == {"games": 30, "wins": 15, "losses": 15} and first["with"]["games"] == 1
    assert len(read[0]) == 31
    assert _numbers(path) == first
    # A match that ended ten minutes ago can still get events: it is read again, the 30 older ones are not
    assert read[1:] == [{lobby._guid("LAST")}]
    _insert_hist_match(con, "NEW", _iso(60.0), "loss", 13, 0, [(RIVAL, 1)], NOW)
    con.commit()
    con.close()
    assert _numbers(path)["against"] == {"games": 31, "wins": 15, "losses": 16}
    assert read[2] == {lobby._guid("LAST"), lobby._guid("NEW")}
    later = NOW + 2 * lobby.SETTLED_S
    _numbers(path, now=later)
    _numbers(path, now=later)
    assert read[-1] == set(), "once over, they are held too"


def test_a_match_whose_players_arrive_late_still_counts(tmp_path, monkeypatch):
    path, con, _read = _world(tmp_path, monkeypatch, [("FAR", 86400.0, "win", 0)])
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                "VALUES ('LATE', ?, '3v3', 13, 0, 1, 0, 'loss')", (_iso(30.0),))
    con.commit()
    assert _numbers(path)["with"] == {"games": 1, "wins": 1, "losses": 0}
    con.execute("DELETE FROM matches WHERE match_guid = 'LATE'")
    _insert_hist_match(con, "LATE", _iso(30.0), "loss", 13, 0, [(RIVAL, 0)], NOW)
    con.commit()
    con.close()
    assert _numbers(path)["with"] == {"games": 2, "wins": 1, "losses": 1}


def test_a_match_corrected_in_the_database_shows_its_new_result(tmp_path, monkeypatch):
    """Only the players are held, never the result: a replay can correct an old match."""
    path, con, _read = _world(tmp_path, monkeypatch, [("FAR", 86400.0, "win", 0)])
    assert _numbers(path)["with"] == {"games": 1, "wins": 1, "losses": 0}
    con.execute("UPDATE matches SET outcome = 'loss', won = 0")
    con.commit()
    con.close()
    assert _numbers(path)["with"] == {"games": 1, "wins": 0, "losses": 1}
