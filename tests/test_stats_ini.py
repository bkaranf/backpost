"""Setup's "Turn on" for the Stats API (backpost/stats_ini.py), its Undo, the check row's fix and undo
fields, and the two Api calls. Every file lives under tmp_path; the Rocket League process check is injected; the state
folder (LOCALAPPDATA) is a tmp folder."""
import hashlib
import json
import stat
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
    monkeypatch.setattr(stats_ini, "_folder_access_blocks", lambda: False)  # not this PC's own Windows setting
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
            f"{SECTION}\r\n; a comment\r\nPort=49123\r\nWebPort=0\r\nPacketSendRate=0\r\n\r\n"
            "[IniVersion]\r\n0=1767225600.000000\r\n")
    old = b"\xff\xfe" + text.encode("utf-16-le")
    ini.write_bytes(old)
    r = stats_ini.enable(docs, 49200, running=CLOSED)
    assert r["ok"] is True, r
    assert bak_of(docs).read_bytes() == old, "the .backpost-bak is not the old bytes"
    new = ini.read_bytes()
    assert new.startswith(b"\xff\xfe")
    got = new[2:].decode("utf-16-le")
    assert got == text.replace("WebPort=0", "WebPort=49200").replace(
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
    ini.write_bytes(sample.replace(b"WebPort=49124", b"WebPort=0"))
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
    assert not bak_of(docs).exists() and stats_ini.can_undo(docs) is False, "nothing was written, so nothing to restore"
    bak_of(docs).write_bytes(b"[older]\n")  # the copy of an earlier press is not this press's to remove
    answers = iter([False, True])
    assert stats_ini.enable(docs, 49124, running=lambda: next(answers))["ok"] is False
    assert bak_of(docs).read_bytes() == b"[older]\n" and ini.read_bytes() == b"[x]\n"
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


def _with_a_copy(docs):
    """The player's own file, then Turn on: (the ini, the bytes before)"""
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    old = f"[IniVersion]\r\n0=1\r\n\r\n{SECTION}\r\nPacketSendRate=0\r\nWebPort=49124\r\n".encode()
    ini.write_bytes(old)
    assert stats_ini.enable(docs, 49200, running=CLOSED)["ok"] is True
    return ini, old


@pytest.mark.parametrize("edit", [
    lambda data: data.replace(b"PacketSendRate=10", b"PacketSendRate=60"),  # one of the two keys
    lambda data: data.replace(b"0=1\r\n", b"0=2\r\n"),  # another line
    lambda data: data + b"[Next]\r\nPort=1\r\n",
    lambda data: b"\x80\x81",  # not plain text any more
], ids=["rate", "line", "section", "bytes"])
def test_undo_keeps_a_later_edit_of_the_players_own_file(docs, edit):
    ini, old = _with_a_copy(docs)
    changed = edit(ini.read_bytes())
    ini.write_bytes(changed)
    r = stats_ini.undo(docs, running=CLOSED)
    assert (r["ok"], r["text"], r["result"]) == (False, stats_ini.CHANGED, "refused"), r
    assert ini.read_bytes() == changed and bak_of(docs).read_bytes() == old, "both files stay"


def test_undo_keeps_an_edit_from_before_a_second_press_of_turn_on(docs):
    ini, old = _with_a_copy(docs)
    ini.write_bytes(ini.read_bytes().replace(b"0=1\r\n", b"0=1\r\nMine=1\r\n"))
    assert stats_ini.enable(docs, 49200, running=CLOSED)["ok"] is True  # the record fits the file again
    r = stats_ini.undo(docs, running=CLOSED)
    assert r["text"] == stats_ini.CHANGED and b"Mine=1" in ini.read_bytes(), r


@pytest.mark.parametrize("record", [
    lambda right: None,
    lambda right: b"{",
    lambda right: b"\xff\xfe\x00",
    lambda right: json.dumps({**right, "ini": "D:\\Other\\TAStatsAPI.ini"}).encode(),
    lambda right: json.dumps({**right, "sha256": "0" * 64}).encode(),
], ids=["none", "cut", "bytes", "path", "hash"])
def test_undo_needs_the_record_of_these_bytes(docs, record):
    """Only the two keys differ from the copy, and no record says that the app set them: the player can have."""
    ini, old = _with_a_copy(docs)
    now = ini.read_bytes()
    left = record(state())
    path = frozen.state_dir() / "stats-ini.json"
    if left is None:
        path.unlink()
    else:
        path.write_bytes(left)
    assert stats_ini.undo(docs, running=CLOSED)["text"] == stats_ini.CHANGED
    assert ini.read_bytes() == now and bak_of(docs).read_bytes() == old, "both files stay"


@pytest.mark.parametrize("lose", [lambda ini, old: ini.unlink(), lambda ini, old: ini.write_bytes(old)],
                         ids=["removed", "put back by hand"])
def test_undo_without_a_record_puts_the_copy_back_when_there_is_nothing_to_lose(docs, lose):
    ini, old = _with_a_copy(docs)
    (frozen.state_dir() / "stats-ini.json").unlink()
    lose(ini, old)
    assert stats_ini.undo(docs, running=CLOSED)["ok"] is True
    assert ini.read_bytes() == old and not bak_of(docs).exists()


def _refuse_the_write(monkeypatch, exc):
    def blocked(path, data):
        raise exc
    monkeypatch.setattr(stats_ini, "_publish_bytes", blocked)


@pytest.mark.parametrize("exc, protected, text", [
    (PermissionError(13, "Permission denied"), True,
     "Windows blocked the write. Allow Backpost in Controlled folder access."),
    (FileNotFoundError(2, "No such file or directory"), True,
     "Windows blocked the write. Allow Backpost in Controlled folder access."),
    (PermissionError(13, "Permission denied"), False,
     "Couldn't write your Rocket League settings file. Nothing changed."),
    (OSError(28, "No space left on device"), True,
     "Couldn't write your Rocket League settings file. Nothing changed."),
])
def test_a_blocked_write_names_the_cause_that_the_app_sees(docs, monkeypatch, exc, protected, text):
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    ini.write_bytes(b"[x]\n")
    _refuse_the_write(monkeypatch, exc)
    monkeypatch.setattr(stats_ini, "_folder_access_blocks", lambda: protected)
    r = stats_ini.enable(docs, 49124, running=CLOSED)
    assert (r["ok"], r["text"], r["result"]) == (False, text, "refused"), r
    assert ini.read_bytes() == b"[x]\n" and state() is None
    assert not bak_of(docs).exists() and stats_ini.can_undo(docs) is False, "nothing changed, so nothing to restore"


def test_a_read_only_file_names_itself_and_stays_as_it_is(docs, monkeypatch):
    monkeypatch.setattr(stats_ini, "_folder_access_blocks", lambda: True)  # both causes: the file's own one first
    ini = ini_of(docs)
    ini.parent.mkdir(parents=True)
    ini.write_bytes(b"[x]\n")
    ini.chmod(stat.S_IREAD)
    try:
        r = stats_ini.enable(docs, 49124, running=CLOSED)
        assert (r["ok"], r["text"]) == (
            False, "Your Rocket League settings file is read-only. Nothing changed."), r
        assert ini.read_bytes() == b"[x]\n" and not bak_of(docs).exists()
        assert not list(ini.parent.glob("*.tmp")), "a temp file was left"
    finally:
        ini.chmod(stat.S_IWRITE)


def test_an_older_copy_stays_when_a_later_write_fails(docs, monkeypatch):
    ini, old = _with_a_copy(docs)
    _refuse_the_write(monkeypatch, PermissionError(13, "Permission denied"))
    assert stats_ini.enable(docs, 49124, running=CLOSED)["ok"] is False
    assert bak_of(docs).read_bytes() == old


def test_folder_protection_reads_as_on_only_for_the_blocking_value(monkeypatch):
    found = {}

    class Key:
        def __init__(self, root, name):
            assert root == stats_ini.winreg.HKEY_LOCAL_MACHINE
            if name not in found:
                raise FileNotFoundError(2, "no key")
            self.value = found[name]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(stats_ini.winreg, "OpenKey", Key)
    monkeypatch.setattr(stats_ini.winreg, "QueryValueEx", lambda key, name: (key.value, 4))
    assert stats_ini._folder_access_blocks() is False
    for name in stats_ini._FOLDER_ACCESS_KEYS:
        for value, blocks in ((0, False), (1, True), (2, False)):  # off, block, log only
            found.clear()
            found[name] = value
            assert stats_ini._folder_access_blocks() is blocks, (name, value)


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
