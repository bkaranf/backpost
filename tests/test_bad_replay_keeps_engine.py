"""One bad replay never stops the engine.

A panic inside the Rust replay parser reaches Python as pyo3's `pyo3_runtime.PanicException`, which derives from
BaseException, not Exception: the installed subtr_actor extension embeds pyo3 0.27.2 and that class's docstring ("Like
SystemExit, this exception is derived from BaseException"). Such a replay is read as an unreadable replay. The metrics
recompute at start leaves a replay whose metrics fail as it is and goes on with the next game. A fake parser, no real
replay."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from backpost import backfill, config, db, leaks, logutil, replay, stats_store, watcher
from backpost.metrics import METRICS
from conftest import stand_in_frames

OWNER = "Epic:" + "b" * 32  # a made-up id
# The shape of pyo3's class: a BaseException in the module pyo3_runtime
PanicException = type("PanicException", (BaseException,), {"__module__": "pyo3_runtime"})
PANIC = "index out of bounds: the len is 0 but the index is 7"


@pytest.fixture(autouse=True)
def _scratch(tmp_path, monkeypatch):
    monkeypatch.setenv(db.SCHEMA_BACKUP_ENV, str(tmp_path / "schema-backups"))
    logutil.reset()
    yield
    logutil.reset()


def _fake_parser(monkeypatch, replay_cache, errors: dict) -> None:
    """Both reads of the binding raise errors[file name] = (class, text). The session's replay cache is taken out,
    so replay.load_info and load_frames run on every call."""
    def read(path):
        cls, text = errors[Path(path).name]
        raise cls(text)
    monkeypatch.setattr(replay, "subtr_actor", SimpleNamespace(get_replay_meta=read, get_replay_frames_data=read))
    for module in (replay, backfill):
        monkeypatch.setattr(module, "load_info", replay_cache.real_info)
        monkeypatch.setattr(module, "load_frames", replay_cache.real_frames)


def test_a_parser_panic_is_an_unreadable_replay(tmp_path, monkeypatch, capsys, replay_cache):
    """A panicking replay goes through the engine's per-file step (watcher._process_safely) as a replay the
    binding cannot read (it raises Exception): the same stored row, reason and log line (file name, error type), the
    next replay is read after it, and the next start does not queue it again. Any other BaseException from the
    parser (KeyboardInterrupt and SystemExit: the engine's stop) is not caught."""
    folder = tmp_path / "demos"
    folder.mkdir()
    panic, plain = folder / "panic.replay", folder / "plain.replay"
    panic.write_bytes(b"panic: the Rust parser panics")
    plain.write_bytes(b"plain: the binding raises Exception")
    errors = {panic.name: (PanicException, PANIC), plain.name: (Exception, "bad header")}
    _fake_parser(monkeypatch, replay_cache, errors)
    (tmp_path / "config.yaml").write_text(f'player_ids: ["{OWNER}"]\nplaylists: [11, 13]\n', encoding="utf-8")
    cfg = config.load(tmp_path / "config.yaml")
    con = db.connect(tmp_path / "backpost.db")
    try:
        capsys.readouterr()
        results = {p.name: watcher._process_safely(cfg, con, p, outputs=False) for p in (panic, plain)}
        out = capsys.readouterr().out.splitlines()
        rows = {Path(p).name: (status, reason) for p, status, reason in
                con.execute("SELECT path, status, reason FROM replays")}
        shapes = set()
        for path, (cls, text) in ((panic, errors[panic.name]), (plain, errors[plain.name])):
            status, reason = rows[path.name]
            error = f"{cls.__name__}: {text}"
            assert status == "skipped" and results[path.name].reason == reason, (path.name, rows, results)
            assert str(path) in reason and reason.endswith(error), reason
            lines = [line for line in out if path.name in line]
            assert len(lines) == 1 and reason in lines[0], out  # one log line: the file name and the error type
            shapes.add(lines[0].replace(str(path), "<path>").replace(path.name, "<file>").replace(error, "<error>"))
        assert len(shapes) == 1 and "parse_error: " in shapes.pop()  # the rule of an unreadable replay
        assert watcher.startup_unknown(folder, db.known_paths(con), con) == set()  # not parsed again at a start
    finally:
        con.close()
    for read in (replay.load_info, replay.load_frames):
        with pytest.raises(replay.ParseError) as caught:
            read(panic)
        assert isinstance(caught.value.__cause__, PanicException), caught.value.__cause__
    other = type("Stop", (BaseException,), {})  # a BaseException that is not the parser's panic
    for stop in (KeyboardInterrupt, SystemExit, other):
        errors[panic.name] = (stop, "")
        for read in (replay.load_info, replay.load_frames):
            with pytest.raises(stop):
                read(panic)


def test_the_home_card_skips_a_replay_that_panics_the_parser(monkeypatch, capsys):
    """The Home card's header read (Api._replay_card) of a replay that panics the parser gives no team and no arena
    and one warning line, as for a replay the binding cannot read. A KeyboardInterrupt or SystemExit (the engine's
    stop) is not caught."""
    import subtr_actor

    from backpost import app
    raised = []

    def read(path):
        raise raised[-1]
    monkeypatch.setattr(subtr_actor, "get_replay_meta", read)
    game = {"path": "panic.replay", "player_id": OWNER}
    for exc in (PanicException(PANIC), Exception("bad header")):
        raised.append(exc)
        capsys.readouterr()
        assert app.Api._replay_card(game) == {}
        out = capsys.readouterr().out.splitlines()
        assert out == [f"app: warning replay header: {type(exc).__name__}: {exc}"], out
    for stop in (KeyboardInterrupt, SystemExit):
        raised.append(stop())
        with pytest.raises(stop):
            app.Api._replay_card(game)


def test_the_metrics_recompute_leaves_an_odd_replay_and_goes_on(tmp_path, monkeypatch, capsys):
    """After a version change, a stored replay whose metrics raise TypeError keeps its metrics and gives one
    warning line with its file name and the error; the other games are recomputed, the version is stored, and the
    next start computes nothing again."""
    new_version = "backpost-metrics 3; subtr-actor-py 9.9.9"
    monkeypatch.setattr(stats_store, "replay_version", lambda: new_version)
    con = db.connect(tmp_path / "backpost.db")
    try:
        for i in range(3):
            path = tmp_path / f"g{i}.replay"
            path.write_bytes(b"x")
            row = {m: 1.0 for m in METRICS}
            row.update(path=str(path), player_id=OWNER, played_at=f"2026-12-0{i + 1} 20-00-00", playlist_id=11,
                       team_size=2, duration_s=300.0, won=1, own_score=1, opp_score=0, active_seconds=290.0)
            db.insert_game(con, row)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (backfill.METRICS_VERSION_KEY, "2"))
        con.commit()
        computed, recomputed = [], []
        odd = TypeError("unsupported operand type(s) for -: 'NoneType' and 'float'")

        def compute(frames, player_id):
            computed.append(Path(frames["path"]).name)
            if computed[-1] == "g1.replay":
                raise odd
            return {m: 2.0 for m in METRICS}
        monkeypatch.setattr(backfill, "load_frames", lambda p: {"path": str(p)})
        stand_in_frames(monkeypatch)
        monkeypatch.setattr(backfill, "compute_for", compute)
        monkeypatch.setattr(leaks, "recompute", lambda con, benches: recomputed.append(1))
        capsys.readouterr()
        assert backfill.recompute_metrics(con, {}) == 2
        lines = [line for line in capsys.readouterr().out.splitlines() if "metrics recompute" in line]
        assert len(lines) == 1 and "g1.replay" in lines[0] and lines[0].endswith(f"TypeError: {odd}"), lines
        cols = ", ".join(METRICS)
        assert [set(r) for r in con.execute(f"SELECT {cols} FROM games ORDER BY id")] == [{2.0}, {1.0}, {2.0}]
        assert con.execute("SELECT value FROM meta WHERE key = ?",
                           (backfill.METRICS_VERSION_KEY,)).fetchone()[0] == new_version
        assert recomputed == [1]
        assert backfill.recompute_metrics(con, {}) is None  # the next start: no second try until the next version
        assert computed == ["g2.replay", "g1.replay", "g0.replay"], computed
    finally:
        con.close()
