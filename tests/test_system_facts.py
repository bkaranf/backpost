"""system.txt of the diagnostics zip (backpost/system_facts.py): each fact in its own line, and a fact that cannot be
read never costs the others. Every folder a test writes is a tmp folder."""
import re

import pytest

from backpost import brand, db, display_scale, system_facts, webview_check


@pytest.fixture
def pc(tmp_path, monkeypatch):
    """A made-up PC: two screens and a WebView2 version. Returns the arguments of system_facts.text."""
    monkeypatch.setattr(display_scale, "screens", lambda: [(2560, 1440, 144, True), (1920, 1080, 0, False)])
    monkeypatch.setattr(webview_check, "webview2_version", lambda: "131.0.2903.86")
    monkeypatch.setattr(system_facts, "windows", lambda: "10.0.26100.2314 (24H2)")
    return {"state_dir": tmp_path, "data_dir": tmp_path, "db_path": tmp_path / brand.DB_NAME}


def _facts(pc):
    return dict(line.split(": ", 1) for line in system_facts.text(**pc).splitlines())


def test_each_fact_has_its_line(pc, tmp_path):
    (tmp_path / "on-off.json").write_text('{\n  "on_off": "on"\n}\n', encoding="utf-8")
    (tmp_path / "startup.json").write_text("x" * 3000, encoding="utf-8")
    db.connect(pc["db_path"]).close()
    facts = _facts(pc)
    assert list(facts) == ["Backpost copy", "Runtime", "Windows", "Language", "Screens", "WebView2", "Disk", "Database",
                           "on-off.json", "startup.json", "stats-ini.json"]
    assert facts["Backpost copy"] == "source" and facts["Windows"] == "10.0.26100.2314 (24H2)"
    assert re.fullmatch(r"Python \d+\.\d+\.\d+ \([^)]+\), SQLite \d+\.\d+\.\d+", facts["Runtime"]), facts["Runtime"]
    assert facts["Screens"] == "2560 x 1440 at 150% (main); 1920 x 1080 at an unknown scale"
    assert facts["WebView2"] == "131.0.2903.86"
    assert re.fullmatch(r"[\d.]+ [GM]B free of [\d.]+ [GM]B on the drive of the data folder", facts["Disk"]), facts
    assert re.fullmatch(rf"[\d.]+ MB, schema {db.SCHEMA_VERSION} \(this build writes {db.SCHEMA_VERSION}\)",
                        facts["Database"]), facts["Database"]
    assert facts["on-off.json"] == '{ "on_off": "on" }'
    assert facts["startup.json"] == "x" * system_facts.STATE_FILE_CAP + " (cut)"
    assert facts["stats-ini.json"] == "none"


def test_a_fact_that_cannot_be_read_gives_its_reason_and_the_others_stay(pc, monkeypatch):
    def refuse():
        raise OSError("EnumDisplayMonitors gave no monitor")
    monkeypatch.setattr(display_scale, "screens", refuse)
    monkeypatch.setattr(webview_check, "webview2_version", lambda: "")
    pc["db_path"].write_bytes(b"not a database " * 100)
    facts = _facts(pc)
    assert facts["Screens"] == "not read (OSError: EnumDisplayMonitors gave no monitor)"
    assert facts["WebView2"] == "not installed" and facts["Windows"] == "10.0.26100.2314 (24H2)"
    assert "schema unreadable (DatabaseError" in facts["Database"], facts["Database"]
    pc["db_path"].unlink()
    assert _facts(pc)["Database"] == "none"


def test_the_copy_is_named_by_how_it_came_to_the_pc(tmp_path):
    exe = tmp_path / "current" / "Backpost.exe"
    assert system_facts.app_copy(exe, frozen=False) == "source"
    assert system_facts.app_copy(exe, frozen=True) == "Setup"
    (tmp_path / ".portable").write_text("", encoding="utf-8")
    assert system_facts.app_copy(exe, frozen=True) == "Portable"


def test_windows_answers_its_version_language_and_screens():
    """The real calls, which only read: a wrong signature or registry name shows here."""
    assert re.fullmatch(r"\d+\.\d+\.\d+(\.\d+)?( \(\w+\))?", system_facts.windows()), system_facts.windows()
    assert re.fullmatch(r"[\w-]+, region [\w-]+", system_facts.language()), system_facts.language()
    found = display_scale.screens()
    assert sum(primary for *_, primary in found) == 1 and all(w > 0 and h > 0 for w, h, *_ in found), found


def test_cli_runtime_version_reports_loaded_python_and_sqlite(capsys):
    """backpost --runtime-version reports the loaded Python and SQLite versions as JSON without touching config or DB."""
    import json
    import platform
    import sqlite3
    from backpost import __main__ as cli
    assert cli.main(["--runtime-version"]) == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["python"] == platform.python_version()
    assert payload["sqlite"] == sqlite3.sqlite_version == payload["sqlite_module"]
    assert payload["bits"] == "64"


def test_wal_two_connections_checkpoint_backup_and_integrity(tmp_path):
    """Two connections on a synthetic WAL database write, checkpoint, back up and reopen cleanly."""
    import sqlite3
    db_path = tmp_path / brand.DB_NAME
    con_a = db.connect(db_path)
    con_b = db.connect(db_path)
    try:
        assert db.schema_version(con_a) == db.SCHEMA_VERSION
        assert con_a.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        con_a.execute("INSERT INTO meta(key, value) VALUES (?, ?)", ("wal_a", "1"))
        con_a.commit()
        con_b.execute("INSERT INTO meta(key, value) VALUES (?, ?)", ("wal_b", "2"))
        con_b.commit()
        busy, _log, _ck = con_a.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert busy == 0
        copy_path = tmp_path / "backup.db"
        dst = sqlite3.connect(copy_path)
        try:
            con_a.backup(dst)
        finally:
            dst.close()
    finally:
        con_b.close()
        con_a.close()
    ro = db.connect_readonly(copy_path)
    try:
        assert ro.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        rows = dict(ro.execute("SELECT key, value FROM meta WHERE key IN ('wal_a', 'wal_b')").fetchall())
        assert rows == {"wal_a": "1", "wal_b": "2"}
    finally:
        ro.close()
