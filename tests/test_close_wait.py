"""After Rocket League closes, a replay that cannot come does not hold the session, and one that can still comes.

Source of every test: the owner's approved plan for long sessions. After each answer of the match history, a missing
replay is too old (its match ended before the oldest entry of the full 20-match list started), cancelled (its stored
MatchEnded has WinnerTeamNum -1) or late (checked until 120 s after its match). A failed download keeps its 12 tries.
The second half has its own source: the owner's pick that Matches says "Replay coming" until the replay is here.

The real ReplayFetcher and a real database run on a clock of their own. Epic, PsyNet and the downloads are stand-ins:
the history lists what the test says PsyNet lists at that second."""
import json
import shutil
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backpost import (app, app_settings, brand, db, epic, live, matches, psynet, replay_fetch, replay_progress,
                      session_strip)
from backpost.metrics import METRICS

EXIT = datetime(2026, 12, 24, 8, 14, tzinfo=timezone.utc)  # Rocket League is gone at second 0 of the clock
ACCOUNT = "Epic:me"
EVERY_S = 390  # A match about every six and a half minutes
LENGTH_S = 330  # From a match's listed start to its end
COMING, NONE = brand.REPLAY_COMING, brand.REPLAY_NONE


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def _guid(n: int) -> str:
    return f"{n:032d}"


class Night:
    """One session of matches 1, 2, ... (oldest first), the last one ended `ended_ago` seconds before the exit."""

    def __init__(self, folder, empty_db, monkeypatch, matches: int, ended_ago: int, cancelled=()):
        self.t, self.rl, self.listed, self.refused = -5.0, True, (lambda: []), set()
        self.no_file: set[int] = set()  # The matches that the history lists without a replay file
        self.asks, self.lines, self.asked_in_play = [], [], False
        self.account, self.offline, self.on_ask = ACCOUNT, False, (lambda: None)
        self.again = False  # Rocket League runs once more (start_game)
        self.ends = {n: -ended_ago - EVERY_S * (matches - n) for n in range(1, matches + 1)}
        self.demos = folder / "demos"
        self.demos.mkdir()
        self.con = db.connect(shutil.copy(empty_db, folder / brand.DB_NAME))
        self.sid = self._run(self.ends[1] - LENGTH_S - 60, None, "playing")
        for n, end in self.ends.items():
            self.match(n, end, winner=-1 if n in cancelled else 0)
        monkeypatch.setattr(replay_fetch, "_wall", lambda: _iso(self.at(self.t)))
        monkeypatch.setattr(replay_fetch, "CLOSING", set())
        monkeypatch.setattr(replay_progress, "TRACKER", replay_progress.Tracker(
            wall=lambda: self.at(self.t).timestamp(), clock=lambda: self.t))
        monkeypatch.setattr(session_strip, "STATUS_GAP_S", 0.0)
        monkeypatch.setattr(epic, "session", lambda: {"account_id": self.account, "access_token": "t",
                                                      "display_name": "P"})
        monkeypatch.setattr(epic, "account", lambda: {"account_id": self.account, "display_name": "P"})
        monkeypatch.setattr(app_settings, "replay_download_state", lambda signed_in=None: "on")
        monkeypatch.setattr(psynet, "version", lambda *_a, **_k: (psynet.GAME_VERSION, "fs"))
        monkeypatch.setattr(psynet, "match_history", self._history)
        monkeypatch.setattr(replay_fetch, "_get", self._get)
        self.f = replay_fetch.ReplayFetcher(SimpleNamespace(data_dir=None), self.demos, self.con,
                                            log=self.lines.append, clock=lambda: self.t)
        self.f.in_match, self.f.rl_running = (lambda: False), (lambda: self.rl)
        self.began = self.ends[1] - LENGTH_S - 60
        self.f.rl_started = lambda: self.at(self.began).timestamp()

    @staticmethod
    def at(second: float) -> datetime:
        return EXIT + timedelta(seconds=second)

    def _run(self, start, end, state) -> int:
        sid = self.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, ?, ?)",
                               (_iso(self.at(start)), None if end is None else _iso(self.at(end)), state)).lastrowid
        self.con.commit()
        return sid

    def match(self, n: int, end: float, *, winner: int = 0, account: str = ACCOUNT) -> None:
        """A match as the live client stores it: its row and its MatchEnded event."""
        db.insert_match(self.con, _guid(n), _iso(self.at(end)), "2v2", 11, 2, 1, 1,
                        "win" if winner >= 0 else "abandoned", "rules", account)
        db.insert_live_event(self.con, _guid(n), self.at(end).timestamp(), "MatchEnded",
                             json.dumps({"MatchGuid": _guid(n), "WinnerTeamNum": winner}), "stats_api")
        self.con.commit()

    def owed(self, first: int, count: int, days: int, *, account: str = ACCOUNT) -> int:
        """An earlier session whose close fetch gave up: its matches first, first + 1, ... have no replay. Its mark is
        that of an older version, a time alone."""
        start = -days * 86400
        sid = self._run(start, start + EVERY_S * (count + 1), "ready")
        for i in range(count):
            self.ends[first + i] = start + EVERY_S * (i + 1)
            self.match(first + i, self.ends[first + i], account=account)
        self.con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (replay_fetch.FETCH_OWED_KEY.format(sid),
                                                                        _iso(self.at(start + 86400))))
        self.con.commit()
        return sid

    def _history(self, *_a, **_k):
        self.asks.append(self.t)
        self.asked_in_play |= self.rl  # Asserted in go(): the fetcher reports an error raised here and goes on
        self.on_ask()
        if self.offline:
            raise OSError("offline")
        starts = {n: int(self.at(self.ends[n] - LENGTH_S).timestamp()) for n in self.listed()}
        return [{"guid": _guid(n), "playlist": 11,
                 "replay_url": "" if n in self.no_file else f"https://replays.invalid/{_guid(n)}", "start": start,
                 "match": {"MatchGUID": _guid(n), "RecordStartTimestamp": start, "Playlist": 11, "SecondsPlayed": 300}}
                for n, start in starts.items()]

    def _get(self, url, dest, **_k):
        if int(url[-32:]) in self.refused:
            raise OSError("download failed: HTTP 503")
        dest.write(b"replay")
        return "saved"

    def go(self, until: float, step: float = 1.0) -> None:
        while self.t < until:
            self.t += step
            self.rl = self.again or (self.rl and self.t < 0)
            self.f.tick(self.t)
            assert not self.asked_in_play, "a sign-in while Rocket League runs"

    def start_game(self) -> bool:
        """Rocket League starts again. True, as the check that sees it answers."""
        if not self.again:
            self.again, self.rl, self.began = True, True, self.t
        return True

    def end_game(self) -> None:
        self.again = self.rl = False

    def read(self, *numbers: int) -> None:
        """The watcher reads the replays of these matches: each is a stored game."""
        self.con.executemany(
            "INSERT INTO games (path, player_id, played_at, playlist_id, team_size, duration_s, won, own_score, "
            "opp_score, active_seconds, parsed_at, match_guid) VALUES (?, ?, ?, 11, 2, 300.0, 1, 2, 1, 300.0, ?, ?)",
            [(str(self.demos / f"{_guid(n)}.replay"), self.account, _iso(self.at(self.ends[n])),
              _iso(self.at(self.ends[n])), _guid(n)) for n in numbers])
        self.con.commit()

    def words(self, sid=None) -> dict[int, str]:
        """What Matches says of each match of a session that has no game, once the watcher is done with its close."""
        self.con.execute("UPDATE rl_sessions SET state = 'ready' WHERE state = 'analysing'")
        self.con.commit()
        listed = matches.match_list(self.con, self.demos.parent / "reports")["sessions"]
        return {int(row["match_guid"]): row["note"] for session in listed if session.get("run_id") == (sid or self.sid)
                for row in session["rows"] if not row["replay"]}

    def state(self) -> str:
        return self.con.execute("SELECT state FROM rl_sessions WHERE id = ?", (self.sid,)).fetchone()[0]

    def replays(self) -> set[int]:
        return {int(p.stem) for p in self.demos.glob("*.replay")}

    def lost(self, sid=None) -> str | None:
        """The count that the No replay note of a session shows (app._history_note)."""
        row = self.con.execute("SELECT value FROM meta WHERE key = ?",
                               (replay_fetch.HISTORY_GAP_KEY.format(sid or self.sid),)).fetchone()
        return row and row[0]

    def by_hand(self, n: int) -> None:
        """The player puts the replay of match n in the replay folder."""
        (self.demos / f"{_guid(n)}.replay").write_bytes(b"replay")

    def page_lines(self, sid=None) -> tuple[bool, str | None]:
        """The reader stores each replay that is here as a game, and the session is ready. Then the page's two lines on
        lost replays: whether the one with the reason shows, and the words of the other."""
        sid = sid or self.sid
        for n in sorted(self.replays()):
            db.insert_game(self.con, {
                **dict.fromkeys(METRICS, 1.0), "path": str(self.demos / f"{_guid(n)}.replay"), "player_id": ACCOUNT,
                "playlist_id": 11, "team_size": 2, "duration_s": 300.0, "active_seconds": 290.0, "won": 1, "own_score": 2,
                "opp_score": 1, "played_at": f"{self.at(self.ends[n]):%Y-%m-%d %H-%M-%S}", "match_guid": _guid(n)})
        self.con.execute("UPDATE rl_sessions SET state = 'ready' WHERE id = ?", (sid,))
        self.con.commit()
        cfg = SimpleNamespace(demos_dir=str(self.demos), playlists=[11], data_dir=self.demos.parent)
        page = app.session_detail(self.con, sid, self.demos.parent / "reports", cfg)
        return page["history_note"] is not None, page["missing_note"]

    def owed_marks(self) -> list[str]:
        prefix = replay_fetch.FETCH_OWED_KEY.format("")
        return [key for key, in self.con.execute("SELECT key FROM meta") if key.startswith(prefix)]

    def later_asks(self, hours: float = 3, step: float = 30.0) -> int:
        """The history reads of the next hours: the timed fetch, when the close left a replay for it."""
        before = len(self.asks)
        self.go(self.t + hours * 3600, step=step)
        return len(self.asks) - before

    def strip(self) -> dict:
        assert replay_progress.TRACKER.flush()
        run = session_strip.run_of(self.con, self.sid)
        return session_strip.progress_of(self.con, run, self.state(), None, follow=True,
                                         wall=self.at(self.t).timestamp(), clock=self.t)[1]


@pytest.fixture(scope="module")
def empty_db(tmp_path_factory):
    """Made once: the tables take longer than most of these tests."""
    path = tmp_path_factory.mktemp("empty") / brand.DB_NAME
    db.connect(path).close()
    return path


@pytest.fixture
def night(tmp_path, empty_db, monkeypatch):
    nights = []

    def make(*args, **more):
        nights.append(Night(tmp_path, empty_db, monkeypatch, *args, **more))
        return nights[-1]

    yield make
    for made in nights:
        made.con.close()


def _unpublished(lines) -> list[str]:
    return [line for line in lines if "not published" in line]


def test_a_long_night_ends_after_one_answer(night):
    """The night of December 24: 72 matches, one of them cancelled, and the 20 newest others listed. The session waited
    for the other 52 replays for 200 s."""
    n = night(72, ended_ago=75, cancelled={68})
    n.listed = lambda: [m for m in range(72, 51, -1) if m != 68]
    n.go(8)
    assert len(n.asks) == 1 and n.state() == "analysing", (n.asks, n.state(), n.lines)
    assert n.replays() == set(range(52, 73)) - {68}
    assert n.lost() == "51", "72 less the 20 listed and the cancelled one"
    assert _unpublished(n.lines) == [] and n.later_asks() == 0, (n.lines, n.asks)


def test_a_cancelled_last_match_ends_the_wait(night):
    n = night(3, ended_ago=20, cancelled={3})
    n.listed = lambda: [2, 1]
    n.go(8)
    assert len(n.asks) == 1 and n.state() == "analysing", (n.asks, n.state(), n.lines)
    assert n.replays() == {1, 2} and n.lost() is None
    assert _unpublished(n.lines) == [] and n.later_asks() == 0, (n.lines, n.asks)


def test_a_cancelled_match_that_is_listed_is_downloaded(night):
    n = night(3, ended_ago=20, cancelled={3})
    n.listed = lambda: [3, 2, 1]
    n.go(8)
    assert n.replays() == {1, 2, 3} and n.state() == "analysing", (n.replays(), n.lines)


def test_a_match_listed_74_s_after_its_end_still_comes(night):
    """The newest match comes late after a night of 25. The four oldest are too old from the first answer on: they get
    their note at once, and the page waits for the newest alone."""
    n = night(25, ended_ago=20)
    n.listed = lambda: range(25, 5, -1) if n.t >= n.ends[25] + 74 else range(24, 4, -1)
    n.go(8)
    assert n.lost() == "4" and n.state() == "fetching", (n.lost(), n.lines)
    assert [cell["state"] for cell in n.strip()["cells"]] == ["late"] + ["downloaded"] * 20 + ["none"] * 4
    n.go(-20 + 74 + 11)  # The checks come every 10 s then
    assert n.replays() == set(range(5, 26)) and n.state() == "analysing", (n.asks, n.lines)
    assert n.lost() == "4" and _unpublished(n.lines) == [], n.lines
    assert len([line for line in n.lines if "20-match history" in line]) == 1, n.lines


@pytest.mark.parametrize("ended_ago, last_ask", [(5, 115), (60, 60), (200, 3)])
def test_a_match_that_is_never_listed_is_checked_until_120_s_after_its_end(night, ended_ago, last_ask):
    """`last_ask`: the second after the exit at which the match is 120 s old, or the first answer when it is older. The
    list is full without the match and its oldest entry is newer than match 1, which alone is too old."""
    n = night(22, ended_ago=ended_ago)
    n.listed = lambda: range(21, 1, -1)
    n.go(last_ask + 2)
    assert last_ask <= n.asks[-1] <= last_ask + 1, n.asks
    assert n.state() == "analysing" and n.lost() == "1", (n.asks, n.lines)
    assert [line for line in n.lines if "older" in line] == ["replays: 1 match older than PsyNet's 20-match history"]
    assert _unpublished(n.lines) == [replay_fetch.NOT_PUBLISHED_LINE.format(1)]
    assert n.later_asks() >= 1, "the timed fetch looks for it, as the line says"


def test_a_replay_file_that_nothing_has_read_yet_is_not_counted_as_lost(night):
    """Matches 1 to 4 are too old for the list. The replay folder holds the file of match 1 and an empty one of
    match 2."""
    n = night(24, ended_ago=300)
    n.listed = lambda: range(24, 4, -1)
    (n.demos / f"{_guid(1)}.replay").write_bytes(b"replay")
    (n.demos / f"{_guid(2)}.replay").touch()
    n.go(8)
    assert n.lost() == "3" and n.state() == "analysing", (n.lost(), n.lines)


def test_a_list_of_fewer_than_20_matches_makes_no_replay_too_old(night):
    n = night(3, ended_ago=300)
    n.listed = lambda: [3, 2]
    n.go(8)
    assert len(n.asks) == 1 and n.state() == "analysing" and n.lost() is None, (n.asks, n.state(), n.lines)
    assert _unpublished(n.lines) == [replay_fetch.NOT_PUBLISHED_LINE.format(1)]


def test_the_page_names_the_last_check_of_a_late_match(night):
    n = night(3, ended_ago=5)
    n.listed = lambda: [2, 1]
    n.go(80)
    assert n.strip()["eta"] == brand.STRIP_NEXT_CHECK.format(n=10), n.asks
    n.go(100)  # The match is 120 s old at 115 s, before the next check of the schedule
    assert n.strip()["eta"] == brand.STRIP_LAST_CHECK, n.asks


def test_a_real_match_under_90_s_is_still_expected(night):
    """A match can end after a minute by a forfeit. The live client then stores its short mark, and it has a winner."""
    n = night(3, ended_ago=20)
    db.insert_live_event(n.con, _guid(3), n.at(-20).timestamp(), live.SHORT_EVENT, json.dumps({"length_s": 61}), "live")
    n.con.execute("UPDATE matches SET own_score = 0, opp_score = 0, started_at = ? WHERE match_guid = ?",
                  (_iso(n.at(-81)), _guid(3)))
    n.con.commit()
    n.listed = lambda: [3, 2, 1] if n.t >= 30 else [2, 1]
    n.go(8)
    assert n.state() == "fetching", n.lines
    n.go(40)
    assert n.replays() == {1, 2, 3} and n.state() == "analysing", (n.asks, n.lines)


def test_a_download_that_fails_keeps_its_twelve_tries_beside_replays_that_cannot_come(night):
    n = night(25, ended_ago=300, cancelled={24})
    n.listed = lambda: [m for m in range(25, 4, -1) if m != 24]
    n.refused = {25}
    n.go(230)
    assert len(n.asks) == 12, n.asks
    assert [round(at) for at in n.asks[1:]] == [15, 25, 35, 45, 55, 65, 75, 90, 120, 160, 200], n.asks
    assert n.state() == "analysing" and n.lost() == "4", (n.state(), n.lost())
    n.refused = set()
    assert n.later_asks() == 1 and 25 in n.replays(), "the timed fetch brings it"


@pytest.mark.parametrize("by", ["the next close", "Download now"])
def test_an_earlier_session_gets_its_note_before_its_owed_mark_goes(night, by):
    """December 19: the close fetch gave up, 20 newer matches followed, and the next good fetch dropped the mark of the
    six lost replays with no note."""
    n = night(20, ended_ago=300)
    n.listed = lambda: range(20, 0, -1)
    earlier = n.owed(first=101, count=6, days=5)
    if by == "Download now":
        n.con.execute("UPDATE rl_sessions SET state = 'ready', ended_at = ? WHERE id = ?", (_iso(n.at(0)), n.sid))
        n.con.commit()
        n.rl = False
        n.f.fetch_now()
    else:
        n.go(8)
    assert n.lost(earlier) == "6" and n.owed_marks() == [], (n.lost(earlier), n.owed_marks(), n.lines)
    assert n.lost() is None and len(n.asks) == 1, n.asks


@pytest.mark.parametrize("of", ["an earlier session", "the session that closes"])
def test_a_note_that_cannot_be_stored_comes_with_the_next_good_fetch(night, of):
    n = night(20 if of == "an earlier session" else 26, ended_ago=300)
    n.listed = lambda: range(20, 0, -1) if of == "an earlier session" else range(26, 6, -1)
    sid = n.owed(first=101, count=6, days=5) if of == "an earlier session" else n.sid
    n.con.execute("CREATE TRIGGER full BEFORE INSERT ON meta WHEN NEW.key LIKE 'history_gap:%' "
                  "BEGIN SELECT RAISE(ABORT, 'disk full'); END")
    n.go(8)
    assert n.state() == "analysing" and n.lost(sid) is None, (n.state(), n.lines)
    assert n.owed_marks() == [replay_fetch.FETCH_OWED_KEY.format(sid)], n.lines
    n.con.execute("DROP TRIGGER full")
    n.f.fetch_now()
    assert n.owed_marks() == [] and n.lost(sid) == "6", n.lines


# --- "One count, one line" (the owner's pick of December 24, 2026): the page of a finished session says once how many
# matches have no replay. The second line stays when it counts other matches, so that no loss is hidden ---

def test_a_long_night_says_its_lost_replays_once(night):
    n = night(72, ended_ago=75, cancelled={68})
    n.listed = lambda: [m for m in range(72, 51, -1) if m != 68]
    n.go(8)
    assert n.page_lines() == (True, None) and n.lost() == "51"


def test_an_earlier_session_that_the_list_no_longer_holds_says_its_lost_replays_once(night):
    n = night(20, ended_ago=300)
    n.listed = lambda: range(20, 0, -1)
    earlier = n.owed(first=101, count=6, days=5)
    n.by_hand(103)
    n.go(8)
    assert n.page_lines(earlier) == (True, None) and n.lost(earlier) == "5"


@pytest.mark.parametrize("by_hand, second_line", [((), "2 matches"), ((1,), "match 22")])
def test_the_second_line_stays_for_a_match_that_was_never_listed(night, by_hand, second_line):
    """Match 1 is too old for the list, and match 22 never comes to it. Once the 14-day mark ends and match 22 reads
    No replay, when match 1 comes by hand the stored count is one and one match has no replay, two different matches."""
    n = night(22, ended_ago=200)
    n.listed = lambda: range(21, 1, -1)
    n.go(8)
    n.go(14.1 * 86400, step=14.1 * 86400)
    for match in by_hand:
        n.by_hand(match)
    assert n.page_lines() == (True, brand.STRIP_NONE.format(match=second_line)) and n.lost() == "1"


def test_the_second_line_stays_for_a_match_of_another_account(night):
    """Matches 2 to 5 are too old for the list of the signed-in account, and match 1 was played on another one. The
    replay of match 2 comes by hand: the stored count is four and four matches have no replay, one of them match 1."""
    n = night(25, ended_ago=300)
    n.con.execute("UPDATE matches SET player_id = 'Epic:other' WHERE match_guid = ?", (_guid(1),))
    n.con.commit()
    n.listed = lambda: range(25, 5, -1)
    n.go(8)
    n.by_hand(2)
    assert n.page_lines() == (True, brand.STRIP_NONE.format(match="4 matches")) and n.lost() == "4"


def test_the_second_line_stays_in_an_earlier_session_with_two_accounts(night):
    """An earlier session holds no rows in the match history. Matches 101 to 103 are too old on the own account and
    come by hand after the close; matches 104 to 106 were played on another account and read No replay once the 14-day
    mark ends. Both counts are three, and the second line stays."""
    n = night(20, ended_ago=300)
    n.listed = lambda: range(20, 0, -1)
    earlier = n.owed(first=101, count=6, days=5)
    for match in (104, 105, 106):
        n.con.execute("UPDATE matches SET player_id = 'Epic:other' WHERE match_guid = ?", (_guid(match),))
    n.con.commit()
    n.go(8)
    n.go(11 * 86400, step=11 * 86400)
    for match in (101, 102, 103):
        n.by_hand(match)
    assert n.page_lines(earlier) == (True, brand.STRIP_NONE.format(match="3 matches")) and n.lost(earlier) == "3"


def test_a_night_with_too_old_casual_matches_says_its_lost_replays_once(night):
    """Matches 1 to 3 are Casual and 4 to 5 are Ranked, all five too old for the list: the stored count is five,
    the ranked list holds two of them, and the page shows only the one line."""
    n = night(25, ended_ago=300)
    n.listed = lambda: range(25, 5, -1)
    n.con.execute("UPDATE matches SET playlist = 2 WHERE match_guid IN (?, ?, ?)",
                  tuple(_guid(m) for m in (1, 2, 3)))
    n.con.commit()
    n.go(8)
    assert n.page_lines() == (True, None) and n.lost() == "5"


# ---------------------------------------------------------------- "Replay coming" exactly while a replay can come

def test_a_match_listed_after_a_quick_relaunch_says_replay_coming_until_it_is_read(night):
    """Its close fetch fails, Rocket League starts again and closes 40 s later, and that close gets a list without the
    match. That good answer dropped the mark: "No replay", and no fetch until the next Rocket League session."""
    n = night(3, ended_ago=5)
    n.listed, n.offline = (lambda: [2, 1]), True
    n.go(8)
    n.start_game()
    n.go(50)
    n.end_game()
    n.offline = False
    n.go(60)
    n.read(1, 2)
    assert n.replays() == {1, 2} and n.words() == {3: COMING}, (n.words(), n.lines)
    n.listed = lambda: [3, 2, 1]
    n.go(n.t + 3600, step=30.0)
    assert n.replays() == {1, 2, 3} and n.words() == {3: COMING}, "the replay is here and not read yet"
    n.read(3)
    n.go(n.t + 3600, step=30.0)
    assert n.words() == {} and n.owed_marks() == [], n.owed_marks()


@pytest.mark.parametrize("cut", ["before the first question", "during the first question", "after an answer without it"])
def test_a_session_that_rocket_league_cuts_short_keeps_its_replay_coming(night, cut):
    """Rocket League starts again before the close fetch has the last replay."""
    n = night(3, ended_ago=5)
    n.listed = lambda: [2, 1]
    if cut == "before the first question":  # The loop still saw it closed; the check before the sign-in sees it run
        n.f.rl_running = lambda: n.start_game() if n.f._closing else n.rl

    def starts_and_the_loop_sees_it():
        n.start_game()
        n.f.tick(n.t + 5)

    if cut == "during the first question":
        n.on_ask = starts_and_the_loop_sees_it
    n.go(8)
    asked = len(n.asks)
    assert asked == (0 if cut == "before the first question" else 1), n.asks
    n.on_ask = lambda: None
    n.start_game()
    n.go(1200, step=5.0)
    assert len(n.asks) == asked, "a sign-in would end the player's match"
    assert n.words()[3] == COMING, (n.state(), n.words(), n.lines)
    n.listed, n.f.rl_running = (lambda: [3, 2, 1]), (lambda: n.rl)
    n.end_game()
    n.go(n.t + 10)
    n.read(1, 2, 3)
    n.f.fetch_now()
    assert n.words() == {} and n.owed_marks() == [], (n.words(), n.owed_marks())


def test_a_session_of_another_account_keeps_its_mark_until_that_account_signs_in(night):
    n = night(20, ended_ago=300)
    n.listed = lambda: range(20, 0, -1)
    earlier = n.owed(first=101, count=3, days=2, account="Epic:other")
    n.go(8)
    assert n.words(earlier) == {m: COMING for m in (101, 102, 103)}, (n.words(earlier), n.lines)
    assert n.later_asks() == 0, "this sign-in cannot bring them, so none is made for them"
    n.account, n.listed, n.offline = "Epic:other", (lambda: [103, 102, 101]), True
    assert n.later_asks() >= 3, "the new sign-in can, and it has no answer yet"
    n.offline = False
    assert n.later_asks() >= 1 and n.replays() >= {101, 102, 103}, (n.replays(), n.lines)
    n.read(101, 102, 103)
    n.f.fetch_now()
    assert n.words(earlier) == {} and n.owed_marks() == [], n.owed_marks()


def test_the_list_of_one_account_never_judges_the_matches_of_another(night):
    """Another account signs in while the engine runs and its first fetch fails. The list still in hand is the first
    account's: by it, the other's matches were too old and lost."""
    n = night(20, ended_ago=300)
    n.listed = lambda: range(20, 0, -1)
    earlier = n.owed(first=101, count=3, days=2, account="Epic:other")
    n.go(8)
    n.account, n.offline = "Epic:other", True
    n.f.fetch_now()
    assert n.lost(earlier) is None and set(n.words(earlier).values()) == {COMING}, (n.lost(earlier), n.lines)


def test_a_lost_match_says_no_replay_beside_one_that_can_still_come(night):
    """A night of 25 whose newest match is not listed yet. Match 24 was cancelled and the first three are too old for
    the list. Twenty newer matches then push the newest off the list too."""
    n = night(25, ended_ago=5, cancelled={24})
    n.listed = lambda: range(23, 3, -1)
    n.go(130)
    assert [c["state"] for c in n.strip()["cells"]] == ["coming"] + ["downloaded"] * 20 + ["none"] * 3
    assert replay_fetch.owed_marks(n.con)[n.sid].guids == {_guid(25)}
    n.read(*range(4, 24))
    assert n.words() == {1: NONE, 2: NONE, 3: NONE, 25: COMING} and n.lost() == "3", (n.words(), n.lines)
    for m in range(26, 46):
        n.ends[m] = n.t + EVERY_S * (m - 25)
    n.t, n.listed = n.ends[45] + 200, lambda: range(45, 25, -1)
    n.f.fetch_now()
    assert n.words()[25] == NONE and n.lost() == "4" and n.owed_marks() == [], (n.words(), n.lost(), n.lines)


@pytest.mark.parametrize("last", ["not listed", "listed without a file"])
def test_the_timed_fetch_asks_until_3_hours_after_a_match_and_never_while_rocket_league_runs(night, last):
    """Each question is a sign-in, which can end a match that the same account plays on another device. Without a limit,
    one match that Epic never lists caused about 380 of them in 14 days. The row keeps its words for the next close."""
    n = night(3, ended_ago=300)
    n.listed, n.no_file = (lambda: [2, 1] if last == "not listed" else [3, 2, 1]), {3}
    n.go(8)
    assert 2 <= n.later_asks() <= 3 and n.asks[-1] < n.ends[3] + 3 * 3600, "every 45 to 60 minutes"
    n.read(1, 2)
    assert n.later_asks(hours=48, step=600.0) == 0 and n.words() == {3: COMING}, (n.asks, n.words())
    n.start_game()
    assert n.later_asks() == 0, "a sign-in would end the player's match"
    n.listed, n.no_file = (lambda: [3, 2, 1]), set()
    n.end_game()
    n.go(n.t + 10)
    n.read(3)
    assert n.replays() == {1, 2, 3} and n.later_asks() == 0, "nothing is left to fetch"


def test_the_timed_fetch_asks_past_3_hours_for_a_listed_replay_whose_download_failed(night):
    n = night(3, ended_ago=300)
    n.listed = lambda: [2, 1]
    n.go(3700, step=10.0)
    assert len(n.asks) == 2, "the close, and the one timed fetch that it left"
    n.listed, n.refused = (lambda: [3, 2, 1]), {3}
    n.go(3 * 3600, step=30.0)
    assert 1 <= n.later_asks(hours=2) <= 3 and 3 not in n.replays(), (n.asks, n.lines)
    n.refused = set()
    assert n.later_asks() == 1 and 3 in n.replays(), (n.asks, n.lines)


@pytest.mark.parametrize("row", ["a left match", "a casual match", "a session in error"])
def test_a_row_that_never_says_replay_coming_causes_no_more_sign_ins_than_the_close_left(night, row):
    n = night(3, ended_ago=300)
    n.listed = lambda: [2, 1]
    if row == "a left match":
        n.con.execute("UPDATE matches SET outcome = 'abandoned', end_reason = 'owner_left' WHERE match_guid = ?",
                      (_guid(3),))
    elif row == "a casual match":
        n.con.execute("UPDATE matches SET playlist = 2 WHERE match_guid = ?", (_guid(3),))
    n.go(8)
    n.read(1, 2)
    if row == "a session in error":
        n.con.execute("UPDATE rl_sessions SET state = 'error'")
    assert COMING not in n.words().values() and n.later_asks() == 1, (n.words(), n.asks)


def test_replay_coming_ends_after_14_days_while_no_timed_fetch_has_a_reason_to_ask(night):
    """Backpost runs on without a restart and no game closes."""
    n = night(3, ended_ago=300)
    n.listed = lambda: [2, 1]
    n.go(8)
    n.read(1, 2)
    n.go(13.9 * 86400, step=1200.0)
    asked = len(n.asks)
    assert n.words() == {3: COMING}, n.words()
    n.go(14.1 * 86400, step=1200.0)
    assert n.words() == {3: NONE} and n.owed_marks() == [] and len(n.asks) == asked, (n.words(), n.asks)


def test_a_session_whose_matches_cannot_be_judged_is_released_with_all_of_them_coming(night):
    """A table that the check needs cannot be read when the close gives up. The session is not held for it."""
    n = night(3, ended_ago=5)
    n.offline = True
    n.go(8)
    n.con.execute("ALTER TABLE live_events RENAME TO away")
    n.go(230)
    n.con.execute("ALTER TABLE away RENAME TO live_events")
    assert n.state() == "analysing" and n.words() == {m: COMING for m in (1, 2, 3)}, (n.state(), n.words(), n.lines)
