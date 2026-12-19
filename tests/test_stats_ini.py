"""Setup's "Turn on for me" for the Stats API (backpost/stats_ini.py), its Undo, the check row's fix and undo
fields, and the two Api calls. Every file lives under tmp_path; the Rocket League process check is injected; the state
folder (LOCALAPPDATA) is a tmp folder."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app_settings, config, frozen, stats_ini

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "app"
SECTION = "[TAGame.MatchStatsExporter_TA]"
CLOSED = lambda: False  # noqa: E731
RUNNING = lambda: True  # noqa: E731


@pytest.fixture
def docs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    # no test may fall back to the real process check
    monkeypatch.setattr(stats_ini, "rl_running_now", lambda: pytest.fail("the real Rocket League check ran"))
    return tmp_path / "Documents"


def ini_of(docs):
    return docs / "My Games" / "Rocket League" / "TAGame" / "Config" / "TAStatsAPI.ini"


def bak_of(docs):
    return ini_of(docs).with_name("TAStatsAPI.ini.backpost-bak")


def state():
    path = frozen.state_dir() / "stats-ini.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def values(path):
    return app_settings._ini_values(path, app_settings.STATS_SECTION)


def test_user_ini_path(tmp_path):
    assert stats_ini.user_ini(tmp_path) == ini_of(tmp_path)


def test_new_file_utf8_no_bom_crlf_with_the_section_and_two_keys(docs):
    r = stats_ini.enable(docs, 49124, running=CLOSED)
    assert r["ok"] is True and r["result"] == "written", r
    data = ini_of(docs).read_bytes()
    assert data == f"{SECTION}\r\nPacketSendRate=10\r\nWebPort=49124\r\n".encode("ascii"), data
    assert not bak_of(docs).exists(), "a new file has no earlier file to keep"
    assert state() == {"created": True, "sha256": hashlib.sha256(data).hexdigest(), "ini": str(ini_of(docs))}
    assert stats_ini.can_undo(docs) is True
    assert not list(ini_of(docs).parent.glob("*.tmp")), "a temp file was left"


def test_utf16_file_keeps_its_encoding_and_lines_and_gets_a_byte_copy(docs):
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    text = ("[Other.Section]\r\nPacketSendRate=99\r\n\r\n"
            f"{SECTION}\r\n; a comment\r\nPort=49123\r\nWebPort=1234\r\nPacketSendRate=0\r\n\r\n"
            "[IniVersion]\r\n0=1767225600.000000\r\n")
    old = b"\xff\xfe" + text.encode("utf-16-le")
    ini.write_bytes(old)
    r = stats_ini.enable(docs, 49200, running=CLOSED)
    assert r["ok"] is True, r
    assert bak_of(docs).read_bytes() == old, "the .backpost-bak is not the old bytes"
    new = ini.read_bytes()
    assert new.startswith(b"\xff\xfe")
    got = new[2:].decode("utf-16-le")
    assert got == text.replace("WebPort=1234", "WebPort=49200").replace(
        f"PacketSendRate=0\r\n\r\n[IniVersion]", f"PacketSendRate=10\r\n\r\n[IniVersion]"), got
    assert "[Other.Section]\r\nPacketSendRate=99\r\n" in got, "a key of another section changed"
    assert values(ini)["packetsendrate"] == "10" and values(ini)["webport"] == "49200"
    assert state()["created"] is False


def test_a_file_with_mixed_line_ends_keeps_them_and_the_check_turns_ok(docs):
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    sample = (FIXTURES / "TAStatsAPI-sample.ini").read_bytes()
    # the two lines the button writes end differently: each keeps its own end
    assert b"WebPort=49124\r\n" in sample and b"\nPacketSendRate=1\n" in sample, sample
    ini.write_bytes(sample.replace(b"WebPort=49124", b"WebPort=5"))
    cfg = config.load(Path(__file__).resolve().parents[1] / "config.example.yaml")
    before = app_settings.check_stats_api(cfg, docs, docs / "none", [docs / "none"])
    assert (before.level, before.fix, before.undo) == ("problem", "stats_api", False), before
    assert before.text.endswith("then press Turn on."), before.text  # the button is "Turn on"
    assert stats_ini.enable(docs, cfg.stats_port, running=CLOSED)["ok"] is True
    assert ini.read_bytes() == sample.replace(b"PacketSendRate=1\n", b"PacketSendRate=10\n"), ini.read_bytes()
    after = app_settings.check_stats_api(cfg, docs, docs / "none", [docs / "none"])
    assert (after.level, after.fix, after.undo) == ("ok", "", True), after


def test_missing_section_and_utf8_bom(docs):
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    ini.write_bytes(b"\xef\xbb\xbf[IniVersion]\n0=1")
    assert stats_ini.enable(docs, 49124, running=CLOSED)["ok"] is True
    assert ini.read_bytes() == (b"\xef\xbb\xbf[IniVersion]\n0=1\n\n" + SECTION.encode() + b"\nPacketSendRate=10\nWebPort=49124\n")


def test_second_enable_never_overwrites_the_backup(docs):
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    first = f"{SECTION}\nPacketSendRate=0\nWebPort=49124\n".encode()
    ini.write_bytes(first)
    assert stats_ini.enable(docs, 49124, running=CLOSED)["ok"] is True
    ini.write_bytes(f"{SECTION}\nPacketSendRate=3\nWebPort=7\n".encode())  # the player edits it since
    assert stats_ini.enable(docs, 49124, running=CLOSED)["ok"] is True
    assert bak_of(docs).read_bytes() == first, "the first copy was overwritten"


def test_refused_while_rocket_league_runs_writes_nothing(docs):
    r = stats_ini.enable(docs, 49124, running=RUNNING)
    assert (r["ok"], r["text"], r["result"]) == (False, "Close Rocket League first.", "refused")
    assert not ini_of(docs).exists() and state() is None
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    ini.write_bytes(b"[x]\n")
    assert stats_ini.enable(docs, 49124, running=RUNNING)["ok"] is False
    assert ini.read_bytes() == b"[x]\n" and not bak_of(docs).exists() and state() is None
    # the game starts between the copy and the write: the ini stays as it was
    answers = iter([False, True])
    assert stats_ini.enable(docs, 49124, running=lambda: next(answers))["text"] == "Close Rocket League first."
    assert ini.read_bytes() == b"[x]\n"
    assert stats_ini.undo(docs, running=RUNNING)["text"] == "Close Rocket League first."


def test_undo_restores_the_bytes_exactly(docs):
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    old = b"\xff\xfe" + f"{SECTION}\r\nWebPort=1\r\n".encode("utf-16-le")
    ini.write_bytes(old)
    assert stats_ini.enable(docs, 49124, running=CLOSED)["ok"] is True
    assert ini.read_bytes() != old
    r = stats_ini.undo(docs, running=CLOSED)
    assert (r["ok"], r["result"]) == (True, "restored"), r
    assert ini.read_bytes() == old
    assert not bak_of(docs).exists() and state() is None and stats_ini.can_undo(docs) is False
    assert stats_ini.undo(docs, running=CLOSED) == {"ok": False, "text": "Nothing to restore.", "result": "refused"}


def test_undo_of_an_app_made_file_removes_it_only_when_unchanged(docs):
    assert stats_ini.enable(docs, 49124, running=CLOSED)["ok"] is True
    assert stats_ini.enable(docs, 49124, running=CLOSED)["ok"] is True  # a second press keeps it app-made
    assert not bak_of(docs).exists() and state()["created"] is True
    assert stats_ini.undo(docs, running=CLOSED)["ok"] is True
    assert not ini_of(docs).exists() and state() is None


def test_undo_refuses_a_changed_app_made_file(docs):
    assert stats_ini.enable(docs, 49124, running=CLOSED)["ok"] is True
    ini = ini_of(docs)
    changed = ini.read_bytes() + b"Port=1\r\n"
    ini.write_bytes(changed)
    r = stats_ini.undo(docs, running=CLOSED)
    assert (r["ok"], r["text"]) == (False, "The file changed since; nothing restored."), r
    assert ini.read_bytes() == changed and state() is not None


def test_broken_state_record_reads_as_no_app_made_file_and_logs(docs, capsys):
    from backpost import logutil
    logutil.reset()
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    ini.write_text("", encoding="utf-8")  # a file in place: a whole record naming it as app-made gives an undo
    path = frozen.state_dir() / "stats-ini.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    assert stats_ini.can_undo(docs) is False
    out = capsys.readouterr().out
    assert "stats_ini: warning state record unreadable, read as no app-made file: JSONDecodeError" in out, out
    path.unlink()
    assert stats_ini.can_undo(docs) is False
    assert "warning" not in capsys.readouterr().out, "a missing record is the normal case and logs nothing"


def test_set_values_keeps_other_lines():
    text = f"; top\n{SECTION}\n  WebPort = 1 \nPort=0\n[Next]\nWebPort=2\n"
    assert stats_ini.set_values(text, {"PacketSendRate": 10, "WebPort": 49124}) == (
        f"; top\n{SECTION}\n  WebPort=49124\nPort=0\nPacketSendRate=10\n[Next]\nWebPort=2\n")


def test_api_calls_log_and_run_the_checks_again(docs, tmp_path, monkeypatch, capsys):
    from backpost import app
    root = tmp_path / "root"
    (root / "reports").mkdir(parents=True)
    (root / "config.yaml").write_text("player_ids: ['Epic:me']\nstats_port: 49200\n", encoding="utf-8")
    api = app.Api(SimpleNamespace(), root / "reports", root / "config.yaml",
                  check_env=lambda: {"documents": docs, "manifests_dir": tmp_path / "m", "default_roots": ()})
    runs = []
    api.run_checks = lambda: runs.append(1)
    monkeypatch.setattr(stats_ini, "rl_running_now", RUNNING)
    assert api.stats_api_enable() == {"ok": False, "text": "Close Rocket League first."}
    assert "app: stats api ini refused: Close Rocket League first." in capsys.readouterr().out
    monkeypatch.setattr(stats_ini, "rl_running_now", CLOSED)
    assert api.stats_api_enable()["ok"] is True
    assert "app: stats api ini written" in capsys.readouterr().out
    assert values(ini_of(docs))["webport"] == "49200", "the config's stats_port is not the one written"
    assert api.stats_api_undo()["ok"] is True
    assert "app: stats api ini restored" in capsys.readouterr().out
    assert runs == [1, 1, 1] and not ini_of(docs).exists()
    # Api.checks hands the row's fix and undo to the page
    api._checks = {"stats_api": app_settings.Check("stats_api", "problem", "x", fix="stats_api", undo=True)}
    row = [i for i in api.checks()["items"] if i["name"] == "stats_api"][0]
    assert (row["fix"], row["undo"]) == ("stats_api", True), row


def test_api_enable_with_a_broken_config_logs_and_writes_the_default_port(docs, tmp_path, monkeypatch, capsys):
    from backpost import app, logutil
    logutil.reset()
    root = tmp_path / "root"
    (root / "reports").mkdir(parents=True)
    (root / "config.yaml").write_text("stats_port: [not, a, port\n", encoding="utf-8")
    api = app.Api(SimpleNamespace(), root / "reports", root / "config.yaml",
                  check_env=lambda: {"documents": docs, "manifests_dir": tmp_path / "m", "default_roots": ()})
    api.run_checks = lambda: None
    monkeypatch.setattr(stats_ini, "rl_running_now", RUNNING)
    assert api.stats_api_enable() == {"ok": False, "text": "Close Rocket League first."}
    out = capsys.readouterr().out
    assert "app: warning stats api config, default port 49124:" in out, out
    assert not ini_of(docs).exists()
    monkeypatch.setattr(stats_ini, "rl_running_now", CLOSED)
    assert api.stats_api_enable()["ok"] is True
    assert values(ini_of(docs))["webport"] == "49124"
