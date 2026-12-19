"""db.connect refuses a database file in a source checkout (a folder holding .git and the backpost package): the
database of a `python -m backpost` command run from the repository never lands in the checkout."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from backpost import db


def _checkout(root: Path, git_file: bool = False) -> Path:
    (root / "backpost").mkdir(parents=True)
    (root / "backpost" / "__init__.py").write_text("", encoding="utf-8")
    if git_file:  # a linked work tree or a submodule: .git is a file
        (root / ".git").write_text("gitdir: C:/x/.git/modules/y\n", encoding="utf-8")
    else:
        (root / ".git").mkdir()
    return root


@pytest.mark.parametrize("git_file", [False, True])
def test_connect_refuses_a_database_in_a_checkout(tmp_path, git_file):
    repo = _checkout(tmp_path / "repo", git_file)
    with pytest.raises(db.CheckoutDatabase, match="source checkout"):
        db.connect(repo / "backpost.db")
    assert not (repo / "backpost.db").exists()


def test_connect_refuses_the_cwd_default_run_from_the_repo(tmp_path, monkeypatch):
    repo = _checkout(tmp_path / "repo")
    monkeypatch.chdir(repo)
    with pytest.raises(db.CheckoutDatabase):
        db.connect()  # the cwd-relative "backpost.db" every `python -m backpost` command opens
    with pytest.raises(db.CheckoutDatabase):
        db.connect("backpost.db")
    assert sorted(os.listdir(repo)) == [".git", "backpost"]
    db.connect(":memory:").close()  # an in-memory database is no file


def test_connect_still_opens_a_data_root(tmp_path, monkeypatch):
    root = tmp_path / "root"
    root.mkdir()
    (root / "backpost").mkdir()  # a data root may hold anything but .git
    db.connect(root / "backpost.db").close()
    assert (root / "backpost.db").is_file()
    sub = _checkout(tmp_path / "repo") / "data"
    sub.mkdir()
    db.connect(sub / "backpost.db").close()  # a folder below a checkout is not the checkout itself
    assert db.source_checkout(sub / "backpost.db") is None
