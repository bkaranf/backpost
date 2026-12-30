"""The database stop states. The engine's start connect that fails (locked, disk full, not openable) is one stop
state with a stable code (exit 7, database_unavailable) instead of a crash loop; Api.open_folder opens the data or
backup folder; ui/src/shell/words.ts dbStop gives each state plain words and one action (run with node as it is). The drawn checks are home.fixtures.json rows (tests/test_home_page.py, tools/ui_smoke_home.mjs)."""
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import brand

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("message, kind", [("database is locked", "locked"), ("database table is locked", "locked"),
                                           ("database or disk is full", "full"),
                                           ("unable to open database file", "open"), ("disk I/O error", "open")])
def test_database_not_opened_prints_one_line_and_exits_7(message, kind, capsys):
    from backpost import __main__ as cli
    from backpost import app_engine
    code = cli.database_not_opened(sqlite3.OperationalError(message))
    assert code == app_engine.EXIT_DATABASE_OPEN == 7
    out = capsys.readouterr().out.splitlines()
    assert out == [f"database: not opened: {kind} (OperationalError: {message})"], out


def _engine_root(tmp_path, monkeypatch):
    """The engine's working folder: config.yaml and the demos folder; the cwd is tmp_path."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demos").mkdir()
    (tmp_path / "config.yaml").write_text(f"player_ids: ['Epic:me']\ndemos_dir: '{tmp_path / 'demos'}'\n",
                                          encoding="utf-8")


def _failing_connect(monkeypatch, message):
    """db.connect raises OperationalError(message) on every call; the calls and the pauses are recorded."""
    from backpost import __main__ as cli
    from backpost import db
    calls, pauses = [], []

    def connect(*a, **k):
        calls.append(k.get("timeout"))
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(db, "connect", connect)
    monkeypatch.setattr(cli, "_pause", pauses.append)
    return calls, pauses


def test_run_turns_a_lock_that_outlasts_every_try_into_exit_7(tmp_path, monkeypatch, capsys):
    """The engine's start (here --backfill, the same connect as watch mode) with a database locked through every try:
    4 tries with the pauses 1, 3 and 6 s between them and one retry line before each retry, then the one
    "not opened" line as the last line and exit 7. Nothing is written; before, the exception crashed the engine."""
    from backpost import __main__ as cli
    _engine_root(tmp_path, monkeypatch)
    calls, pauses = _failing_connect(monkeypatch, "database is locked")
    args = SimpleNamespace(backfill=True, supervised=True)
    assert cli._run(args) == 7
    assert calls == [cli.DB_OPEN_WAIT_S] * 4 == [5.0] * 4, calls
    assert pauses == [1.0, 3.0, 6.0], pauses
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("database:")]
    assert lines == [f"database: locked at start, try {n} of 4 in {s} s (OperationalError: database is locked)"
                     for n, s in ((2, 1), (3, 3), (4, 6))] + [
        "database: not opened: locked (OperationalError: database is locked)"], lines
    assert not (tmp_path / brand.DB_NAME).exists()


@pytest.mark.parametrize("message, kind", [("database or disk is full", "full"),
                                           ("unable to open database file", "open")])
def test_run_does_not_wait_on_a_full_disk_or_a_file_it_cannot_open(message, kind, tmp_path, monkeypatch, capsys):
    """Only a lock is tried again. A full disk or a file that does not open: one connect, no pause, no retry
    line, exit 7 at once."""
    from backpost import __main__ as cli
    _engine_root(tmp_path, monkeypatch)
    calls, pauses = _failing_connect(monkeypatch, message)
    assert cli._run(SimpleNamespace(backfill=True, supervised=True)) == 7
    assert len(calls) == 1 and pauses == [], (calls, pauses)
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("database:")]
    assert lines == [f"database: not opened: {kind} (OperationalError: {message})"], lines


def test_run_waits_out_a_short_lock_and_starts_watch_mode(tmp_path, monkeypatch, capsys):
    """A short lock at the start no longer stops the watcher. A real WAL database held by a
    second connection in locking_mode=EXCLUSIVE (every other connection gets "database is locked"); the first try
    fails, the lock ends during the first pause, the second try opens the database and watch mode starts: exit 0, one
    retry line, no "not opened" line. Before the retries the first failed connect returned 7 (terminal)."""
    from backpost import __main__ as cli
    from backpost import db, watcher
    _engine_root(tmp_path, monkeypatch)
    db.connect(brand.DB_NAME).close()
    holder = sqlite3.connect(brand.DB_NAME)
    try:
        assert holder.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0].lower() == "exclusive"
        holder.execute("CREATE TABLE held_table (id INTEGER PRIMARY KEY)")
        holder.commit()
        probe = sqlite3.connect(brand.DB_NAME, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                probe.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        finally:
            probe.close()
        monkeypatch.setattr(db, "QUICK_CHECK_TIMEOUT", 0.05)
        monkeypatch.setattr(cli, "DB_OPEN_WAIT_S", 0.05)  # sqlite's own wait per try, short for the test
        pauses, events = [], []

        def pause(seconds):
            pauses.append(seconds)
            holder.close()  # the lock ends during the first pause

        monkeypatch.setattr(cli, "_pause", pause)
        monkeypatch.setattr(watcher, "run", lambda cfg, con, *a, **k: events.append(
            con.execute("SELECT COUNT(*) FROM held_table").fetchone()[0]))
        capsys.readouterr()
        code = cli._run(SimpleNamespace(backfill=False, supervised=True))
    finally:
        holder.close()
    out = capsys.readouterr().out
    assert code == 0 and events == [0], (code, events, out)
    assert pauses == [1.0], pauses
    lines = [line for line in out.splitlines() if line.startswith("database:")]
    assert lines == ["database: locked at start, try 2 of 4 in 1 s (OperationalError: database is locked)"], lines


def test_supervisor_does_not_restart_exit_7_and_try_again_starts_the_engine(tmp_path):
    """A real Supervisor runs an engine stand-in that prints
    the start's last retry line and the "not opened" line and exits 7: the state is database_unavailable ("Database
    not opened"), last_line is the "not opened" line, the supervisor is no longer active, its threads end, there is
    no backoff sleep and no second launch. Try again (start(), a user start) launches the engine once more."""
    import sys
    import threading
    import time
    from backpost import app_engine
    starts = tmp_path / "exit7.starts"
    not_opened = "database: not opened: locked (OperationalError: database is locked)"
    body = (f"import sys\nopen({str(starts)!r}, 'a').write('x')\n"
            "print('database: locked at start, try 4 of 4 in 6 s (OperationalError: database is locked)', "
            f"flush=True)\nprint({not_opened!r}, flush=True)\nsys.exit(7)\n")
    now, delays = [0.0], []

    def sleep(seconds):
        delays.append(seconds)
        now[0] += seconds

    def count():
        return len(starts.read_text()) if starts.exists() else 0

    def wait_for(pred, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.02)
        return pred()

    sup = app_engine.Supervisor([sys.executable, "-c", body], tmp_path, tmp_path / "logs", clock=lambda: now[0],
                                sleep=sleep)
    before = set(threading.enumerate())
    sup.start()
    try:
        # ends on the terminal state, or on a second start (a supervisor that treats 7 as a crash restarts at once:
        # the backoff sleep is fake)
        assert wait_for(lambda: sup.status().state in ("database_unavailable", "crashed") or count() > 1, 30)
        assert wait_for(lambda: not [t for t in set(threading.enumerate()) - before if t.is_alive()], 30), (
            "a supervisor thread is still running after exit 7")
        status = sup.status()
        assert status.state == "database_unavailable" and status.label == "Database not opened", (status, count())
        assert status.last_line == not_opened, status
        assert status.restart_in is None and status.rl_connected is False, status
        assert sup._active is False
        assert delays == [] and count() == 1, ("exit 7 restarted the engine", delays, count())
        sup.start()  # Try again
        assert wait_for(lambda: count() == 2 and sup.status().state == "database_unavailable", 30), (
            count(), sup.status())
        assert delays == [] and sup._active is False
    finally:
        sup.quit()


def _api(tmp_path):
    from backpost.app import Api
    api = Api.__new__(Api)
    api._config = tmp_path / "config.yaml"
    logged = []
    api._sup = SimpleNamespace(_log=logged.append)
    return api, logged


def test_open_folder_opens_the_data_folder_and_changes_nothing(tmp_path, monkeypatch):
    from backpost import app, rl_launch
    api, _ = _api(tmp_path)
    (tmp_path / brand.DB_NAME).write_bytes(b"db")
    opened = []
    monkeypatch.setattr(app, "_open_path", opened.append)
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)
    before = sorted((p.name, p.stat().st_size) for p in tmp_path.iterdir())
    assert api.open_folder("data") == {"ok": True, "path": str(tmp_path)}
    assert opened == [str(tmp_path)]
    assert sorted((p.name, p.stat().st_size) for p in tmp_path.iterdir()) == before
    assert api.open_folder("C:\\Windows") == {"ok": False, "path": ""}  # only the two names
    assert opened == [str(tmp_path)]


def test_open_folder_backup_opens_the_copy_with_the_most_matches(tmp_path, monkeypatch):
    """A new install made the three newest copies: open_folder("backup") opens the older, larger one. With no copy it
    opens nothing."""
    from backpost import app, backup, db, rl_launch
    api, logged = _api(tmp_path)
    (tmp_path / "config.yaml").write_text("player_ids: ['Epic:me']\nbackup_dir: 'backups'\n", encoding="utf-8")
    opened = []
    monkeypatch.setattr(app, "_open_path", opened.append)
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)
    assert api.open_folder("backup") == {"ok": False, "path": ""}
    assert opened == [] and logged == ["app: open folder (backup): no folder"]
    for day, matches in ((1, 500), (12, 1), (13, 1), (14, 1)):
        con = db.connect(tmp_path / f"{day}.db")
        con.executemany("INSERT INTO matches (match_guid) VALUES (?)", [(f"match-{i}",) for i in range(matches)])
        con.commit()
        con.close()
        copy = tmp_path / "backups" / f"202611{day:02d}-030000"
        copy.mkdir(parents=True)
        db.backup_marker(copy).touch()
        shutil.copyfile(tmp_path / f"{day}.db", copy / backup.DB_NAME)
    fullest = str(tmp_path / "backups" / "20261101-030000")
    assert api.open_folder("backup") == {"ok": True, "path": fullest}
    assert opened == [fullest]


def test_open_folder_is_refused_in_a_test_run(tmp_path, monkeypatch):
    from backpost import app
    api, _ = _api(tmp_path)
    opened = []
    monkeypatch.setattr(app, "_open_path", opened.append)
    assert api.open_folder("data") == {"ok": False, "path": str(tmp_path)}
    assert opened == []


def test_words_give_every_database_stop_state_one_action():
    """words.ts dbStop, run with node: a title, plain words with no engine text and one action per state and kind."""
    cases = [["database_error", "database: fullest good backup: C:\\Backup\\20261115-030000", False],
             ["database_error", "database: no good backup in C:\\Backup", False],
             ["schema_newer", "database: not opened, it was written by a newer Backpost", False],
             ["schema_newer", "database: not opened, it was written by a newer Backpost", True],
             ["schema_backup_failed", "database: upgrade stopped, the copy before it failed", False],
             ["database_unavailable", "database: not opened: locked (OperationalError: database is locked)", False],
             ["database_unavailable", "database: not opened: full (OperationalError: database or disk is full)", False],
             ["database_unavailable", "database: not opened: open (OperationalError: unable to open database file)", False],
             ["crashed", "Traceback", False], ["watching", "", False]]
    script = ("const w = await import(%s);\nconsole.log(JSON.stringify({states: w.DB_STOP_STATES, "
              "got: %s.map(c => w.dbStop(...c))}));\n") % (
        json.dumps((REPO / "ui" / "src" / "shell" / "words.ts").as_uri()), json.dumps(cases))
    node = shutil.which("node")
    assert node, "node is needed for the shell's word checks"
    run = subprocess.run([node, "--input-type=module", "-"], input=script, capture_output=True, text=True,
                         encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr[-2000:]
    out = json.loads(run.stdout)
    assert out["states"] == ["database_error", "schema_newer", "schema_backup_failed", "database_unavailable"]
    got = out["got"]
    assert [(g["button"], g["action"]) for g in got[:8]] == [
        ("Restore a backup", "restore"), ("Open the data folder", "open_data"),
        ("Open the data folder", "open_data"), ("Update now", "update"), ("Try again", "restart"),
        ("Try again", "restart"), ("Try again", "restart"), ("Try again", "restart")]
    assert got[8] is None and got[9] is None
    for g in got[:8]:
        assert g["title"] and "Backpost made no change" in g["text"], g
        assert "database:" not in g["text"] and "Error" not in g["text"] and ":\\" not in g["text"], g
