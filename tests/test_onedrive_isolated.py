"""No test can reach a real OneDrive folder through the OneDrive environment variables. The replica run is in
test_onedrive_replica_private.py (tools/replica.py is not in the public tree)."""
from __future__ import annotations

import os
import subprocess
import sys
from types import SimpleNamespace

from backpost import backup, db

ONEDRIVE_VARS = ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")


def test_no_onedrive_variable_is_set_inside_a_test(support):
    for key in ONEDRIVE_VARS:
        assert os.environ.get(key) is None, (key, "set inside a test")
    assert set(support.REAL_ONEDRIVE) == set(ONEDRIVE_VARS), support.REAL_ONEDRIVE
    # A child process a test starts does not get them back
    child = subprocess.run([sys.executable, "-c", f"import os; print([os.environ.get(k) for k in {ONEDRIVE_VARS!r}])"],
                           capture_output=True, text=True, timeout=60, check=True)
    assert child.stdout.strip() == "[None, None, None]", child.stdout


def test_the_guard_covers_each_saved_onedrive_folder(support, monkeypatch, tmp_path):
    home = tmp_path / "home"
    personal, work = tmp_path / "Personal OneDrive", tmp_path / "OneDrive - Work"
    # The work folder is saved in another letter case and with a trailing separator
    saved = {"OneDrive": str(personal), "OneDriveConsumer": "", "OneDriveCommercial": str(work).upper() + os.sep}
    roots = support.onedrive_guard_roots(home, saved)
    assert len(roots) == 3, roots  # the home folder and the two set values; the empty one adds none
    assert len(support.onedrive_guard_roots(home, dict.fromkeys(ONEDRIVE_VARS))) == 1  # unset values add none
    # The guard reads the values saved at process start; here they are made-up folders inside tmp_path
    for key, value in saved.items():
        monkeypatch.setitem(support.REAL_ONEDRIVE, key, value)
    src = tmp_path / "source.db"
    db.connect(src).close()
    seen = []
    real_target = backup._abs_target

    def _record_target(*args, **kwargs):
        got = real_target(*args, **kwargs)
        seen.append(got)
        return got

    monkeypatch.setattr(backup, "_abs_target", _record_target)
    for folder in (personal, work):
        folder.mkdir()
        target = folder / backup.BACKUP_FOLDER
        assert support._inside_owner_onedrive(target), target
        seen.clear()
        lines = []
        monkeypatch.setattr(backup, "_log", lines.append)
        assert backup.run(SimpleNamespace(backup_dir=str(target)), str(src)) is None
        assert seen[-1] == support.USER_SANDBOX / "OneDrive" / backup.BACKUP_FOLDER, seen
        assert lines == ["warning: skipped, the backup folder does not exist"], lines
        assert not any(folder.iterdir()), list(folder.iterdir())
    assert not support._inside_owner_onedrive(tmp_path / "elsewhere" / backup.BACKUP_FOLDER)
