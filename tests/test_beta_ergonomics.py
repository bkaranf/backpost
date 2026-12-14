"""Fast unit tests for the beta ergonomics: non-OneDrive backup guard,
the Epic sign-in poll answer, open_issues, open_folder("logs"), and Updater.check_now / Api.check_updates."""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from backpost import app, backup, frozen, rl_launch, update_feed

REPO = Path(__file__).resolve().parent.parent


def _make_api(tmp_path, monkeypatch, *, extra_config: str = "", log_dir=None):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    cfg = tmp_path / "config.yaml"
    text = (REPO / "config.example.yaml").read_text(encoding="utf-8")
    if extra_config:
        text = text.rstrip("\n") + "\n" + extra_config.lstrip("\n")
    cfg.write_text(text, encoding="utf-8")
    sup = SimpleNamespace(log_dir=log_dir, _log=lambda line: None)
    api = app.Api(sup, tmp_path / "reports", cfg)
    api._checks_calls = 0
    api.run_checks = lambda *a, **k: setattr(api, "_checks_calls", api._checks_calls + 1)
    return api, cfg


# ---------------------------------------------------------------- non-OneDrive backup guard
def test_backup_on_refused_without_onedrive_when_no_custom_folder(tmp_path, monkeypatch):
    api, cfg = _make_api(tmp_path, monkeypatch)
    missing_onedrive = tmp_path / "no-onedrive" / "BackpostBackup"
    monkeypatch.setattr(backup, "default_dir", lambda: missing_onedrive)
    before = cfg.read_bytes()

    refused = api.save_settings({"backup": True})
    assert refused == {"ok": False, "field": "backup_dir", "message": app.BACKUP_ONEDRIVE_MISSING}
    assert cfg.read_bytes() == before

    # Turning backup on WITH an existing custom folder parent succeeds even without OneDrive.
    custom = tmp_path / "MyBackups"
    saved = api.save_settings({"backup": True, "backup_dir": str(custom)})
    assert saved["ok"] is True, saved

    # Clearing backup_dir back to default while backup stays on is refused without OneDrive.
    cleared = api.save_settings({"backup_dir": ""})
    assert cleared == {"ok": False, "field": "backup_dir", "message": app.BACKUP_ONEDRIVE_MISSING}

    # Turning backup off succeeds without OneDrive.
    turned_off = api.save_settings({"backup": False})
    assert turned_off["ok"] is True, turned_off


def test_unrelated_settings_save_not_blocked_when_onedrive_missing(tmp_path, monkeypatch):
    api, _ = _make_api(tmp_path, monkeypatch, extra_config="backup: true\n")
    missing_onedrive = tmp_path / "no-onedrive" / "BackpostBackup"
    monkeypatch.setattr(backup, "default_dir", lambda: missing_onedrive)

    # Unrelated change (overlay) must never be blocked by the OneDrive backup guard.
    saved = api.save_settings({"overlay": False})
    assert saved["ok"] is True, saved


def test_missing_custom_backup_parent_keeps_existing_error_message(tmp_path, monkeypatch):
    api, _ = _make_api(tmp_path, monkeypatch)
    gone = tmp_path / "missing-drive" / "Backups"
    refused = api.save_settings({"backup": True, "backup_dir": str(gone)})
    assert refused == {"ok": False, "field": "backup_dir", "message": app.BACKUP_DIR_MISSING}


# ---------------------------------------------------------------- Epic sign-in poll
def test_api_sign_in_poll_passes_the_epic_answer_through(tmp_path, monkeypatch):
    from backpost import epic

    api, _ = _make_api(tmp_path, monkeypatch)
    monkeypatch.setattr(epic, "poll_sign_in", lambda: {"status": "pending"})
    assert api.replays_sign_in_poll() == {"status": "pending"}

    monkeypatch.setattr(epic, "poll_sign_in", lambda: {"status": "done"})
    assert api.replays_sign_in_poll() == {"status": "done"}


# ---------------------------------------------------------------- open_issues & open_folder("logs")
def test_open_issues_respects_launch_disabled_and_opens_browser(tmp_path, monkeypatch):
    import webbrowser

    api, _ = _make_api(tmp_path, monkeypatch)
    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    expected_url = f"{update_feed.GITHUB_REPO}/issues/new/choose"

    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: True)
    assert api.open_issues() == {"ok": False, "url": expected_url}
    assert opened == []

    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)
    assert api.open_issues() == {"ok": True, "url": expected_url}
    assert opened == [expected_url]


def test_open_folder_logs_creates_when_allowed_and_skips_when_disabled(tmp_path, monkeypatch):
    logs_path = tmp_path / "custom-logs"
    api, _ = _make_api(tmp_path, monkeypatch, log_dir=logs_path)
    opened = []
    monkeypatch.setattr(app, "_open_path", opened.append)

    # Under launch_disabled: does not create the missing logs dir and does not open Explorer.
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: True)
    res_disabled = api.open_folder("logs")
    assert res_disabled == {"ok": False, "path": str(logs_path)}
    assert not logs_path.exists()
    assert opened == []

    # When launch is allowed: creates the logs dir and opens Explorer.
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)
    res_ok = api.open_folder("logs")
    assert res_ok == {"ok": True, "path": str(logs_path)}
    assert logs_path.is_dir()
    assert opened == [str(logs_path)]


def test_open_folder_logs_falls_back_to_logs_dir_helper(tmp_path, monkeypatch):
    api, _ = _make_api(tmp_path, monkeypatch, log_dir=None)
    fallback_logs = tmp_path / "fallback-logs"
    monkeypatch.setattr(app, "_logs_dir", lambda root: fallback_logs)
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)
    opened = []
    monkeypatch.setattr(app, "_open_path", opened.append)

    res = api.open_folder("logs")
    assert res == {"ok": True, "path": str(fallback_logs)}
    assert fallback_logs.is_dir()
    assert opened == [str(fallback_logs)]


# ---------------------------------------------------------------- Updater.check_now & Api.check_updates
def _fake_velopack(monkeypatch, *, info=None, error=None, on_check=None, on_download=None):
    mod = ModuleType("velopack")

    class _FakeManager:
        def __init__(self, source):
            self.source = source

        def check_for_updates(self):
            if on_check is not None:
                on_check()
            if error is not None:
                raise error
            return info

        def download_updates(self, got):
            if on_download is not None:
                on_download()

    mod.UpdateManager = _FakeManager
    mod.GithubSource = lambda url, prerelease=False: ("github", url, prerelease)
    monkeypatch.setitem(sys.modules, "velopack", mod)


def test_check_updates_dev_mode(tmp_path, monkeypatch):
    api, _ = _make_api(tmp_path, monkeypatch)
    monkeypatch.setattr(frozen, "is_frozen", lambda: False)

    # Works both before _updater is attached and with an Updater instance.
    assert api.check_updates() == {
        "ok": True,
        "state": "dev",
        "message": "Updates are off when running from source.",
    }
    api._updater = app.Updater(feed=tmp_path / "releases", log=lambda line: None)
    assert api.check_updates() == {
        "ok": True,
        "state": "dev",
        "message": "Updates are off when running from source.",
    }


def test_updater_check_now_states(tmp_path, monkeypatch):
    feed = tmp_path / "releases"
    feed.mkdir()
    monkeypatch.setattr(frozen, "is_frozen", lambda: True)
    api, _ = _make_api(tmp_path, monkeypatch)

    # up_to_date
    _fake_velopack(monkeypatch, info=None)
    u = app.Updater(feed=feed, env_feed=str(feed), log=lambda line: None)
    api._updater = u
    res = api.check_updates()
    assert res["ok"] is True and res["state"] == "up_to_date" and res["message"]

    # a found version downloads on its own thread; then ready (and a further call returns ready without re-checking)
    fake_info = SimpleNamespace(TargetFullRelease=SimpleNamespace(Version="1.2.3"))
    _fake_velopack(monkeypatch, info=fake_info)
    assert api.check_updates()["state"] == "downloading"
    u._download_thread.join(timeout=5.0)
    res_ready = api.check_updates()
    assert res_ready == {
        "ok": True,
        "state": "ready",
        "version": "1.2.3",
        "message": "Update 1.2.3 is ready. Restart to update.",
    }
    checks_after_ready = u.checks
    res_again = api.check_updates()
    assert res_again == res_ready
    assert u.checks == checks_after_ready

    # none (missing env_feed folder)
    u_none = app.Updater(feed=tmp_path / "missing", env_feed=str(tmp_path / "missing"), log=lambda line: None)
    res_none = u_none.check_now()
    assert res_none["ok"] is True and res_none["state"] == "none" and res_none["message"]

    # error (velopack raises)
    _fake_velopack(monkeypatch, error=RuntimeError("network down"))
    u_err = app.Updater(feed=feed, env_feed=str(feed), log=lambda line: None)
    api._updater = u_err
    res_err = u_err.check_now()
    assert res_err == {"ok": False, "state": "error", "message": app.UPDATE_CHECK_FAILED_TEXT}
    assert api.update_status()["check_error"] == app.UPDATE_CHECK_FAILED_TEXT


def test_updater_check_now_serializes_with_periodic_check(tmp_path, monkeypatch):
    feed = tmp_path / "releases"
    feed.mkdir()
    monkeypatch.setattr(frozen, "is_frozen", lambda: True)

    entered = threading.Event()
    release = threading.Event()
    overlap = []
    active = 0
    active_lock = threading.Lock()

    def on_check():
        nonlocal active
        with active_lock:
            active += 1
            if active > 1:
                overlap.append(True)
        entered.set()
        release.wait(timeout=5.0)
        with active_lock:
            active -= 1

    downloaded = threading.Event()
    fake_info = SimpleNamespace(TargetFullRelease=SimpleNamespace(Version="2.0.0"))
    _fake_velopack(monkeypatch, info=fake_info, on_check=on_check, on_download=lambda: downloaded.wait(timeout=5.0))
    u = app.Updater(feed=feed, env_feed=str(feed), log=lambda line: None)

    bg = threading.Thread(target=u.check)
    bg.start()
    try:
        assert entered.wait(timeout=5.0)

        manual_out = {}

        def run_manual():
            manual_out["res"] = u.check_now()

        fg = threading.Thread(target=run_manual)
        fg.start()
        release.set()
        fg.join(timeout=5.0)

        assert overlap == [], "periodic check() and manual check_now() overlapped"
        assert manual_out["res"]["state"] == "downloading" and manual_out["res"]["version"] == "2.0.0"
        assert u.checks == 1, "manual check_now() should see the download of the periodic check"
    finally:
        release.set()
        downloaded.set()
        bg.join(timeout=5.0)
    assert u.ready() and u.check_now()["state"] == "ready" and u.checks == 1


def _slow_download(monkeypatch, tmp_path, version="2.0.0"):
    """An Updater whose download waits on the returned event (a slow link or a full package)."""
    feed = tmp_path / "releases"
    feed.mkdir()
    monkeypatch.setattr(frozen, "is_frozen", lambda: True)
    started, done = threading.Event(), threading.Event()

    def download():
        started.set()
        done.wait(timeout=10.0)

    _fake_velopack(monkeypatch, info=SimpleNamespace(TargetFullRelease=SimpleNamespace(Version=version)),
                   on_download=download)
    return app.Updater(feed=feed, env_feed=str(feed), log=lambda line: None), started, done


def _answer_within(call, seconds=2.0):
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("res", call()), daemon=True)
    t.start()
    t.join(timeout=seconds)
    return out.get("res")


def test_a_found_update_answers_downloading_while_its_download_runs(tmp_path, monkeypatch):
    u, started, done = _slow_download(monkeypatch, tmp_path)
    try:
        res = _answer_within(u.check_now)
        assert res == {"ok": True, "state": "downloading", "version": "2.0.0",
                       "message": "Version 2.0.0 is downloading. The bar shows when it is ready."}
        assert started.wait(timeout=5.0) and not u.ready()
        # A second click during the download answers at once with the same state, and checks nothing again
        assert _answer_within(u.check_now) == res and u.checks == 1
    finally:
        done.set()
    u._download_thread.join(timeout=5.0)
    assert u.ready() and u.version == "2.0.0" and u.downloading is None
    assert u.check_now()["state"] == "ready"


def test_a_click_while_the_start_check_downloads_answers_at_once(tmp_path, monkeypatch):
    u, started, done = _slow_download(monkeypatch, tmp_path)
    bg = threading.Thread(target=u.check)  # the start check, on the update thread
    bg.start()
    try:
        assert started.wait(timeout=5.0)
        assert _answer_within(u.check_now)["state"] == "downloading" and u.checks == 1
    finally:
        done.set()
        bg.join(timeout=5.0)
    assert u.ready() and u.check_now()["state"] == "ready"


def test_a_failed_download_ends_the_downloading_state(tmp_path, monkeypatch):
    feed = tmp_path / "releases"
    feed.mkdir()
    monkeypatch.setattr(frozen, "is_frozen", lambda: True)

    def broken():
        raise OSError("connection reset")
    _fake_velopack(monkeypatch, info=SimpleNamespace(TargetFullRelease=SimpleNamespace(Version="2.0.0")),
                   on_download=broken)
    lines = []
    u = app.Updater(feed=feed, env_feed=str(feed), log=lines.append)
    api = app.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    api._updater = u
    assert api.update_status()["check_error"] is None
    u.check()
    assert not u.ready() and u.downloading is None and u.version is None
    assert lines[-1] == "app: update check failed: OSError: connection reset"
    # The page's "downloading" note becomes this sentence (update_status), not "downloading" forever
    assert api.update_status()["check_error"] == app.UPDATE_CHECK_FAILED_TEXT

    class _NotAnException(BaseException):  # a native binding may raise past `except Exception`
        pass

    def torn():
        raise _NotAnException()
    _fake_velopack(monkeypatch, info=SimpleNamespace(TargetFullRelease=SimpleNamespace(Version="2.0.0")),
                   on_download=torn)
    with pytest.raises(_NotAnException):
        u.check()
    assert not u.ready() and u.downloading is None, "a later click must not read 'downloading' forever"
    assert api.update_status()["check_error"] == app.UPDATE_CHECK_FAILED_TEXT

    # The next check starts with no failure; its download ends ready
    _fake_velopack(monkeypatch, info=SimpleNamespace(TargetFullRelease=SimpleNamespace(Version="2.0.0")))
    assert u.check_now()["state"] == "downloading"
    u._download_thread.join(timeout=5.0)
    assert u.ready() and api.update_status()["check_error"] is None
