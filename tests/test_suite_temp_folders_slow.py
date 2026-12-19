"""A pytest run leaves none of the folders that tests/conftest.py makes in the temp folder, with or without xdist
workers: each process removes the folders it made when it exits."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.slow  # each case starts a child pytest run

ROOT = Path(__file__).resolve().parents[1]


def _child_env(temp):
    """The environment of this run with `temp` as the temp folder, no pytest variable of this run, and no schema
    backup folder, so the child run makes its own. Python's tempfile reads TMPDIR before TEMP and TMP, and a shell can
    set it, so all three name `temp`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_") and k != "BACKPOST_SCHEMA_BACKUP_DIR"}
    env.update(TMPDIR=str(temp), TEMP=str(temp), TMP=str(temp))
    return env


@pytest.mark.parametrize("workers", [[], ["-n", "2"]], ids=["serial", "xdist"])
def test_a_run_leaves_no_folder_in_the_temp_folder(tmp_path, workers):
    temp = tmp_path / "temp"
    temp.mkdir()
    res = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *workers,
                          "--basetemp", str(tmp_path / "base"), "tests/test_suite_temp_folders.py"],
                         cwd=ROOT, env=_child_env(temp), capture_output=True, text=True, timeout=300)
    assert res.returncode == 0, (res.stdout[-800:], res.stderr[-800:])
    assert "not removed" not in res.stderr, res.stderr[-800:]
    assert sorted(path.name for path in temp.iterdir()) == []
