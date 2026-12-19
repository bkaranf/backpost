"""A new replay file is parsed with no open database write transaction."""
from __future__ import annotations

from types import SimpleNamespace

from backpost import backfill, db
from backpost.replay import ParseError

OWNER = "epic|owner"


def test_new_replay_parse_runs_outside_a_write_transaction(tmp_path, monkeypatch):
    replay_path = tmp_path / "new.replay"
    replay_path.write_bytes(b"replay-bytes")
    info = SimpleNamespace(match_guid=None)
    seen = []

    def stub_frames(_path):
        seen.append(con.in_transaction)
        raise ParseError("stub stops after the parse")

    monkeypatch.setattr(backfill, "load_info", lambda _p: info)
    monkeypatch.setattr(backfill, "_match_player", lambda _info, _cfg: (OWNER, ""))
    monkeypatch.setattr(backfill, "load_frames", stub_frames)

    con = db.connect(tmp_path / "backpost.db")
    try:
        game, reason, frames = backfill._process(replay_path, SimpleNamespace(), con=con)
        assert (game, frames) == (None, None)
        assert reason.startswith("parse_error: ")
        assert seen == [False]
        con.rollback()  # the key row is committed, so a rollback keeps it
        rows = con.execute("SELECT key FROM meta WHERE key LIKE 'replay_key:%'").fetchall()
        assert len(rows) == 1 and OWNER in rows[0][0]
    finally:
        con.close()
