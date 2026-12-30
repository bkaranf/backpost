"""The status file of a closing Rocket League run and the timing file of clean closes (backpost/replay_progress.py).

Source of every test: the owner's approved plan for the match strip ("one replaceable local status file per active
session", "never store credentials, URLs, names, scores or Journal data in it", "a failed status write cannot delay a
read", "up to 30 clean durations per group", "median after five")."""
import json
import os
import re
import threading
import time
import zipfile
from types import SimpleNamespace

import pytest

from backpost import fsutil, replay_fetch, replay_progress
from backpost.replay_progress import SAMPLE_MAX_S, Tracker, add_sample, read_status, typical_s

SID, STARTED = 9, "2026-12-18T19:20:00+00:00"
A, B, C, D = (f"5E{i:030d}" for i in range(1, 5))
NOW = 1_797_600_000.0  # Epoch seconds of the injected clock


@pytest.fixture
def world(tmp_path):
    """A tracker on an injected clock with its own two files, and the reader of its status file."""
    clock = SimpleNamespace(wall=NOW, mono=1000.0)
    where, times = tmp_path / "state" / "replay-status", tmp_path / "state" / "replay-times.json"
    tracker = Tracker(where, times, wall=lambda: clock.wall, clock=lambda: clock.mono)

    def status(sid=SID, started=STARTED, now=None):
        assert tracker.flush(), "the status was not written within 5 s"
        return read_status(sid, started, now=clock.wall if now is None else now, where=where)

    def go(seconds):
        clock.wall += seconds
        clock.mono += seconds

    def files():
        assert tracker.flush(), "the status was not written within 5 s"
        return sorted(p.name for p in where.iterdir()) if where.is_dir() else []

    yield SimpleNamespace(tracker=tracker, clock=clock, where=where, times=times, status=status, go=go, files=files)
    tracker.discard_all()


def _states(status, *guids):
    return [(status.of(g) or (None,))[0] for g in guids]


# ---------------------------------------------------------------- the status file

def test_matches_move_on_their_own_while_downloads_and_a_read_overlap(world):
    t = world.tracker
    t.begin(SID, STARTED, exit_ago=3.0)
    t.step([SID], replay_progress.CHECK)
    assert (world.status().step, _states(world.status(), A)) == ("check", [None])
    t.step([SID], None)
    t.waiting([A, B, C])
    t.not_listed(SID, [D])
    t.transfer(A)
    t.transfer(B)
    assert _states(world.status(), A, B, C, D) == ["get", "get", "wait", "late"], "two transfers at one time"
    t.saved(B)
    t.reading(B.lower())  # The reader names a match by its file, in any spelling
    t.transfer(C)
    assert _states(world.status(), A, B, C, D) == ["get", "read", "get", "late"], "a read beside two transfers"
    t.saved(B)  # The pool thread's event after the watch loop has the file
    t.saved(A)
    t.reading(A)
    assert _states(world.status(), A, B, C, D) == ["read", "read", "get", "late"], "two reads at one time"
    t.read_over(B)
    assert _states(world.status(), A, B, C, D) == ["read", None, "get", "late"], "a read that is over says nothing: only the database does"


def test_the_file_says_reading_before_the_parser_starts(world, monkeypatch):
    """The parser holds the interpreter for its whole run, so what is not on the disk when `reading` returns reaches the
    page only when the read is over. The transfers that ended just before are in the same file."""
    monkeypatch.setattr(replay_progress, "READ_TURN_S", 5.0)  # A busy PC may need longer for one small write
    t = world.tracker
    t.begin(SID, STARTED, exit_ago=3.0)
    t.transfer(A)
    t.transfer(B)
    for reads, now in ((A, ["read", "saved"]), (B, ["read", "read"])):
        t.saved(reads)
        t.saved(B)
        t.reading(reads)
        status = read_status(SID, STARTED, now=world.clock.wall, where=world.where)
        assert status is not None and _states(status, A, B) == now, "the parser starts and the file does not say so"


def test_a_file_that_cannot_be_read_goes_through_its_second_read_and_its_second_copy(world):
    t = world.tracker
    t.begin(SID, STARTED)
    seen = []
    for event in (t.reading, t.read_failed, t.reading, t.copy_needed, t.transfer, t.saved, t.reading, t.read_failed, t.reading):
        event(A)
        seen.append(world.status().of(A))
    assert seen == [("read", 0, 0), ("unread", 0, 1), ("read", 0, 1), ("copy", 1, 0), ("get", 1, 0), ("saved", 1, 0), ("read", 1, 0),
                    ("unread", 1, 1), ("read", 1, 1)]


def test_the_file_holds_states_and_times_and_nothing_of_the_owner(world):
    t = world.tracker
    t.begin(SID, STARTED, exit_ago=3.0)
    t.waiting([A, B])
    t.transfer(A)
    t.not_listed(SID, [C], other_account=True)
    t.next_check([SID], 11.0, last=True)
    assert world.files() == [name for name in world.files() if re.fullmatch(r"[0-9a-f]{24}\.json", name)] and len(world.files()) == 1
    text = (world.where / world.files()[0]).read_text(encoding="utf-8")
    data = json.loads(text)
    assert sorted(data) == ["answered", "at", "clean", "late", "matches", "next", "run", "salt", "seq", "step", "until", "v"]
    assert re.fullmatch(r"[0-9a-f]{24}", data["run"]) and re.fullmatch(r"[0-9a-f]{16}", data["salt"])
    assert all(re.fullmatch(r"[0-9a-f]{24}", key) for key in data["matches"]), data["matches"]
    assert sorted(map(tuple, data["matches"].values())) == [("get", 0, 0), ("none", 0, 0), ("wait", 0, 0)]
    assert (data["step"], data["next"], data["clean"], data["until"] - data["at"]) == (None, [NOW + 11.0, True], False, 60.0)
    assert not any(part in text.upper() for guid in (A, B, C) for part in (guid, guid[:8])), "a match id is readable"
    assert STARTED not in text and "2026" not in world.files()[0]


@pytest.mark.parametrize("change", [
    lambda d: d.update(v=2), lambda d: d.pop("salt"), lambda d: d.update(salt=5), lambda d: d.update(run="0" * 24),
    lambda d: d.update(seq="1"), lambda d: d.update(at=None), lambda d: d.update(until=float("inf")),
    lambda d: d.update(until=d["at"] + 3600), lambda d: d.update(at=d["at"] + 60), lambda d: d.update(step="upload"),
    lambda d: d.update(next=5), lambda d: d.update(next=[d["at"] + 5]), lambda d: d.update(next=[d["at"] + 7200, False]),
    lambda d: d.update(matches=[]), lambda d: d.update(matches={"a": "read"}), lambda d: d.update(matches={"a": ["done", 0, 0]}),
    lambda d: d.update(matches={"a": ["read", 0, 7]}), lambda d: d.update(matches={str(n): ["read", 0, 0] for n in range(201)}),
    lambda d: d.pop("step"), lambda d: d.pop("next"), lambda d: d.update(until=10 ** 400), lambda d: d.update(next=[-10 ** 400, False]),
    lambda d: d.update(salt="\ud800"), lambda d: d.pop("clean"), lambda d: d.update(clean=1),
    lambda d: d.pop("answered"), lambda d: d.update(answered="yes"), lambda d: d.pop("late"), lambda d: d.update(late=1),
], ids=["version", "no salt", "salt type", "another run", "sequence", "no time", "no end", "long life", "from later", "step", "due", "due shape",
        "due far off", "matches", "match shape", "match state", "match mark", "too many",
        "no step", "no due", "huge end", "huge due", "salt no text", "no clean", "clean type",
        "no answer mark", "answer mark type", "no late mark", "late mark type"])
def test_a_status_with_a_wrong_part_is_no_status(world, change):
    world.tracker.begin(SID, STARTED)
    world.tracker.transfer(A)
    assert world.status() is not None
    path = world.where / world.files()[0]
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert read_status(SID, STARTED, now=NOW, where=world.where) is None


@pytest.mark.parametrize("damage", [
    lambda _good: b"", lambda good: good[:-20], lambda _good: b"\xff\xfe\x00", lambda good: b"[" + good + b"]", lambda _good: b"null",
    lambda _good: b"[" * 20_000, lambda good: good + b" " * 40_000,
], ids=["empty", "cut", "no text", "a list", "null", "nested", "too large"])
def test_a_malformed_or_oversized_file_is_no_status(world, damage):
    world.tracker.begin(SID, STARTED)
    path = world.where / world.files()[0]
    path.write_bytes(damage(path.read_bytes()))
    assert read_status(SID, STARTED, now=NOW, where=world.where) is None


def test_a_status_expires_and_a_live_one_is_renewed(world):
    """An engine that died leaves a status nobody believes after a minute; a long read renews its own."""
    world.tracker.begin(SID, STARTED)
    world.tracker.reading(A)
    assert _states(world.status(), A) == ["read"]
    assert _states(read_status(SID, STARTED, now=NOW + 60, where=world.where), A) == ["read"]
    assert read_status(SID, STARTED, now=NOW + 61, where=world.where) is None
    first = world.status().seq
    world.go(replay_progress.RENEW_S)
    deadline = time.monotonic() + 5
    while read_status(SID, STARTED, now=NOW + 61, where=world.where) is None and time.monotonic() < deadline:
        time.sleep(0.02)
    renewed = read_status(SID, STARTED, now=NOW + 61, where=world.where)
    assert renewed is not None and renewed.seq > first and _states(renewed, A) == ["read"], "the unchanged status was not written again"


def test_the_file_of_one_run_is_no_other_runs_status(world):
    """Two runs that close together have a file each; a run of another start time under the same id reads neither."""
    later = "2026-12-18T21:00:00+00:00"
    world.tracker.begin(SID, STARTED)
    world.tracker.begin(SID + 1, later)
    world.tracker.not_listed(SID, [A])
    world.tracker.not_listed(SID + 1, [B])
    assert _states(world.status(), A, B) == ["late", None] and _states(world.status(SID + 1, later), A, B) == [None, "late"]
    assert len(world.files()) == 2 and world.status(SID, later) is None and world.status(SID + 1, STARTED) is None
    one, two = world.files()
    (world.where / one).write_bytes((world.where / two).read_bytes())
    assert [world.status() is None, world.status(SID + 1, later) is None].count(True) == 1, "a copied file is still another run's"


def test_the_file_goes_with_the_close_and_with_an_engine_start(world):
    t = world.tracker
    t.begin(SID, STARTED)
    assert len(world.files()) == 1
    t.end(SID, read=0, total=0)
    assert world.files() == [] and world.status() is None
    t.reading(A)
    t.step([SID], replay_progress.CHECK)
    assert world.files() == [], "an event after the end writes nothing"
    # an engine that stopped in the middle left its file and half of a write
    t.begin(SID, STARTED)
    name = world.files()[0]
    (world.where / f"{name}.4242.tmp").write_text("{", encoding="utf-8")
    after = Tracker(world.where, world.times, wall=lambda: world.clock.wall, clock=lambda: world.clock.mono)
    after.discard_all()
    assert list(world.where.iterdir()) == []


@pytest.mark.parametrize("waits_s", [None, 0.05], ids=["a short write", "a write longer than the stop waits"])
def test_an_engine_that_stops_in_the_middle_of_a_write_leaves_no_file(world, monkeypatch, waits_s):
    """A file that lands after the cleanup would stay and look true for a minute."""
    real, writing, on = type(world.where).write_text, threading.Event(), threading.Event()
    if waits_s is not None:
        monkeypatch.setattr(replay_progress, "WRITE_END_S", waits_s)

    def held(*args, **more):
        writing.set()
        assert on.wait(30)
        return real(*args, **more)

    monkeypatch.setattr(type(world.where), "write_text", held)
    world.tracker.begin(SID, STARTED)
    assert writing.wait(5)
    stop = threading.Thread(target=world.tracker.discard_all, daemon=True)
    stop.start()
    stop.join(0.3 if waits_s is None else 10)  # A cleanup that does not wait is over by now
    on.set()
    stop.join(10)
    assert not stop.is_alive() and world.files() == []


def test_another_account_or_a_new_game_ends_what_was_on_its_way(world):
    t = world.tracker
    t.begin(SID, STARTED)
    t.waiting([A])
    t.transfer(B)
    t.saved(C)
    t.reading(D)
    t.next_check([SID], 25.0)
    t.drop_activity()
    status = world.status()
    assert _states(status, A, B, C, D) == [None, None, "saved", "read"], "files on this PC stay true"
    assert (status.step, status.next_at) == (None, None)


@pytest.mark.parametrize("held", ["the status", "an old status", "the durations"])
def test_a_refused_file_holds_up_no_read(world, monkeypatch, held):
    """Something else has the file open and the writer tries again after a pause, which lasts here as long as the test
    wants. The parser starts meanwhile."""
    monkeypatch.setattr(replay_progress, "READ_TURN_S", 30.0)
    t, free, trying, over = world.tracker, threading.Event(), threading.Event(), threading.Event()
    later = "2026-12-18T21:00:00+00:00"

    def pause(_seconds=0.0):
        trying.set()
        assert free.wait(30)

    def in_use(real):
        def act(*args, **more):
            if not free.is_set():
                raise PermissionError(13, "in use")
            return real(*args, **more)
        return act

    t.begin(SID, STARTED, exit_ago=3.0)
    if held == "an old status":
        t.begin(SID + 1, later)
    assert t.flush()
    monkeypatch.setattr(t, "_pause", SimpleNamespace(wait=pause))
    if held == "the status":
        monkeypatch.setattr(fsutil.os, "replace", in_use(os.replace))
    elif held == "an old status":
        monkeypatch.setattr(type(world.where), "unlink", in_use(type(world.where).unlink))
        t.end(SID + 1)
    else:
        monkeypatch.setattr(replay_progress, "add_sample", lambda *_a, **_k: pause())
        t.end(SID, read=1, total=1)
        assert trying.wait(5)
        t.begin(SID, STARTED)
    reader = threading.Thread(target=lambda: (t.reading(A), over.set()), daemon=True)
    try:
        assert held == "the status" or trying.wait(5)
        reader.start()
        assert over.wait(5) and trying.is_set(), "the parser waits for a file that was refused"
    finally:
        free.set()
    assert _states(world.status(), A) == ["read"], "the writer goes on once the file is free"


def test_a_status_that_cannot_be_written_holds_up_no_event(world, monkeypatch):
    """With the write stuck, one read waits a tenth of a second at most, the reads behind it wait no more, and the whole
    close is reported; with the folder refused, every event still returns and the close ends."""
    stuck, writing = threading.Event(), threading.Event()

    def slow(*_a, **_k):
        writing.set()
        assert stuck.wait(30)

    monkeypatch.setattr(fsutil, "replace_with_retry", slow)
    t = world.tracker
    t.begin(SID, STARTED)
    assert writing.wait(5)
    done, waits, wait_for = threading.Event(), [], t._cv.wait_for

    def counted(until, timeout=None):
        if threading.current_thread() is closing:
            waits.append(timeout)
        return wait_for(until, timeout)

    monkeypatch.setattr(t._cv, "wait_for", counted)

    def close():
        for guid in (A, B, C):
            t.transfer(guid)
            t.saved(guid)
            t.reading(guid)
            t.read_over(guid)
        t.end(SID, read=3, total=3)
        done.set()

    closing = threading.Thread(target=close, daemon=True)
    closing.start()
    try:
        assert done.wait(2), "an event waited for the stuck write"
        assert waits == [replay_progress.READ_TURN_S], "each read waited for the write that is stuck"
    finally:
        stuck.set()
    monkeypatch.undo()
    assert t.flush()
    blocked = world.where.parent / "file"
    blocked.write_text("not a folder", encoding="utf-8")
    refused = Tracker(blocked / "replay-status", world.times)
    faults = []
    monkeypatch.setattr(replay_progress, "warn", lambda _area, _exc, what, **_k: faults.append(what))
    refused.begin(SID, STARTED)
    refused.reading(A)
    assert refused.flush() and faults == ["replay status write"], "the fault has its log line"
    refused.end(SID, read=1, total=1)
    assert refused.flush() and read_status(SID, STARTED, where=blocked / "replay-status") is None


def test_a_write_that_failed_leaves_no_part_and_the_next_good_one_is_waited_for(world, monkeypatch):
    """A full disk cuts the file while it is written. Its part goes at once, or at the end of the close, and the reads
    wait for the file again as soon as one is whole."""
    monkeypatch.setattr(replay_progress, "READ_TURN_S", 5.0)  # A busy PC may need longer for one small write
    t = world.tracker
    t.begin(SID, STARTED)
    assert len(world.files()) == 1
    real, full = type(world.where).write_text, [True]

    def write_text(path, text, *args, **more):
        if full[0]:
            real(path, text[:40], *args, **more)
            raise OSError(28, "No space left on device")
        return real(path, text, *args, **more)

    monkeypatch.setattr(type(world.where), "write_text", write_text)
    t.transfer(A)
    assert [name for name in world.files() if name.endswith(".tmp")] == []
    t.reading(A)
    full[0] = False
    t.reading(B)
    assert _states(world.status(), A, B) == ["read", "read"]
    t.saved(C)
    t.reading(C)
    now = read_status(SID, STARTED, now=world.clock.wall, where=world.where)
    assert now is not None and _states(now, C) == ["read"], "the parser starts and the file does not say so"
    (world.where / f"{world.files()[0]}.{os.getpid()}.tmp").write_bytes(b"{")  # A part that something held open at its time
    t.end(SID, read=1, total=2)
    assert world.files() == []


# ---------------------------------------------------------------- the timing file

def _close(world, total=3, read=None, took=12.0, before=None, during=None, reads=None, exit_ago=3.0):
    """A close of `total` matches. `reads`: the files that the reader opens in it (a number is a match), by default each
    match's own one."""
    matches = [f"{i:032X}" for i in range(total)]
    if before is not None:
        before(world.tracker)
    world.tracker.begin(SID, STARTED, exit_ago=exit_ago)
    if during is not None:
        during(world.tracker)
    for guid in matches if reads is None else [matches[i] if isinstance(i, int) else i for i in reads]:
        world.tracker.reading(guid)
        world.tracker.read_over(guid)
    world.go(took - (exit_ago or 0.0))
    world.tracker.end(SID, read=total if read is None else read, total=total, files=matches)
    assert world.tracker.flush()
    return json.loads(world.times.read_text(encoding="utf-8")) if world.times.exists() else None


def test_a_clean_close_leaves_its_duration_from_the_exit_to_the_ready_session(world):
    reader = replay_progress.reader_id()
    assert _close(world) == {"reader": reader, "1-3": [12.0], "4-6": [], "7+": []}
    assert _close(world, total=5, took=21.04) == {"reader": reader, "1-3": [12.0], "4-6": [21.0], "7+": []}


@pytest.mark.parametrize("how", [
    {"during": lambda t: t.step([SID], replay_progress.SIGN_IN_FAILED)}, {"during": lambda t: t.step([SID], replay_progress.CHECK_FAILED)},
    {"during": lambda t: t.next_check([SID], 25.0)}, {"during": lambda t: t.not_listed(SID, [A])}, {"during": lambda t: t.transfer_failed(A)},
    {"during": lambda t: t.transfer_put_off(A)}, {"during": lambda t: t.read_failed(A)}, {"during": lambda t: t.copy_needed(A)},
    {"during": lambda t: t.drop_activity()}, {"during": lambda t: t.begin(SID + 1, "2026-12-18T21:00:00+00:00", exit_ago=1.0)},
    {"reads": [0, 1, 2, D]}, {"before": lambda t: t.reading(D)}, {"reads": [0, 1, D]}, {"reads": [0, 1]},  # D: a replay of an older run
    {"exit_ago": None}, {"read": 2}, {"total": 0}, {"took": SAMPLE_MAX_S + 1},
], ids=["sign-in", "history", "wait", "late", "download", "put off", "read", "copy", "account", "two closes", "an older run's file",
        "an older run's file from before", "an older run's file and one match read before", "one match read before", "exit not seen", "missing one", "no match", "too long"])
def test_a_close_that_does_not_compare_leaves_no_duration(world, how):
    assert _close(world, **how) is None


def test_the_usual_time_is_the_median_of_five_closes_of_the_same_size(tmp_path):
    path = tmp_path / "replay-times.json"

    def usual(total):
        return typical_s(total, path=path, reader="r 3 1.0")

    for n, seconds in enumerate((9.0, 30.0, 8.0, 10.0, 11.0), start=1):
        assert [usual(total) for total in (1, 3)] == [None, None], f"{n - 1} closes say nothing"
        add_sample(2, seconds, path=path, reader="r 3 1.0")
    assert [usual(total) for total in (1, 2, 3, 4, 6, 7, 40)] == [10.0, 10.0, 10.0, None, None, None, None]
    for total, seconds in ((4, 20.0), (5, 21.0), (6, 22.0), (4, 23.0), (6, 24.0), (7, 40.0), (12, 41.0), (15, 42.0), (23, 43.0), (9, 44.0)):
        add_sample(total, seconds, path=path, reader="r 3 1.0")
    assert [usual(total) for total in (3, 4, 6, 7, 40)] == [10.0, 22.0, 22.0, 42.0, 42.0]


def test_a_group_keeps_its_thirty_newest_durations_and_the_file_nothing_else(tmp_path):
    path = tmp_path / "replay-times.json"
    for n in range(1, 33):
        add_sample(3, float(n), path=path, reader="r 3 1.0")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {"reader": "r 3 1.0", "1-3": [float(n) for n in range(3, 33)], "4-6": [], "7+": []}, "the oldest two are gone"


def test_another_reader_or_wait_starts_the_history_again(tmp_path, monkeypatch):
    path = tmp_path / "replay-times.json"
    for _ in range(5):
        add_sample(3, 10.0, path=path)
    assert typical_s(3, path=path) == 10.0
    with monkeypatch.context() as m:
        m.setattr(replay_fetch, "RL_CLOSE_DEBOUNCE_S", replay_fetch.RL_CLOSE_DEBOUNCE_S - 1)
        assert typical_s(3, path=path) is None, "the wait after the exit changed"
    with monkeypatch.context() as m:
        m.setattr(replay_progress, "_parser", lambda: "0.0.1")
        assert typical_s(3, path=path) is None, "the parser changed"
    monkeypatch.setattr(replay_progress, "READER", "another")
    assert typical_s(3, path=path) is None, "the reader changed"
    add_sample(3, 4.0, path=path)
    assert json.loads(path.read_text(encoding="utf-8"))["1-3"] == [4.0]


@pytest.mark.parametrize("raw", ["", "[]", '{"reader": "r 3 1.0", "1-3": 5}', '{"reader": "r 3 1.0", "1-3": [null, -4, "9", true, 1e9, NaN]}'],
                         ids=["empty", "a list", "a number", "no seconds"])
def test_a_broken_timing_file_says_no_time_and_is_written_again(tmp_path, raw):
    path = tmp_path / "replay-times.json"
    path.write_text(raw, encoding="utf-8")
    assert typical_s(3, path=path, reader="r 3 1.0") is None
    add_sample(3, 9.5, path=path, reader="r 3 1.0")
    assert json.loads(path.read_text(encoding="utf-8"))["1-3"] == [9.5]


# ---------------------------------------------------------------- where the two files are

def test_both_files_stay_out_of_the_backup_and_the_diagnostics(tmp_path, monkeypatch):
    """They sit in the app's own state folder, beside the data folder and not in it."""
    from backpost import backup, brand, db, diagnostics, frozen
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "lad"))
    data = tmp_path / "data"
    (data / "reports").mkdir(parents=True)
    con = db.connect(data / brand.DB_NAME)
    con.close()
    tracker = Tracker()
    tracker.begin(SID, STARTED, exit_ago=1.0)
    tracker.transfer(A)
    assert tracker.flush()
    add_sample(3, 10.0)
    status, times = next(replay_progress.folder().iterdir()), replay_progress.times_path()
    try:
        assert status.is_relative_to(frozen.state_dir()) and times.is_file() and times.parent == frozen.state_dir()
        (tmp_path / "out").mkdir()
        zipped = diagnostics.build(tmp_path / "out", state_dir=frozen.state_dir(), data_dir=data, user_name="someone", home=tmp_path).path
        stamp = backup.run(SimpleNamespace(backup_dir=str(tmp_path / "backup")), data / brand.DB_NAME)
        kept = [p.name for p in stamp.rglob("*")]
        with zipfile.ZipFile(zipped) as z:
            found = z.namelist()
            texts = "".join(z.read(name).decode("utf-8", "replace") for name in found)
        assert brand.DB_NAME in kept and "manifest.txt" in found, "both copies were made"
        for name in (status.name, status.parent.name, times.name):
            assert name not in kept and name not in found and name not in texts, name
    finally:
        tracker.discard_all()
