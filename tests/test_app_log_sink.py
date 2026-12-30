"""App-process log lines (logutil.emit / logutil.warn / app._log_exc / app._say) reach the supervisor's log
file even when stdout is None (the windowed Backpost.exe), without double-writing _log_line."""
from __future__ import annotations

import contextlib
import io
import logging
import multiprocessing.connection as mp_conn
import sys
import threading
import types
from types import SimpleNamespace

import pytest

from backpost import app, app_engine, app_settings, config, epic, live, logutil, paths, playback, roster, winjob

WAIT = 30.0  # generous wait limit for healthy worker threads; never a tight timing check


@pytest.fixture(autouse=True)
def _clean_logutil():
    logutil.reset()
    if hasattr(logutil, "set_sink"):
        logutil.set_sink(None)
    yield
    logutil.reset()
    if hasattr(logutil, "set_sink"):
        logutil.set_sink(None)


def test_windowed_stdout_none_warn_and_log_exc_reach_sink_once(monkeypatch):
    got: list[str] = []
    logutil.set_sink(got.append)
    monkeypatch.setattr(sys, "stdout", None)

    logutil.warn("epic", RuntimeError("boom"), "token call")
    app._log_exc("sign-in", ValueError("bad code"))
    logutil.emit("epic: browser sign-in refused by Epic (HTTP 400 invalid_grant)")

    assert got == [
        "epic: warning token call: RuntimeError: boom",
        "app: warning sign-in: ValueError: bad code",
        "epic: browser sign-in refused by Epic (HTTP 400 invalid_grant)",
    ], got


def test_windowed_stdout_none_writes_to_supervisor_log_file_once(tmp_path, monkeypatch):
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    logutil.set_sink(sup._log)
    monkeypatch.setattr(sys, "stdout", None)

    logutil.warn("epic", OSError("unreachable"), "browser sign-in")
    app._log_exc("open", RuntimeError("nope"))
    app._say("app: settings save refused: bad key")

    expected = [
        "epic: warning browser sign-in: OSError: unreachable",
        "app: warning open: RuntimeError: nope",
        "app: settings save refused: bad key",
    ]
    assert list(sup.ring) == expected
    files = list((tmp_path / "logs").glob("engine-*.txt"))
    assert len(files) == 1, files
    text = files[0].read_text(encoding="utf-8")
    for line in expected:
        assert text.count(line) == 1, (line, text)


def test_the_error_of_a_broken_check_reaches_the_log_file(tmp_path, monkeypatch):
    """The row of a broken check says that the log has details; the installed app has no stdout, only the sink."""
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    logutil.set_sink(sup._log)
    monkeypatch.setattr(sys, "stdout", None)

    def broken(folder, **_):
        raise RuntimeError("no such column")
    monkeypatch.setattr(app_settings, "check_replays", broken)
    config_path = tmp_path / "config.yaml"
    config_path.write_text("player_ids: []\n", encoding="utf-8")
    checks = {c.name: c for c in app_settings.run_checks(config_path, tmp_path, tmp_path, steam=lambda: None)}

    assert checks["replays"].level == "problem" and "the log has details" in checks["replays"].text
    text = next((tmp_path / "logs").glob("engine-*.txt")).read_text(encoding="utf-8")
    assert text.count("app: warning replays check failed: RuntimeError: no such column") == 1, text


def test_the_log_line_of_a_refused_check_gives_the_reason_and_no_folder(tmp_path, monkeypatch):
    """A log can be older than the settings: no later setting names the folder that the player had then."""
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    logutil.set_sink(sup._log)
    documents = tmp_path / "Moved Papers"
    ini = documents / paths.TAGAME_SUBDIR / app_settings.STATS_USER_INI
    ini.parent.mkdir(parents=True)
    ini.write_text("", encoding="utf-8")

    def refuse(path, *_, **_kw):
        raise PermissionError(13, "Access is denied", str(path))
    monkeypatch.setattr(app_settings, "_ini_values", refuse)
    monkeypatch.setattr(app_settings, "check_replays", refuse)
    config_path = tmp_path / "config.yaml"
    config_path.write_text("player_ids: []\n", encoding="utf-8")
    app_settings.run_checks(config_path, documents, tmp_path, steam=lambda: None)

    text = next((tmp_path / "logs").glob("engine-*.txt")).read_text(encoding="utf-8")
    reason = "PermissionError: [Errno 13] Access is denied"
    assert f"stats api ini TAStatsAPI.ini could not be read: {reason}" in text, text
    assert f"replays check failed: {reason}" in text and "Moved Papers" not in text, text


def test_the_log_lines_of_an_unreadable_replay_folder_name_no_folder(tmp_path, monkeypatch):
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    logutil.set_sink(sup._log)
    folder = tmp_path / "Moved Replays"
    folder.mkdir()

    def refuse(path):
        raise PermissionError(13, "Access is denied", str(path))
    entry = SimpleNamespace(name="a.replay", is_file=lambda: refuse(folder / "a.replay"))
    monkeypatch.setattr(app_settings.os, "scandir", lambda path: contextlib.nullcontext([entry]))
    assert app_settings.scan_replays(folder)[0] == 0
    monkeypatch.setattr(app_settings.os, "scandir", refuse)
    assert app_settings.scan_replays(folder)[1].level == "warning"

    text = "\n".join(sup.ring)
    reason = "PermissionError: [Errno 13] Access is denied"
    assert f"replay entry stat: {reason}" in text and f"replay folder check: {reason}" in text, text
    assert "Moved Replays" not in text, text


def test_log_line_writes_once_with_and_without_sink(tmp_path, monkeypatch):
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    logutil.set_sink(sup._log)
    monkeypatch.setattr(sys, "stdout", None)

    shell = app._App(None, None, sup, SimpleNamespace())
    shell._log_line("app: session shown, flashing")

    assert list(sup.ring) == ["app: session shown, flashing"]
    files = list((tmp_path / "logs").glob("engine-*.txt"))
    assert len(files) == 1, files
    text = files[0].read_text(encoding="utf-8")
    assert text.count("app: session shown, flashing") == 1, text

    # Without a registered sink, _log_line still writes once to self.sup._log (unit-test compatibility)
    logutil.set_sink(None)
    seen: list[str] = []
    shell_no_sink = app._App(None, None, SimpleNamespace(_log=seen.append), SimpleNamespace())
    shell_no_sink._log_line("app: session shown, on top")
    assert seen == ["app: session shown, on top"]


def test_raising_sink_does_not_break_warn_or_emit(capsys, monkeypatch):
    def broken(_text: str) -> None:
        raise RuntimeError("disk full")

    err_buf = io.StringIO()
    monkeypatch.setattr(sys, "__stderr__", err_buf)
    logutil.set_sink(broken)
    logutil.warn("app", ValueError("oops"), "check")
    logutil.emit("app: still alive")

    out = capsys.readouterr().out.splitlines()
    assert out == [
        "app: warning check: ValueError: oops",
        "app: still alive",
    ], out
    err_lines = err_buf.getvalue().splitlines()
    assert err_lines == [
        "logutil: warning log sink: RuntimeError: disk full",
        "logutil: warning log sink: RuntimeError: disk full",
    ], err_lines

    # Windowed exe (sys.__stderr__ is None) or a broken stderr still never breaks the caller
    monkeypatch.setattr(sys, "__stderr__", None)
    logutil.emit("app: stderr none")

    class BrokenErr:
        def write(self, _s: str) -> int:
            raise OSError("stderr closed")

        def flush(self) -> None:
            raise OSError("stderr closed")

    monkeypatch.setattr(sys, "__stderr__", BrokenErr())
    logutil.emit("app: stderr broken")
    assert capsys.readouterr().out.splitlines() == ["app: stderr none", "app: stderr broken"]


def test_no_sink_behaviour_unchanged(capsys, monkeypatch):
    logutil.set_sink(None)
    logutil.warn("app", KeyError("k"), "lookup")
    logutil.emit("app: plain line")
    app._say("app: said line")

    out = capsys.readouterr().out.splitlines()
    assert out == [
        "app: warning lookup: KeyError: 'k'",
        "app: plain line",
        "app: said line",
    ], out

    with monkeypatch.context() as inner:
        inner.setattr(sys, "stdout", None)
        logutil.warn("app", KeyError("k"), "lookup2", once="no-sink-null-stdout")
        logutil.emit("app: plain line 2")
        app._say("app: said line 2")

    assert logutil.get_sink() is None
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "", captured
    # Public proof that the null-stdout call still recorded occurrence 1 of the once key
    logutil.warn("app", KeyError("k"), "lookup2", once="no-sink-null-stdout")
    assert capsys.readouterr().out == ""
    logutil.warn_totals()
    assert capsys.readouterr().out.splitlines() == [
        "app: warning lookup2: KeyError: 'k' (total count 2, key no-sink-null-stdout)",
    ]


def test_thread_safe_concurrent_warn_and_emit(tmp_path, monkeypatch):
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    logutil.set_sink(sup._log)
    monkeypatch.setattr(sys, "stdout", None)

    threads_n, per_thread = 6, 30
    barrier = threading.Barrier(threads_n)
    errors: list[BaseException] = []

    def worker(tid: int) -> None:
        try:
            barrier.wait()
            for idx in range(per_thread):
                if idx % 2 == 0:
                    logutil.warn("app", RuntimeError(f"t{tid}-{idx}"), "concurrent")
                else:
                    logutil.emit(f"app: concurrent-emit t{tid}-{idx}")
        except BaseException as exc:  # pragma: no cover - test failure collector
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(threads_n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=WAIT)

    assert not errors, errors
    files = list((tmp_path / "logs").glob("engine-*.txt"))
    assert len(files) == 1, files
    lines = files[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == threads_n * per_thread, len(lines)
    for tid in range(threads_n):
        for idx in range(per_thread):
            needle = (f"app: warning concurrent: RuntimeError: t{tid}-{idx}" if idx % 2 == 0
                      else f"app: concurrent-emit t{tid}-{idx}")
            assert any(line.endswith(needle) for line in lines), needle


def test_warn_under_supervisor_lock_does_not_deadlock(tmp_path, monkeypatch):
    """A warn emitted while Supervisor._lock is held (for example _new_job on OSError) must not deadlock."""
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    logutil.set_sink(sup._log)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(winjob, "create", lambda **_k: (_ for _ in ()).throw(OSError("job refused")))

    got: list[object] = []

    def worker() -> None:
        with sup._lock:
            got.append(app_engine._new_job(SimpleNamespace(_handle=1)))

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout=WAIT)

    assert not t.is_alive(), "deadlock: warn under Supervisor._lock hung in sink -> Supervisor._log"
    assert got == [None], got
    assert sup.status().state in ("paused", "off")
    needle = "app: warning job object: OSError: job refused"
    assert needle in sup.lines(), sup.lines()
    files = list((tmp_path / "logs").glob("engine-*.txt"))
    assert len(files) == 1 and needle in files[0].read_text(encoding="utf-8")


def test_supervisor_run_job_object_refusal_does_not_deadlock(tmp_path, monkeypatch):
    """Supervisor._run releasing _lock before logging _new_job refusal never hangs the runner, status(), or quit()."""
    restarting = threading.Event()
    release_sleep = threading.Event()
    delays: list[float] = []
    procs: list[object] = []

    class FakeProc:
        _handle = 1

        def __init__(self, *_a, **_k):
            self.killed = False
            procs.append(self)

        def poll(self):
            return None

        def kill(self):
            self.killed = True

        def wait(self, *_a, **_k):
            return 1

    def on_sleep(delay: float) -> None:
        delays.append(delay)
        restarting.set()
        release_sleep.wait(timeout=WAIT)

    on_off = SimpleNamespace(off_stored=lambda: False, save_on_off=lambda _on: None)
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs",
                                sleep=on_sleep, on_off=on_off, popen=FakeProc)
    logutil.set_sink(sup._log)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(winjob, "create", lambda **_k: (_ for _ in ()).throw(OSError("job refused")))

    errors: list[BaseException] = []

    def runner() -> None:
        try:
            sup.start()
            assert restarting.wait(timeout=WAIT), "deadlock: Supervisor._run hung when _new_job failed"
            assert sup.status().state == "restarting"
            assert delays == [app_engine.BACKOFF[0]]
            assert len(procs) == 1 and procs[0].killed
            ring = sup.lines()
            assert "app: warning job object: OSError: job refused" in ring, ring
            assert "app: engine start failed: no job object" in ring, ring
        except BaseException as exc:  # pragma: no cover - surfaced to the test thread
            errors.append(exc)
        finally:
            release_sleep.set()
            if restarting.is_set():
                sup.quit()

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    t.join(timeout=WAIT)
    release_sleep.set()

    assert not t.is_alive(), "deadlock: Supervisor._run or quit() hung when _new_job failed"
    if errors:
        raise errors[0]


def test_missing_fetch_status_returns_none_without_spending_once_key(tmp_path, monkeypatch):
    """A missing replay-fetch.json returns None silently without spending the app-fetch-status once key."""
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    logutil.set_sink(sup._log)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(epic, "account", lambda: None)
    monkeypatch.setattr(app_settings, "check_replay_source", lambda: SimpleNamespace(text="ok", level="ok"))

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f"data_dir: {tmp_path.as_posix()}\n", encoding="utf-8")
    api = app.Api(sup, tmp_path / "reports", cfg_path, check_env=lambda: {"documents": tmp_path / "docs"})

    for _ in range(5):
        assert api.replays_status()["last_fetch"] is None
    assert [line for line in sup.lines() if line.startswith("app: warning fetch status read:")] == []

    # A later real fault logs on the very first poll (proving the once key was not spent) and dedupes thereafter
    status_path = tmp_path / "logs" / "replay-fetch.json"
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text("{corrupt", encoding="utf-8")
    assert api.replays_status()["last_fetch"] is None
    hits = [line for line in sup.lines() if line.startswith("app: warning fetch status read:")]
    assert len(hits) == 1, hits
    for _ in range(4):
        assert api.replays_status()["last_fetch"] is None
    hits_after = [line for line in sup.lines() if line.startswith("app: warning fetch status read:")]
    assert len(hits_after) == 1, hits_after


def test_polled_warns_dedupe_with_once(tmp_path, monkeypatch):
    """Polled warnings (last_fetch, Epic account, replay count, replay folder scan, roster) write one line across many polls."""
    sup = app_engine.Supervisor(["engine"], tmp_path, tmp_path / "logs")
    logutil.set_sink(sup._log)
    monkeypatch.setattr(sys, "stdout", None)

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(f"data_dir: {tmp_path.as_posix()}\n", encoding="utf-8")
    missing_docs = tmp_path / "missing-documents"
    api = app.Api(sup, tmp_path / "reports", cfg_path, check_env=lambda: {"documents": missing_docs})

    # 1 & 2. Api.replays_status polled repeatedly with corrupt replay-fetch.json and failing epic.account()
    status_path = tmp_path / "logs" / "replay-fetch.json"
    status_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text("{corrupt", encoding="utf-8")
    monkeypatch.setattr(epic, "account", lambda: (_ for _ in ()).throw(RuntimeError("epic offline")))
    monkeypatch.setattr(app_settings, "check_replay_source", lambda: SimpleNamespace(text="ok", level="ok"))
    for _ in range(4):
        res = api.replays_status()
        assert res["signed_in"] is False and res["last_fetch"] is None

    # 3. app_settings.scan_replays polled repeatedly when demos folder cannot be read
    bad_demos = tmp_path / "unreadable_demos"
    bad_demos.mkdir()
    real_scandir = app_settings.os.scandir
    monkeypatch.setattr(
        app_settings.os,
        "scandir",
        lambda p: (_ for _ in ()).throw(PermissionError("denied")) if str(p) == str(bad_demos) else real_scandir(p),
    )
    for _ in range(5):
        assert app_settings.scan_replays(bad_demos)[0] is None

    # 4. Api.roster polled repeatedly when roster.candidates raises (no signed-in Epic account -> no auto-take)
    monkeypatch.setattr(epic, "account", lambda: None)
    monkeypatch.setattr(roster, "candidates", lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("roster broken")))
    for _ in range(5):
        res = api.roster()
        assert res["ok"] is False and res["players"] == []

    # 5. Api.replays_status polled past the 60 s count cache when config.load raises (total polls per key < 10)
    tick = [app.time.monotonic()]

    def next_monotonic() -> float:
        tick[0] += 61.0
        return tick[0]

    monkeypatch.setattr(app.time, "monotonic", next_monotonic)
    monkeypatch.setattr(config, "load", lambda *_a, **_k: (_ for _ in ()).throw(OSError("bad config")))
    for _ in range(4):
        res = api.replays_status()
        assert res["count"] is None

    ring = sup.lines()
    for needle in (
        "app: warning fetch status read:",
        "app: warning Epic account:",
        "app: warning replay folder check:",
        "app: warning roster:",
        "app: warning replay count:",
    ):
        hits = [line for line in ring if line.startswith(needle)]
        assert len(hits) == 1, (needle, hits)

    # Confirm the hyphenated once key name for roster via public warn_totals()
    logutil.warn_totals()
    assert any("key app-roster)" in line for line in sup.lines()), sup.lines()


def _setup_app_run(tmp_path, monkeypatch, *, create_window=None, start=None, quit_fn=None):
    root = tmp_path / "root"
    made: list[app_engine.Supervisor] = []

    class Sup(app_engine.Supervisor):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

        def _run(self, gen):
            return None

        def quit(self, timeout=30.0):
            if quit_fn is not None:
                return quit_fn(self, timeout)
            return super().quit(timeout)

    class Event:
        def __iadd__(self, _fn):
            return self

    wv = types.ModuleType("webview")
    wv.settings = {}
    wv.create_window = create_window or (
        lambda *a, **k: SimpleNamespace(events=SimpleNamespace(closing=Event(), shown=Event()))
    )
    wv.start = start or (lambda *a, **k: None)

    class FakeApp:
        def __init__(self, *a, **k):
            self.quitting = threading.Event()
            self.icon = SimpleNamespace(stop=lambda: None)

        def on_closing(self, *a):
            pass

        on_shown = show = watch_tooltip = on_closing

        def build_icon(self):
            return SimpleNamespace(run_detached=lambda: None)

    class FakeApi:
        def __init__(self, *a, **k):
            pass

        def _take_signed_in(self, restart=False):
            pass

        def run_checks(self):
            pass

    class FakeUpdater:
        def __init__(self, *a, **k):
            self.stopped = threading.Event()

        def start(self):
            pass

    monkeypatch.setitem(sys.modules, "webview", wv)
    monkeypatch.setitem(sys.modules, "pystray", types.ModuleType("pystray"))
    monkeypatch.setattr(app, "_inst_dir", lambda: tmp_path / "inst")
    monkeypatch.setattr(app, "acquire_or_signal", lambda *a, **k: "acquired")
    monkeypatch.setattr(app, "_set_app_id", lambda: None)
    monkeypatch.setattr(app, "Api", FakeApi)
    monkeypatch.setattr(app, "_App", FakeApp)
    monkeypatch.setattr(app, "Updater", FakeUpdater)
    monkeypatch.setattr(app.frozen, "is_frozen", lambda: False)
    monkeypatch.setattr(app, "_start_root", lambda: (root, None))
    monkeypatch.setattr(app.frozen, "data_root", lambda *a, **k: root)
    monkeypatch.setattr(app.frozen, "engine_command", lambda *a, **k: ["engine"])
    monkeypatch.setattr(app_engine, "Supervisor", Sup)
    monkeypatch.setattr(playback, "active", lambda: True)
    monkeypatch.setattr(live, "coach_version", lambda: "0.0.0")
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.delenv("BACKPOST_UPDATE_FEED", raising=False)
    return made


def test_app_run_registers_and_clears_supervisor_log_sink(tmp_path, monkeypatch):
    def fake_start(*_a, **_k):
        with monkeypatch.context() as inner:
            inner.setattr(sys, "stdout", None)
            logutil.warn("epic", RuntimeError("refused"), "browser sign-in")
            app._log_exc("run-test", ValueError("bad"))

    made = _setup_app_run(tmp_path, monkeypatch, start=fake_start)

    assert app.run() == 0
    assert len(made) == 1
    sup = made[0]
    ring = list(sup.ring)
    assert ring.count("epic: warning browser sign-in: RuntimeError: refused") == 1, ring
    assert ring.count("app: warning run-test: ValueError: bad") == 1, ring

    # Sink is cleared when app.run() exits
    assert logutil.get_sink() is None
    logutil.emit("app: after exit")
    assert "app: after exit" not in list(sup.ring)


def test_app_run_clears_sink_on_early_exception_and_quit_failure(tmp_path, monkeypatch):
    # Case 1: exception between set_sink() and webview.start()
    def boom_window(*_a, **_k):
        assert logutil.get_sink() is not None
        raise RuntimeError("window create failed")

    _setup_app_run(tmp_path / "early", monkeypatch, create_window=boom_window)
    with pytest.raises(RuntimeError, match="window create failed"):
        app.run()
    assert logutil.get_sink() is None

    # Case 2: supervisor.quit() raises in the inner finally
    def boom_quit(_sup, _timeout):
        raise RuntimeError("quit failed")

    _setup_app_run(tmp_path / "quit", monkeypatch, quit_fn=boom_quit)
    with pytest.raises(RuntimeError, match="quit failed"):
        app.run()
    assert logutil.get_sink() is None

    # Case 3: exception before Supervisor is constructed (while early buffer sink is active)
    _setup_app_run(tmp_path / "pre-sup", monkeypatch)
    monkeypatch.setattr(app.token_store, "migrate",
                        lambda _p: (_ for _ in ()).throw(RuntimeError("migrate crashed")))
    with pytest.raises(RuntimeError, match="migrate crashed"):
        app.run()
    assert logutil.get_sink() is None


def test_app_run_buffers_early_logs_before_set_sink(tmp_path, monkeypatch):
    """Lines emitted before Supervisor is ready (token_store.migrate and Supervisor._stored_off) reach the log once."""
    made = _setup_app_run(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(
        app.token_store,
        "migrate",
        lambda _p: logutil.warn("secrets", OSError("dpapi unavailable"), "token migration"),
    )
    monkeypatch.setattr(
        app_settings,
        "off_stored",
        lambda: (_ for _ in ()).throw(OSError("on-off unreadable")),
    )

    assert app.run() == 0
    assert len(made) == 1
    sup = made[0]
    ring = sup.lines()
    migrate_line = "secrets: warning token migration: OSError: dpapi unavailable"
    off_line = "app: warning on/off choice read: OSError: on-off unreadable"
    version_line = "app: backpost version 0.0.0"

    assert ring.count(migrate_line) == 1, ring
    assert ring.count(off_line) == 1, ring
    assert ring.index(migrate_line) < ring.index(off_line) < ring.index(version_line), ring

    files = list(sup.log_dir.glob("engine-*.txt"))
    assert len(files) == 1, files
    text = files[0].read_text(encoding="utf-8")
    assert text.count(migrate_line) == 1, text
    assert text.count(off_line) == 1, text
    assert logutil.get_sink() is None


def test_acquire_or_signal_eof_from_running_holder_emits_no_warning(tmp_path, monkeypatch, caplog):
    """Running holder closing the pipe after 'show' (EOFError / BrokenPipeError) logs debug only, not a warning."""
    inst = tmp_path / "inst"
    inst.mkdir()
    (inst / "app.key").write_bytes(b"k" * 32)
    monkeypatch.setattr(app.lock, "acquire", lambda _path: None)
    monkeypatch.setattr(app, "CLOSE_LOCK_SECONDS", 0.0)
    monkeypatch.setattr(sys, "stdout", None)

    got: list[str] = []
    logutil.set_sink(got.append)

    def make_client(*, poll_exc=None, recv_exc=None):
        sent: list[object] = []
        closed: list[bool] = []

        class FakeConn:
            def send(self, msg):
                sent.append(msg)

            def poll(self, _timeout=0.0):
                if poll_exc is not None:
                    raise poll_exc
                return True

            def recv(self):
                if recv_exc is not None:
                    raise recv_exc
                return None

            def close(self):
                closed.append(True)

        def fake_client(_pipe, **_kwargs):
            return FakeConn()

        return fake_client, sent, closed

    # 1. Normal running holder: closes pipe after reading "show" -> recv raises EOFError -> debug only, no warning
    fake_eof, sent, closed = make_client(recv_exc=EOFError())
    monkeypatch.setattr(mp_conn, "Client", fake_eof)
    with caplog.at_level(logging.DEBUG, logger=app.__name__):
        res = app.acquire_or_signal(inst, lambda: None, pipe=r"\\.\pipe\fake-eof")
    assert res == "signalled"
    assert sent == ["show"] and closed == [True]
    assert not any(line.startswith("app: warning") for line in got), got
    assert any("signal reply" in rec.getMessage() and rec.levelno == logging.DEBUG for rec in caplog.records)

    # 2. BrokenPipeError from poll is also a normal running-holder close -> debug only, no warning
    caplog.clear()
    fake_pipe, sent2, closed2 = make_client(poll_exc=BrokenPipeError("closed"))
    monkeypatch.setattr(mp_conn, "Client", fake_pipe)
    with caplog.at_level(logging.DEBUG, logger=app.__name__):
        res = app.acquire_or_signal(inst, lambda: None, pipe=r"\\.\pipe\fake-broken")
    assert res == "signalled"
    assert sent2 == ["show"] and closed2 == [True]
    assert not any(line.startswith("app: warning") for line in got), got
    assert any("signal reply" in rec.getMessage() and rec.levelno == logging.DEBUG for rec in caplog.records)

    # 3. Any other exception from recv still emits the signal reply warning
    fake_err, _sent3, _closed3 = make_client(recv_exc=RuntimeError("corrupt reply"))
    monkeypatch.setattr(mp_conn, "Client", fake_err)
    res = app.acquire_or_signal(inst, lambda: None, pipe=r"\\.\pipe\fake-err")
    assert res == "signalled"
    assert got == ["app: warning signal reply: RuntimeError: corrupt reply"], got


def test_app_run_flushes_early_logs_on_early_exit(tmp_path, monkeypatch):
    """Pre-Supervisor crashes flush to engine-*.txt; busy and signalled exits write no file and never resolve root."""
    monkeypatch.setattr(sys, "stdout", None)

    def forbid_data_root(*_a, **_k):
        pytest.fail("the data root must not be asked for when another instance holds the app")

    # 1. busy: no log file written and data_root never resolved
    _setup_app_run(tmp_path / "busy", monkeypatch)
    monkeypatch.setattr(app, "acquire_or_signal", lambda *a, **k: "busy")
    monkeypatch.setattr(app.frozen, "data_root", forbid_data_root)
    monkeypatch.setattr(app, "_start_root", forbid_data_root)
    assert app.run() == 3
    assert not (tmp_path / "busy" / "root" / "logs").exists()
    assert logutil.get_sink() is None

    # 2. signalled with no lines: no log file written and data_root never resolved
    _setup_app_run(tmp_path / "sig-quiet", monkeypatch)
    monkeypatch.setattr(app, "acquire_or_signal", lambda *a, **k: "signalled")
    monkeypatch.setattr(app.frozen, "data_root", forbid_data_root)
    monkeypatch.setattr(app, "_start_root", forbid_data_root)
    assert app.run() == 0
    assert not (tmp_path / "sig-quiet" / "root" / "logs").exists()
    assert logutil.get_sink() is None

    # 3. signalled after a warning: lines are dropped, no log file written, and data_root never resolved
    _setup_app_run(tmp_path / "sig-warn", monkeypatch)

    def signal_with_warn(*_a, **_k):
        logutil.warn("app", OSError("pipe hiccup"), "signal")
        return "signalled"

    monkeypatch.setattr(app, "acquire_or_signal", signal_with_warn)
    monkeypatch.setattr(app.frozen, "data_root", forbid_data_root)
    monkeypatch.setattr(app, "_start_root", forbid_data_root)
    assert app.run() == 0
    assert not (tmp_path / "sig-warn" / "root" / "logs").exists()
    assert logutil.get_sink() is None

    # 4. exception before Supervisor is built: prior warning and startup crash both reach the engine log file
    _setup_app_run(tmp_path / "crash", monkeypatch)

    def boom_migrate(_p):
        logutil.warn("secrets", OSError("dpapi busy"), "token migration")
        raise RuntimeError("migrate crashed")

    monkeypatch.setattr(app.token_store, "migrate", boom_migrate)
    with pytest.raises(RuntimeError, match="migrate crashed"):
        app.run()
    crash_files = list((tmp_path / "crash" / "root" / "logs").glob("engine-*.txt"))
    assert len(crash_files) == 1, crash_files
    crash_text = crash_files[0].read_text(encoding="utf-8")
    assert "secrets: warning token migration: OSError: dpapi busy" in crash_text, crash_text
    assert "app: warning startup: RuntimeError: migrate crashed" in crash_text, crash_text
    assert logutil.get_sink() is None


def test_log_buffer_caps_lines_and_counts_dropped():
    """_LogBuffer bounds startup lines, drops oldest, emits one counted line on flush, and handles post-drain writes."""
    # Overflow: keeps newest max_lines and prepends one counted dropped line
    buf = app._LogBuffer(max_lines=3)
    for i in range(5):
        buf.write(f"line-{i}")
    got: list[str] = []
    buf.hand_off(got.append)
    assert got == [
        "app: startup log buffer full; dropped 2 older line(s)",
        "line-2",
        "line-3",
        "line-4",
    ], got

    # Exact-at-cap: no dropped summary line
    exact = app._LogBuffer(max_lines=3)
    for i in range(3):
        exact.write(f"exact-{i}")
    got_exact: list[str] = []
    exact.hand_off(got_exact.append)
    assert got_exact == ["exact-0", "exact-1", "exact-2"], got_exact

    # Drain (early exit path) returns entries and ignores stale write calls without error
    early = app._LogBuffer(max_lines=2)
    early.write("a")
    early.write("b")
    early.write("c")
    drained = [line for _ts, line in early.drain()]
    assert drained == [
        "app: startup log buffer full; dropped 1 older line(s)",
        "b",
        "c",
    ], drained
    assert early.drain() == []
    early.write("stale-after-drain")


def test_log_buffer_hand_off_is_thread_safe_and_preserves_order(monkeypatch):
    """Concurrent logutil.emit calls racing _LogBuffer.hand_off deliver every line once in per-thread order."""
    monkeypatch.setattr(sys, "stdout", None)
    threads_n, per_thread, trials = 4, 50, 20

    for _ in range(trials):
        buf = app._LogBuffer(max_lines=threads_n * per_thread + 10)
        logutil.set_sink(buf.write)
        got: list[str] = []
        got_lock = threading.Lock()
        errors: list[BaseException] = []
        barrier = threading.Barrier(threads_n + 1)

        def target(line: str) -> None:
            with got_lock:
                got.append(line)

        def writer(tid: int) -> None:
            try:
                barrier.wait(timeout=WAIT)
                for idx in range(per_thread):
                    logutil.emit(f"t{tid}-{idx}")
            except BaseException as exc:  # pragma: no cover - test failure collector
                errors.append(exc)

        workers = [threading.Thread(target=writer, args=(t,)) for t in range(threads_n)]
        for w in workers:
            w.start()
        barrier.wait(timeout=WAIT)
        buf.hand_off(target)
        for w in workers:
            w.join(timeout=WAIT)

        assert not errors, errors
        assert len(got) == threads_n * per_thread, len(got)
        assert len(set(got)) == threads_n * per_thread
        for tid in range(threads_n):
            seq = [int(line.split("-", 1)[1]) for line in got if line.startswith(f"t{tid}-")]
            assert seq == list(range(per_thread)), (tid, seq)

        # Stale reference to buf.write after hand_off forwards to target once
        buf.write("after-hand-off")
        assert got[-1] == "after-hand-off"
        logutil.set_sink(None)
