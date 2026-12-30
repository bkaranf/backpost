"""A session whose replays came after Backpost judged its Rocket League run (no live stats: the replays are its only
matches). Owner's ask of 2026-12-24: "the session comes back"."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from backpost import app, app_signal, backfill, brand, config, db, focus, pipeline, watcher

OWNER = "Epic:me"
EVENING = datetime(2026, 12, 21, 20, 0, tzinfo=timezone.utc)


def _at(minutes: float) -> str:
    return (EVENING + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def _run(con, start: float, end: float, state: str, opened: str | None = None) -> int:
    return con.execute("INSERT INTO rl_sessions (started_at, ended_at, state, app_opened_at) VALUES (?, ?, ?, ?)",
                       (_at(start), _at(end), state, opened)).lastrowid


def _game(path, minute: float, won: int) -> dict:
    guid = f"{int(minute):032X}"
    return {"path": str(path), "player_id": OWNER, "played_at": _at(minute), "playlist_id": 13, "team_size": 3,
            "duration_s": 300.0, "won": won, "own_score": 3 if won else 1, "opp_score": 1 if won else 3,
            "active_seconds": 280.0, "match_guid": guid, "game_key": f"guid:{guid}|{OWNER}"}


def _listed(con) -> dict[int, tuple]:
    return {s["id"]: (s["state"], s["matches"], s["wins"], s["losses"]) for s in app.session_list(con)["sessions"]}


@pytest.fixture
def world(tmp_path, monkeypatch):
    """(cfg, con, late, signals): late(minute, won) stores one replay whose match was played then, as the watcher does;
    signals holds each ask to bring the app to the front."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text(f'player_ids: ["{OWNER}"]\nplaylists: [13]\n', encoding="utf-8")
    cfg = config.load(tmp_path / "config.yaml")
    con = db.connect(tmp_path / brand.DB_NAME)
    signals = []
    monkeypatch.setattr(app_signal, "signal_session", lambda sid, **k: signals.append(sid) or True)

    def late(minute, won):
        path = tmp_path / f"{int(minute)}.replay"
        path.write_bytes(b"made up")
        game = _game(path, minute, won)
        frames = {"meta": {"all_headers": [("MatchGUID", game["match_guid"])]}}
        monkeypatch.setattr(backfill, "process_known", lambda *a: (game, "", frames))
        return pipeline.process_game(cfg, con, path, outputs=False)

    yield cfg, con, late, signals
    con.close()


def _judge(cfg, con) -> None:
    watcher.advance_sessions(cfg, con)
    assert watcher.drain_sessions(timeout=30.0)


def test_a_session_comes_back_when_its_replays_come_late(world):
    """Rocket League closed and no replay was there, so the run read 'empty' and no page listed it. Its replays then
    list it again with its matches, without the app coming to the front. A run with no match stays out."""
    cfg, con, late, signals = world
    played, free_play = _run(con, 0, 40, "analysing"), _run(con, 60, 70, "analysing")
    con.commit()
    _judge(cfg, con)
    assert _listed(con) == {played: ("empty", 0, 0, 0), free_play: ("empty", 0, 0, 0)}

    late(10, won=1)
    assert _listed(con)[played] == ("analysing", 1, 1, 0)
    _judge(cfg, con)
    late(25, won=0)  # The next one comes when the session is already back
    _judge(cfg, con)
    assert _listed(con) == {played: ("ready", 2, 1, 1), free_play: ("empty", 0, 0, 0)}
    assert signals == []


def test_a_fault_while_a_session_comes_back_keeps_the_match(world, monkeypatch, capsys):
    """The match of a late replay is stored also when its run cannot be read at that moment."""
    cfg, con, late, _signals = world
    played = _run(con, 0, 40, "empty")
    con.commit()
    with monkeypatch.context() as broken:
        broken.setattr(focus, "run_windows", lambda _con: 1 / 0)
        assert late(10, won=1).qualifying is True
    assert "session: late game not added: ZeroDivisionError" in capsys.readouterr().out
    assert _listed(con) == {played: ("empty", 1, 1, 0)}


def test_sessions_hidden_before_the_update_show_at_the_next_start(tmp_path, monkeypatch, capsys, support):
    """Earlier versions left such a session 'empty' for good. The first start lists each one that holds a match, keeps
    the time a run was opened, and a second start changes nothing."""
    folder = tmp_path / "Demos"
    folder.mkdir()
    con = db.connect(tmp_path / brand.DB_NAME)
    first, free_play = _run(con, 0, 40, "empty"), _run(con, 60, 70, "empty")
    second = _run(con, 1440, 1480, "empty", opened="2026-12-22T20:41:00+00:00")
    for minute, won in ((10, 1), (25, 0), (1450, 1)):
        db.insert_game(con, _game(tmp_path / f"{minute}.replay", minute, won))
    con.commit()
    con.close()

    def start():
        support._run_watch(tmp_path, monkeypatch, folder, lambda n, watched: None)
        con = db.connect(tmp_path / brand.DB_NAME)
        try:
            return _listed(con), dict(con.execute("SELECT id, app_opened_at FROM rl_sessions").fetchall())
        finally:
            con.close()

    listed, opened = start()
    assert listed == {first: ("ready", 2, 1, 1), free_play: ("empty", 0, 0, 0), second: ("ready", 1, 1, 0)}
    assert opened[first] and opened[free_play] is None and opened[second] == "2026-12-22T20:41:00+00:00"
    assert "session: 2 with late replays shown again" in capsys.readouterr().out
    assert start() == (listed, opened)
    assert "shown again" not in capsys.readouterr().out
