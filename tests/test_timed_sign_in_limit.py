"""The timed fetch stops asking Epic for a replay whose download keeps failing.

Source of every test: the owner's approved plan for 0.2.9001. Each timed fetch signs in to Epic, which can end a match
that the same account plays on another device, and one replay that never downloads caused about 27 of them a day. After
six timed tries (about five hours) the timer waits for the next Rocket League session or for Download now.

The real fetch loop and database run on the made-up evening of helpers_replay_world.py. The timer comes due every 45 to
60 minutes, so 12 hours hold more than the six tries and every count below is exact."""
import pytest
from helpers_replay_world import World

from backpost import brand, matches, replay_fetch

TRIES = 6  # The owner's pick
HOUR = 3600


@pytest.fixture
def evening(tmp_path, monkeypatch):
    """One match whose replay does not download, its game closed and the twelve tries of the close over."""
    def make(**match) -> World:
        w = World(tmp_path, monkeypatch)
        w.start_engine()
        w.open_game()
        w.refuse = True
        w.match(**match)
        w.close_game(wait=240)
        worlds.append(w)
        return w

    worlds: list[World] = []
    yield make
    for w in worlds:
        assert w.asked_in_game == [], "a sign-in while Rocket League runs"
        w.con.close()


def _asks(w: World, hours: float = 12) -> int:
    """The sign-ins of the next hours."""
    before = w.asks
    w.go(hours * HOUR, step=60)
    return w.asks - before


def _download_now(w: World) -> int:
    """The button: the app has a fetcher of its own, in another process than the timer's, on the same database."""
    app = replay_fetch.ReplayFetcher(w.cfg, w.demos, w.con, log=w.lines.append, clock=lambda: w.t)
    app.rl_running = lambda: w.rl
    return app.fetch_now()


def test_the_timer_stops_after_six_tries_and_a_new_start_of_backpost_asks_once(evening):
    w = evening()
    assert _asks(w) == TRIES
    assert _asks(w, hours=24) == 0, w.lines
    before = w.asks
    w.start_engine()
    assert w.asks == before + 1 and _asks(w, hours=24) == 0, w.lines


def test_a_replay_that_is_listed_later_gets_six_tries_and_keeps_replay_coming(evening):
    w = evening(file=False)
    assert _asks(w, hours=1.1) >= 1, "the list has no file for the match yet"
    w.played[-1]["file"] = True
    assert _asks(w) == TRIES and _asks(w, hours=24) == 0, w.lines
    w.con.execute("UPDATE rl_sessions SET state = 'ready'")
    listed = matches.match_list(w.con, w.data / "reports")["sessions"]
    assert [row["note"] for session in listed for row in session["rows"]] == [brand.REPLAY_COMING]


def test_a_fetch_without_an_answer_is_no_try(evening):
    w = evening()
    first = _asks(w, hours=2.5)
    assert 2 <= first <= 3
    w.offline = True
    assert _asks(w) >= 11, "the timer goes on while Epic does not answer"
    w.offline = False
    assert _asks(w) == TRIES - first


@pytest.mark.parametrize("close", ["the download fails again", "Epic does not answer"])
def test_a_closed_game_starts_the_tries_again(evening, close):
    w = evening()
    _asks(w)
    w.open_game()
    assert _asks(w) == 0
    before, w.offline = w.asks, close == "Epic does not answer"
    w.engine._next_timer = w.t + replay_fetch.TIMER_S  # Else a timed try can come inside the wait, before the count
    w.close_game(wait=240)
    assert w.asks > before, "the close asks at once"
    w.offline = False
    assert _asks(w) == TRIES and _asks(w, hours=24) == 0, w.lines


@pytest.mark.parametrize("answer", ["the download fails again", "Epic does not answer"])
def test_download_now_starts_the_tries_again(evening, answer):
    w = evening()
    _asks(w)
    w.offline = answer == "Epic does not answer"
    before = w.asks
    _download_now(w)
    assert w.asks == before + 1
    w.offline = False
    assert _asks(w) == TRIES and _asks(w, hours=24) == 0, w.lines


def test_a_replay_that_download_now_brings_leaves_the_timer_nothing_to_ask(evening):
    w = evening()
    _asks(w, hours=2)
    w.refuse = False
    assert _download_now(w) == 1
    assert _asks(w) == 0, w.lines


def test_a_new_match_in_the_list_starts_its_own_count(evening):
    """It was played on another device, so no game ran here."""
    w = evening()
    first = _asks(w, hours=2.5)
    w.played.append({**w.played[-1], "guid": "B" * 32, "start": int(w.t) - 600, "end": int(w.t) - 200})
    assert _asks(w) == TRIES and _asks(w, hours=24) == 0, w.lines
    assert first >= 2, "the first match had tries before"


def test_another_epic_account_has_its_own_count(evening):
    """Its match list holds the same match, as after a game that both accounts played."""
    w = evening()
    _asks(w)
    w.played.append({**w.played[-1], "account": "other"})
    w.account = {"account_id": "other", "display_name": "O"}
    assert _asks(w) == TRIES and _asks(w, hours=24) == 0, w.lines
