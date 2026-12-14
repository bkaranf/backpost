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


def _manifests(tmp_path, app_name="Sugar"):
    folder = tmp_path / "Manifests"
    folder.mkdir(exist_ok=True)
    (folder / "AAAA.item").write_text(json.dumps({
        "AppName": app_name, "CatalogNamespace": "fakenamespace",
        "CatalogItemId": "fakeitem", "InstallLocation": str(tmp_path)}), encoding="utf-8")
    (folder / "broken.item").write_text("{not json", encoding="utf-8")
    return folder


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
    monkeypatch.setattr(app, "EPIC_MANIFESTS", _manifests(tmp_path))
    monkeypatch.setattr(app, "EPIC_INSTALLS", tmp_path / "missing.jsonl")
    calls = []
    release, returned = threading.Event(), threading.Event()
    now = [1000.0]
    monkeypatch.setattr(rl_launch, "_clock", lambda: now[0])  # the cache age stays fixed: one refresh only

    def slow():  # the process list answers only once the test lets it
        calls.append(1)
        release.wait(10)
        returned.set()
        return True
    monkeypatch.setattr(opener, "rl_running", slow)
    api = _api(tmp_path)
    s = api.status()
    # status() came back while the process list was still held: it did not wait on it (order, not a time bound)
    assert not returned.is_set(), "status() waited on the process list"
    assert s["rl_running"] is None and "rl_starting" not in s
    assert s["rl_install"] is True and not {"epic_install", "rl_store"} & set(s)  # one install key; no store key
    release.set()
    assert returned.wait(10)
    end = time.monotonic() + 10
    while rl_launch.rl_running() is not True and time.monotonic() < end:
        threading.Event().wait(0.02)  # condition poll with a 10 s limit; returns as soon as the cache holds True
    assert api.status()["rl_running"] is True
    assert len(calls) == 1  # one background refresh, the answer then cached for RUNNING_TTL_S
    monkeypatch.setattr(app, "EPIC_MANIFESTS", tmp_path / "missing")
    rl_launch._reset()
    s = api.status()
    assert s["rl_install"] is False
    monkeypatch.setattr(app, "EPIC_INSTALLS", _installs_list(
        tmp_path, {"artifactId": "Sugar", "dir": str(tmp_path / "rl")}))
    rl_launch._reset()
    assert api.status()["rl_install"] is True


def test_install_reads_only_sugar_manifest(tmp_path, monkeypatch):
    """rl_launch.install returns found True only for an Epic Sugar manifest and caches for INSTALL_TTL_S."""
    now = [1000.0]
    monkeypatch.setattr(rl_launch, "_clock", lambda: now[0])
    other = tmp_path / "other"
    other.mkdir()
    assert rl_launch.install(_manifests(other, app_name="Fortnite")) == {"found": False}
    # Cached within INSTALL_TTL_S even if a valid manifest folder is passed
    assert rl_launch.install(_manifests(tmp_path, app_name="Sugar")) == {"found": False}
    # Expires after INSTALL_TTL_S and reads the Sugar manifest (ignoring broken.item alongside it)
    now[0] += rl_launch.INSTALL_TTL_S
    assert rl_launch.install(_manifests(tmp_path, app_name="Sugar")) == {"found": True}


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


def test_install_reads_both_manifests_and_install_list(tmp_path, monkeypatch):
    """rl_launch.install answers found from the manifest folder, the install list, or both; faults never hide a hit."""
    from backpost import logutil
    missing_dir = tmp_path / "no-manifests"
    missing_list = tmp_path / "no-installations.jsonl"
    old_root = tmp_path / "old"
    other_root = tmp_path / "other"
    old_root.mkdir()
    other_root.mkdir()
    old_ok = _manifests(old_root, app_name="Sugar")
    old_other = _manifests(other_root, app_name="Fortnite")
    # Entry whose dir is missing, not a string, or does not exist still counts for rl_launch.install
    new_ok = _installs_list(tmp_path, {"artifactId": "Sugar", "dir": str(tmp_path / "does-not-exist")})
    sugar_no_dir = _installs_list(tmp_path, {"artifactId": "Sugar"}, name="no-dir.jsonl")
    sugar_int_dir = _installs_list(tmp_path, {"artifactId": "Sugar", "dir": 123}, name="int-dir.jsonl")
    broken_list = _installs_list(tmp_path, "{broken", "123", "[1]", name="broken.jsonl")
    header_only = _installs_list(tmp_path, name="header-only.jsonl")
    empty_file = tmp_path / "empty.jsonl"
    empty_file.write_text("", encoding="utf-8")
    other_games = _installs_list(
        tmp_path, {"artifactId": "Fortnite", "dir": str(tmp_path / "fn")}, name="other.jsonl")
    bad_bytes = tmp_path / "bad.jsonl"
    bad_bytes.write_bytes(b"\xff\xfe\x00\x80")
    bom_file = tmp_path / "bom.jsonl"
    bom_file.write_bytes(
        (json.dumps({"version": 1}) + "\n" + json.dumps({"artifactId": "Sugar", "dir": str(tmp_path / "rl")}) + "\n")
        .encode("utf-8-sig"))

    assert rl_launch.install(missing_dir, new_ok) == {"found": True}
    rl_launch._reset()
    assert rl_launch.install(missing_dir, sugar_no_dir) == {"found": True}
    rl_launch._reset()
    assert rl_launch.install(missing_dir, sugar_int_dir) == {"found": True}
    rl_launch._reset()
    assert rl_launch.install(missing_dir, bom_file) == {"found": True}
    rl_launch._reset()
    assert rl_launch.install(old_ok, missing_list) == {"found": True}
    rl_launch._reset()
    assert rl_launch.install(old_ok, new_ok) == {"found": True}
    rl_launch._reset()
    assert rl_launch.install(missing_dir, missing_list) == {"found": False}
    rl_launch._reset()
    assert rl_launch.install(old_ok, broken_list) == {"found": True}
    rl_launch._reset()
    assert rl_launch.install(old_ok, tmp_path) == {"found": True}  # unreadable list never hides old folder
    rl_launch._reset()
    assert rl_launch.install(old_ok, bad_bytes) == {"found": True}  # invalid UTF-8 never hides old folder
    rl_launch._reset()
    assert rl_launch.install(old_other, new_ok) == {"found": True}  # broken/other old folder never hides new list
    rl_launch._reset()

    # Broken/empty/header-only/other-only lists without old folder return False and never raise;
    # missing file warns nothing, broken lists warn once (once="rl-launch-install-list")
    logutil.reset()
    seen = []
    monkeypatch.setattr(logutil, "emit", seen.append)
    for silent_list in (missing_list, header_only, empty_file, other_games):
        rl_launch._reset()
        assert rl_launch.install(missing_dir, silent_list) == {"found": False}
    assert seen == []
    for bad_list in (broken_list, tmp_path, bad_bytes):
        rl_launch._reset()
        assert rl_launch.install(missing_dir, bad_list) == {"found": False}
    assert len(seen) == 1
    logutil.reset()
    rl_launch._reset()

    # installations.jsonl.prev alone is never read
    prev_dir = tmp_path / "prev_only"
    prev_dir.mkdir()
    _installs_list(prev_dir, {"artifactId": "Sugar", "dir": str(tmp_path / "rl")}, name="installations.jsonl.prev")
    assert rl_launch.install(missing_dir, prev_dir / "installations.jsonl") == {"found": False}


def test_install_caches_both_sources_and_reset_clears_it(tmp_path, monkeypatch):
    """INSTALL_TTL_S caches rl_launch.install across both sources and _reset() clears the cache immediately."""
    now = [2000.0]
    monkeypatch.setattr(rl_launch, "_clock", lambda: now[0])
    missing_dir = tmp_path / "no-manifests"
    missing_list = tmp_path / "no-installations.jsonl"
    new_list = _installs_list(tmp_path, {"artifactId": "Sugar", "dir": str(tmp_path / "rl")})
    old_ok = _manifests(tmp_path, app_name="Sugar")

    # False result from both sources stays cached until INSTALL_TTL_S elapses
    assert rl_launch.install(missing_dir, missing_list) == {"found": False}
    assert rl_launch.install(missing_dir, new_list) == {"found": False}
    assert rl_launch.install(old_ok, missing_list) == {"found": False}
    now[0] += rl_launch.INSTALL_TTL_S
    assert rl_launch.install(missing_dir, new_list) == {"found": True}

    # True result from the new list stays cached even if the list disappears, until TTL or _reset()
    now[0] += rl_launch.INSTALL_TTL_S - 1.0
    assert rl_launch.install(missing_dir, missing_list) == {"found": True}
    rl_launch._reset()
    assert rl_launch.install(missing_dir, missing_list) == {"found": False}

    # _reset() also clears a cached False so the old folder is read immediately
    rl_launch._reset()
    assert rl_launch.install(old_ok, missing_list) == {"found": True}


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
    monkeypatch.setattr(benchmarks, "own_reference", lambda con, pl: band)  # The one band lookup
    game = dict(zip([c[1] for c in con.execute("PRAGMA table_info(games)")],
                    con.execute("SELECT * FROM games WHERE id = ?", (gid,)).fetchone()))
    got = matches.home_insights(con, game)
    json.dumps(got)  # the bridge sends it as JSON
    assert got["ref_label"] == "Champion" and got["ref_kind"] == "band" and got["mode"] == "3v3"
    by = {s["metric"]: s for s in got["stats"]}
    # The tiles of the kept stats only (matches.TILE_KEYS)
    assert [s["metric"] for s in got["stats"]] == ["percent_supersonic_speed", "amount_stolen"]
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
  [{{playlist_id: 99, playlist: 'Playlist 99', mode: null}}, 'Playlist 99'],
  [{{mode: '3v3'}}, '3v3'],
  [{{}}, ''],
];
const bad = cases.filter(([row, want]) => gameLabel(row) !== want).map(([row, want]) => [row, want, gameLabel(row)]);
console.log(JSON.stringify(bad));
"""
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]", out.stdout
