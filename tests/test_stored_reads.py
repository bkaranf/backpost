"""The new read of the stored games after a parser change (backfill.StoredReads) inside the watch loop: a new replay
and the files found at the start come first, then the stored games from the newest match down, never while Rocket
League runs. The parser is a stand-in; the read of a real replay is tests/test_stored_reads_private.py."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import types

import pytest

from backpost import (backfill, brand, db, leaks, logutil, opener, playback, replay_progress, replay_stats, stat_list,
                      stats_store, watcher)
from backpost.metrics import METRICS
from conftest import stand_in_frames

OWNER = "Epic:me"
VERSION = "backpost-metrics 3; subtr-actor-py 9.9.9"
OLD = "2"  # what a build stored before the parser's version was part of it


class _Stop(Exception):
    pass


@pytest.fixture(autouse=True)
def _fresh_warnings():
    logutil.reset()
    yield
    logutil.reset()


def _store(con, folder, name, played_at, file=True):
    path = folder / name
    if file:
        path.write_bytes(b"x" * 10)
    row = {m: 1.0 for m in METRICS}
    row.update(path=str(path), player_id=OWNER, played_at=played_at, playlist_id=11, team_size=2, duration_s=300.0,
               won=1, own_score=1, opp_score=0, active_seconds=290.0)
    game_id = db.insert_game(con, row)
    db.mark_replay(con, path, "game", None, game_id)
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (backfill.METRICS_VERSION_KEY, OLD))
    con.commit()
    return game_id


@pytest.fixture
def parsed(monkeypatch):
    """A new version whose read gives every metric 2.0."""
    monkeypatch.setattr(stats_store, "replay_version", lambda: VERSION)
    monkeypatch.setattr(backfill, "compute_for", lambda frames, player: {m: 2.0 for m in METRICS})
    monkeypatch.setattr(leaks, "recompute", lambda con, benches: None)


@pytest.fixture
def reads(monkeypatch, parsed):
    """The names of the replays read again, in order."""
    names = []

    def load(path):
        names.append(path.name)
        return {}
    monkeypatch.setattr(backfill, "load_frames", load)
    stand_in_frames(monkeypatch)
    return names


def _version(con):
    return con.execute("SELECT value FROM meta WHERE key = ?", (backfill.METRICS_VERSION_KEY,)).fetchone()[0]


# --- the result of a match with no replay file ---
@pytest.mark.parametrize("live, won", [((1, 3, 0, "loss"), 1), ((None, None, 0, "loss"), 1), ((3, 1, 0, "loss"), 0)],
                         ids=["another-score", "no-score", "same-score"])
def test_a_match_with_no_replay_takes_a_live_result_only_with_its_score(tmp_path, reads, live, won):
    """Owner ruling of 2026-12-24: the live result counts only when its score is the same. A stored win 3-1 stays when
    the live row holds an earlier moment of the match."""
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        game_id = _store(con, tmp_path, "gone.replay", "2026-10-01 20-00-00", file=False)
        con.execute("UPDATE games SET own_score = 3, opp_score = 1, match_guid = 'AB12'")
        con.execute("INSERT INTO matches (match_guid, game_id, ended_at, own_score, opp_score, won, outcome) "
                    "VALUES ('AB12', ?, '2026-10-01T20:06:00+00:00', ?, ?, ?, ?)", (game_id, *live))
        con.commit()
        backfill.recompute_metrics(con, {})
        assert reads == [], "no replay is there to read"
        assert con.execute("SELECT won, own_score, opp_score FROM games").fetchall() == [(won, 3, 1)]
        assert _version(con) == VERSION, "the one new read is done"
    finally:
        con.close()


# --- the engine run ---------------------------------------------------------------------------------------------------
def test_new_replays_come_before_the_stored_games_after_an_update(tmp_path, monkeypatch, support, reads):
    """The first engine run after a parser change, with one replay that arrived while the app was closed and one that
    arrives as it runs: both are processed before the first stored game is read again, and every stored game is read
    in the same run."""
    folder = tmp_path / "demos"
    folder.mkdir()
    con = db.connect(tmp_path / brand.DB_NAME)
    for i in range(3):
        _store(con, folder, f"stored{i}.replay", f"2026-10-0{i + 1} 20-00-00")
    con.close()
    (folder / "while-closed.replay").write_bytes(b"x" * 10)
    order = []

    def setup(mp, events):
        mp.setattr(backfill, "StoredReads", real)
        load = backfill.load_frames

        def loud(path):
            events.append(("read", path.name))
            return load(path)
        mp.setattr(backfill, "load_frames", loud)
        order.append(events)

    def growth(n, f):
        if n == 1:
            (f / "just-played.replay").write_bytes(b"x" * 10)
    real = backfill.StoredReads
    events = support._run_watch(tmp_path, monkeypatch, folder, growth, setup)
    names = [e[1] for e in events if e[0] in ("process", "read")]
    assert sorted(names[:2]) == ["just-played.replay", "while-closed.replay"], events
    assert names[2:] == ["stored2.replay", "stored1.replay", "stored0.replay"], events
    con = db.connect(tmp_path / brand.DB_NAME)
    try:
        assert _version(con) == VERSION
        assert {v for v, in con.execute("SELECT bcpm FROM games")} == {2.0}
    finally:
        con.close()


def _loop(monkeypatch, con, *, turns, rl_up=lambda: False, pending=None, stored=None, step=2.0, arrive=(),
          at_start=False, process=None, read_s=0.0, late=None):
    """The watch loop on a stand-in watcher whose clock moves only while it sleeps, `read_s` for each step of the stored
    reads and 5 s for each file of `arrive`, all ready on the first turn (`at_start`: they were there when the engine
    started). The file `late` arrives during the first step and settles for 3 s, as the real watcher asks. Returns what
    the loop did, in order: 'poll', 'step', the name of a processed file, the seconds of a sleep."""
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.delenv("BACKPOST_REPLICA", raising=False)
    monkeypatch.setattr(watcher, "advance_sessions", lambda *a, **k: None)
    monkeypatch.setattr(watcher, "_journal_day", lambda *a, **k: None)
    now, did = [100.0], []
    stored = backfill.StoredReads(con, {}) if stored is None else stored
    read = stored.step

    def timed():
        did.append("step")
        now[0] += read_s
        read()
    monkeypatch.setattr(stored, "step", timed)

    def poll_once(ts):
        did.append("poll")
        if did.count("poll") > turns:
            raise _Stop()
        if late is not None and "step" in did and late.name not in did:
            if ts - fake.pending.setdefault(str(late), (1, 1, ts))[2] >= 3.0:
                fake.pending.clear()
                return [late]
        return list(arrive) if did.count("poll") == 1 else []

    def processed(cfg, con, path, *a, **k):
        did.append(path.name)
        if process is not None:
            process(path)
        now[0] += 5.0
    monkeypatch.setattr(watcher, "_process_safely", processed)
    monkeypatch.setattr(watcher, "_process_watched", processed)

    def sleep(seconds):
        did.append(seconds)
        now[0] += step
    fake = types.SimpleNamespace(
        poll_once=poll_once, notice=None, last_arrival=None, known=set(), pending=dict(pending or {}),
        fetcher=types.SimpleNamespace(closing=lambda: False, exiting_session_id=lambda: None),
        has_failed=lambda p: False, newest_of=lambda paths: set(), still_stable=lambda p: True)
    idle = watcher.IdleCheckpoint(rl_up=lambda fresh=False: True, clock=lambda: now[0])
    with pytest.raises(_Stop):
        watcher._loop(types.SimpleNamespace(), con, None, fake, 2.0, None, set(),
                      {str(p) for p in arrive} if at_start else set(), idle=idle, clock=lambda: now[0], sleep=sleep,
                      rl_up=rl_up, stored=stored)
    return did[:-1]


@pytest.fixture
def con(tmp_path):
    c = db.connect(tmp_path / brand.DB_NAME)
    yield c
    c.close()


@pytest.mark.parametrize("at_start", [True, False], ids=["found-at-start", "just-arrived"])
def test_a_stored_game_waits_until_every_new_file_is_processed(tmp_path, monkeypatch, con, reads, at_start):
    """Three new files, each longer than the loop's share of a turn. Found at the start: one a turn, and no stored game
    between them. Just arrived: all in one turn. The loop looks for a newer file after the last of them, then it reads
    the stored game."""
    _store(con, tmp_path, "stored.replay", "2026-10-01 20-00-00")
    new = [tmp_path / f"new{i}.replay" for i in range(3)]
    for path in new:
        path.write_bytes(b"x")
    did = _loop(monkeypatch, con, turns=4, arrive=new, at_start=at_start)
    first, second, third = sorted((p.name for p in new), key=did.index)
    assert did[:did.index("step") + 1] == (
        ["poll", first, 2.0, "poll", second, 2.0, "poll", third, 2.0, "poll", "step"] if at_start
        else ["poll", first, second, third, 2.0, "poll", "step"]), did


def test_a_replay_that_arrives_during_a_stored_read_comes_before_the_next_one(tmp_path, monkeypatch, con, reads):
    """Short reads, several of which fit between two sleeps. The loop looks at the folder right after the read, sees the
    new file, lets it settle and processes it; the other stored games follow."""
    for i in range(3):
        _store(con, tmp_path, f"g{i}.replay", f"2026-10-0{i + 1} 20-00-00")
    late = tmp_path / "late.replay"
    did = _loop(monkeypatch, con, turns=7, read_s=0.5, late=late, process=lambda p: reads.append(p.name))
    assert did[:4] == ["poll", "step", "poll", 2.0], did
    assert reads == ["g2.replay", "late.replay", "g1.replay", "g0.replay"], did


def test_the_loop_looks_at_the_folder_between_two_stored_reads_and_sleeps_after_its_share(tmp_path, monkeypatch, con,
                                                                                          reads):
    """0.9 s a read: three reads take the share of 2 s, then the loop sleeps as on any other turn."""
    for i in range(4):
        _store(con, tmp_path, f"g{i}.replay", f"2026-10-0{i + 1} 20-00-00")
    did = _loop(monkeypatch, con, turns=5, read_s=0.9)
    assert did == ["poll", "step"] * 3 + ["poll", 2.0, "poll", "step"], did


@pytest.mark.parametrize("state", [True, None], ids=["running", "unknown"])
def test_no_stored_game_is_read_while_rocket_league_runs(tmp_path, monkeypatch, con, reads, state):
    """Running or unknown: no read, for any number of turns. The first turn after the game closed reads them."""
    for i in range(2):
        _store(con, tmp_path, f"g{i}.replay", f"2026-10-0{i + 1} 20-00-00")
    _loop(monkeypatch, con, turns=20, rl_up=lambda: state)
    assert reads == [] and _version(con) == OLD
    _loop(monkeypatch, con, turns=3)
    assert reads == ["g1.replay", "g0.replay"] and _version(con) == VERSION


def test_a_new_file_that_never_settles_does_not_stop_the_stored_reads_for_good(tmp_path, monkeypatch, con, reads):
    """A replay that waits to settle holds the stored games back; one that stays empty or locked does so only for
    SETTLING_S after its last change."""
    _store(con, tmp_path, "g.replay", "2026-10-01 20-00-00")
    stuck = {str(tmp_path / "empty.replay"): (0, 1, 100.0)}  # seen as the loop starts, never changed since
    turns = int(watcher.SETTLING_S / 2.0)  # 2 s a turn
    _loop(monkeypatch, con, turns=turns, pending=stuck)
    assert reads == []
    _loop(monkeypatch, con, turns=turns + 1, pending=stuck)
    assert reads == ["g.replay"]


@pytest.mark.parametrize("read, usual", [
    ("the replay of the close", 20.0), ("a stored game", None), ("a stored game as the close begins", None),
    ("a stored game as the close ends", None), ("a file from before the start", None)])
def test_a_close_beside_another_read_is_no_sample_of_the_usual_time(tmp_path, monkeypatch, con, read, usual):
    """The owner's approved plan for the match strip: the usual time comes from comparable closes. A stored game or an
    old file takes the reader's time from the close. Four samples are there; the fifth one gives the usual time."""
    t = [0.0]
    tracker = replay_progress.Tracker(clock=lambda: t[0])
    monkeypatch.setattr(replay_progress, "TRACKER", tracker)
    for _ in range(4):
        replay_progress.add_sample(1, 20.0)

    def begin():
        tracker.begin(1, "2026-10-04 20:00:00", exit_ago=0.0)

    def end():
        t[0] = 20.0
        tracker.end(1, read=1, total=1)

    def step():
        stored.waiting = False
        if "begins" in read:
            begin()
            assert tracker.flush()
            clean.append(replay_progress.read_status(1, "2026-10-04 20:00:00").clean)
        if "ends" in read:
            end()
    clean = []
    stored = types.SimpleNamespace(waiting="stored" in read, step=step)
    new = tmp_path / "new.replay"
    new.write_bytes(b"x")
    try:
        if "begins" not in read:
            begin()
        did = _loop(monkeypatch, con, turns=2, stored=stored, arrive=[] if "stored" in read else [new],
                    at_start="before" in read)
        assert ("step" if "stored" in read else new.name) in did, did
        if "ends" not in read:
            end()
        assert tracker.flush()
        assert replay_progress.typical_s(1) == usual
        assert clean == ([False] if "begins" in read else []), "the usual time shows beside the other read"
    finally:
        tracker.discard_all()


def test_the_loop_keeps_its_short_sleep_until_every_stored_game_is_read(monkeypatch, con):
    """Rocket League closed and nothing new: the idle sleep starts only when no stored game waits."""
    stored = types.SimpleNamespace(waiting=True, left=3)

    def step():
        stored.left -= 1
        stored.waiting = stored.left > 0
    stored.step = step
    did = _loop(monkeypatch, con, turns=7, stored=stored, read_s=5.0)
    assert [x for x in did if isinstance(x, float)] == [2.0, 2.0, watcher.IDLE_POLL_S, watcher.IDLE_POLL_S], did


def test_a_database_fault_pauses_the_stored_reads_and_the_loop_goes_on(tmp_path, monkeypatch, con, reads, capsys):
    """A locked database: one warning line, the game keeps its numbers, no second try for STORED_RETRY_S, then the same
    game is read."""
    _store(con, tmp_path, "g.replay", "2026-10-01 20-00-00")
    con.execute("PRAGMA busy_timeout = 0")
    other = sqlite3.connect(tmp_path / brand.DB_NAME)
    stored = backfill.StoredReads(con, {})
    turns = int(watcher.STORED_RETRY_S / 2.0)
    try:
        other.execute("BEGIN IMMEDIATE")
        _loop(monkeypatch, con, turns=turns, stored=stored)
    finally:
        other.close()
    lines = [x for x in capsys.readouterr().out.splitlines() if x.startswith("watcher: warning stored games")]
    assert reads == ["g.replay"] and len(lines) == 1 and "database is locked" in lines[0], (reads, lines)
    assert con.execute("SELECT bcpm FROM games").fetchone() == (1.0,) and _version(con) == OLD
    _loop(monkeypatch, con, turns=2, stored=stored)
    assert reads == ["g.replay", "g.replay"]
    assert con.execute("SELECT bcpm FROM games").fetchone() == (2.0,) and _version(con) == VERSION


# --- the order and the end ----------------------------------------------------------------------------------------------
def test_the_newest_match_is_read_first_whatever_order_the_games_were_stored_in(tmp_path, con, reads):
    """An import stores old matches after new ones, so the ids do not follow the dates. A game whose replay is gone
    keeps its numbers, a game without a stamp comes last, and the run ends with the version stored."""
    _store(con, tmp_path, "new.replay", "2026-12-01 20-00-00")
    _store(con, tmp_path, "gone.replay", "2026-11-15 20-00-00", file=False)
    _store(con, tmp_path, "old.replay", "2026-10-01 20-00-00")
    _store(con, tmp_path, "undated.replay", None)
    _store(con, tmp_path, "middle.replay", "2026-11-01 20-00-00")
    assert backfill.recompute_metrics(con, {}) == 4
    assert reads == ["new.replay", "middle.replay", "old.replay", "undated.replay"]
    kept = dict(con.execute("SELECT id, bcpm FROM games"))
    assert kept == {1: 2.0, 2: 1.0, 3: 2.0, 4: 2.0, 5: 2.0}
    assert _version(con) == VERSION and not backfill.StoredReads(con, {}).waiting


def test_a_start_goes_on_after_the_last_game_of_the_run_before_it(tmp_path, con, reads):
    """Two games read, then the app closes: the next start reads only the third. Progress of another version (the
    older build's form too) counts for nothing."""
    for i in range(3):
        _store(con, tmp_path, f"g{i}.replay", f"2026-10-0{i + 1} 20-00-00")
    con.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (backfill.METRICS_PROGRESS_KEY, json.dumps([OLD, 3])))
    con.commit()
    first = backfill.StoredReads(con, {})
    first.step()
    first.step()
    second = backfill.StoredReads(con, {})
    while second.waiting:
        second.step()
    assert reads == ["g2.replay", "g1.replay", "g0.replay"]
    assert con.execute("SELECT 1 FROM meta WHERE key = ?", (backfill.METRICS_PROGRESS_KEY,)).fetchone() is None


def test_a_match_stored_after_the_first_start_is_never_read_again(tmp_path, monkeypatch, con, reads):
    """The start after an update stores the match just played and an import of an old one before its first stored read,
    then the app closes. Only the two matches from before the update are read, in this run and in the next one."""
    for i in range(2):
        _store(con, tmp_path, f"g{i}.replay", f"2026-10-0{i + 1} 20-00-00")
    dates = {"played.replay": "2026-12-01 20-00-00", "import.replay": "2026-09-01 20-00-00"}
    _loop(monkeypatch, con, turns=2, arrive=[tmp_path / n for n in dates],
          process=lambda p: _store(con, tmp_path, p.name, dates[p.name]))
    assert reads == ["g1.replay"]
    rest = backfill.StoredReads(con, {})
    while rest.waiting:
        rest.step()
    assert reads == ["g1.replay", "g0.replay"] and _version(con) == VERSION
    assert dict(con.execute("SELECT id, bcpm FROM games")) == {1: 2.0, 2: 2.0, 3: 1.0, 4: 1.0}


def test_the_first_import_into_an_empty_database_is_read_once(tmp_path, monkeypatch, con, reads):
    """A new install: no match is stored at the start, so the imported ones are never read again, a restart before the
    run ends included."""
    new = tmp_path / "import.replay"
    _loop(monkeypatch, con, turns=1, arrive=[new], at_start=True,
          process=lambda p: _store(con, tmp_path, p.name, "2026-09-01 20-00-00"))
    _loop(monkeypatch, con, turns=2)
    assert reads == [] and _version(con) == VERSION


def test_many_games_without_a_replay_file_do_not_hold_the_loop(tmp_path, con, reads):
    """One step passes over a limited number of missing files and returns, so the loop looks for a new replay between.
    The games are put in order once, not again for each missing file."""
    _store(con, tmp_path, "g.replay", "2026-01-01 20-00-00")
    for i in range(2 * backfill.MISSING_PER_STEP + 5):
        _store(con, tmp_path, f"gone{i}.replay", "2026-10-01 20-00-00", file=False)
    sorts = []
    con.set_trace_callback(lambda sql: sorts.append(sql) if "ORDER BY" in sql else None)
    stored = backfill.StoredReads(con, {})
    steps = 0
    while not reads:
        stored.step()
        steps += 1
    con.set_trace_callback(None)
    assert steps == 3 and len(sorts) == 1, (steps, sorts)


CONTENT_KEY = "sha256:" + hashlib.sha256(b"x" * 10).hexdigest() + f"|{OWNER}"


def _frames(monkeypatch, header):
    """A parser that gives `header` and three seconds of play of the owner."""
    body = {"Data": {"rigid_body": {"linear_velocity": {"x": 0.0, "y": 0.0, "z": 0.0}}}}
    frames = {"meta": {"all_headers": list(header.items())}, "frame_data": {
        "metadata_frames": [{"time": float(i), "seconds_remaining": 100 - i, "replicated_game_state_name": 1}
                            for i in range(4)],
        "ball_data": {"frames": [body] * 4}, "players": [[{"Epic": "me"}, {"frames": [body] * 4}]]}}
    monkeypatch.setattr(backfill, "load_frames", lambda path: frames)


@pytest.mark.parametrize("stored, header, kept", [
    ({"match_guid": "A" * 32}, {"MatchGUID": "B" * 32}, True),
    ({"match_guid": "A" * 32}, {"MatchGUID": "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", "Date": "2026-10-01 14-00-00"},
     False),  # the copy of another player of the match, whose clock is in another time zone
    ({}, {"Date": "2026-10-02 20-00-00"}, True),  # a match from before the parser gave a MatchGUID
    ({}, {"MatchGUID": "B" * 32, "Date": "2026-10-01 20-00-00"}, False),
    ({}, {}, True),
    ({"game_key": CONTENT_KEY}, {}, False),
    ({"game_key": "sha256:" + "0" * 64 + f"|{OWNER}"}, {}, True),
], ids=["other-guid", "same-guid", "other-date", "same-date", "no-evidence", "same-content", "other-content"])
def test_a_file_not_shown_to_hold_the_match_replaces_nothing(tmp_path, monkeypatch, con, parsed, capsys, stored, header,
                                                             kept):
    game_id = _store(con, tmp_path, "g.replay", "2026-10-01 20-00-00")
    con.execute("UPDATE games SET match_guid = ?, game_key = ? WHERE id = ?",
                (stored.get("match_guid"), stored.get("game_key"), game_id))
    con.commit()
    _frames(monkeypatch, header)
    assert backfill.recompute_metrics(con, {}) == (0 if kept else 1)
    assert con.execute("SELECT bcpm FROM games").fetchone() == ((1.0,) if kept else (2.0,)) and _version(con) == VERSION
    assert (f"g.replay: ParseError: {backfill.NOT_THE_MATCH}" in capsys.readouterr().out) is kept


@pytest.mark.parametrize("date, kept", [("2026-10-02 20-00-00", True), ("", True), ("2026-10-01 20-00-00", False)],
                         ids=["other-date", "no-date", "same-date"])
def test_an_old_match_never_takes_the_identity_of_another_file_at_the_start(tmp_path, monkeypatch, con, parsed, date,
                                                                            kept):
    """The start gives a match without a MatchGUID the one of its file before the stored games are read: another match
    in that file would then look like the stored one, in this start and in every later one."""
    _store(con, tmp_path, "g.replay", "2026-10-01 20-00-00")
    guid = "B" * 32
    monkeypatch.setattr(backfill, "load_info", lambda path: types.SimpleNamespace(match_guid=guid, date=date))
    _frames(monkeypatch, {"MatchGUID": guid, "Date": date})
    for _start in range(2):  # the order of watcher.watch
        stored = backfill.StoredReads(con, {})
        backfill.backfill_game_keys(con)
        while stored.waiting:
            stored.step()
    assert con.execute("SELECT bcpm, match_guid, game_key FROM games").fetchone() == (
        (1.0, None, None) if kept else (2.0, guid, f"guid:{guid}|{OWNER}"))


def test_a_new_parser_alone_asks_for_the_new_read(con, monkeypatch):
    """The stored version names the parser, so the next parser update reads every match again with no other change."""
    monkeypatch.setattr(leaks, "recompute", lambda con, benches: None)
    monkeypatch.setattr(stats_store, "replay_version", lambda: "backpost-metrics 2; subtr-actor-py 3.2.0")
    assert backfill.recompute_metrics(con, {}) == 0 and not backfill.StoredReads(con, {}).waiting
    monkeypatch.setattr(stats_store, "replay_version", lambda: "backpost-metrics 2; subtr-actor-py 3.3.0")
    assert backfill.StoredReads(con, {}).waiting


# --- the loaded modules -------------------------------------------------------------------------------------------------
def test_the_loaded_stat_modules_cover_every_shown_parser_stat():
    """A shown stat of a module the read leaves out would vanish from every page."""
    read = {part.split(".")[0] for form in stat_list.SUBTR_FORMS.values() for part in form[1:-1]
            if part != stat_list.PLAY}
    assert read == set(replay_stats.MODULES)


def test_the_real_process_check_decides_for_the_engine(monkeypatch):
    """No injected answer: the stored reads ask the process list, and an unreadable list counts as running."""
    monkeypatch.setattr(playback, "active", lambda: False)
    for processes, steps in (([(4, 0, "system"), (9, 4, "explorer.exe")], 1),
                             ([(4, 0, "system"), (9, 4, "rocketleague.exe")], 0), ([], 0)):
        monkeypatch.setattr(opener, "_processes", lambda got=processes: list(got))
        done = []
        stored = types.SimpleNamespace(waiting=True, step=lambda: done.append(1))
        with opener.fresh_checks():
            assert watcher._read_stored(stored) is (True if steps else None)
        assert len(done) == steps, processes
