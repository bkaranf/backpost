"""five handlers that dropped their error now give one log line each (once-keyed where they can repeat); the
return value and the fallback stay as before. The lint (tools/lint_silent_except.py) holds them from now on."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, benchmarks, db, debrief_ui, debriefwin, epic, logutil
from backpost.metrics import METRICS


@pytest.fixture(autouse=True)
def _fresh_once():
    logutil.reset()
    yield
    logutil.reset()


def _lines(capsys, needle):
    return [line for line in capsys.readouterr().out.splitlines() if needle in line]


# ---------------------------------------------------------------- debrief_ui.band_reference
def test_band_reference_logs_once_and_falls_back(monkeypatch, capsys):
    def broken(con, playlist, **_):
        raise LookupError("no thresholds")

    monkeypatch.setattr(benchmarks, "own_reference", broken)
    assert debrief_ui.band_reference(object(), 13) is None
    lines = _lines(capsys, "band reference")
    assert lines == ["debrief: warning band reference: LookupError: no thresholds"], lines
    assert debrief_ui.band_reference(object(), 13) is None  # every live sheet build: no second line
    assert _lines(capsys, "band reference") == []


# ---------------------------------------------------------------- epic._load
SECRET = "SECRETTOKEN-abc123"


def test_epic_load_missing_file_is_signed_out_without_a_line(capsys):
    assert not epic.tokens_path().exists()
    assert epic._load() is None
    assert _lines(capsys, "epic:") == []


def test_epic_load_unreadable_path_logs_once(capsys):
    epic.tokens_path().mkdir(parents=True)  # a folder where the file should be: not FileNotFoundError
    assert epic._load() is None
    lines = _lines(capsys, "epic:")
    assert len(lines) == 1 and lines[0].startswith("epic: warning tokens read: "), lines
    assert epic._load() is None
    assert _lines(capsys, "epic:") == []


def test_epic_load_corrupt_file_logs_once_without_file_bytes(capsys):
    path = epic.tokens_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(('{"refresh_token": "' + SECRET + '"} not dpapi').encode("utf-8"))
    assert epic._load() is None  # not DPAPI data of this user: signed out
    lines = _lines(capsys, "epic:")
    assert len(lines) == 1 and lines[0].startswith("epic: warning tokens unreadable: "), lines
    assert SECRET not in lines[0] and "refresh_token" not in lines[0], lines
    assert epic._load() is None
    assert _lines(capsys, "epic:") == []


def test_epic_load_bad_json_after_decrypt_holds_no_token_text(monkeypatch, capsys):
    path = epic.tokens_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(('{"refresh_token": "' + SECRET + '"').encode("utf-8"))  # cut JSON
    monkeypatch.setattr(epic, "_dpapi", lambda data, protect: data)
    assert epic._load() is None
    lines = _lines(capsys, "epic:")
    assert len(lines) == 1 and lines[0].startswith("epic: warning tokens unreadable: JSONDecodeError: "), lines
    assert SECRET not in lines[0] and "refresh_token" not in lines[0], lines


# ---------------------------------------------------------------- _App._hook_session_end
def test_hook_session_end_logs_a_failed_hook(monkeypatch, capsys):
    class Refusing:
        def __iadd__(self, fn):
            raise TypeError("no .NET form")

    monkeypatch.setattr(app.os, "name", "nt")
    obj = app._App.__new__(app._App)
    obj.window = SimpleNamespace(native=SimpleNamespace(FormClosing=Refusing()))
    assert obj._hook_session_end() is None
    assert not getattr(obj, "_session_hooked", False)
    lines = _lines(capsys, "session-end hook")
    assert lines == ["app: warning session-end hook: TypeError: no .NET form"], lines


# ---------------------------------------------------------------- Api._latest_card
def _api(tmp_path):
    reports = tmp_path / "data" / "reports"
    reports.mkdir(parents=True)
    return app.Api(SimpleNamespace(), reports, tmp_path / "config.yaml")


def test_latest_card_bad_id_logs_once(tmp_path, capsys):
    api = _api(tmp_path)
    assert api._latest_card("not a number") == {}
    lines = _lines(capsys, "latest card id")
    assert len(lines) == 1 and lines[0].startswith("app: warning latest card id: ValueError: "), lines
    assert api._latest_card(None) == {}  # TypeError, same key: no second line
    assert _lines(capsys, "latest card id") == []


def test_latest_card_config_error_logs_once_and_keeps_the_card(tmp_path, monkeypatch, capsys):
    from backpost import config

    api = _api(tmp_path)
    con = db.connect(Path(api._db_path()))
    row = {m: 1.0 for m in METRICS}
    row.update(path="g.replay", player_id="Epic:me", played_at="2026-11-11 12-03-00", playlist_id=13, team_size=3,
               duration_s=300.0, won=1, own_score=3, opp_score=1, active_seconds=290.0)
    gid = db.insert_game(con, row)
    con.commit()
    con.close()

    def broken(*args, **kwargs):
        raise config.ConfigError("bad key")

    monkeypatch.setattr(config, "load", broken)
    card = api._latest_card(gid)
    assert card.get("own") == 3 and card.get("opp") == 1, card  # the card still fills without a config
    lines = _lines(capsys, "latest card config")
    assert lines == ["app: warning latest card config: ConfigError: bad key"], lines
    assert api._latest_card(gid).get("own") == 3
    assert _lines(capsys, "latest card config") == []


# ---------------------------------------------------------------- _Host.run cleanup
class _U32:
    def __getattr__(self, name):
        return lambda *args: 1


def test_host_exit_cleanup_logs_each_failure(monkeypatch, capsys):
    monkeypatch.setattr(debriefwin, "_native_api", lambda: (_U32(), _U32(), lambda fn: fn))
    host = debriefwin._Host()

    def fail(what):
        def raiser(*args, **kwargs):
            raise RuntimeError(what)
        return raiser

    class Window:
        destroy = staticmethod(fail("destroy"))

    host.windows = {"pill": Window()}
    for event in host.loaded.values():
        event.set()
    host._log_sheet_close = fail("sheet close")
    host._raw_input_remove = fail("raw input")
    host._esc_arm = lambda on: None
    host._hide = lambda name: None
    host.stopped.set()  # run returns at once; its finally block runs the cleanup
    assert host.run() is None
    lines = _lines(capsys, "host exit cleanup")
    assert lines == ["debrief: warning host exit cleanup: RuntimeError: sheet close",
                     "debrief: warning host exit cleanup: RuntimeError: raw input",
                     "debrief: warning host exit cleanup: RuntimeError: destroy"], lines
