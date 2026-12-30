"""Tests for replay download safety, batch bounds, watcher wake, identity, locks, retries, and perf."""
from __future__ import annotations

import contextlib
import http.server
import os
import threading
import time
import types
from pathlib import Path

import pytest

from helpers_watcher_replay_fetch import _offline_fetcher
from backpost import app, backfill, brand, db, game_clock, match_store, psynet, replay, replay_fetch, watcher
from conftest import OWNER_ID


@contextlib.contextmanager
def _loopback_server(handler_cls, monkeypatch):
    """Run a local loopback HTTP server and enable loopback URLs via the replica fake env."""
    monkeypatch.setenv("BACKPOST_REPLICA", "1")
    monkeypatch.setenv("BACKPOST_FAKE_PSYNET", "fake-psynet.json")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _loopback_fetcher(tmp_path, monkeypatch):
    """ReplayFetcher using the real replay_fetch._get over loopback HTTP (no Epic/PsyNet calls)."""
    from backpost import playback

    def no_external(*a, **k):
        raise AssertionError("no external network call")

    monkeypatch.setattr(psynet, "rlapi_build", no_external)
    monkeypatch.setattr(psynet, "auth_player", no_external)
    monkeypatch.setattr(psynet, "version", lambda *a, **k: ("build", "fs"))
    monkeypatch.delenv("BACKPOST_PLAYBACK", raising=False)
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(replay_fetch.epic, "session",
                        lambda *a, **k: {"account_id": "abc", "access_token": "tok", "display_name": "me"})
    demos = tmp_path / "DemosEpic"
    demos.mkdir()
    cfg = types.SimpleNamespace(player_id="Epic:abc", player_ids=["Epic:abc"], data_dir=str(tmp_path / "fetch-data"))
    con = db.connect(tmp_path / brand.DB_NAME)
    lines = []
    f = replay_fetch.ReplayFetcher(cfg, demos, con, log=lines.append)
    f.in_match = lambda: False
    f.rl_running = lambda: False
    return f, lines, con


def test_null_match_guid_uses_distinct_file_digest_keys(tmp_path, monkeypatch):
    """Two replays whose MatchGUID header is None keep empty match_guid and distinct sha256 keys."""
    f1 = tmp_path / "one.replay"
    f2 = tmp_path / "two.replay"
    f1.write_bytes(b"replay-content-one")
    f2.write_bytes(b"replay-content-two")

    def fake_meta(_path):
        return {
            "replay_meta": {
                "all_headers": [
                    ("MatchGUID", None),
                    ("MatchType", "Online"),
                    ("TeamSize", 2),
                    ("Date", "2026-10-05 21-00-00"),
                    ("TotalSecondsPlayed", 300),
                    ("Team0Score", 2),
                    ("Team1Score", 1),
                ],
                "game_type": {"playlist_id": 11},
                "team_zero": [{"remote_id": {"Epic": "abc"}, "name": "Me", "stats": {}}],
                "team_one": [],
            }
        }

    monkeypatch.setattr(replay, "_subtr", lambda: types.SimpleNamespace(get_replay_meta=fake_meta))
    info1 = replay.load_info(f1)
    info2 = replay.load_info(f2)
    assert info1.match_guid == "" and info2.match_guid == ""
    k1, g1 = backfill.game_key(f1, "Epic:abc", info1.match_guid)
    k2, g2 = backfill.game_key(f2, "Epic:abc", info2.match_guid)
    assert g1 is None and g2 is None
    assert k1.startswith("sha256:") and k2.startswith("sha256:") and k1 != k2


@pytest.mark.parametrize("payload", [b"", b"<!DOCTYPE html><html>error</html>", b"<html>502</html>"])
def test_bad_or_empty_download_rejected_and_not_recorded(tmp_path, monkeypatch, payload):
    """Empty or HTML 200 responses over real HTTP are rejected, leave no .replay file, and stay retryable."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            if payload:
                self.wfile.write(payload)

        def log_message(self, *_a):
            pass

    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    guid = "AA110000000000000000000000000001"
    try:
        with _loopback_server(Handler, monkeypatch) as base:
            monkeypatch.setattr(psynet, "match_history",
                                lambda *a, **k: [{"guid": guid, "replay_url": f"{base}/r1"}])
            assert f.fetch_now() == 0
            assert f.last_failed == 1
            assert not (f.demos_dir / f"{guid}.replay").exists()
            assert con.execute("SELECT COUNT(*) FROM fetched_replays").fetchone()[0] == 0
    finally:
        con.close()


def test_truncated_download_shorter_than_content_length_is_rejected(tmp_path, monkeypatch):
    """A download cut off before Content-Length is refused and not recorded as fetched."""
    class ShortHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "200")
            self.end_headers()
            self.wfile.write(b"REPLAY-PARTIAL")
            self.wfile.flush()

        def log_message(self, *_a):
            pass

    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    guid = "AA110000000000000000000000000005"
    try:
        with _loopback_server(ShortHandler, monkeypatch) as base:
            monkeypatch.setattr(psynet, "match_history",
                                lambda *a, **k: [{"guid": guid, "replay_url": f"{base}/short"}])
            assert f.fetch_now() == 0
            assert f.last_failed == 1
            assert not (f.demos_dir / f"{guid}.replay").exists()
            assert con.execute("SELECT COUNT(*) FROM fetched_replays").fetchone()[0] == 0
    finally:
        con.close()


def test_oversized_download_rejected(tmp_path, monkeypatch):
    """A download exceeding MAX_REPLAY_BYTES over real HTTP is rejected and not written."""
    class BigHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"x" * 64)

        def log_message(self, *_a):
            pass

    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    guid = "AA110000000000000000000000000002"
    try:
        with _loopback_server(BigHandler, monkeypatch) as base:
            monkeypatch.setattr(replay_fetch, "MAX_REPLAY_BYTES", 16)
            monkeypatch.setattr(psynet, "match_history",
                                lambda *a, **k: [{"guid": guid, "replay_url": f"{base}/big"}])
            assert f.fetch_now() == 0
            assert f.last_failed == 1
            assert not (f.demos_dir / f"{guid}.replay").exists()
    finally:
        con.close()


def test_slow_drip_download_enforces_overall_time_limit_per_receive(tmp_path, monkeypatch):
    """A slow server dripping small chunks hits DOWNLOAD_TIMEOUT_S via read1 without waiting for 64 KiB."""
    stop_srv = threading.Event()

    class DripHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            for _ in range(100):
                if stop_srv.is_set():
                    break
                try:
                    self.wfile.write(b"a")
                    self.wfile.flush()
                except OSError:
                    break
                stop_srv.wait(0.05)

        def log_message(self, *_a):
            pass

    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    guid = "AA110000000000000000000000000006"
    try:
        with _loopback_server(DripHandler, monkeypatch) as base:
            monkeypatch.setattr(replay_fetch, "DOWNLOAD_TIMEOUT_S", 0.25)
            monkeypatch.setattr(psynet, "match_history",
                                lambda *a, **k: [{"guid": guid, "replay_url": f"{base}/drip"}])
            t0 = time.monotonic()
            assert f.fetch_now() == 0
            elapsed = time.monotonic() - t0
            assert f.last_failed == 1
            assert elapsed < 2.0, f"drip download took {elapsed:.2f}s"
            assert not (f.demos_dir / f"{guid}.replay").exists()
    finally:
        stop_srv.set()
        con.close()


def test_zero_byte_existing_file_is_replaced_by_good_download(tmp_path, monkeypatch):
    """An existing 0-byte .replay file holds nothing of the player's and is replaced by the downloaded copy."""
    class GoodHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"valid replay bytes"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    guid = "AA110000000000000000000000000003"
    try:
        empty = f.demos_dir / f"{guid}.replay"
        empty.write_bytes(b"")
        with _loopback_server(GoodHandler, monkeypatch) as base:
            monkeypatch.setattr(psynet, "match_history",
                                lambda *a, **k: [{"guid": guid, "replay_url": f"{base}/r3"}])
            assert f.fetch_now() == 1
            assert empty.read_bytes() == b"valid replay bytes"
            assert con.execute("SELECT guid FROM fetched_replays").fetchall() == [(guid,)]
    finally:
        con.close()


def test_download_never_overwrites_local_replay_that_arrives_mid_transfer(tmp_path, monkeypatch):
    """A non-empty player-saved replay arriving during a download stays intact and is reconciled."""
    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    guid = "AA110000000000000000000000000004"
    final = f.demos_dir / f"{guid}.replay"

    class MidArriveHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            final.write_bytes(b"player-saved-replay")
            body = b"downloaded-replay"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    try:
        with _loopback_server(MidArriveHandler, monkeypatch) as base:
            monkeypatch.setattr(psynet, "match_history",
                                lambda *a, **k: [{"guid": guid, "replay_url": f"{base}/r4"}])
            count = f.fetch_now()
            assert count == 0
            assert final.read_bytes() == b"player-saved-replay"
            assert not list(f.demos_dir.glob("*.replay.tmp"))
            assert con.execute("SELECT guid FROM fetched_replays").fetchall() == [(guid,)]
    finally:
        con.close()


def test_stalled_batch_bounded_and_abandoned_transfer_publishes_nothing(tmp_path, monkeypatch):
    """A stalled second transfer stops after BATCH_STALL_S, wakes watcher on first, and publishes nothing late."""
    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    g1 = "AA110000000000000000000000000010"
    g2 = "AA110000000000000000000000000011"
    release = threading.Event()
    wakes = []

    class StallHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"good replay data"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.path.endswith("/slow"):
                release.wait(5.0)
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except OSError:
                pass

        def log_message(self, *_a):
            pass

    try:
        with _loopback_server(StallHandler, monkeypatch) as base:
            f.on_saved = lambda: wakes.append(True)
            monkeypatch.setattr(replay_fetch, "BATCH_STALL_S", 0.2)
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [
                {"guid": g1, "replay_url": f"{base}/fast"},
                {"guid": g2, "replay_url": f"{base}/slow"},
            ])
            t0 = time.monotonic()
            count = f.fetch_now()
            elapsed = time.monotonic() - t0
            assert count == 1
            assert f.last_failed == 1
            assert elapsed < 2.0, f"stalled batch took {elapsed:.2f}s"
            assert wakes, "watcher wake must fire on replay save"
            assert (f.demos_dir / f"{g1}.replay").is_file()
            # While the server still holds /slow open, abort_sockets() must wake the blocked read1
            # so the abandoned transfer exits and releases its transfer slot within 1 s.
            deadline = time.monotonic() + 1.0
            acquired = 0
            try:
                while acquired < replay_fetch.DOWNLOAD_WORKERS:
                    left = deadline - time.monotonic()
                    if left <= 0 or not f._transfer_slots.acquire(timeout=left):
                        break
                    acquired += 1
                assert acquired == replay_fetch.DOWNLOAD_WORKERS, (
                    f"only {acquired} of {replay_fetch.DOWNLOAD_WORKERS} transfer slots freed while server held /slow"
                )
            finally:
                for _ in range(acquired):
                    f._transfer_slots.release()
            release.set()
            time.sleep(0.15)
            assert not (f.demos_dir / f"{g2}.replay").exists(), "abandoned transfer must not publish late"
            assert con.execute("SELECT guid FROM fetched_replays").fetchall() == [(g1,)]
    finally:
        release.set()
        con.close()


def test_moving_batch_continues_past_stall_limit_while_receiving_bytes(tmp_path, monkeypatch):
    """A batch that keeps receiving data past BATCH_STALL_S finishes all replays instead of cutting them."""
    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    g1 = "AA110000000000000000000000000012"
    g2 = "AA110000000000000000000000000013"

    class MovingHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.endswith("/fast"):
                body = b"fast replay data"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                chunks = [b"chunk-data-"] * 8
                total = sum(len(c) for c in chunks)
                self.send_response(200)
                self.send_header("Content-Length", str(total))
                self.end_headers()
                for c in chunks:
                    self.wfile.write(c)
                    self.wfile.flush()
                    time.sleep(0.05)  # total ~0.40 s > BATCH_STALL_S (0.20 s), but active every 50 ms

        def log_message(self, *_a):
            pass

    try:
        with _loopback_server(MovingHandler, monkeypatch) as base:
            monkeypatch.setattr(replay_fetch, "BATCH_STALL_S", 0.2)
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [
                {"guid": g1, "replay_url": f"{base}/fast"},
                {"guid": g2, "replay_url": f"{base}/moving"},
            ])
            assert f.fetch_now() == 2
            assert f.last_failed == 0
            assert (f.demos_dir / f"{g1}.replay").is_file()
            assert (f.demos_dir / f"{g2}.replay").is_file()
    finally:
        con.close()


def test_database_failure_preserves_last_error_and_app_reports_failure(tmp_path, monkeypatch):
    """A database error during fetch keeps last_error instead of showing '0 downloaded'."""
    f, _calls, _lines, con = _offline_fetcher(tmp_path, monkeypatch)
    try:
        f.rl_running = lambda: False
        con.execute("DROP TABLE fetched_replays")
        con.commit()
        monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [])
        assert f.fetch_now() == 0
        assert f._failed is True
        assert f.last_error and f.last_error.startswith("database:")
        assert app._fetch_text(f, [], app._downloaded(0)) == app.DOWNLOAD_FAILED_TEXT
    finally:
        con.close()


def test_duplicate_guid_spellings_download_once(tmp_path, monkeypatch):
    """Two spellings of one MatchGUID in history trigger only one download, keeping the first usable URL."""
    asked = []

    class OnceHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            body = b"replay payload"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_a):
            pass

    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    try:
        with _loopback_server(OnceHandler, monkeypatch) as base:
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [
                {"guid": "aa11-0000-0000-0000-0000-0000-0000-0020", "replay_url": f"{base}/first"},
                {"guid": "AA110000000000000000000000000020", "replay_url": f"{base}/second"},
            ])
            assert f.fetch_now() == 1
            assert asked == ["/first"]
    finally:
        con.close()


def test_unreadable_game_state_counts_as_in_match(tmp_path, monkeypatch):
    """An exception reading live match state defers transfers rather than treating it as no match."""
    f, _calls, _lines, con = _offline_fetcher(tmp_path, monkeypatch)
    try:
        f.in_match = lambda: (_ for _ in ()).throw(RuntimeError("phase broken"))
        assert f._live() is True
    finally:
        con.close()

    client = types.SimpleNamespace(
        connected=True,
        overlay_phase=lambda: (_ for _ in ()).throw(RuntimeError("phase broken")),
    )
    in_match = watcher._match_and_rl(client)
    assert in_match is True


def test_async_fetch_does_not_block_rl_session_tracking_and_keeps_due_retry(tmp_path, monkeypatch):
    """A slow async fetch does not block RL session tracking and does not lose a due close retry."""
    demos = tmp_path / "demos"
    demos.mkdir()
    db_path = tmp_path / brand.DB_NAME
    con = db.connect(db_path)
    con.close()
    cfg = types.SimpleNamespace(data_dir=tmp_path / "data", player_ids=[OWNER_ID], playlists={11})
    rl = [False]
    in_download = threading.Event()
    release_download = threading.Event()

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            in_download.set()
            release_download.wait(5.0)
            body = b"replay payload"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *_a):
            pass

    with _loopback_server(SlowHandler, monkeypatch) as base:
        monkeypatch.setattr(replay_fetch.epic, "session", lambda: {"account_id": "acc1", "access_token": "tok"})
        monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [
            {"guid": "AA110000000000000000000000000030", "replay_url": f"{base}/slow"},
        ])
        f = replay_fetch.ReplayFetcher(cfg, demos, str(db_path), log=lambda _s: None)
        f.rl_running = lambda: rl[0]
        f.rl_started = lambda: time.time() - 5.0
        f.in_match = lambda: False
        f._async_fetch = True
        f._was_running = False
        f._pending = True
        try:
            f.tick(10.0)
            assert in_download.wait(3.0), "transfer thread did not start download"
            # A due retry set while _fetch_active is True must not be cleared by tick()
            f._closing = [99]
            f._close_retry_at = 11.0
            f.tick(11.5)
            assert f._close_retry_at == 11.0, "due retry must not be consumed while a fetch is still active"
            f._closing = []
            f._close_retry_at = None
            rl[0] = True
            f._next_rl = 0.0
            f.tick(12.0)
            check = db.connect(db_path)
            try:
                rows = check.execute("SELECT state FROM rl_sessions").fetchall()
            finally:
                check.close()
            assert rows == [("playing",)]
        finally:
            release_download.set()
            f.stop()
            if f._fetch_thread is not None:
                f._fetch_thread.join(timeout=5.0)


def test_sweep_replay_temps_only_deletes_backpost_owned_files(tmp_path):
    """Startup temp cleanup removes only Backpost-owned old temp files and leaves unrelated ones alone."""
    old_t = time.time() - 3600
    own_new = tmp_path / "AA110000000000000000000000000040.backpost-123-456.replay.tmp"
    own_legacy = tmp_path / "aa110000000000000000000000000041.123-456.replay.tmp"
    foreign = tmp_path / "unrelated.replay.tmp"
    for p in (own_new, own_legacy, foreign):
        p.write_bytes(b"tmp")
        os.utime(p, (old_t, old_t))
    removed = watcher.sweep_replay_temps(tmp_path)
    assert removed == 2
    assert not own_new.exists() and not own_legacy.exists()
    assert foreign.is_file()


def test_file_lock_is_not_parse_error_and_backfill_run_skips_locked_file(tmp_path, monkeypatch):
    """PermissionError propagates as OSError, storage retry retries it, and backfill.run skips locked files."""
    locked = tmp_path / "locked.replay"
    good = tmp_path / "good.replay"
    locked.write_bytes(b"data")
    good.write_bytes(b"data")
    monkeypatch.setattr(replay, "_subtr", lambda: types.SimpleNamespace(
        get_replay_meta=lambda _p: (_ for _ in ()).throw(PermissionError("locked")),
        get_replay_frames_data=lambda _p: (_ for _ in ()).throw(PermissionError("locked")),
    ))
    with pytest.raises(PermissionError):
        replay.load_info(locked)
    with pytest.raises(PermissionError):
        replay.load_frames(locked)

    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        for name, reason in (("a.replay", "error:PermissionError"),
                             ("b.replay", "error:FileNotFoundError"),
                             ("c.replay", "error:DatabaseError")):
            p = tmp_path / name
            p.write_bytes(b"data")
            db.mark_replay(con, p, "skipped", reason, None)
        con.commit()
        assert watcher._requeue_storage_errors(con) == 3
        assert con.execute("SELECT COUNT(*) FROM replays").fetchone()[0] == 0

        # backfill.run catches OSError per file, writes no replays row for it, and continues
        seen = []

        def fake_process(path, _cfg, _con):
            seen.append(Path(path).name)
            if Path(path).name == "locked.replay":
                raise PermissionError("held by scanner")
            return None, "bot in lobby", None

        monkeypatch.setattr(backfill, "process_known", fake_process)
        monkeypatch.setattr(backfill, "recompute_metrics", lambda *_a, **_k: None)
        monkeypatch.setattr(backfill.bm, "load", lambda *_a, **_k: {})
        monkeypatch.setattr(backfill.leaks, "recompute", lambda *_a, **_k: None)
        cfg = types.SimpleNamespace(player_ids=[OWNER_ID], playlists={11})
        games, skipped, already = backfill.run(cfg, con, limit=10, folder=tmp_path)
        assert set(seen) >= {"locked.replay", "good.replay"}
        assert games == 0 and skipped >= 2 and already == 0
        assert con.execute("SELECT 1 FROM replays WHERE path = ?", (str(locked),)).fetchone() is None
    finally:
        con.close()


def test_requeue_app_errors_on_version_change(tmp_path, monkeypatch):
    """Skipped replays from internal Backpost faults re-queue once when the app version changes."""
    con = db.connect(tmp_path / brand.DB_NAME)
    p1 = tmp_path / "m1.replay"
    p2 = tmp_path / "m2.replay"
    p3 = tmp_path / "other.replay"
    for p in (p1, p2, p3):
        p.write_bytes(b"data")
    try:
        db.mark_replay(con, p1, "skipped", "metrics failed: 'boost'", None)
        db.mark_replay(con, p2, "skipped", "error:ZeroDivisionError", None)
        db.mark_replay(con, p3, "skipped", "bot in lobby", None)
        con.commit()
        monkeypatch.setattr(watcher, "_app_requeue_version", lambda: "0.3.0|v1")
        assert watcher._requeue_app_errors(con) == 2
        assert watcher._requeue_app_errors(con) == 0
        left = [Path(p).name for (p,) in con.execute("SELECT path FROM replays")]
        assert left == ["other.replay"]
    finally:
        con.close()


def test_backlog_pauses_while_rocket_league_runs(tmp_path, monkeypatch):
    """Historical backlog replays are not parsed while Rocket League runs, and resume once closed."""
    p = tmp_path / "old.replay"
    p.write_bytes(b"data")
    w = watcher.Watcher(tmp_path, set())
    rl = [True]
    processed = []
    polls = [0]
    sleeps = [0]
    monkeypatch.setattr(watcher, "_process_safely", lambda _cfg, _con, path, **_k: processed.append(Path(path).name))

    def fake_poll(_now):
        polls[0] += 1
        return [p] if polls[0] == 1 else []

    monkeypatch.setattr(w, "poll_once", fake_poll)
    monkeypatch.setattr(w, "still_stable", lambda _path: True)

    def fake_sleep(_s):
        sleeps[0] += 1
        if sleeps[0] == 1:
            assert processed == [], "backlog must not parse while Rocket League runs"
            rl[0] = False
        else:
            raise KeyboardInterrupt

    t = [0.0]

    def fake_clock():
        t[0] += 1.0
        return t[0]

    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        with pytest.raises(KeyboardInterrupt):
            watcher._loop(types.SimpleNamespace(), con, tmp_path, w, 1.0, None, set(),
                          historical={str(p)}, clock=fake_clock, sleep=fake_sleep, rl_up=lambda: rl[0])
        assert processed == ["old.replay"]
    finally:
        con.close()


def test_launch_log_version_cached_by_mtime_and_size(tmp_path, monkeypatch):
    """psynet.version caches Launch.log parsing until the file's mtime or size changes."""
    log = tmp_path / "Launch.log"
    log.write_text("Log: GPsyonixBuildID 261031.63733.533021\n", encoding="utf-8")
    reads = []
    orig_read = Path.read_text

    def counted_read(self, *a, **k):
        if self == log:
            reads.append(1)
        return orig_read(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", counted_read)
    assert psynet.version(log)[0] == "261031.63733.533021"
    assert psynet.version(log)[0] == "261031.63733.533021"
    assert psynet.version(log)[0] == "261031.63733.533021"
    assert len(reads) == 1
    log.write_text("Log: GPsyonixBuildID 261013.63066.530866\nextra", encoding="utf-8")
    assert psynet.version(log)[0] == "261013.63066.530866"
    assert len(reads) == 2


def test_goal_clock_built_once_per_match_in_derive(monkeypatch):
    """match_store.derive builds in_play_mask once for a multi-goal match instead of once per goal."""
    from test_match_flow_players import OWNER, _build_3v3_frames

    frames = _build_3v3_frames()
    calls = []
    orig = game_clock.in_play_mask

    def counted(fr):
        calls.append(1)
        return orig(fr)

    monkeypatch.setattr(game_clock, "in_play_mask", counted)
    detail = match_store.derive(frames, OWNER)
    assert len(detail["goals"]) >= 2
    assert len(calls) == 1


def test_sweep_bad_replays_uses_set_aside_time_and_only_removes_backpost_copies(tmp_path):
    """sweep_bad_replays counts 7 days from set-aside time (not file mtime), ignores foreign .bad files and keeps the
    only copy of a match (the owner's ask of 2026-12-24: "a broken replay stays when it is the only copy")."""
    con = db.connect(tmp_path / brand.DB_NAME)
    old_bad = tmp_path / "G1.replay.bad"
    recent_old_mtime = tmp_path / "G2.replay.bad"
    foreign = tmp_path / "other-tool.replay.bad"
    only_copy = tmp_path / "G3.replay.bad"
    second_downloads = [tmp_path / "G1.replay", tmp_path / "G2.replay"]
    for p in (old_bad, recent_old_mtime, foreign, only_copy, *second_downloads):
        p.write_bytes(b"data")
    # Give every .bad file an old mtime (30 days ago) to prove mtime is NOT used
    ancient = time.time() - 30 * 86400
    for p in (old_bad, recent_old_mtime, foreign, only_copy):
        os.utime(p, (ancient, ancient))
    try:
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("refetched:G1", f"2026-01-01T00:00:00+00:00|{old_bad}"))
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("refetched_at:G1", "2026-01-01T00:00:00+00:00"))
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("refetched:G2", f"2026-01-01T00:00:00+00:00|{recent_old_mtime}"))
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("refetched_at:G2", "2099-01-01T00:00:00+00:00"))
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("refetched:G3", f"2026-01-01T00:00:00+00:00|{only_copy}"))
        con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", ("refetched_at:G3", "2026-01-01T00:00:00+00:00"))
        con.commit()
        assert watcher.sweep_bad_replays(con) == 1
        assert not old_bad.exists()
        assert recent_old_mtime.is_file(), "recently set-aside file must stay even with old match mtime"
        assert foreign.is_file(), "foreign .replay.bad must never be deleted"
        assert only_copy.is_file(), "a set-aside replay with no second download is the only copy"
        assert all(p.is_file() for p in second_downloads)
    finally:
        con.close()


def test_watcher_wake_interrupts_sleep_immediately():
    """watcher.wake() returns from _sleep_interruptible immediately instead of waiting out the poll sleep."""
    ev = threading.Event()
    t = threading.Timer(0.05, ev.set)
    t.start()
    try:
        t0 = time.monotonic()
        watcher._sleep_interruptible(5.0, chunk_s=1.0, wake=ev)
        elapsed = time.monotonic() - t0
        assert elapsed < 1.0, f"wake took {elapsed:.2f}s"
    finally:
        t.cancel()


def test_healthy_download_survives_one_second_mid_body_pause(tmp_path, monkeypatch):
    """A healthy download whose server pauses ~1.0 s mid-body still finishes cleanly without timing out."""
    class PauseHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            part1, part2 = b"REPLAY-FIRST-HALF-", b"SECOND-HALF-DONE"
            self.send_response(200)
            self.send_header("Content-Length", str(len(part1) + len(part2)))
            self.end_headers()
            self.wfile.write(part1)
            self.wfile.flush()
            time.sleep(1.0)  # > 0.5 s: fails under a 0.5 s per-read socket timeout in Python 3.12
            self.wfile.write(part2)
            self.wfile.flush()

        def log_message(self, *_a):
            pass

    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    guid = "AA110000000000000000000000000050"
    try:
        with _loopback_server(PauseHandler, monkeypatch) as base:
            monkeypatch.setattr(psynet, "match_history",
                                lambda *a, **k: [{"guid": guid, "replay_url": f"{base}/pause"}])
            assert f.fetch_now() == 1
            assert f.last_failed == 0
            assert (f.demos_dir / f"{guid}.replay").read_bytes() == b"REPLAY-FIRST-HALF-SECOND-HALF-DONE"
    finally:
        con.close()


def test_two_stalled_batches_never_exceed_four_concurrent_transfers(tmp_path, monkeypatch):
    """Even when a batch is abandoned while transfers wait for headers, total concurrent transfers stay <= 4."""
    lock = threading.Lock()
    active = [0]
    peak = [0]
    release = threading.Event()

    class SilentHeaderHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            try:
                if self.path.endswith("/fast"):
                    body = b"fast replay"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    release.wait(5.0)  # never sends headers until released
            finally:
                with lock:
                    active[0] -= 1

        def log_message(self, *_a):
            pass

    f, _lines, con = _loopback_fetcher(tmp_path, monkeypatch)
    try:
        with _loopback_server(SilentHeaderHandler, monkeypatch) as base:
            monkeypatch.setattr(replay_fetch, "BATCH_STALL_S", 0.15)
            monkeypatch.setattr(replay_fetch, "DOWNLOAD_TIMEOUT_S", 10.0)
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [
                {"guid": "AA110000000000000000000000000060", "replay_url": f"{base}/fast"},
                {"guid": "AA110000000000000000000000000061", "replay_url": f"{base}/hang1"},
                {"guid": "AA110000000000000000000000000062", "replay_url": f"{base}/hang2"},
                {"guid": "AA110000000000000000000000000063", "replay_url": f"{base}/hang3"},
            ])
            assert f.fetch_now() == 1  # fast finishes; 3 hang in headers past BATCH_STALL_S
            monkeypatch.setattr(psynet, "match_history", lambda *a, **k: [
                {"guid": "AA110000000000000000000000000064", "replay_url": f"{base}/fast"},
                {"guid": "AA110000000000000000000000000065", "replay_url": f"{base}/hang4"},
                {"guid": "AA110000000000000000000000000066", "replay_url": f"{base}/hang5"},
                {"guid": "AA110000000000000000000000000067", "replay_url": f"{base}/hang6"},
            ])
            assert f.fetch_now() == 1  # second batch must share the 4-transfer semaphore
            assert peak[0] <= replay_fetch.DOWNLOAD_WORKERS, f"peak concurrent transfers={peak[0]}"
    finally:
        release.set()
        con.close()
