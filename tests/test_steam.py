"""Backpost works with the Epic Games version of Rocket League only. A Steam install is
detected for one purpose: a PC with only the Steam version gets one state, the Setup row rl_install with the Epic-only
sentence, and status()["steam_only"]. Epic-only and both installed give no such state. Nothing else takes the Steam
install: no Steam install read, no Steam folder for the checks, no Steam replay folder, no Steam id offered as the user.
Fast: a tmp Steam root, the registry stubbed, no process started."""
import json
import sys
import types
from pathlib import Path

import pytest

from backpost import app, app_settings, opener, rl_launch, roster, steam

APP_ID = steam.RL_STEAM_APP_ID
EPIC_ONLY = "Backpost works with the Epic Games version of Rocket League only."


@pytest.fixture(autouse=True)
def _fresh_launch_state():
    rl_launch._reset()
    yield
    rl_launch._reset()


def _vdf_path(p: Path) -> str:
    return str(p).replace("\\", "\\\\")  # libraryfolders.vdf writes a backslash as \\


def _steam_tree(tmp_path) -> tuple[Path, Path]:
    """A Steam root whose libraryfolders.vdf lists the root and a second library; the second holds Rocket League."""
    root = tmp_path / "Steam"
    lib = tmp_path / "SteamLibrary"
    (root / "steamapps" / "common").mkdir(parents=True)
    (lib / "steamapps" / "common" / "rocketleague").mkdir(parents=True)
    (root / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n'
        f'\t"0"\n\t{{\n\t\t"path"\t\t"{_vdf_path(root)}"\n\t\t"label"\t\t""\n'
        '\t\t"apps"\n\t\t{\n\t\t\t"228980"\t\t"1000"\n\t\t}\n\t}\n'
        f'\t"1"\n\t{{\n\t\t"path"\t\t"{_vdf_path(lib)}"\n'
        f'\t\t"apps"\n\t\t{{\n\t\t\t"{APP_ID}"\t\t"2000"\n\t\t}}\n\t}}\n}}\n', encoding="utf-8")
    (lib / "steamapps" / f"appmanifest_{APP_ID}.acf").write_text(
        f'"AppState"\n{{\n\t"appid"\t\t"{APP_ID}"\n\t"name"\t\t"Rocket League"\n'
        '\t"installdir"\t\t"rocketleague"\n}\n', encoding="utf-8")
    return root, lib / "steamapps" / "common" / "rocketleague"


def _stub_winreg(monkeypatch, values: dict):
    """A winreg stand-in: values maps (hive name, key, value name) to a string. Reads only."""
    fake = types.ModuleType("winreg")
    fake.HKEY_CURRENT_USER, fake.HKEY_LOCAL_MACHINE = "HKCU", "HKLM"
    names = {"HKCU": "HKEY_CURRENT_USER", "HKLM": "HKEY_LOCAL_MACHINE"}

    class _Key:
        def __init__(self, hive, key):
            if not any(h == names[hive] and k == key for h, k, _ in values):
                raise FileNotFoundError(key)
            self.hive, self.key = names[hive], key

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def query(handle, name):
        try:
            return values[(handle.hive, handle.key, name)], 1
        except KeyError:
            raise FileNotFoundError(name) from None
    fake.OpenKey, fake.QueryValueEx = _Key, query
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.delenv(steam.DISABLE_ENV, raising=False)


def _manifests(tmp_path, install):
    folder = tmp_path / "Manifests"
    folder.mkdir(exist_ok=True)
    (folder / "RL.item").write_text(json.dumps({
        "AppName": "Sugar", "CatalogNamespace": "fakenamespace", "CatalogItemId": "fakeitem",  # made-up values
        "InstallLocation": str(install)}), encoding="utf-8")
    return folder


def _epic(tmp_path) -> Path:
    epic = tmp_path / "Epic Games" / "rocketleague"
    epic.mkdir(parents=True, exist_ok=True)
    return epic


def _installs(tmp_path, *entries, name="installations.jsonl") -> Path:
    path = tmp_path / name
    header = json.dumps({"version": 1, "writtenAt": "2026-01-01T00:00:00Z", "entries": len(entries)})
    lines = [header] + [e if isinstance(e, str) else json.dumps(e) for e in entries]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------- steam.py: the detection
def test_steam_install_found_through_the_registry_and_the_second_library(tmp_path, monkeypatch):
    root, rl = _steam_tree(tmp_path)
    _stub_winreg(monkeypatch, {("HKEY_CURRENT_USER", r"Software\Valve\Steam", "SteamPath"): str(root)})
    assert steam.steam_root() == root
    libs = steam.library_folders(root)
    assert libs[0] == root and rl.parents[2] in libs and len(libs) == 2  # the root once, not twice
    assert steam.install() == rl


def test_steam_root_falls_to_hklm_and_none_without_steam(tmp_path, monkeypatch):
    root, rl = _steam_tree(tmp_path)
    _stub_winreg(monkeypatch, {("HKEY_LOCAL_MACHINE", r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"): str(root)})
    assert steam.steam_root() == root and steam.install() == rl
    _stub_winreg(monkeypatch, {})
    assert steam.steam_root() is None and steam.install() is None
    # the suite's guard: with the env var set no registry is read at all
    _stub_winreg(monkeypatch, {("HKEY_CURRENT_USER", r"Software\Valve\Steam", "SteamPath"): str(root)})
    monkeypatch.setenv(steam.DISABLE_ENV, "1")
    assert steam.steam_root() is None


def test_steam_install_needs_the_manifest_and_the_folder(tmp_path):
    root, rl = _steam_tree(tmp_path)
    assert steam.install(root) == rl
    for child in rl.iterdir():
        child.unlink()
    rl.rmdir()
    assert steam.install(root) is None  # a manifest without the game folder is no install
    (root / "steamapps" / "libraryfolders.vdf").write_text("{ broken", encoding="utf-8")
    assert steam.library_folders(root) == [root] and steam.install(root) is None
    assert steam.install(tmp_path / "nothing") is None and steam.library_folders(None) == []


def test_parse_vdf_is_tolerant():
    got = steam.parse_vdf('"a"\n{\n "Path" "C:\\\\x"\n "b" { "c" "d" }\n "q" "say \\"hi\\""\n')
    assert got == {"a": {"Path": "C:\\x", "b": {"c": "d"}, "q": 'say "hi"'}}  # unclosed block ends at the end
    assert steam.parse_vdf("") == {} and steam.parse_vdf("} } \"lonely\"") == {}


# ---------------------------------------------------------------- the Steam-only state
def test_steam_only_is_a_steam_install_with_no_epic_install(tmp_path):
    root, rl = _steam_tree(tmp_path)
    on_steam = lambda: steam.install(root)  # noqa: E731
    none = tmp_path / "none"
    assert app_settings.steam_only(none, (), steam=on_steam) is True  # Steam only
    assert app_settings.steam_only(_manifests(tmp_path, _epic(tmp_path)), (), steam=on_steam) is False  # both
    assert app_settings.steam_only(none, [_epic(tmp_path)], steam=on_steam) is False  # both, Epic default folder
    assert app_settings.steam_only(_manifests(tmp_path, _epic(tmp_path)), (), steam=lambda: None) is False  # Epic only
    assert app_settings.steam_only(none, (), steam=lambda: None) is False  # neither: the checks say the rest


def test_steam_only_never_raises(tmp_path):
    def broken():
        raise RuntimeError("registry gone")
    assert app_settings.steam_only(tmp_path / "none", (), steam=broken) is False


def _cfg_file(tmp_path) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text('player_ids: ["Epic:00000000000000000000000000000001"]\n', encoding="utf-8")
    return path


def test_run_checks_on_steam_only_gives_the_one_epic_only_row(tmp_path):
    root, rl = _steam_tree(tmp_path)
    seen = []
    got = app_settings.run_checks(_cfg_file(tmp_path), tmp_path / "Documents", tmp_path / "none", (),
                                  on_result=seen.append, steam=lambda: steam.install(root))
    assert [(c.name, c.level, c.text) for c in got] == [("rl_install", "problem", EPIC_ONLY)]
    assert seen == got


@pytest.mark.parametrize("which", ["epic", "both"])
def test_run_checks_with_an_epic_install_has_no_steam_row(tmp_path, which):
    root, rl = _steam_tree(tmp_path)
    on_steam = (lambda: steam.install(root)) if which == "both" else (lambda: None)
    got = app_settings.run_checks(_cfg_file(tmp_path), tmp_path / "Documents", _manifests(tmp_path, _epic(tmp_path)),
                                  (), steam=on_steam)
    assert [c.name for c in got] == list(app_settings.CHECK_NAMES)
    assert all(EPIC_ONLY not in c.text for c in got)


def _api(tmp_path):
    sup = types.SimpleNamespace(status=lambda: types.SimpleNamespace(
        state="watching", label="Watching", rl_connected=False, last_line=None, restart_in=None, off=False))
    reports = tmp_path / "data" / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    return app.Api(sup, reports, tmp_path / "config.yaml")


def test_api_checks_and_status_carry_the_steam_only_state(tmp_path, monkeypatch):
    """The Home fault data: Api.checks() holds one rl_install row (level problem) and status()["steam_only"] is True;
    with the four usual rows it is False and no rl_install row shows."""
    monkeypatch.setattr(app, "EPIC_MANIFESTS", tmp_path / "none")
    monkeypatch.setattr(app, "EPIC_INSTALLS", tmp_path / "none.jsonl")
    monkeypatch.setattr(opener, "rl_running", lambda: False)
    api = _api(tmp_path)
    api._checks = {"rl_install": app_settings.check_steam_only()}
    items = api.checks()["items"]
    assert [(i["name"], i["label"], i["level"], i["text"]) for i in items] == [
        ("rl_install", "Rocket League", "problem", EPIC_ONLY)]
    assert api.checks()["problems"] == 1
    assert api.status()["steam_only"] is True
    api._checks = {"config": app_settings.Check("config", "ok", "Your settings are fine.")}
    assert [i["name"] for i in api.checks()["items"]] == list(app_settings.CHECK_NAMES)
    s = api.status()
    assert s["steam_only"] is False and "rl_store" not in s


# ---------------------------------------------------------------- no Steam path is taken
def test_find_install_never_takes_the_steam_install(tmp_path, monkeypatch):
    root, rl = _steam_tree(tmp_path)
    _stub_winreg(monkeypatch, {("HKEY_CURRENT_USER", r"Software\Valve\Steam", "SteamPath"): str(root)})
    epic = _epic(tmp_path)
    default = tmp_path / "default"
    default.mkdir()
    assert app_settings.find_install(_manifests(tmp_path, epic), [default]) == epic
    assert app_settings.find_install(tmp_path / "none", [default]) == default
    assert app_settings.find_install(tmp_path / "none", []) is None  # the Steam install is not taken
    assert all("steam" not in str(r).lower() for r in app.RL_DEFAULT_ROOTS)


def test_check_stats_api_does_not_read_the_steam_install_ini(tmp_path, monkeypatch):
    root, rl = _steam_tree(tmp_path)
    (rl / "TAGame" / "Config").mkdir(parents=True)
    (rl / app_settings.STATS_DEFAULT_INI).write_text(
        f"[{app_settings.STATS_SECTION}]\nPacketSendRate=10\nWebPort=49123\n", encoding="utf-8")
    _stub_winreg(monkeypatch, {("HKEY_CURRENT_USER", r"Software\Valve\Steam", "SteamPath"): str(root)})
    cfg = types.SimpleNamespace(stats_port=49123)
    c = app_settings.check_stats_api(cfg, tmp_path / "Documents", tmp_path / "none", ())
    assert c.level == "problem" and str(rl) not in c.title, (c.level, c.text, c.title)




def test_find_install_reads_new_install_list_with_priority(tmp_path):
    """find_install checks old manifests first, then the install list, then default roots; each only when it exists."""
    old_dir = tmp_path / "old-rl"
    new_dir = tmp_path / "new-rl"
    default_dir = tmp_path / "default-rl"
    for d in (old_dir, new_dir, default_dir):
        d.mkdir()
    none = tmp_path / "none"
    old_manifests = _manifests(tmp_path, old_dir)
    new_list = _installs(tmp_path, "{broken", "123",
                         {"artifactId": "Sugar", "dir": str(tmp_path / "missing-rl")},
                         {"artifactId": "Sugar", "dir": str(new_dir)})

    # New list only (skips broken lines and nonexistent dir, returns existing dir)
    assert app_settings.find_install(none, (), installs_file=new_list) == new_dir
    # Old manifest wins over new list when both exist
    assert app_settings.find_install(old_manifests, [default_dir], installs_file=new_list) == old_dir
    # New list wins over default roots when old manifest is absent
    assert app_settings.find_install(none, [default_dir], installs_file=new_list) == new_dir
    # Entry whose dir does not exist falls through to default roots, or None
    gone_list = _installs(tmp_path, {"artifactId": "Sugar", "dir": str(tmp_path / "gone-rl")}, name="gone.jsonl")
    assert app_settings.find_install(none, [default_dir], installs_file=gone_list) == default_dir
    assert app_settings.find_install(none, (), installs_file=gone_list) is None
    # Missing or unreadable list never hides an old manifest; neither returns None
    assert app_settings.find_install(old_manifests, (), installs_file=tmp_path / "missing.jsonl") == old_dir
    assert app_settings.find_install(old_manifests, (), installs_file=tmp_path) == old_dir
    assert app_settings.find_install(none, (), installs_file=tmp_path / "missing.jsonl") is None


def test_find_install_and_checks_handle_every_install_list_state(tmp_path, monkeypatch):
    """find_install, steam_only, check_stats_api and run_checks never raise on any broken or edge install list,
    warn once on faults, warn nothing on a missing file, read UTF-8 BOM, and never hide an old manifest."""
    from backpost import logutil
    root, _rl = _steam_tree(tmp_path)
    on_steam = lambda: steam.install(root)  # noqa: E731
    none = tmp_path / "none"
    old_dir = tmp_path / "old-rl"
    old_dir.mkdir()
    old_manifests = _manifests(tmp_path, old_dir)
    not_a_dir = tmp_path / "a-file.txt"
    not_a_dir.write_text("x", encoding="utf-8")
    cfg = types.SimpleNamespace(stats_port=49123)
    cfg_file = _cfg_file(tmp_path)
    docs = tmp_path / "Documents"

    missing = tmp_path / "missing.jsonl"
    header_only = _installs(tmp_path, name="header-only.jsonl")
    empty_file = tmp_path / "empty.jsonl"
    empty_file.write_text("", encoding="utf-8")
    other_games = _installs(tmp_path, {"artifactId": "Fortnite", "dir": str(old_dir)}, name="other.jsonl")
    sugar_bad_dirs = _installs(
        tmp_path,
        {"artifactId": "Sugar"},
        {"artifactId": "Sugar", "dir": None},
        {"artifactId": "Sugar", "dir": 123},
        {"artifactId": "Sugar", "dir": [str(old_dir)]},
        {"artifactId": "Sugar", "dir": str(not_a_dir)},
        {"artifactId": "Sugar", "dir": str(tmp_path / "gone-rl")},
        {"artifactId": "Sugar", "dir": "bad\x00dir"},
        name="bad-dirs.jsonl",
    )
    not_json = _installs(tmp_path, "{broken json", name="not-json.jsonl")
    not_object = _installs(tmp_path, "123", "[1, 2]", '"str"', "true", "null", name="not-object.jsonl")
    bad_bytes = tmp_path / "bad-bytes.jsonl"
    bad_bytes.write_bytes(b"\xff\xfe\x00\x80")

    # Missing, header-only, empty, and other-games-only warn nothing and behave as no Epic install
    logutil.reset()
    seen = []
    monkeypatch.setattr(logutil, "emit", seen.append)
    for silent_case in (missing, header_only, empty_file, other_games):
        assert app_settings.find_install(none, (), installs_file=silent_case) is None
        assert app_settings.steam_only(none, (), steam=on_steam, installs_file=silent_case) is True
        c = app_settings.check_stats_api(cfg, docs, none, (), installs_file=silent_case)
        assert c.level == "problem"
        got = app_settings.run_checks(cfg_file, docs, none, (), steam=on_steam, installs_file=silent_case)
        assert [(ch.name, ch.level, ch.text) for ch in got] == [("rl_install", "problem", EPIC_ONLY)]
    assert seen == []

    # Broken / unreadable / malformed-dir cases never raise, warn once, and never hide an old manifest
    for broken_case in (not_json, not_object, tmp_path, bad_bytes, sugar_bad_dirs):
        assert app_settings.find_install(none, (), installs_file=broken_case) is None
        assert app_settings.find_install(old_manifests, (), installs_file=broken_case) == old_dir
        assert app_settings.steam_only(none, (), steam=on_steam, installs_file=broken_case) is True
        assert app_settings.steam_only(old_manifests, (), steam=on_steam, installs_file=broken_case) is False
        c = app_settings.check_stats_api(cfg, docs, none, (), installs_file=broken_case)
        assert c.level == "problem"
        got = app_settings.run_checks(cfg_file, docs, none, (), steam=on_steam, installs_file=broken_case)
        assert [(ch.name, ch.level, ch.text) for ch in got] == [("rl_install", "problem", EPIC_ONLY)]
    # once="app-epic-install-list" emits one warning line (any further lines are bounded milestone repeats)
    assert len([m for m in seen if "(repeat count " not in m]) == 1
    assert all("key app-epic-install-list" in m for m in seen[1:])
    logutil.reset()

    # UTF-8 with BOM works end to end across find_install, steam_only, check_stats_api and run_checks
    bom_dir = tmp_path / "bom-rl"
    (bom_dir / "TAGame" / "Config").mkdir(parents=True)
    ini = bom_dir / app_settings.STATS_DEFAULT_INI
    ini.write_text(f"[{app_settings.STATS_SECTION}]\nPacketSendRate=10\nWebPort=49123\n", encoding="utf-8")
    bom_list = tmp_path / "bom.jsonl"
    bom_list.write_bytes(
        (json.dumps({"version": 1}) + "\n" + json.dumps({"artifactId": "Sugar", "dir": str(bom_dir)}) + "\n")
        .encode("utf-8-sig"))
    assert app_settings.find_install(none, (), installs_file=bom_list) == bom_dir
    assert app_settings.steam_only(none, (), steam=on_steam, installs_file=bom_list) is False
    c_bom = app_settings.check_stats_api(cfg, docs, none, (), installs_file=bom_list)
    assert c_bom.level == "ok" and str(ini) == c_bom.title
    got_bom = app_settings.run_checks(cfg_file, docs, none, (), steam=on_steam, installs_file=bom_list)
    assert [ch.name for ch in got_bom] == list(app_settings.CHECK_NAMES)

    # An OSError from stat on an unreachable install dir never raises in find_install / check_stats_api
    real_stat = Path.stat
    locked = tmp_path / "locked-rl"
    locked_list = _installs(tmp_path, {"artifactId": "Sugar", "dir": str(locked)}, name="locked.jsonl")
    monkeypatch.setattr(Path, "stat", lambda self, *a, **k: (_ for _ in ()).throw(PermissionError("denied"))
                        if self == locked else real_stat(self, *a, **k))
    assert app_settings.find_install(none, (), installs_file=locked_list) is None
    assert app_settings.check_stats_api(cfg, docs, none, (), installs_file=locked_list).level == "problem"


def test_steam_only_and_checks_follow_new_install_list(tmp_path):
    """With only the new install list, steam_only is False, check_stats_api reads DefaultStatsAPI.ini, and run_checks
    returns the normal four rows."""
    root, _rl = _steam_tree(tmp_path)
    on_steam = lambda: steam.install(root)  # noqa: E731
    none = tmp_path / "none"
    epic_dir = _epic(tmp_path)
    new_list = _installs(tmp_path, {"artifactId": "Sugar", "dir": str(epic_dir)})
    gone_list = _installs(tmp_path, {"artifactId": "Sugar", "dir": str(tmp_path / "gone")}, name="gone.jsonl")

    assert app_settings.steam_only(none, (), steam=on_steam, installs_file=new_list) is False
    assert app_settings.steam_only(none, (), steam=on_steam, installs_file=gone_list) is True

    # check_stats_api finds DefaultStatsAPI.ini in the new list's dir
    (epic_dir / "TAGame" / "Config").mkdir(parents=True)
    ini = epic_dir / app_settings.STATS_DEFAULT_INI
    ini.write_text(f"[{app_settings.STATS_SECTION}]\nPacketSendRate=10\nWebPort=49123\n", encoding="utf-8")
    cfg = types.SimpleNamespace(stats_port=49123)
    c = app_settings.check_stats_api(cfg, tmp_path / "Documents", none, (), installs_file=new_list)
    assert c.level == "ok" and str(ini) == c.title, (c.level, c.text, c.title)

    # run_checks returns the four standard checks (no rl_install Steam-only row)
    got = app_settings.run_checks(_cfg_file(tmp_path), tmp_path / "Documents", none, (),
                                  steam=on_steam, installs_file=new_list)
    assert [ch.name for ch in got] == list(app_settings.CHECK_NAMES)
    assert all(EPIC_ONLY not in ch.text for ch in got)


def test_replay_folder_is_demos_epic_only(tmp_path):
    """An old Demos folder (another install's) is never taken: the automatic folder is DemosEpic, made or not."""
    cfg = types.SimpleNamespace(demos_dir=None)
    base = tmp_path / "My Games" / "Rocket League" / "TAGame"
    assert app_settings._demos_folder(cfg, tmp_path) == base / "DemosEpic"
    (base / "Demos").mkdir(parents=True)
    (base / "Demos" / "old.replay").write_bytes(b"x")
    assert app_settings._demos_folder(cfg, tmp_path) == base / "DemosEpic"
    (base / "DemosEpic").mkdir()
    assert app_settings._demos_folder(cfg, tmp_path) == base / "DemosEpic"


def test_texts_name_epic_only():
    assert app.PLAYER_IDS_INVALID == "That doesn't look like an account id. It's Epic: followed by 32 letters and numbers."
    assert app_settings.check_steam_only().text == EPIC_ONLY


def test_a_steam_id_is_never_offered_as_the_user(tmp_path):
    """The account pick offers Epic ids only; other players' ids of any platform stay in the match data."""
    assert roster.platform_of("Epic:00000000000000000000000000000001") == "Epic"
    assert roster.platform_of("Steam:76561190000000001") == "" and not roster._usable("Steam:76561190000000001")
    assert not roster._usable("PS4:abc")


def test_reg_value_missing_key_is_silent_but_other_oserror_warns(monkeypatch, capsys):
    """A missing Steam registry key returns None without warning; another OSError still warns."""
    _stub_winreg(monkeypatch, {})
    capsys.readouterr()
    assert steam.steam_root() is None
    assert capsys.readouterr().out == ""

    fake = types.ModuleType("winreg")
    fake.HKEY_CURRENT_USER, fake.HKEY_LOCAL_MACHINE = "HKCU", "HKLM"

    def deny(*_a):
        raise PermissionError(5, "Access denied")

    fake.OpenKey, fake.QueryValueEx = deny, deny
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.delenv(steam.DISABLE_ENV, raising=False)
    capsys.readouterr()
    assert steam.steam_root() is None
    assert "steam:" in capsys.readouterr().out
