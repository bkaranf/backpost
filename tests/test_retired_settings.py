"""Settings whose rows left: live match stats and the overlay background opacity take the
engine's default. config.example.yaml lists neither key and keeps backup off. A user's config.yaml that still holds
an old key loads with no fault, the key has no effect, one info line per key names it, and no file is rewritten."""
import re
from pathlib import Path
from types import SimpleNamespace

from backpost import app, app_settings, backup, config, db, live, watcher

REPO = Path(__file__).resolve().parents[1]
OLD = 'player_ids: ["Epic:me"]\nlive: false\noverlay_opacity: 0.4\nlive_record: false\n'


def test_the_example_config_keeps_backup_off_and_lists_no_retired_key(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))  # no backup folder of the host user counts
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    example = REPO / "config.example.yaml"
    text = example.read_text(encoding="utf-8")
    assert not re.search(r"(?m)^(live|overlay_opacity)\s*:", text), "a retired key in config.example.yaml"
    assert not re.search(r"(?m)^backup\s*:", text) and re.search(r"(?m)^# backup: false\b", text), "backup commented"
    cfg = config.load(example)
    assert cfg.backup is None and backup.enabled(cfg, tmp_path) is False, "off until the user turns it on"


def test_live_false_and_overlay_opacity_load_with_no_fault_and_no_effect(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(config, "_retired_said", set())
    path = tmp_path / "config.yaml"
    path.write_text(OLD, encoding="utf-8")
    before = path.read_bytes()
    capsys.readouterr()
    for _ in range(3):
        cfg = config.load(path)
        assert cfg.player_ids == ["Epic:me"] and not hasattr(cfg, "live") and not hasattr(cfg, "overlay_opacity")
    assert app_settings.check_config(path).level == "ok", "no fault"
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "retired" in ln]
    assert lines == ["config: live retired; live match stats stay on (key ignored)",
                     "config: overlay_opacity retired; the overlay background keeps its default (key ignored)"], lines
    # no effect: the overlay's next sheet takes the default background; the engine starts its live client
    assert config.overlay_opacity_at(path) == config.OVERLAY_OPACITY_DEFAULT == 0.96
    started = []
    monkeypatch.setattr(watcher, "_connection_hook", lambda stream: None)
    monkeypatch.setattr(live, "start", lambda cfg, db_path, **kw: started.append(db_path) or "client")
    con = db.connect(tmp_path / "backpost.db")
    try:
        assert watcher._start_live(cfg, con) == "client" and len(started) == 1, "live: false still starts live stats"
    finally:
        con.close()
    assert path.read_bytes() == before, "no user file is rewritten to drop a key"


def test_the_settings_answer_holds_neither_and_a_save_of_either_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    path = tmp_path / "config.yaml"
    path.write_text(OLD, encoding="utf-8")
    api = app.Api(SimpleNamespace(), tmp_path / "reports", path, match_live=lambda: False)
    api.run_checks = lambda *a, **k: None
    form = api.settings()["form"]
    assert "live" not in form and "overlay_opacity" not in form, sorted(form)
    before = path.read_bytes()
    assert api.save_settings({"live": True}) == {"ok": True, "message": "No changes."}
    assert api.save_settings({"overlay_opacity": 0.92}) == {"ok": True, "message": "No changes."}
    assert path.read_bytes() == before and not path.with_name("config.yaml.bak").exists()
    assert "live" not in app_settings.FORM_KEYS and "overlay_opacity" not in app.APPEARANCE_KEYS
