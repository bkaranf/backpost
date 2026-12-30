"""While Rocket League runs, the player sees in time that replays are near the end of the 20-match list.

Source of every test: the owner's approved plan for long sessions. The number is the place of the oldest online match
without a replay, counted from the newest match. It covers earlier runs, survives a restart, is separate for each
account, falls when the player saves a replay in the game and asks the network for nothing. A cancelled match does not
count. A number that can be too low is never shown as sure. After the close, a line says when the game can open again.
The reason in the note and the line about the menu: the owner's approved card for 0.2.9001.

The evening is made up: helpers_replay_world.py."""
import time

import pytest

from backpost import brand, db, replay_fetch, replay_progress
from helpers_replay_world import SAVED, World

NOTE = ("Rocket League lists your last 20 matches only. Backpost gets these replays when you close it. "
        "A replay that you save in Match History is safe too.")
FULL_NOTE = ("The next match removes the oldest replay. Backpost gets these replays when you close Rocket League. "
             "A replay that you save in Match History is safe too.")
REASON = "All online matches count, from earlier sessions too. "
FULL = "Replays waiting: 20 of 20"


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    yield w
    replay_progress.TRACKER.discard_all()


def test_session_warns_from_15_and_counts_the_lost_ones(world):
    world.start_engine()
    world.open_game()
    assert world.matches(15) == [""] * 14 + ["Replays waiting: 15 of 20"]
    assert world.session() == {"text": "Replays waiting: 15 of 20", "note": NOTE}
    assert world.matches(5)[-2:] == ["Replays waiting: 19 of 20", FULL]
    assert world.session() == {"text": FULL, "note": FULL_NOTE}
    assert world.matches(3)[-1] == "Replays lost: 3. Waiting: 20 of 20"
    assert world.session() == {"text": "Replays lost: 3. Waiting: 20 of 20", "note": FULL_NOTE}
    world.close_game()
    assert world.close_lines() == ["replays: count 20 of 20, lost 3; match history 20 of 20, lost 3"]
    assert world.session() is None and len(list(world.demos.glob("*.replay"))) == 3 + 20
    world.open_game()
    assert world.match() == "" and world.session() is None


def test_the_note_gives_the_reason_when_more_replays_count_than_the_session_has_matches(world):
    """Casual matches are not in the page's header, and neither are the matches of an earlier session."""
    world.start_engine()
    world.open_game()
    world.matches(3, playlist=2)
    world.matches(17)
    assert world.session() == {"text": FULL, "note": REASON + FULL_NOTE}
    world.matches(3)
    assert world.session() == {"text": "Replays lost: 3. Waiting: 20 of 20", "note": REASON + FULL_NOTE}
    world.refuse = True  # The close gets the list and no file
    world.close_game()
    world.refuse = False
    world.open_game()
    world.match()
    assert world.session() == {"text": "Replays lost: 1. Waiting: 20 of 20", "note": REASON + FULL_NOTE}


def test_replays_of_an_earlier_run_count_and_a_restart_changes_nothing(world):
    world.start_engine()
    world.open_game()
    world.matches(6)
    world.refuse = True  # The close gets the list and no file
    world.close_game(wait=300)
    world.stop_engine()
    world.t += 8 * 3600  # The night: the PC is off
    world.start_engine(wait=10)  # The game opens before the first fetch of the new engine
    world.open_game()
    world.matches(5)
    world.stop_engine()
    world.t += 60
    world.start_engine(wait=10)
    assert world.matches(4)[-2:] == ["", "Replays waiting: 15 of 20"]


def test_a_match_that_ended_while_backpost_restarted_counts(world):
    world.start_engine()
    world.open_game()
    world.matches(14)
    world.match(engine_stops=True)
    world.start_engine(wait=60)
    # That match has no row, so the page's header has 14
    assert world.session() == {"text": "Replays waiting: 15 of 20", "note": REASON + NOTE}
    assert world.match() == "Replays waiting: 16 of 20"


@pytest.mark.parametrize("break_", ["game ran while Backpost was off", "older database copy", "new data folder",
                                    "no link to the game"])
def test_a_count_that_can_be_too_low_says_at_least(world, break_):
    """The real place is higher than the 15 to 19 that Backpost knows. At 20 with none lost the words are exact;
    past 20 with an unsure count, Session says at least how many replays are lost. The next answered list makes the
    count sure again."""
    world.start_engine()
    if break_ == "older database copy":
        copy = world.data / "copy.db"
        with db.sqlite3.connect(copy) as target:
            world.con.backup(target)
    world.open_game()
    if break_ == "no link to the game":
        world.linked = False
        world.engine, engine = None, world.engine  # The live client sees nothing, the fetch loop goes on
        for _ in range(3):
            world.match()
            for _ in range(40):
                engine.tick(world.t)
        world.engine, world.linked = engine, True
        for _ in range(40):
            world.go(5)
    else:
        if break_ == "older database copy":
            world.matches(3)
        world.stop_engine()
        if break_ == "game ran while Backpost was off":
            world.matches(3)
        elif break_ == "older database copy":
            with db.sqlite3.connect(copy) as source:
                source.backup(world.con)
        else:
            world.matches(3)
            world.new_folder("other")
        world.start_engine()
    said = world.matches(22)
    assert said[:14] == [""] * 14, said
    assert said[14:19] == [f"Replays waiting: at least {n} of 20" for n in range(15, 20)]
    assert said[19:] == [
        FULL,
        "Replays lost: at least 1. Waiting: 20 of 20",
        "Replays lost: at least 2. Waiting: 20 of 20",
    ], said
    assert world.session() == {"text": "Replays lost: at least 2. Waiting: 20 of 20", "note": FULL_NOTE}
    world.close_game()
    assert world.close_lines()[-1] == ("replays: count at least 20 of 20, lost not known; "
                                       "match history 20 of 20, lost at least 2")
    world.open_game()
    assert world.matches(15)[-1] == "Replays waiting: 15 of 20"


@pytest.mark.parametrize("unseen, said", [(False, "Replays waiting: 15 of 20"),
                                          (True, "Replays waiting: at least 15 of 20")],
                         ids=["the game did not run while Backpost was off", "the game ran while Backpost was off"])
def test_the_game_opens_before_backpost_after_a_pc_start(world, unseen, said):
    """Rocket League's own log times tell whether it ran while Backpost was off."""
    world.start_engine()
    world.stop_engine()
    world.t += 3600
    if unseen:
        world.open_game()
        world.matches(2)
        world.close_game()
    world.t += 8 * 3600
    world.open_game()
    world.start_engine()
    assert world.matches(15)[-1] == said


def test_a_count_of_an_engine_that_stopped_is_not_sure(world):
    world.start_engine()
    world.open_game()
    assert world.matches(16)[-1] == "Replays waiting: 16 of 20"
    world.stop_engine()
    world.go(180)
    assert world.session()["text"] == "Replays waiting: at least 16 of 20"


def test_backpost_starts_inside_a_match_after_a_break(world):
    """Starting inside a match after an unseen break never keeps the old stretch, even when the live client stores an
    event of the ongoing match before Watch's first tick."""
    world.start_engine()
    world.open_game()
    world.matches(15)
    world.stop_engine()
    world.matches(3)
    world.go(300)
    world.in_match, world.phase = True, "live"
    world.start_engine(wait=0)
    world.t += 5
    world._event("0" * 30 + "99", "UpdateState",
                 {"Game": {"PlaylistId": 11}, "Players": [{"PrimaryId": "Epic|me|0"}]})
    world.go(5)
    assert world.session()["text"] == "Replays waiting: at least 15 of 20"
    world.in_match = False
    assert world.match() == "Replays waiting: at least 16 of 20"


def test_a_replay_saved_in_the_game_lowers_the_count(world):
    world.start_engine()
    world.open_game()
    world.match(guid=SAVED)
    assert world.matches(16)[-1] == "Replays waiting: 17 of 20"
    world.save_in_game()
    assert world.session()["text"] == "Replays waiting: 16 of 20"
    assert world.match() == "Replays waiting: 17 of 20"


def test_cancelled_private_and_left_matches(world):
    """A cancelled match takes no place. A private match takes one and has no replay to wait for. A match that the
    player left counts."""
    world.start_engine()
    world.open_game()
    world.match(playlist=6)  # Place 16 at the end: no replay of it waits
    world.matches(11)
    world.match(winner=-1)
    world.match(playlist=6)
    world.match(left=True)
    assert world.matches(2) == ["", "Replays waiting: 15 of 20"]


@pytest.mark.parametrize(
    "playlist, players, said",
    [(11, True, "Replays waiting: at least 15 of 20"),
     (11, False, "Replays waiting: at least 15 of 20"),
     (9, True, "Replays waiting: 15 of 20")],
    ids=["online", "online without players", "free play"],
)
def test_a_match_that_got_no_ledger_row(world, playlist, players, said):
    """The live client stores none for a match that the player left before the kickoff (or in its first 5 s, when the
    stored state has no players yet). Whether PsyNet lists an online one is not known, so the count can be too low
    until the next answered list. One that the list holds has its place there."""
    world.start_engine()
    world.open_game()
    world.match(playlist=playlist, players=players, left=True, row=False)
    assert world.matches(15) == [""] * 14 + [said]
    world.match(playlist=playlist, players=players, left=True, row=False)
    if playlist == 11 and not players:
        world.go(60)
        assert world.session()["text"] == "Replays waiting: at least 16 of 20"
    world.close_game()
    world.open_game()
    assert world.matches(15)[-1] == "Replays waiting: 15 of 20"


@pytest.mark.parametrize("minutes, matches", [(4, 14), (62, 15)], ids=["4 minutes", "62 minutes"])
def test_a_listed_match_without_a_replay_file(world, minutes, matches):
    """Its file can come some minutes after the match, so it is waited for and holds place 15 after 14 more matches. A
    list asked an hour after the match still has no file: nothing waits for it then."""
    world.start_engine()
    world.open_game()
    world.match(file=False)
    world.go(minutes * 60)
    world.close_game()
    world.open_game()
    assert world.matches(matches) == [""] * (matches - 1) + ["Replays waiting: 15 of 20"]


def test_a_locked_database_does_not_hold_the_loop(world):
    """The loop's thread sees the game close and starts the close fetch, so the count's own write does not wait for
    another writer. It comes soon after the lock ends."""
    world.start_engine()
    world.open_game()
    world.engine.con = world.data / brand.DB_NAME  # As in the app: each use opens the file
    stretch = "SELECT value FROM meta WHERE key = 'replay_watch'"
    other = db.sqlite3.connect(world.data / brand.DB_NAME, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    was, began, slowest = world.con.execute(stretch).fetchone()[0], world.t, 0.0
    while world.t < began + 20:  # A regular write is due in it, and the next one comes 30 s later
        at = time.perf_counter()
        world.go(1, step=1.0)
        slowest = max(slowest, time.perf_counter() - at)
    assert world.con.execute(stretch).fetchone()[0] == was
    assert slowest < 1.0, f"one tick took {slowest:.1f} s"
    other.execute("ROLLBACK")
    other.close()
    world.go(6, step=1.0)
    assert int(world.con.execute(stretch).fetchone()[0].split("|")[1]) > began + 20


def test_each_account_has_its_own_count(world):
    world.start_engine()
    world.open_game()
    world.matches(15)
    assert world.match(account="other") == "" and world.session() is None
    assert world.match() == "Replays waiting: 16 of 20"


def test_an_account_not_in_player_ids_does_not_count(world):
    """Matches of an account not in player_ids get no ledger row; they hide the signed-in count while played and
    never increment or make that count unsure afterwards."""
    world.start_engine()
    world.open_game()
    world.matches(15)
    assert world.match(account="other", row=False) == "" and world.session() is None
    assert world.match(account="other", left=True, row=False) == "" and world.session() is None
    assert world.match() == "Replays waiting: 16 of 20"


@pytest.mark.parametrize("account", [None, {"account_id": "me", "display_name": "P", "needs_sign_in": True}],
                         ids=["signed out", "sign-in expired"])
def test_no_count_without_replay_download(world, account):
    world.start_engine()
    world.open_game()
    world.matches(15)
    world.account = account
    assert world.match() == "" and world.session() is None


def test_session_says_when_the_game_can_open_again(world):
    """From the list's answer on the downloads need no sign-in. The list first misses the match that just ended: the line
    then says what an open costs, until the list holds it. A check that fails and a download that needs a new list
    take the line away."""
    world.start_engine()
    world.open_game()
    world.match()
    world.match(menu=0)
    world.close_game(wait=1)
    assert world.again() == ""
    world.go(11, step=1.0)
    assert world.again() == ("Rocket League can open again. If you open it now, your last replay comes at the next "
                             "close.")
    world.offline = True
    world.go(20, step=1.0)
    assert world.again() == ""
    world.offline = False
    world.go(60, step=1.0)
    assert world.again() == "Rocket League can open again."
    world.open_game()
    world.match()
    world.refuse = True
    world.close_game(wait=12)
    assert world.again() == ""
    world.refuse = False
    world.go(30, step=1.0)
    assert world.again() == "Rocket League can open again."


@pytest.mark.parametrize("waiting, during", [
    (20, "Rocket League can open again. Stay in the menu until your replays are downloaded."),
    (19, "Rocket League can open again.")])
def test_session_says_to_stay_in_the_menu_while_a_full_list_downloads(world, monkeypatch, waiting, during):
    """A next match stops the files that are on their way. The oldest replay is here before three others, and the line
    stays until the last one."""
    monkeypatch.setattr(replay_fetch, "BATCH_STALL_S", 60.0)  # The test holds files back on the real clock
    world.start_engine()
    world.open_game()
    world.matches(waiting)
    said, last = [], {match["guid"] for match in world.played[-4:-1]}
    world.held = {match["guid"] for match in world.played[-waiting:-1]}

    def first():
        said.append(world.again())
        world.let_go(*(world.held - last))

    def oldest():
        said.append(world.again())
        world.let_go()
    world.meanwhile = {1: first, waiting - 3: oldest, waiting: lambda: said.append(world.again())}
    world.close_game(wait=5)
    assert said == [during, during, "Rocket League can open again."]


def test_fast_failed_downloads_never_say_the_game_can_open_again(world, monkeypatch):
    """`answered` is set before downloads start, so downloads that fail immediately always take it back."""
    world.start_engine()
    world.open_game()
    world.matches(2)
    world.refuse = True
    real = world.engine._note_not_listed
    monkeypatch.setattr(world.engine, "_note_not_listed", lambda *a: (time.sleep(0.05), real(*a)))
    world.close_game(wait=12)
    assert world.again() == ""


def test_after_a_game_update_the_note_promises_no_download(world):
    """The last download ended on a version that Backpost does not know, so a close brings nothing."""
    world.start_engine()
    world.updated = True
    world.open_game()
    world.close_game()
    world.open_game()
    world.matches(15)
    assert world.session() == {"text": "Replays waiting: 15 of 20", "note": (
        "Rocket League lists your last 20 matches only. A replay that you save in Match History is safe.")}
    world.matches(5)
    assert world.session() == {"text": FULL, "note": (
        "The next match removes the oldest replay. A replay that you save in Match History is safe.")}
