"""The journal's "next" entry (saved with Rocket League closed) lives for one app run. A tray quit and each
start clear it; an update restart keeps it (a marker in the state folder, under 15 minutes old); a crash, a force close
or a PC restart clears it at the next start. Only rows whose day is "next" are deleted: a session's rows and old
calendar-day rows stay as they are. Every database and the state folder are in tmp_path (conftest's LOCALAPPDATA)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from backpost import app, db, journal

DAY = datetime(2026, 11, 27, 18, 0).astimezone()
TABLES = ("journal_days", "journal_day_names", "journal_marks")
NOW = 1_800_000_000.0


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


def _start_session(path, when) -> str:
    def run(con):
        cur = con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                          (when.isoformat(timespec="seconds"),))
        return journal.session_key(cur.lastrowid)
    return _write(path, run)


def _save_next(path) -> None:
    caffeine = _write(path, lambda con: next(n["id"] for n in journal.names(con) if n["name"] == "Caffeine"))

    def run(con):
        journal.save(con, journal.NEXT_KEY, "mood", 4, DAY)
        journal.save(con, journal.NEXT_KEY, "substances", [caffeine], DAY)
        con.execute("INSERT INTO journal_marks (day, mark, at) VALUES (?, 'x', 'y')", (journal.NEXT_KEY,))
    _write(path, run)


def _dump(path) -> dict:
    raw = sqlite3.connect(path)
    try:
        return {t: sorted(raw.execute(f"SELECT * FROM {t}")) for t in TABLES}
    finally:
        raw.close()


def _without_next(dump) -> dict:
    return {t: [r for r in rows if r[0] != journal.NEXT_KEY] for t, rows in dump.items()}


def _has_next(path) -> bool:
    return any(r[0] == journal.NEXT_KEY for rows in _dump(path).values() for r in rows)


def _owner_rows(path) -> None:
    """An ended session's entry with its names and marks, and an old calendar-day row (session_key NULL)."""
    s1 = _start_session(path, DAY - timedelta(days=2))

    def run(con):
        for field, value in (("mood", 5), ("substances", ["none"]), ("sleep", 8)):
            journal.save(con, s1, field, value, DAY - timedelta(days=2))
        journal.mark(con, s1, journal.MARK_RL, DAY - timedelta(days=2))
        con.execute("INSERT INTO journal_days (day, mood, sleep_half, substances, updated_at) VALUES "
                    "('2026-11-20', 4, 15, 0, '2026-11-20T09:00:00+00:00')")
        con.execute("UPDATE rl_sessions SET ended_at = ?, state = 'ready' WHERE id = ?",
                    ((DAY - timedelta(days=1)).isoformat(timespec="seconds"), journal._session_id(s1)))
    _write(path, run)


# ---------------------------------------------------------------- the engine's clear

def test_the_clear_deletes_only_the_next_rows(path):
    _owner_rows(path)
    _save_next(path)
    before = _dump(path)
    assert _has_next(path)
    assert _write(path, journal.clear_next) == 3  # its row, its name and its mark
    assert _dump(path) == _without_next(before), "a session's rows and the old day row stay byte for byte"
    assert _write(path, journal.clear_next) == 0


def _updating(error):
    """Home's Restart to update (no automatic-install checks) on a stand-in updater; the calls in order."""
    calls = []
    a = app._App.__new__(app._App)
    a.icon = None
    a.sup = SimpleNamespace(stop=lambda *_, **__: calls.append("stop"), start=lambda *_, **__: calls.append("start"),
                            _log=lambda line: None)
    a.quit = lambda *_: calls.append("quit")
    upd = SimpleNamespace(applying=True, version="0.1.99", failed_version=None,
                          apply=lambda *_: calls.append("apply") or error)
    app._App._update(a, upd, False)
    return a, calls


# ---------------------------------------------------------------- the start

def _start(state, path, log, now=NOW) -> str:
    """What run() does with the marker and the "next" entry; the version that was to be installed."""
    kept, version = app.take_update_marker(state, now)
    app.journal_at_start(kept, path, log)
    return version


def test_a_start_without_a_marker_clears_the_next_entry(path, tmp_path):
    _owner_rows(path)
    _save_next(path)
    before = _without_next(_dump(path))
    lines = []
    _start(tmp_path / "state", path, lines.append)
    assert _dump(path) == before
    assert lines == ["app: journal: next entry cleared at start"]


def test_an_update_restart_keeps_the_next_entry_once(path, tmp_path):
    """_update writes the marker right before its quit; the next start removes it and keeps the entry; the start
    after that (no marker) clears it."""
    _save_next(path)
    before = _dump(path)
    a, calls = _updating(error=None)
    assert calls == ["stop", "apply", "quit"]
    marker = app._inst_dir() / app.UPDATE_MARKER
    assert marker.is_file()
    lines = []
    assert _start(app._inst_dir(), path, lines.append, now=None) == "0.1.99", "the version it was to install"
    assert not marker.exists() and _dump(path) == before
    assert lines == ["app: journal: next entry kept (update restart)"]
    assert _start(app._inst_dir(), path, lines.append, now=None) == ""
    assert not _has_next(path)


def test_a_failed_update_writes_no_marker():
    a, calls = _updating(error="no package")
    assert calls == ["stop", "apply", "start"]
    assert not (app._inst_dir() / app.UPDATE_MARKER).exists()


@pytest.mark.parametrize("text", [f"{NOW - app.UPDATE_MARKER_MAX_S:.3f}\n", f"{NOW + 60:.3f}\n", "not a time", ""])
def test_an_old_or_unreadable_marker_is_removed_and_the_entry_cleared(path, tmp_path, text):
    state = tmp_path / "state"
    state.mkdir()
    (state / app.UPDATE_MARKER).write_text(text, encoding="utf-8")
    _save_next(path)
    _start(state, path, lambda line: None)
    assert not (state / app.UPDATE_MARKER).exists()
    assert not _has_next(path)


def test_a_marker_under_15_minutes_keeps_the_entry(path, tmp_path):
    state = tmp_path / "state"
    app.write_update_marker(state, now=NOW - app.UPDATE_MARKER_MAX_S + 1)
    _save_next(path)
    _start(state, path, lambda line: None)
    assert not (state / app.UPDATE_MARKER).exists() and _has_next(path)


def test_an_unreadable_database_still_starts_and_quits(path, tmp_path):
    lines = []
    _start(tmp_path / "state", tmp_path / "missing.db", lines.append)
    assert app.clear_next_entry(tmp_path / "missing.db") is None
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
    raw.close()
    _start(tmp_path / "state", path, lines.append)
    assert app.clear_next_entry(path, move=True) is None
    assert lines == []
    shell = _shell(path)
    shell._quit_source = "tray"
    shell._quit()
    assert shell.closing_for_real


# ---------------------------------------------------------------- the quit and the window

class _Sup:
    def __init__(self):
        self.lines, self.quits = [], []

    def quit(self, timeout=30.0):
        self.quits.append(timeout)

    def _log(self, line):
        self.lines.append(line)


def _shell(path):
    shell = app._App(None, None, _Sup(), SimpleNamespace(_db_path=lambda: str(path)))
    shell._save_rect = lambda: None
    return shell


def test_a_tray_quit_clears_the_next_entry_and_an_update_quit_keeps_it(path):
    _owner_rows(path)
    _save_next(path)
    before = _dump(path)
    shell = _shell(path)
    shell._quit_source = "update"
    shell._quit()
    assert _dump(path) == before
    shell = _shell(path)
    shell._quit_source = "tray"
    shell._quit()
    assert _dump(path) == _without_next(before)
    assert "app: quit step: journal next entry cleared" in shell.sup.lines


def test_a_session_open_at_quit_takes_the_next_entry(path):
    _save_next(path)
    s1 = _start_session(path, DAY)
    shell = _shell(path)
    shell._quit_source = "tray"
    shell._quit()
    assert not _has_next(path)
    days = _dump(path)["journal_days"]
    assert [r[:2] for r in days] == [(s1, 4)]


def test_hiding_and_showing_the_window_keeps_the_next_entry(path):
    _save_next(path)
    before = _dump(path)
    calls = []
    shell = _shell(path)
    shell.window = SimpleNamespace(hide=lambda: calls.append("hide"), show=lambda: calls.append("show"),
                                   restore=lambda: calls.append("restore"))
    shell._page_wake = shell._foreground = lambda: None
    shell._minimized = lambda: False
    shell.on_closing()
    shell.show()
    assert calls == ["hide", "show"]
    assert _dump(path) == before


# ---------------------------------------------------------------- review: playback, a locked database, no move, hooks

def test_a_start_after_a_crash_never_moves_the_next_entry(path, tmp_path):
    """A crash leaves its session open (ended_at NULL): the start clears the entry; the session gets no row."""
    _save_next(path)
    s1 = _start_session(path, DAY)
    app.journal_at_start(False, path, lambda line: None)
    assert not _has_next(path)
    assert not any(r[0] == s1 for rows in _dump(path).values() for r in rows)


def test_playback_never_clears_the_owners_next_entry(path, tmp_path, monkeypatch):
    """With no valid playback sandbox frozen.data_root falls back to the owner's root: neither the start nor a tray
    quit clears that database. A database inside the valid sandbox is cleared."""
    _save_next(path)
    before = _dump(path)
    monkeypatch.setenv("BACKPOST_PLAYBACK", "1")
    monkeypatch.delenv("BACKPOST_DATA_ROOT", raising=False)
    app.journal_at_start(False, path, lambda line: None)
    shell = _shell(path)
    shell._quit_source = "tray"
    shell._quit()
    assert _dump(path) == before
    other = tmp_path / "other"
    other.mkdir()
    (other / "config.yaml").write_text("", encoding="utf-8")
    monkeypatch.setenv("BACKPOST_DATA_ROOT", str(other))  # a valid sandbox that does not hold this database
    app.journal_at_start(False, path, lambda line: None)
    assert _dump(path) == before
    (tmp_path / "config.yaml").write_text("", encoding="utf-8")
    monkeypatch.setenv("BACKPOST_DATA_ROOT", str(tmp_path))  # the sandbox that holds it
    app.journal_at_start(False, path, lambda line: None)
    assert not _has_next(path)


def test_a_locked_database_gives_up_after_the_timeout(path, tmp_path, monkeypatch):
    """A still-dying engine holds the write lock: the clear waits JOURNAL_CLEAR_TIMEOUT_S, keeps the rows and
    raises nothing; the start and the quit go on."""
    import time
    monkeypatch.setattr(app, "JOURNAL_CLEAR_TIMEOUT_S", 0.2)
    _save_next(path)
    before = _dump(path)
    holder = sqlite3.connect(path)
    holder.execute("BEGIN IMMEDIATE")
    try:
        t0 = time.monotonic()
        assert app.clear_next_entry(path, move=True) is None
        app.journal_at_start(False, path, lambda line: None)
        shell = _shell(path)
        shell._quit_source = "tray"
        shell._quit()
        assert time.monotonic() - t0 < 2.0, "short waits of JOURNAL_CLEAR_TIMEOUT_S, not three of 1 s"
        assert shell.closing_for_real
    finally:
        holder.rollback()
        holder.close()
    assert _dump(path) == before


def test_a_velopack_hook_start_never_reaches_the_app(monkeypatch):
    """packaging/entry.py: only no argument or --tray alone start the app (the start that takes the update marker);
    a --veloapp-* hook argument goes to the command line and never to app.run."""
    import importlib.util
    from pathlib import Path
    import backpost.__main__ as cli_main
    spec = importlib.util.spec_from_file_location("entry_0256", Path(app.__file__).parents[1] / "packaging" / "entry.py")
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    runs, clis = [], []
    monkeypatch.setattr(app, "run", lambda *a, **k: runs.append(k) or 0)
    monkeypatch.setattr(cli_main, "main", lambda argv: clis.append(argv) or 0)
    for hook in ("--veloapp-install", "--veloapp-updated", "--veloapp-obsolete", "--veloapp-uninstall"):
        entry.main([hook, "1.2.3"])
    assert runs == [] and len(clis) == 4
    entry.main(["--tray"])
    assert runs == [{"tray_silent": True}]
