"""Tests of the database schema version and migrations (slow tier)."""
import collections
import hashlib
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
import pytest
from backpost import brand, db
from backpost.metrics import METRICS

pytestmark = pytest.mark.slow  # slow tier


@pytest.fixture(autouse=True)
def _backup_root(tmp_path, monkeypatch):
    root = tmp_path / "schema-backups"
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(root))
    return root


# --- builders and probes -------------------------------------------------------------------------------------------


def _backups(root):
    return sorted(p for p in Path(root).glob(f"{db.SCHEMA_BACKUP_PREFIX}*") if p.is_dir()) if Path(root).is_dir() \
        else []


def _schema_lines(capsys):
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith("db: schema")]


def _newer_db(path):
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE games (id INTEGER PRIMARY KEY)")
    raw.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    raw.commit()
    raw.close()
    return path


def test_supervisor_does_not_restart_a_schema_refusal(tmp_path):
    """Phase 2: an engine that exits 5 (newer database) or 6 (no copy) is not restarted; the state names the reason
    and last_line is the engine's "database:" line. The engine is the real command line in a temp data root."""
    from backpost import app_engine
    assert app_engine.Status(state="schema_newer").label == "Database is from a newer Backpost"
    assert app_engine.Status(state="schema_backup_failed").label == "Database upgrade stopped: no backup"
    _newer_db(tmp_path / brand.DB_NAME)
    starts = tmp_path / "engine.starts"
    tree = str(Path(__file__).resolve().parents[1])
    body = (f"import os, sys\nsys.path.insert(0, {tree!r})\nos.environ['BACKPOST_GUARDED'] = '1'\n"
            f"open({str(starts)!r}, 'a').write('x')\n"
            "from backpost.__main__ import main\nsys.exit(main(['--mmr', '3v3', '1234']))\n")
    now, delays = [0.0], []

    def sleep(seconds):
        delays.append(seconds)
        now[0] += seconds

    def wait_for(pred, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.05)
        return pred()

    import sys
    import threading
    sup = app_engine.Supervisor([sys.executable, "-c", body], tmp_path, tmp_path / "logs", clock=lambda: now[0],
                                sleep=sleep)
    before = set(threading.enumerate())
    sup.start()
    try:
        assert wait_for(lambda: sup.status().state not in ("starting", "watching"), 60), sup.status()
        status = sup.status()
        assert status.state == "schema_newer", (status, delays)
        assert "database: not opened" in status.last_line, status
        # the supervisor's own threads (runner, output reader) end: nothing is left that could restart the
        # engine (the backoff sleep is fake, so a restart would have been at once), not a fixed 0.5 s window
        assert wait_for(lambda: not [t for t in set(threading.enumerate()) - before if t.is_alive()], 30), (
            [t.name for t in set(threading.enumerate()) - before if t.is_alive()])
        assert delays == [] and len(starts.read_text()) == 1, (delays, starts.read_text())
    finally:
        sup.quit()


def test_session_live_only_row_carries_the_ledger_mode(tmp_path):
    """focus.run_live_only selects matches.mode, so a live-only tournament match (playlist 34, no fixed size)
    shows its mode on the Session page (app.session_detail's card)."""
    from backpost import app, focus, matches
    con = db.connect(tmp_path / brand.DB_NAME)
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES "
                "('2026-11-15T20:00:00+00:00', '2026-11-15T22:00:00+00:00', 'ready', '2026-11-15T22:00:00+00:00')")
    db.insert_match(con, "ABCDEF0123456789ABCDEF0123456789", "2026-11-15T21:00:00+00:00", "3v3", 34, 2, 1, 1, "win",
                    "schema")
    con.commit()
    rows = focus.run_live_only(con, "2026-11-15T20:00:00+00:00", "2026-11-15T22:00:00+00:00")
    assert [(r["playlist_id"], r["mode"]) for r in rows] == [(34, "3v3")], rows
    assert matches.mode_of(34, None, rows[0]["mode"]) == "3v3"
    (tmp_path / "reports").mkdir()
    sid = con.execute("SELECT id FROM rl_sessions").fetchone()[0]
    detail = app.session_detail(con, sid, tmp_path / "reports")
    assert detail["ok"] and [c["mode"] for c in detail["cards"]] == ["3v3"], detail
    con.close()


