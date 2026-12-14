"""Settings' Help card on the engine side: the settings file opens as text in the
player's editor, the third-party notices the release ships open the same way, and the settings payload carries the
release version. Nothing opens for real: the open call is a stand-in."""
import sys
from pathlib import Path
from types import SimpleNamespace

from backpost import app, frozen, live, rl_launch

REPO = Path(__file__).resolve().parents[1]


def _api(tmp_path, monkeypatch, opened):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    cfg = tmp_path / "config.yaml"
    cfg.write_text('player_ids: ["Epic:me"]\n', encoding="utf-8")
    monkeypatch.setattr(app, "_open_text", opened.append)
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)
    return app.Api(SimpleNamespace(_log=lambda line: None), tmp_path / "reports", cfg), cfg


def test_the_settings_file_opens_as_text(tmp_path, monkeypatch):
    opened = []
    api, cfg = _api(tmp_path, monkeypatch, opened)
    before = cfg.read_bytes()
    assert api.open_settings_file() == {"ok": True, "path": str(cfg)}
    assert opened == [str(cfg)] and cfg.read_bytes() == before
    cfg.unlink()
    assert api.open_settings_file() == {"ok": False, "path": ""} and opened == [str(cfg)], "no file: nothing opens"
    assert not cfg.exists(), "nothing is written"


def test_nothing_opens_under_no_launch(tmp_path, monkeypatch):
    opened = []
    api, cfg = _api(tmp_path, monkeypatch, opened)
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: True)
    assert api.open_settings_file() == {"ok": False, "path": str(cfg)}
    assert api.open_notices()["ok"] is False and opened == []


def test_the_shipped_third_party_notices_open(tmp_path, monkeypatch):
    opened = []
    api, _cfg = _api(tmp_path, monkeypatch, opened)
    assert api.open_notices() == {"ok": True, "path": str(REPO / "THIRD_PARTY_NOTICES.md")}, "the checkout's file"
    # the release: the spec puts the file at the bundle root (sys._MEIPASS)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    monkeypatch.setattr(frozen, "is_frozen", lambda: True)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    assert api.open_notices() == {"ok": False, "path": ""}, "a build without the file opens nothing"
    (bundle / "THIRD_PARTY_NOTICES.md").write_text("notices\n", encoding="utf-8")
    assert api.open_notices() == {"ok": True, "path": str(bundle / "THIRD_PARTY_NOTICES.md")}
    assert opened == [str(REPO / "THIRD_PARTY_NOTICES.md"), str(bundle / "THIRD_PARTY_NOTICES.md")]


def test_a_file_type_with_no_program_opens_in_notepad(monkeypatch):
    # Windows answers its "how do you want to open" picker for a type with no program: that is no program. The
    # look-up is a stand-in (the test never reads the host's file types)
    answers = {".txt": r"C:\Windows\system32\NOTEPAD.EXE", ".no-such-type": r"C:\Windows\system32\OpenWith.exe",
               ".empty": ""}

    def look_up(suffix):
        if suffix == ".broken":
            raise OSError("no shlwapi")
        return answers[suffix]
    assert app._has_program(".txt", look_up) is True
    assert [app._has_program(s, look_up) for s in (".no-such-type", ".empty", ".broken")] == [False] * 3
    started = []
    import subprocess
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kw: started.append(args))
    monkeypatch.setattr(app, "_has_program", lambda suffix: suffix == ".md")
    app._open_text(r"C:\data\config.yaml")
    app._open_text(r"C:\data\NOTICES.md")
    assert started == [["notepad.exe", r"C:\data\config.yaml"], ["explorer.exe", r"C:\data\NOTICES.md"]]


def test_the_settings_payload_carries_the_release_version(tmp_path, monkeypatch):
    api, _cfg = _api(tmp_path, monkeypatch, [])
    for running, shown in (("0.1.3645+abc1234", "0.1.3645"), ("0.2.1", "0.2.1"), ("abc1234", "abc1234"),
                           ("unknown", None)):
        monkeypatch.setattr(live, "coach_version", lambda running=running: running)
        assert api.settings()["version"] == shown, running
