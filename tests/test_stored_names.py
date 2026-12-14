"""The stored and disk names.

Every string below is stored data (owner DB rows, files on disk, recorded streams) or a name an old and a new process
must share. Each one is a literal, never built from brand.NAME. Values come from the module attributes or the
functions that build them, never from a read of the source text."""
import inspect
import re
from pathlib import Path


def test_live_event_names_and_source():
    from backpost import live
    assert live.SNAP_EVENT == "BackpostSnap"
    assert live.BOOST_EVENT == "BackpostBoost"
    assert live.SHORT_EVENT == "BackpostShort"
    assert live.SOURCES == ("stats_api", "capture", "backpost")  # stored live_events.source values


def test_stat_source_and_versions():
    from backpost import detectors, stats_store
    from backpost.metrics import METRICS_VERSION
    assert detectors.SOURCE == "backpost"  # stored stat_values.source of the detector rows
    assert detectors.SOURCE_VERSION == f"backpost-detectors {detectors.VERSION}"
    got = stats_store.replay_version()
    assert re.fullmatch(rf"backpost-metrics {re.escape(str(METRICS_VERSION))}; subtr-actor-py \S+", got), got


def test_stream_header_key(tmp_path):
    import json
    from backpost import livestream
    writer = livestream.StreamWriter(tmp_path / "streams")
    try:
        rec = livestream._Recording("ABC")
        rec.lines = [(1.0, 1700000000.0, None, "open")]
        rec.playlist = 11
        rec.info = {"owner_ids": ["Epic:x"], "backpost_sha": "0.1.1+abc", "stats_port": 49123}
        writer._open(rec)
        rec.fh.close()
        header = json.loads(rec.part.read_text(encoding="utf-8").splitlines()[0])
    finally:
        writer.stop()
    assert header["kind"] == "header" and header["backpost_sha"] == "0.1.1+abc", header


def test_database_and_lock_file_names():
    from backpost import backup, brand, db, lock, rank_refresh, replay_fetch
    assert brand.DB_NAME == "backpost.db"
    assert backup.DB_NAME == brand.DB_NAME
    assert inspect.signature(db.connect).parameters["path"].default == brand.DB_NAME
    assert lock.LOCK_FILE == "backpost.lock"
    assert backup.RUN_LOCK == "backpost-backup.lock"
    assert rank_refresh.lock_path(brand.DB_NAME) == "backpost.db.rank-refresh.lock"
    assert replay_fetch.LOCK_NAME == ".backpost-fetch.lock"


def test_app_pipe_name(monkeypatch):
    from backpost import app
    monkeypatch.setenv("USERNAME", "someone")
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    assert app._default_pipe() == r"\\.\pipe\backpost-app-someone"


def test_state_and_install_folders(monkeypatch, tmp_path):
    from backpost import app, app_settings, epic, frozen
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    assert frozen.state_dir() == tmp_path / "Backpost"
    assert epic.tokens_path() == tmp_path / "Backpost" / "epic.tokens"
    assert app._inst_dir() == tmp_path / "Backpost"
    assert app_settings.startup_target().parent == tmp_path / "BackpostApp"
    assert isinstance(app_settings.startup_target(), Path)


def test_backup_folder_and_task_names(monkeypatch, tmp_path):
    from backpost import backup
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert backup.default_dir() == tmp_path / "OneDrive" / "BackpostBackup"
    assert backup.TASK_NAME == "BackpostBackup"
