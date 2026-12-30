"""Tests for per-player boost series in match_detail, version-1 compatibility, and the 1410 uu/s Slow/Fast border."""
from __future__ import annotations

import json
import zlib
from pathlib import Path

import pytest

from backpost import backfill, db, match_store, matches, pipeline, replay, report_data
from backpost.config import Config
from backpost.metrics import METRICS

OWNER = "Epic:me"
PLAYERS = [
    (OWNER, "Player One", 0, 2, 420),
    ("Epic:m1", "Mate One", 0, 1, 310),
    ("Epic:m2", "Mate Two", 0, 0, 200),
    ("Epic:o1", "Opp One", 1, 1, 350),
    ("Epic:o2", "Opp Two", 1, 0, 240),
    ("Epic:o3", "Opp Three", 1, 0, 180),
]
GUID = "701FD474FA4E000091DAED91B6DC60F5"


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))


def _frame(boost_raw: float | None, speed_x: float = 1500.0, x: float = 100.0, y: float = 200.0) -> dict:
    data = {
        "rigid_body": {
            "sleeping": False,
            "location": {"x": x, "y": y, "z": 17.0},
            "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
            "linear_velocity": {"x": speed_x, "y": 0.0, "z": 0.0},
            "angular_velocity": {"x": 0.0, "y": 0.0, "z": 0.0},
        },
        "boost_amount": boost_raw,
        "boost_active": False,
        "powerslide_active": False,
        "dodge_active": False,
        "double_jump_active": False,
        "jump_active": False,
    }
    return {"Data": data}


def _build_3v3_frames(
    boost_by_pid: dict[str, list[float | None]] | None = None,
    *,
    omit_frames_for: set[str] | None = None,
    empty_frames_for: set[str] | None = None,
    speed_x: float = 1500.0,
) -> dict:
    """Hand-built 3v3 frames (6 players, 5 frames across seconds 0..4, 1 goal at frame 2)."""
    omit = omit_frames_for or set()
    empty = empty_frames_for or set()
    # 6 frames at t = 0..5 -> seconds_remaining = 300..295 -> clock = 0..5 (frames 0..4 in play)
    meta_frames = [
        {"time": float(i), "seconds_remaining": 300 - i, "is_overtime": False, "replicated_game_state_name": 42}
        for i in range(6)
    ]
    ball_frames = [
        {"Data": {"rigid_body": {
            "sleeping": False,
            "location": {"x": 500.0, "y": 500.0, "z": 93.0},
            "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
            "linear_velocity": {"x": 100.0, "y": 100.0, "z": 0.0},
            "angular_velocity": {"x": 0.0, "y": 0.0, "z": 0.0},
        }}}
        for _ in range(6)
    ]
    default_boost = {
        OWNER: [85.0, 170.0, 255.0, 127.5, 0.0, 0.0],
        "Epic:m1": [85.0, 85.0, 170.0, 255.0, 85.0, 85.0],
        "Epic:m2": [170.0, 170.0, 85.0, 0.0, 170.0, 170.0],
        "Epic:o1": [255.0, 170.0, 85.0, 85.0, 255.0, 255.0],
        "Epic:o2": [0.0, 85.0, 170.0, 170.0, 0.0, 0.0],
        "Epic:o3": [127.5, 127.5, 127.5, 255.0, 127.5, 127.5],
    }
    if boost_by_pid is not None:
        default_boost.update(boost_by_pid)

    def _entry(pid, name, goals, score):
        platform, val = pid.split(":", 1)
        return {
            "remote_id": {platform: val},
            "name": name,
            "stats": {"Goals": goals, "Shots": goals + 1, "Saves": 1, "Assists": 0, "Score": score, "bBot": False},
        }

    team_zero = [_entry(pid, name, g, s) for pid, name, t, g, s in PLAYERS if t == 0]
    team_one = [_entry(pid, name, g, s) for pid, name, t, g, s in PLAYERS if t == 1]

    player_frames = []
    for pid, _name, _team, _g, _s in PLAYERS:
        if pid in omit:
            continue
        platform, val = pid.split(":", 1)
        if pid in empty:
            pfs = []
        else:
            vals = default_boost[pid]
            pfs = [_frame(v, speed_x=speed_x) for v in vals]
        player_frames.append(({platform: val}, {"frames": pfs}))

    return {
        "meta": {
            "team_zero": team_zero,
            "team_one": team_one,
            "all_headers": [
                ["Playlist", 13],
                ["MatchType", "Online"],
                ["TeamSize", 3],
                ["Date", "2026-11-28 20-00-00"],
                ["TotalSecondsPlayed", 300.0],
                ["Team0Score", 3],
                ["Team1Score", 1],
                ["MapName", "stadium_p"],
                ["MatchGUID", GUID],
                ["Goals", [
                    {"frame": 2, "PlayerTeam": 0, "PlayerName": "Player One"},
                    {"frame": 3, "PlayerTeam": 1, "PlayerName": "Opp One"},
                ]],
            ],
        },
        "frame_data": {
            "metadata_frames": meta_frames,
            "ball_data": {"frames": ball_frames},
            "players": player_frames,
        },
    }


def _replay_info(path: Path) -> replay.ReplayInfo:
    return replay.ReplayInfo(
        path=str(path),
        playlist_id=13,
        match_type="Online",
        team_size=3,
        date="2026-11-28 20-00-00",
        total_seconds=300.0,
        team0_score=3,
        team1_score=1,
        players=[
            replay.Player(remote_id=pid, name=name, team=team, is_bot=False,
                          goals=g, shots=g + 1, saves=1, assists=0, score=s)
            for pid, name, team, g, s in PLAYERS
        ],
        record_fps=30.0,
        match_guid=GUID,
    )


def _insert_game(con, path: str | None, *, guid: str = GUID, n: int = 1) -> int:
    row = {m: 1.0 for m in METRICS}
    row.update(
        path=path, player_id=OWNER, played_at=f"2026-11-28 20-0{n}-00", playlist_id=13, team_size=3,
        duration_s=300.0, won=1, own_score=3, opp_score=1, active_seconds=290.0, match_guid=guid,
        game_key=f"guid:{guid}|{OWNER}#{n}",
    )
    gid = db.insert_game(con, row)
    con.commit()
    return gid


def _write_v1_detail(con, game_id: int, detail_v2: dict) -> dict:
    """Write a version-1 row (no boost_players or heat_players, version=1) directly into match_detail."""
    v1 = {k: v for k, v in detail_v2.items() if k not in ("boost_players", "heat_players")}
    v1["version"] = 1
    blob = zlib.compress(json.dumps(v1, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 6)
    con.execute(
        "INSERT OR REPLACE INTO match_detail (game_id, match_key, detail_version, payload, error, written_at) "
        "VALUES (?, ?, 1, ?, NULL, '2026-11-28T20:05:00')",
        (game_id, GUID, blob),
    )
    con.commit()
    return v1


def test_pipeline_3v3_stores_v2_boost_players_and_match_detail_answers_players_and_teams(tmp_path, monkeypatch):
    """A 3v3 replay processed by the pipeline stores a version-2 row with 6 boost_players series;
    match_detail answers 6 players, 2 team average series, goals_key == scorers, and series == owner's series."""
    replay_path = tmp_path / "match3v3.replay"
    replay_path.write_bytes(b"replay-bytes")
    frames = _build_3v3_frames()
    info = _replay_info(replay_path)
    monkeypatch.setattr(replay, "load_info", lambda _p: info)
    monkeypatch.setattr(replay, "load_frames", lambda _p: frames)
    monkeypatch.setattr(backfill, "load_info", lambda _p: info)
    monkeypatch.setattr(backfill, "load_frames", lambda _p: frames)

    con = db.connect(tmp_path / "backpost.db")
    cfg = Config(player_ids=[OWNER], playlists=[13], data_dir=str(tmp_path))
    reports = tmp_path / "reports"
    try:
        res = pipeline.process_game(cfg, con, replay_path, outputs=False)
        assert res.qualifying and res.game_id is not None, res
        gid = res.game_id

        row_ver = con.execute("SELECT detail_version FROM match_detail WHERE game_id = ?", (gid,)).fetchone()
        assert row_ver == (match_store.DETAIL_VERSION,)
        state, stored = match_store.lookup(con, {"id": gid, "path": str(replay_path)})
        assert state == match_store.READY and stored["version"] == match_store.DETAIL_VERSION
        assert len(stored["boost_players"]) == 6
        assert [(bp["id"], bp["name"], bp["team"]) for bp in stored["boost_players"]] == [
            (pid, name, team) for pid, name, team, _g, _s in PLAYERS
        ]

        page = matches.match_detail(con, gid, reports, cfg)
        assert page["ok"] and page["detail_state"] == "ready"
        flow = page["flow"]
        assert len(flow["players"]) == 6
        assert [(p["id"], p["name"], p["team"], p["own"]) for p in flow["players"]] == [
            (pid, name, "blue" if team == 0 else "orange", pid == OWNER)
            for pid, name, team, _g, _s in PLAYERS
        ]
        owner_entry = next(p for p in flow["players"] if p["own"])
        assert flow["series"] == owner_entry["series"] and flow["series"]
        assert set(flow["teams"]) == {"blue", "orange"}
        # Second 0: blue raw [85, 85, 170] -> [33.3, 33.3, 66.7] -> mean 44.4
        # Second 0: orange raw [255, 0, 127.5] -> [100.0, 0.0, 50.0] -> mean 50.0
        assert flow["teams"]["blue"][0] == [0, 44.4]
        assert flow["teams"]["orange"][0] == [0, 50.0]
        assert len(flow["teams"]["blue"]) == len(flow["series"])
        assert len(flow["teams"]["orange"]) == len(flow["series"])
        assert flow["goals_key"] == flow["scorers"] == {"blue": ["Player One"], "orange": ["Opp One"]}
    finally:
        con.close()


def test_player_with_no_frames_gets_empty_series_and_team_mean_handles_none_gaps(tmp_path):
    """A player with no frames gets []; team average uses only players with a value at each second, None where none."""
    frames = _build_3v3_frames(
        boost_by_pid={
            OWNER: [None, 255.0, 127.5, 0.0, 255.0, 255.0],
            "Epic:m1": [None, None, 255.0, 127.5, 0.0, 0.0],
            "Epic:o1": [None, None, None, None, None, None],
            "Epic:o2": [None, None, None, None, None, None],
        },
        empty_frames_for={"Epic:m2"},
        omit_frames_for={"Epic:o3"},
    )
    detail = match_store.derive(frames, OWNER)
    by_id = {bp["id"]: bp["series"] for bp in detail["boost_players"]}
    assert by_id["Epic:m2"] == []
    assert by_id["Epic:o3"] == []

    con = db.connect(tmp_path / "backpost.db")
    try:
        replay_path = tmp_path / "gap.replay"
        replay_path.write_bytes(b"x")
        gid = _insert_game(con, str(replay_path))
        match_store.write(con, gid, detail)
        con.commit()
        page = matches.match_detail(con, gid, tmp_path / "reports")
        teams = page["flow"]["teams"]
        # Blue second 0: owner None, m1 None, m2 [] -> None
        # Blue second 1: owner 100.0, m1 None -> 100.0
        # Blue second 2: owner 50.0, m1 100.0 -> 75.0
        assert teams["blue"][0] == [0, None]
        assert teams["blue"][1] == [1, 100.0]
        assert teams["blue"][2] == [2, 75.0]
        # Orange: o1/o2 have all None, o3 has [] -> all None
        assert all(v is None for _s, v in teams["orange"])
    finally:
        con.close()


def test_v1_row_serves_old_detail_while_pending_queues_once_and_rebuilds_to_v2(tmp_path, monkeypatch):
    """A version-1 row with replay on disk answers owner series, goals, Positioning, Speed, and played_length
    as before, reads pending, queues one rebuild, and after rebuild answers players and teams."""
    replay_path = tmp_path / "v1.replay"
    replay_path.write_bytes(b"replay")
    frames = _build_3v3_frames()
    v2_direct = match_store.derive(frames, OWNER)

    con = db.connect(tmp_path / "backpost.db")
    try:
        gid = _insert_game(con, str(replay_path))
        v1 = _write_v1_detail(con, gid, v2_direct)

        queued: list[int] = []
        monkeypatch.setattr(match_store, "request", lambda _con, g: queued.append(g) or True)

        state, looked = match_store.lookup(con, {"id": gid, "path": str(replay_path)})
        assert state == match_store.PENDING and looked == v1
        assert matches.played_text(con, {"id": gid, "path": str(replay_path)}) == "0:05 played"

        page = matches.match_detail(con, gid, tmp_path / "reports")
        assert page["detail_state"] == "pending"
        assert queued == [gid]
        assert page["hero"]["played"] == "0:05 played"
        assert page["flow"]["series"] == v1["boost"]
        assert page["flow"]["players"] == [] and page["flow"]["teams"] == {}
        assert [g["scorer"] for g in page["goals"]] == ["Player One", "Opp One"]
        assert page["positioning"]["heat_cells"] == v1["cells"] and page["positioning"]["heat_cells"]
        assert len(page["speed"]["bars"]) == 3

        assert match_store.rebuild(con, gid, loader=lambda _p: frames) is True
        con.commit()

        after = matches.match_detail(con, gid, tmp_path / "reports")
        assert after["detail_state"] == "ready"
        assert after["hero"]["played"] == "0:05 played"
        assert len(after["flow"]["players"]) == 6
        assert set(after["flow"]["teams"]) == {"blue", "orange"}
        assert after["flow"]["series"] == v2_direct["boost"]
    finally:
        con.close()


def test_v1_row_missing_file_reads_ready_and_failed_rebuild_preserves_old_payload(tmp_path, monkeypatch):
    """A v1 row whose replay file is gone reads READY with its old detail; a failed rebuild of a v1 row keeps
    the old payload readable at detail_version=2 with error text and is not queued again on next open."""
    frames = _build_3v3_frames()
    v2_direct = match_store.derive(frames, OWNER)
    con = db.connect(tmp_path / "backpost.db")
    try:
        # 1. File gone -> READY with old detail, no rebuild queued
        gone = tmp_path / "gone.replay"
        gid_gone = _insert_game(con, str(gone), guid=GUID[:-1] + "1", n=1)
        v1_gone = _write_v1_detail(con, gid_gone, v2_direct)

        queued: list[int] = []
        monkeypatch.setattr(match_store, "request", lambda _con, g: queued.append(g) or True)

        state, detail = match_store.lookup(con, {"id": gid_gone, "path": str(gone)})
        assert state == match_store.READY and detail == v1_gone
        page = matches.match_detail(con, gid_gone, tmp_path / "reports")
        assert page["detail_state"] == "ready" and queued == []
        assert page["flow"]["series"] == v1_gone["boost"]
        assert page["flow"]["players"] == [] and page["flow"]["teams"] == {}
        assert page["hero"]["played"] == "0:05 played"

        # 2. File present, rebuild fails on parse -> old payload kept at version 2 with error, not requeued
        broken = tmp_path / "broken.replay"
        broken.write_bytes(b"corrupt")
        gid_fail = _insert_game(con, str(broken), guid=GUID[:-1] + "2", n=2)
        v1_fail = _write_v1_detail(con, gid_fail, v2_direct)

        def _bad_loader(_p):
            raise replay.ParseError("boom")

        assert match_store.rebuild(con, gid_fail, loader=_bad_loader) is False
        con.commit()

        ver, err = con.execute("SELECT detail_version, error FROM match_detail WHERE game_id = ?",
                               (gid_fail,)).fetchone()
        assert ver == match_store.DETAIL_VERSION and err and "ParseError: boom" in err
        state2, detail2 = match_store.lookup(con, {"id": gid_fail, "path": str(broken)})
        assert state2 == match_store.READY and detail2 == v1_fail

        page2 = matches.match_detail(con, gid_fail, tmp_path / "reports")
        assert page2["detail_state"] == "ready" and queued == []
        assert page2["flow"]["series"] == v1_fail["boost"]
        assert page2["hero"]["played"] == "0:05 played"
        assert match_store.has_current(con, gid_fail) is True

        def _no_frames(guid):
            return lambda _p: {"meta": {"all_headers": [("MatchGUID", guid)]}}

        # 3. File present, rebuild fails inside derive() -> old payload also preserved
        broken2 = tmp_path / "broken2.replay"
        broken2.write_bytes(b"corrupt2")
        gid_drv = _insert_game(con, str(broken2), guid=GUID[:-1] + "3", n=3)
        v1_drv = _write_v1_detail(con, gid_drv, v2_direct)
        assert match_store.rebuild(con, gid_drv, loader=_no_frames(GUID[:-1] + "3")) is False
        con.commit()
        state3, detail3 = match_store.lookup(con, {"id": gid_drv, "path": str(broken2)})
        assert state3 == match_store.READY and detail3 == v1_drv
        assert con.execute("SELECT error FROM match_detail WHERE game_id = ?", (gid_drv,)).fetchone()[0].startswith(
            "KeyError")  # the derivation failed, not the match check

        # 4. A derive failure with no older detail to keep raises as before: no header-only row hides the game
        broken3 = tmp_path / "broken3.replay"
        broken3.write_bytes(b"corrupt3")
        gid_new = _insert_game(con, str(broken3), guid=GUID[:-1] + "4", n=4)
        with pytest.raises(KeyError):
            match_store.rebuild(con, gid_new, loader=_no_frames(GUID[:-1] + "4"))
        con.rollback()
        assert con.execute("SELECT 1 FROM match_detail WHERE game_id = ?", (gid_new,)).fetchone() is None
        assert match_store.has_current(con, gid_new) is False
    finally:
        con.close()


def test_unreadable_v1_payload_keeps_pending_or_unavailable_rule(tmp_path):
    """An unreadable v1 payload returns (PENDING, None) when the file exists, (UNAVAILABLE, None) when gone."""
    con = db.connect(tmp_path / "backpost.db")
    try:
        present = tmp_path / "present.replay"
        present.write_bytes(b"x")
        gid = _insert_game(con, str(present))
        con.execute("INSERT INTO match_detail (game_id, detail_version, payload, written_at) VALUES (?, 1, ?, 'x')",
                    (gid, b"not zlib"))
        con.commit()
        assert match_store.lookup(con, {"id": gid, "path": str(present)}) == (match_store.PENDING, None)
        assert match_store.lookup(con, {"id": gid, "path": str(tmp_path / "missing.replay")}) == (
            match_store.UNAVAILABLE, None)
    finally:
        con.close()


def test_live_only_and_header_only_matches_answer_empty_players_and_teams(tmp_path, monkeypatch):
    """A live-only match (no replay) and a header-only detail answer players: [], teams: {}, series: []."""
    con = db.connect(tmp_path / "backpost.db")
    try:
        gid_live = _insert_game(con, None, guid=GUID[:-1] + "4", n=1)
        page_live = matches.match_detail(con, gid_live, tmp_path / "reports")
        assert page_live["ok"] and page_live["detail_state"] == "unavailable"
        assert page_live["flow"]["series"] == []
        assert page_live["flow"]["players"] == []
        assert page_live["flow"]["teams"] == {}
        assert page_live["flow"]["goals_key"] == {"blue": [], "orange": []}

        replay_path = tmp_path / "hdr.replay"
        replay_path.write_bytes(b"hdr")
        monkeypatch.setattr(replay, "load_info", lambda _p: _replay_info(replay_path))
        hdr = match_store.header_detail(replay_path)
        assert hdr["version"] == match_store.DETAIL_VERSION and hdr["boost_players"] == [] and hdr["heat_players"] == []
        gid_hdr = _insert_game(con, str(replay_path), guid=GUID[:-1] + "5", n=2)
        match_store.write(con, gid_hdr, hdr)
        con.commit()
        page_hdr = matches.match_detail(con, gid_hdr, tmp_path / "reports")
        assert page_hdr["detail_state"] == "unavailable"
        assert page_hdr["flow"]["series"] == []
        assert page_hdr["flow"]["players"] == []
        assert page_hdr["flow"]["teams"] == {}
    finally:
        con.close()


def test_backfill_dry_run_lists_every_v1_row_as_to_parse(tmp_path):
    """match_store.backfill(..., dry_run=True) lists every v1 row with a replay file as to parse, skipping v2."""
    frames = _build_3v3_frames()
    v2 = match_store.derive(frames, OWNER)
    con = db.connect(tmp_path / "backpost.db")
    try:
        r1 = tmp_path / "old1.replay"
        r2 = tmp_path / "old2.replay"
        r3 = tmp_path / "cur.replay"
        for p in (r1, r2, r3):
            p.write_bytes(b"x")
        g1 = _insert_game(con, str(r1), guid=GUID[:-1] + "a", n=1)
        g2 = _insert_game(con, str(r2), guid=GUID[:-1] + "b", n=2)
        g3 = _insert_game(con, str(r3), guid=GUID[:-1] + "c", n=3)
        g4 = _insert_game(con, str(tmp_path / "gone.replay"), guid=GUID[:-1] + "d", n=4)
        _write_v1_detail(con, g1, v2)
        _write_v1_detail(con, g2, v2)
        match_store.write(con, g3, v2)
        _write_v1_detail(con, g4, v2)
        con.commit()

        lines: list[str] = []
        res = match_store.backfill(con, dry_run=True, rl_up=lambda: False, out=lines.append)
        assert res["todo"] == 2 and res["current"] == 1 and res["missing"] == 1
        joined = "\n".join(lines)
        assert f"game {g1}: old1.replay" in joined and f"game {g2}: old2.replay" in joined
        assert f"game {g3}:" not in joined
    finally:
        con.close()


def test_slow_speed_border_is_1410_uu_per_s():
    """SLOW_SPEED is 1410 uu/s: 1405 counts as slow, 1410 counts as boost (Fast), and _speed_tab labels 51 km/h."""
    times = [0.0, 1.0, 2.0, 3.0]
    pframes = [_frame(100.0, speed_x=1405.0), _frame(100.0, speed_x=1410.0),
               _frame(100.0, speed_x=2200.0), _frame(100.0, speed_x=0.0)]
    _cells, speed = report_data._heat_and_speed(times, pframes, team=0)
    assert speed == {"slow": 1.0, "boost": 1.0, "supersonic": 1.0}, speed
    game = {"playlist_id": 13, "percent_supersonic_speed": 33.3}
    tab = report_data._speed_tab(game, speed)
    ranges = {b["key"]: b["range"] for b in tab["bars"]}
    assert ranges["slow"] == "under 51 km/h"
    assert ranges["boost"] == "51 to 79 km/h"


def test_heat_players_team1_orientation_and_owner_equals_cells():
    """With distinct uneven positions and user on team 1, every player's grid has the user's goal as row 0
    and the user's heat_players entry equals detail['cells']."""
    frames = _build_3v3_frames()
    # User is Epic:o1 on team 1 (orange goal is at y = +5120 -> row 0 when oriented to team 1)
    user_team1 = "Epic:o1"
    positions = {
        "Epic:o1": [(-1000.0, 4800.0)] * 6,   # user near orange goal -> yi = 0
        "Epic:o2": [(1500.0, 0.0)] * 6,      # teammate at midfield -> yi = 8
        "Epic:o3": [(2500.0, -4800.0)] * 6,  # teammate near blue goal -> yi = 15
        OWNER: [(-2500.0, 4800.0)] * 6,      # opponent near orange (user's) goal -> yi = 0
        "Epic:m1": [(2000.0, -4800.0)] * 6,  # opponent near blue goal -> yi = 15
        "Epic:m2": [(-500.0, 2000.0), (-500.0, 2000.0), (500.0, -2000.0),
                    (500.0, -2000.0), (500.0, -2000.0), (500.0, -2000.0)],
    }
    new_players = []
    for rid, data in frames["frame_data"]["players"]:
        pid = replay.remote_id_str(rid)
        pfs = [_frame(120.0, x=px, y=py) for px, py in positions[pid]]
        new_players.append((rid, {"frames": pfs}))
    frames["frame_data"]["players"] = new_players

    detail = match_store.derive(frames, user_team1)
    by_id = {hp["id"]: hp for hp in detail["heat_players"]}
    assert len(by_id) == 6
    assert by_id[user_team1]["cells"] == detail["cells"] and detail["cells"]
    # User (team 1, y=+4800) and opponent (team 0, y=+4800) both land in row 0 (user's goal)
    assert all(yi == 0 for _xi, yi, _s in by_id[user_team1]["cells"])
    assert all(yi == 0 for _xi, yi, _s in by_id[OWNER]["cells"])
    # Opponent near blue goal (y=-4800) and teammate near blue goal (y=-4800) both land in row 15
    assert all(yi == 15 for _xi, yi, _s in by_id["Epic:m1"]["cells"])
    assert all(yi == 15 for _xi, yi, _s in by_id["Epic:o3"]["cells"])
    # Teammate at midfield (y=0) lands in row 8
    assert all(yi == 8 for _xi, yi, _s in by_id["Epic:o2"]["cells"])


def test_heat_players_omit_empty_and_bad_frames_preserve_owner_detail():
    """Omitted frames, empty frames, and one player's bad frames get cells: [] while owner's detail is kept."""
    frames = _build_3v3_frames(empty_frames_for={"Epic:m2"}, omit_frames_for={"Epic:o3"})
    # Corrupt Epic:o2's frame location so _heat_cells raises TypeError for that player only
    for rid, data in frames["frame_data"]["players"]:
        if replay.remote_id_str(rid) == "Epic:o2":
            data["frames"][0]["Data"]["rigid_body"]["location"]["x"] = "bad"
    detail = match_store.derive(frames, OWNER)
    by_id = {hp["id"]: hp["cells"] for hp in detail["heat_players"]}
    assert by_id[OWNER] == detail["cells"] and detail["cells"]
    assert detail["boost"] and detail["goals"] and detail["speed"]
    assert by_id["Epic:m2"] == []
    assert by_id["Epic:o3"] == []
    assert by_id["Epic:o2"] == []
    assert by_id["Epic:m1"] and by_id["Epic:o1"]


def test_positioning_payload_players_teams_thirds_and_you_only_fallback(tmp_path):
    """Positioning payload builds per-player grids/thirds and team sums/thirds; missing heat_players falls back
    to You only regardless of detail version."""
    from backpost import site_stats, stats_store

    frames = _build_3v3_frames()
    # Give players distinct cells so team sum is non-trivial
    coords = {
        OWNER: (100.0, -4000.0),
        "Epic:m1": (100.0, -4000.0),
        "Epic:m2": (1000.0, 1000.0),
        "Epic:o1": (-1000.0, 4000.0),
        "Epic:o2": (-1000.0, 4000.0),
        "Epic:o3": (-2000.0, 0.0),
    }
    frames["frame_data"]["players"] = [
        (rid, {"frames": [_frame(100.0, x=coords[replay.remote_id_str(rid)][0],
                                 y=coords[replay.remote_id_str(rid)][1]) for _ in range(6)]})
        for rid, _data in frames["frame_data"]["players"]
    ]
    detail = match_store.derive(frames, OWNER)

    con = db.connect(tmp_path / "backpost.db")
    try:
        replay_path = tmp_path / "pos.replay"
        replay_path.write_bytes(b"x")
        gid = _insert_game(con, str(replay_path))
        match_store.write(con, gid, detail)
        # Write uneven site_aligned thirds for every player (seconds + percents)
        thirds_data = {
            OWNER: (100.0, 60.0, 40.0),     # 200s -> 50.0, 30.0, 20.0
            "Epic:m1": (40.0, 40.0, 20.0),  # 100s -> 40.0, 40.0, 20.0
            "Epic:m2": (60.0, 80.0, 60.0),  # 200s -> 30.0, 40.0, 30.0
            # Own team total: def=200, neu=180, off=120, total=500 -> 40.0, 36.0, 24.0
            "Epic:o1": (120.0, 90.0, 90.0),  # 300s -> 40.0, 30.0, 30.0
            "Epic:o2": (50.0, 50.0, 50.0),   # 150s -> 33.33, 33.33, 33.33
            "Epic:o3": (30.0, 60.0, 60.0),   # 150s -> 20.0, 40.0, 40.0
            # Opp team total: def=200, neu=200, off=200, total=600 -> 33.3, 33.3, 33.3
        }
        stat_rows = []
        for pid, name, team, _g, _s in PLAYERS:
            d, n, o = thirds_data[pid]
            tot = d + n + o
            for k, v in (
                ("positioning.time_defensive_third", d),
                ("positioning.time_neutral_third", n),
                ("positioning.time_offensive_third", o),
                ("positioning.percent_defensive_third", d / tot * 100.0),
                ("positioning.percent_neutral_third", n / tot * 100.0),
                ("positioning.percent_offensive_third", o / tot * 100.0),
            ):
                stat_rows.append({"player": pid, "name": name, "team": team, "is_owner": pid == OWNER,
                                  "key": k, "value": v})
        stats_store.write_stats(con, GUID, stat_rows, site_stats.SOURCE, "v1")
        con.commit()

        page = matches.match_detail(con, gid, tmp_path / "reports")
        pos = page["positioning"]
        assert pos["you_only"] is False and pos["you_only_reason"] is None
        assert len(pos["players"]) == 6
        own_entry = next(p for p in pos["players"] if p["own"])
        assert own_entry["id"] == OWNER and own_entry["heat_cells"] == pos["heat_cells"]
        assert own_entry["thirds"] == {"defensive": 50.0, "neutral": 30.0, "offensive": 20.0}

        assert [t["name"] for t in pos["teams"]] == ["Your team", "Opponents"]
        own_team_entry, opp_team_entry = pos["teams"]
        # Team grid = sum of its players' cells
        for team_entry, side in ((own_team_entry, "blue"), (opp_team_entry, "orange")):
            expected: dict[tuple[int, int], float] = {}
            for p in pos["players"]:
                if p["team"] == side:
                    for xi, yi, secs in p["heat_cells"]:
                        expected[(xi, yi)] = expected.get((xi, yi), 0.0) + secs
            want_cells = [[xi, yi, round(v, 1)] for (xi, yi), v in sorted(expected.items())]
            assert team_entry["heat_cells"] == want_cells
            th = team_entry["thirds"]
            assert abs(th["defensive"] + th["neutral"] + th["offensive"] - 100.0) <= 0.2
        assert own_team_entry["thirds"] == {"defensive": 40.0, "neutral": 36.0, "offensive": 24.0}
        assert opp_team_entry["thirds"] == {"defensive": 33.3, "neutral": 33.3, "offensive": 33.3}

        # Synthetic old row without heat_players AND no replay file -> You only, nothing raises
        gid_old = _insert_game(con, str(tmp_path / "gone.replay"), guid=GUID[:-1] + "9", n=2)
        old_detail = {k: v for k, v in detail.items() if k != "heat_players"}
        old_detail["version"] = 2
        blob = zlib.compress(json.dumps(old_detail, separators=(",", ":")).encode("utf-8"), 6)
        con.execute("INSERT INTO match_detail (game_id, match_key, detail_version, payload, written_at) "
                    "VALUES (?, ?, 2, ?, '2026-11-28T20:05:00')", (gid_old, GUID[:-1] + "9", blob))
        con.commit()
        old_page = matches.match_detail(con, gid_old, tmp_path / "reports")
        old_pos = old_page["positioning"]
        assert old_page["detail_state"] == "ready"
        assert old_pos["you_only"] is True and old_pos["you_only_reason"] == "no_heat_players"
        assert len(old_pos["players"]) == 1 and old_pos["players"][0]["own"] is True
        assert old_pos["players"][0]["heat_cells"] == old_detail["cells"]
        assert old_pos["teams"] == []

        # Version 3 row WITHOUT heat_players (simulating failed rebuild) -> still You only
        gid_v3_no_hp = _insert_game(con, str(tmp_path / "gone2.replay"), guid=GUID[:-1] + "8", n=3)
        match_store.write(con, gid_v3_no_hp, old_detail, error="ParseError: boom")
        con.commit()
        v3_page = matches.match_detail(con, gid_v3_no_hp, tmp_path / "reports")
        assert v3_page["positioning"]["you_only"] is True
        assert len(v3_page["positioning"]["players"]) == 1 and v3_page["positioning"]["teams"] == []
    finally:
        con.close()


def test_heat_players_team0_orientation_opponent_near_users_goal():
    """With user on team 0 (blue, goal at y=-5120), an opponent sitting in front of the user's goal
    lands in row 0, and a player near the far goal (y=+4800) lands in row 15."""
    frames = _build_3v3_frames()
    positions = {
        OWNER: [(-800.0, -4800.0)] * 6,       # user near blue goal -> yi = 0
        "Epic:m1": [(1200.0, 0.0)] * 6,       # teammate at midfield -> yi = 8
        "Epic:m2": [(2000.0, 4800.0)] * 6,    # teammate near orange goal -> yi = 15
        "Epic:o1": [(-1500.0, -4800.0)] * 6,  # opponent near user's (blue) goal -> yi = 0
        "Epic:o2": [(1800.0, 4800.0)] * 6,    # opponent near orange goal -> yi = 15
        "Epic:o3": [(-500.0, -2500.0)] * 3 + [(500.0, 2500.0)] * 3,
    }
    frames["frame_data"]["players"] = [
        (rid, {"frames": [_frame(120.0, x=px, y=py) for px, py in positions[replay.remote_id_str(rid)]]})
        for rid, _data in frames["frame_data"]["players"]
    ]
    detail = match_store.derive(frames, OWNER)
    by_id = {hp["id"]: hp for hp in detail["heat_players"]}
    assert by_id[OWNER]["cells"] == detail["cells"] and detail["cells"]
    assert all(yi == 0 for _xi, yi, _s in by_id[OWNER]["cells"])
    assert all(yi == 0 for _xi, yi, _s in by_id["Epic:o1"]["cells"])
    assert all(yi == 15 for _xi, yi, _s in by_id["Epic:o2"]["cells"])
    assert all(yi == 15 for _xi, yi, _s in by_id["Epic:m2"]["cells"])
    assert all(yi == 8 for _xi, yi, _s in by_id["Epic:m1"]["cells"])


def test_heat_players_edge_cases_and_index_only_warning(capsys):
    """Wrong-length frames, None positions, early leaver, late joiner, spectator, duplicate id, and one
    player's error never raise out of derive; the warning names the player's index, never their id or name."""
    frames = _build_3v3_frames()
    bad_id = "Epic:o2"
    players_fd = frames["frame_data"]["players"]
    for idx, (rid, data) in enumerate(players_fd):
        pid = replay.remote_id_str(rid)
        if pid == "Epic:m1":
            # Shorter than times (3 frames) + None location and None coordinates on frame 0/1
            f0 = _frame(100.0, x=100.0, y=-4000.0)
            f0["Data"]["rigid_body"]["location"] = None
            f1 = _frame(100.0, x=100.0, y=-4000.0)
            f1["Data"]["rigid_body"]["location"] = {"x": None, "y": -4000.0}
            f2 = _frame(100.0, x=100.0, y=-4000.0)
            f3 = _frame(100.0, x=100.0, y=-4000.0)
            data["frames"] = [f0, f1, f2, f3]
        elif pid == "Epic:m2":
            # Longer than times (10 frames) and leaves early (EmptyFrame tail)
            data["frames"] = [_frame(100.0, x=500.0, y=-1000.0)] * 3 + ["EmptyFrame"] * 7
        elif pid == "Epic:o1":
            # Joins late (EmptyFrame head)
            data["frames"] = ["EmptyFrame"] * 3 + [_frame(100.0, x=-500.0, y=1000.0)] * 3
        elif pid == bad_id:
            bad_idx = idx
            data["frames"][0]["Data"]["rigid_body"]["location"]["x"] = "bad"
    # Add a spectator (not in roster) and a duplicate id with empty frames after a valid entry
    players_fd.append(({"Epic": "spec99"}, {"frames": []}))
    players_fd.append(({"Epic": "o1"}, {"frames": []}))

    capsys.readouterr()
    detail = match_store.derive(frames, OWNER)
    out = capsys.readouterr().out

    by_id = {hp["id"]: hp["cells"] for hp in detail["heat_players"]}
    assert by_id[OWNER] == detail["cells"] and detail["cells"]
    assert by_id["Epic:m1"]  # None-position frames skipped, valid frames kept
    assert by_id["Epic:m2"]  # early leaver + longer frames handled
    assert by_id["Epic:o1"]  # late joiner kept despite duplicate empty entry
    assert by_id[bad_id] == []
    assert "Epic:spec99" not in by_id
    assert f"heat cells for player {bad_idx}" in out
    assert bad_id not in out and "Opp Two" not in out


def test_positioning_payload_nonlist_empty_1v1_zero_seconds_and_missing_thirds(tmp_path):
    """Empty/non-list heat_players gives You only without failing; spectator team is not summed into blue;
    1v1 has 1 player per team; 0-second team gives None (no division error); missing stats give None."""
    from backpost import site_stats, stats_store

    frames = _build_3v3_frames()
    detail = match_store.derive(frames, OWNER)

    con = db.connect(tmp_path / "backpost.db")
    try:
        # Non-list and empty heat_players -> You only, rest of page intact
        for idx, bad_val in enumerate(([], "bad", 123, {"a": 1}, True), start=1):
            gid = _insert_game(con, str(tmp_path / f"gone_{idx}.replay"), guid=f"{GUID[:-2]}{idx:02d}", n=idx)
            d_bad = dict(detail, heat_players=bad_val)
            match_store.write(con, gid, d_bad)
            con.commit()
            page = matches.match_detail(con, gid, tmp_path / "reports")
            pos = page["positioning"]
            assert pos["you_only"] is True and pos["you_only_reason"] == "no_heat_players", bad_val
            assert len(pos["players"]) == 1 and pos["players"][0]["own"] is True
            assert pos["players"][0]["heat_cells"] == detail["cells"]
            assert pos["teams"] == []
            assert page["speed"]["bars"] and page["boost"]["series"]

        # 1v1 + spectator entry + 0-second team + player without stored positioning stats
        gid_1v1 = _insert_game(con, str(tmp_path / "one_v_one.replay"), guid=GUID[:-2] + "99", n=6)
        hp_1v1 = [
            {"id": OWNER, "name": "You", "team": 0, "cells": [[2, 1, 5.0]]},
            {"id": "Epic:o1", "name": "Opp One", "team": 1, "cells": [[8, 12, 4.0]]},
            {"id": "Epic:spec", "name": "Spec", "team": -1, "cells": [[5, 5, 9.0]]},
        ]
        d_1v1 = dict(detail, cells=[[2, 1, 5.0]], heat_players=hp_1v1)
        match_store.write(con, gid_1v1, d_1v1)
        # Store 0 seconds for OWNER (team 0 -> total=0 -> None) and omit Epic:o1 entirely (missing stats -> None)
        zero_rows = [
            {"player": OWNER, "name": "You", "team": 0, "is_owner": True, "key": k, "value": 0.0}
            for k in (
                "positioning.time_defensive_third",
                "positioning.time_neutral_third",
                "positioning.time_offensive_third",
            )
        ]
        stats_store.write_stats(con, GUID[:-2] + "99", zero_rows, site_stats.SOURCE, "v1")
        con.commit()

        page_1v1 = matches.match_detail(con, gid_1v1, tmp_path / "reports")
        pos_1v1 = page_1v1["positioning"]
        assert pos_1v1["you_only"] is False
        own_t, opp_t = pos_1v1["teams"]
        assert own_t["name"] == "Your team" and own_t["heat_cells"] == [[2, 1, 5.0]]
        assert opp_t["name"] == "Opponents" and opp_t["heat_cells"] == [[8, 12, 4.0]]
        # Spectator cell [5, 5, 9.0] is in neither team
        assert own_t["thirds"] is None and opp_t["thirds"] is None
        opp_p = next(p for p in pos_1v1["players"] if p["id"] == "Epic:o1")
        assert opp_p["thirds"] is None
    finally:
        con.close()
