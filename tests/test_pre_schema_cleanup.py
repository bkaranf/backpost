"""Old pre-schema database copies are cleaned up after a successful nightly backup.

All tests run in tmp_path only (never touching any real backup folder) and stay fast."""
from __future__ import annotations

import builtins
import io
import os
import shutil
import sqlite3
import stat
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import backpost.__main__ as main_mod
from backpost import app_log, backup, brand, config, db, frozen, lock

NOW = datetime(2026, 11, 20, 3, 0, 0)


def _stamp_text(when: datetime) -> str:
    return when.strftime(backup.STAMP_FORMAT)


def _make_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = db.connect(path)
    try:
        con.execute("INSERT INTO replays (path) VALUES (?)", ("replay-1.replay",))
        con.commit()
    finally:
        con.close()
    return path


def _payload(*, matches: int = 0, games: int = 0) -> bytes:
    """The bytes of a small database with that many rows in the two tables cleanup counts."""
    con = sqlite3.connect(":memory:")
    try:
        for table, rows in (("matches", matches), ("games", games)):
            con.execute(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
            con.executemany(f"INSERT INTO {table} VALUES (?)", [(i,) for i in range(rows)])
        con.commit()
        return con.serialize()
    finally:
        con.close()


def _make_copy(target: Path, from_v: int, to_v: int, when: datetime, *, suffix: int = 1,
               payload: bytes | None = None, readonly: bool = False) -> Path:
    name = f"{db.SCHEMA_BACKUP_PREFIX}v{from_v}-v{to_v}-{_stamp_text(when)}"
    if suffix > 1:
        name = f"{name}-{suffix}"
    folder = target / name
    folder.mkdir(parents=True, exist_ok=True)
    db.backup_marker(folder).touch()
    db_file = folder / brand.DB_NAME
    db_file.write_bytes(_payload() if payload is None else payload)
    if readonly:
        os.chmod(db_file, stat.S_IREAD)
        os.chmod(folder, stat.S_IREAD)
    return folder


def _cfg(target: Path, *, enabled: bool | None = True) -> SimpleNamespace:
    return SimpleNamespace(backup_dir=str(target), backup=enabled)


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


def _backup_lines(capsys) -> list[str]:
    return [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("backup: ")]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Temporary data root with a healthy backpost.db, an existing OneDrive parent, and sandbox envs cleared."""
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    root = tmp_path / "data"
    src = _make_db(root / brand.DB_NAME)
    target = tmp_path / "OneDrive" / "BackpostBackup"
    target.mkdir(parents=True)
    return SimpleNamespace(root=root, src=src, target=target)


def test_nightly_deletes_only_oldest_beyond_two_and_keeps_two(env, tmp_path, monkeypatch):
    """Three copies + newer good nightly stamp deletes only the oldest and logs one count line;
    two copies delete nothing and leave the nightly log's last line as `backup: saved ...`."""
    c1 = _make_copy(env.target, 1, 2, NOW - timedelta(days=10))
    c2 = _make_copy(env.target, 2, 3, NOW - timedelta(days=5))
    c3 = _make_copy(env.target, 3, 4, NOW - timedelta(days=2))
    logs = tmp_path / "logs"
    monkeypatch.setattr(frozen, "data_root", lambda *a: env.root)
    monkeypatch.setattr(app_log, "_logs_dir", lambda root: logs)
    monkeypatch.setattr(config, "load", lambda path, **k: _cfg(env.target))

    real_run = backup.run
    times = iter([NOW, NOW + timedelta(seconds=1)])
    monkeypatch.setattr(backup, "run", lambda cfg, path, **kw: real_run(cfg, path, now=next(times), **kw))

    assert main_mod.run_backup() == 0
    assert not c1.exists() and c2.is_dir() and c3.is_dir()
    first_log = "".join(p.read_text(encoding="utf-8") for p in sorted(logs.glob("engine-*.txt")))
    first_lines = [ln.split(" ", 1)[1] for ln in first_log.splitlines()]
    assert first_lines[-1] == "backup: removed 1 old pre-schema copy", first_lines

    # Second nightly run with only 2 copies left: nothing deleted, last line is `backup: saved ...`
    for p in logs.glob("engine-*.txt"):
        p.unlink()
    assert main_mod.run_backup() == 0
    assert c2.is_dir() and c3.is_dir()
    second_log = "".join(p.read_text(encoding="utf-8") for p in sorted(logs.glob("engine-*.txt")))
    second_lines = [ln.split(" ", 1)[1] for ln in second_log.splitlines()]
    assert second_lines[0] == "backup: nightly run"
    assert second_lines[-1].startswith("backup: saved "), second_lines


def test_no_stamp_from_run_deletes_nothing(env, tmp_path, monkeypatch):
    """Backup off, missing target parent, or failed quick_check deletes nothing."""
    copies = [_make_copy(env.target, i, i + 1, NOW - timedelta(days=10 - i)) for i in range(3)]
    logs = tmp_path / "logs"
    monkeypatch.setattr(frozen, "data_root", lambda *a: env.root)
    monkeypatch.setattr(app_log, "_logs_dir", lambda root: logs)

    # 1) Backup off
    monkeypatch.setattr(config, "load", lambda path, **k: _cfg(env.target, enabled=False))
    assert main_mod.run_backup() == 0
    assert all(c.is_dir() for c in copies)

    # 2) Backup folder's parent missing (run returns None)
    missing_target = tmp_path / "GoneOneDrive" / "BackpostBackup"
    monkeypatch.setattr(config, "load", lambda path, **k: _cfg(missing_target, enabled=True))
    assert main_mod.run_backup() == 1
    assert all(c.is_dir() for c in copies)

    # 3) Copy fails quick_check (run returns None)
    monkeypatch.setattr(config, "load", lambda path, **k: _cfg(env.target, enabled=True))
    monkeypatch.setattr(db, "quick_check", lambda path, **kw: "malformed")
    assert main_mod.run_backup() == 1
    assert all(c.is_dir() for c in copies)


def test_nightly_rotates_only_marked_or_exact_legacy_pre_schema_copies(env):
    """Old pre-migration copies rotate only with one non-empty database and no other entries."""
    version = db.SCHEMA_VERSION
    copies = [db.backup_before_migration(env.src, env.target, version, version + 1, now=NOW - timedelta(days=k))
              for k in (5, 4, 3)]
    old = env.target / f"pre-schema-v1-v2-{_stamp_text(NOW - timedelta(days=10))}"
    recent = env.target / f"pre-schema-v2-v3-{_stamp_text(NOW - timedelta(days=1))}"
    mixed = env.target / f"pre-schema-v3-v4-{_stamp_text(NOW - timedelta(days=9))}"
    for folder in (old, recent, mixed):
        folder.mkdir()
        shutil.copyfile(env.src, folder / brand.DB_NAME)
    (mixed / "reports").mkdir()
    assert backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True) == env.target / _stamp_text(NOW)
    assert not old.exists() and not copies[0].exists() and not copies[1].exists()
    assert all((p / brand.DB_NAME).is_file() for p in (recent, mixed, copies[2]))
    assert not backup._remove_pre_schema(env.target, mixed)
    assert (mixed / "reports").is_dir()
    assert (mixed / brand.DB_NAME).read_bytes() == env.src.read_bytes()


def test_copy_equal_or_newer_than_stamp_stays_although_third(env, capsys):
    """A copy dated at or after the stamp stays even when it is outside the newest two."""
    c_eq = _make_copy(env.target, 1, 2, NOW)
    c2 = _make_copy(env.target, 2, 3, NOW + timedelta(days=1))
    c3 = _make_copy(env.target, 3, 4, NOW + timedelta(days=2))
    capsys.readouterr()
    got = backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True)
    lines = _backup_lines(capsys)
    assert got == env.target / _stamp_text(NOW)
    assert c_eq.is_dir() and c2.is_dir() and c3.is_dir()
    assert lines == [f"backup: saved {got}"], lines


def test_order_by_parsed_time_and_suffix_across_v5_and_v10(env, capsys):
    """Ordering uses parsed timestamp then suffix (never lexicographical name where v10 < v5, and never mtime)."""
    oldest = _make_copy(env.target, 5, 6, NOW - timedelta(days=5))
    mid_base = _make_copy(env.target, 10, 11, NOW - timedelta(days=2), suffix=1)
    mid_two = _make_copy(env.target, 10, 11, NOW - timedelta(days=2), suffix=2)
    newest = _make_copy(env.target, 11, 12, NOW - timedelta(days=2), suffix=3)
    # Invert file mtimes so mtime-based ordering would delete the wrong folders
    old_ts = (NOW - timedelta(days=30)).timestamp()
    new_ts = NOW.timestamp()
    os.utime(oldest, (new_ts, new_ts))
    os.utime(newest, (old_ts, old_ts))

    capsys.readouterr()
    got = backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True)
    lines = _backup_lines(capsys)
    assert got == env.target / _stamp_text(NOW)
    assert not oldest.exists() and not mid_base.exists()
    assert mid_two.is_dir() and newest.is_dir()
    assert lines[-1] == "backup: removed 2 old pre-schema copies", lines


def test_non_matching_names_files_and_junctions_left_alone(env, tmp_path, capsys):
    """A .part folder, unparsable date, invalid suffix, plain file, and junction beside copies are left alone."""
    import _winapi

    c1 = _make_copy(env.target, 1, 2, NOW - timedelta(days=10))
    c2 = _make_copy(env.target, 2, 3, NOW - timedelta(days=5))
    c3 = _make_copy(env.target, 3, 4, NOW - timedelta(days=2))

    part_dir = env.target / f"{db.SCHEMA_BACKUP_PREFIX}v0-v1-{_stamp_text(NOW - timedelta(days=20))}.part"
    part_dir.mkdir()
    bad_date = env.target / f"{db.SCHEMA_BACKUP_PREFIX}v0-v1-20269999-999999"
    bad_date.mkdir()
    bad_suffix = env.target / f"{db.SCHEMA_BACKUP_PREFIX}v0-v1-{_stamp_text(NOW - timedelta(days=20))}-1"
    bad_suffix.mkdir()
    plain_file = env.target / f"{db.SCHEMA_BACKUP_PREFIX}v0-v1-{_stamp_text(NOW - timedelta(days=25))}"
    plain_file.write_bytes(b"plain file")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    junction = env.target / f"{db.SCHEMA_BACKUP_PREFIX}v0-v1-{_stamp_text(NOW - timedelta(days=30))}"
    _winapi.CreateJunction(str(outside), str(junction))
    try:
        capsys.readouterr()
        got = backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True)
        assert got == env.target / _stamp_text(NOW)
        assert not c1.exists() and c2.is_dir() and c3.is_dir()
        assert part_dir.is_dir() and bad_date.is_dir() and bad_suffix.is_dir()
        assert plain_file.is_file() and plain_file.read_bytes() == b"plain file"
        assert os.path.isjunction(junction) and (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
    finally:
        if os.path.isjunction(junction):
            os.rmdir(junction)


def test_failed_delete_logs_one_line_and_others_continue(env, tmp_path, monkeypatch, capsys):
    """A copy that cannot be removed logs one failure line, other older copies still go, and run_backup returns 0."""
    c1 = _make_copy(env.target, 1, 2, NOW - timedelta(days=10))
    c2 = _make_copy(env.target, 2, 3, NOW - timedelta(days=8))
    c3 = _make_copy(env.target, 3, 4, NOW - timedelta(days=5))
    c4 = _make_copy(env.target, 4, 5, NOW - timedelta(days=2))

    real_rmtree = shutil.rmtree

    def flaky_rmtree(path, *a, **kw):
        if Path(path) == c1:
            raise PermissionError("file in use")
        return real_rmtree(path, *a, **kw)

    monkeypatch.setattr(shutil, "rmtree", flaky_rmtree)
    monkeypatch.setattr(frozen, "data_root", lambda *a: env.root)
    monkeypatch.setattr(app_log, "_logs_dir", lambda root: tmp_path / "logs")
    monkeypatch.setattr(config, "load", lambda path, **k: _cfg(env.target))
    real_run = backup.run
    monkeypatch.setattr(backup, "run", lambda cfg, path, **kw: real_run(cfg, path, now=NOW, **kw))

    capsys.readouterr()
    assert main_mod.run_backup() == 0
    lines = _backup_lines(capsys)
    assert c1.is_dir() and not c2.exists() and c3.is_dir() and c4.is_dir()
    failures = [ln for ln in lines if "pre-schema remove failed" in ln]
    assert len(failures) == 1 and str(c1) in failures[0] and "file in use" in failures[0], lines
    assert lines[-1] == "backup: removed 1 old pre-schema copy", lines


def test_cleanup_opens_only_the_copy_due_for_removal_and_handles_readonly(env, monkeypatch):
    """Opening a cloud-only file downloads it: the two copies that stay are never opened. The due one is read, its
    read-only bits are cleared and it goes."""
    c1 = _make_copy(env.target, 1, 2, NOW - timedelta(days=10), readonly=True)
    c2 = _make_copy(env.target, 2, 3, NOW - timedelta(days=5))
    c3 = _make_copy(env.target, 3, 4, NOW - timedelta(days=2))
    opened = set()

    def recorded(real):
        def call(file, *a, **kw):
            opened.update(c.name for c in (c1, c2, c3) if f"/{c.name}/" in str(file).replace("\\", "/"))
            return real(file, *a, **kw)
        return call

    for module, name in ((builtins, "open"), (io, "open"), (sqlite3, "connect"), (db, "quick_check")):
        monkeypatch.setattr(module, name, recorded(getattr(module, name)))
    got = backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True)
    assert got == env.target / _stamp_text(NOW)
    assert not c1.exists() and c2.is_dir() and c3.is_dir()
    assert opened == {c1.name}, opened


def test_a_copy_with_more_matches_or_one_that_cannot_be_read_stays(env, capsys):
    """The copies made before an upgrade of a larger database stay beside the two newest; an equal one goes. The live
    database holds three matches, each with its replay game, and a second game row for one of them."""
    con = sqlite3.connect(env.src)
    try:
        for i in range(3):
            game = con.execute("INSERT INTO games (path) VALUES (?)", (f"C:/made-up/{i}.replay",)).lastrowid
            con.execute("INSERT INTO matches (match_guid, game_id) VALUES (?, ?)", (f"match-{i}", game))
        con.execute("INSERT INTO games (path, match_guid) VALUES ('C:/made-up/again.replay', 'MATCH0')")
        con.commit()
    finally:
        con.close()
    distinct = _make_copy(env.target, 0, 1, NOW - timedelta(days=13), payload=_payload(matches=2, games=2))
    larger = _make_copy(env.target, 1, 2, NOW - timedelta(days=12), payload=_payload(matches=400))
    replay_games = _make_copy(env.target, 2, 3, NOW - timedelta(days=11), payload=_payload(games=300))
    unread = _make_copy(env.target, 3, 4, NOW - timedelta(days=10), payload=b"not a database " * 400)
    equal = _make_copy(env.target, 4, 5, NOW - timedelta(days=9), payload=_payload(matches=3))
    newest = [_make_copy(env.target, 5 + k, 6 + k, NOW - timedelta(days=3 - k)) for k in range(2)]
    capsys.readouterr()
    got = backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True)
    lines = _backup_lines(capsys)
    assert _names(env.target) == sorted(p.name for p in (got, distinct, larger, replay_games, unread, *newest)), lines
    assert not equal.exists() and lines[-1] == "backup: removed 1 old pre-schema copy", lines
    assert (f"backup: kept {distinct.name}: it holds more than {got.name} "
            "(matches 2 and 3, games 2 and 4, distinct matches 4 and 3, Journal entries 0 and 0)") in lines, lines
    assert f"backup: kept {unread.name}: it cannot be read" in lines, lines


@pytest.mark.parametrize("var", ["BACKPOST_PLAYBACK", "BACKPOST_REPLICA"])
def test_sandbox_env_skips_cleanup(env, monkeypatch, capsys, var):
    """Under BACKPOST_PLAYBACK=1 or BACKPOST_REPLICA=1, pre-schema copies are never deleted."""
    copies = [_make_copy(env.target, i, i + 1, NOW - timedelta(days=10 - i)) for i in range(3)]
    monkeypatch.setenv(var, "1")
    capsys.readouterr()
    got = backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True)
    lines = _backup_lines(capsys)
    assert got == env.target / _stamp_text(NOW)
    assert all(c.is_dir() for c in copies)
    assert lines == [f"backup: saved {got}"], lines


def test_only_nightly_cleans_up_and_holds_run_lock(env, tmp_path, monkeypatch):
    """Default backup.run(), catch_up(), and _prune() never delete pre-schema copies; nightly cleanup runs under
    RUN_LOCK; BACKPOST_SCHEMA_BACKUP_DIR and <root>/backups are untouched."""
    copies = [_make_copy(env.target, i, i + 1, NOW - timedelta(days=10 - i)) for i in range(3)]
    local_backups = env.root / "backups"
    local_copies = [_make_copy(local_backups, i, i + 1, NOW - timedelta(days=10 - i)) for i in range(3)]
    env_dir = tmp_path / "env-schema-backups"
    env_copies = [_make_copy(env_dir, i, i + 1, NOW - timedelta(days=10 - i)) for i in range(3)]
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(env_dir))

    # Default run (session close) and catch_up do not delete pre-schema copies
    assert backup.run(_cfg(env.target), env.src, now=NOW - timedelta(days=3)) is not None
    assert backup.catch_up(_cfg(env.target), env.src, now=NOW - timedelta(days=1)) is not None
    assert all(c.is_dir() for c in copies)

    # backup._remove still refuses pre-schema names
    assert backup._remove(env.target, copies[0], "prune") is False
    assert copies[0].is_dir()

    # Nightly run holds RUN_LOCK while _prune_pre_schema executes
    lock_held = []
    real_prune_pre = backup._prune_pre_schema

    def spy_prune_pre(target, stamp, *a, **kw):
        probe = lock.acquire(env.root / backup.RUN_LOCK)
        lock_held.append(probe is None)
        if probe is not None:
            lock.release(probe)
        return real_prune_pre(target, stamp, *a, **kw)

    monkeypatch.setattr(backup, "_prune_pre_schema", spy_prune_pre)
    assert backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True) == env.target / _stamp_text(NOW)
    assert lock_held == [True], "pre-schema cleanup did not run under RUN_LOCK"
    assert not copies[0].exists() and copies[1].is_dir() and copies[2].is_dir()
    assert all(c.is_dir() for c in local_copies)
    assert all(c.is_dir() for c in env_copies)


def test_shared_pattern_matches_backup_before_migration_names(tmp_path):
    """The shared SCHEMA_BACKUP_RE matches names produced by db.backup_before_migration (base and -2 suffix)."""
    src = _make_db(tmp_path / "old.db")
    out = tmp_path / "out"
    first = db.backup_before_migration(src, out, db.SCHEMA_VERSION, db.SCHEMA_VERSION + 1, now=NOW)
    second = db.backup_before_migration(src, out, db.SCHEMA_VERSION, db.SCHEMA_VERSION + 1, now=NOW)
    assert db.SCHEMA_BACKUP_RE.fullmatch(first.name) is not None
    assert db.SCHEMA_BACKUP_RE.fullmatch(second.name) is not None
    assert backup._parse_pre_schema(first.name) == (NOW, 1)
    assert backup._parse_pre_schema(second.name) == (NOW, 2)


def test_guards_reject_odd_names_dotdot_symlinks_junction_parent_target_and_stamps(env, tmp_path, monkeypatch):
    """Every dangerous or non-matching name/path is refused and left untouched: trailing newline/space,
    uppercase, Unicode digits, longer suffix, impossible month 13, `..` path, symlink, junction parent,
    backup folder itself, and nightly stamp folder."""
    import _winapi

    valid_old = f"{db.SCHEMA_BACKUP_PREFIX}v1-v2-{_stamp_text(NOW - timedelta(days=15))}"
    # Pattern rejects trailing newline/space, uppercase, Unicode digits, longer suffixes, month 13
    for bad in (
        f"{valid_old}\n",
        f"{valid_old} ",
        valid_old.upper(),
        f"{db.SCHEMA_BACKUP_PREFIX}V1-v2-{_stamp_text(NOW - timedelta(days=15))}",
        f"{db.SCHEMA_BACKUP_PREFIX}v\u0661-v2-{_stamp_text(NOW - timedelta(days=15))}",
        f"{db.SCHEMA_BACKUP_PREFIX}v1-v2-\u0662\u0660\u0662\u0666\u0661\u0661\u0661\u0660-030000",
        f"{valid_old}-\u0662",
        f"{valid_old}-10",
        f"{valid_old}-23",
        f"{db.SCHEMA_BACKUP_PREFIX}v1-v2-20261301-030000",
    ):
        assert db.SCHEMA_BACKUP_RE.match(bad) is None or backup._parse_pre_schema(bad) is None, bad
        assert backup._parse_pre_schema(bad) is None, bad
        assert backup._remove_pre_schema(env.target, env.target / bad) is False, bad

    # Real folders on disk with uppercase, Unicode digits, longer suffix, month 13, and nightly stamp
    c1 = _make_copy(env.target, 1, 2, NOW - timedelta(days=10))
    c2 = _make_copy(env.target, 2, 3, NOW - timedelta(days=5))
    c3 = _make_copy(env.target, 3, 4, NOW - timedelta(days=2))
    keep_dirs = [
        env.target / f"{db.SCHEMA_BACKUP_PREFIX}V0-v1-{_stamp_text(NOW - timedelta(days=20))}",
        env.target / f"{db.SCHEMA_BACKUP_PREFIX}v\u0661-v2-{_stamp_text(NOW - timedelta(days=20))}",
        env.target / f"{db.SCHEMA_BACKUP_PREFIX}v0-v1-{_stamp_text(NOW - timedelta(days=20))}-10",
        env.target / f"{db.SCHEMA_BACKUP_PREFIX}v0-v1-20261301-030000",
        env.target / _stamp_text(NOW - timedelta(days=20)),  # nightly stamp folder
    ]
    for d in keep_dirs:
        d.mkdir()
        (d / brand.DB_NAME).write_bytes(b"keep")

    # Backup folder itself, nightly stamp, and `..` path are refused by _remove_pre_schema
    assert backup._remove_pre_schema(env.target, env.target) is False
    assert backup._remove_pre_schema(env.target, keep_dirs[-1]) is False
    dotdot_copy = _make_copy(env.target, 0, 1, NOW - timedelta(days=25))
    (env.target / "sub").mkdir()
    assert backup._remove_pre_schema(env.target, env.target / "sub" / ".." / dotdot_copy.name) is False
    assert dotdot_copy.is_dir()

    # Symlink folder is left alone by both _remove_pre_schema and _prune_pre_schema
    sym_copy = _make_copy(env.target, 0, 1, NOW - timedelta(days=30))
    real_is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: True if self == sym_copy else real_is_symlink(self))
    assert backup._remove_pre_schema(env.target, sym_copy) is False
    assert sym_copy.is_dir()

    got = backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True)
    assert got == env.target / _stamp_text(NOW)
    assert not dotdot_copy.exists() and not c1.exists()
    assert c2.is_dir() and c3.is_dir() and sym_copy.is_dir()
    assert all(d.is_dir() for d in keep_dirs)

    # Folder whose parent is a junction: refused by both _remove_pre_schema and _prune_pre_schema
    outside = tmp_path / "outside-target"
    outside.mkdir()
    out_copies = [_make_copy(outside, i, i + 1, NOW - timedelta(days=10 - i)) for i in range(3)]
    out_stamp = outside / _stamp_text(NOW)
    out_stamp.mkdir()
    jparent = tmp_path / "junction-target"
    _winapi.CreateJunction(str(outside), str(jparent))
    try:
        assert backup._remove_pre_schema(jparent, jparent / out_copies[0].name) is False
        assert backup._prune_pre_schema(jparent, jparent / out_stamp.name) == 0
        assert all(c.is_dir() for c in out_copies)
    finally:
        if os.path.isjunction(jparent):
            os.rmdir(jparent)


def test_empty_and_half_deleted_copies_never_push_out_good_copies_and_retry(env, monkeypatch, capsys):
    """An empty or broken copy folder never counts toward the newest two good copies, and a half-deleted
    copy (whose DB was removed before a locked-file failure) is retried and removed on the next night."""
    c1 = _make_copy(env.target, 1, 2, NOW - timedelta(days=10))
    c2 = _make_copy(env.target, 2, 3, NOW - timedelta(days=5))
    empty_newer = env.target / f"{db.SCHEMA_BACKUP_PREFIX}v3-v4-{_stamp_text(NOW - timedelta(days=1))}"
    empty_newer.mkdir()  # no backpost.db
    db.backup_marker(empty_newer).touch()
    zero_newer = _make_copy(env.target, 4, 5, NOW - timedelta(hours=12), payload=b"")  # 0-byte backpost.db

    capsys.readouterr()
    got = backup.run(_cfg(env.target), env.src, now=NOW, prune_pre_schema=True)
    lines = _backup_lines(capsys)
    assert got == env.target / _stamp_text(NOW)
    assert c1.is_dir() and c2.is_dir(), "empty/broken folders pushed a good copy out of the newest two"
    assert not empty_newer.exists() and not zero_newer.exists()
    assert lines[-1] == "backup: removed 2 old pre-schema copies", lines

    # Only the marked remnant can be retried. An empty namesake might never have been a backup.
    unmarked = env.target / f"{db.SCHEMA_BACKUP_PREFIX}v0-v1-{_stamp_text(NOW - timedelta(days=30))}"
    unmarked.mkdir()
    c0 = _make_copy(env.target, 0, 1, NOW - timedelta(days=20))
    real_rmtree = shutil.rmtree

    def half_fail_rmtree(path, *a, **kw):
        if Path(path) == c0:
            (c0 / brand.DB_NAME).unlink()
            raise PermissionError("marker in use")
        return real_rmtree(path, *a, **kw)

    monkeypatch.setattr(shutil, "rmtree", half_fail_rmtree)
    assert backup.run(_cfg(env.target), env.src, now=NOW + timedelta(days=1), prune_pre_schema=True) is not None
    assert c0.is_dir() and not (c0 / brand.DB_NAME).exists()
    assert c1.is_dir() and c2.is_dir()

    # Next night: lock is gone; half-deleted c0 is retried and removed while c1 and c2 stay
    monkeypatch.setattr(shutil, "rmtree", real_rmtree)
    capsys.readouterr()
    assert backup.run(_cfg(env.target), env.src, now=NOW + timedelta(days=2), prune_pre_schema=True) is not None
    lines = _backup_lines(capsys)
    assert not c0.exists() and c1.is_dir() and c2.is_dir()
    assert unmarked.is_dir() and not _names(unmarked)
    assert lines[-1] == "backup: removed 1 old pre-schema copy", lines
