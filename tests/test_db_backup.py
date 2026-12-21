"""PRAGMA quick_check at engine start with a terminal
`database_error` status that names the newest good backup, and atomic backups (<stamp>.part, check, rename;
skipped when space is short; only marked backups and exact legacy copies can be removed or count toward KEEP).

Everything runs in tmp_path on databases made by db.connect: no real backup target, no sleep, no scheduler.
Each test's docstring names the seams it reads."""
import collections
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app_engine, backup, brand, db

NOW = datetime(2026, 11, 8, 3, 0, 0)
PART_RE = re.compile(r"^\d{8}-\d{6}\.part$")


def _name(when: datetime) -> str:
    return when.strftime("%Y%m%d-%H%M%S")


def _make_db(path: Path, rows: int = 300) -> Path:
    """A database made by db.connect with a few hundred rows in a table and an index of its own."""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = db.connect(path)
    try:
        con.execute("CREATE TABLE sample_rows (id INTEGER PRIMARY KEY, v TEXT)")
        con.execute("CREATE INDEX sample_rows_v ON sample_rows (v)")
        con.executemany("INSERT INTO sample_rows (v) VALUES (?)", [(f"row{i:04d}" + "x" * 200,) for i in range(rows)])
        con.commit()
    finally:
        con.close()
    return path


def _sqlite_says(path: Path) -> str | None:
    """sqlite's own answer, in the two shapes: None for the single row `ok`, the first result row,
    or `<type name>: <message>` for a DatabaseError on open or on the pragma. Read-only and immutable, so the
    helper itself leaves no -wal or -shm file beside the file it looks at."""
    try:
        con = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro&immutable=1", uri=True)
        try:
            rows = con.execute("PRAGMA quick_check").fetchall()
        finally:
            con.close()
    except sqlite3.DatabaseError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None if rows == [("ok",)] else str(rows[0][0])


def _damage(path: Path) -> str:
    """Overwrite every page after the first with seeded random bytes; returns what sqlite itself says about the
    file, after proving that sqlite rejects it (so the fixture is a real damaged database, not a guess)."""
    data = bytearray(path.read_bytes())
    assert len(data) > 20 * 4096, ("the database is too small to damage", len(data))
    rng = random.Random(12)
    data[4096:] = rng.randbytes(len(data) - 4096)
    path.write_bytes(bytes(data))
    for extra in ("-wal", "-shm"):
        assert not Path(str(path) + extra).exists(), f"{extra} file beside the closed database"
    said = _sqlite_says(path)
    assert said is not None, "sqlite's own PRAGMA quick_check accepts the overwritten file"
    return said


def _stamp(target: Path, when: datetime, template: Path | None) -> Path:
    """A marked backup, incomplete when the database is missing."""
    folder = target / _name(when)
    folder.mkdir(parents=True)
    db.backup_marker(folder).touch()
    if template is not None:
        shutil.copyfile(template, folder / backup.DB_NAME)
    return folder


def _cfg(target: Path) -> SimpleNamespace:
    return SimpleNamespace(backup_dir=str(target), backup=True)  # a user who turned backup on


def _names(target: Path) -> list[str]:
    return sorted(p.name for p in target.iterdir())


def _backup_lines(capsys) -> list[str]:
    return [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("backup: ")]


@pytest.fixture
def data(tmp_path):
    """<tmp>/data with backpost.db (db.connect, 300 rows) and a reports tree with a top-level clips folder;
    <tmp>/OneDrive exists, <tmp>/OneDrive/BackpostBackup (the target) does not."""
    root = tmp_path / "data"
    src = _make_db(root / backup.DB_NAME)
    (root / "reports" / "clips").mkdir(parents=True)
    (root / "reports" / "assets").mkdir()
    (root / "reports" / "game-1.html").write_text("<p>report</p>", encoding="utf-8")
    (root / "reports" / "assets" / "app.css").write_text("body{}", encoding="utf-8")
    (root / "reports" / "clips" / "x.mp4").write_bytes(b"\x00" * (1024 * 1024))
    (tmp_path / "OneDrive").mkdir()
    return SimpleNamespace(root=root, src=src, target=tmp_path / "OneDrive" / "BackpostBackup")


# ---------------------------------------------------------------- db.quick_check
def test_quick_check_none_for_healthy_missing_and_empty(tmp_path):
    """Seam: db.quick_check(path) -> str | None. None for a healthy database, a missing file and a 0-byte file;
    the file can be deleted right after the call (no connection stays open) and a missing file is not created."""
    assert hasattr(db, "quick_check"), "db.quick_check is missing"
    healthy = _make_db(tmp_path / "healthy.db")
    assert _sqlite_says(healthy) is None
    assert db.quick_check(healthy) is None
    assert db.quick_check(str(healthy)) is None, "a str path is accepted (the engine passes one)"
    healthy.unlink()  # raises PermissionError on Windows while a connection is open
    assert not healthy.exists()

    missing = tmp_path / "missing.db"
    assert db.quick_check(missing) is None
    assert not missing.exists(), "the check created the missing file"

    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert db.quick_check(empty) is None
    assert empty.stat().st_size == 0, "the check wrote to the empty file"
    empty.unlink()


def test_quick_check_text_for_random_bytes(tmp_path):
    """A file of random bytes: `<type name>: <message>` of sqlite's DatabaseError; never raises; closes."""
    assert hasattr(db, "quick_check"), "db.quick_check is missing"
    junk = tmp_path / "junk.db"
    junk.write_bytes(random.Random(7).randbytes(8192))
    said = _sqlite_says(junk)
    assert said == "DatabaseError: file is not a database", said
    assert db.quick_check(junk) == said
    junk.unlink()
    assert not junk.exists()


def test_quick_check_text_for_overwritten_pages(tmp_path):
    """A db.connect database with 300 rows whose pages after the first were overwritten: sqlite's own
    quick_check rejects it (proved in _damage), and db.quick_check returns that answer: the first result line
    cut to 200 characters, or `<type name>: <message>` when sqlite raises. The bytes stay as they were."""
    assert hasattr(db, "quick_check"), "db.quick_check is missing"
    path = _make_db(tmp_path / "damaged.db")
    said = _damage(path)
    before = path.read_bytes()
    answer = db.quick_check(path)
    assert isinstance(answer, str) and answer.strip(), answer
    if said.startswith("DatabaseError: "):
        assert answer == said
    else:
        assert answer == said[:200] and len(answer) <= 200
    assert path.read_bytes() == before, "the read-only check changed the damaged file"
    path.unlink()
    assert not path.exists()


def _hold_exclusive(path: Path) -> sqlite3.Connection:
    """A second connection that holds the WAL database in `locking_mode=EXCLUSIVE` after one write: every other
    connection, read-only ones included, gets SQLITE_BUSY until this one closes. The caller closes it."""
    holder = sqlite3.connect(str(path))
    try:
        assert holder.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal", "not WAL"
        assert holder.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0].lower() == "exclusive"
        holder.execute("INSERT INTO sample_rows (v) VALUES ('held')")
        holder.commit()
    except BaseException:
        holder.close()
        raise
    return holder


def _no_lock_wait(monkeypatch) -> None:
    """quick_check has no timeout seam (its connect waits 5 s). Every
    sqlite3.connect made after this call is the real one with timeout=0, so the real SQLITE_BUSY comes back in
    about 0.3 s. Nothing else about the connection or the error is faked."""
    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real_connect(*a, **{**k, "timeout": 0}))


def _busy_code(path: Path) -> int | None:
    """The primary sqlite error code of a read-only PRAGMA quick_check on path, or None when it answers."""
    try:
        con = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True, timeout=0)
        try:
            con.execute("PRAGMA quick_check").fetchall()
        finally:
            con.close()
    except sqlite3.OperationalError as exc:
        assert str(exc) == "database is locked", exc
        return exc.sqlite_errorcode & 0xFF
    return None


def test_quick_check_none_while_another_connection_holds_the_lock(tmp_path, monkeypatch):
    """A lock is not damage: a real WAL database made by db.connect, held by a second connection in
    exclusive locking mode, so sqlite's own read-only check fails with SQLITE_BUSY (5, proved first).
    db.quick_check returns None while the lock is held and after it is released; the holder's rows are intact."""
    path = _make_db(tmp_path / backup.DB_NAME)
    holder = _hold_exclusive(path)
    try:
        assert _busy_code(path) == sqlite3.SQLITE_BUSY == 5, "the held lock does not give SQLITE_BUSY"
        _no_lock_wait(monkeypatch)
        answer = db.quick_check(path)
        assert answer is None, ("a locked database was reported as damaged", answer)
        assert db.quick_check(str(path)) is None
        assert holder.execute("SELECT COUNT(*) FROM sample_rows").fetchone()[0] == 301
    finally:
        holder.close()
    assert _busy_code(path) is None, "the lock outlived its connection"
    assert db.quick_check(path) is None


def test_run_locked_database_is_not_exit_4_and_connects(tmp_path, monkeypatch, capsys):
    """_run with ./backpost.db held by another connection (SQLITE_BUSY on the check) prints no
    `database:` line, does not return 4 and goes on to db.connect and the watch. The fake db.connect releases
    the lock, then runs the real connect, as a lock that ends between the check and the connect would."""
    import backpost.__main__ as cli
    _engine_folder(tmp_path, monkeypatch, tmp_path / "OneDrive" / "BackpostBackup")
    path = _make_db(tmp_path / backup.DB_NAME)
    events = _spy_engine(monkeypatch)
    spy_connect = db.connect
    holder = _hold_exclusive(path)
    try:
        def connect(*a, **k):
            holder.close()
            return spy_connect(*a, **k)

        monkeypatch.setattr(db, "connect", connect)
        assert _busy_code(path) == 5, "the held lock does not give SQLITE_BUSY"
        _no_lock_wait(monkeypatch)
        capsys.readouterr()
        code = cli._run(SimpleNamespace(backfill=False, supervised=True))
        out = capsys.readouterr().out
        assert code != 4 and "database:" not in out, ("a locked database ended the engine", code, out)
        assert code == 0 and events == ["connect", "watch"], (code, events)
    finally:
        holder.close()


def _sidecars(folder: Path) -> list[str]:
    """Names of sqlite's -wal and -shm files anywhere under folder."""
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.name.endswith(("-wal", "-shm")))


def test_immutable_check_and_backups_leave_no_sidecar_files(data, capsys):
    """Nothing patched, real WAL databases made by db.connect. quick_check(path, immutable=True) is None
    and leaves no -wal and no -shm beside a file that had none (also on a damaged file); after a successful
    backup.run the stamp folder holds no backpost.db-wal and no backpost.db-shm; after newest_good no stamp
    folder holds one."""
    assert hasattr(db, "quick_check"), "db.quick_check is missing"
    con = sqlite3.connect(str(data.src))
    try:
        assert con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal", "not a WAL database"
    finally:
        con.close()
    assert _sidecars(data.root) == [], "a sidecar file beside the closed database"
    assert db.quick_check(data.src, immutable=True) is None
    assert db.quick_check(str(data.src), immutable=True) is None
    assert _sidecars(data.root) == [], "the immutable check created a -wal or -shm file"
    bad = data.root / "bad" / backup.DB_NAME
    bad.parent.mkdir()
    shutil.copyfile(data.src, bad)
    said = _damage(bad)
    answer = db.quick_check(bad, immutable=True)
    assert isinstance(answer, str) and answer == (said if said.startswith("DatabaseError: ") else said[:200])
    assert _sidecars(data.root) == [], "the immutable check of a damaged file created a sidecar file"

    first = backup.run(_cfg(data.target), str(data.src), now=NOW - timedelta(days=1))
    second = backup.run(_cfg(data.target), str(data.src), now=NOW)
    assert (first, second) == (data.target / _name(NOW - timedelta(days=1)), data.target / _name(NOW)), (
        first, second, _backup_lines(capsys))
    assert _sidecars(data.target) == [], "a backup stamp holds a -wal or -shm file"
    _damage(second / backup.DB_NAME)
    assert backup.newest_good(_cfg(data.target)) == first
    assert _sidecars(data.target) == [], "newest_good left a -wal or -shm file in a stamp"
    for stamp in (first, second):
        marker = stamp / f".backpost-backup-{stamp.name}"
        assert _names(stamp) == sorted(["reports", backup.DB_NAME, marker.name])
        assert marker.is_file() and marker.stat().st_size == 0


# ---------------------------------------------------------------- _run
def _engine_folder(tmp_path, monkeypatch, target: Path):
    """The engine's working folder: config.yaml (demos_dir and backup_dir under tmp_path) and the demos folder."""
    from backpost import config
    (tmp_path / "demos").mkdir()
    (tmp_path / "config.yaml").write_text(
        'player_ids: ["Epic:0123456789abcdef0123456789abcdef"]\nplaylists: [11, 13]\n'
        f'demos_dir: "{(tmp_path / "demos").as_posix()}"\nbackup_dir: "{target.as_posix()}"\n',
        encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)
    cfg = config.load("config.yaml")
    assert backup.target_dir(cfg) == target, "the backup target is not under tmp_path"
    return cfg


def _spy_engine(monkeypatch):
    """Record db.connect, watcher.run and backfill.run; the two runs do nothing."""
    from backpost import backfill, watcher
    events = []
    real_connect = db.connect

    def connect(*a, **k):
        events.append("connect")
        return real_connect(*a, **k)

    monkeypatch.setattr(db, "connect", connect)
    monkeypatch.setattr(watcher, "run", lambda *a, **k: events.append("watch"))
    monkeypatch.setattr(backfill, "run", lambda *a, **k: events.append("backfill"))
    return events


@pytest.mark.parametrize("backfill_run", [False, True], ids=["watch", "backfill"])
def test_run_damaged_database_exits_4_and_names_the_backup(tmp_path, monkeypatch, capsys, backfill_run):
    """Seams: backpost.__main__._run returns 4 (app_engine.EXIT_DATABASE) for a damaged ./backpost.db, prints
    `database: check failed: <answer>` then `database: newest good backup: <stamp folder>` (or
    `database: no good backup in <target>`) as its last two lines, and never calls db.connect, watcher.run or
    backfill.run. The damaged file keeps its bytes (no schema upgrade ran on it).
    Watch mode checks before the connect only when a schema migration is pending, so the watch variant's file
    is one version behind; a current file is checked after watch mode started (tests/test_start_check.py)."""
    import backpost.__main__ as cli
    target = tmp_path / "OneDrive" / "BackpostBackup"
    _engine_folder(tmp_path, monkeypatch, target)
    good = _make_db(tmp_path / "template.db")
    live = _make_db(tmp_path / backup.DB_NAME)
    if not backfill_run:
        behind = sqlite3.connect(str(live))
        try:
            behind.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION - 1}")
            behind.commit()
        finally:
            behind.close()
    said = _damage(live)
    before = (tmp_path / backup.DB_NAME).read_bytes()
    events = _spy_engine(monkeypatch)
    args = SimpleNamespace(backfill=backfill_run, supervised=True)

    # no target folder at all: the second line says so
    capsys.readouterr()
    assert cli._run(args) == 4
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines[-2:] == [f"database: check failed: {said[:200] if not said.startswith('DatabaseError: ') else said}",
                          f"database: no good backup in {target}"], lines
    assert events == [], ("the engine connected or ran on a damaged database", events)

    # two stamps, the newer one damaged like the live file: the older one is the newest good backup
    older = _stamp(target, NOW - timedelta(days=2), good)
    newer = _stamp(target, NOW - timedelta(days=1), good)
    _damage(newer / backup.DB_NAME)
    assert cli._run(args) == 4
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines[-1] == f"database: newest good backup: {older}", lines
    assert lines[-2].startswith("database: check failed: "), lines
    assert events == [], ("the engine connected or ran on a damaged database", events)
    assert (tmp_path / backup.DB_NAME).read_bytes() == before, "the damaged database was written to"
    assert _names(target) == [older.name, newer.name], "the engine start changed the backup folder"


@pytest.mark.parametrize("backfill_run", [False, True], ids=["watch", "backfill"])
def test_run_healthy_database_checks_once_then_runs(tmp_path, monkeypatch, capsys, backfill_run):
    """Seam: _run calls db.quick_check (through the db module, so a patch is seen) exactly once, with the path of
    ./backpost.db and without immutable=True (the app may hold the live database open), before db.connect;
    then connects once and runs as before, returning 0. Watch mode on a current database checks once after
    watch mode started (the stand-in watch waits for it); backfill still checks first."""
    import backpost.__main__ as cli
    from backpost import watcher
    _engine_folder(tmp_path, monkeypatch, tmp_path / "OneDrive" / "BackpostBackup")
    _make_db(tmp_path / backup.DB_NAME)
    events = _spy_engine(monkeypatch)
    assert hasattr(db, "quick_check"), "db.quick_check is missing"
    real_check = db.quick_check
    checked = []
    ended = threading.Event()

    started = threading.Event()

    def check(path, *, immutable=False):
        if not backfill_run:
            started.wait(10.0)  # held until watch mode began, so the order below is exact
        checked.append((Path(path).resolve(), immutable))
        try:
            return real_check(path, immutable=immutable)
        finally:
            events.append("check")
            ended.set()

    def watch(*a, **k):
        events.append("watch")
        started.set()
        assert ended.wait(10.0), "the check did not run after watch mode started"

    monkeypatch.setattr(db, "quick_check", check)
    monkeypatch.setattr(cli, "START_CHECK_DELAY_S", 0.0)
    monkeypatch.setattr(watcher, "run", watch)
    assert cli._run(SimpleNamespace(backfill=backfill_run, supervised=True)) == 0
    expected = ["check", "connect", "backfill"] if backfill_run else ["connect", "watch", "check"]
    assert events == expected, events
    assert checked == [((tmp_path / backup.DB_NAME).resolve(), False)], checked
    assert "database:" not in capsys.readouterr().out


# ---------------------------------------------------------------- backup.newest_good
def test_newest_good_skips_damaged_and_incomplete_stamps(tmp_path, monkeypatch):
    """Seam: backup.newest_good(cfg) -> Path | None. Stamps newest first: one without backpost.db, one damaged,
    then a good one (the answer), then an older good one. Nothing in the target changes. Every check goes
    through db.quick_check with immutable=True."""
    assert hasattr(backup, "newest_good"), "backup.newest_good is missing"
    assert hasattr(db, "quick_check"), "db.quick_check is missing"
    real_check = db.quick_check
    checked = []

    def check(path, *, immutable=False):
        checked.append((Path(path), immutable))
        return real_check(path, immutable=immutable)

    monkeypatch.setattr(db, "quick_check", check)
    good = _make_db(tmp_path / "template.db")
    target = tmp_path / "OneDrive" / "BackpostBackup"
    oldest = _stamp(target, NOW - timedelta(days=4), good)
    middle = _stamp(target, NOW - timedelta(days=3), good)
    damaged = _stamp(target, NOW - timedelta(days=2), good)
    _damage(damaged / backup.DB_NAME)
    assert backup.newest_good(_cfg(target)) == middle
    no_db = _stamp(target, NOW - timedelta(days=1), None)  # quick_check of a missing file is None: must not win
    (target / "notes").mkdir()
    shutil.copyfile(good, target / "notes" / backup.DB_NAME)  # not a stamp name: never offered
    assert backup.newest_good(_cfg(target)) == middle
    assert _names(target) == sorted([oldest.name, middle.name, damaged.name, no_db.name, "notes"])
    shutil.copyfile(good, no_db / backup.DB_NAME)
    assert backup.newest_good(_cfg(target)) == no_db
    assert {p for p, _ in checked} == {d / backup.DB_NAME for d in (damaged, middle, no_db)}, checked
    assert all(immutable is True for _, immutable in checked), (
        "newest_good checks a stamp without immutable=True", checked)


def test_newest_good_none_without_stamp_or_target(tmp_path):
    """No stamp, only damaged stamps, or no target folder: None, and the missing target is not created."""
    assert hasattr(backup, "newest_good"), "backup.newest_good is missing"
    target = tmp_path / "OneDrive" / "BackpostBackup"
    assert backup.newest_good(_cfg(target)) is None
    assert not target.exists() and not target.parent.exists(), "newest_good created a folder"
    target.mkdir(parents=True)
    assert backup.newest_good(_cfg(target)) is None
    only = _stamp(target, NOW - timedelta(days=1), _make_db(tmp_path / "template.db"))
    _damage(only / backup.DB_NAME)
    assert backup.newest_good(_cfg(target)) is None


# ---------------------------------------------------------------- supervisor
def test_supervisor_exit_4_is_database_error_without_restart(tmp_path):
    """Seams: app_engine.EXIT_DATABASE == 4; an engine that exits 4 gives state `database_error`, label
    `Database damaged`, last_line = the engine's last line (the backup line), one start, no backoff sleep.
    The fakes are those of test_watcher_poll_and_shell.py:391-408 (synthetic engine, fake clock and sleep)."""
    assert getattr(app_engine, "EXIT_DATABASE", None) == 4, "app_engine.EXIT_DATABASE = 4 is missing"
    assert app_engine.Status(state="database_error").label == "Database damaged"
    starts = tmp_path / "exit4.starts"
    backup_line = r"database: newest good backup: C:\Backups\BackpostBackup\20261107-030000"
    body = (f"import sys\nopen({str(starts)!r}, 'a').write('x')\n"
            "print('database: check failed: DatabaseError: database disk image is malformed', flush=True)\n"
            f"print({backup_line!r}, flush=True)\nsys.exit(4)\n")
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
        # ends on the terminal state, or on a second start (today: exit 4 counts as a crash and restarts)
        assert wait_for(lambda: sup.status().state in ("database_error", "crashed") or count() > 1, 30)
        status = sup.status()
        assert status.state == "database_error", (status, count(), delays)
        assert status.label == "Database damaged"
        assert status.last_line == backup_line, status
        assert status.restart_in is None and status.rl_connected is False, status
        assert wait_for(lambda: not [t for t in set(threading.enumerate()) - before if t.is_alive()], 30), (
            "a supervisor thread is still running after exit 4")
        assert delays == [] and count() == 1, ("exit 4 restarted the engine", delays, count())
        assert sup.status().state == "database_error"
    finally:
        sup.quit()


# ---------------------------------------------------------------- backup.run
def test_backup_run_success_goes_through_part_and_rename(data, monkeypatch, capsys):
    """Seams: backup._copy_db(src, dst) and backup._copy_reports(src, dst) write into `<target>/<stamp>.part`;
    run returns `<target>/<stamp>` after the rename; no .part is left; the copy passes db.quick_check and
    sqlite's own check; `saved <stamp>` is logged."""
    seen = []
    real_copy_db, real_copy_reports = backup._copy_db, backup._copy_reports

    def copy_db(src, dst):
        seen.append(("db", Path(dst)))
        return real_copy_db(src, dst)

    def copy_reports(src, dst):
        seen.append(("reports", Path(dst)))
        return real_copy_reports(src, dst)

    monkeypatch.setattr(backup, "_copy_db", copy_db)
    monkeypatch.setattr(backup, "_copy_reports", copy_reports)
    capsys.readouterr()
    got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    lines = _backup_lines(capsys)
    final = data.target / _name(NOW)
    assert got == final, got
    assert _names(data.target) == [final.name], "something besides the stamp is left in the target"
    part = data.target / (final.name + ".part")
    assert seen == [("db", part / backup.DB_NAME), ("reports", part / "reports")], (
        "the copies were not written into <stamp>.part", seen)
    assert _sqlite_says(final / backup.DB_NAME) is None
    assert hasattr(db, "quick_check"), "db.quick_check is missing"
    assert db.quick_check(final / backup.DB_NAME) is None
    copy = sqlite3.connect(str(final / backup.DB_NAME))
    try:
        assert copy.execute("SELECT COUNT(*) FROM sample_rows").fetchone()[0] == 300
    finally:
        copy.close()
    assert (final / "reports" / "game-1.html").read_text(encoding="utf-8") == "<p>report</p>"
    assert (final / "reports" / "assets" / "app.css").is_file() and not (final / "reports" / "clips").exists()
    assert lines == [f"backup: saved {final}"], lines


@pytest.mark.parametrize("step", ["_copy_db", "_copy_reports"])
def test_backup_run_copy_step_raises_leaves_nothing(data, monkeypatch, capsys, step):
    """A copy step raises (after it wrote into the .part folder): None, one warning line, no stamp and no .part
    folder left, the earlier good stamps all still there with their databases."""
    earlier = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in range(backup.KEEP, 0, -1)]
    real = getattr(backup, step)

    def broken(src, dst):
        real(src, dst)
        raise OSError(28, "no space left on device")

    monkeypatch.setattr(backup, step, broken)
    capsys.readouterr()
    assert backup.run(_cfg(data.target), str(data.src), now=NOW) is None
    lines = _backup_lines(capsys)
    assert _names(data.target) == [p.name for p in earlier], (
        "a failed backup left a folder or removed a good stamp", _names(data.target))
    assert all((p / backup.DB_NAME).is_file() for p in earlier)
    warnings = [ln for ln in lines if "warning" in ln]
    assert len(warnings) == 1 and "no space left on device" in warnings[0], lines
    assert not [ln for ln in lines if "saved" in ln or "prune" in ln], lines
    part = _name(NOW) + ".part"
    assert any(part in ln for ln in lines if "warning" not in ln), (
        "the .part folder's path is logged before its delete", lines)


def test_backup_run_copy_fails_its_check(data, monkeypatch, capsys):
    """Seam: run calls db.quick_check through the db module on the copied database (inside the target). When
    that answers a text: None, one warning line, nothing left, nothing pruned (KEEP + 1 earlier stamps stay, although
    a saved backup would have pruned the oldest)."""
    earlier = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in range(backup.KEEP + 1, 0, -1)]
    checked = []

    def check(path, *, immutable=False):
        path = Path(path)
        checked.append((path, immutable))
        return "row 3 missing from index sample_rows_v" if data.target in path.parents else None

    monkeypatch.setattr(db, "quick_check", check, raising=False)
    capsys.readouterr()
    got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    lines = _backup_lines(capsys)
    assert got is None, ("a copy that fails its check was kept", got)
    assert [c for c in checked if data.target in c[0].parents] == [
        (data.target / (_name(NOW) + ".part") / backup.DB_NAME, True)], (
        "the copy is checked once, in its .part folder, with immutable=True", checked)
    assert _names(data.target) == [p.name for p in earlier], _names(data.target)
    warnings = [ln for ln in lines if "warning" in ln]
    assert len(warnings) == 1 and "row 3 missing from index sample_rows_v" in warnings[0], lines
    assert not [ln for ln in lines if "saved" in ln or "prune" in ln], lines


def test_backup_run_skips_when_space_is_short(data, monkeypatch, capsys):
    """Seam: run reads shutil.disk_usage(<target>).free (through the shutil module) before any folder is made.
    Need = the database file + its -wal file + the reports tree without top-level clips, in bytes. Free one byte
    below twice the need: None, `warning: skipped, <free> MB free, <need> MB needed`, no copy, no folder. Free at
    exactly twice the need: the backup runs (the 1 MB clip is not counted)."""
    Usage = collections.namedtuple("usage", "total used free")
    asked, free, copies = [], [0], []
    real_copy_db = backup._copy_db

    def copy_db(src, dst):
        copies.append(Path(dst))
        return real_copy_db(src, dst)

    monkeypatch.setattr(backup, "_copy_db", copy_db)
    monkeypatch.setattr(shutil, "disk_usage", lambda path: (asked.append(Path(path)), Usage(10 ** 12, 0, free[0]))[1])
    live = sqlite3.connect(str(data.src))
    try:
        live.execute("PRAGMA wal_autocheckpoint=0")
        live.executemany("INSERT INTO sample_rows (v) VALUES (?)", [(f"wal{i:04d}" + "y" * 200,) for i in range(50)])
        live.commit()
        wal = Path(str(data.src) + "-wal")
        assert wal.is_file() and wal.stat().st_size > 0, "the rows are not in the -wal file"
        reports = data.root / "reports"
        need = data.src.stat().st_size + wal.stat().st_size + sum(
            p.stat().st_size for p in reports.rglob("*") if p.is_file() and (reports / "clips") not in p.parents)
        assert (reports / "clips" / "x.mp4").stat().st_size == 1024 * 1024 and need < 1024 * 1024

        free[0] = 2 * need - 1
        capsys.readouterr()
        assert backup.run(_cfg(data.target), str(data.src), now=NOW) is None
        lines = _backup_lines(capsys)
        assert len(lines) == 1 and re.fullmatch(
            r"backup: warning: skipped, \d+\.\d MB free, \d+\.\d MB needed", lines[0]), lines
        assert asked and all(p in (data.target, data.target.parent) for p in asked), asked
        assert copies == [], "a copy started although space is short"
        assert not data.target.exists() or _names(data.target) == [], "a folder was created"

        free[0] = 2 * need
        got = backup.run(_cfg(data.target), str(data.src), now=NOW)
        assert got == data.target / _name(NOW), ("free == twice the need is enough", got)
        assert _names(data.target) == [_name(NOW)]
    finally:
        live.close()


@pytest.mark.parametrize("name", ["20260101-120000", "20260101-120000.part", "pre-schema-v1-v2-20260101-120000"])
def test_backup_preserves_unrelated_folders_in_a_shared_destination(data, name):
    """A timestamp alone must not let regular, temporary or nightly cleanup delete unrelated folders."""
    folder = data.target / name
    photos = folder / "photos"
    photos.mkdir(parents=True)
    note = photos / "index.txt"
    note.write_bytes(b"Family album")
    assert backup.run(_cfg(data.target), data.src, now=NOW, prune_pre_schema=True) == data.target / _name(NOW)
    assert note.read_bytes() == b"Family album"
    assert _names(folder) == ["photos"]


def test_backup_unmarked_copies_require_the_exact_legacy_layout(data):
    """Old regular copies rotate only with the database, reports and no other entries. Recovery stays read-only."""
    cfg = _cfg(data.target)
    oldest = data.target / _name(NOW - timedelta(days=10))
    mixed = data.target / _name(NOW - timedelta(days=9))
    recent = data.target / _name(NOW - timedelta(hours=2))
    db_only = data.target / _name(NOW - timedelta(hours=1))
    for folder in (oldest, mixed, recent, db_only):
        folder.mkdir(parents=True)
        shutil.copyfile(data.src, folder / backup.DB_NAME)
        if folder != db_only:
            shutil.copytree(data.root / "reports" / "assets", folder / "reports")
    (mixed / "photos").mkdir()
    assert backup.newest_good(cfg, now=NOW) == db_only
    saved = []
    for days in range(backup.KEEP - 1, -1, -1):
        when = NOW - timedelta(days=days)
        saved.append(_name(when))
        assert backup.run(cfg, data.src, now=when) == data.target / saved[-1]
    assert _names(data.target) == sorted([mixed.name, recent.name, db_only.name] + saved[1:])
    assert (mixed / "photos").is_dir() and _names(db_only) == [backup.DB_NAME]
    for folder in (mixed, recent, db_only):
        assert (folder / backup.DB_NAME).read_bytes() == data.src.read_bytes()


def test_cleanup_refuses_an_invalid_marker_or_unrelated_contents(data, capsys):
    """A partial copy can lose its marker, or a user can put other folders beside the database."""
    lost, wrong, invalid, mixed = [_stamp(data.target, NOW - timedelta(days=k), None) for k in range(1, 5)]
    db.backup_marker(lost).unlink()
    (lost / "reports").mkdir()
    db.backup_marker(wrong).rename(wrong / db.backup_marker(lost).name)
    db.backup_marker(invalid).write_bytes(b"notes")
    (mixed / "photos").mkdir()
    capsys.readouterr()
    for folder in (lost, wrong, invalid, mixed):
        assert not backup._remove(data.target, folder, "prune")
        lines = _backup_lines(capsys)
        assert len(lines) == 1 and "refused" in lines[0] and str(folder) in lines[0]
        assert folder.is_dir()
    assert (mixed / "photos").is_dir()


def test_backup_run_removes_stale_parts_only(data, capsys):
    """Only an old part from our writer can go. An unmarked one with a database and a young one stay."""
    stale = data.target / (_name(NOW - timedelta(hours=2)) + ".part")
    young = data.target / (_name(NOW - timedelta(minutes=10)) + ".part")
    for part in (stale, young):
        part.mkdir(parents=True)
        db.backup_marker(part).touch()
        (part / backup.DB_NAME).write_bytes(b"half a copy")
    foreign = data.target / (_name(NOW - timedelta(days=2)) + ".part")
    foreign.mkdir()
    (foreign / "reports").mkdir()
    shutil.copyfile(data.src, foreign / backup.DB_NAME)
    capsys.readouterr()
    got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    lines = _backup_lines(capsys)
    assert got == data.target / _name(NOW), got
    assert not stale.exists(), "a .part folder 2 hours old was left"
    assert (young / backup.DB_NAME).read_bytes() == b"half a copy", "a .part 10 minutes old was touched"
    assert (foreign / backup.DB_NAME).read_bytes() == data.src.read_bytes()
    assert _names(data.target) == sorted([_name(NOW), young.name, foreign.name]), _names(data.target)
    assert any(str(stale) in ln for ln in lines), ("the stale .part is logged before its delete", lines)
    assert not any(young.name in ln for ln in lines), lines


def test_backup_keep_count_prunes_older_copies_and_keeps_pre_schema(data, capsys):
    """Owner pin of the backup retention count (owner choice: 3 regular copies, 2 pre-schema copies).
    With 5 existing complete stamps and 2 pre-schema copies, the next backup saves the new copy, prunes the
    3 oldest regular stamps down to 3, leaves both pre-schema copies intact, and copies_info reports keep=3."""
    assert backup.KEEP == 3
    assert backup.KEEP_PRE_SCHEMA == 2
    earlier = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in range(5, 0, -1)]
    pre_schema = []
    for label, days_ago in (("v7-v8", 12), ("v8-v9", 6)):
        folder = data.target / f"{db.SCHEMA_BACKUP_PREFIX}{label}-{_name(NOW - timedelta(days=days_ago))}"
        folder.mkdir(parents=True)
        shutil.copyfile(data.src, folder / backup.DB_NAME)
        pre_schema.append(folder)
    capsys.readouterr()
    got = backup.run(_cfg(data.target), str(data.src), now=NOW, prune_pre_schema=True)
    lines = _backup_lines(capsys)
    assert got == data.target / _name(NOW), (got, lines)
    kept_stamps = [earlier[-2].name, earlier[-1].name, _name(NOW)]
    assert _names(data.target) == sorted(kept_stamps + [p.name for p in pre_schema]), _names(data.target)
    assert all(p.is_dir() and (p / backup.DB_NAME).is_file() for p in pre_schema)
    info = backup.copies_info(_cfg(data.target), root=data.root, now=NOW + timedelta(hours=12),
                              form=SimpleNamespace(hour12=True, month_first=True))
    assert info["keep"] == 3
    assert [c["name"] for c in info["copies"]] == list(reversed(kept_stamps))


def test_backup_prune_counts_complete_stamps_only(data, tmp_path, monkeypatch, capsys):
    """Through run (so no signature of _prune is assumed; deletes go through shutil.rmtree, as
    test_backup_copies_an_open_wal_database_and_prunes_a_read_only_copy in tests/test_session_close_slow.py
    already pins). Before: KEEP complete stamps
    (days -KEEP..-1), 2 incomplete ones older than 1 hour that sort among them, 1 incomplete 10 minutes old.
    The run adds one more complete stamp. After: the 2 old incomplete and the oldest complete are gone, each
    logged before its delete; KEEP complete stamps stay; the young incomplete one, a folder with another name,
    a stamp-named file and two junctions with a stamp name and a .part name are never touched."""
    import _winapi
    complete = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in range(backup.KEEP, 0, -1)]
    incomplete = [_stamp(data.target, NOW - timedelta(days=2, hours=12), None),
                  _stamp(data.target, NOW - timedelta(days=1, hours=12), None)]
    (incomplete[0] / "reports").mkdir()
    (incomplete[0] / "reports" / "game-1.html").write_text("<p>half</p>", encoding="utf-8")
    young = _stamp(data.target, NOW - timedelta(minutes=10), None)
    other = data.target / "notes"
    other.mkdir()
    (other / "keep.txt").write_text("keep", encoding="utf-8")
    short = data.target / "20261001-0300"
    short.mkdir()
    stamp_file = data.target / _name(NOW - timedelta(days=30))
    stamp_file.write_bytes(b"a file with a stamp name")
    outside = tmp_path / "outside"
    outside.mkdir()
    shutil.copyfile(data.src, outside / backup.DB_NAME)
    links = [data.target / _name(NOW - timedelta(days=40)), data.target / (_name(NOW - timedelta(days=41)) + ".part")]
    for link in links:
        _winapi.CreateJunction(str(outside), str(link))
    try:
        assert all(os.path.isjunction(link) and (link / backup.DB_NAME).is_file() for link in links)
        real_rmtree = shutil.rmtree
        removed, logged = [], []

        def rmtree_spy(path, *a, **k):
            logged.extend(_backup_lines(capsys))
            removed.append((Path(path).name, any(str(path) in ln for ln in logged)))
            return real_rmtree(path, *a, **k)

        monkeypatch.setattr(shutil, "rmtree", rmtree_spy)
        capsys.readouterr()
        got = backup.run(_cfg(data.target), str(data.src), now=NOW)
        monkeypatch.setattr(shutil, "rmtree", real_rmtree)
        logged.extend(_backup_lines(capsys))
        assert got == data.target / _name(NOW), (got, logged)
        kept = [p.name for p in complete[1:]] + [_name(NOW)]
        untouched = [young.name, other.name, short.name, stamp_file.name] + [link.name for link in links]
        assert _names(data.target) == sorted(kept + untouched), _names(data.target)
        assert all((data.target / name / backup.DB_NAME).is_file() for name in kept)
        gone = sorted([complete[0].name] + [p.name for p in incomplete])
        assert sorted(name for name, _ in removed) == gone, ("the wrong folders were deleted", removed)
        assert all(seen for _, seen in removed), ("a delete was not logged first", removed, logged)
        assert not [ln for ln in logged if "failed" in ln], logged
        assert (other / "keep.txt").read_text(encoding="utf-8") == "keep"
        assert stamp_file.read_bytes() == b"a file with a stamp name"
        assert all(os.path.isjunction(link) for link in links), "a junction was replaced or removed"
        assert _names(outside) == [backup.DB_NAME], "a delete or a write went through a junction"
        assert _sqlite_says(outside / backup.DB_NAME) is None
    finally:
        for link in links:  # the junction itself only, never its target (os.rmdir does not follow it)
            if os.path.isjunction(link):
                os.rmdir(link)


def test_backup_relative_folder_still_prunes(data, tmp_path, monkeypatch, capsys):
    """A backup folder given relative to the data root. With KEEP + 1 complete old stamps
    and one empty unmarked .part, run returns the new stamp as an absolute path, keeps the .part, prunes down to
    the KEEP newest complete stamps and logs no `refused` line; newest_good with the same config returns the newest
    good stamp as an absolute path. It is read against the database's folder, never the working folder (the
    nightly task has none of its own); enabled, run and newest_good name the same folder."""
    elsewhere = tmp_path / "System32"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # a working folder that is not the data root
    relative = Path("..") / "OneDrive" / "BackpostBackup"
    assert not relative.is_absolute() and (data.root / relative).resolve() == data.target.resolve()
    cfg = _cfg(relative)
    earlier = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in range(backup.KEEP + 1, 0, -1)]
    stale = data.target / (_name(NOW - timedelta(hours=2)) + ".part")
    stale.mkdir()
    capsys.readouterr()
    got = backup.run(cfg, str(data.src), now=NOW)
    lines = _backup_lines(capsys)
    assert got is not None and Path(got).resolve() == (data.target / _name(NOW)).resolve(), (got, lines)
    assert not [ln for ln in lines if "refused" in ln or "failed" in ln], lines
    assert _names(data.target) == [p.name for p in earlier[2:]] + [stale.name, _name(NOW)], (
        f"a relative backup folder was not pruned to {backup.KEEP}", _names(data.target), lines)
    assert Path(got).is_absolute(), ("run did not make the target absolute", got)
    assert sum("saved " in ln for ln in lines) == 1 and not [ln for ln in lines if "warning" in ln], lines
    for gone in earlier[:2]:  # each delete is logged with the absolute path
        assert any(str(gone) in ln for ln in lines), ("a delete was not logged", gone, lines)

    good = backup.newest_good(cfg, root=data.root)
    assert good is not None and good.resolve() == (data.target / _name(NOW)).resolve(), good
    assert good.is_absolute(), ("newest_good did not make the target absolute", good)
    _damage(data.target / _name(NOW) / backup.DB_NAME)
    assert backup.newest_good(cfg, root=data.root).resolve() == earlier[-1].resolve()
    assert _sidecars(data.target) == []
    assert _names(elsewhere) == [], "nothing is written under the working folder"
    on = SimpleNamespace(backup_dir=str(relative), backup=None)  # no key: on because the folder holds copies
    assert backup.enabled(on, data.root) is True


def test_catch_up_reads_a_relative_backup_folder_against_the_data_root(data, tmp_path, monkeypatch):
    """The start catch-up and the nightly task copy into the folder enabled() looked at."""
    elsewhere = tmp_path / "System32"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    (elsewhere / "backups").mkdir()  # the same relative name under the working folder must stay empty
    (data.root / "backups").mkdir()
    cfg = SimpleNamespace(backup_dir="backups", backup=True)
    got = backup.catch_up(cfg, str(data.src), now=NOW)
    assert got == data.root / "backups" / _name(NOW), got
    assert _names(elsewhere / "backups") == []


# --- no copy of an empty or fallback database over real copies -----------------------------------------------
def _with_replays(path: Path, rows: int) -> Path:
    """A database copy whose `replays` table holds `rows` made-up rows (only the path column is filled)."""
    con = sqlite3.connect(path)
    try:
        con.executemany("INSERT INTO replays (path) VALUES (?)", [(f"C:/made-up/replay-{i}.replay",) for i in range(rows)])
        con.commit()
    finally:
        con.close()
    return path


def test_backup_refuses_an_empty_database_over_copies_with_replays(data, tmp_path, capsys):
    full = _with_replays(shutil.copyfile(data.src, tmp_path / "full.db"), 3)
    stamps = [_stamp(data.target, NOW - timedelta(days=k), full) for k in range(backup.KEEP, 0, -1)]
    before = {p.name: (p / backup.DB_NAME).read_bytes() for p in stamps}
    capsys.readouterr()
    assert backup.run(_cfg(data.target), str(data.src), now=NOW) is None  # data.src has no replays
    lines = _backup_lines(capsys)
    assert _names(data.target) == sorted(before), ("an empty copy was saved or a real copy pruned", lines)
    assert {p.name: (p / backup.DB_NAME).read_bytes() for p in stamps} == before
    assert [ln for ln in lines if "has no replays" in ln and stamps[-1].name in ln], lines
    # The same database with replays is copied as before
    _with_replays(data.src, 1)
    assert backup.run(_cfg(data.target), str(data.src), now=NOW) == data.target / _name(NOW)


def test_backup_with_empty_copies_only_still_runs(data):
    """A new install: an empty database and empty copies. The guard does not stop it."""
    _stamp(data.target, NOW - timedelta(days=1), data.src)
    assert backup.run(_cfg(data.target), str(data.src), now=NOW) == data.target / _name(NOW)


def test_backup_skips_while_settings_name_a_missing_data_folder(data, tmp_path, monkeypatch, capsys):
    """settings.json names a data folder that is not there: no copy (of the default folder's database) runs,
    and no old copy is pruned."""
    local = tmp_path / "local"
    (local / brand.STATE_FOLDER).mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    gone = tmp_path / "drive-e" / "Backpost"
    (local / brand.STATE_FOLDER / "settings.json").write_text(json.dumps({"data_root": str(gone)}), encoding="utf-8")
    stamps = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in range(backup.KEEP, 0, -1)]
    capsys.readouterr()
    assert backup.run(_cfg(data.target), str(data.src), now=NOW) is None
    lines = _backup_lines(capsys)
    assert _names(data.target) == [p.name for p in stamps], lines
    assert [ln for ln in lines if str(gone) in ln and "was not found" in ln], lines
    assert backup.catch_up(_cfg(data.target), str(data.src), now=NOW + timedelta(days=3)) is None
    assert _names(data.target) == [p.name for p in stamps]


# --- copies dated in the future (a clock that was set ahead) -------------------------------------------------
def test_backup_prune_keeps_future_copies_and_does_not_count_them(data, capsys):
    real = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in range(backup.KEEP, 0, -1)]
    ahead = [_stamp(data.target, NOW + timedelta(days=k), data.src) for k in (30, 31, 32, 33, 34, 35, 36)]
    capsys.readouterr()
    got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    lines = _backup_lines(capsys)
    assert got == data.target / _name(NOW), lines
    assert _names(data.target) == sorted([p.name for p in real[1:]] + [_name(NOW)] + [p.name for p in ahead]), (
        "a future copy counted toward KEEP, or the new copy was pruned", _names(data.target), lines)
    assert [ln for ln in lines if ln.startswith("backup: 7 copies dated more than 1 day after now")], lines
    # A stamp up to 1 day ahead (a small clock drift) is a real copy
    assert backup._future(_name(NOW + timedelta(hours=23)), NOW) is False
    assert backup._future(_name(NOW + timedelta(days=1, seconds=1)), NOW) is True


def test_newest_good_offers_a_real_copy_before_a_future_one(data):
    real = _stamp(data.target, NOW - timedelta(days=2), data.src)
    _stamp(data.target, NOW + timedelta(days=30), data.src)
    assert backup.newest_good(_cfg(data.target), now=NOW) == real
    assert backup.newest_good(_cfg(data.target), now=NOW, future=False) == real


def test_catch_up_ignores_a_future_copy_for_the_age(data):
    _stamp(data.target, NOW - timedelta(days=3), data.src)
    _stamp(data.target, NOW + timedelta(days=30), data.src)
    assert backup.catch_up(_cfg(data.target), str(data.src), now=NOW) == data.target / _name(NOW)


# --- the nightly task registration ---------------------------------------------
# The nightly task \BackpostBackup: registered at each supervised frozen start, then checked with a query. A fake
# schtasks: no real task.
_TASK_XML = ('<?xml version="1.0" encoding="UTF-16"?>\n<Task><Actions Context="Author"><Exec>'
             '<Command>{cmd}</Command><Arguments>backup</Arguments></Exec></Actions></Task>\n')


class _FakeSchtasks:
    """subprocess.run for backup.py: a task table, every call and log line in one ordered event list."""

    def __init__(self, tasks, create_rc=0, query_new_rc=None, delete_rc=0):
        self.tasks, self.create_rc, self.query_new_rc, self.delete_rc = dict(tasks), create_rc, query_new_rc, delete_rc
        self.events = []
        self.xml_seen = []  # (path, raw bytes) of each /Create /XML file, read during the call

    def __call__(self, argv, **kw):
        argv = list(argv)
        assert argv[0] == "schtasks", argv  # never anything else
        self.events.append(("run", argv))
        verb, name = argv[1], argv[argv.index("/TN") + 1]
        rc, out = 0, b""
        if verb == "/Create":
            rc = self.create_rc
            if "/XML" in argv:
                path = Path(argv[argv.index("/XML") + 1])
                raw = path.read_bytes()
                self.xml_seen.append((path, raw))
                if rc == 0:
                    self.tasks[name] = re.search(r"<Command>(.*?)</Command>", raw.decode("utf-16")).group(1)
            elif rc == 0:
                self.tasks[name] = argv[argv.index("/TR") + 1]
        elif verb == "/Query":
            rc = 0 if name in self.tasks else 1
            if name == backup.TASK_NAME and self.query_new_rc is not None:
                rc = self.query_new_rc
            if rc == 0 and "/XML" in argv:
                out = "﻿" + _TASK_XML.format(cmd=self.tasks[name])
                out = out.encode("utf-16-le")  # schtasks /XML writes UTF-16
        elif verb == "/Delete":
            rc = self.delete_rc
            if rc == 0:
                self.tasks.pop(name, None)
        text = kw.get("text")
        return SimpleNamespace(returncode=rc, stdout=(out.decode("utf-16") if text and out else ("" if text else out)),
                               stderr="" if text else b"")

    def runs(self, verb):
        return [e[1] for e in self.events if e[0] == "run" and e[1][1] == verb]


@pytest.fixture
def task_world(tmp_path, monkeypatch):
    """(local, fake factory): LOCALAPPDATA in tmp_path; the fake replaces subprocess.run and backup._log."""
    local = tmp_path / "Local"
    (local / brand.INSTALL_FOLDER / "current").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local))

    def make(tasks, **kw):
        fake = _FakeSchtasks(tasks, **kw)
        monkeypatch.setattr(backup.subprocess, "run", fake)
        monkeypatch.setattr(backup, "_log", lambda line: fake.events.append(("log", line)))
        return fake
    return local, make


def _engine(local):
    return local / brand.INSTALL_FOLDER / "current" / "backpost-engine.exe"


def test_task_registered_then_queried(task_world):
    local, make = task_world
    fake = make({})
    new_exe = _engine(local)
    assert backup.ensure_task(new_exe) is True, fake.events
    runs = [e[1] for e in fake.events if e[0] == "run"]
    assert [r[1] for r in runs] == ["/Create", "/Query"], runs
    assert runs[0][runs[0].index("/TN") + 1] == "BackpostBackup" and "/XML" in runs[0], runs[0]
    assert str(new_exe) in fake.tasks["BackpostBackup"], fake.tasks
    assert runs[1] == ["schtasks", "/Query", "/TN", "BackpostBackup"], runs[1]
    # A clean register says so in one line (the outcome is read in the engine log)
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert logs == [f"task BackpostBackup registered for {new_exe}"], logs


def test_task_not_registered_is_not_queried(task_world):
    local, make = task_world
    fake = make({}, create_rc=1)
    assert backup.ensure_task(_engine(local)) is False
    assert fake.runs("/Query") == [] and fake.tasks == {}, fake.events
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert logs[-1] == "task BackpostBackup not registered", logs


def test_task_that_does_not_query_is_reported(task_world):
    local, make = task_world
    fake = make({}, query_new_rc=1)
    assert backup.ensure_task(_engine(local)) is False
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert logs == ["task BackpostBackup does not query (exit 1)"], logs


def _backup_on_at_start(monkeypatch, tmp_path):
    """The start reads config.yaml first; here a config with backup on, in a tmp data root."""
    from backpost import config, frozen
    monkeypatch.setattr(frozen, "data_root", lambda *a: tmp_path)
    monkeypatch.setattr(config, "load", lambda path: _cfg(tmp_path / "OneDrive" / "BackpostBackup"))


def test_supervised_start_registers_the_task_frozen_only(monkeypatch, tmp_path):
    import backpost.__main__ as main_mod
    from backpost import playback
    _backup_on_at_start(monkeypatch, tmp_path)
    started = threading.Event()
    seen = []
    monkeypatch.setattr(backup, "ensure_task", lambda exe: seen.append(exe) or started.set())
    monkeypatch.setattr(backup, "catch_up", lambda *a, **k: None)  # never a real backup here
    monkeypatch.setattr(main_mod, "CATCH_UP_DELAY_S", 0.0)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    main_mod._register_backup_task()
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("BACKPOST_SCHTASKS", raising=False)
    main_mod._register_backup_task()
    assert not started.wait(0.3) and seen == [], "dev, or replica without its fake schtasks, must not touch Task Scheduler"
    monkeypatch.delenv("BACKPOST_REPLICA")
    main_mod._register_backup_task()
    assert started.wait(5) and seen == [Path(sys.executable)], seen
    for thread in [t for t in threading.enumerate() if t.name == "backpost-backup-task"]:
        thread.join(5)  # done before the patched catch_up is undone


def test_replica_start_registers_the_task_only_with_the_fake(monkeypatch, tmp_path):
    """Under BACKPOST_REPLICA=1 the supervised start registers the task only when BACKPOST_SCHTASKS names an existing
    absolute file (the replica's fake); a relative or missing hook keeps it off."""
    import backpost.__main__ as main_mod
    from backpost import playback
    _backup_on_at_start(monkeypatch, tmp_path)
    started, seen = threading.Event(), []
    monkeypatch.setattr(backup, "ensure_task", lambda exe: seen.append(exe) or started.set())
    caught = []
    monkeypatch.setattr(backup, "catch_up", lambda *a, **k: caught.append(a))  # never in the replica
    monkeypatch.setattr(main_mod, "CATCH_UP_DELAY_S", 0.0)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    fake = tmp_path / "schtasks.cmd"
    for bad in ("schtasks.cmd", str(tmp_path / "missing.cmd"), ""):
        monkeypatch.setenv("BACKPOST_SCHTASKS", bad)
        main_mod._register_backup_task()
    assert not started.wait(0.3) and seen == [], seen
    fake.write_bytes(b"@echo off\r\n")
    monkeypatch.setenv("BACKPOST_SCHTASKS", str(fake))
    main_mod._register_backup_task()
    assert started.wait(5) and seen == [Path(sys.executable)], seen
    for thread in [t for t in threading.enumerate() if t.name == "backpost-backup-task"]:
        thread.join(5)
    assert caught == [], caught


@pytest.mark.parametrize("app_beside", [True, False], ids=["windowed exe beside", "engine only"])
def test_the_task_runs_the_windowed_exe_beside_the_engine(task_world, monkeypatch, tmp_path, app_beside):
    """The nightly task runs brand.APP_EXE beside the engine (windowed: no console window opens at 03:00 or at a
    missed run's late start); a copy without that file keeps the engine, never a path that does not exist. A task of
    an earlier start that ran the engine is replaced at the next start (/F), and its command lies inside the install
    (backup off removes it)."""
    import backpost.__main__ as main_mod
    from backpost import playback
    local, make = task_world
    engine = _engine(local)
    engine.write_bytes(b"MZ")
    app_exe = engine.with_name(brand.APP_EXE)
    if app_beside:
        app_exe.write_bytes(b"MZ")
    fake = make({backup.TASK_NAME: f'"{engine}"'})  # the command of an earlier release
    _backup_on_at_start(monkeypatch, tmp_path)
    monkeypatch.setattr(backup, "catch_up", lambda *a, **k: None)  # never a real backup here
    monkeypatch.setattr(main_mod, "CATCH_UP_DELAY_S", 0.0)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(engine))
    main_mod._register_backup_task()
    for thread in [t for t in threading.enumerate() if t.name == "backpost-backup-task"]:
        thread.join(5)
    want = app_exe if app_beside else engine
    created = fake.runs("/Create")
    assert len(created) == 1 and "/F" in created[0], fake.events
    assert fake.tasks == {backup.TASK_NAME: f'"{want}"'}, fake.tasks
    assert backup.inside_install(fake.tasks[backup.TASK_NAME]), fake.tasks


def test_schtasks_hook_is_dead_outside_the_replica(task_world, tmp_path, monkeypatch):
    """A normal install never runs another program through BACKPOST_SCHTASKS: without BACKPOST_REPLICA=1 every
    schtasks call runs "schtasks" itself, even when the hook names an existing absolute file."""
    local, make = task_world
    other = tmp_path / "evil.exe"
    other.write_bytes(b"MZ")
    monkeypatch.setenv("BACKPOST_SCHTASKS", str(other))
    for flag in (None, "0", "", "true", " 1"):
        if flag is None:
            monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
        else:
            monkeypatch.setenv("BACKPOST_REPLICA", flag)
        assert backup.schtasks_program() == "schtasks", flag
        fake = make({})  # asserts argv[0] == "schtasks" on every call
        assert backup.ensure_task(_engine(local)) is True, flag
        assert all(e[1][0] == "schtasks" for e in fake.events if e[0] == "run"), fake.events


@pytest.mark.parametrize("hook", ["unset", "relative", "missing"])
def test_replica_without_the_fake_never_runs_schtasks(task_world, tmp_path, monkeypatch, hook):
    """Under the replica flag with no usable hook no process starts at all: the real schtasks is never run."""
    local, make = task_world
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    if hook == "unset":
        monkeypatch.delenv("BACKPOST_SCHTASKS", raising=False)
    else:
        monkeypatch.setenv("BACKPOST_SCHTASKS", "schtasks.cmd" if hook == "relative" else str(tmp_path / "no.cmd"))
    fake = make({})
    assert backup.schtasks_program() is None
    assert backup.ensure_task(_engine(local)) is False
    assert [e for e in fake.events if e[0] == "run"] == [] and fake.tasks == {}, fake.events
    assert backup._schtasks("/Query", "/TN", backup.TASK_NAME) == (None, b"")


def test_backup_default_folder(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    cfg = SimpleNamespace(backup_dir=None)
    assert backup.target_dir(cfg) == home / "OneDrive" / "BackpostBackup"
    assert backup.target_dir(SimpleNamespace(backup_dir=str(tmp_path / "mine"))) == tmp_path / "mine"  # config wins
    assert not (home / "OneDrive").exists()  # reads only


# --- the nightly task makes up a missed run, logs its lines; the app catches up at start ----------------------
_MIT = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"


def _xml_settings(raw: bytes) -> dict:
    """Each leaf of the task XML (UTF-16 bytes as written) by its path without the namespace."""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(raw)
    found = {}

    def walk(node, prefix):
        for child in node:
            path = f"{prefix}/{child.tag.replace(_MIT, '')}"
            if len(child):
                walk(child, path)
            else:
                found[path] = (child.text or "").strip()
    walk(root, "")
    return found


def test_task_is_created_from_an_xml_with_each_setting(task_world, tmp_path):
    local, make = task_world
    fake = make({})
    state = tmp_path / "state"
    exe = tmp_path / "A & B dir" / "backpost-engine.exe"
    assert backup.register_task(exe, state_dir=state) is True, fake.events
    runs = [e[1] for e in fake.events if e[0] == "run"]
    xml_file = state / backup.TASK_XML_FILE
    assert runs == [["schtasks", "/Create", "/F", "/TN", "BackpostBackup", "/XML", str(xml_file)]], runs
    (path, raw), = fake.xml_seen
    assert path == xml_file and raw[:2] == b"\xff\xfe", raw[:8]  # UTF-16 LE with a BOM
    text = raw.decode("utf-16")
    assert "A &amp; B dir" in text and "A & B" not in text, text  # the exe path is XML-escaped
    got = _xml_settings(raw)
    assert got["/Triggers/CalendarTrigger/StartBoundary"].endswith("T03:00:00"), got
    assert got["/Triggers/CalendarTrigger/ScheduleByDay/DaysInterval"] == "1"
    want = {"StartWhenAvailable": "true", "DisallowStartIfOnBatteries": "false", "StopIfGoingOnBatteries": "false",
            "WakeToRun": "false", "MultipleInstancesPolicy": "IgnoreNew", "ExecutionTimeLimit": "PT1H",
            "Hidden": "false"}
    assert {k: got[f"/Settings/{k}"] for k in want} == want, got
    assert got["/Principals/Principal/LogonType"] == "InteractiveToken", got
    assert got["/Principals/Principal/RunLevel"] == "LeastPrivilege", got
    assert got["/Actions/Exec/Command"] == f'"{exe}"' and got["/Actions/Exec/Arguments"] == "backup", got
    assert backup._task_command(text) == f'"{exe}"'
    assert not xml_file.exists() and state.is_dir() and list(state.iterdir()) == []  # gone after success


@pytest.mark.parametrize("how", ["exit", "raises"])
def test_task_xml_gone_after_a_failed_create(task_world, tmp_path, monkeypatch, how):
    local, make = task_world
    fake = make({}, create_rc=1)
    if how == "raises":
        def boom(argv, **kw):
            fake(argv, **kw)  # reads the file while it exists
            raise OSError("nightly schtasks gone")
        monkeypatch.setattr(backup.subprocess, "run", boom)
    state = tmp_path / "state"
    assert backup.register_task(tmp_path / "x" / "backpost-engine.exe", state_dir=state) is False
    assert len(fake.xml_seen) == 1 and not (state / backup.TASK_XML_FILE).exists(), fake.xml_seen
    runs = [e[1] for e in fake.events if e[0] == "run"]
    assert "/XML" in runs[0] and "/TR" in runs[1], runs  # the /TR fallback after the XML create
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert logs[0].startswith("task XML refused") and logs[-1].startswith("task not registered"), logs


def test_task_xml_fallback_when_the_xml_create_fails_once(task_world, tmp_path, monkeypatch):
    local, make = task_world
    fake = make({})
    calls = []

    def first_fails(argv, **kw):
        calls.append(argv)
        out = fake(argv, **kw)
        return SimpleNamespace(returncode=1, stdout="", stderr="nightly bad xml") if len(calls) == 1 else out
    monkeypatch.setattr(backup.subprocess, "run", first_fails)
    exe = tmp_path / "x" / "backpost-engine.exe"
    assert backup.register_task(exe, state_dir=tmp_path / "state") is True
    assert "/XML" in calls[0] and calls[1][calls[1].index("/TR") + 1] == f'"{exe}" backup', calls


def test_task_xml_delete_only_that_exact_file(tmp_path, monkeypatch):
    lines = []
    monkeypatch.setattr(backup, "_log", lines.append)
    state = tmp_path / "state"
    state.mkdir()
    other = state / "settings.json"
    other.write_text("{}", encoding="utf-8")
    backup._remove_task_xml(state, other)  # not the task XML name
    backup._remove_task_xml(state, tmp_path / backup.TASK_XML_FILE)  # the right name, another folder
    (tmp_path / backup.TASK_XML_FILE).write_text("x", encoding="utf-8")
    backup._remove_task_xml(state, tmp_path / backup.TASK_XML_FILE)
    rel = Path("state") / backup.TASK_XML_FILE
    backup._remove_task_xml(Path("state"), rel)  # a relative folder: nothing removed
    (state / backup.TASK_XML_FILE).mkdir()
    backup._remove_task_xml(state, state / backup.TASK_XML_FILE)  # a folder by that name stays
    assert other.is_file() and (tmp_path / backup.TASK_XML_FILE).is_file() and (state / backup.TASK_XML_FILE).is_dir()
    (state / backup.TASK_XML_FILE).rmdir()
    (state / backup.TASK_XML_FILE).write_text("x", encoding="utf-8")
    backup._remove_task_xml(state, state / backup.TASK_XML_FILE)
    assert not (state / backup.TASK_XML_FILE).exists() and other.is_file()
    assert backup._task_xml_path("") is None and backup._task_xml_path("state") is None
    assert backup._task_xml_path(state) == state / backup.TASK_XML_FILE


def test_relative_state_folder_writes_no_xml(task_world, tmp_path):
    local, make = task_world
    fake = make({})
    assert backup.register_task(tmp_path / "x" / "backpost-engine.exe", state_dir="state") is True
    runs = [e[1] for e in fake.events if e[0] == "run"]
    assert len(runs) == 1 and "/TR" in runs[0] and fake.xml_seen == [], runs


def test_task_command_reads_both_forms(tmp_path):
    exe = tmp_path / "Local" / "BackpostApp" / "current & x" / "backpost-engine.exe"
    new = backup._decode(backup.task_xml(exe).encode("utf-16"))
    escaped = str(exe).replace("&", "&amp;")
    r19 = ('<?xml version="1.0" encoding="UTF-16"?>\r\n<Task version="1.2" '
           'xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task"><Actions Context="Author"><Exec>'
           f'<Command>&quot;{escaped}&quot;</Command><Arguments>backup</Arguments></Exec></Actions></Task>\r\n')
    r19_bytes = b"\xff\xfe" + r19.encode("utf-16-le")
    for xml in (new, backup._decode(r19_bytes)):
        assert backup._task_command(xml) == f'"{exe}"', xml


def _windowed_backup_run(monkeypatch):
    """`Backpost.exe backup` (the task's command, backup.task_exe) as the windowed exe runs it: packaging/entry.py
    main(["backup"]) with no stdout and no stderr. The window, tray, pipe and single-instance code fail the test if
    reached."""
    import importlib.util
    from backpost import app, lock, webview_check
    entry_py = Path(app.__file__).parents[1] / "packaging" / "entry.py"
    spec = importlib.util.spec_from_file_location("entry_backup_run", entry_py)
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    reached = []
    for mod, name in ((app, "run"), (app, "acquire_or_signal"), (webview_check, "ensure_webview2")):
        monkeypatch.setattr(mod, name, lambda *a, _name=name, **k: reached.append(_name))
    real_acquire = lock.acquire

    def acquire(path=lock.LOCK_FILE):  # backup.run's own RUN_LOCK is fine; the watcher's instance lock is not
        if Path(path).name == lock.LOCK_FILE:
            reached.append("instance lock")
        return real_acquire(path)
    monkeypatch.setattr(lock, "acquire", acquire)
    for name in ("stdout", "stderr", "__stdout__", "__stderr__"):
        monkeypatch.setattr(sys, name, None)

    def run():
        code = entry.main(["backup"])
        assert reached == [], f"backup reached {reached}"
        return code
    return run


@pytest.mark.parametrize("windowed", [False, True], ids=["engine", "windowed exe"])
def test_nightly_lines_reach_the_engine_log(data, tmp_path, monkeypatch, windowed):
    import backpost.__main__ as main_mod
    from backpost import app, config, frozen
    logs = tmp_path / "logs"
    monkeypatch.setattr(frozen, "data_root", lambda *a: data.root)
    monkeypatch.setattr(app, "_logs_dir", lambda root: logs)
    monkeypatch.setattr(config, "load", lambda path: _cfg(data.target))
    run_backup = _windowed_backup_run(monkeypatch) if windowed else main_mod.run_backup
    assert run_backup() == 0
    text = "".join(p.read_text(encoding="utf-8") for p in sorted(logs.glob("engine-*.txt")))
    lines = [ln.split(" ", 1)[1] for ln in text.splitlines()]
    assert lines[0] == "backup: nightly run" and lines[-1].startswith("backup: saved "), lines
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\S+ backup: nightly run", text.splitlines()[0]), text  # the engine's stamp
    assert backup._sink is None  # the engine process logs to stdout only
    # A second run appends; a failing sink never raises
    assert run_backup() in (0, 1)
    assert "".join(p.read_text(encoding="utf-8") for p in logs.glob("engine-*.txt")).startswith(text)
    backup.set_sink(lambda line: 1 / 0)
    try:
        backup._log("nightly sink fails")
    finally:
        backup.set_sink(None)


def test_nightly_config_error_is_logged(data, tmp_path, monkeypatch):
    import backpost.__main__ as main_mod
    from backpost import app, config, frozen
    logs = tmp_path / "logs"
    monkeypatch.setattr(frozen, "data_root", lambda *a: data.root)
    monkeypatch.setattr(app, "_logs_dir", lambda root: logs)

    def bad(path):
        raise config.ConfigError("nightly broken yaml")
    monkeypatch.setattr(config, "load", bad)
    assert main_mod.run_backup() == 1
    text = "".join(p.read_text(encoding="utf-8") for p in logs.glob("engine-*.txt"))
    assert "backup: warning: skipped, nightly broken yaml" in text, text


def test_a_nightly_failure_is_one_line_never_a_traceback(data, tmp_path, monkeypatch):
    """The windowed exe shows an unhandled exception in a dialog: any failure of the nightly run is one line in
    the engine log and exit 1. A data folder that cannot be found: one line, exit 1."""
    import backpost.__main__ as main_mod
    from backpost import app, config, frozen
    logs = tmp_path / "logs"
    monkeypatch.setattr(frozen, "data_root", lambda *a: data.root)
    monkeypatch.setattr(app, "_logs_dir", lambda root: logs)

    def boom(path):
        raise RuntimeError("nightly boom")
    monkeypatch.setattr(config, "load", boom)
    assert main_mod.run_backup() == 1
    text = "".join(p.read_text(encoding="utf-8") for p in logs.glob("engine-*.txt"))
    assert "backup: warning: failed RuntimeError: nightly boom" in text, text
    assert backup._sink is None
    lines = []
    monkeypatch.setattr(backup, "_log", lines.append)

    def no_root(*a):
        raise OSError("nightly no root")
    monkeypatch.setattr(frozen, "data_root", no_root)
    assert main_mod.run_backup() == 1
    assert lines == ["warning: failed, no data folder: OSError: nightly no root"], lines


@pytest.mark.parametrize("age_h, runs", [(25, True), (23, False), (None, True)])
def test_catch_up_by_age(data, capsys, age_h, runs):
    cfg = _cfg(data.target)
    if age_h is not None:
        _stamp(data.target, NOW - timedelta(hours=age_h), data.src)
    got = backup.catch_up(cfg, data.src, now=NOW)
    lines = _backup_lines(capsys)
    if runs:
        assert got == data.target.resolve() / _name(NOW) or got == data.target / _name(NOW), (got, lines)
        assert (data.target / _name(NOW) / backup.DB_NAME).is_file()
        want = "backup: catch-up, no good copy yet" if age_h is None else "backup: catch-up, newest copy is 25 h old"
        assert lines[0] == want, lines
    else:
        assert got is None and lines == [] and not (data.target / _name(NOW)).exists(), lines


def test_catch_up_off_when_backup_is_not_configured(tmp_path, data, monkeypatch, capsys):
    called = []
    monkeypatch.setattr(backup, "run", lambda *a, **k: called.append(a))
    gone = tmp_path / "NoOneDrive" / "BackpostBackup"
    assert backup.catch_up(_cfg(gone), data.src, now=NOW) is None
    assert called == [] and not gone.parent.exists()
    assert _backup_lines(capsys) == [f"backup: catch-up off: {gone.parent} does not exist"]


@pytest.mark.parametrize("where", ["run", "_abs_target"])
def test_catch_up_never_raises(data, monkeypatch, capsys, where):
    def boom(*a, **k):
        raise RuntimeError("nightly boom")
    monkeypatch.setattr(backup, where, boom)
    assert backup.catch_up(_cfg(data.target), data.src, now=NOW) is None
    assert _backup_lines(capsys)[-1] == "backup: catch-up failed: RuntimeError: nightly boom"


def test_a_second_backup_at_once_skips(data, capsys):
    """run holds RUN_LOCK beside the database: a second run (another thread or process) skips with one line;
    after the holder is done the next run saves. The lock file is never deleted."""
    from backpost import lock
    handle = lock.acquire(data.root / backup.RUN_LOCK)
    try:
        assert backup.run(_cfg(data.target), data.src, now=NOW) is None
        assert _backup_lines(capsys) == ["backup: warning: skipped, another backup is running"]
        assert not data.target.exists()
    finally:
        lock.release(handle)
    assert backup.run(_cfg(data.target), data.src, now=NOW) is not None
    assert (data.root / backup.RUN_LOCK).is_file()
    assert backup.run(_cfg(data.target), data.src, now=NOW + timedelta(seconds=1)) is not None  # released again


def test_a_failed_lock_release_is_logged_and_the_backup_stands(data, monkeypatch, capsys):
    """A lock release that raises does not undo the saved stamp and does not raise: one warning line names it."""
    from backpost import lock
    real_release = lock.release

    def release(handle):
        real_release(handle)  # free the file so the test leaves nothing open
        raise OSError("nightly release boom")

    monkeypatch.setattr(lock, "release", release)
    capsys.readouterr()
    got = backup.run(_cfg(data.target), data.src, now=NOW)
    assert got == data.target / _name(NOW) and got.is_dir(), got
    assert _backup_lines(capsys)[-1] == "backup: warning: lock release failed OSError: nightly release boom"


def test_start_runs_the_catch_up_after_the_task_in_the_background(data, monkeypatch):
    import backpost.__main__ as main_mod
    from backpost import config, frozen, playback
    order, release = [], threading.Event()
    monkeypatch.setattr(backup, "ensure_task", lambda exe: order.append(("task", threading.current_thread().name)))

    def catch_up(cfg, db_path, **kw):
        order.append(("catch-up", threading.current_thread().name, cfg.backup_dir, Path(db_path)))
        release.wait(5)
    monkeypatch.setattr(backup, "catch_up", catch_up)
    monkeypatch.setattr(main_mod, "CATCH_UP_DELAY_S", 0.0)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(frozen, "data_root", lambda *a: data.root)
    monkeypatch.setattr(config, "load", lambda path: _cfg(data.target))
    main_mod._register_backup_task()  # returns while the catch-up still runs: the start is not delayed
    threads = [t for t in threading.enumerate() if t.name == "backpost-backup-task"]
    try:
        for _ in range(500):
            if len(order) == 2:
                break
            threads[0].join(0.01)
        assert order == [("task", "backpost-backup-task"),
                         ("catch-up", "backpost-backup-task", str(data.target), data.root / backup.DB_NAME)], order
        assert threads[0].is_alive()
    finally:
        release.set()
        for thread in threads:
            thread.join(5)


def test_copies_info_lists_newest_first_without_opening_db(data, monkeypatch):
    """backup.copies_info is strictly read-only: lists up to KEEP complete non-future copies newest first with
    formatted time, stat-only size, and parts; ignores incomplete and future stamps; never opens any database."""
    now = datetime(2026, 12, 9, 15, 0, 0)
    fmt12 = SimpleNamespace(hour12=True, month_first=True)

    opened = []

    def forbid_open(*args, **_kw):
        opened.append(args)  # copies_info catches every error and goes on: a raise alone can go unseen
        raise AssertionError("copies_info must never open a SQLite database")

    def copies_info(folder, form):
        # The guard holds for the product call alone and for every module: sqlite3.connect itself is replaced while
        # copies_info runs. Coverage's own data store connects at a dynamic-context switch, after the call; a guard
        # still in place then turned the AssertionError into a pytest INTERNALERROR and cut the coverage run short.
        with monkeypatch.context() as guard:
            guard.setattr(sqlite3, "connect", forbid_open)
            guard.setattr(sqlite3.dbapi2, "connect", forbid_open)
            guard.setattr(db, "quick_check", forbid_open)
            info = backup.copies_info(_cfg(folder), root=data.root, now=now, form=form)
        assert opened == [], f"copies_info opened a SQLite database: {opened}"
        return info

    # Empty / missing folder: creates nothing, returns empty copies list and engine constants
    missing = data.root / "no-such-backup-dir"
    empty_info = copies_info(missing, fmt12)
    assert not missing.exists()
    assert empty_info["copies"] == []
    assert empty_info["keep"] == backup.KEEP
    assert empty_info["task_time"] == "3:00 AM"
    assert empty_info["task_hour_short"] == "3:00"
    assert empty_info["catch_up_hours"] == 24

    # Populate 8 complete copies, 1 incomplete (0-byte db), 1 future stamp
    stamps = [
        now - timedelta(hours=12),               # Today, 3:00 AM
        now - timedelta(days=1, hours=3),        # Yesterday, 12:00 PM
        now - timedelta(days=3, hours=4),        # Dec 6, 11:00 AM
        now - timedelta(days=4, hours=4),
        now - timedelta(days=5, hours=4),
        now - timedelta(days=6, hours=4),
        now - timedelta(days=7, hours=4),
        now - timedelta(days=8, hours=4),        # older copies capped out by KEEP
    ]
    assert len(stamps) > backup.KEEP
    data.target.mkdir(parents=True, exist_ok=True)
    for idx, dt in enumerate(stamps):
        folder = data.target / _name(dt)
        folder.mkdir()
        (folder / backup.DB_NAME).write_bytes(b"x" * (1024 * 1024 * 2))  # 2.0 MB
        if idx == 0:
            rep = folder / "reports"
            rep.mkdir()
            (rep / "match.html").write_bytes(b"r" * (512 * 1024))  # +0.5 MB -> 2.5 MB
    # Incomplete copy (empty db) and future copy: must be skipped
    inc = data.target / _name(now - timedelta(minutes=10))
    inc.mkdir()
    (inc / backup.DB_NAME).write_bytes(b"")
    fut = data.target / _name(now + timedelta(days=5))
    fut.mkdir()
    (fut / backup.DB_NAME).write_bytes(b"future")

    info = copies_info(data.target, fmt12)
    assert len(info["copies"]) == backup.KEEP
    first, second, third = info["copies"][0], info["copies"][1], info["copies"][2]
    assert first["name"] == _name(stamps[0])
    assert first["time"] == "Today, 3:00 AM"
    assert first["size"] == "2.5 MB"
    assert first["parts"] == [backup.DB_NAME, "reports"]
    assert second["time"] == "Yesterday, 12:00 PM"
    assert second["parts"] == [backup.DB_NAME]
    assert third["time"] == "Dec 6, 11:00 AM"
    assert info["copies"][-1]["name"] == _name(stamps[backup.KEEP - 1])
    # 24-hour format check
    fmt24 = SimpleNamespace(hour12=False, month_first=False)
    info24 = copies_info(data.target, fmt24)
    assert info24["task_time"] == "03:00" and info24["task_hour_short"] == "03:00"
    assert info24["copies"][0]["time"] == "Today, 03:00"
    assert info24["copies"][2]["time"] == "6 Dec, 11:00"


def test_copies_info_survives_errors_never_logs_paths_and_walks_only_newest_reports(data, monkeypatch):
    """copies_info survives an unreadable folder, a gone drive, a cloud online-only file (lstat only, never opened),
    never logs any user path, and walks reports/ only for the newest copy (not all KEEP)."""
    import builtins
    import os
    import stat

    now = datetime(2026, 12, 9, 15, 0, 0)
    fmt12 = SimpleNamespace(hour12=True, month_first=True)
    logs: list[str] = []
    backup.set_sink(logs.append)
    try:
        # 1. Folder on a drive that is gone
        gone = Path(r"Q:\SecretPlayerFolder\BackpostBackup")
        info_gone = backup.copies_info(_cfg(gone), root=data.root, now=now, form=fmt12)
        assert info_gone["copies"] == []

        # 2. Unreadable backup folder (scandir raises PermissionError with user path in exc.filename)
        secret_dir = data.root / "PrivateUserPath"
        secret_dir.mkdir()
        real_scandir = os.scandir

        def deny_root(path):
            if Path(path) == secret_dir:
                raise PermissionError(13, "Access is denied", str(secret_dir))
            return real_scandir(path)

        monkeypatch.setattr(os, "scandir", deny_root)
        info_denied = backup.copies_info(_cfg(secret_dir), root=data.root, now=now, form=fmt12)
        assert info_denied["copies"] == []
        assert any("copies_info failed" in line for line in logs), logs
        assert all("PrivateUserPath" not in line and str(secret_dir) not in line for line in logs), logs
        monkeypatch.setattr(os, "scandir", real_scandir)

        # 3. KEEP copies with reports/ trees + simulated OneDrive online-only file attributes on newest DB:
        #    never opens any file; only the newest copy's reports/ tree is scanned.
        data.target.mkdir(parents=True, exist_ok=True)
        for idx in range(backup.KEEP):
            folder = data.target / _name(now - timedelta(days=idx))
            folder.mkdir()
            (folder / backup.DB_NAME).write_bytes(b"d" * 4096)
            rep = folder / "reports"
            rep.mkdir()
            (rep / "match.html").write_bytes(b"r" * 2048)

        scanned_reports: list[str] = []

        def track_scandir(path):
            p = Path(path)
            if p.name == "reports":
                scanned_reports.append(p.parent.name)
            return real_scandir(path)

        real_open = builtins.open

        def forbid_file_open(path, *a, **kw):
            if str(data.target) in str(path):
                raise AssertionError(f"copies_info must never open backup files: {path}")
            return real_open(path, *a, **kw)

        # Simulate OneDrive online-only FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS via lstat
        real_lstat = os.lstat

        def cloud_lstat(path):
            st = real_lstat(path)
            if Path(path).name == backup.DB_NAME:
                return SimpleNamespace(
                    st_mode=stat.S_IFREG | 0o644,
                    st_size=st.st_size,
                    st_file_attributes=0x00401000,
                )
            return st

        monkeypatch.setattr(os, "scandir", track_scandir)
        monkeypatch.setattr(builtins, "open", forbid_file_open)
        monkeypatch.setattr(os, "lstat", cloud_lstat)
        info = backup.copies_info(_cfg(data.target), root=data.root, now=now, form=fmt12)
        assert len(info["copies"]) == backup.KEEP
        assert scanned_reports == [_name(now)], scanned_reports
        assert info["copies"][0]["size_bytes"] == 4096 + 2048
        assert info["copies"][1]["parts"] == [backup.DB_NAME, "reports"]
        assert all("SecretPlayerFolder" not in line and str(data.target) not in line for line in logs), logs
    finally:
        backup.set_sink(None)
