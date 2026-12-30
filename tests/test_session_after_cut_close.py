"""Rocket League starts before the replays of its last close are here, and closes again: which run the Session page opens on.

Source of every test: the owner's approved card for the start that came too soon ("Session opens on the run that was cut
off and shows its download" after a second close with no game).

The evening is made up (helpers_replay_world.py). The real fetch loop, watch step and Session answer run in it. The app's
window is a stand-in that notes what the engine asks of it."""
import pytest

from backpost import app_signal, brand, opener, replay_progress, watcher
from helpers_replay_world import World


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.asked = []  # What the engine asks of the app: "open" or "forget" the front of a run
    monkeypatch.setattr(app_signal, "signal_session", lambda sid, **_k: w.asked.append(("open", sid)) or True)
    monkeypatch.setattr(app_signal, "signal_session_again", lambda sid, **_k: w.asked.append(("forget", sid)) or True)
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda *_a, **_k: w.rl)
    monkeypatch.setattr(watcher, "_send_failed", {})
    monkeypatch.setattr(watcher, "_analysing_since", {})
    w.start_engine()
    w.engine.on_exit = lambda sid: watcher.signal_closing(w.con, sid)
    w.engine.on_close_again = watcher._forget_front
    w.tick = lambda: watcher.advance_sessions(w.cfg, w.con, fetcher=w.engine)
    w.open_game()
    w.matches(3)
    yield w
    replay_progress.TRACKER.discard_all()
    assert w.asked_in_game == []


def _state(world, run: int) -> str:
    return world.con.execute("SELECT state FROM rl_sessions WHERE id = ?", (run,)).fetchone()[0]


def _cut_off(world) -> None:
    """Rocket League closes, and starts again while Backpost signs in."""
    world.meanwhile["sign-in"] = lambda: world.open_game(menu=0)
    world.close_game(wait=5)
    world.go(60)


def _all_saved(world) -> bool:
    return {file.stem for file in world.demos.glob("*.replay")} == {match["guid"] for match in world.played}


def test_a_second_close_with_no_game_opens_the_run_that_was_cut_off(world):
    """At its download, which then says that Rocket League can open again."""
    _cut_off(world)
    assert world.asked == [("open", 1)] and _state(world, 1) == "ready"
    del world.asked[:]
    seen = []

    def asking():
        world.tick()
        seen.append((list(world.asked), _state(world, 1), world.again(1)))
    world.meanwhile = {"list": asking, 1: lambda: seen.append(world.again(1))}
    world.close_game(wait=5)
    assert seen == [([("forget", 1), ("open", 1)], "fetching", ""), brand.RL_CAN_OPEN]
    world.go(60)
    assert world.asked == [("forget", 1), ("open", 1)], "and never on the empty run"
    assert _state(world, 1) == "analysing" and _all_saved(world), "the download is over"


def test_a_second_close_cut_off_too_opens_it_at_the_third(world):
    _cut_off(world)
    _cut_off(world)
    assert world.asked == [("open", 1), ("forget", 1)], "Rocket League runs"
    world.close_game()
    assert world.asked[2:] == [("forget", 1), ("open", 1)] and _all_saved(world)


def test_a_match_before_the_second_close_opens_its_own_run(world):
    _cut_off(world)
    world.match()
    world.close_game()
    assert world.asked == [("open", 1), ("open", 2)] and _all_saved(world)


@pytest.mark.parametrize("failed", [False, True], ids=["a clean close", "a check that failed"])
def test_an_empty_run_after_a_close_that_was_not_cut_off_leaves_the_run_before_alone(world, failed):
    world.offline = failed
    world.close_game(wait=10)
    world.offline = False
    world.open_game()
    world.close_game()
    assert [ask for ask in world.asked if ask[1] == 1] == [("open", 1)]
