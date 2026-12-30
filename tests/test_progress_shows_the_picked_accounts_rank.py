"""Two Epic accounts on one PC: the rank, the MMR and the rank line of Progress are the picked account's own (owner
ruling 2026-12-24). The game's log gives an MMR at each queue start and names no account, so beside a second account a
value counts only when a match of the same run of the game ties it to the picked account. A player with one account
keeps each value of the log."""
from datetime import datetime, timedelta, timezone

import pytest

from backpost import db, launchlog, progress

LOW, HIGH = "Epic:aa01", "Epic:bb02"  # made-up ids
STRANGER = None  # an account that Backpost does not know: the live client stores its matches' events, no match row
EVENING = datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
TWOS, THREES, CASUAL = 11, 13, 2


class World:
    """A database that holds runs of the game: what the reader makes of each run's log, and the matches seen live."""

    def __init__(self, path=":memory:"):
        self.con = db.connect(path)
        self.logs = self.matches = 0

    def run(self, account, hour, queues=(), matches=(), *, dated=True, app_open=True):
        """One run of the game on `account`, `hour` hours into the evening. `queues`: (minute, playlist, MMR[, MMR of
        the player before the party]); `matches`: (minute, playlist[, outcome]). `app_open`: Backpost saw the run."""
        opened = EVENING + timedelta(hours=hour)
        self.read_log(opened, queues, dated=dated)
        for minute, playlist, *outcome in matches:
            self.match(account, opened + timedelta(minutes=minute), playlist, *outcome)
        if app_open:
            self.opened(opened, opened + timedelta(minutes=50))
        self.con.commit()

    def opened(self, start, end=None):
        """A run of the game that Backpost saw; no end: the game still runs."""
        self.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                         (start.isoformat(), end and end.isoformat(), "ready" if end else "playing"))

    def read_log(self, opened, queues, *, dated=True):
        self.logs += 1
        lines = [f"Log: Log file open, {opened.astimezone():%d/%m/%Y %H:%M:%S}" if dated else "Log: file open"]
        lines += ["[0001.00] Init: Some other line"] * self.logs
        for minute, playlist, mmr, *alone in queues:
            when = opened + timedelta(minutes=minute)
            for text in (f"Pre-divide PartyLeaderMMR: {((alone or [mmr])[0] - 100) / 20:.4f}",
                         f"Post-divide PartyLeaderMMR: {(mmr - 100) / 20:.4f}",
                         f"StartMatchmaking at {when:%Y-%m-%d %H:%M:%S} in USE1 for playlists {playlist} "
                         "on game server "):
                lines.append(f"[{minute * 60:07.2f}] Matchmaking: {text}")
        launchlog.store(self.con, [launchlog.parse_lines(lines)])

    def seen_live(self, start, ended=True):
        """The events that the live client stores of every match."""
        self.matches += 1
        guid = f"{self.matches:032X}"
        for name, minute in (("MatchInitialized", 0), *([("MatchEnded", 6)] if ended else [])):
            db.insert_live_event(self.con, guid, (start + timedelta(minutes=minute)).timestamp(), name, "{}", "api")
        return guid

    def match(self, account, start, playlist=TWOS, outcome="win"):
        guid = self.seen_live(start, ended=bool(outcome))
        if account is STRANGER:
            return guid
        won = None if outcome == "abandoned" else int(outcome == "win")
        db.insert_match(self.con, guid, (start + timedelta(minutes=6)).isoformat(), "", playlist, 3, 1, won, outcome,
                        "rules", account, started_at=start.isoformat())
        return guid

    def listed(self, account, start, playlist, guid):
        """A match of the account's match history, with no rank in it."""
        self.con.execute("INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, "
                         "entry, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, 300, '{}', ?, ?)",
                         (guid, guid, account, playlist, start.isoformat(), start.isoformat(), start.isoformat()))
        self.con.commit()

    def replay(self, account, start, playlist=TWOS, guid=None):
        db.insert_game(self.con, {"path": f"{start:%Y%m%d%H%M}.replay", "player_id": account, "playlist_id": playlist,
                                  "played_at": f"{start:%Y-%m-%d %H-%M-%S}", "team_size": 2, "won": 1,
                                  "match_guid": guid})
        self.con.commit()

    def reading(self, value, account=None, tier=None, *, hour, playlist=TWOS):
        self.con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier) "
                         "VALUES (?, ?, ?, 'psynet', ?, ?)",
                         (playlist, value, (EVENING + timedelta(hours=hour)).isoformat(), account, tier))
        self.con.commit()

    def rank(self, *accounts):
        """The rank card with these accounts ticked in Setup."""
        return progress.progress(self.con, "2v2", "all", now=NOW, player_ids=list(accounts))["rank"]

    def line(self, *accounts):
        return [value for _, value in self.rank(*accounts)["series"]]

    def lines(self):
        """The rank line of each account."""
        return {who: self.line(who) for who in (LOW, HIGH)}


@pytest.fixture
def one():
    """Backpost knows no second account."""
    made = World()
    yield made
    made.con.close()


@pytest.fixture
def world(one):
    """Both accounts played a match weeks before."""
    for account in (LOW, HIGH):
        one.match(account, EVENING - timedelta(days=30))
    return one


def test_each_account_has_its_own_rank_mmr_and_line(world):
    """Both accounts queue on one evening, one after the other. The line jumped from one account to the other."""
    world.run(LOW, 0, [(2, TWOS, 740), (12, TWOS, 749)], [(4, TWOS), (14, TWOS)])
    world.run(HIGH, 1, [(2, TWOS, 1440), (12, TWOS, 1449)], [(4, TWOS), (14, TWOS)])
    world.run(LOW, 2, [(2, TWOS, 758)], [(4, TWOS)])
    world.reading(767, LOW, 10, hour=2.5)
    world.run(HIGH, 3, [(2, TWOS, 1458)], [(4, TWOS)])
    world.reading(1467, HIGH, 19, hour=3.5)
    assert world.lines() == {LOW: [740, 749, 758, 767], HIGH: [1440, 1449, 1458, 1467]}
    low, high = world.rank(LOW), world.rank(HIGH)
    assert (low["value"], low["label"], low["delta"]) == (767, "Platinum I", 27)
    assert (high["value"], high["label"], high["delta"]) == (1467, "Grand Champion I", 27)


def test_an_account_with_no_reading_of_its_own_has_no_rank(world):
    """The second account plays in the parties of another leader, so the log holds no value of its own. The page
    showed the rank of the first account, which queued last."""
    world.run(HIGH, 0, [(2, TWOS, 1440, 1500), (12, TWOS, 1449, 1500)], [(4, TWOS), (14, TWOS)])
    world.run(LOW, 1, [(2, TWOS, 740)], [(4, TWOS)])
    world.reading(749, LOW, 10, hour=1.5)
    got = world.rank(HIGH)
    assert (got["value"], got["label"], got["series"], got["readings"]) == (None, None, [], 0)
    assert world.rank(LOW)["value"] == 749


def _held_by_both(world):
    world.run(LOW, 0, [(2, TWOS, 740)])
    start = EVENING + timedelta(minutes=4)
    world.listed(HIGH, start, TWOS, world.match(LOW, start))


@pytest.mark.parametrize("play, low, high", [
    pytest.param(lambda w: w.run(LOW, 0, [(2, THREES, 900), (12, TWOS, 740)], [(4, THREES)]), [740], [],
                 id="a match of another playlist in the run"),
    pytest.param(lambda w: w.run(LOW, 0, [(2, TWOS, 740)], [(4, TWOS, "abandoned")]), [740], [],
                 id="an abandoned match"),
    pytest.param(lambda w: w.run(LOW, 0, [(2, TWOS, 740)]), [], [], id="a run with no known match"),
    pytest.param(lambda w: (w.run(LOW, 0, [(2, TWOS, 740), (12, TWOS, 749)], [(4, TWOS)]),
                            w.match(HIGH, EVENING + timedelta(minutes=8))), [], [],
                 id="matches of two accounts in the run"),
    pytest.param(_held_by_both, [], [], id="a match that both accounts hold"),
    # A cancelled queue, then the other account starts the game within the time limit
    pytest.param(lambda w: (w.run(LOW, 0, [(2, TWOS, 740)]), w.run(HIGH, 0.1, [(2, TWOS, 1440)], [(4, TWOS)])),
                 [], [1440], id="the next run's log is read"),
    pytest.param(lambda w: (w.run(LOW, 0, [(2, TWOS, 740)]), w.run(HIGH, 0.1, [], [(4, TWOS)])),
                 [], [], id="the next run's log is not read yet"),
    pytest.param(lambda w: (w.run(LOW, 0, [(2, TWOS, 740)]), w.run(HIGH, 0.1, [], [(4, CASUAL)], app_open=False)),
                 [], [], id="the next run is known by a casual match only"),
    pytest.param(lambda w: (w.run(LOW, 0, [(2, TWOS, 740)]), w.run(HIGH, 1, [], [(4, TWOS)], app_open=False)),
                 [], [], id="the next match starts long after the queue"),
    pytest.param(lambda w: (w.run(LOW, 0, [(2, TWOS, 740)], [(4, TWOS)], dated=False),
                            w.run(HIGH, 1, [(2, TWOS, 1440)], [(4, TWOS)], dated=False)), [740], [1440],
                 id="two logs with no open time share one name"),
])
def test_a_queue_start_counts_only_when_a_match_names_its_account(world, play, low, high):
    play(world)
    assert world.lines() == {LOW: low, HIGH: high}


def test_a_reading_that_names_no_account(one):
    """The same rule as the rank that a match compares with: it counts for each account until a reading names one."""
    one.reading(900, hour=0.5)
    assert one.lines() == {LOW: [900], HIGH: [900]}
    one.reading(740, LOW, 10, hour=1.5)
    assert one.lines() == {LOW: [900, 740], HIGH: []}  # one account: its old readings stay in its line
    one.run(HIGH, 2, [], [(4, TWOS)])
    assert one.lines() == {LOW: [740], HIGH: []}


def test_one_account_keeps_an_evening_with_backpost_closed(one):
    """No Epic sign-in: no stored match ties the evening's queue starts. The page stayed at the MMR before it."""
    for i in range(6):
        one.run(LOW, i - 48, [(2, TWOS, 1000 + i)], [(4, TWOS)])
    one.run(LOW, 0, [(2, TWOS, 1050), (14, TWOS, 1059), (26, TWOS, 1068)], app_open=False)
    assert one.line(LOW) == [1000, 1001, 1002, 1003, 1004, 1005, 1050, 1059, 1068]
    assert one.rank(LOW)["value"] == 1068


def test_one_account_starts_backpost_for_the_first_time(one):
    """Old replays, then the game's logs of five days without a known match. The page had no rank at all."""
    for i in range(6):
        one.replay(LOW, EVENING - timedelta(days=40, hours=i))
    for day in range(5):
        one.run(LOW, 24 * (day - 4), [(2, TWOS, 1000 + 10 * day)], app_open=False)
    assert one.line(LOW) == [1000, 1010, 1020, 1030, 1040]
    assert one.rank(LOW)["value"] == 1040


@pytest.mark.parametrize("learn, ticked", [
    pytest.param(lambda w: None, [LOW, HIGH], id="ticked in Setup"),
    pytest.param(lambda w: w.match(HIGH, EVENING - timedelta(days=9), CASUAL), [LOW], id="a match"),
    pytest.param(lambda w: w.replay(HIGH, EVENING - timedelta(days=9)), [LOW], id="a replay"),
    pytest.param(lambda w: w.listed(HIGH, EVENING - timedelta(days=9), THREES, "F" * 32), [LOW], id="match history"),
    pytest.param(lambda w: w.reading(1500, HIGH, 19, hour=-9, playlist=THREES), [LOW],
                 id="an MMR reading of another playlist"),
])
def test_with_a_second_known_account_a_run_needs_a_match(one, learn, ticked):
    """The run without a known match can be either account's. The run with a match of LOW stays LOW's."""
    one.replay(LOW, EVENING - timedelta(days=40))
    one.run(LOW, 0, [(2, TWOS, 740)], [(4, TWOS)])
    one.run(LOW, 2, [(2, TWOS, 1440)], app_open=False)
    assert one.line(LOW) == [740, 1440]
    learn(one)
    assert one.line(*ticked) == [740]


def test_a_match_without_the_picked_account_takes_out_its_run_only(one):
    """Backpost knows one account and sees a match live that this account does not play."""
    one.run(LOW, 0, [(2, TWOS, 740)])
    one.run(STRANGER, 2, [(2, TWOS, 1440), (12, TWOS, 1449)], [(14, TWOS)])
    one.run(LOW, 4, [(2, TWOS, 749)])
    assert one.line(LOW) == [740, 749]


def test_one_account_leaves_the_queue_and_plays_a_casual_match(one):
    """The match does not tie the ranked queue start, and it is no other account's match."""
    one.run(LOW, 0, [(2, TWOS, 740)], [(4, CASUAL)])
    assert one.line(LOW) == [740]


@pytest.mark.parametrize("minute, store", [
    pytest.param(8, lambda w, at, guid: w.replay(LOW, at, CASUAL, guid), id="a casual match in a replay"),
    pytest.param(8, lambda w, at, guid: w.listed(LOW, at, CASUAL, guid), id="a casual match in the match history"),
    pytest.param(40, lambda w, at, guid: w.replay(LOW, at, TWOS, guid), id="a replay after a queue of 38 minutes"),
])
def test_an_own_match_without_a_live_row_is_no_other_accounts_match(one, minute, store):
    """Backpost started late in the match: it saw the end and not the player. The match does not tie the queue start."""
    one.run(LOW, 0, [(2, TWOS, 740)])
    at = EVENING + timedelta(minutes=minute)
    store(one, at, one.seen_live(at))
    assert one.line(LOW) == [740]


def test_runs_with_a_known_match_read_no_live_events(one):
    """The live events of a long history are many: a page answer reads them only for a run with no known match."""
    one.run(LOW, 0, [(2, TWOS, 740)], [(4, TWOS)])
    one.run(LOW, 1, [(2, TWOS, 749)], [(4, TWOS)])
    reads = []
    one.con.set_trace_callback(reads.append)
    assert one.line(LOW) == [740, 749]
    assert reads and not [sql for sql in reads if "live_events" in sql]


def test_one_account_keeps_its_queue_start_while_the_match_is_played(one):
    """The live client stores the match row at the end of the match."""
    one.read_log(EVENING, [(2, TWOS, 740)])
    one.opened(EVENING)
    one.match(STRANGER, EVENING + timedelta(minutes=4), TWOS, None)
    assert one.line(LOW) == [740]


def test_the_kept_answer_follows_a_match_that_ties_an_earlier_queue_start(tmp_path):
    """Progress keeps an answer until its data change. A 2v2 queue start can be tied by rows of another playlist."""
    progress.clear_cache()
    world = World(tmp_path / "backpost.db")
    world.match(HIGH, EVENING - timedelta(days=30))
    try:
        early, late = (2, TWOS, 740), (12, THREES, 900)
        world.read_log(EVENING, [early])
        world.match(LOW, EVENING + timedelta(minutes=14), THREES)
        world.con.commit()
        assert world.lines()[LOW] == []
        world.logs = 0  # The same log, read again after the 3v3 queue
        world.read_log(EVENING, [early, late])
        assert world.lines()[LOW] == [740]

        next_day = EVENING + timedelta(days=1)
        world.read_log(next_day, [(2, THREES, 900), (12, TWOS, 749)])
        assert world.lines()[LOW] == [740]
        world.listed(LOW, next_day + timedelta(minutes=4), THREES, "F" * 32)
        assert world.lines()[LOW] == [740, 749]
    finally:
        world.con.close()
        progress.clear_cache()


def _a_new_run_takes_the_match(world):
    world.opened(EVENING + timedelta(minutes=8), EVENING + timedelta(minutes=50))


def _the_run_of_a_stranger_ends(world):
    world.match(STRANGER, EVENING + timedelta(minutes=4))
    world.con.execute("UPDATE rl_sessions SET ended_at = ?, state = 'ready'",
                      ((EVENING + timedelta(minutes=20)).isoformat(),))


@pytest.mark.parametrize("before, change", [
    pytest.param(lambda w: (w.match(HIGH, EVENING - timedelta(days=30)), w.match(LOW, EVENING + timedelta(minutes=10))),
                 _a_new_run_takes_the_match, id="a new run of the game"),
    pytest.param(lambda w: w.opened(EVENING), _the_run_of_a_stranger_ends, id="the end of a run"),
    pytest.param(lambda w: None, lambda w: w.reading(1500, HIGH, 19, hour=1, playlist=THREES),
                 id="a reading of another playlist names a second account"),
])
def test_the_kept_answer_follows_what_unties_a_queue_start(tmp_path, before, change):
    progress.clear_cache()
    world = World(tmp_path / "backpost.db")
    try:
        world.read_log(EVENING, [(2, TWOS, 1440)])
        before(world)
        world.con.commit()
        assert world.line(LOW) == [1440]
        change(world)
        world.con.commit()
        assert world.line(LOW) == []
    finally:
        world.con.close()
        progress.clear_cache()
