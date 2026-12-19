"""Three faults found on real data.

1. Home's Last session card read "0 games": a run still 'playing' or 'fetching' with no match yet (Rocket League open
   a minute) is not 'empty' until its close fetch ends, and Home took the newest non-empty run.
2. (report.live_sampled, a legacy text received_at: the function left with the live timeline.)
3. The suite must not reach the installed app or the user's folders: a user's disk held two test databases as
   stamps in its OneDrive backup folder."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

from backpost import app, backup, brand, db, frozen

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- 1. Home's Last session card
# The card's pick is drawn on these runs (test_owner_data_slow.py), not run as a slice of controller.ts
def _two_runs(tmp_path, support, newest_state):
    """A made-up pair of runs in the shape of that fault: run 1 'ready' with a game, run 2 (Rocket League open 48 s)
    in `newest_state` with no match. Returns app.session_list's runs."""
    con = db.connect(tmp_path / "backpost.db")
    support._add_game(con, "2026-07-08 15-42-25", 2, 1, 1, path=str(tmp_path / "g.replay"))
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, 'ready')",
                ("2026-07-08T15:18:00+00:00", "2026-07-08T16:18:31+00:00"))
    ended = None if newest_state == "playing" else "2026-07-11T05:13:02+00:00"
    con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                ("2026-07-11T05:12:14+00:00", ended, newest_state))
    con.commit()
    runs = app.session_list(con)["sessions"]
    con.close()
    return runs


# ---------------------------------------------------------------- 3. the suite never reaches the installed app
def _under(path, root) -> bool:
    a, b = os.path.normcase(os.path.abspath(str(path))), os.path.normcase(os.path.abspath(str(root)))
    return a == b or a.startswith(b.rstrip("\\/") + os.sep)


def test_user_folders_stay_in_the_sandbox_after_a_test_undoes_its_patches(support, monkeypatch):
    real = support.REAL_USER_DIRS
    sandbox = support.USER_SANDBOX
    monkeypatch.undo()  # what a daemon thread sees once its test ended: the process-wide values
    seen = {}

    def late():  # a thread, as the session worker
        seen.update(local=os.environ.get("LOCALAPPDATA"), roaming=os.environ.get("APPDATA"),
                    state=frozen.state_dir(), inst=app._inst_dir())
    worker = threading.Thread(target=late)
    worker.start()
    worker.join(10)
    for key in ("local", "roaming", "state", "inst"):
        assert _under(seen[key], sandbox), (key, seen[key], "outside the test sandbox")
    if real["LOCALAPPDATA"]:
        assert not _under(seen["state"], Path(real["LOCALAPPDATA"]) / brand.STATE_FOLDER), seen["state"]


def test_backup_never_targets_the_owner_folder(support, monkeypatch, tmp_path):
    # Checked before any call: an unguarded backup.run would copy into the owner's folder and prune its stamps
    assert getattr(backup.run, "__wrapped__", None) is not None, "backup.run is not guarded in the suite"
    sandbox = support.USER_SANDBOX
    home = Path(support.REAL_USER_DIRS["USERPROFILE"] or Path.home())
    src = tmp_path / "backpost.db"
    db.connect(src).close()
    cfg = SimpleNamespace(backup_dir=None)
    assert backup.target_dir(cfg) == backup.default_dir() == Path.home() / "OneDrive" / backup.BACKUP_FOLDER
    lines = []
    monkeypatch.setattr(backup, "_log", lines.append)
    assert backup.run(cfg, str(src)) is None  # aimed at the sandbox, whose OneDrive folder is missing: no copy
    assert len(lines) == 1 and str(sandbox / "OneDrive") in lines[0], lines
    assert not (sandbox / "OneDrive").exists()
    own = tmp_path / "OneDrive" / "BackpostBackup"  # a test's own backup_dir is kept as it is
    own.parent.mkdir()
    got = backup.run(SimpleNamespace(backup_dir=str(own)), str(src))
    assert got is not None and _under(got, own) and not _under(got, home / "OneDrive"), got


def _home_and_onedrive_vars(monkeypatch, tmp_path, consumer=None, plain=None):
    """A home folder in tmp_path (no OneDrive in it) and the two OneDrive variables set to `consumer` and `plain`."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    for key, value in (("OneDriveConsumer", consumer), ("OneDrive", plain)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, str(value))
    return home


def test_default_backup_folder_follows_the_folder_onedrive_names(monkeypatch, tmp_path):
    """OneDrive outside the home folder: the default backup folder and the Settings summary follow the folder the
    OneDrive variables name, OneDriveConsumer first."""
    consumer, plain = tmp_path / "D" / "OneDrive - Personal", tmp_path / "E" / "Cloud"
    consumer.mkdir(parents=True)
    plain.mkdir(parents=True)
    home = _home_and_onedrive_vars(monkeypatch, tmp_path, consumer=consumer, plain=plain)
    assert backup.default_dir() == consumer / backup.BACKUP_FOLDER
    info = backup.copies_info(SimpleNamespace(backup_dir=None), root=tmp_path)
    assert info["default_dir"] == str(consumer / backup.BACKUP_FOLDER)
    assert info["default_in_onedrive"] is True
    monkeypatch.setenv("OneDriveConsumer", "")  # empty counts as not set
    assert backup.default_dir() == plain / backup.BACKUP_FOLDER
    (home / "OneDrive").mkdir()  # the home folder's OneDrive comes first while it exists
    assert backup.default_dir() == home / "OneDrive" / backup.BACKUP_FOLDER
    assert not (consumer / backup.BACKUP_FOLDER).exists() and not (plain / backup.BACKUP_FOLDER).exists()


def test_default_backup_folder_without_any_onedrive_folder_is_the_home_path(monkeypatch, tmp_path):
    home = _home_and_onedrive_vars(monkeypatch, tmp_path, consumer=tmp_path / "gone-a", plain=tmp_path / "gone-b")
    assert backup.default_dir() == home / "OneDrive" / backup.BACKUP_FOLDER
    info = backup.copies_info(SimpleNamespace(backup_dir=None), root=tmp_path)
    assert info["default_in_onedrive"] is False
    assert not (home / "OneDrive").exists()
    (tmp_path / "rel").mkdir()  # a relative variable is not a OneDrive folder, even where it exists
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OneDriveConsumer", "rel")
    assert backup.default_dir() == home / "OneDrive" / backup.BACKUP_FOLDER


def _install_day_backup_folder() -> str:
    """The install-day backup folder name, read from tools/build_release.py where it is spelled."""
    spec = importlib.util.spec_from_file_location("build_release_backup_names", ROOT / "tools" / "build_release.py")
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    assert release.SHIP_BACKUP_DEFAULT.parent.name == "OneDrive", release.SHIP_BACKUP_DEFAULT
    return release.SHIP_BACKUP_DEFAULT.name


def test_every_owner_onedrive_backup_folder_is_guarded(support, monkeypatch, tmp_path):
    """The suite's backup.run guard aims each backup folder in the owner's OneDrive at the sandbox: the default
    folder, the install-day manual folder and any other folder name, both as the default and as an explicit
    backup_dir. Each one is checked before the call."""
    assert getattr(backup.run, "__wrapped__", None) is not None, "backup.run is not guarded in the suite"
    sandbox = support.USER_SANDBOX
    home = Path(support.REAL_USER_DIRS["USERPROFILE"] or Path.home())
    src = tmp_path / "source.db"
    db.connect(src).close()
    for name in (backup.BACKUP_FOLDER, _install_day_backup_folder(), "AnyOtherFolder"):
        target = home / "OneDrive" / name
        # Checked before any call: without the guard backup.run would write into the owner's OneDrive
        assert support._inside_owner_onedrive(target), target
        monkeypatch.setattr(backup, "default_dir", lambda target=target: target)
        for cfg_dir in (None, str(target)):
            lines = []
            monkeypatch.setattr(backup, "_log", lines.append)
            assert backup.run(SimpleNamespace(backup_dir=cfg_dir), str(src)) is None, (name, cfg_dir)
            assert len(lines) == 1 and str(sandbox / "OneDrive") in lines[0], (name, cfg_dir, lines)
    assert not support._inside_owner_onedrive(tmp_path / "OneDrive" / "BackpostBackup")
