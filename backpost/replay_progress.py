"""What really happens to each replay while a Rocket League run closes, and how long clean closes took.

**The observer contract.** The engine's threads report events to one `Tracker` (`TRACKER`): the fetch loop
(replay_fetch.ReplayFetcher.tick), its download pool and the watch loop that reads the replays (watcher). Each method
may be called from any thread, in any order, for any number of matches at once. It changes memory under a lock and
returns: it never raises and never touches the disk. Only `reading` waits, for a file that is being written: call it
right before the parser. The first refused operation on a file ends that wait, and one that hangs ends it after
READ_TURN_S; then no read waits until a write lands. A match is named by its MatchGUID (a fetched file's stem). Several
matches may be `get` or `read` at the same time; nothing here assumes one at a time. A step of the close that is tried
again and has no event of its own is `retried`. A read of a file of no closing run is inside `other_reads`. No event
says that a game is stored: only the database does (session_strip reads it).

**The status file.** While a run closes, one writer thread puts its state into one small file in the app's state folder
(`replay-status/<hash>.json`), whole and atomically, for the app's process. The file holds a run identity, a match key
per match (salted hashes, a new salt per run and engine start), a sequence, an expiry, states, the next check time and
whether the close is clean: once something failed or waited, no time of an earlier close compares with it. It never
holds a match id, a name, a score, an address or a sign-in. `read_status` refuses a file that is too large, malformed,
expired or of another run. The file goes when the close ends, and every file goes when an engine stops and when one
starts. It is outside the data folder, so no backup and no diagnostics copy it.

**The timing file.** `replay-times.json` beside it holds the reader's version (READER, the close wait and the parser's
version) and up to SAMPLES_MAX durations in seconds per size group, oldest first: Rocket League's exit to the ready
session of a clean close (one fetch, no failure, no wait, nothing tried again, every replay read, no other run closing
and no other file read). No identifier and no date. Another reader version starts it empty; the app uses the median
from SAMPLES_MIN durations on."""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import secrets
import statistics
import sys
import threading
import time
from collections.abc import Iterable
from pathlib import Path

from backpost.logutil import warn

FOLDER = "replay-status"
TIMES_FILE = "replay-times.json"
VERSION = 1
EXPIRES_S = 60.0  # A status older than this is no status: the engine died or stopped
RENEW_S = 20.0  # An unchanged status is written again this often, so a long read does not expire it
SETTLE_S = 0.05  # Changes this close together share one write
# The parser holds Python's interpreter lock for its whole run (1 to 2 s a replay), so the writer thread cannot say
# "read" once it runs. A write takes a few ms; a stuck disk holds one read no longer than this.
READ_TURN_S = 0.1
WRITE_END_S = 2.0  # An engine stop waits this long for a write that runs; its tries on a refused file last 1 s
MATCHES_MAX = 200  # Matches in one file; a close fetch brings at most PsyNet's 20-match history at a time
BYTES_MAX = 32 * 1024  # MATCHES_MAX entries stay below it
AHEAD_MAX_S = 600.0  # A next check further ahead than any retry (CLOSE_RETRY_AT_S) is no deadline
PARTS = {"v", "run", "salt", "seq", "at", "until", "clean", "answered", "late", "step", "next", "matches"}

# A match's states. WAIT: listed, its download has not started. LATE: the match history answered without its replay.
# NONE: no replay can come with this sign-in. GET: the transfer runs. DROPPED: the transfer failed. SAVED: the file is
# on disk. READ: the file is being read. UNREAD: that read failed and the same file is read again. COPY: both reads
# failed and the match needs another copy of its file.
WAIT, LATE, NONE, GET, DROPPED, SAVED, READ, UNREAD, COPY = STATES = (
    "wait", "late", "none", "get", "dropped", "saved", "read", "unread", "copy")
# A run's step between downloads and reads. CHECK: signing in and asking for the match history
CHECK, CHECK_AGAIN, SIGN_IN_FAILED, CHECK_FAILED = STEPS = ("check", "check_again", "sign_in_failed", "check_failed")

READER = "one-at-a-time"  # A reader or a wait whose times do not compare with the stored ones gets another name
GROUPS = ("1-3", "4-6", "7+")
SAMPLES_MIN, SAMPLES_MAX = 5, 30
SAMPLE_MAX_S = 600.0  # Longer is a paused or sleeping PC, not a reading time


def norm(guid) -> str:
    """A MatchGUID in comparable form: upper case, no hyphens."""
    return str(guid or "").replace("-", "").upper()


def _digest(*parts) -> str:
    return hashlib.blake2b("|".join(str(p) for p in parts).encode("utf-8"), digest_size=12).hexdigest()


def folder() -> Path:
    from backpost import frozen
    return frozen.state_dir() / FOLDER


def times_path() -> Path:
    from backpost import frozen
    return frozen.state_dir() / TIMES_FILE


def _file_name(session_id: int, started_at) -> str:
    return f"{_digest('file', session_id, started_at)}.json"


def status_path(session_id: int, started_at) -> Path:
    return folder() / _file_name(session_id, started_at)


def _run_id(salt: str, session_id: int, started_at) -> str:
    return _digest("run", salt, session_id, started_at)


def match_key(salt: str, guid) -> str:
    return _digest("match", salt, norm(guid))


class Status:
    """One accepted status file: `step`, `next_at` (epoch seconds or None), `last` (the next check is the last one),
    `clean` (nothing failed, waited or restarted in this close so far), `answered` (Rocket League can start: the match
    history answered and no download has to ask for it again), `late` (that answer misses the match that just ended, so
    the close asks once more), `downloading` (a file is on its way or waits for a free slot), `seq`, and `of(guid)` ->
    (state, copy, again) or None. `copy` 1: the second copy of the file; `again` 1: the second read of that copy."""

    def __init__(self, data: dict):
        self._salt = data["salt"]
        self._matches = data["matches"]
        self.seq: int = data["seq"]
        self.clean: bool = data["clean"]
        self.answered: bool = data["answered"]
        self.late: bool = data["late"]
        self.step: str | None = data["step"]
        self.next_at: float | None = data["next"][0] if data["next"] else None
        self.last: bool = bool(data["next"] and data["next"][1])
        self.downloading: bool = any(state[0] in (WAIT, GET) for state in self._matches.values())

    def of(self, guid) -> tuple[str, int, int] | None:
        found = self._matches.get(match_key(self._salt, guid))
        return (found[0], found[1], found[2]) if found else None


def _number(value) -> bool:
    """A finite number that fits a float; math.isfinite raises on a longer integer, and JSON can bring one."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) <= sys.float_info.max


def _accepted(data, session_id: int, started_at, now: float) -> bool:
    """The whole shape of a status, its run and its time. A status from after `now` (the clock was set back) is
    refused as an old one is."""
    if not isinstance(data, dict) or not PARTS <= data.keys() or data["v"] != VERSION:
        return False
    salt, at, until, seq = data.get("salt"), data.get("at"), data.get("until"), data.get("seq")
    if not isinstance(salt, str) or not _number(at) or not _number(until) or type(seq) is not int:
        return False
    if not all(isinstance(data[part], bool) for part in ("clean", "answered", "late")):
        return False
    if data.get("run") != _run_id(salt, session_id, started_at):
        return False
    if now > until or until - at > EXPIRES_S + 1.0 or at > now + 5.0:
        return False
    if data.get("step") is not None and data.get("step") not in STEPS:
        return False
    due = data.get("next")
    if due is not None and not (isinstance(due, list) and len(due) == 2 and _number(due[0])
                                and isinstance(due[1], bool) and due[0] <= now + AHEAD_MAX_S):
        return False
    matches = data.get("matches")
    return (isinstance(matches, dict) and len(matches) <= MATCHES_MAX
            and all(isinstance(m, list) and len(m) == 3 and m[0] in STATES and m[1] in (0, 1) and m[2] in (0, 1)
                    for m in matches.values()))


def read_status(session_id: int, started_at, *, now: float | None = None, where: Path | None = None) -> Status | None:
    """The status of the closing run, or None: no file, or one that is too large, malformed, expired or another run's.
    Never raises."""
    path = (folder() if where is None else Path(where)) / _file_name(session_id, started_at)
    try:
        with path.open("rb") as fh:
            raw = fh.read(BYTES_MAX + 1)
        if len(raw) > BYTES_MAX:
            return None
        data = json.loads(raw)
        return Status(data) if _accepted(data, session_id, started_at, time.time() if now is None else now) else None
    except (FileNotFoundError, NotADirectoryError):  # silent: no run closes, or its status is not written yet
        return None
    except (OSError, ValueError, RecursionError) as exc:
        warn("replays", exc, "replay status read", once="replay-status-read")
        return None


# ---------------------------------------------------------------- how long clean closes took

@functools.lru_cache(maxsize=1)
def _parser() -> str:
    import importlib.metadata
    return importlib.metadata.version("subtr-actor-py")


def reader_id() -> str:
    """The reader whose times compare: its name, the wait after the exit and the parser's version."""
    from backpost import replay_fetch
    return f"{READER} {replay_fetch.RL_CLOSE_DEBOUNCE_S:g} {_parser()}"


def group_of(total: int) -> str:
    return GROUPS[0] if total <= 3 else GROUPS[1] if total <= 6 else GROUPS[2]


def _read_times(path: Path, reader: str) -> dict[str, list[float]]:
    """The stored durations per group; empty lists for no file, an unreadable one or another reader's."""
    empty: dict[str, list[float]] = {group: [] for group in GROUPS}
    try:
        with path.open("rb") as fh:
            raw = fh.read(BYTES_MAX + 1)
        data = json.loads(raw) if len(raw) <= BYTES_MAX else None
    except FileNotFoundError:  # silent: no clean close yet
        return empty
    except (OSError, ValueError, RecursionError) as exc:
        warn("replays", exc, "replay times read", once="replay-times-read")
        return empty
    if not isinstance(data, dict) or data.get("reader") != reader:
        return empty
    for group in GROUPS:
        found = data.get(group)
        if isinstance(found, list):
            empty[group] = [float(s) for s in found if _number(s) and 0 < s <= SAMPLE_MAX_S][-SAMPLES_MAX:]
    return empty


def add_sample(total: int, seconds: float, *, path: Path | None = None, reader: str | None = None) -> None:
    """One clean close of `total` matches took `seconds`: the newest of its group, the oldest beyond SAMPLES_MAX goes."""
    path = times_path() if path is None else Path(path)
    reader = reader_id() if reader is None else reader
    times = _read_times(path, reader)
    group = group_of(total)
    times[group] = [*times[group], round(float(seconds), 1)][-SAMPLES_MAX:]
    from backpost import fsutil
    fsutil.publish_text(path, json.dumps({"reader": reader, **times}))


def typical_s(total: int, *, path: Path | None = None, reader: str | None = None) -> float | None:
    """The median duration of the clean closes of this size group, or None below SAMPLES_MIN of them. Never raises."""
    try:
        found = _read_times(times_path() if path is None else Path(path),
                            reader_id() if reader is None else reader)[group_of(total)]
    except Exception as exc:
        warn("replays", exc, "replay times", once="replay-times")
        return None
    return statistics.median(found) if len(found) >= SAMPLES_MIN else None


# ---------------------------------------------------------------- the engine's side

class _Run:
    """One closing run in the tracker's memory."""

    def __init__(self, session_id: int, started_at, exit_at: float | None):
        self.session_id, self.started_at = session_id, started_at
        self.salt = secrets.token_hex(8)
        self.exit_at = exit_at  # The tracker's clock at Rocket League's exit; None: not seen by this engine
        self.clean = exit_at is not None  # Nothing failed, waited or restarted: its duration is a sample
        self.answered = self.late = False
        self.step: str | None = None
        self.next: tuple[float, bool] | None = None  # (epoch seconds, the last check)
        self.matches: dict[str, tuple[str, int, int]] = {}
        self.files: set[str] = set()  # Every file the reader opened during the close, by its name (norm of the stem)
        self.seq = 0
        self.dirty = True
        self.written_at: float | None = None

    def text(self, now: float) -> str:
        self.seq += 1
        return json.dumps({
            "v": VERSION, "run": _run_id(self.salt, self.session_id, self.started_at), "salt": self.salt,
            "seq": self.seq, "at": round(now, 3), "until": round(now + EXPIRES_S, 3), "clean": self.clean,
            "answered": self.answered, "late": self.late, "step": self.step,
            "next": [round(self.next[0], 3), self.next[1]] if self.next else None,
            "matches": {match_key(self.salt, guid): list(state) for guid, state in self.matches.items()}},
            separators=(",", ":"))


def _event(fn):
    """An event must never fail the fetch or the read that reports it."""
    @functools.wraps(fn)
    def report(self, *args, **kwargs):
        try:
            with self._cv:
                return fn(self, *args, **kwargs)
        except Exception as exc:
            warn("replays", exc, f"replay status {fn.__name__}", once=f"replay-status-{fn.__name__}")
        return None
    return report


class Tracker:
    """The one coordinator of the status files (see the module's contract). With no closing run every event is a
    no-op, so the app's own Download now (a second process) writes nothing. `where`, `times`, `wall` and `clock` are
    injectable (tests)."""

    def __init__(self, where: Path | None = None, times: Path | None = None, *, wall=time.time, clock=time.monotonic):
        self._where, self._times = where, times
        self._wall, self._clock = wall, clock
        self._cv = threading.Condition(threading.RLock())
        self._runs: dict[int, _Run] = {}
        self._open: set[str] = set()  # The matches being read now, also before a run is followed
        self._others = 0  # Reads of a file of no closing run that run now
        self._stopped = False  # The engine stops: no run begins any more
        self._gone: list[Path] = []  # Files of ended runs, deleted by the writer
        self._samples: list[tuple[int, float]] = []
        self._thread: threading.Thread | None = None
        self._writing = False
        self._turns = 0  # Reads that wait for the writer now: it writes with no settle pause
        self._changes = 0  # Every change of a followed run so far
        self._told = 0  # The changes the writer is done with, on the disk or refused
        self._late = False  # A file operation was refused or kept a read waiting: no read waits until a write lands
        self._pause = threading.Event()  # Never set: the writer's pauses, clear of the module-wide time.sleep

    def _folder(self) -> Path:
        return folder() if self._where is None else Path(self._where)

    def _path(self, run: _Run) -> Path:
        return self._folder() / _file_name(run.session_id, run.started_at)

    # ------------------------------------------------------------ a run's life
    def stop(self) -> None:
        """This process's engine stops: its files go, and none comes back. The fetch thread is not waited for (its turn can
        hang on the network) and can still see an exit or make its first turn, so no run begins from here on."""
        with self._cv:
            self._stopped = True
        self.discard_all()

    def discard_all(self) -> None:
        """An engine stops, or one starts after another that could not clean up: what the files say is not true any more.
        Never raises. A write that runs ends first, or its file would land after the cleanup; one that takes longer than
        WRITE_END_S deletes its own file (_write_once)."""
        with self._cv:
            self._runs.clear()
            self._gone.clear()
            self._cv.notify_all()
            self._cv.wait_for(lambda: not self._writing, WRITE_END_S)
        try:
            with os.scandir(self._folder()) as it:
                left = [e.path for e in it if e.name.endswith((".json", ".tmp"))]
        except FileNotFoundError:  # silent: no run closed here yet
            return
        except OSError as exc:
            warn("replays", exc, "replay status cleanup", once="replay-status-cleanup")
            return
        for path in left:
            self._delete(Path(path))

    @_event
    def begin(self, session_id: int, started_at, *, exit_ago: float | None = None) -> None:
        """The run closes: Rocket League's exit was seen, its end may not be written yet. A run that is followed already
        stays as it is. `exit_ago`: seconds since Rocket League's exit was seen; None when this engine did not see
        the close from there without a break (it started in the middle of it, or the run's end was written at a later
        try), so it is no sample and no sample measures it. Two runs closing together share the reader, so neither is
        a sample."""
        if self._stopped or session_id in self._runs:
            return
        run = _Run(session_id, started_at, None if exit_ago is None else self._clock() - max(0.0, exit_ago))
        run.matches = dict.fromkeys(self._open, (READ, 0, 0))
        run.files = set(self._open)
        self._runs[session_id] = run
        self._gone = [path for path in self._gone if path != self._path(run)]
        if len(self._runs) > 1 or self._others:
            for each in self._runs.values():
                self._unclean(each)
        self._changed(run)

    @_event
    def end(self, session_id: int, *, read: int = 0, total: int = 0, files: Iterable[str] = ()) -> None:
        """The close is over (ready, empty, error or gone): its file goes. After a clean close with every one of `total`
        matches `read`, its duration is kept if the reader opened the `files` of those matches in it, one for each (the
        file's stem), and no other: the close fetch can bring the replays of an older run too, and a match whose replay
        was read before the exit makes the close shorter."""
        run = self._runs.pop(session_id, None)
        if run is None:
            return
        if run.clean and run.exit_at is not None and 0 < total == read and run.files == set(map(norm, files)):
            seconds = self._clock() - run.exit_at
            if 0 < seconds <= SAMPLE_MAX_S:
                self._samples.append((total, seconds))
        self._gone.append(self._path(run))
        self._wake()

    @_event
    def drop_activity(self) -> None:
        """Rocket League started again, the owner signed out or another account signed in: no transfer, no check and no
        listing of before is true any more. What the reader does with the files on disk goes on."""
        for run in self._runs.values():
            self._unclean(run)
            run.answered = False
            run.step = run.next = None
            run.matches = {guid: state for guid, state in run.matches.items() if state[0] in (SAVED, READ, UNREAD)}
            self._changed(run)

    @_event
    def retried(self) -> None:
        """A step of a close with no state of its own on the page failed or had to wait, and is tried again: a write of
        the run's row, or a fetch while another one runs. Runs that close together share the engine's threads."""
        for run in self._runs.values():
            self._unclean(run)

    @contextlib.contextmanager
    def other_reads(self):
        """The watch loop reads a file of no closing run: one that was there at its start, or a stored game again. A close
        that is open before the read, or that begins during it, waits for it and is no sample."""
        self._beside(1)
        try:
            yield
        finally:
            self._beside(-1)

    @_event
    def _beside(self, change: int) -> None:
        self._others += change
        for run in self._runs.values():
            self._unclean(run)

    # ------------------------------------------------------------ the fetch
    def _of(self, session_ids: Iterable[int]) -> list[_Run]:
        return [self._runs[sid] for sid in session_ids if sid in self._runs]

    @_event
    def step(self, session_ids: Iterable[int], step: str | None) -> None:
        """What the close fetch of these runs does now: CHECK, SIGN_IN_FAILED or CHECK_FAILED, or None once the match
        history answered. A CHECK after a failed sign-in is kept as CHECK_AGAIN."""
        for run in self._of(session_ids):
            if step in (SIGN_IN_FAILED, CHECK_FAILED):
                self._unclean(run)
                run.answered = False
            if step == CHECK:
                run.next = None  # The check that was due runs now
            again = step == CHECK and run.step in (SIGN_IN_FAILED, CHECK_AGAIN)
            run.step = CHECK_AGAIN if again else step
            self._changed(run)

    @_event
    def next_check(self, session_ids: Iterable[int], in_s: float | None, *, last: bool = False) -> None:
        """The next try of these runs' close fetch is due in `in_s` seconds (None: no more tries)."""
        for run in self._of(session_ids):
            run.next = None if in_s is None else (self._wall() + max(0.0, in_s), last)
            if in_s is not None:
                self._unclean(run)
            self._changed(run)

    @_event
    def not_listed(self, session_id: int, guids: Iterable[str], *, other_account: bool = False,
                   never: bool = False) -> None:
        """The match history answered without the replays of these matches of the run. `other_account`: they were
        played on another account, so this sign-in never brings them. `never`: no sign-in does (the match is too old for
        the history, or was cancelled)."""
        for run in self._of([session_id]):
            for guid in guids:
                self._put(run, guid, NONE if other_account or never else LATE)
                self._unclean(run)

    @_event
    def fetch_over(self, session_ids: Iterable[int]) -> None:
        """These runs' close fetch is done or gave up: no check is due."""
        for run in self._of(session_ids):
            run.step = run.next = None
            self._changed(run)

    @_event
    def answered(self, session_ids: Iterable[int], *, late: bool = False) -> None:
        """The match history answered: the downloads need no sign-in, so the game can start again. `late`: the list does
        not hold the match that just ended, so with the game open its replay waits for the next close. A failed check
        and a replay that has to be asked for once more take the answer back, until the next one."""
        for run in self._of(session_ids):
            run.answered, run.late = True, late
            self._changed(run)

    @_event
    def waiting(self, guids: Iterable[str]) -> None:
        """Listed with a file; the transfer waits for a free slot."""
        for guid in guids:
            self._all(guid, WAIT)

    @_event
    def transfer(self, guid) -> None:
        self._all(guid, GET)

    @_event
    def saved(self, guid) -> None:
        """The file is on disk. The watch loop may have it already, before this event of the pool thread: a match being
        read stays so."""
        key = norm(guid)
        for run in self._runs.values():
            if run.matches.get(key, ("",))[0] not in (READ, UNREAD):
                self._put(run, guid, SAVED)

    @_event
    def transfer_failed(self, guid) -> None:
        self._all(guid, DROPPED, clean=False)
        self._ask_again()

    @_event
    def transfer_put_off(self, guid) -> None:
        """A match started before the transfer: it waits for the next fetch."""
        self._all(guid, WAIT, clean=False)
        self._ask_again()

    # ------------------------------------------------------------ the reader
    @_event
    def reading(self, guid) -> None:
        """The parser starts on the file right after this. The page can hear of it only from a file written before."""
        self._open.add(norm(guid))
        for run in self._runs.values():
            run.files.add(norm(guid))
        self._all(guid, READ)
        if not self._runs or self._late:
            return
        change = self._changes
        self._turns += 1
        self._cv.notify_all()
        if not self._cv.wait_for(lambda: self._late or self._told >= change, READ_TURN_S):
            self._late = True
        self._turns -= 1

    @_event
    def read_failed(self, guid) -> None:
        """The first read of a file failed; the same file is read again once it is stable."""
        self._open.discard(norm(guid))
        self._all(guid, UNREAD, again=1, clean=False)

    @_event
    def copy_needed(self, guid) -> None:
        """The second read failed too and the file is set aside: the next fetch downloads the match once more."""
        self._all(guid, COPY, copy=1, again=0, clean=False)
        self._ask_again()

    @_event
    def read_over(self, guid) -> None:
        """The reader is done with the file, whatever the result: the database says what became of it."""
        key = norm(guid)
        self._open.discard(key)
        for run in self._runs.values():
            state = run.matches.get(key)
            if state is not None and state[0] == READ:
                del run.matches[key]
                self._changed(run)

    # ------------------------------------------------------------ memory
    def _all(self, guid, state: str, *, copy: int | None = None, again: int | None = None, clean: bool = True) -> None:
        for run in self._runs.values():
            self._put(run, guid, state, copy=copy, again=again)
            if not clean:
                self._unclean(run)

    def _ask_again(self) -> None:
        for run in self._runs.values():
            if run.answered:
                run.answered = False
                self._changed(run)

    def _unclean(self, run: _Run) -> None:
        """Something failed, waited or restarted: the rest of the close is no sample, and no sample measures it."""
        if run.clean:
            run.clean = False
            self._changed(run)

    def _put(self, run: _Run, guid, state: str, *, copy: int | None = None, again: int | None = None) -> None:
        key = norm(guid)
        if not key or (key not in run.matches and len(run.matches) >= MATCHES_MAX):
            return
        _was, had_copy, had_again = run.matches.get(key, (None, 0, 0))
        new = (state, had_copy if copy is None else copy, had_again if again is None else again)
        if run.matches.get(key) != new:
            run.matches[key] = new
            self._changed(run)

    def _changed(self, run: _Run) -> None:
        run.dirty = True
        self._changes += 1
        self._wake()

    # ------------------------------------------------------------ the writer
    def _wake(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._write_loop, name="backpost-replay-status", daemon=True)
            self._thread.start()
        self._cv.notify_all()

    def _due(self) -> bool:
        now = self._clock()
        return bool(self._gone or self._samples
                    or any(run.dirty or run.written_at is None or now - run.written_at >= RENEW_S
                           for run in self._runs.values()))

    def _write_loop(self) -> None:
        while True:
            with self._cv:
                if not self._runs and not self._gone and not self._samples:
                    self._thread = None
                    self._cv.notify_all()
                    return
                if not self._due():
                    self._cv.wait(1.0)
                    continue
                self._writing = True
                self._cv.wait_for(lambda: self._turns, SETTLE_S)
            try:
                self._write_once()
            finally:
                with self._cv:
                    self._writing = False
                    self._cv.notify_all()

    def _write_once(self) -> None:
        with self._cv:
            now, changes = self._clock(), self._changes
            gone, self._gone = self._gone, []
            samples, self._samples = self._samples, []
            texts = []
            for run in self._runs.values():
                if run.dirty or run.written_at is None or now - run.written_at >= RENEW_S:
                    run.dirty, run.written_at = False, now
                    texts.append((self._path(run), run.text(self._wall())))
        landed = [self._publish(path, text) for path, text in texts]
        with self._cv:
            self._told = changes
            if landed:
                self._late = not all(landed)
            followed = {self._path(run) for run in self._runs.values()}
            gone += [path for path, _text in texts if path not in followed]  # A stop did not wait for this write
            self._cv.notify_all()
        for path in gone:  # After the writes: a run that ended meanwhile is in _gone again for the next turn
            self._delete(path)
            self._delete(self._temp(path))
        if samples:  # Its fsync and its tries on a refused file are nothing a read waits for
            self._let_go()
        for total, seconds in samples:
            try:
                add_sample(total, seconds, path=self._times)
            except Exception as exc:
                warn("replays", exc, "replay times write", once="replay-times-write")

    def _let_go(self) -> None:
        """No read waits, now or later, until a write lands."""
        with self._cv:
            self._late = True
            self._cv.notify_all()

    def _refused(self, wait: float) -> None:
        """The pause before the next try on a file that something holds open."""
        self._let_go()
        self._pause.wait(wait)

    @staticmethod
    def _temp(path: Path) -> Path:
        return path.with_name(f"{path.name}.{os.getpid()}.tmp")

    def _publish(self, path: Path, text: str) -> bool:
        """Whole or not at all, with no fsync: after a power cut the file is an earlier engine's and is discarded. False
        when it was not written; a part of it does not stay."""
        from backpost import fsutil
        tmp = self._temp(path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(text, encoding="utf-8", newline="\n")
            fsutil.replace_with_retry(tmp, path, sleep=self._refused)
            return True
        except Exception as exc:
            self._let_go()
            warn("replays", exc, "replay status write", once="replay-status-write")
            self._delete(tmp)
            return False

    def _delete(self, path: Path) -> None:
        for wait in (0.02, 0.1, 0.5, None):  # The app may hold the file open for the moment of one read
            try:
                path.unlink(missing_ok=True)
                return
            except OSError as exc:
                if wait is None:
                    warn("replays", exc, "replay status delete", once="replay-status-delete")
                    return
                self._refused(wait)

    def flush(self, timeout: float = 5.0) -> bool:
        """Wait until every change so far is on the disk; False after `timeout` seconds."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while self._writing or self._gone or self._samples or any(run.dirty for run in self._runs.values()):
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.notify_all()
                self._cv.wait(min(left, 0.05))
        return True


TRACKER = Tracker()
