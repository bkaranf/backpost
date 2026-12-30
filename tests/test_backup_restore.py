"""Guided backup restore: undo, a stop or a locked file in the middle, a damaged database, and what may not run
beside it (the engine, an update, a Journal save, a change of the data folder)."""
from __future__ import annotations

import os
import queue
import shutil
import sqlite3
import stat
import threading
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app as app_mod
from backpost import app_engine, backup, db, epic, frozen, journal, lock, logutil, match_store, psynet, replay_fetch
from backpost import restore
from test_pause_resume import _Rig


NOW = datetime(2026, 12, 21, 15, 0, 0)
FMT12 = SimpleNamespace(hour12=True, month_first=True)
_SEEDED: dict[tuple, bytes] = {}


def _seed_db(path: Path, *, matches: int, journal: int, include_next: bool = False,
             schema: int = db.SCHEMA_VERSION) -> Path:
    """Create a real database at `schema` with `matches` games and `journal` saved Journal days. One of each kind is
    built, then copied: the schema takes most of a test's time."""
    path.parent.mkdir(parents=True, exist_ok=True)
    kind = (matches, journal, include_next, schema)
    if kind in _SEEDED:
        path.write_bytes(_SEEDED[kind])
        return path
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:schema])
        con = db.connect(path)
    try:
        for i in range(1, matches + 1):
            guid = f"M{i:06d}"
            con.execute(
                "INSERT INTO matches (match_guid, playlist, ended_at, outcome, own_score, opp_score, won) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (guid, 11, f"2026-12-{10 + (i % 10):02d}T12:00:00+00:00", "win", 3, 1, 1),
            )
            con.execute(
                "INSERT INTO games (match_guid, played_at, playlist_id, won, own_score, opp_score) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (guid, f"2026-12-{10 + (i % 10):02d}T12:00:00+00:00", 11, 1, 3, 1),
            )
        for j in range(1, journal + 1):
            con.execute(
                "INSERT INTO journal_days (day, mood, sleep_half, updated_at) VALUES (?, ?, ?, ?)",
                (f"2026-12-{j:02d}", 3, 15, "2026-12-20T09:00:00+00:00"),
            )
        if include_next:
            con.execute(
                "INSERT INTO journal_days (day, mood, sleep_half, updated_at) VALUES (?, ?, ?, ?)",
                ("next", 4, 16, "2026-12-21T09:00:00+00:00"),
            )
        con.commit()
    finally:
        con.close()
    _SEEDED[kind] = path.read_bytes()
    return path


def _make_copy(backup_dir: Path, when: datetime, *, matches: int, journal: int, report_name: str = "old.html",
               with_config: bool = False, **seed) -> Path:
    folder = backup_dir / when.strftime(backup.STAMP_FORMAT)
    folder.mkdir(parents=True, exist_ok=True)
    db.backup_marker(folder).touch()
    _seed_db(folder / backup.DB_NAME, matches=matches, journal=journal, **seed)
    rep = folder / "reports"
    rep.mkdir(exist_ok=True)
    (rep / report_name).write_text(f"<p>{report_name}</p>", encoding="utf-8")
    if with_config:
        (folder / "config.yaml").write_text("player_ids: ['Epic:old']\noverlay: false\n", encoding="utf-8")
    return folder


def _workspace(tmp_path: Path):
    root = tmp_path / "data"
    root.mkdir()
    backup_dir = tmp_path / "OneDrive" / "BackpostBackup"
    backup_dir.mkdir(parents=True)
    cfg_text = f"player_ids: ['Epic:abc']\noverlay: true\nbackup: true\nbackup_dir: '{backup_dir}'\n"
    (root / "config.yaml").write_text(cfg_text, encoding="utf-8")
    _seed_db(root / backup.DB_NAME, matches=5, journal=3, include_next=True)
    (root / "reports").mkdir()
    (root / "reports" / "current.html").write_text("<p>current</p>", encoding="utf-8")
    clips = root / "reports" / backup.OLD_VIDEO
    clips.mkdir()
    (clips / "goal.mp4").write_bytes(b"keep-my-video")
    replays = root / "replays"
    replays.mkdir()
    (replays / "sample.replay").write_bytes(b"keep-my-replay")
    cfg = SimpleNamespace(backup_dir=str(backup_dir), backup=True)
    return root, backup_dir, cfg, cfg_text


def _kept(root: Path) -> list[Path]:
    """The finished copies that restores kept of the data before them."""
    return sorted(p for p in (root / "backups").iterdir() if not p.name.endswith(".part"))


def _unfinished(root: Path) -> list[str]:
    """What only a restore in progress may have on disk."""
    return sorted(p.name for p in [*root.glob(".restore-*"), *root.glob("backups/*.part")])


@pytest.fixture
def app_log():
    """The lines of the app log. The windowed app has no stdout: a line reaches its log only through logutil."""
    lines, before = [], logutil.get_sink()
    logutil.set_sink(lines.append)
    yield lines
    logutil.set_sink(before)


def _damage_unread_page(path: Path) -> None:
    """Write over the last page of the database: the counts of the matches and the Journal do not read it."""
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE filler (a TEXT)")
    con.executemany("INSERT INTO filler VALUES (?)", [("x" * 3000,)] * 40)
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    size = con.execute("PRAGMA page_size").fetchone()[0]
    con.close()
    with open(path, "r+b") as fh:
        fh.seek(-size, os.SEEK_END)
        fh.write(b"\xff" * size)


def test_list_copies_reads_counts_and_marks_unreadable_copy(tmp_path):
    """Intent: Restore a backup lists every copy newest-first with match count, Journal count and size beside current."""
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    older = _make_copy(backup_dir, NOW - timedelta(days=2), matches=2, journal=1)
    newer = _make_copy(backup_dir, NOW - timedelta(days=1), matches=4, journal=2)
    damaged = backup_dir / (NOW - timedelta(hours=6)).strftime(backup.STAMP_FORMAT)
    damaged.mkdir()
    (damaged / backup.DB_NAME).write_bytes(b"corrupt bytes" * 100)

    got = restore.list_copies(cfg, root, now=NOW, form=FMT12)
    assert got["ok"] is True
    assert got["current"] == {"matches": 5, "journal": 3, "readable": True, "damaged": False}
    assert [c["id"] for c in got["copies"]] == [damaged.name, newer.name, older.name]
    assert got["copies"][0]["readable"] is False
    assert got["copies"][0]["matches"] is None
    assert got["copies"][1]["readable"] is True
    assert got["copies"][1]["matches"] == 4 and got["copies"][1]["journal"] == 2
    assert got["copies"][2]["matches"] == 2 and got["copies"][2]["journal"] == 1
    assert got["copies"][1]["size_bytes"] > 0 and got["copies"][1]["size"]


def test_the_list_marks_a_copy_of_another_pc_or_data_folder(tmp_path):
    """Intent (the owner's answer of 2026-12-23): two PCs can share one backup folder, and the page marks the copies
    that this data folder did not make. A copy from before the marks existed gets none."""
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    old = _make_copy(backup_dir, NOW - timedelta(days=3), matches=1, journal=1)
    theirs = _make_copy(backup_dir, NOW - timedelta(days=2), matches=2, journal=1)
    mine = _make_copy(backup_dir, NOW - timedelta(days=1), matches=4, journal=2)
    backup.source_marker(theirs, "0123456789ab").touch()
    before = {c["id"]: c["other"] for c in restore.list_copies(cfg, root, now=NOW, form=FMT12)["copies"]}
    assert before == {mine.name: False, theirs.name: True, old.name: False}, "a new PC has no number of its own yet"
    backup.source_marker(mine, backup.source_id(root)).touch()
    after = {c["id"]: c["other"] for c in restore.list_copies(cfg, root, now=NOW, form=FMT12)["copies"]}
    assert after == {mine.name: False, theirs.name: True, old.name: False}


def test_restore_and_undo_keep_current_data_and_leave_replays_clips_and_settings(tmp_path):
    """Intent: Restoring keeps current data as a safety copy, leaves replays, clips and settings untouched, and Undo
    brings the previous data back cleanly. Undo stays on the page while the player plays on: the match, the Journal
    entry and the report added after the restore go into the copy that Undo keeps, and its own Undo brings them back."""
    root, backup_dir, cfg, cfg_text = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1, report_name="older.html",
                          with_config=True)
    # Plant stale WAL/SHM side files beside the active database to prove restore removes them before swap
    (root / f"{backup.DB_NAME}-wal").write_bytes(b"stale-wal")
    (root / f"{backup.DB_NAME}-shm").write_bytes(b"stale-shm")

    res = restore.execute_restore(cfg, root, copy_dir.name, kind="backup", now=NOW, form=FMT12)
    assert res["ok"] is True, res
    assert res["restored"] == {"matches": 2, "journal": 1}
    assert res["previous"] == {"matches": 5, "journal": 3}
    safety_id = res["safety_id"]
    assert restore.SAFETY_RE.fullmatch(safety_id)

    # Active DB holds the restored copy and passes quick_check; stale side files are gone before any new open
    assert not (root / f"{backup.DB_NAME}-wal").exists()
    assert not (root / f"{backup.DB_NAME}-shm").exists()
    assert db.quick_check(root / backup.DB_NAME, immutable=True) is None
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 2, "journal": 1}

    # Reports swapped, clips preserved, config.yaml and replays untouched
    assert (root / "reports" / "older.html").read_text(encoding="utf-8") == "<p>older.html</p>"
    assert not (root / "reports" / "current.html").exists()
    assert (root / "reports" / backup.OLD_VIDEO / "goal.mp4").read_bytes() == b"keep-my-video"
    assert (root / "config.yaml").read_text(encoding="utf-8") == cfg_text
    assert (root / "replays" / "sample.replay").read_bytes() == b"keep-my-replay"

    # Safety copy holds the previous data (5 matches, 3 journal, current.html) without clips
    safety_dir = root / "backups" / safety_id
    assert db.quick_check(safety_dir / backup.DB_NAME, immutable=True) is None
    assert restore.db_counts(safety_dir / backup.DB_NAME, immutable=True) == {"matches": 5, "journal": 3}
    assert (safety_dir / "reports" / "current.html").is_file()
    assert not (safety_dir / "reports" / backup.OLD_VIDEO).exists()
    assert _kept(root) == [safety_dir] and res["can_undo"] is True
    assert _unfinished(root) == []

    con = db.connect(root / backup.DB_NAME)
    con.execute("INSERT INTO matches (match_guid, playlist, ended_at) "
                "VALUES ('NEWER', 11, '2026-12-21T15:00:03+00:00')")
    con.execute("INSERT INTO journal_days (day, mood, sleep_half, updated_at) VALUES ('2026-12-21', 5, 14, "
                "'2026-12-21T15:00:04+00:00')")
    con.commit()
    con.close()
    (root / "reports" / "newer.html").write_text("<p>newer</p>", encoding="utf-8")

    # Undo restores from the safety copy and keeps the newer 3-match state as its own safety copy
    undo = restore.execute_restore(cfg, root, safety_id, kind="safety", now=NOW + timedelta(seconds=5), form=FMT12)
    assert undo["ok"] is True, undo
    assert undo["restored"] == {"matches": 5, "journal": 3}
    assert undo["previous"] == {"matches": 3, "journal": 2} and undo["can_undo"] is True
    assert db.quick_check(root / backup.DB_NAME, immutable=True) is None
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}
    assert (root / "reports" / "current.html").read_text(encoding="utf-8") == "<p>current</p>"
    assert not (root / "reports" / "older.html").exists()
    assert (root / "reports" / backup.OLD_VIDEO / "goal.mp4").read_bytes() == b"keep-my-video"
    assert (root / "config.yaml").read_text(encoding="utf-8") == cfg_text

    # The Undo of the Undo brings the newer data back
    again = restore.execute_restore(cfg, root, undo["safety_id"], kind="safety", now=NOW + timedelta(seconds=9),
                                    form=FMT12)
    assert again["ok"] is True, again
    con = db.connect_readonly(root / backup.DB_NAME)
    newer = tuple(con.execute("SELECT (SELECT COUNT(*) FROM matches WHERE match_guid = 'NEWER'), "
                              "(SELECT mood FROM journal_days WHERE day = '2026-12-21')").fetchone())
    con.close()
    assert newer == (1, 5)
    assert (root / "reports" / "newer.html").read_text(encoding="utf-8") == "<p>newer</p>"
    assert _kept(root) == [root / "backups" / r["safety_id"] for r in (res, undo, again)]


class _HardStop(BaseException):
    """Simulates a sudden process termination mid-restore (bypasses `except Exception`)."""


@pytest.mark.parametrize("phase, expect_restored", [
    ("after_safety", False),
    ("after_stage", False),
    ("before_swap", False),
    ("after_reports_swap", False),
    ("after_side_files", False),
    ("after_db_swap", True),
])
def test_stop_in_the_middle_recovers_to_a_consistent_state(tmp_path, phase, expect_restored):
    """Intent: A sudden stop at any restore checkpoint leaves a clean database after recover_if_needed, with the safety
    copy and clips preserved and no orphan folder. A stop can also cut the two copies themselves: their unfinished
    folders go, and a folder with another name stays."""
    root, backup_dir, cfg, cfg_text = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1, report_name="older.html")
    for cut in (root / ".restore-stage-20261220-120000", root / "backups" / "before-restore-20261220-120000.part",
                root / "backups" / "before-restore-mine.part"):
        cut.mkdir(parents=True)
        shutil.copyfile(root / backup.DB_NAME, cut / backup.DB_NAME)

    def crash_at(current_phase: str) -> None:
        if current_phase == phase:
            raise _HardStop(f"stopped at {phase}")

    with pytest.raises(_HardStop):
        restore.execute_restore(cfg, root, copy_dir.name, kind="backup", now=NOW, form=FMT12, on_phase=crash_at)

    # Recovery runs on next app/engine startup
    restore.recover_if_needed(root)
    assert restore.recover_if_needed(root) is None  # idempotent
    assert _unfinished(root) == ["before-restore-mine.part"]
    assert db.quick_check(root / backup.DB_NAME, immutable=True) is None

    if expect_restored:
        assert restore.db_counts(root / backup.DB_NAME) == {"matches": 2, "journal": 1}
        assert (root / "reports" / "older.html").is_file()
        assert not (root / "reports" / "current.html").exists()
    else:
        assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}
        assert (root / "reports" / "current.html").is_file()
        assert not (root / "reports" / "older.html").exists()

    # Safety copy, clips, and config.yaml survive every interruption phase
    safety, = _kept(root)
    assert restore.db_counts(safety / backup.DB_NAME, immutable=True) == {"matches": 5, "journal": 3}
    assert (root / "reports" / backup.OLD_VIDEO / "goal.mp4").read_bytes() == b"keep-my-video"
    assert (root / "config.yaml").read_text(encoding="utf-8") == cfg_text


def test_recover_rolls_back_from_safety_if_swapped_db_was_damaged(tmp_path):
    """Intent: If active DB is damaged after the DB swap before cleanup, recover_if_needed rolls back from the safety
    copy and preserves clips."""
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1, report_name="older.html")

    def crash_after_swap(current_phase: str) -> None:
        if current_phase == "after_db_swap":
            raise _HardStop("stopped right after db swap")

    with pytest.raises(_HardStop):
        restore.execute_restore(cfg, root, copy_dir.name, kind="backup", now=NOW, form=FMT12, on_phase=crash_after_swap)

    # Corrupt active DB before startup recovery
    (root / backup.DB_NAME).write_bytes(b"damaged" * 50)
    note = restore.recover_if_needed(root)
    assert note is not None and "rolled back" in note
    assert db.quick_check(root / backup.DB_NAME, immutable=True) is None
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}
    assert (root / "reports" / "current.html").is_file()
    assert (root / "reports" / backup.OLD_VIDEO / "goal.mp4").read_bytes() == b"keep-my-video"


def test_restore_refuses_bad_paths_damaged_copies_newer_schema_low_disk_and_lock(tmp_path, monkeypatch):
    """Intent: Restore refuses traversal, unknown kinds, junctions, damaged/newer-schema copies, low disk, and a held
    backup lock without modifying current data."""
    import _winapi

    root, backup_dir, cfg, _ = _workspace(tmp_path)
    good = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)

    # Bad names & unknown kind
    for bad_id, kind in (("../data", "backup"), ("sub/20261220-030000", "backup"), ("", "backup"),
                         ("not-a-stamp", "backup"), ("20261220-030000", "safety"), (good.name, "other")):
        r = restore.execute_restore(cfg, root, bad_id, kind=kind, now=NOW)
        assert r["ok"] is False

    # Junction pretending to be a backup copy
    junc = backup_dir / (NOW - timedelta(days=3)).strftime(backup.STAMP_FORMAT)
    _winapi.CreateJunction(str(good), str(junc))
    try:
        r = restore.execute_restore(cfg, root, junc.name, kind="backup", now=NOW)
        assert r["ok"] is False
    finally:
        if os.path.isjunction(junc):
            os.rmdir(junc)

    # Damaged database copy
    bad_copy = backup_dir / (NOW - timedelta(days=4)).strftime(backup.STAMP_FORMAT)
    bad_copy.mkdir()
    (bad_copy / backup.DB_NAME).write_bytes(b"not sqlite" * 200)
    r = restore.execute_restore(cfg, root, bad_copy.name, kind="backup", now=NOW)
    assert r["ok"] is False and "database check" in r["message"]

    # Newer schema copy
    future_copy = _make_copy(backup_dir, NOW - timedelta(days=5), matches=2, journal=1)
    con = sqlite3.connect(future_copy / backup.DB_NAME)
    con.execute(f"PRAGMA user_version = {db.SCHEMA_VERSION + 1}")
    con.close()
    r = restore.execute_restore(cfg, root, future_copy.name, kind="backup", now=NOW)
    assert r["ok"] is False and "newer" in r["message"]

    # Low disk space
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: SimpleNamespace(total=100, used=99, free=1))
    r = restore.execute_restore(cfg, root, good.name, kind="backup", now=NOW)
    assert r["ok"] is False and "free space" in r["message"]
    monkeypatch.undo()

    # Held backup lock
    held = lock.acquire(root / backup.RUN_LOCK)
    assert held is not None
    try:
        r = restore.execute_restore(cfg, root, good.name, kind="backup", now=NOW)
        assert r["ok"] is False and "backup is running" in r["message"]
    finally:
        lock.release(held)

    # Active DB is still the untouched 5-match original
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}


class _FakeSup:
    def __init__(self, root: Path):
        self.cwd = root
        self.log_dir = root / "logs"
        self.events: list[str] = []

    def status(self):
        return SimpleNamespace(state="watching", label="Watching", rl_connected=False, last_line=None,
                               restart_in=None, rl_closed_at=None, off=False, overlay_stopped=False)

    def stop(self, *, source: str = "", hold: bool = False):
        self.events.append(f"stop:{source}:{'held' if hold else 'free'}")

    def start(self, *, source: str = ""):
        self.events.append(f"start:{source}")

    def _log(self, line: str):
        self.events.append(f"log:{line}")


def test_api_restore_uses_folder_guard_and_blocks_during_game_or_update(tmp_path):
    """Intent: Api.restore_backup obeys the folder change guard (refusing stale calls, bumping data_change on success)
    and refuses while Rocket League, a live match, or an update is active."""
    root, backup_dir, _cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)
    sup = _FakeSup(root)
    notified: list[str] = []
    fake_app = SimpleNamespace(root_changed=lambda: notified.append("changed"))
    api = app_mod.Api(sup, root / "reports", root / "config.yaml")
    api._app = fake_app
    api.rl_check = lambda: False
    api._match_live = lambda: False
    api.run_checks = lambda: notified.append("checks")

    listed = api.restore_list()
    assert listed["ok"] is True
    assert listed["data_change"] == 0
    assert listed["current"]["matches"] == 5
    assert [c["id"] for c in listed["copies"]] == [copy_dir.name]

    # Refused when Rocket League is running or unknown
    api.rl_check = lambda: True
    assert api.restore_backup(copy_dir.name, "backup", 0)["ok"] is False
    api.rl_check = lambda: None
    assert api.restore_backup(copy_dir.name, "backup", 0)["ok"] is False
    api.rl_check = lambda: False

    # Refused during a live match
    api._match_live = lambda: True
    assert api.restore_backup(copy_dir.name, "backup", 0)["ok"] is False
    api._match_live = lambda: False

    # Refused while an update is applying
    api._updater = SimpleNamespace(applying=True)
    assert api.restore_backup(copy_dir.name, "backup", 0)["ok"] is False
    api._updater = None

    # Refused on stale folder change number (never stops engine or touches DB)
    stale = api.restore_backup(copy_dir.name, "backup", 99)
    assert stale["ok"] is False and stale["message"] == app_mod.FOLDER_MOVED
    assert sup.events == []
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}

    # Succeeds with current data_change: stops engine, restores, bumps data_change, notifies page, restarts engine
    res = api.restore_backup(copy_dir.name, "backup", 0)
    assert res["ok"] is True, res
    assert res["data_change"] == 1
    assert res["restored"] == {"matches": 2, "journal": 1}
    assert res["previous"] == {"matches": 5, "journal": 3}
    assert sup.events == ["stop:restore:held", "start:data folder"]
    assert notified == ["changed", "checks"]
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 2, "journal": 1}

    # A second call using the old change=0 is now refused by the folder guard
    after_stale = api.restore_backup(res["safety_id"], "safety", 0)
    assert after_stale["ok"] is False and after_stale["message"] == app_mod.FOLDER_MOVED
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 2, "journal": 1}

    # Undo using the new change=1 succeeds and bumps data_change to 2
    undo = api.restore_backup(res["safety_id"], "safety", 1)
    assert undo["ok"] is True, undo
    assert undo["data_change"] == 2
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}


def _wal_only_match(root: Path) -> None:
    """What a killed engine leaves: a sixth match that is only in the database's -wal file."""
    live = root.parent / "live.db"
    shutil.copyfile(root / backup.DB_NAME, live)
    con = sqlite3.connect(live)
    con.execute("PRAGMA wal_autocheckpoint = 0")
    con.execute("INSERT INTO matches (match_guid, playlist, ended_at) VALUES ('M000006', 11, '2026-12-21T12:00:00+00:00')")
    con.commit()
    shutil.copyfile(live, root / backup.DB_NAME)
    shutil.copyfile(f"{live}-wal", root / f"{backup.DB_NAME}-wal")
    con.close()


def test_a_damaged_database_is_replaced_and_its_files_are_kept(tmp_path):
    """Intent: a damaged database is a main reason to restore. Its counts can still be read when the damage is in
    another page. The restore goes on, its files are kept as they are, and no Undo is offered: the kept copy is as
    damaged as the database was."""
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)
    _damage_unread_page(root / backup.DB_NAME)
    damaged = (root / backup.DB_NAME).read_bytes()
    current = restore.list_copies(cfg, root, now=NOW, form=FMT12)["current"]
    assert current == {"matches": 5, "journal": 3, "readable": True, "damaged": True}

    res = restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12)
    assert res["ok"] is True and res["can_undo"] is False, res
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 2, "journal": 1}
    kept, = _kept(root)
    assert (kept / backup.DB_NAME).read_bytes() == damaged
    assert (kept / "reports" / "current.html").is_file()


def test_a_good_database_whose_copy_fails_its_check_is_not_replaced(tmp_path, monkeypatch):
    """Intent: "the current data always kept". The kept copy of a good database must be good, or nothing is restored."""
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)
    monkeypatch.setattr(backup, "_copy_db", lambda _src, dst: dst.write_bytes(b"a bad disk" * 500))
    res = restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12)
    assert res == {"ok": False, "message": restore.NOT_CHANGED}
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}
    assert _kept(root) == [] and _unfinished(root) == []


def test_a_report_that_another_program_holds_open_stops_the_restore_with_no_change(tmp_path, monkeypatch):
    """Intent: a refused restore says "Your current data was not changed", and that is true: the old database and the
    old reports are both there, and nothing is left for the next start to repeat."""
    monkeypatch.setattr(restore, "SWAP_WAIT_S", 0.2)
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1, report_name="older.html")
    with open(root / "reports" / "current.html", "rb"):
        res = restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12)
        assert res == {"ok": False, "message": restore.NOT_CHANGED}
        assert _unfinished(root) == []
        assert restore.recover_if_needed(root) is None
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}
    assert sorted(p.name for p in (root / "reports").iterdir()) == [backup.OLD_VIDEO, "current.html"]
    assert restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12)["ok"] is True


def test_a_failed_replace_of_the_database_keeps_the_rows_of_its_wal_file(tmp_path, monkeypatch):
    """Intent: "the current data always kept", also the newest match of a killed engine, which only the -wal file
    holds. A page that reads the database keeps SQLite from folding that file in during the restore."""
    monkeypatch.setattr(restore, "SWAP_WAIT_S", 0.2)
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1, report_name="older.html")
    _wal_only_match(root)
    page = db.connect_readonly(root / backup.DB_NAME)
    assert page.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 6
    holds = []

    def on_phase(name):
        if name == "before_swap":
            page.close()
        elif name == "after_side_files":
            holds.append(open(root / backup.DB_NAME, "rb"))

    res = restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12, on_phase=on_phase)
    holds.pop().close()
    assert res == {"ok": False, "message": restore.NOT_CHANGED}
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 6, "journal": 3}
    assert sorted(p.name for p in (root / "reports").iterdir()) == [backup.OLD_VIDEO, "current.html"]
    assert _unfinished(root) == []


def test_a_page_that_reads_the_database_for_a_moment_does_not_stop_the_restore(tmp_path):
    """Intent: the pages read while a restore runs. The swap waits for them instead of failing."""
    import threading
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)

    def on_phase(name):
        if name == "after_side_files":
            held = open(root / backup.DB_NAME, "rb")
            threading.Timer(0.3, held.close).start()

    res = restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12, on_phase=on_phase)
    assert res["ok"] is True, res
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 2, "journal": 1}


def test_a_side_file_that_sqlite_removes_during_the_swap_does_not_stop_the_restore(tmp_path):
    """Intent: "restores it". SQLite folds the -wal file into the database and removes it when the last writer closes the
    database; a read-only page removes nothing. A swap that waits for that writer, such as the process that reads one
    match again, must go on, and the kept copy holds the rows of that file."""
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)
    _wal_only_match(root)
    writer = sqlite3.connect(root / backup.DB_NAME, check_same_thread=False)
    assert writer.execute("SELECT COUNT(*) FROM matches").fetchone()[0] == 6
    waited = []

    def on_phase(name):
        if name == "after_reports_swap":
            waited.append((root / f"{backup.DB_NAME}-wal").exists())
            threading.Timer(0.3, writer.close).start()

    res = restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12, on_phase=on_phase)
    assert waited == [True]
    assert res["ok"] is True, res
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 2, "journal": 1}
    kept, = _kept(root)
    assert restore.db_counts(kept / backup.DB_NAME, immutable=True) == {"matches": 6, "journal": 3}


def test_a_read_only_copy_gives_a_database_that_the_engine_can_write(tmp_path):
    """Intent: OneDrive marks synced files read-only. The restored data must not be."""
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1, report_name="older.html")
    synced = [copy_dir / backup.DB_NAME, copy_dir / "reports" / "older.html"]
    for path in synced:
        os.chmod(path, stat.S_IREAD)
    try:
        assert restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12)["ok"] is True
        con = sqlite3.connect(root / backup.DB_NAME)
        con.execute("DELETE FROM matches")
        con.commit()
        con.close()
        (root / "reports" / "older.html").write_text("rebuilt", encoding="utf-8")
    finally:
        for path in synced:
            os.chmod(path, stat.S_IREAD | stat.S_IWRITE)


@pytest.fixture
def cut_short(tmp_path, monkeypatch):
    """A data folder whose restore could not be taken back: the restore's answer, the folder, and the open file that
    stands in the way (a restored report in another program)."""
    monkeypatch.setattr(restore, "SWAP_WAIT_S", 0.2)
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1, report_name="older.html")
    holds = []

    def on_phase(name):
        if name == "after_reports_swap":
            holds.append(open(root / "reports" / "older.html", "rb"))
        elif name == "after_side_files":
            raise OSError("the disk is gone")

    res = restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12, on_phase=on_phase)
    yield SimpleNamespace(root=root, reply=res, held=holds[0])
    holds[0].close()


def test_a_restore_that_cannot_be_taken_back_says_so_and_the_next_start_ends_it(cut_short, monkeypatch, capsys):
    """Intent: the player reads what is true. Neither start crashes while a file of the restore stays open: the app
    opens, and the engine stops in the state that Settings and Home name, with Try again."""
    from backpost import __main__ as cli
    root = cut_short.root
    assert cut_short.reply == {"ok": False, "changed": True, "message": restore.NOT_FINISHED}
    monkeypatch.setattr(frozen, "chosen_root", lambda: (root, None))
    assert app_mod._start_root() == (root, None)
    monkeypatch.chdir(root)
    monkeypatch.setattr(db, "start_check_blocks", lambda _name: pytest.fail("the engine went on to the database"))
    capsys.readouterr()
    args = SimpleNamespace(backfill=False, supervised=True)
    assert cli._run(args) == app_engine.EXIT_DATABASE_OPEN
    last = capsys.readouterr().out.splitlines()[-1]
    assert last.startswith("database: not opened: locked (PermissionError") and str(root) not in last, last

    cut_short.held.close()
    assert app_mod._start_root() == (root, None)
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}
    assert sorted(p.name for p in (root / "reports").iterdir()) == [backup.OLD_VIDEO, "current.html"]
    assert _unfinished(root) == []


def test_the_app_log_says_in_one_line_how_a_restore_ended(app_log, tmp_path, monkeypatch):
    """Intent: "one log line says how a restore ended, with no player name or private path in it"."""
    monkeypatch.setattr(restore, "SWAP_WAIT_S", 0.2)
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)

    def ends(copy_id):
        app_log.clear()
        reply = restore.execute_restore(cfg, root, copy_id, now=NOW, form=FMT12)
        line, = app_log
        assert not [w for w in (tmp_path.name, str(Path.home()), "OneDrive", "current.html", "abc") if w in line], line
        return reply, line

    refused, line = ends("20200101-030000")
    assert line == f"restore: refused: {refused['message']}"
    with open(root / "reports" / "current.html", "rb"):
        failed, line = ends(copy_dir.name)
    assert failed["ok"] is False
    assert line.startswith("restore: failed (PermissionError") and line.endswith("the current data was not changed")
    done, line = ends(copy_dir.name)
    assert line == (f"restore: restored {copy_dir.name} (2 matches, 1 journal); "
                    f"previous kept in {done['safety_id']}")


def test_the_app_log_names_a_restore_that_did_not_finish_and_its_end_at_the_next_start(app_log, cut_short, monkeypatch):
    """Intent: the same one line, for a restore that only the next start can end."""
    line, = app_log
    assert line.startswith("restore: not finished (OSError") and line.endswith("the next start puts the data back")
    assert str(cut_short.root) not in line and "older.html" not in line
    app_log.clear()
    cut_short.held.close()
    monkeypatch.setattr(frozen, "chosen_root", lambda: (cut_short.root, None))
    app_mod._start_root()
    assert app_log == ["restore: took back an interrupted restore (kept previous data)"]


def test_a_start_leaves_the_restore_of_another_process_alone(tmp_path):
    """Intent: an engine that starts while the app restores must not read the restore as an interrupted one and delete
    its files. The process that restores holds the backup lock."""
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)
    refused = []

    def on_phase(name):
        if name in ("after_stage", "before_swap", "after_reports_swap"):
            before = _unfinished(root)
            try:
                assert restore.recover_if_needed(root) is None
            except BlockingIOError:
                refused.append(name)
            assert _unfinished(root) == before, name

    res = restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12, on_phase=on_phase)
    assert res["ok"] is True, res
    assert refused == ["before_swap", "after_reports_swap"]


def _api(root: Path, sup, monkeypatch, on_phase):
    """The app's bridge on `root`, with `on_phase` called inside its restore."""
    api = app_mod.Api(sup, root / "reports", root / "config.yaml", match_live=lambda: False)
    api.rl_check = lambda: False
    api.run_checks = lambda: None
    real = restore.execute_restore
    monkeypatch.setattr(restore, "execute_restore", lambda *a, **k: real(*a, **k, on_phase=on_phase))
    return api


def test_no_engine_runs_until_a_long_restore_ends(tmp_path, monkeypatch):
    """Intent: an engine that starts in the middle opens the database that is being replaced. The tray loop, Restart,
    a saved setting and On all ask for a start; the restore's end starts the engine once. The Supervisor is the real
    one, and its clock runs past the limit for a stray pause."""
    root, backup_dir, _cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)
    rig = _Rig(root)
    asked = []

    def on_phase(name):
        rig.now += app_engine.STRAY_PAUSE_S + 1
        asked.append(rig.sup.auto_resume())
        rig.sup.start(source="page")
        rig.sup.turn_off()
        api._switch(True, "tray")
        assert len(rig.launches) == 1 and rig.sup.status().state == "paused", name

    api = _api(root, rig.sup, monkeypatch, on_phase)
    try:
        rig.running()
        assert api.restore_backup(copy_dir.name)["ok"] is True
        rig.started()
        assert len(rig.launches) == 2 and asked == [False] * 6, asked
        assert rig.launches[0].proc.returncode == 0
    finally:
        rig.sup.quit(5.0)


def test_a_journal_save_during_a_restore_is_refused(tmp_path, monkeypatch):
    """Intent: a save that the page calls saved must be in the data or in the kept copy. After the kept copy is made a
    save would be in neither, so the page gets the save fault; after the restore it saves again."""
    root, backup_dir, _cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)
    replies = []
    api = _api(root, _FakeSup(root), monkeypatch,
               lambda name: replies.append(api.journal_save("mood", 5)) if name == "after_safety" else None)
    done = api.restore_backup(copy_dir.name)
    assert done["ok"] is True, done
    (reply,) = replies
    assert reply["ok"] is False and reply["message"] == journal.SAVE_FAULT, reply
    assert api.journal_save("mood", 5, done["data_change"])["ok"] is True


def test_no_journal_save_while_a_restore_waits_for_its_end(cut_short):
    """Intent: until the next start puts the database's -wal file back, a write would be lost with it."""
    root = cut_short.root
    api = app_mod.Api(_FakeSup(root), root / "reports", root / "config.yaml")
    reply = api.journal_save("mood", 5)
    assert reply["ok"] is False and reply["message"] == journal.SAVE_FAULT, reply


def _next_entries(root: Path) -> int:
    con = sqlite3.connect(f"{(root / backup.DB_NAME).as_uri()}?mode=ro", uri=True)
    try:
        return con.execute("SELECT count(*) FROM journal_days WHERE day = 'next'").fetchone()[0]
    finally:
        con.close()


def test_the_next_entry_stays_until_an_unfinished_restore_ends(cut_short):
    """Intent: until the next start puts the database's -wal file back, a write could mix two states of the data. The
    app's start and its quit both clear the Journal's "next" entry; they wait for that start too."""
    root, lines = cut_short.root, []
    path = root / backup.DB_NAME
    app_mod.journal_at_start(False, path, lines.append)
    assert (_next_entries(root), lines) == (1, [])
    shell = app_mod._App(None, None, _FakeSup(root), SimpleNamespace(_db_path=lambda: str(path)))
    shell._journal_at_quit()
    assert _next_entries(root) == 1

    cut_short.held.close()
    restore.recover_if_needed(root)
    app_mod.journal_at_start(False, path, lines.append)
    assert (_next_entries(root), lines) == (0, ["app: journal: next entry cleared at start"])


def _mood_of_the_next_session(root: Path) -> int | None:
    """Rocket League starts: the mood in the new session's entry. The engine upgrades an older schema at its start."""
    con = db.connect(root / backup.DB_NAME)
    try:
        con.execute("INSERT INTO rl_sessions (started_at, state) VALUES ('2026-12-21 21:00:00', 'playing')")
        key = journal.current_session(con)
        journal.move_next(con, key)
        con.commit()
        return journal.entry(con, key)["mood"]
    finally:
        con.close()


@pytest.mark.parametrize("schema", [db.SCHEMA_VERSION, 15], ids=["this-schema", "schema-of-0.1"])
def test_a_restore_gives_no_old_entry_to_the_next_session(tmp_path, monkeypatch, schema):
    """Intent (the owner's answer of 2026-12-24): a copy can hold the entry that the player filled in before the play of
    that day. After a restore it must not become the entry of the next session. Undo brings back the entry that the
    player filled in today."""
    root, backup_dir, _cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=5), matches=2, journal=1, include_next=True, schema=schema)
    api = _api(root, _FakeSup(root), monkeypatch, lambda _name: None)
    done = api.restore_backup(copy_dir.name)
    assert done["ok"] is True and done["restored"] == {"matches": 2, "journal": 1}, done
    assert _next_entries(copy_dir) == 1, "the copy itself stays as it was"
    assert _mood_of_the_next_session(root) is None
    undo = api.restore_backup(done["safety_id"], "safety", done["data_change"])
    assert undo["ok"] is True, undo
    assert _mood_of_the_next_session(root) == 4


def test_a_download_writes_nothing_while_a_restore_waits_for_its_end(cut_short, tmp_path, monkeypatch):
    """Intent: as above, for "Download now". It writes from the app, also while no engine may run."""
    path = cut_short.root / backup.DB_NAME
    demos = tmp_path / "Demos"
    demos.mkdir()
    monkeypatch.setattr(epic, "session", lambda: {"account_id": "acc1", "access_token": "tok"})
    match = {"MatchGUID": "AA110000000000000000000000000030", "Playlist": 11, "RecordStartTimestamp": 1797796800}
    monkeypatch.setattr(psynet, "match_history", lambda *_a, **_k: [
        {"guid": match["MatchGUID"], "replay_url": "", "match": match}])
    fetcher = replay_fetch.ReplayFetcher(SimpleNamespace(data_dir=None, psynet_build=None), demos, str(path), log=None)
    fetcher.rl_running = fetcher.in_match = lambda: False

    def listed() -> int:
        con = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            return con.execute("SELECT count(*) FROM psynet_matches").fetchone()[0]
        finally:
            con.close()

    fetcher.fetch_now()
    assert listed() == 0 and "OperationalError" in fetcher.last_error
    cut_short.held.close()
    restore.recover_if_needed(cut_short.root)
    fetcher.fetch_now()
    assert listed() == 1


def test_a_match_detail_waits_until_an_unfinished_restore_ends(cut_short, monkeypatch):
    """Intent: as above, for the detail of a match that the player opens. A child process of the app writes it. The
    match keeps its place, so its page does not read "pending" until the app starts again."""
    steps, go_on = queue.SimpleQueue(), threading.Event()
    path = cut_short.root / backup.DB_NAME

    def sleep(_seconds):
        steps.put("waits")
        go_on.wait(10)

    def spawn(db_path, game_id):
        steps.put((Path(db_path), game_id))
        return SimpleNamespace(pid=1, exitcode=0, join=lambda _timeout: None)

    monkeypatch.delenv(match_store.DISABLE_ENV)
    monkeypatch.setattr(match_store, "_failed", set())
    monkeypatch.setattr(match_store, "rl_up", lambda: False)
    monkeypatch.setattr(match_store, "_sleep", sleep)
    monkeypatch.setattr(match_store, "_spawn", spawn)
    con = db.connect_readonly(path)
    try:
        assert match_store.request(con, 3)
    finally:
        con.close()
    assert steps.get(timeout=10) == "waits"
    cut_short.held.close()
    restore.recover_if_needed(cut_short.root)
    go_on.set()
    assert steps.get(timeout=10) == (path, 3)
    assert match_store.wait(10) and steps.empty()


def test_the_pages_read_again_after_a_restore_that_changed_data_and_failed(tmp_path, monkeypatch):
    """Intent: the pages never keep the answers of data that is no longer there; a restore that changed nothing leaves
    them alone."""
    root, backup_dir, _cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)
    api = _api(root, _FakeSup(root), monkeypatch, None)
    replies = [{"ok": False, "message": restore.NOT_CHANGED},
               {"ok": False, "changed": True, "message": restore.NOT_FINISHED}]
    monkeypatch.setattr(restore, "execute_restore", lambda *a, **k: replies.pop(0))
    assert "data_change" not in api.restore_backup(copy_dir.name) and api._folder()[1] == 0
    assert api.restore_backup(copy_dir.name)["data_change"] == 1 and api._folder()[1] == 1


def test_a_rollback_that_fails_leaves_no_missing_or_empty_database(tmp_path, monkeypatch):
    """Intent: "the current data always kept". The restored database is damaged and the disk is full, so the kept one
    cannot take its place. An absent or empty file would pass for a new install, and the engine would start with no
    matches. The next start tries again."""
    root, backup_dir, cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)

    def crash(name):
        if name == "after_db_swap":
            raise _HardStop(name)

    with pytest.raises(_HardStop):
        restore.execute_restore(cfg, root, copy_dir.name, now=NOW, form=FMT12, on_phase=crash)
    (root / backup.DB_NAME).write_bytes(b"damaged" * 50)

    def full_disk(_src, dst, **_k):
        Path(dst).write_bytes(b"")
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as full:
        full.setattr(shutil, "copyfile", full_disk)
        with pytest.raises(OSError):
            restore.recover_if_needed(root)
    assert (root / backup.DB_NAME).read_bytes() == b"damaged" * 50
    (root / backup.DB_NAME).write_bytes(b"")  # Also a file that something else emptied is not a finished restore
    assert "rolled back" in restore.recover_if_needed(root)
    assert restore.db_counts(root / backup.DB_NAME) == {"matches": 5, "journal": 3}


def test_a_restore_is_refused_when_an_update_begins_while_the_copy_is_checked(tmp_path, monkeypatch):
    """Intent: an update ends the app, so it never runs beside a restore. The check of a large copy takes minutes, and
    the update can begin in that time."""
    root, backup_dir, _cfg, _ = _workspace(tmp_path)
    copy_dir = _make_copy(backup_dir, NOW - timedelta(days=1), matches=2, journal=1)
    sup = _FakeSup(root)
    api = _api(root, sup, monkeypatch, None)
    api._updater = SimpleNamespace(applying=False)
    real = restore.validate_copy

    def slow_check(*a, **k):
        api._updater.applying = True
        return real(*a, **k)

    monkeypatch.setattr(restore, "validate_copy", slow_check)
    reply = api.restore_backup(copy_dir.name)
    assert reply["ok"] is False and "update is installing" in reply["message"], reply
    assert sup.events == [] and api._restoring is False


def test_restore_lists_and_resolves_copies_in_legacy_home_onedrive_folder(tmp_path, monkeypatch):
    """When backup_dir is unset and OneDriveConsumer points elsewhere, Restore still lists and restores existing copies
    in the legacy home OneDrive folder that copies_info shows."""
    home = tmp_path / "home"
    legacy_od = home / "OneDrive"
    legacy_dir = legacy_od / "BackpostBackup"
    legacy_dir.mkdir(parents=True)
    new_od = tmp_path / "OneDriveConsumer"
    new_od.mkdir(parents=True)
    monkeypatch.setenv("OneDriveConsumer", str(new_od))
    monkeypatch.setenv("OneDrive", str(new_od))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(backup.Path, "home", classmethod(lambda cls: home))

    root = tmp_path / "data"
    root.mkdir()
    _seed_db(root / backup.DB_NAME, matches=1, journal=0)
    cfg = SimpleNamespace(backup=None, backup_dir="")
    copy_dir = _make_copy(legacy_dir, NOW - timedelta(days=1), matches=4, journal=2)

    listed = restore.list_copies(cfg, root, now=NOW, form=FMT12)
    assert [c["id"] for c in listed["copies"]] == [copy_dir.name], listed
    assert listed["copies"][0]["matches"] == 4 and listed["copies"][0]["journal"] == 2, listed

    folder, counts, err = restore.validate_copy(cfg, root, copy_dir.name)
    assert err is None and folder == copy_dir and counts == {"matches": 4, "journal": 2}, (folder, counts, err)
