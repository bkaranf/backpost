"""Live-only match note states at read time: download state, GameUpdated, the replay folder, run ordering and Home
cache invalidation."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, brand, db, debrief, epic, focus, matches, psynet, replay_fetch
from backpost.live import normalize_guid

REPO = Path(__file__).resolve().parents[1]
FIXED_NOW = datetime(2026, 12, 10, 20, 30, 0)
RUN_START = "2026-12-10T19:00:00+00:00"
MATCH_END = "2026-12-10T19:20:00+00:00"
RUN_END = "2026-12-10T19:45:00+00:00"
GUID_1 = "LIVE-NOTE-0001"


def _write_fetch_status(data_dir: Path, error: str | None, *, when: str = RUN_END) -> Path:
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / replay_fetch.STATUS_NAME
    path.write_text(json.dumps({"time": when, "count": 0, "error": error, "failed": 0, "table": None}),
                    encoding="utf-8")
    return path


def _seed_live_run(db_path: Path, *, state: str = "ready", owed: bool = True, guid: str = GUID_1) -> int:
    con = db.connect(db_path)
    try:
        sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                          (RUN_START, RUN_END, state)).lastrowid
        db.insert_match(con, guid, MATCH_END, "2v2", 11, 3, 1, 1, "win", "rules", "Epic:me")
        if owed:
            con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        (replay_fetch.FETCH_OWED_KEY.format(sid), RUN_END))
        con.commit()
        return sid
    finally:
        con.close()


def _set_epic_state(monkeypatch, mode: str) -> None:
    if mode == "on":
        monkeypatch.setattr(epic, "account", lambda: {"account_id": "me", "display_name": "Player One",
                                                      "needs_sign_in": False})
        monkeypatch.setattr(epic, "signed_in", lambda: True)
    elif mode == "expired":
        monkeypatch.setattr(epic, "account", lambda: {"account_id": "me", "display_name": "Player One",
                                                      "needs_sign_in": True})
        monkeypatch.setattr(epic, "signed_in", lambda: False)
    else:  # "off" or "signed_out"
        monkeypatch.setattr(epic, "account", lambda: None)
        monkeypatch.setattr(epic, "signed_in", lambda: False)


def test_live_note_states_before_and_after_rl_close(tmp_path, monkeypatch):
    """Every download/fetch state before RL closes (playing/fetching) and after RL closes (ready)."""
    db_path = tmp_path / brand.DB_NAME
    _seed_live_run(db_path, state="ready", owed=True)
    match_row = {"match_guid": GUID_1, "ended_at": focus.stored_local(MATCH_END), "playlist_id": 11}
    demos = tmp_path / "demos"
    demos.mkdir()
    cfg = SimpleNamespace(demos_dir=str(demos))
    con = db.connect_readonly(db_path)
    try:
        # Before Rocket League closes (playing, fetching), with no replay in the replay folder (the pill's
        # evidence): download on stays "Replay coming" (Epic's copy can still come); download not on says
        # "No replay", as the pill does. Without that evidence the note stays "Replay coming".
        for mode, status_err, want in (
            ("on", None, matches.LIVE_NOTE),
            ("on", str(psynet.GameUpdated("261215.1000.540000")), matches.LIVE_NOTE),
            ("off", None, matches.MISSING_NOTE),
            ("signed_out", None, matches.MISSING_NOTE),
            ("expired", None, matches.MISSING_NOTE),
        ):
            _set_epic_state(monkeypatch, mode)
            _write_fetch_status(tmp_path, status_err)
            for run_st in ("playing", "fetching"):
                replays = matches.LocalReplays(con, cfg)
                assert matches.live_note(con, match_row, run_st, replays=replays) == want, (mode, status_err, run_st)
                assert matches.live_note(con, match_row, run_st) == matches.LIVE_NOTE, (mode, run_st)

        # After Rocket League closes (ready + owed):
        # 1. Download on and fetch fine -> "Replay coming".
        _set_epic_state(monkeypatch, "on")
        _write_fetch_status(tmp_path, None)
        assert matches.live_note(con, match_row) == matches.LIVE_NOTE
        assert matches.live_note(con, match_row, "ready") == matches.LIVE_NOTE

        # 2. Download on and close fetch ended on GameUpdated -> "No replay".
        _write_fetch_status(tmp_path, str(psynet.GameUpdated("261215.1000.540000")))
        assert matches.live_note(con, match_row) == matches.MISSING_NOTE
        assert matches.live_note(con, match_row, "ready") == matches.MISSING_NOTE

        # 3. Malformed replay-fetch.json does not crash and does not falsely trigger GameUpdated.
        (tmp_path / "logs" / replay_fetch.STATUS_NAME).write_text("{not-json", encoding="utf-8")
        assert matches.live_note(con, match_row, "ready") == matches.LIVE_NOTE

        # 4. Download off -> "No replay".
        _write_fetch_status(tmp_path, None)
        _set_epic_state(monkeypatch, "off")
        assert matches.live_note(con, match_row) == matches.MISSING_NOTE
        assert matches.live_note(con, match_row, "ready") == matches.MISSING_NOTE

        # 5. Signed out -> "No replay".
        _set_epic_state(monkeypatch, "signed_out")
        assert matches.live_note(con, match_row) == matches.MISSING_NOTE

        # 6. Expired sign-in -> "No replay".
        _set_epic_state(monkeypatch, "expired")
        assert matches.live_note(con, match_row) == matches.MISSING_NOTE
    finally:
        con.close()


def test_live_only_match_with_no_run_state_matches_between_home_and_matches_list(tmp_path, monkeypatch):
    """A live-only match with no run state resolves its note the same way on Home and in Matches."""
    _set_epic_state(monkeypatch, "on")
    db_path = tmp_path / brand.DB_NAME
    reports = tmp_path / "reports"
    reports.mkdir()

    # Case 1: match outside any rl_sessions run.
    con = db.connect(db_path)
    db.insert_match(con, GUID_1, MATCH_END, "2v2", 11, 2, 1, 1, "win", "rules", "Epic:me")
    con.commit()
    home_live = matches.latest_live(con)
    listed = matches.match_list(con, reports)
    list_row = listed["sessions"][0]["rows"][0]
    assert home_live is not None and home_live["note"] == matches.MISSING_NOTE
    assert list_row["note"] == home_live["note"]

    # Case 2: the match inside a run whose state is NULL: the Matches group has no run state.
    # Both Home (live_note(con, m)) and match_list (when s.get("run_state") is None) resolve via _run_at.
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, NULL)",
                (RUN_START, RUN_END))
    con.commit()
    home_null = matches.latest_live(con)
    listed_null = matches.match_list(con, reports)
    list_row_null = listed_null["sessions"][0]["rows"][0]
    assert home_null is not None and home_null["note"] == list_row_null["note"] == matches.MISSING_NOTE
    con.close()


def test_run_at_orders_runs_like_focus_run_windows_including_same_start_tie(tmp_path):
    """_run_at orders runs by (start, id) just like focus.run_windows: higher id wins a tie on start,
    and a later start wins even when its id is smaller."""
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    try:
        # Tie on started_at: id=1 is 'ready', id=2 is 'playing' -> higher id (2, 'playing') wins.
        con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (1, ?, ?, 'ready')",
                    (RUN_START, RUN_END))
        con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (2, ?, ?, 'playing')",
                    (RUN_START, RUN_END))
        con.commit()
        when = focus.stored_local(MATCH_END)
        windows = focus.run_windows(con)
        expected = focus.run_holding(windows, when)
        assert expected is not None and expected["id"] == 2
        assert matches._run_at(con, when) == (expected["id"], expected["state"])

        # Out-of-order ids: id=10 starts later than id=20 -> later start (id=10) wins in both.
        con.execute("DELETE FROM rl_sessions")
        con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (10, ?, ?, 'playing')",
                    ("2026-12-10T19:10:00+00:00", RUN_END))
        con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (20, ?, ?, 'ready')",
                    ("2026-12-10T19:00:00+00:00", RUN_END))
        con.commit()
        windows2 = focus.run_windows(con)
        expected2 = focus.run_holding(windows2, when)
        assert expected2 is not None and expected2["id"] == 10
        assert matches._run_at(con, when) == (expected2["id"], expected2["state"])
    finally:
        con.close()


def _home_api(tmp_path: Path, monkeypatch) -> tuple[app.Api, Path]:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    cfg = tmp_path / "config.yaml"
    demos = tmp_path / "demos"
    demos.mkdir(exist_ok=True)
    cfg.write_text(f"data_dir: {tmp_path.as_posix()}\nplayer_ids: ['Epic:me']\ndemos_dir: {demos.as_posix()}\n",
                   encoding="utf-8")
    reports = tmp_path / "reports"
    reports.mkdir(exist_ok=True)
    api = app.Api(SimpleNamespace(), reports, cfg)
    api.run_checks = lambda *a, **k: None
    return api, tmp_path / brand.DB_NAME


def test_home_live_card_rebuilds_on_download_state_owed_mark_and_day_change(tmp_path, monkeypatch):
    """Home's cached live card (_live_pick) rebuilds when download state, owed marks, fetch status or day change."""
    clock = [FIXED_NOW]
    monkeypatch.setattr(debrief, "_now", lambda: clock[0])
    _set_epic_state(monkeypatch, "on")
    api, db_path = _home_api(tmp_path, monkeypatch)
    sid = _seed_live_run(db_path, state="ready", owed=True)

    # Initial cached read: download on + owed -> "Replay coming".
    first = api.latest_report()
    assert first["latest"]["note"] == matches.LIVE_NOTE
    stamp_initial = api._live_pick[0]

    # 1. Replay download state changes ("on" -> "off" -> "expired" -> "on") -> rebuilt each time.
    _set_epic_state(monkeypatch, "off")
    off_resp = api.latest_report()
    assert off_resp["latest"]["note"] == matches.MISSING_NOTE
    assert api._live_pick[0] != stamp_initial

    _set_epic_state(monkeypatch, "expired")
    exp_resp = api.latest_report()
    assert exp_resp["latest"]["note"] == matches.MISSING_NOTE

    _set_epic_state(monkeypatch, "on")
    on_again = api.latest_report()
    assert on_again["latest"]["note"] == matches.LIVE_NOTE

    # 2. Owed mark dropped -> rebuilt to "No replay", re-added -> rebuilt to "Replay coming".
    con = db.connect(db_path)
    con.execute("DELETE FROM meta WHERE key = ?", (replay_fetch.FETCH_OWED_KEY.format(sid),))
    con.commit()
    con.close()
    no_owed = api.latest_report()
    assert no_owed["latest"]["note"] == matches.MISSING_NOTE

    con = db.connect(db_path)
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (replay_fetch.FETCH_OWED_KEY.format(sid), RUN_END))
    con.commit()
    con.close()
    re_owed = api.latest_report()
    assert re_owed["latest"]["note"] == matches.LIVE_NOTE
    stamp_before_day = api._live_pick[0]

    # 3. Day rolls over (fixed clock advances one day) -> stamp changes and live pick rebuilds.
    calls = [0]
    orig_latest_live = matches.latest_live

    def spy_latest_live(*a, **k):
        calls[0] += 1
        return orig_latest_live(*a, **k)

    monkeypatch.setattr(matches, "latest_live", spy_latest_live)
    api.latest_report()  # Same day: cache hit, no rebuild.
    assert calls[0] == 0
    clock[0] = datetime(2026, 12, 11, 0, 5, 0)
    api.latest_report()  # New day: cache miss, rebuilt.
    assert calls[0] == 1
    assert api._live_pick[0] != stamp_before_day


def test_later_fetch_bringing_replay_shows_replay_with_no_leftover_no_replay(tmp_path, monkeypatch):
    """No replay is computed at read time only: once a later fetch brings the replay, every page shows it."""
    monkeypatch.setattr(debrief, "_now", lambda: FIXED_NOW)
    _set_epic_state(monkeypatch, "on")
    api, db_path = _home_api(tmp_path, monkeypatch)
    sid = _seed_live_run(db_path, state="ready", owed=True)
    _write_fetch_status(tmp_path, str(psynet.GameUpdated("261215.1000.540000")))

    # While GameUpdated stands: Home, Matches, and Session all say "No replay".
    assert api.latest_report()["latest"]["note"] == matches.MISSING_NOTE
    assert api.matches()["sessions"][0]["rows"][0]["note"] == matches.MISSING_NOTE
    assert api.session(sid)["cards"][0]["note"] == matches.MISSING_NOTE

    # Later fetch succeeds, drops the owed mark, clears the fetch error, and parses the replay into games.
    _write_fetch_status(tmp_path, None, when="2026-12-10T20:15:00+00:00")
    con = db.connect(db_path)
    con.execute("DELETE FROM meta WHERE key = ?", (replay_fetch.FETCH_OWED_KEY.format(sid),))
    gid = con.execute(
        "INSERT INTO games (path, player_id, played_at, playlist_id, team_size, duration_s, won, own_score, "
        "opp_score, active_seconds, parsed_at, match_guid) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (f"{GUID_1}.replay", "Epic:me", MATCH_END, 11, 2, 300.0, 1, 3, 1, 300.0, "2026-12-10T20:15:00+00:00", GUID_1),
    ).lastrowid
    con.execute("UPDATE matches SET game_id = ? WHERE match_guid = ?", (gid, GUID_1))
    con.commit()
    con.close()

    home_after = api.latest_report()
    assert home_after["latest"]["game_id"] == gid
    assert home_after["latest"].get("note") != matches.MISSING_NOTE

    matches_row = api.matches()["sessions"][0]["rows"][0]
    assert matches_row["replay"] is True and matches_row["game_id"] == gid
    assert matches_row.get("note") != matches.MISSING_NOTE

    session_card = api.session(sid)["cards"][0]
    assert session_card["replay"] is True and session_card["game_id"] == gid
    assert session_card.get("note") != matches.MISSING_NOTE


# --- the note of a playing run and the pill name the replay alike ---
# With replay download not on, the pill says "No replay saved" when the replay folder holds no replay of the match
# (debrief_ui.ReplayFolder.holds). Matches and Session read the same folder while Rocket League runs.
END_S = datetime.fromisoformat(MATCH_END).timestamp()
LINE = {"score": 300, "goals": 1, "assists": 0, "saves": 1, "shots": 3}
GAME_FILE = "5E7A1B2CFA4E0000B9D8C7A6F5E4D3C2"  # A made-up game id with the demo mark (tools/fixture_anon.py); the game names its replay file by its own id, not the match's


def _save_replay(demos: Path, at: float) -> Path:
    path = demos / f"{GAME_FILE}.replay"
    path.write_bytes(b"replay")
    os.utime(path, (at, at))
    return path


def _pill_unsaved(tmp_path: Path, monkeypatch, demos: Path) -> bool:
    """True when the pill of the match says "No replay saved" (the overlay's ended path)."""
    from backpost import overlay
    where = tmp_path / "pill"
    where.mkdir(exist_ok=True)
    monkeypatch.chdir(where)
    panel = overlay.Overlay(playlists=[11], demos_dir=demos)
    panel.controller.rl_running = lambda: True
    for step in ("_supervise_debrief", "_journal_step", "_open_step"):
        setattr(panel, step, lambda phase: None)
    panel._check_rl_closed = lambda: None
    panel.phase_fn = lambda: "ended"
    panel.q.put(("ended", {"match_guid": GUID_1, "playlist": 11, "own": 3, "opp": 1, "overtime": False,
                           "line": dict(LINE), "owner_team": 0, "mode": "2v2", "ended_at": END_S, "goals": []}))
    panel._tick_debrief()
    return panel.controller.payload.get("unsaved_replay") is True


def _page_notes(api, sid: int) -> tuple[dict, dict]:
    """{guid: row} of Matches and {guid: card} of Session."""
    rows = {r["match_guid"]: r for s in api.matches()["sessions"] for r in s["rows"]}
    cards = {c["match_guid"]: c for c in api.session(sid)["cards"]}
    return rows, cards


@pytest.mark.parametrize("state, mode, saved, skip, want, unsaved", [
    ("saved", "off", True, None, matches.LIVE_NOTE, False),
    ("absent", "off", False, None, matches.MISSING_NOTE, True),
    ("expired", "expired", False, None, matches.MISSING_NOTE, True),
    ("expired-saved", "expired", True, None, matches.LIVE_NOTE, False),
    ("skipped", "off", False, "too short: 95s", matches.skipped_note("too short: 95s"), True),
])
def test_playing_run_note_names_the_replay_as_the_pill_does(tmp_path, monkeypatch, state, mode, saved, skip,
                                                            want, unsaved):
    """Replay download not on, Rocket League still running: Matches and Session say "No replay" where the pill
    says "No replay saved", and "Replay coming" where the replay folder holds the match's replay (matched by its
    write time). A skipped replay keeps its reason."""
    _set_epic_state(monkeypatch, mode)
    api, db_path = _home_api(tmp_path, monkeypatch)
    sid = _seed_live_run(db_path, state="playing", owed=False)
    demos = tmp_path / "demos"
    if saved:
        _save_replay(demos, END_S + 3.0)
    if skip:
        name = normalize_guid(GUID_1)
        con = db.connect(db_path)
        con.execute("INSERT INTO replays (path, file_name, status, reason, seen_at) VALUES (?, ?, 'skipped', ?, ?)",
                    (str(demos / f"{name}.replay"), f"{name}.replay", skip, RUN_END))
        con.commit()
        con.close()

    rows, cards = _page_notes(api, sid)
    assert rows[GUID_1]["note"] == cards[GUID_1]["note"] == want, (state, rows[GUID_1], cards[GUID_1])
    assert rows[GUID_1]["missing"] is (want == matches.MISSING_NOTE), state
    assert _pill_unsaved(tmp_path, monkeypatch, demos) is unsaved, state


def test_playing_run_note_says_replay_coming_when_the_replay_folder_cannot_be_read(tmp_path, monkeypatch):
    """Download off alone does not show that no replay was saved: a replay folder that cannot be listed (a file in
    its place, a refused listing), or no known folder, keeps "Replay coming". Only a missing folder is empty."""
    from backpost import debrief_ui
    _set_epic_state(monkeypatch, "off")
    api, db_path = _home_api(tmp_path, monkeypatch)
    sid = _seed_live_run(db_path, state="playing", owed=False)
    demos = tmp_path / "demos"
    demos.rmdir()
    demos.write_bytes(b"not a folder")
    rows, cards = _page_notes(api, sid)
    assert rows[GUID_1]["note"] == cards[GUID_1]["note"] == matches.LIVE_NOTE

    demos.unlink()
    demos.mkdir()
    real_scandir = os.scandir

    def refuse(path):
        if Path(path) == demos:
            raise PermissionError(13, "Access is denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(debrief_ui.os, "scandir", refuse)
    rows, cards = _page_notes(api, sid)
    assert rows[GUID_1]["note"] == cards[GUID_1]["note"] == matches.LIVE_NOTE
    monkeypatch.setattr(debrief_ui.os, "scandir", real_scandir)
    demos.rmdir()
    rows, cards = _page_notes(api, sid)
    assert rows[GUID_1]["note"] == cards[GUID_1]["note"] == matches.MISSING_NOTE

    con = db.connect_readonly(db_path)
    try:
        row = {"match_guid": GUID_1, "ended_at": focus.stored_local(MATCH_END), "playlist_id": 11}
        assert matches.live_note(con, row, "playing", replays=matches.LocalReplays(con, None)) == matches.LIVE_NOTE
    finally:
        con.close()


def test_a_replay_saved_after_the_first_read_turns_the_note_to_replay_coming(tmp_path, monkeypatch):
    """A replay saved later from the match's end screen: every page read before it says "No replay", every read
    after it "Replay coming", Home's cached card too."""
    monkeypatch.setattr(debrief, "_now", lambda: FIXED_NOW)
    _set_epic_state(monkeypatch, "off")
    api, db_path = _home_api(tmp_path, monkeypatch)
    sid = _seed_live_run(db_path, state="playing", owed=False)
    old = END_S - 3600.0  # The folder's time well before the save: one clock tick could hold its making and the save
    os.utime(tmp_path / "demos", (old, old))
    rows, cards = _page_notes(api, sid)
    assert rows[GUID_1]["note"] == cards[GUID_1]["note"] == matches.MISSING_NOTE
    assert api.latest_report()["latest"]["note"] == matches.MISSING_NOTE

    _save_replay(tmp_path / "demos", END_S + 40.0)
    rows, cards = _page_notes(api, sid)
    assert rows[GUID_1]["note"] == cards[GUID_1]["note"] == matches.LIVE_NOTE
    assert api.latest_report()["latest"]["note"] == matches.LIVE_NOTE


def test_a_later_matchs_replay_is_not_this_matchs_and_the_folder_is_listed_once(tmp_path, monkeypatch):
    """Three matches of one playing run, only the newest replay saved: the two older matches say "No replay" (that
    replay was written after the next match ended), the newest "Replay coming". Each page lists the replay folder
    once, not once for each match."""
    from backpost import debrief_ui
    _set_epic_state(monkeypatch, "off")
    api, db_path = _home_api(tmp_path, monkeypatch)
    sid = _seed_live_run(db_path, state="playing", owed=False)
    guids = [GUID_1, "LIVE-NOTE-0002", "LIVE-NOTE-0003"]
    con = db.connect(db_path)
    for guid, end in zip(guids[1:], ("2026-12-10T19:28:00+00:00", "2026-12-10T19:36:00+00:00")):
        db.insert_match(con, guid, end, "2v2", 11, 2, 1, 1, "win", "rules", "Epic:me")
    con.commit()
    con.close()
    _save_replay(tmp_path / "demos", datetime.fromisoformat("2026-12-10T19:36:03+00:00").timestamp())
    listings = []
    real_read = debrief_ui.read_replay_folder
    monkeypatch.setattr(debrief_ui, "read_replay_folder",
                        lambda folder, **kw: listings.append(folder) or real_read(folder, **kw))

    rows, cards = _page_notes(api, sid)
    want = [matches.MISSING_NOTE, matches.MISSING_NOTE, matches.LIVE_NOTE]
    assert [rows[g]["note"] for g in guids] == [cards[g]["note"] for g in guids] == want
    assert len(listings) == 2, listings  # One for Matches, one for Session


def test_a_replay_the_engine_already_read_is_not_this_matchs(tmp_path, monkeypatch):
    """A replay of an older match saved from the match history after this match ended, and already read by the
    engine, is not this match's: the match still says "No replay"."""
    _set_epic_state(monkeypatch, "off")
    api, db_path = _home_api(tmp_path, monkeypatch)
    sid = _seed_live_run(db_path, state="playing", owed=False)
    older = _save_replay(tmp_path / "demos", END_S + 30.0)
    con = db.connect(db_path)
    con.execute("INSERT INTO replays (path, file_name, mtime, status, seen_at) VALUES (?, ?, ?, 'parsed', ?)",
                (str(older), older.name, END_S + 30.0, RUN_END))
    con.commit()
    con.close()
    rows, cards = _page_notes(api, sid)
    assert rows[GUID_1]["note"] == cards[GUID_1]["note"] == matches.MISSING_NOTE
