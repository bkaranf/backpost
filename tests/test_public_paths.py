"""app.py names no fixed C: folder. The Epic manifest folder and Rocket League's default
folder come from the environment, so a stranger's PC with Windows on D: or moved folders works."""
import re
from pathlib import Path

from backpost import app

APP = Path(app.__file__)


def test_app_py_holds_no_fixed_drive_path():
    text = APP.read_text(encoding="utf-8")
    hits = re.findall(r"""(?<![\w])[A-Za-z]:[\\/]+(?:ProgramData|Program Files|Users|dev)\b""", text)
    assert hits == [], hits


def test_the_epic_manifests_follow_programdata():
    env = {"ProgramData": r"D:\PD", "SystemDrive": "E:"}
    assert app.epic_manifests(env) == Path(r"D:\PD\Epic\EpicGamesLauncher\Data\Manifests")
    assert app.epic_manifests({"ALLUSERSPROFILE": r"F:\All"}) == Path(r"F:\All\Epic\EpicGamesLauncher\Data\Manifests")
    assert app.epic_manifests({"SystemDrive": "E:"}) == Path(r"E:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests")


def test_the_default_rocket_league_folder_follows_program_files():
    assert app.rl_default_roots({"ProgramW6432": r"D:\Apps", "ProgramFiles": r"D:\x86"}) == (
        Path(r"D:\Apps\Epic Games\rocketleague"),)
    assert app.rl_default_roots({"ProgramFiles": r"G:\PF"}) == (Path(r"G:\PF\Epic Games\rocketleague"),)
    assert app.rl_default_roots({"SystemDrive": "E:"}) == (Path(r"E:\Program Files\Epic Games\rocketleague"),)


def test_with_no_variable_the_home_drive_is_used(monkeypatch):
    monkeypatch.setattr(app.Path, "home", classmethod(lambda cls: Path(r"H:\Profiles\someone")))
    assert app.epic_manifests({}) == Path(r"H:\ProgramData\Epic\EpicGamesLauncher\Data\Manifests")


def test_the_epic_installs_follow_localappdata(monkeypatch):
    assert app.epic_installs({"LOCALAPPDATA": r"D:\Local"}) == Path(
        r"D:\Local\com.epicgames.eglv2\installations.jsonl")
    monkeypatch.setattr(app.Path, "home", classmethod(lambda cls: Path(r"H:\Profiles\someone")))
    want = Path(r"H:\Profiles\someone\AppData\Local\com.epicgames.eglv2\installations.jsonl")
    assert app.epic_installs({}) == want
    assert app.epic_installs({"LOCALAPPDATA": "   "}) == want


def test_the_module_paths_are_the_ones_of_this_pc(support):
    assert app.EPIC_MANIFESTS == app.epic_manifests() and app.RL_DEFAULT_ROOTS == app.rl_default_roots()
    assert app.EPIC_INSTALLS == app.epic_installs({"LOCALAPPDATA": str(support.USER_SANDBOX / "Local")})
    assert app.EPIC_INSTALLS.parts[-2:] == ("com.epicgames.eglv2", "installations.jsonl")
    env = app._check_env()
    assert env["manifests_dir"] == app.EPIC_MANIFESTS and env["installs_file"] == app.EPIC_INSTALLS
