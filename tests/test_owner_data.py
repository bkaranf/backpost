"""Three faults found on real data.

1. Home's Last session card read "0 games": a run still 'playing' or 'fetching' with no match yet (Rocket League open
   a minute) is not 'empty' until its close fetch ends, and Home took the newest non-empty run.
2. (report.live_sampled, a legacy text received_at: the function left with the live timeline.)
3. The suite must not reach the installed app or the user's folders: a user's disk held two test databases as
   stamps in its OneDrive backup folder."""
from __future__ import annotations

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


def test_any_folder_in_the_owner_onedrive_is_guarded(support, monkeypatch, tmp_path):
    """The suite's backup.run guard aims every target inside the owner's OneDrive at the sandbox, whatever the
    backup folder is called."""
    sandbox = support.USER_SANDBOX
    home = Path(support.REAL_USER_DIRS["USERPROFILE"] or Path.home())
    src = tmp_path / "source.db"
    db.connect(src).close()
    for name in (backup.BACKUP_FOLDER, "AnyOtherFolder"):
        target = home / "OneDrive" / name
        # Checked before any call: without the guard backup.run would write into the owner's OneDrive
        assert support._inside_owner_onedrive(target), target
        monkeypatch.setattr(backup, "default_dir", lambda target=target: target)
        lines = []
        monkeypatch.setattr(backup, "_log", lines.append)
        assert backup.run(SimpleNamespace(backup_dir=None), str(src)) is None
        assert len(lines) == 1 and str(sandbox / "OneDrive") in lines[0], lines
    assert not support._inside_owner_onedrive(tmp_path / "OneDrive" / "BackpostBackup")
