"""A first start without a hand-made config.yaml. The app writes a default config.yaml (never over a file), the
engine loads it with no account, the config check is a warning, and Api.pick_account saves one of the last match's
players through the validated save path. Everything runs in tmp_path with LOCALAPPDATA patched; ids are made up."""
from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app as rapp, brand
from backpost import app_settings, config, db

ME = "Epic:00000000000000000000000000000001"
MATE = "Epic:00000000000000000000000000000002"
STEAM = "Steam:76561190000000001"
STRANGER = "Epic:00000000000000000000000000000009"


@pytest.fixture
def local(tmp_path, monkeypatch):
    """%LOCALAPPDATA% under tmp_path (the token store, the Epic sign-in and the state dir live there)."""
    base = tmp_path / "lad"
    base.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(base))
    return base


def test_write_default_writes_once_and_never_overwrites(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    path = root / "config.yaml"
    assert config.write_default(path) is True
    first = path.read_bytes()
    assert first == config.bootstrap_text().encode("utf-8") and b"\r\n" not in first
    # the player changes the file; a second call leaves its bytes
    changed = first.replace(b"player_ids: []", f'player_ids: ["{ME}"]'.encode())
    path.write_bytes(changed)
    assert config.write_default(path) is False
    assert path.read_bytes() == changed


def test_default_config_loads_with_no_account(tmp_path):
    path = tmp_path / "config.yaml"
    config.write_default(path)
    cfg = config.load(path)
    assert cfg.player_ids == [] and cfg.player_id == ""
    # With no `backup` key the file would read as one from before 0.2.9, whose OneDrive copies turn backup on
    assert (cfg.backup, cfg.backup_dir) == (False, None)
    # a missing file loads the same way (the engine on an empty root), and nothing is written
    missing = tmp_path / "none" / "config.yaml"
    assert config.load(missing).player_ids == [] and not missing.exists()
    # an old config with an empty list or no key loads too
    old = tmp_path / "old.yaml"
    old.write_text("live: true\n", encoding="utf-8")
    assert config.load(old).player_ids == []


def test_check_config_is_a_warning_without_an_account(tmp_path):
    path = tmp_path / "config.yaml"
    config.write_default(path)
    check = app_settings.check_config(path)
    assert (check.name, check.level) == ("config", "warning")
    assert check.text == "No account yet."  # Setup's Your account card says what to do
    path.write_text(f'player_ids: ["{ME}"]\n', encoding="utf-8")
    assert app_settings.check_config(path).level == "ok"


def test_first_start_config_writes_once_and_logs(tmp_path):
    root = tmp_path / "fresh" / "data"  # the frozen default root does not exist on a clean PC
    lines: list[str] = []
    assert rapp.first_start_config(root, lines.append) is True
    assert (root / "config.yaml").is_file() and lines == ["app: first start: wrote a default config.yaml"]
    assert rapp.first_start_config(root, lines.append) is False and len(lines) == 1


class _Sup:
    def __init__(self):
        self.cycles = threading.Event()
        self.log_dir = Path(".")

    def stop(self, *a, **k):
        pass

    def start(self, source=None):
        self.cycles.set()

    def status(self):  # the restart of watching first asks whether a match is live (no Stats API link here)
        return SimpleNamespace(rl_connected=False)

    def is_off(self):  # the account reply names the restart only while On
        return False


def _root_with_live_match(tmp_path) -> tuple[Path, Path]:
    """A data root: the default config.yaml with an empty replay folder, and backpost.db holding one live match."""
    root = tmp_path / "root"
    root.mkdir()
    demos = tmp_path / "demos"
    demos.mkdir()
    cfg_path = root / "config.yaml"
    config.write_default(cfg_path)
    error = app_settings.save_text(cfg_path, app_settings.apply_form(cfg_path.read_text(encoding="utf-8"),
                                                                     {"demos_dir": str(demos)}))
    assert error is None, error
    con = db.connect(root / brand.DB_NAME)
    for pid, name, team in ((ME, "Me", 0), (MATE, "Mate", 0), (STEAM, "Rival", 1)):
        con.execute("INSERT INTO live_scoreboard (match_key, received_at, player, player_name, team) "
                    "VALUES ('AB', 100.0, ?, ?, ?)", (pid, name, team))
    con.commit()
    con.close()
    return root, cfg_path


def test_pick_account_saves_through_the_validated_path_and_refuses_an_unknown_id(tmp_path, local, monkeypatch, capsys):
    root, cfg_path = _root_with_live_match(tmp_path)
    sup = _Sup()
    api = rapp.Api(sup, root / "reports", cfg_path, check_env=lambda: {"documents": tmp_path / "Documents"})
    monkeypatch.setattr(api, "run_checks", lambda: None)
    saves: list = []
    real_save = app_settings.save_text
    monkeypatch.setattr(app_settings, "save_text", lambda p, t: saves.append(t) or real_save(p, t))

    got = api.roster()
    assert got["ok"] is True and got["needs_account"] is True
    # by team, then name: Epic ids only, the Steam player of the match is not offered
    assert [(p["id"], p["platform"]) for p in got["players"]] == [(MATE, "Epic"), (ME, "Epic")]

    before = cfg_path.read_bytes()
    refused = api.pick_account(STRANGER)
    assert refused["ok"] is False and cfg_path.read_bytes() == before and saves == []
    assert not sup.cycles.is_set()

    capsys.readouterr()
    done = api.pick_account(MATE)
    assert done["ok"] is True, done
    assert len(saves) == 1 and config.load(cfg_path).player_ids == [MATE]
    assert (root / "config.yaml.bak").read_bytes() == before, "the validated path keeps the old file as .bak"
    assert sup.cycles.wait(5), "watching restarts after a pick"
    out = capsys.readouterr().out
    assert "app: account picked (Epic)" in out and MATE not in out and MATE.split(":")[1] not in out
    assert api.roster()["needs_account"] is False
    assert app_settings.check_config(cfg_path).level == "ok"


# Keys of retired features (the coach model keys, Windows toasts, the classic overlay card) are no longer
# read. An owner's config.yaml that still holds them, with any value (also one the old checks refused), loads with
# no error and no console line, and a settings save keeps the file's lines as they are.
RETIRED = {"model": ["opus", 7, "", None], "effort": ["medium", [1]], "fallback_model": ["sonnet", {"a": 1}],
           "toast": [True, False, "yes", 3], "overlay_style": ["debrief", "classic", "fancy", 0],
           "overlay_seconds": [30, -5, "long", 0], "overlay_position": ["top-left", "bottom", 9]}


def _retired_text(i: int) -> str:
    import yaml
    lines = [f'player_ids: ["{ME}"]']
    for key, values in RETIRED.items():
        value = values[i % len(values)]
        lines.append(f"{key}: {yaml.safe_dump(value, default_flow_style=True).strip().removesuffix('...').strip()}")
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize("i", range(4))
def test_retired_keys_load_silently_and_survive_a_save(tmp_path, local, capsys, i):
    path = tmp_path / "config.yaml"
    text = _retired_text(i)
    path.write_text(text, encoding="utf-8")
    capsys.readouterr()
    for _ in range(3):
        cfg = config.load(path)
        assert cfg.player_ids == [ME] and cfg.overlay is True
    assert capsys.readouterr().out == "", "a retired key printed a line at load"
    assert app_settings.check_config(path).level == "ok"
    new = app_settings.apply_form(text, {"overlay": False})  # overlay (live has no effect any more)
    assert app_settings.save_text(path, new) is None
    saved = path.read_text(encoding="utf-8")
    assert config.load(path).overlay is False
    for line in text.splitlines()[1:]:
        assert line in saved.splitlines(), (line, saved)


def test_settings_page_loads_with_no_account(tmp_path, local):
    root, cfg_path = _root_with_live_match(tmp_path)
    api = rapp.Api(SimpleNamespace(), root / "reports", cfg_path, check_env=lambda: {"documents": tmp_path / "Documents"})
    reply = api.settings()
    assert reply["error"] is None and reply["form"]["player_ids"] == []
