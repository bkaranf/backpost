"""an outside string never reaches a file name or an opened URL
unchecked. Written before the implementation: backpost/guids.py does not exist yet, so every test that needs it
imports it inside the test body and fails there.

Seams chosen here (binding unless ruled otherwise):
  - backpost.guids.safe_guid(value) -> str | None and backpost.guids.safe_label(value) -> str
  - replay_fetch._get(url) raises OSError whose text starts "download refused" before anything is opened; for a
    named scheme the text is exactly "download refused: <scheme> URL"
  - the skip line is exactly "replays: skipped a match with an unusable id"
  - a redirect target is refused with the same "download refused" OSError as a first URL
  - an unsafe guid in the stream stem is "noid"; the stem stays "<date> <label> <guid>"
The redirect tests fake urllib.request.AbstractHTTPHandler.do_open (the one method both http_open and https_open
call), so the real urllib redirect machinery runs: a custom HTTPRedirectHandler, a build_opener, plain urlopen or
a manual Location loop all pass through it. No test opens a socket."""
import email.message
import gzip
import io
import json
import os
import socket
import types
import urllib.request
import urllib.response
from datetime import datetime
from pathlib import Path

import pytest

from helpers_replica_switch import NO_FAKE_PSYNET, set_switch
from helpers_watcher_replay_fetch import _offline_fetcher
from backpost import db, debrief_ui, livestream, matches, replay_fetch

REAL_GET = replay_fetch._get  # the product function; _offline_fetcher replaces the module attribute per test
SKIP_LINE = "replays: skipped a match with an unusable id"
HEX_GUID = "3DD50DDFFA4E000049A073993982B8F5"
# normalize_guid upper-cases only: on Windows "live-X\..\..\PLANTED.json" under reports/debrief is
# reports/PLANTED.json, so an unchecked guid reads and writes one folder up.
CLIMB_GUID = "x\\..\\..\\planted"


def _guids():
    from backpost import guids
    return guids


# ---------------------------------------------------------------- the helper
@pytest.mark.parametrize("value", [HEX_GUID, "R1", "GUIDLOCK", "live-pill", "a_b", "A" * 64])
def test_safe_guid_passes_usable_ids(value):
    assert _guids().safe_guid(value) == value


@pytest.mark.parametrize("value", [
    "..\\x", "C:\\x", "a/b", "x.", "-x", "_x", "NUL", "com1", "Con", "LPT9", "", None, "A" * 65, "a b", "a\nb",
    "a\x00b", "..", "x.replay"])
def test_safe_guid_refuses_unusable_ids(value):
    assert _guids().safe_guid(value) is None, repr(value)


def test_safe_guid_never_raises():
    class Broken:
        def __str__(self):
            raise ValueError("no text")
    assert _guids().safe_guid(Broken()) is None


def test_safe_label():
    safe_label = _guids().safe_label
    assert safe_label("Ranked Doubles") == "Ranked Doubles"
    assert safe_label("a\\b:c") == "a_b_c"
    assert safe_label("") == "unknown"
    assert safe_label("p" * 60) == "p" * 40
    assert safe_label("..\\..") == "_____"
    assert safe_label(11) == "11", "the stream stem passes the playlist id (an int)"


# ---------------------------------------------------------------- the replay URL
class _Resp:
    """What an opener returns for a 200: enough for _get (status, read, context manager)."""
    status = code = 200
    msg = "OK"

    def __init__(self, url, body=b"REPLAY"):
        self.url, self._body = url, body
        self._pos = 0

    def read(self, n=-1):
        if self._pos >= len(self._body):
            return b""
        end = len(self._body) if n is None or n < 0 else self._pos + n
        chunk = self._body[self._pos:end]
        self._pos = end
        return chunk

    read1 = read

    def info(self):
        return email.message.Message()

    def geturl(self):
        return self.url

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _url_of(target):
    return target if isinstance(target, str) else target.full_url


@pytest.fixture
def opened(monkeypatch):
    """Every way urllib opens a URL records it here and answers 200 (urlopen and any opener's open)."""
    seen = []

    def no_socket(*a, **k):
        raise AssertionError("the test must stay offline")

    def fake_urlopen(target, *a, **k):
        seen.append(_url_of(target))
        return _Resp(seen[-1])

    def fake_open(self, target, *a, **k):
        seen.append(_url_of(target))
        return _Resp(seen[-1])
    monkeypatch.setattr(socket.socket, "connect", no_socket)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)
    monkeypatch.setattr(replay_fetch, "_get", REAL_GET)
    monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)
    return seen


def _get_bytes(url: str) -> bytes:
    """Drive the real replay_fetch._get(url, dest) into a real temporary file and return its bytes."""
    import tempfile
    with tempfile.TemporaryFile() as fh:
        replay_fetch._get(url, fh)
        fh.seek(0)
        return fh.read()


@pytest.mark.parametrize("url, scheme", [
    ("file:///C:/Windows/win.ini", "file"), ("ftp://x/y", "ftp"), ("http://example.com/r", "http"),
    ("http://127.0.0.1:49190/r", "http"), ("http://localhost:49190/r", "http")])
def test_get_refuses_before_anything_is_opened(opened, url, scheme):
    with pytest.raises(OSError) as err:
        _get_bytes(url)
    assert opened == [], ("the URL was opened before the scheme check", opened)
    assert str(err.value) == f"download refused: {scheme} URL", str(err.value)


@pytest.mark.parametrize("url", ["//x/y", "x/y", "", "https:///r", "https://"])
def test_get_refuses_a_url_with_no_scheme_or_no_host(opened, url):
    with pytest.raises(OSError, match="^download refused"):
        _get_bytes(url)
    assert opened == [], opened


def test_get_opens_https(opened):
    assert _get_bytes("https://example.com/r") == b"REPLAY"
    assert opened == ["https://example.com/r"], opened


@pytest.mark.parametrize("url", ["http://127.0.0.1:49190/r", "http://localhost:49190/r", "http://[::1]:49190/r"])
def test_get_opens_loopback_http_under_the_fake_psynet(opened, monkeypatch, tmp_path, url):
    set_switch(monkeypatch, tmp_path / "history.json")
    assert _get_bytes(url) == b"REPLAY"
    assert opened == [url], opened


@pytest.mark.parametrize("url", ["http://example.com/r", "http://127.0.0.1.example.com/r", "file:///C:/x"])
def test_get_refuses_other_urls_under_the_fake_psynet(opened, monkeypatch, tmp_path, url):
    set_switch(monkeypatch, tmp_path / "history.json")
    with pytest.raises(OSError, match="^download refused"):
        _get_bytes(url)
    assert opened == [], opened


@pytest.mark.parametrize("switch, replica", NO_FAKE_PSYNET)
def test_get_refuses_loopback_http_in_normal_play(opened, monkeypatch, tmp_path, switch, replica):
    set_switch(monkeypatch, tmp_path / "history.json", switch, replica)
    with pytest.raises(OSError, match="^download refused: http URL$"):
        _get_bytes("http://127.0.0.1:49190/r")
    assert opened == [], opened


@pytest.fixture
def hops(monkeypatch):
    """The HTTP layer under urllib's handlers: do_open answers from `plan` {url: Location or bytes} and records
    each URL it is asked for. The file and ftp handlers only record, so a followed redirect reads nothing."""
    plan, seen = {}, []

    def no_socket(*a, **k):
        raise AssertionError("the test must stay offline")

    def do_open(self, http_class, req, **kw):
        url = req.full_url
        seen.append(url)
        answer = plan.get(url, b"REPLAY")
        headers = email.message.Message()
        if isinstance(answer, str):
            headers["Location"] = answer
            resp = urllib.response.addinfourl(io.BytesIO(b""), headers, url, 302)
            resp.msg = "Found"
        else:
            resp = urllib.response.addinfourl(io.BytesIO(answer), headers, url, 200)
            resp.msg = "OK"
        return resp

    def other_open(self, req, *a, **k):
        seen.append(req.full_url)
        return urllib.response.addinfourl(io.BytesIO(b"LOCAL"), email.message.Message(), req.full_url, 200)
    monkeypatch.setattr(socket.socket, "connect", no_socket)
    monkeypatch.setattr(urllib.request.AbstractHTTPHandler, "do_open", do_open)
    monkeypatch.setattr(urllib.request.FileHandler, "file_open", other_open)
    monkeypatch.setattr(urllib.request.FTPHandler, "ftp_open", other_open)
    monkeypatch.setattr(replay_fetch, "_get", REAL_GET)
    monkeypatch.delenv("BACKPOST_FAKE_PSYNET", raising=False)
    return plan, seen


def test_redirect_rig_follows_an_https_redirect(hops):
    """Control: the rig drives urllib's real redirect step, and https to https stays allowed."""
    plan, seen = hops
    plan["https://example.com/r"] = "https://cdn.example.com/x"
    plan["https://cdn.example.com/x"] = b"MOVED"
    assert _get_bytes("https://example.com/r") == b"MOVED"
    assert seen == ["https://example.com/r", "https://cdn.example.com/x"], seen


@pytest.mark.parametrize("target", ["http://example.com/x", "file:///x", "http://127.0.0.1:49190/x"])
def test_redirect_to_a_refused_url_is_not_followed(hops, target):
    plan, seen = hops
    plan["https://example.com/r"] = target
    with pytest.raises(OSError, match="download refused"):
        _get_bytes("https://example.com/r")
    assert seen == ["https://example.com/r"], ("the redirect target was opened", seen)


@pytest.mark.parametrize("switch, replica", NO_FAKE_PSYNET)
def test_redirect_to_loopback_http_is_refused_in_normal_play(hops, monkeypatch, tmp_path, switch, replica):
    plan, seen = hops
    set_switch(monkeypatch, tmp_path / "history.json", switch, replica)
    plan["https://example.com/r"] = "http://127.0.0.1:49190/x"
    with pytest.raises(OSError, match="^download refused: http URL$"):
        _get_bytes("https://example.com/r")
    assert seen == ["https://example.com/r"], ("the redirect target was opened", seen)


def test_redirect_to_loopback_http_is_followed_under_the_fake_psynet(hops, monkeypatch, tmp_path):
    plan, seen = hops
    set_switch(monkeypatch, tmp_path / "history.json")
    plan["http://127.0.0.1:49190/r"] = "http://127.0.0.1:49190/x"
    plan["http://127.0.0.1:49190/x"] = b"MOVED"
    assert _get_bytes("http://127.0.0.1:49190/r") == b"MOVED"
    assert seen == ["http://127.0.0.1:49190/r", "http://127.0.0.1:49190/x"], seen


# ---------------------------------------------------------------- the download name
def _files(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*") if p.is_file())


def _fetch_rig(tmp_path, monkeypatch, history):
    from helpers_watcher_replay_fetch import fake_download
    f, calls, lines, con = _offline_fetcher(tmp_path, monkeypatch)
    f.rl_running = lambda: False
    got = []

    def fake_get(url):
        got.append(url)
        return b"REPLAY:" + url.encode()
    monkeypatch.setattr(replay_fetch.psynet, "match_history", lambda *a, **k: history)
    monkeypatch.setattr(replay_fetch, "_get", fake_download(fake_get))
    return f, lines, con, got


def _demo_files(f):
    return sorted(n for n in os.listdir(f.demos_dir) if n != replay_fetch.LOCK_NAME)


def test_download_skips_a_hostile_guid(tmp_path, monkeypatch):
    def entry(guid, name):
        return {"guid": guid, "replay_url": f"https://replays.example/{name}.replay",
                "start": "2026-10-11T18:00:00", "playlist": 11}
    history = [entry("..\\evil", "evil"), entry(HEX_GUID, "good"), entry("../evil2", "evil2")]
    f, lines, con, got = _fetch_rig(tmp_path, monkeypatch, history)
    try:
        outside = [n for n in _files(tmp_path) if not n.startswith("DemosEpic")]
        assert f.fetch_now() == 1, lines
        assert got == ["https://replays.example/good.replay"], ("a request for an unusable id", got)
        assert _demo_files(f) == [f"{HEX_GUID}.replay"], _demo_files(f)
        assert not [n for n in _files(tmp_path) if "evil" in n.lower()], _files(tmp_path)
        new = [n for n in _files(tmp_path) if not n.startswith(("DemosEpic", "fetch-data")) and n not in outside]
        assert new == [], ("a file outside demos_dir", new)
        assert [g for g, in con.execute("SELECT guid FROM fetched_replays")] == [HEX_GUID]
        assert f.last_failed == 0, "a skipped entry is not a failed download"
        assert f.fetch_now() == 0, lines
        assert got == ["https://replays.example/good.replay"], got
        assert [g for g, in con.execute("SELECT guid FROM fetched_replays")] == [HEX_GUID]
        assert lines.count(SKIP_LINE) == 1, ("one line per engine run", lines)
    finally:
        con.close()


def test_download_counts_a_refused_url_as_a_failed_download(tmp_path, monkeypatch, opened):
    """Design 3, last line: _get's OSError lands in the download loop's handler (backpost/replay_fetch.py:439-446:
    _report("download"), failed += 1), so the entry leaves no file and no fetched_replays row."""
    history = [{"guid": HEX_GUID, "replay_url": "file:///C:/Windows/win.ini", "start": "2026-10-11T18:00:00",
                "playlist": 11}]
    f, lines, con, got = _fetch_rig(tmp_path, monkeypatch, history)
    monkeypatch.setattr(replay_fetch, "_get", REAL_GET)
    try:
        assert f.fetch_now() == 0, lines
        assert opened == [], ("a file URL was opened", opened)
        assert f.last_failed == 1 and f.last_error == "OSError: download refused: file URL", (f.last_failed,
                                                                                             f.last_error)
        assert _demo_files(f) == [], _demo_files(f)
        assert con.execute("SELECT COUNT(*) FROM fetched_replays").fetchone()[0] == 0
    finally:
        con.close()


# ---------------------------------------------------------------- the live sheet file
def _ended(guid):
    return ("ended", {"match_guid": guid, "playlist": 11, "own": 2, "opp": 1, "owner_team": 0,
                      "line": {"score": 310, "goals": 1, "assists": 0, "saves": 1, "shots": 2}})


def test_live_sheet_writer_writes_no_file_for_an_unsafe_guid(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    good = debrief_ui.DebriefController(lambda: 0.0, lambda *a, **k: None, {11})
    good.on_message(_ended("R1"))
    assert _files(tmp_path) == [os.path.join("reports", "debrief", "live-R1.json")], _files(tmp_path)  # control
    assert good.payload is not None and good.state == "ready"
    for guid in (CLIMB_GUID, "..\\x", "a/b", "NUL", "x."):
        bad = debrief_ui.DebriefController(lambda: 0.0, lambda *a, **k: None, {11})
        bad.on_message(_ended(guid))  # never raises
        assert _files(tmp_path) == [os.path.join("reports", "debrief", "live-R1.json")], (guid, _files(tmp_path))
        assert bad.payload is None and bad.path is None and bad.state == "hidden", (guid, bad.state)


def _plant(tmp_path):
    """A stored live sheet one folder above reports/debrief, where CLIMB_GUID points, and the same sheet under a
    usable guid (the control)."""
    sheet = {"version": 1, "game_id": None, "live": True, "live_metrics": [], "goals_live": [{"n": 1}],
             "line": {"goals": 1, "shots": 2, "saves": 1, "assists": 0},
             "voice": {"line": "planted"}}
    reports = tmp_path / "reports"
    (reports / "debrief").mkdir(parents=True)
    text = json.dumps(sheet)
    (reports / "PLANTED.json").write_text(text, encoding="utf-8")
    (reports / "debrief" / "live-R1.json").write_text(text, encoding="utf-8")
    return reports, text


def test_live_card_reads_no_file_for_an_unsafe_guid(tmp_path):
    reports, _ = _plant(tmp_path)
    assert matches.live_card(reports, "R1").get("goals_live") == [{"n": 1}]  # control: the sheet is readable
    assert matches.live_card(reports, CLIMB_GUID) == {}, "read a file outside reports/debrief"
    assert matches.live_card(reports, "..\\x") == {}


# test_stored_voice_reads_no_file_for_an_unsafe_guid left with matches.stored_voice (the coach voice reader);
# live_card above keeps the unsafe-guid read check.


# ---------------------------------------------------------------- the stream recording
WALL = datetime(2026, 10, 11, 18, 30, 15).timestamp()
STAMP = "2026-10-11 18-30"
INFO = {"owner_ids": ["Epic:abc"], "backpost_sha": "test-sha", "stats_port": 49123}


def test_stream_recording_with_an_unsafe_guid_is_kept_under_noid(tmp_path):
    folder = tmp_path / "streams"
    rec = livestream.StreamWriter(folder)
    state = livestream.StreamState("..\\x", 11, True, False, INFO)
    try:
        rec.put('{"Event":"UpdateState","Data":{}}', 1.0, WALL, state)
        rec.put('{"Event":"BallHit","Data":{}}', 1.5, WALL + 0.5, state)
    finally:
        rec.stop()
    assert _files(tmp_path) == [os.path.join("streams", f"{STAMP} 11 noid.jsonl.gz")], _files(tmp_path)
    with gzip.open(folder / f"{STAMP} 11 noid.jsonl.gz", "rt", encoding="utf-8") as fh:
        rows = [json.loads(x) for x in fh]
    assert rows[0]["kind"] == "header" and rows[0]["match_guid"] == "..\\x", ("the header keeps the raw id", rows[0])
    assert rows[0]["playlist"] == 11 and len([r for r in rows if "raw" in r]) == 2, rows


def test_stream_stem_has_no_path_characters(tmp_path):
    folder = tmp_path / "streams"
    rec = livestream.StreamWriter(folder)
    rec.stop()  # the writer thread is gone: _open runs here, on this thread only
    cur = livestream._Recording("..\\x")
    cur.playlist, cur.owner_seen, cur.info = "a\\b", True, INFO
    cur.lines = [(1.0, WALL, '{"Event":"UpdateState","Data":{}}', None)]
    try:
        rec._open(cur)
    except OSError:
        pass  # today's stem names a folder that does not exist; the asserts below say why
    finally:
        if cur.fh is not None:
            cur.fh.close()
    assert cur.stem == f"{STAMP} a_b noid", cur.stem
    assert "\\" not in cur.stem and "/" not in cur.stem and ".." not in cur.stem, cur.stem
    assert cur.part is not None and cur.part.parent == folder and cur.part.is_file(), cur.part
    assert _files(tmp_path) == [os.path.join("streams", f"{STAMP} a_b noid.jsonl.part")], _files(tmp_path)


# ---------------------------------------------------------------- three more sites
# Seams chosen here (binding unless ruled otherwise):
#   - backpost.playback._sandbox_name(guid, now) -> str: the sandbox folder's name (no path), "<id>-<now:%Y%m%d-%H%M%S>"
#     where <id> is safe_guid(guid) or "noid"; cli builds Path(cfg.data_dir) / "playback" / _sandbox_name(guid, now)
#   - watcher._copy_to_stream and ReplayFetcher.arrived keep their signatures
# Stream stems are "<date> <label> <guid>" and a label may hold a space, so "<date> Casual A B" is a real name for
# another match's recording (label "Casual A", guid "B") and the glob "* A B.jsonl.part" hits it.
OTHER_STREAMS = (f"{STAMP} 11 AAAA.jsonl.gz", f"{STAMP} Casual A B.jsonl.part")


def _stream_rig(tmp_path, monkeypatch, support, guid, streams=OTHER_STREAMS):
    from backpost import playback
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.setattr(playback, "active", lambda: False)
    data = tmp_path / "data"
    folder = data / "live-streams"
    folder.mkdir(parents=True)
    for name in streams:
        (folder / name).write_bytes(b"STREAM")
    replay = tmp_path / "g.replay"
    replay.write_bytes(b"REPLAY-BYTES")
    con = db.connect(tmp_path / "backpost.db")
    gid = support._add_game(con, "2026-10-11 17-00-00", path=str(replay))
    con.execute("UPDATE games SET match_guid = ? WHERE id = ?", (guid, gid))
    con.commit()
    return types.SimpleNamespace(data_dir=str(data)), con, types.SimpleNamespace(game_id=gid), replay, folder


def test_stream_replay_copy_skips_an_unsafe_guid(tmp_path, monkeypatch, support, capsys):
    # One climbing id; the refusal table above owns the other unusable ids
    from backpost import watcher
    guid = "..\\x"
    cfg, con, result, replay, folder = _stream_rig(tmp_path, monkeypatch, support, guid)
    try:
        watcher._copy_to_stream(cfg, con, result, replay)  # never raises
        assert _files(folder) == sorted(OTHER_STREAMS), (
            "a replay copied beside another match's stream", guid, _files(folder))
        assert sorted(p.name for p in tmp_path.rglob("*.replay")) == ["g.replay"], _files(tmp_path)
        assert capsys.readouterr().out == "", "an unsafe guid is 'no id', no log line"
    finally:
        con.close()


def test_stream_replay_copy_still_copies_for_a_safe_guid(tmp_path, monkeypatch, support, capsys):
    """Pin: a usable guid's own recording gets the replay, the other match's recording does not."""
    from backpost import watcher
    own = f"{STAMP} 11 {HEX_GUID}.jsonl.gz"
    cfg, con, result, replay, folder = _stream_rig(tmp_path, monkeypatch, support, HEX_GUID.lower(),
                                                   streams=OTHER_STREAMS + (own,))
    try:
        watcher._copy_to_stream(cfg, con, result, replay)
        assert sorted(p.name for p in folder.glob("*.replay")) == [f"{STAMP} 11 {HEX_GUID}.replay"], _files(tmp_path)
        assert (folder / f"{STAMP} 11 {HEX_GUID}.replay").read_bytes() == b"REPLAY-BYTES"
        assert capsys.readouterr().out == ""
    finally:
        con.close()


SANDBOX_NOW = datetime(2026, 10, 11, 18, 30, 15)


def test_playback_sandbox_name_is_noid_for_an_unsafe_guid():
    # One climbing id; the refusal table above owns the other unusable ids
    from backpost import playback
    guid = "..\\..\\x"
    name = playback._sandbox_name(guid, SANDBOX_NOW)
    assert name == "noid-20261011-183015", ("the header's match_guid named the sandbox", guid, name)


def test_playback_sandbox_name_keeps_a_safe_guid():
    """Pin of the name's shape: <guid>-<stamp>, the guid as given (not upper-cased)."""
    from backpost import playback
    assert playback._sandbox_name(HEX_GUID, SANDBOX_NOW) == f"{HEX_GUID}-20261011-183015"
    assert playback._sandbox_name("live-pill", SANDBOX_NOW) == "live-pill-20261011-183015"


def _arrived_rig(tmp_path, monkeypatch):
    f, calls, lines, con = _offline_fetcher(tmp_path, monkeypatch)
    f.demos_dir = tmp_path / "demos"
    f.demos_dir.mkdir()
    return f, con


def test_arrived_probes_no_file_for_an_unsafe_guid(tmp_path, monkeypatch):
    f, con = _arrived_rig(tmp_path, monkeypatch)
    try:
        without = f.arrived("..\\x")
        assert without is False, "control: no file, no row"
        (tmp_path / "x.replay").write_bytes(b"REPLAY")  # demos/..\x.replay
        assert f.arrived("..\\x") is without, "a file outside demos_dir counted as the match's replay"
        (tmp_path / "X.replay").write_bytes(b"REPLAY")  # the normalised key, on a case-sensitive folder
        assert f.arrived("..\\x") is without
    finally:
        con.close()


def test_arrived_still_finds_a_safe_guids_replay(tmp_path, monkeypatch):
    """Pin: <guid>.replay in the demos folder is the match's replay."""
    f, con = _arrived_rig(tmp_path, monkeypatch)
    try:
        assert f.arrived(HEX_GUID) is False
        (f.demos_dir / f"{HEX_GUID}.replay").write_bytes(b"REPLAY")
        assert f.arrived(HEX_GUID) is True
        assert f.arrived(HEX_GUID.lower()) is True, "the normalised key is probed too"
    finally:
        con.close()
