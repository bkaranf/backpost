"""The opener answers "is Rocket League running" from one
process-wide state: a held process handle while the game runs, one shared snapshot per NOT_SEEN_TTL_S (5 s)
while it does not (SEEN_TTL_S = 2 s while a snapshot saw it but no handle is held), a fresh snapshot
for every strict call without a handle (outside opener.shared_checks()).

Seams in backpost/opener.py, (every one a module-level name, looked up at call time, so
monkeypatch.setattr replaces it):
  SEEN_TTL_S = 2.0
  _clock() -> float                    time.monotonic
  _processes() -> list[(pid, parent pid, exe)]     unchanged
  _open_process(pid: int) -> int | None            handle with SYNCHRONIZE and the limited query right; None or 0
                                                   when the open fails
  _process_running(handle: int) -> bool            WaitForSingleObject(handle, 0): True while the process runs
  _close_handle(handle: int) -> None               CloseHandle
  _reset_rl_state() -> None                        closes a held handle, clears the state
  _process_age(handle: int) -> float | None        seconds since the process's creation (GetProcessTimes)
  _find_rl_window() -> bool                        FindWindowW on the game's window class

All in memory: no sleep, no window, no real process, no replay. Only the two-threads case starts threads.
"""
import threading
import time

import pytest

from backpost import opener, playback

SEAMS = ("SEEN_TTL_S", "_clock", "_processes", "_open_process", "_process_running", "_close_handle",
         "_reset_rl_state", "_process_age", "_find_rl_window")
SYSTEM = (4, 0, "system")
EXPLORER = (812, 4, "explorer.exe")
GAME = (900, 4, opener.RL_EXE)
OTHER_GAME = (904, 4, opener.RL_EXE)
CLOSED = [SYSTEM, EXPLORER]
RUNNING = [SYSTEM, EXPLORER, GAME]
HANDLE = 77
ERROR = "game process inventory unavailable"  # the message of today's strict probe (backpost/opener.py:94)


class _Fakes:
    """The fake Windows side: an inventory, a clock and the three handle calls, each counting its calls."""

    def __init__(self):
        self.inventory = list(CLOSED)
        self.now = 1000.0
        self.snapshots = 0
        self.handles = {GAME[0]: HANDLE, OTHER_GAME[0]: HANDLE + 1}  # pid -> handle; a missing pid fails to open
        self.failed_open = None  # what a failed open returns
        self.alive = set()  # handles whose process still runs
        self.opened, self.waited, self.closed = [], [], []

    def processes(self):
        self.snapshots += 1
        return list(self.inventory)

    def clock(self):
        return self.now

    def open_process(self, pid):
        self.opened.append(pid)
        handle = self.handles.get(pid, self.failed_open)
        if handle:
            self.alive.add(handle)
        return handle

    def process_running(self, handle):
        assert handle not in self.closed, f"waited on handle {handle} after it was closed"
        self.waited.append(handle)
        return handle in self.alive

    def close_handle(self, handle):
        self.closed.append(handle)

    def end(self, handle):
        """The process behind `handle` exits."""
        self.alive.discard(handle)


@pytest.fixture
def fakes(monkeypatch):
    """Replace every seam with a fake and start from a clean state, playback off. The state is reset again
    while the fakes are still in place: the real CloseHandle must never get a fake handle, whatever the order
    of the other fixtures. These fakes go over conftest's failing _open_process (same monkeypatch, set later)."""
    missing = [name for name in SEAMS if not hasattr(opener, name)]
    assert not missing, f"backpost/opener.py lacks {missing}"
    assert opener.SEEN_TTL_S == 2.0, opener.SEEN_TTL_S
    opener._reset_rl_state()  # a real handle another test left behind closes through the real call
    fakes = _Fakes()
    monkeypatch.setattr(playback, "active", lambda: False)
    monkeypatch.setattr(opener, "_processes", fakes.processes)
    monkeypatch.setattr(opener, "_clock", fakes.clock)
    monkeypatch.setattr(opener, "_open_process", fakes.open_process)
    monkeypatch.setattr(opener, "_process_running", fakes.process_running)
    monkeypatch.setattr(opener, "_close_handle", fakes.close_handle)
    monkeypatch.setattr(opener, "_process_age", lambda handle: 0.0)  # a fake handle never reaches Windows
    monkeypatch.setattr(opener, "_find_rl_window", lambda: False)
    yield fakes
    opener._reset_rl_state()


def test_clock_seam_is_monotonic():
    import time
    assert getattr(opener, "_clock", None) is time.monotonic, "opener._clock reads time.monotonic"
    assert getattr(opener, "SEEN_TTL_S", None) == 2.0, "SEEN_TTL_S = 2.0"


# --- Game closed, not strict: one snapshot per SEEN_TTL_S across all callers.
def test_closed_not_strict_shares_one_snapshot_inside_the_ttl(fakes, monkeypatch):
    for step in (0.0, 0.1, 0.5, 1.0, 1.9):
        fakes.now = 1000.0 + step
        assert opener.rl_process_running() is False, step
        assert opener.rl_running() is False, step
    assert fakes.snapshots == 1, f"{fakes.snapshots} snapshots for 10 calls inside 2 s"
    assert fakes.opened == [] and fakes.waited == [] and fakes.closed == [], (
        "no game, no handle call", fakes.opened, fakes.waited, fakes.closed)


def test_closed_not_strict_snapshots_again_after_the_ttl(fakes, monkeypatch):
    assert opener.rl_process_running() is False and fakes.snapshots == 1
    fakes.inventory = list(RUNNING)  # the game starts; a "not seen" answer up to 5 s old is allowed
    fakes.now = 1004.9
    assert opener.rl_process_running() is False, "inside 5 s the 'not seen' answer of the last snapshot"
    assert fakes.snapshots == 1
    fakes.now = 1005.1
    assert opener.rl_process_running() is True, "after 5 s a second snapshot sees the game"
    assert fakes.snapshots == 2


def test_closed_first_call_snapshots_whatever_the_clock_reads(fakes, monkeypatch):
    fakes.now = 0.0  # a clean state holds no answer; a clock near zero must not read as "fresh"
    assert opener.rl_process_running() is False
    assert fakes.snapshots == 1, "the first call of a clean state made no snapshot"


def test_closed_two_threads_at_once_make_one_snapshot(fakes, monkeypatch):
    first_inside, second_inside, release = threading.Event(), threading.Event(), threading.Event()
    lock = threading.Lock()

    def slow_processes():
        with lock:
            fakes.snapshots += 1
            count = fakes.snapshots
        (first_inside if count == 1 else second_inside).set()
        release.wait(5)
        return list(CLOSED)

    monkeypatch.setattr(opener, "_processes", slow_processes)
    answers, errors = [], []
    blocked = threading.Event()  # set when a caller finds the state lock held and waits on it

    class WatchedLock:  # opener._rl_lock as a context manager that reports a caller waiting on it
        def __init__(self):
            self.inner = threading.Lock()

        def __enter__(self):
            if not self.inner.acquire(blocking=False):
                blocked.set()
                self.inner.acquire()
            return self

        def __exit__(self, *exc):
            self.inner.release()
    monkeypatch.setattr(opener, "_rl_lock", WatchedLock())

    def call():
        try:
            answers.append(opener.rl_process_running())
        except Exception as exc:  # reported below; a thread must not die silently
            errors.append(exc)

    threads = [threading.Thread(target=call, daemon=True) for _ in range(2)]
    try:
        threads[0].start()
        assert first_inside.wait(5), "the first thread never took its snapshot"
        threads[1].start()
        # The first snapshot is still open. The second thread waits on the state lock; without the lock it
        # takes its own snapshot and sets second_inside. Either way one of the two events comes (10 s limit).
        end = time.monotonic() + 10
        while not (blocked.is_set() or second_inside.is_set()) and time.monotonic() < end:
            blocked.wait(0.005)
        raced = second_inside.is_set()
        assert blocked.is_set() or raced, "the second thread never reached the state"
    finally:
        release.set()
        for thread in threads:
            thread.join(5)
    assert not any(thread.is_alive() for thread in threads), "a caller thread hangs"
    assert not errors, errors
    assert not raced and fakes.snapshots == 1, f"two threads at once made {fakes.snapshots} snapshots"
    assert answers == [False, False], answers


# --- Game closed, strict: always a fresh snapshot, and it refreshes the shared state.
def test_closed_strict_snapshots_every_call(fakes, monkeypatch):
    for n in range(1, 4):
        assert opener.rl_process_running(strict=True) is False
        assert fakes.snapshots == n, f"strict call {n} reused a stored answer"
    assert opener.rl_running_strict() is False and fakes.snapshots == 4
    assert opener.rl_process_running() is False
    assert fakes.snapshots == 4, "a not-strict call right after a strict one made a snapshot"


def test_closed_strict_answer_serves_the_not_strict_callers(fakes, monkeypatch):
    assert opener.rl_process_running() is False and fakes.snapshots == 1
    fakes.now = 1001.5
    assert opener.rl_process_running(strict=True) is False and fakes.snapshots == 2
    fakes.now = 1006.0  # 6 s after the not-strict snapshot, 4.5 s after the strict one
    assert opener.rl_process_running() is False
    assert opener.rl_running() is False
    assert fakes.snapshots == 2, "the strict snapshot did not refresh the shared state"
    fakes.now = 1006.6
    assert opener.rl_process_running() is False and fakes.snapshots == 3


def test_closed_strict_never_returns_a_stored_not_running(fakes, monkeypatch):
    assert opener.rl_process_running() is False  # "not running" is stored
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running(strict=True) is True, "strict returned the stored 'not running'"
    assert fakes.snapshots == 2 and fakes.opened == [GAME[0]]


# --- Game seen: the answer comes from the held handle.
@pytest.mark.parametrize("first_strict", [False, True])
def test_seen_first_call_snapshots_and_opens_the_game_pid(fakes, first_strict):
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running(strict=first_strict) is True
    assert fakes.snapshots == 1 and fakes.opened == [GAME[0]], (fakes.snapshots, fakes.opened)
    fakes.inventory = list(CLOSED)  # a snapshot would now say "not running": the handle decides, not the list
    for step, call in enumerate((opener.rl_process_running, lambda: opener.rl_process_running(strict=True),
                                 opener.rl_running, opener.rl_running_strict) * 2):
        fakes.now += 1.5  # 12 s in all, far past the 2 s of the snapshot path
        assert call() is True, step
    assert fakes.snapshots == 1, f"{fakes.snapshots - 1} snapshots while the handle says running"
    assert fakes.opened == [GAME[0]], ("the game was opened again", fakes.opened)
    assert fakes.waited and set(fakes.waited) == {HANDLE}, fakes.waited
    assert fakes.closed == [], ("the handle of a running game was closed", fakes.closed)


@pytest.mark.parametrize("strict", [False, True])
def test_seen_game_ended_closes_the_handle_once_and_snapshots(fakes, strict):
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running() is True
    fakes.end(HANDLE)
    fakes.inventory = list(CLOSED)
    assert opener.rl_process_running(strict=strict) is False, "the game ended"
    assert fakes.closed == [HANDLE], ("the ended game's handle", fakes.closed)
    assert fakes.snapshots == 2, "an ended handle goes on to a snapshot"
    # The next call: no handle is left, so the snapshot path serves it and nothing touches the old handle.
    waits = len(fakes.waited)
    assert opener.rl_process_running(strict=strict) is False
    assert fakes.snapshots == (3 if strict else 2), fakes.snapshots
    assert len(fakes.waited) == waits and fakes.closed == [HANDLE], (fakes.waited, fakes.closed)
    fakes.now += 5.1
    assert opener.rl_process_running() is False
    assert fakes.snapshots == (4 if strict else 3), "the 5 s 'not seen' rule after the game ended"
    assert fakes.closed == [HANDLE] and fakes.opened == [GAME[0]], (fakes.closed, fakes.opened)


def test_seen_game_ended_while_another_game_process_runs(fakes, monkeypatch):
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running() is True
    fakes.end(HANDLE)
    fakes.inventory = [SYSTEM, EXPLORER, OTHER_GAME]  # the game restarted under another pid
    assert opener.rl_process_running() is True, "the snapshot after an ended handle sees the other game"
    assert fakes.closed == [HANDLE] and fakes.snapshots == 2, (fakes.closed, fakes.snapshots)
    assert fakes.opened == [GAME[0], OTHER_GAME[0]], fakes.opened
    fakes.now += 5.0
    assert opener.rl_process_running() is True and opener.rl_process_running(strict=True) is True
    assert fakes.snapshots == 2 and fakes.waited[-2:] == [HANDLE + 1] * 2, (fakes.snapshots, fakes.waited)
    assert fakes.closed == [HANDLE], fakes.closed


def test_seen_game_ended_and_the_snapshot_fails(fakes, monkeypatch):
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running() is True
    fakes.end(HANDLE)
    fakes.inventory = []
    with pytest.raises(OSError, match=ERROR):
        opener.rl_process_running(strict=True)
    assert fakes.closed == [HANDLE], ("the handle leaks when the snapshot fails", fakes.closed)
    assert opener.rl_process_running() is False and fakes.snapshots == 3
    assert fakes.closed == [HANDLE], fakes.closed


# --- The open fails: no handle, the snapshot path serves.
@pytest.mark.parametrize("failed_open", [None, 0])
def test_open_fails_keeps_no_handle_and_the_ttl_applies(fakes, failed_open):
    fakes.handles, fakes.failed_open = {}, failed_open
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running() is True
    assert fakes.snapshots == 1 and fakes.opened == [GAME[0]], (fakes.snapshots, fakes.opened)
    fakes.inventory = list(CLOSED)
    fakes.now = 1001.9
    assert opener.rl_process_running() is True, "inside 2 s the answer of the last snapshot"
    assert fakes.snapshots == 1 and fakes.opened == [GAME[0]], (fakes.snapshots, fakes.opened)
    assert opener.rl_process_running(strict=True) is False, "no handle, strict takes a fresh snapshot"
    assert fakes.snapshots == 2
    fakes.inventory = list(RUNNING)
    fakes.now = 1007.0  # More than 5 s after the strict snapshot that stored "not seen"
    assert opener.rl_process_running() is True
    assert fakes.snapshots == 3 and fakes.opened == [GAME[0]] * 2, (fakes.snapshots, fakes.opened)
    assert fakes.waited == [] and fakes.closed == [], ("a failed open left a handle", fakes.waited, fakes.closed)


# --- Empty inventory (a failed snapshot): never stored, keeps no handle.
def test_empty_inventory_strict_raises_and_is_not_stored(fakes, monkeypatch):
    fakes.inventory = []
    for n in range(1, 3):
        with pytest.raises(OSError, match=ERROR):
            opener.rl_process_running(strict=True)
        assert fakes.snapshots == n
    with pytest.raises(OSError, match=ERROR):
        opener.rl_running_strict()
    assert fakes.snapshots == 3
    assert opener.rl_process_running() is False, "not strict reads a failed snapshot as False"
    assert fakes.snapshots == 4, "the failed strict snapshot was stored as an answer"
    assert fakes.opened == [] and fakes.closed == [], (fakes.opened, fakes.closed)


def test_empty_inventory_not_strict_is_false_and_the_next_call_snapshots(fakes, monkeypatch):
    fakes.inventory = []
    assert opener.rl_process_running() is False and fakes.snapshots == 1
    assert opener.rl_running() is False
    assert fakes.snapshots == 2, "a failed snapshot was stored (same clock reading, no second snapshot)"
    fakes.inventory = list(RUNNING)  # the next snapshot works and sees the game, 0 s later
    assert opener.rl_process_running() is True, "a failed snapshot hid the game for the 2 s"
    assert fakes.snapshots == 3 and fakes.opened == [GAME[0]], (fakes.snapshots, fakes.opened)


def test_empty_inventory_after_a_good_snapshot_is_not_stored(fakes, monkeypatch):
    assert opener.rl_process_running() is False and fakes.snapshots == 1
    fakes.inventory = []
    fakes.now = 1005.1  # past the 5 s: this snapshot fails
    assert opener.rl_process_running() is False and fakes.snapshots == 2
    fakes.inventory = list(RUNNING)
    fakes.now = 1005.2  # 0.1 s after the failed snapshot: it must not count as the last snapshot
    assert opener.rl_process_running() is True, "the failed snapshot restarted the shared interval"
    assert fakes.snapshots == 3


# --- A failed snapshot clears the state (no stored answer, no time stamp).
@pytest.mark.parametrize("stored", [False, True])
def test_failed_strict_snapshot_clears_an_earlier_stored_answer(fakes, stored):
    fakes.handles = {}  # the open fails: a stored True without a handle
    fakes.inventory = list(RUNNING if stored else CLOSED)
    assert opener.rl_process_running() is stored and fakes.snapshots == 1
    fakes.inventory = []
    fakes.now = 1000.5
    with pytest.raises(OSError, match=ERROR):
        opener.rl_process_running(strict=True)
    assert fakes.snapshots == 2
    fakes.inventory = list(CLOSED if stored else RUNNING)  # the opposite of the answer stored 0.6 s ago
    fakes.now = 1000.6
    assert opener.rl_process_running() is (not stored), "the earlier stored answer survived"
    assert fakes.snapshots == 3, "no snapshot inside 2 s of a failed strict snapshot"
    assert opener.rl_process_running() is (not stored) and fakes.snapshots == 3, "the good snapshot is stored"
    assert fakes.waited == [] and fakes.closed == [], (fakes.waited, fakes.closed)


def test_failed_not_strict_snapshot_clears_an_earlier_stored_answer(fakes):
    fakes.handles = {}
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running() is True and fakes.snapshots == 1
    fakes.inventory = []
    fakes.now = 1002.1  # past the 2 s: this snapshot fails
    assert opener.rl_process_running() is False, "not strict reads a failed snapshot as False"
    assert opener.rl_process_running() is False, "the stored True came back after a failed snapshot"
    assert fakes.snapshots == 3, fakes.snapshots


# --- Several game processes in one snapshot: the first listed is opened, one handle held.
@pytest.mark.parametrize("games", [(GAME, OTHER_GAME), (OTHER_GAME, GAME)])
def test_several_game_processes_open_the_first_listed(fakes, games):
    first, second = games
    fakes.inventory = [SYSTEM, first, EXPLORER, second]
    assert opener.rl_process_running() is True
    assert fakes.opened == [first[0]], ("the first listed game pid, one open", fakes.opened)
    fakes.now += 5.0
    assert opener.rl_process_running() is True and opener.rl_process_running(strict=True) is True
    assert fakes.snapshots == 1 and fakes.opened == [first[0]], (fakes.snapshots, fakes.opened)
    assert set(fakes.waited) == {fakes.handles[first[0]]}, ("one handle held", fakes.waited)
    fakes.end(fakes.handles[first[0]])  # the first game process exits, the second still runs
    fakes.inventory = [SYSTEM, EXPLORER, second]
    assert opener.rl_process_running() is True
    assert fakes.closed == [fakes.handles[first[0]]] and fakes.snapshots == 2, (fakes.closed, fakes.snapshots)
    assert fakes.opened == [first[0], second[0]], fakes.opened
    opener._reset_rl_state()
    assert fakes.closed == [fakes.handles[first[0]], fakes.handles[second[0]]], (
        "exactly one handle was held at the end", fakes.closed)


# --- _process_running False for anything but a timed-out wait counts as ended.
@pytest.mark.parametrize("strict", [False, True])
def test_wait_that_does_not_say_running_closes_once_and_snapshots(fakes, monkeypatch, strict):
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running() is True and fakes.opened == [GAME[0]]
    fakes.handles[GAME[0]] = HANDLE + 5  # the second open of the same pid gives a new handle
    asked = []

    def failed_wait(handle):  # the seam's answer for a failed wait: False, though the game still runs
        asked.append(handle)
        return False

    monkeypatch.setattr(opener, "_process_running", failed_wait)
    assert opener.rl_process_running(strict=strict) is True, "the snapshot still lists the game"
    assert asked == [HANDLE], ("one wait on the held handle", asked)
    assert fakes.closed == [HANDLE], ("the handle is closed exactly once", fakes.closed)
    assert fakes.snapshots == 2, "a wait that does not say running goes on to a snapshot"
    assert fakes.opened == [GAME[0]] * 2, ("the snapshot opens the game again", fakes.opened)
    monkeypatch.setattr(opener, "_process_running", fakes.process_running)
    assert opener.rl_process_running(strict=strict) is True
    assert fakes.snapshots == 2 and fakes.closed == [HANDLE], (fakes.snapshots, fakes.closed)
    assert fakes.waited[-1] == HANDLE + 5, ("the new handle answers", fakes.waited)


# --- Playback: the playback answer, no snapshot, no state change.
def test_playback_answers_without_snapshot_or_state_change(fakes, monkeypatch):
    fakes.inventory = list(RUNNING)
    monkeypatch.setattr(playback, "active", lambda: True)
    for connected in (True, False, True):
        monkeypatch.setattr(playback, "connected", connected)
        assert opener.rl_running() is connected and opener.rl_running_strict() is connected, connected
    assert fakes.snapshots == 0, "a snapshot under playback"
    assert fakes.opened == [] and fakes.waited == [] and fakes.closed == [], (
        "a handle call under playback", fakes.opened, fakes.waited, fakes.closed)
    monkeypatch.setattr(playback, "active", lambda: False)
    assert opener.rl_running() is True, "playback stored its answer in the state"
    assert fakes.snapshots == 1 and fakes.opened == [GAME[0]], (fakes.snapshots, fakes.opened)


def test_playback_leaves_a_stored_answer_and_a_held_handle_alone(fakes, monkeypatch):
    fakes.inventory = list(RUNNING)
    assert opener.rl_running() is True and fakes.opened == [GAME[0]]
    waits = len(fakes.waited)
    monkeypatch.setattr(playback, "active", lambda: True)
    monkeypatch.setattr(playback, "connected", False)
    assert opener.rl_running() is False and opener.rl_running_strict() is False
    assert fakes.snapshots == 1 and len(fakes.waited) == waits and fakes.closed == [], (
        "playback touched the state", fakes.snapshots, fakes.waited, fakes.closed)
    monkeypatch.setattr(playback, "active", lambda: False)
    assert opener.rl_running() is True
    assert fakes.snapshots == 1 and fakes.opened == [GAME[0]] and fakes.closed == [], (
        "the handle did not survive playback", fakes.snapshots, fakes.opened, fakes.closed)


# --- _reset_rl_state(): closes a held handle, clears the state.
def test_reset_closes_a_held_handle_and_the_next_call_snapshots(fakes, monkeypatch):
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running() is True and fakes.opened == [GAME[0]]
    waits = len(fakes.waited)
    opener._reset_rl_state()
    assert fakes.closed == [HANDLE], ("reset closes the held handle", fakes.closed)
    assert len(fakes.waited) == waits, "reset waits on the handle"
    opener._reset_rl_state()
    assert fakes.closed == [HANDLE], ("a second reset closed the handle again", fakes.closed)
    fakes.inventory = list(CLOSED)  # the handle would still say running: only a snapshot says False
    assert opener.rl_process_running() is False, "reset kept the handle's answer"
    assert fakes.snapshots == 2 and len(fakes.waited) == waits, (fakes.snapshots, fakes.waited)
    assert fakes.closed == [HANDLE], fakes.closed


def test_reset_clears_a_stored_answer(fakes, monkeypatch):
    assert opener.rl_process_running() is False and fakes.snapshots == 1
    opener._reset_rl_state()
    assert fakes.closed == [], ("reset closed a handle that was never held", fakes.closed)
    fakes.inventory = list(RUNNING)
    assert opener.rl_process_running() is True, "reset kept the stored 'not running'"
    assert fakes.snapshots == 2, "after reset the call inside 2 s made no snapshot"


# --- The window measure: once per game start, the seconds from the process creation to its window. Decides nothing.
WINDOW_LINE = "rocket league window after"


class _Window:
    """A fake window lookup and process age, each counting its calls."""

    def __init__(self, fakes):
        self.fakes = fakes
        self.shown_at = None  # fake clock reading from which the window exists
        self.created_at = 0.0  # fake clock reading of the game process's creation
        self.lookups = 0
        self.error = None  # raised by the lookup when set

    def find(self):
        self.lookups += 1
        if self.error is not None:
            raise self.error
        return self.shown_at is not None and self.fakes.now >= self.shown_at

    def age(self, handle):
        assert handle in (HANDLE, HANDLE + 1), handle
        return self.fakes.now - self.created_at


@pytest.fixture
def window(fakes, monkeypatch, capsys):
    from backpost import logutil
    logutil.reset()
    w = _Window(fakes)
    monkeypatch.setattr(opener, "_find_rl_window", w.find)
    monkeypatch.setattr(opener, "_process_age", w.age)
    capsys.readouterr()
    yield w
    logutil.reset()


def _window_lines(capsys):
    return [line for line in capsys.readouterr().out.splitlines() if line.startswith(WINDOW_LINE)]


def test_window_line_once_per_start_with_the_seconds_from_creation(fakes, window, capsys):
    assert opener.rl_running() is False
    assert window.lookups == 0, "the window lookup ran with the game closed"
    window.created_at = fakes.now - 1.0  # the game started a second before the snapshot saw it
    window.shown_at = fakes.now + 6.5
    fakes.now += 5.0
    fakes.inventory = list(RUNNING)
    assert opener.rl_running() is True
    for _ in range(20):
        fakes.now += 0.5
        assert opener.rl_running() is True, "the window lookup changed the answer"
    lines = _window_lines(capsys)
    assert lines == [f"{WINDOW_LINE} 7.5 s"], lines  # no user name, no path, no window title
    assert window.lookups == 4, ("the lookup runs only until the first hit", window.lookups)
    # The game closes: nothing runs; a second start gives a second line.
    fakes.end(HANDLE)
    fakes.inventory = list(CLOSED)
    assert opener.rl_running() is False
    for _ in range(4):
        fakes.now += opener.NOT_SEEN_TTL_S
        assert opener.rl_running() is False
    assert window.lookups == 4, "the window lookup ran with the game closed"
    fakes.handles[GAME[0]] = HANDLE + 1  # the new process gets a new handle
    fakes.inventory = [SYSTEM, EXPLORER, GAME]
    window.created_at = fakes.now - 0.5
    window.shown_at = fakes.now + 2.0
    fakes.now += opener.NOT_SEEN_TTL_S
    assert opener.rl_running() is True
    assert _window_lines(capsys) == [f"{WINDOW_LINE} 5.5 s"]
    for _ in range(5):
        fakes.now += 1.0
        assert opener.rl_running() is True
    assert _window_lines(capsys) == [], "one line per start, never one per poll"


def test_window_lookup_that_fails_writes_no_line_and_raises_nothing(fakes, window, capsys):
    window.error = OSError("lookup broke")
    window.shown_at = fakes.now
    fakes.inventory = list(RUNNING)
    assert opener.rl_running() is True
    assert opener.rl_running_strict() is True
    out = capsys.readouterr().out
    assert WINDOW_LINE not in out
    assert "game window lookup" in out and "lookup broke" in out, "the failed lookup is logged"


def test_window_age_unreadable_writes_no_line_and_looks_no_more(fakes, window, monkeypatch, capsys):
    monkeypatch.setattr(opener, "_process_age", lambda handle: None)
    window.shown_at = fakes.now
    fakes.inventory = list(RUNNING)
    for _ in range(3):
        assert opener.rl_running() is True
    out = capsys.readouterr().out
    assert WINDOW_LINE not in out and "game process age" in out
    assert window.lookups == 0


def test_window_line_skips_a_game_already_up_with_its_window(fakes, window, capsys):
    # The engine starts while the game runs with its window up: its age is the game's uptime, not a start.
    window.created_at = fakes.now - 3600.0
    window.shown_at = fakes.now - 3500.0
    fakes.inventory = list(RUNNING)
    for _ in range(3):
        assert opener.rl_running() is True
        fakes.now += 1.0
    assert _window_lines(capsys) == []
    assert window.lookups == 1, "the lookup ran past the first look"


def test_window_line_for_a_game_up_before_the_engine_without_its_window(fakes, window, capsys):
    # The game process started before the engine but its window is not there yet: the start is measured.
    window.created_at = fakes.now - 2.0
    window.shown_at = fakes.now + 3.0
    fakes.inventory = list(RUNNING)
    for _ in range(5):
        assert opener.rl_running() is True
        fakes.now += 1.0
    assert _window_lines(capsys) == [f"{WINDOW_LINE} 5.0 s"]


def test_window_handle_that_fails_to_open_is_logged(fakes, window, capsys):
    fakes.handles.pop(GAME[0])
    window.shown_at = fakes.now
    fakes.inventory = list(RUNNING)
    assert opener.rl_running() is True
    out = capsys.readouterr().out
    assert WINDOW_LINE not in out and "game process handle unavailable" in out
    assert window.lookups == 0
