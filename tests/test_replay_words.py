"""The replay words and the small state faults.

- A live-only match's replay has four states with one word set on every surface (Session, Matches, the
  match view): "Replay coming" (Rocket League open, or the replays downloading), "Reading replay", "No replay",
  "Skipped: <reason>". The Session page reads "Downloading your replays" and "Reading replays: 3 of 9".
- The skip reason in player words (never the engine's raw reason); one verb for the download.
- A backup folder whose drive or parent folder is not there is refused at save.
"""
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from backpost import app, app_settings, brand, db, debrief, focus, matches, replay_count, replay_fetch
from helpers_node_ts import run_ts

REPO = Path(__file__).resolve().parents[1]


def test_four_replay_states_one_word_each(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "replay_download_state", lambda signed_in=None: "on")
    m = {"ended_at": datetime(2026, 11, 25, 10, 0)}  # no guid: no skip row is read
    notes = {state: matches.live_note(None, m, state) for state in ("playing", "fetching", "analysing", "ready",
                                                                    "error", None)}
    assert notes == {"playing": "Replay coming", "fetching": "Replay coming", "analysing": "Reading replay",
                     "ready": "No replay", "error": "No replay", None: "No replay"}, notes
    assert debrief.TEXT["replay_pending"] == matches.LIVE_NOTE, "the pill's word is the list's word"
    for word in ("pending", "Analysing", "analysed", "Downloading", "not available"):
        assert all(word not in note for note in notes.values()), (word, notes)
    # A 'ready' run whose replays are still owed after a failed close fetch (the fetch_owed mark) reads as a
    # replay to come; the same run without the mark, and an 'error' run with one, read "No replay"
    con = db.connect(tmp_path / brand.DB_NAME)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                ("2026-11-25T09:00:00+00:00", "2026-11-25T10:00:00+00:00"))
    con.commit()
    marked = {"ended_at": focus.stored_local("2026-11-25T09:30:00+00:00")}
    assert matches.live_note(con, marked) == matches.live_note(con, marked, "ready") == notes["ready"]
    con.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                (replay_fetch.FETCH_OWED_KEY.format(1), "2026-11-25T10:00:00+00:00"))
    con.commit()
    assert matches.live_note(con, marked) == matches.live_note(con, marked, "ready") == notes["playing"]
    assert matches.live_note(con, marked, "error") == notes["error"]
    con.close()


def test_the_match_list_reads_the_replay_marks_once_per_page(tmp_path, monkeypatch):
    """The Matches list gives each run's live matches the run's note; the fetch_owed marks are read once for the
    page, never once per match."""
    monkeypatch.setattr(app_settings, "replay_download_state", lambda signed_in=None: "on")
    con = db.connect(tmp_path / brand.DB_NAME)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                ("2026-11-25T09:00:00+00:00", "2026-11-25T10:00:00+00:00"))
    con.executemany("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                    "VALUES (?, ?, '2v2', 11, 2, 1, 1, 'win')",
                    [(f"{n:032X}", f"2026-11-25T09:{n:02d}:00+00:00") for n in (10, 20, 30)])
    con.commit()

    def notes():
        reads = []
        con.set_trace_callback(lambda sql: reads.append(sql) if "FROM meta" in sql else None)
        try:
            rows = [r for s in matches.match_list(con, tmp_path / "reports")["sessions"] for r in s["rows"]]
        finally:
            con.set_trace_callback(None)
        assert len(reads) <= 1, reads
        return {r["note"] for r in rows if not r["replay"]}, len(rows)

    assert notes() == ({matches.MISSING_NOTE}, 3)
    con.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                (replay_fetch.FETCH_OWED_KEY.format(1), "2026-11-25T10:00:00+00:00"))
    con.commit()
    assert notes() == ({matches.LIVE_NOTE}, 3)
    con.close()


def test_the_match_list_reads_the_runs_once_per_page_for_matches_outside_every_run(tmp_path):
    """A group with no run state read rl_sessions again for each of its live-only matches."""
    con = db.connect(tmp_path / brand.DB_NAME)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                ("2026-11-24T09:00:00+00:00", "2026-11-24T10:00:00+00:00"))
    con.executemany("INSERT INTO matches (match_guid, ended_at, mode, playlist, own_score, opp_score, won, outcome) "
                    "VALUES (?, ?, '2v2', 11, 2, 1, 1, 'win')",
                    [(f"{n:032X}", f"2026-11-25T09:{n:02d}:00+00:00") for n in (10, 20, 30)])
    con.commit()
    reads = []
    con.set_trace_callback(lambda sql: reads.append(sql) if "FROM rl_sessions" in sql else None)
    try:
        listed = matches.match_list(con, tmp_path / "reports")
    finally:
        con.set_trace_callback(None)
        con.close()
    assert [r["note"] for s in listed["sessions"] for r in s["rows"]] == [matches.MISSING_NOTE] * 3
    assert len(reads) == 1, reads


PLAYED = "AB12CD34FA4E00002222333344445555"  # An invented match of a run


def _played(path, ended, guid=PLAYED) -> None:
    """The live client stored a match that ended at `ended`."""
    con = sqlite3.connect(str(path))
    db.insert_match(con, guid, ended, "2v2", 11, 2, 1, 1, "win", "rules")
    con.commit()
    con.close()


def _read(path, guid=PLAYED) -> None:
    """The watcher read the replay of the match `guid`: it is a stored game."""
    con = sqlite3.connect(str(path))
    con.execute("INSERT INTO games (path, player_id, played_at, playlist_id, team_size, duration_s, won, own_score, "
                "opp_score, active_seconds, parsed_at, match_guid) SELECT match_guid || '.replay', 'Epic:me', ended_at, "
                "11, 2, 300.0, 1, 2, 1, 300.0, ended_at, match_guid FROM matches WHERE match_guid = ?", (guid,))
    con.commit()
    con.close()


def _note(path) -> str:
    """The note of the last live match in the database at `path`, read as the app reads it."""
    con = sqlite3.connect(str(path))
    try:
        guid, ended = con.execute("SELECT match_guid, ended_at FROM matches ORDER BY ended_at DESC").fetchone()
        return matches.live_note(con, {"match_guid": guid, "ended_at": focus.stored_local(ended)})
    finally:
        con.close()


def _restart(w, *, fails):
    """A new engine: a new fetcher on the same database, its fetch counted (failing or good), Rocket League closed."""
    demos = w.path.parent / "demos"
    f = replay_fetch.ReplayFetcher(SimpleNamespace(data_dir=None), demos, str(w.path), log=w.lines.append,
                                   clock=lambda: w.now)
    f.rl_running = lambda: False

    def fetch_once():
        f._failed, f.last_count, f.last_error = fails, 0, "history: OSError" if fails else None
        return 0

    f._fetch_once = fetch_once
    return f


def _marks(path) -> list[str]:
    con = sqlite3.connect(str(path))
    try:
        return [k for k, in con.execute("SELECT key FROM meta WHERE key LIKE 'fetch_owed:%' ORDER BY key")]
    finally:
        con.close()


def test_a_failed_close_fetch_keeps_the_replay_coming_until_it_is_read(tmp_path, monkeypatch):
    """The run closes, every close fetch fails and the run is released: it ends 'ready' (watcher.advance_sessions)
    with no replay yet, though a later fetch may bring one. Its match reads "Replay coming", also after an engine
    restart and a good fetch without it, until its replay is read."""
    import test_fetch_write_failure_recovers as world
    monkeypatch.setattr(app_settings, "replay_download_state", lambda signed_in=None: "on")
    w = world._world(tmp_path, monkeypatch)
    _played(w.path, world._iso(world.WALL_START + timedelta(seconds=5)))
    w.fetch_fails = True
    world._play_then_close(w, world.END + 60.0)
    assert len(w.fetches) == replay_fetch.CLOSE_TRIES, w.fetches
    (sid, _start, _end, state), = world._rows(w)
    assert state == "analysing" and _marks(w.path) == [replay_fetch.FETCH_OWED_KEY.format(sid)]
    con = sqlite3.connect(str(w.path))
    con.execute("UPDATE rl_sessions SET state = 'ready'")
    con.commit()
    con.close()
    assert _note(w.path) == matches.LIVE_NOTE
    f = _restart(w, fails=True)
    f.tick(w.now + 1.0)
    f.fetch_now()  # a failed fetch keeps the mark
    assert _marks(w.path) and _note(w.path) == matches.LIVE_NOTE
    f = _restart(w, fails=False)
    f.fetch_now()  # a good fetch, but the list did not hold the match yet
    assert _marks(w.path) and _note(w.path) == matches.LIVE_NOTE
    _read(w.path)
    f.fetch_now()
    assert _marks(w.path) == []


def test_a_relaunch_after_a_failed_close_fetch_keeps_the_mark(tmp_path, monkeypatch):
    """The close fetch fails and Rocket League starts again before its retry: the run is released without its
    replays, so it is marked as a gave-up close is."""
    import test_fetch_write_failure_recovers as world
    w = world._world(tmp_path, monkeypatch)
    _played(w.path, world._iso(world.WALL_START + timedelta(seconds=5)))
    w.fetch_fails = True
    world._play_then_close(w, world.EXIT + 8.0)
    assert len(w.fetches) == 1 and w.f._close_retry_at is not None, w.fetches
    world._relaunch(w, w.now)
    world._run(w, w.now + 30.0)
    rows = world._rows(w)
    assert [r[3] for r in rows] == ["analysing", "playing"], rows
    assert _marks(w.path) == [replay_fetch.FETCH_OWED_KEY.format(rows[0][0])]


def test_a_good_close_fetch_leaves_no_mark(tmp_path, monkeypatch):
    import test_fetch_write_failure_recovers as world
    w = world._world(tmp_path, monkeypatch)
    world._play_then_close(w, world.END + 60.0)
    assert [r[3] for r in world._rows(w)] == ["analysing"] and _marks(w.path) == []


def test_a_replay_mark_older_than_fourteen_days_goes_at_the_engine_start(tmp_path, monkeypatch):
    import test_fetch_write_failure_recovers as world
    w = world._world(tmp_path, monkeypatch)
    now = world.WALL_START
    con = sqlite3.connect(str(w.path))
    days = replay_fetch.FETCH_OWED_DAYS
    con.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", [
        (replay_fetch.FETCH_OWED_KEY.format(1), world._iso(now - timedelta(days=days, minutes=1))),
        (replay_fetch.FETCH_OWED_KEY.format(2), world._iso(now - timedelta(days=days - 1)))])
    con.commit()
    con.close()
    f = _restart(w, fails=True)
    f.tick(w.now + 1.0)
    assert _marks(w.path) == [replay_fetch.FETCH_OWED_KEY.format(2)]


def test_skip_reasons_in_player_words_never_the_raw_reason():
    words = matches.skip_words
    assert words("playlist 34 not in [11, 13]") == "Backpost reads Ranked 1v1, 2v2 and 3v3"
    assert words("playlist 11 not in [13]") == "Backpost reads Ranked 1v1, 2v2 and 3v3"
    assert words("playlist 3 not in []") == "Backpost reads Ranked 1v1, 2v2 and 3v3"
    assert words("retry: playlist 29 not in [11, 13]") == "Backpost reads Ranked 1v1, 2v2 and 3v3"
    assert words("too short: 121s < 180s") == "Ended early (2:01)"
    assert words("parse_error: parser could not read C:\\x.replay (game patch?): ValueError: bad") == \
        "The replay could not be read"
    # backfill's stats failure (backfill.py "metrics failed: <exc>"): the exception stays in the log
    assert words("metrics failed: KeyError: 'boost'") == "The replay could not be read"
    assert words("none of player_ids on roster: Epic:abc") == "Your account is not in this replay"
    assert words("retry: none of player_ids on roster: Epic:abc") == "Your account is not in this replay"
    assert words("something new the engine says") == "", "an unknown reason is a log line: no words"
    assert matches.skipped_note("playlist 34 not in [11, 13]") == "Not counted: Backpost reads Ranked 1v1, 2v2 and 3v3"
    assert matches.skipped_note("playlist 3 not in []") == "Not counted: Backpost reads Ranked 1v1, 2v2 and 3v3"
    assert matches.skipped_note("too short: 121s < 180s") == "Skipped: Ended early (2:01)"
    assert matches.skipped_note("something new") == "Skipped"


def test_not_counted_reason_built_from_playlist_at_read_time(tmp_path):
    """A non-ranked live match builds its not-counted note from playlist_id at read time,
    before consulting any stored skip reason or run state."""
    from backpost import db
    want = matches.NOT_COUNTED_NOTE
    when = datetime(2026, 11, 25, 10, 0)
    # No DB / no stored skip row: non-ranked playlists still return the not-counted note in every run state
    for pid in (3, 6, 29, 34, "29"):
        for state in ("playing", "fetching", "analysing", "ready", "error", None):
            assert matches.live_note(None, {"playlist_id": pid, "ended_at": when}, state) == want, (pid, state)
    # With a DB holding a different or stale skip reason for a non-ranked match, playlist_id wins at read time
    con = db.connect(tmp_path / "backpost.db")
    guid_casual = "AABBCCDD000011112222333344445555"
    guid_ranked = "11223344" + "000011112222333344445555"
    con.execute("INSERT INTO replays (path, file_name, status, reason, seen_at) VALUES (?, ?, 'skipped', ?, ?)",
                ("casual.replay", f"{guid_casual}.replay", "too short: 90s < 180s", "2026-11-25T10:01:00"))
    con.execute("INSERT INTO replays (path, file_name, status, reason, seen_at) VALUES (?, ?, 'skipped', ?, ?)",
                ("ranked.replay", f"{guid_ranked}.replay", "too short: 121s < 180s", "2026-11-25T10:02:00"))
    con.commit()
    assert matches.live_note(con, {"playlist_id": 3, "match_guid": guid_casual, "ended_at": when}, "ready") == want
    # Ranked playlists (10, 11, 13) and missing/malformed playlist_id fall through to skip reason or run state
    assert matches.live_note(con, {"playlist_id": 13, "match_guid": guid_ranked, "ended_at": when}, "ready") == \
        "Skipped: Ended early (2:01)"
    for pid in (10, 11, 13, "13", None, True, "bad"):
        assert matches.live_note(con, {"playlist_id": pid, "ended_at": when}, "playing") == "Replay coming", pid
        assert matches.live_note(con, {"playlist_id": pid, "ended_at": when}, "ready") == "No replay", pid
    con.close()


def _api(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes((REPO / "config.example.yaml").read_bytes())
    api = app.Api(SimpleNamespace(), tmp_path / "reports", cfg)
    api.run_checks = lambda *a, **k: None
    return api, cfg


def test_a_backup_folder_with_no_parent_is_refused(tmp_path, monkeypatch):
    api, cfg = _api(tmp_path, monkeypatch)
    before = cfg.read_bytes()
    gone = tmp_path / "no-such-drive" / "Backups"
    refused = api.save_settings({"backup_dir": str(gone)})
    assert refused == {"ok": False, "field": "backup_dir", "message": app.BACKUP_DIR_MISSING}, refused
    assert cfg.read_bytes() == before, "a refused save leaves the settings file as it was"
    made = tmp_path / "Backups"  # its parent exists: the backup makes the folder itself
    saved = api.save_settings({"backup_dir": str(made)})
    assert saved["ok"] is True, saved
    relative = api.save_settings({"backup_dir": "copies"})  # read against the data folder, which exists
    assert relative["ok"] is True, relative


def test_usual_card_names_the_matches_with_no_replay(monkeypatch):
    """The counted live-only matches of the card's playlist are named, other playlists not; the card's words carry
    both forms. When forfeits have replays that were skipped as too short, the line says "no replay stats", which is
    true for a missing and a skipped replay, never "no replay"."""
    from backpost import session_data, stat_views
    monkeypatch.setattr(stat_views, "session_usual", lambda con, ids: {"state": "ready", "mode": "2v2", "rows": []})
    monkeypatch.setattr(session_data, "_stats_fill", lambda *a, **k: None)
    # a Casual 2v2 match (playlist 2) has the card's team size but is not of its playlist (Ranked 2v2): not named
    live = [{"playlist_id": 11, "mode": "2v2"}, {"playlist_id": 11, "mode": "2v2"}, {"playlist_id": 13, "mode": "3v3"},
            {"playlist_id": 2, "mode": "2v2"}]
    usual = app._session_usual(None, [{"id": 1}], set(), live=live)
    assert usual["no_replay"] == 2, usual
    assert app._session_usual(None, [{"id": 1}], set())["no_replay"] == 0, "no live match: nothing named"
    words = stat_views.USUAL_TEXT
    assert words["usual_no_replay_one"].format(n=1) == "1 match with no replay stats is not in this card."
    assert words["usual_no_replay_many"].format(n=4) == "4 matches with no replay stats are not in this card."


def test_smoke_fixture_words_are_the_engines():
    """The smoke fixtures copy the engine's card words, so the drawn smoke states show today's text: every Session
    usual words block is stat_views.words("usual") and every Progress band words block is stat_views.words("band").
    A correct fixture alone does not show that it agrees with the engine."""
    import json
    from backpost import stat_views

    def blocks(rel, mark):
        found = []

        def walk(value):
            if isinstance(value, dict):
                if mark in value:
                    found.append(value)
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        walk(json.loads((REPO / rel).read_text(encoding="utf-8")))
        return found
    for kind, mark, files in (
            ("usual", "usual_legend", ("ui/smoke/session.fixtures.json",)),
            ("band", "band_legend", ("ui/smoke/progress-setup.fixtures.json", "tools/ui_smoke_fixtures.json"))):
        engine = stat_views.words(kind)
        for rel in files:
            found = blocks(rel, mark)
            differ = sorted({(k, b[k]) for b in found for k in b if k in engine and b[k] != engine[k]})
            assert found and not differ, (rel, differ)


def test_one_signed_in_sentence_from_the_engine():
    """Setup showed "Signed in to Epic. Your replays come in after you close the game." in the Replay
    source row beside the page's own "Signed in. Your replays download after you close Rocket League." after a
    sign-in. One sentence, the engine's Replay source check; the page draws no copy of it."""
    from backpost import app_settings
    signed_in = app_settings.check_replay_source(signed_in=lambda: True)
    assert (signed_in.name, signed_in.level) == ("replay_source", "ok"), signed_in
    assert signed_in.text == "Signed in. Your replays download after you close Rocket League.", signed_in.text


def test_one_word_set_in_one_place_engine_and_page():
    """The engine's words are backpost/brand.py's; the page's fallbacks are ui/src/shell/words.ts REPLAY and
    DOWNLOAD; the two sets are equal, and the notes, the Session text and the pill's word read brand."""
    # words.ts as it runs (node), never a regex over its text
    page = run_ts("shell/words.ts", "out({REPLAY: m.REPLAY, DOWNLOAD: m.DOWNLOAD});")
    assert page["REPLAY"] == {
        "coming": brand.REPLAY_COMING, "reading": brand.REPLAY_READING, "none": brand.REPLAY_NONE,
        "skipped": brand.REPLAY_SKIPPED, "downloading": brand.REPLAYS_DOWNLOADING, "failed": brand.REPLAYS_FAILED}
    download = page["DOWNLOAD"]
    assert (download["running"], download["failed"], download["busy"]) == (
        brand.DOWNLOAD_RUNNING, brand.DOWNLOAD_FAILED, brand.DOWNLOAD_BUSY)
    # the one place holds these words (pinned as text, not as the constant against itself)
    assert (brand.REPLAY_COMING, brand.REPLAY_READING, brand.REPLAY_NONE, brand.REPLAY_SKIPPED) == (
        "Replay coming", "Reading replay", "No replay", "Skipped")
    assert (brand.REPLAYS_DOWNLOADING, brand.REPLAYS_FAILED) == (
        "Downloading your replays", "Couldn't read every replay. The stats below use the matches that worked.")
    assert (brand.DOWNLOAD_RUNNING, brand.DOWNLOAD_DONE.format(n=2, replays="replays"), brand.DOWNLOAD_FAILED,
            brand.DOWNLOAD_BUSY, brand.DOWNLOAD_OFF) == (
        "Downloading…", "Downloaded 2 new replays", "Download failed. Try again in a minute.",
        "Another download is running. Try again in a minute.", "Download is off during playback")
    # The page has no signed-in sentence of its own (the Replay source row shows the engine's)
    assert download == {"now": "Download now", "running": brand.DOWNLOAD_RUNNING, "failed": brand.DOWNLOAD_FAILED,
                        "busy": brand.DOWNLOAD_BUSY}, download


def test_download_now_messages_use_the_one_verb():
    from backpost import brand
    assert app._downloaded(1) == "Downloaded 1 new replay" and app._downloaded(3) == "Downloaded 3 new replays"
    busy = SimpleNamespace(last_error="busy", last_failed=0)
    failed = SimpleNamespace(last_error="network down", last_failed=0)
    signed_out = SimpleNamespace(last_error="signed out", last_failed=0)
    assert app._fetch_text(busy, [], app._downloaded(0)) == brand.DOWNLOAD_BUSY
    assert app._fetch_text(failed, [], app._downloaded(0)) == brand.DOWNLOAD_FAILED
    assert app._fetch_text(signed_out, [], app._downloaded(0)) == "Sign in to Epic in Settings first."


def test_game_update_line_names_rank_and_replay_sync():
    """The Rocket League updated line reaches Setup and Settings as it is (controller.ts fetchError
    keeps it), naming both rank and replay sync; the prefix the page and the engine key on stays."""
    from backpost import psynet
    line = psynet.GameUpdated("260918.75141.528314").args[0]
    assert line == "Rocket League updated (260918.75141.528314); rank and replay sync need a Backpost update", line
    assert line.startswith("Rocket League updated") and "fetch" not in line.lower()


def test_history_note_says_no_replay_not_the_service(tmp_path):
    from backpost import db, replay_fetch
    con = db.connect(tmp_path / "backpost.db")
    con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (replay_fetch.HISTORY_GAP_KEY.format(7), "3"))
    note = app._history_note(con, 7)
    assert note == "No replay for 3 matches: Rocket League keeps the replays of your last 20 matches only.", note
    assert "PsyNet" not in note and app._history_note(con, 8) is None
    con.close()


def test_match_view_no_data_line_is_not_a_replay_state():
    """The match view opens a read replay only: its line under a part with no data ("Speed not available") is no
    replay state word and does not repeat the title."""
    line = debrief.EMPTY["no_replay"]
    assert line == "The replay has no data for this."
    for word in ("not available", "pending", "analysed", "coming", "No replay"):
        assert word.lower() not in line.lower(), word


def test_smoke_states_for_a_skipped_row_and_a_failed_close_with_no_text():
    """Matches: a live-only row whose replay was skipped promises no stats ("Live stats only."; the stopped session
    wrote a backspace character into the regex, so the row promised stats that never come). Session: a failed close
    with no engine text says what went wrong (never "Working")."""
    import json
    mx = json.loads((REPO / "ui" / "smoke" / "matches.fixtures.json").read_text(encoding="utf-8"))
    row = mx["skipped"]["sessions"][0]["rows"][0]
    assert row["note"] == matches.skipped_note("too short: 121s < 180s") and row["match_guid"] == "LIVE0001"
    # The row opens in the match pane (MatchViewLive.tsx liveLine), the note beside the line
    state = mx["states"]["live-skipped"]
    assert state["pre"] == [{"click": '#m-sessions [data-live="LIVE0001"]'}] and state["count"] == {"#m-live": 1, ".ml-detail": 0}
    assert state["expect"]["#m-live-line"] == "Live stats only. " + row["note"]
    # the long state's skipped row (its note moved to the word set) promises no stats either: the ui smoke failed on
    # the old "Live stats for now" expectation (finisher session 2)
    long_row = next(r for s in mx["long"]["sessions"] for r in s["rows"] if r.get("match_guid") == "LIVE0301")
    assert long_row["note"] == matches.skipped_note("parse_error: x")
    opened = mx["states"]["long"]["steps"][0]["then"]["expect"]
    assert opened["#m-live-line"] == "Live stats only. " + long_row["note"]
    assert "Live stats for now" not in json.dumps(mx["states"]["long"])
    sx = json.loads((REPO / "ui" / "smoke" / "session.fixtures.json").read_text(encoding="utf-8"))["states"]
    none = sx["close-failed-no-text"]
    assert none["merge"]["session"]["progress"]["text"] == "" and none["merge"]["session"]["state"] == "error"
    assert none["expect"]["#s-progress"] == "Rocket League closed " + brand.REPLAYS_FAILED


# Owner ruling 2026-12-11 ("Read, out of averages", "From 1:30 of play"): a forfeit with 90 s of play or more is
# read; under 90 s it stays skipped with today's words.
def test_a_forfeit_from_90_seconds_of_play_is_read_and_a_shorter_one_stays_skipped():
    from backpost import replay

    def info(seconds):
        return SimpleNamespace(playlist_id=11, match_type=replay.ONLINE_MATCH_TYPE, total_seconds=seconds,
                               players=[SimpleNamespace(is_bot=False, remote_id="Epic:me")])
    assert replay.qualify(info(105.0), "Epic:me", {11}) == (True, "")
    assert replay.qualify(info(90.0), "Epic:me", {11}) == (True, "")
    assert replay.qualify(info(80.0), "Epic:me", {11}) == (False, "too short: 80s < 90s")
    assert matches.skipped_note("too short: 80s < 90s") == "Skipped: Ended early (1:20)"


SHORT_GUID = "5D0A1B2CFA4E0000718293A4B5C6D7E8"
KP = "positioning.percent_neutral_third"


def _short_world(tmp_path, monkeypatch):
    """Ten full ranked 2v2 games (KP 10), a 105 s forfeit (KP 50) with a live report that set "Ended early", and a
    full game after it (KP 30); no band. Returns (con, reports dir, forfeit id, later id)."""
    import json
    from backpost import db, stats_store
    from helpers_stat_views import ME, at, band, game
    band(tmp_path, monkeypatch, {})
    con = db.connect(tmp_path / brand.DB_NAME)
    for i in range(10):
        game(con, at(days=3, hours=-i), {KP: 10.0}, n=i)
    stamp = at(days=2).strftime("%Y-%m-%d %H-%M-%S")
    short = db.insert_game(con, dict(path="forfeit.replay", player_id=ME, played_at=stamp, playlist_id=11,
                                     team_size=2, duration_s=105.0, won=0, own_score=0, opp_score=3,
                                     active_seconds=100.0, match_guid=SHORT_GUID, game_key=SHORT_GUID))
    stats_store.write_stats(con, SHORT_GUID, [{"player": ME, "key": KP, "value": 50.0, "is_owner": True}],
                            "site_aligned", "t", played_at=stamp)
    con.commit()
    later = game(con, at(days=1), {KP: 30.0}, n=20)
    reports = tmp_path / "reports"
    (reports / "debrief").mkdir(parents=True)
    (reports / "debrief" / f"live-{SHORT_GUID}.json").write_text(
        json.dumps({"live": True, "result": {"word": "Loss", "own": 0, "opp": 3, "ended_early": True}}),
        encoding="utf-8")
    return con, reports, short, later


def test_matches_row_of_a_short_game_is_read_and_out_of_the_averages(tmp_path, monkeypatch):
    """The 105 s forfeit is a read replay row with its stand-out stat, the live report's "Ended early" and one
    sentence that it is not in the averages; its loss counts. The game after it measures its stand-out stat against
    the ten full games only."""
    con, reports, short, later = _short_world(tmp_path, monkeypatch)
    try:
        listed = matches.match_list(con, reports)
        rows = {r.get("game_id"): r for s in listed["sessions"] for r in s["rows"]}
        row = rows[short]
        assert row["replay"] is True and row["result"] == "Loss", row
        assert row["note"] == matches.SHORT_NOTE == "Not in your averages: under 3:00 of play"
        assert row.get("ended_early") is True
        assert row["highlight"] and row["highlight"]["key"] == KP and row["highlight"]["value"] == 50, row
        assert rows[later]["highlight"]["own_mean"] == 10, rows[later]["highlight"]  # never (10*10+50)/11
        assert "note" not in rows[later] and not rows[later].get("ended_early")
        assert listed["summary"]["losses"] == 1, listed["summary"]  # the result counts as any other
        paged = matches.match_list(con, reports, limit=50)  # the paged read builds the same rows
        prow = {r.get("game_id"): r for s in paged["sessions"] for r in s["rows"]}
        assert prow[short]["note"] == matches.SHORT_NOTE and prow[short]["highlight"]["value"] == 50
        assert prow[later]["highlight"]["own_mean"] == 10
        # Match view: the short game shows its stats and highlights; the later game's usual leaves it out
        short_view = matches.match_detail(con, short, reports)
        assert short_view["ok"] and short_view["highlights"] and short_view["highlights"][0]["value"] == 50
        assert short_view["table"] and any(r["key"] == KP and r["value"] == 50 for r in short_view["table"]["rows"])
        later_view = matches.match_detail(con, later, reports)
        kp_row = next(r for r in later_view["table"]["rows"] if r["key"] == KP)
        assert kp_row["usual"] == 10 and kp_row["usual_n"] == 10, kp_row
    finally:
        con.close()


def test_short_game_in_session_keeps_result_and_card_stats_but_leaves_averages(tmp_path, monkeypatch):
    """Session counts a 105 s forfeit in wins/losses and keeps its card highlight, while session stats, usual,
    per-game table, gaps and home_insights wins_avg leave it out."""
    from backpost import db, stats_store
    from helpers_stat_views import ME, at, band, game
    band(tmp_path, monkeypatch, {})
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for i in range(20):
            game(con, at(days=3 + i), {KP: 10.0 + (i % 2) * 2.0}, n=i)
        from datetime import timezone
        s_start = at(hours=4).replace(tzinfo=timezone.utc)
        s_end = at(hours=1).replace(tzinfo=timezone.utc)
        sid = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                          (s_start.isoformat(), s_end.isoformat())).lastrowid
        full = game(con, at(hours=3), {KP: 20.0}, won=True, n=50)
        stamp = at(hours=2).strftime("%Y-%m-%d %H-%M-%S")
        short = db.insert_game(con, dict(path="forfeit_s.replay", player_id=ME, played_at=stamp, playlist_id=11,
                                         team_size=2, duration_s=105.0, won=1, own_score=3, opp_score=0,
                                         active_seconds=100.0, percent_supersonic_speed=99.0,
                                         match_guid=SHORT_GUID, game_key=SHORT_GUID))
        stats_store.write_stats(con, SHORT_GUID, [{"player": ME, "key": KP, "value": 80.0, "is_owner": True}],
                                "site_aligned", "t", played_at=stamp)
        con.execute("UPDATE games SET percent_supersonic_speed = 10.0 WHERE id != ?", (short,))
        con.commit()
        detail = app.session_detail(con, sid, tmp_path / "reports")
        assert (detail["matches"], detail["wins"], detail["losses"]) == (2, 2, 0), detail
        by_id = {c["game_id"]: c for c in detail["cards"]}
        assert by_id[short]["highlights"] and by_id[short]["highlights"][0]["value"] == 80
        assert detail["stats"]["games"] == 1 and detail["stats"]["values"][KP] == 20.0
        assert detail["usual"]["games"] == 1
        assert [g["game_id"] for g in detail["games"]["games"]] == [full]
        # home_insights wins_avg excludes the short game (would be > 10 if 99.0 were included)
        later_row = dict(zip([c[0] for c in con.execute("SELECT * FROM games WHERE id = ?", (full,)).description],
                             con.execute("SELECT * FROM games WHERE id = ?", (full,)).fetchone()))
        ins = matches.home_insights(con, later_row)
        sup = next(s for s in ins["stats"] if s["metric"] == "percent_supersonic_speed")
        assert sup["wins_avg"] == 10.0 and sup["wins_n"] == 20, sup
    finally:
        con.close()


def test_live_ended_early_handles_missing_and_malformed_files(tmp_path):
    """live_ended_early returns False for missing, non-live or unreadable files without raising."""
    reports = tmp_path / "reports"
    debrief_dir = reports / "debrief"
    debrief_dir.mkdir(parents=True)
    assert matches.live_ended_early(reports, "") is False
    assert matches.live_ended_early(None, SHORT_GUID) is False
    assert matches.live_ended_early(reports, SHORT_GUID) is False
    (debrief_dir / f"live-{SHORT_GUID}.json").write_text("{bad json", encoding="utf-8")
    assert matches.live_ended_early(reports, SHORT_GUID) is False
    (debrief_dir / f"live-{SHORT_GUID}.json").write_text('{"live": false, "result": {"ended_early": true}}',
                                                         encoding="utf-8")
    assert matches.live_ended_early(reports, SHORT_GUID) is False


def test_store_length_s_fills_length_without_touching_overtime(tmp_path):
    """Historical replays (outputs=False) still get games.length_s from stored match_detail while overtime stays
    NULL."""
    from backpost import db, match_store, pipeline
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        gid = db.insert_game(con, dict(path="hist_short.replay", player_id="Epic:me",
                                       played_at="2026-11-20 18-00-00", playlist_id=11, team_size=2,
                                       duration_s=105.0, won=0, own_score=0, opp_score=3))
        match_store.write(con, gid, {"frames": True, "overtime": False, "length_s": 105.0,
                                     "boost": [], "marks": [], "goals": [], "cells": [], "speed": {}, "players": []})
        con.commit()
        pipeline._store_length_s(con, {"id": gid, "path": "hist_short.replay"})
        assert con.execute("SELECT overtime, length_s FROM games WHERE id = ?", (gid,)).fetchone() == (None, 105)
    finally:
        con.close()


def _game_dict(con, gid: int) -> dict:
    cur = con.execute("SELECT * FROM games WHERE id = ?", (gid,))
    return dict(zip([c[0] for c in cur.description], cur.fetchone()))


def test_short_game_stays_out_of_debrief_last10_report_last_n_and_positioning_trends(tmp_path):
    """A 105 s read game stays out of report.last_series/last_n, debrief._rows last-10 and
    report_data._trends (Match View Positioning tab), while keeping its own value on its own rows."""
    from backpost import db, debrief, report, report_data
    from helpers_stat_views import ME, at
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for i in range(6):
            stamp = at(days=10 - i).strftime("%Y-%m-%d %H-%M-%S")
            db.insert_game(con, dict(path=f"f{i}.replay", player_id=ME, played_at=stamp, playlist_id=11,
                                     team_size=2, duration_s=300.0, won=1, own_score=2, opp_score=1,
                                     score=300.0, percent_behind_ball=70.0, percent_defensive_half=50.0))
        short_id = db.insert_game(con, dict(path="forfeit_t.replay", player_id=ME,
                                            played_at=at(days=2).strftime("%Y-%m-%d %H-%M-%S"), playlist_id=11,
                                            team_size=2, duration_s=105.0, won=0, own_score=0, opp_score=3,
                                            score=900.0, percent_behind_ball=95.0, percent_defensive_half=95.0))
        later_id = db.insert_game(con, dict(path="later_t.replay", player_id=ME,
                                            played_at=at(days=1).strftime("%Y-%m-%d %H-%M-%S"), playlist_id=11,
                                            team_size=2, duration_s=300.0, won=1, own_score=2, opp_score=1,
                                            score=300.0, percent_behind_ball=70.0, percent_defensive_half=50.0))
        con.commit()
        later = _game_dict(con, later_id)
        short = _game_dict(con, short_id)
        assert report.last_series(con, later, "score") == [300.0] * 7
        assert report.last_n(con, later, "score") == (300.0, 7, 7)
        later_score = next(r for r in debrief._rows(con, later, None) if r["key"] == "score")
        assert (later_score["last_mean"], later_score["last_slots"]) == (300.0, 7), later_score
        short_score = next(r for r in debrief._rows(con, short, None) if r["key"] == "score")
        assert (short_score["value"], short_score["last_mean"], short_score["last_slots"]) == ("900", 300.0, 6)
        trends = {t["metric"]: t["values"] for t in report_data._trends(
            con, later, {}, ("percent_behind_ball", "percent_defensive_half"))}
        assert trends["percent_behind_ball"] == [70.0] * 7 and trends["percent_defensive_half"] == [50.0] * 7
    finally:
        con.close()


def test_short_game_positioning_trend_omits_this_match_mark(tmp_path):
    """On a short game's Match View Positioning tab, its own stat rows keep the short game's value, while its trend
    series of earlier full games carries includes_this=False so the chart draws no "This match" dot/label on an older
    game and the visual key omits "This match". A full game keeps the dot and key item."""
    import json
    from backpost import db, report_data
    from helpers_stat_views import ME, at
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for i in range(6):
            stamp = at(days=10 - i).strftime("%Y-%m-%d %H-%M-%S")
            db.insert_game(con, dict(path=f"p{i}.replay", player_id=ME, played_at=stamp, playlist_id=11,
                                     team_size=2, duration_s=300.0, won=1, own_score=2, opp_score=1,
                                     percent_behind_ball=70.0, percent_defensive_half=50.0))
        short_id = db.insert_game(con, dict(path="forfeit_pos.replay", player_id=ME,
                                            played_at=at(days=3).strftime("%Y-%m-%d %H-%M-%S"), playlist_id=11,
                                            team_size=2, duration_s=105.0, won=0, own_score=0, opp_score=3,
                                            percent_behind_ball=95.0, percent_defensive_half=95.0))
        later_id = db.insert_game(con, dict(path="later_pos.replay", player_id=ME,
                                            played_at=at(days=2).strftime("%Y-%m-%d %H-%M-%S"), playlist_id=11,
                                            team_size=2, duration_s=300.0, won=1, own_score=2, opp_score=1,
                                            percent_behind_ball=62.0, percent_defensive_half=44.0))
        missing_id = db.insert_game(con, dict(path="null_pos.replay", player_id=ME,
                                              played_at=at(days=1).strftime("%Y-%m-%d %H-%M-%S"), playlist_id=11,
                                              team_size=2, duration_s=300.0, won=1, own_score=2, opp_score=1,
                                              percent_behind_ball=None, percent_defensive_half=48.0))
        con.commit()
        short_pos = report_data.tab_model(con, _game_dict(con, short_id), [], [], [], {}, {}, None)["positioning"]
        later_pos = report_data.tab_model(con, _game_dict(con, later_id), [], [], [], {}, {}, None)["positioning"]
        miss_trends = {t["metric"]: t for t in report_data._trends(
            con, _game_dict(con, missing_id), {}, ("percent_defensive_half", "percent_behind_ball"))}
        # Short game keeps its own 95% values in Positioning rows, while trends exclude it and mark includes_this=False
        assert {r["metric"]: r["value"] for r in short_pos["rows"]} == {
            "percent_defensive_half": "95%", "percent_behind_ball": "95%"}
        assert len(short_pos["trends"]) == 2
        assert all(t["includes_this"] is False for t in short_pos["trends"]), short_pos["trends"]
        assert {t["metric"]: t["values"] for t in short_pos["trends"]} == {
            "percent_defensive_half": [50.0] * 6, "percent_behind_ball": [70.0] * 6}
        # Full game includes itself and marks includes_this=True; a NULL metric sets includes_this=False
        assert all(t["includes_this"] is True for t in later_pos["trends"]), later_pos["trends"]
        assert miss_trends["percent_defensive_half"]["includes_this"] is True
        assert miss_trends["percent_behind_ball"]["includes_this"] is False
        # UI chart option and VisualKey items (real TypeScript from ui/src/surfaces/MatchViewModel.ts)
        legacy = {k: v for k, v in later_pos["trends"][0].items() if k != "includes_this"}
        ui = run_ts(
            "surfaces/MatchViewModel.ts",
            f"""
            const pal = {{text: '#fff', quiet: '#999', font: 'Figtree', caption: 13}};
            const shortRows = {json.dumps(short_pos["trends"])};
            const fullRows = {json.dumps(later_pos["trends"])};
            const legacyRow = {json.dumps(legacy)};
            const optShort = m.trendOption(pal, shortRows[0]);
            const optFull = m.trendOption(pal, fullRows[0]);
            const optLegacy = m.trendOption(pal, legacyRow);
            out({{
              shortKeys: m.trendKeyItems(shortRows).map(i => i.name),
              fullKeys: m.trendKeyItems(fullRows).map(i => i.name),
              legacyKeys: m.trendKeyItems([legacyRow]).map(i => i.name),
              shortSymbols: optShort.series[0].data.map(d => d.symbol),
              shortLabels: optShort.series[0].data.filter(d => d.label),
              shortRight: optShort.grid.right,
              fullLast: optFull.series[0].data[optFull.series[0].data.length - 1],
              fullRight: optFull.grid.right,
              legacyLast: optLegacy.series[0].data[optLegacy.series[0].data.length - 1],
            }});
            """,
        )
        assert ui["shortKeys"] == ["games", "ref"], ui
        assert ui["fullKeys"] == ["games", "this", "ref"], ui
        assert ui["legacyKeys"] == ["games", "this", "ref"], ui
        assert ui["shortSymbols"] == ["none"] * 6 and ui["shortLabels"] == [] and ui["shortRight"] == 6, ui
        assert ui["fullLast"]["symbol"] == "circle" and ui["fullLast"]["label"]["formatter"] == "44%", ui
        assert ui["fullRight"] == 64 and ui["legacyLast"]["symbol"] == "circle", ui
    finally:
        con.close()


def test_short_game_stays_out_of_sheet_moved_usual(tmp_path, monkeypatch):
    """The in-game sheet's usual (debrief.sheet_moved) leaves out a 105 s read game while still comparing that
    short game itself against the full games before it."""
    from backpost import db, debrief, stat_list, stats_store
    from helpers_stat_views import ME, at, band, game
    band(tmp_path, monkeypatch, {KP: {"median": 40.0, "p25": 35.0, "p75": 45.0}}, name="ssl")
    stat_list._BASELINE_CACHE.clear()
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for i in range(10):
            game(con, at(days=20 - i), {KP: 10.0 + (i % 2) * 2.0}, n=i)
        stamp = at(days=2).strftime("%Y-%m-%d %H-%M-%S")
        short_id = db.insert_game(con, dict(path="forfeit_m.replay", player_id=ME, played_at=stamp, playlist_id=11,
                                            team_size=2, duration_s=105.0, won=0, own_score=0, opp_score=3,
                                            active_seconds=100.0, match_guid=SHORT_GUID, game_key=SHORT_GUID))
        stats_store.write_stats(con, SHORT_GUID, [{"player": ME, "key": KP, "value": 90.0, "is_owner": True}],
                                "site_aligned", "t", played_at=stamp)
        con.commit()
        later_id = game(con, at(days=1), {KP: 20.0}, n=30)
        later_moved = debrief.sheet_moved(con, _game_dict(con, later_id))
        assert later_moved and later_moved["n"] == 10, later_moved
        kp_row = next(r for r in later_moved["toward"] + later_moved["away"] if r["key"] == KP)
        assert kp_row["usual"] == 11, kp_row
        short_moved = debrief.sheet_moved(con, _game_dict(con, short_id))
        assert short_moved and short_moved["n"] == 10, short_moved
        skp = next(r for r in short_moved["toward"] + short_moved["away"] if r["key"] == KP)
        assert skp["usual"] == 11, skp
    finally:
        con.close()


def test_short_game_stays_out_of_owner_stat_keys_without_playlist(tmp_path, monkeypatch):
    """stat_list.owner_stat_keys(con, None) (all playlists) leaves out a 105 s read game from n, last and series."""
    from backpost import stat_list
    con, _reports, _short, _later = _short_world(tmp_path, monkeypatch)
    try:
        got = stat_list.owner_stat_keys(con, None)
        row = next(r for r in got["rows"] if r["key"] == KP)
        assert row["n"] == 11 and 50.0 not in row["series"], row
        assert row["last"] == round((9 * 10.0 + 30.0) / 10, 4), row  # The last ten games
    finally:
        con.close()


def test_short_game_stays_out_of_direct_highlights_baselines(tmp_path, monkeypatch):
    """Direct calls to highlights.own_values, match_highlights, session_highlights and first_highlights leave a
    105 s read game out of every usual while keeping the short game's own highlight."""
    from backpost import highlights
    con, _reports, short, later = _short_world(tmp_path, monkeypatch)
    try:
        all_games = [_game_dict(con, gid) for (gid,) in con.execute("SELECT id FROM games ORDER BY played_at, id")]
        later_row = _game_dict(con, later)
        assert highlights.own_values(con, later_row, [KP])[KP] == [10.0] * 10
        mh = highlights.match_highlights(con, later_row)
        assert mh and mh[0]["own_mean"] == 10 and mh[0]["own_n"] == 10, mh
        sh = highlights.session_highlights(con, all_games)
        assert sh[short] and sh[short][0]["value"] == 50, sh[short]
        assert sh[later] and sh[later][0]["own_mean"] == 10 and sh[later][0]["own_n"] == 10, sh[later]
        fh = highlights.first_highlights(con, all_games)
        assert fh[short] and fh[short]["value"] == 50, fh[short]
        assert fh[later] and fh[later]["own_mean"] == 10 and fh[later]["own_n"] == 10, fh[later]
    finally:
        con.close()


def _fake_rlapi_service(monkeypatch, initial_version, *, feature_set="PrimeUpdate61", secret=None):
    """Install an offline fake build service on psynet.urllib.request.urlopen and return (gets, set_version)."""
    from backpost import psynet
    sec = secret or ("0123456789abcdef" * 4)
    state = {"ver": initial_version}
    gets: list[str] = []

    class Resp:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, n=-1):
            body = (
                f'package rlapi\nconst (\n'
                f'\tgameVersion = "{state["ver"]}"\n'
                f'\tfeatureSet = "{feature_set}"\n'
                f'\tbuildSecret = "{sec}"\n'
                f')\n'
            ).encode("utf-8")
            return body if n is None or n < 0 else body[:n]

    def fake_urlopen(req, *a, **k):
        gets.append(getattr(req, "full_url", str(req)))
        return Resp()

    monkeypatch.setattr(psynet.urllib.request, "urlopen", fake_urlopen)
    return gets, lambda ver: state.__setitem__("ver", ver)


def test_rlapi_manual_and_automatic_holds_use_fixed_clock(tmp_path, monkeypatch):
    """Manual retries hold for 60 s and bypass the 6 h automatic hold; automatic tries hold for 6 h after any
    try (automatic or manual). Works across separate ReplayFetcher instances and restarts via rlapi-build.json."""
    import json
    from backpost import epic, psynet
    v_unknown = "261215.1000.540000"
    v_stale = "261201.1000.539000"
    assert v_unknown not in psynet.KNOWN_BUILDS
    assert psynet.RLAPI_MANUAL_HOLD_S == 60 and psynet.RLAPI_HOLD_S == 6 * 3600

    gets, set_ver = _fake_rlapi_service(monkeypatch, v_stale)
    now = [1_800_000_000.0]
    monkeypatch.setattr(psynet.time, "time", lambda: now[0])
    monkeypatch.setattr(psynet, "version", lambda *a, **k: (v_unknown, ""))
    monkeypatch.setattr(epic, "session", lambda: {"account_id": "me", "access_token": "tok", "display_name": "P1"})
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: (_ for _ in ()).throw(psynet.GameUpdated(v_unknown)))

    # 1. Direct rlapi_build holds: two manual clicks inside 60 s -> 1 GET; manual 61 s after auto -> GET;
    #    auto inside 6 h of any try -> 0 GET; auto after 6 h -> 1 GET.
    d1 = tmp_path / "direct-manual"
    assert psynet.rlapi_build(v_unknown, d1, now=now[0], manual=True)[0] is None
    assert psynet.rlapi_build(v_unknown, d1, now=now[0] + 59.0, manual=True)[0] is None
    assert len(gets) == 1, gets
    assert psynet.rlapi_build(v_unknown, d1, now=now[0] + 60.0, manual=True)[0] is None
    assert len(gets) == 2, gets

    gets.clear()
    d2 = tmp_path / "direct-mixed"
    assert psynet.rlapi_build(v_unknown, d2, now=now[0], manual=False)[0] is None
    assert len(gets) == 1
    assert psynet.rlapi_build(v_unknown, d2, now=now[0] + 61.0, manual=True)[0] is None
    assert len(gets) == 2, "manual click 61 s after automatic try must GET"
    assert psynet.rlapi_build(v_unknown, d2, now=now[0] + 61.0 + psynet.RLAPI_HOLD_S - 1.0, manual=False)[0] is None
    assert len(gets) == 2, "automatic try inside 6 h of manual try must not GET"
    assert psynet.rlapi_build(v_unknown, d2, now=now[0] + 61.0 + psynet.RLAPI_HOLD_S, manual=False)[0] is None
    assert len(gets) == 3, "automatic try after 6 h must GET"

    # Malformed bool/corrupt fetched timestamp in cache does not wedge the hold.
    cache_path = d2 / "logs" / psynet.RLAPI_CACHE_NAME
    cache_path.write_text(json.dumps({"asked": v_unknown, "fetched": True}), encoding="utf-8")
    assert psynet.rlapi_build(v_unknown, d2, now=now[0] + 61.0 + psynet.RLAPI_HOLD_S + 5.0, manual=False)[0] is None
    assert len(gets) == 4

    # 2. Through ReplayFetcher: automatic close/timer tick() uses 6 h hold; manual fetch_now() uses 60 s hold,
    #    even across separate ReplayFetcher instances (each Settings click makes a new fetcher).
    gets.clear()
    data_dir = tmp_path / "fetcher-data"
    demos = tmp_path / "demos"
    demos.mkdir()
    db_path = tmp_path / brand.DB_NAME
    db.connect(db_path).close()
    cfg = SimpleNamespace(data_dir=str(data_dir), psynet_build=None)
    mono = [100.0]

    def make_fetcher():
        f = replay_fetch.ReplayFetcher(cfg, demos, str(db_path), log=lambda *_: None, clock=lambda: mono[0])
        f.rl_running = lambda: False
        f.in_match = lambda: False
        return f

    auto = make_fetcher()
    auto._next_timer = mono[0] + 1.0
    mono[0] += 2.0
    auto.tick(mono[0])  # automatic timer try at now[0]
    assert len(gets) == 1, gets

    # Manual click inside 60 s of the automatic try: held (still 1 GET).
    now[0] += 30.0
    make_fetcher().fetch_now()
    assert len(gets) == 1, gets

    # Manual click 61 s after the automatic try: makes GET #2; a second click 20 s later makes no GET.
    now[0] += 31.0
    make_fetcher().fetch_now()
    assert len(gets) == 2, gets
    now[0] += 20.0
    make_fetcher().fetch_now()
    assert len(gets) == 2, gets

    # Automatic timer 5 h after the manual click: held (still 2 GETs).
    now[0] += 5 * 3600.0
    auto._next_timer = mono[0] + 1.0
    mono[0] += 2.0
    auto.tick(mono[0])
    assert len(gets) == 2, gets

    # Automatic timer > 6 h after the manual click, when rlapi has caught up: GET #3 succeeds.
    set_ver(v_unknown)
    now[0] += 3600.0 + 1.0
    auto._next_timer = mono[0] + 1.0
    mono[0] += 2.0
    auto.tick(mono[0])
    assert len(gets) == 3, gets


def test_game_updated_stores_nothing_lasting_and_keeps_owed_mark_until_read_or_lost(tmp_path, monkeypatch):
    """On GameUpdated the close and timer fetches write no skip row and no end mark; FETCH_OWED_KEY stays until the
    blocked replay came and was read, or a full list of newer matches shows that it is lost (No replay is final)."""
    from datetime import timezone
    from backpost import epic, psynet
    monkeypatch.setattr(replay_fetch, "CLOSING", set())
    wall = [datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)]
    monkeypatch.setattr(replay_fetch, "_wall", lambda: wall[0].isoformat(timespec="seconds"))
    monkeypatch.setattr(psynet, "version", lambda *a, **k: (psynet.GAME_VERSION, "PrimeUpdate60"))
    monkeypatch.setattr(epic, "session", lambda: {"account_id": "me", "access_token": "tok", "display_name": "P1"})
    monkeypatch.setattr(app_settings, "replay_download_state", lambda signed_in=None: "on")

    guid_a = "AA11BB22FA4E00002222333344445555"
    guid_b = "CC33DD44FA4E00002222333344446666"
    mode = ["updated"]
    downloads: list[str] = []

    def fake_history(*a, **k):
        if mode[0] == "updated":
            raise psynet.GameUpdated("261215.1000.540000")
        if mode[0] == "with_a":
            return [{"guid": guid_a, "replay_url": f"https://replays.example/{guid_a}.replay",
                     "start": int(wall[0].timestamp()), "playlist": 11, "player_name": "P1"}]
        # A good history read that does not hold the match: one other match, or a full list of them
        return [{"guid": f"{n:032X}", "start": int(wall[0].timestamp()) - 3600, "playlist": 34}
                for n in range(replay_fetch.HISTORY_SIZE if mode[0] == "full" else 1)]

    from helpers_watcher_replay_fetch import fake_download
    monkeypatch.setattr(psynet, "match_history", fake_history)
    monkeypatch.setattr(replay_fetch, "_get", fake_download(lambda url: downloads.append(url) or b"REPLAYDATA"))

    def run_case(case_dir, guid, after_mode):
        demos = case_dir / "demos"
        demos.mkdir(parents=True)
        db_path = case_dir / brand.DB_NAME
        db.connect(db_path).close()
        rl, mono = [True], [0.0]
        f = replay_fetch.ReplayFetcher(SimpleNamespace(data_dir=str(case_dir), psynet_build=None),
                                       demos, str(db_path), log=lambda *_: None, clock=lambda: mono[0])
        f.rl_running = lambda: rl[0]
        f.in_match = lambda: False
        f.rl_started = lambda: wall[0].timestamp()
        for _ in range(4):
            mono[0] += 1.0
            f.tick(mono[0])
        # Record a live match during the session.
        con = db.connect(db_path)
        db.insert_match(con, guid, (wall[0] + timedelta(seconds=2)).isoformat(timespec="seconds"),
                        "2v2", 11, 2, 1, 1, "win", "rules")
        con.commit()
        con.close()
        # Close Rocket League: close fetch hits GameUpdated.
        mode[0] = "updated"
        rl[0] = False
        for _ in range(15):
            mono[0] += 1.0
            f.tick(mono[0])
        con = sqlite3.connect(str(db_path))
        sid, state = con.execute("SELECT id, state FROM rl_sessions").fetchone()
        assert state == "analysing"
        assert con.execute("SELECT COUNT(*) FROM replays").fetchone()[0] == 0, "no skip row on GameUpdated"
        meta_keys = [k for k, in con.execute("SELECT key FROM meta ORDER BY key")]
        # The stretch that the count watched is no word about the fetch
        assert meta_keys == [replay_fetch.FETCH_OWED_KEY.format(sid), replay_count.WATCH_KEY], meta_keys
        con.execute("UPDATE rl_sessions SET state = 'ready' WHERE id = ?", (sid,))
        con.commit()
        con.close()
        assert _note(db_path) == matches.MISSING_NOTE
        # Timer fetch also hitting GameUpdated writes nothing lasting and keeps the owed mark.
        f._next_timer = mono[0] + 1.0
        mono[0] += 2.0
        f.tick(mono[0])
        assert _marks(db_path) == [replay_fetch.FETCH_OWED_KEY.format(sid)]
        con = sqlite3.connect(str(db_path))
        assert con.execute("SELECT COUNT(*) FROM replays").fetchone()[0] == 0
        meta_after = [k for k, in con.execute("SELECT key FROM meta ORDER BY key")]
        assert meta_after == [replay_fetch.FETCH_OWED_KEY.format(sid), replay_count.WATCH_KEY], meta_after
        con.close()
        # Later good fetch.
        mode[0] = after_mode
        downloads.clear()
        f.fetch_now()
        return db_path, demos, list(downloads), f

    # Case 1: good fetch includes the blocked match -> replay downloads, and the mark drops once it is read.
    db1, demos1, dl1, f1 = run_case(tmp_path / "case-download", guid_a, "with_a")
    assert (demos1 / f"{guid_a}.replay").is_file() and dl1 == [f"https://replays.example/{guid_a}.replay"]
    con1 = sqlite3.connect(str(db1))
    assert [g for g, in con1.execute("SELECT guid FROM fetched_replays")] == [guid_a]
    con1.close()
    assert _marks(db1) and _note(db1) == matches.LIVE_NOTE
    _read(db1, guid_a)
    f1.fetch_now()
    assert _marks(db1) == []

    # Case 2: good history read without the match -> the mark drops and No replay is final once the list is full.
    db2, demos2, dl2, f2 = run_case(tmp_path / "case-final", guid_b, "one other")
    assert dl2 == [] and not (demos2 / f"{guid_b}.replay").exists()
    assert _marks(db2) and _note(db2) == matches.LIVE_NOTE
    mode[0] = "full"
    wall[0] += timedelta(hours=5)
    f2.fetch_now()
    assert _marks(db2) == [] and _note(db2) == matches.MISSING_NOTE


def test_no_replay_after_a_game_update_stays_until_psynet_answers_a_fetch(tmp_path, monkeypatch):
    """After a close fetch ended on GameUpdated, a later fetch that fails for another reason put
    its matches back to "Replay coming". The update stands until PsyNet answers a fetch, also after an engine restart
    and with the status file of an older version; from that answer on a failed download or fetch is a replay to come."""
    import json
    from backpost import epic, psynet
    monkeypatch.setattr(psynet, "version", lambda *a, **k: (psynet.GAME_VERSION, "PrimeUpdate60"))
    monkeypatch.setattr(epic, "session", lambda: {"account_id": "me", "access_token": "tok", "display_name": "P1"})
    monkeypatch.setattr(app_settings, "replay_download_state", lambda signed_in=None: "on")
    answer, listed = [None], []

    def history(*a, **k):
        if answer[0] is not None:
            raise answer[0]
        return listed

    monkeypatch.setattr(psynet, "match_history", history)
    demos = tmp_path / "demos"
    demos.mkdir()
    db_path = tmp_path / brand.DB_NAME
    db.connect(db_path).close()

    con = sqlite3.connect(str(db_path))
    con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (1, ?, ?, 'ready')",
                ("2026-12-10T19:00:00+00:00", "2026-12-10T19:45:00+00:00"))
    con.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                (replay_fetch.FETCH_OWED_KEY.format(1), replay_fetch._wall()))
    con.commit()
    con.close()
    _played(db_path, "2026-12-10T19:40:00+00:00")

    def fetch(error, *, running=lambda: False):
        """The note and the error after one fetch of a new engine that ends on `error` (None: PsyNet answers)."""
        answer[0] = error
        f = replay_fetch.ReplayFetcher(SimpleNamespace(data_dir=str(tmp_path), psynet_build=None), demos,
                                       str(db_path), log=lambda *_: None)
        f.rl_running, f.in_match = running, lambda: False
        f.fetch_now(manual=False)
        return _note(db_path), f.last_error

    updated = psynet.GameUpdated("261215.1000.540000")
    assert fetch(updated) == (matches.MISSING_NOTE, str(updated))
    assert fetch(OSError("offline")) == (matches.MISSING_NOTE, "history: OSError")
    opened = iter([False, True])  # Rocket League opens between the fetch's first check and its sign-in
    assert fetch(None, running=lambda: next(opened)) == (matches.MISSING_NOTE, "rocket league running")

    status = tmp_path / "logs" / replay_fetch.STATUS_NAME
    status.write_text(json.dumps({"time": "2026-12-10T19:46:00+00:00", "count": 0, "error": str(updated),
                                  "failed": 0, "table": None}), encoding="utf-8")
    assert fetch(OSError("offline")) == (matches.MISSING_NOTE, "history: OSError")

    # PsyNet answers again, one download fails: the update is over and the replay is still to come
    def refused(*a, **k):
        raise OSError("download failed: HTTP 503")

    monkeypatch.setattr(replay_fetch, "_get", refused)
    listed.append({"guid": PLAYED, "replay_url": "https://replays.example/a.replay"})
    assert fetch(None) == (matches.LIVE_NOTE, "OSError: download failed: HTTP 503")
    listed.clear()

    assert fetch(None) == (matches.LIVE_NOTE, None)
    assert fetch(OSError("offline")) == (matches.LIVE_NOTE, "history: OSError")


def test_expired_sign_in_keeps_owed_marks_and_sign_out_clears_them_while_resign_in_still_fetches(tmp_path, monkeypatch):
    """An expired sign-in keeps existing FETCH_OWED_KEY marks and marks a closing run owed; an explicit epic.sign_out()
    clears the marks set before it (at Download now or the engine start); signing in again still downloads the
    blocked replay."""
    from datetime import timezone
    from backpost import epic, psynet
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    assert epic.tokens_path().is_relative_to(tmp_path)
    monkeypatch.setattr(replay_fetch, "CLOSING", set())

    wall_t = [1_800_000_000.0]
    monkeypatch.setattr(epic, "_now", lambda: wall_t[0])
    monkeypatch.setattr(
        replay_fetch, "_wall",
        lambda: datetime.fromtimestamp(wall_t[0], timezone.utc).isoformat(timespec="seconds"),
    )
    monkeypatch.setattr(psynet, "version", lambda *a, **k: (psynet.GAME_VERSION, "PrimeUpdate60"))

    guid = "EE55FF66FA4E00002222333344447777"
    psynet_mode = ["updated"]
    monkeypatch.setattr(
        psynet, "match_history",
        lambda *a, **k: ((_ for _ in ()).throw(psynet.GameUpdated("261215.1000.540000"))
                         if psynet_mode[0] == "updated"
                         else [{"guid": guid, "replay_url": f"https://replays.example/{guid}.replay",
                                "start": int(wall_t[0]), "playlist": 11, "player_name": "Player One"}]),
    )
    from helpers_watcher_replay_fetch import fake_download
    monkeypatch.setattr(replay_fetch, "_get", fake_download(lambda url: b"REPLAY:" + url.encode("utf-8")))

    def save_valid():
        epic._save({
            "account_id": "me", "display_name": "Player One", "access_token": "tok-valid",
            "expires_at": wall_t[0] + 3600, "refresh_token": "ref-valid",
            "refresh_expires_at": wall_t[0] + 8 * 3600, "refreshed_at": wall_t[0], "first_sign_in_at": wall_t[0],
        })

    def save_expired():
        epic._save({
            "account_id": "me", "display_name": "Player One", "access_token": "tok-old",
            "expires_at": wall_t[0] - 3600, "refresh_token": "ref-old",
            "refresh_expires_at": wall_t[0] - 600, "needs_sign_in": True,
        })

    demos = tmp_path / "demos"
    demos.mkdir()
    db_path = tmp_path / brand.DB_NAME
    db.connect(db_path).close()
    cfg = SimpleNamespace(data_dir=str(tmp_path / "data"), psynet_build=None)
    rl, mono = [True], [0.0]

    def make_fetcher():
        f = replay_fetch.ReplayFetcher(cfg, demos, str(db_path), log=lambda *_: None, clock=lambda: mono[0])
        f.rl_running = lambda: rl[0]
        f.in_match = lambda: False
        f.rl_started = lambda: wall_t[0]
        return f

    # 1. Signed in: Run 1 closes on GameUpdated -> fetch_owed:1 stored.
    save_valid()
    _played(db_path, replay_fetch._wall())
    f = make_fetcher()
    for _ in range(4):
        mono[0] += 1.0
        f.tick(mono[0])
    rl[0] = False
    for _ in range(15):
        mono[0] += 1.0
        f.tick(mono[0])
    assert _marks(db_path) == [replay_fetch.FETCH_OWED_KEY.format(1)]

    # 2. Sign-in expires: timer fetch, manual fetch, and engine restart all keep fetch_owed:1;
    #    a new Run 2 closing while expired also gets fetch_owed:2 and writes no skip row.
    save_expired()
    assert epic.account().get("needs_sign_in") is True and epic.session() is None
    assert f.fetch_now() == 0
    assert _marks(db_path) == [replay_fetch.FETCH_OWED_KEY.format(1)]
    f_restarted = make_fetcher()
    mono[0] += 1.0
    f_restarted.tick(mono[0])
    assert _marks(db_path) == [replay_fetch.FETCH_OWED_KEY.format(1)]
    wall_t[0] += 600.0
    _played(db_path, replay_fetch._wall(), "AB12CD34FA4E00002222333344446666")
    rl[0] = True
    for _ in range(4):
        mono[0] += 1.0
        f_restarted.tick(mono[0])
    rl[0] = False
    for _ in range(15):
        mono[0] += 1.0
        f_restarted.tick(mono[0])
    assert _marks(db_path) == [replay_fetch.FETCH_OWED_KEY.format(1), replay_fetch.FETCH_OWED_KEY.format(2)]
    con = sqlite3.connect(str(db_path))
    assert con.execute("SELECT COUNT(*) FROM replays").fetchone()[0] == 0
    con.close()

    # 3. Explicit sign-out clears the owed marks set before it; a DB failure keeps its mark (a time) for later.
    owed = replay_fetch.FETCH_OWED_KEY.format
    wall_t[0] += 60.0
    epic.sign_out()
    assert epic.signed_out_at() == datetime.fromtimestamp(wall_t[0], timezone.utc)
    f_fail = make_fetcher()
    monkeypatch.setattr(
        f_fail, "_connection",
        lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")),
    )
    mono[0] += 1.0
    f_fail.tick(mono[0])
    assert epic.signed_out_at() is not None, "the sign-out mark stays when the DB write fails"
    assert _marks(db_path) == [owed(1), owed(2)]

    # A mark set after the sign-out (a new sign-in's close) stays; Download now with the engine Off (a fresh
    # fetcher, no tick) clears the older marks and the sign-out mark.
    wall_t[0] += 600.0
    _played(db_path, replay_fetch._wall(), "AB12CD34FA4E00002222333344447777")
    con = sqlite3.connect(str(db_path))
    con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (3, ?, ?, 'ready')",
                (replay_fetch._wall(),) * 2)
    con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (owed(3), replay_fetch._wall()))
    con.commit()
    con.close()
    assert make_fetcher().fetch_now() == 0
    assert _marks(db_path) == [owed(3)] and epic.signed_out_at() is None

    # The engine's start clears them too.
    wall_t[0] += 60.0
    epic.sign_out()
    f_after_signout = make_fetcher()
    mono[0] += 1.0
    f_after_signout.tick(mono[0])
    assert _marks(db_path) == [] and epic.signed_out_at() is None

    # 4. Sign in again: even with no owed marks left, the next good fetch still downloads the blocked replay.
    save_valid()
    psynet_mode[0] = "ok"
    assert f_after_signout.fetch_now() == 1
    assert (demos / f"{guid}.replay").is_file()
    con = sqlite3.connect(str(db_path))
    assert [g for g, in con.execute("SELECT guid FROM fetched_replays")] == [guid]
    con.close()
