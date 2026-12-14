"""the start's quick_check leaves the start path. Watch mode starts first and the check runs after it on
its own read-only connection (__main__.StartCheck); a failed check gives the same lines and exit 4 as the check
before the connect; a pending schema migration still checks first, before any write. Hooks are injected; no test
depends on a timing bound."""
import random
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import brand, db

ARGS = SimpleNamespace(backfill=False, backfill_extras=False, supervised=True)


def _engine_folder(tmp_path, monkeypatch) -> Path:
    """config.yaml (demos and backup folders under tmp_path) as the cwd; returns the backup target."""
    target = tmp_path / "bk"
    (tmp_path / "demos").mkdir()
    (tmp_path / "config.yaml").write_text(
        'player_ids: ["Epic:00000000000000000000000000000000"]\nplaylists: [11, 13]\n'
        f'demos_dir: "{(tmp_path / "demos").as_posix()}"\nbackup_dir: "{target.as_posix()}"\n',
        encoding="utf-8", newline="\n")
    monkeypatch.chdir(tmp_path)
    return target


def _make_db(path: Path, rows: int = 300) -> Path:
    con = db.connect(path)
    try:
        con.execute("CREATE TABLE probe_rows (id INTEGER PRIMARY KEY, v TEXT)")
        con.execute("CREATE INDEX probe_rows_v ON probe_rows (v)")
        con.executemany("INSERT INTO probe_rows (v) VALUES (?)", [(f"row{i:04d}" + "x" * 200,) for i in range(rows)])
        con.commit()
    finally:
        con.close()
    return path


def _damage_pages(path: Path) -> str:
    """Overwrite the pages of the probe table and its index (the file's tail) with seeded random bytes; page 1 and the
    schema stay readable (connect and the version read work). Returns what quick_check says about the file."""
    data = bytearray(path.read_bytes())
    rng = random.Random(94)
    cut = len(data) - 40 * 4096
    data[cut:] = rng.randbytes(len(data) - cut)
    path.write_bytes(bytes(data))
    said = db.quick_check(path, immutable=True)
    assert said is not None, "fixture: quick_check accepts the overwritten file"
    return said


def _set_version(path: Path, version: int) -> None:
    con = sqlite3.connect(str(path))
    try:
        con.execute(f"PRAGMA user_version = {int(version)}")
        con.commit()
    finally:
        con.close()


def test_start_check_blocks_only_before_a_migration_or_an_unreadable_version(tmp_path):
    current = _make_db(tmp_path / "current.db")
    assert db.start_check_blocks(current) is False
    older = _make_db(tmp_path / "older.db")
    _set_version(older, db.SCHEMA_VERSION - 1)
    assert db.start_check_blocks(older) is True
    assert db.start_check_blocks(tmp_path / "missing.db") is True
    (tmp_path / "empty.db").write_bytes(b"")
    assert db.start_check_blocks(tmp_path / "empty.db") is True
    (tmp_path / "junk.db").write_bytes(random.Random(1).randbytes(64 * 1024))
    assert db.start_check_blocks(tmp_path / "junk.db") is True
    assert not (tmp_path / "missing.db").exists(), "the version read created a file"


def test_watching_starts_before_the_check_ends(tmp_path, monkeypatch, capsys):
    """A current database: connect, then watch mode, then the check (it is held until watch mode began), on the
    path of ./backpost.db without immutable (the app may hold it open); a healthy answer changes nothing."""
    import threading
    import backpost.__main__ as cli
    from backpost import watcher
    _engine_folder(tmp_path, monkeypatch)
    _make_db(tmp_path / brand.DB_NAME)
    monkeypatch.setattr(cli, "START_CHECK_DELAY_S", 0.0)
    events, checked = [], []
    watching, ended = threading.Event(), threading.Event()
    real_check, real_connect = db.quick_check, db.connect

    def check(path, *, immutable=False):
        events.append("check-start")
        watching.wait(10.0)
        checked.append((Path(path).resolve(), immutable))
        answer = real_check(path, immutable=immutable)
        events.append("check-end")
        ended.set()
        return answer

    def connect(*a, **k):
        events.append("connect")
        return real_connect(*a, **k)

    def run(*a, **k):
        events.append("watch")
        watching.set()
        assert ended.wait(10.0), "the check did not run while watch mode ran"

    monkeypatch.setattr(db, "quick_check", check)
    monkeypatch.setattr(db, "connect", connect)
    monkeypatch.setattr(watcher, "run", run)
    assert cli._run(ARGS) == 0
    assert events.index("connect") < events.index("watch") < events.index("check-end"), events
    assert checked == [((tmp_path / brand.DB_NAME).resolve(), False)], checked
    assert "database:" not in capsys.readouterr().out


def test_a_failed_check_after_watching_gives_the_start_check_outcome(tmp_path, monkeypatch, capsys):
    """A damaged database at the current version: watch mode starts, the background check fails, watch mode leaves
    through KeyboardInterrupt (the real interrupt of the main thread), and _run ends exactly as the check before the
    connect did: `database: check failed: <answer>` and `database: no good backup in <target>` as the last two
    lines, no `stopped` line, exit 4."""
    import backpost.__main__ as cli
    from backpost import watcher
    target = _engine_folder(tmp_path, monkeypatch)
    said = _damage_pages(_make_db(tmp_path / brand.DB_NAME, rows=2000))
    assert db.start_check_blocks(tmp_path / brand.DB_NAME) is False, "fixture: the version is not readable"
    monkeypatch.setattr(cli, "START_CHECK_DELAY_S", 0.0)
    events = []

    def run(*a, **k):
        events.append("watch")
        for _ in range(2000):  # Ends at the interrupt; 20 s at most when it never comes
            time.sleep(0.01)
        events.append("no interrupt")

    monkeypatch.setattr(watcher, "run", run)
    capsys.readouterr()
    assert cli._run(ARGS) == 4
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert events == ["watch"], events
    assert lines[-2:] == [f"database: check failed: {said}", f"database: no good backup in {target}"], lines
    assert "stopped" not in lines, lines


def test_a_stop_before_the_check_began_cancels_it(tmp_path, monkeypatch, capsys):
    import backpost.__main__ as cli
    from backpost import watcher
    _engine_folder(tmp_path, monkeypatch)
    _make_db(tmp_path / brand.DB_NAME)
    monkeypatch.setattr(cli, "START_CHECK_DELAY_S", 60.0)
    made, checked = [], []

    class Spy(cli.StartCheck):
        def __init__(self, path):
            super().__init__(path)
            made.append(self)

    monkeypatch.setattr(cli, "StartCheck", Spy)
    monkeypatch.setattr(db, "quick_check", lambda *a, **k: checked.append(a) or "damage")

    def run(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(watcher, "run", run)
    assert cli._run(ARGS) == 0
    assert made and made[0].done.wait(10.0), "the check thread did not end after the stop"
    assert checked == [] and made[0].damage is None
    assert "stopped" in capsys.readouterr().out


@pytest.mark.parametrize("damage", [None, "row 7 missing from index probe_rows_v"], ids=["healthy", "damaged"])
def test_a_pending_migration_checks_before_any_write(tmp_path, monkeypatch, capsys, damage):
    """A database one schema version behind: the check runs before db.connect (which would migrate); on damage
    _run returns 4 with the two lines and never connects or watches; healthy, it connects and watches, and no second
    check runs in the background."""
    import backpost.__main__ as cli
    from backpost import watcher
    target = _engine_folder(tmp_path, monkeypatch)
    _make_db(tmp_path / brand.DB_NAME)
    _set_version(tmp_path / brand.DB_NAME, db.SCHEMA_VERSION - 1)
    before = (tmp_path / brand.DB_NAME).read_bytes()
    monkeypatch.setattr(cli, "START_CHECK_DELAY_S", 0.0)
    events = []

    def check(path, *, immutable=False):
        events.append("check")
        return damage

    def connect(*a, **k):
        events.append("connect")
        return sqlite3.connect(":memory:")  # The migration itself is not this test's subject

    monkeypatch.setattr(db, "quick_check", check)
    monkeypatch.setattr(db, "connect", connect)
    monkeypatch.setattr(cli.bm, "load", lambda *a, **k: {})  # The in-memory stand-in has no tables
    monkeypatch.setattr(watcher, "run", lambda *a, **k: events.append("watch"))
    capsys.readouterr()
    code = cli._run(ARGS)
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    if damage is None:
        assert code == 0 and events == ["check", "connect", "watch"], (code, events)
    else:
        assert code == 4 and events == ["check"], (code, events)
        assert lines[-2:] == [f"database: check failed: {damage}", f"database: no good backup in {target}"], lines
        assert (tmp_path / brand.DB_NAME).read_bytes() == before
