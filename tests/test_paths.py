"""Documents folder resolution and replica isolation (backpost/paths.py)."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, paths


def _block_known_folder(monkeypatch):
    """Fail loudly if SHGetKnownFolderPath is called on Windows."""
    if sys.platform != "win32":
        return

    class _NoShell:
        def SHGetKnownFolderPath(self, *_args):
            raise AssertionError("SHGetKnownFolderPath must not be called under BACKPOST_REPLICA=1")

    monkeypatch.setattr(paths.ctypes.windll, "shell32", _NoShell())


def test_documents_dir_isolated_under_replica_env(tmp_path, monkeypatch):
    _block_known_folder(monkeypatch)
    profile = tmp_path / "sbx" / "User"
    sbx_docs = profile / "Documents"
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setenv("USERPROFILE", str(profile))

    assert paths.documents_dir() == sbx_docs
    assert paths.demos_dir(SimpleNamespace(demos_dir=None)) == sbx_docs / paths.TAGAME_SUBDIR / paths.EPIC_DEMOS
    assert app._check_env()["documents"] == sbx_docs


def test_documents_dir_replica_refuses_missing_or_relative_userprofile(monkeypatch):
    _block_known_folder(monkeypatch)
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    for bad_profile in ("", "relative_user", r"\User"):
        monkeypatch.setenv("USERPROFILE", bad_profile)
        with pytest.raises(OSError, match="BACKPOST_REPLICA=1"):
            paths.documents_dir()


@pytest.mark.parametrize("replica_val", [None, "", "0", "true"])
def test_documents_dir_uses_known_folder_outside_replica(tmp_path, monkeypatch, replica_val):
    if replica_val is None:
        monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    else:
        monkeypatch.setenv("BACKPOST_REPLICA", replica_val)
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "decoy-user"))

    if sys.platform == "win32":
        class _KnownFolderCalled(RuntimeError):
            pass

        class _StubShell:
            def SHGetKnownFolderPath(self, *_args):
                raise _KnownFolderCalled("known folder queried")

        monkeypatch.setattr(paths.ctypes.windll, "shell32", _StubShell())
        with pytest.raises(_KnownFolderCalled):
            paths.documents_dir()
    else:
        assert paths.documents_dir() == Path.home() / "Documents"
