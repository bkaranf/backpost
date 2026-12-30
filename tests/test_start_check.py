"""the start's quick_check leaves the start path. Watch mode starts first and the check runs after it on
its own read-only connection (__main__.StartCheck); a failed check gives the same lines and exit 4 as the check
before the connect; a pending schema migration still checks first, before any write. Hooks are injected; no test
depends on a timing bound."""
import random
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import brand, db

ARGS = SimpleNamespace(backfill=False, supervised=True)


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


def _wal_of_a_hard_stop(path: Path, size: int = 1) -> bytes:
    """The -wal file that a hard stop right after one commit of `size` bytes leaves beside `path`. The database itself is put back to
    its bytes before that commit, with no -wal file beside it."""
    before = path.read_bytes()
    con = sqlite3.connect(str(path))
    try:
        con.execute("INSERT INTO meta (key, value) VALUES ('probe', ?)", ("x" * size,))
        con.commit()
        wal = Path(f"{path}-wal").read_bytes()
    finally:
        con.close()
    assert wal and path.read_bytes() != before, "fixture: the commit is not in the -wal file"
    path.write_bytes(before)
    return wal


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
    lines, no `stopped` line, exit 4. The check is held until watch mode began."""
    import threading
    import backpost.__main__ as cli
    from backpost import watcher
    target = _engine_folder(tmp_path, monkeypatch)
    said = _damage_pages(_make_db(tmp_path / brand.DB_NAME, rows=2000))
    assert db.start_check_blocks(tmp_path / brand.DB_NAME) is False, "fixture: the version is not readable"
    monkeypatch.setattr(cli, "START_CHECK_DELAY_S", 0.0)
    events, watching, real_check = [], threading.Event(), db.quick_check

    def check(path, *, immutable=False):
        watching.wait(10.0)
        return real_check(path, immutable=immutable)

    def run(*a, **k):
        events.append("watch")
        watching.set()
        for _ in range(2000):  # Ends at the interrupt; 20 s at most when it never comes
            time.sleep(0.01)
        events.append("no interrupt")

    monkeypatch.setattr(db, "quick_check", check)
    monkeypatch.setattr(watcher, "run", run)
    capsys.readouterr()
    assert cli._run(ARGS) == 4
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert events == ["watch"], events
    assert lines[-2:] == [f"database: check failed: {said}", f"database: no good backup in {target}"], lines
    assert "stopped" not in lines, lines


def test_damage_found_before_start_returns_gives_the_start_check_outcome(tmp_path, monkeypatch, capsys):
    """The check thread can find the damage and interrupt the main thread while that thread is still inside
    StartCheck.start(). _run once took that for the user's stop: `stopped` and exit 0. Here start() returns only after
    the check ended, so the interrupt always arrives inside it."""
    import backpost.__main__ as cli
    from backpost import watcher
    target = _engine_folder(tmp_path, monkeypatch)
    said = _damage_pages(_make_db(tmp_path / brand.DB_NAME, rows=2000))
    monkeypatch.setattr(cli, "START_CHECK_DELAY_S", 0.0)
    real_start, watched = cli.StartCheck.start, []

    def start(self):
        real_start(self)
        assert self.done.wait(10.0), "the check did not end"

    monkeypatch.setattr(cli.StartCheck, "start", start)
    monkeypatch.setattr(watcher, "run", lambda *a, **k: watched.append("watch"))
    capsys.readouterr()
    assert cli._run(ARGS) == 4
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert watched == [], "fixture: the interrupt came after start()"
    assert lines[-2:] == [f"database: check failed: {said}", f"database: no good backup in {target}"], lines
    assert "stopped" not in lines, lines


@pytest.mark.parametrize("damaged", ["table list page", "second half"])
def test_a_database_whose_table_list_is_damaged_gives_the_check_outcome(tmp_path, monkeypatch, capsys, damaged):
    """The owner's ask for a badly damaged database: "you see Match database damaged with those steps". The version
    is readable, so no check runs before the connect, and the connect fails. The start ends with exit 4 (the app's
    damage state) and not as a crash. The file keeps its bytes, also with the -wal file of a hard stop beside it."""
    import backpost.__main__ as cli
    target = _engine_folder(tmp_path, monkeypatch)
    live = tmp_path / brand.DB_NAME
    db.connect(live).close()
    wal = _wal_of_a_hard_stop(live)
    data = bytearray(live.read_bytes())
    start, end = (100, 4096) if damaged == "table list page" else (len(data) // 2, len(data))
    data[start:end] = random.Random(7).randbytes(end - start)
    live.write_bytes(bytes(data))
    side = Path(f"{live}-wal")
    side.write_bytes(wal)
    assert db.start_check_blocks(live) is False, "fixture: the check runs before the connect"
    capsys.readouterr()
    assert cli._run(ARGS) == 4
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines[-2:] == ["database: check failed: DatabaseError: database disk image is malformed",
                          f"database: no good backup in {target}"], lines
    assert live.read_bytes() == bytes(data), "the damaged database was written to"
    assert side.read_bytes() == wal, "the -wal file was written to"


def test_damage_that_watch_mode_reads_before_the_check_gives_the_check_outcome(tmp_path, monkeypatch, capsys):
    """The same ask for a database with rows: its table list is sound, so the connect works, and watch mode's own reads
    meet the damage before the background check begins. The -wal file of a hard stop is not copied into the file."""
    import backpost.__main__ as cli
    from backpost import watcher
    target = _engine_folder(tmp_path, monkeypatch)
    live = _make_db(tmp_path / brand.DB_NAME, rows=2000)
    wal = _wal_of_a_hard_stop(live)
    said = _damage_pages(live)
    before = live.read_bytes()
    Path(f"{live}-wal").write_bytes(wal)
    monkeypatch.setattr(cli, "START_CHECK_DELAY_S", 60.0)
    monkeypatch.setattr(watcher, "run", lambda cfg, con, *a, **k: con.execute("SELECT v FROM probe_rows").fetchall())
    capsys.readouterr()
    assert cli._run(ARGS) == 4
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert lines[-2:] == [f"database: check failed: {said}", f"database: no good backup in {target}"], lines
    assert live.read_bytes() == before, "the damaged database was written to"


@pytest.mark.parametrize("damaged", ["table list page", "rows"])
def test_the_app_leaves_a_damaged_database_as_it_was_found(tmp_path, monkeypatch, damaged):
    """The approved plan: "Nothing writes to the damaged file". The app opens the database itself: before the engine
    starts, for a save on the Journal page and at a quit. The -wal file of a hard stop is beside it; in the "rows" case
    it is over the 1000 pages after which SQLite's default copies it into the database at the next commit."""
    from backpost import app, app_engine, journal
    _engine_folder(tmp_path, monkeypatch)
    live = _make_db(tmp_path / brand.DB_NAME, rows=2000)
    con = journal.open_write(live)
    try:
        journal.save(con, journal.NEXT_KEY, "mood", 4, journal.local_now())
        con.commit()
    finally:
        con.close()
    if damaged == "rows":
        wal = _wal_of_a_hard_stop(live, size=5_000_000)
        _damage_pages(live)
    else:
        wal = _wal_of_a_hard_stop(live)
        data = live.read_bytes()
        live.write_bytes(data[:100] + random.Random(7).randbytes(3996) + data[4096:])
    before = live.read_bytes()
    side = Path(f"{live}-wal")
    side.write_bytes(wal)
    readable, lines = damaged == "rows", []

    app.journal_at_start(False, live, lines.append)
    assert lines == (["app: journal: next entry cleared at start"] if readable else [])
    assert live.read_bytes() == before, "the start wrote to the damaged database"

    sup = app_engine.Supervisor([sys.executable, "-c", "import sys; sys.exit(4)"], tmp_path, tmp_path / "logs")
    api = app.Api(sup, tmp_path / "reports", tmp_path / "config.yaml")
    shell = app._App(None, None, sup, api)
    sup.start()
    end = time.monotonic() + 30
    while sup.status().state != "database_error" and time.monotonic() < end:
        time.sleep(0.02)
    assert sup.status().state == "database_error"
    assert api.journal_save("mood", 5)["ok"] is readable
    assert live.read_bytes() == before, "a Journal save wrote to the damaged database"

    left = side.read_bytes()
    shell._quit()
    assert shell.closing_for_real
    assert live.read_bytes() == before, "the quit wrote to the damaged database"
    assert side.read_bytes() == left, "the quit wrote to the -wal file"


@pytest.mark.parametrize("where", ["connect", "watch"])
def test_an_error_on_a_sound_database_does_not_read_as_damage(tmp_path, monkeypatch, capsys, where):
    """The damage state asks for a restore of an older copy, so a sound file never gets it."""
    import backpost.__main__ as cli
    from backpost import watcher
    _engine_folder(tmp_path, monkeypatch)
    _make_db(tmp_path / brand.DB_NAME)

    def fail(*a, **k):
        raise sqlite3.IntegrityError("UNIQUE constraint failed: games.game_key")

    monkeypatch.setattr(*((db, "connect") if where == "connect" else (watcher, "run")), fail)
    with pytest.raises(sqlite3.IntegrityError):
        cli._run(ARGS)
    assert "check failed" not in capsys.readouterr().out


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


def _damaged_with_wal(live: Path, damaged: str, *, wal_size: int = 1) -> tuple[bytes, bytes]:
    """Damage `live` (already seeded) and place the -wal file of a hard stop beside it; return (db_bytes, wal_bytes)."""
    wal = _wal_of_a_hard_stop(live, size=wal_size)
    if damaged == "rows":
        _damage_pages(live)
    elif damaged == "header":
        data = live.read_bytes()
        live.write_bytes(random.Random(7).randbytes(100) + data[100:])
    elif damaged == "truncated":
        live.write_bytes(b"")
    else:
        data = live.read_bytes()
        live.write_bytes(data[:100] + random.Random(7).randbytes(3996) + data[4096:])
    before_db = live.read_bytes()
    Path(f"{live}-wal").write_bytes(wal)
    return before_db, wal


@pytest.mark.parametrize("damaged", ["header", "table list page", "rows", "truncated"])
def test_backup_leaves_a_damaged_database_and_wal_unchanged(tmp_path, monkeypatch, damaged):
    """A backup leaves a damaged database and its leftover -wal file untouched, also over 1000 WAL pages."""
    from datetime import datetime
    from backpost import backup, config
    target = _engine_folder(tmp_path, monkeypatch)
    (tmp_path / "reports").mkdir(exist_ok=True)
    live = _make_db(tmp_path / brand.DB_NAME, rows=2000)
    before_db, before_wal = _damaged_with_wal(live, damaged, wal_size=5_000_000 if damaged == "rows" else 1)
    side = Path(f"{live}-wal")
    cfg = config.load(tmp_path / "config.yaml")

    assert backup.run(cfg, live, now=datetime(2026, 12, 26, 12, 0, 0)) is None
    assert not target.exists() or list(target.iterdir()) == []
    assert live.read_bytes() == before_db, "backup.run wrote to the damaged database"
    assert side.read_bytes() == before_wal, "backup.run wrote to or removed the -wal file"


@pytest.mark.parametrize("damaged", ["header", "table list page", "rows", "truncated"])
def test_restore_safety_copy_leaves_a_damaged_database_and_wal_unchanged(tmp_path, monkeypatch, damaged):
    """A restore safety copy leaves a damaged database and its leftover -wal file untouched, also over 1000 WAL pages."""
    from datetime import datetime
    from backpost import restore
    _engine_folder(tmp_path, monkeypatch)
    (tmp_path / "reports").mkdir(exist_ok=True)
    live = _make_db(tmp_path / brand.DB_NAME, rows=2000)
    before_db, before_wal = _damaged_with_wal(live, damaged, wal_size=5_000_000 if damaged == "rows" else 1)
    side = Path(f"{live}-wal")

    safety_dir, can_undo = restore._make_safety_copy(tmp_path, datetime(2026, 12, 26, 12, 0, 0))
    assert can_undo is False
    assert live.read_bytes() == before_db, "restore safety copy wrote to the damaged database"
    assert side.read_bytes() == before_wal, "restore safety copy wrote to or removed the -wal file"
    assert (safety_dir / brand.DB_NAME).read_bytes() == before_db
    assert (safety_dir / f"{brand.DB_NAME}-wal").read_bytes() == before_wal


def _history_entry(guid: str, account_hex: str = "aaa") -> dict:
    return {
        "guid": guid,
        "replay_url": f"https://example.invalid/{guid}.replay",
        "player_name": "p",
        "match": {
            "MatchGUID": guid,
            "Playlist": 11,
            "RecordStartTimestamp": 1766700000,
            "SecondsPlayed": 300,
            "Players": [{"PlayerID": f"Epic|{account_hex}|0", "LastTeam": 0}],
        },
    }


@pytest.mark.parametrize("damaged", ["header", "table list page", "rows", "truncated"])
def test_download_now_leaves_a_damaged_database_and_wal_unchanged(tmp_path, monkeypatch, damaged):
    """Download now leaves a damaged database and its leftover -wal file untouched, also with a large -wal and meta rows."""
    from helpers_watcher_replay_fetch import fake_download
    from backpost import app, config, epic, psynet, replay_fetch
    _engine_folder(tmp_path, monkeypatch)
    with open(tmp_path / "config.yaml", "a", encoding="utf-8", newline="\n") as fh:
        fh.write(f'data_dir: "{tmp_path.as_posix()}"\n')
    live = _make_db(tmp_path / brand.DB_NAME, rows=2000)
    con = db.connect(live)
    try:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '2')",
                    (replay_fetch.TIMED_TRIES_KEY.format("Epic:aaa", "A" * 32),))
        con.commit()
    finally:
        con.close()
    before_db, before_wal = _damaged_with_wal(live, damaged, wal_size=5_000_000 if damaged == "rows" else 1)
    side = Path(f"{live}-wal")

    history_calls = []
    monkeypatch.setattr(replay_fetch.ReplayFetcher, "_rl_is_running", lambda self: False)
    monkeypatch.setattr(epic, "session", lambda *a, **k: {
        "account_id": "aaa", "access_token": "tok", "display_name": "p",
    })
    monkeypatch.setattr(epic, "signed_out_at", lambda: None)
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: history_calls.append(1) or [_history_entry("B" * 32)])
    monkeypatch.setattr(replay_fetch, "_get", fake_download(lambda _url: b"replay-bytes"))

    api = app.Api(None, tmp_path / "reports", tmp_path / "config.yaml")
    api._fetch_now()
    assert api.replays_status()["fetch_message"] == app.DATABASE_DAMAGED_TEXT
    assert history_calls == [], "Download now should stop before fetching when the database is damaged"
    assert live.read_bytes() == before_db, "Download now wrote to the damaged database"
    assert side.read_bytes() == before_wal, "Download now wrote to or removed the -wal file"

    cfg = config.load(tmp_path / "config.yaml")
    direct = replay_fetch.ReplayFetcher(cfg, tmp_path / "demos", str(live))
    assert direct.fetch_now(manual=True) == 0
    assert history_calls == []
    assert live.read_bytes() == before_db
    assert side.read_bytes() == before_wal

    # Supervisor already marked this data root damaged: replays_fetch_now refuses without scanning
    scans = []
    monkeypatch.setattr(db, "quick_check_state", lambda *a, **k: scans.append(a) or ("ok", None))
    sup = SimpleNamespace(database_damaged=True, database_damaged_root=tmp_path.resolve())
    flagged = app.Api(sup, tmp_path / "reports", tmp_path / "config.yaml")
    assert flagged.replays_fetch_now() is False
    assert flagged.replays_status()["fetch_message"] == app.DATABASE_DAMAGED_TEXT
    assert scans == []


def test_download_now_stops_on_locked_check_or_unfinished_restore_and_skips_auto_scan(tmp_path, monkeypatch):
    """Manual Download now refuses when the health check is locked or a restore is unfinished; automatic fetches do not scan."""
    import json
    from backpost import app, config, epic, psynet, replay_fetch, restore
    _engine_folder(tmp_path, monkeypatch)
    with open(tmp_path / "config.yaml", "a", encoding="utf-8", newline="\n") as fh:
        fh.write(f'data_dir: "{tmp_path.as_posix()}"\n')
    # A new install (missing file, or 0-byte file with no -wal) stays ok
    assert db.quick_check_state(tmp_path / "missing.db") == ("ok", None)
    empty = tmp_path / "empty.db"
    empty.write_bytes(b"")
    assert db.quick_check_state(empty) == ("ok", None)

    # Real SQLite exclusive lock: quick_check_state reports locked while quick_check preserves startup lock policy (None)
    locked_db = _make_db(tmp_path / "locked.db", rows=50)
    holder = sqlite3.connect(str(locked_db))
    real_connect = sqlite3.connect
    try:
        assert holder.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone()[0].lower() == "exclusive"
        holder.execute("INSERT INTO probe_rows (v) VALUES ('held')")
        holder.commit()
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: real_connect(*a, **{**k, "timeout": 0}))
        state, detail = db.quick_check_state(locked_db)
        assert state == "locked" and detail is not None
        assert db.quick_check(locked_db) is None
    finally:
        monkeypatch.setattr(sqlite3, "connect", real_connect)
        holder.close()

    live = _make_db(tmp_path / brand.DB_NAME, rows=2000)
    con = db.connect(live)
    try:
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '2')",
                    (replay_fetch.TIMED_TRIES_KEY.format("Epic:aaa", "A" * 32),))
        con.commit()
    finally:
        con.close()
    before_db, before_wal = _damaged_with_wal(live, "rows", wal_size=5_000_000)
    side = Path(f"{live}-wal")

    monkeypatch.setattr(replay_fetch.ReplayFetcher, "_rl_is_running", lambda self: False)
    monkeypatch.setattr(epic, "session", lambda *a, **k: None)
    monkeypatch.setattr(epic, "signed_out_at", lambda: None)
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [])

    monkeypatch.setattr(db, "quick_check_state", lambda *a, **k: ("locked", "OperationalError: database is locked"))
    api = app.Api(None, tmp_path / "reports", tmp_path / "config.yaml")
    api._fetch_now()
    assert api.replays_status()["fetch_message"] == app.DOWNLOAD_FAILED_TEXT
    assert live.read_bytes() == before_db
    assert side.read_bytes() == before_wal

    cfg = config.load(tmp_path / "config.yaml")
    fetcher = replay_fetch.ReplayFetcher(cfg, tmp_path / "demos", str(live))
    assert fetcher.fetch_now(manual=True) == 0
    assert live.read_bytes() == before_db
    assert side.read_bytes() == before_wal

    journal_path = tmp_path / restore.JOURNAL_FILE
    journal_path.write_text(json.dumps({
        "safety": "before-restore-20261226-120000",
        "stage": ".restore-stage-20261226-120000",
        "done": False,
    }), encoding="utf-8")
    scans = []
    monkeypatch.setattr(db, "quick_check_state", lambda *a, **k: scans.append(a) or ("ok", None))
    api._fetch_now()
    assert api.replays_status()["fetch_message"] == app.DOWNLOAD_FAILED_TEXT
    assert scans == []
    assert live.read_bytes() == before_db
    assert side.read_bytes() == before_wal
    journal_path.unlink()

    healthy = _make_db(tmp_path / "healthy.db", rows=50)
    auto = replay_fetch.ReplayFetcher(cfg, tmp_path / "demos", str(healthy))
    assert auto.fetch_now(manual=False) == 0
    assert scans == []


def test_download_now_works_after_restore_or_folder_switch_while_off(tmp_path, monkeypatch):
    """After damage is detected and watching is Off, restoring or switching to a healthy folder unblocks Download now
    while delayed workers for the damaged folder stay blocked."""
    from helpers_watcher_replay_fetch import fake_download
    from backpost import app, app_engine, epic, psynet, replay_fetch
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    for r in (root_a, root_b):
        r.mkdir()
        (r / "demos").mkdir()
        (r / "reports").mkdir()
        (r / "config.yaml").write_text(
            'player_ids: ["Epic:00000000000000000000000000000000"]\nplaylists: [11]\n'
            f'data_dir: "{r.as_posix()}"\ndemos_dir: "{(r / "demos").as_posix()}"\n',
            encoding="utf-8", newline="\n")
    db_a = _make_db(root_a / brand.DB_NAME, rows=50)
    _make_db(root_b / brand.DB_NAME, rows=50)
    monkeypatch.setattr(replay_fetch.ReplayFetcher, "_rl_is_running", lambda self: False)
    monkeypatch.setattr(epic, "session", lambda *a, **k: {
        "account_id": "aaa", "access_token": "tok", "display_name": "p",
    })
    monkeypatch.setattr(epic, "signed_out_at", lambda: None)
    guid_b, guid_a = "D" * 32, "E" * 32
    monkeypatch.setattr(replay_fetch, "_get", fake_download(lambda _url: b"replay-ok"))

    import io
    import threading
    sup = app_engine.Supervisor([sys.executable, "-c", "import sys; sys.exit(4)"], root_a, root_a / "logs")
    api = app.Api(sup, root_a / "reports", root_a / "config.yaml")
    # Simulate a folder switch mutating sup.cwd before the already-launched engine exits with EXIT_DATABASE
    class _FakeProc:
        def __init__(self):
            self.stdout = io.BytesIO(b"")
            self.stdin = io.BytesIO()
        def poll(self):
            return None
        def wait(self, timeout=None):
            sup.cwd = root_b
            return app_engine.EXIT_DATABASE
    monkeypatch.setattr(app_engine, "_new_job", lambda proc, errors=None: 1)
    monkeypatch.setattr(app_engine, "_terminate_job", lambda job: None)
    monkeypatch.setattr(app_engine, "_job_active", lambda job: False)
    monkeypatch.setattr(app_engine.winjob, "close", lambda job: None)
    sup._popen = lambda *a, **k: _FakeProc()
    sup._gen = 1
    sup._run(1)
    assert sup.database_damaged is True
    assert sup.database_damaged_root == root_a.resolve()
    sup._off = True

    api._rebind_root(root_b)
    assert sup.database_damaged is True
    real_resolve = Path.resolve
    resolved_a = str(root_a.resolve()).lower()
    def _guard_resolve(self, *a, **k):
        if str(self).lower().startswith(resolved_a):
            raise AssertionError(f"must not resolve old damaged root: {self}")
        return real_resolve(self, *a, **k)
    real_thread = threading.Thread
    started = []
    def _track_thread(*a, **k):
        t = real_thread(*a, **k)
        if k.get("name") == "backpost-replay-fetch-now":
            started.append(t)
        return t
    monkeypatch.setattr(Path, "resolve", _guard_resolve)
    monkeypatch.setattr(app.threading, "Thread", _track_thread)
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [_history_entry(guid_b)])
    assert api.replays_fetch_now(change=api._data_change) is True
    assert len(started) == 1
    started[0].join(timeout=10)
    assert not started[0].is_alive()
    assert api.replays_status()["fetch_message"] == app._downloaded(1)
    assert (root_b / "demos" / f"{guid_b}.replay").read_bytes() == b"replay-ok"
    api._fetch_now((root_a / "config.yaml", str(db_a)))
    assert api.replays_status()["fetch_message"] == app.DATABASE_DAMAGED_TEXT
    monkeypatch.setattr(Path, "resolve", real_resolve)

    api._rebind_root(root_a)
    api._data_replaced()
    assert sup.database_damaged is False
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [_history_entry(guid_a)])
    api._fetch_now()
    assert api.replays_status()["fetch_message"] == app._downloaded(1)
    assert (root_a / "demos" / f"{guid_a}.replay").read_bytes() == b"replay-ok"


def test_healthy_backup_restore_and_download_now_keep_matches_and_journal(tmp_path, monkeypatch):
    """A healthy database keeps its backup, restore, Undo and Download now results, and loses no match or Journal entry."""
    from datetime import datetime
    from helpers_watcher_replay_fetch import fake_download
    from backpost import app, backup, config, epic, journal, psynet, replay_fetch, restore
    _engine_folder(tmp_path, monkeypatch)
    with open(tmp_path / "config.yaml", "a", encoding="utf-8", newline="\n") as fh:
        fh.write(f'data_dir: "{tmp_path.as_posix()}"\n')
    (tmp_path / "reports").mkdir(exist_ok=True)
    live = tmp_path / brand.DB_NAME
    con = db.connect(live)
    try:
        con.execute("INSERT INTO matches (match_guid, playlist, ended_at) VALUES ('M1', 11, '2026-12-25T10:00:00+00:00')")
        journal.save(con, "2026-12-25", "mood", 4, journal.local_now())
        con.commit()
    finally:
        con.close()
    cfg = config.load(tmp_path / "config.yaml")
    older = backup.run(cfg, live, now=datetime(2026, 12, 25, 12, 0, 0))
    assert older is not None

    # Keep the second match and Journal entry in -wal only so backup and restore prove they read uncheckpointed rows
    con = db.connect(live)
    try:
        con.execute("PRAGMA wal_autocheckpoint = 0")
        con.execute("INSERT INTO matches (match_guid, playlist, ended_at) VALUES ('M2', 11, '2026-12-26T10:00:00+00:00')")
        journal.save(con, "2026-12-26", "mood", 5, journal.local_now())
        con.commit()
    finally:
        db.close_unwritten(con)
    assert Path(f"{live}-wal").is_file()

    newer = backup.run(cfg, live, now=datetime(2026, 12, 26, 12, 0, 0))
    assert newer is not None
    assert db.quick_check(newer / brand.DB_NAME, immutable=True) is None
    assert restore.db_counts(newer / brand.DB_NAME, immutable=True) == {"matches": 2, "journal": 2}

    res = restore.execute_restore(cfg, tmp_path, older.name, now=datetime(2026, 12, 26, 12, 1, 0))
    assert res["ok"] is True and res["can_undo"] is True, res
    assert restore.db_counts(live) == {"matches": 1, "journal": 1}
    undone = restore.execute_restore(cfg, tmp_path, res["safety_id"], kind="safety",
                                     now=datetime(2026, 12, 26, 12, 2, 0))
    assert undone["ok"] is True, undone
    assert restore.db_counts(live) == {"matches": 2, "journal": 2}

    guid = "C" * 32
    payload = b"replay-bytes-payload"
    monkeypatch.setattr(replay_fetch.ReplayFetcher, "_rl_is_running", lambda self: False)
    monkeypatch.setattr(epic, "session", lambda *a, **k: {
        "account_id": "aaa", "access_token": "tok", "display_name": "p",
    })
    monkeypatch.setattr(epic, "signed_out_at", lambda: None)
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [_history_entry(guid)])
    monkeypatch.setattr(replay_fetch, "_get", fake_download(lambda _url: payload))
    api = app.Api(None, tmp_path / "reports", tmp_path / "config.yaml")
    api._fetch_now()
    assert api.replays_status()["fetch_message"] == app._downloaded(1)
    assert (tmp_path / "demos" / f"{guid}.replay").read_bytes() == payload
    assert restore.db_counts(live) == {"matches": 2, "journal": 2}
    ro = db.connect_readonly(live)
    try:
        assert ro.execute("SELECT guid FROM fetched_replays WHERE guid = ?", (guid,)).fetchone() == (guid,)
        assert ro.execute("SELECT guid FROM psynet_matches WHERE match_key = ?", (guid,)).fetchone() == (guid,)
    finally:
        ro.close()
