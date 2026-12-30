"""The Rank card of Progress with "Last 20 matches" (approved repair of a reported fault): the change is that of these 20
matches. An older match no longer counts, and when a reading is missing the card names the day it counts from."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backpost import brand, db, progress

ME = "Epic:" + "a1" * 16  # a made-up id
NOVEMBER = datetime(2026, 11, 10, 18, 0, tzinfo=timezone.utc)
SEASON_25 = datetime(2026, 12, 15, 1, 0, tzinfo=timezone.utc)  # the first evening after its start
NEXT = timedelta(minutes=8)


class Account:
    """The 2v2 matches of one account, with or without a match history of Epic that names their MMR."""

    def __init__(self, folder):
        self.con = db.connect(folder / brand.DB_NAME)
        self.mmr, self.count, self.newest = 1000, 0, NOVEMBER

    def play(self, start, change, *, listed, play_s=360, listed_s=380, tail_s=10):
        """One match: play_s of play time in the replay, listed_s in the match history, replay saved tail_s after the
        listed end."""
        guid, end = self._guid(), start + timedelta(seconds=listed_s + tail_s)
        db.insert_game(self.con, {
            "path": f"{guid}.replay", "player_id": ME, "played_at": end.strftime("%Y-%m-%d %H-%M-%S"),
            "playlist_id": 11, "team_size": 2, "duration_s": float(play_s), "won": int(change > 0), "match_guid": guid,
            "game_key": f"guid:{guid}|{ME}"})
        if listed:
            self.con.execute(
                "INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, won, tier, "
                "prev_tier, skills_valid, mmr, prev_mmr, entry, first_seen, last_seen) "
                "VALUES (?, ?, ?, 11, ?, ?, ?, 14, 14, 1, ?, ?, '{}', ?, ?)",
                (guid, guid, ME, start.isoformat(), listed_s, int(change > 0), self.mmr + change, self.mmr,
                 end.isoformat(), end.isoformat()))
        self.mmr += change
        self.newest = end
        return SimpleNamespace(start=start, before=self.mmr - change)

    def leave(self, start, change):
        """A match the player left: the live record only."""
        db.insert_match(self.con, self._guid(), (start + timedelta(seconds=390)).isoformat(), "2v2", 11, 1, 2, None,
                        "abandoned", "rules", ME, "left", "{}", start.isoformat())
        self.mmr += change

    def no_contest(self, start, *, with_replay=False):
        """A cancelled match: live record stores abandoned, match history marks no_contest and moves no MMR."""
        guid, end = self._guid(), start + timedelta(seconds=60)
        if with_replay:
            db.insert_game(self.con, {
                "path": f"{guid}.replay", "player_id": ME, "played_at": end.strftime("%Y-%m-%d %H-%M-%S"),
                "playlist_id": 11, "team_size": 2, "duration_s": 40.0, "won": 0, "match_guid": guid,
                "game_key": f"guid:{guid}|{ME}"})
        db.insert_match(self.con, guid, end.isoformat(), "2v2", 11, 0, 0, None, "abandoned", "rules", ME, None, "{}",
                        start.isoformat())
        self.con.execute(
            "INSERT INTO psynet_matches (match_key, guid, account_id, playlist, started_at, seconds, won, abandoned, "
            "no_contest, tier, prev_tier, skills_valid, mmr, prev_mmr, entry, first_seen, last_seen) "
            "VALUES (?, ?, ?, 11, ?, 40, NULL, 0, 1, 14, 14, 1, ?, ?, '{}', ?, ?)",
            (guid, guid, ME, start.isoformat(), self.mmr, self.mmr, end.isoformat(), end.isoformat()))
        self.newest = end

    def read(self, when):
        """The MMR that the app reads after Rocket League closes."""
        self.con.execute("INSERT INTO mmr (playlist, value, entered_at, source, account_id, tier, division) "
                         "VALUES (11, ?, ?, 'psynet', ?, 14, 1)", (self.mmr, when.isoformat(), ME))

    def _guid(self):
        self.count += 1
        return f"{self.count:032X}"

    def card(self):
        self.con.commit()
        page = progress.progress(self.con, "2v2", "last20", now=self.newest + timedelta(hours=1))
        assert page["games"] == 20
        return page["rank"]


@pytest.fixture
def account(tmp_path):
    made = Account(tmp_path)
    yield made
    made.con.close()


def evening(account, start, changes, listed):
    return [account.play(start + n * NEXT, change, listed=listed(n)) for n, change in enumerate(changes)]


def shown(rank):
    return rank["first"], rank["delta"], rank["since"]


def day(match):
    return match.start.astimezone().date().isoformat()


def test_an_mmr_from_before_an_older_match_counts_for_nothing(account):
    """Ten matches with their MMR, twenty wins and ten more matches without, then ten with: the twenty wins are older
    than the last 20 matches."""
    evening(account, NOVEMBER, [8, -8] * 5, lambda n: True)
    evening(account, NOVEMBER + timedelta(days=1), [8] * 20 + [-8, 8] * 5, lambda n: False)
    last = evening(account, NOVEMBER + timedelta(days=4), [8, -8] * 5, lambda n: True)
    rank = account.card()
    assert shown(rank) == (1160, 0, day(last[0]))
    assert rank["series"][0] == [int(last[0].start.timestamp() * 1000), 1160], "the line starts with that reading too"


@pytest.mark.parametrize("unread", [None, 4], ids=["every match read", "match 1 not read, the one before it read"])
def test_the_change_starts_with_the_mmr_that_match_one_started_on(account, unread):
    played = evening(account, NOVEMBER, [9 if n % 3 else -6 for n in range(24)], lambda n: n != unread)
    assert shown(account.card()) == (played[4].before, account.mmr - played[4].before, None)


def test_an_mmr_of_the_last_season_is_no_start(account):
    """The first six matches of the season have no MMR: the change counts from match 7, played on the same evening as
    match 1 of the last 20, and the card names that day."""
    account.mmr = 1262
    evening(account, SEASON_25 - timedelta(days=2), [-5] * 3, lambda n: True)
    account.mmr = 1100
    played = evening(account, SEASON_25, [9 if n % 3 else -6 for n in range(24)], lambda n: n >= 6)
    assert day(played[4]) == day(played[6])
    assert shown(account.card()) == (played[6].before, account.mmr - played[6].before, day(played[6]))


@pytest.mark.parametrize("read", [False, True], ids=["no reading after it", "a reading after it"])
def test_a_match_that_the_player_left_moves_the_mmr_too(account, read):
    """A left match is none of the 20, and its loss is no change of these 20."""
    account.play(NOVEMBER, 8, listed=True)
    account.leave(NOVEMBER + NEXT, -20)
    if read:
        account.read(NOVEMBER + 2 * NEXT)
    played = evening(account, NOVEMBER + timedelta(days=1), [9, -9] * 9 + [9, 9], lambda n: n >= 2)
    first = played[0 if read else 2]
    assert shown(account.card()) == (first.before, account.mmr - first.before, None if read else day(first))


@pytest.mark.parametrize("which", ["first match", "match before first"])
def test_a_replay_saved_minutes_after_play_time_keeps_match_ones_mmr(account, which):
    """Goal replays and countdowns push played_at minutes past start + SecondsPlayed, past half the play time."""
    step = timedelta(minutes=10)
    changes = [9 if n % 3 else -6 for n in range(24)]
    played = []
    for n, change in enumerate(changes):
        tail = 200 if (n == 4 and which == "first match") or (n == 3 and which == "match before first") else 10
        played.append(account.play(NOVEMBER + n * step, change, listed=True, play_s=300, listed_s=300, tail_s=tail))
    assert shown(account.card()) == (played[4].before, account.mmr - played[4].before, None)


@pytest.mark.parametrize("with_replay", [False, True], ids=["live record", "abandoned replay"])
def test_a_no_contest_before_match_one_keeps_its_start_reading(account, with_replay):
    """A no contest moves no MMR; its live abandoned row must not cut off the reading before match 1."""
    evening(account, NOVEMBER, [9, -6, 9, 9], lambda n: True)
    account.no_contest(NOVEMBER + 4 * NEXT, with_replay=with_replay)
    played = evening(account, NOVEMBER + 5 * NEXT, [9 if n % 3 else -6 for n in range(20)], lambda n: True)
    assert shown(account.card()) == (played[0].before, account.mmr - played[0].before, None)
