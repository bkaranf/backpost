"""The match strip of a closing session (backpost/session_strip.py): what each match, the count and the two lines say.

Source of every test: the owner's approved plan for the strip ("Count unique committed and linked successes against all
eligible matches, including failures", "Show the actual stage, not a guessed percentage", "match by stable identity",
"never shrink the total for a failure", "Support multiple simultaneous events, but never simulate activity", "opening
Session never starts a fetch") and its mock-up's words. The strip's sentences are pinned here and nowhere else."""
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backpost import brand, replay_progress, session_strip
from backpost.replay_progress import CHECK, CHECK_FAILED, SIGN_IN_FAILED, Tracker

OWNER = "Epic:me"
START = datetime(2026, 12, 18, 19, 20, tzinfo=timezone.utc)
SCORES = [(3, 2), (4, 3), (1, 3)]


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="seconds")


def _guid(i: int) -> str:
    return f"5E{i:030d}"


class Close:
    """A run of live matches (1, 2, ... oldest first) in a database of its own, moved as the engine moves it, with the
    engine's tracker on the same clock. `t` counts the seconds since Rocket League's exit."""

    def __init__(self, folder, scores, start=START, con=None, first=1):
        from backpost import db
        self.folder, self.t, self.start, self.first, self.cfg = folder, 0.0, start, first, None
        self.con = con or db.connect(folder / brand.DB_NAME)
        self.scores = dict(enumerate(scores, first))
        self.exit = self.ended(first + len(scores) - 1) + timedelta(minutes=1)
        self.sid = self.con.execute("INSERT INTO rl_sessions (started_at, ended_at, state) VALUES (?, NULL, 'playing')",
                                    (_iso(start),)).lastrowid
        for i, (own, opp) in self.scores.items():
            self.live(i, own, opp)
        self.con.commit()
        self.tracker = Tracker(wall=self.wall, clock=lambda: self.t)
        (folder / "demos").mkdir(exist_ok=True)

    def wall(self) -> float:
        return self.exit.timestamp() + self.t

    def ended(self, i) -> datetime:
        return self.start + timedelta(minutes=10 + 8 * (i - self.first))

    def live(self, i, own, opp, *, playlist=11, outcome=None, ended=None, **more):
        from backpost import db
        db.insert_match(self.con, _guid(i), _iso(ended or self.ended(i)), "2v2", playlist, own, opp, int(own > opp),
                        outcome or ("win" if own > opp else "loss"), "rules", **more)

    def listed(self, *numbers, playlist=11, start=None, **more):
        """The match history answered: PsyNet lists the matches (psynet.store_history writes them before any download)."""
        for i in numbers:
            row = {"match_key": _guid(i), "guid": _guid(i), "playlist": playlist, "entry": "{}", "first_seen": _iso(self.exit),
                   "started_at": _iso(start or self.ended(i) - timedelta(minutes=6)), "last_seen": _iso(self.exit), **more}
            self.con.execute(f"INSERT INTO psynet_matches ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
        self.con.commit()

    def row(self, state):
        self.con.execute("UPDATE rl_sessions SET state = ?, ended_at = ? WHERE id = ?", (state, _iso(self.exit), self.sid))
        self.con.commit()

    def follow(self, state="fetching"):
        """The engine saw the exit: the run's row moves and its replays are followed."""
        self.row(state)
        self.tracker.begin(self.sid, _iso(self.start), exit_ago=self.t)

    def die(self):
        """The engine's process ends: it writes nothing any more, and its last status stays on the disk."""
        assert self.tracker.flush(), "the status was not written within 5 s"
        left = {path: path.read_bytes() for path in replay_progress.folder().iterdir()}
        assert left, "the engine left no status"
        self.tracker.discard_all()
        for path, raw in left.items():
            path.write_bytes(raw)

    def path(self, i):
        return self.folder / "demos" / f"{_guid(i)}.replay"

    def file(self, *numbers):
        """The fetch wrote the replays and their rows."""
        for i in numbers:
            self.path(i).write_bytes(b"replay")
            self.con.execute("INSERT OR REPLACE INTO fetched_replays (guid, fetched_at, path) VALUES (?, ?, ?)",
                             (_guid(i), _iso(self.exit + timedelta(seconds=5)), str(self.path(i))))
        self.con.commit()

    def store(self, *numbers, linked=True, player=OWNER):
        """The reader stored the games (pipeline: the game, its replay's mark, its live match's link)."""
        from backpost import db
        from backpost.metrics import METRICS
        for i in numbers:
            own, opp = self.scores[i]
            path = self.path(i) if player == OWNER else self.path(i).with_suffix(f".{player[-2:]}.replay")
            game = {m: 1.0 for m in METRICS}
            game.update(path=str(path), player_id=player, playlist_id=11, team_size=2, duration_s=300.0,
                        played_at=f"{self.ended(i) + timedelta(seconds=4):%Y-%m-%d %H-%M-%S}", won=int(own > opp),
                        own_score=own, opp_score=opp, active_seconds=290.0, match_guid=_guid(i))
            gid = db.insert_game(self.con, game)
            db.mark_replay(self.con, path, "game", None, gid)
            if linked:
                db.link_match(self.con, _guid(i), gid, 11)
            self.con.commit()
            self.tracker.read_over(_guid(i))

    def link(self, *numbers):
        from backpost import db
        for i in numbers:
            game = self.con.execute("SELECT id FROM games WHERE match_guid = ?", (_guid(i),)).fetchone()[0]
            db.link_match(self.con, _guid(i), game, 11)
        self.con.commit()

    def skip(self, i):
        from backpost import db
        db.mark_replay(self.con, self.path(i), "skipped", "parse_error: cut", None)
        self.con.commit()
        self.tracker.read_over(_guid(i))

    def do(self, event, *numbers, **more):
        getattr(self.tracker, event)(*[_guid(i) for i in numbers], **more)

    def step(self, step, due=None, last=False):
        self.tracker.step([self.sid], step)
        self.tracker.next_check([self.sid], due, last=last)

    def strip(self):
        assert self.tracker.flush(), "the status was not written within 5 s"
        run = session_strip.run_of(self.con, self.sid)
        return session_strip.progress_of(self.con, run, session_strip.shown_state(run, lambda: False), self.cfg,
                                         follow=True, wall=self.wall(), clock=self.t)[1]

    def told(self) -> tuple[str, str, str, str]:
        """(the count, each match newest first, what happens now, the time)."""
        strip = self.strip()
        return (strip["count"], ", ".join(f"{c['n'] or '-'} {c['word']}" for c in strip["cells"]), strip["head"],
                strip["eta"])


@pytest.fixture
def close(tmp_path, monkeypatch):
    from backpost import epic
    monkeypatch.setattr(epic, "signed_in", lambda: True)  # Replay download is on
    monkeypatch.setattr(session_strip, "_paces", {})
    monkeypatch.setattr(session_strip, "STATUS_GAP_S", 0.0)  # The clock of a test stands still between two events
    made = []

    def make(scores=SCORES, **more):
        made.append(Close(tmp_path, scores, **more))
        return made[-1]

    yield make
    for each in made:
        each.tracker.discard_all()
    for con in {id(each.con): each.con for each in made}.values():
        con.close()


# ---------------------------------------------------------------- what the strip says

def test_an_ordinary_close_with_transfers_and_reads_that_overlap(close):
    c = close()
    none = ("0 of 3 replays read", "3 Replay coming, 2 Replay coming, 1 Replay coming")
    assert c.told() == (*none, "Waiting to download", ""), "Rocket League closed, the engine's row still 'playing'"
    c.follow()
    c.step(CHECK)
    assert c.told() == (*none, "Checking for replays", "")
    c.step(None)
    c.tracker.waiting([_guid(1), _guid(2), _guid(3)])
    assert c.told() == (*none, "Downloading your replays", "")
    c.do("transfer", 3)
    c.do("transfer", 2)
    assert c.told() == ("0 of 3 replays read", "3 Downloading, 2 Downloading, 1 Replay coming", "Downloading your replays", "")
    c.file(3)
    c.do("saved", 3)
    c.do("transfer", 1)
    c.do("reading", 3)
    assert c.told() == ("0 of 3 replays read", "3 Reading replay, 2 Downloading, 1 Downloading", "Downloading your replays", "")
    c.file(1, 2)
    c.do("saved", 1)
    c.do("saved", 2)
    c.do("reading", 2)
    assert c.told() == ("0 of 3 replays read", "3 Reading replay, 2 Reading replay, 1 Downloaded", "Rocket League closed", "")
    c.store(2)
    c.row("analysing")
    assert c.told() == ("1 of 3 replays read", "3 Reading replay, 2 Read, 1 Downloaded", "Rocket League closed", "")
    c.store(3)
    c.do("reading", 1)
    c.store(1)
    assert c.told() == ("3 of 3 replays read", "3 Read, 2 Read, 1 Read", "Rocket League closed", "")
    c.row("ready")
    assert c.strip() is None, "the finished session has no strip"


def test_a_cell_has_the_match_of_its_row(close):
    c = close()
    c.follow()
    c.file(2)
    c.store(2)
    game = c.con.execute("SELECT id FROM games").fetchone()[0]
    assert c.strip()["cells"] == [
        {"n": 3, "result": "Loss", "state": "coming", "word": "Replay coming", "score": "1-3", "game_id": None, "match_guid": _guid(3)},
        {"n": 2, "result": "Win", "state": "read", "word": "Read", "score": "4-3", "game_id": game, "match_guid": _guid(2)},
        {"n": 1, "result": "Win", "state": "coming", "word": "Replay coming", "score": "3-2", "game_id": None, "match_guid": _guid(1)}]


def test_a_sign_in_and_a_match_history_that_fail_say_so_and_when_the_next_try_is(close):
    c = close()
    c.follow()
    none = ("0 of 3 replays read", "3 Replay coming, 2 Replay coming, 1 Replay coming")
    c.step(SIGN_IN_FAILED, due=11.2)
    assert c.told() == (*none, "Sign-in failed", "Next try in 12 s")
    c.t += 11.0
    assert c.told() == (*none, "Sign-in failed", "Next try in 1 s")
    c.t += 0.2
    assert c.told() == (*none, "Sign-in failed", ""), "never a try in 0 s"
    c.step(CHECK)
    assert c.told() == (*none, "Trying to sign in again", "")
    c.step(CHECK_FAILED, due=10.0)
    assert c.told() == (*none, "Couldn't check for replays", "Next try in 10 s")


def test_a_match_the_history_does_not_list_yet_waits_for_the_next_real_check(close):
    c = close()
    c.follow()
    c.step(None)
    c.tracker.not_listed(c.sid, [_guid(2), _guid(3)])
    c.do("transfer", 1)
    assert c.told()[1:] == ("3 Not listed yet, 2 Not listed yet, 1 Downloading", "Downloading your replays", "")
    c.file(1)
    c.do("saved", 1)
    c.store(1)
    c.step(None, due=9.0)
    assert c.told() == ("1 of 3 replays read", "3 Not listed yet, 2 Not listed yet, 1 Read", "2 matches not listed yet", "Next check in 9 s")
    c.file(2)
    c.do("saved", 2)
    c.store(2)
    c.step(None, due=40.0, last=True)
    assert c.told() == ("2 of 3 replays read", "3 Not listed yet, 2 Read, 1 Read", "Match 3 not listed yet", "Last check")
    c.do("transfer", 3)
    c.step(None)
    assert c.told() == ("2 of 3 replays read", "3 Downloading, 2 Read, 1 Read", "Downloading match 3", "")


@pytest.mark.parametrize("event", ["not_listed", "transfer_failed"])
@pytest.mark.parametrize("match", [{"playlist": 0}, {"outcome": "abandoned"}], ids=["casual", "abandoned"])
def test_a_wait_for_a_match_that_is_not_on_the_strip_is_a_check_and_no_try(close, match, event):
    """The close fetch also waits for the replay of a casual match and of an abandoned one. Neither is in the strip, so
    no cell says why: the line must not speak of a try, which follows a failure."""
    c = close()
    c.live(4, 1, 0, ended=c.ended(3) + timedelta(seconds=30), **match)
    c.follow()
    c.file(1, 2, 3)
    c.store(1, 2, 3)
    c.tracker.not_listed(c.sid, [_guid(4)]) if event == "not_listed" else c.do(event, 4)
    c.step(None, due=14.0)
    assert c.told() == ("3 of 3 replays read", "3 Read, 2 Read, 1 Read", "Rocket League closed", "Next check in 14 s")


def test_a_missing_third_replay_leaves_two_of_three_and_a_late_one_makes_it_three(close):
    c = close()
    c.follow()
    c.tracker.not_listed(c.sid, [_guid(3)])
    c.file(1, 2)
    c.store(1, 2)
    c.tracker.fetch_over([c.sid])
    c.row("analysing")
    assert c.told() == ("2 of 3 replays read", "3 No replay, 2 Read, 1 Read", "No replay for match 3", "")
    from backpost.replay_fetch import FETCH_OWED_KEY
    c.con.execute("INSERT INTO meta (key, value) VALUES (?, '1')", (FETCH_OWED_KEY.format(c.sid),))
    assert c.told()[1] == "3 Replay coming, 2 Read, 1 Read", "a close fetch that gave up is still owed"
    c.file(3)
    assert c.told()[1] == "3 Downloaded, 2 Read, 1 Read"
    c.store(3)
    assert c.told()[:2] == ("3 of 3 replays read", "3 Read, 2 Read, 1 Read")


def test_a_download_that_fails_stays_in_the_total_and_waits_for_the_next_try(close):
    c = close()
    c.follow()
    c.file(1, 2)
    c.store(1, 2)
    c.do("transfer", 3)
    c.do("transfer_failed", 3)
    c.step(None, due=15.0)
    assert c.told() == ("2 of 3 replays read", "3 Replay coming, 2 Read, 1 Read", "Couldn't download match 3", "Next try in 15 s")


def test_a_replay_that_cannot_be_read_goes_through_every_real_step(close):
    c = close()
    c.follow("analysing")
    c.file(1, 2, 3)
    c.store(1, 2)
    told = []
    for event in ("reading", "read_failed", "reading", "copy_needed", "transfer", "saved", "reading", "read_failed", "reading"):
        c.do(event, 3)
        if event == "copy_needed":  # The file is set aside for one more download by the next fetch
            c.path(3).unlink()
            c.con.execute("DELETE FROM fetched_replays WHERE guid = ?", (_guid(3),))
            c.con.commit()
            c.row("fetching")
        if event == "saved":
            c.file(3)
        count, cells, head, eta = c.told()
        assert (count, cells[-14:], eta) == ("2 of 3 replays read", "2 Read, 1 Read", ""), event
        told.append((cells.split(",")[0], head))
    assert told == [("3 Reading replay", "Rocket League closed"), ("3 Downloaded", "Couldn't read match 3"),
                    ("3 Reading replay", "Reading match 3 again"), ("3 Replay coming", "Couldn't read match 3"),
                    ("3 Downloading", "Downloading match 3 again"), ("3 Downloaded", "Rocket League closed"),
                    ("3 Reading replay", "Reading the new copy"), ("3 Downloaded", "Couldn't read match 3"),
                    ("3 Reading replay", "Reading the new copy again")]
    c.skip(3)
    assert c.told() == ("2 of 3 replays read", "3 Skipped, 2 Read, 1 Read", "Rocket League closed", "")


# ---------------------------------------------------------------- the time

def test_the_usual_time_needs_five_clean_closes_and_an_undisturbed_one(close):
    c = close()
    c.follow()
    for _ in range(4):
        replay_progress.add_sample(3, 13.0)
    assert c.told()[3] == ""
    replay_progress.add_sample(3, 13.0)
    assert c.told()[3] == "Usually about 15 s"
    c.t = 13.0
    assert c.told()[3] == "", "this close already takes longer"
    c.t = 5.0
    c.do("read_failed", 2)
    assert c.told()[3] == "", "a second read makes the closes before no measure"


@pytest.mark.parametrize("trouble", [
    lambda c: (c.step(SIGN_IN_FAILED, due=2.0), c.step(CHECK), c.step(None)),
    lambda c: (c.step(CHECK_FAILED, due=2.0), c.step(CHECK), c.step(None)),
    lambda c: (c.do("transfer_failed", 1), c.do("transfer", 1), c.do("saved", 1)),
    lambda c: (c.do("reading", 1), c.do("read_failed", 1), c.do("reading", 1), c.do("read_over", 1)),
    lambda c: (c.tracker.not_listed(c.sid, [_guid(1)]), c.do("transfer", 1)),
    lambda c: c.tracker.drop_activity(),
    lambda c: c.tracker.retried(),
], ids=["sign-in", "history", "download", "read", "late", "account", "write"])
def test_a_close_that_had_trouble_says_no_time_again_but_a_real_checks(close, trouble):
    """The next try went well, so nothing on the strip tells of the trouble any more."""
    for _ in range(5):
        replay_progress.add_sample(3, 20.0)
    c = close()
    c.follow()
    assert c.told()[3] == "Usually about 20 s"
    trouble(c)
    c.t = 3.0
    assert c.told()[3] == ""
    c.step(None, due=9.0)
    assert c.told()[3] == "Next check in 9 s"


def test_without_the_engines_word_an_earlier_close_is_no_measure(close):
    """A missing status can hide a retry, or an engine that does not run. The engine's word comes from the exit on, before
    it moves the run's row."""
    for _ in range(5):
        replay_progress.add_sample(3, 20.0)
    c = close()
    assert c.told()[3] == ""
    c.tracker.begin(c.sid, _iso(c.start), exit_ago=0.0)
    assert c.told()[3] == "Usually about 20 s"
    c.row("fetching")
    assert c.told()[3] == "Usually about 20 s"
    c.tracker.end(c.sid)
    assert c.told()[3] == ""
    c.tracker.begin(c.sid, _iso(c.start))
    assert c.told()[3] == "", "this engine did not see the whole close"


@pytest.mark.parametrize("reads, told", [
    ((3.0, 6.0, 9.0), ["", "", "About 10 s left"]),
    ((4.0, 6.0, 8.0, 10.0, 12.0), ["", "", "About 5 s left", "About 5 s left", "A few seconds left"]),
    ((1.0, 2.0, 7.0), ["", "", ""]),
], ids=["steady", "short", "uneven"])
def test_the_time_left_comes_from_two_steady_reads_of_this_close(close, reads, told):
    """Reads end at the times `reads`, of six replays; the page asks twice a second. 3 s each with three left is 9 s."""
    c = close([(3, 2)] * 6)
    c.follow("analysing")
    c.file(*range(1, 7))
    c.do("reading", 6)
    lines, at = [], {t: n for n, t in enumerate(reads)}
    for half in range(int(reads[-1] * 2) + 1):
        c.t = half / 2
        if c.t in at:
            c.store(6 - at[c.t])
            c.do("reading", 5 - at[c.t])
            lines.append(c.told()[3])
        else:
            c.told()
    assert lines == told


def test_a_stall_or_a_page_that_was_away_takes_the_time_left_away(close):
    for _ in range(5):
        replay_progress.add_sample(6, 20.0)
    c = close([(3, 2)] * 6)
    c.follow("analysing")
    c.file(*range(1, 7))
    seen = {}
    for half in range(60):
        c.t = half / 2
        if c.t in (2.0, 4.0, 6.0):
            c.store(int(c.t) // 2)
        seen[c.t] = c.told()[3]
    assert {seen[t] for t in seen if t < 6.0} == {"Usually about 20 s"}
    assert {seen[t] for t in seen if 6.0 <= t <= 10.0} == {"About 5 s left"}, "a late read uses up no other read's time"
    assert {seen[t] for t in seen if t > 10.0} == {""}, "twice the usual time is a stall, and no earlier close measures it"
    c.t = 60.0
    c.store(4)
    assert c.told()[3] == "", "nobody watched when that read ended"


# ---------------------------------------------------------------- which matches count

def test_only_a_stored_game_of_this_session_counts_as_read(close):
    c = close()
    c.follow()
    c.do("saved", 1)
    c.do("reading", 1)
    c.do("read_over", 1)
    c.file(1)
    assert c.told()[:2] == ("0 of 3 replays read", "3 Replay coming, 2 Replay coming, 1 Downloaded"), "a finished decode is not a stored game"
    c.store(1)
    assert c.told()[:2] == ("1 of 3 replays read", "3 Replay coming, 2 Replay coming, 1 Read")
    c.con.execute("UPDATE games SET played_at = '2026-12-17 10-00-00'")
    assert c.told()[0] == "0 of 2 replays read", "a game of another day is not this session's"


def test_a_stored_game_and_its_live_match_are_one_match_before_they_are_joined(close, tmp_path):
    """The join is a write of its own that can fail with the game stored (pipeline._link_match)."""
    from backpost import app
    c = close()
    c.follow("analysing")
    c.file(1, 2, 3)
    c.store(1, 2, 3, linked=False)

    def matches():
        page = app.session_detail(c.con, c.sid, tmp_path / "reports", now=c.exit.astimezone())
        return page["matches"], len(page["cards"]), app.session_list(c.con)["sessions"][0]["matches"]

    assert c.told()[:2] == ("0 of 3 replays read", "3 Downloaded, 2 Downloaded, 1 Downloaded") and matches() == (3, 3, 3)
    c.link(2)
    assert c.told()[:2] == ("1 of 3 replays read", "3 Downloaded, 2 Read, 1 Downloaded") and matches() == (3, 3, 3)
    c.link(1, 3)
    assert c.told()[0] == "3 of 3 replays read" and matches() == (3, 3, 3)


@pytest.mark.parametrize("joined, read", [("Epic:me", 3), ("Epic:o2", 3), (None, 2), ("neither", 2)])
def test_a_match_that_is_stored_under_two_accounts_is_one_match(close, tmp_path, joined, read):
    """Its replay was read under each (backfill.game_key), and its live match can be joined to one game only."""
    from backpost import app
    c = close()
    c.follow("analysing")
    c.file(1, 2, 3)
    c.store(1, 2, 3)
    c.store(2, player="Epic:o2")
    ids = dict(c.con.execute("SELECT player_id, id FROM games WHERE match_guid = ? ORDER BY id", (_guid(2),)))
    c.con.execute("UPDATE matches SET game_id = ? WHERE match_guid = ?", (999 if joined == "neither" else ids.get(joined), _guid(2)))
    c.con.commit()
    word = "Read" if read == 3 else "Downloaded"
    assert c.told()[:2] == (f"{read} of 3 replays read", f"3 Read, 2 {word}, 1 Read")
    page = app.session_detail(c.con, c.sid, tmp_path / "reports", now=c.exit.astimezone())
    listed = app.session_list(c.con)["sessions"][0]
    assert [(a["matches"], a["wins"], a["losses"]) for a in (page, listed)] == [(3, 2, 1)] * 2
    # Each account keeps its row with its own stats and page; one of the two has the match's number, the other names it
    rows = {card["game_id"]: card["again"] for card in page["cards"]}
    kept = ids.get(joined, ids["Epic:o2"])
    other, = set(ids.values()) - {kept}
    assert len(rows) == 4 and {gid: again for gid, again in rows.items() if again is not None} == {other: kept}
    assert page["stats"]["fill"]["m"] == 4 and all(card["report_url"] for card in page["cards"])
    c.con.execute("INSERT INTO mmr (playlist, value, entered_at) VALUES (11, 1109, ?)", (_iso(c.exit),))
    page = app.session_detail(c.con, c.sid, tmp_path / "reports", now=c.exit.astimezone())
    assert [card["wl"] for card in page["mmr"]] == [["W", "W", "L"]], "one result per match"


@pytest.mark.parametrize("left", ["a game without its join", "a replay without a row"])
def test_the_finished_session_keeps_the_count_of_its_strip(close, tmp_path, left):
    """The game whose join failed has its row, its stats and its page. The replay that could not be read has no live match,
    so no row. Neither is a match less or a replay more when the strip goes."""
    from backpost import app
    c = close([(3, 2), (4, 3)])
    c.follow("analysing")
    c.file(1, 2)
    c.store(1)
    c.store(2, linked=left != "a game without its join")
    if left == "a replay without a row":
        c.file(5)
        c.skip(5)
    count = {"read": 1, "total": 2} if left == "a game without its join" else {"read": 2, "total": 3}
    for state, strip in (("analysing", count), ("ready", None), ("error", None)):
        c.row(state)
        page = app.session_detail(c.con, c.sid, tmp_path / "reports", now=c.exit.astimezone())
        assert page["replays"] == count and (page["strip"] and {k: page["strip"][k] for k in count}) == strip, state
        assert (page["matches"], page["wins"], [bool(card["report_url"]) for card in page["cards"]]) == (2, 2, [True, True]), state


@pytest.mark.parametrize("ask, total", [
    (lambda api, sid: api.session(sid), lambda page: (page["matches"], page["strip"]["total"])),
    (lambda api, sid: api.session_progress(sid), lambda small: (3, small["strip"]["total"])),
    (lambda api, _sid: api.sessions(), lambda runs: (runs["sessions"][0]["matches"], 3)),
], ids=["the page", "the strip alone", "the run list"])
def test_a_game_stored_in_the_middle_of_an_answer_loses_no_match(close, tmp_path, monkeypatch, ask, total):
    """The engine stores the game after the answer read the games and before it reads the live matches without one."""
    from backpost import app, focus
    c = close()
    c.follow()
    c.file(3)
    api = app.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    real, stored = focus._select_live, []

    def select_live(con, *args):
        if not stored:
            stored.append(3)
            c.store(3)
        return real(con, *args)

    monkeypatch.setattr(focus, "_select_live", select_live)
    assert total(ask(api, c.sid)) == (3, 3) and stored == [3]
    assert total(ask(api, c.sid)) == (3, 3)


def test_the_numbers_are_the_pages_row_numbers(close, tmp_path):
    """Only a counted match has a number: a lost match and a match of an untracked playlist have a row without one, and no
    replay to wait for."""
    from backpost import app
    c = close()
    between = [c.ended(1) + timedelta(minutes=2), c.ended(1) + timedelta(minutes=4), c.ended(2) + timedelta(minutes=2)]
    c.live(11, 0, 0, ended=between[0], outcome="abandoned", end_reason="game_exited")
    c.live(12, 2, 1, ended=between[1], playlist=99999)
    c.live(13, 1, 0, ended=between[2], outcome="abandoned")
    c.con.commit()
    c.follow()
    c.file(2)
    c.store(2)
    page = app.session_detail(c.con, c.sid, tmp_path / "reports", now=c.exit.astimezone())
    counted = [card for card in page["cards"] if card.get("counted", True)]
    assert (len(page["cards"]), len(counted)) == (5, 3), "the lost match and the untracked one have a card"
    assert [(cell["n"], cell["match_guid"]) for cell in page["strip"]["cells"]] == [(3, _guid(3)), (2, _guid(2)), (1, _guid(1))]
    assert [counted[cell["n"] - 1]["score"] for cell in page["strip"]["cells"]] == ["1-3", "4-3", "3-2"]


def test_a_replay_with_no_live_row_joins_once_and_stays(close):
    """A match played while no engine ran joins the total when the match history lists it. An abandoned one that is not
    listed joins with its replay, which becomes a game. Neither leaves the total again."""
    from backpost.replay_fetch import REFETCHED_KEY
    c = close()
    c.scores |= {4: (2, 0), 5: (0, 1)}
    c.exit = c.ended(5) + timedelta(minutes=1)
    c.live(4, 2, 0, outcome="abandoned")
    c.follow()
    assert c.told()[0] == "0 of 3 replays read"
    c.listed(5)
    assert c.told()[:2] == ("0 of 4 replays read", "- Replay coming, 3 Replay coming, 2 Replay coming, 1 Replay coming")
    c.file(4, 5)
    assert c.told()[:2] == ("0 of 5 replays read", "- Downloaded, - Downloaded, 3 Replay coming, 2 Replay coming, 1 Replay coming")
    c.path(5).unlink()
    c.con.execute("DELETE FROM fetched_replays WHERE guid = ?", (_guid(5),))
    c.con.execute("INSERT INTO meta (key, value) VALUES (?, '1')", (REFETCHED_KEY.format(_guid(5)),))
    c.do("copy_needed", 5)
    assert c.told()[:3] == ("0 of 5 replays read", "- Replay coming, - Downloaded, 3 Replay coming, 2 Replay coming, 1 Replay coming",
                            "Couldn't read 1 match"), "set aside for another copy"
    c.file(5)
    c.store(4, 5)
    assert c.told()[:2] == ("2 of 5 replays read", "5 Read, 4 Read, 3 Replay coming, 2 Replay coming, 1 Replay coming")


def test_the_total_of_a_session_without_live_stats_is_whole_before_the_first_download(close):
    """The engine started after the matches, so the match history alone knows them, an abandoned one too. The total says
    how many replays the close waits for, so it must not count up with the files."""
    c = close()
    c.con.execute("DELETE FROM matches")
    c.live(3, 1, 3, outcome="abandoned")
    c.follow()
    assert c.strip() is None, "no match is known yet"
    c.listed(1, 2, 3)
    c.listed(6, no_contest=1)
    c.listed(7, playlist=0)
    c.listed(8, start=c.exit + timedelta(hours=1))
    c.tracker.waiting([_guid(1), _guid(2), _guid(3)])
    c.do("transfer", 3)
    assert c.told()[:2] == ("0 of 3 replays read", "- Downloading, - Replay coming, - Replay coming")
    c.file(3)
    c.do("saved", 3)
    c.store(3)
    assert c.told()[:2] == ("1 of 3 replays read", "1 Read, - Replay coming, - Replay coming")
    c.file(1, 2)
    c.do("saved", 1)
    c.do("saved", 2)
    c.store(2, linked=False)
    assert c.told()[:2] == ("2 of 3 replays read", "2 Read, 1 Read, - Downloaded")


@pytest.mark.parametrize("again", [False, True], ids=["its first copy", "its second copy"])
def test_a_game_with_no_match_id_is_one_match_before_and_after_the_fetch_records_its_file(close, capsys, again):
    """The fetch records a file only once the downloads before it are over, and the reader does not wait for that. The
    header of the replay has no match id, so the file's name tells the match."""
    from backpost import watcher
    c = close()
    c.con.execute("DELETE FROM matches")
    c.follow()
    c.listed(1, 2, 3)
    if again:
        c.file(3)
        c.skip(3)
        assert watcher._set_aside_for_refetch(c.con, c.path(3))
        capsys.readouterr()
    c.path(3).write_bytes(b"replay")
    c.store(3, linked=False)
    c.con.execute("UPDATE games SET match_guid = NULL")
    c.con.commit()
    told = ("1 of 3 replays read", "1 Read, - Replay coming, - Replay coming")
    assert c.told()[:2] == told
    c.file(3)
    assert c.told()[:2] == told


def test_a_replay_with_no_readable_time_counts_in_the_close_that_brought_it_and_stays(close, monkeypatch, capsys):
    """Two replays with no live row and no start in the match history. The header of one cannot be read: it counts, also
    while the file is set aside for its second copy. The header of the other is of another day: it never counts."""
    from backpost import replay, watcher

    def load_info(path):
        if _guid(6) in str(path):
            return SimpleNamespace(date="2026-12-10 10-00-00")
        raise ValueError("cut")

    monkeypatch.setattr(replay, "load_info", load_info)
    c = close()
    c.follow()
    c.file(5, 6)
    rest = "3 Replay coming, 2 Replay coming, 1 Replay coming"
    assert c.told()[:2] == ("0 of 4 replays read", f"- Downloaded, {rest}")
    c.skip(5)
    c.skip(6)
    assert c.told()[:2] == ("0 of 4 replays read", f"- Skipped, {rest}")
    assert watcher._set_aside_for_refetch(c.con, c.path(5)) and watcher._set_aside_for_refetch(c.con, c.path(6))
    c.do("copy_needed", 5)
    c.do("copy_needed", 6)
    assert c.told()[:3] == ("0 of 4 replays read", f"- Replay coming, {rest}", "Couldn't read 1 match"), "set aside for another copy"
    c.file(5)
    assert c.told()[:2] == ("0 of 4 replays read", f"- Downloaded, {rest}")
    later = close([(5, 0)], start=c.exit + timedelta(hours=1), con=c.con, first=7)
    later.follow()
    assert later.told()[0] == "0 of 1 replay read", "what an earlier close brought is not this session's"
    capsys.readouterr()


@pytest.mark.parametrize("n", [1, 10, 12, 15, 23])
def test_every_match_of_a_long_session_has_its_cell(close, n):
    c = close([(3, 2)] * n)
    c.follow()
    c.tracker.waiting([_guid(i) for i in range(1, n + 1)])
    c.do("transfer", n)
    c.file(*range(1, n))
    c.store(*range(1, n))
    strip = c.strip()
    assert strip["count"] == ("0 of 1 replay read" if n == 1 else f"{n - 1} of {n} replays read")
    assert [cell["n"] for cell in strip["cells"]] == list(range(n, 0, -1))
    assert [cell["state"] for cell in strip["cells"]] == ["downloading"] + ["read"] * (n - 1)


def test_two_sessions_that_close_together_keep_their_own_matches(close):
    """Rocket League was closed, started and closed again before the first close ended, and one match was played on
    another account: that one is never listed, and it stays in the total."""
    one = close()
    two = close([(5, 0), (2, 6)], start=one.exit + timedelta(minutes=3), con=one.con, first=4)
    two.tracker = one.tracker
    two.t = one.t = 0.0
    one.tracker._wall = two.wall
    one.follow()
    two.follow()
    one.tracker.not_listed(one.sid, [_guid(1)], other_account=True)
    one.do("transfer", 2)
    one.do("transfer", 4)
    one.file(5)
    one.do("saved", 5)
    one.do("reading", 5)
    one.wall = two.wall
    assert one.told()[:2] == ("0 of 3 replays read", "3 Replay coming, 2 Downloading, 1 No replay")
    assert two.told()[:2] == ("0 of 2 replays read", "2 Reading replay, 1 Downloading")
    two.store(5)
    assert (one.told()[0], two.told()[0]) == ("0 of 3 replays read", "1 of 2 replays read")
    two.step(CHECK_FAILED, due=10.0)
    assert (one.told()[2:], two.told()[2:]) == (("Downloading your replays", ""), ("Downloading match 1", "Next try in 10 s")), "a check is its own session's"


# ---------------------------------------------------------------- without the engine's word

def test_a_restart_reads_the_truth_from_the_database_and_the_disk(close):
    c = close()
    c.follow()
    c.file(1, 2)
    c.store(1)
    c.do("transfer", 3)
    c.do("reading", 2)
    before = ("1 of 3 replays read", "3 Downloading, 2 Reading replay, 1 Read")
    assert c.told()[:2] == before
    c.die()
    assert c.told()[:2] == before, "the page cannot know yet"
    c.t = 61.0  # The last word expires
    after = ("1 of 3 replays read", "3 Replay coming, 2 Downloaded, 1 Read")
    assert c.told()[:2] == after
    c.t = 62.0
    c.tracker = Tracker(wall=c.wall, clock=lambda: c.t)  # The next engine
    c.tracker.discard_all()
    assert c.told()[:2] == after
    c.tracker.begin(c.sid, _iso(c.start))
    c.do("transfer", 3)
    assert c.told()[:2] == ("1 of 3 replays read", "3 Downloading, 2 Downloaded, 1 Read")
    c.file(3)
    c.do("saved", 3)
    c.store(2, 3)
    assert c.told()[0] == "3 of 3 replays read", "no match counts twice after the restart"


def test_with_replay_download_off_the_strip_shows_only_for_replays_that_are_here(close, monkeypatch):
    from backpost import epic
    c = close()
    c.follow()
    monkeypatch.setattr(epic, "signed_in", lambda: False)
    assert c.strip() is None, "nothing can come: the page keeps its plain line"
    c.file(1)
    assert c.told()[1] == "3 Replay coming, 2 Replay coming, 1 Downloaded", "no replay folder is known"
    c.cfg = SimpleNamespace(demos_dir=str(c.folder / "demos"), playlists=[11], data_dir=c.folder)
    c.path(2).write_bytes(b"saved in the game")
    for i in (1, 2):  # The replay folder tells whose an unread file is by its name or by when it was written
        os.utime(c.path(i), (c.ended(i).timestamp() + 5,) * 2)
    assert c.told()[1] == "3 No replay, 2 Replay coming, 1 Downloaded", "as the note of the match says"


def test_a_finished_session_names_the_matches_without_a_replay(close, tmp_path, monkeypatch):
    from backpost import app, epic
    c = close()
    c.live(9, 2, 1, ended=c.ended(1) + timedelta(minutes=2), playlist=99999)  # Not counted: the numbers go past it
    c.con.commit()

    def note():
        cfg = SimpleNamespace(demos_dir=str(tmp_path / "demos"), playlists=[11], data_dir=tmp_path)
        return app.session_detail(c.con, c.sid, tmp_path / "reports", cfg, now=c.exit.astimezone())["missing_note"]

    c.follow("ready")
    assert note() is None, "a session with no replay at all has its own words"
    c.file(2)
    c.store(2)
    assert note() == "No replay for 2 matches"
    c.file(1)
    c.store(1)
    assert note() == "No replay for match 3"
    c.store(2, player="Epic:o2")
    assert note() == "No replay for match 3", "the second account's row has no number in the list"
    c.row("fetching")
    with monkeypatch.context() as m:
        m.setattr(epic, "signed_in", lambda: False)
        assert note() is None, "not a word about the end while the session closes"
    c.file(3)
    c.store(3)
    c.row("ready")
    assert note() is None


# ---------------------------------------------------------------- the page's two questions

def test_the_short_poll_answers_the_reports_strip_and_starts_nothing(tmp_path, monkeypatch):
    from backpost import app, epic, opener, psynet, replay_fetch
    asked = []
    for module, name in ((epic, "session"), (psynet, "match_history"), (replay_fetch, "_get")):
        monkeypatch.setattr(module, name, lambda *_a, _name=name, **_k: asked.append(_name))
    monkeypatch.setattr(epic, "signed_in", lambda: True)
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda: False)
    monkeypatch.setattr(session_strip, "_paces", {})
    root = tmp_path / "data"
    root.mkdir()
    c = Close(root, SCORES)
    api = app.Api(SimpleNamespace(), root / "reports", root / "config.yaml")
    whole, small = api.session(c.sid, None, None, True), api.session_progress(c.sid)
    assert small == {"ok": True, "id": c.sid, "state": "closing", "strip": whole["strip"]} and whole["state"] == "closing"
    c.exit = datetime.now(timezone.utc).replace(microsecond=0)
    c.follow()
    c.do("transfer", 3)
    c.file(1)
    c.store(1)
    assert c.tracker.flush()
    monkeypatch.setattr(session_strip, "_status", None)
    whole, small = api.session(c.sid, None, None, True), api.session_progress(str(c.sid))
    assert [cell["state"] for cell in small["strip"]["cells"]] == ["downloading", "coming", "read"], small
    assert small["strip"] == whole["strip"] and (whole["progress"]["done"], whole["progress"]["total"]) == (1, 3)
    c.row("ready")
    assert api.session_progress(c.sid) == {"ok": True, "id": c.sid, "state": "ready", "strip": None}
    assert api.session_progress(c.sid + 1) == {"ok": False, "error": "Session not found."}
    assert api.session_progress("x") == {"ok": False, "error": "Unknown session."}
    assert asked == [], "the page's questions sign in, list or download nothing"
    c.tracker.discard_all()
    c.con.close()


def test_the_status_file_is_read_for_the_shown_page_alone_and_twice_a_second_at_most(tmp_path, monkeypatch):
    """The page asks both its questions eight times a second, with Home's between them."""
    from backpost import app, epic, opener
    monkeypatch.setattr(epic, "signed_in", lambda: True)
    monkeypatch.setattr(opener, "rl_up_or_unknown", lambda: False)
    monkeypatch.setattr(session_strip, "_status", None)
    monkeypatch.setattr(session_strip, "_paces", {})
    c = Close(tmp_path, SCORES)
    c.follow()
    assert c.tracker.flush()
    now, reads, real = [100.0], [], replay_progress.read_status
    monkeypatch.setattr(session_strip, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(replay_progress, "read_status", lambda *a, **k: (reads.append(now[0] - 100.0), real(*a, **k))[1])
    api = app.Api(SimpleNamespace(), tmp_path / "reports", tmp_path / "config.yaml")
    assert api.session(c.sid)["ok"] and reads == [], "Home shows no strip"
    for step in range(17):
        now[0] = 100.0 + step / 8
        assert all(answer["ok"] for answer in (api.session(c.sid), api.session_progress(c.sid), api.session(c.sid, None, None, True)))
    assert reads == [0.0, 0.5, 1.0, 1.5, 2.0]
    c.row("ready")
    now[0] += 5.0
    assert api.session_progress(c.sid)["ok"] and api.session(c.sid, None, None, True)["ok"] and len(reads) == 5, "a finished session has none"
    c.tracker.discard_all()
    c.con.close()


def test_two_closing_sessions_share_the_reads_of_the_status_file(close, monkeypatch):
    """The page goes from one closing session to the other and back within half a second. The one that was not read has the
    database's word, never the other's status."""
    one = close()
    two = close([(5, 0)], start=one.exit + timedelta(minutes=3), con=one.con, first=4)
    two.tracker, one.tracker._wall, one.wall = one.tracker, two.wall, two.wall
    one.follow()
    two.follow()
    one.step(SIGN_IN_FAILED, due=9.0)
    monkeypatch.setattr(session_strip, "STATUS_GAP_S", 0.5)
    monkeypatch.setattr(session_strip, "_status", None)
    reads, real = [], replay_progress.read_status
    monkeypatch.setattr(replay_progress, "read_status", lambda sid, *a, **k: (reads.append(sid), real(sid, *a, **k))[1])
    assert [c.told()[2:] for c in (one, two, one)] == [("Sign-in failed", "Next try in 9 s"), ("Waiting to download", ""),
                                                       ("Sign-in failed", "Next try in 9 s")]
    assert reads == [one.sid]
    two.t = one.t = 0.5
    two.step(CHECK_FAILED, due=10.0)
    assert two.told()[2:] == ("Couldn't check for replays", "Next try in 10 s") and reads == [one.sid, two.sid]


# ---------------------------------------------------------------- the engine's own events, from the exit to the end

@pytest.mark.parametrize("extra, kept", [(False, [9.0]), (True, None)], ids=["every match read", "one skipped"])
def test_a_close_leaves_its_duration_only_when_every_match_of_its_strip_was_read(close, extra, kept):
    """The skipped replay has no live row: it is in the strip's total, so the close did not read every match."""
    c = close([(3, 2)])
    c.follow("analysing")
    c.file(1)
    c.do("reading", 1)
    c.store(1)
    if extra:
        c.file(5)
        c.skip(5)
    assert c.told()[0] == ("1 of 2 replays read" if extra else "1 of 1 replay read")
    c.t = 9.0
    c.row("ready")
    session_strip.end_followed(c.con, c.sid, tracker=c.tracker)
    assert c.tracker.flush()
    times = replay_progress.times_path()
    assert (json.loads(times.read_text(encoding="utf-8"))["1-3"] if times.exists() else None) == kept


def test_the_real_downloader_and_reader_tell_every_step_of_a_hard_close(tmp_path, monkeypatch, capsys):
    """The real fetch loop, download pool and watch-loop reader over four matches, on a clock of their own: match 1 was
    played on another account, the first sign-in fails, two replays come at once, match 4 is listed late and its first
    read fails. The network, the files' content and the parser are fakes; every line comes from the engine's own
    events and the database."""
    from backpost import config, db, epic, opener, pipeline, psynet, replay_fetch, timeutil, watcher
    (tmp_path / "config.yaml").write_text(f"player_ids: [\"{OWNER}\"]\nplaylists: [11]\ndata_dir: '{tmp_path / 'data'}'\n"
                                          f"backup_dir: '{tmp_path / 'backup'}'\n", encoding="utf-8")
    cfg = config.load(tmp_path / "config.yaml")
    c = Close(tmp_path, [(3, 2), (4, 3), (1, 3), (2, 0)])
    c.con.execute("UPDATE matches SET player_id = 'Epic:o2' WHERE match_guid = ?", (_guid(1),))
    c.con.commit()
    began = c.wall()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromtimestamp(began + c.t, tz)

    monkeypatch.setattr(replay_fetch, "datetime", Clock)
    monkeypatch.setattr(timeutil, "now_iso", lambda: _iso(Clock.now(timezone.utc)))
    monkeypatch.setattr(replay_fetch, "CLOSING", set())
    monkeypatch.setattr(session_strip, "_paces", {})
    monkeypatch.setattr(session_strip, "STATUS_GAP_S", 0.0)
    monkeypatch.setattr(replay_progress, "TRACKER", c.tracker)
    monkeypatch.setattr(replay_progress, "READ_TURN_S", 5.0)  # A busy PC may need longer for one small write
    monkeypatch.setattr(epic, "signed_in", lambda: True)
    rl, told, listed = [True], [], [2, 3]
    monkeypatch.setattr(opener, "rl_running_strict", lambda: rl[0])

    def tell(what, parser=False):
        """What a page would read now, on a connection of its own as the app's process has. While the `parser` runs, no
        thread of the engine writes: the page has what was on the disk before."""
        assert parser or c.tracker.flush()
        con = db.connect_readonly(tmp_path / brand.DB_NAME)
        try:
            run = session_strip.run_of(con, c.sid)
            strip = session_strip.progress_of(con, run, session_strip.shown_state(run, lambda: rl[0]), cfg, follow=True,
                                              wall=c.wall(), clock=c.t)[1]
        finally:
            con.close()
        told.append((what, strip and (strip["count"][:6], " ".join(cell["state"] for cell in strip["cells"]), strip["head"], strip["eta"])))

    sign_ins = [ConnectionError("no route"), {"account_id": OWNER, "access_token": "t", "display_name": "Player"}]

    def session():
        answer = sign_ins.pop(0) if len(sign_ins) > 1 else sign_ins[0]
        if isinstance(answer, Exception):
            tell("sign-in 1")
            c.t += 6.0  # It fails after six seconds
            raise answer
        tell("sign-in")
        return answer

    both, noted = threading.Barrier(2), threading.Event()

    def get(url):
        if url.endswith(_guid(4)):
            tell("download 4")
        else:
            both.wait(10)  # Two transfers at one time
            noted.wait(10)  # What is not listed was noted before the transfers started
            if url.endswith(_guid(2)):
                tell("download 2 and 3")
            both.wait(10)
        return b"replay"

    def process_game(_cfg, con, path, *, defer_parse_error=False, **_k):
        number = int(path.stem[2:])
        tell(f"read {number}", parser=True)
        if number == 4 and defer_parse_error:
            return SimpleNamespace(reason="deferred:parse_error: cut", game_id=None)
        c.store(number)
        return SimpleNamespace(reason="", game_id=None)

    monkeypatch.setattr(epic, "session", session)
    monkeypatch.setattr(psynet, "match_history", lambda *_a, **_k: [
        {"guid": _guid(i), "replay_url": f"https://replays.invalid/{_guid(i)}", "start": c.ended(i).timestamp() - 300} for i in reversed(listed)])
    from helpers_watcher_replay_fetch import fake_download
    monkeypatch.setattr(replay_fetch, "_get", fake_download(get))
    monkeypatch.setattr(replay_fetch.ReplayFetcher, "_store_rank", lambda *_a, **_k: None)
    monkeypatch.setattr(pipeline, "process_game", process_game)
    fetcher = replay_fetch.ReplayFetcher(cfg, tmp_path / "demos", c.con, log=lambda _line: None, clock=lambda: c.t)
    fetcher.in_match, fetcher.rl_running, fetcher.rl_started = (lambda: False), (lambda: rl[0]), (lambda: c.start.timestamp())
    note = fetcher._note_not_listed
    monkeypatch.setattr(fetcher, "_note_not_listed", lambda *a: (note(*a), noted.set()))
    reader = watcher.Watcher(tmp_path / "demos", set())

    def go(seconds):
        for _ in range(seconds):
            c.t += 1.0
            fetcher.tick(c.t)

    def state():
        return c.con.execute("SELECT state FROM rl_sessions").fetchall()

    go(2)
    assert state() == [("playing",)] and told == []
    rl[0] = False
    go(2)
    tell("closed")
    go(4)
    tell("sign-in failed")
    go(12)
    tell("two here")
    for number in (3, 2):
        watcher._process_watched(cfg, c.con, c.path(number), reader)
    tell("two read")
    listed.append(4)
    go(12)
    assert state() == [("analysing",)]
    watcher._process_watched(cfg, c.con, c.path(4), reader)
    tell("4 not read")
    watcher._process_watched(cfg, c.con, c.path(4), reader)
    tell("4 read")
    waits = [(what, line and line[3]) for what, line in told if line and line[3]]
    assert [(what, line and line[:3]) for what, line in told] == [
        ("closed", ("0 of 4", "coming coming coming coming", "Waiting to download")),
        ("sign-in 1", ("0 of 4", "coming coming coming coming", "Checking for replays")),
        ("sign-in failed", ("0 of 4", "coming coming coming coming", "Sign-in failed")),
        ("sign-in", ("0 of 4", "coming coming coming coming", "Trying to sign in again")),
        ("download 2 and 3", ("0 of 4", "late downloading downloading none", "Downloading your replays")),
        ("two here", ("0 of 4", "late downloaded downloaded none", "Match 4 not listed yet")),
        ("read 3", ("0 of 4", "late reading downloaded none", "Match 4 not listed yet")),
        ("read 2", ("1 of 4", "late read reading none", "Match 4 not listed yet")),
        ("two read", ("2 of 4", "late read read none", "Match 4 not listed yet")),
        ("sign-in", ("2 of 4", "late read read none", "Match 4 not listed yet")),
        ("download 4", ("2 of 4", "downloading read read none", "Downloading match 4")),
        ("read 4", ("2 of 4", "reading read read none", "Rocket League closed")),
        ("4 not read", ("2 of 4", "downloaded read read none", "Couldn't read match 4")),
        ("read 4", ("2 of 4", "reading read read none", "Reading match 4 again")),
        ("4 read", ("3 of 4", "read read read none", "No replay for match 1"))]
    assert [what for what, _ in waits] == ["sign-in failed", "two here", "read 3", "read 2", "two read"], waits
    # The exit was seen at 3 s, the first retry is due 15 s later, and the failed try ended at 14 s
    assert waits[0][1] == "Next try in 4 s" and all(line.startswith("Next check in ") for _what, line in waits[1:]), waits
    session_strip.end_followed(c.con, c.sid, cfg)
    assert c.tracker.flush() and list(replay_progress.folder().iterdir()) == [], "the status goes with the close"
    assert not replay_progress.times_path().exists(), "a close with a failure leaves no duration"
    c.con.close()
    capsys.readouterr()
