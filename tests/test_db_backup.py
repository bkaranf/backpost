"""PRAGMA quick_check at engine start with a terminal
`database_error` status that names the fullest good backup, and atomic backups (<stamp>.part, check, rename;
skipped when space is short; only marked backups and exact legacy copies can be removed or count toward KEEP, and
one with more matches or Journal entries than the new copy stays).

Everything runs in tmp_path on databases made by db.connect: no real backup target, no sleep, no scheduler.
Each test's docstring names the seams it reads."""
import collections
import contextlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from backpost import app_engine, backup, brand, db, journal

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


def _damage_index(path: Path) -> None:
    """Overwrite one page that only the full check reads: every table can still be counted."""
    con = sqlite3.connect(path)
    try:
        page = con.execute("SELECT rootpage FROM sqlite_master WHERE name = 'sample_rows_v'").fetchone()[0]
        size = con.execute("PRAGMA page_size").fetchone()[0]
    finally:
        con.close()
    with path.open("r+b") as file:
        file.seek((page - 1) * size)
        file.write(random.Random(12).randbytes(size))
    assert _sqlite_says(path) is not None and backup._history(path.parent) is not None


def _with_history(template: Path, path: Path, *, matches: int = 0, games: int = 0, linked: int = 0,
                  repeated: int = 0, replays: int = 0, entries: int = 0, waiting: bool = False) -> Path:
    """A copy of `template` at `path` with invented rows: live matches without a replay game, replay games of no known
    match (every second one with an empty GUID), `linked` matches that have both (every second one joined by its GUID
    alone), `repeated` more game rows with the GUID of the first linked match, replays rows, `entries` saved Journal
    entries, and one more that waits for the next session (`waiting`)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(template, path)
    con = sqlite3.connect(path)
    try:
        con.executemany("INSERT INTO matches (match_guid) VALUES (?)", [(f"match-{i}",) for i in range(matches)])
        con.executemany("INSERT INTO games (path, match_guid) VALUES (?, ?)",
                        [(f"C:/made-up/{i}.replay", "" if i % 2 else None) for i in range(games)])
        con.executemany("INSERT INTO games (path, match_guid) VALUES (?, 'LINKED0')",
                        [(f"C:/made-up/again-{i}.replay",) for i in range(repeated)])
        con.executemany("INSERT INTO replays (path) VALUES (?)", [(f"C:/made-up/{i}.replay",) for i in range(replays)])
        for day in [*(f"s:{i + 1}" for i in range(entries)), *([journal.NEXT_KEY] if waiting else [])]:
            journal.save(con, day, "mood", 3)
        for i in range(linked):
            game = con.execute("INSERT INTO games (path, match_guid) VALUES (?, ?)",
                               (f"C:/made-up/linked-{i}.replay", f"LINKED{i}")).lastrowid
            con.execute("INSERT INTO matches (match_guid, game_id) VALUES (?, ?)",
                        (f"linked-{i}", None if i % 2 else game))
        con.commit()
    finally:
        con.close()
    return path


def _record_opened(monkeypatch, target: Path) -> set[str]:
    """The names of the folders in `target` whose database a connection opens from now on."""
    opened = set()
    real_connect = sqlite3.connect
    inside = re.compile(re.escape(target.as_posix()) + r"/([^/]+)/")

    def connect(database, *a, **k):
        name = unquote(database) if k.get("uri") else str(database)
        found = inside.search(name.replace("\\", "/"))
        if found:
            opened.add(found.group(1))
        return real_connect(database, *a, **k)

    monkeypatch.setattr(sqlite3, "connect", connect)
    return opened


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
    backup.run the stamp folder holds no backpost.db-wal and no backpost.db-shm; after fullest_good no stamp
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
    assert backup.fullest_good(_cfg(data.target)) == first
    assert _sidecars(data.target) == [], "fullest_good left a -wal or -shm file in a stamp"
    for stamp in (first, second):
        marker = stamp / f".backpost-backup-{stamp.name}"
        src_mark = backup.source_marker(stamp, backup.source_id(data.root, create=False))
        assert _names(stamp) == sorted(["reports", backup.DB_NAME, marker.name, src_mark.name])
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
    `database: check failed: <answer>` then `database: fullest good backup: <stamp folder>` (or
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

    older = _stamp(target, NOW - timedelta(days=2), good)
    newer = _stamp(target, NOW - timedelta(days=1), good)
    _damage(newer / backup.DB_NAME)
    assert cli._run(args) == 4
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines[-1] == f"database: fullest good backup: {older}", lines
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


# ---------------------------------------------------------------- backup.fullest_good
def test_fullest_good_skips_damaged_and_incomplete_stamps(tmp_path, monkeypatch):
    """Copies with the same matches: the newest one that is whole. A stamp without backpost.db, one whose counts cannot
    be read and one that only the full check finds damaged are passed over. Nothing in the target changes, and every
    check goes through db.quick_check with immutable=True."""
    real_check = db.quick_check
    checked = []

    def check(path, *, immutable=False):
        checked.append((Path(path), immutable))
        return real_check(path, immutable=immutable)

    monkeypatch.setattr(db, "quick_check", check)
    good = _make_db(tmp_path / "template.db")
    target = tmp_path / "OneDrive" / "BackpostBackup"
    oldest = _stamp(target, NOW - timedelta(days=5), good)
    middle = _stamp(target, NOW - timedelta(days=4), good)
    countable = _stamp(target, NOW - timedelta(days=3), good)
    _damage_index(countable / backup.DB_NAME)
    damaged = _stamp(target, NOW - timedelta(days=2), good)
    _damage(damaged / backup.DB_NAME)
    assert backup.fullest_good(_cfg(target)) == middle
    no_db = _stamp(target, NOW - timedelta(days=1), None)  # quick_check of a missing file is None: must not win
    (target / "notes").mkdir()
    shutil.copyfile(good, target / "notes" / backup.DB_NAME)  # not a stamp name: never offered
    assert backup.fullest_good(_cfg(target)) == middle
    assert _names(target) == sorted([oldest.name, middle.name, countable.name, damaged.name, no_db.name, "notes"])
    assert {p for p, _ in checked} == {countable / backup.DB_NAME, middle / backup.DB_NAME}, checked
    shutil.copyfile(good, no_db / backup.DB_NAME)
    assert backup.fullest_good(_cfg(target)) == no_db
    assert all(immutable is True for _, immutable in checked), (
        "fullest_good checks a stamp without immutable=True", checked)


def test_fullest_good_offers_the_most_matches_before_the_newest(data, tmp_path):
    """fullest_good picks the copy with the most history: after a new install it is the old history, not last night's
    copy of the new database. When that copy is damaged the next fullest one is offered."""
    fullest = _stamp(data.target, NOW - timedelta(days=9), _with_history(data.src, tmp_path / "a.db", matches=400))
    replays_only = _stamp(data.target, NOW - timedelta(days=8), _with_history(data.src, tmp_path / "b.db", games=300))
    _stamp(data.target, NOW - timedelta(days=1), _with_history(data.src, tmp_path / "c.db", matches=2, games=1))
    assert backup.fullest_good(_cfg(data.target), now=NOW) == fullest
    _damage_index(fullest / backup.DB_NAME)
    assert backup.fullest_good(_cfg(data.target), now=NOW) == replays_only


@pytest.mark.parametrize("fuller, newer", [
    ({"matches": 300, "games": 300}, {"linked": 400}),  # 600 matches and 400
    ({"matches": 400}, {"linked": 300}),                # 400 matches and 300
    ({"linked": 300}, {"matches": 300}),                # 300 matches each, one with replay games and one without
    ({"matches": 1, "games": 1}, {"linked": 1, "repeated": 1}),  # 2 matches and 1
    ({"games": 2}, {"repeated": 3}),                    # 2 matches and 1
], ids=["separate-rows", "live-only", "equal-total-with-replays", "repeated-replay", "repeated-replay-without-live"])
def test_fullest_good_counts_a_match_and_its_replay_game_once(data, tmp_path, fuller, newer):
    old = _stamp(data.target, NOW - timedelta(days=9), _with_history(data.src, tmp_path / "old.db", **fuller))
    _stamp(data.target, NOW - timedelta(days=1), _with_history(data.src, tmp_path / "new.db", **newer))
    assert backup.fullest_good(_cfg(data.target), now=NOW) == old


def test_fullest_good_offers_the_journal_among_copies_with_as_many_matches(data, tmp_path):
    """The approved words: "the copy with the most matches, then the most Journal entries". A new install reads its
    matches back from the replays, so its copies hold as many matches and more rows, but no entry."""
    journal_copy = _stamp(data.target, NOW - timedelta(days=9),
                          _with_history(data.src, tmp_path / "old.db", matches=300, entries=5))
    _stamp(data.target, NOW - timedelta(days=8), _with_history(data.src, tmp_path / "less.db", matches=300, entries=4))
    _stamp(data.target, NOW - timedelta(days=1), _with_history(data.src, tmp_path / "new.db", linked=300))
    assert backup.fullest_good(_cfg(data.target), now=NOW) == journal_copy
    fuller = _stamp(data.target, NOW - timedelta(days=10), _with_history(data.src, tmp_path / "more.db", matches=301))
    assert backup.fullest_good(_cfg(data.target), now=NOW) == fuller


def test_fullest_good_none_without_stamp_or_target(tmp_path):
    """No stamp, only damaged stamps, or no target folder: None, and the missing target is not created."""
    target = tmp_path / "OneDrive" / "BackpostBackup"
    assert backup.fullest_good(_cfg(target)) is None
    assert not target.exists() and not target.parent.exists(), "fullest_good created a folder"
    target.mkdir(parents=True)
    assert backup.fullest_good(_cfg(target)) is None
    only = _stamp(target, NOW - timedelta(days=1), _make_db(tmp_path / "template.db"))
    _damage(only / backup.DB_NAME)
    assert backup.fullest_good(_cfg(target)) is None


# ---------------------------------------------------------------- supervisor
def test_supervisor_exit_4_is_database_error_without_restart(tmp_path):
    """Seams: app_engine.EXIT_DATABASE == 4; an engine that exits 4 gives state `database_error`, label
    `Database damaged`, last_line = the engine's last line (the backup line), one start, no backoff sleep.
    The fakes are those of test_watcher_poll_and_shell.py:391-408 (synthetic engine, fake clock and sleep)."""
    assert getattr(app_engine, "EXIT_DATABASE", None) == 4, "app_engine.EXIT_DATABASE = 4 is missing"
    assert app_engine.Status(state="database_error").label == "Database damaged"
    starts = tmp_path / "exit4.starts"
    backup_line = r"database: fullest good backup: C:\Backups\BackpostBackup\20261107-030000"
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
    a saved backup would have pruned the two between the oldest and the newest)."""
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
    assert backup.fullest_good(cfg, now=NOW) == db_only
    saved = []
    for days in range(backup.KEEP - 1, -1, -1):
        when = NOW - timedelta(days=days)
        saved.append(_name(when))
        assert backup.run(cfg, data.src, now=when) == data.target / saved[-1]
    assert _names(data.target) == sorted([oldest.name, mixed.name, db_only.name, saved[0], saved[-1]])
    assert (mixed / "photos").is_dir() and _names(db_only) == [backup.DB_NAME]
    for folder in (mixed, db_only):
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
    regular stamps down to 3 (the oldest, the newest a day old and the new one), leaves both pre-schema copies
    intact, and copies_info lists the 3."""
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
    kept_stamps = [earlier[0].name, earlier[-1].name, _name(NOW)]
    assert _names(data.target) == sorted(kept_stamps + [p.name for p in pre_schema]), _names(data.target)
    assert all(p.is_dir() and (p / backup.DB_NAME).is_file() for p in pre_schema)
    info = backup.copies_info(_cfg(data.target), root=data.root, now=NOW + timedelta(hours=12),
                              form=SimpleNamespace(hour12=True, month_first=True))
    assert [c["name"] for c in info["copies"]] == list(reversed(kept_stamps))


def test_backup_prune_counts_complete_stamps_only(data, tmp_path, monkeypatch, capsys):
    """Through run (so no signature of _prune is assumed; deletes go through shutil.rmtree, as
    test_backup_copies_an_open_wal_database_and_prunes_a_read_only_copy in tests/test_session_close_slow.py
    already pins). Before: KEEP complete stamps
    (days -KEEP..-1), 2 incomplete ones older than 1 hour that sort among them, 1 incomplete 10 minutes old.
    The run adds one more complete stamp. After: the 2 old incomplete and one complete are gone, each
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
        kept = [complete[0].name, complete[-1].name, _name(NOW)]
        untouched = [young.name, other.name, short.name, stamp_file.name] + [link.name for link in links]
        assert _names(data.target) == sorted(kept + untouched), _names(data.target)
        assert all((data.target / name / backup.DB_NAME).is_file() for name in kept)
        gone = sorted([complete[1].name] + [p.name for p in incomplete])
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
    KEEP complete stamps and logs no `refused` line; fullest_good with the same config returns the newest
    good stamp as an absolute path. It is read against the database's folder, never the working folder (the
    nightly task has none of its own); enabled, run and fullest_good name the same folder."""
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
    assert _names(data.target) == [earlier[0].name, earlier[-1].name, stale.name, _name(NOW)], (
        f"a relative backup folder was not pruned to {backup.KEEP}", _names(data.target), lines)
    assert Path(got).is_absolute(), ("run did not make the target absolute", got)
    assert sum("saved " in ln for ln in lines) == 1 and not [ln for ln in lines if "warning" in ln], lines
    for gone in earlier[1:-1]:  # each delete is logged with the absolute path
        assert any(str(gone) in ln for ln in lines), ("a delete was not logged", gone, lines)

    good = backup.fullest_good(cfg, root=data.root)
    assert good is not None and good.resolve() == (data.target / _name(NOW)).resolve(), good
    assert good.is_absolute(), ("fullest_good did not make the target absolute", good)
    _damage(data.target / _name(NOW) / backup.DB_NAME)
    assert backup.fullest_good(cfg, root=data.root).resolve() == earlier[-1].resolve()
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


# --- a smaller database never pushes out the copies of a larger one -------------------------------------------
@pytest.mark.parametrize("old, new, counts", [
    ({"matches": 400}, {},
     "matches 400 and 0, games 0 and 0, distinct matches 400 and 0, Journal entries 0 and 0"),
    ({"linked": 300, "matches": 100, "replays": 300}, {"linked": 1, "replays": 1},
     "matches 400 and 1, games 300 and 1, distinct matches 400 and 1, Journal entries 0 and 0"),
    ({"matches": 400}, {"games": 500},
     "matches 400 and 0, games 0 and 500, distinct matches 400 and 500, Journal entries 0 and 0"),
    ({"games": 300, "replays": 300}, {"matches": 500},
     "matches 0 and 500, games 300 and 0, distinct matches 300 and 500, Journal entries 0 and 0"),
    ({"matches": 300, "games": 300}, {"linked": 400},
     "matches 300 and 400, games 300 and 400, distinct matches 600 and 400, Journal entries 0 and 0"),
    ({"matches": 1, "games": 1}, {"linked": 1, "repeated": 1},
     "matches 1 and 1, games 1 and 2, distinct matches 2 and 1, Journal entries 0 and 0"),
    ({"matches": 5, "entries": 5}, {"linked": 400},
     "matches 5 and 400, games 0 and 400, distinct matches 5 and 400, Journal entries 5 and 0"),
], ids=["new-install", "after-its-first-match", "only-more-matches", "only-more-games", "only-more-distinct-matches",
        "repeated-replay", "only-more-journal-entries"])
def test_backup_keeps_the_copies_that_hold_more_than_the_new_one(data, tmp_path, capsys, old, new, counts):
    """Every backup of the new database is saved, and the old database's copies stay beside its own. The newest of
    them stands for the week-old copy until the new database has one: from then KEEP copies of the new one stay. Journal
    entries count too (the owner's answer of 2026-12-24): the matches of a new install come back from the replays, its
    Journal does not."""
    full = _with_history(data.src, tmp_path / "old.db", **old)
    copies = [_stamp(data.target, NOW - timedelta(days=k), full) for k in range(12, 12 - backup.KEEP, -1)]
    src = _with_history(data.src, tmp_path / "new" / backup.DB_NAME, **new)
    saved = []
    for days in range(backup.KEEP + 1, -1, -1):
        when = NOW - timedelta(days=days)
        assert backup.run(_cfg(data.target), str(src), now=when) == data.target / _name(when), _backup_lines(capsys)
        saved.append(_name(when))
    lines = _backup_lines(capsys)
    assert _names(data.target) == [p.name for p in copies] + [saved[0], saved[-1]], lines
    assert all((p / backup.DB_NAME).read_bytes() == full.read_bytes() for p in copies)
    assert f"backup: kept {copies[0].name}: it holds more than {saved[-1]} ({counts})" in lines, lines
    later = NOW + timedelta(days=4)
    assert backup.run(_cfg(data.target), str(src), now=later) == data.target / _name(later), _backup_lines(capsys)
    assert _names(data.target) == [p.name for p in copies] + [saved[0], saved[-1], _name(later)]


def test_backup_rotates_its_own_copies_in_normal_use(data, tmp_path):
    """Replay rows go in normal use, a live match gets its replay game, and the entry that waits for the next session
    becomes a saved one or goes: a copy from before is still one of the same database, so it rotates."""
    earlier = [_stamp(data.target, NOW - timedelta(days=5 - k),
                      _with_history(data.src, tmp_path / f"{k}.db", matches=10 - k, linked=5 + k, replays=50 - k,
                                    entries=min(k, 2), waiting=True))
               for k in range(4)]
    src = _with_history(data.src, tmp_path / "now" / backup.DB_NAME, linked=15, replays=2, entries=2)
    assert backup.run(_cfg(data.target), str(src), now=NOW) == data.target / _name(NOW)
    assert _names(data.target) == [earlier[0].name, earlier[-1].name, _name(NOW)]


def test_backup_keeps_an_old_copy_it_cannot_read(data, capsys):
    """It can be the only copy of another database (a cloud file while the PC is offline): it stays beside the KEEP
    others."""
    unread = _stamp(data.target, NOW - timedelta(days=9), None)
    (unread / backup.DB_NAME).write_bytes(b"not a database " * 400)
    earlier = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in (8, 2, 1)]
    assert backup.run(_cfg(data.target), str(data.src), now=NOW) == data.target / _name(NOW)
    lines = _backup_lines(capsys)
    assert _names(data.target) == [unread.name, earlier[0].name, earlier[1].name, _name(NOW)], lines
    assert f"backup: kept {unread.name}: it cannot be read" in lines, lines


def test_cleanup_keeps_every_copy_when_the_new_one_cannot_be_read(data, capsys):
    due = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in (9, 8)]
    saved = _stamp(data.target, NOW, None)
    assert backup._removable(due, saved) == []
    assert f"backup: kept 2 older copies: {saved.name} cannot be compared with them" in _backup_lines(capsys)


def test_cleanup_opens_only_the_new_copy_and_the_ones_due_for_removal(data, tmp_path, monkeypatch):
    """Opening a cloud-only file downloads it: the copies that stay are never opened, and none is when none is due."""
    target = tmp_path / "OneDrive - Şirket #1" / "Backpost Backup"  # a path that a sqlite URI escapes
    target.mkdir(parents=True)
    old = [_stamp(target, NOW - timedelta(days=k), data.src) for k in range(backup.KEEP, 0, -1)]
    opened = _record_opened(monkeypatch, target)
    assert backup.run(_cfg(target), str(data.src), now=NOW) == target / _name(NOW)
    assert not old[1].exists()
    assert opened == {_name(NOW) + ".part", _name(NOW), old[1].name}, opened
    opened.clear()
    later = NOW + timedelta(days=1)
    shutil.rmtree(old[0])  # KEEP - 1 copies are left, so the next backup makes none due
    assert backup.run(_cfg(target), str(data.src), now=later) == target / _name(later)
    assert opened == {_name(later) + ".part"}, opened


def test_backup_never_removes_the_copy_it_just_saved(data, tmp_path, monkeypatch):
    """The clock went back: a copy dated a few hours ahead is newer by name than the new copy, and older ones take the
    other places. The new copy stays all the same, and none of them is opened. The next backup removes it as an
    ordinary old copy."""
    full = _with_history(data.src, tmp_path / "old.db", matches=400, replays=300)
    others = [_stamp(data.target, NOW + timedelta(hours=k), full) for k in (-9 * 24, -3 * 24, 3)]
    src = str(_with_history(data.src, tmp_path / "new" / backup.DB_NAME, matches=500))
    opened = _record_opened(monkeypatch, data.target)
    saved = backup.run(_cfg(data.target), src, now=NOW)
    assert opened == {_name(NOW) + ".part"}, opened
    assert saved == data.target / _name(NOW) and backup._history(saved) == (500, 0, 500, 0)
    assert _names(data.target) == sorted([saved.name] + [p.name for p in others])
    later = backup.run(_cfg(data.target), src, now=NOW + timedelta(minutes=30))
    assert _names(data.target) == sorted([later.name] + [p.name for p in others])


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
    assert _names(data.target) == sorted([real[0].name, real[-1].name, _name(NOW)] + [p.name for p in ahead]), (
        "a future copy counted toward KEEP, or the new copy was pruned", _names(data.target), lines)
    assert [ln for ln in lines if ln.startswith("backup: 7 copies dated more than 1 day after now")], lines
    # A stamp up to 1 day ahead (a small clock drift) is a real copy
    assert backup._future(_name(NOW + timedelta(hours=23)), NOW) is False
    assert backup._future(_name(NOW + timedelta(days=1, seconds=1)), NOW) is True


def test_fullest_good_offers_a_real_copy_before_an_equal_future_one(data):
    real = _stamp(data.target, NOW - timedelta(days=2), data.src)
    _stamp(data.target, NOW + timedelta(days=30), data.src)
    assert backup.fullest_good(_cfg(data.target), now=NOW) == real


def test_catch_up_ignores_a_future_copy_for_the_age(data):
    _stamp(data.target, NOW - timedelta(days=3), data.src)
    _stamp(data.target, NOW + timedelta(days=30), data.src)
    assert backup.catch_up(_cfg(data.target), str(data.src), now=NOW) == data.target / _name(NOW)


# --- an empty database is no copy ---------------------------------------------------------------------------------
def test_an_empty_database_takes_no_place_and_is_never_offered(data, capsys):
    """sqlite reads 0 bytes as a good database with no rows. Such a copy must not stand for the day-old or the week-old
    one, and the stop screen must not send the player to it."""
    empty = [_stamp(data.target, NOW - timedelta(days=k), None) for k in (8, 1)]
    for stamp in empty:
        (stamp / backup.DB_NAME).write_bytes(b"")
    assert backup.fullest_good(_cfg(data.target), now=NOW) is None
    good = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in (9, 2)]
    assert backup.fullest_good(_cfg(data.target), now=NOW) == good[1]
    assert backup.run(_cfg(data.target), str(data.src), now=NOW) == data.target / _name(NOW)
    assert _names(data.target) == [good[0].name, good[1].name, _name(NOW)], _backup_lines(capsys)


# --- one evening of closes never removes the older copies ---------------------------------------------------------
def test_a_busy_evening_leaves_the_older_copies(data):
    """Copies from 10 and 3 days ago and four closes in one evening: before, only copies of that evening were left."""
    old = [_stamp(data.target, NOW - timedelta(days=k), data.src) for k in (10, 3)]
    for minutes in (0, 20, 40, 60):
        last = backup.run(_cfg(data.target), str(data.src), now=NOW + timedelta(minutes=minutes))
    assert _names(data.target) == [old[0].name, old[1].name, last.name]


def test_a_fourth_copy_stays_until_the_next_one_is_a_day_old(data):
    """Copies of 8 days, 7 days and an hour ago: without the 8-day one, only one copy would be from before this day."""
    old = [_stamp(data.target, NOW - timedelta(hours=age), data.src) for age in (8 * 24, 7 * 24, 1)]
    for hours in (0, 1, 22):
        last = backup.run(_cfg(data.target), str(data.src), now=NOW + timedelta(hours=hours))
        assert _names(data.target) == [stamp.name for stamp in old] + [last.name], hours
    last = backup.run(_cfg(data.target), str(data.src), now=NOW + timedelta(hours=23))
    assert _names(data.target) == [old[1].name, old[2].name, last.name]


def test_kept_copies_reach_a_day_and_a_week_back_through_two_months():
    """Four closes each evening and one night copy, cleaned up after each. Beside the newest there are two copies at
    least a day old from the third day, one of them at least a week old from the eighth. Both move on: the younger of
    the two is never older than 9 days, the other never older than 16. A fourth copy is there only while the next
    day-old one is younger than a day."""
    start, held, fours = NOW, [], 0
    for day in range(60):
        for hour in (0, 17, 18, 19, 20):
            now = start + timedelta(days=day, hours=hour)
            held = sorted(backup._kept([*held, Path(_name(now))], now))
            ages = sorted(now - backup._parse_stamp(stamp.name) for stamp in held)
            older = [age for age in ages if age >= timedelta(days=1)]
            assert ages[0] == timedelta(0) and len(ages) <= backup.KEEP + 1, (now, ages)
            assert day < 2 or len(older) == 2, (now, ages)
            assert day < 7 or older[1] >= timedelta(days=7), (now, ages)
            assert day < 2 or (older[0] <= timedelta(days=9) and older[1] <= timedelta(days=16)), (now, ages)
            fours += len(ages) == backup.KEEP + 1
    assert 0 < fours < 60, fours
    assert backup._kept([], NOW) == []


# --- a report that changes during the copy ------------------------------------------------------------------------
def _hold_shut(path: Path):
    """A handle that shares nothing: every other open of `path` fails, as while another program writes it."""
    import _winapi
    return _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 0, 0, _winapi.OPEN_EXISTING, 0, 0)


def test_a_report_that_leaves_during_the_copy_does_not_fail_it(data, monkeypatch, capsys):
    """The app replaces reports while a backup runs: a file and a folder that are listed and then gone are left out,
    each with a line, the rest is copied, and the writer's own temp file never goes into a copy."""
    reports = data.root / "reports"
    (reports / "gone.html").write_text("x", encoding="utf-8")
    (reports / "gone-folder").mkdir()
    (reports / "game-2.html.123.456.tmp").write_text("half", encoding="utf-8")
    real_scandir, real_copy = os.scandir, backup._copy_reports

    def scandir(folder):
        found = real_scandir(folder)
        if not Path(folder).samefile(reports):
            return found
        with found:
            listed = list(found)
        (reports / "gone.html").unlink()
        (reports / "gone-folder").rmdir()
        return contextlib.nullcontext(listed)

    def copy_reports(src, dst):
        with monkeypatch.context() as patch:
            patch.setattr(os, "scandir", scandir)
            real_copy(src, dst)

    monkeypatch.setattr(backup, "_copy_reports", copy_reports)
    got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    lines = _backup_lines(capsys)
    assert got == data.target / _name(NOW), lines
    assert _names(got / "reports") == ["assets", "game-1.html"], lines
    assert (got / "reports" / "assets" / "app.css").read_text(encoding="utf-8") == "body{}"
    warnings = [ln for ln in lines if "warning" in ln]
    assert len(warnings) == 2 and "a reports folder left" in warnings[0], lines
    assert warnings[1].startswith("backup: warning: 1 report files could not be read"), lines


def test_a_report_that_another_program_holds_is_left_out_with_one_line(data, monkeypatch, capsys):
    """Two held files, one free again before the second try: one line for the one that is missing from the copy."""
    import _winapi
    reports = data.root / "reports"
    for name in ("held.html", "soon-free.html"):
        (reports / name).write_text(name, encoding="utf-8")
    held, soon = _hold_shut(reports / "held.html"), [_hold_shut(reports / "soon-free.html")]
    real, tries = backup._copy_report, []

    def copy_report(src, dst):
        if src.name in tries and soon:
            _winapi.CloseHandle(soon.pop())
        tries.append(src.name)
        return real(src, dst)

    monkeypatch.setattr(backup, "_copy_report", copy_report)
    try:
        got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    finally:
        for handle in [held, *soon]:
            _winapi.CloseHandle(handle)
    lines = _backup_lines(capsys)
    assert got == data.target / _name(NOW), lines
    assert _names(got / "reports") == ["assets", "game-1.html", "soon-free.html"], lines
    missing = [ln for ln in lines if "warning" in ln]
    assert len(missing) == 1 and missing[0].startswith("backup: warning: 1 report files could not be read"), lines


def test_a_backup_folder_that_cannot_take_a_report_still_fails(data, monkeypatch, capsys):
    """Only a report that cannot be opened is left out. A copy that cannot be written is no backup."""
    real_open = open

    def full(file, mode="r", *a, **k):
        if "w" in mode and str(file).endswith("game-1.html"):
            raise PermissionError(13, "the backup folder refused the file")
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr("builtins.open", full)
    assert backup.run(_cfg(data.target), str(data.src), now=NOW) is None
    assert _names(data.target) == [], _backup_lines(capsys)


# --- the settings in a copy ---------------------------------------------------------------------------------------
_SETTINGS = """# my notes: token bc-secret-in-a-comment
player_id: "Epic|0123456789abcdef0123456789abcdef|0"
players: ["Epic|0123456789abcdef0123456789abcdef|0"]
ballchasing_token: bc-secret-token
psynet_build: {version: "1.0", feature_set: "2", build_secret: "%s"}
epic_refresh: epic-secret-unknown-key
lobby_records: {ballchasing_token: bc-secret-nested}
benchmark_overrides: {goals: bc-secret-ignored}
playlists: {11: bc-secret-in-a-map, 13: x}
benchmarks: {goals: {11: 0.9}}
overlay_hotkey_report: ctrl+alt+k
backup: true
overlay: false
""" % ("5ec7e7" * 10 + "5ec7")


def test_a_copy_holds_the_settings_without_a_sign_in_or_a_key(data, capsys):
    """The backup folder can be synced online or on another PC: the token, the key, a comment, an unknown key and a
    token under a known key, whose value load() then ignores, stay on the PC.
    The settings in the copy load again, a copy with settings rotates, and Settings lists the file."""
    from backpost import config
    (data.root / "config.yaml").write_text(_SETTINGS, encoding="utf-8")
    earlier = [backup.run(_cfg(data.target), str(data.src), now=NOW - timedelta(days=k)) for k in (3, 2, 1)]
    got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    assert _names(data.target) == [earlier[0].name, earlier[2].name, got.name], _backup_lines(capsys)
    text = (got / "config.yaml").read_text(encoding="utf-8")
    assert not [word for word in ("secret", "5ec7e7", "ballchasing_token", "psynet_build") if word in text], text
    loaded = config.load(got / "config.yaml")
    assert loaded.player_id == "Epic|0123456789abcdef0123456789abcdef|0"
    assert (loaded.backup, loaded.overlay, loaded.overlay_hotkey_report) == (True, False, "ctrl+alt+k")
    assert loaded.benchmark_overrides == {"goals": {11: 0.9}}
    assert (data.root / "config.yaml").read_text(encoding="utf-8") == _SETTINGS
    info = backup.copies_info(_cfg(data.target), root=data.root, now=NOW,
                              form=SimpleNamespace(hour12=True, month_first=True))
    assert info["copies"][0]["parts"] == [backup.DB_NAME, "reports", "config.yaml"], info


def test_a_copy_is_refused_as_the_data_folder(data):
    """A copy holds config.yaml, so the folder check alone takes it, and the engine would then write into the backup.
    A copy still being written is refused too, and nothing is stored. Its files under another folder name are data."""
    from backpost import app_settings, frozen
    (data.root / "config.yaml").write_text("backup: true\n", encoding="utf-8")
    copy = backup.run(_cfg(data.target), str(data.src), now=NOW)
    part = data.target / f"{_name(NOW + timedelta(days=1))}.part"
    part.mkdir()
    db.backup_marker(part).touch()
    shutil.copyfile(copy / "config.yaml", part / "config.yaml")
    assert frozen.valid_root(copy) == copy and frozen.valid_root(part) == part
    assert [app_settings.save_data_root(folder) for folder in (copy, part)] == [app_settings.NO_CONFIG] * 2
    assert not frozen.settings_path().exists()
    assert app_settings.save_data_root(shutil.copytree(copy, data.root.parent / "restored")) is None


def test_each_setting_is_either_copied_or_a_known_secret():
    """A new setting is left out of a copy until config.COPIED names it and the check of its value."""
    from dataclasses import fields

    from backpost import config
    names = {field.name for field in fields(config.Config)}
    assert names - set(config.COPIED) == {"ballchasing_token", "psynet_build", "benchmark_overrides"}
    assert set(config.COPIED) - names == {"player_id", "benchmarks"}


@pytest.mark.parametrize("key, good, bad", [
    ("player_ids", ["Epic|a|0"], [{"token": "s"}]), ("demos_dir", r"D:\Replays", {"token": "s"}),
    ("playlists", [10, "11"], ["s"]), ("benchmarks", {"goals": {11: 0.9}}, {"goals": {11: "s"}}),
    ("lobby_records", "session", "s"), ("backup", False, "s"), ("overlay_hotkey_toggle", False, "s+s"),
    ("sheet_pad", "l3", ["l3"]), ("stats_port", 49124, "s"), ("corpus_budget_gb", 20, "s"), ("display_scale", 110, "s"),
    ("show_session_on_close", False, "s"), ("replay_download_folder", "backpost", "s"),
    ("replay_download_dir", r"D:\Replays", {"token": "s"}),
])
def test_a_setting_is_copied_only_with_a_value_of_its_own_kind(data, capsys, key, good, bad):
    import yaml
    path = data.root / "config.yaml"
    for value, copied in ((good, {key: good}), (None, {key: None}), (bad, {})):
        path.write_text(yaml.safe_dump({key: value}), encoding="utf-8")
        capsys.readouterr()
        assert (yaml.safe_load(backup._settings_text(path)) or {}) == copied, value
        lines = _backup_lines(capsys)
        assert len(lines) == (value is bad), lines
        assert all(f"config.yaml: {key} has no valid value" in ln for ln in lines), lines


@pytest.mark.parametrize("raw", [b"ballchasing_token: bc-secret: [", b"\xff\xfe\x00secret", b"- secret\n"],
                         ids=["broken-yaml", "not-text", "a-list"])
def test_settings_that_cannot_be_read_do_not_fail_the_copy(data, capsys, raw):
    """The matches are still copied. The line in the log never quotes the file: it can hold the token."""
    (data.root / "config.yaml").write_bytes(raw)
    got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    lines = _backup_lines(capsys)
    src_mark = backup.source_marker(got, backup.source_id(data.root, create=False))
    assert got == data.target / _name(NOW) and _names(got) == sorted(
        [db.backup_marker(got).name, src_mark.name, backup.DB_NAME, "reports"]), lines
    assert len([ln for ln in lines if "warning: config.yaml" in ln]) == 1 and "secret" not in "".join(lines), lines


def test_sources_that_refuse_to_be_read_do_not_fail_the_copy(data, monkeypatch, capsys):
    """A report whose size and a settings file whose state Windows refuses to tell: the database is still copied. The
    writer's temp file is not counted for the space."""
    reports, settings = data.root / "reports", data.root / "config.yaml"
    settings.write_text("backup: true\n", encoding="utf-8")
    before = backup._source_bytes(data.src)
    (reports / "game-2.html.123.456.tmp").write_bytes(b"x" * 5000)
    assert backup._source_bytes(data.src) == before
    real_stat = Path.stat

    def denied(self, **k):
        if self in (reports / "game-1.html", settings):
            raise PermissionError(13, "access is denied")
        return real_stat(self, **k)

    monkeypatch.setattr(Path, "stat", denied)
    got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    lines = _backup_lines(capsys)
    monkeypatch.setattr(Path, "stat", real_stat)
    assert got == data.target / _name(NOW) and db.quick_check(got / backup.DB_NAME) is None, lines
    assert _names(got / "reports") == ["assets", "game-1.html"] and not (got / "config.yaml").exists(), lines
    assert len([ln for ln in lines if "warning: config.yaml not read (PermissionError)" in ln]) == 1, lines


def test_cleanup_refuses_settings_that_no_copy_of_ours_holds(data):
    """An unmarked folder with a config.yaml is not one of ours, and neither is a folder of that name in a copy."""
    unmarked = _stamp(data.target, NOW - timedelta(days=1), data.src)
    db.backup_marker(unmarked).unlink()
    (unmarked / "reports").mkdir()
    assert backup._managed(unmarked) is True
    (unmarked / "config.yaml").write_text("backup: true\n", encoding="utf-8")
    folder = _stamp(data.target, NOW - timedelta(days=2), data.src)
    (folder / "config.yaml").mkdir()
    assert backup._managed(unmarked) is False and backup._managed(folder) is False


# --- a backup folder on a network share ---------------------------------------------------------------------------
def test_a_backup_to_a_path_with_a_host_part_is_made_and_offered(data):
    r"""A path that starts with two slashes, as \\host\share does: Path.as_uri() puts its first part into the URI's
    authority, and sqlite refuses that. The \\?\ form of a local folder has the same shape and needs no share."""
    share = Path("\\\\?\\" + str(data.target))
    cfg = _cfg(share)
    got = backup.run(cfg, str(data.src), now=NOW)
    assert got == share / _name(NOW) and _names(data.target) == [_name(NOW)]
    assert backup.fullest_good(cfg, now=NOW) == got
    before = db.backup_before_migration(data.src, share, db.SCHEMA_VERSION, db.SCHEMA_VERSION + 1, now=NOW)
    assert _sqlite_says(data.target / before.name / backup.DB_NAME) is None
    assert db.start_check_blocks(got / backup.DB_NAME) is False
    assert db.quick_check(got / backup.DB_NAME) is None


# --- the nightly task registration ---------------------------------------------
# The nightly task \BackpostBackup: checked and registered via in-process COM on normal installs, or via
# SCHTASKS_HOOK under BACKPOST_REPLICA=1. Both paths use test stand-ins and guards: no real task.
_TASK_XML = ('<?xml version="1.0" encoding="UTF-16"?>\n<Task><Actions Context="Author"><Exec>'
             '<Command>{cmd}</Command><Arguments>backup</Arguments></Exec></Actions></Task>\n')
# Windows' own answer for a task made from backup.task_xml: another order, a URI and a UserId added, and every part with
# Task Scheduler's default left out.
_ACCOUNT = "S-1-5-21-1-2-3-1001"  # invented
_WINDOWS_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Backpost nightly backup</Description>
    <URI>\\BackpostBackup</URI>
  </RegistrationInfo>
  <Principals>
    <Principal id="Author">
      <UserId>S-1-5-21-1-2-3-1001</UserId>
      <LogonType>InteractiveToken</LogonType>
    </Principal>
  </Principals>
  <Settings>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <StartWhenAvailable>true</StartWhenAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
  </Settings>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>2026-01-01T03:00:00</StartBoundary>
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Actions Context="Author">
    <Exec>
      <Command>{cmd}</Command>
      <Arguments>backup</Arguments>
    </Exec>
  </Actions>
</Task>"""


class _FakeSchtasks:
    """subprocess.run for backup.py: a task table, every call and log line in one ordered event list. It writes bytes,
    as a console program does."""

    def __init__(self, tasks, create_rc=0, query_new_rc=None, delete_rc=0):
        self.tasks, self.create_rc, self.query_new_rc, self.delete_rc = dict(tasks), create_rc, query_new_rc, delete_rc
        self.events = []
        self.xml_seen = []  # (path, raw bytes) of each /Create /XML file, read during the call

    def __call__(self, argv, **kw):
        argv = list(argv)
        assert argv[0] == "schtasks" or Path(argv[0]).name.lower() == "schtasks.cmd", argv
        assert not kw.get("text"), "schtasks answers in more than one encoding: backup.py decodes the bytes itself"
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
                out = _TASK_XML.format(cmd=self.tasks[name]).encode("utf-16")
        elif verb == "/Delete":
            rc = self.delete_rc
            if rc == 0:
                self.tasks.pop(name, None)
        return SimpleNamespace(returncode=rc, stdout=out, stderr=b"")

    def runs(self, verb):
        return [e[1] for e in self.events if e[0] == "run" and e[1][1] == verb]


class _FakeTaskCom:
    """In-memory wincom Task Scheduler stand-in for normal-install backup tests."""

    def __init__(self, tasks, register_ok=True, query_after_register=True):
        self.tasks = dict(tasks)
        self.register_ok = register_ok
        self.query_after_register = query_after_register
        self.events = []
        self.xml_seen = []

    def get_task_xml(self, name):
        self.events.append(("get", name))
        if not self.query_after_register and any(e[0] == "register" for e in self.events):
            return None
        return self.tasks.get(name)

    def register_task_xml(self, name, xml):
        self.events.append(("register", name))
        self.xml_seen.append((name, xml))
        if not self.register_ok:
            raise OSError("COM RegisterTask refused")
        self.tasks[name] = xml

    def delete_task(self, name):
        self.events.append(("delete", name))
        self.tasks.pop(name, None)

    def calls(self, kind):
        return [e for e in self.events if e[0] == kind]


@pytest.fixture
def task_world(tmp_path, monkeypatch):
    """(local, fake factory): LOCALAPPDATA in tmp_path; normal installs use fake COM, replicas use fake schtasks."""
    from backpost import wincom
    local = tmp_path / "Local"
    (local / brand.INSTALL_FOLDER / "current").mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.delenv("BACKPOST_SCHTASKS", raising=False)

    def no_schtasks(argv, **kw):
        raise AssertionError(f"normal install must not run schtasks: {argv}")

    def no_com(fn_name):
        def _fail(*a, **k):
            raise AssertionError(f"test reached real Task Scheduler COM ({fn_name}): {a}")
        return _fail

    monkeypatch.setattr(backup.subprocess, "run", no_schtasks)
    for _fn in ("get_task_xml", "register_task_xml", "delete_task"):
        monkeypatch.setattr(wincom, _fn, no_com(_fn))
    monkeypatch.setattr(backup, "_account_id", lambda: _ACCOUNT)

    def make(tasks, *, replica=False, **kw):
        if replica:
            fake = _FakeSchtasks(tasks, **kw)
            monkeypatch.setattr(backup.subprocess, "run", fake)
            monkeypatch.setattr(backup, "_log", lambda line: fake.events.append(("log", line)))
            return fake
        fake = _FakeTaskCom(tasks, **kw)
        monkeypatch.setattr(wincom, "get_task_xml", fake.get_task_xml)
        monkeypatch.setattr(wincom, "register_task_xml", fake.register_task_xml)
        monkeypatch.setattr(wincom, "delete_task", fake.delete_task)
        monkeypatch.setattr(backup, "_log", lambda line: fake.events.append(("log", line)))
        return fake
    return local, make


def _engine(local):
    return local / brand.INSTALL_FOLDER / "current" / "backpost-engine.exe"


def test_task_registered_then_queried(task_world):
    local, make = task_world
    fake = make({})
    new_exe = _engine(local)
    tn = backup.task_name(_ACCOUNT)
    assert backup.ensure_task(new_exe) is True, fake.events
    assert [e for e in fake.events if e[0] != "log"] == [
        ("get", tn), ("register", tn), ("get", tn), ("get", backup.TASK_NAME)], fake.events
    assert str(new_exe) in fake.tasks[tn], fake.tasks
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert logs == [f"task {tn} registered"], logs


def test_task_up_to_date_skips_registration(task_world):
    """When the existing COM task already matches exe, backup arg, 03:00, and StartWhenAvailable, no write runs."""
    local, make = task_world
    new_exe = _engine(local)
    tn = backup.task_name(_ACCOUNT)
    fake = make({tn: backup.task_xml(new_exe)})
    assert backup.ensure_task(new_exe) is True, fake.events
    assert [e for e in fake.events if e[0] != "log"] == [("get", tn)], fake.events
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert logs == [f"task {tn} already up to date"], logs


def test_parts_that_change_no_run_do_not_make_a_task_differ():
    """The idle times count only for a task that waits for an idle PC, and Windows can add them."""
    exe = Path(r"C:\Backpost\Backpost.exe")
    xml = _WINDOWS_XML.format(cmd=f'"{exe}"')
    timed = xml.replace("    <IdleSettings>", "    <IdleSettings>\n      <Duration>PT10M</Duration>\n"
                                              "      <WaitTimeout>PT1H</WaitTimeout>")
    assert timed != xml
    ours = backup._task_facts(backup.task_xml(exe), _ACCOUNT)
    assert backup._task_facts(timed, _ACCOUNT) == backup._task_facts(xml, _ACCOUNT) == ours


def test_the_account_is_the_one_that_windows_names():
    """The id is a real one, so no failure text shows it."""
    sid = backup._account_id()
    told = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"], capture_output=True, timeout=30,
                          creationflags=subprocess.CREATE_NO_WINDOW).stdout
    same = sid.startswith("S-1-") and told.strip().endswith(f'"{sid}"'.encode())
    del sid, told
    assert same, "the account id of this process is not the one that whoami gives"


def _windows_answer(exe) -> str:
    """The XML that Windows gives for the task of `exe` (wincom.get_task_xml)."""
    return _WINDOWS_XML.replace("{cmd}", f'"{exe}"')


@pytest.mark.parametrize("written", [str, lambda text: text.upper().strip('"')], ids=["as-written", "case-and-quotes"])
def test_a_task_that_is_already_right_is_not_written_again(task_world, written):
    """A program that writes a scheduled task at each logon looks like malware to a security tool: a start reads the
    task and leaves it."""
    local, make = task_world
    exe = local / "Müller" / "Backpost.exe"
    tn = backup.task_name(_ACCOUNT)
    fake = make({tn: _WINDOWS_XML.replace("{cmd}", written(f'"{exe}"'))})
    for _ in range(2):
        assert backup.ensure_task(exe) is True, fake.events
    assert [e for e in fake.events if e[0] != "log"] == [("get", tn)] * 2, fake.events


@pytest.mark.parametrize("old, new", [
    ("Backpost.exe", "backpost-engine.exe"),
    ("<Arguments>backup</Arguments>", "<Arguments>backup --all</Arguments>"),
    ("T03:00:00", "T04:00:00"),
    ("<DaysInterval>1<", "<DaysInterval>7<"),
    ("<StartWhenAvailable>true</StartWhenAvailable>", ""),
    ("<ExecutionTimeLimit>PT1H</ExecutionTimeLimit>", ""),
    ("  </Settings>", "    <Enabled>false</Enabled>\n  </Settings>"),
    ("      <LogonType>", "      <RunLevel>HighestAvailable</RunLevel>\n      <LogonType>"),
    ("    </Exec>", "    </Exec>\n    <Exec><Command>other.exe</Command></Exec>"),
    ("      <ScheduleByDay>", "      <EndBoundary>2026-02-01T00:00:00</EndBoundary>\n      <ScheduleByDay>"),
    ("      <ScheduleByDay>", "      <Repetition><Interval>PT5M</Interval></Repetition>\n      <ScheduleByDay>"),
    ("      <ScheduleByDay>", "      <RandomDelay>PT4H</RandomDelay>\n      <ScheduleByDay>"),
    ("  </Triggers>", "    <LogonTrigger />\n  </Triggers>"),
    ("  </Settings>", "    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>\n  </Settings>"),
    ("  </Settings>", "    <DisallowStartOnRemoteAppSession>true</DisallowStartOnRemoteAppSession>\n  </Settings>"),
    ("    </Exec>", "      <WorkingDirectory>C:\\other</WorkingDirectory>\n    </Exec>"),
    (_ACCOUNT, "S-1-5-21-1-2-3-1002"),
    (f"<UserId>{_ACCOUNT}</UserId>", "<GroupId>S-1-5-32-545</GroupId>"),
    ("<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>", ""),
    ("<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>", ""),
    ("  </Settings>", "    <RunOnlyIfIdle>true</RunOnlyIfIdle>\n  </Settings>"),
    ("PT1H", "PT1M"),
    ("      <ScheduleByDay>", "      <Enabled>false</Enabled>\n      <ScheduleByDay>"),
    ("<Task version", "<Task <broken version"),
], ids=["program", "arguments", "time", "days", "missed-run", "time-limit", "disabled", "run-level", "second-action",
        "end-date", "repetition", "random-delay", "second-trigger", "network-only", "remote-session", "working-folder",
        "another-account", "group", "no-start-on-battery", "stop-on-battery", "only-when-idle",
        "one-minute-limit", "trigger-off", "no-xml"])
def test_a_task_that_differs_is_written_again(task_world, old, new):
    """No line in the log names an account."""
    local, make = task_world
    exe = local / "Backpost.exe"
    tn = backup.task_name(_ACCOUNT)
    right = _windows_answer(exe)
    assert right.count(old) == 1, old
    fake = make({tn: right.replace(old, new)})
    assert backup.ensure_task(exe) is True, fake.events
    assert fake.xml_seen == [(tn, backup.task_xml(exe))], fake.events
    assert not [e for e in fake.events if e[0] == "log" and "S-1-" in e[1]], fake.events


def test_a_task_is_written_again_when_the_own_account_is_unknown(task_world, monkeypatch):
    local, make = task_world
    exe = local / "Backpost.exe"
    fake = make({backup.TASK_NAME: _windows_answer(exe)})
    monkeypatch.setattr(backup, "_account_id", lambda: "")
    assert backup.ensure_task(exe) is True and len(fake.calls("register")) == 1, fake.events


def test_a_refused_task_leaves_the_windows_error_code_in_the_log(task_world, monkeypatch):
    """The code names the cause on a Windows of any language."""
    from backpost import wincom
    local, make = task_world
    fake = make({})
    access_denied = 0x80070005 - 2**32  # an HRESULT is a signed 32-bit number
    monkeypatch.setattr(wincom, "register_task_xml", lambda name, xml: wincom._check(access_denied, "RegisterTask"))
    assert backup.ensure_task(_engine(local)) is False
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert any("0x80070005" in line for line in logs), logs


def _oem_letter() -> str:
    """A letter outside ASCII that this PC's OEM code page has: no single letter is in all of them."""
    for letter in "üαяאقก":
        try:
            if letter.encode("oem").decode("oem") == letter:
                return letter
        except UnicodeError:
            continue
    raise AssertionError("no sample letter is in the OEM code page of this PC")


def test_a_refused_replica_task_names_its_reason_in_the_windows_language(task_world, tmp_path, monkeypatch):
    """schtasks writes its message in the OEM code page. The ANSI page of text=True can have no letter for such a byte
    (0x81, the letter ü of the page 850), and the decode error then took the place of the reason."""
    local, make = task_world
    hook = tmp_path / "schtasks.cmd"
    hook.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setenv("BACKPOST_SCHTASKS", str(hook))
    fake = make({}, replica=True)
    message = f"FEHLER: Zugriff verweigert: M{_oem_letter()}ller."

    def refuse(argv, **kw):
        fake(argv, **kw)
        return SimpleNamespace(returncode=1, stdout=b"", stderr=message.encode("oem"))
    monkeypatch.setattr(backup.subprocess, "run", refuse)
    assert backup.ensure_task(_engine(local)) is False
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert any(message in line for line in logs), logs


def test_task_not_registered_is_not_queried(task_world):
    local, make = task_world
    fake = make({}, register_ok=False)
    tn = backup.task_name(_ACCOUNT)
    assert backup.ensure_task(_engine(local)) is False
    assert [e[0] for e in fake.events if e[0] != "log"] == ["get", "register"], fake.events
    assert fake.tasks == {}, fake.events
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert logs[-1] == f"task {tn} not registered", logs


def test_task_that_does_not_query_is_reported(task_world):
    local, make = task_world
    fake = make({}, query_after_register=False)
    tn = backup.task_name(_ACCOUNT)
    assert backup.ensure_task(_engine(local)) is False
    logs = [e[1] for e in fake.events if e[0] == "log"]
    assert logs == [f"task {tn} does not query"], logs


def _backup_on_at_start(monkeypatch, tmp_path):
    """The start reads config.yaml first; here a config with backup on, in a tmp data root."""
    from backpost import config, frozen
    monkeypatch.setattr(frozen, "data_root", lambda *a: tmp_path)
    monkeypatch.setattr(config, "load", lambda path, **k: _cfg(tmp_path / "OneDrive" / "BackpostBackup"))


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
    fake = make({backup.TASK_NAME: _TASK_XML.format(cmd=f'"{engine}"')})  # the command of an earlier release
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
    tn = backup.task_name(_ACCOUNT)
    assert len(fake.calls("register")) == 1, fake.events
    cmd = backup._task_command(fake.tasks[tn])
    assert cmd == f'"{want}"', fake.tasks
    assert backup.inside_install(cmd), fake.tasks
    assert backup.TASK_NAME not in fake.tasks, fake.tasks  # legacy task migrated once


def test_schtasks_hook_is_dead_outside_the_replica(task_world, tmp_path, monkeypatch):
    """A normal install never runs another program through BACKPOST_SCHTASKS: without BACKPOST_REPLICA=1
    ensure_task uses COM directly and never spawns schtasks or the hook file."""
    local, make = task_world
    other = tmp_path / "evil.exe"
    other.write_bytes(b"MZ")
    monkeypatch.setenv("BACKPOST_SCHTASKS", str(other))
    for flag in (None, "0", "", "true", " 1"):
        if flag is None:
            monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
        else:
            monkeypatch.setenv("BACKPOST_REPLICA", flag)
        assert backup.schtasks_program() is None, flag
        fake = make({})  # guards subprocess.run so neither evil.exe nor schtasks runs
        assert backup.ensure_task(_engine(local)) is True, flag
        assert len(fake.calls("register")) == 1, fake.events


@pytest.mark.parametrize("hook", ["unset", "relative", "missing"])
def test_replica_without_the_fake_never_runs_schtasks(task_world, tmp_path, monkeypatch, hook):
    """Under the replica flag with no usable hook no process starts and no COM call runs."""
    local, make = task_world
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    if hook == "unset":
        monkeypatch.delenv("BACKPOST_SCHTASKS", raising=False)
    else:
        monkeypatch.setenv("BACKPOST_SCHTASKS", "schtasks.cmd" if hook == "relative" else str(tmp_path / "no.cmd"))
    fake = make({}, replica=True)
    assert backup.schtasks_program() is None
    assert backup.ensure_task(_engine(local)) is False
    assert [e for e in fake.events if e[0] == "run"] == [] and fake.tasks == {}, fake.events
    assert backup._schtasks("/Query", "/TN", backup.TASK_NAME) == (None, b"")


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
    """On a normal install register_task passes the full XML straight to COM with no temp file on disk."""
    local, make = task_world
    fake = make({})
    state = tmp_path / "state"
    exe = tmp_path / "A & B dir" / "backpost-engine.exe"
    assert backup.register_task(exe, state_dir=state) is True, fake.events
    (name, text), = fake.xml_seen
    assert name == backup.task_name(_ACCOUNT)
    assert "A &amp; B dir" in text and "A & B" not in text, text  # the exe path is XML-escaped
    got = _xml_settings(text.encode("utf-16"))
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
    assert not state.exists()  # normal install writes no temp XML file at all


@pytest.mark.parametrize("how", ["exit", "raises"])
def test_task_xml_gone_after_a_failed_create(task_world, tmp_path, monkeypatch, how):
    """Under BACKPOST_REPLICA=1 the schtasks hook temp XML file is removed even when create fails."""
    local, make = task_world
    hook = tmp_path / "schtasks.cmd"
    hook.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setenv("BACKPOST_SCHTASKS", str(hook))
    fake = make({}, replica=True, create_rc=1)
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
    """Under BACKPOST_REPLICA=1 a failed /XML create falls back to /TR."""
    local, make = task_world
    hook = tmp_path / "schtasks.cmd"
    hook.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setenv("BACKPOST_SCHTASKS", str(hook))
    fake = make({}, replica=True)
    calls = []

    def first_fails(argv, **kw):
        calls.append(argv)
        out = fake(argv, **kw)
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"nightly bad xml") if len(calls) == 1 else out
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


def test_relative_state_folder_writes_no_xml(task_world, tmp_path, monkeypatch):
    local, make = task_world
    hook = tmp_path / "schtasks.cmd"
    hook.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setenv("BACKPOST_SCHTASKS", str(hook))
    fake = make({}, replica=True)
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
    from backpost import app_log, config, frozen
    logs = tmp_path / "logs"
    monkeypatch.setattr(frozen, "data_root", lambda *a: data.root)
    monkeypatch.setattr(app_log, "_logs_dir", lambda root: logs)
    monkeypatch.setattr(config, "load", lambda path, **k: _cfg(data.target))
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
    from backpost import app_log, config, frozen
    logs = tmp_path / "logs"
    monkeypatch.setattr(frozen, "data_root", lambda *a: data.root)
    monkeypatch.setattr(app_log, "_logs_dir", lambda root: logs)

    def bad(path, **k):
        raise config.ConfigError("nightly broken yaml")
    monkeypatch.setattr(config, "load", bad)
    assert main_mod.run_backup() == 1
    text = "".join(p.read_text(encoding="utf-8") for p in logs.glob("engine-*.txt"))
    assert "backup: warning: skipped, nightly broken yaml" in text, text


def test_a_nightly_failure_is_one_line_never_a_traceback(data, tmp_path, monkeypatch):
    """The windowed exe shows an unhandled exception in a dialog: any failure of the nightly run is one line in
    the engine log and exit 1. A data folder that cannot be found: one line, exit 1."""
    import backpost.__main__ as main_mod
    from backpost import app_log, config, frozen
    logs = tmp_path / "logs"
    monkeypatch.setattr(frozen, "data_root", lambda *a: data.root)
    monkeypatch.setattr(app_log, "_logs_dir", lambda root: logs)

    def boom(path, **k):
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
    assert _backup_lines(capsys) == ["backup: catch-up off: the backup folder does not exist"]


def test_a_backup_folder_that_is_gone_is_not_named_in_the_log(tmp_path, data, capsys):
    """The owner keeps folder names out of the diagnostics zip, which holds this line."""
    gone = tmp_path / "Smith Family Drive" / "BackpostBackup"
    assert backup.run(_cfg(gone), data.src) is None
    assert _backup_lines(capsys) == ["backup: warning: skipped, the backup folder does not exist"]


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
    monkeypatch.setattr(config, "load", lambda path, **k: _cfg(data.target))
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
        assert info["total_copies"] == backup.KEEP
        assert info["newest_day_time"] == "Wed, Dec 9, 3:00 PM"
        assert all("SecretPlayerFolder" not in line and str(data.target) not in line for line in logs), logs
    finally:
        backup.set_sink(None)


def test_two_windows_users_keep_separate_backup_tasks_and_migrate_legacy_safely(task_world, tmp_path, monkeypatch):
    """Intent (per-user task): Two Windows accounts on one PC each get their own backup task name with a hashed tag
    (never a raw SID), migrate a legacy `BackpostBackup` task only when owned by that account, and unregister only
    their own task."""
    local, make = task_world
    sid_a = "S-1-5-21-100-200-300-1001"
    sid_b = "S-1-5-21-100-200-300-1002"
    name_a = backup.task_name(sid_a)
    name_b = backup.task_name(sid_b)
    assert name_a != name_b
    assert name_a.startswith(backup.TASK_NAME + "-") and name_b.startswith(backup.TASK_NAME + "-")
    assert "S-1-" not in name_a and "S-1-" not in name_b

    local_a = tmp_path / "UserA" / "Local"
    local_b = tmp_path / "UserB" / "Local"
    exe_a = _engine(local_a)
    exe_b = _engine(local_b)

    # Seed legacy BackpostBackup owned by User A
    monkeypatch.setenv("LOCALAPPDATA", str(local_a))
    monkeypatch.setattr(backup, "_account_id", lambda: sid_a)
    legacy_a_xml = _windows_answer(exe_a).replace(_ACCOUNT, sid_a)
    fake = make({backup.TASK_NAME: legacy_a_xml})

    # User B registers first: must NOT delete User A's legacy BackpostBackup
    monkeypatch.setenv("LOCALAPPDATA", str(local_b))
    monkeypatch.setattr(backup, "_account_id", lambda: sid_b)
    monkeypatch.setattr(sys, "executable", str(exe_b))
    assert backup.ensure_task(exe_b) is True, fake.events
    assert name_b in fake.tasks
    assert backup.TASK_NAME in fake.tasks, "User B must not delete User A's legacy task"

    # User A registers: creates name_a and migrates/removes its own legacy BackpostBackup
    monkeypatch.setenv("LOCALAPPDATA", str(local_a))
    monkeypatch.setattr(backup, "_account_id", lambda: sid_a)
    monkeypatch.setattr(sys, "executable", str(exe_a))
    assert backup.ensure_task(exe_a) is True, fake.events
    assert name_a in fake.tasks and name_b in fake.tasks
    assert backup.TASK_NAME not in fake.tasks, "User A's legacy task should be cleaned up once migrated"

    # User A unregisters: removes only name_a, leaving User B's task intact
    assert backup.unregister_task() == "removed", fake.events
    assert name_a not in fake.tasks and name_b in fake.tasks

    # User B uninstalls: removes only name_b; no raw SID ever appears in logs
    monkeypatch.setenv("LOCALAPPDATA", str(local_b))
    monkeypatch.setattr(backup, "_account_id", lambda: sid_b)
    monkeypatch.setattr(sys, "executable", str(exe_b))
    backup.uninstall_tasks()
    assert name_b not in fake.tasks
    assert not [e for e in fake.events if e[0] == "log" and "S-1-" in e[1]], fake.events


def test_two_pcs_sharing_one_backup_folder_keep_each_pcs_copies_untouched(data, tmp_path, monkeypatch):
    """Intent (shared backup folder): Two PCs (distinct data roots) sharing one OneDrive folder each keep their own
    3 copies, never delete or open the other PC's copies during pruning, handle same-second stamp collisions, and
    only count their own copies for catch-up and pre-schema pruning."""
    import builtins

    shared = tmp_path / "OneDrive" / "BackpostBackup"
    root_a = tmp_path / "pc_a"
    root_b = tmp_path / "pc_b"
    db_a = _with_history(data.src, root_a / backup.DB_NAME, matches=200)
    db_b = _with_history(data.src, root_b / backup.DB_NAME, matches=50)
    cfg = _cfg(shared)

    # PC-B runs 5 backups across 5 days -> keeps its own 3 copies
    b_times = [NOW - timedelta(days=d, hours=2) for d in (10, 8, 5, 3, 1)]
    for when in b_times:
        assert backup.run(cfg, str(db_b), now=when) is not None
    b_kept = sorted(_names(shared))
    assert len(b_kept) == backup.KEEP, b_kept

    # Record every file open under PC-B's folders while PC-A runs 5 backups and prunes
    b_paths = [shared / name for name in b_kept]
    opened_b: list[str] = []
    real_open = builtins.open
    real_sqlite_connect = sqlite3.connect

    def spy_open(path, *a, **kw):
        p = str(path)
        if any(str(bp) in p for bp in b_paths):
            opened_b.append(p)
        return real_open(path, *a, **kw)

    def spy_connect(target, *a, **kw):
        t = str(target)
        if any(bp.name in t for bp in b_paths):
            opened_b.append(t)
        return real_sqlite_connect(target, *a, **kw)

    monkeypatch.setattr(builtins, "open", spy_open)
    monkeypatch.setattr(sqlite3, "connect", spy_connect)

    a_times = [NOW - timedelta(days=d) for d in (9, 7, 4, 2, 0)]
    for when in a_times:
        assert backup.run(cfg, str(db_a), now=when) is not None

    monkeypatch.undo()
    assert opened_b == [], f"PC-A opened PC-B's backup files during pruning: {opened_b}"
    all_names = _names(shared)
    assert len(all_names) == backup.KEEP * 2, all_names
    for bp in b_paths:
        assert bp.is_dir() and (bp / backup.DB_NAME).is_file()

    # Same-second collision with PC-B's newest stamp advances PC-A's stamp by 1 second without overwriting PC-B
    collide_at = b_times[-1]
    b_before_bytes = (shared / _name(collide_at) / backup.DB_NAME).read_bytes()
    got_collide = backup.run(cfg, str(db_a), now=collide_at)
    assert got_collide is not None
    assert got_collide.name == _name(collide_at + timedelta(seconds=1))
    assert (shared / _name(collide_at) / backup.DB_NAME).read_bytes() == b_before_bytes
    assert backup.source_marker(shared / _name(collide_at), backup.source_id(root_b)).is_file()
    assert backup.source_marker(got_collide, backup.source_id(root_a)).is_file()

    # Catch-up for a fresh PC-C is NOT suppressed by PC-A/PC-B's recent copies
    root_c = tmp_path / "pc_c"
    db_c = _with_history(data.src, root_c / backup.DB_NAME, matches=10)
    got_c = backup.catch_up(cfg, str(db_c), now=NOW + timedelta(minutes=5))
    assert got_c is not None and got_c.parent == shared
    assert backup.source_marker(got_c, backup.source_id(root_c)).is_file()

    # Pre-schema pruning for PC-A leaves PC-B's pre-schema copies untouched
    id_a = backup.source_id(root_a)
    id_b = backup.source_id(root_b)
    for k, src_id in ((1, id_b), (2, id_b), (3, id_a), (4, id_a), (5, id_a)):
        folder = shared / f"{db.SCHEMA_BACKUP_PREFIX}v8-v9-{_name(NOW - timedelta(days=20 + k))}"
        folder.mkdir()
        db.backup_marker(folder).touch()
        backup.source_marker(folder, src_id).touch()
        shutil.copyfile(db_a if src_id == id_a else db_b, folder / backup.DB_NAME)
    assert backup.run(cfg, str(db_a), now=NOW + timedelta(days=1), prune_pre_schema=True) is not None
    remaining_pre = sorted(p.name for p in shared.iterdir() if p.name.startswith(db.SCHEMA_BACKUP_PREFIX))
    b_pre = [n for n in remaining_pre if backup.source_marker(shared / n, id_b).is_file()]
    a_pre = [n for n in remaining_pre if backup.source_marker(shared / n, id_a).is_file()]
    assert len(b_pre) == 2 and len(a_pre) == backup.KEEP_PRE_SCHEMA, (b_pre, a_pre)


def test_a_second_that_another_pc_is_writing_is_left_to_it(data):
    """Intent (shared backup folder): both PCs start at 3:00:00, and the other PC's copy is still a .part folder. This
    PC makes its copy one second later instead of none, and leaves the .part alone."""
    data.target.mkdir(parents=True, exist_ok=True)
    theirs = data.target / f"{_name(NOW)}.part"
    theirs.mkdir()
    mark = backup.source_marker(theirs, "0123456789ab")
    mark.touch()
    got = backup.run(_cfg(data.target), str(data.src), now=NOW)
    assert got is not None and got.name == _name(NOW + timedelta(seconds=1))
    assert _names(theirs) == [mark.name]


def test_cleanup_leaves_the_copy_of_another_pc_when_a_read_of_it_fails(data, monkeypatch):
    """Intent (shared backup folder): "never removes a copy of another PC". OneDrive can refuse one read of a folder and
    answer the next. A mark that was not read is not the same as no mark: a copy with none is this PC's own."""
    old = [NOW - timedelta(days=d) for d in (40, 30, 20, 12, 9, 3)]
    for when in old:
        folder = data.target / _name(when)
        folder.mkdir(parents=True)
        db.backup_marker(folder).touch()
        shutil.copyfile(data.src, folder / backup.DB_NAME)
    refused = {data.target / _name(old[1]): 1, data.target / _name(old[2]): 2}  # The number of the read that fails
    for theirs in refused:
        backup.source_marker(theirs, "0123456789ab").touch()
    reads = dict.fromkeys(refused, 0)
    real = Path.iterdir

    def iterdir(self):
        if self in refused:
            reads[self] += 1
            if reads[self] == refused[self]:
                raise PermissionError(13, "Access is denied")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    assert backup.run(_cfg(data.target), str(data.src), now=NOW) is not None
    monkeypatch.undo()
    assert all(reads[theirs] >= nth and theirs.is_dir() for theirs, nth in refused.items()), reads
    assert not (data.target / _name(old[0])).exists(), "the cleanup did run"


def test_the_settings_row_counts_only_the_copies_of_this_data_folder(data):
    """Intent (the owner's answer of 2026-12-23): in a shared folder the Settings row counts this PC's copies, and its
    newest date is the newest of those. A copy of before the marks counts. The others have a count of their own: a new
    PC with none of its own must not read "No copies yet"."""
    from backpost import timeutil
    fmt = SimpleNamespace(hour12=True, month_first=True)
    mine = backup.source_id(data.root)
    newest, older = NOW - timedelta(days=2), NOW - timedelta(days=4)
    for when, owner in ((older, None), (newest, mine), (NOW - timedelta(days=1), "0123456789ab")):
        folder = data.target / _name(when)
        folder.mkdir(parents=True)
        (folder / backup.DB_NAME).write_bytes(b"x" * 100)
        if owner:
            backup.source_marker(folder, owner).touch()
    info = backup.copies_info(_cfg(data.target), root=data.root, now=NOW, form=fmt)
    assert (info["total_copies"], info["other_copies"]) == (2, 1)
    assert [c["name"] for c in info["copies"]] == [_name(newest), _name(older)]
    assert info["newest_day_time"] == timeutil.day_clock_text(newest, NOW, fmt)
