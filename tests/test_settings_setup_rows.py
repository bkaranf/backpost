"""The engine side of the Settings, Setup and Home rows that the owner picked from the drawings of December 22, 2026:
each row saves, reads back and says when it fails. A changed account keeps the saved matches, no replay file moves, and
the live stats port of another tool stays as it is.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, app_settings, backup, config, db, epic, opener, paths, psynet, replay_fetch, roster, stats_ini
from backpost import watcher, whats_new
from helpers_watcher_replay_fetch import fake_download


def _make_api(tmp_path: Path, monkeypatch, *, extra_cfg: str = "", documents: Path | None = None,
              window=None):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("OneDrive", "")
    monkeypatch.setenv("OneDriveConsumer", "")
    monkeypatch.setenv("OneDriveCommercial", "")
    (tmp_path / "home").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(epic, "account", lambda *a, **k: None)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    docs = documents or (tmp_path / "Documents")
    docs.mkdir(parents=True, exist_ok=True)
    cfg = data_dir / "config.yaml"
    cfg.write_text(
        f'data_dir: "{data_dir.as_posix()}"\n'
        f'player_ids:\n  - "Epic:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n'
        f"{extra_cfg}",
        encoding="utf-8",
    )
    logs: list[str] = []
    sup = SimpleNamespace(
        log_dir=data_dir / "logs",
        _log=logs.append,
        is_off=lambda: False,
        request_restart=lambda reason="": None,
        restart_after_match=lambda reason="": False,
        match_live=lambda: False,
    )
    api = app.Api(sup, data_dir / "reports", cfg)
    api._check_env = lambda: {
        "documents": docs,
        "manifests_dir": tmp_path / "no-manifests",
        "installs_file": tmp_path / "no-installs.dat",
        "default_roots": [tmp_path / "no-root"],
    }
    if window is not None:
        api._app = SimpleNamespace(
            window=window,
            _display_scale="auto",
            _display_scale_lock=lambda: _NullLock(),
            _apply_zoom=lambda resize=True: None,
        )
    return api, cfg, data_dir, docs


class _NullLock:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_display_scale_save_read_back_and_fail(tmp_path, monkeypatch):
    zoom_calls = []
    api, cfg, _, _ = _make_api(tmp_path, monkeypatch)
    api._app = SimpleNamespace(
        window=None,
        _display_scale="auto",
        _display_scale_lock=lambda: _NullLock(),
        _apply_zoom=lambda resize=True: zoom_calls.append((api._app._display_scale, resize)),
    )
    assert api.settings()["form"]["display_scale"] == "auto"

    saved = api.save_settings({"display_scale": 130})
    assert saved["ok"] is True
    assert config.load(cfg).display_scale == 130
    assert api.settings()["form"]["display_scale"] == 130

    auto = api.save_settings({"display_scale": "auto"})
    assert auto["ok"] is True
    assert config.load(cfg).display_scale == "auto"
    assert api.settings()["form"]["display_scale"] == "auto"

    # 125% is not a valid 10% step, and 250% is out of range.
    for bad in (125, 40, 210, "huge"):
        res = api.save_settings({"display_scale": bad})
        assert res["ok"] is False and res["field"] == "display_scale", (bad, res)
    assert config.load(cfg).display_scale == "auto"


def test_show_session_on_close_save_read_back_fail_and_gate(tmp_path, monkeypatch):
    api, cfg, _, _ = _make_api(tmp_path, monkeypatch)
    assert api.settings()["form"]["show_session_on_close"] is True
    assert config.show_session_on_close_at(cfg) is True

    off = api.save_settings({"show_session_on_close": False})
    assert off["ok"] is True
    assert config.load(cfg).show_session_on_close is False
    assert config.show_session_on_close_at(cfg) is False
    assert api.settings()["form"]["show_session_on_close"] is False

    bad = api.save_settings({"show_session_on_close": "nope"})
    assert bad["ok"] is False and bad["field"] == "show_session_on_close"
    assert config.load(cfg).show_session_on_close is False

    # _App.open_session stays where it is when show_session_on_close is False.
    shown = []
    js_calls = []
    fake_app = app._App.__new__(app._App)
    fake_app.api = api
    fake_app.window = object()
    fake_app.quitting = threading.Event()
    fake_app._run_js = js_calls.append
    fake_app._log_line = lambda line: None
    fake_app.show_behind = lambda: shown.append("show")
    fake_app.flash = lambda: shown.append("flash")
    fake_app.open_session(42)
    assert js_calls == ["window.backpostOpenSession && window.backpostOpenSession(42)"]
    assert shown == []

    api.save_settings({"show_session_on_close": True})
    fake_app.open_session(43)
    assert shown == ["show", "flash"]


def test_choose_backup_and_replay_folders_save_cancel_and_fail(tmp_path, monkeypatch):
    picked_target = tmp_path / "ChosenBackup"
    picked_target.mkdir()
    picked_replays = tmp_path / "CustomDemos"
    picked_replays.mkdir()
    dialog_answers = [
        [str(picked_target)],
        [],  # user cancels
        [str(picked_replays)],
        [str(tmp_path / "DoesNotExist" / "Sub")],  # missing folder refused
    ]

    class FakeWindow:
        def create_file_dialog(self, kind, directory=""):
            ans = dialog_answers.pop(0)
            if isinstance(ans, Exception):
                raise ans
            return ans

    api, cfg, _, docs = _make_api(tmp_path, monkeypatch, window=FakeWindow())

    # Before choosing: Replay folder is reported missing on disk, Backup has no folder.
    st0 = api.settings()
    assert st0["replay_folder"]["exists"] is False
    assert st0["backup_info"]["folder"] == ""

    # Choose backup folder -> saves and reads back.
    b1 = api.choose_backup_folder()
    assert b1["ok"] is True and b1["changed"] is True
    assert Path(b1["path"]) == picked_target.resolve() / "BackpostBackup"
    assert api.settings()["form"]["backup_dir"] == api.settings()["backup_info"]["folder"] == b1["path"]

    # Cancel -> no change.
    b_cancel = api.choose_backup_folder()
    assert b_cancel == {"ok": True, "changed": False, "message": ""}

    # Choose replay folder -> saves and marks exists=True.
    r1 = api.choose_replay_folder()
    assert r1["ok"] is True and r1["changed"] is True
    assert Path(api.settings()["replay_folder"]["path"]) == picked_replays.resolve()
    assert api.settings()["replay_folder"]["exists"] is True

    # Non-existent replay folder -> refused.
    r_bad = api.choose_replay_folder()
    assert r_bad["ok"] is False

    # No window -> clean failure, never crashes.
    api._app = None
    assert api.choose_backup_folder()["ok"] is False
    assert api.choose_replay_folder()["ok"] is False


@pytest.mark.parametrize("saved, on", [("", True), ("backup: false\n", False)], ids=["on-by-its-copies", "off"])
def test_a_new_backup_folder_leaves_the_backup_switch_as_it_was(tmp_path, monkeypatch, saved, on):
    """Intent (the owner's answer of 2026-12-24): after Windows is installed again the old copies turn backup on with no
    saved switch. A new, empty folder must not turn it off, and it turns no switch on."""
    chosen = tmp_path / "NAS"
    chosen.mkdir()
    window = SimpleNamespace(create_file_dialog=lambda kind, directory="": [str(chosen)])
    api, cfg, data_dir, _ = _make_api(tmp_path, monkeypatch, extra_cfg=saved, window=window)
    copy = tmp_path / "home" / "OneDrive" / "BackpostBackup" / "20261220-030000"
    copy.mkdir(parents=True)
    db.connect(copy / "backpost.db").close()
    assert api.settings()["form"]["backup"] is on
    assert api.choose_backup_folder()["ok"] is True
    form = api.settings()["form"]
    assert (Path(form["backup_dir"]), form["backup"]) == (chosen / "BackpostBackup", on)
    assert backup.enabled(config.load(cfg), data_dir) is on


def _drives(monkeypatch, free_gb: dict[str, float]):
    """Each drive's free space by its letter."""
    monkeypatch.setattr(shutil, "disk_usage",
                        lambda p: SimpleNamespace(free=free_gb[str(p).rstrip("\\").upper()] * 1024 ** 3))


@pytest.mark.parametrize("extra_cfg, role", [
    ('backup: true\nbackup_dir: "Z:/BackpostBackup"\n', "backup"),
    ('demos_dir: "Z:/Replays"\n', "replays"),
])
def test_low_disk_names_the_fullest_drive_and_what_is_on_it(tmp_path, monkeypatch, extra_cfg, role):
    api, _, _, _ = _make_api(tmp_path, monkeypatch, extra_cfg=extra_cfg)
    _drives(monkeypatch, {tmp_path.drive.upper(): 80, "Z:": 3})
    state = api.disk_state()
    assert (state["low"], state["drive"], state["role"], state["free_gb"]) == (True, "Z:", role, 3.0)


def test_low_disk_ignores_the_backup_drive_while_backup_is_off(tmp_path, monkeypatch):
    api, _, _, _ = _make_api(tmp_path, monkeypatch, extra_cfg='backup: false\nbackup_dir: "Z:/BackpostBackup"\n')
    _drives(monkeypatch, {tmp_path.drive.upper(): 80, "Z:": 3})
    state = api.disk_state()
    assert (state["low"], state["role"]) == (False, "data, replays")


def test_low_disk_never_waits_for_a_network_drive(tmp_path, monkeypatch):
    """An offline share answers after many seconds. The status poll reads the free space, so the page would stop."""
    api, _, _, _ = _make_api(tmp_path, monkeypatch,
                             extra_cfg="backup: true\nbackup_dir: '\\\\server\\share\\BackpostBackup'\n")
    logs: list[str] = []
    monkeypatch.setattr(api._sup, "_log", logs.append)
    clock = [1000.0]
    monkeypatch.setattr(app.time, "monotonic", lambda: clock[0])
    online, asked = threading.Event(), threading.Event()

    def usage(path):
        if str(path).startswith("\\\\server"):
            asked.set()
            assert online.wait(30)
            return SimpleNamespace(free=2 * 1024 ** 3)
        return SimpleNamespace(free=80 * 1024 ** 3)

    monkeypatch.setattr(shutil, "disk_usage", usage)
    assert api.disk_state()["role"] == "data, replays"
    assert asked.wait(30)
    online.set()
    for thread in threading.enumerate():
        if thread.name == "backpost-network-disk":
            thread.join(30)
    clock[0] += app.DISK_CHECK_S
    state = api.disk_state()
    assert (state["low"], state["drive"], state["role"]) == (True, "\\\\server\\share", "backup")
    # the diagnostics zip holds the log: the page names the share, the log does not (the owner's choice on folder names)
    assert logs[-1] == "app: low disk: 2.0 GB free on a network folder (below 10 GB)", logs


def test_download_folder_saves_reads_back_and_moves_no_replay(tmp_path, monkeypatch):
    api, cfg, _, docs = _make_api(tmp_path, monkeypatch)
    game = docs / paths.TAGAME_SUBDIR / paths.EPIC_DEMOS
    game.mkdir(parents=True)
    (game / "SAVED.replay").write_bytes(b"game")
    own = Path(config.load(cfg).data_dir) / "replays"

    def replays():
        api._replay_count_cache = None
        return api.replays_status()["count"]

    assert api.settings()["form"]["replay_download_folder"] == "game"
    assert paths.replay_watch_dirs(config.load(cfg), docs) == [game]

    assert api.save_settings({"replay_download_folder": "backpost"})["ok"] is True
    assert api.settings()["form"]["replay_download_folder"] == "backpost"
    assert paths.replay_watch_dirs(config.load(cfg), docs) == [game, own]
    own.mkdir(parents=True)
    (own / "DOWNLOADED.replay").write_bytes(b"own")
    assert replays() == 2

    refused = api.save_settings({"replay_download_folder": "cloud"})
    assert (refused["ok"], refused["field"]) == (False, "replay_download_folder")
    assert config.load(cfg).replay_download_folder == "backpost"

    assert api.save_settings({"replay_download_folder": "game"})["ok"] is True
    assert paths.replay_watch_dirs(config.load(cfg), docs) == [game, own], "earlier downloads stay read"
    assert replays() == 2
    assert [p.name for p in game.iterdir()] == ["SAVED.replay"] and [p.name for p in own.iterdir()] == ["DOWNLOADED.replay"]


def test_whats_new_takes_the_short_lines_of_the_right_version():
    md = (
        "# Changelog\n\n"
        "## [Unreleased]\n\n### In short\n- Next **thing**.\n\n### Added\n- A long row about the next thing.\n\n"
        "## [0.3.0] - 2026-12-23\n\n"
        "### In short\n- [Settings](https://example.com) has a **Display size** (`display_scale`).\n- Second line.\n\n"
        "### Fixed\n- A long row that stays out.\n\n"
        "## [0.2.7] - 2026-12-10\n\n### Added\n- An older release without short lines.\n"
    )
    short_030 = {"version": "0.3.0", "items": ["Settings has a Display size (display_scale).", "Second line."]}
    assert whats_new.parse_changelog(md, "0.3.0+abc1234") == short_030
    assert whats_new.parse_changelog(md, "0.3.1") == {"version": "0.3.1", "items": ["Next thing."]}
    assert whats_new.parse_changelog(md, "0.2.7") is None, "another version's lines never stand under this one"


def test_the_changelog_holds_a_short_whats_new_list(tmp_path):
    """The approved drawing shows a few one-line changes; a whole section can have more than 60 rows. A release moves
    the open part under the heading of its version and leaves [Unreleased] empty, so every part of the file counts."""
    log = Path(__file__).resolve().parents[1] / "CHANGELOG.md"
    sections = [s for s in log.read_text(encoding="utf-8").split("\n## [")[1:] if "\n### In short\n" in s]
    assert sections
    for section in sections:
        rows = section.split("\n### In short\n", 1)[1].split("\n\n", 1)[0].splitlines()
        assert 1 <= len(rows) <= 6 and all(row.startswith("- ") for row in rows), rows
        assert len(whats_new.for_build(section.split("]", 1)[0], log)["items"]) == len(rows), rows
    assert whats_new.for_build("0.3.0", tmp_path / "missing.md") is None


def test_the_release_build_writes_the_short_list(tmp_path):
    """The build runs as `python tools/build_release.py`: its import folder is tools, not the repository."""
    log = tmp_path / "CHANGELOG.md"
    log.write_text("## [0.3.0] - 2026-12-23\n\n### In short\n- Settings has a Display size.\n", encoding="utf-8")
    code = ("import sys, types; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import build_release as br; "
            "br.CHANGELOG = sys.argv[2]; "
            "br.subprocess = types.SimpleNamespace(run=lambda *a, **k: types.SimpleNamespace(stdout='abc1234')); "
            "br.write_build_info('0.3.0', Path(sys.argv[3]))")
    tools = Path(__file__).resolve().parents[1] / "tools"
    run = subprocess.run([sys.executable, "-I", "-c", code, str(tools), str(log), str(tmp_path)],
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == 0, run.stderr
    info = json.loads((tmp_path / "build_info.json").read_text(encoding="utf-8"))
    assert info["whats_new"] == {"version": "0.3.0", "items": ["Settings has a Display size."]}


def test_set_accounts_multi_select_preserves_saved_matches_and_rejects_invalid(tmp_path, monkeypatch):
    api, cfg, data_dir, _ = _make_api(tmp_path, monkeypatch)
    # Seed a real SQLite database with a saved game and prove set_accounts never deletes it.
    db_path = data_dir / "backpost.db"
    con = db.connect(db_path)
    try:
        con.execute(
            "INSERT INTO games (path, played_at, playlist_id, own_score, opp_score, won) "
            "VALUES ('old.replay', '2026-12-20T18:00:00', 11, 3, 1, 1)"
        )
        con.commit()
    finally:
        con.close()

    alt_hex = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    alt_id = f"Epic:{alt_hex}"
    main_id = "Epic:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    monkeypatch.setattr(
        epic,
        "account",
        lambda *a, **k: {"account_id": alt_hex, "display_name": "QuietComet"},
    )
    r0 = api.roster()
    assert r0["ok"] is True and r0["needs_account"] is False
    assert [p["id"] for p in r0["saved"]] == [main_id]
    assert {p["id"] for p in r0["players"]} >= {main_id, alt_id}

    # Wrong-account warning names saved account.
    warn_text = api._account_warning({"account_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"})
    assert warn_text == f"Matches are saved for {main_id}."

    # Tick both accounts and save.
    saved = api.set_accounts([main_id, alt_id])
    assert saved["ok"] is True
    assert config.load(cfg).player_ids == [main_id, alt_id]
    assert api._account_warning({"account_id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}) is None

    # Switch to alt only — saved matches in backpost.db stay untouched.
    switched = api.set_accounts([alt_id])
    assert switched["ok"] is True
    assert config.load(cfg).player_ids == [alt_id]
    ro = db.connect_readonly(db_path)
    try:
        assert ro.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1
    finally:
        ro.close()

    # Empty list and unknown account are refused.
    assert api.set_accounts([])["ok"] is False
    assert api.set_accounts(["Epic:cccccccccccccccccccccccccccccccc"])["ok"] is False
    assert config.load(cfg).player_ids == [alt_id]


def test_display_mode_warns_only_in_fullscreen_and_never_writes_ini(tmp_path):
    docs = tmp_path / "Documents"
    ini_dir = docs / paths.TAGAME_SUBDIR / "Config"
    ini_dir.mkdir(parents=True)
    ini = ini_dir / "TASystemSettings.ini"

    assert app_settings.check_display_mode(docs) is None

    ini.write_text("[SystemSettings]\nFullscreen=False\nBorderless=True\n", encoding="utf-8")
    assert app_settings.check_display_mode(docs) is None

    ini.write_text("[SystemSettings]\nFullscreen=False\nBorderless=False\n", encoding="utf-8")
    assert app_settings.check_display_mode(docs) is None

    ini.write_text("[SystemSettings]\nFullscreen=True\nBorderless=True\n", encoding="utf-8")
    assert app_settings.check_display_mode(docs) is None

    fs_bytes = b"[SystemSettings]\nFullscreen=True\nBorderless=False\n"
    ini.write_bytes(fs_bytes)
    mtime_before = ini.stat().st_mtime_ns
    check = app_settings.check_display_mode(docs)
    assert check is not None
    assert check.level == "warning"
    assert check.text == "Rocket League is in Fullscreen. The overlay cannot show. Borderless and Windowed show it."
    assert ini.read_bytes() == fs_bytes
    assert ini.stat().st_mtime_ns == mtime_before


def _stats_ini(docs: Path, rate: int, port) -> Path:
    ini = docs / paths.TAGAME_SUBDIR / app_settings.STATS_USER_INI
    ini.parent.mkdir(parents=True, exist_ok=True)
    ini.write_text(f"[{app_settings.STATS_SECTION}]\nPacketSendRate={rate}\nWebPort={port}\n", encoding="utf-8")
    return ini


def test_live_stats_on_another_tools_port_read_as_on_and_turn_on_keeps_that_port(tmp_path):
    docs, no_game = tmp_path / "Documents", (tmp_path / "no-manifests", [tmp_path / "no-root"])
    cfg = config.Config(player_ids=["Epic:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
    _stats_ini(docs, 10, 51234)
    assert app_settings.check_stats_api(cfg, docs, *no_game).level == "ok"

    ini = _stats_ini(docs, 0, 51234)
    off = app_settings.check_stats_api(cfg, docs, *no_game)
    assert (off.level, off.fix) == ("problem", "stats_api")
    assert stats_ini.enable(docs, port=cfg.stats_port, running=lambda: False)["ok"] is True
    values = app_settings.ini_text_values(ini.read_text(encoding="utf-8"), app_settings.STATS_SECTION)
    assert values == {"packetsendrate": "10", "webport": "51234"}

    ini = _stats_ini(docs, 0, "none")  # no port number: Turn on writes Backpost's
    assert stats_ini.enable(docs, port=cfg.stats_port, running=lambda: False)["ok"] is True
    assert app_settings.ini_text_values(ini.read_text(encoding="utf-8"), app_settings.STATS_SECTION)["webport"] == "49124"


def test_live_watcher_connects_to_the_port_in_the_games_file(tmp_path, monkeypatch):
    """Without this, Setup says "On" for another tool's port while the live watcher gets nothing."""
    from backpost import live, playback
    import websockets.sync.client as ws_client
    docs, dialed = tmp_path / "Documents", []
    monkeypatch.setattr(paths, "documents_dir", lambda: docs)
    monkeypatch.setattr(live.LiveClient, "start", lambda self: self)

    def refuse(url, **_):
        dialed.append(url)
        raise ConnectionRefusedError

    monkeypatch.setattr(ws_client, "connect", refuse)
    cfg = config.Config(player_ids=["Epic:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"], stats_port=50001)
    client = live.start(cfg, tmp_path / "live.db")
    client._session()
    _stats_ini(docs, 10, 51234)
    client._session()
    monkeypatch.setenv(playback.ENV, "1")
    client._session()
    assert dialed == ["ws://127.0.0.1:50001/", "ws://127.0.0.1:51234/", "ws://127.0.0.1:50001/"]


def test_setup_offers_dismiss_read_back_and_fail(tmp_path, monkeypatch):
    api, _, _, _ = _make_api(tmp_path, monkeypatch)
    assert api.settings()["setup_offers_dismissed"] == []

    r1 = api.dismiss_setup_offer("controller")
    assert r1["ok"] is True and r1["dismissed"] == ["controller"]
    assert api.settings()["setup_offers_dismissed"] == ["controller"]

    r2 = api.dismiss_setup_offer("backup")
    assert r2["ok"] is True and r2["dismissed"] == ["backup", "controller"]
    assert api.settings()["setup_offers_dismissed"] == ["backup", "controller"]

    bad = api.dismiss_setup_offer("unknown")
    assert bad["ok"] is False
    assert api.settings()["setup_offers_dismissed"] == ["backup", "controller"]


ME, OTHER = "Epic:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "Epic:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def _live_match(con, guid: str, ended_at: str, player: str, name: str, at: float):
    con.execute("INSERT INTO matches (match_guid, ended_at, mode, player_id) VALUES (?, ?, '2v2', ?)",
                (guid, ended_at, player))
    con.executemany("INSERT INTO live_scoreboard (match_key, received_at, player, player_name) VALUES (?, ?, ?, ?)",
                    [(guid, at, player, name), (guid, at, "Epic:cccccccccccccccccccccccccccccccc", "Mate")])


def test_the_saved_accounts_name_comes_from_its_newest_match_without_a_scan(tmp_path):
    """Home asks for this name every 5 seconds, and the live table holds a row for each score change of each match."""
    con = db.connect(tmp_path / "backpost.db")
    _live_match(con, "FF", "2026-12-01T18:00:00+00:00", ME, "OldName", 10.0)
    _live_match(con, "0A", "2026-12-20T18:00:00+00:00", ME, "NewName", 20.0)
    con.execute("INSERT INTO games (path, player_id, played_at, match_guid) VALUES ('a.replay', ?, '2026-12-19', 'BB')",
                (OTHER,))
    con.execute("INSERT INTO stat_values (match_key, player, player_name, stat_key, value, source, source_version, "
                "written_at) VALUES ('BB', ?, 'ReplayName', 'goals', 1.0, 'replay', '1', '2026-12-19')", (OTHER,))
    con.commit()
    assert roster.db_player_names(con, [ME, OTHER, "Epic:dddddddddddddddddddddddddddddddd"]) == {
        ME.lower(): "NewName", OTHER.lower(): "ReplayName"}
    steps = [row[3] for read in roster._NAME_READS for row in con.execute("EXPLAIN QUERY PLAN " + read, (ME,))]
    con.close()
    for table in ("live_scoreboard", "stat_values"):
        assert [step for step in steps if table in step and "match_key=? AND player=?" in step], steps
        assert not [step for step in steps if step.startswith("SCAN " + table)], steps


def test_the_wrong_account_line_reads_the_database_once(tmp_path, monkeypatch):
    api, _, data_dir, _ = _make_api(tmp_path, monkeypatch)
    con = db.connect(data_dir / "backpost.db")
    _live_match(con, "0A", "2026-12-20T18:00:00+00:00", ME, "MainPlayer", 20.0)
    con.commit()
    con.close()
    opened, real = [], roster.open_readonly
    monkeypatch.setattr(roster, "open_readonly", lambda path, **k: opened.append(path) or real(path, **k))
    signed = {"account_id": OTHER.split(":")[1], "display_name": "AltPlayer"}
    assert {api._account_warning(signed) for _ in range(5)} == {"Matches are saved for MainPlayer."}
    assert len(opened) == 1, opened
    monkeypatch.setattr(epic, "account", lambda *a, **k: signed)
    assert api.set_accounts([ME, OTHER])["ok"] is True
    assert [p["name"] for p in api.roster()["saved"]] == ["MainPlayer", "AltPlayer"], "changed accounts are read again"


def test_a_busy_database_still_shows_the_saved_account(tmp_path, monkeypatch):
    api, _, _, _ = _make_api(tmp_path, monkeypatch)

    def busy(con):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(roster, "live_players", busy)
    reply = api.roster()
    assert (reply["ok"], reply["needs_account"]) == (True, False)
    assert [p["id"] for p in reply["players"]] == [p["id"] for p in reply["saved"]] == [ME]


def test_downloads_land_in_backposts_own_folder(tmp_path, monkeypatch):
    """With "Save downloaded replays in" on Backpost's folder, the timed download of the watcher and Download now both
    write there, the watcher hands the files on, and the game's folder gets no file."""
    api, cfg_path, data_dir, docs = _make_api(tmp_path, monkeypatch, extra_cfg="replay_download_folder: backpost\n")
    monkeypatch.chdir(data_dir)
    game, own = docs / paths.TAGAME_SUBDIR / paths.EPIC_DEMOS, data_dir / "replays"
    game.mkdir(parents=True)
    listing, ready = [], []

    def published(guid):
        listing.append({"guid": guid, "replay_url": f"https://replays.example/{guid}", "start": 1_800_000_000,
                        "playlist": 11, "player_name": "me"})

    def no_network(*_a, **_k):
        raise AssertionError("the test must stay offline")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(epic, "session", lambda *a, **k: {"account_id": ME.split(":")[1], "access_token": "t",
                                                          "display_name": "me"})
    monkeypatch.setattr(epic, "signed_in", lambda *a, **k: True)
    monkeypatch.setattr(psynet, "version", lambda *a, **k: ("build", "fs"))
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: list(listing))
    monkeypatch.setattr(replay_fetch, "_get", fake_download(lambda url: b"REPLAY " + url.encode()))
    monkeypatch.setattr(opener, "_processes", lambda: [(4, 0, "system"), (812, 4, "explorer.exe")])
    monkeypatch.setattr(replay_fetch.ReplayFetcher, "start", lambda self: self)  # one_turn drives its clock
    for start in ("_start_live", "_start_epic_keepalive", "_start_repair"):
        monkeypatch.setattr(watcher, start, lambda *a, **k: None)
    monkeypatch.setattr(watcher.overlay, "start", lambda *a, **k: None)
    monkeypatch.setattr(watcher.launchlog, "start_read", lambda *a, **k: None)

    def one_turn(cfg, con, folder, watched, *_a, **_k):
        fetcher = watched.fetcher
        fetcher.tick(fetcher.clock())
        fetcher.tick(fetcher._next_timer + 1.0)
        for now in (0.0, 10.0, 20.0):
            ready.extend(watched.poll_once(now))
        raise KeyboardInterrupt

    monkeypatch.setattr(watcher, "_loop", one_turn)
    published("A" * 32)
    con = db.connect(data_dir / "backpost.db")
    try:
        with pytest.raises(KeyboardInterrupt):
            watcher.run(config.load(cfg_path), con, {}, folder=game)
    finally:
        con.close()
    assert ready == [own / f"{'A' * 32}.replay"], ready

    published("B" * 32)
    api._fetch_now()
    assert api.replays_status()["fetch_message"] == "Downloaded 1 new replay"
    assert sorted(p.stem for p in own.glob("*.replay")) == ["A" * 32, "B" * 32]
    assert list(game.iterdir()) == []


@pytest.mark.parametrize("unreadable", ["game", "own"])
def test_an_unreadable_replay_folder_does_not_stop_the_other(tmp_path, monkeypatch, unreadable):
    folders = {name: tmp_path / name for name in ("game", "own")}
    for name, folder in folders.items():
        folder.mkdir()
        (folder / f"{name}.replay").write_bytes(b"replay")
    watched = watcher.Watcher(folders["game"], set(), stable_seconds=0.0, extra_folders=(folders["own"],))
    scandir = os.scandir

    def refuse(path):
        if Path(path) == folders[unreadable]:
            raise PermissionError(13, "Access is denied", str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", refuse)
    ready = []
    for now in (0.0, 10.0, 20.0):
        try:
            ready += watched.poll_once(now)
        except PermissionError:  # A turn with no ready file reports the fault to the watch loop, which polls again
            continue
    (other,) = set(folders) - {unreadable}
    assert ready == [folders[other] / f"{other}.replay"], ready
