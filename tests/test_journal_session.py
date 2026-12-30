"""The journal entry per play session. While Rocket League runs the current entry is
the open session's; with Rocket League closed it is a blank entry for the next session (journal.NEXT_KEY), which the
next session takes when it starts in the same app run (the app clears it between runs). The two reminders (start, and the
last one after the first ranked game), and the Journal switch (journal_enabled). Every database is a fixture in
tmp_path."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from backpost import app_engine, config, db, journal, overlay

DAY = datetime(2026, 11, 27, 18, 0).astimezone()
RANKED = SimpleNamespace(match_guid="R", playlist_id=11)
CASUAL = SimpleNamespace(match_guid="C", playlist_id=1)
JOURNAL_TABLES = ("journal_days", "journal_day_names", "journal_marks")


class Clock:
    def __init__(self, when):
        self.when = when

    def __call__(self):
        return self.when


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "backpost.db"
    db.connect(p, backup_dir=tmp_path / "bk").close()
    return p


def _write(path, fn):
    con = journal.open_write(path)
    try:
        out = fn(con)
        con.commit()
        return out
    finally:
        con.close()


def _start(path, when) -> str:
    """Rocket League starts: a new open rl_sessions row."""
    def run(con):
        cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                          (when.isoformat(timespec="seconds"),))
        return journal.session_key(cur.lastrowid)
    return _write(path, run)


def _end(path, key, when) -> None:
    _write(path, lambda con: con.execute("UPDATE rl_sessions SET ended_at = ?, state = 'ready' WHERE id = ?",
                                         (when.isoformat(timespec="seconds"), journal._session_id(key))))


def _save_all(path, mood, sleep, now) -> None:
    """The app's save of a whole entry on the current key (the open session, or NEXT_KEY)."""
    def run(con):
        key = journal.session_of(con)
        for field, value in (("mood", mood), ("substances", ["none"]), ("sleep", sleep)):
            journal.save(con, key, field, value, now)
    _write(path, run)


def _dump(path, skip=()) -> dict:
    raw = sqlite3.connect(path)
    try:
        return {t: sorted(r for r in raw.execute(f"SELECT * FROM {t}") if r[0] not in skip) for t in JOURNAL_TABLES}
    finally:
        raw.close()


def _legacy_day(path, day="2026-11-27") -> None:
    _write(path, lambda con: con.execute(
        "INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at) VALUES (?, 4, 15, 0, ?)",
        (day, f"{day}T09:00:00+00:00")))


def _name_id(path, name) -> int:
    con = journal.open_read(path)
    try:
        return next(n["id"] for n in journal.names(con) if n["name"] == name)
    finally:
        con.close()


def _tracker(path, when, **kw):
    lines = []
    return journal.Tracker(path, clock=Clock(when), log=lines.append, **kw), lines


def _marks(path, key) -> set:
    raw = sqlite3.connect(path)
    try:
        return {m for (m,) in raw.execute("SELECT mark FROM journal_marks WHERE day = ?", (key,))}
    finally:
        raw.close()


class Api(app_engine.JournalApi):
    def __init__(self, path, enabled=True):
        self.path = path
        self._journal_now = Clock(DAY)
        self._cfg = SimpleNamespace(journal_enabled=enabled, journal_reminders=True)

    def _db_path(self):
        return str(self.path)

    def _cfg_or_none(self):
        return self._cfg


# ---------------------------------------------------------------- the current entry

def test_a_new_session_reads_a_blank_entry_though_the_last_one_and_an_old_day_row_are_complete(path):
    """The last session's complete entry and an old calendar-day row of the same day do not show for the new
    session, and the start reminder fires."""
    s1 = _start(path, DAY - timedelta(hours=6))
    _save_all(path, 5, 8, DAY - timedelta(hours=6))
    _end(path, s1, DAY - timedelta(hours=4))
    _legacy_day(path)
    s2 = _start(path, DAY)
    con = journal.open_write(path)
    try:
        assert journal.session_of(con) == s2
        assert journal.entry(con, s1)["complete"] and journal.entry(con, "2026-11-27")["complete"]
        e = journal.entry(con, s2)
        assert (e["recorded"], e["complete"], e["mood"]) == (0, False, None)
    finally:
        con.close()
    t, lines = _tracker(path, DAY)
    t.rl_check(True, "menu")
    assert t.due == "start" and lines == [journal.DUE_START_LINE]


def test_with_no_session_open_the_current_entry_is_the_blank_next_entry(path):
    s1 = _start(path, DAY - timedelta(hours=3))
    _save_all(path, 5, 8, DAY - timedelta(hours=3))
    _end(path, s1, DAY - timedelta(hours=1))
    con = journal.open_write(path)
    try:
        assert journal.current_session(con) is None and journal.live_session_of(con) is None
        assert journal.session_of(con) == journal.NEXT_KEY
        assert journal.entry(con, journal.NEXT_KEY)["recorded"] == 0
    finally:
        con.close()


def test_an_entry_saved_with_rocket_league_closed_belongs_to_the_next_session(path):
    """The ended session's row stays unchanged; the move runs at the start check."""
    s1 = _start(path, DAY - timedelta(hours=8))
    _save_all(path, 2, 6, DAY - timedelta(hours=8))
    _end(path, s1, DAY - timedelta(hours=7))
    before_s1 = _dump(path)
    _save_all(path, 4, 7.5, DAY - timedelta(hours=2))  # Rocket League closed: NEXT_KEY
    assert _dump(path, skip=(journal.NEXT_KEY,)) == before_s1, "the ended session's row was touched"
    s2 = _start(path, DAY)
    # A read resolves before the move: the session shows the entry, nothing is written
    ro = journal.open_read(path)
    try:
        e = journal.entry(ro, s2)
        assert (e["mood"], e["sleep"], e["substances"], e["complete"]) == (4, 7.5, ["none"], True)
    finally:
        ro.close()
    assert _dump(path)["journal_days"] == sorted(before_s1["journal_days"] + [
        (journal.NEXT_KEY, 4, 15, 0, (DAY - timedelta(hours=2)).isoformat(timespec="seconds"), None)])
    t, lines = _tracker(path, DAY)
    t.rl_check(True, "menu")
    assert t.due is None and lines == [], "the moved entry is complete: no reminder"
    after = _dump(path)
    assert [r for r in after["journal_days"] if r[0] == journal.NEXT_KEY] == []
    assert [r[:4] for r in after["journal_days"] if r[0] == s2] == [(s2, 4, 15, 0)]
    assert [r for r in after["journal_days"] if r[0] == s1] == [r for r in before_s1["journal_days"] if r[0] == s1]


def test_an_entry_saved_long_before_the_session_still_belongs(path):
    """No time window; the entry lives for the app run (the app clears it between runs)."""
    _write(path, lambda con: journal.save(con, journal.NEXT_KEY, "mood", 3, DAY - timedelta(days=3)))
    s1 = _start(path, DAY)
    ro = journal.open_read(path)
    try:
        assert journal.entry(ro, s1)["mood"] == 3
    finally:
        ro.close()
    _write(path, lambda con: journal.move_next(con, s1))
    assert [r[:2] for r in _dump(path)["journal_days"]] == [(s1, 3)]


def test_the_move_changes_no_other_row(path):
    """Every other row of the three tables is unchanged after a move, also of an entry saved hours before."""
    caffeine = _name_id(path, "Caffeine")
    _legacy_day(path, "2026-11-20")
    s1 = _start(path, DAY - timedelta(days=2))
    _save_all(path, 5, 8, DAY - timedelta(days=2))
    _write(path, lambda con: journal.mark(con, s1, journal.MARK_RL, DAY - timedelta(days=2)))
    _end(path, s1, DAY - timedelta(days=2) + timedelta(hours=2))
    _write(path, lambda con: journal.save(con, journal.NEXT_KEY, "substances", [caffeine], DAY - timedelta(hours=1)))
    _write(path, lambda con: con.execute("INSERT INTO journal_marks (day, mark, at) VALUES (?, 'x', 'y')",
                                         (journal.NEXT_KEY,)))
    before = _dump(path, skip=(journal.NEXT_KEY,))
    s2 = _start(path, DAY)
    assert _write(path, lambda con: journal.move_next(con, s2)) is True
    after = _dump(path, skip=(journal.NEXT_KEY, s2))
    assert after == before
    full = _dump(path)
    assert [r for t in JOURNAL_TABLES for r in full[t] if r[0] == journal.NEXT_KEY] == []
    assert (s2, caffeine) in full["journal_day_names"] and (s2, "x", "y") in full["journal_marks"]
    # idempotent: a second move changes nothing
    assert _write(path, lambda con: journal.move_next(con, s2)) is False
    assert _dump(path) == full
    # an entry saved 13 hours before its session moves the same way
    _end(path, s2, DAY + timedelta(hours=1))
    _write(path, lambda con: journal.save(con, journal.NEXT_KEY, "substances", [caffeine], DAY + timedelta(hours=1)))
    _write(path, lambda con: con.execute("INSERT INTO journal_marks (day, mark, at) VALUES (?, 'x', 'y')",
                                         (journal.NEXT_KEY,)))
    before = _dump(path, skip=(journal.NEXT_KEY,))
    s3 = _start(path, DAY + timedelta(hours=14))
    assert _write(path, lambda con: journal.move_next(con, s3)) is True
    assert _dump(path, skip=(s3,)) == before
    full = _dump(path)
    assert (s3, caffeine) in full["journal_day_names"] and (s3, "x", "y") in full["journal_marks"]


def test_a_move_with_nothing_under_next_writes_nothing(path):
    s1 = _start(path, DAY)
    con = journal.open_write(path)
    try:
        before = con.total_changes
        assert journal.move_next(con, s1) is False and con.total_changes == before
        assert not con.in_transaction, "nothing to move: no write lock taken"
        assert journal.move_next(con, "s:999") is False
        assert journal.move_next(con, journal.NEXT_KEY) is False
    finally:
        con.close()


def test_the_move_reads_and_writes_in_one_writer_transaction(path):
    """The move takes the write lock before it reads NEXT_KEY, so a racing writer (the overlay thread, the
    watch loop, the app's save) waits for it and then finds nothing left to move."""
    _write(path, lambda con: journal.save(con, journal.NEXT_KEY, "mood", 4, DAY - timedelta(hours=1)))
    s1 = _start(path, DAY)
    con = journal.open_write(path)
    other = journal.open_write(path, timeout=0.05)
    try:
        assert journal.move_next(con, s1) is True and con.in_transaction
        with pytest.raises(sqlite3.OperationalError):
            other.execute("BEGIN IMMEDIATE")
        con.commit()
        assert journal.move_next(other, s1) is False
    finally:
        other.close()
        con.close()
    assert [r[:2] for r in _dump(path)["journal_days"]] == [(s1, 4)]


def test_when_the_session_already_has_its_own_row_that_row_wins_and_next_is_dropped(path):
    caffeine, weed = _name_id(path, "Caffeine"), _name_id(path, "Medication")
    _write(path, lambda con: journal.save(con, journal.NEXT_KEY, "substances", [caffeine], DAY - timedelta(hours=1)))
    s1 = _start(path, DAY)
    # the session's own row without a move (an older writer): the clash rule
    _write(path, lambda con: con.execute(
        "INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at, session_key) "
        "VALUES (?, 3, NULL, 1, ?, ?)", (s1, DAY.isoformat(), s1)))
    _write(path, lambda con: con.execute("INSERT INTO journal_day_names (day, name_id) VALUES (?, ?)", (s1, weed)))
    _write(path, lambda con: journal.move_next(con, s1))
    full = _dump(path)
    assert [r[:4] for r in full["journal_days"]] == [(s1, 3, None, 1)]
    assert full["journal_day_names"] == [(s1, weed)], "the session's own row wins whole"


def test_a_save_with_a_session_open_moves_the_next_entry_first(path):
    _write(path, lambda con: journal.save(con, journal.NEXT_KEY, "mood", 4, DAY - timedelta(hours=1)))
    s1 = _start(path, DAY)
    e = _write(path, lambda con: journal.save(con, s1, "sleep", 7, DAY))
    assert (e["mood"], e["sleep"]) == (4, 7)
    assert [r[:3] for r in _dump(path)["journal_days"]] == [(s1, 4, 14)]


def test_two_sessions_keep_two_entries(path):
    """Entries are kept per play session over time."""
    s1 = _start(path, DAY - timedelta(hours=5))
    _save_all(path, 2, 6, DAY - timedelta(hours=5))
    _end(path, s1, DAY - timedelta(hours=4))
    s2 = _start(path, DAY)
    _save_all(path, 5, 8, DAY)
    con = journal.open_write(path)
    try:
        assert (journal.entry(con, s1)["mood"], journal.entry(con, s2)["mood"]) == (2, 5)
    finally:
        con.close()


def test_the_stats_never_count_the_next_entry(path):
    _write(path, lambda con: journal.save(con, journal.NEXT_KEY, "mood", 4, DAY))
    con = journal.open_write(path)
    try:
        by_session, by_day = journal._entries(con)
        assert journal.NEXT_KEY not in by_session and journal.NEXT_KEY not in by_day
        for field, value in (("substances", ["none"]), ("sleep", 8)):
            journal.save(con, journal.NEXT_KEY, field, value, DAY)
        by_session, by_day = journal._entries(con)
        assert by_session == {} and by_day == {}
    finally:
        con.close()


# ---------------------------------------------------------------- the two reminders

def test_both_reminders_fire_the_last_after_the_first_ranked_match_and_nothing_after(path):
    s1 = _start(path, DAY - timedelta(hours=1))
    t, lines = _tracker(path, DAY)
    t.rl_check(True, "menu")
    assert t.due == "start"
    t.notice_step("menu", lambda op: True, now=0.0)
    t.notice_step("menu", lambda op: True, now=10.5)  # 10 s on screen: spent
    assert _marks(path, s1) == {journal.MARK_RL, journal.MARK_START}
    t.step("countdown")
    t.match_ended(CASUAL)
    t.step("ended")
    assert t.due is None, "no reminder after a casual match"
    t.step("countdown")
    t.match_ended(RANKED)
    t.step("ended")
    assert t.due == "popup" and lines == [journal.DUE_START_LINE, journal.DUE_POPUP_LINE]
    sent = []
    t.notice_step("ended", sent.append, now=20.0)
    assert sent[-1]["data"]["journal"]["title"] == "Journal: last reminder"
    t.notice_step("ended", sent.append, now=25.5)
    assert journal.MARK_POPUP in _marks(path, s1)
    t.step("countdown")
    t.match_ended(RANKED)
    t.step("ended")
    again, more = _tracker(path, DAY)  # an engine restart in the same session
    again.rl_check(True, "menu")
    assert t.due is None and again.due is None and more == [], "after the last reminder nothing fires"


def test_the_start_check_moves_the_next_entry_also_with_reminders_or_the_journal_off(path):
    for kw in ({"reminders": False}, {"enabled": False}):
        _write(path, lambda con: journal.save(con, journal.NEXT_KEY, "mood", 4, DAY))
        key = _start(path, DAY)
        t, _ = _tracker(path, DAY, **kw)
        t.rl_check(True, "menu")
        days = [r[0] for r in _dump(path)["journal_days"]]
        assert journal.NEXT_KEY not in days and key in days, kw
        _end(path, key, DAY)


def test_the_watch_loop_moves_the_next_entry_with_the_overlay_off(path):
    _write(path, lambda con: journal.save(con, journal.NEXT_KEY, "mood", 4, DAY))
    key = _start(path, DAY)
    t, _ = _tracker(path, DAY)
    t.mark_day(True)
    assert [r[0] for r in _dump(path)["journal_days"]] == [key]


def test_the_rl_mark_is_written_once_a_session_with_reminders_off(path, monkeypatch):
    _start(path, DAY)
    t, _ = _tracker(path, DAY, reminders=False)
    calls = []
    real = journal.mark
    monkeypatch.setattr(journal, "mark", lambda *a, **kw: calls.append(a[1:3]) or real(*a, **kw))
    for _ in range(4):
        t.rl_check(True, "menu")
    assert calls == [("s:1", journal.MARK_RL)] and _marks(path, "s:1") == {journal.MARK_RL}


# ---------------------------------------------------------------- the Journal switch

def test_the_journal_off_fires_nothing_marks_nothing_and_on_again_works(path):
    s1 = _start(path, DAY)
    flag = {"on": False}
    t, lines = _tracker(path, DAY, enabled=lambda: flag["on"])
    t.mark_day(True)
    t.rl_check(True, "menu")
    t.match_ended(RANKED)
    t.step("ended")
    t.spend(journal.MARK_START)
    assert t.due is None and lines == [] and _marks(path, s1) == set()
    flag["on"] = True
    t.mark_day(True)
    t.rl_check(True, "menu")
    assert t.due == "start" and _marks(path, s1) == {journal.MARK_RL}


def test_the_overlay_asks_for_no_notice_while_the_journal_is_off(path):
    _start(path, DAY)
    t, _ = _tracker(path, DAY, enabled=False)
    asked = []
    t.notice_step = lambda *a, **kw: asked.append(a)
    ov = overlay.Overlay.__new__(overlay.Overlay)
    ov.journal = t
    overlay.Overlay._journal_step(ov, "menu")
    assert asked == []


def test_the_app_answers_say_off_and_still_read_and_save(path):
    s1 = _start(path, DAY)
    _write(path, lambda con: journal.mark(con, s1, journal.MARK_RL, DAY))
    on = Api(path)
    assert on.journal_today()["dot"] is True and on.journal_today()["enabled"] is True
    off = Api(path, enabled=False)
    today = off.journal_today()
    assert today["ok"] and today["enabled"] is False and today["dot"] is False
    reply = off.journal_save("mood", 3)
    assert reply["ok"] and reply["enabled"] is False and reply["entry"]["mood"] == 3
    page = off.journal_page("all")
    assert page["ok"] and page["enabled"] is False and page["dot"] is False and page["entry"]["mood"] == 3
    assert off.journal_stats(None, "all")["enabled"] is False


def test_the_journal_page_loads_and_saves_with_a_session_open_and_with_none(path):
    api = Api(path)
    page = api.journal_page("all")
    assert page["ok"] and page["entry"]["day"] == journal.NEXT_KEY and page["dot"] is False
    assert api.journal_save("sleep", 7)["entry"]["sleep"] == 7
    assert api.journal_page("all")["entry"]["sleep"] == 7
    key = _start(path, DAY + timedelta(hours=1))
    page = api.journal_page("all")
    assert page["ok"] and page["entry"]["day"] == key and page["entry"]["sleep"] == 7
    assert api.journal_save("mood", 4)["entry"]["mood"] == 4
    assert [r[0] for r in _dump(path)["journal_days"]] == [key]


def test_clearing_every_field_deletes_only_the_current_entry(path):
    """The app's save that clears every field removes the current entry's row only (NEXT_KEY with no
    session open, the open session's own row while one is open); an ended session's row and an old day row stay."""
    _legacy_day(path, "2026-11-27")
    s1 = _start(path, DAY - timedelta(hours=6))
    _save_all(path, 5, 8, DAY - timedelta(hours=6))
    _end(path, s1, DAY - timedelta(hours=5))
    kept = _dump(path)
    api = Api(path)
    assert api.journal_save("mood", 3)["entry"]["day"] == journal.NEXT_KEY
    assert api.journal_save("mood", None)["entry"]["recorded"] == 0
    assert _dump(path) == kept
    s2 = _start(path, DAY)
    assert api.journal_save("sleep", 7)["entry"]["day"] == s2
    assert api.journal_save("sleep", None)["entry"]["recorded"] == 0
    after = _dump(path)
    assert {t: [r for r in after[t] if r[0] != s2] for t in JOURNAL_TABLES} == kept
    assert [r[:4] for r in after["journal_days"] if r[0] == s2] == [(s2, None, None, None)], (
        "the session starts on the old row's day: its empty row stays")


def test_a_config_without_journal_enabled_loads_as_on(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("player_ids: [x]\n", encoding="utf-8")
    assert config.load(cfg).journal_enabled is True
    assert config.journal_at(cfg) == {"enabled": True, "reminders": True}


def test_the_settings_save_keeps_journal_enabled_unless_the_form_holds_it(tmp_path, monkeypatch):
    """Today's Settings page has no journal_enabled row: a save without the key leaves it on; a save with it (the
    Journal page job's switch) is stored like journal_reminders."""
    from backpost import app
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("player_ids: ['Epic:me']\n", encoding="utf-8")
    sup = SimpleNamespace(status=lambda: app_engine.Status(state="watching"), is_off=lambda: False,
                          stop=lambda **kw: None, start=lambda **kw: None, _log=lambda line: None)
    api = app.Api(sup, tmp_path / "reports", cfg_path)
    monkeypatch.setattr(api, "run_checks", lambda: None)
    monkeypatch.setattr(api, "_saved_reply", lambda why: {"ok": True, "message": "Saved."})
    assert api.save_settings({"journal_reminders": False})["ok"]
    assert (config.load(cfg_path).journal_enabled, config.load(cfg_path).journal_reminders) == (True, False)
    assert api.save_settings({"journal_enabled": False})["ok"]
    assert config.load(cfg_path).journal_enabled is False and config.journal_at(cfg_path)["enabled"] is False
    assert api.save_settings({"journal_reminders": True})["ok"]  # today's form holds no journal_enabled
    assert config.load(cfg_path).journal_enabled is False, "a save without the key keeps the Journal off"
    assert api.save_settings({"journal_enabled": True})["ok"]
    assert config.load(cfg_path).journal_enabled is True
