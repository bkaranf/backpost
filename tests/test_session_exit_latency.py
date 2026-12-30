"""session state appears within 2 s after Rocket League exits, while replay-file and PsyNet guards hold.

Offline: fake process list (opener._processes), fake clock, temporary database, no real Rocket League, no real window,
no network, no real sleep.
"""
from __future__ import annotations

import ctypes
import os
import threading
import types
from datetime import datetime, timezone

import pytest

from backpost import (app, app_signal, brand, db, epic, lock, logutil, opener, playback, psynet, replay_fetch, timeutil,
                      watcher)

SYSTEM = (4, 0, "system")
GAME = (900, 4, opener.RL_EXE)
FAKE_HWND = 0x5A17


def _setup_fake_os(monkeypatch, *, with_handle: bool):
    """Install a fake process inventory and monotonic clock on backpost.opener."""
    opener._reset_rl_state()
    state = types.SimpleNamespace(
        inventory=[SYSTEM, GAME],
        now=100.0,
        alive=set(),
        snapshots=0,
    )

    def processes():
        state.snapshots += 1
        return list(state.inventory)

    def open_process(pid):
        if not with_handle:
            return None
        state.alive.add(pid)
        return pid

    def process_running(handle):
        return handle in state.alive and any(pid == handle for pid, _, _ in state.inventory)

    def close_handle(handle):
        state.alive.discard(handle)

    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(opener, "_processes", processes)
    monkeypatch.setattr(opener, "_clock", lambda: state.now)
    monkeypatch.setattr(opener, "_open_process", open_process)
    monkeypatch.setattr(opener, "_process_running", process_running)
    monkeypatch.setattr(opener, "_close_handle", close_handle)
    return state


class _FakeWindow:
    def __init__(self):
        self.calls: list[tuple] = []
        self.native = types.SimpleNamespace(
            Handle=types.SimpleNamespace(ToInt64=lambda: FAKE_HWND),
            WindowState="Normal",
            InvokeRequired=False,
        )

    def show(self):
        self.calls.append(("show",))

    def restore(self):
        self.calls.append(("restore",))

    def focus(self):
        self.calls.append(("focus",))

    def evaluate_js(self, js):
        self.calls.append(("js", js))


class _FakeUser32:
    def __init__(self, *, grant: bool = True, top: bool = False):
        self.calls: list[tuple[str, tuple]] = []
        self.grant = grant
        self.fg = 0
        self.top = top

    def __getattr__(self, name):
        def fn(*args):
            self.calls.append((name, args))
            if name == "SetForegroundWindow":
                self.fg = int(getattr(args[0], "value", args[0]) or 0) if self.grant else 0
            if name == "GetForegroundWindow":
                return self.fg
            if name == "IsWindowVisible":
                return 1 if self.top else 0
            return 1 if name in ("FlashWindowEx", "SetWindowPos") else 0
        return fn


def _make_fake_shell(monkeypatch, *, fullscreen: bool = False, grant: bool = True, top: bool = False):
    """Use a fake window and fake user32 calls to keep the test off the desktop."""
    user32 = _FakeUser32(grant=grant, top=top)
    state = types.SimpleNamespace(fullscreen=fullscreen)
    said: list[str] = []
    seen: list[str] = []
    shell = app._App(
        types.SimpleNamespace(),
        types.SimpleNamespace(),
        types.SimpleNamespace(),
        types.SimpleNamespace(),
    )
    shell.window = _FakeWindow()
    shell._fullscreen_in_front = lambda: state.fullscreen
    for name in ("show_behind", "_to_front"):
        real = getattr(shell, name)
        setattr(shell, name, lambda *a, _n=name, _r=real, **k: (seen.append(_n), _r(*a, **k))[1])
    real_windll = ctypes.WinDLL
    monkeypatch.setattr(
        ctypes, "WinDLL",
        lambda n, *a, **k: user32 if str(n).lower().startswith("user32") else real_windll(n, *a, **k),
    )
    monkeypatch.setattr(app, "_say", said.append)
    return shell, user32, said, seen, state


class _RecordingWake:
    """Fake wake event for ReplayFetcher._run: records each wait(timeout), wakes immediately when set(),
    and otherwise advances the fake clock by timeout without real sleeps."""

    def __init__(self, os_state, on_wait=None):
        self._os = os_state
        self._on_wait = on_wait
        self._set = False
        self.waits: list[tuple[float, bool]] = []

    def set(self) -> None:
        self._set = True

    def clear(self) -> None:
        self._set = False

    def is_set(self) -> bool:
        return self._set

    def wait(self, timeout: float | None = None) -> bool:
        woken = self._set
        t = 0.0 if timeout is None else float(timeout)
        self.waits.append((t, woken))
        if not woken:
            self._os.now = round(self._os.now + t, 6)
        if self._on_wait is not None:
            self._on_wait(self._os.now, t, woken)
        return woken


def _start_wired_fetcher(cfg, con, demos, client, clock, rl_started, monkeypatch):
    """Build a ReplayFetcher through the production watcher._start_replay_fetch wiring without spawning a thread."""
    def fake_start(self):
        self._next_timer = self.clock() + replay_fetch.STARTUP_DELAY_S
        return self

    monkeypatch.setattr(replay_fetch.ReplayFetcher, "start", fake_start)
    fetcher = watcher._start_replay_fetch(cfg, con, demos, client)
    assert fetcher is not None
    fetcher.clock = clock
    fetcher.log = lambda _line: None
    fetcher.rl_started = rl_started
    fetcher._next_timer = clock() + replay_fetch.STARTUP_DELAY_S
    return fetcher


@pytest.mark.parametrize("with_live_drop", [True, False])
@pytest.mark.parametrize("with_handle", [True, False])
def test_session_signal_sent_within_2s_of_game_exit(tmp_path, monkeypatch, with_live_drop, with_handle):
    """With a fake process list and fake clock, RocketLeague.exe exits at t = 0; the first session signal
    reaches the app by t = 2 s (showing state 'closing' immediately), while the 3 s PsyNet close debounce holds."""
    os_state = _setup_fake_os(monkeypatch, with_handle=with_handle)
    try:
        db_path = tmp_path / "backpost.db"
        demos = tmp_path / "demos"
        demos.mkdir()
        reports = tmp_path / "reports"
        reports.mkdir()
        con = db.connect(db_path)
        try:
            wall_epoch = 1764260000.0  # fixed synthetic UTC timestamp

            def fake_now_iso():
                return datetime.fromtimestamp(wall_epoch + os_state.now, timezone.utc).isoformat(timespec="seconds")

            monkeypatch.setattr(timeutil, "now_iso", fake_now_iso, raising=False)
            monkeypatch.setattr(epic, "signed_in", lambda: True)
            monkeypatch.setattr(epic, "session", lambda: {
                "account_id": "b130testacct", "access_token": "tok", "display_name": "Player One",
            })
            history_calls: list[float] = []
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: history_calls.append(os_state.now) or [])
            monkeypatch.setattr(replay_fetch, "CLOSING", set())
            monkeypatch.setattr(watcher, "_send_failed", {})

            signals: list[tuple[int, float, dict]] = []

            def fake_signal_session(sid, signed_in=True, **kwargs):
                detail = app.session_detail(
                    con, int(sid), reports,
                    rl_up=lambda: opener.rl_up_or_unknown(fresh=True),
                )
                signals.append((int(sid), os_state.now, detail))
                return True

            monkeypatch.setattr(app_signal, "signal_session", fake_signal_session, raising=False)

            client = types.SimpleNamespace(
                connected=True,
                overlay_phase=lambda: "menu",
                in_freeplay=lambda: False,
                on_connection=None,
            ) if with_live_drop else None
            cfg = types.SimpleNamespace(data_dir=str(tmp_path / "data"), playlists=[11, 13], psynet_build="test-build")
            fetcher = _start_wired_fetcher(
                cfg, con, demos, client,
                clock=lambda: os_state.now,
                rl_started=lambda: wall_epoch + 90.0,
                monkeypatch=monkeypatch,
            )

            # Game is running: run opens in 'playing', one online match completes.
            fetcher.tick(os_state.now)
            row = con.execute("SELECT id, state FROM rl_sessions ORDER BY id DESC LIMIT 1").fetchone()
            assert row is not None and row[1] == "playing", row
            sid = int(row[0])
            db.insert_match(con, "B1300001000040008000000000000001", fake_now_iso(), "2v2", 11, 3, 2, 1, "win", "rules")
            con.commit()
            assert signals == []

            # Worst-case phase: the game exits right after a poll check just ran (next check is a full period away).
            os_state.now += 0.01
            exit_t = os_state.now
            os_state.inventory = [SYSTEM]  # RocketLeague.exe exits at t = 0 (exit_t)
            if client is not None:
                client.connected = False
                client.on_connection(False)
                # Live disconnect wakes _run() immediately -> tick at t = 0
                fetcher.tick(os_state.now)

            # Advance the fake clock using the fetcher's real _sleep_s() cadence until debounce completes.
            while os_state.now - exit_t < replay_fetch.RL_CLOSE_DEBOUNCE_S + 2.0:
                step = fetcher._sleep_s()
                os_state.now = round(os_state.now + step, 6)
                fetcher.tick(os_state.now)

            # 1. First session state event reached the app within 2.0 s of game exit, showing 'closing' state.
            assert len(signals) == 1, f"expected 1 signal (no duplicate after debounce), got {signals}"
            sig_sid, sig_t, detail = signals[0]
            latency = sig_t - exit_t
            assert sig_sid == sid
            assert latency <= 2.0, f"signal latency {latency:.2f} s exceeded 2.0 s"
            assert detail["ok"] is True and detail["state"] == "closing", detail.get("state")
            assert detail["progress"] == {"text": brand.REPLAYS_DOWNLOADING, "done": 0, "total": 1}, (
                detail.get("progress")
            )
            assert detail["matches"] == 1 and detail["wins"] == 1, detail

            # 2. PsyNet close fetch still waited for the full RL_CLOSE_DEBOUNCE_S (DuplicateLogin guard intact).
            assert len(history_calls) == 1, history_calls
            assert history_calls[0] - exit_t >= replay_fetch.RL_CLOSE_DEBOUNCE_S, (
                f"close fetch fired before debounce: {history_calls[0] - exit_t:.2f} s"
            )

            # 3. Subsequent advance_sessions after debounce does not send a second signal.
            watcher.advance_sessions(cfg, con, fetcher=fetcher)
            assert len(signals) == 1, signals
        finally:
            con.close()
    finally:
        opener._reset_rl_state()
        replay_fetch.CLOSING.clear()


def test_empty_run_stays_quiet_and_relaunch_inside_debounce_rearms_signal(tmp_path, monkeypatch):
    """Empty (Free Play) runs never open the app on exit; a quick relaunch inside the 3 s debounce keeps the single
    run, skips PsyNet, notifies the app to re-arm front, and re-arms app_opened_at for the real exit later."""
    os_state = _setup_fake_os(monkeypatch, with_handle=True)
    try:
        db_path = tmp_path / "backpost.db"
        demos = tmp_path / "demos"
        demos.mkdir()
        con = db.connect(db_path)
        try:
            wall_epoch = 1764260000.0
            monkeypatch.setattr(
                timeutil, "now_iso",
                lambda: datetime.fromtimestamp(wall_epoch + os_state.now, timezone.utc).isoformat(timespec="seconds"),
                raising=False,
            )
            monkeypatch.setattr(epic, "signed_in", lambda: True)
            monkeypatch.setattr(epic, "session", lambda: {
                "account_id": "b130testacct", "access_token": "tok", "display_name": "Player One",
            })
            history_calls: list[float] = []
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: history_calls.append(os_state.now) or [])
            monkeypatch.setattr(replay_fetch, "CLOSING", set())
            monkeypatch.setattr(watcher, "_send_failed", {})

            signals: list[tuple[int, float]] = []
            agains: list[int] = []
            monkeypatch.setattr(
                app_signal, "signal_session",
                lambda sid, *a, **k: signals.append((int(sid), os_state.now)) or True,
                raising=False,
            )
            monkeypatch.setattr(
                app_signal, "signal_session_again",
                lambda sid, *a, **k: agains.append(int(sid)) or True,
                raising=False,
            )

            cfg = types.SimpleNamespace(data_dir=str(tmp_path / "data"), playlists=[11, 13], psynet_build="test-build")
            fetcher = _start_wired_fetcher(
                cfg, con, demos, None,
                clock=lambda: os_state.now,
                rl_started=lambda: wall_epoch + 90.0,
                monkeypatch=monkeypatch,
            )

            # Empty run (no matches): exit must NOT signal the app.
            fetcher.tick(os_state.now)
            os_state.inventory = [SYSTEM]
            for _ in range(10):
                os_state.now = round(os_state.now + fetcher._sleep_s(), 6)
                fetcher.tick(os_state.now)
            assert signals == [], f"empty run must not signal app, got {signals}"

            # Second run with a match: advance past NOT_SEEN_TTL_S so the new RL launch is seen.
            os_state.inventory = [SYSTEM, GAME]
            os_state.now += opener.NOT_SEEN_TTL_S + 0.5
            fetcher.rl_started = lambda: wall_epoch + os_state.now
            fetcher.tick(os_state.now)
            sid, state = con.execute("SELECT id, state FROM rl_sessions ORDER BY id DESC LIMIT 1").fetchone()
            sid = int(sid)
            assert state == "playing", (sid, state)
            db.insert_match(
                con, "B1300002000040008000000000000002", timeutil.now_iso(), "2v2", 11, 2, 1, 1, "win", "rules",
            )
            con.commit()
            history_calls.clear()

            # First exit: early signal fires within 2 s, app_opened_at is set.
            exit1 = os_state.now
            os_state.inventory = [SYSTEM]
            while not signals and os_state.now - exit1 < 2.0:
                os_state.now = round(os_state.now + fetcher._sleep_s(), 6)
                fetcher.tick(os_state.now)
            assert len(signals) == 1 and signals[0][0] == sid and signals[0][1] - exit1 <= 2.0, signals
            assert history_calls == [], "PsyNet must not be called inside debounce"

            # Relaunch inside 3 s debounce: run stays 'playing', app_opened_at resets, app told 'again'.
            os_state.inventory = [SYSTEM, GAME]
            os_state.now = round(os_state.now + fetcher._sleep_s(), 6)
            fetcher.tick(os_state.now)
            assert history_calls == [], "relaunch inside debounce must cancel close fetch"
            state, opened_at = con.execute(
                "SELECT state, app_opened_at FROM rl_sessions WHERE id = ?", (sid,),
            ).fetchone()
            assert (state, opened_at) == ("playing", None), (state, opened_at)
            assert agains == [sid], agains

            # Real exit later: signals again within 2 s.
            exit2 = os_state.now
            os_state.inventory = [SYSTEM]
            while len(signals) < 2 and os_state.now - exit2 < 2.0:
                os_state.now = round(os_state.now + fetcher._sleep_s(), 6)
                fetcher.tick(os_state.now)
            assert len(signals) == 2 and signals[1][0] == sid and signals[1][1] - exit2 <= 2.0, signals
        finally:
            con.close()
    finally:
        opener._reset_rl_state()
        replay_fetch.CLOSING.clear()


def test_live_disconnect_wakes_fetcher_and_preserves_hook_close(tmp_path, monkeypatch):
    """Production wiring (_start_replay_fetch) wakes the ReplayFetcher on Stats API disconnect and keeps the
    previous on_connection hook and its close() method."""
    os_state = _setup_fake_os(monkeypatch, with_handle=True)
    try:
        db_path = tmp_path / "backpost.db"
        demos = tmp_path / "demos"
        demos.mkdir()
        con = db.connect(db_path)
        try:
            events: list[object] = []

            def prev(on):
                events.append(("prev", on))

            prev.close = lambda: events.append("closed")
            client = types.SimpleNamespace(
                connected=True,
                overlay_phase=lambda: "menu",
                in_freeplay=lambda: False,
                on_connection=prev,
            )
            cfg = types.SimpleNamespace(data_dir=str(tmp_path / "data"), playlists=[11, 13], psynet_build="test-build")
            fetcher = _start_wired_fetcher(
                cfg, con, demos, client,
                clock=lambda: os_state.now,
                rl_started=lambda: 1764260000.0,
                monkeypatch=monkeypatch,
            )

            def on_wait(_now, _t, woken):
                events.append(("wake", woken))
                fetcher.stop()

            fetcher._wake = _RecordingWake(os_state, on_wait=on_wait)
            client.connected = False
            client.on_connection(False)
            thread = threading.Thread(target=fetcher._run, daemon=True)
            thread.start()
            thread.join(5.0)
            assert not thread.is_alive()
            client.on_connection.close()
            assert events == [("prev", False), ("wake", True), "closed"], events
        finally:
            con.close()
    finally:
        opener._reset_rl_state()


def test_open_session_uses_fresh_process_check_ignoring_stale_seen_cache(monkeypatch):
    """open_session checks opener.rl_up_or_unknown(fresh=True) so an exit signal 0.5 s after Rocket League
    closes is not blocked by the 2 s SEEN_TTL_S cache; an unknown process inventory still counts as running."""
    os_state = _setup_fake_os(monkeypatch, with_handle=False)
    try:
        shell, user32, said, seen, _ = _make_fake_shell(monkeypatch, fullscreen=False, grant=True)
        # Prime the shared "seen" cache while Rocket League is running (no handle held -> SEEN_TTL_S = 2.0 s).
        assert opener.rl_up_or_unknown() is True

        # Rocket League exits 0.5 s later: well inside SEEN_TTL_S, so the shared cache is still stale True.
        os_state.now += 0.5
        os_state.inventory = [SYSTEM]
        assert opener.rl_up_or_unknown() is True, "shared cache should still be stale True inside SEEN_TTL_S"

        shell.session_signal(11, True)
        assert "app: session shown, in front" in said, said
        assert seen.count("_to_front") == 1, seen
        assert any(name == "SetForegroundWindow" for name, _ in user32.calls), user32.calls

        # Unknown process inventory (empty enumeration): still counts as running -> flash only, no front.
        user32.calls.clear()
        said.clear()
        os_state.inventory = []
        shell.session_signal(12, True)
        assert "app: session shown, Rocket League running, flash only" in said, said
        assert not {"SetWindowPos", "SetForegroundWindow"} & {n for n, _ in user32.calls}, user32.calls
    finally:
        opener._reset_rl_state()


def test_fronted_runs_records_only_actual_front_outcomes(monkeypatch):
    """_fronted_runs records a run only when _to_front() returns 'front' or 'top'; fullscreen, running RL,
    and refused foreground leave the run unrecorded so a later signal for the same run can front."""
    os_state = _setup_fake_os(monkeypatch, with_handle=False)
    try:
        shell, user32, said, seen, state = _make_fake_shell(monkeypatch, fullscreen=True, grant=True)
        os_state.inventory = [SYSTEM]

        # 1. Fullscreen app in front: flash only, NOT recorded -> second signal after fullscreen clears fronts once.
        shell.session_signal(21, True)
        assert said[-1] == "app: session shown, full-screen app in front, flash only", said
        assert seen.count("_to_front") == 0
        state.fullscreen = False
        shell.session_signal(21, True)
        assert said[-1] == "app: session shown, in front", said
        assert seen.count("_to_front") == 1
        shell.session_signal(21, True)  # Duplicate after real front: stays flash only.
        assert seen.count("_to_front") == 1

        # 2. Rocket League running: flash only, NOT recorded -> second signal after RL exits fronts ('top') once.
        os_state.inventory = [SYSTEM, GAME]
        user32.grant, user32.top = False, True
        shell.session_signal(22, True)
        assert said[-1] == "app: session shown, Rocket League running, flash only", said
        assert seen.count("_to_front") == 1
        os_state.inventory = [SYSTEM]
        shell.session_signal(22, True)
        assert said[-1] == "app: session shown, on top", said
        assert seen.count("_to_front") == 2
        shell.session_signal(22, True)  # Duplicate after 'top': stays flash only.
        assert seen.count("_to_front") == 2

        # 3. Front refused: flash only, NOT recorded -> later signal when foreground succeeds fronts once.
        user32.grant, user32.top = False, False
        shell.session_signal(23, True)
        assert said[-1] == "app: session shown, front refused, flash only", said
        assert seen.count("_to_front") == 3
        user32.grant = True
        shell.session_signal(23, True)
        assert said[-1] == "app: session shown, in front", said
        assert seen.count("_to_front") == 4
        shell.session_signal(23, True)  # Duplicate after 'front': stays flash only.
        assert seen.count("_to_front") == 4
    finally:
        opener._reset_rl_state()


def test_ipc_session_again_message_and_relaunch_rearms_app_front(tmp_path, monkeypatch):
    """Pipe edge cases: signal_session and signal_session_again return False without raising when no
    app listens; real pipe delivery preserves valid session/quit messages, ignores malformed lines (including empty,
    non-ASCII digits like '²' and '４２') with a once-logged warn without stopping the listener, and re-arms front."""
    # App not running and malformed ids never raise
    gone_dir = tmp_path / "NoApp"
    gone_pipe = rf"\\.\pipe\test-latency-gone-{os.getpid()}"
    assert app.signal_session(42, dir=gone_dir, pipe=gone_pipe) is False
    assert app.signal_session_again(42, dir=gone_dir, pipe=gone_pipe) is False
    assert app.signal_session("bad-id", dir=gone_dir, pipe=gone_pipe) is False
    assert app.signal_session_again("bad-id", dir=gone_dir, pipe=gone_pipe) is False

    # Real pipe listener routed to a fake _App shell
    os_state = _setup_fake_os(monkeypatch, with_handle=False)
    os_state.inventory = [SYSTEM]
    shell, user32, said, seen, _ = _make_fake_shell(monkeypatch, fullscreen=False, grant=True)
    inst = tmp_path / "inst"
    pipe = rf"\\.\pipe\test-latency-{os.getpid()}"
    got_session: list[tuple[int, bool]] = []
    got_again: list[int] = []
    got_quit: list[bool] = []
    logs: list[str] = []
    ev_session = threading.Event()
    ev_again = threading.Event()
    ev_quit = threading.Event()

    def on_session(sid, signed_in=True):
        got_session.append((sid, signed_in))
        shell.session_signal(sid, signed_in)
        ev_session.set()

    def on_session_again(sid):
        got_again.append(sid)
        shell.session_again(sid)
        ev_again.set()

    def on_quit():
        got_quit.append(True)
        ev_quit.set()

    logutil.reset()
    logutil.set_sink(logs.append)
    assert app.acquire_or_signal(
        inst, lambda: None, pipe=pipe,
        on_session=on_session, on_session_again=on_session_again, on_quit=on_quit,
    ) == "acquired"
    try:
        # Unknown run (e.g. app restarted between first signal and relaunch): clean no-op, no show/flash/front.
        ev_again.clear()
        assert app.signal_session_again(7, dir=inst, pipe=pipe) is True
        assert ev_again.wait(5.0), "session again did not arrive"
        assert got_again == [7] and seen == [] and said == [], (got_again, seen, said)

        # First close signal fronts once.
        ev_session.clear()
        assert app.signal_session(7, signed_in=True, dir=inst, pipe=pipe) is True
        assert ev_session.wait(5.0)
        assert got_session[-1] == (7, True) and seen.count("_to_front") == 1, (got_session, seen)

        # Duplicate signal ("session 7 out") still parses signed_in=False and only flashes (already fronted).
        ev_session.clear()
        assert app.signal_session(7, signed_in=False, dir=inst, pipe=pipe) is True
        assert ev_session.wait(5.0)
        assert got_session[-1] == (7, False) and seen.count("_to_front") == 1, (got_session, seen)

        # Malformed messages (including empty and non-ASCII digits) are ignored, logged once, and never kill serve().
        bad_messages = (
            "",
            "session",
            "session ",
            "session x",
            "session 42 bogus",
            "session 42 out again",
            "session -1 again",
            "session \u00b2",
            "session \uff14\uff12",
        )
        for bad in bad_messages:
            assert app._send(inst, pipe, bad, app.OPEN_SECONDS) is True, bad

        # Relaunch message still arrives after malformed lines and clears run 7 without showing or flashing.
        ev_again.clear()
        before_show = seen.count("show_behind")
        assert app.signal_session_again(7, dir=inst, pipe=pipe) is True
        assert ev_again.wait(5.0), "listener stopped after malformed pipe message"
        assert seen.count("show_behind") == before_show
        assert got_session == [(7, True), (7, False)], got_session
        assert got_again == [7, 7], got_again
        warn_lines = [line for line in logs if "warning pipe message:" in line]
        assert len(warn_lines) == 1, logs

        # Real close later fronts run 7 again.
        ev_session.clear()
        assert app.signal_session(7, signed_in=True, dir=inst, pipe=pipe) is True
        assert ev_session.wait(5.0)
        assert seen.count("_to_front") == 2, seen
        assert said.count("app: session shown, in front") == 2, said

        # The quit message still parses and dispatches as before.
        ev_quit.clear()
        assert app.signal_quit(dir=inst, pipe=pipe) is True
        assert ev_quit.wait(5.0), "quit signal did not arrive"
        assert got_quit == [True]
    finally:
        logutil.set_sink(None)
        logutil.reset()
        listener = app._instance.pop("listener", None)
        if listener is not None:
            listener.close()
        held = app._instance.pop("lock", None)
        if held is not None:
            lock.release(held)
        opener._reset_rl_state()


def test_quick_restart_rearms_app_front_and_real_close_signals_within_2s(tmp_path, monkeypatch):
    """End-to-end through watcher._start_replay_fetch + fake _App shell: Stats API connected takes zero
    process snapshots; quick exit fronts within 2 s, relaunch inside 3 s debounce keeps one run and re-arms the app,
    and the later real close signals within 2 s and fronts once more."""
    os_state = _setup_fake_os(monkeypatch, with_handle=True)
    try:
        db_path = tmp_path / "backpost.db"
        demos = tmp_path / "demos"
        demos.mkdir()
        con = db.connect(db_path)
        try:
            wall_epoch = 1764260000.0

            def fake_now_iso():
                return datetime.fromtimestamp(wall_epoch + os_state.now, timezone.utc).isoformat(timespec="seconds")

            monkeypatch.setattr(timeutil, "now_iso", fake_now_iso, raising=False)
            monkeypatch.setattr(epic, "signed_in", lambda: True)
            monkeypatch.setattr(epic, "session", lambda: {
                "account_id": "b130testacct", "access_token": "tok", "display_name": "Player One",
            })
            history_calls: list[float] = []
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: history_calls.append(os_state.now) or [])
            monkeypatch.setattr(replay_fetch, "CLOSING", set())
            monkeypatch.setattr(watcher, "_send_failed", {})

            shell, _user32, said, seen, _ = _make_fake_shell(monkeypatch, fullscreen=False, grant=True)
            signal_times: list[float] = []

            def deliver_session(sid, signed_in=True, **kwargs):
                signal_times.append(os_state.now)
                shell.session_signal(int(sid), signed_in)
                return True

            def deliver_again(sid, **kwargs):
                shell.session_again(int(sid))
                return True

            monkeypatch.setattr(app_signal, "signal_session", deliver_session, raising=False)
            monkeypatch.setattr(app_signal, "signal_session_again", deliver_again, raising=False)

            client = types.SimpleNamespace(
                connected=True,
                overlay_phase=lambda: "menu",
                in_freeplay=lambda: False,
                on_connection=None,
            )
            cfg = types.SimpleNamespace(data_dir=str(tmp_path / "data"), playlists=[11, 13], psynet_build="test-build")
            fetcher = _start_wired_fetcher(
                cfg, con, demos, client,
                clock=lambda: os_state.now,
                rl_started=lambda: wall_epoch + 90.0,
                monkeypatch=monkeypatch,
            )

            # While Stats API is connected: zero process snapshots across ticks.
            for _ in range(4):
                fetcher.tick(os_state.now)
                os_state.now += 2.0
            assert os_state.snapshots == 0, (
                f"expected zero process snapshots while Stats API connected, got {os_state.snapshots}"
            )
            sid = int(con.execute("SELECT id FROM rl_sessions ORDER BY id DESC LIMIT 1").fetchone()[0])
            db.insert_match(con, "B1300003000040008000000000000003", fake_now_iso(), "2v2", 11, 2, 1, 1, "win", "rules")
            con.commit()

            # First exit: quick restart (relaunch inside 3 s debounce).
            exit1 = os_state.now
            os_state.inventory = [SYSTEM]
            client.connected = False
            client.on_connection(False)
            fetcher.tick(os_state.now)
            assert len(signal_times) == 1 and signal_times[0] - exit1 <= 2.0, signal_times
            assert seen.count("_to_front") == 1, seen

            # Relaunch inside 3 s debounce: single run kept, no PsyNet fetch, app front re-armed.
            os_state.now = round(os_state.now + 1.0, 6)
            os_state.inventory = [SYSTEM, GAME]
            client.connected = True
            client.on_connection(True)
            fetcher.tick(os_state.now)
            assert history_calls == [], history_calls
            rows = con.execute("SELECT id, state FROM rl_sessions ORDER BY id").fetchall()
            assert rows == [(sid, "playing")], rows

            # Real close later: signals within 2 s and fronts a second time (one front per real close).
            os_state.now += 10.0
            exit2 = os_state.now
            os_state.inventory = [SYSTEM]
            client.connected = False
            client.on_connection(False)
            fetcher.tick(os_state.now)
            assert len(signal_times) == 2 and signal_times[1] - exit2 <= 2.0, signal_times
            assert seen.count("_to_front") == 2, seen
            assert said.count("app: session shown, in front") == 2, said

            # Debounce completes -> close fetch runs once; advance_sessions does not front a third time.
            while os_state.now - exit2 < replay_fetch.RL_CLOSE_DEBOUNCE_S + 1.0:
                os_state.now = round(os_state.now + fetcher._sleep_s(), 6)
                fetcher.tick(os_state.now)
            watcher.advance_sessions(cfg, con, fetcher=fetcher)
            assert len(history_calls) == 1 and seen.count("_to_front") == 2, (history_calls, seen)
        finally:
            con.close()
    finally:
        opener._reset_rl_state()
        replay_fetch.CLOSING.clear()


def test_confirmed_exit_stops_fast_fresh_snapshots_and_returns_to_normal_rate(tmp_path, monkeypatch):
    """Once the 3 s close debounce confirms an exit after a Stats API drop, _fast_until is cleared so
    the fetcher returns to opener.shared_checks() and RL_CHECK_S instead of taking 0.5 s fresh snapshots for ~57 s."""
    os_state = _setup_fake_os(monkeypatch, with_handle=True)
    try:
        db_path = tmp_path / "backpost.db"
        demos = tmp_path / "demos"
        demos.mkdir()
        con = db.connect(db_path)
        try:
            wall_epoch = 1764260000.0
            monkeypatch.setattr(
                timeutil, "now_iso",
                lambda: datetime.fromtimestamp(wall_epoch + os_state.now, timezone.utc).isoformat(timespec="seconds"),
                raising=False,
            )
            monkeypatch.setattr(epic, "signed_in", lambda: True)
            monkeypatch.setattr(epic, "session", lambda: {
                "account_id": "b130testacct", "access_token": "tok", "display_name": "Player One",
            })
            history_calls: list[float] = []
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: history_calls.append(os_state.now) or [])
            monkeypatch.setattr(replay_fetch, "CLOSING", set())
            monkeypatch.setattr(watcher, "_send_failed", {})
            monkeypatch.setattr(app_signal, "signal_session", lambda *a, **k: True, raising=False)

            client = types.SimpleNamespace(
                connected=True,
                overlay_phase=lambda: "menu",
                in_freeplay=lambda: False,
                on_connection=None,
            )
            cfg = types.SimpleNamespace(data_dir=str(tmp_path / "data"), playlists=[11, 13], psynet_build="test-build")
            fetcher = _start_wired_fetcher(
                cfg, con, demos, client,
                clock=lambda: os_state.now,
                rl_started=lambda: wall_epoch + 90.0,
                monkeypatch=monkeypatch,
            )

            # Game runs with Stats API connected -> zero process snapshots.
            fetcher.tick(os_state.now)
            assert os_state.snapshots == 0

            # Stats API disconnects and Rocket League exits -> enters fast post-drop window + 3 s debounce.
            os_state.now += 1.0
            exit_t = os_state.now
            os_state.inventory = [SYSTEM]
            client.connected = False
            client.on_connection(False)
            fetcher.tick(os_state.now)

            # Advance until debounce confirms exit and the close fetch runs.
            while not history_calls and os_state.now - exit_t < 10.0:
                os_state.now = round(os_state.now + fetcher._sleep_s(), 6)
                fetcher.tick(os_state.now)
            assert len(history_calls) == 1, history_calls

            # Advance 50 s (still inside the old 60 s RL_FAST_WINDOW_S) through the real _run loop and count snapshots.
            snaps_before = os_state.snapshots
            confirm_t = os_state.now

            def stop_after_50s(now, _t, _woken):
                if now - confirm_t >= 50.0:
                    fetcher.stop()

            fetcher._wake = _RecordingWake(os_state, on_wait=stop_after_50s)
            thread = threading.Thread(target=fetcher._run, daemon=True)
            thread.start()
            thread.join(5.0)
            assert not thread.is_alive()

            delta_snaps = os_state.snapshots - snaps_before
            max_shared = int(50.0 / opener.NOT_SEEN_TTL_S) + 1
            assert delta_snaps <= max_shared, (
                f"expected at most {max_shared} shared snapshots in 50 s after confirmed exit, got {delta_snaps}"
            )
        finally:
            con.close()
    finally:
        opener._reset_rl_state()
        replay_fetch.CLOSING.clear()


def test_relaunch_releases_signal_lock_before_pipe_send_and_never_raises(tmp_path, monkeypatch):
    """_on_rl_relaunch resets app_opened_at inside _signal_lock, releases the lock before calling
    app_signal.signal_session_again (so another thread can signal without waiting on a slow pipe), and logs+swallows
    errors."""
    os_state = _setup_fake_os(monkeypatch, with_handle=True)
    try:
        db_path = tmp_path / "backpost.db"
        con1 = db.connect(db_path)
        con2 = db.connect(db_path)
        try:
            wall_iso = "2026-11-27T12:00:00+00:00"
            sid1 = con1.execute(
                "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, NULL, 'playing', ?)",
                (wall_iso, wall_iso),
            ).lastrowid
            sid2 = con1.execute(
                "INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) "
                "VALUES (?, NULL, 'playing', NULL)",
                (wall_iso,),
            ).lastrowid
            db.insert_match(
                con1, "B1320001000040008000000000000001", "2026-11-27T12:05:00+00:00",
                "2v2", 11, 3, 1, 1, "win", "rules",
            )
            con1.commit()
            monkeypatch.setattr(watcher, "_send_failed", {})

            again_entered = threading.Event()
            again_release = threading.Event()
            closing_done = threading.Event()
            sent_sessions: list[int] = []

            def blocking_again(sid, *_a, **_k):
                again_entered.set()
                again_release.wait(5.0)
                return True

            monkeypatch.setattr(app_signal, "signal_session_again", blocking_again, raising=False)
            monkeypatch.setattr(
                app_signal, "signal_session",
                lambda sid, *_a, **_k: sent_sessions.append(int(sid)) or True,
                raising=False,
            )
            monkeypatch.setattr(epic, "signed_in", lambda: True)

            t1 = threading.Thread(target=watcher._on_rl_relaunch, args=(str(db_path), sid1), daemon=True)
            t1.start()
            assert again_entered.wait(5.0), "signal_session_again was not entered"
            try:
                # DB reset already committed before the pipe send runs.
                row = con2.execute("SELECT app_opened_at FROM rl_sessions WHERE id = ?", (sid1,)).fetchone()
                assert row == (None,), row

                # Another thread needing _signal_lock proceeds immediately while signal_session_again is blocked.
                os_state.inventory = [SYSTEM]

                def run_closing():
                    own = db.connect(db_path)
                    try:
                        watcher.signal_closing(own, sid2)
                    finally:
                        own.close()
                    closing_done.set()

                t2 = threading.Thread(target=run_closing, daemon=True)
                t2.start()
                assert closing_done.wait(2.0), "_signal_lock was still held during signal_session_again"
                t2.join(5.0)
                assert sent_sessions == [sid2], sent_sessions
            finally:
                again_release.set()
                t1.join(5.0)

            # A raising signal_session_again logs a warn and never raises; DB reset still commits.
            con1.execute("UPDATE rl_sessions SET app_opened_at = ? WHERE id = ?", (wall_iso, sid1))
            con1.commit()
            logs: list[str] = []
            logutil.set_sink(logs.append)
            try:
                def failing_again(_sid, *_a, **_k):
                    raise RuntimeError("pipe boom")

                monkeypatch.setattr(app_signal, "signal_session_again", failing_again, raising=False)
                watcher._on_rl_relaunch(str(db_path), sid1)
            finally:
                logutil.set_sink(None)
            row = con1.execute("SELECT app_opened_at FROM rl_sessions WHERE id = ?", (sid1,)).fetchone()
            assert row == (None,), row
            assert any("app front reset signal" in line and "pipe boom" in line for line in logs), logs
        finally:
            con1.close()
            con2.close()
    finally:
        opener._reset_rl_state()


def test_fetch_loop_follows_rl_check_cadence_and_wakes_immediately(tmp_path, monkeypatch):
    """driving the real ReplayFetcher._run loop proves waits follow RL_CHECK_S = 1.5 s (catching an
    exit right after a check within 1.5 s, not 2.0 s) and a wake() ends the wait at once."""
    os_state = _setup_fake_os(monkeypatch, with_handle=False)
    try:
        db_path = tmp_path / "backpost.db"
        demos = tmp_path / "demos"
        demos.mkdir()
        con = db.connect(db_path)
        try:
            wall_epoch = 1764260000.0

            def fake_now_iso():
                return datetime.fromtimestamp(wall_epoch + os_state.now, timezone.utc).isoformat(timespec="seconds")

            monkeypatch.setattr(timeutil, "now_iso", fake_now_iso, raising=False)
            monkeypatch.setattr(epic, "signed_in", lambda: True)
            monkeypatch.setattr(epic, "session", lambda: {
                "account_id": "b132testacct", "access_token": "tok", "display_name": "Player One",
            })
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [])
            monkeypatch.setattr(replay_fetch, "CLOSING", set())
            monkeypatch.setattr(watcher, "_send_failed", {})

            signals: list[tuple[int, float]] = []
            monkeypatch.setattr(
                app_signal, "signal_session",
                lambda sid, *_a, **_k: signals.append((int(sid), os_state.now)) or True,
                raising=False,
            )

            # Part A: no live client -> _run waits match RL_CHECK_S (1.5 s) so an exit at t+0.01 signals at t+1.50.
            cfg = types.SimpleNamespace(data_dir=str(tmp_path / "data"), playlists=[11, 13], psynet_build="test-build")
            fetcher = _start_wired_fetcher(
                cfg, con, demos, None,
                clock=lambda: os_state.now,
                rl_started=lambda: wall_epoch + 90.0,
                monkeypatch=monkeypatch,
            )
            fetcher.tick(os_state.now)
            db.insert_match(con, "B1320002000040008000000000000002", fake_now_iso(), "2v2", 11, 2, 1, 1, "win", "rules")
            con.commit()

            os_state.now = round(os_state.now + 0.01, 6)
            exit_t = os_state.now
            os_state.inventory = [SYSTEM]
            turns = [0]

            def stop_on_signal_a(_now, _t, _woken):
                turns[0] += 1
                if signals or turns[0] >= 10:
                    fetcher.stop()

            wake_a = _RecordingWake(os_state, on_wait=stop_on_signal_a)
            fetcher._wake = wake_a
            thread = threading.Thread(target=fetcher._run, daemon=True)
            thread.start()
            try:
                thread.join(5.0)
                assert not thread.is_alive(), "_run did not finish (waited on something other than _wake)"
            finally:
                fetcher.stop()
                thread.join(2.0)

            assert len(signals) == 1, signals
            latency = signals[0][1] - exit_t
            assert latency <= replay_fetch.RL_CHECK_S, (
                f"expected exit within RL_CHECK_S ({replay_fetch.RL_CHECK_S} s), got {latency:.2f} s; "
                f"waits={wake_a.waits}"
            )

            # Part B: live disconnect calls wake() -> _run wakes immediately with 0 s wait.
            signals.clear()
            os_state.inventory = [SYSTEM, GAME]
            os_state.now += opener.NOT_SEEN_TTL_S + 5.0
            client = types.SimpleNamespace(
                connected=True,
                overlay_phase=lambda: "menu",
                in_freeplay=lambda: False,
                on_connection=None,
            )
            fetcher2 = _start_wired_fetcher(
                cfg, con, demos, client,
                clock=lambda: os_state.now,
                rl_started=lambda: wall_epoch + os_state.now,
                monkeypatch=monkeypatch,
            )
            fetcher2.tick(os_state.now)
            db.insert_match(con, "B1320003000040008000000000000003", fake_now_iso(), "2v2", 11, 2, 1, 1, "win", "rules")
            con.commit()

            os_state.now = round(os_state.now + 0.01, 6)
            exit_b = os_state.now
            os_state.inventory = [SYSTEM]
            turns_b = [0]

            def stop_on_signal_b(_now, _t, _woken):
                turns_b[0] += 1
                if signals or turns_b[0] >= 10:
                    fetcher2.stop()

            wake_b = _RecordingWake(os_state, on_wait=stop_on_signal_b)
            fetcher2._wake = wake_b
            client.connected = False
            client.on_connection(False)
            thread2 = threading.Thread(target=fetcher2._run, daemon=True)
            thread2.start()
            try:
                thread2.join(5.0)
                assert not thread2.is_alive(), "_run did not wake on live disconnect"
            finally:
                fetcher2.stop()
                thread2.join(2.0)

            assert len(signals) == 1 and signals[0][1] == exit_b, (signals, exit_b, wake_b.waits)
            assert wake_b.waits and wake_b.waits[0][1] is True, wake_b.waits
        finally:
            con.close()
    finally:
        opener._reset_rl_state()
        replay_fetch.CLOSING.clear()


def test_fast_window_after_live_drop_bounds_snapshots_then_returns_to_normal(tmp_path, monkeypatch):
    """after one Stats API drop while Rocket League keeps running (no held handle), process snapshots
    during RL_FAST_WINDOW_S (60 s) are bounded at <= 121, and normal RL_CHECK_S (1.5 s) cadence resumes afterwards."""
    os_state = _setup_fake_os(monkeypatch, with_handle=False)
    try:
        db_path = tmp_path / "backpost.db"
        demos = tmp_path / "demos"
        demos.mkdir()
        con = db.connect(db_path)
        try:
            wall_epoch = 1764260000.0
            monkeypatch.setattr(
                timeutil, "now_iso",
                lambda: datetime.fromtimestamp(wall_epoch + os_state.now, timezone.utc).isoformat(timespec="seconds"),
                raising=False,
            )
            monkeypatch.setattr(epic, "signed_in", lambda: True)
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [])
            monkeypatch.setattr(replay_fetch, "CLOSING", set())

            client = types.SimpleNamespace(
                connected=True,
                overlay_phase=lambda: "menu",
                in_freeplay=lambda: False,
                on_connection=None,
            )
            cfg = types.SimpleNamespace(data_dir=str(tmp_path / "data"), playlists=[11, 13], psynet_build="test-build")
            fetcher = _start_wired_fetcher(
                cfg, con, demos, client,
                clock=lambda: os_state.now,
                rl_started=lambda: wall_epoch + 90.0,
                monkeypatch=monkeypatch,
            )

            fetcher.tick(os_state.now)
            assert os_state.snapshots == 0

            # Live drops while Rocket League keeps running (no handle held).
            os_state.now = round(os_state.now + 1.0, 6)
            drop_t = os_state.now
            window_end = round(drop_t + replay_fetch.RL_FAST_WINDOW_S, 6)
            tail_s = 15.0
            stop_at = round(window_end + tail_s, 6)
            snaps_at_end: list[int] = []

            def on_wait(now, _t, _woken):
                if not snaps_at_end and now > window_end:
                    snaps_at_end.append(os_state.snapshots)
                if now >= stop_at:
                    fetcher.stop()

            fetcher._wake = _RecordingWake(os_state, on_wait=on_wait)
            client.connected = False
            client.on_connection(False)
            thread = threading.Thread(target=fetcher._run, daemon=True)
            thread.start()
            try:
                thread.join(5.0)
                assert not thread.is_alive()
            finally:
                fetcher.stop()
                thread.join(2.0)

            assert len(snaps_at_end) == 1, snaps_at_end
            in_window = snaps_at_end[0]
            after_window = os_state.snapshots - in_window
            max_tail = int(tail_s / replay_fetch.RL_CHECK_S) + 1
            assert 1 <= in_window <= 121, f"expected 1..121 snapshots in 60 s fast window, got {in_window}"
            assert after_window <= max_tail, (
                f"expected normal RL_CHECK_S cadence (<= {max_tail} snapshots in {tail_s} s), got {after_window}"
            )
        finally:
            con.close()
    finally:
        opener._reset_rl_state()
        replay_fetch.CLOSING.clear()
