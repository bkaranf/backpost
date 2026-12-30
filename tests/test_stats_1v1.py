"""Tests of 1v1 (Duel) stat filtering across site_stats, stat_list, stat_views and debrief_ui."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

import helpers_band_file as band_file
from backpost import db, debrief_ui, matches, rank_benchmarks, site_stats, stat_list, stat_views, stats_store
from backpost.metrics import METRICS

OWNER = "Epic:me"
OPP = "Epic:opp"
GUID_BASE = "1A2B3C4D5E6F708192A3B4C5D6E7F8"
DT = 0.05
NOW = datetime(2026, 11, 20, 20, 0, 0)

ROLE_KEYS = tuple(f"positioning.{w}_{n}" for n, _ in site_stats._ROLES for w in ("time", "percent"))
ALL_SOLO_HIDDEN = frozenset(
    {"core.assists", "positioning.avg_distance_to_mates", "positioning.goals_against_while_last_defender", *ROLE_KEYS})

LINE = {"score": 226, "goals": 0, "assists": 0, "saves": 1, "shots": 3}


@pytest.fixture(autouse=True)
def _clean_env(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    stat_views._CACHE.clear()
    stat_list._BASELINE_CACHE.clear()


# ---------- frame builders (for site_stats.compute) ----------

def _frame(c):
    if c is None:
        return "Empty"
    team0, x, y, z, speed = c
    return {"Data": {"is_team_0": team0, "boost_amount": 85.0, "rigid_body": {
        "location": {"x": x, "y": y, "z": z}, "linear_velocity": {"x": speed, "y": 0.0, "z": 0.0}}}}


def _make(steps, players, ball=None, touches=(), demos=(), countdown=()):
    times = [0.0]
    for s in steps:
        times.append(times[-1] + s)
    n = len(times)
    meta = [{"time": t, "replicated_game_state_name": 1,
             "replicated_game_state_time_remaining": 3 if i in countdown else 0} for i, t in enumerate(times)]
    ball = ball or [(0.0, 0.0, 93.0)] * n
    return {"frame_data": {
        "metadata_frames": meta,
        "ball_data": {"frames": [{"Data": {"rigid_body": {"location": {"x": b[0], "y": b[1], "z": b[2]}}}}
                                 if b else "Empty" for b in ball]},
        "players": [[{"Epic": h}, {"frames": [_frame(c) for c in cars]}] for h, cars in players.items()]},
        "touch_events": [{"time": t, "team_is_team_0": team0} for t, team0 in touches],
        "demolish_infos": [{"time": t, "victim": {"Epic": h}} for t, h in demos],
        "meta": {"team_zero": [{"remote_id": {"Epic": h}, "name": h.upper()} for h in players], "team_one": []}}


def _car(y=0.0, z=17.0, speed=0.0, x=0.0, team0=True):
    return (team0, x, y, z, speed)


def _one(frames, hex_id="a"):
    stats, play = site_stats.compute(frames)
    return stats[f"Epic:{hex_id}"], play


# ---------- DB and fixture builders ----------

def _insert_game(con, n=1, *, playlist=10, team_size=1, when=None, won=True, score=(3, 1)):
    when = when or (NOW - timedelta(hours=n))
    guid = f"{GUID_BASE}{n:02X}"
    stamp = when.strftime("%Y-%m-%d %H-%M-%S")
    row = {m: 1.0 for m in METRICS}
    row.update(path=f"duel-{n}.replay", player_id=OWNER, played_at=stamp, playlist_id=playlist,
               team_size=team_size, duration_s=300.0, won=int(won), own_score=score[0], opp_score=score[1],
               active_seconds=290.0, match_guid=guid, game_key=f"guid:{guid}|{OWNER}#{n}")
    gid = db.insert_game(con, row)
    con.commit()
    return gid, stats_store.match_key_for_game(con, gid), stamp


def _hidden_subtr(assists=0.0, last_def=1.0):
    return {"core.assists": float(assists), "core.goals_against_while_most_back": float(last_def)}


def _hidden_aligned(scale=0.0):
    out = {k: float(scale) for k in ROLE_KEYS}
    out["positioning.avg_distance_to_mates"] = 1200.0 + float(scale)
    return out


def _player_rows(player, values, *, is_owner=True, team=0, name="Player One"):
    return [{"player": player, "key": k, "value": float(v), "is_owner": is_owner, "team": team, "name": name}
            for k, v in values.items()]


def _write_full_1v1_game(con, n=1, *, playlist=10, team_size=1, when=None, assists=0.0, behind=62.0,
                         goals=3.0, shots=5.0, role_val=0.0, with_teams=False):
    gid, mk, stamp = _insert_game(con, n, playlist=playlist, team_size=team_size, when=when)
    subtr = {**_hidden_subtr(assists=assists, last_def=1.0),
             "core.goals": goals, "core.shots": shots, "core.saves": 2.0, "core.score": 400.0,
             "boost.amount_collected": 510.0, "demo.inflicted": 1.0,
             "boost.amount_stolen": 255.0}  # a kept team key, so the 2v2 team rows hold a stat
    aligned = {**_hidden_aligned(scale=role_val),
               "positioning.percent_behind_ball": behind, "positioning.time_behind_ball": 180.0,
               "positioning.percent_infront_ball": 100.0 - behind,
               "positioning.avg_distance_to_ball": 2400.0,
               "positioning.avg_distance_to_ball_possession": 2100.0,
               "positioning.avg_distance_to_ball_no_possession": 2700.0,
               "movement.avg_speed": 1500.0}
    subtr_rows = (_player_rows(OWNER, subtr, is_owner=True, team=0, name="Player One")
                  + _player_rows(OPP, subtr, is_owner=False, team=1, name="Opponent One"))
    if with_teams:
        subtr_rows += _player_rows("team:0", subtr, is_owner=False, team=0, name=None)
        subtr_rows += _player_rows("team:1", subtr, is_owner=False, team=1, name=None)
    aligned_rows = (_player_rows(OWNER, aligned, is_owner=True, team=0, name="Player One")
                    + _player_rows(OPP, aligned, is_owner=False, team=1, name="Opponent One")
                    + [{"player": stats_store.MATCH_PLAYER, "key": stat_list.PLAY, "value": 300.0}])
    stats_store.write_stats(con, mk, subtr_rows, "subtr", "v1", played_at=stamp)
    stats_store.write_stats(con, mk, aligned_rows, site_stats.SOURCE, "v1", played_at=stamp)
    con.commit()
    return gid, mk


def _write_baseline(tmp_path, monkeypatch, playlists_block, band_name="champion"):
    band_file.own_rank(monkeypatch, band_name)
    path = tmp_path / "site_baseline.json"
    path.write_text(json.dumps({"playlists": playlists_block}), encoding="utf-8")
    monkeypatch.setattr(stat_list, "BASELINE_FILE", path)
    stat_list._BASELINE_CACHE.clear()
    return path


def _make_ladder_block(stats_spec):
    """stats_spec: {key: (base, step, width)} -> {band: {n_replays, stats}}."""
    block = {b: {"n_replays": 100, "stats": {}} for b in rank_benchmarks.BAND_ORDER}
    for key, (base, step, width) in stats_spec.items():
        for i, b in enumerate(rank_benchmarks.BAND_ORDER):
            m = base + i * step
            block[b]["stats"][key] = {"median": m, "p25": m - width / 2, "p75": m + width / 2, "n": 200}
    return block


# ---------- 0. SOLO_HIDDEN and is_solo ----------

def test_solo_hidden_set_and_is_solo_rules():
    assert stat_list.SOLO_HIDDEN == ALL_SOLO_HIDDEN
    assert len(stat_list.SOLO_HIDDEN) == 11
    assert stat_list.is_solo(10) is True
    assert stat_list.is_solo(10, team_size=2) is True
    assert stat_list.is_solo(10, team_size=None) is True
    assert stat_list.is_solo(1) is True
    assert stat_list.is_solo(6, team_size=1) is True
    assert stat_list.is_solo(None, team_size=1) is True
    assert stat_list.is_solo(11, team_size=2) is False
    assert stat_list.is_solo(13, team_size=3) is False
    assert stat_list.is_solo(None, team_size=None) is False
    assert stat_list.is_solo(True, team_size=None) is False
    assert stat_list.is_solo(11, team_size=True) is False


# ---------- 1. site_stats ----------

def test_site_stats_omits_role_keys_and_mate_distance_without_teammate():
    steps = [DT] * 8
    n = len(steps) + 1
    frames = _make(steps, {"a": [_car(y=-1000.0, team0=True)] * n, "b": [_car(y=1000.0, team0=False)] * n},
                   ball=[(0.0, 0.0, 93.0)] * n, touches=[(DT, True), (4 * DT, False)], countdown=[0])
    s, play = _one(frames, "a")
    assert play == pytest.approx(7 * DT)
    assert not (set(ROLE_KEYS) & set(s))
    assert "positioning.avg_distance_to_mates" not in s
    assert "positioning.percent_behind_ball" in s
    assert "positioning.percent_infront_ball" in s
    assert "positioning.avg_distance_to_ball" in s
    assert "positioning.avg_distance_to_ball_possession" in s
    assert "positioning.avg_distance_to_ball_no_possession" in s


def test_site_stats_omits_role_keys_when_teammate_only_in_countdown():
    steps = [DT] * 8
    n = len(steps) + 1
    me = [_car(y=-1000.0, team0=True)] * n
    mate = [_car(y=-500.0, team0=True)] * 2 + [None] * (n - 2)
    frames = _make(steps, {"a": me, "b": mate}, ball=[(0.0, 0.0, 93.0)] * n, countdown=[0, 1])
    s, play = _one(frames, "a")
    assert play == pytest.approx(6 * DT)
    assert not (set(ROLE_KEYS) & set(s))
    assert "positioning.avg_distance_to_mates" not in s


# ---------- 2 & 3. owner_summary ----------

def test_owner_summary_hides_solo_keys_and_keeps_behind_ball(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    gid, _ = _write_full_1v1_game(con, n=1, playlist=10, team_size=1, assists=0.0, behind=64.0)
    got = stat_list.owner_summary(con, [gid])
    con.close()
    assert got["games"] == 1
    assert not (ALL_SOLO_HIDDEN & set(got["stats"]))
    assert not (ALL_SOLO_HIDDEN & set(got["values"]))
    assert not (ALL_SOLO_HIDDEN & set(got["counts"]))
    assert not (ALL_SOLO_HIDDEN & set(got["default"]))
    assert "positioning.percent_behind_ball" not in got["values"]  # a cut stat
    assert "positioning.avg_distance_to_ball" in got["values"]


def test_owner_summary_mixed_2v2_and_1v1_keeps_2v2_assists_only(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    g2, _ = _write_full_1v1_game(con, n=1, playlist=11, team_size=2, assists=2.0, behind=50.0)
    g1, _ = _write_full_1v1_game(con, n=2, playlist=10, team_size=1, assists=0.0, behind=70.0)
    got = stat_list.owner_summary(con, [g2, g1])
    con.close()
    assert got["games"] == 2
    # assists and behind the ball are cut stats; the kept distance to mates holds in the 2v2 game only
    assert "core.assists" not in got["values"] and "positioning.percent_behind_ball" not in got["values"]
    assert got["counts"]["positioning.avg_distance_to_mates"] == 1
    assert got["counts"]["positioning.avg_distance_to_ball"] == 2


def test_owner_summary_empty_and_private_1v1_edges(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    empty_gid, _, _ = _insert_game(con, n=1, playlist=10, team_size=1)
    assert stat_list.owner_summary(con, [empty_gid])["games"] == 0
    assert stat_list.owner_summary(con, [])["games"] == 0
    # Private match (playlist 6) with team_size=1 and Casual Duel (playlist 1) with team_size=None
    priv_gid, _ = _write_full_1v1_game(con, n=2, playlist=6, team_size=1, assists=0.0)
    cas_gid, _ = _write_full_1v1_game(con, n=3, playlist=1, team_size=None, assists=0.0)
    got = stat_list.owner_summary(con, [priv_gid, cas_gid])
    con.close()
    assert got["games"] == 2
    assert not (ALL_SOLO_HIDDEN & set(got["stats"]))


# ---------- 4. match_stat_list ----------

def test_match_stat_list_1v1_hides_team_chips_and_solo_keys_while_2v2_keeps_them(tmp_path, monkeypatch):
    monkeypatch.setattr(rank_benchmarks, "PLAYLIST_LABELS", {10: "1v1", 11: "2v2", 13: "3v3"})
    cell = {k: {"median": 10.0, "p25": 5.0, "p75": 15.0, "n": 100}
            for k in ("core.assists", "positioning.percent_most_back", "positioning.percent_behind_ball", "core.goals")}
    _write_baseline(tmp_path, monkeypatch, {
        "10": {"champion": {"n_replays": 100, "stats": cell}},
        "11": {"champion": {"n_replays": 100, "stats": cell}},
    })
    con = db.connect(tmp_path / "backpost.db")
    g1, _ = _write_full_1v1_game(con, n=1, playlist=10, team_size=1, with_teams=True)
    g2, _ = _write_full_1v1_game(con, n=2, playlist=11, team_size=2, with_teams=True)

    solo = stat_list.match_stat_list(con, g1)
    assert solo["ok"] is True
    assert {p["id"] for p in solo["players"]} == {OWNER, OPP}
    assert all(p["kind"] == "player" for p in solo["players"])
    assert set(solo["values"]) == {OWNER, OPP}
    assert not (ALL_SOLO_HIDDEN & set(solo["stats"]))
    assert not (ALL_SOLO_HIDDEN & set(solo["baseline"]))
    for pid in (OWNER, OPP):
        assert not (ALL_SOLO_HIDDEN & set(solo["values"][pid]))
        assert not (ALL_SOLO_HIDDEN & set(solo["variance"].get(pid, {})))
    assert "positioning.avg_distance_to_ball" in solo["stats"]  # a kept stat

    duo = stat_list.match_stat_list(con, g2)
    assert duo["ok"] is True
    assert {"team:0", "team:1"} <= {p["id"] for p in duo["players"]}
    assert ALL_SOLO_HIDDEN & set(stat_list.KEPT) <= set(duo["stats"])  # the kept ones
    con.close()


def test_match_stat_list_1v1_only_team_rows_returns_empty(tmp_path):
    con = db.connect(tmp_path / "backpost.db")
    gid, mk, stamp = _insert_game(con, n=1, playlist=10, team_size=1)
    rows = (_player_rows("team:0", {"core.goals": 2.0}, is_owner=False, team=0, name=None)
            + _player_rows("team:1", {"core.goals": 1.0}, is_owner=False, team=1, name=None))
    stats_store.write_stats(con, mk, rows, "subtr", "v1", played_at=stamp)
    con.commit()
    got = stat_list.match_stat_list(con, gid)
    con.close()
    assert got["ok"] is True
    assert got["players"] == []
    assert got["values"] == {}


# ---------- 5. owner_stat_keys ----------

def test_owner_stat_keys_1v1_filters_hidden_keys_and_default_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(matches, "MMR_PLAYLISTS", {10: "1v1", 11: "2v2", 13: "3v3"})
    # Point baseline to a missing file so quick_keys falls back to DEFAULT_KEYS (which includes percent_most_back)
    monkeypatch.setattr(stat_list, "BASELINE_FILE", tmp_path / "missing.json")
    stat_list._BASELINE_CACHE.clear()
    con = db.connect(tmp_path / "backpost.db")
    _write_full_1v1_game(con, n=1, playlist=10, team_size=1)
    got_1v1 = stat_list.owner_stat_keys(con, "1v1")
    got_all = stat_list.owner_stat_keys(con, None)
    con.close()
    assert got_1v1["ok"] is True and got_1v1["playlist"] == "1v1"
    assert not (ALL_SOLO_HIDDEN & set(got_1v1["stats"]))
    assert "positioning.percent_most_back" not in got_1v1["default"]
    assert "positioning.avg_distance_to_ball" in got_1v1["stats"]
    assert got_1v1["default"] == [k for k in stat_list.quick_keys() if k in got_1v1["stats"]]
    # playlist=None filters nothing
    assert ALL_SOLO_HIDDEN & set(stat_list.KEPT) <= set(got_all["stats"])


# ---------- 6. stat_views ----------

def test_stat_views_1v1_hides_solo_keys_across_owner_games_usual_band_and_records(tmp_path, monkeypatch):
    monkeypatch.setattr(matches, "MMR_PLAYLISTS", {10: "1v1", 11: "2v2", 13: "3v3"})
    monkeypatch.setattr(rank_benchmarks, "PLAYLIST_LABELS", {10: "1v1", 11: "2v2", 13: "3v3"})
    cell = {
        "core.assists": {"median": 0.5, "p25": 0.0, "p75": 1.0, "n": 100},
        "positioning.percent_most_back": {"median": 33.0, "p25": 28.0, "p75": 38.0, "n": 100},
        "positioning.percent_behind_ball": {"median": 60.0, "p25": 50.0, "p75": 70.0, "n": 100},
        "core.goals": {"median": 3.0, "p25": 2.0, "p75": 4.0, "n": 100},
        "positioning.avg_distance_to_ball": {"median": 2400.0, "p25": 2200.0, "p75": 2600.0, "n": 100},
    }
    _write_baseline(tmp_path, monkeypatch, {
        "10": {"champion": {"n_replays": 100, "stats": cell}},
    })
    con = db.connect(tmp_path / "backpost.db")
    # 12 earlier 1v1 games + 2 session 1v1 games, with varying values on both hidden and kept keys
    session_ids = []
    for i in range(14):
        when = NOW - timedelta(days=15 - i)
        in_session = i >= 12
        gid, _ = _write_full_1v1_game(
            con, n=i + 1, playlist=10, team_size=1, when=when,
            assists=float(10 if in_session else (i % 3)),
            behind=80.0 if in_session else 55.0 + (i % 4),
            goals=float(8 if in_session else 2 + (i % 3)),
            role_val=float(50.0 if in_session else 10.0 + (i % 5)),
        )
        if in_session:
            session_ids.append(gid)

    games = stat_views.owner_games(con)
    assert len(games) == 14
    for g in games:
        assert not (ALL_SOLO_HIDDEN & set(g["values"]))
        assert "positioning.avg_distance_to_ball" in g["values"]  # a kept stat

    usual = stat_views.session_usual(con, session_ids)
    assert usual is not None and usual["state"] == "ready"
    assert not (ALL_SOLO_HIDDEN & {r["key"] for r in usual["rows"]})

    band = stat_views.band_position(con, "1v1", "all", now=NOW.astimezone())
    assert band["state"] == "ready"
    band_keys = {s["key"] for s in band["stats"]}
    assert not (ALL_SOLO_HIDDEN & band_keys)
    assert "positioning.avg_distance_to_ball" in band_keys  # a kept stat

    records = stat_views.new_highest(con, session_ids)
    assert not (ALL_SOLO_HIDDEN & {r["key"] for r in records})
    con.close()


# ---------- 7. ssl_ranking and quick_keys ----------

def test_ssl_ranking_and_quick_keys_ignore_solo_playlist(tmp_path, monkeypatch):
    spec = {
        "boost.amount_collected": (1000.0, 100.0, 50.0),
        "boost.amount_stolen": (200.0, 30.0, 20.0),
        "movement.avg_speed": (1200.0, 60.0, 40.0),
        "positioning.percent_behind_ball": (50.0, 3.0, 5.0),
        "positioning.percent_most_back": (30.0, 2.0, 4.0),
        "core.goals": (1.0, 0.5, 1.0),
        "demo.inflicted": (0.5, 0.2, 0.5),
    }
    block_11 = _make_ladder_block(spec)
    block_13 = _make_ladder_block(spec)
    # Case A: no "10" block in baseline file
    path_no_10 = _write_baseline(tmp_path, monkeypatch, {"11": block_11, "13": block_13})
    monkeypatch.setattr(rank_benchmarks, "PLAYLIST_LABELS", {11: "2v2", 13: "3v3"})
    expected_rank = stat_list.ssl_ranking(path_no_10)
    expected_quick = stat_list.quick_keys(path_no_10)
    assert expected_rank

    monkeypatch.setattr(rank_benchmarks, "PLAYLIST_LABELS", {10: "1v1", 11: "2v2", 13: "3v3"})
    assert stat_list.ssl_ranking(path_no_10) == expected_rank
    assert stat_list.quick_keys(path_no_10) == expected_quick

    # Case B: "10" block present but missing positioning.percent_most_back and with shifted numbers
    partial_spec = {k: (v[0] + 500.0, v[1] * 3.0, v[2])
                    for k, v in spec.items() if k != "positioning.percent_most_back"}
    path_partial_10 = _write_baseline(tmp_path, monkeypatch, {
        "10": _make_ladder_block(partial_spec), "11": block_11, "13": block_13,
    })
    assert stat_list.ssl_ranking(path_partial_10) == expected_rank
    assert stat_list.quick_keys(path_partial_10) == expected_quick


# ---------- 8. debrief_ui ----------

def _live_board(tmp_path, monkeypatch, *, playlist, mode, line=None):
    monkeypatch.chdir(tmp_path)
    now, ops = [100.0], []
    board = debrief_ui.DebriefController(clock=lambda: now[0], sink=ops.append, playlists=[playlist],
                                         chords={"report": "ctrl+shift+r", "hide": "ctrl+shift+f8"})
    board.rl_running = lambda: True
    info = {"match_guid": GUID_BASE + "99", "playlist": playlist, "own": 3, "opp": 2, "overtime": False,
            "line": dict(LINE if line is None else line), "owner_team": 0, "mode": mode,
            "ended_at": 1790000000.0, "goals": []}
    board.on_message(("ended", info))
    return board


def test_debrief_ui_solo_helpers_and_live_report(tmp_path, monkeypatch):
    assert debrief_ui.pill_fact(LINE, solo=True) == "0 goals, 1 save, 3 shots"
    assert debrief_ui.pill_fact({**LINE, "assists": None}, solo=True) == "0 goals, 1 save, 3 shots"
    assert debrief_ui.pill_fact(LINE, solo=False) == "0 goals, 0 assists, 1 save, 3 shots"

    rows_10 = debrief_ui.live_rows({}, LINE, 10)
    assert [r["metric"] for r in rows_10] == ["score", "goals", "shots", "saves"]
    rows_11 = debrief_ui.live_rows({}, LINE, 11)
    assert [r["metric"] for r in rows_11] == ["score", "goals", "shots", "saves", "assists"]
    rows_bool = debrief_ui.live_rows({}, LINE, True)
    assert [r["metric"] for r in rows_bool] == ["score", "goals", "shots", "saves", "assists"]

    hl_solo = debrief_ui.live_headline([], {"word": "Win", "own": 3, "opp": 2}, LINE, solo=True)
    assert "assist" not in hl_solo["sub"].lower()
    assert hl_solo["sub"] == "Score 226 · 0 goals · 1 save · 3 shots"

    # Live report for playlist 10 with mode "1v1"
    board_10 = _live_board(tmp_path, monkeypatch, playlist=10, mode="1v1")
    p10 = board_10.payload
    assert p10["pill_fact"] == "0 goals, 1 save, 3 shots"
    assert "assists" not in [r["metric"] for r in p10["live_metrics"]]
    assert "assist" not in p10["live_headline"]["sub"].lower()
    assert "assists" not in p10["line"]  # no assists in the live 1v1 count line

    # Live report for playlist 10 with bad mode "other": fixed playlist mode wins -> still 1v1
    board_10_other = _live_board(tmp_path, monkeypatch, playlist=10, mode="other")
    assert "assists" not in [r["metric"] for r in board_10_other.payload["live_metrics"]]
    assert "assist" not in board_10_other.payload["pill_fact"].lower()

    # Live report for playlist 11 with live mode "1v1": fixed playlist mode wins -> keeps assists
    board_11_left = _live_board(tmp_path, monkeypatch, playlist=11, mode="1v1")
    p11 = board_11_left.payload
    assert "assists" in [r["metric"] for r in p11["live_metrics"]]
    assert "assists" in p11["line"]  # the 2v2 live count line keeps assists
    assert "0 assists" in p11["pill_fact"]
    assert "0 assists" in p11["live_headline"]["sub"]
