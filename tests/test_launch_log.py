"""The Launch.log reader (backpost/launchlog.py) and its tables (db.py launchlog_queues, launchlog_matches).

Line shapes match Launch.log output with every id, token, number, time and account
value below is made up; the build id and the region codes are the game's own.
The tests named `test_queue_row_*` pin the queue rule (launchlog.queue_row); the other store and wiring tests use
a stand-in rule so they test the file and database parts alone.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

from backpost import brand, db, launchlog, logutil, watcher

GUID_1 = "A1B2C3D4E5F60718293A4B5C6D7E8F90"
GUID_2 = "0F1E2D3C4B5A69788796A5B4C3D2E1F0"
FAKE_AUTH = "FAKEEXCHANGECODE7f3e2d1c0b9a"
FAKE_JWT = "eyJhbGciOiJGQUtFIn0.eyJzdWIiOiJmYWtlIn0.ZmFrZXNpZw"
FAKE_RES = "deadbeef" * 4  # A fake the public scan spares
FAKE_EPIC = "fakeepicaccount0123456789abcdef0"
SECRETS = (FAKE_AUTH, FAKE_JWT, FAKE_RES, FAKE_EPIC, "AUTH_PASSWORD", "DSRToken", "UniqueId")

OPEN_LINE = "Log: Log file open, 26/08/2026 10:41:27"
LOG_LINES = [
    OPEN_LINE,
    "Log: GPsyonixBuildID 261031.63733.533021",
    f'Log: Command line: -AUTH_LOGIN=unused -AUTH_PASSWORD={FAKE_AUTH} -AUTH_TYPE=exchangecode '
    f'-epicapp=Sugar -epicusername="FakeName" -epicuserid={FAKE_EPIC}',
    "[0002.40] Init: Some other line",
    "[0052.30] Matchmaking: Pre-divide PartyLeaderMMR: 55.4120",
    "[0052.30] Matchmaking: Post-divide PartyLeaderMMR: 55.4120",
    "[0052.30] Matchmaking: PartyLeaderTier=(16)",
    "[0052.30] Matchmaking: StartMatchmaking at 2026-08-26 16:37:48 in USE1,USE3 for playlists 11 on game server ",
    "[0052.30] Matchmaking: Creating RPC_StartMatchmaking_X",
    f'[0063.90] JoinGame: StartJoin Reservation=((ServerName=fake-server,Playlist=11,Region="USE",'
    f'ReservationID="{FAKE_RES}",DSRToken="{FAKE_JWT}"))',
    "[0064.10] EOSVoice: Not requesting voice token, no MatchGUID",
    f"[0064.75] ScriptLog: MatchGUID: {GUID_1}",
    f"[0641.33] XPProgression: GFxHUD_TA.HandleGameStateChanged Current player match score = 470, "
    f"UniqueId=(Epic|{FAKE_EPIC}), with total match time = 301.0000 seconds, with total net time = 301.0000seconds",
    "[0641.33] Party: Ranked Game Finished, Clear party member server",
    f"[0641.55] XPProgression: SaveData_TA.HandleRewardDropNotification PsyNetService_RewardDropReceived_TA "
    f"returned Total XP Earned = 3520.0000, in match with ID = {GUID_1} , Current player match score = 476, "
    f"UniqueId=(Epic|{FAKE_EPIC}), with total match time = 301.4419 seconds, with total net time = 301.4419seconds",
    "[0695.30] Matchmaking: Pre-divide PartyLeaderMMR: 55.8835",
    "[0695.30] Matchmaking: Post-divide PartyLeaderMMR: 55.8835",
    "[0695.30] Matchmaking: PartyLeaderTier=(16)",
    "[0695.30] Matchmaking: StartMatchmaking at 2026-08-26 16:48:31 in USE1,USE3 for playlists 13 on game server "
    "517304826",
    f"[0707.15] ScriptLog: MatchGUID: {GUID_2}",
    f"[0918.50] XPProgression: GFxHUD_TA.HandleGameStateChanged Current player match score = 185, "
    f"UniqueId=(Epic|{FAKE_EPIC}), with total match time = 118.4167 seconds, with total net time = 118.4167seconds",
]


def stand_in_rule(q):
    """Not the queue rule: a test double so the file, store and wiring tests run before queue_row exists."""
    if q.post_divide_mmr is None or len(q.playlists) != 1:
        return None
    return [{"playlist": q.playlists[0], "mmr_raw": q.post_divide_mmr, "mmr_shown": q.post_divide_mmr * 20 + 100}]


def write_log(path: Path, lines, *, end_newline: bool = True) -> Path:
    text = "\r\n".join(lines) + ("\r\n" if end_newline else "")
    path.write_bytes(text.encode("utf-8"))
    return path


def table_text(con) -> str:
    out = []
    for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
        out.extend(repr(row) for row in con.execute(f"SELECT * FROM {name}"))
    return "\n".join(out)


# --- parser ---------------------------------------------------------------------------------------------------

def test_parser_reads_queue_blocks_with_utc_time_playlists_mmr_and_raw_tier():
    r = launchlog.parse_lines(LOG_LINES, log_file="Launch.log")
    assert r.log_key == "2026-08-26T10:41:27"
    assert [q.line_no for q in r.queues] == [8, 19]
    q = r.queues[0]
    assert q.queued_at == "2026-08-26T16:37:48+00:00" and q.regions == ("USE1", "USE3") and q.playlists == (11,)
    assert q.post_divide_mmr == 55.412 and q.pre_divide_mmr == 55.412 and q.party_leader_tier == 16
    assert q.log_seconds == 52.3 and q.log_file == "Launch.log"
    assert q.raw_line == ("Matchmaking: StartMatchmaking at 2026-08-26 16:37:48 in USE1,USE3 for playlists 11 "
                          "on game server")
    assert r.queues[1].playlists == (13,) and r.queues[1].post_divide_mmr == 55.8835
    assert r.unknown == {}


def test_parser_reads_several_playlists_in_one_queue_line():
    lines = [OPEN_LINE, "[0010.00] Matchmaking: Post-divide PartyLeaderMMR: 57.0000",
             "[0010.00] Matchmaking: StartMatchmaking at 2026-08-26 19:00:00 in USE1 for playlists 11,13 on game "
             "server "]
    (q,) = launchlog.parse_lines(lines).queues
    assert q.playlists == (11, 13) and q.post_divide_mmr == 57.0 and q.party_leader_tier is None


def test_parser_never_carries_an_old_mmr_to_a_later_queue_block():
    lines = [OPEN_LINE, "[0010.00] Matchmaking: Post-divide PartyLeaderMMR: 57.0000",
             "[0010.00] Matchmaking: StartMatchmaking at 2026-08-26 19:00:00 in USE1 for playlists 11 on game server ",
             "[0900.00] Matchmaking: StartMatchmaking at 2026-08-26 19:15:00 in USE1 for playlists 11 on game server ",
             "[0950.00] Matchmaking: Post-divide PartyLeaderMMR: 58.0000",
             "[0999.00] Matchmaking: StartMatchmaking at 2026-08-26 19:16:00 in USE1 for playlists 11 on game server "]
    assert [q.post_divide_mmr for q in launchlog.parse_lines(lines).queues] == [57.0, None, None]


def test_parser_reads_matches_with_guid_finish_score_time_and_xp():
    r = launchlog.parse_lines(LOG_LINES)
    assert [m.match_guid for m in r.matches] == [GUID_1, GUID_2]
    m1, m2 = r.matches
    # the XP drop line names its match: its score and time win over the HUD line's
    assert (m1.ranked_finished, m1.score, m1.match_time_s, m1.xp) == (True, 476, 301.4419, 3520.0)
    assert m1.seen_at == "2026-08-26T16:38:00+00:00"  # queue 16:37:48 at 52.30 s, guid at 64.75 s
    assert (m2.ranked_finished, m2.score, m2.match_time_s, m2.xp) == (False, 185, 118.4167, None)


def test_parser_lower_case_guid_is_stored_upper_case_as_the_database_match_guid():
    lines = [OPEN_LINE, f"[0001.00] ScriptLog: MatchGUID: {GUID_1.lower()}"]
    assert launchlog.parse_lines(lines).matches[0].match_guid == GUID_1


def test_unknown_format_marker_lines_are_counted_and_give_no_value():
    lines = [OPEN_LINE,
             "[0010.00] Matchmaking: Post-divide PartyLeaderMMR: n/a",
             "[0010.00] Matchmaking: PartyLeaderTier=(sixteen)",
             "[0010.00] Matchmaking: StartMatchmaking at 2026-08-26 19:00:00 in USE1 for playlists 11 on game server ",
             "[0011.00] Matchmaking: StartMatchmaking at tomorrow for everything",
             "[0012.00] ScriptLog: MatchGUID: not-a-guid",
             "Post-divide PartyLeaderMMR: 57.0000 (a line with no prefix)"]
    r = launchlog.parse_lines(lines)
    assert r.unknown == {"mmr": 2, "tier": 1, "queue": 1, "match_guid": 1}
    (q,) = r.queues
    assert q.post_divide_mmr is None and q.party_leader_tier is None
    assert r.matches == []


def test_unknown_format_gives_one_loud_line_per_kind_with_the_count_and_no_log_text(tmp_path, capsys):
    folder = tmp_path / "Logs"
    folder.mkdir()
    write_log(folder / "Launch.log", [OPEN_LINE, f"[0010.00] Matchmaking: Post-divide PartyLeaderMMR: {FAKE_AUTH}",
                                      f"[0011.00] Matchmaking: Post-divide PartyLeaderMMR: x{FAKE_JWT}",
                                      f"[0012.00] ScriptLog: MatchGUID: {FAKE_JWT}"])
    counts = launchlog.read_into(str(tmp_path / "t.db"), folder)
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if "unknown format" in line]
    assert len(lines) == 2, out
    assert "2 'mmr' lines" in out and "1 'match_guid' lines" in out
    assert counts["queues"] == 0 and counts["matches"] == 0
    for secret in (FAKE_AUTH, FAKE_JWT):
        assert secret not in out


# --- secrets ----------------------------------------------------------------------------------------------------

def test_secret_lines_are_never_stored_parsed_or_printed(tmp_path, capsys):
    folder = tmp_path / "Logs"
    folder.mkdir()
    write_log(folder / "Launch.log", LOG_LINES)
    path = tmp_path / "t.db"
    r = launchlog.parse_lines(LOG_LINES)
    assert not any(s in repr(r) for s in SECRETS), repr(r)
    con = db.connect(path)
    launchlog.store(con, launchlog.read_folder(folder), rule=stand_in_rule)
    launchlog.store(con, launchlog.read_folder(folder), rule=stand_in_rule)
    text = table_text(con)
    con.close()
    assert "2026-08-26T16:37:48" in text  # the tables were read
    out = capsys.readouterr().out
    for secret in SECRETS:
        assert secret not in text, secret
        assert secret not in out, secret


def test_a_queue_line_with_a_secret_keeps_its_values_but_not_its_raw_text():
    lines = [OPEN_LINE, "[0010.00] Matchmaking: Post-divide PartyLeaderMMR: 57.0000",
             f'[0010.00] Matchmaking: StartMatchmaking at 2026-08-26 19:00:00 in USE1 for playlists 11 on game '
             f'server DSRToken="{FAKE_JWT}"']
    (q,) = launchlog.parse_lines(lines).queues
    assert q.raw_line is None and q.post_divide_mmr == 57.0


# --- files --------------------------------------------------------------------------------------------------------

def test_half_written_last_line_is_left_for_the_next_read(tmp_path):
    path = write_log(tmp_path / "Launch.log", LOG_LINES[:8], end_newline=False)
    assert launchlog.read_file(path).queues == []  # the queue line has no newline yet
    with open(path, "ab") as fh:
        fh.write(b"\r\n")
    assert [q.line_no for q in launchlog.read_file(path).queues] == [8]


def test_a_cut_utf8_byte_or_bad_byte_never_stops_the_read(tmp_path):
    path = tmp_path / "Launch.log"
    path.write_bytes(("\r\n".join(LOG_LINES[:4]) + "\r\n").encode() + b"[0004.00] Log: bad \xff\xfe bytes\r\n"
                     + ("\r\n".join(LOG_LINES[4:8]) + "\r\n").encode())
    assert len(launchlog.read_file(path).queues) == 1


def test_read_works_while_the_game_holds_the_file_open_for_writing(tmp_path):
    path = write_log(tmp_path / "Launch.log", LOG_LINES)
    with open(path, "ab") as game:  # the game's own handle stays open
        game.write(b"[0999.00] Log: still writing\r\n")
        game.flush()
        assert len(launchlog.read_file(path).queues) == 2


def test_our_open_handle_never_blocks_the_game_renaming_its_log(tmp_path):
    path = write_log(tmp_path / "Launch.log", LOG_LINES)
    with launchlog._open_shared(path) as fh:
        fh.readline()
        os.rename(path, tmp_path / "Launch-backup-2026.08.26-10.41.27.log")  # the game rotates at its next launch
        assert fh.readline()  # our read goes on


def test_read_folder_reads_the_log_and_the_backups_and_nothing_else(tmp_path):
    write_log(tmp_path / "Launch.log", LOG_LINES)
    write_log(tmp_path / "Launch-backup-2026.08.25-03.45.10.log",
              ["Log: Log file open, 25/08/2026 03:45:10"] + LOG_LINES[1:8])
    write_log(tmp_path / "notes.txt", LOG_LINES)
    (tmp_path / "BugReports").mkdir()
    results = launchlog.read_folder(tmp_path)
    assert sorted(r.log_key for r in results) == ["2026-08-25T03:45:10", "2026-08-26T10:41:27"]
    assert launchlog.read_folder(tmp_path / "missing") == []


def test_read_never_writes_in_the_game_folder(tmp_path):
    folder = tmp_path / "Logs"
    folder.mkdir()
    write_log(folder / "Launch.log", LOG_LINES)
    before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in folder.iterdir()}
    launchlog.read_into(str(tmp_path / "t.db"), folder)
    assert {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in folder.iterdir()} == before


# --- database -----------------------------------------------------------------------------------------------------

def test_connect_creates_the_launchlog_tables_on_a_new_and_an_old_database(tmp_path):
    old = tmp_path / "old.db"  # a database from before the launch log: every table but the two launchlog ones
    db.connect(old).close()
    raw = sqlite3.connect(old)
    raw.execute("DROP TABLE launchlog_queues")
    raw.execute("DROP TABLE launchlog_matches")
    raw.execute("PRAGMA user_version = 0")  # a database from before the launch log is also from before the schema version
    raw.commit()
    raw.close()
    for path in (tmp_path / "new.db", old):
        con = db.connect(path)
        cols = {r[1] for r in con.execute("PRAGMA table_info(launchlog_queues)")}
        assert {"log_key", "line_no", "playlist", "log_file", "queued_at", "playlists", "mmr_raw", "mmr_shown",
                "pre_divide_mmr", "party_leader_tier", "raw_line"} <= cols
        assert "tier" not in cols and "rank" not in cols  # the leader tier is never stored as the rank
        cols = {r[1] for r in con.execute("PRAGMA table_info(launchlog_matches)")}
        assert {"match_guid", "seen_at", "ranked_finished", "score", "match_time_s", "xp"} <= cols
        con.close()
        db.connect(path).close()  # a second connect is a no-op


def test_store_writes_queue_and_match_rows(tmp_path):
    con = db.connect(tmp_path / "t.db")
    counts = launchlog.store(con, [launchlog.parse_lines(LOG_LINES)], rule=stand_in_rule)
    assert counts["queues"] == 2 and counts["matches"] == 2 and counts["refused"] == 0
    rows = con.execute("SELECT log_key, line_no, playlist, log_file, queued_at, regions, playlists, mmr_raw, "
                       "pre_divide_mmr, party_leader_tier FROM launchlog_queues ORDER BY line_no").fetchall()
    assert rows[0] == ("2026-08-26T10:41:27", 8, 11, "Launch.log", "2026-08-26T16:37:48+00:00", "USE1,USE3", "11",
                       55.412, 55.412, 16)
    m = con.execute("SELECT match_guid, ranked_finished, score, match_time_s, xp FROM launchlog_matches "
                    "WHERE match_guid = ?", (GUID_1,)).fetchone()
    assert m == (GUID_1, 1, 476, 301.4419, 3520.0)
    con.close()


def test_reading_the_same_log_twice_or_after_the_game_renamed_it_adds_no_row(tmp_path):
    folder = tmp_path / "Logs"
    folder.mkdir()
    write_log(folder / "Launch.log", LOG_LINES)
    con = db.connect(tmp_path / "t.db")
    launchlog.store(con, launchlog.read_folder(folder), rule=stand_in_rule)
    second = launchlog.store(con, launchlog.read_folder(folder), rule=stand_in_rule)
    os.rename(folder / "Launch.log", folder / "Launch-backup-2026.08.26-10.41.27.log")
    third = launchlog.store(con, launchlog.read_folder(folder), rule=stand_in_rule)
    assert second["queues"] == 0 and third["queues"] == 0
    assert con.execute("SELECT COUNT(*) FROM launchlog_queues").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM launchlog_matches").fetchone()[0] == 2
    con.close()


def test_a_later_read_fills_a_match_that_was_still_running(tmp_path):
    folder = tmp_path / "Logs"
    folder.mkdir()
    write_log(folder / "Launch.log", LOG_LINES[:12])  # the match started, no result line yet
    con = db.connect(tmp_path / "t.db")
    launchlog.store(con, launchlog.read_folder(folder), rule=stand_in_rule)
    assert con.execute("SELECT ranked_finished, score FROM launchlog_matches").fetchall() == [(0, None)]
    write_log(folder / "Launch.log", LOG_LINES)
    launchlog.store(con, launchlog.read_folder(folder), rule=stand_in_rule)
    assert con.execute("SELECT ranked_finished, score, xp FROM launchlog_matches WHERE match_guid = ?",
                       (GUID_1,)).fetchall() == [(1, 476, 3520.0)]
    con.close()


def test_store_refuses_rows_that_break_the_rule_contract(tmp_path):
    con = db.connect(tmp_path / "t.db")
    with pytest.raises(ValueError):
        launchlog.store(con, [launchlog.parse_lines(LOG_LINES)],
                        rule=lambda q: [{"playlist": 99, "mmr_raw": 1.0, "mmr_shown": 120.0}])
    con.close()


# --- engine wiring ------------------------------------------------------------------------------------------------

def test_start_read_is_off_under_the_test_env_and_runs_on_its_own_thread_when_on(tmp_path, monkeypatch):
    folder = tmp_path / "Logs"
    folder.mkdir()
    write_log(folder / "Launch.log", LOG_LINES)
    path = str(tmp_path / "t.db")
    assert os.environ.get(launchlog.DISABLE_ENV) == "1"  # conftest: no test reads the real game logs
    assert launchlog.start_read(path, folder) is None
    monkeypatch.delenv(launchlog.DISABLE_ENV)
    monkeypatch.setattr(launchlog, "queue_row", stand_in_rule)
    thread = launchlog.start_read(path, folder)
    assert thread is not None and thread is not threading.current_thread() and thread.daemon
    thread.join(30)
    con = db.connect(path)
    assert con.execute("SELECT COUNT(*) FROM launchlog_queues").fetchone()[0] == 2
    con.close()


def test_read_into_never_raises(tmp_path, monkeypatch):
    def boom(_q):
        raise RuntimeError("rule failed")
    folder = tmp_path / "Logs"
    folder.mkdir()
    write_log(folder / "Launch.log", LOG_LINES)
    monkeypatch.setattr(launchlog, "queue_row", boom)
    logutil.reset()
    assert launchlog.read_into(str(tmp_path / "t.db"), folder) is None
    assert launchlog.read_into(str(tmp_path / "no" / "such" / "dir" / "t.db"), folder) is None


def test_engine_start_runs_the_reader(tmp_path, monkeypatch, support):
    """One engine run (conftest _run_watch, fakes for the live client
    and the pipeline) starts the Launch.log reader once, on the engine's database, from its loop after
    watcher.LAUNCHLOG_DELAY_S (0 s here; tests/test_start_and_idle_watcher.py holds the wait)."""
    reads = []

    def setup(mp, events):
        mp.setattr(watcher, "LAUNCHLOG_DELAY_S", 0.0)
        mp.setattr(launchlog, "start_read", lambda path: reads.append(path))
    folder = tmp_path / "Demos"
    folder.mkdir()
    support._run_watch(tmp_path, monkeypatch, folder, lambda n, f: None, setup=setup)
    assert len(reads) == 1 and Path(reads[0]).name == brand.DB_NAME, reads


def test_session_close_runs_the_reader_after_the_close(tmp_path, monkeypatch):
    path = str(tmp_path / "t.db")
    con = db.connect(path)
    con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (1, 'a', 'b', 'analysing')")
    con.commit()
    con.close()
    calls = []
    monkeypatch.setattr(watcher, "_session_ready", lambda *a: calls.append("ready"))
    monkeypatch.setattr(watcher, "_schedule_backup_after_close", lambda *a: calls.append("backup_scheduled"))
    monkeypatch.setattr(launchlog, "start_read", lambda p: calls.append(("read", p)))
    watcher._close_session(None, path, 1, "a", "b")
    assert calls == ["ready", "backup_scheduled", ("read", path)]


# --- the queue rule: launchlog.queue_row ----------------------------------------------------------------------

def _queue(post=55.4120, pre=55.4120, playlists=(11,), tier=16):
    return launchlog.QueueStart(log_key="2026-08-26T10:41:27", log_file="Launch.log", line_no=8, log_seconds=52.3,
                                queued_at="2026-08-26T16:37:48+00:00", regions=("USE1",), playlists=playlists,
                                pre_divide_mmr=pre, post_divide_mmr=post, party_leader_tier=tier,
                                raw_line="Matchmaking: StartMatchmaking at ...")


def test_queue_row_one_playlist_gives_one_row_with_shown_mmr_value_times_20_plus_100():
    rows = launchlog.queue_row(_queue())
    assert rows == [{"playlist": 11, "mmr_raw": 55.412, "mmr_shown": 1208.24}]  # the tier is never a rank value here


def test_queue_row_rounds_shown_mmr_to_2_places():
    (row,) = launchlog.queue_row(_queue(post=55.88347))
    assert row["mmr_shown"] == 1217.67 and row["mmr_raw"] == 55.88347  # 1217.6694 shown; the raw value stays exact


def test_queue_row_refuses_a_block_with_no_post_divide_mmr():
    assert launchlog.queue_row(_queue(post=None)) is None


@pytest.mark.parametrize("value", [0.0, 0, -1.5, float("nan"), float("inf"), float("-inf"), 200.0001, 1e9])
def test_queue_row_refuses_a_value_outside_0_to_200_or_not_finite(value):
    assert launchlog.queue_row(_queue(post=value)) is None


@pytest.mark.parametrize("value", [0.0001, 1, 200.0])
def test_queue_row_keeps_the_range_ends_0_excluded_200_included(value):
    (row,) = launchlog.queue_row(_queue(post=value))
    assert row["mmr_raw"] == float(value) and isinstance(row["mmr_raw"], float)


@pytest.mark.parametrize("value", [True, "55.412", b"55.412", [55.412]])
def test_queue_row_refuses_a_value_that_is_not_a_real_number(value):
    assert launchlog.queue_row(_queue(post=value)) is None


@pytest.mark.parametrize("playlists", [(), None, ("11",), (True,)])
def test_queue_row_refuses_a_queue_with_no_playlist_or_a_bad_id(playlists):
    assert launchlog.queue_row(_queue(playlists=playlists)) is None


def test_queue_row_refuses_a_queue_with_several_playlists():
    # The log gives ONE value for the queue and does not say which playlist it is for.
    assert launchlog.queue_row(_queue(playlists=(11, 13))) is None


def test_queue_row_keeps_a_party_record_and_the_row_holds_the_pre_divide_value(tmp_path):
    party = [OPEN_LINE, "[0010.00] Matchmaking: Pre-divide PartyLeaderMMR: 58.5000",
             "[0010.00] Matchmaking: Post-divide PartyLeaderMMR: 56.2500",
             "[0010.00] Matchmaking: PartyLeaderTier=(17)",
             "[0010.00] Matchmaking: StartMatchmaking at 2026-08-26 19:00:00 in USE1 for playlists 13 on game server "]
    (q,) = launchlog.parse_lines(party).queues
    assert launchlog.queue_row(q) == [{"playlist": 13, "mmr_raw": 56.25, "mmr_shown": 1225.0}]
    con = db.connect(tmp_path / "t.db")
    assert launchlog.store(con, [launchlog.parse_lines(party)])["queues"] == 1
    assert con.execute("SELECT playlist, mmr_raw, mmr_shown, pre_divide_mmr, party_leader_tier "
                       "FROM launchlog_queues").fetchall() == [(13, 56.25, 1225.0, 58.5, 17)]
    con.close()


def test_queue_row_store_end_to_end_writes_the_rows(tmp_path):
    con = db.connect(tmp_path / "t.db")
    counts = launchlog.store(con, [launchlog.parse_lines(LOG_LINES)])
    assert counts["queues"] == 2
    assert [r[0] for r in con.execute("SELECT playlist FROM launchlog_queues ORDER BY line_no")] == [11, 13]
    con.close()


def test_read_into_rereads_file_replaced_with_same_size_and_new_mtime(tmp_path, monkeypatch):
    db_path = tmp_path / brand.DB_NAME
    db.connect(db_path).close()
    folder = tmp_path / "Logs"
    folder.mkdir()
    log_file = folder / "Launch.log"
    content_a = "[0001.00] Log: Log file open, 11/20/26 18:00:00\n"
    content_b = "[0001.00] Log: Log file open, 11/21/26 19:00:00\n"
    assert len(content_a.encode("utf-8")) == len(content_b.encode("utf-8"))
    log_file.write_text(content_a, encoding="utf-8")
    st_before = log_file.stat()

    reads = []
    orig_read = launchlog.read_file
    monkeypatch.setattr(launchlog, "read_file", lambda p: (reads.append(p.name) or orig_read(p)))

    assert launchlog.read_into(str(db_path), folder) is not None
    assert reads == ["Launch.log"]
    assert launchlog.read_into(str(db_path), folder) is not None
    assert reads == ["Launch.log"]

    log_file.write_text(content_b, encoding="utf-8")
    os.utime(log_file, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 2_000_000_000))
    st_after = log_file.stat()
    assert st_after.st_size == st_before.st_size and st_after.st_mtime_ns != st_before.st_mtime_ns

    assert launchlog.read_into(str(db_path), folder) is not None
    assert reads == ["Launch.log", "Launch.log"]
