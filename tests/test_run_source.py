"""The first run in CONTRIBUTING.md must not use the checkout or an installed profile."""
import json
import os
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from backpost import app, app_settings, brand, config, db, frozen
from tools import run_source


@pytest.mark.parametrize("configured", [False, True])
def test_source_engine_can_write_from_its_own_folder_and_reopen_it(tmp_path, configured):
    profile = tmp_path / "Source profile"
    root = profile / "data"
    installed = tmp_path / "installed"
    settings = frozen.settings_path()
    if configured:
        installed.mkdir()
        config.write_default(installed / "config.yaml")
        assert app_settings.save_data_root(installed) is None
        original = settings.read_bytes()
    with patch.dict(os.environ, PYTHONPATH=""):
        run_source.prepare(profile)
        assert frozen.settings_path().is_relative_to(profile)
        assert frozen.data_root() == root
        assert app._logs_dir(root) == root / "logs"
        cfg = config.load(root / "config.yaml")
        assert not cfg.player_ids and cfg.backup is False
        assert Path(cfg.backup_dir) == root / "backups"
        # Use the engine's interpreter and module from its actual working folder, without a game or a window.
        subprocess.run([*frozen.engine_command()[:-1], "--mmr", "3v3", "1234"], cwd=root, check=True, timeout=15)
    with (root / "config.yaml").open("a", encoding="utf-8") as out:
        out.write("overlay: false\n")
    with patch.dict(os.environ):
        run_source.prepare(profile)
        assert config.load(frozen.data_root() / "config.yaml").overlay is False
        with closing(db.connect_readonly(frozen.data_root() / brand.DB_NAME)) as con:
            assert con.execute("SELECT playlist, value FROM mmr").fetchall() == [(13, 1234)]
    if configured:
        assert settings.read_bytes() == original
    else:
        assert not settings.exists()
    assert not (installed / brand.DB_NAME).exists()


def test_source_setup_keeps_the_epic_install_list_outside_the_profile(tmp_path, monkeypatch):
    """Setup must still find a game that only the Epic launcher's install list names."""
    game = tmp_path / "Rocket League"
    game.mkdir()
    installs = app.epic_installs()
    installs.parent.mkdir()
    installs.write_text(json.dumps({"artifactId": "Sugar", "dir": str(game)}) + "\n", encoding="utf-8")
    profile = tmp_path / "source"
    # The suite already imported app. Recreate the path it would cache on first import after the redirect.
    monkeypatch.setattr(app, "EPIC_INSTALLS", app.epic_installs({"LOCALAPPDATA": str(profile / "Local")}))
    with patch.dict(os.environ), patch.object(app, "run"):
        run_source.main([str(profile)])
        assert app_settings.find_install(tmp_path / "no manifests", installs_file=app.EPIC_INSTALLS) == game
        assert frozen.state_dir().is_relative_to(profile)


def test_source_setup_rejects_the_checkout_and_unrelated_data(tmp_path, monkeypatch):
    repo = tmp_path / "checkout"
    repo.mkdir()
    monkeypatch.setattr(frozen, "REPO", repo)
    other = tmp_path / "other"
    other.mkdir()
    config.write_default(other / "config.yaml")
    for profile in (repo, repo / "nested", other):
        with patch.dict(os.environ), pytest.raises(ValueError):
            run_source.prepare(profile)
    assert not list(repo.iterdir())
    assert list(other.iterdir()) == [other / "config.yaml"]


def test_source_setup_stops_if_settings_point_elsewhere(tmp_path):
    profile = tmp_path / "source"
    other = tmp_path / "other"
    other.mkdir()
    config.write_default(other / "config.yaml")
    with patch.dict(os.environ):
        run_source.prepare(profile)
        assert app_settings.save_data_root(other) is None
    with patch.dict(os.environ), pytest.raises(ValueError):
        run_source.prepare(profile)
    assert not (other / brand.DB_NAME).exists()
