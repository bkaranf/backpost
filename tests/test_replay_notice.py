"""The red notices over the game: one match before Rocket League's 20-match list is full, when it is full, and when
Rocket League opens before the replays of its last close are here.

Source of every test: the owner's words "I only want it to appear after the 19th game of the session", "after the 20th
game ends, I want the same thing to pop up" and "there needs to be some type of warning message overlay for the for
this" (Rocket League opened too soon), and the two notice cards the owner approved on 24 December. This file owns the
words of the notices.

The evening is made up (helpers_replay_world.py). The real overlay step, red notice, rule, count and journal reminder
run in it. The overlay's host, the check of the window in front and the thread of a read are stand-ins."""
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from backpost import (brand, db, epic, journal, opener, overlay, red_notice, replay_fetch, replay_limit,
                      replay_progress, watcher)
from helpers_replay_world import SAVED, World
from rulings import COMPARISON_WORDS, judgement_words_in

pytestmark = pytest.mark.slow  # slow tier: over 5 s per file

ONE_LEFT = ("Replays: 1 game left", "Play one more game, then close Rocket League to keep all 20.", "Backpost stays open")
AT_MOST = ("Replays: at most 1 game left", "Backpost may have missed games. Close Rocket League now.",
           "Backpost stays open")
FULL = ("Replays: 20-game limit reached", "Close Rocket League now. The next game loses your oldest replay.",
        "Backpost stays open and saves all 20")
IN_GAME = ("Backpost cannot download now. Save them in the game.", "Profile, Match History, oldest first")
TOO_SOON = ("Replays: opened too soon", "Close Rocket League again. The next game loses your oldest replay.",
            "Then wait 10 seconds before you open it")
DOWNLOADING = ("Replays: still downloading", "Stay in the menu. The next game stops the download.",
               "This goes away when all 20 are saved")
LEFT_19 = ("Replays: 19 games left", "Your last replay comes the next time you close Rocket League.",
           "Backpost stays open")
LEFT_12 = ("Replays: 12 games left", "Your last 8 replays come the next time you close Rocket League.",
           "Backpost stays open")
LEFT_2 = ("Replays: 2 games left", "Your last 18 replays come the next time you close Rocket League.",
          "Backpost stays open")


class Screen:
    """What the lobby window shows over the made-up game. `ops`: (the phase, the notice's three lines, a journal
    prompt's kind, or "closed")."""

    def __init__(self, world, monkeypatch, *, tracker=None):
        self.world, self.ops, self.lines, self.front = world, [], [], True
        self.held: list | None = None  # A list: the reads wait in it
        monkeypatch.setattr(overlay, "_now", lambda: world.t)
        monkeypatch.setattr(overlay, "rl_foreground", lambda: self.front)
        monkeypatch.setattr(opener, "rl_running", lambda: world.rl)
        self.overlay = ov = overlay.Overlay()
        ov._phase = lambda: world.phase
        ov._check_bindings = lambda: None
        ov._debrief_writer_q, ov._send_debrief = object(), self._sent
        ov.journal = tracker
        limit = replay_limit.ReplayLimit(
            replay_limit.reader(world.data / brand.DB_NAME, world.cfg, lambda: world.engine.last_close(),
                                wall=lambda: world.t),
            log=self.lines.append, start=lambda work: work() if self.held is None else self.held.append(work))
        world.hooks.append(limit.match_ended)
        if tracker is not None:
            world.hooks.append(tracker.match_ended)
        ov.red = red_notice.RedNotice([limit])
        world.tick = self._tick

    def _tick(self) -> None:
        ov = self.overlay
        ov._journal_front, ov._rl_check_at = self.front, 0.0
        ov._check_rl_closed()
        if ov._debrief_writer_q is None:  # The overlay stopped its host with the game, and the window went with it
            if self.now is not None:
                self.ops.append((self.world.phase, "closed"))
            if self.world.rl:
                ov._debrief_writer_q = object()  # The next run of the game has its own host
        ov._journal_step(self.world.phase)

    def _sent(self, op) -> None:
        data = op.get("data") or {}
        what = (tuple(data["red"][part] for part in ("title", "line", "hint")) if "red" in data
                else data["journal"]["kind"] if "journal" in data else "closed")
        self.ops.append((self.world.phase, what))

    @property
    def now(self):
        """What is on screen."""
        return None if not self.ops or self.ops[-1][1] == "closed" else self.ops[-1][1]

    def after(self, count: int = 1, **more) -> list:
        """What is on screen after each of the next matches."""
        return [(self.world.match(**more), self.now)[1] for _ in range(count)]


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start_engine()
    yield w
    replay_progress.TRACKER.discard_all()
    assert w.asked_in_game == [], "a sign-in while Rocket League runs can end the game's own"


@pytest.fixture
def screen(world, monkeypatch):
    """The overlay runs and the game opened with no replay that waits."""
    found = Screen(world, monkeypatch)
    world.open_game()
    return found


def test_a_notice_after_match_19_one_after_20_and_none_after(world, screen):
    assert screen.after(18) == [None] * 18 and screen.ops == []
    assert screen.after(4) == [ONE_LEFT, FULL, None, None]
    assert screen.ops == [("ended", ONE_LEFT), ("live", "closed"), ("ended", FULL), ("live", "closed")]
    assert screen.lines == ["replays: notice, 19 of 20 wait", "replays: notice, 20 of 20 wait"]


def test_the_notice_stays_until_the_next_match_and_only_over_the_game(world, screen):
    screen.after(19)
    world.go(900)
    assert screen.ops == [("ended", ONE_LEFT)]
    screen.front = False
    world.go(60)
    assert screen.now is None
    screen.front = True
    world.go(60)
    assert screen.now == ONE_LEFT
    world.go(5)
    count = len(screen.ops)
    assert screen.after() == [FULL]
    assert screen.ops[count:] == [("live", "closed"), ("ended", FULL)]


@pytest.mark.parametrize("waiting, said", [(18, None), (19, ONE_LEFT), (20, FULL), (23, FULL)])
def test_rocket_league_opens_with_replays_that_wait(world, monkeypatch, waiting, said):
    """The close got the list and no file. The notice shows in the menu, and not again after a match that did not
    count."""
    world.open_game()
    world.matches(waiting)
    world.refuse = True
    world.close_game(wait=300)
    screen = Screen(world, monkeypatch)
    world.open_game()
    assert screen.now == said
    assert screen.ops == ([] if said is None else [("menu", said)])
    assert screen.after(winner=-1) == [None]


@pytest.mark.parametrize("waiting, said", [(19, FULL), (20, None)])
def test_backpost_starts_during_a_match(world, monkeypatch, waiting, said):
    """That match fills the list, or it is past the limit: no third notice."""
    world.open_game()
    world.matches(waiting)
    world.phase = "live"
    assert Screen(world, monkeypatch).after() == [said]


# ---------------------------------------------------------------- Rocket League opens before the replays are here

EARLY = ["in the close check", "while Backpost signs in"]


def _open_early(world, when: str) -> None:
    """Rocket League closes, and opens again before the match list came."""
    if when == EARLY[0]:
        world.close_game(wait=2)
        world.open_game()
    else:
        world.meanwhile["sign-in"] = lambda: world.open_game(menu=0)  # The sign-in ends before the menu shows
        world.close_game(wait=5)
        world.go(60)


@pytest.mark.parametrize("waiting, when, said", [
    (0, EARLY[0], None), (1, EARLY[1], LEFT_19), (8, EARLY[0], LEFT_12), (8, EARLY[1], LEFT_12), (18, EARLY[1], LEFT_2),
    (19, EARLY[0], ONE_LEFT), (20, EARLY[0], TOO_SOON), (20, EARLY[1], TOO_SOON), (23, EARLY[0], TOO_SOON)])
def test_rocket_league_opens_before_the_match_list_came(world, screen, waiting, when, said):
    screen.after(waiting)
    del screen.ops[:]
    _open_early(world, when)
    assert [what for _phase, what in screen.ops if what != "closed"] == ([] if said is None else [said])
    assert screen.now == said
    world.go(300)
    assert screen.now == said, "it stands in the menu"
    count = len(screen.ops)
    world.match(winner=-1)
    assert screen.ops[count:] == ([] if said is None else [("live", "closed")]), "it goes with the next match for good"


@pytest.mark.parametrize("when", EARLY)
@pytest.mark.parametrize("waiting, said", [(7, LEFT_12), (19, TOO_SOON)])
def test_an_early_start_after_a_match_that_the_player_left_before_the_kickoff(world, screen, waiting, when, said):
    """It has no ledger row and its last event is seconds old, but the game closed after it: it counts at once."""
    screen.after(waiting)
    screen.after(left=True, row=False)
    del screen.ops[:]
    _open_early(world, when)
    assert [what for _phase, what in screen.ops if what != "closed"] == [said]


def test_a_download_in_the_menu_after_a_match_that_the_player_left_before_the_kickoff(world, screen, monkeypatch):
    """The list came before PsyNet knew that match, so it waits on place 1 and the oldest one on place 20."""
    monkeypatch.setattr(replay_fetch, "BATCH_STALL_S", 60.0)  # The test holds files back on the real clock
    screen.after(19)
    screen.after(left=True, row=False, menu=10)
    world.held = {match["guid"] for match in world.played[-20:-2]}

    def opened():
        world.open_game()
        assert screen.now == DOWNLOADING
        world.let_go()
    world.meanwhile[1] = opened
    world.close_game(wait=5)
    assert not world.meanwhile, "a file came"


def test_a_match_after_an_early_start_brings_the_words_of_its_own_count(world, screen):
    """The match is the reason then, not the start."""
    screen.after(17)
    _open_early(world, EARLY[1])
    assert screen.after(4) == [None, ONE_LEFT, FULL, None]


def test_an_early_start_is_made_up_by_the_next_close(world, screen):
    """A second early start says it again. The close after it gets the list, and the next start brings no notice."""
    screen.after(20)
    _open_early(world, EARLY[1])
    _open_early(world, EARLY[0])
    assert screen.now == TOO_SOON
    world.close_game()
    assert screen.now is None
    world.open_game()
    assert screen.now is None


@pytest.mark.parametrize("waiting, during, said", [(8, None, LEFT_12), (20, DOWNLOADING, TOO_SOON)])
def test_a_sign_in_that_still_runs_in_the_menu(world, screen, waiting, during, said):
    """How it ends is not known yet. Backpost then stops before it asks for the list, because the game runs."""
    screen.after(waiting)

    def opened():
        world.open_game()
        assert screen.now == during
    world.meanwhile["sign-in"] = opened
    world.close_game(wait=5)
    world.go(5, step=1.0)
    assert screen.now == said


@pytest.mark.parametrize("before, when", [("the exit", "in the close check"), ("the exit", "while Backpost signs in"),
                                          ("the list came", "while Backpost signs in")])
def test_backpost_starts_again_and_the_game_opens_at_once(world, screen, monkeypatch, before, when):
    """The new engine owes the list of the close that the earlier one did not finish."""
    screen.after(20)
    if before == "the exit":
        world.stop_engine()
        world.close_game()
    else:
        world.offline = True
        world.close_game(wait=5)
        world.offline = False
        world.stop_engine()
        monkeypatch.setattr(replay_fetch, "CLOSING", set())  # As in a new process
    if when == "in the close check":
        world.start_engine(wait=2)
        world.open_game()
    else:
        world.meanwhile["sign-in"] = lambda: world.open_game(menu=0)
        world.start_engine(wait=10)
        assert world.rl, "the sign-in came"
    world.go(60)
    assert screen.now == TOO_SOON


@pytest.mark.parametrize("fails, wait", [("PsyNet", 10), ("the sign-in", 10), ("an empty list", 300)])
@pytest.mark.parametrize("waiting, said", [(8, None), (20, FULL)])
def test_a_start_after_a_check_that_failed_was_not_too_soon(world, screen, monkeypatch, fails, wait, waiting, said):
    """To wait longer would not have helped."""
    screen.after(waiting)
    if fails == "the sign-in":
        def no_answer():
            raise OSError("no answer")
        monkeypatch.setattr(epic, "session", no_answer)
    elif fails == "an empty list":
        world.played.clear()
    world.offline = fails == "PsyNet"
    world.close_game(wait=wait)
    world.open_game()
    assert screen.now == said


@pytest.mark.parametrize("waiting, said", [(8, LEFT_12), (20, TOO_SOON)])
def test_a_start_after_an_empty_list(world, screen, waiting, said):
    """The next try was still to come, so to wait longer would have helped."""
    screen.after(waiting)
    world.played.clear()
    world.close_game(wait=10)
    world.open_game()
    assert screen.now == said


def test_an_early_start_with_a_count_that_can_be_too_low(world, monkeypatch):
    world.open_game()
    world.matches(3)
    world.stop_engine()
    world.new_folder("other")
    world.start_engine()
    screen = Screen(world, monkeypatch)
    screen.after(5)
    world.offline = True  # No list from here on, so nothing makes the count sure
    world.close_game(wait=2)
    world.open_game()
    assert screen.now == ("Replays: at most 15 games left",
                          "Your last 5 replays come the next time you close Rocket League.", "Backpost stays open")


@pytest.mark.parametrize("waiting, title", [(8, LEFT_12[0]), (20, FULL[0])])
def test_an_early_start_while_backpost_cannot_download(world, screen, waiting, title):
    """A close would bring nothing, so no words promise it."""
    world.updated = True
    world.close_game()
    world.open_game()
    screen.after(waiting)
    _open_early(world, EARLY[0])
    assert screen.now == (title, *IN_GAME)


def test_the_download_still_runs_in_the_menu(world, screen, monkeypatch):
    """The words stay while the files land, also when the oldest one is not the last, and go when all are saved."""
    monkeypatch.setattr(replay_fetch, "BATCH_STALL_S", 60.0)  # The test holds files back on the real clock
    screen.after(20)
    del screen.ops[:]
    newest, *rest, oldest = [match["guid"] for match in world.played[:-21:-1]]
    world.held = {*rest, oldest}

    def first():
        world.open_game()
        assert screen.now == DOWNLOADING
        world.let_go(*rest[:15], oldest)

    def most():
        world.go(30)
        assert screen.now == DOWNLOADING
        world.let_go()

    def saved():
        world.go(4, step=1.0)
        assert screen.now is None, "within 4 s, also while the fetch has work left"
    world.meanwhile = {1: first, 17: most, 20: saved}
    world.close_game(wait=5)
    assert not world.meanwhile, "each moment of the download came"
    assert screen.ops == [("menu", DOWNLOADING), ("menu", "closed")]


def test_a_download_in_the_menu_after_a_close_that_met_a_game_update(world, screen):
    """This download runs, so the words of that close are over."""
    screen.after(20)
    world.updated = True
    world.close_game()
    world.updated = False

    def opened():
        world.open_game()
        assert screen.now == DOWNLOADING
    world.open_game()
    world.meanwhile["list"] = opened
    world.close_game(wait=5)
    assert not world.meanwhile, "the list came"


@pytest.mark.parametrize("waiting, during, said", [(20, DOWNLOADING, FULL), (8, None, None)])
@pytest.mark.parametrize("ends", ["no list", "no files"])
def test_a_download_in_the_menu_that_fails(world, screen, waiting, during, said, ends):
    """The start did not cut it off, so the words are the plain ones."""
    screen.after(waiting)

    def opened():
        world.open_game()
        assert screen.now == during
        world.offline, world.refuse = ends == "no list", ends == "no files"
    world.meanwhile["list"] = opened
    world.close_game(wait=5)
    world.go(5, step=1.0)
    assert screen.now == said


def test_no_notice_after_a_close_that_got_every_replay(world, screen):
    screen.after(20)
    world.close_game()
    assert screen.now is None
    world.open_game()
    assert screen.now is None and screen.after(2) == [None, None]


def test_a_count_that_can_be_too_low_says_at_most(world, monkeypatch):
    world.open_game()
    world.matches(3)
    world.stop_engine()
    world.new_folder("other")
    world.start_engine()
    screen = Screen(world, monkeypatch)
    assert screen.after(20)[-3:] == [None, AT_MOST, FULL]


def test_a_game_update_sends_the_player_to_the_match_history(world, screen):
    """The last download ended on a version that Backpost does not know, so a close would bring nothing."""
    world.updated = True
    world.close_game()
    world.open_game()
    assert screen.after(20)[-2:] == [(ONE_LEFT[0], *IN_GAME), (FULL[0], *IN_GAME)]


def test_a_replay_saved_in_the_game_changes_the_notice_that_stands(world, screen):
    """The oldest replay is safe then: one more match fits again, and the count reaches 20 a second time."""
    screen.after(guid=SAVED)
    assert screen.after(19)[-1] == FULL
    world.save_in_game()
    world.go(30)
    assert screen.now == ONE_LEFT
    assert screen.after(2) == [FULL, None]


def test_a_saved_replay_takes_the_first_notice_away(world, screen):
    screen.after(guid=SAVED)
    assert screen.after(18)[-1] == ONE_LEFT
    world.save_in_game()
    world.go(30)
    assert screen.now is None
    assert screen.after(2) == [ONE_LEFT, FULL]


def test_cancelled_private_and_left_matches(world, screen):
    """A cancelled match takes no place, so it brings no notice and repeats none. A private match takes one. A match that
    the player left has no end event, and counts in the menu."""
    screen.after(18)
    assert screen.after(winner=-1) == [None]
    assert screen.after(playlist=6) == [ONE_LEFT]
    assert screen.after(winner=-1) == [None]
    assert screen.after(left=True) == [FULL]
    assert screen.ops[-1] == ("menu", FULL)


@pytest.mark.parametrize("waiting, said", [(18, ONE_LEFT), (19, FULL), (20, None)])
def test_leaving_and_rejoining_keeps_the_notice(world, screen, waiting, said):
    """Leaving a match asks for the count in the menu; rejoining and finishing that same match keeps its notice."""
    screen.after(waiting)
    assert screen.after(rejoin=True) == [said]
    assert screen.after(winner=-1) == [None]


def test_leaving_and_rejoining_keeps_the_notice_of_a_list_that_is_full_again(world, screen):
    """One replay is lost already. The oldest one that waits is then saved in the game, so match 22 fills the list a
    second time."""
    screen.after()
    screen.after(guid=SAVED)
    assert screen.after(19)[-1] is None
    world.save_in_game()
    assert screen.after(rejoin=True) == [FULL]


@pytest.mark.parametrize("waiting, opens, said", [(18, ONE_LEFT, ONE_LEFT), (19, TOO_SOON, FULL),
                                                  (20, TOO_SOON, None)])
def test_a_match_that_the_game_closed_in_and_the_player_joined_again(world, screen, waiting, opens, said):
    """The start counts that match already. Its end brings the notice of its place all the same."""
    def crash():
        _open_early(world, EARLY[0])
        assert screen.now == opens
    screen.after(waiting)
    assert screen.after(crash=crash) == [said]


@pytest.mark.parametrize("before", ["19 matches", "a start with 19 that wait"])
def test_a_match_that_is_cancelled_after_such_a_rejoin_brings_no_notice(world, monkeypatch, before):
    """It held a place while the game was closed, and the match before it is on place 1 again."""
    if before == "19 matches":
        screen = Screen(world, monkeypatch)
        world.open_game()
        screen.after(19)
    else:
        _later_run(world, 19)
        screen = Screen(world, monkeypatch)
        world.open_game()
    assert screen.now == ONE_LEFT
    assert screen.after(crash=lambda: _open_early(world, EARLY[0]), winner=-1) == [None]


@pytest.mark.parametrize("waiting, said", [(18, ONE_LEFT), (19, FULL)])
def test_a_late_end_event_after_leaving_keeps_the_notice(world, screen, waiting, said):
    """A teardown MatchEnded arriving seconds after an early leave keeps the standing notice."""
    screen.after(waiting)
    logged = len(screen.lines)
    assert screen.after(left=True, late_end=5.0) == [said]
    assert len(screen.lines) == logged + 1


@pytest.mark.parametrize("account", [None, {"account_id": "me", "display_name": "P", "needs_sign_in": True}],
                         ids=["signed out", "sign-in expired"])
def test_no_notice_without_replay_download(world, screen, account):
    mine = world.account
    screen.after(18)
    world.account = account
    assert screen.after() == [None]
    world.account = mine
    assert screen.after() == [FULL]
    world.account = account
    world.go(30)
    assert screen.now is None


def test_a_match_on_another_account_brings_no_notice(world, screen):
    screen.after(18)
    assert screen.after(account="other") == [None]
    assert screen.after(account="other", row=False) == [None]
    assert screen.after(account="other", left=True, row=False) == [None]
    assert screen.after() == [ONE_LEFT]


def test_a_busy_database_is_read_again(world, screen, monkeypatch):
    screen.after(18)
    real, asks = db.connect_readonly, []

    def busy(path, **more):
        asks.append(path)
        if len(asks) == 1:
            raise db.sqlite3.OperationalError("database is locked")
        return real(path, **more)
    monkeypatch.setattr(replay_limit.db, "connect_readonly", busy)
    assert screen.after() == [ONE_LEFT] and len(asks) > 1


def test_an_answer_that_comes_in_the_next_match_is_dropped(world, screen):
    screen.after(18)
    screen.held = held = []
    assert screen.after() == [None] and len(held) == 1
    screen.held = None
    late, world.hooks[-1] = world.hooks[-1], lambda state: (held.pop()(), late(state))  # As match 20 ends
    assert screen.after() == [FULL]
    assert [what for _phase, what in screen.ops] == [FULL]


# ---------------------------------------------------------------- one window for three

@pytest.fixture
def tracker(world):
    return journal.Tracker(world.data / brand.DB_NAME, log=lambda _line: None,
                           clock=lambda: datetime.fromtimestamp(world.t).astimezone())


def _later_run(world, waiting: int) -> None:
    """The next run of the game opens with this many replays that wait."""
    world.open_game()
    world.matches(waiting)
    world.refuse = True
    world.close_game(wait=300)


def test_the_red_notice_shows_before_the_journal_reminder(world, monkeypatch, tracker):
    """Both are due at the end of the first match of a run. The reminder gets its turn after 10 s, then the red notice is
    back until the next match."""
    _later_run(world, 18)
    screen = Screen(world, monkeypatch, tracker=tracker)
    world.open_game()
    assert screen.ops == [("menu", "start"), ("menu", "closed")]  # The journal alone, as before
    del screen.ops[:]
    world.match(menu=0)
    began = world.t
    world.go(8, step=1.0)
    assert [what for _phase, what in screen.ops] == [ONE_LEFT]
    world.go(4, step=1.0)
    assert screen.now == "popup" and world.t - began == 12
    world.go(600)
    assert screen.now == ONE_LEFT
    assert [what for _phase, what in screen.ops if what != "closed"] == [ONE_LEFT, "popup", ONE_LEFT]


def test_the_start_reminder_waits_for_the_red_notice_too(world, monkeypatch, tracker):
    _later_run(world, 19)
    screen = Screen(world, monkeypatch, tracker=tracker)
    world.open_game()
    assert [what for _phase, what in screen.ops if what != "closed"] == [ONE_LEFT, "start", ONE_LEFT]


def test_the_lobby_card_takes_the_window_and_keeps_it(world, screen):
    screen.after(19)
    count = len(screen.ops)
    screen.overlay.lobby = SimpleNamespace(active=True)
    world.go(60)
    assert screen.ops[count:] == [], "the notice closed or covered the lobby card"
    screen.overlay.lobby = SimpleNamespace(active=False)
    world.go(10)
    assert screen.ops[count:] == [("menu", ONE_LEFT)]


# ---------------------------------------------------------------- the engine's start, and the words

def test_watch_start_gives_the_overlay_the_notice(world):
    """With the read's own thread, and what the replay fetcher knows of the last close."""
    world.open_game()
    world.matches(18)
    panel, client = SimpleNamespace(red=None), SimpleNamespace(match_end_hooks=[])
    watcher._red_notice_start(world.con, panel, client, world.cfg, world.engine)

    def card(phase: str):
        panel.red.card(phase, world.t)
        for thread in threading.enumerate():
            if thread.name == "backpost-replay-limit":
                thread.join(10)
        return panel.red.card(phase, world.t)
    panel.red.rl_check(True)
    assert card("menu") is None
    world.match()
    client.match_end_hooks[0](SimpleNamespace(match_guid="A"))
    assert card("ended").title == ONE_LEFT[0]
    world.match()
    _open_early(world, EARLY[0])
    panel.red.rl_check(False)
    panel.red.rl_check(True)
    assert card("menu").title == TOO_SOON[0]


def test_the_notice_words_judge_nothing():
    every = (ONE_LEFT, AT_MOST, FULL, IN_GAME, TOO_SOON, DOWNLOADING, LEFT_19, LEFT_12)
    hits = judgement_words_in(" ".join(text for card in every for text in card), COMPARISON_WORDS)
    assert not hits, hits
