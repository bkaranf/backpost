"""Replay download off/on/expired states and sessions without an Epic sign-in."""
from __future__ import annotations

import datetime
import socket
import threading
import time
import urllib.request
from types import SimpleNamespace

from backpost import (
    app, app_settings, app_signal, brand, config, db, epic, focus, journal, psynet, rank_benchmarks, replay_fetch,
    timeutil, watcher,
)


def _make_cfg(tmp_path):
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        'player_ids: ["Epic:me"]\nplaylists: [11, 13]\n'
        f"data_dir: '{tmp_path / 'data'}'\n"
        f"backup_dir: '{tmp_path / 'backup'}'\n",
        encoding="utf-8",
    )
    return cfg_path, config.load(cfg_path)


def test_session_opens_closes_and_works_without_sign_in_or_network(tmp_path, monkeypatch):
    """With no Epic sign-in: watcher starts, a session record opens and closes, Session page and Journal's open
    session work, no network call to Epic or PsyNet is made, and no rank/MMR readings are written."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    assert epic.tokens_path().is_relative_to(tmp_path)

    network_calls = []

    def forbid_network(*a, **k):
        network_calls.append((a, k))
        raise AssertionError(f"unexpected network call while signed out: {a!r}")

    monkeypatch.setattr(socket, "create_connection", forbid_network)
    monkeypatch.setattr(urllib.request, "urlopen", forbid_network)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", forbid_network)
    monkeypatch.setattr(epic, "_post", forbid_network)
    monkeypatch.setattr(epic, "_egs_http", forbid_network)
    monkeypatch.setattr(psynet, "match_history", forbid_network)
    monkeypatch.setattr(psynet, "rlapi_build", forbid_network)
    monkeypatch.setattr(replay_fetch, "CLOSING", set())

    cfg_path, cfg = _make_cfg(tmp_path)
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    con = db.connect(tmp_path / brand.DB_NAME)

    # Watcher starts cleanly with no sign-in and makes no network call
    rl = [False]
    monkeypatch.setattr("backpost.opener.rl_running", lambda: rl[0])
    monkeypatch.setattr("backpost.opener.rl_running_strict", lambda: rl[0], raising=False)
    monkeypatch.setattr(app_signal, "signal_session", lambda *a, **k: True, raising=False)

    started = watcher._start_replay_fetch(cfg, con, demos, None)
    try:
        assert isinstance(started, replay_fetch.ReplayFetcher)
        assert started.thread is not None and started.thread.is_alive()
    finally:
        if started is not None:
            started.stop()
            started.thread.join(5.0)

    # KeepAlive tick also makes zero network calls when signed out
    assert epic.KeepAlive().tick() == "none"

    # Drive a full play session with injected clock: open -> match -> close -> ready
    engine_start = focus.stored_local("2026-11-20T18:00:00-05:00").timestamp()
    fclock = [0.0]

    class FakeDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.datetime.fromtimestamp(engine_start + fclock[0], tz)

    monkeypatch.setattr(replay_fetch, "datetime", FakeDateTime)
    monkeypatch.setattr(
        timeutil, "now_iso",
        lambda: FakeDateTime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        raising=False,
    )

    lines = []
    fetcher = replay_fetch.ReplayFetcher(cfg, demos, con, log=lines.append, clock=lambda: fclock[0])
    fetcher.in_match = lambda: False
    fetcher.rl_running = lambda: rl[0]
    fetcher.rl_started = lambda: engine_start - 5.0

    def advance_clock(until):
        while fclock[0] < until:
            fclock[0] += 1.0
            fetcher.tick(fclock[0])

    # RL starts: session record opens and Journal sees the open session
    rl[0] = True
    advance_clock(2.0)
    rows = con.execute("SELECT id, ended_at, state FROM rl_sessions ORDER BY id").fetchall()
    assert len(rows) == 1 and rows[0][1] is None and rows[0][2] == "playing", rows
    sid = rows[0][0]
    assert journal.current_session(con) == journal.session_key(sid)

    # Record a live match during the session
    advance_clock(300.0)
    ended_local = datetime.datetime.fromtimestamp(engine_start + fclock[0]).strftime("%Y-%m-%d %H:%M:%S")
    db.insert_match(con, "0000000000000000000000000000ABCD", ended_local, "2v2", 11, 3, 1, 1, "win", "rules")
    con.commit()

    # RL closes: session record closes, close fetch runs and exits signed out without network, advances to ready
    rl[0] = False
    exit_at = fclock[0]
    advance_clock(exit_at + replay_fetch.RL_CLOSE_DEBOUNCE_S + replay_fetch.RL_CHECK_S + 2.0)
    assert fetcher.signed_out is True and fetcher.fetch_now() == 0
    watcher.advance_sessions(cfg, con)
    assert watcher.drain_sessions(timeout=60.0) is True

    row = con.execute("SELECT ended_at, state FROM rl_sessions WHERE id = ?", (sid,)).fetchone()
    assert row is not None and row[0] is not None and row[1] == "ready", row
    assert journal.current_session(con) is None

    # Session page and rank/MMR readers work with no sign_in prompt, error, or network call
    detail = app.session_detail(con, sid, tmp_path / "reports", cfg)
    assert detail["ok"] is True and detail["state"] == "ready", detail
    assert detail["progress"] is None, detail
    assert detail["wins"] == 1 and detail["losses"] == 0
    assert rank_benchmarks.current_rank(con, 11) is None
    assert rank_benchmarks.current_band(con, 11) == "champion"
    assert rank_benchmarks.known_own_label(con, 11) is None

    # No rank/MMR readings written and zero network calls
    mmr_count = con.execute("SELECT COUNT(*) FROM mmr").fetchone()[0]
    assert mmr_count == 0
    assert network_calls == []
    con.close()


def test_long_sign_in_older_than_8h_is_on_and_settings_reports_all_three_states(tmp_path, monkeypatch):
    """A sign-in older than 8 hours with a live long sign-in (yearly launcher refresh token) is on, not expired.
    Both Api.settings() and Api.replays_status() report off, on, and expired accurately."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    assert epic.tokens_path().is_relative_to(tmp_path)

    cfg_path, _ = _make_cfg(tmp_path)
    api = app.Api(SimpleNamespace(), tmp_path / "reports", cfg_path)
    api.run_checks = lambda *a, **k: None

    # 1. Off: fresh install with no tokens
    assert app_settings.replay_download_state() == "off"
    assert app_settings.check_replay_source().level == "off"
    assert api.settings()["replay_download"] == "off"
    st_off = api.replays_status()
    assert st_off["replay_download"] == "off" and st_off["signed_in"] is False and st_off["expired"] is False
    assert st_off["source_level"] == "off"

    # 2. On: EOS refresh token expired (> 8 hours old) but yearly launcher refresh token is still live
    now = time.time()
    epic._save({
        "account_id": "acc-test",
        "display_name": "Player One",
        "access_token": "eos-old-access",
        "expires_at": now - 10 * 3600,
        "refresh_token": "eos-old-refresh",
        "refresh_expires_at": now - 2 * 3600,
        "refreshed_at": now - 10 * 3600,
        "first_sign_in_at": now - 10 * 3600,
        "egs_access_token": "egs-access",
        "egs_expires_at": now + 3600,
        "egs_refresh_token": "egs-yearly-refresh",
        "egs_refresh_expires_at": now + 365 * 86400,
        "egs_refreshed_at": now - 10 * 3600,
    })
    assert epic.signed_in() is True
    assert not (epic.account() or {}).get("needs_sign_in")
    assert app_settings.replay_download_state() == "on"
    assert app_settings.check_replay_source().level == "ok"
    assert api.settings()["replay_download"] == "on"
    st_on = api.replays_status()
    assert st_on["replay_download"] == "on" and st_on["signed_in"] is True and st_on["expired"] is False
    assert st_on["source_level"] == "ok"

    # 3. Expired: Epic rejected the sign-in (needs_sign_in=True)
    epic._save({
        "account_id": "acc-test",
        "display_name": "Player One",
        "access_token": "eos-old-access",
        "expires_at": now - 10 * 3600,
        "refresh_token": "eos-old-refresh",
        "refresh_expires_at": now - 2 * 3600,
        "needs_sign_in": True,
    })
    assert epic.signed_in() is False
    assert app_settings.replay_download_state() == "expired"
    chk_exp = app_settings.check_replay_source()
    assert chk_exp.level == "problem" and chk_exp.text == app_settings.REPLAY_SOURCE_EXPIRED_TEXT
    assert api.settings()["replay_download"] == "expired"
    st_exp = api.replays_status()
    assert st_exp["replay_download"] == "expired" and st_exp["signed_in"] is False and st_exp["expired"] is True
    assert st_exp["source_level"] == "problem"

    # 4. Sign out turns it back off
    epic.sign_out()
    assert app_settings.replay_download_state() == "off"
    assert api.settings()["replay_download"] == "off"


def test_replay_download_state_error_paths_fall_back_to_off(tmp_path, monkeypatch):
    """Unreadable stored tokens or an exception from epic.account() fall back to 'off' without raising."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    tokens = epic.tokens_path()
    tokens.parent.mkdir(parents=True, exist_ok=True)
    tokens.write_bytes(b"corrupt-non-dpapi-bytes")
    assert app_settings.replay_download_state() == "off"

    def boom():
        raise RuntimeError("tokens read failed")

    monkeypatch.setattr(epic, "account", boom)
    assert app_settings.replay_download_state() == "off"


def test_replay_download_state_does_not_wait_on_network_refresh(tmp_path, monkeypatch):
    """Reading replay_download_state(), epic.account(), and epic.signed_in() must not block while another
    thread holds epic._lock across a slow network refresh (both warm and cold _load_cache)."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setattr(epic, "_load_cache", None)
    assert epic.tokens_path().is_relative_to(tmp_path)

    now = time.time()
    epic._save({
        "account_id": "acc-test",
        "display_name": "Player One",
        "access_token": "eos-old-access",
        "expires_at": now - 60,  # expired access token forces epic.session() into _refresh()
        "refresh_token": "eos-live-refresh",
        "refresh_expires_at": now + 3600,
        "refreshed_at": now - 60,
        "first_sign_in_at": now - 60,
    })

    in_network = threading.Event()
    release_network = threading.Event()

    def slow_eos_token(params):
        in_network.set()
        release_network.wait(timeout=5.0)
        return 200, {
            "account_id": "acc-test",
            "display_name": "Player One",
            "access_token": "eos-new-access",
            "expires_in": 3600,
            "refresh_token": "eos-new-refresh",
            "refresh_expires_in": 28800,
        }

    monkeypatch.setattr(epic, "_eos_token", slow_eos_token)

    sess_out: list[dict | None] = []
    refresher = threading.Thread(target=lambda: sess_out.append(epic.session()), daemon=True)
    refresher.start()
    try:
        assert in_network.wait(timeout=2.0), "session() did not enter the fake network refresh"

        for label, clear_cache in (("warm", False), ("cold", True)):
            if clear_cache:
                epic._load_cache = None
            got: dict = {}

            def _read():
                got["state"] = app_settings.replay_download_state()
                got["account"] = epic.account()
                got["signed_in"] = epic.signed_in()

            reader = threading.Thread(target=_read, daemon=True)
            reader.start()
            reader.join(timeout=0.5)
            assert not reader.is_alive(), f"replay_download_state blocked on network refresh ({label} cache)"
            assert got["state"] == "on"
            assert got["signed_in"] is True
            assert got["account"] == {"account_id": "acc-test", "display_name": "Player One"}
    finally:
        release_network.set()
        refresher.join(timeout=5.0)

    assert sess_out and sess_out[0] is not None and sess_out[0]["access_token"] == "eos-new-access"
    assert app_settings.replay_download_state() == "on"

