"""Documents and Downloads: where the engine finds them, and that a sandbox never takes the user's real ones
(backpost/paths.py sandbox_folder, backpost/diagnostics.py downloads_dir)."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, diagnostics, paths

# The two sandboxes: the replica's switch, and the mark of the developer tools' made-up profile with its folder
SANDBOXES = [("BACKPOST_REPLICA", "1"), (paths.ISOLATED_ENV, "backpost-isolated-x")]


def _only(monkeypatch, name=None, value=None):
    """The environment holds this one sandbox switch, or none."""
    for other, _value in SANDBOXES:
        monkeypatch.delenv(other, raising=False)
    if name is not None:
        monkeypatch.setenv(name, value)


def _block_known_folder(monkeypatch):
    """Fail loudly if SHGetKnownFolderPath is called on Windows."""
    if sys.platform != "win32":
        return

    class _NoShell:
        def SHGetKnownFolderPath(self, *_args):
            raise AssertionError("a sandbox must not ask Windows: the answer can be the user's real folder")

    monkeypatch.setattr(paths.ctypes.windll, "shell32", _NoShell())


@pytest.mark.parametrize("switch, value", SANDBOXES)
def test_a_sandbox_takes_documents_and_downloads_from_its_own_profile(tmp_path, monkeypatch, switch, value):
    """Intent: the update test's sandbox and the check tools read and write nothing in the user's real folders, also on
    a PC whose Documents folder Windows holds as a fixed OneDrive path."""
    _block_known_folder(monkeypatch)
    profile = tmp_path / "sbx" / "User"
    sbx_docs = profile / "Documents"
    _only(monkeypatch, switch, value)
    monkeypatch.setenv("USERPROFILE", str(profile))

    assert paths.documents_dir() == sbx_docs
    assert diagnostics.downloads_dir() == profile / "Downloads"
    assert paths.demos_dir(SimpleNamespace(demos_dir=None)) == sbx_docs / paths.TAGAME_SUBDIR / paths.EPIC_DEMOS
    assert app._check_env()["documents"] == sbx_docs


@pytest.mark.parametrize("switch, value", SANDBOXES)
def test_a_sandbox_refuses_a_missing_or_relative_userprofile(monkeypatch, switch, value):
    _block_known_folder(monkeypatch)
    _only(monkeypatch, switch, value)
    for bad_profile in ("", "relative_user", r"\User"):
        monkeypatch.setenv("USERPROFILE", bad_profile)
        for folder in (paths.documents_dir, diagnostics.downloads_dir):
            with pytest.raises(OSError, match=switch):
                folder()


@pytest.mark.parametrize("switch, value", [
    (None, None), *(("BACKPOST_REPLICA", value) for value in ("", "0", "true")), (paths.ISOLATED_ENV, "")])
def test_the_app_asks_windows_for_documents_and_downloads(tmp_path, monkeypatch, switch, value):
    """Intent: the installed app, which has neither switch, follows a folder that the user or OneDrive moved."""
    _only(monkeypatch, switch, value)
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "decoy-user"))

    if sys.platform == "win32":
        class _KnownFolderCalled(RuntimeError):
            pass

        class _StubShell:
            def SHGetKnownFolderPath(self, *_args):
                raise _KnownFolderCalled("known folder queried")

        monkeypatch.setattr(paths.ctypes.windll, "shell32", _StubShell())
        for folder in (paths.documents_dir, diagnostics.downloads_dir):
            with pytest.raises(_KnownFolderCalled):
                folder()
    else:
        assert paths.documents_dir() == Path.home() / "Documents"
        assert diagnostics.downloads_dir() == Path.home() / "Downloads"
