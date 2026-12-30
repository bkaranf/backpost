"""Share ranked replays (backpost/replay_share.py): the stored yes with the player's key, the row's words, the calls of
the Settings page and the start of the sender. Which replays go, and when: test_replay_share_private.py (it needs real
replays). The site is a stand-in on this PC (tests/helpers_share_server.py).

Intent: the owner's ruling of 2026-12-24: off by default, the player's own key, encrypted, never in a log, a diagnostics
zip or a backup; Off removes the key; the words of the approved pictures."""
import datetime as dt
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import app, backup, brand, db, diagnostics, epic, frozen, lock, playback, replay_share, rl_launch, watcher, win_format
from helpers_share_server import KEY, share_server

YES = dt.datetime(2027, 1, 18, 20, 0).timestamp()


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(t=YES)
    monkeypatch.setattr(replay_share, "_now", lambda: now.t)
    return now


@pytest.fixture
def api(tmp_path):
    return app.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")


def _empty_db(folder):
    folder.mkdir(parents=True, exist_ok=True)
    db.connect(folder / brand.DB_NAME).close()
    return folder / brand.DB_NAME


@pytest.mark.parametrize("stored, text", [
    ({"sent": ["m"] * 14, "waiting": 2},
     "On since Mon, Jan 18. 14 replays sent, 2 waiting. Off stops new ones. Delete sent ones on ballchasing.com."),
    ({"sent": ["m"]},
     "On since Mon, Jan 18. 1 replay sent, 0 waiting. Off stops new ones. Delete sent ones on ballchasing.com."),
    ({"state": "limit", "waiting": 5}, "Your upload limit is reached. 5 replays wait and go later by themselves."),
    ({"state": "limit", "waiting": 1}, "Your upload limit is reached. 1 replay waits and goes later by itself."),
    ({"state": "refused", "waiting": 3},
     "ballchasing.com did not accept your key. Turn this off and on again to paste a new one."),
], ids=["on", "one-sent", "limit", "limit-one", "refused"])
def test_the_row_says_what_the_sender_stored(clock, monkeypatch, stored, text):
    monkeypatch.setenv("BACKPOST_TIME_FORM", "12 mdy")
    monkeypatch.setattr(win_format, "_current", None)
    replay_share.turn_on(KEY)
    assert replay_share._change(replay_share.load()["id"], **stored)
    assert replay_share.status() == {"state": stored.get("state", "on"), "text": text}


def test_off_is_the_default_and_removes_the_key_and_what_a_crash_left(clock):
    off = {"state": "off", "text": "Off. Sends each new ranked replay to ballchasing.com."}
    assert replay_share.status() == off and not replay_share.share_path().exists()
    replay_share.turn_on(f"  {KEY}\n")  # as pasted
    assert replay_share.load()["key"] == KEY
    left = replay_share.share_path().with_name(f"{replay_share.FILE}.12.34.tmp")
    left.write_bytes(replay_share.share_path().read_bytes())
    replay_share.turn_off()
    assert replay_share.status() == off
    assert [p.name for p in replay_share.share_path().parent.glob(f"{replay_share.FILE}*")] == []


def test_off_waits_for_a_save_of_the_engine(clock):
    replay_share.turn_on(KEY)
    held = lock.acquire(replay_share.share_path().with_name(replay_share.LOCK_FILE))  # the engine saves
    off = threading.Thread(target=replay_share.turn_off)
    off.start()
    off.join(0.2)
    waited = replay_share.share_path().exists()
    lock.release(held)
    off.join(10)
    assert waited and not off.is_alive() and not replay_share.share_path().exists()


def test_the_key_is_in_no_plain_file_log_line_diagnostics_zip_or_backup(clock, tmp_path, capsys):
    home = frozen.state_dir()
    data = _empty_db(home)  # the match data beside the key, as on a new install
    (home / "logs").mkdir(exist_ok=True)
    replay_share.turn_on(KEY)
    sharer = replay_share.Sharer(data, rl_up=lambda: False)
    with share_server(lambda: clock.t) as server, pytest.MonkeyPatch.context() as patch:
        patch.setattr(replay_share, "API", server.api)
        server.answers["GET"].append((500, {}, {}))
        for _ in range(2):
            sharer.tick()
            clock.t += 3600
        server.keys.clear()
        patch.setattr(replay_share, "LIMIT_CHECK_S", 0.0)
        replay_share._change(replay_share.load()["id"], checked=False)
        sharer.tick()
    assert replay_share.load()["state"] == "refused"
    log = capsys.readouterr().out
    assert "did not accept the key" in log and KEY not in log
    (home / "logs" / "engine-20270118.txt").write_text(log, encoding="utf-8")
    made = diagnostics.build(tmp_path / "Downloads", dt.datetime(2027, 1, 18, 22), state_dir=home, data_dir=home,
                             user_name="Testuser", home=tmp_path).path
    with zipfile.ZipFile(made) as zf:
        members = {name: zf.read(name) for name in zf.namelist()}
    assert "engine-20270118.txt" in members
    (tmp_path / "Cloud").mkdir()
    stamp = backup.run(SimpleNamespace(backup=True, backup_dir=str(tmp_path / "Cloud" / "BackpostBackup")), data)
    kept = {p.name: p.read_bytes() for p in stamp.rglob("*") if p.is_file()}
    assert brand.DB_NAME in kept
    for name, content in {**members, **kept, "the file": replay_share.share_path().read_bytes()}.items():
        assert KEY.encode("ascii") not in content, name
    assert not [name for name in {*members, *kept} if name.startswith("replay-share")]


def test_a_wrong_key_shows_before_the_first_match(clock, tmp_path, monkeypatch):
    data = _empty_db(tmp_path / "data")
    with share_server(lambda: clock.t) as server:
        monkeypatch.setattr(replay_share, "API", server.api)
        replay_share.turn_on("another-made-up-key")
        replay_share.Sharer(data, rl_up=lambda: False).tick()
        assert replay_share.status()["state"] == "refused" and server.requests == ["GET /api/"]


def test_the_page_turns_it_on_with_a_key_and_off(clock, api):
    assert api.replays_status()["share"]["state"] == "off"
    on = api.replays_share_on(KEY)
    assert on["ok"] and on["share"]["state"] == "on" and api.replays_status()["share"] == on["share"]
    assert KEY not in str(on) + str(api.replays_status())
    off = api.replays_share_off()
    assert off["ok"] and off["share"]["state"] == "off" and replay_share.load() is None


@pytest.mark.parametrize("typed", ["", "   ", "short", "two words of a key", "schlüssel-mit-umlaut", "k" * 201, None])
def test_what_cannot_be_a_key_turns_nothing_on(clock, api, typed):
    assert api.replays_share_on(typed) == {
        "ok": False, "message": "That is not an upload key. Copy the whole key from the upload page."}
    assert replay_share.load() is None


def test_a_yes_that_cannot_be_saved_says_so_without_the_key(clock, api, monkeypatch, capsys):
    monkeypatch.setattr(replay_share, "LOCK_WAIT_S", 0.0)
    replay_share.share_path().parent.mkdir(parents=True, exist_ok=True)
    held = lock.acquire(replay_share.share_path().with_name(replay_share.LOCK_FILE))
    try:
        assert api.replays_share_on(KEY) == {"ok": False, "message": "Try again."}
    finally:
        lock.release(held)
    assert replay_share.load() is None and KEY not in capsys.readouterr().out


def test_a_share_file_that_cannot_be_read_sends_nothing(clock, tmp_path, monkeypatch):
    """A file copied from another PC or Windows user: DPAPI opens it for nobody else."""
    data = _empty_db(tmp_path / "data")
    replay_share.turn_on(KEY)
    replay_share.share_path().write_bytes(b"\x01\x00\x00\x00 of another user")
    with share_server(lambda: clock.t) as server:
        monkeypatch.setattr(replay_share, "API", server.api)
        replay_share.Sharer(data, rl_up=lambda: False).tick()
        assert server.requests == [] and replay_share.status()["state"] == "off"


def test_a_busy_share_file_raises_and_keeps_the_senders_wait(clock, api, tmp_path, monkeypatch):
    """A temporary file read failure is not Off: Settings gets null, and the engine keeps its wait and failed map."""
    data = _empty_db(tmp_path / "data")
    replay_share.turn_on(KEY)
    sharer = replay_share.Sharer(data, rl_up=lambda: False)
    with share_server(lambda: clock.t) as server:
        monkeypatch.setattr(replay_share, "API", server.api)
        server.answers["GET"].append((500, {}, {}))
        sharer.tick()
        sharer._failed["M1"] = 2
        wait_until = sharer._next
        assert wait_until > clock.t and len(server.requests) == 1
        real_read = Path.read_bytes
        target = replay_share.share_path()

        def busy(self):
            if self == target:
                raise PermissionError("sharing violation")
            return real_read(self)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", busy)
            with pytest.raises(PermissionError):
                replay_share.status()
            assert api.replays_status()["share"] is None
            with pytest.raises(PermissionError):
                sharer.tick()
            assert sharer._may_send() is False
        assert sharer._next == wait_until and sharer._fails == 1 and sharer._failed == {"M1": 2}
        assert api.replays_status()["share"]["state"] == "on"
        clock.t += 30
        sharer.tick()
        assert len(server.requests) == 1  # wait still stands after the temporary read error


def test_the_upload_page_opens_in_the_browser_but_not_in_a_test_run(api, monkeypatch):
    opened = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    assert api.replays_share_page() == {"ok": False} and opened == []
    monkeypatch.setattr(rl_launch, "launch_disabled", lambda: False)
    assert api.replays_share_page() == {"ok": True} and opened == ["https://ballchasing.com/upload"]


@pytest.mark.parametrize("address, ok", [
    (None, False), ("", False), ("https://ballchasing.com/api", False), ("http://127.0.0.1.example.com:80/api", False),
    ("http://127.0.0.1:8123/api", True)])
def test_a_sandbox_calls_only_a_server_on_this_pc(tmp_path, monkeypatch, address, ok):
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    file = tmp_path / "share-server.txt"
    if address is not None:
        file.write_text(address, encoding="utf-8")
    monkeypatch.setenv(replay_share.FAKE_ENV, str(file))
    if ok:
        assert replay_share.api_base() == address
    else:
        with pytest.raises(replay_share.ShareError):
            replay_share.api_base()


def test_a_sandbox_with_the_real_state_folder_touches_no_share_file(monkeypatch):
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setattr(epic, "state_isolated", lambda: False)
    with pytest.raises(replay_share.ShareError):
        replay_share.turn_on(KEY)


def test_the_engine_runs_the_sender_and_stops_it(clock, tmp_path, monkeypatch):
    con = db.connect(tmp_path / brand.DB_NAME)
    ticks = []
    monkeypatch.setattr(replay_share.Sharer, "tick", lambda self: ticks.append(self.db_path))
    share = watcher._start_replay_share(con)
    deadline = time.monotonic() + 10
    while not ticks and time.monotonic() < deadline:
        time.sleep(0.01)
    share.stop()
    con.close()
    assert [str(p) for p in ticks] == [str(tmp_path / brand.DB_NAME)] and not share._thread.is_alive()


def test_a_playback_of_recorded_matches_starts_no_sender(tmp_path, monkeypatch):
    con = db.connect(tmp_path / brand.DB_NAME)
    monkeypatch.setattr(playback, "active", lambda: True)
    assert watcher._start_replay_share(con) is None
    con.close()
