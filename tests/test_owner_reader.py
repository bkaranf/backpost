"""The owner reader reads one match by its key (stat_list.owner_match_read, owner_match_values with match keys),
the stat highlights and the Progress page read only the matches they need, and every answer is the one of the whole
read (owner_match_values without match keys)."""
from datetime import datetime, timedelta, timezone

import pytest

from backpost import db, highlights, progress, rank_benchmarks, site_stats, stat_list, stats_store

OWNER = "Epic:rdr" + "0" * 29  # made-up ids (no real Epic id in a test file)
SECOND = "Epic:rdr" + "a" * 29  # a second account of the owner: sorts after OWNER
FIRST = "Epic:rdr" + "/" * 29   # sorts before OWNER
OTHER = "Epic:rdr" + "1" * 29   # not the owner
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
# Two kept aligned stats (stat_list.KEPT); the stat answers hold kept stats only
BEHIND = "positioning.percent_neutral_third"
SPEED = "positioning.avg_distance_to_ball"


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(rank_benchmarks, "current_band", lambda con, pl, player_id=None: "champion")
    path = tmp_path / "empty_baseline.json"
    path.write_text('{"playlists": {}}', encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


def _game(con, n, *, playlist=11, days_ago=1.0, player=OWNER, won=1):
    played = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H-%M-%S")
    guid = f"{n:08X}FA4E00000000000000000089"
    gid = db.insert_game(con, dict(path=f"reader-{n}.replay", player_id=player, played_at=played, playlist_id=playlist,
                                   team_size=2 if playlist == 11 else 3, duration_s=300.0, won=won, own_score=2,
                                   opp_score=1, active_seconds=290.0, match_guid=guid,
                                   game_key=f"guid:{guid}|{player}#{n}"))
    con.commit()
    return gid


def _stats(con, gid, values, *, source=site_stats.SOURCE, player=OWNER, owner=True):
    """Adds rows of one player to the match's rows of `source` (a write replaces every row of its source, so the
    rows already stored are written again with the new ones)."""
    mk = stats_store.match_key_for_game(con, gid)
    rows = {(r["player"], r["stat_key"]): {"player": r["player"], "key": r["stat_key"], "value": r["value"],
                                           "is_owner": bool(r["is_owner"]), "team": r["team"], "name": r["player_name"]}
            for r in stats_store.match_stats(con, mk, source)}
    for k, v in values.items():
        rows[(player, k)] = {"player": player, "key": k, "value": float(v), "is_owner": owner, "team": 0,
                             "name": player}
    stats_store.write_stats(con, mk, list(rows.values()), source, "v1")
    con.commit()


def _play(con, gid, seconds=300.0):
    """The match row's play time (source site_aligned): feeds the per-minute and percent forms."""
    _stats(con, gid, {stat_list.PLAY: seconds}, player=stats_store.MATCH_PLAYER, owner=False)


def _key(con, gid):
    return stats_store.match_key_for_game(con, gid)


def _seed(con):
    """Matches of every kind: aligned rows, parser rows with a per-minute form, the replay source, a match row only,
    another player's rows, two owner accounts, no rows at all."""
    a = _game(con, 1)
    _stats(con, a, {BEHIND: 40.0, SPEED: 1500.0})
    _stats(con, a, {"boost.amount_collected": 510.0, "core.goals": 2.0, "core.shots": 1.0}, source="subtr")
    _play(con, a)
    _stats(con, a, {BEHIND: 99.0, "core.goals": 9.0}, source="subtr", player=OTHER, owner=False)
    b = _game(con, 2, playlist=13)
    _stats(con, b, {"shots": 7.0, "bcpm": 400.0}, source="replay")
    _stats(con, b, {"core.shots": 9.0}, source="subtr")
    c = _game(con, 3)
    _play(con, c)  # the match row only: no owner value
    d = _game(con, 4)  # no stat rows at all
    e = _game(con, 5)
    _stats(con, e, {BEHIND: 55.0}, player=SECOND)
    _stats(con, e, {BEHIND: 45.0}, player=OWNER, source="subtr")  # not a read key of the owner's: no value
    _stats(con, e, {"core.saves": 3.0}, player=OWNER)
    f = _game(con, 6, player=FIRST)
    # a flagged row of a read key that gives no shown value: the next id counts
    _stats(con, f, {"boost.tracked_time": 300.0}, player=FIRST, source="subtr")
    _stats(con, f, {SPEED: 1600.0}, player=SECOND)
    return {"a": a, "b": b, "c": c, "d": d, "e": e, "f": f}


# ---------------------------------------------------------------- one match by its key

def test_one_match_reads_as_the_whole_read(con):
    ids = _seed(con)
    whole = stat_list.owner_match_values(con)
    assert set(whole) == {_key(con, ids[n]) for n in "abef"}
    for gid in ids.values():
        mk = _key(con, gid)
        assert stat_list.owner_match_values(con, {mk}) == ({mk: whole[mk]} if mk in whole else {})
        values, _ = stat_list.owner_match_read(con, mk)
        assert values == whole.get(mk)
    keys = [_key(con, g) for g in ids.values()]
    assert stat_list.owner_match_values(con, keys) == whole
    a = whole[_key(con, ids["a"])]
    assert a[BEHIND] == 40.0 and a["boost.bcpm"] == pytest.approx(510.0 * 60 / 300 * stat_list.BOOST)
    assert a["core.shots"] == 2.0, "shots >= goals (sane_shots) on the one-match read too"
    assert whole[_key(con, ids["b"])]["core.shots"] == 7.0, "the replay source first"


def test_match_without_stat_rows_or_owner_rows(con):
    ids = _seed(con)
    for name in "cd":
        mk = _key(con, ids[name])
        assert stat_list.owner_match_values(con, [mk]) == {}
        values, sources = stat_list.owner_match_read(con, mk)
        assert values is None
        assert sources == frozenset(), "the match row is no owner row"
    assert stat_list.owner_match_read(con, "NO-SUCH-MATCH") == (None, frozenset())
    assert stat_list.owner_match_values(con, []) == {}


def test_two_owner_accounts_first_by_name_that_gives_a_value(con):
    ids = _seed(con)
    e, f = _key(con, ids["e"]), _key(con, ids["f"])
    got = stat_list.owner_match_values(con, [e, f])
    assert got[e] == {"core.saves": 3.0}, "OWNER sorts before SECOND: OWNER's values, not SECOND's"
    assert got[f] == {SPEED: 1600.0}, "FIRST gives no shown value: SECOND's values"
    _, sources = stat_list.owner_match_read(con, e)
    assert sources == {site_stats.SOURCE, "subtr"}


def test_bad_and_repeated_match_keys(con):
    ids = _seed(con)
    mk = _key(con, ids["a"])
    got = stat_list.owner_match_values(con, [mk, mk, None, 5, ("x",)])
    assert list(got) == [mk]


def test_game_values_read_the_given_account(con):
    ids = _seed(con)
    whole = stat_list.owner_match_values(con)
    a, b, e = (_key(con, ids[n]) for n in "abe")
    got = stat_list.owner_game_values(con, {a: OWNER, b: OWNER, e: SECOND, _key(con, ids["c"]): OWNER, "": OWNER})
    assert got[a] == whole[a] and got[b] == whole[b]
    assert got[e] == {BEHIND: 55.0}, "the given account, not the first by name"
    assert _key(con, ids["c"]) not in got


# ---------------------------------------------------------------- the stat highlights

def test_own_baseline_reads_back_past_games_without_the_key(con):
    """The own values come newest first and stop at 20 per key: a key held only by old games still finds them, a
    game without aligned rows stays out, another playlist stays out."""
    ids = []
    for i in range(40):
        gid = _game(con, 100 + i, days_ago=60 - i)
        if i % 7 == 3:
            _stats(con, gid, {BEHIND: 1.0}, source="subtr")  # no aligned rows: out
        else:
            _stats(con, gid, {BEHIND: float(i), **({SPEED: 1000.0 + i} if i < 3 else {})})
        ids.append(gid)
    other = _game(con, 300, playlist=13, days_ago=0.6)
    _stats(con, other, {BEHIND: 500.0, SPEED: 9000.0})
    gid = _game(con, 200, days_ago=0.5)
    _stats(con, gid, {BEHIND: 50.0, SPEED: 1200.0})
    cols = [c[1] for c in con.execute("PRAGMA table_info(games)")]
    game = dict(zip(cols, con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone()))
    own = highlights.own_values(con, game, [BEHIND, SPEED])
    behind = [float(i) for i in range(39, -1, -1) if i % 7 != 3][:20]
    assert own[BEHIND] == behind
    assert own[SPEED] == [1002.0, 1001.0, 1000.0]
    assert highlights.match_values(con, game) == {BEHIND: 50.0, SPEED: 1200.0}
    assert highlights.own_values(con, game, []) == {}


def test_match_values_need_the_owners_aligned_rows(con):
    gid = _game(con, 1)
    _stats(con, gid, {"boost.small_pads_stolen": 3.0}, source="subtr")
    game = {"id": gid}
    assert highlights.match_values(con, game) == {}
    _stats(con, gid, {"loose.key": 1.0})  # aligned rows of a key no surface reads: the parser's value shows
    assert highlights.match_values(con, game) == {"boost.count_stolen_small": 3.0}
    _stats(con, gid, {BEHIND: 30.0})
    assert highlights.match_values(con, game) == {BEHIND: 30.0, "boost.count_stolen_small": 3.0}
    assert highlights.match_values(con, {"id": "1"}) == {}


# ---------------------------------------------------------------- the Progress page

@pytest.mark.parametrize("playlist", ["2v2", "3v3", "9v9"])
@pytest.mark.parametrize("range_", list(progress.RANGES) + ["weird"])
def test_stat_trend_reads_the_playlists_games_only(con, playlist, range_):
    for i in range(30):
        gid = _game(con, i + 1, playlist=11 if i % 3 else 13, days_ago=80 - 2.5 * i, won=i % 2)
        _stats(con, gid, {BEHIND: float(i), **({SPEED: 1000.0 + i} if i % 2 else {})})
    second = _game(con, 99, days_ago=1, player=SECOND)  # another account's game: not the main account's
    _stats(con, second, {BEHIND: 777.0}, player=SECOND)
    whole = stat_list.owner_match_values(con)
    pid = {"2v2": 11, "3v3": 13}.get(playlist, 11)
    every = progress._stat_games(con, pid, progress.owner_id(con))
    for key in (BEHIND, SPEED, "core.shots", "touch.touch_count", ""):
        got = progress.stat_trend(con, playlist, range_, key, now=NOW)
        want = [whole[g["key"]][key] for g in every if key in whole.get(g["key"], {})]
        assert got["total"] == len(want)
        assert [p[1] for p in got["points"]] == want[len(want) - got["n"]:]
        assert 777.0 not in [p[1] for p in got["points"]]


@pytest.mark.parametrize("playlist", [None, "2v2", "3v3", "4v4"])
def test_stat_picker_counts_per_playlist(con, playlist):
    for i in range(8):
        gid = _game(con, i + 1, playlist=11 if i < 5 else 13, days_ago=10 - i)
        _stats(con, gid, {BEHIND: 1.0, **({SPEED: 1.0} if i % 2 else {})})
    got = stat_list.owner_stat_keys(con, playlist)
    n = {"2v2": (5, 2), "3v3": (3, 2)}.get(playlist, (8, 4))
    assert {k: s["n"] for k, s in got["stats"].items()} == {BEHIND: n[0], SPEED: n[1]}
