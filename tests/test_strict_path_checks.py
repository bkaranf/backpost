"""Strict path checks (backpost/fsutil.py) preserve Python 3.12 error handling on Python 3.15:
access and device errors raise OSError instead of returning False, so backup cleanup, restore
safety copies, source_id, config backup checks and database health checks never treat an
unreadable path as missing."""
from __future__ import annotations

import errno
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from backpost import app_settings, backup, brand, db, diagnostics, frozen, fsutil, restore, stats_ini


def _deny_stat_for(monkeypatch, denied: Path) -> None:
    real_stat = Path.stat

    def blocked(self, *args, **kwargs):
        if self == denied:
            raise PermissionError(errno.EACCES, "Access is denied")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", blocked)


def test_fsutil_path_checks_ignore_missing_errors_and_raise_access_errors(tmp_path, monkeypatch):
    missing = tmp_path / "absent.txt"
    assert fsutil.is_file(missing) is False
    assert fsutil.is_dir(missing) is False
    assert fsutil.exists(missing) is False

    nul_path = "D:\0Replays"
    assert fsutil.is_file(nul_path) is False
    assert fsutil.is_dir(nul_path) is False
    assert fsutil.exists(nul_path) is False

    real_file = tmp_path / "present.txt"
    real_file.write_text("ok", encoding="utf-8")
    assert fsutil.is_file(real_file) is True
    assert fsutil.is_dir(real_file) is False
    assert fsutil.exists(real_file) is True
    assert fsutil.is_dir(tmp_path) is True

    for winerr in (21, 123, 1921):
        err = OSError("win")
        err.winerror = winerr
        monkeypatch.setattr(Path, "stat", lambda self, *a, _e=err, **k: (_ for _ in ()).throw(_e))
        assert fsutil.is_file(real_file) is False
        assert fsutil.is_dir(tmp_path) is False
        assert fsutil.exists(real_file) is False

    monkeypatch.undo()
    _deny_stat_for(monkeypatch, real_file)
    for fn in (fsutil.is_file, fsutil.is_dir, fsutil.exists):
        with pytest.raises(PermissionError):
            fn(real_file)


def test_backup_prune_keeps_unreadable_old_copy_when_stat_raises_permission_error(tmp_path, monkeypatch):
    now = datetime(2026, 12, 26, 12, 0, 0)
    target = tmp_path / backup.BACKUP_FOLDER
    target.mkdir()
    old_stamp = target / (now - timedelta(days=5)).strftime(backup.STAMP_FORMAT)
    old_stamp.mkdir()
    db.backup_marker(old_stamp).touch()
    old_db = old_stamp / backup.DB_NAME
    old_db.write_bytes(b"good-backup-bytes")

    saved = target / now.strftime(backup.STAMP_FORMAT)
    saved.mkdir()
    db.backup_marker(saved).touch()
    (saved / backup.DB_NAME).write_bytes(b"latest-backup-bytes")

    _deny_stat_for(monkeypatch, old_db)
    with pytest.raises(PermissionError):
        backup._prune(target, saved, keep=1, now=now)
    assert old_stamp.is_dir() and old_db.read_bytes() == b"good-backup-bytes"


def test_pre_schema_prune_keeps_unreadable_copy_when_stat_raises_permission_error(tmp_path, monkeypatch, capsys):
    now = datetime(2026, 12, 26, 12, 0, 0)
    target = tmp_path / backup.BACKUP_FOLDER
    target.mkdir()
    old_name = f"{db.SCHEMA_BACKUP_PREFIX}v15-v16-{(now - timedelta(days=5)).strftime(backup.STAMP_FORMAT)}"
    old_copy = target / old_name
    old_copy.mkdir()
    db.backup_marker(old_copy).touch()
    old_db = old_copy / backup.DB_NAME
    old_db.write_bytes(b"pre-schema-db")

    saved = target / now.strftime(backup.STAMP_FORMAT)
    saved.mkdir()
    db.backup_marker(saved).touch()

    _deny_stat_for(monkeypatch, old_db)
    capsys.readouterr()
    assert backup._prune_pre_schema(target, saved, keep=1) == 0
    assert old_copy.is_dir() and old_db.read_bytes() == b"pre-schema-db"
    assert "ignoring unreadable copy" in capsys.readouterr().out


def test_restore_safety_copy_stops_when_current_db_stat_raises_permission_error(tmp_path, monkeypatch):
    (tmp_path / "reports").mkdir()
    live_db = tmp_path / backup.DB_NAME
    live_db.write_bytes(b"live-db-bytes")

    _deny_stat_for(monkeypatch, live_db)
    with pytest.raises(PermissionError):
        restore._make_safety_copy(tmp_path, datetime(2026, 12, 26, 12, 0, 0))
    assert not list((tmp_path / "backups").glob("before-restore-*"))


def test_source_id_does_not_overwrite_unreadable_id_file(tmp_path, monkeypatch):
    id_file = tmp_path / backup.SOURCE_FILE
    id_file.write_text("abcdef012345\n", encoding="utf-8")

    _deny_stat_for(monkeypatch, id_file)
    assert backup.source_id(tmp_path, create=True) is None
    monkeypatch.undo()
    assert id_file.read_text(encoding="utf-8") == "abcdef012345\n"


def test_holds_settings_returns_true_when_backup_stat_raises_permission_error(tmp_path, monkeypatch):
    bak = tmp_path / "config.yaml.bak"
    bak.write_text("player_id: Epic:aaa\n", encoding="utf-8")

    _deny_stat_for(monkeypatch, bak)
    assert app_settings.holds_settings(bak) is True


def test_quick_check_state_reports_unreadable_when_stat_raises_permission_error(tmp_path, monkeypatch):
    db_file = (tmp_path / brand.DB_NAME).resolve()
    db_file.write_bytes(b"not-checked")

    _deny_stat_for(monkeypatch, db_file)
    state, detail = db.quick_check_state(db_file)
    assert state == "unreadable" and detail is not None and "PermissionError" in detail


def test_restore_recover_and_put_back_keep_stage_when_stat_raises_permission_error(tmp_path, monkeypatch):
    stage = tmp_path / ".restore-stage-20261226-120000"
    old_reports = stage / restore.OLD_REPORTS
    old_reports.mkdir(parents=True)
    (old_reports / "kept.html").write_text("old report", encoding="utf-8")
    stage_db = stage / backup.DB_NAME
    stage_db.write_bytes(b"staged-db")
    safety = tmp_path / "backups" / "before-restore-20261226-120000"
    safety.mkdir(parents=True)
    (safety / backup.DB_NAME).write_bytes(b"safety-db")
    (tmp_path / restore.JOURNAL_FILE).write_text(
        json.dumps({"safety": safety.name, "stage": stage.name, "source": "20261226-110000", "kind": "stamp"}),
        encoding="utf-8",
    )

    _deny_stat_for(monkeypatch, stage_db)
    with pytest.raises(PermissionError):
        restore._recover(tmp_path)
    monkeypatch.undo()
    assert stage.is_dir() and (old_reports / "kept.html").is_file()

    _deny_stat_for(monkeypatch, old_reports)
    with pytest.raises(PermissionError):
        restore._put_back(tmp_path, stage)
    monkeypatch.undo()
    assert stage.is_dir() and (old_reports / "kept.html").is_file()


def test_restore_drop_stage_keeps_video_folder_when_stat_raises_permission_error(tmp_path, monkeypatch):
    stage = tmp_path / ".restore-stage-20261226-120001"
    video = stage / restore.OLD_REPORTS / backup.OLD_VIDEO
    video.mkdir(parents=True)
    (video / "clip.mp4").write_bytes(b"video-bytes")

    _deny_stat_for(monkeypatch, video)
    with pytest.raises(PermissionError):
        restore._drop_stage(stage)
    monkeypatch.undo()
    assert (video / "clip.mp4").read_bytes() == b"video-bytes"


def test_backup_copy_reports_raises_when_source_stat_raises_permission_error(tmp_path, monkeypatch):
    src = tmp_path / "reports"
    src.mkdir()
    (src / "match.html").write_text("report", encoding="utf-8")

    _deny_stat_for(monkeypatch, src)
    with pytest.raises(PermissionError):
        backup._copy_reports(src, tmp_path / "copy-reports")


def test_db_has_content_raises_when_db_stat_raises_permission_error(tmp_path, monkeypatch):
    db_file = tmp_path / brand.DB_NAME
    con = db.connect(db_file)
    try:
        _deny_stat_for(monkeypatch, db_file)
        with pytest.raises(PermissionError):
            db._has_content(con, str(db_file))
    finally:
        con.close()


def test_stats_ini_enable_refuses_without_overwriting_when_stat_raises_permission_error(tmp_path, monkeypatch):
    ini = stats_ini.user_ini(tmp_path)
    ini.parent.mkdir(parents=True)
    ini.write_text("[StatsAPI]\nWebPort=49124\n", encoding="utf-8")

    _deny_stat_for(monkeypatch, ini)
    res = stats_ini.enable(tmp_path, 49124, running=lambda: False)
    monkeypatch.undo()
    assert res["ok"] is False and res["result"] == "refused"
    assert ini.read_text(encoding="utf-8") == "[StatsAPI]\nWebPort=49124\n"


def test_frozen_settings_file_state_reports_unreadable_on_permission_error(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    settings.write_text('{"data_root": "C:/chosen"}', encoding="utf-8")

    _deny_stat_for(monkeypatch, settings)
    assert frozen._settings_file_state(settings) == ("unreadable", None)


def test_diagnostics_build_flags_unreadable_backup_and_raises_on_unreadable_db(tmp_path, monkeypatch):
    data = tmp_path / "data"
    state = tmp_path / "state"
    out = tmp_path / "out"
    data.mkdir()
    state.mkdir()
    out.mkdir()
    cfg = data / "config.yaml"
    cfg.write_text("player_id: Epic:aaa\n", encoding="utf-8")
    bak = data / "config.yaml.bak"
    bak.write_text("player_name: SecretName\n", encoding="utf-8")
    db_file = data / brand.DB_NAME
    db.connect(db_file).close()

    _deny_stat_for(monkeypatch, bak)
    built = diagnostics.build(out, datetime(2026, 12, 26, 12, 0, 0), state_dir=state, data_dir=data,
                              user_name="tester", home=tmp_path, config_path=cfg, db_path=db_file)
    assert built.names_left is True
    monkeypatch.undo()

    _deny_stat_for(monkeypatch, db_file)
    with pytest.raises(PermissionError):
        diagnostics.build(out, datetime(2026, 12, 26, 12, 0, 1), state_dir=state, data_dir=data,
                          user_name="tester", home=tmp_path, config_path=cfg, db_path=db_file)
