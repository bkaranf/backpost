"""Choosing another folder for downloaded replays (replay_download_dir).

Owner intent: players can save downloaded replays in any folder they choose, while replay_download_folder keeps its
two values ("game", "backpost") for compatibility with older builds, the game's folder stays the default, the backup
write test guards folder choices, a gone folder shows in Settings with no replay lost, and diagnostics hides the path.
"""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, app_settings, backup, brand, config, config_redact, db, epic, focus, opener, paths, psynet
from backpost import replay_count, replay_fetch, watcher
from helpers_watcher_replay_fetch import fake_download

ME = "Epic:" + "a" * 32


class _Dialog:
    def __init__(self):
        self.picks: list[Path | None] = []
        self.opened_at: list[Path] = []

    def create_file_dialog(self, kind, directory=""):
        self.opened_at.append(Path(directory))
        pick = self.picks.pop(0)
        return [str(pick)] if pick else []


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    docs = home / "Documents"
    data = tmp_path / "data"
    (data / "reports").mkdir(parents=True)
    (data / "logs").mkdir(parents=True)
    game = docs / paths.TAGAME_SUBDIR / paths.EPIC_DEMOS
    game.mkdir(parents=True)
    for key in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("BACKPOST_DATA_ROOT", str(data))
    cfg_path = data / "config.yaml"
    cfg_path.write_text(f"player_ids: [{ME}]\ndata_dir: {data}\n", encoding="utf-8")
    db.connect(data / brand.DB_NAME).close()
    logs: list[str] = []
    sup = SimpleNamespace(log_dir=data / "logs", _log=logs.append, status=lambda: SimpleNamespace(state="running"))
    dialog = _Dialog()
    api = app.Api(sup, data / "reports", cfg_path, check_env=lambda: {"documents": docs})
    api._app = SimpleNamespace(window=dialog)
    monkeypatch.setattr(api, "run_checks", lambda *a, **k: None)
    return SimpleNamespace(home=home, docs=docs, data=data, game=game, cfg_path=cfg_path, api=api,
                           dialog=dialog, logs=logs)


def test_default_stays_game_and_replay_download_folder_keeps_two_values(env):
    cfg = config.load(env.cfg_path)
    assert cfg.replay_download_folder == "game"
    assert cfg.replay_download_dir is None
    assert env.api.settings()["form"]["replay_download_folder"] == "game"
    assert env.api.settings()["form"]["replay_download_dir"] == ""
    assert env.api.settings()["replay_download_info"] is None
    assert paths.replay_download_target(cfg, env.docs) == env.game

    bad = env.api.save_settings({"replay_download_folder": "custom"})
    assert (bad["ok"], bad["field"]) == (False, "replay_download_folder")
    env.cfg_path.write_text("player_ids: []\nreplay_download_folder: custom\n", encoding="utf-8")
    with pytest.raises(config.ConfigError, match="replay_download_folder must be game or backpost"):
        config.load(env.cfg_path)


def test_choose_another_folder_saves_replay_download_dir_and_clears_on_switch_back(env):
    custom = env.home / "MyReplays"
    custom.mkdir()
    second = env.home / "MoreReplays"
    second.mkdir()

    # Start on backpost to verify switching backpost -> custom -> backpost still clears replay_download_dir
    assert env.api.save_settings({"replay_download_folder": "backpost"})["ok"] is True

    env.dialog.picks = [None]
    assert env.api.choose_replay_download_folder() == {"ok": True, "message": "", "changed": False}
    assert config.load(env.cfg_path).replay_download_dir is None

    env.dialog.picks = [custom, second]
    r1 = env.api.choose_replay_download_folder()
    assert r1["ok"] is True and r1["changed"] is True and r1["path"] == str(custom)
    cfg = config.load(env.cfg_path)
    assert cfg.replay_download_dir == str(custom)
    assert cfg.replay_download_folder == "backpost"  # stays one of the two compatible values
    info = env.api.settings()["replay_download_info"]
    assert info == {"path": str(custom), "exists": True}
    assert not any(p.name.startswith(".backpost-write-test-") for p in custom.iterdir())

    r2 = env.api.choose_replay_download_folder()
    assert r2["ok"] is True and r2["path"] == str(second)
    assert env.dialog.opened_at[-1] == custom

    # Switching back to Backpost folder (even though replay_download_folder is already "backpost") clears replay_download_dir
    back = env.api.save_settings({"replay_download_folder": "backpost"})
    assert back["ok"] is True and back["message"] != "No changes."
    cfg = config.load(env.cfg_path)
    assert cfg.replay_download_dir is None and cfg.replay_download_folder == "backpost"
    assert env.api.settings()["replay_download_info"] is None

    # Switching from custom to Game's folder clears replay_download_dir and moves no replay
    (second / "STAY.replay").write_bytes(b"kept")
    assert env.api.save_settings({"replay_download_dir": str(second)})["ok"] is True
    assert env.api.save_settings({"replay_download_folder": "game"})["ok"] is True
    assert config.load(env.cfg_path).replay_download_dir is None
    assert (second / "STAY.replay").is_file() and not (env.game / "STAY.replay").exists()


@pytest.mark.parametrize("kind", ["reports", "reports-child", "program", "locked"])
def test_write_test_refuses_owned_and_locked_folders_and_keeps_earlier_choice(env, monkeypatch, kind):
    keep = env.home / "GoodReplays"
    keep.mkdir()
    assert env.api.save_settings({"replay_download_dir": str(keep)})["ok"] is True

    program = env.data.parent / "BackpostApp" / "current"
    program.mkdir(parents=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(program / "Backpost.exe"))
    reports_child = env.data / "reports" / "sheets"
    reports_child.mkdir()
    locked = env.home / "LockedFolder"
    locked.mkdir()

    if kind == "locked":
        orig = Path.write_bytes

        def refuse(self, data):
            if self.name.startswith(".backpost-write-test-"):
                raise PermissionError(13, "Access is denied", str(self))
            return orig(self, data)

        monkeypatch.setattr(Path, "write_bytes", refuse)

    picked = {"reports": env.data / "reports", "reports-child": reports_child,
              "program": program, "locked": locked}[kind]
    env.dialog.picks = [picked]
    reply = env.api.choose_replay_download_folder()
    assert reply["ok"] is False and reply["changed"] is False and reply["field"] == "replay_download_folder"
    want = backup.FOLDER_REFUSED if kind == "locked" else backup.FOLDER_OWN
    assert reply["message"] == want
    assert config.load(env.cfg_path).replay_download_dir == str(keep)
    assert not any(p.name.startswith(".backpost-write-test-") for p in picked.iterdir())


def test_downloads_land_in_custom_folder_and_watcher_reads_them(env, monkeypatch):
    monkeypatch.chdir(env.data)
    custom = env.home / "ChosenReplays"
    custom.mkdir()
    assert env.api.save_settings({"replay_download_dir": str(custom)})["ok"] is True
    cfg = config.load(env.cfg_path)
    assert paths.replay_download_target(cfg, env.docs) == custom
    assert paths.replay_watch_dirs(cfg, env.docs) == [env.game, env.data / "replays", custom]

    listing, ready = [], []

    def published(guid):
        listing.append({"guid": guid, "replay_url": f"https://replays.example/{guid}", "start": 1_800_000_000,
                        "playlist": 11, "player_name": "me"})

    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("offline")))
    monkeypatch.setattr(epic, "session", lambda *a, **k: {"account_id": ME.split(":")[1], "access_token": "t",
                                                          "display_name": "me"})
    monkeypatch.setattr(epic, "signed_in", lambda *a, **k: True)
    monkeypatch.setattr(psynet, "version", lambda *a, **k: ("build", "fs"))
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: list(listing))
    monkeypatch.setattr(replay_fetch, "_get", fake_download(lambda url: b"REPLAY " + url.encode()))
    monkeypatch.setattr(opener, "_processes", lambda: [(4, 0, "system"), (812, 4, "explorer.exe")])
    monkeypatch.setattr(replay_fetch.ReplayFetcher, "start", lambda self: self)
    for start in ("_start_live", "_start_epic_keepalive", "_start_repair"):
        monkeypatch.setattr(watcher, start, lambda *a, **k: None)
    monkeypatch.setattr(watcher.overlay, "start", lambda *a, **k: None)
    monkeypatch.setattr(watcher.launchlog, "start_read", lambda *a, **k: None)

    def one_turn(c, con, folder, watched, *_a, **_k):
        assert watched.fetcher_tracks_folder is False
        fetcher = watched.fetcher
        fetcher.tick(fetcher.clock())
        fetcher.tick(fetcher._next_timer + 1.0)
        for now in (0.0, 10.0, 20.0):
            ready.extend(watched.poll_once(now))
        raise KeyboardInterrupt

    monkeypatch.setattr(watcher, "_loop", one_turn)
    guid_a, guid_b = "A" * 32, "B" * 32
    published(guid_a)
    con = db.connect(env.data / brand.DB_NAME)
    try:
        with pytest.raises(KeyboardInterrupt):
            watcher.run(config.load(env.cfg_path), con, {}, folder=env.game)
    finally:
        con.close()

    assert (custom / f"{guid_a}.replay").is_file()
    assert not (env.game / f"{guid_a}.replay").exists()
    assert [p.name for p in ready] == [f"{guid_a}.replay"]

    # Manual Download now also writes to replay_download_dir and counts replays there
    published(guid_b)
    env.api._fetch_now()
    assert (custom / f"{guid_b}.replay").is_file()
    assert not (env.game / f"{guid_b}.replay").exists()
    env.api._replay_count_cache = None
    assert env.api.replays_status()["count"] == 2


def test_gone_folder_falls_back_to_own_folder_for_over_20_matches_and_resumes_when_back(env, monkeypatch):
    custom = env.home / "RemovableReplays"
    custom.mkdir()
    own = env.data / "replays"
    assert env.api.save_settings({"replay_download_dir": str(custom)})["ok"] is True
    custom.rmdir()

    # Settings reports the chosen folder is gone
    assert env.api.settings()["replay_download_info"] == {"path": str(custom), "exists": False}

    listing: list[dict] = []

    def batch(start_idx: int, count: int) -> list[str]:
        guids = [f"{i:032x}" for i in range(start_idx, start_idx + count)]
        listing[:] = [{"guid": g, "replay_url": f"https://replays.example/{g}", "start": 1_800_000_000 + i,
                       "playlist": 11, "player_name": "me"} for i, g in enumerate(guids, start=start_idx)]
        return guids

    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("offline")))
    monkeypatch.setattr(epic, "session", lambda *a, **k: {"account_id": ME.split(":")[1], "access_token": "t",
                                                          "display_name": "me"})
    monkeypatch.setattr(epic, "signed_in", lambda *a, **k: True)
    monkeypatch.setattr(psynet, "version", lambda *a, **k: ("build", "fs"))
    monkeypatch.setattr(psynet, "match_history", lambda *a, **k: list(listing))
    monkeypatch.setattr(replay_fetch, "_get", fake_download(lambda url: b"REPLAY " + url.encode()))
    monkeypatch.setattr(opener, "_processes", lambda: [(4, 0, "system")])

    cfg = config.load(env.cfg_path)
    fetcher = replay_fetch.ReplayFetcher(cfg, custom, env.data / brand.DB_NAME, log=lambda *_: None)

    # 25 matches across two batches (> PsyNet's 20-match history) while custom is gone all save to Backpost's folder
    first_15 = batch(1, 15)
    assert fetcher.fetch_now() == 15
    next_10 = batch(16, 10)
    env.api._fetch_now()
    assert not custom.exists()
    for guid in (*first_15, *next_10):
        assert (own / f"{guid}.replay").is_file()
    assert own in paths.replay_watch_dirs(cfg, env.docs)

    # When the chosen folder returns, Settings clears the warning and new downloads go there; earlier files stay put
    custom.mkdir()
    assert env.api.settings()["replay_download_info"] == {"path": str(custom), "exists": True}
    after_return = batch(26, 1)[0]
    assert fetcher.fetch_now() == 1
    assert (custom / f"{after_return}.replay").is_file()
    assert not (own / f"{after_return}.replay").exists()
    assert len(list(own.glob("*.replay"))) == 25


def test_unreachable_folder_error_does_not_stop_reading_game_folder_or_dialog(env, monkeypatch):
    parent = env.home / "LockedShare"
    bad = parent / "Replays"
    bad.mkdir(parents=True)
    assert env.api.save_settings({"replay_download_dir": str(bad)})["ok"] is True
    (env.game / "GAME1.replay").write_bytes(b"game-replay")

    # Real Windows NTFS deny ACL on the parent (RD,X,RA keeps READ_CONTROL/WRITE_DAC so cleanup always succeeds)
    user = os.environ["USERNAME"]
    subprocess.run(["icacls", str(parent), "/deny", f"{user}:(OI)(CI)(RD,X,RA)"], check=True, capture_output=True)
    try:
        with pytest.raises(PermissionError):
            bad.stat()

        # Watcher keeps reading the game's folder when the real Windows folder raises PermissionError
        w = watcher.Watcher(env.game, set(), stable_seconds=0.0, first_sight_age=0.0, extra_folders=[bad])
        ready = []
        for now in (0.0, 5.0):
            ready.extend(w.poll_once(now))
        assert [p.name for p in ready] == ["GAME1.replay"]

        # scan_replays and Api.settings survive the real Windows error without crashing
        count, chk = app_settings.scan_replays(env.game, extra_folders=[bad])
        assert count == 1 and chk.level == "ok"
        assert env.api.settings()["replay_download_info"] == {"path": str(bad), "exists": False}

        # Folder dialog falls back cleanly when the chosen folder is refused by Windows
        env.dialog.picks = [None]
        assert env.api.choose_replay_download_folder() == {"ok": True, "message": "", "changed": False}
    finally:
        subprocess.run(["icacls", str(parent), "/remove:d", user], check=True, capture_output=True)

    # Even if is_dir() succeeds and scandir() raises PermissionError on the extra folder, game's folder still reads
    (env.game / "GAME2.replay").write_bytes(b"game-replay-2")
    orig_scandir = os.scandir

    def fail_scandir(path="."):
        if Path(path) == bad:
            raise PermissionError(13, "Access is denied", str(path))
        return orig_scandir(path)

    monkeypatch.setattr(os, "scandir", fail_scandir)
    w2 = watcher.Watcher(env.game, set(), stable_seconds=0.0, first_sight_age=0.0, extra_folders=[bad])
    ready2 = []
    for now in (0.0, 5.0):
        ready2.extend(w2.poll_once(now))
    assert sorted(p.name for p in ready2) == ["GAME1.replay", "GAME2.replay"]


def test_away_share_does_not_hold_watcher_passes_or_replay_count(env, monkeypatch):
    away = env.home / "OfflineShare" / "Replays"
    away.mkdir(parents=True)
    assert env.api.save_settings({"replay_download_dir": str(away)})["ok"] is True
    (env.game / "LOCAL1.replay").write_bytes(b"local-replay")

    release = threading.Event()
    probed = []
    orig_stat = Path.stat

    def slow_stat(self, *args, **kwargs):
        if self == away:
            probed.append(1)
            release.wait(timeout=5.0)
            raise FileNotFoundError(str(self))
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(paths, "DIR_ANSWER_S", 0.05)
    monkeypatch.setattr(Path, "stat", slow_stat)
    try:
        w = watcher.Watcher(env.game, set(), stable_seconds=0.0, first_sight_age=0.0, extra_folders=[away])
        t0 = time.monotonic()
        r1 = w.poll_once(0.0)
        first_s = time.monotonic() - t0
        t1 = time.monotonic()
        r2 = w.poll_once(5.0)
        second_s = time.monotonic() - t1

        assert [p.name for p in (*r1, *r2)] == ["LOCAL1.replay"]
        assert first_s < 1.0, f"first poll waited too long: {first_s:.2f}s"
        assert second_s < 0.05, f"second poll waited on an in-flight probe: {second_s:.3f}s"
        assert len(probed) == 1, "in-flight probe must not spawn a second thread"

        # replay_count._here (with a real waiting match) and focus.unprocessed also skip the in-flight away share
        orig_scandir = os.scandir
        orig_is_file = Path.is_file

        def slow_scandir(path="."):
            if Path(path) == away:
                release.wait(timeout=5.0)
                raise OSError(64, "network name no longer available", str(path))
            return orig_scandir(path)

        def slow_is_file(self):
            if self.parent == away:
                release.wait(timeout=5.0)
                return False
            return orig_is_file(self)

        monkeypatch.setattr(os, "scandir", slow_scandir)
        monkeypatch.setattr(Path, "is_file", slow_is_file)
        waiting_guid = "A" * 32
        (env.game / f"{waiting_guid}.replay").write_bytes(b"waiting-local-replay")
        con = db.connect(env.data / brand.DB_NAME)
        try:
            t2 = time.monotonic()
            found = replay_count._here(con, [replay_count._Place(waiting_guid, 0.0, True)], [away, env.game])
            assert time.monotonic() - t2 < 0.05
            assert found == {waiting_guid}

            t3 = time.monotonic()
            pending = focus.unprocessed(con, [str(away / "UNREAD.replay"), str(env.game / "LOCAL1.replay")])
            assert time.monotonic() - t3 < 0.05
            assert pending == [str(env.game / "LOCAL1.replay")]
        finally:
            con.close()
    finally:
        release.set()


def test_dir_exists_concurrent_callers_share_running_probe_and_both_succeed(env, monkeypatch):
    chosen = env.home / "HealthyReplays"
    chosen.mkdir()
    assert env.api.save_settings({"replay_download_dir": str(chosen)})["ok"] is True

    orig_stat = Path.stat
    probed = []

    def slow_healthy_stat(self, *args, **kwargs):
        if self == chosen:
            probed.append(1)
            time.sleep(0.05)
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", slow_healthy_stat)
    barrier = threading.Barrier(2)
    results: list[bool] = []

    def ask():
        barrier.wait()
        results.append(paths.dir_exists(chosen))

    threads = [threading.Thread(target=ask), threading.Thread(target=ask)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert results == [True, True]
    assert len(probed) == 1


def test_refused_chosen_folder_unread_and_arrived_find_fallback_replay(env):
    parent = env.home / "RefusedChosen"
    bad = parent / "Replays"
    bad.mkdir(parents=True)
    own = env.data / "replays"
    own.mkdir(parents=True)
    assert env.api.save_settings({"replay_download_dir": str(bad)})["ok"] is True

    guid = "F" * 32
    saved = own / f"{guid}.replay"
    saved.write_bytes(b"REPLAY-FALLBACK")

    cfg = config.load(env.cfg_path)
    user = os.environ["USERNAME"]
    subprocess.run(["icacls", str(parent), "/deny", f"{user}:(OI)(CI)(RD,X,RA)"], check=True, capture_output=True)
    try:
        con = db.connect(env.data / brand.DB_NAME)
        try:
            fetcher = replay_fetch.ReplayFetcher(cfg, bad, con, log=lambda *_: None)
            assert fetcher._on_disk(guid) == saved
            assert fetcher._unread(con, {guid}) == {guid}
            assert fetcher.arrived(guid) is True
        finally:
            con.close()
    finally:
        subprocess.run(["icacls", str(parent), "/remove:d", user], check=True, capture_output=True)


def test_switch_away_still_reads_unread_replays_from_earlier_folder(env, monkeypatch):
    monkeypatch.chdir(env.data)
    earlier = env.home / "EarlierReplays"
    earlier.mkdir()
    assert env.api.save_settings({"replay_download_dir": str(earlier)})["ok"] is True

    unread_guid = "D" * 32
    retry_guid = "E" * 32
    unread_file = earlier / f"{unread_guid}.replay"
    retry_file = earlier / f"{retry_guid}.replay"
    unread_file.write_bytes(b"unread-replay")
    retry_file.write_bytes(b"retry-replay")

    con = db.connect(env.data / brand.DB_NAME)
    try:
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, '2026-12-24T00:00:00+00:00', ?)",
                    (unread_guid, str(unread_file)))
        con.execute("INSERT INTO fetched_replays (guid, fetched_at, path) VALUES (?, '2026-12-24T00:00:00+00:00', ?)",
                    (retry_guid, str(retry_file)))
        db.mark_replay(con, str(retry_file), "skipped", watcher.ACCOUNT_SKIP_REASON)
        con.commit()
    finally:
        con.close()

    # Switch back to Game's folder (clears replay_download_dir)
    assert env.api.save_settings({"replay_download_folder": "game"})["ok"] is True
    assert config.load(env.cfg_path).replay_download_dir is None

    for start in ("_start_live", "_start_epic_keepalive", "_start_repair", "_start_replay_fetch"):
        monkeypatch.setattr(watcher, start, lambda *a, **k: None)
    monkeypatch.setattr(watcher.overlay, "start", lambda *a, **k: None)
    monkeypatch.setattr(watcher.launchlog, "start_read", lambda *a, **k: None)

    ready = []

    def one_turn(c, con_in, folder, watched, *_a, **_k):
        for now in (0.0, 10.0, 20.0):
            ready.extend(watched.poll_once(now))
        raise KeyboardInterrupt

    monkeypatch.setattr(watcher, "_loop", one_turn)
    con = db.connect(env.data / brand.DB_NAME)
    try:
        with pytest.raises(KeyboardInterrupt):
            watcher.run(config.load(env.cfg_path), con, {}, folder=env.game)
    finally:
        con.close()

    assert sorted(p.name for p in ready) == [f"{unread_guid}.replay", f"{retry_guid}.replay"]


def test_diagnostics_zip_hides_replay_download_dir_and_broken_yaml_warns(env, monkeypatch):
    secret_dir = "Q:\\SecretTeamVault\\RLReplays"
    env.cfg_path.write_text(
        f"player_ids: [{ME}]\ndata_dir: {env.data}\nreplay_download_dir: '{secret_dir}'\n",
        encoding="utf-8",
    )
    (env.data / "logs" / "engine-20261224.txt").write_text(
        f"replays: saved to {secret_dir}\\match.replay\n", encoding="utf-8"
    )
    monkeypatch.setattr(app, "_check_env", lambda: {
        "documents": env.docs, "manifests_dir": env.home / "m", "default_roots": (), "installs_file": None,
    })
    monkeypatch.setattr(env.api, "checks", lambda: {"items": [
        {"label": "Replay folder", "level": "ok", "text": "ok", "title": secret_dir}
    ]})
    out_dir = env.home / "Downloads"
    out_dir.mkdir(parents=True)
    res = env.api._copy_diagnostics(dest=out_dir, copy=lambda p: None)
    assert res["ok"] is True
    with zipfile.ZipFile(res["path"]) as zf:
        members = {name: zf.read(name).decode("utf-8") for name in zf.namelist()}
    assert "replay_download_dir: '<path>'" in members["config.yaml"] or "replay_download_dir: <path>" in members["config.yaml"]
    for name, text in members.items():
        assert "SecretTeamVault" not in text, f"leaked in {name}: {text}"
        assert "RLReplays" not in text, f"leaked in {name}: {text}"

    # Broken YAML naming replay_download_dir hides the path and sets replay_folder=True
    broken = env.data / "broken.yaml"
    broken.write_text(f"replay_download_dir: '{secret_dir}'\noverlay: [\n", encoding="utf-8")
    facts = config_redact.read(broken)
    assert facts.valid is False
    assert facts.replay_folder is True
    assert "SecretTeamVault" not in facts.text and config_redact.HIDDEN in facts.text
