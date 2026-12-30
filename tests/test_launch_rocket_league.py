"""Rocket League install and process status fields, the launch-disabled guard, the one game mode, the day and
overtime fields, and Home's replay stats."""
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, db, matches, opener, rl_launch
from backpost.metrics import METRICS

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _fresh_launch_state():
    rl_launch._reset()
    yield
    rl_launch._reset()


# ---------------------------------------------------------------- mode_of
@pytest.mark.parametrize("playlist, size, live, want", [
    (13, None, None, "3v3"), (11, 3, "other", "2v2"), (10, None, None, "1v1"),  # the playlist id first
    (3, None, None, "3v3"), (2, 0, None, "2v2"), (27, None, None, "2v2"), (28, None, None, "3v3"),
    (6, 2, "3v3", "2v2"), (34, 3, None, "3v3"),  # then the team size (private, tournament)
    (6, 0, "3v3", "3v3"), (None, None, "2V2", "2v2"),  # then the live mode
    (6, 0, "other", None), (None, 0, None, None), (None, None, "0v0", None), ("x", "y", "z", None)])
def test_mode_of(playlist, size, live, want):
    got = matches.mode_of(playlist, size, live)
    assert got == want
    assert got not in ("0v0", "other")


def test_live_fields_mode_and_day(tmp_path):
    end = datetime(2026, 11, 11, 13, 3)  # a Wednesday
    m = {"match_guid": "0A1B2C3D4E5F67890A1B2C3D4E5F6789", "ended_at": end, "playlist_id": 13, "own_score": 3,
         "opp_score": 4, "won": 0, "mode": "other"}  # a player left: the ledger said "other"
    row = matches.live_fields(m, tmp_path / "reports")
    assert row["mode"] == "3v3"
    assert (row["weekday"], row["date"], row["time"]) == ("Wed", "2026-11-11", "13:03")
    assert matches.live_fields({**m, "playlist_id": 6, "mode": "2v2"}, tmp_path / "reports")["mode"] == "2v2"
    assert matches.live_fields({**m, "playlist_id": 6, "mode": "other"}, tmp_path / "reports")["mode"] is None


def _installs_list(tmp_path, *entries, name="installations.jsonl"):
    path = tmp_path / name
    header = json.dumps({"version": 1, "writtenAt": "2026-01-01T00:00:00Z", "entries": len(entries)})
    lines = [header] + [e if isinstance(e, str) else json.dumps(e) for e in entries]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- status and launch
def _api(tmp_path, sup=None):
    sup = sup or SimpleNamespace(status=lambda: SimpleNamespace(state="watching", label="Watching", rl_connected=False,
                                                                last_line=None, restart_in=None, off=False))
    reports = tmp_path / "data" / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    return app.Api(sup, reports, tmp_path / "config.yaml")


def test_status_fields_never_wait_on_the_process_list(tmp_path, monkeypatch):
    calls = []
    release, returned = threading.Event(), threading.Event()
    now = [1000.0]
    monkeypatch.setattr(opener, "_clock", lambda: now[0])  # the cache age stays fixed: one refresh only
    monkeypatch.setattr(opener, "_open_process", lambda _pid: None)

    def slow():  # the process list answers only once the test lets it
        calls.append(1)
        release.wait(10)
        returned.set()
        return [(1234, 0, "rocketleague.exe")]
    monkeypatch.setattr(opener, "_processes", slow)
    api = _api(tmp_path)
    s = api.status()
    # status() came back while the process list was still held: it did not wait on it (order, not a time bound)
    assert not returned.is_set(), "status() waited on the process list"
    assert s["rl_running"] is None and "rl_starting" not in s
    assert not {"rl_install", "epic_install", "rl_store"} & set(s)  # no install or store keys
    release.set()
    assert returned.wait(10)
    end = time.monotonic() + 10
    while rl_launch.rl_running() is not True and time.monotonic() < end:
        threading.Event().wait(0.02)  # condition poll with a 10 s limit; returns as soon as the cache holds True
    assert api.status()["rl_running"] is True
    assert len(calls) == 1  # one background refresh, the answer then served from opener's shared cache


def test_sugar_installs_reads_jsonl_and_warns_on_faults(tmp_path, monkeypatch):
    """sugar_installs yields only Sugar objects, stays silent on missing files, and warns once on faults."""
    from backpost import logutil
    logutil.reset()
    seen = []
    monkeypatch.setattr(logutil, "emit", seen.append)
    # Missing file, None, and empty string yield nothing and warn nothing; .prev beside it is not read
    _installs_list(tmp_path, {"artifactId": "Sugar", "dir": str(tmp_path / "rl")}, name="installations.jsonl.prev")
    assert list(rl_launch.sugar_installs(None, "test", once="t-missing")) == []
    assert list(rl_launch.sugar_installs("", "test", once="t-missing")) == []
    assert list(rl_launch.sugar_installs(tmp_path / "installations.jsonl", "test", once="t-missing")) == []
    assert seen == []

    # Mixed file: header, another game, blank line, broken JSON, non-object JSON, and Sugar
    mixed = _installs_list(
        tmp_path,
        {"artifactId": "Fortnite", "dir": str(tmp_path / "fn")},
        "",
        "{broken json",
        "[1, 2, 3]",
        '"not an object"',
        {"installationId": "0123456789ABCDEF0123456789ABCDEF", "complete": True,
         "dir": str(tmp_path / "rl"), "platform": "Windows", "artifactId": "Sugar"},
    )
    got = list(rl_launch.sugar_installs(mixed, "test", once="t-mixed"))
    assert len(got) == 1 and got[0]["artifactId"] == "Sugar" and got[0]["dir"] == str(tmp_path / "rl")
    assert len(seen) == 1  # once= collapses repeated bad-line warnings to one

    # Unreadable file (directory) and invalid UTF-8 bytes warn once and never raise
    seen.clear()
    assert list(rl_launch.sugar_installs(tmp_path, "test", once="t-dir")) == []
    assert len(seen) == 1
    bad_bytes = tmp_path / "bad.jsonl"
    bad_bytes.write_bytes(b"\xff\xfe\x00\x80")
    seen.clear()
    assert list(rl_launch.sugar_installs(bad_bytes, "test", once="t-bytes")) == []
    assert len(seen) == 1

    # Header only, empty file, and other games only yield nothing and warn nothing
    seen.clear()
    header_only = _installs_list(tmp_path, name="header-only.jsonl")
    empty_file = tmp_path / "empty.jsonl"
    empty_file.write_text("", encoding="utf-8")
    other_games = _installs_list(
        tmp_path, {"artifactId": "Fortnite", "dir": str(tmp_path / "fn")}, name="other-games.jsonl")
    assert list(rl_launch.sugar_installs(header_only, "test", once="t-silent")) == []
    assert list(rl_launch.sugar_installs(empty_file, "test", once="t-silent")) == []
    assert list(rl_launch.sugar_installs(other_games, "test", once="t-silent")) == []
    assert seen == []

    # UTF-8 with BOM reads cleanly and warns nothing
    bom_file = tmp_path / "bom.jsonl"
    bom_lines = [
        json.dumps({"version": 1, "entries": 1}),
        json.dumps({"artifactId": "Sugar", "dir": str(tmp_path / "bom-rl")}),
    ]
    bom_file.write_bytes(("\n".join(bom_lines) + "\n").encode("utf-8-sig"))
    got_bom = list(rl_launch.sugar_installs(bom_file, "test", once="t-bom"))
    assert len(got_bom) == 1 and got_bom[0]["dir"] == str(tmp_path / "bom-rl")
    assert seen == []
    logutil.reset()






def test_launch_disabled_under_env_or_pytest(monkeypatch):
    assert os.environ.get("BACKPOST_NO_LAUNCH") == "1", "tests/conftest.py must set BACKPOST_NO_LAUNCH"
    assert rl_launch.launch_disabled() is True
    # Without the env var a pytest run still has launch_disabled() True
    monkeypatch.delenv("BACKPOST_NO_LAUNCH")
    assert rl_launch.launch_disabled() is True
    # Without either BACKPOST_NO_LAUNCH or PYTEST_CURRENT_TEST it is False
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert rl_launch.launch_disabled() is False
    monkeypatch.setenv("BACKPOST_NO_LAUNCH", "1")
    assert rl_launch.launch_disabled() is True


# ---------------------------------------------------------------- Home's replay card
def _game(con, played_at, won, values, playlist=13, size=3, own=1, opp=3, player="Epic:me", path=None):
    row = {m: 1.0 for m in METRICS}
    row.update(values)
    row.update(path=path or f"g-{played_at}.replay", player_id=player, played_at=played_at, playlist_id=playlist,
               team_size=size, duration_s=300.0, won=won, own_score=own, opp_score=opp, active_seconds=290.0)
    return db.insert_game(con, row)


def test_home_insights_shape_and_verdicts(tmp_path, monkeypatch):
    from backpost import benchmarks
    con = db.connect(tmp_path / "backpost.db")
    for i in range(22):  # 22 own wins: "your wins average" shows
        _game(con, f"2026-10-{1 + i // 4:02d} 1{i % 4}-00-00", 1, {"percent_behind_ball": 72.0, "avg_speed": 1500.0})
    gid = _game(con, "2026-11-11 12-03-00", 0, {"percent_behind_ball": 60.0, "percent_zero_boost": 9.0,
                                                 "percent_supersonic_speed": 14.0, "avg_speed": 1400.0,
                                                 "percent_defensive_half": 60.0, "bcpm": 400.0, "amount_stolen": 300.0})
    con.commit()
    band = {"band": "champion", "label": "Champion", "values": {
        "percent_behind_ball": 70.0, "percent_zero_boost": 10.0, "percent_supersonic_speed": 12.0,
        "avg_speed": 1500.0, "bcpm": 380.0}}
    monkeypatch.setattr(benchmarks, "own_reference", lambda con, pl, **_: band)  # The one band lookup
    game = dict(zip([c[1] for c in con.execute("PRAGMA table_info(games)")],
                    con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone()))
    got = matches.home_insights(con, game)
    json.dumps(got)  # the bridge sends it as JSON
    assert got["ref_label"] == "Champion" and got["ref_kind"] == "band" and got["mode"] == "3v3"
    by = {s["metric"]: s for s in got["stats"]}
    # The tiles of the kept stats only (matches.TILE_KEYS)
    assert [s["metric"] for s in got["stats"]] == ["percent_supersonic_speed"]
    assert not {"goals", "score", "shots", "saves", "assists"} & set(by)  # results are never a stat to improve
    sonic = by["percent_supersonic_speed"]
    assert (sonic["value_text"], sonic["ref_text"], sonic["ref_label"], sonic["verdict"]) == (
        "14%", "12%", "Champion", "better")
    assert sonic["gap_text"] and sonic["higher_is_better"] is True and sonic["wins_n"] == 22
    assert "goals_against" not in got, sorted(got)  # The goals-against causes left with the goal analysis
    # Fewer than WINS_MIN wins: no wins average
    game2 = {**game, "player_id": "Epic:new"}
    assert all(s["wins_avg"] is None for s in matches.home_insights(con, game2)["stats"])
    con.close()


def test_latest_card_fields(tmp_path, monkeypatch):
    api = _api(tmp_path)
    con = db.connect(Path(api._db_path()))
    gid = _game(con, "2026-11-11 12-03-00", 0, {"percent_behind_ball": 60.0}, playlist=11, size=0)
    con.commit()
    con.close()
    debrief = Path(api._reports) / "debrief"
    debrief.mkdir(parents=True)
    (debrief / f"{gid}.json").write_text(json.dumps({"result": {"overtime": True}}), encoding="utf-8")
    card = api._latest_card(gid)
    assert card["overtime"] is True
    assert card["mode"] == "2v2" and card["playlist_id"] == 11  # team_size 0: the playlist says 2v2, never "0v0"
    assert card["playlist"] == "Ranked 2v2"  # report_fmt.playlist_label, never "Doubles"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", card["date"]) and card["weekday"]
    assert isinstance(card["insights"], dict) and card["insights"]["stats"]
    (debrief / f"{gid}.json").unlink()
    assert api._latest_card(gid)["overtime"] is None  # not published: no marker


# ---------------------------------------------------------------- gameLabel.ts unit check
def test_game_label_ts():
    """ui/src/gameLabel.ts under Node's type stripping: every case of the label rule."""
    src = (REPO / "ui" / "src" / "gameLabel.ts").as_uri()
    script = f"""
import {{ gameLabel }} from {json.dumps(src)};
const cases = [
  [{{playlist_id: 13, playlist: 'Ranked Standard', mode: '3v3'}}, 'Ranked 3v3'],
  [{{playlist_id: 11, playlist: 'Ranked Doubles', mode: null}}, 'Ranked 2v2'],
  [{{playlist_id: 10, playlist: 'Ranked Duels'}}, 'Ranked 1v1'],
  [{{playlist_id: 3, playlist: 'Casual Standard', mode: '3v3'}}, 'Casual 3v3'],
  [{{playlist_id: 2, playlist: 'Casual Doubles', mode: '0v0'}}, 'Casual 2v2'],
  [{{playlist: 'Ranked Standard 3v3', mode: '3v3'}}, 'Ranked 3v3'],
  [{{playlist: 'Ranked Doubles'}}, 'Ranked 2v2'],
  [{{playlist_id: 27, playlist: 'Ranked Hoops', mode: '2v2'}}, 'Ranked Hoops 2v2'],
  [{{playlist_id: 28, playlist: 'Ranked Rumble'}}, 'Ranked Rumble 3v3'],
  [{{playlist_id: 6, playlist: 'Private Match', mode: 'other'}}, 'Private Match'],
  [{{playlist_id: 6, playlist: 'Private Match', mode: '2v2'}}, 'Private Match 2v2'],
  [{{playlist_id: 99, playlist: 'Playlist 99', mode: null}}, 'Other'],
  [{{mode: '3v3'}}, '3v3'],
  [{{}}, ''],
];
const bad = cases.filter(([row, want]) => gameLabel(row) !== want).map(([row, want]) => [row, want, gameLabel(row)]);
console.log(JSON.stringify(bad));
"""
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]", out.stdout
