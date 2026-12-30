"""The status chip is an On/Off button. Off stops the engine at once (a live
match too: the user's click is the order), is stored, and holds after an app restart, a PC restart and an update; a
Rocket League start does not end it, only the user's On does. The tray shows the same state. No user-visible word
says "watch" (the internal names, such as the state `watching`, stay).

No real engine: the supervisor's _launch is replaced by a fake engine process (as tests/test_pause_resume.py); the
Rocket League check and the clock are injected. The stored choice lives in this test's own LOCALAPPDATA
(tests/conftest.py _isolated_localappdata). The drawn chip: tests/test_on_off_slow.py."""
import json
import re
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app as rapp
from backpost import app_engine, app_settings, brand, frozen
from helpers_node_ts import run_ts

WAIT = 30.0  # generous bound for the runner threads; never a timing assertion
WATCH = re.compile(r"watch", re.I)
STATES = ("starting", "watching", "off", "restarting", "stopping", "paused", "locked", "config_error", "database_error",
          "schema_newer", "schema_backup_failed", "database_unavailable", "crashed", "stopped")


def until(check, limit=WAIT):
    """Wait for `check()` to be true (a thread's work), up to a long limit; never a timing assertion."""
    done = threading.Event()
    for _ in range(int(limit / 0.01)):
        if check():
            return True
        done.wait(0.01)
    return bool(check())


class _Stdin:
    def __init__(self, proc):
        self.proc = proc

    def write(self, data):
        self.proc.got.append(data)
        if b"stop" in data:
            self.proc.exit(0)

    def flush(self):
        pass

    def close(self):
        pass


class _Proc:
    """The engine process: runs until `stop` arrives on stdin (or exit() is called)."""

    def __init__(self):
        self.done = threading.Event()
        self.returncode = None
        self.got = []
        self.stdin = _Stdin(self)

    def exit(self, code):
        if self.returncode is None:
            self.returncode = code
        self.done.set()

    def wait(self, timeout=None):
        if not self.done.wait(WAIT if timeout is None else timeout):
            raise subprocess.TimeoutExpired("fake-engine", timeout)
        return self.returncode

    def kill(self):
        self.exit(1)


class _Rig:
    """A Supervisor with a fake engine, a settable Rocket League answer and a hand-driven clock."""

    def __init__(self, tmp_path, rl=False, on_off=None):
        self.rl, self.now, self.engines = rl, 0.0, []
        self.launched = threading.Semaphore(0)
        self.sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs", clock=lambda: self.now,
                                         sleep=lambda d: None, rl_check=lambda: self.rl, on_off=on_off)
        self.sup._launch = self._launch

    def _launch(self):
        engine = app_engine._Engine(_Proc(), None)
        engine.reader = threading.Thread(target=lambda: None)
        engine.reader.start()
        self.engines.append(engine)
        self.launched.release()
        return engine, "", False

    def started(self):
        assert self.launched.acquire(timeout=WAIT), "the engine did not start"

    def running(self):
        self.sup.start()
        self.started()

    def in_a_match(self):
        """The engine's own lines: watch mode is up and the Stats API link is up (a match is being played)."""
        engine = self.engines[-1]
        self.sup._log("12:00:00 watching C:\\demos (ctrl-c to stop)", engine)
        self.sup._log("12:00:01 live: connected", engine)

    def tick(self, rl):
        """One tray-loop pass: the clock moves past the poll step, the Rocket League check answers `rl`."""
        self.rl = rl
        self.now += app_engine.AUTO_RESUME_POLL_S
        return self.sup.auto_resume()

    def lines(self, prefix="app: "):
        return [line for line in self.sup.lines() if line.startswith(prefix)]


@pytest.fixture
def rig(tmp_path):
    made = []

    def make(**kw):
        r = _Rig(tmp_path, **kw)
        made.append(r)
        return r
    yield make
    for r in made:
        r.sup.quit(5.0)


def _api(sup, tmp_path, live=False):
    api = rapp.Api(sup, tmp_path / "reports", tmp_path / "config.yaml", match_live=lambda: live)
    api.run_checks = lambda: False  # the setup checks read the host; not what these tests look at
    return api


# ---------------------------------------------------------------- the stored choice
def test_the_choice_is_stored_beside_settings_json_and_on_is_the_default():
    path = app_settings.on_off_path()
    assert path.parent == frozen.state_dir(), "the state folder: an update and a PC restart keep it"
    assert not path.exists() and app_settings.off_stored() is False, "a PC that never chose is On"
    assert app_settings.save_on_off(False) is None
    assert json.loads(path.read_text(encoding="utf-8")) == {"on_off": "off"} and app_settings.off_stored() is True
    assert app_settings.save_on_off(True) is None and app_settings.off_stored() is False
    # a file of an older release (no field), another value or a damaged file: On
    for text in ("{}", '{"start_with_windows": "off"}', '{"on_off": "maybe"}', "not json", "[]"):
        path.write_text(text, encoding="utf-8")
        assert app_settings.off_stored() is False, text


def test_a_store_that_fails_reads_on_and_an_off_that_was_not_stored_still_holds(rig):
    def broken():
        raise OSError("no state folder")
    r = rig(on_off=SimpleNamespace(off_stored=broken, save_on_off=lambda on: "disk full"))
    assert r.sup.is_off() is False and r.sup.status().state == "paused", "an unreadable choice is On"
    r.running()
    assert r.sup.turn_off() is True and r.sup.status().state == "off"
    assert r.lines("app: warning") == ["app: warning the Off choice was not stored: disk full"]
    r.sup.start()
    assert len(r.engines) == 1, "the Off holds in this run"


# ---------------------------------------------------------------- the engine
def test_off_is_stored_and_a_new_start_runs_no_engine(rig):
    """Off is stored; a new Supervisor (an app restart, a PC restart, an update: a new process reads
    the stored choice) starts no engine; its state is the held off state."""
    r = rig()
    r.running()
    r.in_a_match()
    assert r.sup.turn_off() is True
    s = r.sup.status()
    assert s.state == "off" and s.label == "Off" and s.rl_connected is False, s
    assert r.engines[0].proc.got == [b"stop\n"] and r.engines[0].proc.returncode == 0, "the engine got its stop"
    assert app_settings.off_stored() is True
    assert r.lines("app: turned") == ["app: turned off (user)"]
    assert r.sup.turn_off() is False, "Off twice: nothing more"
    again = rig()
    assert again.sup.is_off() is True and again.sup.status().state == "off"
    again.sup.start()  # run()'s first start
    assert again.engines == [] and again.sup.status().state == "off"
    assert again.lines("app: engine not started") == ["app: engine not started (start): Off"]


def test_a_rocket_league_start_leaves_off_alone(rig):
    """auto_resume ends a pause when Rocket League starts and any unheld pause after
    STRAY_PAUSE_S; neither ends the user's Off, in this run or after a new start with the stored Off."""
    r = rig(rl=False)
    r.running()
    r.sup.turn_off()
    for answer in (False, True, True, None, False, True):
        assert r.tick(answer) is False, answer
    r.now += app_engine.STRAY_PAUSE_S * 10
    assert r.sup.auto_resume() is False
    assert len(r.engines) == 1 and r.sup.status().state == "off"
    again = rig(rl=True)
    for answer in (True, False, True):
        assert again.tick(answer) is False
    again.now += app_engine.STRAY_PAUSE_S * 10
    assert again.sup.auto_resume() is False and again.engines == []


def test_no_other_start_ends_off(rig, tmp_path):
    """Home's Retry / Restart, a saved setting's restart, the update's restart after a failed install and the
    first start: none starts an engine while Off. No overlay can open: the pill, the sheet and the lobby overlay
    belong to the engine process (watcher.run -> overlay.start), and no engine process runs."""
    r = rig()
    r.running()
    r.sup.turn_off()
    api = _api(r.sup, tmp_path)
    assert api.restart() is True
    assert api._restart_when_free("settings saved") is True  # no match is live: the restart runs now
    assert until(lambda: len(r.lines("app: engine not started")) == 2), r.lines()
    app = rapp._App.__new__(rapp._App)
    app.sup, app.icon = r.sup, None
    rapp._App._update_ends(app, SimpleNamespace(applying=True), None)
    assert len(r.lines("app: engine not started")) == 3, r.lines()
    assert len(r.engines) == 1 and r.sup.status().state == "off"
    assert not r.lines("app: paused"), "a restart while Off is no pause"


def _held_start(rig, problem=None):
    """A start held between its first Off check and its launch (the settings-problem check, hold_config_error's
    `still`) while turn_off runs to its end on this thread: (the rig, turn_off's answer). `problem` is what the check
    answers after the Off (None: the problem is gone, the start goes on to its launch)."""
    r = rig()
    inside, go_on = threading.Event(), threading.Event()

    def still():
        inside.set()  # the start passed its first Off check
        assert go_on.wait(WAIT)
        return problem
    r.sup.hold_config_error("settings.json: unreadable", still)
    start = threading.Thread(target=r.sup.start, kwargs={"source": "page"}, name="test-held-start")
    start.start()
    assert inside.wait(WAIT)
    turned = r.sup.turn_off(source="tray")
    go_on.set()
    start.join(WAIT)
    assert not start.is_alive()
    return r, turned


def test_a_start_that_read_on_does_not_slip_past_an_off(rig):
    """A start (Retry, the restart after a save, auto_resume, the update's end) read On, then the user's
    Off ran to its end (no engine yet, so its stop was quick), then the start went on: it checks Off again under the
    lock that launches. No engine, the state is off, so the chip and the tray agree with the engine and the next
    click is a real On."""
    r, turned = _held_start(rig)
    s = r.sup.status()
    assert turned is True and r.engines == [] and s.state == "off" and s.off is True, s
    assert r.lines("app: engine not started") == ["app: engine not started (page): Off"]
    assert r.sup.turn_on() is True
    r.started()
    assert len(r.engines) == 1


def test_a_settings_problem_from_a_start_does_not_hide_an_off(rig):
    """The held start's problem still stands after the Off: the state stays off (the
    chip reads Off), not the settings problem."""
    r, turned = _held_start(rig, problem="settings.json: unreadable")
    assert turned is True and r.engines == [] and r.sup.status().state == "off"


def test_a_settings_problem_shows_after_on_not_while_off(rig):
    """While Off the chip reads only Off; the user's On asks the held problem again and shows it (no engine)."""
    r = rig()
    r.sup.turn_off()
    r.sup.hold_config_error("settings.json: unreadable", lambda: "settings.json: unreadable")
    assert r.sup.status().state == "off"
    assert r.sup.turn_on() is True
    s = r.sup.status()
    assert s.state == "config_error" and s.last_line == "settings.json: unreadable" and r.engines == [], s


def test_on_stores_on_and_starts_the_engine_as_at_an_app_start(rig):
    r = rig()
    r.running()
    r.sup.turn_off()
    assert r.sup.turn_on() is True
    r.started()
    assert len(r.engines) == 2 and r.sup.status().state in ("starting", "watching")
    assert app_settings.off_stored() is False
    assert r.lines("app: turned") == ["app: turned off (user)", "app: turned on (user)"]
    assert r.sup.turn_on() is False, "On twice: nothing more"
    again = rig()
    again.running()  # the next app start runs the engine again
    assert len(again.engines) == 1


def test_off_in_a_live_match_stops_the_engine_at_once(rig, tmp_path):
    """The user's click is the order. A saved setting waits for the match's end; the Off does not:
    the engine gets its stop at once, its state is the held off state, the restart that waited is dropped (the next
    start reads the saved settings), the app goes on, and On starts the engine again."""
    r = rig()
    r.running()
    r.in_a_match()
    assert r.sup.status().rl_connected is True
    api = _api(r.sup, tmp_path, live=True)
    assert api._restart_when_free("settings saved") is False, "a save waits for the match's end"
    assert api.set_on(False) == {"ok": True, "on": False}
    assert r.engines[0].proc.got == [b"stop\n"] and r.engines[0].proc.returncode == 0
    assert r.sup.status().state == "off"
    assert api.restart_if_due() is False and len(r.engines) == 1, "the waiting restart went with the Off"
    assert r.lines("app: turned") == ["app: turned off (page)"]
    assert api.set_on(True) == {"ok": True, "on": True}
    r.started()
    assert len(r.engines) == 2 and r.lines("app: turned") == ["app: turned off (page)", "app: turned on (page)"]


def test_set_on_takes_a_boolean_only(rig, tmp_path):
    r = rig()
    r.running()
    api = _api(r.sup, tmp_path)
    for bad in ("false", 0, None, 1):
        assert api.set_on(bad) == {"ok": False, "on": True}, bad
    assert len(r.engines) == 1 and r.engines[0].proc.got == [] and r.lines("app: turned") == []


def test_an_on_while_an_update_installs_starts_no_engine(rig, tmp_path):
    """An On between the update's held stop and its quit is stored but starts no engine during the
    install (as restart_if_due); a failed install's end starts it, and the new version reads the stored On."""
    r = rig()
    r.running()
    r.sup.turn_off()
    api = _api(r.sup, tmp_path)
    api._updater = SimpleNamespace(applying=True)
    r.sup.stop(30.0, hold=True)  # the update's held stop (app._App._update)
    assert api.set_on(True) == {"ok": True, "on": True}
    assert app_settings.off_stored() is False and len(r.engines) == 1
    assert r.lines("app: turned on") == ["app: turned on (page); the engine starts after the update"]
    r.now += app_engine.STRAY_PAUSE_S * 10
    assert r.tick(True) is False and r.tick(False) is False and r.tick(True) is False and len(r.engines) == 1
    app = rapp._App.__new__(rapp._App)
    app.sup, app.icon = r.sup, None
    rapp._App._update_ends(app, api._updater, None)  # the install failed: this version runs on
    r.started()
    assert len(r.engines) == 2


def test_sign_out_restarts_the_engine_by_itself_and_starts_nothing_while_off(rig, tmp_path, monkeypatch):
    """The Epic sign-out restarts the engine by itself when it is free (as an account
    pick) and the reply asks for nothing: "Signed out." While Off the same restart starts no engine."""
    from backpost import epic
    monkeypatch.setattr(epic, "sign_out", lambda: None)
    r = rig()
    r.running()
    api = _api(r.sup, tmp_path)
    assert api.replays_sign_out() == {"ok": True, "message": "Signed out."}
    r.started()
    assert r.engines[0].proc.got == [b"stop\n"] and len(r.engines) == 2
    assert until(lambda: r.sup.status().state == "starting")
    r.sup.turn_off()
    assert api.replays_sign_out() == {"ok": True, "message": "Signed out."}
    assert until(lambda: r.lines("app: engine not started") == ["app: engine not started (settings restart): Off"])
    assert len(r.engines) == 2 and r.sup.status().state == "off" and r.sup.is_off() is True


def test_the_account_reply_names_the_restart_only_while_on(rig, tmp_path, monkeypatch):
    """The account pick restarts the engine by itself: "Saved. Backpost restarts with your account." While
    Off nothing restarts, so the reply is "Saved." and no engine starts."""
    from backpost import config
    config.write_default(tmp_path / "config.yaml")
    r = rig()
    r.running()
    api = _api(r.sup, tmp_path)
    monkeypatch.setattr(api, "_roster_candidates", lambda cfg: [{"id": "Epic:me"}])
    assert api.pick_account("Epic:me") == {"ok": True, "message": f"Saved. {brand.NAME} restarts with your account."}
    r.started()
    r.sup.turn_off()
    assert api.pick_account("Epic:me") == {"ok": True, "message": "Saved."}
    assert until(lambda: len(r.lines("app: engine not started")) == 1) and len(r.engines) == 2


def test_the_nightly_backup_task_reads_no_on_off_choice(tmp_path, monkeypatch):
    """The nightly backup task (`Backpost.exe backup`) makes a Supervisor only for its log
    writer; it reads no on-off.json (that is the app's). It still runs while Off (it records no match)."""
    import backpost.__main__ as main_mod
    from backpost import app_log, config
    monkeypatch.setattr(frozen, "data_root", lambda *a: tmp_path)
    monkeypatch.setattr(app_log, "_logs_dir", lambda root: tmp_path / "logs")

    def no_settings(path, **k):
        raise config.ConfigError("no settings here")
    monkeypatch.setattr(config, "load", no_settings)
    assert app_settings.save_on_off(False) is None  # the user's Off stands
    read = []
    monkeypatch.setattr(app_settings, "off_stored", lambda: read.append(1) or True)
    assert main_mod.run_backup() == 1
    text = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "logs").glob("engine-*.txt"))
    assert read == [] and "backup: nightly run" in text and "backup: warning: skipped, no settings here" in text, text


# ---------------------------------------------------------------- the tray
class _Item:
    def __init__(self, text, action, **kw):
        self.text, self.action, self.kw = text, action, kw

    def shown(self):
        return self.kw.get("visible", lambda _item: True)(self)


class _Menu:
    SEPARATOR = object()

    def __init__(self, *items):
        self.items = items


class _Icon:
    def __init__(self, name, image, title, menu):
        self.title, self.menu, self.updates = title, menu, 0

    def update_menu(self):
        self.updates += 1


def _tray(sup, api=None):
    a = rapp._App.__new__(rapp._App)
    a.pystray = SimpleNamespace(Menu=_Menu, MenuItem=_Item, Icon=_Icon)
    a.sup, a.api = sup, api
    a.show = a.open_latest = a.quit = lambda *_: None
    a.has_latest = lambda *_: False
    return a


def _shown(icon):
    return [i.text for i in icon.menu.items if i is not _Menu.SEPARATOR and i.shown()]


def test_tray_item_and_title_follow_the_switch(rig, tmp_path):
    """The tray shows the state: the title Backpost - On / Backpost - Off and one item, Turn off while
    On, Turn on while Off. A click runs the chip's switch; an item of a menu drawn before a change does what its own
    words say (Turn off never turns it On)."""
    r = rig()
    r.running()
    r.in_a_match()
    a = _tray(r.sup, _api(r.sup, tmp_path))
    icon = rapp._App.build_icon(a)
    assert icon.title == f"{brand.NAME} - On"
    assert _shown(icon) == [
        f"Open {brand.NAME}", rapp.TRAY_OPEN_LATEST, "Turn off",
        rapp.TRAY_DISPLAY_SCALE, rapp.TRAY_RESET_POSITION,
        f"Quit {brand.NAME}",
    ]
    off = next(i for i in icon.menu.items if getattr(i, "text", None) == "Turn off")
    on = next(i for i in icon.menu.items if getattr(i, "text", None) == "Turn on")
    switching = lambda: any(t.name.startswith("backpost-turn-") for t in threading.enumerate())  # noqa: E731
    off.action()
    assert until(lambda: r.sup.status().state == "off" and not switching())
    assert a._tray_title() == f"{brand.NAME} - Off"
    assert _shown(icon) == [
        f"Open {brand.NAME}", rapp.TRAY_OPEN_LATEST, "Turn on",
        rapp.TRAY_DISPLAY_SCALE, rapp.TRAY_RESET_POSITION,
        f"Quit {brand.NAME}",
    ]
    assert app_settings.off_stored() is True and r.lines("app: turned") == ["app: turned off (tray)"]
    off.action()  # a stale Turn off: still Off
    assert until(lambda: not switching())
    assert r.sup.is_off() is True and r.lines("app: turned") == ["app: turned off (tray)"]
    on.action()
    r.started()
    assert until(lambda: r.lines("app: turned") == ["app: turned off (tray)", "app: turned on (tray)"]), r.lines()
    assert len(r.engines) == 2 and r.sup.is_off() is False
    assert a._tray_title() == f"{brand.NAME} - Starting"
    r.in_a_match()
    assert a._tray_title() == f"{brand.NAME} - On"


def test_a_tray_switch_that_fails_is_one_app_log_line(rig, tmp_path, monkeypatch):
    """The tray item's thread runs the switch; an error in it (an engine stop that raised) reaches the
    app log (the engine log of the day), not only the thread's excepthook."""
    r = rig()
    r.running()
    a = _tray(r.sup, _api(r.sup, tmp_path))
    hooked = []
    monkeypatch.setattr(threading, "excepthook", lambda args: hooked.append(args))

    def broken(**_kw):
        raise OSError("job object gone")
    monkeypatch.setattr(r.sup, "turn_off", broken)
    monkeypatch.setattr(r.sup, "turn_on", broken)
    a.turn_off()
    a.turn_on()
    want = ["app: warning tray Turn off: OSError: job object gone", "app: warning tray Turn on: OSError: job object gone"]
    assert until(lambda: sorted(r.lines("app: warning tray")) == want), r.lines()
    log = "".join(p.read_text(encoding="utf-8") for p in (tmp_path / "logs").glob("engine-*.txt"))
    assert all(line in log for line in want) and hooked == [], (log, hooked)


class _Ticks:
    """quitting stand-in: wait() returns False `n` times (one tray pass each), then True."""

    def __init__(self, n, on_tick):
        self.n, self.on_tick, self.i = n, on_tick, 0

    def wait(self, _s):
        if self.i >= self.n:
            return True
        self.on_tick(self.i)
        self.i += 1
        return False


def test_tray_loop_rebuilds_the_menu_when_the_switch_changes():
    """The tray loop rebuilds the menu only on a change, the switch now one of them, and sets the title."""
    offs = [False, False, True, True, False]
    cur = {}
    sup = SimpleNamespace(is_off=lambda: cur["off"], auto_resume=lambda: False,
                          status=lambda: app_engine.Status(state="off" if cur["off"] else "watching"))
    a = _tray(sup)
    a.icon = _Icon(brand.NAME, None, "", None)
    titles = []
    a.quitting = _Ticks(len(offs), lambda i: (cur.update(off=offs[i]), titles.append(a.icon.title)))
    a._tray_menu_open = lambda: False
    a.watch_tooltip()
    titles.append(a.icon.title)
    assert a.icon.updates == 3, a.icon.updates  # the first pass, the Off, the On
    assert titles[1:] == [f"{brand.NAME} - On", f"{brand.NAME} - On", f"{brand.NAME} - Off", f"{brand.NAME} - Off",
                          f"{brand.NAME} - On"], titles


# ---------------------------------------------------------------- the words
def test_no_user_visible_engine_or_tray_word_says_watch(rig, tmp_path, monkeypatch):
    """The status labels, the tray (titles and items), the notice at window close and the replies
    say no "watch"; the On/Off words are fixed."""
    texts = {f"label {s}": app_engine.Status(state=s).label for s in STATES}
    texts["label no replay folder"] = app_engine.Status(state="watching", replay_folder_missing=True).label
    texts["label restarting"] = app_engine.Status(state="restarting", restart_in=8).label
    for state in STATES:
        tray = _tray(SimpleNamespace(status=lambda state=state: app_engine.Status(state=state), is_off=lambda: False))
        texts[f"tray title {state}"] = tray._tray_title()
    r = rig()
    icon = rapp._App.build_icon(_tray(r.sup))

    def _all_texts(menu):
        out = []
        for item in menu.items:
            if item is _Menu.SEPARATOR:
                continue
            out.append(item.text)
            if isinstance(item.action, _Menu):
                out.extend(_all_texts(item.action))
        return out

    texts["tray items"] = " | ".join(_all_texts(icon.menu))
    texts["notice"] = rapp.HIDE_NOTICE
    from backpost import config, epic
    monkeypatch.setattr(epic, "sign_out", lambda: None)
    api = _api(SimpleNamespace(status=lambda: app_engine.Status(state="watching"), stop=lambda **kw: None,
                               start=lambda **kw: None, _log=lambda line: None, is_off=lambda: False), tmp_path)
    texts["sign-out reply"] = api.replays_sign_out()["message"]
    config.write_default(tmp_path / "config.yaml")
    monkeypatch.setattr(api, "_roster_candidates", lambda cfg: [{"id": "Epic:me"}])
    texts["account reply"] = api.pick_account("Epic:me")["message"]
    assert not {k: v for k, v in texts.items() if WATCH.search(v)}, texts
    assert texts["label watching"] == "On" and texts["label off"] == "Off"
    assert texts["label no replay folder"] == "On"  # one label, the chip's word
    assert texts["label starting"] == "Starting" and texts["label stopping"] == "Stopping"
    assert texts["tray title watching"] == f"{brand.NAME} - On" and texts["tray title off"] == f"{brand.NAME} - Off"
    assert texts["notice"] == f"{brand.NAME} is still open in the tray. Quit from the tray icon."
    assert texts["account reply"] == f"Saved. {brand.NAME} restarts with your account."
    assert texts["sign-out reply"] == "Signed out."


def test_fault_texts_still_show_while_on_and_only_off_while_off(rig, tmp_path):
    """A fault while On keeps its own words on the chip, and the switch (Api.status `off`, the accessible
    name) still says On; while Off the chip reads only Off. Through the real path: the engine's exit code,
    Supervisor.status, Api.status, then the chip's words (ui/src/shell/tabStatus.ts) in node. The drawn chip with the
    page's own fault words: tests/test_on_off_slow.py."""
    r = rig()
    r.running()
    api = _api(r.sup, tmp_path)
    got = {}
    for code, state in ((app_engine.EXIT_LOCKED, "locked"), (app_engine.EXIT_CONFIG, "config_error")):
        r.engines[-1].proc.exit(code)
        assert until(lambda: r.sup.status().state == state), r.sup.status()
        got[state] = api.status()
        r.sup.start(source="page")  # Home's Retry
        r.started()
    r.in_a_match()
    got["on"] = api.status()
    r.sup.turn_off()
    got["off"] = api.status()
    assert [got[k]["off"] for k in ("locked", "config_error", "on", "off")] == [False, False, False, True], got
    chip = run_ts("shell/tabStatus.ts", "const got = " + json.dumps(got) + r""";
      const view = s => { const c = m.tabStatus(s, s.label); return {text: c.text, name: m.chipName(s.off !== true, c.text)}; };
      out(Object.fromEntries(Object.entries(got).map(([k, s]) => [k, view(s)])));""")
    for state in ("locked", "config_error"):
        label = got[state]["label"]
        assert label not in ("On", "Off") and chip[state] == {"text": label, "name": f"Backpost: On, {label}"}, (state, chip)
    assert chip["on"] == {"text": "On", "name": "Backpost: On"} and chip["off"] == {"text": "Off", "name": "Backpost: Off"}, chip
    assert got["off"]["pill"] == "off" and got["off"]["reason"] == "user_off" and got["off"]["label"] == "Off"
    assert got["on"]["pill"] == "on" and got["on"]["label"] == "On"


def test_status_carries_the_switch_itself(rig, tmp_path):
    """Api.status sends the switch (`off`) beside the state, read under one lock, so the page never
    takes the direction from a state's name; during the stop for an Off the state is stopping and `off` is True."""
    r = rig()
    r.running()
    api = _api(r.sup, tmp_path)
    assert api.status()["off"] is False
    engine = r.engines[0]
    engine.proc.stdin.write = lambda data: engine.proc.got.append(data)  # this engine takes its time to stop
    seen = []
    off = threading.Thread(target=lambda: seen.append(r.sup.turn_off()), name="test-turn-off")
    off.start()
    assert until(lambda: r.sup.status().state == "stopping")
    s = api.status()
    assert (s["state"], s["off"]) == ("stopping", True), s
    engine.proc.exit(0)
    off.join(WAIT)
    s = api.status()
    assert seen == [True] and (s["state"], s["off"], s["label"]) == ("off", True, "Off"), s


def test_no_overlay_or_engine_process_while_off(rig, tmp_path, monkeypatch):
    """No overlay while Off. The pill, the sheet, the lobby overlay and their hotkeys belong to the engine
    process (watcher.run -> overlay.start and live.start, which register the hotkeys); the app process never starts
    them. So, with the stored Off: every start path (the first start, Home's Retry, a saved setting's restart, the
    Rocket League start, the stray pause's end, the update's end) makes no engine process (no Popen of the real
    launch) and the app process calls no overlay or live start."""
    from backpost import live, overlay
    made = []
    monkeypatch.setattr(app_engine.subprocess, "Popen", lambda *a, **k: made.append(("Popen", a)) or 1 / 0)
    monkeypatch.setattr(overlay, "start", lambda *a, **k: made.append(("overlay.start", a)))
    monkeypatch.setattr(live, "start", lambda *a, **k: made.append(("live.start", a)))
    assert app_settings.save_on_off(False) is None
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs", clock=lambda: 1000.0, sleep=lambda d: None,
                                rl_check=lambda: True)
    try:
        api = _api(sup, tmp_path)
        sup.start()
        api.restart()
        api._restart_when_free("settings saved")
        sup.auto_resume()
        app = rapp._App.__new__(rapp._App)
        app.sup, app.icon = sup, None
        rapp._App._update_ends(app, SimpleNamespace(applying=True), None)
        assert until(lambda: len([ln for ln in sup.lines() if ln.startswith("app: engine not started")]) == 4)
        assert made == [] and sup.status().state == "off", made
    finally:
        sup.quit(5.0)


def test_no_ui_text_says_off_matches_are_lost():
    """The matches played while Off come in at the next On, so no page text and no drawn check says they
    are not recorded (Home's Off line is "Backpost is Off. No live stats, no overlay.")."""
    root = Path(__file__).resolve().parents[1]
    files = [p for d in ("ui/src", "ui/smoke") for p in (root / d).rglob("*") if p.is_file()
             and p.suffix in (".ts", ".tsx", ".css", ".json")]
    assert len(files) > 20, files
    # The Journal field label's suffix (" · not recorded") is the only use allowed
    hits = [str(p.relative_to(root)) for p in files
            if re.search(r"(?<!· )not recorded", p.read_text(encoding="utf-8"), re.I)]
    assert hits == [], hits


def test_no_ui_word_says_watch():
    """Every word of ui/src/shell/words.ts (its strings and what its functions
    answer) and the chip's words (tabStatus.ts) say no "watch"."""
    words = run_ts("shell/words.ts", r"""
      const texts = [];
      const walk = v => { if (typeof v === 'string') texts.push(v); else if (v && typeof v === 'object') Object.values(v).forEach(walk); };
      for (const v of Object.values(m)) if (typeof v !== 'function') walk(v);
      for (const s of ['crashed', 'locked', 'config_error', 'other']) texts.push(m.stopText(s, ''), m.stopText(s, 'engine start failed'));
      for (const line of ["couldn't be read", 'has no config.yaml', 'not found', '']) texts.push(m.dataFolderText(line));
      for (const s of m.DB_STOP_STATES) for (const line of ['fullest good backup', 'not opened: locked', 'not opened: full', ''])
        for (const up of [true, false]) walk(m.dbStop(s, line, up));
      texts.push(m.barTextOn('settings', m.CONFIG_ERROR_TEXT, true), m.barTextOn('settings', m.CONFIG_ERROR_TEXT, false));
      out(texts);""")
    assert len(words) > 30 and not [t for t in words if WATCH.search(t)], [t for t in words if WATCH.search(t)]
    no_live_why = json.dumps(app_engine.PILL_WHY_NO_LIVE_STATS)
    chip = run_ts("shell/tabStatus.ts", r"""
      const noLiveWhy = """ + no_live_why + r""";
      out({words: [m.CHIP_ON, m.CHIP_OFF],
        on: m.tabStatus({state: 'watching', rl_running: true, off: false}, 'On'),
        idle: m.tabStatus({state: 'watching', rl_running: false}, 'Off'),
        off: m.tabStatus({state: 'off', off: true}, 'Off'),
        offStopping: m.tabStatus({state: 'stopping', off: true}, 'Stopping'),
        offNamedOn: m.tabStatus({state: 'off', off: false}, 'Paused'),
        closed: m.tabStatus({state: 'watching', rl_connected: false, rl_running: false}, 'Off'),
        engineClosed: m.tabStatus({state: 'watching', rl_running: false, off: false, pill: 'on', reason: 'rl_closed'}, 'On'),
        noLive: m.tabStatus({state: 'watching', rl_running: true, reason: 'no_live_stats', why: noLiveWhy}, 'No live stats'),
        crashed: m.tabStatus({state: 'crashed'}, 'Backpost stopped'),
        restarting: m.tabStatus({state: 'restarting'}, 'Restarting in 8 s'),
        starting: m.tabStatus({state: 'starting'}, 'Starting'),
        unread: m.tabStatus({state: 'watching', rl_connected: false}, 'On'),
        pausedOk: m.tabStatus({state: 'paused', pill: 'on', fault: false, rl_running: true}, 'Paused'),
        pausedClosed: m.tabStatus({state: 'paused', pill: 'on', reason: 'rl_closed', fault: false}, 'Paused'),
        pausedNoFlag: m.tabStatus({state: 'paused', rl_running: true}, 'Paused'),
        stoppedFault: m.tabStatus({state: 'stopped', pill: 'on', fault: true, rl_running: true}, 'Stopped'),
        names: [m.chipName(true, 'On'), m.chipName(false, 'Off'), m.chipName(true, 'Backpost stopped'),
                m.chipName(false, 'Stopping'), m.chipName(true, ''), m.chipName(true, 'Off')]});""")
    assert chip["words"] == ["On", "Off"]
    assert chip["on"] == {"ok": True, "tone": "on", "text": "On", "small": "",
                          "why": "On. Rocket League is running. Click to turn Backpost off."}, chip
    # Rocket League closed with Backpost on reads On with the green dot
    closed_on = {"ok": True, "tone": "on", "text": "On", "small": "", "why": "On. Rocket League is closed. Click to turn Backpost off."}
    assert chip["idle"] == chip["closed"] == chip["engineClosed"] == closed_on, chip
    assert chip["off"] == {"ok": False, "tone": "user-off", "text": "Off", "small": "",
                           "why": "Off. You turned Backpost off. Click to turn it on."}, chip
    assert chip["offStopping"]["text"] == "Stopping" and chip["offStopping"]["tone"] == "busy"
    assert chip["offNamedOn"]["text"] == "Paused", "the switch is `off`, never the state's name"
    assert chip["noLive"] == {"ok": False, "tone": "fault", "text": "No live stats", "small": "",
                              "why": app_engine.PILL_WHY_NO_LIVE_STATS}, chip
    assert chip["crashed"]["text"] == "Backpost stopped" and chip["restarting"]["text"] == "Restarting in 8 s"
    assert chip["starting"]["text"] == "Starting" and chip["starting"]["tone"] == "busy"
    # No rl_running read yet is drawn like Starting, never On; paused or stopped follow `fault`
    assert chip["unread"] == {"ok": False, "tone": "busy", "text": "Starting", "small": "", "why": ""}, chip
    assert chip["pausedOk"]["tone"] == "busy" and chip["pausedOk"]["text"] == "Paused", chip
    assert chip["pausedClosed"]["tone"] == "off" and chip["pausedNoFlag"]["tone"] == "busy", chip
    assert chip["stoppedFault"]["tone"] == "fault" and chip["crashed"]["tone"] == "fault", chip
    # a chip that reads On or Off says its label only, never "On: Off"
    assert chip["names"] == ["Backpost: On", "Backpost: Off", "Backpost: On, Backpost stopped", "Backpost: Off, Stopping", "Backpost: On", "Backpost: Off"], chip["names"]
    assert not WATCH.search(json.dumps(chip)), chip
