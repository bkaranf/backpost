"""Backup is off for a new install (no OneDrive copy, no 03:00 task) until the user turns it on; an install that
already holds copies keeps it; the uninstall removes the task.

Fast: tmp folders for home, LOCALAPPDATA and the data root; schtasks is a fake behind subprocess.run, and every test
runs under a guard that fails on any schtasks call the fake does not take (no test reaches the real Task Scheduler)."""
import html
import importlib.util
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app_settings, backup, brand, config, db, frozen, playback, watcher

ROOT = Path(__file__).resolve().parents[1]
PLAYER = "Epic:00000000000000000000000000000000"
_REAL_RUN = subprocess.run


def _guard(argv, *args, **kwargs):
    first = str(list(argv)[0] if not isinstance(argv, str) else argv.split()[0]).lower()
    if first.endswith("schtasks") or first.endswith("schtasks.exe"):
        raise AssertionError(f"a test reached the real schtasks: {argv}")
    return _REAL_RUN(argv, *args, **kwargs)


class FakeSchtasks:
    """Answers /Query (/XML), /Delete like schtasks; `tasks` maps a name to its command."""

    def __init__(self, tasks):
        self.tasks = dict(tasks)
        self.calls = []

    def __call__(self, argv, **kw):
        argv = list(argv)
        assert argv[0] == "schtasks", argv
        self.calls.append((argv, kw.get("timeout")))
        verb, name = argv[1], argv[argv.index("/TN") + 1]
        rc, out = 0, b""
        if verb == "/Query":
            rc = 0 if name in self.tasks else 1
            if rc == 0 and "/XML" in argv:
                cmd = html.escape(self.tasks[name], quote=True)
                out = (f"<Task><Actions><Exec><Command>{cmd}</Command><Arguments>backup</Arguments>"
                       "</Exec></Actions></Task>").encode("utf-16")
        elif verb == "/Delete":
            rc = 0 if name in self.tasks else 1
            self.tasks.pop(name, None)
        elif verb == "/Create":
            self.tasks[name] = "created"
        return SimpleNamespace(returncode=rc, stdout=out, stderr=b"")

    def verbs(self, verb):
        return [a for a, _ in self.calls if a[1] == verb]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """home, LOCALAPPDATA (with the install folder) and a data root with config.yaml and backpost.db, all in tmp."""
    home = tmp_path / "home"
    (home / "OneDrive").mkdir(parents=True)
    local = tmp_path / "Local"
    (local / brand.INSTALL_FOLDER / "current").mkdir(parents=True)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.delenv("BACKPOST_SCHTASKS", raising=False)
    monkeypatch.delenv(db.SCHEMA_BACKUP_ENV, raising=False)
    monkeypatch.setattr(subprocess, "run", _guard)
    monkeypatch.setattr(playback, "active", lambda: False)
    root = tmp_path / "data"
    root.mkdir()
    con = db.connect(root / brand.DB_NAME)
    con.close()
    lines = []
    monkeypatch.setattr(backup, "_log", lambda line: lines.append(line))

    def write_config(extra=""):
        (root / "config.yaml").write_text(f"player_ids: [{PLAYER}]\n{extra}", encoding="utf-8")
        return root / "config.yaml"

    write_config()
    monkeypatch.setattr(frozen, "data_root", lambda *a: root)

    def fake(tasks):
        f = FakeSchtasks(tasks)
        monkeypatch.setattr(subprocess, "run", f)
        return f

    return SimpleNamespace(home=home, local=local, root=root, lines=lines, write_config=write_config, fake=fake,
                           target=home / "OneDrive" / "BackpostBackup",
                           inside=f'"{local / brand.INSTALL_FOLDER / "current" / "backpost-engine.exe"}"',
                           outside=f'"{tmp_path / "Elsewhere" / "backpost-engine.exe"}"')


def _complete_stamp(target: Path) -> Path:
    stamp = target / "20261101-030000"
    stamp.mkdir(parents=True)
    con = db.connect(stamp / brand.DB_NAME)
    con.close()
    return stamp


def _start(monkeypatch):
    """The supervised frozen start's backup step, waited for."""
    import backpost.__main__ as main_mod
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(main_mod, "CATCH_UP_DELAY_S", 0.0)
    main_mod._register_backup_task()
    for thread in [t for t in threading.enumerate() if t.name == "backpost-backup-task"]:
        thread.join(10)


def _cfg(world):
    return config.load(world.root / "config.yaml")


# --- the rule ------------------------------------------------------------------------------------------------------
def test_fresh_config_and_empty_target_is_off(world):
    cfg = _cfg(world)
    assert cfg.backup is None
    assert backup.enabled(cfg) is False
    (world.target / "20261101-030000").mkdir(parents=True)  # a stamp without backpost.db is not a copy
    assert backup.enabled(cfg) is False


def test_a_complete_stamp_and_no_key_is_on(world):
    _complete_stamp(world.target)  # existing backup chain in the target folder
    assert backup.enabled(_cfg(world)) is True


def test_an_explicit_key_wins(world):
    _complete_stamp(world.target)
    world.write_config("backup: false\n")
    assert backup.enabled(_cfg(world)) is False
    world.write_config("backup: true\n")
    (world.target / "20261101-030000" / brand.DB_NAME).unlink()
    assert backup.enabled(_cfg(world)) is True


def test_a_relative_backup_dir_is_read_against_the_given_root(world):
    _complete_stamp(world.root / "mine")
    cfg = SimpleNamespace(backup=None, backup_dir="mine")
    assert backup.enabled(cfg, world.root) is True


@pytest.mark.parametrize("value", ["maybe", "1", "[true]"])
def test_a_backup_value_that_is_not_true_or_false_is_a_config_error(world, value):
    world.write_config(f"backup: {value}\n")
    with pytest.raises(config.ConfigError, match=r"backup must be true or false"):
        _cfg(world)


# --- the start: task and catch-up ----------------------------------------------------------------------------------
def test_a_new_user_gets_no_task_no_folder_and_no_copy(world, monkeypatch):
    fake = world.fake({})
    _start(monkeypatch)
    assert fake.verbs("/Create") == [] and fake.verbs("/Delete") == [], fake.calls
    assert not world.target.exists()
    watcher._backup_after_close(_cfg(world), str(world.root / brand.DB_NAME))
    assert not world.target.exists()
    assert sorted(p.name for p in (world.home / "OneDrive").iterdir()) == []


def test_no_key_and_no_copy_found_leaves_an_existing_task_alone(world, monkeypatch):
    """A folder that cannot be read at this start (here: not there) never removes a working task: only an explicit
    `backup: false` does."""
    fake = world.fake({"BackpostBackup": world.inside})
    caught = []
    monkeypatch.setattr(backup, "catch_up", lambda *a, **k: caught.append(a))
    _start(monkeypatch)
    assert [a[1] for a, _ in fake.calls] == [], fake.calls  # no query, no create, no delete
    assert fake.tasks == {"BackpostBackup": world.inside} and caught == []
    assert world.lines == ["off: no earlier copy found; task left as is, catch-up off"], world.lines


def test_the_owner_with_copies_keeps_the_task_and_the_close_copy(world, monkeypatch):
    stamp = _complete_stamp(world.target)
    fake = world.fake({})
    caught = []
    monkeypatch.setattr(backup, "catch_up", lambda cfg, path, **k: caught.append(Path(path)))
    _start(monkeypatch)
    created = fake.verbs("/Create")
    assert len(created) == 1 and created[0][created[0].index("/TN") + 1] == "BackpostBackup", fake.calls
    assert caught == [world.root / brand.DB_NAME]
    watcher._backup_after_close(_cfg(world), str(world.root / brand.DB_NAME))
    stamps = sorted(p.name for p in world.target.iterdir())
    assert len(stamps) == 2 and stamp.name in stamps, stamps


def test_backup_off_removes_this_installs_task_only(world, monkeypatch):
    _complete_stamp(world.target)
    world.write_config("backup: false\n")
    fake = world.fake({"BackpostBackup": world.inside})
    _start(monkeypatch)
    assert fake.verbs("/Create") == []
    assert fake.verbs("/Delete") == [["schtasks", "/Delete", "/F", "/TN", "BackpostBackup"]], fake.calls
    assert fake.tasks == {}
    before = [i for i, ln in enumerate(world.lines) if ln.startswith("removing task BackpostBackup")]
    after = [i for i, ln in enumerate(world.lines) if ln == "removed task BackpostBackup"]
    assert len(before) == 1 and after == [before[0] + 1], world.lines
    watcher._backup_after_close(_cfg(world), str(world.root / brand.DB_NAME))
    assert len(list(world.target.iterdir())) == 1  # no copy while off


def test_backup_off_leaves_a_task_outside_the_install(world, monkeypatch):
    world.write_config("backup: false\n")
    fake = world.fake({"BackpostBackup": world.outside})
    assert backup.unregister_task() == "none"
    assert fake.verbs("/Delete") == [] and "BackpostBackup" in fake.tasks
    assert any("kept" in ln for ln in world.lines), world.lines


def test_unregister_never_raises(world, monkeypatch):
    def boom(*a, **k):
        raise OSError("consent boom")
    monkeypatch.setattr(subprocess, "run", boom)
    assert backup.unregister_task() == "none"


def test_the_nightly_task_does_nothing_while_off(world, monkeypatch, capsys):
    import backpost.__main__ as main_mod
    from backpost import app
    monkeypatch.setattr(app, "_logs_dir", lambda root: world.root / "logs")
    assert main_mod.run_backup() == 0
    assert world.lines[-1] == "off, nothing copied", world.lines
    assert not world.target.exists()


# --- the uninstall ---------------------------------------------------------------------------------------------------
def _entry():
    spec = importlib.util.spec_from_file_location("consent_entry", ROOT / "packaging" / "entry.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_uninstall_hook_removes_the_task(world, monkeypatch, tmp_path):
    appdata = tmp_path / "Roaming"
    startup = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    startup.mkdir(parents=True)
    (startup / "Backpost.lnk").write_bytes(b"lnk")
    monkeypatch.setenv("APPDATA", str(appdata))
    _complete_stamp(world.target)
    fake = world.fake({"BackpostBackup": world.outside})
    _entry()._uninstall()
    deleted = [a[a.index("/TN") + 1] for a in fake.verbs("/Delete")]
    assert deleted == ["BackpostBackup"] and fake.tasks == {}, fake.calls
    assert all(timeout == 10 for _, timeout in fake.calls), fake.calls
    assert not (startup / "Backpost.lnk").exists()
    assert (world.target / "20261101-030000" / brand.DB_NAME).is_file()  # no backup folder touched


def test_the_uninstall_hook_never_raises(world, monkeypatch):
    def boom(*a, **k):
        raise OSError("consent boom")
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.delenv("APPDATA", raising=False)
    _entry()._uninstall()


def test_a_delete_carries_a_literal_name_only(world):
    fake = world.fake({"": world.inside, "Backup": world.inside})
    for name in ("", "Backup", "Other"):
        assert backup._delete_task(name, "consent") is False
    assert fake.calls == []


# --- pre-schema copies ---------------------------------------------------------------------------------------------
def test_pre_schema_copies_go_local_while_off(world):
    path = world.root / brand.DB_NAME
    assert db.schema_backup_dir(path) == world.root / "backups"
    assert not (world.root / "backups").exists()  # made on use, by the copy itself
    world.write_config("backup: true\n")
    assert db.schema_backup_dir(path) == world.target
    world.write_config()
    _complete_stamp(world.target)
    assert db.schema_backup_dir(path) == world.target  # existing backup chain keeps its pre-schema copies


def test_pre_schema_copy_outside_data_root_stays_beside_the_copy(world):
    _complete_stamp(world.target)
    scratch = world.root.parent / "scratch"
    scratch.mkdir()
    assert db.schema_backup_dir(scratch / brand.DB_NAME) == scratch / "backups"
    assert not (scratch / "backups").exists()
    assert db.schema_backup_dir(world.root / brand.DB_NAME) == world.target


# --- settings -----------------------------------------------------------------------------------------------------
def test_settings_form_sends_the_resolved_state(world):
    path = world.root / "config.yaml"
    assert app_settings.form_values(path)["backup"] is False
    _complete_stamp(world.target)
    assert app_settings.form_values(path)["backup"] is True
    text = app_settings.apply_form(app_settings.read_text(path), {"backup": False})
    assert app_settings.save_text(path, text) is None
    assert config.load(path).backup is False and app_settings.form_values(path)["backup"] is False


def test_close_backup_waits_for_session_page_runs_once_and_logs_failure(world, monkeypatch, capsys):
    """_close_session delays the backup by BACKUP_AFTER_CLOSE_DELAY_S off the session worker; it does not start
    before the wait is over, runs once after it, and a failure is logged without changing the run's 'ready' state."""
    world.write_config("backup: true\n")
    db_path = str(world.root / brand.DB_NAME)
    con = db.connect(db_path)
    con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (1, 'a', 'b', 'analysing')")
    con.commit()
    con.close()
    clock = [100.0]
    timers = []

    def fake_timer(delay_s, fn):
        entry = {"due": clock[0] + delay_s, "delay": delay_s, "fn": fn, "fired": False, "cancelled": False}
        timers.append(entry)
        return SimpleNamespace(cancel=lambda: entry.__setitem__("cancelled", True))

    def advance(to):
        clock[0] = to
        for t in list(timers):
            if not t["fired"] and not t["cancelled"] and clock[0] >= t["due"]:
                t["fired"] = True
                t["fn"]()

    ran = []
    monkeypatch.setattr(watcher, "_start_backup_timer", fake_timer)
    monkeypatch.setattr(watcher, "_signal_app", lambda *a, **k: None)
    monkeypatch.setattr(backup, "run", lambda cfg, p: ran.append(p))
    watcher._close_session(_cfg(world), db_path, 1, "a", "b")

    assert len(timers) == 1 and timers[0]["delay"] == watcher.BACKUP_AFTER_CLOSE_DELAY_S > 0
    assert ran == []  # did not run synchronously on the session worker
    advance(100.0 + watcher.BACKUP_AFTER_CLOSE_DELAY_S - 0.1)
    assert ran == []  # does not start before the wait is over
    advance(100.0 + watcher.BACKUP_AFTER_CLOSE_DELAY_S)
    assert ran == [db_path]  # starts once after the wait
    advance(200.0)
    assert ran == [db_path]  # never runs a second time

    # Failure in backup.run is logged and never changes the run's 'ready' state.
    con = db.connect(db_path)
    con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (2, 'c', 'd', 'analysing')")
    con.commit()
    con.close()

    def boom(cfg, p):
        raise OSError("disk full")

    monkeypatch.setattr(backup, "run", boom)
    watcher._close_session(_cfg(world), db_path, 2, "c", "d")
    advance(200.0 + watcher.BACKUP_AFTER_CLOSE_DELAY_S)
    out = capsys.readouterr().out
    assert "backup: failed OSError: disk full" in out
    con = db.connect(db_path)
    try:
        assert con.execute("SELECT state FROM rl_sessions WHERE id = 2").fetchone() == ("ready",)
    finally:
        con.close()
