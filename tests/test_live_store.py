"""Tests of the live moments and their store."""
import re
import pytest


# --- live moments and store (was test_live_moments_and_store.py) ---
# Covers backpost app, config, db, debrief_ui, live, matches, overlay, playback, rank_benchmarks, report; moved from test_live.py:3667-4222, test_live.py:4225-4465.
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
    assert report([goal], 1, 2)["goals_live"] == [goal]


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
    # the ticks never block: one single try (the later ticks are inside FLUSH_GAP_S) and no backoff sleep
    assert (len(tries), sleeps) == (1, [])
    client._try_write = real_try
    blocker.execute("COMMIT")
    client._handle(None, 101.5)  # the 1 s recv timeout tick flushes the queue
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
    last = ("moments", ("GBAD", "demo_taken", 100.2, 120.0, "{}"))
    if fault in ("object", "text"):  # live_stats takes the attacker Name and the player name as they come
        car = dict.fromkeys(live_stats.COLUMNS["live_cars"], 0)
        car.update(match_key="GBAD", received_at=100.1, player="Epic:ab", player_name="MarkerDriver",
                   attacker_name={"Name": "MarkerDriver"}, attacker_team=1)
        error = "ProgrammingError"  # an object does not bind
        if fault == "text":  # a name that does not encode as UTF-8 (a lone surrogate) does not bind either
            car.update(player_name="Marker\ud800Driver", attacker_name=None)
            error = "UnicodeEncodeError"
        bad = ("live_stats", ({"live_cars": [tuple(car.values())]},))
    else:  # a database error that is not a lock, raised by one row's insert after the first row ran
        real = db.insert_moment

        def insert_moment(con, guid, kind, *rest):
            if kind == "demo_given":
                raise sqlite3.DatabaseError("database disk image is malformed")
            real(con, guid, kind, *rest)
        monkeypatch.setattr(db, "insert_moment", insert_moment)
        bad = ("moments", ("GBAD", "demo_given", 100.1, 120.0, json.dumps({"other": "MarkerDriver"})))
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
    tick(101.6)  # FLUSH_GAP_S later: the next flush writes the other rows
    assert client._pending == [] and escaped == [], (client._pending, escaped)
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT COUNT(*) FROM live_events WHERE match_guid = 'GBAD'").fetchone()[0] == 1
        assert check.execute("SELECT kind FROM moments WHERE match_guid = 'GBAD'").fetchall() == [("demo_taken",)]
        assert check.execute("SELECT COUNT(*) FROM live_cars").fetchone()[0] == 0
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
            ("moments", ("GDISK", "demo_given", 100.1, 120.0, "{}")),
            ("moments", ("GDISK", "demo_taken", 100.2, 120.0, "{}"))]
    failing = [True]
    if fault == "disk":  # raised by the last row's insert, after the first two rows ran
        real = db.insert_moment

        def insert_moment(con, guid, kind, *rest):
            if failing[0] and kind == "demo_taken":
                raise sqlite3.OperationalError("disk I/O error")
            real(con, guid, kind, *rest)
        monkeypatch.setattr(db, "insert_moment", insert_moment)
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
    client._handle(None, 101.6)  # FLUSH_GAP_S later: the fault has passed, the next flush writes every row
    assert client._pending == []
    check = sqlite3.connect(path)
    try:
        assert check.execute("SELECT COUNT(*) FROM live_events WHERE match_guid = 'GDISK'").fetchone()[0] == 1
        assert check.execute("SELECT kind FROM moments WHERE match_guid = 'GDISK' ORDER BY received_at").fetchall() \
            == [("demo_given",), ("demo_taken",)]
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


# Queue overflow drops live_events rows before moment rows.
def test_queue_overflow_keeps_moments(tmp_path, monkeypatch, capsys, support):
    """Beyond WRITE_QUEUE_MAX the oldest live_events rows go first and a queued moment row stays;
        with only moment rows left the oldest moment goes and one extra line names its kind."""
    from backpost import db, live, report
    from backpost import live
    monkeypatch.setattr(live, "WRITE_QUEUE_MAX", 5)
    client = live.LiveClient([support.SCRIPTED_OWNER_ID], tmp_path / "backpost.db")
    moment = ("moments", ("G-Q", "possession_run", 1.0, 120.0, "{}"))
    capsys.readouterr()
    client._queue(moment)
    for i in range(6):
        client._queue(("live_events", ("G-Q", 2.0 + i, "StatfeedEvent", "{}", "stats_api")))
    out = capsys.readouterr().out
    assert len(client._pending) == 5, client._pending
    assert moment in client._pending, client._pending
    kept = [r[1][1] for r in client._pending if r[0] == "live_events"]
    assert kept == [4.0, 5.0, 6.0, 7.0], kept  # the 2 oldest live_events rows are gone, order kept
    assert "live: write queue full, 1 oldest row(s) dropped" in out, out
    assert "moment" not in out, out

    client._pending = []
    client._queue(("moments", ("G-Q", "possession_run", 10.0, 100.0, "{}")))
    for i in range(5):
        client._queue(("moments", ("G-Q", "demo_taken", 11.0 + i, 90.0 - i, "{}")))
    out = capsys.readouterr().out
    assert len(client._pending) == 5, client._pending
    assert [r[1][1] for r in client._pending] == ["demo_taken"] * 5, client._pending
    assert "live: write queue full, 1 oldest row(s) dropped" in out, out
    assert out.count("live: write queue full, dropped a possession_run moment") == 1, out
    assert "dropped a demo_taken moment" not in out, out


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
