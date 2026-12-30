"""The file at a stored match's path now holds another match: the detail rebuild (match_store.rebuild) and the stats
backfills (replay_stats, site_stats) keep what is stored. The parser is a stand-in; which file still holds a match is
tests/test_stored_reads.py."""
from __future__ import annotations

import types
import weakref
from pathlib import Path

import pytest

from backpost import db, match_store, matches, replay, replay_stats, site_stats, stats_store

OWNER, OTHER = "Epic:me", "Epic:other"
OWN_GUID, NEXT_GUID, WRONG_GUID = "A" * 32, "B" * 32, "C" * 32


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / "backpost.db")
    yield c
    c.close()


def _store(con, folder, guid):
    path = folder / f"{guid[0]}.replay"
    path.write_bytes(b"x")
    game_id = db.insert_game(con, {"path": str(path), "player_id": OWNER, "match_guid": guid,
                                   "played_at": "2026-10-01 20-00-00"})
    con.commit()
    return game_id


def _meta(guid):
    return {"all_headers": [("MatchGUID", guid), ("Date", "2026-10-01 20-00-00")]}


def _old_detail(con, game_id, **parts):
    detail = {"version": match_store.DETAIL_VERSION - 1, "players": [], "boost": [[0, 33]], **parts}
    match_store.write(con, game_id, detail)
    con.execute("UPDATE match_detail SET detail_version = ?", (match_store.DETAIL_VERSION - 1,))
    con.commit()
    return detail


def _game(con, game_id):
    return matches._rows(con, "SELECT * FROM games WHERE id = ?", (game_id,))[0]


@pytest.fixture
def header(monkeypatch):
    """The header of the file at the path: another match of the same player, or the match that a test sets."""
    info = types.SimpleNamespace(match_guid=WRONG_GUID, date="2026-10-01 20-00-00", players=[
        replay.Player(remote_id=player, name=player, team=team, is_bot=False, goals=1, shots=1, saves=0, assists=0,
                      score=100) for team, player in enumerate((OWNER, OTHER))])
    monkeypatch.setattr(replay, "load_info", lambda path: info)
    return info


def _unreadable(path):
    raise replay.ParseError("frames")


@pytest.mark.parametrize("parts", [{}, {"frames": False}], ids=["frame-detail", "header-detail"])
def test_the_rebuild_keeps_an_older_detail_when_the_file_holds_another_match(tmp_path, monkeypatch, con, header, parts):
    game_id = _store(con, tmp_path, OWN_GUID)
    old = _old_detail(con, game_id, **parts)
    monkeypatch.setattr(match_store, "derive", lambda frames, player: {"boost": [[0, 100]]})
    assert match_store.rebuild(con, game_id, loader=lambda path: {"meta": _meta(WRONG_GUID)}) is False
    state = match_store.UNAVAILABLE if parts else match_store.READY
    assert match_store.lookup(con, _game(con, game_id)) == (state, old)


@pytest.mark.parametrize("loader", [lambda path: {"meta": _meta(WRONG_GUID)}, _unreadable],
                         ids=["readable-frames", "unreadable-frames"])
def test_a_match_without_a_detail_shows_nothing_of_another_match(tmp_path, monkeypatch, con, header, loader):
    """No detail and no player: not the frames of the other match, not its header, and the page asks for no second
    rebuild."""
    game_id = _store(con, tmp_path, OWN_GUID)
    monkeypatch.setattr(match_store, "derive", lambda frames, player: {"boost": [[0, 100]]})
    assert match_store.rebuild(con, game_id, loader=loader) is False
    assert match_store.lookup(con, _game(con, game_id)) == (match_store.UNAVAILABLE, None)
    assert match_store.roster_without_detail(con, _game(con, game_id)) == []


def test_a_match_whose_frames_cannot_be_read_takes_the_header_of_its_own_file_only(tmp_path, con, header):
    game_id = _store(con, tmp_path, OWN_GUID)
    assert match_store.roster_without_detail(con, _game(con, game_id)) == []
    header.match_guid = OWN_GUID
    assert match_store.roster_without_detail(con, _game(con, game_id)) == header.players
    assert match_store.rebuild(con, game_id, loader=_unreadable) is False
    state, detail = match_store.lookup(con, _game(con, game_id))
    assert (state, match_store.players(detail)) == (match_store.UNAVAILABLE, header.players)


def test_a_file_that_goes_away_during_the_check_hides_the_roster_only(tmp_path, monkeypatch, con, header):
    """Only the content can show the match (no MatchGUID, no date in the header), and it cannot be read any more."""
    game_id = _store(con, tmp_path, OWN_GUID)
    con.execute("UPDATE games SET match_guid = NULL, game_key = 'sha256:0|me' WHERE id = ?", (game_id,))
    header.match_guid = header.date = ""
    monkeypatch.setattr(replay, "load_info", lambda path: Path(path).unlink() or header)
    assert match_store.roster_without_detail(con, _game(con, game_id)) == []


class _Read(dict):
    """A parsed replay that a weak reference can follow."""


def _summed(guid):
    return {"replay_meta": _meta(guid), "modules": {"core": {"player_stats": [
        {"player_id": {"Epic": "me"}, "stats": {"goals": 5}}]}}}


@pytest.mark.parametrize("source, read", [(replay_stats, _summed), (site_stats, lambda guid: {"meta": _meta(guid)})],
                         ids=["subtr", "site"])
def test_a_backfill_keeps_the_stats_of_a_match_whose_file_holds_another_one(tmp_path, monkeypatch, con, source, read):
    """The match counts as failed, and the run goes on to the next one with the first replay out of memory."""
    monkeypatch.setattr(site_stats, "rows", lambda frames, owner: [{"player": owner, "key": "core.goals", "value": 5.0,
                                                                    "is_owner": True}])
    for guid in (OWN_GUID, NEXT_GUID):
        stats_store.write_stats(con, guid, [{"player": OWNER, "key": "core.goals", "value": 1.0, "is_owner": True}],
                                source.SOURCE, "older", roster_game_id=_store(con, tmp_path, guid))
    con.commit()
    in_file = {"A.replay": WRONG_GUID, "B.replay": NEXT_GUID}
    lines, parsed, still_held = [], [], []

    def loader(path):
        still_held.extend(ref for ref in parsed if ref() is not None)
        replay_read = _Read(read(in_file[path[-8:]]))
        parsed.append(weakref.ref(replay_read))
        return replay_read

    done = source.backfill(con, rl_up=lambda: False, loader=loader, out=lines.append)
    assert (done["done"], done["failed"]) == (1, 1), lines
    assert len(parsed) == 2 and still_held == []
    assert dict(con.execute("SELECT match_key, value FROM stat_values WHERE source = ?", (source.SOURCE,))) == {
        OWN_GUID: 1.0, NEXT_GUID: 5.0}
