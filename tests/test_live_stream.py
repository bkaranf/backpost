"""Covers backpost app, config, db, debrief, debrief_ui, frozen, live, livestream, opener, overlay, pipeline, playback, watcher; moved from test_live.py:2518-3663."""
import pytest

pytestmark = pytest.mark.xdist_group("replays")  # Replay caches (200-300 MB a replay) stay on one worker
pytestmark = [pytestmark, pytest.mark.slow]  # Slow tier
import re

import os as _os


# Conftest points LOCALAPPDATA at the test sandbox at import, so this is the sandbox and _owner_root
# gives the checkout (never the installed app's settings.json); _owner_data_dir reads BACKPOST_DATA_DIR first
_REAL_LOCALAPPDATA = _os.environ.get("LOCALAPPDATA")


def _owner_root(repo):
    """The owner's data root, found as the app finds it: settings.json under
    the real LOCALAPPDATA, else the checkout (frozen.real_data_root, never BACKPOST_DATA_ROOT)."""
    import pytest
    from backpost import frozen
    with pytest.MonkeyPatch.context() as patch:
        if _REAL_LOCALAPPDATA:
            patch.setenv("LOCALAPPDATA", _REAL_LOCALAPPDATA)
        return frozen.real_data_root(repo)


def _owner_data_dir(repo):
    """The owner's data_dir: BACKPOST_DATA_DIR, else config.yaml's data_dir in the owner's data root, else the
    Config default (no owner path literal in tests)."""
    from pathlib import Path
    from backpost import config
    if _os.environ.get("BACKPOST_DATA_DIR"):
        return Path(_os.environ["BACKPOST_DATA_DIR"])
    cfg_path = Path(_owner_root(repo)) / "config.yaml"
    return Path(config.load(cfg_path).data_dir if cfg_path.is_file() else config.Config(player_ids=[]).data_dir)


# Ported assertion group: card_provisional_and_summary_complete.
def test_card_provisional_and_summary_complete(support):
    """Judged by 2: live card says provisional, replay summary says complete."""
    from backpost import config, db, live, overlay, pipeline
    s = live.LiveState(owner_ids=[support.OWNER_ID])
    s.feed({"Event": "RoundStarted", "Data": {"MatchGuid": "G1"}}, 0.0)
    s.feed({"Event": "UpdateState", "Data": {"MatchGuid": "G1", "Players": [
        {"Name": "Me", "PrimaryId": f"Epic|{support.OWNER_HEX}|0", "Shortcut": 1,
         "TeamNum": 0, "Touches": 5}],
        "Game": {"TimeSeconds": 0, "bReplay": False, "Teams": [
            {"Name": "Blue", "TeamNum": 0, "Score": 1}, {"Name": "Orange", "TeamNum": 1, "Score": 0}]}}}, 1.0)
    s.feed({"Event": "MatchEnded", "Data": {"MatchGuid": "G1"}}, 2.0)
    card = "\n".join(overlay.match_card(s))
    # Replays only arrive after RL closes, so the live card
    # carries no CARD_TAIL line ("Provisional (live data) · full analysis when the replay arrives").
    assert card.splitlines()[0] and "Provisional" not in card, card
    assert "full analysis" not in card.lower() and "replay arrives" not in card.lower(), card
    assert not hasattr(overlay, "CARD_TAIL"), overlay.CARD_TAIL


# Ported assertion group: owner_snapshot_one_per_live_second.
def test_owner_snapshot_one_per_live_second(tmp_path, support):
    """Judged by 2: one BackpostSnap per UpdateState of live play, none in countdown or replay; omitted keys
        read 0/false, a missing owner gives nulls; every row carries source and a sub-second received_at."""
    import json
    import sqlite3
    support.play_scripted(tmp_path / "backpost.db", "560EB99A-FA4E-0000-4822-0A9899487819")
    con = sqlite3.connect(tmp_path / "backpost.db")
    rows = con.execute("SELECT data, source FROM live_events WHERE event = 'BackpostSnap' ORDER BY rowid").fetchall()
    snaps = [json.loads(d) for d, _ in rows]
    assert [s["clock"] for s in snaps] == [300 - t for t in range(3, 13)] + [300 - t for t in range(21, 24)]
    assert {src for _, src in rows} == {"backpost"}
    fields = ("boost", "speed", "supersonic", "on_ground", "boosting", "demolished")
    assert all({"clock", "overtime", *fields} <= set(s) for s in snaps)
    assert [snaps[0][k] for k in fields] == [60, 1200, False, True, True, False]
    assert [snaps[1][k] for k in fields] == [50, 2250, True, False, True, False]
    assert [snaps[4][k] for k in fields] == [0, 0, False, False, False, False]  # t=7: optional keys omitted
    assert [snaps[5][k] for k in fields] == [None] * 6                           # t=8: owner not in Players
    assert snaps[0]["overtime"] is False
    assert [s["boost"] for s in snaps[-3:]] == [90, 90, 90]
    meta = con.execute("SELECT source, received_at FROM live_events").fetchall()
    assert meta and all(src in ("stats_api", "capture", "backpost") for src, _ in meta)
    assert con.execute("SELECT COUNT(*) FROM live_events WHERE event = 'GoalScored' AND source = 'stats_api'"
                       ).fetchone()[0] == 1
    for _, at in meta:  # sub-second: a float timestamp, or an ISO text with a fraction
        assert isinstance(at, float) or (isinstance(at, str) and "." in at), at


# feed(event_name, parsed_data, epoch_s); feed(None, {}, t) is an idle tick.
def test_freeplay_recorded_park_drive_pause(support):
    import json
    from pathlib import Path
    import pytest
    from backpost import config, db, live, overlay, pipeline
    fixtures = Path(__file__).parent / "fixtures"
    steps = {name: t for t, name in json.loads(
        (fixtures / "live_freeplay.steps.json").read_text(encoding="utf-8"))}
    rows = []
    for line in (fixtures / "live_freeplay.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            event = json.loads(row["raw"])
            data = event["Data"]
            if isinstance(data, str):
                data = json.loads(data)
            rows.append((row["t"], event["Event"], data))
    assert (live.PARK_KMH, live.MOVE_KMH) == (3, 8)
    tracker = live.FreePlayTracker(owner_ids=[support.RECORDED_OWNER_ID])
    snapshots = []
    missing_speed = []
    pause_snapshot = None
    for t, name, data in rows:
        before = tracker.snapshot()
        tracker.feed(name, data, t)
        snap = tracker.snapshot()
        snapshots.append((t, name, data, snap))
        if name == "MatchPaused":
            pause_snapshot = snap
            assert snap.active and snap.paused
        elif name == "MatchUnpaused":
            assert pause_snapshot is not None
            assert snap.active and not snap.paused
            assert snap.session_id == pause_snapshot.session_id
            assert snap.parked_s == pause_snapshot.parked_s
        elif pause_snapshot is not None and before.paused:
            assert snap.active and snap.paused
            assert snap.session_id == pause_snapshot.session_id
            assert snap.parked_s == pause_snapshot.parked_s
            assert snap.moving_s == pause_snapshot.moving_s
        if name == "UpdateState" and "Speed" not in data["Players"][0]:
            missing_speed.append(t)
            assert not snap.paused and snap.active
            assert snap.speed_kmh == before.speed_kmh
            assert (snap.parked_s, snap.moving_s) == (before.parked_s, before.moving_s)
    assert missing_speed
    assert all(steps["unpause_esc"] < t < steps["drive_to_wall_start"] for t in missing_speed)

    # Sample 3 s window checking that parked_s and moving_s track elapsed rest/drive time (no product 3 s threshold).
    updates = [(t, data, snap) for t, name, data, snap in snapshots if name == "UpdateState"]
    first_t = updates[0][0]
    first_park = [(t, snap) for t, data, snap in updates if t < steps["boost_from_stop_start"]]
    assert all(snap.parked_s < 3.0 for t, snap in first_park if t - first_t < 3.0)
    reached = [(t, snap) for t, snap in first_park
               if steps["park_start"] <= t and snap.active and snap.parked_s >= 3.0]
    # At rest from the first sample, the dwell binds
    assert reached and reached[0][0] <= max(steps["park_start"] + 3.0, first_t + live.FREEPLAY_DWELL_S) + 1.0
    assert all(not snap.active for t, data, snap in updates if t - first_t < 5.0)
    assert any(snap.active for t, data, snap in updates if 5.0 <= t - first_t <= 6.0)
    boost = [(t, snap) for t, data, snap in updates
             if steps["boost_from_stop_start"] <= t < steps["coast_to_stop"]]
    assert boost and all(snap.active for t, snap in boost)
    assert any(snap.speed_kmh > live.MOVE_KMH and snap.moving_s >= 3.0
               and snap.parked_s == 0 for t, snap in boost)
    moving_start = next(t for t, data, snap in updates
                        if steps["boost_from_stop_start"] <= t < steps["coast_to_stop"]
                        and data["Players"][0].get("Speed", 0) > 8)
    assert all(snap.moving_s < 3.0 for t, snap in boost if t - moving_start < 3.0)

    # The input release precedes physical rest by 2.66 s in this capture.
    # The parked_s counter reaches 3 s within one 1 Hz tick after 3 s of observed rest.
    final = [(t, data, snap) for t, data, snap in updates if t >= steps["drive_normal_end_park"]]
    stopped_at = next(t for t, data, snap in final
                      if "Speed" in data["Players"][0] and data["Players"][0]["Speed"] <= 3)
    final_reached = next(t for t, data, snap in final if snap.parked_s >= 3.0)
    assert 3.0 <= final_reached - stopped_at <= 4.0
    assert final_reached <= steps["done"]
    assert all(snap.parked_s < 3.0 for t, data, snap in final if t - stopped_at < 3.0)
    last = tracker.snapshot()
    assert last.active and last.session_id is not None and not last.paused
    assert last.touches == 13 and 0 <= last.touches_base <= last.touches
    assert last.goals == 0
    with pytest.raises((AttributeError, TypeError)):
        last.active = False

    # Exercise the documented pause silence, separately from the fixture's frozen ticks.
    silent = live.FreePlayTracker(owner_ids=[support.RECORDED_OWNER_ID])
    for t, name, data in rows:
        silent.feed(name, data, t)
        if name == "MatchPaused":
            paused_at = t
            break
    frozen = silent.snapshot()
    unpaused_at, _, unpaused_data = next(row for row in rows if row[1] == "MatchUnpaused")
    assert abs(paused_at - steps["pause_esc"]) <= 1.0
    assert abs(unpaused_at - steps["unpause_esc"]) <= 1.0
    for elapsed in range(1, 10):
        silent.feed(None, {}, paused_at + elapsed)
        snap = silent.snapshot()
        assert snap.active and snap.paused and snap.session_id == frozen.session_id
        assert (snap.parked_s, snap.moving_s) == (frozen.parked_s, frozen.moving_s)
    silent.feed("MatchUnpaused", unpaused_data, unpaused_at)
    assert silent.snapshot().active and not silent.snapshot().paused
    assert silent.snapshot().parked_s == frozen.parked_s


# Playback.replay_headless(rec, tmp) -> summary dict (in-process, no
# sockets/RL; every write under tmp). Summary keys used here: "matches" {mode, playlist, own, opp, won, outcome},
# "moments" [{kind, clock, data}], "matches_view" (the app's match list; a paired <stem>.replay adds its game). no
# "goals_against" key (the goal analysis left).
# playback.diff(summary, golden) -> ["<path> old->new"] (path like moments[0].clock; old = golden, new = summary).
# playback.verify(rec, tmp) -> failures: diff vs <stem>.golden.json plus every captured log line matching the error
# patterns (`ERROR `, Traceback, ...). playback.accept(rec, tmp) -> golden path; `playback --accept <GUID|path>`
# (playback.cli) writes it; `playback --diff-all` and `--accept-all` report and accept every recording.
def _paired_game_ids(value):
    """Every `game_id` value (not None) inside a summary part (the processed paired replay's game)."""
    if isinstance(value, dict):
        own = [value["game_id"]] if value.get("game_id") is not None else []
        return own + [g for item in value.values() for g in _paired_game_ids(item)]
    if isinstance(value, list):
        return [g for item in value for g in _paired_game_ids(item)]
    return []


# Data: a post-match state where the post-match pill shows a live-only report (a made-up guid and score line, Loss 0-3)
# and the newest reports/*.html by mtime is g205 (made-up names and times). Ctrl+Shift+R in debrief mode opens the shown
# match: the pipe message is "open live-<guid>", never the g205 page; App.open_report routes it to
# window.backpostOpenLive(guid).
def test_report_chord_opens_shown_match(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from types import SimpleNamespace
    from backpost import config, db, live, overlay, pipeline
    from datetime import datetime
    from backpost import app, opener
    monkeypatch.chdir(tmp_path)  # the live report is written under the data root (cwd)
    guid = "D1E2F3A4000000000000000000000001"
    line = {"score": 205, "goals": 0, "assists": 0, "saves": 2, "shots": 3}  # made up
    reports = tmp_path / "reports"
    reports.mkdir()
    g205 = reports / "2026-07-08 15-38 3v3 L 0-3 g205.html"
    g205.write_text("g205", encoding="utf-8")
    older = reports / "2026-07-08 15-26 3v3 W 3-1 g204.html"
    older.write_text("g204", encoding="utf-8")
    g205_at = datetime(2026, 7, 8, 15, 44, 12).timestamp()
    os.utime(older, (g205_at - 600,) * 2)
    os.utime(g205, (g205_at,) * 2)
    # the old pick (overlay.newest_report, the newest page: g205) went with the report pages
    monkeypatch.setattr(opener, "rl_running", lambda: True)
    monkeypatch.setattr(overlay, "rl_running", lambda: True, raising=False)
    monkeypatch.setattr(overlay, "rl_foreground", lambda: True)
    monkeypatch.setattr(opener, "rl_foreground", lambda: True)
    sent = []
    monkeypatch.setattr(app, "_allow_foreground", lambda: None)
    monkeypatch.setattr(app, "_send", lambda folder, pipe, message, seconds: sent.append(message) or True)
    panel = overlay.Overlay(playlists=[13], reports_dir=reports)
    panel.open_runner = lambda fn: fn()  # the open attempt runs inline so the asserts see it
    monkeypatch.setattr(panel, "_start_debrief", lambda: None)  # no host process in a test
    monkeypatch.setattr(panel, "_stop_debrief", lambda: None)
    panel.phase_fn, panel.freeplay_fn = (lambda: "menu"), (lambda: live.FreePlaySnapshot())
    panel.q.put(("ended", dict(match_guid=guid, own=0, opp=3, result="Loss 0-3", owner_team=0, playlist=13,
                               abandoned=False, ended_at=None, mode="3v3", overtime=False, line=line,
                               live_metrics=None, goals=[])))
    panel._tick_debrief()
    board = panel.controller
    assert board.state == "ready" and board._live and board.payload["match_guid"] == guid, board.state
    panel.q.put(("report",))
    panel._tick_debrief()
    assert sent == [f"open live-{guid}"], ("the chord opened another match", sent)
    # The app routes "open live-<guid>" to the live match (Home latest-live card or the Matches live row).
    calls = []
    shell = app._App(SimpleNamespace(), SimpleNamespace(), SimpleNamespace(), SimpleNamespace(_reports=reports))
    shell.window = SimpleNamespace(show=lambda: calls.append(("show",)), restore=lambda: None,
                                   focus=lambda: None, evaluate_js=lambda js: calls.append(("js", js)))
    monkeypatch.setattr(shell, "_run_js", lambda script: calls.append(("js", script)))
    shell.open_report(f"live-{guid}")
    scripts = [c[1] for c in calls if c[0] == "js"]
    assert len(scripts) == 1 and "backpostOpenLive" in scripts[0] and guid in scripts[0], calls
    assert "backpostOpenReport" not in scripts[0] and ("show",) in calls, calls
    # The page defines backpostOpenLive and it opens that live match: drawn in test_live_stream_slow.py
