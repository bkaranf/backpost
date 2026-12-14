"""A data folder picked in Settings applies by itself, with no restart of the app: the engine moves to it now
while Rocket League is closed, else once the game has closed; never while Rocket League runs or its state is
unknown, never in a live match. The tray says "Open latest match". The Rocket League check and the live match
are injected; no real process check, no window, no sleep."""
import json
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app as rapp
from backpost import frozen

CFG = b"player_ids: []\n"


class _Sup:
    """The supervisor stand-in: records stop and start with the folder (cwd) the engine would run in."""

    def __init__(self, root: Path):
        self.cwd, self.log_dir, self.calls, self.lines = root, root / "logs", [], []
        self.started = threading.Event()

    def status(self):
        return SimpleNamespace(state="watching", rl_connected=False)

    def stop(self, timeout=30.0, source=None, hold=False):
        self.calls.append(("stop", source, Path(self.cwd)))

    def start(self, source=None):
        self.calls.append(("start", source, Path(self.cwd)))
        self.started.set()

    def _log(self, line, *a, **k):
        self.lines.append(line)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))  # settings.json under tmp
    default, chosen = tmp_path / "default-root", tmp_path / "chosen"
    for folder in (default, chosen):
        folder.mkdir()
        (folder / "config.yaml").write_bytes(CFG)
    wv = types.ModuleType("webview")
    wv.FileDialog = SimpleNamespace(FOLDER=object())
    monkeypatch.setitem(sys.modules, "webview", wv)
    sup = _Sup(default)
    live = [False]
    api = rapp.Api(sup, default / "reports", default / "config.yaml", check_env=lambda: {},
                   match_live=lambda: live[0])
    api._app = SimpleNamespace(window=SimpleNamespace(create_file_dialog=lambda *a, **k: [str(chosen)]))
    api._updater = SimpleNamespace(feed=str(default / "releases"), applying=False)
    api.run_checks = lambda *a, **k: None
    rl = [False]
    api.rl_check = lambda: rl[0]
    return SimpleNamespace(api=api, sup=sup, default=default, chosen=chosen.resolve(), rl=rl, live=live)


def _switched(r) -> bool:
    assert r.sup.started.wait(30), "the engine did not start on the new folder"
    return r.sup.calls == [("stop", "data folder", r.default), ("start", "data folder", r.chosen)]


def test_a_picked_folder_applies_now_while_rocket_league_is_closed(rig):
    answer = rig.api.choose_data_folder()
    assert answer == {"ok": True, "message": rapp.ROOT_APPLIED, "changed": True, "path": str(rig.chosen)}, answer
    assert _switched(rig), rig.sup.calls
    assert rig.api._config == rig.chosen / "config.yaml" and rig.api._reports == rig.chosen / "reports"
    assert rig.api.data_folder()["path"] == str(rig.chosen)
    saved = json.loads(frozen.settings_path().read_text(encoding="utf-8"))
    assert saved["data_root"] == str(rig.chosen)
    assert rig.api.restart_if_due() is False, "the switch ran once"


@pytest.mark.parametrize("state", [True, None], ids=["runs", "unknown"])
def test_the_folder_waits_while_rocket_league_runs_or_is_unknown(rig, state):
    rig.rl[0] = state
    answer = rig.api.choose_data_folder()
    assert answer["ok"] is True and answer["message"] == rapp.ROOT_NOTICE, answer
    assert rapp.ROOT_NOTICE == "Saved. It applies when you close Rocket League."
    assert rig.api.restart_if_due() is False and rig.api.restart_if_due() is False  # the tray loop's passes
    assert rig.sup.calls == [] and rig.api._config == rig.default / "config.yaml"
    assert [line for line in rig.sup.lines if "applies when Rocket League is closed" in line] == \
        [f"app: data folder {rig.chosen} applies when Rocket League is closed"], "one log line per wait"
    rig.rl[0] = False  # the game closed
    assert rig.api.restart_if_due() is True
    assert _switched(rig), rig.sup.calls
    assert rig.api._config == rig.chosen / "config.yaml"


def test_the_folder_waits_for_a_live_match_and_an_update(rig):
    rig.live[0] = True
    assert rig.api.choose_data_folder()["message"] == rapp.ROOT_NOTICE
    assert rig.api.restart_if_due() is False and rig.sup.calls == []
    rig.live[0] = False
    rig.api._updater.applying = True  # an update installs: the new version reads settings.json itself
    assert rig.api.restart_if_due() is False and rig.sup.calls == []
    rig.api._updater.applying = False
    assert rig.api.restart_if_due() is True and _switched(rig), rig.sup.calls


def test_the_folder_switch_takes_a_waiting_settings_restart_with_it(rig):
    rig.rl[0] = True
    rig.live[0] = True
    rig.api._restart_when_free("settings saved")  # held by the live match
    rig.api.choose_data_folder()
    rig.live[0] = False
    rig.rl[0] = False
    assert rig.api.restart_if_due() is True and _switched(rig), "one stop and one start, on the new folder"
    assert rig.api.restart_if_due() is False, "no second restart on the old folder"


def test_a_waiting_settings_restart_never_reads_as_the_folder_switch(rig):
    """A settings restart that runs now (no live match) while Rocket League runs: the folder still waits, and the
    reply says so."""
    rig.rl[0] = True
    rig.live[0] = True
    rig.api._restart_when_free("settings saved")  # held by the live match
    rig.live[0] = False  # the match ended; Rocket League still runs
    answer = rig.api.choose_data_folder()
    assert answer["message"] == rapp.ROOT_NOTICE, answer
    assert rig.api._config == rig.default / "config.yaml"
    assert rig.api.restart_if_due() is True, "the tray loop's pass runs the settings restart, on the old folder"
    assert rig.sup.started.wait(30) and all(cwd == rig.default for _, _, cwd in rig.sup.calls), rig.sup.calls


def test_the_switch_drops_the_old_folders_cached_answers(rig):
    rig.api._latest_cache = (("g1", 1), {"latest": None})
    rig.api._replay_count_cache = (0.0, (3, None))
    rig.api.choose_data_folder()
    assert _switched(rig)
    assert rig.api._latest_cache is None and rig.api._replay_count_cache is None


def test_the_tray_says_open_latest_match():
    assert rapp.TRAY_OPEN_LATEST == "Open latest match"
    source = Path(rapp.__file__).read_text(encoding="utf-8")
    assert "Open latest report" not in source
