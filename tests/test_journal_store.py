"""The journal's store and engine side. Schema step 12 (new tables only), the entry (mood, substances, sleep;
each pick saved at once; "None" exclusive), the user's list of names, the day marks (Rocket League day, start prompt,
last reminder), the day turn at local midnight, the app calls (JournalApi) and the engine hooks (the Rocket League
check, the counted ranked match end, the live client's match-end hooks). Every database is a fixture in tmp_path.
An old calendar-day row no longer counts as a session's entry; the tracker works on the open session."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone, tzinfo
from types import SimpleNamespace

import pytest

from backpost import app_engine, brand, db, journal, live, overlay, watcher

DAY = datetime(2026, 11, 27, 18, 0).astimezone()  # a local evening
RANKED = {"playlist_id": 11}  # 2v2: a ranked match end queues the last reminder


def _open_session(path, start=None) -> str:
    """An open rl_sessions row (Rocket League runs), started an hour before DAY unless `start` is given."""
    con = journal.open_write(path)
    try:
        cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                          ((start or DAY - timedelta(hours=1)).isoformat(timespec="seconds"),))
        con.commit()
        return journal.session_key(cur.lastrowid)
    finally:
        con.close()


def _at(path, version: int) -> None:
    """A database file at `version`: the steps 1..version applied as migrate() does, no backup."""
    raw = sqlite3.connect(path)
    for step in db.MIGRATIONS[:version]:
        raw.execute("BEGIN IMMEDIATE")
        step.apply(raw, db.MigrationContext(""))
        raw.execute(f"PRAGMA user_version = {step.version}")
        raw.commit()
    raw.close()


def _counts(con) -> dict:
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {t: con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}


@pytest.fixture
def path(tmp_path):
    p = tmp_path / brand.DB_NAME
    db.connect(p, backup_dir=tmp_path / "bk").close()
    return p


@pytest.fixture
def con(path):
    c = journal.open_write(path)
    yield c
    c.close()


# ---------------------------------------------------------------- schema step 12

def test_step_12_adds_the_journal_tables_and_changes_no_row(tmp_path, capsys):
    path = tmp_path / brand.DB_NAME
    _at(path, 11)
    raw = sqlite3.connect(path)
    raw.execute("INSERT INTO mmr (playlist, value, entered_at, source) VALUES (11, 1000, '2026-11-01T10:00:00+00:00', "
                "'psynet')")
    raw.execute("INSERT INTO meta (key, value) VALUES ('k', 'v')")
    raw.commit()
    before = _counts(raw)
    rows_before = {t: raw.execute(f'SELECT * FROM "{t}"').fetchall() for t in before}
    raw.close()
    con = db.connect(path, backup_dir=tmp_path / "bk")
    try:
        assert db.MIGRATIONS[11].version == 12 and db.MIGRATIONS[11].name == "journal"
        assert db.MIGRATIONS[12].version == 13 and db.MIGRATIONS[12].name == "journal session"
        assert db.schema_version(con) == db.SCHEMA_VERSION
        after = _counts(con)
        assert {t: after[t] for t in before} == before, "step 12 changed a row of an existing table"
        assert {t: con.execute(f'SELECT * FROM "{t}"').fetchall() for t in before} == rows_before
        assert set(after) - set(before) == {"journal_days", "journal_names", "journal_day_names", "journal_marks"}
        assert [n["name"] for n in journal.names(con)] == list(db.JOURNAL_START_NAMES)
    finally:
        con.close()
    assert [f.name.rsplit("-", 2)[0] for f in (tmp_path / "bk").iterdir()] == [
        f"pre-schema-v11-v{db.SCHEMA_VERSION}"]


def test_step_13_migrates_old_v12_database_and_keeps_all_day_entries_readable(tmp_path):
    """Migration test: build an old v12 schema database in a temp file, seed old calendar-day entries, migrate to
    v13, verify no table dropped, no row deleted, idempotent, and old entries stay readable as that day's sessions."""
    path = tmp_path / "old_v12.db"
    _at(path, 12)
    raw = sqlite3.connect(path)
    cols_before = {r[1] for r in raw.execute("PRAGMA table_info(journal_days)")}
    assert "session_key" not in cols_before
    caffeine_id = raw.execute("SELECT id FROM journal_names WHERE name = 'Caffeine'").fetchone()[0]
    raw.execute("INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at) "
                "VALUES ('2026-11-20', 4, 15, 1, '2026-11-20T18:00:00+00:00')")
    raw.execute("INSERT INTO journal_day_names (day, name_id) VALUES ('2026-11-20', ?)", (caffeine_id,))
    raw.execute("INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at) "
                "VALUES ('2026-11-21', 2, NULL, NULL, '2026-11-21T18:00:00+00:00')")
    raw.execute("INSERT INTO rl_sessions (started_at, ended_at, state) "
                "VALUES ('2026-11-20T12:00:00+00:00', '2026-11-20T14:00:00+00:00', 'ready')")
    sid = raw.execute("SELECT last_insert_rowid()").fetchone()[0]
    raw.commit()
    tables_before = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    raw.close()

    con = db.connect(path, backup_dir=tmp_path / "bk")
    try:
        assert db.schema_version(con) == db.SCHEMA_VERSION
        tables_after = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert tables_before <= tables_after, "no table dropped"
        assert "session_key" in {r[1] for r in con.execute("PRAGMA table_info(journal_days)")}
        assert con.execute("SELECT COUNT(*) FROM journal_days").fetchone()[0] == 2
        assert con.execute("SELECT session_key FROM journal_days WHERE day = '2026-11-20'").fetchone()[0] is None
        # Old day entry readable directly; it is no longer the entry of that day's play session
        old = journal.entry(con, "2026-11-20")
        as_session = journal.entry(con, journal.session_key(sid))
        assert (old["complete"], old["mood"], old["sleep"], old["substances"]) == (True, 4, 7.5, [caffeine_id])
        assert (as_session["mood"], as_session["sleep"], as_session["substances"], as_session["complete"]) == (
            None, None, None, False)
        partial = journal.entry(con, "2026-11-21")
        assert partial["mood"] == 2 and partial["complete"] is False and partial["words"] == "1 of 3 recorded"
        # Idempotent: running step 13 again keeps all rows and raises nothing
        db._step_journal_session(con, db.MigrationContext(str(path)))
        assert con.execute("SELECT COUNT(*) FROM journal_days").fetchone()[0] == 2
    finally:
        con.close()


def test_step_12_on_a_fresh_database_and_again_is_safe(tmp_path):
    path = tmp_path / brand.DB_NAME
    con = db.connect(path)
    try:
        assert journal.has_tables(con)
        journal.add_name(con, "Tea")
        con.commit()
        db._step_journal(con, db.MigrationContext(str(path)))  # a second run: IF NOT EXISTS, the list kept
        assert [n["name"] for n in journal.names(con)] == [*db.JOURNAL_START_NAMES, "Tea"]
    finally:
        con.close()


# ---------------------------------------------------------------- no migration from the app

def test_a_write_never_migrates_and_never_creates_a_file(tmp_path):
    old = tmp_path / "old.db"
    _at(old, 11)
    with pytest.raises(journal.Unavailable):
        journal.open_write(old)
    raw = sqlite3.connect(old)
    assert db.schema_version(raw) == 11 and not journal.has_tables(raw)
    raw.close()
    with pytest.raises(journal.Unavailable):
        journal.open_write(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()
    with pytest.raises(journal.Unavailable):
        journal.open_read(old)


# ---------------------------------------------------------------- the entry

def test_each_pick_is_saved_at_once_and_the_state_words_follow(con):
    day = "2026-11-27"
    e = journal.entry(con, day)
    assert (e["state"], e["words"], e["recorded"], e["complete"], e["incomplete"]) == (
        "empty", "0 of 3 recorded", 0, False, True)
    assert e["note"] == journal.INCOMPLETE_NOTE
    e1 = journal.save(con, day, "mood", 4)
    assert e1["words"] == "1 of 3 recorded" and e1["incomplete"] is True and e1["note"] == journal.INCOMPLETE_NOTE
    e2 = journal.save(con, day, "sleep", 7.5)
    assert e2["words"] == "2 of 3 recorded" and e2["incomplete"] is True and e2["note"] == journal.INCOMPLETE_NOTE
    # With reminders off: no incomplete state or note shown
    off = journal.entry(con, day, reminders=False)
    assert off["incomplete"] is False and off["note"] is None and off["words"] == ""
    e3 = journal.save(con, day, "substances", ["none"])
    assert (e3["state"], e3["words"], e3["mood"], e3["sleep"], e3["substances"], e3["complete"], e3["incomplete"],
            e3["note"]) == ("recorded", "Recorded", 4, 7.5, ["none"], True, False, None)


def test_none_is_exclusive_and_differs_from_not_recorded(con):
    day = "2026-11-27"
    caffeine, weed = (n["id"] for n in journal.names(con) if n["name"] in ("Caffeine", "Medication"))
    assert journal.save(con, day, "substances", [weed, caffeine])["substances"] == [caffeine, weed]  # list order
    assert journal.save(con, day, "substances", ["none"])["substances"] == ["none"], "None clears the others"
    with pytest.raises(journal.JournalError) as err:
        journal.save(con, day, "substances", ["none", caffeine])
    assert err.value.code == "bad_value"
    assert journal.save(con, day, "substances", [caffeine])["substances"] == [caffeine], "a pick clears None"
    e = journal.save(con, day, "substances", [])  # the last chip pressed again: not recorded, not "None"
    assert e["substances"] is None and e["state"] == "empty" and journal.entry(con, day)["state"] == "empty"


def test_a_second_press_removes_the_pick_and_an_empty_entry_is_no_entry(con):
    day = "2026-11-27"
    journal.save(con, day, "mood", 2)
    journal.save(con, day, "sleep", 6)
    assert journal.save(con, day, "mood", None)["mood"] is None and journal.entry(con, day)["state"] != "empty"
    assert journal.save(con, day, "sleep", None)["state"] == "empty"
    assert con.execute("SELECT COUNT(*) FROM journal_days").fetchone()[0] == 0


@pytest.mark.parametrize("field, value", [("mood", 0), ("mood", 6), ("mood", 2.5), ("mood", True), ("sleep", -0.5),
                                          ("sleep", 16.5), ("sleep", 7.25), ("sleep", "7"), ("substances", [999]),
                                          ("substances", "caffeine"), ("weather", 1)])
def test_a_bad_value_is_refused_and_nothing_is_stored(con, field, value):
    with pytest.raises(journal.JournalError):
        journal.save(con, "2026-11-27", field, value)
    assert journal.entry(con, "2026-11-27")["state"] == "empty"


def test_sleep_runs_from_0_to_16_in_half_hours(con):
    for hours in (0, 0.5, 7, 16):
        assert journal.save(con, "2026-11-27", "sleep", hours)["sleep"] == hours


# ---------------------------------------------------------------- the names

def test_names_add_rename_remove_and_their_limits(con):
    added = journal.add_name(con, "  Energy   drink ")
    assert added["name"] == "Energy drink" and journal.names(con)[-1] == added
    for bad, code in (("", "name_length"), ("x" * 41, "name_length"), ("caffeine", "name_taken"),
                      ("NONE", "name_taken")):
        with pytest.raises(journal.JournalError) as err:
            journal.add_name(con, bad)
        assert err.value.code == code
    assert journal.add_name(con, "x" * 40)["name"] == "x" * 40
    while len(journal.names(con)) < journal.NAMES_MAX:
        journal.add_name(con, f"n{len(journal.names(con))}")
    with pytest.raises(journal.JournalError) as err:
        journal.add_name(con, "one more")
    assert err.value.code == "names_full" and err.value.text == journal.NAMES_FULL
    weed = next(n["id"] for n in journal.names(con) if n["name"] == "Medication")
    with pytest.raises(journal.JournalError) as err:
        journal.rename_name(con, weed, "Caffeine")
    assert err.value.text == journal.NAME_TAKEN
    assert journal.rename_name(con, weed, "medication")["id"] == weed, "a new case of the same name is no double"


def test_a_renamed_name_keeps_its_days_and_a_removed_one_leaves_the_list_only(con):
    weed = next(n["id"] for n in journal.names(con) if n["name"] == "Medication")
    journal.save(con, "2026-11-20", "substances", [weed])
    journal.rename_name(con, weed, "Supplement")
    assert journal.entry(con, "2026-11-20")["substances"] == [weed]
    journal.remove_name(con, weed)
    assert weed not in [n["id"] for n in journal.names(con)]
    assert {"id": weed, "name": "Supplement", "removed": True} in journal.names(con, removed=True)
    assert journal.entry(con, "2026-11-20")["substances"] == [weed], "its recorded day stays"
    journal.add_name(con, "Medication")  # the old name is free again


def test_a_save_that_names_a_name_removed_since_the_form_opened_is_stored(con):
    """No refusal and no lost entry. The removed name stays on the entry (hidden from the
    picker) and counts in the stats as its own group under its last name (test_journal_stats)."""
    caffeine, weed = (n["id"] for n in journal.names(con) if n["name"] in ("Caffeine", "Medication"))
    journal.remove_name(con, weed)  # removed on Setup while the form was open
    e = journal.save(con, "2026-11-27", "substances", [caffeine, weed])
    assert e["substances"] == [caffeine, weed] and e["state"] == "partial"
    assert weed not in [n["id"] for n in journal.names(con)], "hidden from the picker"
    assert journal.save(con, "2026-11-27", "mood", 2)["substances"] == [caffeine, weed], "kept by a later save"
    with pytest.raises(journal.JournalError):
        journal.save(con, "2026-11-27", "substances", [9999])  # an id that never was in the list


def test_a_save_of_the_shown_chips_keeps_a_removed_name_on_the_entry(con):
    """The picker cannot show a removed name, so a save of the shown chips keeps it;
    only "None" (the user's own act) clears it."""
    caffeine, weed, other = (next(n["id"] for n in journal.names(con) if n["name"] == x)
                             for x in ("Caffeine", "Medication", "Other"))
    day = "2026-11-27"
    journal.save(con, day, "substances", [caffeine, weed])
    journal.remove_name(con, weed)
    assert journal.save(con, day, "substances", [other])["substances"] == [weed, other]  # list order: by position
    assert journal.save(con, day, "substances", [])["substances"] == [weed], "the last shown chip off: weed stays"
    assert journal.save(con, day, "substances", ["none"])["substances"] == ["none"]
    assert journal.save(con, "2026-11-28", "substances", [other])["substances"] == [other], "another day: nothing added"


# ---------------------------------------------------------------- the day and its marks

def test_the_day_turns_at_local_midnight():
    before = datetime(2026, 11, 27, 23, 59, 59).astimezone()
    assert journal.day_of(before) == "2026-11-27"
    assert journal.day_of(before + timedelta(seconds=1)) == "2026-11-28"


class EuropeCentral(tzinfo):
    """A fixed 2026 rule of Central Europe (no tz database on the host): CET, CEST from 29 Mar 01:00 UTC to 25 Oct
    01:00 UTC."""
    _ON = datetime(2026, 3, 29, 1, 0)
    _OFF = datetime(2026, 10, 25, 1, 0)

    def utcoffset(self, dt):
        return timedelta(hours=1) + self.dst(dt)

    def dst(self, dt):
        naive = dt.replace(tzinfo=None)  # read as standard time (the edges below are not in the test's hours)
        return timedelta(hours=1) if self._ON + timedelta(hours=1) <= naive < self._OFF + timedelta(hours=2) \
            else timedelta(0)

    def fromutc(self, dt):
        naive = dt.replace(tzinfo=None)
        summer = self._ON <= naive < self._OFF
        return (naive + timedelta(hours=2 if summer else 1)).replace(tzinfo=self)


@pytest.mark.parametrize("utc, day", [
    ((2026, 3, 28, 22, 59), "2026-03-28"),  # 23:59 CET, the evening before the spring change
    ((2026, 3, 28, 23, 0), "2026-03-29"),   # 00:00 CET: the day turns at local midnight
    ((2026, 3, 29, 21, 59), "2026-03-29"),  # 23:59 CEST: a 23-hour day is still one day
    ((2026, 3, 29, 22, 0), "2026-03-30"),   # 00:00 CEST
    ((2026, 10, 24, 21, 59), "2026-10-24"),  # 23:59 CEST, the evening before the autumn change
    ((2026, 10, 24, 22, 0), "2026-10-25"),  # 00:00 CEST
    ((2026, 10, 25, 0, 30), "2026-10-25"),  # 02:30 CEST, the first 02:30
    ((2026, 10, 25, 1, 30), "2026-10-25"),  # 02:30 CET, the second 02:30 (a 25-hour day)
    ((2026, 10, 25, 22, 59), "2026-10-25"),  # 23:59 CET
    ((2026, 10, 25, 23, 0), "2026-10-26"),  # 00:00 CET
])
def test_the_day_on_a_dst_change_day(utc, day):
    """The day is the local date with the zone rule of that instant, spring and autumn."""
    assert journal.day_of(datetime(*utc, tzinfo=timezone.utc), tz=EuropeCentral()) == day


def test_the_setup_dot_only_on_a_rocket_league_session_while_incomplete(con):
    day = "s:1"
    assert not journal.setup_dot(con, day), "no dot on a session without Rocket League"
    journal.mark(con, day, journal.MARK_RL)
    assert journal.setup_dot(con, day)
    assert not journal.setup_dot(con, day, reminders=False), "off switch hides the dot"
    journal.save(con, day, "mood", 3)
    assert journal.setup_dot(con, day), "1 of 3 is still incomplete"
    journal.save(con, day, "sleep", 7)
    assert journal.setup_dot(con, day), "2 of 3 is still incomplete"
    journal.save(con, day, "substances", ["none"])
    assert not journal.setup_dot(con, day), "3 of 3 is complete"


def test_each_prompt_is_spent_once_a_session(con):
    s1, s2 = "s:1", "s:2"
    assert journal.start_due(con, s1) and journal.popup_due(con, s1)
    assert not journal.start_due(con, s1, reminders=False) and not journal.popup_due(con, s1, reminders=False)
    assert not journal.start_due(con, s1, enabled=False) and not journal.popup_due(con, s1, enabled=False)
    assert journal.mark(con, s1, journal.MARK_START) is True and journal.mark(con, s1, journal.MARK_START) is False
    assert not journal.start_due(con, s1) and journal.popup_due(con, s1)
    assert journal.start_due(con, s2), "a new session asks again"
    journal.mark(con, "s:3", journal.MARK_POPUP)
    assert not journal.start_due(con, "s:3"), "after the last reminder nothing asks in that session"
    journal.save(con, s2, "sleep", 8)
    assert journal.start_due(con, s2), "1 of 3 is incomplete: still due"
    journal.save(con, s2, "mood", 3)
    journal.save(con, s2, "substances", ["none"])
    assert not journal.start_due(con, s2) and not journal.popup_due(con, s2)


# ---------------------------------------------------------------- the engine side (journal.Tracker)

class Clock:
    def __init__(self, when):
        self.when = when

    def __call__(self):
        return self.when


def _tracker(path, when=DAY, session=True):
    """A tracker; with `session`, an open play session (Rocket League runs) unless one is open already."""
    if session:
        con = journal.open_write(path)
        try:
            is_open = journal.current_session(con) is not None
        finally:
            con.close()
        if not is_open:
            _open_session(path, when - timedelta(hours=1))
    lines = []
    return journal.Tracker(path, clock=Clock(when), log=lines.append), lines


def test_rocket_league_start_marks_the_day_and_asks_once(path):
    t, lines = _tracker(path)
    t.rl_check(False)
    assert t.due is None, "a check that did not see the game marks nothing"
    t.rl_check(True, "unknown")
    assert t.due == "start" and lines == [journal.DUE_START_LINE]
    t.rl_check(True, "menu")
    assert lines == [journal.DUE_START_LINE], "one ask per day"
    t.spend(journal.MARK_START)  # its 10 s on screen
    assert t.due is None
    again, lines2 = _tracker(path)  # an engine restart in the same session
    again.rl_check(True, "menu")
    assert again.due is None and lines2 == []
    con = journal.open_write(path)
    assert journal.setup_dot(con, "s:1")
    con.close()


def test_a_completed_entry_drops_a_due_prompt(path):
    t, lines = _tracker(path)
    t.rl_check(True, "menu")
    assert t.due == "start"
    api = Api(path)
    assert api.journal_save("mood", 4)["ok"]
    t.rl_check(True, "menu")  # 1 of 3: still incomplete
    assert t.due == "start"
    assert api.journal_save("sleep", 7.5)["ok"]
    assert api.journal_save("substances", ["none"])["ok"]
    t.rl_check(True, "menu")  # 3 of 3: complete -> drops due prompt
    assert t.due is None and lines == [journal.DUE_START_LINE]


def test_the_tracker_waits_at_most_a_short_time_on_a_locked_database(path):
    t, _ = _tracker(path)
    holder = sqlite3.connect(path)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        import time
        began = time.monotonic()
        t.rl_check(True, "menu")
        assert time.monotonic() - began < 1.5 and t.due is None, "the overlay thread stalled on the lock"
    finally:
        holder.rollback()
        holder.close()
    t.rl_check(True, "menu")  # the next check, with the lock gone
    assert t.due == "start"


def test_entry_stays_open_across_midnight_and_closes_when_rocket_league_closes(path):
    con = journal.open_write(path)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                (DAY.isoformat(timespec="seconds"),))
    con.commit()
    s1 = journal.current_session(con)
    con.close()
    assert s1 == "s:1"
    t, lines = _tracker(path)
    t.rl_check(True, "menu")
    assert t.due == "start"
    t.spend(journal.MARK_START)
    # Midnight passes during the same Rocket League session: still s:1, no second prompt
    t.clock.when = DAY.replace(hour=23, minute=59) + timedelta(minutes=2)
    t.rl_check(True, "menu")
    assert t.due is None and lines == [journal.DUE_START_LINE]
    # Rocket League closes: s:1 ends, the current entry is the blank entry for the next session
    con = journal.open_write(path)
    con.execute("UPDATE rl_sessions SET ended_at = ?, state = 'ready' WHERE id = 1",
                (t.clock.when.isoformat(timespec="seconds"),))
    con.commit()
    assert journal.current_session(con) is None and journal.session_of(con) == journal.NEXT_KEY
    # Next Rocket League session starts: s:1 closes, s:2 opens and asks once
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                ((t.clock.when + timedelta(hours=1)).isoformat(timespec="seconds"),))
    con.commit()
    assert journal.current_session(con) == "s:2"
    con.close()
    t.rl_check(True, "menu")
    assert t.due == "start" and lines == [journal.DUE_START_LINE] * 2


def test_a_popup_still_due_when_next_session_starts_is_dropped(path):
    con = journal.open_write(path)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                (DAY.isoformat(timespec="seconds"),))
    con.commit()
    con.close()
    t, lines = _tracker(path, DAY.replace(hour=23, minute=40))
    t.match_ended(SimpleNamespace(match_guid="A", **RANKED))
    t.step("ended")
    assert t.due == "popup"
    con = journal.open_write(path)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                ((DAY + timedelta(hours=1)).isoformat(timespec="seconds"),))
    con.commit()
    con.close()
    t.rl_check(True, "menu")
    assert t.due == "start" and lines == [journal.DUE_POPUP_LINE, journal.DUE_START_LINE]


def test_the_watch_loop_marks_the_rocket_league_day_with_the_overlay_off(path, monkeypatch):
    """The Rocket League process ran today, so the Setup dot lights, also with the
    overlay off or Live stats off (no panel, no client). No prompt comes from the watch loop."""
    con = sqlite3.connect(path)
    try:
        tracker = watcher._journal_start(con, None, None)
    finally:
        con.close()
    assert tracker is not None
    tracker.clock = Clock(DAY)
    day = _open_session(path)
    opened = []
    real = tracker._open
    tracker._open = lambda p: opened.append(p) or real(p)
    monkeypatch.setattr(watcher.opener, "rl_running", lambda: False)
    monkeypatch.setattr(watcher.opener, "rl_last_unknown", lambda: True)
    watcher._journal_day(tracker)  # unknown is not "ran"
    check = journal.open_write(path)
    assert not journal.has_mark(check, day, journal.MARK_RL)
    check.close()
    monkeypatch.setattr(watcher.opener, "rl_running", lambda: True)
    monkeypatch.setattr(watcher.opener, "rl_last_unknown", lambda: False)
    for _ in range(3):
        watcher._journal_day(tracker)
    check = journal.open_write(path)
    assert journal.setup_dot(check, day) and tracker.due is None
    check.close()
    assert len(opened) == 1, "one write a session"
    watcher._journal_day(None)  # no tracker: nothing, no raise


def test_a_recorded_session_asks_nothing(path):
    day = _open_session(path)
    con = journal.open_write(path)
    journal.save(con, day, "mood", 5)
    journal.save(con, day, "sleep", 8)
    journal.save(con, day, "substances", ["none"])
    con.commit()
    con.close()
    t, lines = _tracker(path)
    t.rl_check(True, "menu")
    t.match_ended(SimpleNamespace(match_guid="A", **RANKED))
    t.step("ended")
    assert t.due is None and lines == []


def test_backpost_started_mid_match_skips_the_start_prompt_and_the_popup_takes_it(path):
    t, lines = _tracker(path)
    t.rl_check(True, "live")
    assert t.due is None
    t.match_ended(SimpleNamespace(match_guid="A", **RANKED))
    t.step("ended")
    assert t.due == "popup" and lines == [journal.DUE_POPUP_LINE]


def test_a_match_start_spends_the_start_prompt(path):
    t, _ = _tracker(path)
    t.rl_check(True, "menu")
    t.step("countdown")
    assert t.due is None
    con = journal.open_write(path)
    assert journal.has_mark(con, "s:1", journal.MARK_START)
    con.close()


def test_the_popup_comes_after_the_first_ranked_game_and_waits_one_more_game_if_unseen(path):
    t, lines = _tracker(path)
    t.match_ended(SimpleNamespace(match_guid="X", playlist_id=6))  # a casual or private match: no reminder
    t.match_ended(SimpleNamespace(match_guid="Y"))  # no playlist known: not ranked
    t.step("ended")
    assert t.due is None
    t.match_ended(SimpleNamespace(match_guid="A", **RANKED))
    t.step("ended")
    assert t.due == "popup"
    t.step("countdown")  # the user queued again before it had its 5 s
    assert t.due is None
    t.match_ended(SimpleNamespace(match_guid="B", **RANKED))
    t.step("ended")
    assert t.due == "popup", "not spent: it comes after the next ranked game"
    t.spend(journal.MARK_POPUP)  # its 5 s on screen
    t.match_ended(SimpleNamespace(match_guid="C", **RANKED))
    t.step("ended")
    assert t.due is None and lines == [journal.DUE_POPUP_LINE] * 2, "no third ask"


def test_the_chord_and_the_form_flag_are_gone():
    t = journal.Tracker("unused.db")
    assert not hasattr(t, "chord") and not hasattr(t, "form_wanted")
    assert not hasattr(journal, "CHORD_LINE") and not hasattr(journal, "FORM_PHASES")


def test_a_database_fault_gives_no_prompt_and_never_raises(tmp_path):
    old = tmp_path / "old.db"
    _at(old, 11)
    t, lines = _tracker(old, session=False)
    t.rl_check(True, "menu")
    t.match_ended(SimpleNamespace(match_guid="A", **RANKED))
    t.step("ended")
    t.spend(journal.MARK_START)
    assert t.due is None and lines == []


# ---------------------------------------------------------------- the engine hooks

def test_counted_match_is_the_replay_notices_rule():
    base = dict(match_guid="A", owner_team=0, abandoned=False, ended_early=False, player_count=4, playlist_id=11)
    assert watcher.counted_match(SimpleNamespace(**base))
    for change in ({"match_guid": ""}, {"owner_team": None}, {"abandoned": True}, {"no_contest": True},
                   {"player_count": 1}, {"playlist_id": 6}, {"playlist_id": 9}):
        assert not watcher.counted_match(SimpleNamespace(**{**base, **change})), change
    assert watcher.counted_match(SimpleNamespace(**{**base, "abandoned": True, "ended_early": True}))


def test_watch_start_wires_the_tracker_and_counts_only_counted_ranked_matches(path):
    _open_session(path)
    panel = SimpleNamespace(journal=None)
    client = SimpleNamespace(match_end_hooks=[])
    con = sqlite3.connect(path)
    try:
        tracker = watcher._journal_start(con, panel, client)
    finally:
        con.close()
    assert panel.journal is tracker and len(client.match_end_hooks) == 1
    assert watcher._journal_start(None, None, client) is None
    tracker.clock = Clock(DAY)
    client.match_end_hooks[0](SimpleNamespace(match_guid="A", owner_team=0, player_count=4, playlist_id=9))
    tracker.step("ended")
    assert tracker.due is None, "a training playlist is no counted game"
    client.match_end_hooks[0](SimpleNamespace(match_guid="C", owner_team=0, player_count=4, playlist_id=1))
    tracker.step("ended")
    assert tracker.due is None, "a casual match is no ranked game"
    client.match_end_hooks[0](SimpleNamespace(match_guid="B", owner_team=0, player_count=4, playlist_id=11))
    tracker.step("ended")
    assert tracker.due == "popup"


def test_watch_start_hooks_always_and_the_tracker_follows_the_settings_without_a_restart(path, tmp_path):
    """The match end is hooked also with reminders or the Journal off at start; the tracker reads
    journal_enabled and journal_reminders from config.yaml on each check."""
    _open_session(path)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("player_ids: [x]\njournal_reminders: false\n", encoding="utf-8")
    panel = SimpleNamespace(journal=None)
    client = SimpleNamespace(match_end_hooks=[])
    con = sqlite3.connect(path)
    try:
        tracker = watcher._journal_start(con, panel, client, cfg=SimpleNamespace(journal_reminders=False),
                                         config_path=cfg_file)
    finally:
        con.close()
    assert panel.journal is tracker and len(client.match_end_hooks) == 1
    tracker.clock = Clock(DAY)
    tracker.rl_check(True, "menu")
    client.match_end_hooks[0](SimpleNamespace(match_guid="C", owner_team=0, player_count=4, playlist_id=11))
    tracker.step("ended")
    assert tracker.due is None, "reminders off"
    cfg_file.write_text("player_ids: [x]\njournal_reminders: true\n# turned on\n", encoding="utf-8")
    tracker.rl_check(True, "menu")
    assert tracker.due == "start", "reminders on again, no restart"
    cfg_file.write_text("player_ids: [x]\njournal_enabled: false\n", encoding="utf-8")
    tracker.rl_check(True, "menu")
    assert tracker.due is None and not tracker.is_enabled()


def test_the_live_client_runs_every_match_end_hook_and_one_fault_stops_none(tmp_path):
    from conftest import DEMO_HEX, DEMO_ID
    client = live.LiveClient([DEMO_ID], tmp_path / "live.db")
    seen = []
    client.on_match_end = lambda st: seen.append(("notice", st.match_guid))

    def boom(st):
        raise RuntimeError("journal down")
    client.match_end_hooks += [boom, lambda st: seen.append(("journal", st.match_guid))]
    owner = {"Name": "me", "PrimaryId": f"Epic|{DEMO_HEX}|0", "TeamNum": 0}
    players = [owner] + [{"Name": f"p{i}", "PrimaryId": f"Steam|{i}|0", "TeamNum": i % 2} for i in range(1, 4)]
    update = {"Event": "UpdateState", "Data": {"MatchGuid": "AAAA", "Players": players, "Game": {
        "Teams": [{"TeamNum": 0, "Score": 1}, {"TeamNum": 1, "Score": 0}], "PlaylistId": 11, "TimeSeconds": 0,
        "bOvertime": False, "bHasWinner": True}}}
    for t, ev in enumerate([update, {"Event": "MatchEnded", "Data": {"MatchGuid": "AAAA", "WinnerTeamNum": 0}}]):
        client._handle(ev, 100.0 + t)
    assert seen == [("notice", "AAAA"), ("journal", "AAAA")]


def test_the_rocket_league_check_feeds_the_tracker(monkeypatch, tmp_path):
    ov = overlay.Overlay(reports_dir=str(tmp_path / "reports"))
    calls = []
    ov.journal = SimpleNamespace(rl_check=lambda up, phase: calls.append((up, phase)), step=lambda phase: None)
    ov.phase_fn = lambda: "menu"
    monkeypatch.setattr(overlay.opener, "rl_running", lambda: True)
    monkeypatch.setattr(overlay.opener, "rl_last_unknown", lambda: False)
    ov._check_rl_closed()
    monkeypatch.setattr(overlay.opener, "rl_running", lambda: False)
    monkeypatch.setattr(overlay.opener, "rl_last_unknown", lambda: True)  # unknown: running for the hotkeys, not here
    ov._rl_check_at = 0.0
    ov._check_rl_closed()

    def broken():
        raise OSError("snapshot failed")
    monkeypatch.setattr(overlay.opener, "rl_running", broken)
    ov._rl_check_at = 0.0
    ov._check_rl_closed()
    assert calls == [(True, "menu"), (False, "menu"), (False, "menu")]
    ov.journal = SimpleNamespace(rl_check=broken, step=lambda phase: None)  # a raising tracker never stops the check
    ov._rl_check_at = 0.0
    ov._check_rl_closed()


# ---------------------------------------------------------------- the app calls (app_engine.JournalApi)

class Api(app_engine.JournalApi):
    def __init__(self, path):
        self.path = path
        self._journal_now = Clock(DAY)

    def _db_path(self):
        return str(self.path)


def test_the_app_reads_and_saves_today(path):
    """With Rocket League closed the app reads and saves the blank entry for the next session (NEXT_KEY); a session
    that starts in the same app run reads it as its own."""
    api = Api(path)
    today = api.journal_today()
    assert today["ok"] and today["enabled"] is True and today["entry"]["state"] == "empty" and today["dot"] is False
    assert today["moods"] == ["Very low", "Low", "OK", "Good", "Very good"]
    assert [n["name"] for n in today["names"]] == list(db.JOURNAL_START_NAMES) and today["last_sleep"] is None
    reply = api.journal_save("sleep", 6.5)
    assert reply["ok"] and reply["entry"]["sleep"] == 6.5 and reply["entry"]["day"] == journal.NEXT_KEY
    key = _open_session(path, DAY + timedelta(hours=1))
    entry = api.journal_today()["entry"]
    assert entry["day"] == key and entry["sleep"] == 6.5


def test_the_bridge_api_answers_the_journal_calls(path, tmp_path):
    """app.Api (the page's bridge) holds the journal calls; the clock is private (not on the bridge)."""
    from backpost import app
    bridge = app.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    assert bridge._db_path() == str(path.resolve())
    offered = {n for n in dir(app.Api) if not n.startswith("_") and callable(getattr(app.Api, n))}
    assert {"journal_today", "journal_save", "journal_add_name", "journal_rename_name", "journal_remove_name",
            "journal_stats"} <= offered
    bridge._journal_now = Clock(DAY)
    assert bridge.journal_save("mood", 2)["entry"]["mood"] == 2
    assert bridge.journal_today()["entry"]["words"] == "1 of 3 recorded"


def test_the_app_refuses_in_place_and_keeps_the_stored_entry(path):
    api = Api(path)
    api.journal_save("mood", 3)
    reply = api.journal_save("mood", 9)
    assert reply["ok"] is False and reply["entry"]["mood"] == 3
    assert api.journal_add_name("Caffeine") == {"ok": False, "code": "name_taken", "message": journal.NAME_TAKEN,
                                                 "names": api.journal_today()["names"]}
    added = api.journal_add_name("Tea")
    tea = added["names"][-1]
    assert added["ok"] and tea["name"] == "Tea"
    assert api.journal_rename_name(tea["id"], "Green tea")["names"][-1] == {"id": tea["id"], "name": "Green tea"}
    assert tea["id"] not in [n["id"] for n in api.journal_remove_name(tea["id"])["names"]]


def test_the_app_on_an_old_or_missing_database_shows_the_faults(tmp_path):
    old = tmp_path / brand.DB_NAME
    _at(old, 11)
    api = Api(old)
    assert api.journal_today() == {"ok": False, "code": "read", "message": journal.READ_FAULT}
    reply = api.journal_save("mood", 3)
    assert reply["ok"] is False and reply["message"] == journal.SAVE_FAULT and reply["entry"] is None
    raw = sqlite3.connect(old)
    assert db.schema_version(raw) == 11, "the app never migrates"
    raw.close()
    assert Api(tmp_path / "none.db").journal_save("mood", 3)["message"] == journal.SAVE_FAULT
    assert not (tmp_path / "none.db").exists()


# ---------------------------------------------------------------- the fix round

def _run(con, start: datetime, end: datetime | None = None) -> str:
    cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                      (start.isoformat(timespec="seconds"), None if end is None else end.isoformat(timespec="seconds"),
                       "playing" if end is None else "ready"))
    return journal.session_key(cur.lastrowid)


def _marks(path) -> set:
    raw = sqlite3.connect(path)
    try:
        return set(raw.execute("SELECT day, mark FROM journal_marks").fetchall())
    finally:
        raw.close()


def test_a_check_before_the_new_session_row_spends_nothing_on_the_ended_session(path):
    """Rocket League is up but the new rl_sessions row is not in yet (the newest one has ended). The overlay
    check, a spend and the watch loop mark nothing on the ended session and no prompt is keyed to it; once the new
    row is in, the prompt, its spend and the marks land on the new session."""
    con = journal.open_write(path)
    s1 = _run(con, DAY - timedelta(hours=3), DAY - timedelta(hours=1))
    con.commit()
    con.close()
    t, lines = _tracker(path, session=False)
    t.rl_check(True, "menu")
    t.rl_check(True, "live")
    t.spend(journal.MARK_START)
    t.mark_day(True)
    assert t.due is None and lines == []
    assert not {m for m in _marks(path) if m[0] == s1}, "a mark was spent on the ended session"
    con = journal.open_write(path)
    s2 = _run(con, DAY)
    con.commit()
    con.close()
    t.rl_check(True, "menu")
    t.mark_day(True)
    assert t.due == "start" and lines == [journal.DUE_START_LINE]
    t.spend(journal.MARK_START)
    assert t.due is None
    assert _marks(path) == {(s2, journal.MARK_RL), (s2, journal.MARK_START)}


def test_a_spend_with_nothing_due_never_lands_on_an_earlier_session(path):
    """The key of an earlier prompt is used only while that prompt is due."""
    con = journal.open_write(path)
    _run(con, DAY - timedelta(hours=3))
    con.commit()
    con.close()
    t, _ = _tracker(path)
    t.rl_check(True, "menu")
    t.spend(journal.MARK_START)
    con = journal.open_write(path)
    con.execute("UPDATE rl_sessions SET ended_at = ?, state = 'ready' WHERE id = 1",
                ((DAY - timedelta(hours=1)).isoformat(timespec="seconds"),))
    s2 = _run(con, DAY)
    con.commit()
    con.close()
    t.spend(journal.MARK_START)
    t.spend(journal.MARK_POPUP)
    assert (s2, journal.MARK_START) in _marks(path) and (s2, journal.MARK_POPUP) in _marks(path)
    assert ("s:1", journal.MARK_POPUP) not in _marks(path)


def _legacy_day(con, day: str, mood=4, half=15, subs=None) -> None:
    con.execute("INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at) VALUES (?, ?, ?, ?, ?)",
                (day, mood, half, None if subs is None else (1 if subs else 0), f"{day}T18:00:00+00:00"))
    for nid in subs or []:
        con.execute("INSERT INTO journal_day_names (day, name_id) VALUES (?, ?)", (day, nid))


def test_a_cleared_session_entry_stays_empty_and_the_old_day_row_stays(con):
    """An old day entry is not the session's entry; clearing every field of the session leaves it
    empty (an empty row keeps the stats off the old entry); the old day row is kept."""
    start = datetime(2026, 11, 20, 18, 0).astimezone()
    key = _run(con, start)
    _legacy_day(con, "2026-11-20", mood=4, half=15, subs=[])
    assert journal.entry(con, key)["recorded"] == 0
    journal.save(con, key, "mood", 3)
    journal.save(con, key, "mood", None)
    journal.save(con, key, "sleep", None)
    e = journal.save(con, key, "substances", [])
    assert e["recorded"] == 0 and e["state"] == "empty" and e["mood"] is None and e["sleep"] is None
    assert journal.entry(con, key)["recorded"] == 0 and journal.entry(con, key)["state"] == "empty"
    assert con.execute("SELECT mood, sleep_half, substances FROM journal_days WHERE day = '2026-11-20'").fetchone() \
        == (4, 15, 0), "the old day row was changed"
    assert journal.entry(con, "2026-11-20")["complete"]
    assert con.execute("SELECT mood, sleep_half, substances FROM journal_days WHERE day = ?", (key,)).fetchone() \
        == (None, None, None)


def test_a_cleared_session_entry_without_an_old_day_row_leaves_no_row(con):
    start = datetime(2026, 11, 20, 18, 0).astimezone()
    key = _run(con, start, start + timedelta(hours=2))
    journal.save(con, key, "mood", 3)
    journal.save(con, key, "mood", None)
    assert journal.entry(con, key)["state"] == "empty"
    assert con.execute("SELECT COUNT(*) FROM journal_days").fetchone()[0] == 0


def test_an_old_day_entry_with_names_stays_out_of_the_session_row(con):
    """A session never inherits an old day entry, so a save on the session holds only its own picks; the
    old day row and its names stay unchanged."""
    by_name = {n["name"]: n["id"] for n in journal.names(con)}
    caffeine, weed = by_name["Caffeine"], by_name["Medication"]
    start = datetime(2026, 11, 20, 18, 0).astimezone()
    key = _run(con, start)
    _legacy_day(con, "2026-11-20", mood=4, half=15, subs=[caffeine, weed])
    journal.remove_name(con, weed)
    e = journal.save(con, key, "substances", [caffeine])
    assert e["substances"] == [caffeine] and e["mood"] is None
    assert {r[0] for r in con.execute("SELECT name_id FROM journal_day_names WHERE day = ?", (key,))} == {caffeine}
    assert {r[0] for r in con.execute("SELECT name_id FROM journal_day_names WHERE day = '2026-11-20'")} \
        == {caffeine, weed}
