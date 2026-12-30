"""Watch mode: startup ingest, 2 s polling, the size-stable plus exclusive-open rule, per-file pipeline
call with resilience; the built-in replay fetch (always, signed in or not) and the
Rocket League run sessions (advance_sessions: close pipeline, the app's Session page).
The session is the Rocket League run, on every surface."""
from __future__ import annotations

import bisect
import os
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from backpost import brand
from backpost import backfill, db, focus, fsutil, leaks, live, livestream, opener, overlay, pipeline, timeutil
from backpost import launchlog, live_mmr, replay_progress, session_strip
from backpost.constants import NO_REPLAY_PLAYLISTS
from backpost.fsutil import can_open_exclusive  # compatibility re-export
from backpost.paths import demos_dir, dir_exists, replay_download_target, replay_watch_dirs
from backpost.replay_fetch import REFETCHED_KEY
from backpost.logutil import warn


FOLDER_MISSING_LINE = ("replay folder not found: {} (waiting for it; live and pill run; "
                       "replays start when it appears)")
FOLDER_FOUND_LINE = "replay folder found: {}"


class Watcher:
    """Tracks new .replay files in the replay folder, and in `extra_folders` (Backpost's own download folder or a
    folder chosen in Settings); poll_once returns those that became stable at that call.
    A missing folder is no error: poll_once returns nothing (one line) and, with `resolve`, looks the folder
    up again each poll until it exists (one line), then works as usual."""

    def __init__(self, folder, known: set[str], stable_seconds: float = 3.0, poll_seconds: float = 2.0,
                 first_sight_age: float = 1.0, overlay_enqueue=None, resolve=None, *, wall=None,
                 extra_folders=()):
        self.folder = Path(folder)
        self.extra_folders = [Path(f) for f in extra_folders]  # Read when they exist; a missing one is no fault
        self.wall = wall  # () -> the wall time a file's mtime is compared with; None: time.time() (tests inject it)
        self.resolve = resolve  # () -> the replay folder now (paths.demos_dir); None: `folder` only
        self.missing = False  # The folder was missing at the last check (its line was printed)
        self.known = known
        self.stable_seconds = stable_seconds
        self.poll_seconds = poll_seconds
        self.first_sight_age = first_sight_age
        self.overlay_enqueue = overlay_enqueue
        # path -> (size, mtime_ns, time of last change), or None when re-queued and not yet measured
        self.pending: dict[str, tuple[int, int, float] | None] = {}
        self.failed: set[str] = set()  # paths that already used their one retry
        self.ready_sig: dict[str, tuple[int, int]] = {}  # (size, mtime_ns) when the file was handed out
        self.last_arrival: float | None = None  # Poll time a new .replay was first seen
        self.notice = None  # ReplayNotice, set by run() when the live client is up
        self.fetcher = None  # The ReplayFetcher (watch mode); its `wrote(name)` files skip the settle wait
        self.fetcher_tracks_folder = True  # False: downloads go to the folder chosen in Settings, whatever folder `resolve` finds
        self._wake = threading.Event()

    def wake(self) -> None:
        """Wake the watch loop promptly (e.g. when a downloaded replay is saved)."""
        self._wake.set()

    def folder_ready(self) -> bool:
        """True when the replay folder exists. A missing folder prints FOLDER_MISSING_LINE once; while it
        is missing, `resolve` is asked again (Rocket League may create DemosEpic or Demos) and an existing answer
        becomes the folder, also for the fetcher. Its return prints FOLDER_FOUND_LINE once. Never raises."""
        try:
            here = fsutil.is_dir(self.folder)
        except OSError as exc:  # an unreadable folder counts as missing
            warn("watcher", exc, "replay folder check", once="watcher-folder-check")
            here = False
        if not here and self.resolve is not None:
            try:
                other = Path(self.resolve())
                if other != self.folder and fsutil.is_dir(other):
                    self.folder, here = other, True
                    self.pending.clear()
                    if self.fetcher is not None and self.fetcher_tracks_folder:
                        self.fetcher.demos_dir = other
            except Exception as exc:
                warn("watcher", exc, "replay folder lookup", once="watcher-folder-resolve")
        if here:
            if self.missing:
                self.missing = False
                print(FOLDER_FOUND_LINE.format(self.folder), flush=True)
            return True
        if not self.missing:
            self.missing = True
            print(FOLDER_MISSING_LINE.format(self.folder), flush=True)
        return False

    def poll_once(self, now: float) -> list[Path]:
        folders = [] if (self.resolve is not None or self.missing) and not self.folder_ready() else [self.folder]
        folders += [extra for extra in self.extra_folders
                    if dir_exists(extra, warn_module="watcher", warn_label="extra replay folder check",
                                  once="watcher-extra-folder-check")]
        if not folders:
            return []  # No folder yet; the next poll looks again
        seen: set[str] = set()
        ready: list[Path] = []
        fault: OSError | None = None
        for folder in folders:
            try:
                ready += self._poll_folder(folder, now, seen)
            except OSError as exc:  # The other folder is still read; this one's pending files keep their state
                if folder == self.folder:
                    fault = exc
                else:
                    warn("watcher", exc, "extra replay folder read", once="watcher-extra-folder-read")
                seen.update(key for key in self.pending if Path(key).parent == folder)
        for key in list(self.pending):
            if key not in seen:  # vanished before settling
                del self.pending[key]
        if fault is not None:
            if not ready:
                raise fault
            warn("watcher", fault, "replay folder read", once="watcher-folder-read")
        return ready

    def _poll_folder(self, folder: Path, now: float, seen: set[str]) -> list[Path]:
        """poll_once for one folder: its files that became stable now; the path of each file still waiting goes into
        `seen`. Raises OSError when the folder cannot be listed."""
        ready: list[Path] = []
        with os.scandir(folder) as it:
            entries = [e for e in it if e.name.lower().endswith(".replay")]
        prefix = str(folder / "_")[:-1]  # str(folder / name) == prefix + name: no Path per stored replay
        for entry in entries:
            key = prefix + entry.name
            if key in self.known:
                continue
            path = folder / entry.name
            seen.add(key)  # A transient stat error keeps the file pending, it is retried next poll
            try:
                if not entry.is_file():
                    continue
                st = os.stat(path)  # DirEntry.stat() is stale for open files on Windows
            except OSError:  # silent: a replay gone between listing and stat
                continue
            sig = (st.st_size, st.st_mtime_ns)
            if key not in self.pending:
                self.last_arrival = now
                pipeline._stage(self.overlay_enqueue, "new", None)
                if sig[0] > 0 and (self._fetched(entry.name)
                                   or (self.wall or time.time)() - st.st_mtime >= self.first_sight_age) \
                        and can_open_exclusive(path):
                    self.known.add(key)  # Already quiet and openable at first sight
                    self.ready_sig[key] = sig
                    ready.append(path)
                    seen.discard(key)
                    continue
                self.pending[key] = (*sig, now)
                print(f"NEW {entry.name} (waiting for the file to settle)", flush=True)
                continue
            state = self.pending[key]
            if state is None or state[:2] != sig:  # first measurement after a retry, or changed
                self.pending[key] = (*sig, now)
                continue
            if sig[0] > 0 and now - state[2] >= self.stable_seconds and can_open_exclusive(path):
                del self.pending[key]
                self.known.add(key)
                self.ready_sig[key] = sig
                ready.append(path)
        return ready

    def _fetched(self, name: str) -> bool:
        """The ReplayFetcher renamed this file into the folder (complete): no settle wait."""
        try:
            return self.fetcher is not None and bool(self.fetcher.wrote(name))
        except Exception as exc:
            warn("watcher", exc, "fetched check")
            return False

    @staticmethod
    def newest_of(ready: list[Path]) -> set[Path]:
        """The file of one batch that gets the debrief summary: the newest by mtime (none for an empty batch)."""
        if not ready:
            return set()
        return {max(ready, key=_mtime)}

    def still_stable(self, path) -> bool:
        """Re-check a handed-out file right before it is processed (it may have waited in a queue). True: same
        size/mtime and openable; False: not stable now, so it is back in `pending` (never skipped)."""
        key = str(path)
        try:
            st = os.stat(path)
            if (st.st_size > 0 and (st.st_size, st.st_mtime_ns) == self.ready_sig.get(key)
                    and can_open_exclusive(path)):
                return True
        except OSError:  # silent: transient: back to pending below, never dropped
            pass  # transient: back to pending below, never dropped
        self.known.discard(key)
        self.pending[key] = None  # measured again at the next poll, then stable_seconds must pass
        return False

    def has_failed(self, path) -> bool:
        """True once the file has used its one retry."""
        return str(path) in self.failed

    def on_failure(self, path, now: float) -> bool:
        """First failure: re-queue the file (it must become stable again) and return True.
        Any later failure: return False; the file stays handled and is never returned again."""
        key = str(path)
        if key in self.failed:
            self.known.add(key)
            return False
        self.failed.add(key)
        self.known.discard(key)
        self.pending[key] = None  # next poll records size/mtime, then stable_seconds must pass
        return True


def _mtime(path: Path) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:  # silent: a missing file sorts first
        return float("-inf")


def batch_order(ready: list[Path]) -> list[Path]:
    """Return a batch newest first, breaking mtime ties by descending path name."""
    return sorted(ready, key=lambda path: (_mtime(path), path.name), reverse=True)


def _process_safely(cfg, con, path: Path, outputs: bool, enqueue=None, on_early=None):
    """Any exception for one file -> one ERROR line, replays row marked skipped, the run continues. A row already
    'parsed' (game stored) is left 'parsed' instead; resume_parsed runs it again, at most RESUME_TRIES times.
    Returns the pipeline's GameResult, or None after an exception."""
    replay_progress.TRACKER.reading(path.stem)
    try:
        result = pipeline.process_game(cfg, con, path, outputs=outputs, overlay_enqueue=enqueue, on_early=on_early)
        _copy_to_stream(cfg, con, result, path)
        return result
    except Exception as exc:
        print(f"ERROR {path.name} {type(exc).__name__}: {exc}", flush=True)
        try:
            con.rollback()
            if db.replay_status(con, path) == "parsed":
                return None  # game stored: left 'parsed', resumed at the next watch start
            db.mark_replay(con, path, "skipped", f"error:{type(exc).__name__}", None)
            con.commit()
        except Exception as db_exc:
            print(f"ERROR {path.name} could not be marked: {type(db_exc).__name__}", flush=True)
    finally:
        replay_progress.TRACKER.read_over(path.stem)
    return None


def _copy_to_stream(cfg, con, result, path: Path) -> None:
    """A stored game whose match_guid has a live stream recording (finished or still .part) gets its .replay
    copied beside it as <stem>.replay. Never under playback (the owner's live-streams stay untouched). A
    failure logs one line and never fails the pipeline. A guid that may not be a file name part (it would be
    a glob pattern here) counts as no guid."""
    from backpost import playback
    from backpost.guids import safe_guid
    if playback.active():
        return
    try:
        if result is None or getattr(result, "game_id", None) is None:
            return
        row = con.execute("SELECT match_guid FROM games WHERE id = ?", (result.game_id,)).fetchone()
        guid = safe_guid(live.normalize_guid(row[0] if row else None))
        folder = Path(cfg.data_dir) / "live-streams"
        if not guid or not folder.is_dir():
            return
        for suffix in (".jsonl.gz", ".jsonl.part"):
            for stream in folder.glob(f"* {guid}{suffix}"):
                dest = folder / f"{stream.name[:-len(suffix)]}.replay"
                # Atomic copy; a copy cut short (size differs from the source) is redone
                if not dest.exists() or dest.stat().st_size != Path(path).stat().st_size:
                    fsutil.publish_copy(path, dest)
    except Exception as exc:
        print(f"live-stream: replay copy failed for {Path(path).name}: {type(exc).__name__}: {exc}", flush=True)


def _process_watched(cfg, con, path: Path, watcher: Watcher, enqueue=None, on_early=None):
    """Watch mode: the first failure (deferred parse error or exception) re-queues the file once;
    after that the normal skip/ERROR rules of _process_safely apply. Returns the GameResult or None."""
    if watcher.has_failed(path):
        result = _process_safely(cfg, con, path, outputs=True, enqueue=enqueue, on_early=on_early)
        # The second parse failure of a fetched file sets it aside for one more download. The path
        # leaves `known`, so the poll takes the file the fetch writes under the same name in this run.
        if (result is not None and str(result.reason or "").startswith("parse_error")
                and _set_aside_for_refetch(con, path)):
            watcher.known.discard(str(path))
            replay_progress.TRACKER.copy_needed(path.stem)
        return result
    replay_progress.TRACKER.reading(path.stem)
    try:
        result = pipeline.process_game(cfg, con, path, outputs=True, defer_parse_error=True,
                                       overlay_enqueue=enqueue, on_early=on_early)
    except Exception as exc:
        try:
            con.rollback()
        except Exception:  # silent: cleanup: rollback
            pass
        reason = f"{type(exc).__name__}: {exc}"
    else:
        if not result.reason.startswith("deferred:"):
            _copy_to_stream(cfg, con, result, path)
            replay_progress.TRACKER.read_over(path.stem)
            return result
        reason = result.reason[len("deferred:"):]
    watcher.on_failure(path, time.monotonic())  # first failure: always re-queued
    replay_progress.TRACKER.read_failed(path.stem)
    print(f"RETRY {path.name} {reason}", flush=True)
    return None


def _post_summary(panel, con, result, written, *, pending: bool = False, cfg=None) -> None:
    """The debrief payload of the newest game to the overlay, only while Rocket League is running."""
    if panel is None or result is None or not result.qualifying or result.game_id is None:
        return
    try:
        if opener.rl_running():
            debrief_path = getattr(result, "debrief_path", None)
            if debrief_path is not None and Path(debrief_path).is_file():
                panel.q.put(("debrief", str(debrief_path), result.game_id))
    except Exception as exc:
        print(f"overlay summary failed: {type(exc).__name__}", flush=True)


def _match_and_rl(client) -> bool:
    """True while the live client reports an active match phase (or when its phase cannot be read while connected)."""
    if client is None or not client.connected:
        return False
    try:
        return client.overlay_phase() in ("live", "countdown", "replay")
    except Exception as exc:
        warn("watcher", exc, "match phase", once="watcher-match-phase")
        return True  # Unreadable live phase while connected: protect play


def _in_freeplay(client) -> bool:
    """The live client says Free Play now (False without a client or on an error)."""
    try:
        return bool(client is not None and client.in_freeplay())
    except Exception as exc:
        warn("watcher", exc, "freeplay check", once="watcher-freeplay")
        return False


SESSION_ANALYSE_MAX_S = 30 * 60.0  # A fetched replay that never becomes a game stops blocking 'ready' after this
_analysing_since: dict[int, float] = {}  # rl_sessions id -> monotonic time first seen waiting on a fetched replay
_session_errors: set[str] = set()
_send_failed: dict[int, str] = {}  # rl_sessions id -> the state whose pipe send failed, or whose app_opened_at store failed after a send; tried again at the next state
_signal_lock = threading.RLock()  # Serialise on_exit (fetch thread) and advance_sessions (poll thread)
SESSION_NO_APP = f"session: the {brand.NAME} app did not answer; open Session in {brand.NAME} to see the summary"


def _signal_app(con, session_id: int, state: str) -> None:
    """Ask the Backpost app (once per session, across engine restarts: stored as rl_sessions.app_opened_at) to come to
    the front on the Session page; `state` is the run's state now. A failed send leaves app_opened_at NULL and is
    retried once the run reaches another state; a sent signal whose app_opened_at store fails is not sent again at
    that state either; one log line when no app answers. The signal carries whether the owner
    is signed in to Epic now (the app no longer shows it). Never sent while
    RocketLeague.exe runs: a 'fetching'/'analysing' run's next poll tries again; a 'ready' or
    'error' run is tried again by advance_sessions while it is the newest non-empty run. Never raises."""
    with _signal_lock:
        try:
            row = con.execute("SELECT app_opened_at FROM rl_sessions WHERE id = ?", (session_id,)).fetchone()
        except Exception as err:
            warn("watcher", err, "session read")
            return
        if row is None or row[0] is not None or _send_failed.get(session_id) == state:
            return
        try:
            with opener.fresh_checks():  # A guard: a fresh snapshot, not the shared poll answer
                up = opener.rl_up_or_unknown()
            if up:  # Never in front of a running (or unknown) Rocket League
                return
        except Exception as err:
            warn("watcher", err, "Rocket League running check")
            return  # An unknown answer does not send
        try:
            from backpost import epic
            signed_in = bool(epic.signed_in())
        except Exception as err:
            warn("watcher", err, "Epic sign-in check")
            signed_in = False
        try:
            from backpost import app_signal
            ok = app_signal.signal_session(session_id, signed_in=signed_in)
        except Exception as err:
            warn("watcher", err, "app signal")
            ok = False
        if not ok:
            _send_failed[session_id] = state
            print(SESSION_NO_APP, flush=True)
            return
        _send_failed.pop(session_id, None)
        try:
            con.execute("UPDATE rl_sessions SET app_opened_at = ? WHERE id = ?",
                        (timeutil.now_iso(), session_id))
            con.commit()
        except Exception as exc:
            _send_failed[session_id] = state
            print(f"session: {session_id} app_opened_at not stored {type(exc).__name__}: {exc}", flush=True)


def signal_closing(con, session_id: int) -> bool:
    """Signal the app as soon as Rocket League exits for an open non-empty run (before the close debounce
    ends). The app's Session page already renders a 'playing' row with Rocket League closed as state 'closing',
    so the user sees the session state within 2 s while the debounce, fetch, and parse run behind it.
    Empty runs (Free Play only) are not signalled. Never raises."""
    try:
        row = con.execute("SELECT started_at, state FROM rl_sessions WHERE id = ?", (session_id,)).fetchone()
    except Exception as exc:
        warn("watcher", exc, "closing session read")
        return False
    if row is None or row[1] != "playing":
        return False
    try:
        games = focus.run_games(con, row[0], None)
        live_only = focus.run_live_only(con, row[0], None)
    except Exception as exc:
        warn("watcher", exc, "closing session matches")
        return False
    if not games and not live_only:
        return False
    _signal_app(con, session_id, "closing")
    return True


def _on_rl_exit(db_path: str, session_id: int) -> None:
    """ReplayFetcher.on_exit handler (runs on the fetch thread, own connection). Never raises."""
    own = None
    try:
        own = db.connect(db_path, timeout=5.0)
        signal_closing(own, session_id)
    except Exception as exc:
        warn("watcher", exc, "session exit signal")
    finally:
        if own is not None:
            try:
                own.close()
            except Exception as exc:
                warn("watcher", exc, "session exit close")


def _on_rl_relaunch(db_path: str, session_id: int) -> None:
    """Rocket League relaunched inside the close debounce: clear an early 'closing' signal so the session
    will still open the app when Rocket League actually closes later, and tell the app to forget any prior front
    of this run. Never raises."""
    with _signal_lock:
        _send_failed.pop(session_id, None)
        own = None
        try:
            own = db.connect(db_path, timeout=5.0)
            own.execute("UPDATE rl_sessions SET app_opened_at = NULL WHERE id = ? AND state = 'playing'",
                        (session_id,))
            own.commit()
        except Exception as exc:
            warn("watcher", exc, "session relaunch reset")
        finally:
            if own is not None:
                try:
                    own.close()
                except Exception as exc:
                    warn("watcher", exc, "session relaunch close")
    _forget_front(session_id)


def _forget_front(session_id: int) -> None:
    """The app can bring this run's Session page to the front once more. Also ReplayFetcher.on_close_again, which resets
    app_opened_at itself. Never raises."""
    with _signal_lock:
        _send_failed.pop(session_id, None)
    try:
        from backpost import app_signal
        app_signal.signal_session_again(session_id)
    except Exception as exc:
        warn("watcher", exc, "app front reset signal")


SESSION_CLOSE_TRIES = 5  # A run whose close failed this many times in a row ends in 'error'
_close_failures: dict[int, int] = {}  # rl_sessions id -> consecutive failed closes in this process
_session_cv = threading.Condition()
_session_jobs: list[tuple] = []
_session_busy: set[int] = set()  # runs queued or closing now (never queued twice)
_session_thread: threading.Thread | None = None


def _session_ready(cfg, con, session_id: int, started_at, ended_at) -> None:
    """On the session worker: 'ready' committed, followed replays ended, ready line logged, then the app signalled.
    Raises on any failure (the caller counts it)."""
    con.execute("UPDATE rl_sessions SET state = 'ready' WHERE id = ?", (session_id,))
    con.commit()
    session_strip.end_followed(con, session_id, cfg)
    _say_ready(con, session_id, started_at, ended_at)
    _signal_app(con, session_id, "ready")


SESSION_READY_LINE = "session: run {} ready, {} games, {} s after Rocket League closed"


def _say_ready(con, session_id: int, started_at, ended_at) -> None:
    """One line the moment a run is 'ready' (the app's `app: session shown, ...` lines mark when the page
    opened, at the close fetch): its games and the seconds since the exit seen (rl_sessions.ended_at; "?" when
    unreadable). Never raises."""
    try:
        n = len(focus.run_games(con, started_at, ended_at))
        end = focus.stored_local(ended_at)
        now = datetime.fromisoformat(timeutil.now_iso())
        secs = f"{max(0.0, (now - end).total_seconds()):.0f}" if end is not None else "?"
        print(SESSION_READY_LINE.format(session_id, n, secs), flush=True)
    except Exception as exc:
        warn("watcher", exc, "session ready line", once="watcher-ready-line")


def _close_session(cfg, db_path: str, session_id: int, started_at, ended_at) -> None:
    """One run's close on the session worker's own connection; never raises. A failure is logged once per run and
    kind of error; the poll queues the run again, and after SESSION_CLOSE_TRIES failures in a row it is 'error'."""
    con = None
    try:
        con = db.connect(db_path, timeout=30.0)
        row = con.execute("SELECT state FROM rl_sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None or row[0] not in ("fetching", "analysing"):  # Already closed (or gone): no-op
            replay_progress.TRACKER.end(session_id)
            con.close()
            return
        _session_ready(cfg, con, session_id, started_at, ended_at)
        _close_failures.pop(session_id, None)
        con.close()
        _schedule_backup_after_close(cfg, db_path)
        launchlog.start_read(db_path)  # The game keeps ~5 days of logs; own thread, never raises
        return
    except Exception as exc:
        failed = exc
    try:
        if con is not None:
            con.rollback()
    except Exception:  # silent: cleanup: rollback
        pass
    replay_progress.TRACKER.retried()
    n = _close_failures[session_id] = _close_failures.get(session_id, 0) + 1
    key = f"{session_id}:{type(failed).__name__}"
    if key not in _session_errors:  # one line per session and kind of error
        _session_errors.add(key)
        print(f"session: {session_id} error {type(failed).__name__}: {failed}", flush=True)
    if n >= SESSION_CLOSE_TRIES and con is not None:
        try:
            con.execute("UPDATE rl_sessions SET state = 'error' WHERE id = ?", (session_id,))
            con.commit()
            replay_progress.TRACKER.end(session_id)
            _close_failures.pop(session_id, None)
            print(f"session: {session_id} analysis not finished after {n} tries; state error "
                  f"({type(failed).__name__}: {failed})", flush=True)
            _signal_app(con, session_id, "error")
        except Exception as exc:
            print(f"session: {session_id} error state not stored {type(exc).__name__}: {exc}", flush=True)
    if con is not None:
        try:
            con.close()
        except Exception:  # silent: cleanup: close
            pass


BACKUP_AFTER_CLOSE_DELAY_S = 10.0  # Wait for the Session page to load before copying the database
_backup_lock = threading.Lock()
_backup_timers: dict[int, object] = {}
_backup_timers_lock = threading.Lock()


def _start_backup_timer(delay_s: float, fn) -> threading.Timer:
    """Start one daemon timer for a delayed close backup (injectable in tests)."""
    timer = threading.Timer(delay_s, fn)
    timer.name = "backpost-close-backup"
    timer.daemon = True
    timer.start()
    return timer


def _schedule_backup_after_close(cfg, db_path: str) -> None:
    """Run _backup_after_close(cfg, db_path) once after BACKUP_AFTER_CLOSE_DELAY_S, off the session worker's
    path so the Session page loads first and the next run's close is not held up. Never raises."""
    done = threading.Event()
    holder: list = []

    def run_once() -> None:
        try:
            with _backup_lock:
                _backup_after_close(cfg, db_path)
        finally:
            done.set()
            with _backup_timers_lock:
                if holder:
                    _backup_timers.pop(id(holder[0]), None)

    try:
        timer = _start_backup_timer(BACKUP_AFTER_CLOSE_DELAY_S, run_once)
        with _backup_timers_lock:
            holder.append(timer)
            if not done.is_set():
                _backup_timers[id(timer)] = timer
    except Exception as exc:
        print(f"backup: schedule failed {type(exc).__name__}: {exc}", flush=True)


def cancel_pending_backups() -> None:
    """Cancel delayed close backups that have not started yet (engine shutdown; backup.catch_up covers them)."""
    with _backup_timers_lock:
        pending = list(_backup_timers.values())
        _backup_timers.clear()
    for timer in pending:
        try:
            timer.cancel()
        except Exception as exc:
            warn("watcher", exc, "backup timer cancel")


def _backup_after_close(cfg, db_path: str) -> None:
    """One backup per closed run, after its last report; never raises. Playback
    and the replica sandbox never copy (their data is not the owner's). Only while backup.enabled (a relative
    backup_dir is read against the database's folder, the data root)."""
    try:
        from backpost import backup, playback
        if playback.active() or os.environ.get("BACKPOST_REPLICA") == "1":
            return
        if not backup.enabled(cfg, os.path.dirname(os.path.abspath(db_path))):
            return
        backup.run(cfg, db_path)
    except Exception as exc:
        print(f"backup: failed {type(exc).__name__}: {exc}", flush=True)


def _queue_close(cfg, con, session_id: int, started_at, ended_at) -> None:
    """Hand a run that reached its close to the session worker (one daemon thread while closes are queued, one run
    at a time); a run already queued or closing is not queued again."""
    global _session_thread
    with _session_cv:
        if session_id in _session_busy:
            return
        _session_busy.add(session_id)
        _session_jobs.append((cfg, _db_path(con), session_id, started_at, ended_at))
        if _session_thread is None:
            _session_thread = threading.Thread(target=_session_worker, name="backpost-session", daemon=True)
            _session_thread.start()


def _session_worker() -> None:
    global _session_thread
    while True:
        with _session_cv:
            if not _session_jobs:
                _session_thread = None
                _session_cv.notify_all()
                return
            job = _session_jobs.pop(0)
        try:
            _close_session(*job)
        finally:
            with _session_cv:
                _session_busy.discard(job[2])
                _session_cv.notify_all()


def drain_sessions(timeout: float = 10.0) -> bool:
    """Wait until no run is queued or closing (True) or `timeout` seconds passed (False); watch stop calls it."""
    deadline = time.monotonic() + timeout
    with _session_cv:
        while _session_busy:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _session_cv.wait(remaining)
    return True


def advance_sessions(cfg, con, *, fetcher=None) -> None:
    """Close pipeline, one step per call from the watch loop: a run in
    'fetching' or 'analysing' (its close fetch done) waits as 'analysing' while a replay the close fetch wrote is not
    yet a game; then its close goes to the session worker: the run 'ready' (or 'error' after SESSION_CLOSE_TRIES failed
    closes). A run with no online match (no game, no live-only match) is 'empty'. The app is asked once to open the
    Session page as soon as the run is known not to be empty (including while still 'playing' inside the close debounce
    when `fetcher` reports an exiting run), and for a run with no match known yet while its replays are read, unless an
    earlier run with a match closes with it (ReplayFetcher._close_again): that one has the page, and the replays can be
    its own. The newest non-empty run, when it is 'ready' or 'error' and was never opened (its signal fell while Rocket
    League ran), is asked again on each poll; older runs never. Never raises."""
    from backpost import replay_fetch
    if fetcher is not None and callable(getattr(fetcher, "exiting_session_id", None)):
        try:
            exiting = fetcher.exiting_session_id()
        except Exception as exc:
            warn("watcher", exc, "exiting session check", once="watcher-exiting-session")
            exiting = None
        if exiting is not None:
            signal_closing(con, exiting)
    try:
        runs = con.execute("SELECT id, started_at, ended_at, state FROM rl_sessions "
                           "WHERE state IN ('fetching', 'analysing') ORDER BY id").fetchall()
    except Exception as exc:
        replay_progress.TRACKER.retried()
        if f"all:{type(exc).__name__}" not in _session_errors:
            _session_errors.add(f"all:{type(exc).__name__}")
            print(f"session: unavailable {type(exc).__name__}: {exc}", flush=True)
        return
    earlier = False  # A run before this one closes and has a match
    for sid, started_at, ended_at, state in runs:
        with _session_cv:
            if sid in _session_busy:  # Its close is queued or running on the session worker
                earlier = True
                continue
        try:
            games = focus.run_games(con, started_at, ended_at)
            live_only = focus.run_live_only(con, started_at, ended_at)
            known = bool(games or live_only)
            page, earlier = known or not earlier, earlier or known
            # close fetch still running: "Downloading replays". A 'fetching' run waits for its
            # close fetch even when no fetcher owns it yet (an engine restart); the fetcher moves it to 'analysing'
            if sid in replay_fetch.CLOSING or state == "fetching":
                if known:
                    _signal_app(con, sid, "fetching")
                continue
            nxt = con.execute("SELECT started_at FROM rl_sessions WHERE id > ? ORDER BY id LIMIT 1", (sid,)).fetchone()
            pending = focus.run_pending(con, ended_at, nxt[0] if nxt else None, started_at=started_at)
            if pending:
                since = _analysing_since.setdefault(sid, time.monotonic())
                if time.monotonic() - since < SESSION_ANALYSE_MAX_S:
                    if state != "analysing":
                        con.execute("UPDATE rl_sessions SET state = 'analysing' WHERE id = ?", (sid,))
                        con.commit()
                    if page:
                        _signal_app(con, sid, "analysing")
                    continue
                print(f"session: {len(pending)} fetched replay(s) not analysed; summary without them", flush=True)
            _analysing_since.pop(sid, None)
            if not known:
                con.execute("UPDATE rl_sessions SET state = 'empty' WHERE id = ?", (sid,))
                con.commit()
                replay_progress.TRACKER.end(sid)
                continue
            if games:  # The close (digest, report rewrites, 'ready') runs off the poll thread
                _queue_close(cfg, con, sid, started_at, ended_at)
            else:
                _signal_app(con, sid, "ready")
                con.execute("UPDATE rl_sessions SET state = 'ready' WHERE id = ?", (sid,))
                con.commit()
                replay_progress.TRACKER.end(sid)
        except Exception as exc:
            replay_progress.TRACKER.retried()
            key = f"{sid}:{type(exc).__name__}"
            if key not in _session_errors:  # one line per session and kind of error
                _session_errors.add(key)
                print(f"session: {sid} error {type(exc).__name__}: {exc}", flush=True)
    try:  # The newest non-empty run, 'ready' or 'error' and never opened, is asked again (once RL is closed)
        row = con.execute("SELECT id, state, app_opened_at FROM rl_sessions WHERE state != 'empty' "
                          "ORDER BY id DESC LIMIT 1").fetchone()
    except Exception as exc:
        if f"all:{type(exc).__name__}" not in _session_errors:
            _session_errors.add(f"all:{type(exc).__name__}")
            print(f"session: unavailable {type(exc).__name__}: {exc}", flush=True)
        return
    if row is None or row[1] not in ("ready", "error") or row[2] is not None:
        return
    with _session_cv:
        if row[0] in _session_busy:  # the session worker signals it itself
            return
    _signal_app(con, row[0], row[1])


def _db_path(con) -> str:
    return next((r[2] for r in con.execute("PRAGMA database_list") if r[1] == "main"), "") or brand.DB_NAME


REPLAY_WAIT_S = 300.0  # A match end with no new .replay within 5 min gets one notice
BUILTIN_WAIT_S = 120.0  # The built-in fetch's wait (with Rocket League closed; nothing while it runs)


def counted_match(state) -> bool:
    """A counted online match end: a match guid, the owner in it, not abandoned (ended early still counts) and not
    cancelled by the game, two players or more, not a private / offline / training / workshop / LAN playlist. The rule
    of the replay notice and the journal's first-game popup."""
    abandoned = (getattr(state, "no_contest", False)
                 or (getattr(state, "abandoned", False) and not getattr(state, "ended_early", False)))
    return bool(getattr(state, "match_guid", None) and getattr(state, "owner_team", None) is not None
                and not abandoned and (getattr(state, "player_count", 0) or 0) >= 2
                and getattr(state, "playlist_id", None) not in NO_REPLAY_PLAYLISTS)


def _journal_flags(path, read):
    """() -> {"enabled", "reminders"} of config.yaml at `path` through `read` (config.journal_at), read again only
    when the file's stamp (mtime, size) changes: the overlay asks each tick. A missing file reads as `read` gives."""
    held: list = [None, None]

    def flags() -> dict:
        try:
            st = Path(path).stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:  # silent: no file: `read` answers with the defaults (and names its own fault)
            stamp = None
        if held[1] is None or stamp is None or stamp != held[0]:
            held[0], held[1] = stamp, read(path)
        return held[1]
    return flags


def _journal_start(con, panel, client, cfg=None, config_path=None):
    """The journal's engine side (journal.Tracker). Always made and always hooked: the tracker asks
    `journal_enabled` and `journal_reminders` fresh on each check so a settings change applies without an engine
    restart. Only counted ranked matches (journal.RANKED_PLAYLISTS) queue the last reminder. None on a fault.
    Never raises."""
    try:
        from backpost import config, journal
        cfg_path = config_path or getattr(panel, "config_path", None)
        if cfg_path is not None:
            flags = _journal_flags(cfg_path, config.journal_at)
            enabled, reminders = (lambda: flags()["enabled"]), (lambda: flags()["reminders"])
        else:
            enabled = lambda: bool(getattr(cfg, "journal_enabled", True))
            reminders = lambda: bool(getattr(cfg, "journal_reminders", True))
        tracker = journal.Tracker(_db_path(con), reminders=reminders, enabled=enabled)
        if panel is not None and client is not None:
            def ended(state):
                if counted_match(state) and getattr(state, "playlist_id", None) in journal.RANKED_PLAYLISTS:
                    tracker.match_ended(state)
            client.match_end_hooks.append(ended)
            panel.journal = tracker
        return tracker
    except Exception as exc:
        warn("watcher", exc, "journal start")
        return None


def _red_notice_start(con, panel, client, cfg, fetcher=None) -> None:
    """The red notice over the game (red_notice.RedNotice) and its rules, each with its own hooks. `fetcher`: the built-in
    ReplayFetcher, None under playback. Never raises."""
    if panel is None or client is None:
        return
    try:
        from backpost import red_notice, replay_limit
        last_close = None if fetcher is None else fetcher.last_close
        limit = replay_limit.ReplayLimit(replay_limit.reader(_db_path(con), cfg, last_close))
        client.match_end_hooks.append(limit.match_ended)
        panel.red = red_notice.RedNotice([limit])
    except Exception as exc:
        warn("watcher", exc, "red notice start")


def _journal_day(tracker) -> None:
    """Each watch-loop turn: the shared Rocket League check (opener.rl_running; an unknown answer is not
    "ran") marks the day for the journal. Never raises."""
    if tracker is None:
        return
    try:
        tracker.mark_day(bool(opener.rl_running()) and not opener.rl_last_unknown())
    except Exception as exc:
        warn("watcher", exc, "journal day", once="watcher-journal-day")


class ReplayNotice:
    """The live client reports each match end (match_ended, live thread); tick (watch loop) prints
    when no new .replay was seen within the wait. With the built-in fetch (`builtin`): one line per match it
    did not get (held while Rocket League runs or a close fetch is owed, until the fetcher saw the exit
    and finished that close). While signed out nothing
    is said for a missing replay; without the built-in
    fetch (playback) nothing either. Only the owner's online matches count: a
    match the owner was not seen in, a lone player, an abandoned match (ended early still counts) or a
    private / offline / training playlist is ignored (Free Play has no MatchGuid and never ends a match)."""

    def __init__(self, cfg=None, wait_s: float = REPLAY_WAIT_S, clock=time.monotonic, wall=time.time,
                 log=print, builtin: bool = False, rl_running=None, fetcher=None,
                 arrived=None):
        self.cfg = cfg
        self.builtin = builtin  # Signed in to Epic, the built-in fetch delivers replays
        self.wait_s = BUILTIN_WAIT_S if builtin else wait_s  # 120 s, below REPLAY_WAIT_S
        self.rl_running = rl_running  # () -> bool; None = opener.rl_running
        self.fetcher = fetcher  # The built-in ReplayFetcher (its close state), or None
        # (guid) -> its own replay is here; None = the fetcher's arrived (no fetcher: any new .replay)
        self.arrived = arrived if arrived is not None else (fetcher.arrived if fetcher is not None else None)
        self.clock = clock
        self.wall = wall
        self.log = log
        self._lock = threading.Lock()
        self._due: dict[str, tuple[float, str]] = {}  # match guid -> (monotonic end, "HH:MM")
        self._seen: set[str] = set()  # every guid already reported or settled: at most one notice per match

    def match_ended(self, state) -> None:
        guid = getattr(state, "match_guid", None)
        if not counted_match(state):
            return
        if self.builtin and self._other_account(state):
            return  # The built-in fetch cannot fetch another account's match (the fetcher logs it)
        with self._lock:
            if guid in self._seen:
                return
            self._seen.add(guid)
            self._due[guid] = (self.clock(), time.strftime("%H:%M", time.localtime(self.wall())))

    @staticmethod
    def _other_account(state) -> bool:
        """The owner id seen in the match is not the signed-in Epic account; False when unknown."""
        try:
            from backpost import epic, live
            entry = state.owner_entry({"Players": getattr(state, "players", None) or []})
            seen = live.primary_to_player_id(entry.get("PrimaryId")) if entry else ""
            raw = str((epic.account() or {}).get("account_id") or "").strip()
            if not seen or not raw:
                return False
            account = raw if raw.startswith("Epic:") else f"Epic:{raw}"
            return seen.lower() != account.lower()
        except Exception as exc:
            warn("watcher", exc, "account check")
            return False

    def tick(self, last_arrival: float | None) -> list[str]:
        """Settle due matches: a .replay first seen at or after a match's end clears it (with `arrived`,
        only the match's own replay does); one past the wait is reported. With the built-in
        fetcher, a match past its wait stays due while Rocket League runs or a close fetch is owed or retrying, and
        is reported only if that close did not deliver it. Returns the printed lines; never raises."""
        now, late = self.clock(), []
        with self._lock:
            if not self._due:
                return []
        hold = self.builtin and self.fetcher is not None and self._close_owed()
        if hold:
            return []
        with self._lock:
            for guid, (ended, hhmm) in list(self._due.items()):
                if self.arrived is not None:
                    try:
                        here = bool(self.arrived(guid))
                    except Exception as err:
                        warn("watcher", err, "arrival check", once="watcher-notice-arrived")
                        here = False
                else:
                    here = last_arrival is not None and last_arrival >= ended
                if here:
                    del self._due[guid]
                elif now - ended >= self.wait_s:
                    del self._due[guid]
                    late.append(hhmm)
        if late and self.builtin and self._rl_running():
            return []  # The built-in fetch runs once Rocket League closes; the match is settled silently
        if late and self.builtin and self._signed_out():
            return []  # Signed out, nothing is said
        if self.builtin:
            lines = [f"No replay for the match that ended at {hhmm} - the built-in replay fetch did not get it "
                     f"(Settings > Replay download)" for hhmm in late]
        else:
            lines = []  # No "no replay source" line
        for line in lines:
            try:
                if self.log is print:  # An engine-log line only
                    print(line, flush=True)
                elif self.log is not None:
                    self.log(line)
            except Exception as exc:
                print(f"replay notice failed: {type(exc).__name__}", flush=True)
        return lines

    def _close_owed(self) -> bool:
        """Rocket League runs, or the fetcher's first fetch after it closed has not finished."""
        if self._rl_running():
            return True
        try:
            return bool(self.fetcher.closing())
        except Exception as exc:
            warn("watcher", exc, "close check", once="watcher-close-owed")
            return True

    def _signed_out(self) -> bool:
        """The fetcher's last fetch found no Epic sign-in (without a fetcher: no tokens on disk now)."""
        try:
            if self.fetcher is not None:
                return bool(getattr(self.fetcher, "signed_out", False))
            from backpost import epic
            return not epic.signed_in()
        except Exception as exc:
            warn("watcher", exc, "sign-out check", once="watcher-signed-out")
            return False

    def waiting(self) -> bool:
        """True while any match end is waiting for its replay or notice timer."""
        with self._lock:
            return bool(self._due)

    def _rl_running(self) -> bool:
        """Rocket League is running; an exception or unknown counts as running."""
        try:
            probe = self.rl_running if self.rl_running is not None else opener.rl_up_or_unknown
            result = probe()
            return True if result is None else bool(result)
        except Exception as exc:
            warn("watcher", exc, "Rocket League running check", once="watcher-notice-rl")
            return True


RL_EXIT_POLL_S = 5.0  # After a ws drop with Rocket League still up, how often to re-check that it runs


def _connection_hook(stream):
    """The live client's on_connection. A disconnect is RL exit only when opener.rl_running() is False: then the
    live-stream recording ends. A ws drop with RL still up keeps it. The factory starts one daemon RL-run tracker
    for the whole watch mode that polls opener.rl_running() every RL_EXIT_POLL_S, so an RL exit ends the run even
    when the Stats API never connected; gone() runs once per exit on either path.
    The returned hook's close() halts the tracker (run()'s finally), as does dropping the last reference to the hook."""
    if stream is None:
        return None
    lock = threading.Lock()
    running = [None]  # None until the first poll; True while RL runs, False once it exited
    halt = threading.Event()

    def gone():
        stream.end("rl_exit")

    def exited():  # under lock: the RL exit's once-path (tracker edge or hook(False) with RL gone)
        if running[0] is not False:
            running[0] = False
            gone()

    def track():
        while not halt.wait(RL_EXIT_POLL_S):  # read from the module each iteration
            with lock:  # sampled under the lock, as hook does: no stale sample after a hook(False) exit
                if halt.is_set():
                    return
                try:  # Unknown (unreadable process list) is running, never an exit
                    now = bool(opener.rl_up_or_unknown())
                except Exception as exc:
                    warn("watcher", exc, "Rocket League running check", once="watcher-hook-rl")
                    now = True
                if now:
                    running[0] = True
                elif running[0] is True:
                    exited()
                else:
                    running[0] = False  # RL was never seen running (or already gone): no edge

    def hook(on):
        with lock:
            if on:
                running[0] = True
                return
            try:  # Unknown is not closed (and never raises here); the tracker sees the real exit
                gone_now = not opener.rl_up_or_unknown()
            except Exception as exc:
                warn("watcher", exc, "Rocket League running check", once="watcher-hook-off-rl")
                gone_now = False
            if gone_now:
                exited()

    def close():
        halt.set()

    hook.close = close
    import weakref
    weakref.finalize(hook, halt.set)  # a hook nobody holds any more (live never started) can never be closed: halt
    threading.Thread(target=track, name="backpost-rl-exit-poll", daemon=True).start()
    return hook


def _start_live(cfg, con, panel=None):
    """Start the Stats API live thread (config live); never raises."""
    if not getattr(cfg, "live", True):
        return None
    stream = None
    try:
        db_path = _db_path(con)
        from backpost import playback
        if getattr(cfg, "live_record", False) and not playback.active():  # Never under playback
            stream = livestream.StreamWriter(Path(cfg.data_dir) / "live-streams")
        hook = _connection_hook(stream)
        return live.start(cfg, db_path, overlay=panel, on_connection=hook, stream=stream)
    except Exception as exc:
        if stream is not None:
            stream.stop()
        print(f"live: not started: {type(exc).__name__}: {exc}", flush=True)
        return None


SIGNED_OUT_START = "replays: fetcher started signed out; sign in in Settings"


def _wire_live_wake(client, fetcher) -> None:
    """Wake the ReplayFetcher immediately when the Stats API WebSocket connects or disconnects,
    preserving any existing on_connection hook and its close() method."""
    prev = getattr(client, "on_connection", None)

    def on_conn(on):
        try:
            if prev is not None:
                prev(on)
        finally:
            wake = getattr(fetcher, "wake", None)
            if callable(wake):
                wake()

    if callable(getattr(prev, "close", None)):
        on_conn.close = prev.close
    client.on_connection = on_conn


def _start_replay_fetch(cfg, con, folder, client, on_saved=None):
    """The built-in replay fetch thread (watch mode), never fetching while the live client says in-match.
    Never raises; None when it cannot start. It starts whether or not the owner
    is signed in to Epic (one line when not) and reads the sign-in at every fetch, so a later sign-in needs no
    restart; it also tracks the Rocket League runs (rl_sessions). Never under playback."""
    from backpost import playback
    if playback.active():  # The replay arrives as the playback's copy into the sandbox demos folder
        print("replays: fetch not used (playback)", flush=True)
        return None
    try:
        from backpost import epic
        signed_in = bool(epic.signed_in())
    except Exception as err:
        warn("watcher", err, "Epic sign-in check")
        signed_in = False
    try:
        from backpost import replay_fetch
        db_path = _db_path(con)
        fetcher = replay_fetch.ReplayFetcher(cfg, folder, db_path)
        fetcher.in_match = lambda: _match_and_rl(client) and not _in_freeplay(client)
        fetcher.on_exit = lambda sid: _on_rl_exit(db_path, sid)
        fetcher.on_relaunch = lambda sid: _on_rl_relaunch(db_path, sid)
        fetcher.on_close_again = _forget_front
        if on_saved is not None:
            fetcher.on_saved = on_saved
        if client is not None:
            fetcher.rl_running = lambda: bool(client.connected) or opener.rl_running_strict()
            fetcher.live_up = lambda: bool(client.connected)  # A connect opens the run row at the next tick
            _wire_live_wake(client, fetcher)
        fetcher.signed_out = not signed_in  # the first fetch that finds a sign-in logs it
        started = fetcher.start()
    except Exception as exc:
        print(f"replays: fetch not started: {type(exc).__name__}: {exc}", flush=True)
        return None
    if not signed_in:
        print(SIGNED_OUT_START, flush=True)
    return started


def _start_epic_keepalive():
    """The Epic keep-alive thread (epic.KeepAlive): refreshes the stored sign-in before the refresh token nears
    its end, while the engine runs. Not under playback (no Epic there); the replica sandbox runs it through its fake
    token answer (BACKPOST_FAKE_EPIC). Never raises; None when it cannot start."""
    from backpost import playback
    if playback.active():
        print("epic: keep-alive not used (playback)", flush=True)
        return None
    try:
        from backpost import epic
        return epic.KeepAlive().start()
    except Exception as exc:
        print(f"epic: keep-alive not started: {type(exc).__name__}: {exc}", flush=True)
        return None


def _start_replay_share(con):
    """The thread that sends new ranked replays to ballchasing.com after the player's yes in Settings
    (replay_share.Sharer); without a yes it only looks for one. Not under playback. Never raises; None when it cannot
    start."""
    from backpost import playback
    if playback.active():
        return None
    try:
        from backpost import replay_share
        return replay_share.Sharer(_db_path(con)).start()
    except Exception as exc:
        warn("watcher", exc, "replay share not started")
        return None


# No rank-median worker. The engine no longer copies rank_medians.json into rank_benchmarks: no surface reads
# those rows (every band value comes from the stat site's computed stats, benchmarks.own_reference).


RESUME_TRIES = 3  # A 'parsed' game whose resume failed this many times is closed without its report
RESUME_GAVE_UP = "report failed"  # The replays reason of such a game (was "coach failed"; old rows keep it)


def resume_parsed(cfg, con) -> int:
    """Watch start: every replay left 'parsed' (stored, but its report failed) gets its report,
    then is marked 'game'; a failure prints ERROR and stays 'parsed'.
    Each run is counted in replays.resume_tries, committed before the run (a crash mid-run counts). A run that
    fails with the count at RESUME_TRIES or more marks the row 'game' with the reason RESUME_GAVE_UP and prints one
    'report gave up' line; the game and its stats stay and later starts do not run it. A game
    on the media queue is skipped before its counter is read or touched.
    The stored count is checked before the run. A 'parsed' row already at RESUME_TRIES or more
    (every counted run was killed before the give-up mark, or repair_unreported re-queued it after a give-up) is
    marked 'game' / RESUME_GAVE_UP, committed, and prints the 'report gave up' line; the pipeline does not run and
    the counter is not raised. Returns the number of games run; a game closed by the check is not counted."""
    paths = db.parsed_paths(con)
    ran = 0
    for p in paths:
        stored, game_id = db.resume_tries(con, p)
        if stored >= RESUME_TRIES:  # Already tried the cap's worth; close it without another run
            db.mark_replay(con, p, "game", RESUME_GAVE_UP, game_id)
            con.commit()
            print(f"report gave up: {Path(p).name} after {RESUME_TRIES} tries", flush=True)
            continue
        tries, game_id = db.add_resume_try(con, p)
        con.commit()
        _process_safely(cfg, con, Path(p), outputs=True)
        ran += 1
        if tries >= RESUME_TRIES and db.replay_status(con, p) == "parsed":
            db.mark_replay(con, p, "game", RESUME_GAVE_UP, game_id)
            con.commit()
            print(f"report gave up: {Path(p).name} after {RESUME_TRIES} tries", flush=True)
    return ran


FRESH_FETCH_S = 24 * 3600.0  # A replay fetched this recently is new, not historical
REPLAY_TMP_MAX_AGE_S = 600.0  # A fetch's temp file older than this is left over
BAD_REPLAY_MAX_AGE_S = 7 * 24 * 3600.0  # At start, an older set-aside .replay.bad goes if its second download is there
REFETCHED_AT_KEY = "refetched_at:{}"  # meta key per set-aside guid: UTC ISO time the .bad copy was made
_OWN_REPLAY_TMP_RE = re.compile(
    r"^(?:[A-Za-z0-9_-]+\.backpost-|[0-9a-f]{32}\.)\d+-\d+\.replay\.tmp$", re.IGNORECASE)


def _fetched_split(con) -> tuple[set[str], set[str]]:
    """(unready_run, fresh_all) lower-case file names from fetched_replays:
    `unready_run`: fetched in a run (the latest rl_sessions row started at or before fetched_at) that exists and
    is not in db.RUN_CLOSED; `fresh_all`: fetched in a run that exists and is not in db.RUN_CLOSED, or within
    FRESH_FETCH_S.
    Raises on DB errors."""
    if con is None:
        return set(), set()
    runs = []
    for started_at, state in con.execute("SELECT started_at, state FROM rl_sessions").fetchall():
        start = focus.stored_local(started_at)
        if start is not None:
            runs.append((start, state))
    runs.sort(key=lambda r: r[0])
    run_starts = [start for start, _state in runs]
    now = datetime.now().astimezone()
    unready: set[str] = set()
    fresh: set[str] = set()
    for guid, fetched_at, path in con.execute("SELECT guid, fetched_at, path FROM fetched_replays").fetchall():
        when = focus.stored_local(fetched_at)
        if when is None:
            continue
        idx = bisect.bisect_right(run_starts, when) - 1
        run = runs[idx][1] if idx >= 0 else None
        is_unready = run is not None and run not in db.RUN_CLOSED
        is_fresh = is_unready or (now - when).total_seconds() < FRESH_FETCH_S
        if not (is_unready or is_fresh):
            continue
        names = []
        if guid:
            names.append(f"{guid}.replay".lower())
        if path:
            names.append(Path(str(path).replace("\\", "/")).name.lower())
        if is_unready:
            unready.update(names)
        if is_fresh:
            fresh.update(names)
    return unready, fresh


def _fresh_fetched(con) -> set[str]:
    """Lower-case file names of fetched replays that are new work, not history: the run they were
    fetched in (the latest rl_sessions row started at or before fetched_at) is not closed (db.RUN_CLOSED), or they
    were fetched within FRESH_FETCH_S. Never raises."""
    try:
        return _fetched_split(con)[1]
    except Exception as exc:
        print(f"startup: fetched replays unreadable ({type(exc).__name__})", flush=True)
        return set()


def folder_replays(folder: Path) -> set[str]:
    """The .replay files of the folder as the startup scan reads them (str of each path). Raises OSError."""
    return {str(p) for p in Path(folder).glob("*.replay") if p.is_file()}


def startup_unknown(folder: Path, known: set[str], con=None, *, replays: set[str] | None = None) -> set[str]:
    """The .replay files in the folder at watch start that `replays` does not know. They are not processed
    here: they enter the watcher's one stable-file queue like any new file and are stored.
    With `con`, a file the built-in fetch wrote for a run not yet closed (or fetched < 24 h ago) is
    left out: it is new work (e.g. an engine restart during the close) and takes the normal path."""
    try:
        unknown = (folder_replays(folder) if replays is None else set(replays)) - known
    except OSError as exc:
        warn("watcher", exc, "startup scan")
        return set()
    fresh = _fresh_fetched(con) if unknown else set()
    return {p for p in unknown if Path(p).name.lower() not in fresh}


def sweep_replay_temps(folder: Path, older_than_s: float = REPLAY_TMP_MAX_AGE_S) -> int:
    """Watch start deletes only Backpost's own leftover *.replay.tmp files older than `older_than_s`
    in the demos folder, skipping unrelated tools' files and active writers; returns how many. Never raises."""
    removed = 0
    cutoff = time.time() - older_than_s
    try:
        temps = list(Path(folder).glob("*.replay.tmp"))
    except OSError as err:
        warn("watcher", err, "temp sweep")
        return 0
    for path in temps:
        if _OWN_REPLAY_TMP_RE.fullmatch(path.name) is None:
            continue
        try:
            if path.is_file() and path.stat().st_mtime < cutoff and can_open_exclusive(path):
                path.unlink()
                removed += 1
        except OSError as exc:
            print(f"temp not removed: {path.name}: {type(exc).__name__}", flush=True)
    return removed


def sweep_bad_replays(con, older_than_s: float = BAD_REPLAY_MAX_AGE_S) -> int:
    """Watch start removes Backpost's own old *.replay.bad files named by refetched:{guid} meta rows,
    counting `older_than_s` from the set-aside time (refetched_at:{guid}, else fetched_at; never file mtime).
    One without its second download beside it is the only copy of that match and stays, however old.
    Leaves foreign .bad files untouched. Returns how many were removed. Never raises."""
    from datetime import timezone
    if con is None:
        return 0
    prefix = REFETCHED_KEY.format("")
    at_prefix = REFETCHED_AT_KEY.format("")
    cutoff = time.time() - older_than_s
    removed = 0
    try:
        rows = con.execute("SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
                           (len(prefix), prefix)).fetchall()
        at_rows = dict(con.execute("SELECT key, value FROM meta WHERE substr(key, 1, ?) = ?",
                                   (len(at_prefix), at_prefix)).fetchall())
    except Exception as err:
        warn("watcher", err, "bad replay sweep")
        return 0
    for key, value in rows:
        guid = str(key)[len(prefix):]
        fetched_at, sep, copy = str(value or "").partition("|")
        if not sep or not copy:
            continue
        stamp_text = at_rows.get(REFETCHED_AT_KEY.format(guid)) or fetched_at
        try:
            when = datetime.fromisoformat(stamp_text)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when.timestamp() >= cutoff:
                continue
        except ValueError as exc:
            warn("watcher", exc, f"bad replay timestamp {guid}", once="watcher-bad-replay-time")
            continue
        path = Path(copy)
        try:
            if path.is_file() and path.with_suffix("").is_file() and can_open_exclusive(path):
                path.unlink()
                removed += 1
        except OSError as exc:
            print(f"bad replay not removed: {path.name}: {type(exc).__name__}", flush=True)
    return removed


REPAIR_KEY = "repair_requeued:{}"  # meta key per game re-queued by repair_unreported (at most once)
REPAIR_STOP_WAIT_S = 10.0  # Watch stop waits at most this long for the repair thread


def repair_unreported(cfg, con, log=print, reports_dir="reports") -> list[int]:
    """Re-queue the games an engine restart stored without their report:
    the replay has a fetched_replays row, the game is inside a closed Rocket League run (focus.run_games) and it has
    no published debrief (<reports_dir>/debrief/<game id>.json).
    Each goes through pipeline.process_game(outputs=True) (its replays row is set 'parsed', so the
    pipeline resumes it: no parse, the debrief) and logs one line. Idempotent: a game is re-queued at most once (meta
    row). Returns the re-queued game ids, oldest id first. Never raises."""
    def say(line):
        try:
            if log is print:
                print(line, flush=True)
            elif log is not None:
                log(line)
        except Exception:  # silent: the log line itself failed: nowhere else to report
            pass

    try:
        fetched = {"".join(ch for ch in str(g or "") if ch.isalnum()).upper()
                   for (g,) in con.execute("SELECT guid FROM fetched_replays").fetchall()}
        fetched.discard("")
        if not fetched:
            return []
        windows = []
        for started_at, ended_at in con.execute(
                "SELECT started_at, ended_at FROM rl_sessions WHERE state != 'playing' AND ended_at IS NOT NULL "
                "ORDER BY id").fetchall():
            start, end = focus.stored_local(started_at), focus.stored_local(ended_at)
            if start is not None and end is not None:
                windows.append((start, end + focus.RUN_END_PAD))
        if not windows:
            return []
        published = Path(reports_dir) / "debrief"
        playlists = getattr(cfg, "playlists", None)
        picked = []
        for gid, played_at, match_guid, path, playlist_id in con.execute(
                "SELECT id, played_at, match_guid, path, playlist_id FROM games "
                "WHERE match_guid IS NOT NULL AND path IS NOT NULL ORDER BY id").fetchall():
            guid = "".join(ch for ch in str(match_guid or "") if ch.isalnum()).upper()
            if not guid or guid not in fetched or not path or (published / f"{gid}.json").is_file():
                continue
            if playlists and playlist_id not in playlists:
                continue
            when = focus.try_local(played_at)
            if when is None or not any(start <= when <= end for start, end in windows):
                continue
            if leaks._get_meta(con, REPAIR_KEY.format(gid)) is not None:
                continue
            picked.append((int(gid), path))
    except Exception as exc:
        say(f"repair: unavailable {type(exc).__name__}: {exc}")
        return []
    done = []
    for gid, path in picked:
        try:
            leaks._set_meta(con, REPAIR_KEY.format(gid), timeutil.now_iso())
            if db.replay_status(con, path) != "parsed":
                db.mark_replay(con, path, "parsed", None, gid)
            con.commit()
            say(f"repair: re-queued game {gid}")
            done.append(gid)
            pipeline.process_game(cfg, con, Path(path), outputs=True)
        except Exception as exc:
            try:
                con.rollback()
            except Exception:  # silent: cleanup: rollback
                pass
            say(f"repair: game {gid} error {type(exc).__name__}: {exc}")
    return done


def _start_repair(cfg, con):
    """Run repair_unreported off the watch start path. The database path is resolved on the calling
    thread (a sqlite connection belongs to its thread); an in-memory database keeps the repair inline. Otherwise a
    daemon thread 'backpost-repair' runs it on its own connection and is returned. Never raises."""
    try:
        path = _db_path(con)
        if path == "":
            repair_unreported(cfg, con)
            return None

        def work():
            own = None
            try:
                own = db.connect(path, timeout=30.0)
                repair_unreported(cfg, own)  # module global, looked up at call time
            except Exception as exc:
                try:
                    print(f"repair: unavailable {type(exc).__name__}: {exc}", flush=True)
                except Exception:  # silent: the log line itself failed: nowhere else to report
                    pass
            finally:
                if own is not None:
                    try:
                        own.close()
                    except Exception:  # silent: cleanup: close
                        pass

        thread = threading.Thread(target=work, name="backpost-repair", daemon=True)
        thread.start()
        return thread
    except Exception as exc:
        try:
            print(f"repair: unavailable {type(exc).__name__}: {exc}", flush=True)
        except Exception:  # silent: the log line itself failed: nowhere else to report
            pass
        return None


PARSER_VERSION_KEY = "subtr_actor_version"


def _parser_version() -> str | None:
    try:
        import importlib.metadata
        return importlib.metadata.version("subtr-actor-py")
    except Exception as exc:
        warn("watcher", exc, "parser version")
        return None


def _requeue_parse_errors(con) -> int:
    """meta stores the installed subtr_actor version; when it changed since the last watch
    start, 'skipped' replays with a parse_error reason whose file still exists lose their row (one log line) so
    the startup queue takes them again. Never raises; returns the number re-queued."""
    try:
        version = _parser_version()
        if version is None:
            return 0
        row = con.execute("SELECT value FROM meta WHERE key = ?", (PARSER_VERSION_KEY,)).fetchone()
        if row is not None and row[0] == version:
            return 0
        paths = [p for p, in con.execute("SELECT path FROM replays WHERE status = 'skipped' "
                                         "AND reason LIKE 'parse_error%'") if p and fsutil.is_file(p)]
        con.executemany("DELETE FROM replays WHERE path = ?", [(p,) for p in paths])
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (PARSER_VERSION_KEY, version))
        con.commit()
        if paths:
            print(f"replays: parser is now {version}; {len(paths)} unreadable replays queued again", flush=True)
        return len(paths)
    except Exception as exc:
        try:
            con.rollback()
        except Exception:  # silent: cleanup: rollback
            pass
        print(f"replays: requeue failed: {type(exc).__name__}: {exc}", flush=True)
        return 0


ZERO_LENGTH_REASON = "too short: 0s < 180s"  # The old reason for a header without TotalSecondsPlayed
ZERO_LENGTH_KEY = "zero_length_requeued:{}"  # meta key per replay path re-queued (at most once)


def _requeue_zero_length(con) -> int:
    """'skipped' replays with reason exactly 'too short: 0s < 180s' whose file still exists lose their
    row (one log line with the count) so the startup queue judges them by play seconds; each path at most once, so a
    later start is a no-op. Never raises; returns the number re-queued."""
    try:
        rows = con.execute("SELECT path FROM replays WHERE status = 'skipped' AND reason = ?",
                           (ZERO_LENGTH_REASON,)).fetchall()
        paths = []
        for p, in rows:
            if not p or not Path(p).is_file():
                continue
            if con.execute("SELECT 1 FROM meta WHERE key = ?", (ZERO_LENGTH_KEY.format(p),)).fetchone():
                continue
            paths.append(p)
        con.executemany("DELETE FROM replays WHERE path = ?", [(p,) for p in paths])
        con.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '1')",
                        [(ZERO_LENGTH_KEY.format(p),) for p in paths])
        con.commit()
        if paths:
            print(f"replays: {len(paths)} replays without a length header queued again", flush=True)
        return len(paths)
    except Exception as exc:
        try:
            con.rollback()
        except Exception:  # silent: cleanup: rollback
            pass
        print(f"replays: zero-length requeue failed: {type(exc).__name__}: {exc}", flush=True)
        return 0


SHORT_REQUEUE_KEY = "short_requeued:{}"  # meta key per replay path re-queued by _requeue_short (at most once)
_SHORT_REASON = re.compile(r"too short: (\d+)s")  # replay.qualify and backfill's skip reasons


def _requeue_short(con, folder, *, replays: set[str] | None = None) -> set[str]:
    """'skipped' replays whose reason is "too short: <N>s ..." with N at or over constants.MIN_TOTAL_SECONDS (an
    older build's floor was higher; owner 2026-12-11) and whose file is in `folder`, the watched folder the startup
    scan reads, lose their row (one log line with the count) so the startup historical queue reads them at the same
    start; each path at most once (SHORT_REQUEUE_KEY), so a later start is a no-op. Fresh fetched files whose run is
    closed (db.RUN_CLOSED), or that have no run, are freed too and returned so run() puts them in `historical` even
    when startup_unknown leaves them out as fresh. A row whose file is gone, outside `folder`, or fetched in a run
    not yet closed stays untouched (no delete, no meta key). With no folder (None, an empty path, a folder that does
    not exist yet), nothing is read or written. Never raises; returns the set of freed paths."""
    from backpost.constants import MIN_TOTAL_SECONDS
    try:
        if folder is None or str(folder).strip() in ("", ".") or not Path(folder).is_dir():
            return set()
        unready, _fresh = _fetched_split(con)  # A run not yet closed is still open/closing: leave its rows untouched
        all_replays = folder_replays(folder) if replays is None else replays
        scanned = {p for p in all_replays if Path(p).name.lower() not in unready}
        if not scanned:
            return set()
        rows = con.execute(
            "SELECT path, reason FROM replays WHERE status = 'skipped' AND reason LIKE 'too short: %'")
        paths = []
        for p, reason in rows.fetchall():
            found = _SHORT_REASON.match(str(reason or ""))
            if not p or p not in scanned or found is None or int(found.group(1)) < MIN_TOTAL_SECONDS:
                continue
            if con.execute("SELECT 1 FROM meta WHERE key = ?", (SHORT_REQUEUE_KEY.format(p),)).fetchone():
                continue
            paths.append(p)
        if paths:
            con.executemany("DELETE FROM replays WHERE path = ?", [(p,) for p in paths])
            con.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '1')",
                            [(SHORT_REQUEUE_KEY.format(p),) for p in paths])
            con.commit()
            print(f"replays: {len(paths)} replays skipped as too short queued again", flush=True)
        return set(paths)
    except Exception as exc:
        _requeue_rollback(con)
        print(f"replays: short requeue failed: {type(exc).__name__}: {exc}", flush=True)
        return set()


DUEL_REQUEUE_KEY = "duel_requeue_done"  # meta key: the 1v1 replays skipped by an older build were queued again


def _requeue_duel_replays(cfg, con, folder, *, replays: set[str] | None = None) -> int:
    """Once per database, while playlist 10 is read (cfg.playlists), the 1v1 replays an older build skipped for
    their playlist lose their replays row when their file is in `folder`, the watched folder the startup scan reads
    (db.requeue_duel_replays with folder_replays(folder) less the fresh fetched files that startup_unknown leaves out;
    the exact skip reason), so the startup queue of the same start takes each of them. A skip row of a file in another
    folder, or of a fresh fetched file, stays. The delete and the meta key
    DUEL_REQUEUE_KEY share one commit: a failure leaves neither, and the next start tries again. Without playlist 10,
    or with no folder (None, an empty path, a folder that does not exist yet), nothing is read or written (no key: a
    later start still queues them).
    One log line with the count when above 0. Never raises; returns the number queued."""
    try:
        if db.DUEL_PLAYLIST not in (getattr(cfg, "playlists", None) or ()):
            return 0
        if folder is None or str(folder).strip() in ("", ".") or not Path(folder).is_dir():
            return 0
        if con.execute("SELECT 1 FROM meta WHERE key = ?", (DUEL_REQUEUE_KEY,)).fetchone():
            return 0
        fresh = _fresh_fetched(con)  # startup_unknown leaves these out: they are not freed either
        all_replays = folder_replays(folder) if replays is None else replays
        scanned = {p for p in all_replays if Path(p).name.lower() not in fresh}
        count = db.requeue_duel_replays(con, scanned)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (DUEL_REQUEUE_KEY, str(count)))
        con.commit()
        if count:
            print(f"replays: {count} skipped 1v1 replays queued again", flush=True)
        return count
    except Exception as exc:
        _requeue_rollback(con)
        print(f"replays: 1v1 requeue failed: {type(exc).__name__}: {exc}", flush=True)
        return 0


STORAGE_REQUEUED_KEY = "storage_requeued:{}"  # meta key per replay path, the number of storage re-queues
STORAGE_REASONS = (
    "error:OperationalError",
    "error:DatabaseError",
    "error:OSError",
    "error:PermissionError",
    "error:FileNotFoundError",
    "error:BlockingIOError",
    "error:TimeoutError",
    "error:InterruptedError",
    "error:IOError",
)
STORAGE_REQUEUE_MAX = 3  # A path is queued again at most this often
APP_ERROR_VERSION_KEY = "app_requeue_version"  # meta key: app version when Backpost-fault skips were last re-queued


def _show_late_sessions(con) -> int:
    """At watch start, every run (rl_sessions) that reads 'empty' and holds a stored game reads 'ready', so Session
    and Home list it: an earlier version never judged a run again when its replays came late. Not 'analysing', as
    pipeline._reopen_empty_run sets: each close writes a full backup, and many runs can be found here at once.
    Each counts as opened (app_opened_at). One log line with the count when it is above 0. Never raises; returns
    the count."""
    try:
        if con.execute("SELECT 1 FROM rl_sessions WHERE state = 'empty' LIMIT 1").fetchone() is None:
            return 0
        windows = focus.run_windows(con)
        held = (focus.run_holding(windows, focus.try_local(played_at))
                for played_at, in con.execute("SELECT played_at FROM games").fetchall())
        late = sorted({run["id"] for run in held if run is not None and run["state"] == "empty"})
        if late:
            con.executemany("UPDATE rl_sessions SET state = 'ready', app_opened_at = COALESCE(app_opened_at, ?) "
                            "WHERE id = ? AND state = 'empty'", [(timeutil.now_iso(), sid) for sid in late])
            con.commit()
            print(f"session: {len(late)} with late replays shown again", flush=True)
        return len(late)
    except Exception as exc:
        _requeue_rollback(con)
        print(f"session: late replays not checked: {type(exc).__name__}: {exc}", flush=True)
        return 0


def _requeue_rollback(con) -> None:
    """Roll back after a failed re-queue pass; a rollback that fails too logs one line. Never raises."""
    try:
        con.rollback()
    except Exception as exc:
        print(f"replays: rollback failed: {type(exc).__name__}: {exc}", flush=True)


def _fetched_name_index(con) -> dict[str, tuple[str, str]]:
    """Lower-case replay filename -> (guid, fetched_at) from fetched_replays (first match wins)."""
    index: dict[str, tuple[str, str]] = {}
    for g, stored, fetched_at in con.execute("SELECT guid, path, fetched_at FROM fetched_replays").fetchall():
        if not g:
            continue
        index.setdefault(f"{g}.replay".lower(), (g, fetched_at))
        if stored:
            index.setdefault(Path(str(stored).replace("\\", "/")).name.lower(), (g, fetched_at))
    return index


def _set_aside_for_refetch(con, path, *, fetched_index: dict[str, tuple[str, str]] | None = None) -> bool:
    """A fetched replay that does not parse is renamed to <name>.replay.bad and loses its
    fetched_replays row and its replays row, so the next fetch run downloads the guid once more. Acts only when the
    replays row is 'skipped' with a parse_error reason, a fetched_replays row names the file (compared like
    _fresh_fetched), the meta key refetched:{guid} is not set and the file or its .bad exists. An existing .bad is
    never overwritten (one log line, False). The two deletes and the key share one commit; they are executed before
    the rename, so a locked database fails before the file moves. A cut between the rename and the commit leaves
    only the .bad and both rows; the next call finishes the commit (Design 2). Never raises; True when set aside."""
    try:
        path = Path(path)
        name = path.name
        if not name:
            return False
        row = con.execute("SELECT status, reason FROM replays WHERE path = ?", (str(path),)).fetchone()
        if row is None or row[0] != "skipped" or not str(row[1] or "").startswith("parse_error"):
            return False
        index = _fetched_name_index(con) if fetched_index is None else fetched_index
        found = index.get(name.lower())
        if found is None:
            return False
        guid, fetched_at = found
        key = REFETCHED_KEY.format(guid)
        if con.execute("SELECT 1 FROM meta WHERE key = ?", (key,)).fetchone():
            return False
        bad = Path(str(path) + ".bad")  # the full path plus a suffix, never built from a stem
        here, aside = path.is_file(), bad.exists()
        if not here and not aside:
            return False
        if here and aside:
            print(f"replays: {name} not set aside: {bad.name} already exists", flush=True)
            return False
        con.execute("DELETE FROM fetched_replays WHERE guid = ?", (guid,))
        con.execute("DELETE FROM replays WHERE path = ?", (str(path),))
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, f"{fetched_at}|{bad}"))
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (REFETCHED_AT_KEY.format(guid), timeutil.now_iso()))
        if here:
            os.rename(path, bad)  # Windows: fails when the target exists, so a .bad is never overwritten
        con.commit()
        print(f"replays: {name} does not parse; set aside as {bad.name}, one more download", flush=True)
        return True
    except Exception as exc:
        _requeue_rollback(con)
        print(f"replays: set-aside failed: {type(exc).__name__}: {exc}", flush=True)
        return False


def _refetch_parse_errors(con) -> int:
    """At watch start, every 'skipped' parse_error row goes through _set_aside_for_refetch, which also
    finishes a set-aside cut between its rename and its commit. One log line with the count when it is above 0.
    Never raises; returns the number set aside."""
    try:
        rows = con.execute("SELECT path FROM replays WHERE status = 'skipped' "
                           "AND reason LIKE 'parse_error%'").fetchall()
        fetched_index = _fetched_name_index(con) if rows else {}
        count = 0
        for p, in rows:
            if p and _set_aside_for_refetch(con, Path(p), fetched_index=fetched_index):
                count += 1
        if count:
            print(f"replays: set aside {count} unparsable fetched replays for one more download", flush=True)
        return count
    except Exception as exc:
        _requeue_rollback(con)
        print(f"replays: refetch pass failed: {type(exc).__name__}: {exc}", flush=True)
        return 0


def _requeue_storage_errors(con) -> int:
    """'skipped' replays whose reason is in STORAGE_REASONS and whose file still exists lose their row, so the
    startup queue takes them again; the meta key storage_requeued:{path} counts it and a path is queued again at most
    STORAGE_REQUEUE_MAX times. One log line with the count. Never raises; returns the number re-queued."""
    try:
        marks = ",".join("?" * len(STORAGE_REASONS))
        rows = con.execute(f"SELECT path FROM replays WHERE status = 'skipped' AND reason IN ({marks})",
                           STORAGE_REASONS).fetchall()
        queued = []
        for p, in rows:
            if not p or not Path(p).is_file():
                continue
            done = con.execute("SELECT value FROM meta WHERE key = ?",
                               (STORAGE_REQUEUED_KEY.format(p),)).fetchone()
            text = str(done[0]).strip() if done and done[0] is not None else ""
            count = int(text) if text.isdigit() else 0
            if count >= STORAGE_REQUEUE_MAX:
                continue
            queued.append((p, count + 1))
        con.executemany("DELETE FROM replays WHERE path = ?", [(p,) for p, _n in queued])
        con.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        [(STORAGE_REQUEUED_KEY.format(p), str(n)) for p, n in queued])
        con.commit()
        if queued:
            print(f"replays: queued {len(queued)} storage-error replays again", flush=True)
        return len(queued)
    except Exception as exc:
        _requeue_rollback(con)
        print(f"replays: storage requeue failed: {type(exc).__name__}: {exc}", flush=True)
        return 0


def _app_requeue_version() -> str:
    """Version stamp for _requeue_app_errors: changes whenever Backpost or its replay metric version updates."""
    from backpost import stats_store
    return f"{live.coach_version()}|{stats_store.replay_version()}"


def _requeue_app_errors(con) -> int:
    """When Backpost updates to a new version, 'skipped' replays that failed on an internal Backpost fault
    ('metrics failed:%' or non-storage 'error:%') whose file still exists lose their row so the startup queue
    reads them again. Never raises; returns the number re-queued."""
    try:
        version = _app_requeue_version()
        row = con.execute("SELECT value FROM meta WHERE key = ?", (APP_ERROR_VERSION_KEY,)).fetchone()
        if row is not None and row[0] == version:
            return 0
        storage = set(STORAGE_REASONS)
        rows = con.execute(
            "SELECT path, reason FROM replays WHERE status = 'skipped' "
            "AND (reason LIKE 'metrics failed:%' OR reason LIKE 'error:%')").fetchall()
        paths = [p for p, reason in rows if p and reason not in storage and fsutil.is_file(p)]
        con.executemany("DELETE FROM replays WHERE path = ?", [(p,) for p in paths])
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (APP_ERROR_VERSION_KEY, version))
        con.commit()
        if paths:
            print(f"replays: app updated; {len(paths)} failed replays queued again", flush=True)
        return len(paths)
    except Exception as exc:
        _requeue_rollback(con)
        print(f"replays: app-error requeue failed: {type(exc).__name__}: {exc}", flush=True)
        return 0


ACCOUNT_SKIP_REASON = "none of player_ids on roster"  # backfill._match_player's reason (its prefix)
ACCOUNT_RETRY_PREFIX = "retry: "  # A skipped row marked for one more pass; the row stays, only its reason changes
PLAYER_IDS_KEY = "player_ids_sha"  # meta: sha256 of the sorted player_ids the account skips were last judged by


def _player_ids_sha(cfg) -> str:
    import hashlib
    ids = sorted(str(x).strip() for x in (getattr(cfg, "player_ids", None) or []) if str(x).strip())
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


def _retry_account_skips(cfg, con) -> int:
    """When player_ids changed since the last watch start (the hash in meta differs; no hash counts as a change
    only when player_ids is not empty), every 'skipped' replays row whose reason starts with 'none of player_ids on
    roster' is marked for a retry: its reason gets the 'retry: ' prefix (status, path and every other column stay; no
    row is deleted). _retry_paths leaves those paths out of `known`, so the startup queue takes their files again and
    the pipeline's mark_replay replaces the row. One log line with the count; once per change. Never raises."""
    try:
        ids = [x for x in (getattr(cfg, "player_ids", None) or []) if str(x).strip()]
        sha = _player_ids_sha(cfg)
        row = con.execute("SELECT value FROM meta WHERE key = ?", (PLAYER_IDS_KEY,)).fetchone()
        if row is not None and row[0] == sha:
            return 0
        if row is None and not ids:
            return 0  # a first start with no account: nothing to judge again yet
        cur = con.execute("UPDATE replays SET reason = ? || reason WHERE status = 'skipped' "
                          "AND substr(reason, 1, ?) = ?",
                          (ACCOUNT_RETRY_PREFIX, len(ACCOUNT_SKIP_REASON), ACCOUNT_SKIP_REASON))
        count = max(cur.rowcount, 0)
        con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (PLAYER_IDS_KEY, sha))
        con.commit()
        if count > 0:  # The hash is stored either way; a line only when a replay is marked
            print(f"replays: your accounts changed; {count} replays skipped as not yours marked to try again",
                  flush=True)
        return count
    except Exception as exc:
        _requeue_rollback(con)
        print(f"replays: account retry failed: {type(exc).__name__}: {exc}", flush=True)
        return 0


def _retry_paths(con) -> set[str]:
    """The paths of 'skipped' rows marked for a retry (_retry_account_skips); the startup queue takes them again.
    Never raises (an empty set on a read error, with one log line)."""
    try:
        return {p for p, in con.execute("SELECT path FROM replays WHERE status = 'skipped' AND substr(reason, 1, ?) = ?",
                                        (len(ACCOUNT_RETRY_PREFIX), ACCOUNT_RETRY_PREFIX)) if p}
    except Exception as exc:
        print(f"replays: retry list unreadable: {type(exc).__name__}: {exc}", flush=True)
        return set()


def _live_events_retention(con, work=None) -> None:
    """Prune old matches' live_events bulk, or run `work(con)` in its place (_live_events_compact). Never raises: a
    failure rolls back and is one line."""
    try:
        (db.prune_live_events if work is None else work)(con)
    except Exception as exc:
        try:
            con.rollback()
        except Exception:  # silent: cleanup: rollback
            pass
        print(f"live_events: retention failed: {type(exc).__name__}: {exc}", flush=True)


def _live_events_compact(con) -> None:
    """Return the freed pages (the one VACUUM that turns on incremental auto_vacuum runs only while Rocket League is
    closed). Never raises (_live_events_retention)."""
    def rl_closed() -> bool:
        try:
            with opener.fresh_checks():  # The VACUUM guard: a fresh snapshot, not the shared poll answer
                return not opener.rl_up_or_unknown()  # Unknown is not closed
        except Exception as exc:
            warn("watcher", exc, "Rocket League running check", once="watcher-retention-rl")
            return False
    _live_events_retention(con, lambda c: db.compact(c, rl_closed))


DEFAULT_POLL_S = 2.0  # Normal watch-loop poll interval
IDLE_POLL_S = 10.0  # Watch-loop sleep while Rocket League is closed and nothing waits
SLEEP_CHUNK_S = 1.0  # Max single time.sleep() call so _thread.interrupt_main() ends a long sleep promptly
RETENTION_DELAY_S = 15.0  # Delay after watch start before _live_events_retention runs (past StartCheck at 5 s;
# the compaction after it also waits for the app's window to be hidden, _loop)
LAUNCHLOG_DELAY_S = 60.0  # Delay after watch start before the start's Launch.log read (past backup catch-up at 45 s)


def _unread_fetched_dirs(con, known: set[str]) -> list[Path]:
    """Parent folders of fetched_replays files that still exist on disk and are not yet finished in `known` or
    `games` (for example after Download now while Off, a switch to another download folder, or a startup
    requeue/retry). Never raises."""
    import sqlite3
    dirs: list[Path] = []
    seen: set[str] = set()
    try:
        rows = con.execute("SELECT guid, path FROM fetched_replays WHERE path IS NOT NULL AND path != ''").fetchall()
        game_paths = {os.path.normcase(os.path.abspath(r[0])) for r in con.execute(
            "SELECT path FROM games WHERE path IS NOT NULL AND path != ''")}
        game_guids = {str(r[0]).upper().replace("-", "") for r in con.execute(
            "SELECT match_guid FROM games WHERE match_guid IS NOT NULL AND match_guid != ''")}
    except sqlite3.Error as exc:
        warn("watcher", exc, "unread fetched replay lookup", once="watcher-unread-fetched")
        return dirs
    known_norm = {os.path.normcase(os.path.abspath(p)) for p in known} | game_paths
    parent_ok: dict[str, bool] = {}
    for guid, raw in rows:
        p = Path(raw)
        if os.path.normcase(os.path.abspath(p)) in known_norm:
            continue
        if guid and str(guid).upper().replace("-", "") in game_guids:
            continue
        parent = p.parent
        key = os.path.normcase(os.path.abspath(parent))
        if key not in parent_ok:
            parent_ok[key] = dir_exists(parent, warn_module="watcher", warn_label="unread replay folder check",
                                        once="watcher-unread-fetched-dir")
        if not parent_ok[key]:
            continue
        try:
            if not fsutil.is_file(p):
                continue
        except OSError as exc:
            warn("watcher", exc, "unread fetched replay check", once="watcher-unread-fetched-stat")
            continue
        if key not in seen:
            seen.add(key)
            dirs.append(parent)
    return dirs


def run(cfg, con, benchmarks, folder=None, stable_seconds: float = 3.0, poll_seconds: float | None = None,
        resolve=None) -> None:
    """Watch mode loop; returns only through KeyboardInterrupt (the caller prints `stopped`).
    A missing replay folder never stops it (one line; live, pill and the fetch run); `resolve` (() -> folder) is asked
    again each poll until the folder exists."""
    caller_poll = poll_seconds is not None
    effective_poll = DEFAULT_POLL_S if poll_seconds is None else poll_seconds
    idle_poll = effective_poll if caller_poll else IDLE_POLL_S
    folder = Path(folder) if folder is not None else demos_dir(cfg)
    overlay.set_dpi_awareness()  # before any window or capture: physical pixels
    from backpost import win_format
    win_format.refresh()  # The engine's Windows time form (the overlay's sheet); again per sheet (pipeline)
    _requeue_parse_errors(con)  # Before the startup queue is built
    _requeue_zero_length(con)  # Header-less replays once rejected as 0 s
    _refetch_parse_errors(con)  # An unparsable fetched replay is set aside for one more download
    _requeue_storage_errors(con)  # Replays skipped on a storage/lock error, at most 3 times
    _requeue_app_errors(con)  # Replays skipped on a Backpost fault, once per app update
    _retry_account_skips(cfg, con)  # After an account change, replays skipped as not yours are tried again
    download_dir = replay_download_target(cfg, game=folder)
    tracks_game = os.path.normcase(os.path.abspath(download_dir)) == os.path.normcase(os.path.abspath(folder))
    extra_folders = replay_watch_dirs(cfg, game=folder)[1:]
    seen_dirs = {os.path.normcase(os.path.abspath(p)) for p in (folder, *extra_folders)}
    for prev_dir in _unread_fetched_dirs(con, db.known_paths(con) - _retry_paths(con)):
        key = os.path.normcase(os.path.abspath(prev_dir))
        if key not in seen_dirs:
            seen_dirs.add(key)
            extra_folders.append(prev_dir)
    scanned_replays: set[str] = set()
    for watched in (folder, *extra_folders):
        if not dir_exists(watched, warn_module="watcher", warn_label="startup folder check",
                          once="watcher-startup-folder-check"):
            continue
        try:
            scanned_replays |= folder_replays(watched)
        except OSError as exc:
            warn("watcher", exc, "startup scan")
    short_requeued = _requeue_short(con, folder, replays=scanned_replays)  # Replays skipped as too short, once
    _requeue_duel_replays(cfg, con, folder, replays=scanned_replays)  # 1v1 replays an older build skipped, once
    known = db.known_paths(con) - _retry_paths(con)  # Marked rows stay; their files enter the queue again
    for watched in (folder, *extra_folders):
        if dir_exists(watched, warn_module="watcher", warn_label="temp sweep folder check",
                      once="watcher-sweep-folder-check"):
            sweep_replay_temps(watched)  # A stop during a download leaves <guid>.backpost-<pid>-<tid>.replay.tmp
    sweep_bad_replays(con)  # An old .replay.bad goes once its second download is there
    _show_late_sessions(con)
    historical = startup_unknown(folder, known, con, replays=scanned_replays) | short_requeued
    watcher = Watcher(folder, known, stable_seconds=stable_seconds, poll_seconds=effective_poll, resolve=resolve,
                      extra_folders=extra_folders)
    watcher.fetcher_tracks_folder = tracks_game
    watcher.folder_ready()  # A missing folder prints its one line here, before "watching"
    folder = watcher.folder
    print(f"watching {folder} (ctrl-c to stop)", flush=True)
    panel = overlay.start(cfg)
    if panel is not None:
        panel.demos_dir = folder
    watcher.overlay_enqueue = panel.q.put if panel is not None else None
    from backpost import app_engine
    app_engine.on_overlay_restart = getattr(panel, "restart", None)  # The app's Restart, on the engine's stdin
    retry_newest: set[str] = set()  # retried files that were the newest of their batch
    client = fetcher = repair = keepalive = share = mmr_watch = None
    try:  # The live client starts inside it, so every later step is covered by its shutdown
        client = _start_live(cfg, con, panel)
        fetcher = _start_replay_fetch(cfg, con, folder if tracks_game else download_dir, client, on_saved=watcher.wake)
        watcher.fetcher = fetcher
        keepalive = _start_epic_keepalive()  # The Epic sign-in stays alive while the engine runs
        share = _start_replay_share(con)
        if client is not None:  # A match end without a replay gets one notice
            builtin = fetcher is not None  # The fetcher runs signed in or not (not under playback)
            watcher.notice = ReplayNotice(cfg, builtin=builtin,  # Unknown counts as running
                                          rl_running=lambda: bool(client.connected) or opener.rl_up_or_unknown(),
                                          fetcher=fetcher)
            client.on_match_end = watcher.notice.match_ended
        if panel is not None and client is not None:
            panel.phase_fn = client.overlay_phase
            panel.freeplay_fn = client.freeplay_snapshot
            mmr_watch = live_mmr.LiveMmrWatch(
                owner_ids=getattr(cfg, "player_ids", None) or (),
                emit=panel.q.put,
                rl_running=lambda: bool(client.connected) or opener.rl_running(),
                db_path=_db_path(con),
            )
            panel.mmr_watch = mmr_watch
            client.mmr_watch = mmr_watch
            mmr_watch.start()
        watcher.journal = _journal_start(con, panel, client, cfg, config_path=Path("config.yaml").resolve())
        _red_notice_start(con, panel, client, cfg, fetcher)
        stored = backfill.StoredReads(con, benchmarks)  # The loop makes its reads, after the new replays
        leaks.recompute_if_changed(con, benchmarks)
        backfill.backfill_game_keys(con)
        backfill.prune_replay_keys(con)
        if Path("reports").is_dir():
            (Path("reports") / "index.html").unlink(missing_ok=True)  # Drop the retired index page once
        fsutil.sweep_temps([Path("reports"), Path("reports") / "debrief"], older_than_s=600)
        resume_parsed(cfg, con)  # after the live client is up
        need_detail_scan = opener.rl_up_or_unknown()
        if not need_detail_scan:
            pipeline.scan_missing_details(con, rl_up=lambda: False)
        repair = _start_repair(cfg, con)  # Restart games without a report, on their own thread
        _loop(cfg, con, folder, watcher, effective_poll, panel, retry_newest, historical, stored=stored,
              idle_poll_seconds=idle_poll, retention_delay=RETENTION_DELAY_S, launchlog_delay=LAUNCHLOG_DELAY_S,
              need_detail_scan=need_detail_scan)
    finally:
        if fetcher is not None:
            fetcher.stop()
            replay_progress.TRACKER.stop()
        if keepalive is not None:
            keepalive.stop()
        if share is not None:
            share.stop()
        if mmr_watch is not None:
            mmr_watch.stop()
        conn_hook = getattr(client, "on_connection", None) if client is not None else None
        if callable(getattr(conn_hook, "close", None)):
            conn_hook.close()  # The RL-run tracker halts
        if client is not None:
            client.shutdown()  # every exit path (normal, ctrl-c, exception): the stream recording finishes
        # The session worker gets at most 10 s; an unfinished run stays 'analysing' and is picked up at the next start
        if not drain_sessions(timeout=10.0):
            print("session: analysis not finished; it continues at the next start", flush=True)
        cancel_pending_backups()
        if repair is not None:
            repair.join(REPAIR_STOP_WAIT_S)
            if repair.is_alive():
                print("repair: not finished; it continues at the next start", flush=True)
        db.optimize(con)


IDLE_CHECKPOINT_AFTER_S = 120.0  # The close pipeline (fetch, parse, session) writes first; then the WAL is cut


class IdleCheckpoint:
    """One db.checkpoint_truncate(con, "idle") per Rocket League close. The loop calls tick() each turn. A close
    is a change from "running or unknown" to "closed" on the shared check (opener.rl_up_or_unknown: unknown counts as
    running); the first answer only sets the start state (an engine start with the game closed is no close). The
    checkpoint runs IDLE_CHECKPOINT_AFTER_S after the close, and only when a fresh check then still says closed; a
    start of the game in that time drops it until the next close. Never raises: a failure is one warning line.
    `rl_up(fresh)` and `clock` are injectable (tests)."""

    def __init__(self, rl_up=None, clock=time.monotonic, after_s: float = IDLE_CHECKPOINT_AFTER_S):
        self._rl_up = rl_up if rl_up is not None else (lambda fresh=False: opener.rl_up_or_unknown(fresh=fresh))
        self._clock = clock
        self._after_s = after_s
        self._was_up: bool | None = None  # None: no answer yet
        self._closed_at: float | None = None  # a close whose checkpoint is owed

    def _up(self, fresh: bool) -> bool:
        try:
            return bool(self._rl_up(fresh=fresh))
        except Exception as exc:  # unknown counts as running
            warn("watcher", exc, "Rocket League running check (idle checkpoint)", once="watcher-idle-rl")
            return True

    def tick(self, con) -> bool:
        """True when this call ran the checkpoint (whatever its result)."""
        up = self._up(fresh=False)
        if up:
            self._was_up, self._closed_at = True, None
            return False
        if self._was_up:  # running (or unknown) before, closed now: one close
            self._closed_at = self._clock()
        self._was_up = False
        if self._closed_at is None or self._clock() - self._closed_at < self._after_s:
            return False
        self._closed_at = None
        if self._up(fresh=True):  # the guard: a fresh snapshot, never the shared poll answer
            self._was_up = True
            return False
        try:
            db.checkpoint_truncate(con, "idle")
        except Exception as exc:
            warn("watcher", exc, "idle checkpoint", once="watcher-idle-checkpoint")
        return True


def _rl_running_or_unknown(rl_up=None) -> bool:
    """True when Rocket League is running or its state is unknown (error or unreadable process list).
    Default uses opener.rl_process_running() (not strict: shares the process-wide snapshot)."""
    try:
        if rl_up is not None:
            ans = rl_up()
            return True if ans is None else bool(ans)
        ans = opener.rl_process_running()
        if ans is None or ans:
            return True
        return opener.rl_last_unknown()
    except Exception as exc:
        warn("watcher", exc, "Rocket League running check (loop sleep)", once="watcher-loop-rl")
        return True


def _sessions_waiting(con, fetcher) -> bool:
    """True when any session is exiting, closing, fetching, analysing, queued on the session worker, or
    waiting to signal the app. An unreadable state counts as waiting (never slow down on a guess)."""
    from backpost import replay_fetch
    if replay_fetch.CLOSING:
        return True
    with _session_cv:
        if _session_busy:
            return True
    if fetcher is not None:
        if callable(getattr(fetcher, "closing", None)):
            try:
                if fetcher.closing():
                    return True
            except Exception as exc:
                warn("watcher", exc, "fetcher closing check", once="watcher-loop-closing")
                return True
        if callable(getattr(fetcher, "exiting_session_id", None)):
            try:
                if fetcher.exiting_session_id() is not None:
                    return True
            except Exception as exc:
                warn("watcher", exc, "fetcher exiting check", once="watcher-loop-exiting")
                return True
    if callable(getattr(con, "execute", None)):
        try:
            if con.execute(
                    "SELECT 1 FROM rl_sessions WHERE state IN ('fetching', 'analysing') LIMIT 1").fetchone():
                return True
            row = con.execute("SELECT id, state, app_opened_at FROM rl_sessions WHERE state != 'empty' "
                              "ORDER BY id DESC LIMIT 1").fetchone()
            if row is not None and row[1] in ("ready", "error") and row[2] is None:
                with _signal_lock:
                    if _send_failed.get(row[0]) != row[1]:
                        return True
        except Exception as exc:
            warn("watcher", exc, "session waiting check", once="watcher-loop-sessions")
            return True
    return False


def _loop_sleep_s(con, watcher, backlog, fetcher, poll_seconds: float, idle_poll_seconds: float,
                  rl_up=None) -> float:
    """Sleep duration for one watch-loop turn: `idle_poll_seconds` only when Rocket League is known closed,
    nothing waits (pending replays, backlog or stored reads, active/unadvanced session, notice timer), and the caller
    allows idle backoff (normal watch mode, not playback, not replica, not a custom poll_seconds)."""
    if idle_poll_seconds <= poll_seconds or fetcher is None:
        return poll_seconds
    from backpost import playback
    if playback.active() or os.environ.get("BACKPOST_REPLICA") == "1":
        return poll_seconds
    if getattr(watcher, "pending", None) or backlog:
        return poll_seconds
    notice = getattr(watcher, "notice", None)
    if notice is not None:
        waiting = getattr(notice, "waiting", None)
        if callable(waiting):
            if waiting():
                return poll_seconds
        elif getattr(notice, "_due", None):
            return poll_seconds
    if _rl_running_or_unknown(rl_up):
        return poll_seconds
    if _sessions_waiting(con, fetcher):
        return poll_seconds
    return idle_poll_seconds


SETTLING_S = 30.0  # A new file holds the stored reads back this long after its last change: one that stays empty or
# locked never settles, and must not stop them for good
STORED_RETRY_S = 60.0  # Pause of the stored reads after a database fault


def _settling(watcher, now: float) -> bool:
    """True while a new replay waits to settle (Watcher.pending), at most SETTLING_S after its last change."""
    pending = getattr(watcher, "pending", None) or {}
    return any(state is None or now - state[2] < SETTLING_S for state in pending.values())


def _read_stored(stored, rl_up=None) -> bool | None:
    """One stored game read again (backfill.StoredReads.step). None, with no read, while Rocket League runs or its
    state is unknown: a read holds the GIL the live client needs. False after a fault (one line): the caller pauses the
    reads."""
    if _rl_running_or_unknown(rl_up):
        return None
    try:
        with replay_progress.TRACKER.other_reads():
            stored.step()
    except Exception as exc:
        warn("watcher", exc, "stored games read again", once="watcher-stored-reads")
        return False
    return True


def _sleep_interruptible(seconds: float, chunk_s: float = SLEEP_CHUNK_S,
                         wake: threading.Event | None = None) -> None:
    """Sleep `seconds` in chunks of at most `chunk_s` (or return early when `wake` is set), so
    _thread.interrupt_main() on Windows raises KeyboardInterrupt promptly and fetch completions wake the loop."""
    if seconds <= 0:
        if wake is not None:
            wake.clear()
        else:
            time.sleep(seconds)
        return
    remaining = seconds
    while remaining > 0:
        step = min(remaining, chunk_s) if chunk_s > 0 else remaining
        if wake is not None:
            if wake.wait(step):
                wake.clear()
                return
        else:
            time.sleep(step)
        remaining -= step


def _loop(cfg, con, folder, watcher, poll_seconds, panel, retry_newest, historical=None, idle=None,
          *, stored=None, idle_poll_seconds: float | None = None, retention_delay: float | None = None,
          launchlog_delay: float | None = None, clock=None, sleep=None, rl_up=None,
          need_detail_scan: bool = False) -> None:
    """The watch loop; returns only through an exception (KeyboardInterrupt). `idle`, `clock`, `sleep` and
    `rl_up` are injectable (tests). `stored` (backfill.StoredReads) is worked only on a turn with no new replay, none
    settling and no startup file, one game a turn. `retention_delay` and `launchlog_delay` (None: never) are the
    seconds after the loop's start before the old live data is pruned and before the Launch.log rating history is read,
    once each. The compaction after the pruning also waits while the app's window shows (app_engine.window_hidden: an
    open page's reads would wait on its write lock): from the delay on, each turn asks again and the first turn with
    the window hidden runs it, once. A window that never hides in this engine run puts it off to the next engine start;
    it never runs while the window shows. When `need_detail_scan` is True (startup ran while Rocket League was open),
    the first idle turn after Rocket League closes runs pipeline.scan_missing_details once."""
    from backpost import app_engine  # The app's word on the engine's stdin (none without the app: no window)
    now_fn = clock if clock is not None else (lambda: time.monotonic())
    idle = IdleCheckpoint() if idle is None else idle
    historical = set() if historical is None else historical  # Startup-unknown paths
    backlog: list[Path] = []  # Stable startup-unknown files waiting their turn, newest first
    fetcher = getattr(watcher, "fetcher", None)  # The fetcher tracks the Rocket League runs (the sessions)
    idle_poll = (IDLE_POLL_S if poll_seconds == DEFAULT_POLL_S else poll_seconds) \
        if idle_poll_seconds is None else idle_poll_seconds
    retention_at = now_fn() + retention_delay if retention_delay is not None else None
    compact_due = False  # The pruning ran; the compaction waits for a hidden window
    launchlog_at = now_fn() + launchlog_delay if launchlog_delay is not None else None
    stored_at = now_fn()  # The stored reads run from this time on (later after a database fault)
    stored_s = 0.0  # Seconds of stored reads since the last sleep
    while True:
        wake = getattr(watcher, "_wake", None)
        if wake is not None:
            wake.clear()
        try:
            ready = watcher.poll_once(now_fn())
        except OSError as exc:  # folder briefly unavailable (OneDrive): try again next poll
            print(f"ERROR {folder} {type(exc).__name__}: {exc}", flush=True)
            ready = []
        notice = getattr(watcher, "notice", None)
        if notice is not None:
            notice.tick(getattr(watcher, "last_arrival", None))
        # a batch (the built-in fetch on RL close) is processed newest first; files that were there at start come
        # last, newest first too
        backlog.extend(p for p in ready if str(p) in historical)
        backlog[:] = batch_order(backlog)
        ready = batch_order([p for p in ready if str(p) not in historical])
        retried = [p for p in ready if watcher.has_failed(p)]
        # the newest of a batch gets the debrief summary; its report is never opened
        newest = watcher.newest_of([p for p in ready if not watcher.has_failed(p)])
        newest |= {p for p in retried if str(p) in retry_newest}
        if fetcher is not None and ready:
            # Advance pending runs (e.g. into 'analysing') and signal the app before parsing this batch of replays
            advance_sessions(cfg, con, fetcher=fetcher)
        for path in ready:
            is_newest = path in newest

            def on_early(result):
                _post_summary(panel, con, result, result.report_path, pending=True, cfg=cfg)

            result = _process_watched(cfg, con, path, watcher,
                                      enqueue=panel.q.put if panel is not None else None,
                                      on_early=on_early if is_newest else None)
            if is_newest and watcher.has_failed(path) and str(path) not in watcher.known:
                retry_newest.add(str(path))  # re-queued: summarise it when the retry succeeds
            else:
                retry_newest.discard(str(path))
            written = result.report_path if result is not None else None
            if is_newest:
                _post_summary(panel, con, result, written, cfg=cfg)
        imported = bool(backlog)
        started = now_fn()  # Historical files only after the new ones, and never while Rocket League runs
        while backlog and not _rl_running_or_unknown(rl_up):  # at least one file per poll, then within poll interval
            path = backlog.pop(0)
            if not watcher.still_stable(path):
                continue  # back in the watcher's pending queue, still historical; not skipped
            historical.discard(str(path))
            with replay_progress.TRACKER.other_reads():
                _process_safely(cfg, con, path, outputs=False)
            if now_fn() - started >= max(poll_seconds, 2.0):
                break
        if (stored is not None and stored.waiting and stored_s < max(poll_seconds, 2.0) and not ready and not imported
                and now_fn() >= stored_at and not _settling(watcher, now_fn())):
            started = now_fn()
            done = _read_stored(stored, rl_up)
            if done:
                # A replay that arrived during this read comes before the next read, and does not wait for a sleep
                stored_s += now_fn() - started
                continue
            if done is False:
                stored_at = now_fn() + STORED_RETRY_S
        if need_detail_scan and not ready and not imported and not _settling(watcher, now_fn()):
            check_rl = rl_up if rl_up is not None else opener.rl_up_or_unknown
            if not check_rl():
                pipeline.scan_missing_details(con, rl_up=lambda: False)
                need_detail_scan = False
        stored_s = 0.0
        if fetcher is not None:  # The Rocket League run is the session (no fetcher: playback, no runs)
            advance_sessions(cfg, con, fetcher=fetcher)
        idle.tick(con)  # Once per Rocket League close, never while it runs or its state is unknown
        _journal_day(getattr(watcher, "journal", None))  # The Rocket League day, whatever the overlay does
        if retention_at is not None and now_fn() >= retention_at:
            retention_at, compact_due = None, True
            _live_events_retention(con)
        if compact_due and app_engine.window_hidden():
            compact_due = False
            _live_events_compact(con)
        if launchlog_at is not None and now_fn() >= launchlog_at:
            launchlog_at = None
            launchlog.start_read(_db_path(con))  # Rating history from Launch.log; own thread, never raises
        waiting = backlog or (stored is not None and stored.waiting)
        wait_s = _loop_sleep_s(con, watcher, waiting, fetcher, poll_seconds, idle_poll, rl_up=rl_up)
        if sleep is not None:
            sleep(wait_s)
        else:
            _sleep_interruptible(wait_s, wake=getattr(watcher, "_wake", None))
