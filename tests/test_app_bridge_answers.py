"""What the app bridge answers: Progress per rank, status pill, Session table + games,
Matches passthrough, Journal play-session key + journal_page, Settings pads/mouse/reminders,
capture_pad, and apply_bindings. All fast (fake engine, temp DB, injected clocks)."""
from __future__ import annotations

import threading
import types
from datetime import datetime, timedelta, timezone

import pytest

from backpost import (
    app, app_engine, brand, config, db, journal, lobby, rl_launch, site_stats, stat_list, stats_store,
)


def _make_api(tmp_path, status=None, *, clock=None, monkeypatch=None, rl_running=False):
    cfg_path = tmp_path / "config.yaml"
    if not cfg_path.exists():
        cfg_path.write_text("player_ids: ['Epic:me']\n", encoding="utf-8")
    st = status if status is not None else app_engine.Status(state="watching")
    sup = types.SimpleNamespace(
        status=lambda: st() if callable(st) else st,
        is_off=lambda: (st() if callable(st) else st).off,
        stop=lambda **kw: None,
        start=lambda **kw: None,
        _log=lambda line: None,
    )
    api = app.Api(sup, tmp_path / "reports", cfg_path, clock=clock)
    if monkeypatch is not None:
        monkeypatch.setattr(rl_launch, "rl_running", lambda: rl_running() if callable(rl_running) else rl_running)
        monkeypatch.setattr(api, "_first_run", lambda: False)
        monkeypatch.setattr(api, "disk_state", lambda: None)
    return api, cfg_path


def _seed_ranked_games(db_path, n_before=12, n_session=3, playlist_id=11):
    """Create a DB with `n_before` earlier games + `n_session` games inside rl_sessions id=1, with KEPT stats."""
    con = db.connect(db_path)
    base = datetime(2026, 11, 1, 18, 0).astimezone()
    owner = "Epic:me"
    con.execute(
        "INSERT INTO mmr (playlist, value, entered_at, source, account_id) VALUES (?, ?, ?, 'live', ?)",
        (playlist_id, 1250, base.isoformat(), owner),
    )
    all_games = n_before + n_session
    session_start = base + timedelta(days=n_before, hours=-1)
    session_end = base + timedelta(days=n_before, hours=2)
    con.execute(
        "INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (1, ?, ?, 'ready')",
        (session_start.isoformat(), session_end.isoformat()),
    )
    for i in range(all_games):
        if i < n_before:
            when = base + timedelta(days=i)
        else:
            when = session_start + timedelta(minutes=10 * (i - n_before + 1))
        guid = f"game-{i:04d}"
        won = i % 2 == 0
        con.execute(
            "INSERT INTO games (id, path, played_at, playlist_id, team_size, player_id, won, own_score, opp_score, "
            "duration_s, length_s, match_guid, game_key) VALUES (?, ?, ?, ?, 2, ?, ?, ?, ?, 312, 312, ?, ?)",
            (i + 1, f"r{i}.replay", when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), playlist_id, owner,
             int(won), 3 if won else 1, 1 if won else 3, guid, guid),
        )
        mk = stats_store.match_key(guid)
        ts = when.isoformat()
        rows = [
            (mk, stats_store.MATCH_PLAYER, "match.play_duration", 300.0, site_stats.SOURCE, "1", 0, ts),
        ]
        for idx, key in enumerate(stat_list.KEPT):
            val = 10.0 + idx + (0.5 * (i % 5)) + (5.0 if i >= n_before else 0.0)
            rows.append((mk, owner, key, val, site_stats.SOURCE, "1", 1, ts))
        con.executemany(
            "INSERT INTO stat_values (match_key, player, stat_key, value, source, source_version, is_owner, written_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    con.commit()
    con.close()


# ---------------------------------------------------------------- Item 1: Progress per playlist, range and rank
def test_progress_band_reaches_cards_moving_band_position_trend_and_picker(tmp_path, monkeypatch):
    _seed_ranked_games(tmp_path / brand.DB_NAME, n_before=18, n_session=4, playlist_id=11)
    api, _ = _make_api(tmp_path, monkeypatch=monkeypatch)

    default_p = api.progress("2v2", "all")
    ssl_p = api.progress("2v2", "all", band="ssl")
    assert default_p["ok"] is True and ssl_p["ok"] is True
    assert default_p["band"] is None and ssl_p["band"] == "ssl"
    assert ssl_p["compare"] == "ssl"
    assert ssl_p["band_position"]["band"] == "SSL"
    assert default_p["band_position"]["band"] != ssl_p["band_position"]["band"]
    assert ssl_p["moving"]["base_band"] == "ssl"

    key = stat_list.KEPT[0]
    trend_default = api.progress_trend("2v2", "all", key)
    trend_ssl = api.progress_trend("2v2", "all", key, band="ssl")
    assert trend_default["ok"] is True and trend_ssl["ok"] is True
    assert trend_default["band"] is None and trend_ssl["band"] == "ssl"
    assert trend_ssl["bands"] != trend_default["bands"]

    picker = api.progress_stats("2v2")
    assert picker["ok"] is True and "rows" in picker and len(picker["rows"]) > 0
    assert picker["rows"][0]["key"] == stat_list.KEPT[0]


# ---------------------------------------------------------------- Item 2: Status pill
def test_status_pill_follows_rl_process_user_off_and_no_live_stats_fault(tmp_path, monkeypatch):
    t = [100.0]
    cur = [app_engine.Status(state="watching", rl_connected=False, off=False)]
    up = [False]
    api, _ = _make_api(tmp_path, status=lambda: cur[0], clock=lambda: t[0], monkeypatch=monkeypatch,
                       rl_running=lambda: up[0])

    # RL closed while engine is watching -> on / rl_closed / "On" / exact why, no rl_closed_at (not Off)
    st = api.status()
    assert "rl_closed_at" not in st and not hasattr(api, "_rl_closed_at")
    assert (st["pill"], st["reason"], st["label"], st["fault"]) == ("on", "rl_closed", "On", False)
    assert st["why"] == "Rocket League is closed."

    # RL running, Stats API not connected yet (within grace) -> on / "On"
    up[0] = True
    st = api.status()
    assert (st["pill"], st["reason"], st["label"], st["fault"]) == ("on", None, "On", False)
    assert st["why"] == "Rocket League is running. Backpost reads live stats."

    # The game still starts: no fault for 2 minutes, then the fault label "No live stats"
    t[0] += 119.0
    assert api.status()["fault"] is False, "a slow start of the game"
    t[0] += 2.0
    st = api.status()
    assert (st["pill"], st["reason"], st["label"], st["fault"]) == ("on", "no_live_stats", "No live stats", True)
    assert st["why"] == "Rocket League is running, but live stats are not coming in."

    # Stats API connects -> back to normal On and timer resets
    cur[0] = app_engine.Status(state="watching", rl_connected=True, off=False)
    st = api.status()
    assert (st["pill"], st["reason"], st["label"], st["fault"]) == ("on", None, "On", False)
    assert st["why"] == "Rocket League is running. Backpost reads live stats."

    # Live stats came in this run of the game: a drop is a fault after 20 s. The game's next run has the 2 minutes
    cur[0] = app_engine.Status(state="watching", rl_connected=False, off=False)
    assert api.status()["fault"] is False
    t[0] += 19.0
    assert api.status()["fault"] is False
    t[0] += 2.0
    assert api.status()["reason"] == "no_live_stats"
    up[0] = False
    assert api.status()["reason"] == "rl_closed"
    up[0] = True
    assert api.status()["fault"] is False
    t[0] += 119.0
    assert api.status()["fault"] is False
    t[0] += 2.0
    assert api.status()["reason"] == "no_live_stats"

    # User turned Backpost off -> off / user_off / "Off" / exact why
    cur[0] = app_engine.Status(state="off", rl_connected=False, off=True)
    st = api.status()
    assert (st["pill"], st["reason"], st["label"], st["fault"]) == ("off", "user_off", "Off", False)
    assert st["why"] == "You turned Backpost off."

    # Starting / Stopping / engine fault keep their engine labels
    for state, expected_label in (("starting", "Starting"), ("stopping", "Stopping"),
                                  ("config_error", "Settings problem")):
        cur[0] = app_engine.Status(state=state, off=False)
        st = api.status()
        assert st["label"] == expected_label


@pytest.mark.parametrize("reader", ["page", "tray"])
@pytest.mark.parametrize("closes_in", [app_engine.Status(state="off", off=True), app_engine.Status(state="stopping")],
                         ids=["off", "stopping"])
def test_the_next_game_has_its_own_start_when_the_last_one_closed_while_off(tmp_path, monkeypatch, reader, closes_in):
    """Live stats came in the last game, and it closed while Backpost did not watch. The page's status and the tray's
    title read the same pill."""
    t, up = [100.0], [True]
    cur = [app_engine.Status(state="watching", rl_connected=True)]
    api, _ = _make_api(tmp_path, status=lambda: cur[0], clock=lambda: t[0], monkeypatch=monkeypatch,
                       rl_running=lambda: up[0])
    tray = app._App.__new__(app._App)
    tray.api, tray.sup = api, api._sup

    def label():
        return api.status()["label"] if reader == "page" else tray._tray_title().removeprefix("Backpost - ")

    assert label() == "On"
    cur[0] = closes_in
    for up[0] in (True, False, True):  # that game still runs, it closes, another one starts
        assert label() == closes_in.label
    cur[0] = app_engine.Status(state="watching")
    assert label() == "On"
    t[0] += 119.0
    assert label() == "On", "the short wait of a lost connection"
    t[0] += 2.0
    assert label() == "No live stats"


def test_status_pill_rl_state_unknown_says_starting_not_closed(tmp_path, monkeypatch):
    """rl_running() is None (not read yet): no off / rl_closed answer and no closed text."""
    cur = [app_engine.Status(state="watching", rl_connected=False, off=False)]
    api, _ = _make_api(tmp_path, status=lambda: cur[0], clock=lambda: 100.0, monkeypatch=monkeypatch,
                       rl_running=None)
    for state in ("watching", "starting"):
        cur[0] = app_engine.Status(state=state, rl_connected=False, off=False)
        st = api.status()
        assert (st["pill"], st["reason"], st["label"], st["why"], st["fault"]) == (
            "starting", None, "Starting", "", False), (state, st)
    cur[0] = app_engine.Status(state="config_error", off=False)
    st = api.status()
    assert (st["pill"], st["reason"], st["label"], st["why"]) == ("starting", None, "Settings problem", "")
    assert st["fault"] is True
    # The live link proves the process runs, even before the process list is read
    cur[0] = app_engine.Status(state="watching", rl_connected=True, off=False)
    st = api.status()
    assert (st["pill"], st["reason"], st["label"]) == ("on", None, "On")


def test_status_pill_engine_fault_while_rl_runs_is_on_with_fault_label_and_why(tmp_path, monkeypatch):
    """Rocket League runs and the engine is in a fault state: pill on, fault label, fault why. With
    Rocket League closed the pill stays on (reason rl_closed, the fault label kept); Off is only the user's."""
    up = [True]
    cur = [app_engine.Status(state="config_error", off=False)]
    api, _ = _make_api(tmp_path, status=lambda: cur[0], clock=lambda: 100.0, monkeypatch=monkeypatch,
                       rl_running=lambda: up[0])
    for state in ("config_error", "locked", "crashed", "database_error"):
        cur[0] = app_engine.Status(state=state, off=False)
        st = api.status()
        assert (st["pill"], st["reason"], st["label"], st["fault"]) == ("on", None, cur[0].label, True), st
        assert st["why"] == "Rocket League is running, but live stats are not coming in."
    up[0] = False
    st = api.status()
    assert (st["pill"], st["reason"], st["why"]) == ("on", "rl_closed", "Rocket League is closed.")
    assert st["label"] == "Database damaged" and st["fault"] is True
    for state in ("config_error", "restarting", "paused", "stopped", "starting", "watching"):
        for rl_up in (True, False):
            up[0] = rl_up
            cur[0] = app_engine.Status(state=state, off=False)
            st = api.status()
            assert st["pill"] == "on" and st["reason"] in (None, "rl_closed", "no_live_stats"), st


def test_settings_pads_read_not_set_and_save_accepts_not_set_and_off(tmp_path, monkeypatch):
    """A pad with no button reads "Not set"; a save of "Not set" or "off" stores "off"."""
    api, cfg_path = _make_api(tmp_path, monkeypatch=monkeypatch)
    monkeypatch.setattr(api, "run_checks", lambda: None)
    form = api.settings()["form"]
    assert {k: form[k] for k in app.PAD_KEYS} == {k: "Not set" for k in app.PAD_KEYS}
    assert api.save_settings({k: "x" for k in app.PAD_KEYS})["ok"] is True
    assert api.save_settings({"lobby_pad": "Not set", "sheet_pad": "off", "report_pad": "Not set"})["ok"] is True
    loaded = config.load(cfg_path)
    assert (loaded.lobby_pad, loaded.sheet_pad, loaded.report_pad) == ("off", "off", "off")
    assert {k: api.settings()["form"][k] for k in app.PAD_KEYS} == {k: "Not set" for k in app.PAD_KEYS}
    # The settings answer saved back unchanged is no change
    assert api.save_settings(api.settings()["form"]) == {"ok": True, "message": "No changes."}
    assert api.save_settings({"report_pad": "lb"})["ok"] is True
    reset = api.apply_bindings(api.settings()["defaults"])
    assert reset["ok"] is True
    assert {k: reset["slots"][k]["label"] for k in app.PAD_KEYS} == {k: "Not set" for k in app.PAD_KEYS}
    assert config.load(cfg_path).report_pad == "off"


# ---------------------------------------------------------------- Item 3: Session table + games
def test_session_accepts_band_and_sort_and_returns_games_table(tmp_path, monkeypatch):
    _seed_ranked_games(tmp_path / brand.DB_NAME, n_before=12, n_session=3, playlist_id=11)
    api, _ = _make_api(tmp_path, monkeypatch=monkeypatch)
    monkeypatch.setattr("backpost.opener.rl_up_or_unknown", lambda: False)

    default_s = api.session(1)
    assert default_s["ok"] is True
    assert default_s["usual"]["state"] == "ready"
    assert default_s["usual"]["sort"] == "rank"
    assert default_s["usual"]["band"]["key"] == "champion"  # starts on own rank
    assert default_s["games"]["ok"] is True
    assert len(default_s["games"]["games"]) == 3
    assert len(default_s["games"]["rows"]) == len(stat_list.KEPT)

    ssl_toward = api.session(1, band="ssl", sort="toward")
    assert ssl_toward["ok"] is True
    assert ssl_toward["usual"]["band"]["key"] == "ssl"
    assert ssl_toward["usual"]["sort"] == "toward"

    away = api.session(1, band="diamond", sort="away")
    assert away["usual"]["band"]["key"] == "diamond"
    assert away["usual"]["sort"] == "away"

    assert api.session("not-an-int")["ok"] is False


# ---------------------------------------------------------------- Item 5: Matches passthrough
def test_matches_passes_day_count_and_row_length_s_unchanged(tmp_path, monkeypatch):
    _seed_ranked_games(tmp_path / brand.DB_NAME, n_before=2, n_session=1, playlist_id=11)
    api, _ = _make_api(tmp_path, monkeypatch=monkeypatch)
    out = api.matches()
    assert out["ok"] is True and out["sessions"]
    for group in out["sessions"]:
        assert isinstance(group["count"], int) and group["count"] == len(group["rows"])
        for row in group["rows"]:
            assert row["length_s"] == 312


def test_matches_with_no_database_yet_holds_the_empty_strip_of_each_filter(tmp_path, monkeypatch):
    """A new user (no database file yet) gets the same empty strip of each filter as the engine's list."""
    from backpost import matches
    api, _ = _make_api(tmp_path, monkeypatch=monkeypatch)
    assert not (tmp_path / brand.DB_NAME).exists()
    out = api.matches()
    assert out["sessions"] == [] and out["summary"] is None, out
    assert out["summaries"] == matches.strip_summaries(()), out
    assert {k: v["games"] for k, v in out["summaries"].items()} == {"all": 0, "1v1": 0, "2v2": 0, "3v3": 0}, out


# ---------------------------------------------------------------- Item 6: Journal play-session key & journal_page
def test_journal_uses_play_session_key_after_midnight_and_journal_page(tmp_path, monkeypatch):
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    started = datetime(2026, 11, 27, 23, 30).astimezone()
    after_midnight = started + timedelta(hours=1)
    con.execute("INSERT INTO rl_sessions (id, started_at, ended_at, state) VALUES (7, ?, NULL, 'playing')",
                (started.isoformat(),))
    journal.mark(con, "s:7", journal.MARK_RL, started)
    con.commit()
    con.close()

    clock = [started]
    api, cfg_path = _make_api(tmp_path, monkeypatch=monkeypatch)
    api._journal_now = lambda: clock[0]

    today = api.journal_today()
    assert today["ok"] is True
    assert today["entry"]["day"] == "s:7" and today["entry"]["session_key"] == "s:7"
    assert today["dot"] is True and today["entry"]["words"] == "0 of 3 recorded"
    assert today["entry"]["note"] == journal.INCOMPLETE_NOTE

    # Save after midnight still lands on session s:7
    clock[0] = after_midnight
    saved = api.journal_save("mood", 4)
    assert saved["ok"] is True and saved["entry"]["day"] == "s:7" and saved["entry"]["words"] == "1 of 3 recorded"

    page = api.journal_page("90d")
    assert page["ok"] is True
    assert page["entry"]["day"] == "s:7" and page["entry"]["mood"] == 4
    assert page["entry"]["complete"] is False and page["entry"]["words"] == "1 of 3 recorded"
    assert page["entry"]["note"] == journal.INCOMPLETE_NOTE
    assert page["dot"] is True and page["reminders"] is True
    assert page["stats"]["columns"] == list(journal.COLUMNS)
    assert "series" in page["stats"]["base"]["cells"]["mmr_total"]

    # journal_stats accepts playlist=None (all ranked playlists)
    stats = api.journal_stats(None, "90d")
    assert stats["ok"] is True and stats["columns"] == list(journal.COLUMNS)

    # journal_reminders=False hides dot and incomplete state/words
    cfg_path.write_text("player_ids: ['Epic:me']\njournal_reminders: false\n", encoding="utf-8")
    off_page = api.journal_page("90d")
    assert off_page["ok"] is True and off_page["reminders"] is False
    assert off_page["dot"] is False
    assert off_page["entry"]["incomplete"] is False and off_page["entry"]["words"] == ""
    assert off_page["entry"]["note"] is None


def test_journal_page_empty_on_missing_database_and_fault_on_unreadable(tmp_path, monkeypatch):
    api, _ = _make_api(tmp_path, monkeypatch=monkeypatch)
    out = api.journal_page("90d")
    assert out["ok"] is True and out["entry"]["day"] == journal.NEXT_KEY and out["stats"]["games"] == 0
    (tmp_path / brand.DB_NAME).write_bytes(b"not sqlite")
    fault = api.journal_page("90d")
    assert fault == {"ok": False, "code": "read", "message": journal.READ_FAULT}


# ---------------------------------------------------------------- Items 7, 8, 9: Settings, capture_pad, apply_bindings
def test_settings_pads_mouse_reminders_and_reset_bindings(tmp_path, monkeypatch):
    api, cfg_path = _make_api(tmp_path, monkeypatch=monkeypatch)
    monkeypatch.setattr(api, "run_checks", lambda: None)
    restarts = []
    monkeypatch.setattr(api, "_saved_reply", lambda why: (restarts.append(why), {"ok": True, "message": "Saved."})[1])

    st = api.settings()
    assert st["form"]["report_pad"] == "Not set"
    assert st["form"]["sheet_pad"] == "Not set"
    assert st["form"]["lobby_pad"] == "Not set"
    assert st["form"]["journal_reminders"] is True
    assert "pad_used_by_game" not in st and "pad_game_note" not in st  # the orange note left
    # the Shortcuts card reads slots and defaults only: no key-name, state or at-defaults copy of them
    assert not {"hotkeys", "hotkey_state", "hotkeys_default"} & set(st), sorted(st)
    assert {s: st["slots"][s]["value"] for s in st["defaults"]} == st["defaults"], "every slot at its default"

    # Save pads (no restart needed)
    res = api.save_settings({"report_pad": "lb", "sheet_pad": "dpad_up", "lobby_pad": "Not set"})
    assert res["ok"] is True and restarts == []
    st2 = api.settings()
    assert st2["form"]["report_pad"] == "lb" and st2["form"]["sheet_pad"] == "dpad_up"
    assert st2["form"]["lobby_pad"] == "Not set"
    assert st2["slots"]["report_pad"]["value"] != st2["defaults"]["report_pad"]

    # Save mouse binding via apply_bindings (validated through hotkeys.normalize)
    mres = api.apply_bindings({"toggle": "mouse4"})
    assert mres["ok"] is True and mres["slots"]["toggle"]["label"] == "Mouse4"
    bad_mouse = api.apply_bindings({"report": "mouse1"})
    assert bad_mouse["ok"] is False and bad_mouse["slots"]["report"]["state"] == "refused"

    # Save journal_reminders (triggers engine restart)
    jres = api.save_settings({"journal_reminders": False})
    assert jres["ok"] is True and restarts == ["settings saved"]
    assert config.load(cfg_path).journal_reminders is False

    # Applying defaults resets key, mouse AND pad bindings back to defaults
    reset = api.apply_bindings(api.settings()["defaults"])
    assert reset["ok"] is True
    st3 = api.settings()
    assert {s: st3["slots"][s]["value"] for s in st3["defaults"]} == st3["defaults"], "every slot at its default"
    assert {a: st3["slots"][a]["label"] for a in ("toggle", "report", "lobby")} == {
        "toggle": "Ctrl+Shift+F8", "report": "Ctrl+Shift+R", "lobby": "Ctrl+Shift+L"}
    assert {k: st3["form"][k] for k in app.PAD_KEYS} == {"lobby_pad": "Not set", "sheet_pad": "Not set",
                                                         "report_pad": "Not set"}
    assert "pad_used_by_game" not in st3
    loaded = config.load(cfg_path)
    assert (loaded.overlay_hotkey_toggle, loaded.report_pad, loaded.sheet_pad, loaded.lobby_pad) == (
        "ctrl+shift+f8", "off", "off", "off")


def test_capture_pad_returns_button_handles_timeout_error_and_concurrent_cancel(tmp_path, monkeypatch):
    api, _ = _make_api(tmp_path, monkeypatch=monkeypatch)

    # Normal capture
    monkeypatch.setattr(lobby, "capture_pad", lambda timeout_s=10.0, stop=None: "rb")
    assert api.capture_pad() == "rb"

    # Timeout -> None, and timeout_s > 10 is clamped to CAPTURE_TIMEOUT_S
    seen = []
    monkeypatch.setattr(lobby, "capture_pad", lambda timeout_s=10.0, stop=None: (seen.append(timeout_s), None)[1])
    assert api.capture_pad(99.0) is None
    assert seen == [lobby.CAPTURE_TIMEOUT_S]
    assert api.capture_pad("bad") is None
    assert seen[-1] == lobby.CAPTURE_TIMEOUT_S

    # Error inside lobby.capture_pad -> logged, returns None (never raises)
    def boom(timeout_s=10.0, stop=None):
        raise RuntimeError("xinput gone")
    monkeypatch.setattr(lobby, "capture_pad", boom)
    assert api.capture_pad(0.1) is None

    # Concurrent capture cancels the earlier one
    first_started = threading.Event()
    first_cancelled = threading.Event()

    def slow_then_fast(timeout_s=10.0, stop=None):
        if not first_started.is_set():
            first_started.set()
            if stop.wait(5.0):
                first_cancelled.set()
            return None
        return "y"

    monkeypatch.setattr(lobby, "capture_pad", slow_then_fast)
    out = []
    t1 = threading.Thread(target=lambda: out.append(api.capture_pad(5.0)))
    t1.start()
    assert first_started.wait(2.0)
    assert api.capture_pad(1.0) == "y"
    t1.join(2.0)
    assert first_cancelled.is_set() and out == [None]
