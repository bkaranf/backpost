"""Tests of the live moments and their store."""
import re
import pytest


# --- live moments and store (was test_live_moments_and_store.py) ---
def test_live_only_goals_are_known_from_a_live_report_with_goals_or_at_0_0(tmp_path):
    """The goals of a live-only match (matches.live_fields goals_live, Home's and the Matches row alike) are known
    only from a live report that lists them, or that holds none at 0-0 (the other team left: the known empty list).
    With no live report (the in-game overlay off writes none) they are not known: None. A live report with no goal
    under a scored match (Backpost joined after the goals) does not know them either: None, its stat rows and
    headline kept."""
    import json
    from datetime import datetime
    from backpost import matches
    guid = "NOGOALSKNOWN0001"
    m = {"match_guid": guid, "ended_at": datetime(2026, 10, 15, 10, 40), "playlist_id": 13, "own_score": 0,
         "opp_score": 3, "won": 0}
    reports = tmp_path / "reports"
    card = matches.live_fields(m, reports)
    assert card["goals_live"] is None and card["live_metrics"] == [] and "live_headline" not in card, card
    (reports / "debrief").mkdir(parents=True)

    def report(goals, own, opp):
        (reports / "debrief" / f"live-{guid}.json").write_text(json.dumps(
            {"live": True, "result": {"word": "Loss" if own < opp else "Win", "own": own, "opp": opp},
             "live_metrics": [{"metric": "percent_supersonic_speed", "label": "Supersonic", "value": "12%",
                               "ref": "13%", "ref_label": "GC avg", "status": "below"}],
             "live_headline": {"line": f"Score {own}-{opp}", "sub": ""}, "goals_live": goals}), encoding="utf-8")
        return matches.live_fields({**m, "own_score": own, "opp_score": opp, "won": int(own > opp)}, reports)

    known = report([], 0, 0)
    assert known["goals_live"] == [] and known["live_headline"]["line"] == "Score 0-0", known
    late = report([], 1, 2)
    assert late["goals_live"] is None, late
    assert len(late["live_metrics"]) == 1 and late["live_headline"]["line"] == "Score 1-2", late
    goal = {"kind": "for", "clock": "3:12 left", "scorer": "Player One", "assister": None, "speed_kmh": 88.4}
    assert report([goal], 1, 0)["goals_live"] == [goal]


@pytest.mark.parametrize("owner_team, team", [(0, "blue"), (1, "orange"), (None, None)])
def test_a_live_only_match_names_the_players_team_of_its_live_report(tmp_path, owner_team, team):
    """The goals' For and Against take the team colours on a match without a replay: its row names the player's team
    as the live report stored it, and no team when the report knows none (bug: the row never named it)."""
    import json
    from datetime import datetime
    from backpost import matches
    guid = "TEAMKNOWN0000001"
    (tmp_path / "debrief").mkdir()
    (tmp_path / "debrief" / f"live-{guid}.json").write_text(json.dumps(
        {"live": True, "result": {"word": "Win", "own": 2, "opp": 1, "overtime": False, "abandoned": False,
                                  "owner_team": owner_team},
         "live_metrics": [], "goals_live": [{"kind": "for", "clock": "3:12 left", "scorer": "Player One",
                                             "assister": None, "speed_kmh": 88.4}]}), encoding="utf-8")
    row = matches.live_fields({"match_guid": guid, "ended_at": datetime(2026, 10, 15, 10, 40), "playlist_id": 13,
                               "own_score": 2, "opp_score": 1, "won": 1}, tmp_path)
    assert row.get("team") == team, row


# Ported assertion group: live_store_survives_held_write_lock.
def test_live_store_survives_held_write_lock(tmp_path, support):
    """_store while a second connection holds BEGIN IMMEDIATE for at most 0.3 s stores the row once."""
    from backpost import db, live, report
    import sqlite3
    from backpost import live
    path = tmp_path / "backpost.db"
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    client._db().execute("PRAGMA busy_timeout = 0")  # no sqlite wait: the lock must be handled by the retry
    blocker = sqlite3.connect(path, timeout=0, check_same_thread=False, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")

    # The lock is released right after _store's first failed attempt (inside its retry window, before
    # the backoff sleep): event-ordered, instead of a timed release racing the retry budget under load.
    real_try, tries = client._try_write, []

    def try_write():
        ok = real_try()
        tries.append(ok)
        if not ok and len(tries) == 1:
            blocker.execute("COMMIT")
        return ok
    client._try_write = try_write
    try:
        client._store("G-LOCK", "StatfeedEvent", {"MatchGuid": "G-LOCK", "EventName": "Shot"})
    finally:
        if blocker.in_transaction:
            blocker.execute("COMMIT")
    assert tries[0] is False  # the held lock was hit, so the stored row came from a retry
    check = sqlite3.connect(path)
    assert check.execute("SELECT COUNT(*) FROM live_events WHERE event = 'StatfeedEvent'").fetchone()[0] == 1


# Nothing stays queued for ever: rows queued inside the write gap are written at a disconnect (the session's end)
# and at shutdown (asked from another thread; the live thread owns the connection and writes at its next tick).
def test_queued_rows_are_written_at_a_disconnect_and_at_shutdown(tmp_path, monkeypatch, support):
    import json
    import sqlite3
    import threading
    import time
    from websockets.exceptions import ConnectionClosed
    import websockets.sync.client
    from backpost import live

    def stored(path, guid):
        check = sqlite3.connect(path)
        try:
            return check.execute("SELECT COUNT(*) FROM live_events WHERE match_guid = ?", (guid,)).fetchone()[0]
        finally:
            check.close()

    def event(guid):
        return json.dumps({"Event": "StatfeedEvent", "Data": {"MatchGuid": guid, "EventName": "Shot"}})

    class Socket:  # one event, then the game closes the socket
        def __init__(self):
            self.sent = [event("G-DROP")]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def recv(self, timeout=None):
            if self.sent:
                return self.sent.pop()
            raise ConnectionClosed(None, None)
    monkeypatch.setattr(websockets.sync.client, "connect", lambda *a, **k: Socket())
    dropped = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "drop.db")
    dropped._last_flush = time.monotonic()  # the event's tick is inside the write gap
    dropped._session()
    assert dropped._pending == [] and stored(tmp_path / "drop.db", "GDROP") == 1

    alone = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "alone.db")  # no live thread: written here
    alone._last_flush = 100.0
    alone._handle(event("G-ALONE"), 100.1)
    assert len(alone._pending) == 1
    alone.shutdown()
    assert alone._pending == [] and stored(tmp_path / "alone.db", "GALONE") == 1

    dead = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "dead.db")  # the live thread ended: written here

    def ended_thread():  # opens the live connection, queues one row inside the write gap, ends
        dead._db()
        dead._last_flush = 100.0
        dead._handle(event("G-DEAD"), 100.1)
    dead.thread = threading.Thread(target=ended_thread, daemon=True)
    dead.thread.start()
    dead.thread.join(10)
    assert len(dead._pending) == 1
    dead.shutdown()
    assert dead._pending == [] and stored(tmp_path / "dead.db", "GDEAD") == 1

    path = tmp_path / "stop.db"
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    queued, stop, errors = threading.Event(), threading.Event(), []

    def live_thread():  # the live connection is opened on this thread; every tick stays inside the write gap
        try:
            client._db()
            client._last_flush = 100.0
            client._handle(event("G-STOP"), 100.1)
            queued.set()
            while not stop.is_set():
                client._handle(None, 100.2)
                time.sleep(0.02)
        except Exception as exc:
            errors.append(exc)
            queued.set()
    client.thread = threading.Thread(target=live_thread, daemon=True)
    client.thread.start()
    try:
        assert queued.wait(10)
        time.sleep(0.1)
        assert len(client._pending) == 1 and stored(path, "GSTOP") == 0  # held for the batch
        client.shutdown()
        assert client._pending == [] and stored(path, "GSTOP") == 1
    finally:
        stop.set()
        client.thread.join(10)
    assert errors == []


# Ported assertion group: live_tick_never_blocks_on_a_held_lock.
def test_live_tick_never_blocks_on_a_held_lock(tmp_path, monkeypatch, support):
    """With a write lock held from before the first connect, handling 5 events makes one
        write try in all (each try waits at most LIVE_BUSY_TIMEOUT_MS) and never the retry backoff sleep (no raise
        from _handle), and all 5 are stored once the lock is released and the next tick flushes."""
    import json
    from pathlib import Path
    from backpost import db, live, report
    import sqlite3
    import time
    from backpost import live
    path = tmp_path / "backpost.db"
    blocker = sqlite3.connect(path, timeout=0, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")  # fresh file: the client's schema/connect is locked too
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    tries, sleeps = [], []
    real_try = client._try_write
    client._try_write = lambda: tries.append(1) or real_try()
    monkeypatch.setattr(live.time, "sleep", sleeps.append)  # the backoff would show here (no real wait either way)
    for i in range(5):
        client._handle({"Event": "StatfeedEvent", "Data": {"MatchGuid": "G-TICK", "EventName": "Shot", "N": i}},
                       100.0 + 0.1 * i)
    # the ticks never block: one single try (the later ticks are inside WRITE_GAP_S) and no backoff sleep
    assert (len(tries), sleeps) == (1, [])
    client._try_write = real_try
    blocker.execute("COMMIT")
    client._handle(None, 100.0 + live.WRITE_GAP_S)  # a recv timeout tick WRITE_GAP_S later writes the queue
    check = sqlite3.connect(path)
    assert check.execute("SELECT COUNT(*) FROM live_events WHERE match_guid = 'GTICK'").fetchone()[0] == 5
    check.close()
    # The pre-voice flush part left with the live voice (the flush that made the end tick's backlog
    # visible to debrief_ui.live_facts; the client no longer voices the match end).


# A queued row whose own insert fails with an error that is not an OperationalError (a Stats API value that does
# not bind, a database error) is rolled back and dropped alone, with one log line; the next flush writes the
# other rows.
@pytest.mark.parametrize("fault", ["object", "text", "database"])
def test_a_row_that_cannot_be_written_is_rolled_back_and_dropped(tmp_path, monkeypatch, capsys, support, fault):
    import json
    import sqlite3
    from backpost import db, live, live_stats
    path = tmp_path / "backpost.db"
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    first = ("live_events", ("G-BAD", 100.0, "StatfeedEvent", "{}", "stats_api"))
    last = ("matches", ("GBAD", "2026-11-01T10:00:00+00:00", "3v3", 13, 2, 1, 1, "win", "test"))
    if fault in ("object", "text"):  # live_stats takes the player name as it comes
        row = dict.fromkeys(live_stats.COLUMNS["live_scoreboard"], 0)
        row.update(match_key="GBAD", received_at=100.1, player="Epic:ab",
                   player_name={"Name": "MarkerDriver"}, team=1)
        error = "ProgrammingError"  # an object does not bind
        if fault == "text":  # a name that does not encode as UTF-8 (a lone surrogate) does not bind either
            row.update(player_name="Marker\ud800Driver")
            error = "UnicodeEncodeError"
        bad = ("live_stats", ({"live_scoreboard": [tuple(row.values())]},))
    else:  # a database error that is not a lock, raised by one row's insert after the first row ran
        real = db.insert_live_event

        def insert_live_event(con, guid, received_at, event, *rest):
            if event == "BadRow":
                raise sqlite3.DatabaseError("database disk image is malformed")
            real(con, guid, received_at, event, *rest)
        monkeypatch.setattr(db, "insert_live_event", insert_live_event)
        bad = ("live_events", ("G-BAD", 100.1, "BadRow", json.dumps({"other": "MarkerDriver"}), "stats_api"))
        error = "DatabaseError"
    client._pending = [first, bad, last]
    escaped = []

    def tick(now_s):  # as the session loop: an error out of _handle is reported there and the thread goes on
        try:
            client._handle(None, now_s)
        except Exception as exc:
            escaped.append(type(exc).__name__)

    capsys.readouterr()
    tick(100.5)
    assert client._db().in_transaction is False, "the failed try is rolled back"
    other = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")  # the live connection holds no write lock: other writers go on
        other.execute("COMMIT")
    finally:
        other.close()
    assert client._pending == [first, last], "only the failing row is dropped"
    tick(100.5 + live.WRITE_GAP_S)  # WRITE_GAP_S later: the next write try writes the other rows
    assert client._pending == [] and escaped == [], (client._pending, escaped)
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT event FROM live_events WHERE match_guid = 'GBAD'").fetchall() == [
            ("StatfeedEvent",)]
        assert check.execute("SELECT outcome FROM matches WHERE match_guid = 'GBAD'").fetchall() == [("win",)]
        assert check.execute("SELECT COUNT(*) FROM live_scoreboard").fetchone()[0] == 0
    finally:
        check.close()
    out = capsys.readouterr().out
    heads = [line for line in out.splitlines() if " trace | " not in line]
    assert len(heads) == 1 and heads[0].startswith(f"live: store ({bad[0]} row dropped) error {error}: "), out
    assert "Marker" not in out, out  # no player name in the log


# An OperationalError that is not a lock (a disk I/O error, a full disk: often passing) on one row's insert, or
# any error of the connect, is rolled back and keeps every row queued, as a lock does; once it passes, the next
# flush writes them all.
@pytest.mark.parametrize("fault", ["disk", "connect"])
def test_a_failed_write_that_may_pass_keeps_every_row_queued(tmp_path, monkeypatch, capsys, support, fault):
    import sqlite3
    from backpost import db, live
    path = tmp_path / "backpost.db"
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    rows = [("live_events", ("G-DISK", 100.0, "StatfeedEvent", "{}", "stats_api")),
            ("live_events", ("G-DISK", 100.1, "GoalScored", "{}", "stats_api")),
            ("matches", ("GDISK", "2026-11-01T10:00:00+00:00", "3v3", 13, 2, 1, 1, "win", "test"))]
    failing = [True]
    if fault == "disk":  # raised by the last row's insert, after the first two rows ran
        real = db.insert_match

        def insert_match(con, guid, *rest):
            if failing[0] and guid == "GDISK":
                raise sqlite3.OperationalError("disk I/O error")
            real(con, guid, *rest)
        monkeypatch.setattr(db, "insert_match", insert_match)
    else:  # a database error that is not a lock, raised by the connect
        real_db = client._db

        def connect():
            if failing[0]:
                raise sqlite3.DatabaseError("file is not a database")
            return real_db()
        monkeypatch.setattr(client, "_db", connect)
    client._pending = list(rows)
    capsys.readouterr()
    client._handle(None, 100.5)
    assert client._pending == rows, "every row stays queued"
    assert client._con is None or client._con.in_transaction is False, "the failed try is rolled back"
    assert "row dropped" not in capsys.readouterr().out
    failing[0] = False
    client._handle(None, 100.5 + live.WRITE_GAP_S)  # WRITE_GAP_S later: the fault has passed, every row is written
    assert client._pending == []
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT event FROM live_events WHERE match_guid = 'GDISK' ORDER BY received_at"
                             ).fetchall() == [("StatfeedEvent",), ("GoalScored",)]
        assert check.execute("SELECT outcome FROM matches WHERE match_guid = 'GDISK'").fetchall() == [("win",)]
    finally:
        check.close()


# backpost.db runs in WAL mode.
def test_backpost_db_is_wal(tmp_path):
    """db.connect sets journal_mode=WAL (persisted in the file) and synchronous=FULL."""
    import sqlite3
    from backpost import db
    con = db.connect(tmp_path / "backpost.db")
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert con.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
    finally:
        con.close()
    raw = sqlite3.connect(tmp_path / "backpost.db")  # a plain connection sees the persisted mode
    try:
        assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    finally:
        raw.close()


# An open reader never blocks the live writer's commit.
def test_open_reader_never_blocks_live_store(tmp_path, monkeypatch, capsys, support):
    """With a second connection inside an open read transaction and the client's busy_timeout 0,
        _store commits the row (rollback journal: the commit needs an exclusive lock the reader blocks)."""
    from backpost import db, live, report
    import sqlite3
    from backpost import live
    path = tmp_path / "backpost.db"
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    client._db().execute("PRAGMA busy_timeout = 0")
    monkeypatch.setattr(live, "WRITE_BACKOFF_S", 0.01)  # a red run fails fast instead of sleeping
    reader = sqlite3.connect(path, timeout=0, isolation_level=None)
    reader.execute("BEGIN")
    assert reader.execute("SELECT COUNT(*) FROM live_events").fetchone()[0] == 0
    capsys.readouterr()
    try:
        client._store("G-READ", "StatfeedEvent", {"MatchGuid": "G-READ", "EventName": "Shot"})
        assert client._pending == [], client._pending
        assert "store error" not in capsys.readouterr().out
    finally:
        reader.execute("COMMIT")
        reader.close()
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT COUNT(*) FROM live_events WHERE match_guid = 'GREAD'").fetchone()[0] == 1
    finally:
        check.close()
    client._con.close()


# Queue overflow drops live_events first, then live_stats, and never evicts a matches row.
def test_queue_overflow_keeps_matches(tmp_path, monkeypatch, capsys, support):
    """Beyond WRITE_QUEUE_MAX the oldest live_events rows go first, then other non-matches rows; a matches
    row is never evicted even when it sits at index 0 or when matches rows exceed WRITE_QUEUE_MAX."""
    from backpost import live
    monkeypatch.setattr(live, "WRITE_QUEUE_MAX", 5)
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "backpost.db")
    match_row = ("matches", ("GQ0", "2026-11-01T10:00:00+00:00", "3v3", 13, 2, 1, 1, "win", "test"))
    capsys.readouterr()
    client._queue(match_row)
    for i in range(6):
        client._queue(("live_events", ("G-Q", 2.0 + i, "StatfeedEvent", "{}", "stats_api")))
    out = capsys.readouterr().out
    assert len(client._pending) == 5, client._pending
    assert match_row in client._pending, client._pending
    kept = [r[1][1] for r in client._pending if r[0] == "live_events"]
    assert kept == [4.0, 5.0, 6.0, 7.0], kept  # the 2 oldest live_events rows are gone, order kept
    assert "live: write queue full, 1 oldest row(s) dropped" in out, out

    # No live_events rows left: live_stats rows evict while the matches row at index 0 stays.
    client._pending = []
    capsys.readouterr()
    client._queue(match_row)
    for i in range(6):
        client._queue(("live_stats", ({"live_scoreboard": [(f"G{i}",)]},)))
    out = capsys.readouterr().out
    assert len(client._pending) == 5, client._pending
    assert client._pending[0] == match_row, client._pending
    stats_kept = [r[1][0]["live_scoreboard"][0][0] for r in client._pending[1:]]
    assert stats_kept == ["G2", "G3", "G4", "G5"], stats_kept
    assert "live: write queue full, 1 oldest row(s) dropped" in out, out

    # Only matches rows left: none is evicted, even past WRITE_QUEUE_MAX; a later live_events row is dropped.
    client._pending = []
    capsys.readouterr()
    client._queue(("matches", ("GQOLD", "2026-11-01T10:00:00+00:00", "3v3", 13, 1, 2, 0, "loss", "test")))
    for i in range(5):
        client._queue(("matches", (f"GQ{i}", "2026-11-01T10:05:00+00:00", "3v3", 13, 2, 1, 1, "win", "test")))
    out = capsys.readouterr().out
    assert len(client._pending) == 6, client._pending
    assert [r[1][0] for r in client._pending] == ["GQOLD", *[f"GQ{i}" for i in range(5)]], client._pending
    assert out == "", out
    client._queue(("live_events", ("G-DROP", 9.0, "StatfeedEvent", "{}", "stats_api")))
    out = capsys.readouterr().out
    assert len(client._pending) == 6 and all(r[0] == "matches" for r in client._pending), client._pending
    assert "live: write queue full, 1 oldest row(s) dropped" in out, out


# The last write at MatchEnded, session close, and shutdown retries up to 1 + WRITE_RETRIES times, counts
# retries and exhausted flushes, writes rows once with no duplicates, and releases any open transaction on error.
def test_last_write_at_match_end_and_close_retries_and_counts(tmp_path, monkeypatch, capsys, support):
    import json
    import sqlite3
    import time
    from websockets.exceptions import ConnectionClosed
    import websockets.sync.client
    from backpost import live

    monkeypatch.setattr(live, "WRITE_BACKOFF_S", 0.0)

    # 1. MatchEnded under a brief write lock: retries once, writes matches before hooks, counts 1 retry / 0 failures.
    guid_ok = "A1000000000000000000000000000001"
    p_ok = tmp_path / "end-retry-ok.db"
    c_ok = live.LiveClient([support.SCRIPTED_OWNER_ID], p_ok)
    c_ok._db().execute("PRAGMA busy_timeout = 0")
    events_ok = support.scripted_stream(guid_ok)
    for now_s, ev in events_ok[:-1]:
        c_ok._handle(ev, now_s)
    blocker = sqlite3.connect(p_ok, timeout=0, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    real_try, attempts, hook_seen = c_ok._try_write, [], []

    def try_release_after_first():
        ok = real_try()
        attempts.append(ok)
        if not ok and len(attempts) == 1:
            blocker.execute("COMMIT")
        return ok

    def hook(state):
        chk = sqlite3.connect(p_ok)
        try:
            hook_seen.append(chk.execute("SELECT outcome FROM matches WHERE match_guid = ?", (guid_ok,)).fetchall())
        finally:
            chk.close()

    c_ok._try_write = try_release_after_first
    c_ok.match_end_hooks.append(hook)
    try:
        c_ok._handle(events_ok[-1][1], events_ok[-1][0])
    finally:
        if blocker.in_transaction:
            blocker.execute("COMMIT")
        blocker.close()
    assert attempts == [False, True], attempts
    assert (c_ok._write_retries, c_ok._write_failures) == (1, 0)
    assert c_ok._pending == [] and c_ok._con.in_transaction is False
    assert hook_seen == [[("loss",)]], hook_seen
    chk = sqlite3.connect(p_ok)
    try:
        assert chk.execute("SELECT COUNT(*) FROM matches WHERE match_guid = ?", (guid_ok,)).fetchone()[0] == 1
    finally:
        chk.close()
    capsys.readouterr()
    c_ok.shutdown()
    assert "live: store write retries 1, failed flushes 0" in capsys.readouterr().out
    c_ok._con.close()

    # 2. MatchEnded with lock held past all retries: counts WRITE_RETRIES retries and 1 failure, logs, keeps rows.
    guid_fail = "A1000000000000000000000000000002"
    p_fail = tmp_path / "end-retry-fail.db"
    c_fail = live.LiveClient([support.SCRIPTED_OWNER_ID], p_fail)
    c_fail._db().execute("PRAGMA busy_timeout = 0")
    events_fail = support.scripted_stream(guid_fail)
    for now_s, ev in events_fail[:-1]:
        c_fail._handle(ev, now_s)
    blocker = sqlite3.connect(p_fail, timeout=0, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    capsys.readouterr()
    try:
        c_fail._handle(events_fail[-1][1], events_fail[-1][0])
    finally:
        blocker.execute("COMMIT")
        blocker.close()
    out = capsys.readouterr().out
    assert (c_fail._write_retries, c_fail._write_failures) == (live.WRITE_RETRIES, 1)
    assert f"not written at match end after {1 + live.WRITE_RETRIES} tries" in out, out
    assert any(t == "matches" and v[0] == guid_fail for t, v in c_fail._pending), c_fail._pending
    assert c_fail._con.in_transaction is False
    c_fail._handle(None, events_fail[-1][0] + live.WRITE_GAP_S)
    assert c_fail._pending == []
    c_fail._con.close()

    # 3. Session close under a brief lock (succeeds on retry) and under a persistent lock (exhausts and counts).
    def make_socket(guid):
        msg = json.dumps({"Event": "StatfeedEvent", "Data": {"MatchGuid": guid, "EventName": "Shot"}})

        class Socket:
            def __init__(self):
                self.sent = [msg]

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def recv(self, timeout=None):
                if self.sent:
                    return self.sent.pop()
                raise ConnectionClosed(None, None)

        return Socket()

    p_close_ok = tmp_path / "close-ok.db"
    monkeypatch.setattr(websockets.sync.client, "connect", lambda *a, **k: make_socket("G-CLOSE-OK"))
    c_close_ok = live.LiveClient([support.SCRIPTED_OWNER_ID], p_close_ok)
    c_close_ok._db().execute("PRAGMA busy_timeout = 0")
    c_close_ok._last_flush = time.monotonic()  # keep the event tick inside WRITE_GAP_S so close writes it
    blocker = sqlite3.connect(p_close_ok, timeout=0, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    real_try, close_tries = c_close_ok._try_write, []

    def try_close_ok():
        ok = real_try()
        close_tries.append(ok)
        if not ok and len(close_tries) == 1:
            blocker.execute("COMMIT")
        return ok

    c_close_ok._try_write = try_close_ok
    capsys.readouterr()
    try:
        c_close_ok._session()
    finally:
        if blocker.in_transaction:
            blocker.execute("COMMIT")
        blocker.close()
    close_ok_out = capsys.readouterr().out
    assert close_tries == [False, True], close_tries
    assert (c_close_ok._write_retries, c_close_ok._write_failures) == (1, 0)
    assert "live: store write retries 1, failed flushes 0" in close_ok_out, close_ok_out
    assert c_close_ok._pending == []
    chk = sqlite3.connect(p_close_ok)
    try:
        assert chk.execute("SELECT COUNT(*) FROM live_events WHERE match_guid = 'GCLOSEOK'").fetchone()[0] == 1
    finally:
        chk.close()
    c_close_ok._con.close()

    p_close_fail = tmp_path / "close-fail.db"
    monkeypatch.setattr(websockets.sync.client, "connect", lambda *a, **k: make_socket("G-CLOSE-FAIL"))
    c_close_fail = live.LiveClient([support.SCRIPTED_OWNER_ID], p_close_fail)
    c_close_fail._db().execute("PRAGMA busy_timeout = 0")
    c_close_fail._last_flush = time.monotonic()
    blocker = sqlite3.connect(p_close_fail, timeout=0, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    capsys.readouterr()
    try:
        c_close_fail._session()
    finally:
        blocker.execute("COMMIT")
        blocker.close()
    out = capsys.readouterr().out
    assert (c_close_fail._write_retries, c_close_fail._write_failures) == (live.WRITE_RETRIES, 1)
    assert f"not written at close after {1 + live.WRITE_RETRIES} tries" in out, out
    assert f"live: store write retries {live.WRITE_RETRIES}, failed flushes 1" in out, out
    assert len(c_close_fail._pending) == 1 and c_close_fail._con.in_transaction is False
    c_close_fail._con.close()

    # 4. Shutdown tick on the live thread retries a brief lock, and a lone poison row sleeps 0 times.
    p_shut = tmp_path / "shutdown-retry.db"
    c_shut = live.LiveClient([support.SCRIPTED_OWNER_ID], p_shut)
    c_shut._db().execute("PRAGMA busy_timeout = 0")
    c_shut._last_flush = 100.0
    c_shut._handle({"Event": "StatfeedEvent", "Data": {"MatchGuid": "G-SHUT", "EventName": "Shot"}}, 100.1)
    assert len(c_shut._pending) == 1
    c_shut._closing = True
    blocker = sqlite3.connect(p_shut, timeout=0, isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    real_try, shut_tries = c_shut._try_write, []

    def try_shut():
        ok = real_try()
        shut_tries.append(ok)
        if not ok and len(shut_tries) == 1:
            blocker.execute("COMMIT")
        return ok

    c_shut._try_write = try_shut
    try:
        c_shut._handle(None, 100.2)
    finally:
        if blocker.in_transaction:
            blocker.execute("COMMIT")
        blocker.close()
    assert shut_tries == [False, True], shut_tries
    assert (c_shut._write_retries, c_shut._write_failures, c_shut._pending) == (1, 0, [])
    c_shut._con.close()

    sleeps = []
    monkeypatch.setattr(live.time, "sleep", sleeps.append)
    c_poison = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "poison.db")
    c_poison._pending = [("live_events", ("G-P", 1.0, "StatfeedEvent", {"not": "str"}, "stats_api"))]
    assert c_poison._write_now(10.0, tries=1 + live.WRITE_RETRIES) is True
    assert (sleeps, c_poison._write_retries, c_poison._write_failures, c_poison._pending) == ([], 0, 0, [])
    c_poison._con.close()

    # 5. Unexpected error mid-transaction in _try_write rolls back self._con so no write lock leaks.
    p_unexp = tmp_path / "unexp.db"
    c_unexp = live.LiveClient([support.SCRIPTED_OWNER_ID], p_unexp)
    c_unexp._pending = [
        ("live_events", ("G-U", 1.0, "StatfeedEvent", "{}", "stats_api")),
        ("unknown_table", ()),
    ]
    with pytest.raises(KeyError):
        c_unexp._try_write()
    assert c_unexp._con.in_transaction is False
    chk = sqlite3.connect(p_unexp, timeout=0, isolation_level=None)
    try:
        chk.execute("BEGIN IMMEDIATE")
        chk.execute("COMMIT")
        assert chk.execute("SELECT COUNT(*) FROM live_events").fetchone()[0] == 0
    finally:
        chk.close()
    c_unexp._con.close()


# _report dedupes on where + exception type, not the message.
def test_report_dedupes_on_type(tmp_path, capsys, support):
    """Two store errors of the same type with different messages print once (the first)."""
    from backpost import db, live, report
    import sqlite3
    from backpost import live
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "backpost.db")
    capsys.readouterr()
    client._report("store", sqlite3.OperationalError("database is locked"))
    client._report("store", sqlite3.OperationalError("disk I/O error"))
    client._report("store", sqlite3.OperationalError("database is locked"))
    out = capsys.readouterr().out
    assert out.count("live: store error OperationalError") == 1, out
    assert "live: store error OperationalError: database is locked" in out, out
    assert "disk I/O error" not in out, out
    client._report("store", ValueError("other type"))
    client._report("connection", sqlite3.OperationalError("x"))
    out = capsys.readouterr().out
    assert "live: store error ValueError: other type" in out, out
    assert "live: connection error OperationalError: x" in out, out


# _add_columns names a declared-type drift once per column. Legacy databases declared live_events with received_at
# TEXT (holding numeric strings and naive ISO text). That table is rebuilt once with received_at REAL (rows and rowids
# kept, ISO text stays text, live_events_key kept), logged once; no drift line prints, on this open or the next.
def test_received_at_type_drift_named(tmp_path, monkeypatch, capsys, support):
    import sqlite3
    from backpost import db

    # Prune ages a match by a numeric time for epoch and ISO rows alike. The newest numeric row is
    # 1783779215.250; the ISO BallHit row is about 11.5 days older (local time), so it must not age the match.
    def prune_mixed(c):
        c.execute("INSERT INTO games (path, player_id, match_guid) VALUES (?, ?, ?)",
                  ("mixed-times.replay", support.RECORDED_OWNER_ID, "D1E2F3A4000000000000000000000001"))
        c.commit()
        young = db.prune_live_events(c, now=1783779215.250 + 10 * 86400.0, days=15)
        assert young == 0
        assert c.execute("SELECT COUNT(*) FROM live_events WHERE match_guid = ?",
                         ("D1E2F3A4000000000000000000000001",)).fetchone()[0] == 4
        old = db.prune_live_events(c, now=1783779215.250 + 16 * 86400.0, days=15)
        assert old == 1
        left = sorted(r[0] for r in c.execute("SELECT event FROM live_events WHERE match_guid = ?",
                                              ("D1E2F3A4000000000000000000000001",)))
        assert left == ["StatfeedEvent", "UpdateState"], left

    path = tmp_path / "legacy-shape.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE live_events (match_guid TEXT, received_at TEXT, event TEXT, data TEXT, source TEXT)")
    raw.executemany("INSERT INTO live_events VALUES (?, ?, ?, ?, ?)", [
        ("D1E2F3A4000000000000000000000001", "1783779215.19345", "BackpostSnap", "{}", "backpost"),
        ("D1E2F3A4000000000000000000000001", "1783779215.250", "UpdateState", "{}", "stats_api"),
        ("D1E2F3A4000000000000000000000001", "2026-06-30T03:05:12", "StatfeedEvent", "{}", None)])
    raw.commit()
    raw.close()
    monkeypatch.setattr(db, "_DRIFT_NOTED", set())  # The once-per-process memory starts empty here
    capsys.readouterr()
    con = db.connect(path)
    out = capsys.readouterr().out
    assert not [line for line in out.splitlines() if ", expected " in line], out
    assert [line for line in out.splitlines() if "migrated" in line] == [
        "db: live_events.received_at migrated to REAL (3 rows)"], out
    assert [r[2] for r in con.execute("PRAGMA table_info(live_events)") if r[1] == "received_at"] == ["REAL"]
    rows = con.execute("SELECT rowid, typeof(received_at), event, source FROM live_events "
                       "ORDER BY rowid").fetchall()
    assert rows == [(1, "real", "BackpostSnap", "backpost"), (2, "real", "UpdateState", "stats_api"),
                    (3, "text", "StatfeedEvent", None)], rows
    assert con.execute("SELECT 1 FROM sqlite_master WHERE name = 'live_events_key'").fetchone()
    con.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, ?, ?, ?)",
                ("D1E2F3A4000000000000000000000001", "2026-06-30T03:05:12", "BallHit", "{}", None))
    prune_mixed(con)  # the migrated legacy table
    con.close()
    monkeypatch.setattr(db, "_DRIFT_NOTED", set())  # A second start (new process) prints neither line
    again = db.connect(path)
    out = capsys.readouterr().out
    assert not [line for line in out.splitlines() if ", expected " in line or "migrated" in line], out
    again.close()
    fresh = db.connect(":memory:")
    out = capsys.readouterr().out
    assert not [line for line in out.splitlines() if ", expected " in line], out
    for row in [("D1E2F3A4000000000000000000000001", "1783779215.19345", "BackpostSnap", "{}", "backpost"),
                ("D1E2F3A4000000000000000000000001", "1783779215.250", "UpdateState", "{}", "stats_api"),
                ("D1E2F3A4000000000000000000000001", "2026-06-30T03:05:12", "StatfeedEvent", "{}", None),
                ("D1E2F3A4000000000000000000000001", "2026-06-30T03:05:12", "BallHit", "{}", None)]:
        fresh.execute("INSERT INTO live_events (match_guid, received_at, event, data, source) VALUES (?, ?, ?, ?, ?)",
                      row)
    prune_mixed(fresh)  # fresh REAL column: numeric strings become REAL, ISO stays TEXT
    fresh.close()


# Each live ledger writer (normal end, lost match, repair_ledger, and an orphan picked up by recover_orphan that
# later ends normally or as lost) stores started_at as UTC ISO text to the second equal to the first event's wall
# time and strictly before ended_at.
@pytest.mark.parametrize("case", ["normal", "lost", "repair", "orphan_normal", "orphan_lost"])
def test_live_watcher_writes_match_started_at(tmp_path, monkeypatch, support, case):
    import sqlite3
    from datetime import datetime, timezone
    from backpost import live

    guid = "A1B2C3D4E5F60718293A4B5C6D7E8F90"
    base = 1763280000.4  # 2025-11-16T08:00:00.4+00:00 (fractional to check second truncation)
    clock = [base]
    monkeypatch.setattr(live.time, "time", lambda: clock[0])
    monkeypatch.setattr(live, "_ledger_now", lambda: datetime.fromtimestamp(clock[0], timezone.utc))

    def iso(epoch):
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")

    def feed_script(client, events):
        for now_s, ev in events:
            clock[0] = base + now_s
            client._handle(ev, now_s)

    path = tmp_path / f"{case}.db"
    events = support.scripted_stream(guid)
    first_t = events[0][0]
    expected_start = iso(base + first_t)
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    client.rl_running = lambda: True

    if case == "normal":
        feed_script(client, events)
    elif case == "lost":
        feed_script(client, events[:-1])
        client.rl_running = lambda: False
        client.link_down()
    elif case == "repair":
        feed_script(client, events)
        con = sqlite3.connect(path)
        try:
            con.execute("DELETE FROM matches WHERE match_guid = ?", (guid,))
            con.commit()
        finally:
            con.close()
        clock[0] = base + 600.0
        repaired = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
        assert repaired.repair_ledger() == 1
    else:  # orphan_normal or orphan_lost
        feed_script(client, events[:-1])
        client.shutdown()
        clock[0] = base + 300.0  # engine restarts 5 min later; start must stay the first stored row, not this time
        second = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
        second.rl_running = lambda: case == "orphan_normal"
        second.recover_orphan()
        assert second._orphan is not None and second._orphan.match_guid == guid
        if case == "orphan_normal":
            clock[0] = base + 310.0
            second._handle(events[-1][1], events[-1][0] + 310.0)
        else:
            second.link_down()

    con = sqlite3.connect(path)
    try:
        rows = con.execute("SELECT started_at, ended_at, end_reason FROM matches WHERE match_guid = ?",
                           (guid,)).fetchall()
    finally:
        con.close()
    assert len(rows) == 1, rows
    started_at, ended_at, end_reason = rows[0]
    assert started_at is not None and started_at == expected_start, rows[0]
    assert datetime.fromisoformat(started_at) < datetime.fromisoformat(ended_at), rows[0]
    if case == "lost":
        assert end_reason == "game_exited"
    elif case == "orphan_lost":
        assert end_reason == "engine_restart"
    else:
        assert end_reason is None


# started_at is NULL when no start is known or when start is equal to or after ended_at; a normal row that brings
# no start replacing a stored lost row through the live path keeps the lost row's stored started_at.
def test_live_started_at_null_guards_and_lost_replace_keeps_start(tmp_path, monkeypatch, support):
    import sqlite3
    from datetime import datetime, timezone
    from backpost import live

    base = 1763280000.2
    clock = [base]
    ledger_clock = [base]
    monkeypatch.setattr(live.time, "time", lambda: clock[0])
    monkeypatch.setattr(live, "_ledger_now", lambda: datetime.fromtimestamp(ledger_clock[0], timezone.utc))

    def iso(epoch):
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")

    def read_row(path, guid):
        con = sqlite3.connect(path)
        try:
            return con.execute("SELECT started_at, ended_at, outcome, end_reason FROM matches WHERE match_guid = ?",
                               (guid,)).fetchone()
        finally:
            con.close()

    # 1. Start and end within the same second -> started_at NULL (never equal to ended_at)
    guid_same = "11111111111111111111111111111111"
    p_same = tmp_path / "same.db"
    c_same = live.LiveClient([support.SCRIPTED_OWNER_ID], p_same)
    for now_s, ev in support.scripted_stream(guid_same):
        c_same._handle(ev, now_s)
    assert read_row(p_same, guid_same) == (None, iso(base), "loss", None)

    # 2. Start after ended_at (clock skew / pinned end earlier than live wall time) -> started_at NULL
    guid_after = "22222222222222222222222222222222"
    p_after = tmp_path / "after.db"
    clock[0], ledger_clock[0] = base + 120.0, base + 60.0
    c_after = live.LiveClient([support.SCRIPTED_OWNER_ID], p_after)
    for now_s, ev in support.scripted_stream(guid_after):
        c_after._handle(ev, now_s)
    assert read_row(p_after, guid_after) == (None, iso(base + 60.0), "loss", None)

    # 3. Unknown start (LiveState fed without wall_s) -> started_at NULL
    guid_none = "33333333333333333333333333333333"
    p_none = tmp_path / "none.db"
    ledger_clock[0] = base + 90.0
    c_none = live.LiveClient([support.SCRIPTED_OWNER_ID], p_none)
    for now_s, ev in support.scripted_stream(guid_none):
        c_none.state.feed(ev, now_s)
    c_none._ledger()
    assert read_row(p_none, guid_none) == (None, iso(base + 90.0), "loss", None)

    # 4. Normal row with no start replaces a stored lost row through the live path -> stored started_at is kept
    guid_rep = "44444444444444444444444444444444"
    p_rep = tmp_path / "replace.db"
    events = support.scripted_stream(guid_rep)
    first = live.LiveClient([support.SCRIPTED_OWNER_ID], p_rep)
    first.rl_running = lambda: False
    for now_s, ev in events[:-1]:
        clock[0] = ledger_clock[0] = base + now_s
        first._handle(ev, now_s)
    first.link_down()
    assert read_row(p_rep, guid_rep)[0] == iso(base) and read_row(p_rep, guid_rep)[3] == "game_exited"
    # A later engine sees only the final update + MatchEnded in the same second (brings started_at=None)
    clock[0] = ledger_clock[0] = base + 400.0
    second = live.LiveClient([support.SCRIPTED_OWNER_ID], p_rep)
    last_update = [item for item in events[:-1] if item[1]["Event"] == "UpdateState"][-1]
    second._handle(last_update[1], 1.0)
    second._handle(events[-1][1], 1.5)
    assert read_row(p_rep, guid_rep) == (iso(base), iso(base + 400.0), "loss", None)


# One engine run: a match, Free Play (with and without a MatchGuid), a second match lost to a third: each row's
# started_at is its own first event's time and the second of its first stored live_events row, never an earlier
# match's or Free Play's time.
def test_each_match_of_one_run_starts_at_its_own_first_event(tmp_path, monkeypatch, support):
    import sqlite3
    from datetime import datetime, timezone
    from backpost import live

    base = 1763280000.6
    clock = [base]
    monkeypatch.setattr(live.time, "time", lambda: clock[0])
    monkeypatch.setattr(live, "_ledger_now", lambda: datetime.fromtimestamp(clock[0], timezone.utc))
    path = tmp_path / "run.db"
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], path)
    client.rl_running = lambda: True

    def feed(offset, events):
        for now_s, ev in events:
            clock[0] = base + offset + now_s
            client._handle(ev, offset + now_s)

    def free_play(guid):
        return {"Event": "UpdateState", "Data": {"MatchGuid": guid, "Players": [dict(support.SCRIPTED_OWNER)],
                                                 "Game": {"PlaylistId": live.FREEPLAY_PLAYLIST, "Teams": []}}}

    first, second, third = "A" * 32, "B" * 32, "C" * 32
    feed(0.0, support.scripted_stream(first))
    feed(100.0, [(float(t), free_play("")) for t in range(5)] + [(10.0, free_play("F" * 32))])
    feed(400.0, support.scripted_stream(second)[:-1])
    feed(900.0, support.scripted_stream(third))
    con = sqlite3.connect(path)
    try:
        rows = {guid: (started, reason, received) for guid, started, reason, received in con.execute(
            "SELECT m.match_guid, m.started_at, m.end_reason, (SELECT MIN(received_at) FROM live_events e "
            "WHERE e.match_guid = m.match_guid) FROM matches m")}
    finally:
        con.close()

    def iso(epoch):
        return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")

    assert {guid: row[:2] for guid, row in rows.items()} == {
        first: (iso(base), None), second: (iso(base + 400.0), "superseded"), third: (iso(base + 900.0), None)}, rows
    assert all(started == iso(received) for started, _, received in rows.values()), rows
