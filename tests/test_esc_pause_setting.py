"""The pause is on by default; `pause_rl_on_sheet: false` turns it off.

The Esc press that pauses Free Play when the report sheet opens is gated by the Settings switch
"Pause Free Play when the report opens" (config.yaml pause_rl_on_sheet, on by default). The engine lets only the
app's own process take the foreground (AllowSetForegroundWindow(pid), never ASFW_ANY). No real user32 call here.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from backpost import config, debrief_ui, live, logutil

GUID = "0123456789ABCDEF0123456789ABCDEF"
ACTIVE = live.FreePlaySnapshot(active=True, session_id=1, speed_kmh=0.0)
IDLE = live.FreePlaySnapshot()
ASFW_ANY = 0xFFFFFFFF


@pytest.fixture(autouse=True)
def _sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    monkeypatch.setenv("BACKPOST_NO_LAUNCH", "1")
    monkeypatch.chdir(tmp_path)  # the controller writes the live report under the data root
    logutil.reset()
    yield
    logutil.reset()


def _ended():
    return dict(match_guid=GUID, own=2, opp=1, result="Win 2–1", owner_team=0, playlist=13, abandoned=False,
                ended_at=0, mode="3v3", overtime=False, line={"score": 300, "goals": 1, "assists": 0, "saves": 1,
                                                                 "shots": 2})


def _open_sheet(pause_allowed=None, snap=ACTIVE):
    """A fresh controller with a live report; the chord opens the sheet over `snap`. Returns (controller, ops of
    the opening step)."""
    ops = []
    board = debrief_ui.DebriefController(clock=lambda: 0.0, sink=lambda op: ops.append(json.loads(debrief_ui.encode(op))),
                                         playlists=[13], chords={"report": None, "hide": "ctrl+shift+f8"})
    board.rl_running = lambda: True
    if pause_allowed is not None:
        board.pause_allowed = pause_allowed
    board.on_message(("ended", _ended()))
    board.step("ended", IDLE)
    board.on_message(("toggle",))
    mark = len(ops)
    board.step("menu", snap)
    assert board.state == "sheet", board.state
    return board, ops[mark:]


def _sheet_open(ops):
    opens = [op for op in ops if op["op"] == "sheet" and op["open"]]
    assert len(opens) == 1, ops
    return opens[0]


# ---------------------------------------------------------------- the controller gate
def test_a_fresh_controller_in_free_play_sends_no_pause_and_no_rl_op():
    board, ops = _open_sheet()
    assert "pause_rl" not in _sheet_open(ops), ops
    assert not [op for op in ops if op["op"] == "rl"], ops
    assert board._pause_rl is False
    # the close owes no resume nudge either: nothing went to the game
    board.on_message(("toggle",))
    board.step("menu", ACTIVE)
    assert board._resume_owed is False


def test_the_setting_on_pauses_free_play_as_before():
    board, ops = _open_sheet(pause_allowed=lambda: True)
    assert _sheet_open(ops).get("pause_rl") is True, ops
    assert [op for op in ops if op["op"] == "rl"] == [{"op": "rl", "paused": False}], ops
    assert board._pause_rl is True


def test_the_setting_is_read_once_per_open():
    asked = []
    board, _ = _open_sheet(pause_allowed=lambda: asked.append(1) or True)
    assert asked == [1]
    board.step("menu", ACTIVE)  # the open sheet's next tick decides nothing again
    assert asked == [1]


def test_the_setting_on_outside_free_play_does_not_pause():
    asked = []
    board, ops = _open_sheet(pause_allowed=lambda: asked.append(1) or True, snap=IDLE)
    assert "pause_rl" not in _sheet_open(ops) and not [op for op in ops if op["op"] == "rl"], ops


def test_a_reader_that_raises_counts_as_off_with_one_line(capsys):
    def broken():
        raise OSError("config gone")

    board, ops = _open_sheet(pause_allowed=broken)
    assert "pause_rl" not in _sheet_open(ops) and not [op for op in ops if op["op"] == "rl"], ops
    board.on_message(("toggle",))
    board.step("menu", ACTIVE)
    board.on_message(("toggle",))
    board.step("menu", ACTIVE)
    out = capsys.readouterr()
    text = out.out + out.err
    lines = [line for line in text.splitlines() if "debrief pause setting" in line]
    assert len(lines) == 1 and "config gone" in lines[0], text


# ---------------------------------------------------------------- the config key
def test_a_missing_or_null_key_loads_as_on_and_a_set_value_is_kept(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\n", encoding="utf-8")
    assert config.load(path).pause_rl_on_sheet is True
    assert config.pause_rl_at(path) is True
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\npause_rl_on_sheet: null\n",
                    encoding="utf-8")
    assert config.load(path).pause_rl_on_sheet is True and config.pause_rl_at(path) is True
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\npause_rl_on_sheet: false\n",
                    encoding="utf-8")
    assert config.load(path).pause_rl_on_sheet is False and config.pause_rl_at(path) is False
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\npause_rl_on_sheet: true\n",
                    encoding="utf-8")
    assert config.load(path).pause_rl_on_sheet is True and config.pause_rl_at(path) is True
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\npause_rl_on_sheet: maybe\n",
                    encoding="utf-8")
    with pytest.raises(config.ConfigError, match="pause_rl_on_sheet"):
        config.load(path)
    assert config.pause_rl_at(path) is False  # never raises: an invalid key is off


def test_a_new_install_config_has_the_pause_on(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(config.bootstrap_text(), encoding="utf-8")
    assert config.load(path).pause_rl_on_sheet is True
    assert config.pause_rl_at(path) is True


def test_a_config_that_turned_the_pause_off_keeps_it_off_after_a_reload(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\n"
                    "overlay: true\npause_rl_on_sheet: false\n", encoding="utf-8")
    assert config.load(path).pause_rl_on_sheet is False
    assert config.load(path).pause_rl_on_sheet is False
    assert config.pause_rl_at(path) is False


def test_pause_rl_at_a_missing_file_is_on_and_a_broken_file_is_off(tmp_path, capsys):
    missing = tmp_path / "nowhere" / "config.yaml"
    assert config.pause_rl_at(missing) is True and config.pause_rl_at(missing) is True
    out = capsys.readouterr()
    lines = [line for line in (out.out + out.err).splitlines() if "pause_rl_on_sheet not read" in line]
    assert len(lines) == 1, out
    bad = tmp_path / "bad.yaml"
    bad.write_text("pause_rl_on_sheet: [true\n", encoding="utf-8")
    assert config.pause_rl_at(bad) is False


@pytest.mark.parametrize("body, what", [("pause_rl_on_sheet: [true\n", "not read"),
                                        ("pause_rl_on_sheet: maybe\n", "invalid")])
def test_pause_rl_at_a_bad_file_or_key_is_off_with_one_line(tmp_path, capsys, body, what):
    bad = tmp_path / "config.yaml"
    bad.write_text(body, encoding="utf-8")
    for _ in range(3):  # every sheet open reads it again: still one line
        assert config.pause_rl_at(bad) is False
    out = capsys.readouterr()
    lines = [line for line in (out.out + out.err).splitlines() if "pause_rl_on_sheet" in line]
    assert len(lines) == 1 and what in lines[0], out


def test_pause_rl_at_an_unreadable_file_is_off_with_one_line(tmp_path, capsys):
    folder = tmp_path / "config.yaml"
    folder.mkdir()  # open() on a folder raises an OSError
    assert config.pause_rl_at(folder) is False and config.pause_rl_at(folder) is False
    out = capsys.readouterr()
    lines = [line for line in (out.out + out.err).splitlines() if "pause_rl_on_sheet not read" in line]
    assert len(lines) == 1, out


@pytest.mark.parametrize("body", [
    "- a\n",
    "hello\n",
    "player_ids: ['Epic:me']\nstats_port: abc\n",
    "playlists: [.inf]\n",
    "benchmarks:\n  score:\n    .inf: 1.0\n",
])
def test_a_config_that_load_refuses_keeps_the_pause_off(tmp_path, capsys, body):
    bad = tmp_path / "bad.yaml"
    bad.write_text(body, encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.load(bad)
    for _ in range(3):
        assert config.pause_rl_at(bad) is False
    out = capsys.readouterr()
    lines = [line for line in (out.out + out.err).splitlines() if "pause_rl_on_sheet" in line]
    assert len(lines) == 1 and "invalid" in lines[0], out


def test_an_empty_or_comment_only_config_has_the_pause_on(tmp_path):
    for idx, body in enumerate(("", "# x\n")):
        path = tmp_path / f"empty_{idx}.yaml"
        path.write_text(body, encoding="utf-8")
        assert config.load(path).pause_rl_on_sheet is True
        assert config.pause_rl_at(path) is True


def test_unknown_and_retired_keys_without_pause_key_keep_the_pause_on(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("unknown_future_key: 1\noverlay_opacity: 0.5\n", encoding="utf-8")
    assert config.load(path).pause_rl_on_sheet is True
    assert config.pause_rl_at(path) is True


def test_the_overlay_reads_the_setting_fresh_for_each_open(tmp_path):
    from backpost import overlay
    panel = overlay.Overlay(playlists=[13])
    assert panel.controller.pause_allowed() is False  # no config path: off
    path = tmp_path / "config.yaml"
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\n", encoding="utf-8")
    panel.config_path = path
    assert panel.controller.pause_allowed() is True
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\npause_rl_on_sheet: false\n",
                    encoding="utf-8")
    assert panel.controller.pause_allowed() is False
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\npause_rl_on_sheet: true\n",
                    encoding="utf-8")
    assert panel.controller.pause_allowed() is True


def test_a_keyless_config_opens_a_free_play_sheet_with_the_pause(tmp_path):
    from backpost import overlay
    path = tmp_path / "config.yaml"
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\n", encoding="utf-8")
    panel = overlay.Overlay(playlists=[13])
    panel.config_path = path
    _, ops = _open_sheet(pause_allowed=panel.controller.pause_allowed, snap=ACTIVE)
    assert _sheet_open(ops).get("pause_rl") is True, ops


def test_settings_form_carries_the_key_and_its_save_needs_no_restart(tmp_path):
    from backpost import app
    path = tmp_path / "config.yaml"
    path.write_text("player_ids: ['Epic:00000000000000000000000000000000']\n", encoding="utf-8")
    api = app.Api(SimpleNamespace(), tmp_path / "reports", path)
    assert api.settings()["form"]["pause_rl_on_sheet"] is True
    saved = api.save_settings({"pause_rl_on_sheet": False})
    # The reply asks for no restart, and no restart of watching waits (the overlay reads the key fresh)
    assert saved == {"ok": True, "message": "Saved."} and api.restart_if_due() is False, saved
    assert config.pause_rl_at(path) is False and api.settings()["form"]["pause_rl_on_sheet"] is False


# ---------------------------------------------------------------- the foreground grant
class _User32:
    def __init__(self):
        self.granted = []

    def AllowSetForegroundWindow(self, pid):
        self.granted.append(pid)
        return 1


def _stub_user32(monkeypatch):
    import ctypes
    fake = _User32()
    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, *a, **k: fake if name == "user32" else pytest.fail(name),
                        raising=False)
    return fake


def test_the_grant_goes_to_the_app_pid_only(monkeypatch):
    from backpost import app
    fake = _stub_user32(monkeypatch)
    monkeypatch.setenv("BACKPOST_APP_PID", "1234")
    app._allow_foreground()
    assert fake.granted == [1234], fake.granted
    assert ASFW_ANY not in fake.granted


@pytest.mark.parametrize("value", [None, "", "abc", "0", "-5"])
def test_no_app_pid_means_no_grant_and_one_line(monkeypatch, capsys, value):
    from backpost import app
    fake = _stub_user32(monkeypatch)
    if value is None:
        monkeypatch.delenv("BACKPOST_APP_PID", raising=False)
    else:
        monkeypatch.setenv("BACKPOST_APP_PID", value)
    app._allow_foreground()
    app._allow_foreground()
    assert fake.granted == [], fake.granted
    out = capsys.readouterr()
    lines = [line for line in (out.out + out.err).splitlines() if "foreground grant skipped" in line]
    assert len(lines) == 1, out


def test_the_supervisor_puts_the_app_pid_in_the_engine_env(tmp_path, monkeypatch):
    from backpost import app_engine
    seen = {}

    def popen(cmd, **kwargs):
        seen.update(kwargs)
        raise OSError("stub: no engine is started")

    monkeypatch.setattr(app_engine.subprocess, "Popen", popen)
    sup = app_engine.Supervisor(["engine.exe"], tmp_path, tmp_path / "logs")
    engine, error, terminal = sup._launch()
    assert engine is None and "stub" in error and terminal
    assert seen["env"]["BACKPOST_APP_PID"] == str(os.getpid()), seen.get("env", {}).get("BACKPOST_APP_PID")
