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
import sys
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
                    profile=os.environ.get("USERPROFILE"), home=os.environ.get("HOME"),
                    path_home=Path.home(), state=frozen.state_dir(), inst=app._inst_dir())
    worker = threading.Thread(target=late)
    worker.start()
    worker.join(10)
    for key in ("local", "roaming", "profile", "home", "path_home", "state", "inst"):
        assert _under(seen[key], sandbox), (key, seen[key], "outside the test sandbox")
    if real["LOCALAPPDATA"]:
        assert not _under(seen["state"], Path(real["LOCALAPPDATA"]) / brand.STATE_FOLDER), seen["state"]
    if real["USERPROFILE"]:
        assert Path(seen["path_home"]).resolve() != Path(real["USERPROFILE"]).resolve(), seen["path_home"]


def test_windows_finds_the_app_data_folders_of_the_scratch_profile_for_a_child_process(support):
    """The test profile replaces the owner's for each program a test starts, so Windows must find its AppData folders
    there. Edge does not start when the Local one is missing, and the page tests then draw in another browser."""
    code = (
        "import ctypes, uuid\n"
        "from ctypes import wintypes\n"
        "for guid in ('F1B32785-6FBA-4FCF-9D55-7B8E7F157091', '3EB685DB-65F9-4CF6-A03A-E3EF65729F3D'):\n"
        "    out = ctypes.c_wchar_p()\n"
        "    raw = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(guid).bytes_le)\n"
        "    print(ctypes.windll.shell32.SHGetKnownFolderPath(raw, wintypes.DWORD(0), None, ctypes.byref(out)), out.value)\n"
    )
    child = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True)
    profile = support.USER_SANDBOX / "AppData"
    assert child.stdout.splitlines() == [f"0 {profile / 'Local'}", f"0 {profile / 'Roaming'}"], child.stdout


def test_worker_process_onedrive_guard_still_covers_the_controllers_real_profile(tmp_path):
    """In xdist runs (-n 2), a worker inherits the controller's sandboxed USERPROFILE and popped OneDrive variables.
    conftest must pass the controller's original values so the worker's backup.run guard still covers the real
    OneDrive folders rather than only the controller's sandbox."""
    fake_real_home = tmp_path / "real-owner-home"
    fake_real_od = tmp_path / "real-onedrive-personal"
    fake_real_home.mkdir()
    fake_real_od.mkdir()

    # Simulate controller -> xdist worker: first process imports conftest with the real owner env, then spawns a
    # second Python process (like an xdist worker) inheriting its mutated os.environ.
    child_code = (
        "import json, sys; from pathlib import Path; sys.path.insert(0, 'tests'); import conftest; "
        "real_home = Path(sys.argv[1]); real_od = Path(sys.argv[2]); "
        "print(json.dumps({"
        "'real_profile': conftest.REAL_USER_DIRS['USERPROFILE'], "
        "'real_od': conftest.REAL_ONEDRIVE['OneDrive'], "
        "'guards_home_od': conftest._inside_owner_onedrive(real_home / 'OneDrive' / 'BackpostBackup'), "
        "'guards_env_od': conftest._inside_owner_onedrive(real_od / 'BackpostBackup'), "
        "}))"
    )
    controller_code = (
        "import os, subprocess, sys; sys.path.insert(0, 'tests'); import conftest; "
        "r = subprocess.run([sys.executable, '-c', sys.argv[1], sys.argv[2], sys.argv[3]], "
        "cwd=str(conftest.REPO), env=os.environ, capture_output=True, text=True, check=True); "
        "print(r.stdout.strip())"
    )
    env = {k: v for k, v in os.environ.items()
           if k not in ("_BACKPOST_TEST_REAL_USER_DIRS", "_BACKPOST_TEST_REAL_ONEDRIVE",
                        "OneDrive", "OneDriveConsumer", "OneDriveCommercial")}
    env["USERPROFILE"] = str(fake_real_home)
    env["HOME"] = str(fake_real_home)
    env["OneDrive"] = str(fake_real_od)
    res = subprocess.run(
        [sys.executable, "-c", controller_code, child_code, str(fake_real_home), str(fake_real_od)],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60, check=True,
    )
    got = json.loads(res.stdout.strip().splitlines()[-1])
    assert Path(got["real_profile"]).resolve() == fake_real_home.resolve(), got
    assert Path(got["real_od"]).resolve() == fake_real_od.resolve(), got
    assert got["guards_home_od"] is True and got["guards_env_od"] is True, got


def _record_targets(monkeypatch) -> list[Path]:
    seen: list[Path] = []
    real_target = backup._abs_target

    def _wrapped(*args, **kwargs):
        got = real_target(*args, **kwargs)
        seen.append(got)
        return got

    monkeypatch.setattr(backup, "_abs_target", _wrapped)
    return seen


def test_backup_never_targets_the_owner_folder(support, monkeypatch, tmp_path):
    # Checked before any call: an unguarded backup.run would copy into the owner's folder and prune its stamps
    assert getattr(backup.run, "__wrapped__", None) is not None, "backup.run is not guarded in the suite"
    sandbox = support.USER_SANDBOX
    home = Path(support.REAL_USER_DIRS["USERPROFILE"] or Path.home())
    src = tmp_path / "backpost.db"
    db.connect(src).close()
    cfg = SimpleNamespace(backup_dir=str(home / "OneDrive" / backup.BACKUP_FOLDER))
    seen = _record_targets(monkeypatch)
    lines = []
    monkeypatch.setattr(backup, "_log", lines.append)
    assert backup.run(cfg, str(src)) is None  # aimed at the sandbox, whose OneDrive folder is missing: no copy
    assert seen[-1] == sandbox / "OneDrive" / backup.BACKUP_FOLDER, seen
    assert lines == ["warning: skipped, the backup folder does not exist"], lines
    assert not (sandbox / "OneDrive").exists()
    own = tmp_path / "OneDrive" / "BackpostBackup"  # a test's own backup_dir is kept as it is
    own.parent.mkdir()
    got = backup.run(SimpleNamespace(backup_dir=str(own)), str(src))
    assert got is not None and _under(got, own) and not _under(got, home / "OneDrive"), got


def _install_day_backup_folder() -> str:
    """The install-day backup folder name, read from tools/build_release.py where it is spelled."""
    spec = importlib.util.spec_from_file_location("build_release_backup_names", ROOT / "tools" / "build_release.py")
    release = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(release)
    assert release.SHIP_BACKUP_DEFAULT.parent.name == "OneDrive", release.SHIP_BACKUP_DEFAULT
    return release.SHIP_BACKUP_DEFAULT.name


def test_every_owner_onedrive_backup_folder_is_guarded(support, monkeypatch, tmp_path):
    """The suite's backup.run guard aims each backup folder in the owner's OneDrive at the sandbox: the folder of the
    app, the install-day manual folder and any other folder name, both as the saved backup_dir and as the place that an
    earlier install found (backup.target_dir). Each one is checked before the call."""
    assert getattr(backup.run, "__wrapped__", None) is not None, "backup.run is not guarded in the suite"
    sandbox = support.USER_SANDBOX
    home = Path(support.REAL_USER_DIRS["USERPROFILE"] or Path.home())
    src = tmp_path / "source.db"
    db.connect(src).close()
    seen = _record_targets(monkeypatch)
    for name in (backup.BACKUP_FOLDER, _install_day_backup_folder(), "AnyOtherFolder"):
        target = home / "OneDrive" / name
        # Checked before any call: without the guard backup.run would write into the owner's OneDrive
        assert support._inside_owner_onedrive(target), target
        monkeypatch.setattr(backup, "_personal_place", lambda target=target: target)
        for cfg_dir in (None, str(target)):
            seen.clear()
            lines = []
            monkeypatch.setattr(backup, "_log", lines.append)
            assert backup.run(SimpleNamespace(backup=True, backup_dir=cfg_dir), str(src)) is None, (name, cfg_dir)
            assert seen[-1] == sandbox / "OneDrive" / backup.BACKUP_FOLDER, (name, cfg_dir, seen)
            assert lines == ["warning: skipped, the backup folder does not exist"], (name, cfg_dir, lines)
    assert not support._inside_owner_onedrive(tmp_path / "OneDrive" / "BackpostBackup")
